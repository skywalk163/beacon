#requires -Version 5.1
<#
.SYNOPSIS
  灯台 Beacon · 值守凭据安装/轮换/吊销（T-1018）。

.DESCRIPTION
  把 lightmem / lightharness 的令牌写进 **Windows 凭据管理器**（DPAPI 加密，
  凭据名 beacon/lightmem_token、beacon/harness_token），让计划任务拉起的新进程
  也能通过 beacon.credential 读到——不再依赖某个人手工 export 的会话环境变量。

  子命令：
    -Action Status   列出凭据是否已装、来源、长度（脱敏，绝不回显值）
    -Action Install  交互式读取缺失令牌并写入凭据管理器，写后立即校验
    -Action Rotate   重新读取全部令牌并覆盖（轮换）
    -Action Remove   删除凭据（吊销）

  安全约束（与 runbook 一致）：
    * 令牌只存在于 SecureString / DPAPI 凭据库 / 当前进程内存；
    * **绝不**把令牌写进文件、仓库、日志、计划任务命令行或任务 XML；
    * 状态输出只报「来源 + 长度」，任何分支都不 Write-Output 令牌值。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\install_credentials.ps1 -Action Install
  powershell -ExecutionPolicy Bypass -File scripts\install_credentials.ps1 -Action Status
  powershell -ExecutionPolicy Bypass -File scripts\install_credentials.ps1 -Action Rotate
  powershell -ExecutionPolicy Bypass -File scripts\install_credentials.ps1 -Action Remove
#>
[CmdletBinding()]
param(
    [ValidateSet('Install', 'Status', 'Remove', 'Rotate')]
    [string]$Action = 'Status',
    [string]$RepoRoot = '',
    [string]$PythonPath = '',
    [string[]]$Names = @('lightmem_token', 'harness_token'),
    [switch]$Json
)

$ErrorActionPreference = 'Stop'

if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent $PSScriptRoot }
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
if (-not $PythonPath) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $PythonPath = $cmd.Source } else { $PythonPath = 'python' }
}

# 与 beacon/credential.py 的 DEFAULT_SPECS 保持一致
$Specs = @{
    'lightmem_token' = @{ Env = 'BEACON_LIGHTMEM_TOKEN'; Target = 'beacon/lightmem_token'; Label = 'lightmem 写入令牌' }
    'harness_token'  = @{ Env = 'BEACON_HARNESS_TOKEN';  Target = 'beacon/harness_token';  Label = 'lightharness 会话令牌' }
}

function Resolve-Spec([string]$name) {
    $key = $name.ToLower()
    if ($Specs.ContainsKey($key)) { return $Specs[$key] }
    $envName = $name.ToUpper()
    if (-not $envName.StartsWith('BEACON_')) { $envName = 'BEACON_' + $envName }
    return @{ Env = $envName; Target = 'beacon/' + $envName.Substring(7).ToLower(); Label = $envName }
}

if (-not ('BeaconCredNative' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;

public static class BeaconCredNative
{
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct CREDENTIAL
    {
        public uint Flags;
        public uint Type;
        public string TargetName;
        public string Comment;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
        public uint CredentialBlobSize;
        public IntPtr CredentialBlob;
        public uint Persist;
        public uint AttributeCount;
        public IntPtr Attributes;
        public string TargetAlias;
        public string UserName;
    }

    [DllImport("advapi32.dll", EntryPoint = "CredWriteW", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CredWrite(ref CREDENTIAL credential, uint flags);

    [DllImport("advapi32.dll", EntryPoint = "CredReadW", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CredRead(string target, uint type, uint reservedFlag, out IntPtr credentialPtr);

    [DllImport("advapi32.dll", EntryPoint = "CredDeleteW", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CredDelete(string target, uint type, uint flags);

    [DllImport("advapi32.dll")]
    private static extern void CredFree(IntPtr cred);

    private const uint CRED_TYPE_GENERIC = 1;
    private const uint CRED_PERSIST_LOCAL_MACHINE = 2;

    public static void Write(string target, string secret)
    {
        byte[] blob = Encoding.Unicode.GetBytes(secret);
        IntPtr buffer = Marshal.AllocHGlobal(blob.Length);
        try
        {
            Marshal.Copy(blob, 0, buffer, blob.Length);
            CREDENTIAL cred = new CREDENTIAL();
            cred.Type = CRED_TYPE_GENERIC;
            cred.TargetName = target;
            cred.Comment = "beacon 值守凭据（DPAPI）";
            cred.CredentialBlobSize = (uint)blob.Length;
            cred.CredentialBlob = buffer;
            cred.Persist = CRED_PERSIST_LOCAL_MACHINE;
            cred.UserName = "beacon";
            if (!CredWrite(ref cred, 0))
            {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "CredWrite 失败");
            }
        }
        finally
        {
            Marshal.FreeHGlobal(buffer);
        }
    }

    public static string Read(string target)
    {
        IntPtr ptr;
        if (!CredRead(target, CRED_TYPE_GENERIC, 0, out ptr)) { return null; }
        try
        {
            CREDENTIAL cred = (CREDENTIAL)Marshal.PtrToStructure(ptr, typeof(CREDENTIAL));
            if (cred.CredentialBlobSize == 0) { return ""; }
            return Marshal.PtrToStringUni(cred.CredentialBlob, (int)cred.CredentialBlobSize / 2);
        }
        finally { CredFree(ptr); }
    }

    public static bool Delete(string target)
    {
        if (CredDelete(target, CRED_TYPE_GENERIC, 0)) { return true; }
        int code = Marshal.GetLastWin32Error();
        if (code == 1168) { return false; } // ERROR_NOT_FOUND
        throw new Win32Exception(code, "CredDelete 失败");
    }
}
'@
}

function Get-CredentialStatus {
    # 交给 Python 统一判断优先级（env / CredMan / User env），脚本只负责渲染。
    $env:PYTHONPATH = $RepoRoot
    $raw = & $PythonPath -m beacon.credential --status --json 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $raw) {
        throw "beacon.credential --status 调用失败（python=$PythonPath，repo=$RepoRoot）"
    }
    return ($raw | ConvertFrom-Json)
}

function Write-CredentialStatus($report) {
    Write-Output ("灯台值守凭据（脱敏：只报来源与长度）")
    foreach ($prop in $report.PSObject.Properties) {
        $item = $prop.Value
        if ($item.present) {
            Write-Output ("  [OK  ] {0,-26} 长度 {1,-4} 来源 {2}" -f $prop.Name, $item.length, $item.source)
        } else {
            Write-Output ("  [MISS] {0,-26} 未安装（目标名 {1}）" -f $prop.Name, $item.target)
        }
    }
}

function Read-Token([string]$label, [string]$envName) {
    $secure = Read-Host -Prompt ("请输入 {0}（{1}，输入不回显）" -f $label, $envName) -AsSecureString
    if ($null -eq $secure) { return '' }
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        $plain = [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
    if (-not $plain) { return '' }
    return $plain
}

$exitCode = 0
switch ($Action) {
    'Status' {
        $report = Get-CredentialStatus
        if ($Json) { $report | ConvertTo-Json -Depth 6 } else { Write-CredentialStatus $report }
    }
    'Install' {
        foreach ($name in $Names) {
            $spec = Resolve-Spec $name
            $existing = [BeaconCredNative]::Read($spec.Target)
            if ($existing -and -not $Force -and $Action -ne 'Rotate') {
                Write-Output ("[skip] {0} 已安装（长度 {1}）；需要覆盖请用 -Action Rotate" -f $spec.Env, $existing.Length)
                continue
            }
            $token = Read-Token $spec.Label $spec.Env
            if (-not $token) {
                Write-Output ("[skip] {0} 未输入，保持原状" -f $spec.Env)
                $exitCode = 1
                continue
            }
            [BeaconCredNative]::Write($spec.Target, $token)
            Write-Output ("[ok  ] {0} 已写入凭据管理器（长度 {1}）" -f $spec.Env, $token.Length)
            $token = $null
        }
        $report = Get-CredentialStatus
        Write-CredentialStatus $report
        foreach ($prop in $report.PSObject.Properties) {
            if (-not $prop.Value.present) { $exitCode = 1 }
        }
    }
    'Rotate' {
        # Rotate 与 Install 的唯一区别：默认覆盖已安装的凭据
        foreach ($name in $Names) {
            $spec = Resolve-Spec $name
            $token = Read-Token $spec.Label $spec.Env
            if (-not $token) {
                Write-Output ("[skip] {0} 未输入，保留旧值" -f $spec.Env)
                $exitCode = 1
                continue
            }
            [BeaconCredNative]::Write($spec.Target, $token)
            Write-Output ("[ok  ] {0} 已轮换（长度 {1}）" -f $spec.Env, $token.Length)
            $token = $null
        }
        $report = Get-CredentialStatus
        Write-CredentialStatus $report
        foreach ($prop in $report.PSObject.Properties) {
            if (-not $prop.Value.present) { $exitCode = 1 }
        }
    }
    'Remove' {
        foreach ($name in $Names) {
            $spec = Resolve-Spec $name
            $removed = [BeaconCredNative]::Delete($spec.Target)
            if ($removed) {
                Write-Output ("[ok  ] {0} 已删除" -f $spec.Env)
            } else {
                Write-Output ("[skip] {0} 本来就不存在" -f $spec.Env)
            }
        }
        # 删除后如果进程 env / 用户 env 还有值，如实提示（那是另一层来源）
        $report = Get-CredentialStatus
        Write-CredentialStatus $report
    }
}

exit $exitCode
