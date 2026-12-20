#requires -Version 5.1
<#
.SYNOPSIS
  灯台 Beacon · 凭据环境变量装载脚本（T-0978）。

.DESCRIPTION
  从现有凭据源读取并输出可 eval 的环境变量赋值语句（stdout）：
  - BEACON_LIGHTMEM_TOKEN <- 当前环境变量，否则 DSH lightmem MCP 配置里的 Bearer token
  - BEACON_HARNESS_TOKEN  <- 当前环境变量，否则 harness .env 的 HARNESS_TOKEN /
                             HARNESS_WEB_TOKEN，否则（-HarnessPid/自动探测）运行中
                             lightharness 进程的环境变量
  辅助变量（BEACON_LIGHTMEM_TENANT / USER、BEACON_HARNESS_URL / MODEL）仅在
  已有环境变量或显式参数提供时输出。

  安全：状态行只写 stderr（长度与来源，绝不含 token 值）；stdout 仅输出赋值语句
  供 `Invoke-Expression (& scripts/setup_env.ps1)` / `eval "$(...)"` 使用。
  不写任何文件。

.EXAMPLE
  Invoke-Expression (& scripts\setup_env.ps1)
  powershell -ExecutionPolicy Bypass -File scripts\setup_env.ps1 -Check
#>
[CmdletBinding()]
param(
    [string]$RepoRoot = '',
    [string]$DshConfigPath = '',
    [string[]]$HarnessEnvPaths = @(),
    [int]$HarnessPid = 0,
    [switch]$AutoDetectHarnessPid,
    [ValidateSet('ps1', 'sh')]
    [string]$Format = 'ps1',
    [string]$LightmemTenant = '',
    [string]$LightmemUser = '',
    [switch]$Check
)

$ErrorActionPreference = 'Stop'

if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent $PSScriptRoot }
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path

if (-not $DshConfigPath) {
    if ($env:BEACON_DSH_CONFIG) { $DshConfigPath = $env:BEACON_DSH_CONFIG }
    else { $DshConfigPath = Join-Path $env:USERPROFILE '.dsh\profiles\desktop\cordis.patch.yml' }
}

$parentDir = Split-Path -Parent $RepoRoot
if (-not $HarnessEnvPaths -or $HarnessEnvPaths.Count -eq 0) {
    $HarnessEnvPaths = @(
        (Join-Path $parentDir 'lightharness\.env'),
        (Join-Path $RepoRoot '.env')
    )
}

$script:StatusLines = New-Object System.Collections.ArrayList
function Write-Status([string]$text) {
    [void]$script:StatusLines.Add($text)
}

function Get-EnvFileValue([string]$path, [string[]]$keys) {
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    $lines = Get-Content -LiteralPath $path -Encoding UTF8 -ErrorAction SilentlyContinue
    foreach ($key in $keys) {
        $pattern = '^\s*(export\s+)?' + [regex]::Escape($key) + '\s*=\s*(.*)$'
        foreach ($line in $lines) {
            if ($line -match $pattern) {
                $val = $Matches[2].Trim()
                if (($val.StartsWith('"') -and $val.EndsWith('"') -and $val.Length -ge 2) -or
                    ($val.StartsWith("'") -and $val.EndsWith("'") -and $val.Length -ge 2)) {
                    $val = $val.Substring(1, $val.Length - 2)
                }
                if ($val) { return $val }
            }
        }
    }
    return $null
}

function Get-DshLightmemToken([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    $text = Get-Content -LiteralPath $path -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    if (-not $text) { return $null }
    $patterns = @(
        "id:\s*mcp-lightmem[\s\S]{0,1200}?Authorization:\s*'?`"?Bearer\s+([A-Za-z0-9_\-\.]+)",
        "mcp-lightmem[\s\S]{0,1200}?Bearer\s+([A-Za-z0-9_\-\.]+)"
    )
    foreach ($p in $patterns) {
        $m = [regex]::Match($text, $p, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
        if ($m.Success) { return $m.Groups[1].Value }
    }
    return $null
}

function Get-FileSourceLabel([string]$path) {
    return "file:$path"
}

function Find-HarnessPids {
    $result = @()
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name like '%python%'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -match 'examples[\\/].*\.light' }
        foreach ($p in @($procs)) { $result += [int]$p.ProcessId }
    } catch { }
    return $result
}

if (($HarnessPid -gt 0) -or $AutoDetectHarnessPid) {
if (-not ('BeaconProcEnv' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class BeaconProcEnv
{
    [StructLayout(LayoutKind.Sequential)]
    private struct PBI
    {
        public IntPtr ExitStatus;
        public IntPtr PebBaseAddress;
        public IntPtr AffinityMask;
        public IntPtr BasePriority;
        public IntPtr Pid;
        public IntPtr ParentPid;
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr OpenProcess(uint access, bool inherit, int pid);

    [DllImport("ntdll.dll")]
    private static extern int NtQueryInformationProcess(IntPtr h, int cls, ref PBI pbi, int len, out IntPtr ret);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool ReadProcessMemory(IntPtr h, IntPtr addr, byte[] buf, int size, out IntPtr read);

    [DllImport("kernel32.dll")]
    private static extern bool CloseHandle(IntPtr h);

    private static byte[] ReadBytes(IntPtr h, long addr, int size)
    {
        byte[] buf = new byte[size];
        IntPtr got;
        if (!ReadProcessMemory(h, new IntPtr(addr), buf, size, out got)) return null;
        if (got.ToInt64() < size) { byte[] part = new byte[got.ToInt64()]; Array.Copy(buf, part, part.Length); return part; }
        return buf;
    }

    public static string GetEnv(int pid, string key)
    {
        IntPtr h = OpenProcess(0x0410, false, pid);
        if (h == IntPtr.Zero) return "";
        try
        {
            PBI pbi = new PBI();
            IntPtr ret;
            if (NtQueryInformationProcess(h, 0, ref pbi, Marshal.SizeOf(typeof(PBI)), out ret) != 0) return "";
            byte[] peb = ReadBytes(h, pbi.PebBaseAddress.ToInt64(), 0x30);
            if (peb == null || peb.Length < 0x28) return "";
            long pp = BitConverter.ToInt64(peb, 0x20);
            byte[] ppb = ReadBytes(h, pp, 0x90);
            if (ppb == null || ppb.Length < 0x88) return "";
            long envPtr = BitConverter.ToInt64(ppb, 0x80);
            if (envPtr == 0) return "";
            byte[] data = new byte[0];
            for (int off = 0; off < 262144; off += 4096)
            {
                byte[] chunk = ReadBytes(h, envPtr + off, 4096);
                if (chunk == null) break;
                byte[] merged = new byte[data.Length + chunk.Length];
                Buffer.BlockCopy(data, 0, merged, 0, data.Length);
                Buffer.BlockCopy(chunk, 0, merged, data.Length, chunk.Length);
                data = merged;
                if (chunk.Length == 4096)
                {
                    bool end = true;
                    for (int i = chunk.Length - 4; i < chunk.Length; i++) if (chunk[i] != 0) { end = false; break; }
                    if (end) break;
                }
                else break;
            }
            string text = Encoding.Unicode.GetString(data);
            foreach (string item in text.Split('\0'))
            {
                if (item.StartsWith(key + "=", StringComparison.OrdinalIgnoreCase))
                    return item.Substring(key.Length + 1);
            }
            return "";
        }
        finally { CloseHandle(h); }
    }
}
'@
}
}

function Get-ProcessEnvValue([int]$procId, [string[]]$keys) {
    if ($procId -le 0) { return $null }
    foreach ($k in $keys) {
        try {
            $val = [BeaconProcEnv]::GetEnv($procId, $k)
            if ($val) { return $val }
        } catch { }
    }
    return $null
}

# ---- 解析 BEACON_LIGHTMEM_TOKEN -----------------------------------------
$lightmemToken = ''
$lightmemSource = ''
if ($env:BEACON_LIGHTMEM_TOKEN) {
    $lightmemToken = $env:BEACON_LIGHTMEM_TOKEN
    $lightmemSource = 'env'
} else {
    $found = Get-DshLightmemToken $DshConfigPath
    if ($found) {
        $lightmemToken = $found
        $lightmemSource = "dsh-config:$DshConfigPath"
    }
}

# ---- 解析 BEACON_HARNESS_TOKEN ------------------------------------------
$harnessToken = ''
$harnessSource = ''
if ($env:BEACON_HARNESS_TOKEN) {
    $harnessToken = $env:BEACON_HARNESS_TOKEN
    $harnessSource = 'env'
} else {
    foreach ($envPath in $HarnessEnvPaths) {
        $found = Get-EnvFileValue $envPath @('HARNESS_TOKEN', 'HARNESS_WEB_TOKEN')
        if ($found) {
            $harnessToken = $found
            $harnessSource = "harness-env:$envPath"
            break
        }
    }
    if (-not $harnessToken) {
        $pidsToUse = @()
        if ($HarnessPid -gt 0) { $pidsToUse = @($HarnessPid) }
        elseif ($AutoDetectHarnessPid) { $pidsToUse = Find-HarnessPids }
        foreach ($candidatePid in $pidsToUse) {
            $found = Get-ProcessEnvValue $candidatePid @('HARNESS_TOKEN', 'HARNESS_WEB_TOKEN')
            if ($found) {
                $harnessToken = $found
                $harnessSource = "process-env:$candidatePid"
                break
            }
        }
    }
}

# ---- 组装环境变量赋值（不改变调用方本进程也输出给 eval） -----------------
$vars = New-Object System.Collections.Specialized.OrderedDictionary
if ($lightmemToken) { $vars['BEACON_LIGHTMEM_TOKEN'] = $lightmemToken }
if ($harnessToken) { $vars['BEACON_HARNESS_TOKEN'] = $harnessToken }
$tenantVal = if ($LightmemTenant) { $LightmemTenant } else { $env:BEACON_LIGHTMEM_TENANT }
if ($tenantVal) { $vars['BEACON_LIGHTMEM_TENANT'] = $tenantVal }
$userVal = if ($LightmemUser) { $LightmemUser } else { $env:BEACON_LIGHTMEM_USER }
if ($userVal) { $vars['BEACON_LIGHTMEM_USER'] = $userVal }
if ($env:BEACON_HARNESS_URL) { $vars['BEACON_HARNESS_URL'] = $env:BEACON_HARNESS_URL }
if ($env:BEACON_HARNESS_MODEL) { $vars['BEACON_HARNESS_MODEL'] = $env:BEACON_HARNESS_MODEL }

if ($lightmemToken) {
    Write-Status ("[setup_env] BEACON_LIGHTMEM_TOKEN: 已配置（长度 {0}，来源 {1}）" -f $lightmemToken.Length, $lightmemSource)
} else {
    Write-Status ("[setup_env] BEACON_LIGHTMEM_TOKEN: 缺失（已检查 env 与 {0}）" -f $DshConfigPath)
}
if ($harnessToken) {
    Write-Status ("[setup_env] BEACON_HARNESS_TOKEN: 已配置（长度 {0}，来源 {1}）" -f $harnessToken.Length, $harnessSource)
} else {
    Write-Status ("[setup_env] BEACON_HARNESS_TOKEN: 缺失（已检查 env / {0} / 运行中 lightharness 进程）" -f ($HarnessEnvPaths -join ', '))
}
foreach ($key in $vars.Keys) {
    if ($key -notin @('BEACON_LIGHTMEM_TOKEN', 'BEACON_HARNESS_TOKEN')) {
        Write-Status ("[setup_env] {0}: 已输出（长度 {1}）" -f $key, ([string]$vars[$key]).Length)
    }
}
foreach ($line in $script:StatusLines) { [Console]::Error.WriteLine($line) }

$missing = $false
if (-not $lightmemToken) { $missing = $true }
if (-not $harnessToken) { $missing = $true }

if (-not $Check) {
    foreach ($key in $vars.Keys) {
        $val = [string]$vars[$key]
        $escaped = $val.Replace("'", "''")
        if ($Format -eq 'sh') {
            $escapedSh = $val.Replace("'", "'\''")
            Write-Output ("export {0}='{1}'" -f $key, $escapedSh)
        } else {
            Write-Output ("`$env:{0} = '{1}'" -f $key, $escaped)
        }
    }
}
if ($missing) { exit 1 }
exit 0