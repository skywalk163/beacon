#requires -Version 5.1
<#
.SYNOPSIS
  灯台 Beacon · Windows 计划任务配置脚本（T-0980）。

.DESCRIPTION
  注册/卸载/查询/导出/立即运行 Beacon 夜间值守计划任务。
  - Register   ：注册每日定时任务（默认 22:00），任务动作调用本脚本 -Action RunNow
  - Unregister ：卸载任务
  - Status     ：查询任务状态与上次/下次运行时间
  - Export     ：导出任务 XML（Task Scheduler 原生格式）
  - RunNow     ：加载环境凭据后执行 `python -m beacon.cli run-night`，失败发告警

  凭据不写进任务参数/XML：RunNow 先由 scripts/setup_env.ps1 从 DSH 配置与
  lightharness 进程环境/.env 做文件级兜底，再由 beacon.credential 从 Windows
  凭据管理器（值守级，T-1018）补齐；两者都只进当前进程环境，不落盘。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Register
  powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Status
  powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Export -ExportPath reports\scheduler_task.xml
  powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Unregister
#>
[CmdletBinding()]
param(
    [ValidateSet('Register', 'Unregister', 'Status', 'Export', 'RunNow')]
    [string]$Action = 'Status',
    [string]$TaskName = 'BeaconNightly',
    [string]$At = '22:00',
    [string]$RepoRoot = '',
    [string]$ConfigPath = '',
    [string]$PythonPath = '',
    [string]$LogPath = '',
    [string]$ExportPath = '',
    [string]$SetupEnvScript = '',
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent $PSScriptRoot }
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path

if (-not $ConfigPath) {
    if ($env:BEACON_CONFIG) { $ConfigPath = $env:BEACON_CONFIG }
    else { $ConfigPath = Join-Path $RepoRoot 'config\beacon.yaml' }
}
if (-not $PythonPath) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $PythonPath = $cmd.Source } else { $PythonPath = 'python' }
}
if (-not $LogPath) { $LogPath = Join-Path $RepoRoot 'reports\scheduler.log' }
if (-not $SetupEnvScript) {
    $SetupEnvScript = Join-Path $RepoRoot 'scripts\setup_env.ps1'
}

function Get-BeaconTask {
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}

switch ($Action) {
    'RunNow' {
        Set-Location -LiteralPath $RepoRoot
        if ($ConfigPath) { $env:BEACON_CONFIG = $ConfigPath }
        if (Test-Path -LiteralPath $SetupEnvScript) {
            # 文件级兜底（旧装机方式）：从 DSH 配置 / harness .env 读取
            $assignments = & $SetupEnvScript -RepoRoot $RepoRoot -AutoDetectHarnessPid 2>$null
            if ($assignments) {
                Invoke-Expression ($assignments -join "`n")
            }
        }
        $logDir = Split-Path -Parent $LogPath
        if ($logDir -and -not (Test-Path -LiteralPath $logDir)) {
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
        }
        $stamp = (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK')
        Add-Content -LiteralPath $LogPath -Encoding UTF8 `
            -Value ("[{0}] beacon run-night 启动 (RepoRoot={1})" -f $stamp, $RepoRoot)
        # T-1018：值守级凭据自检。计划任务拉起的是全新进程，这里不依赖任何
        # 手工 export；缺凭据就立刻失败并发 critical 告警，别带着空 token 跑一夜。
        & $PythonPath -m beacon.credential --status --json *>> $LogPath
        & $PythonPath -m beacon.credential --require *>> $LogPath
        if ($LASTEXITCODE -ne 0) {
            Add-Content -LiteralPath $LogPath -Encoding UTF8 `
                -Value ("[{0}] credential.require 失败（exit {1}）" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $LASTEXITCODE)
            & $PythonPath -m beacon.alert --level critical `
                --title 'beacon 值守凭据缺失，夜跑拒绝启动' `
                --message 'credential.require 失败：先跑 scripts/install_credentials.ps1 -Action Status 查看脱敏来源' `
                --log-file (Join-Path $RepoRoot 'beacon.log') *>> $LogPath
            exit $LASTEXITCODE
        }
        & $PythonPath -m beacon.cli run-night *>> $LogPath
        $code = $LASTEXITCODE
        Add-Content -LiteralPath $LogPath -Encoding UTF8 `
            -Value ("[{0}] beacon run-night 退出 code={1}" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $code)
        if ($code -ne 0) {
            & $PythonPath -m beacon.alert --level error `
                --title 'beacon run-night 失败' `
                --message ("exit code " + $code) `
                --log-file (Join-Path $RepoRoot 'beacon.log') *>> $LogPath
        }
        exit $code
    }
    'Register' {
        $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        if (-not (Test-Path -LiteralPath $psExe)) { $psExe = 'powershell.exe' }
        $argStr = ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" -Action RunNow -RepoRoot "{1}" -ConfigPath "{2}" -PythonPath "{3}" -LogPath "{4}"' -f $PSCommandPath, $RepoRoot, $ConfigPath, $PythonPath, $LogPath)
        $actionObj = New-ScheduledTaskAction -Execute $psExe -Argument $argStr -WorkingDirectory $RepoRoot
        $trigger = New-ScheduledTaskTrigger -Daily -At $At
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 12)
        $principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
        if ($DryRun) {
            Write-Output ("[dry-run] TaskName={0} At={1} Execute={2}" -f $TaskName, $At, $psExe)
            Write-Output ("[dry-run] Arguments={0}" -f $argStr)
            exit 0
        }
        Register-ScheduledTask -TaskName $TaskName -Action $actionObj -Trigger $trigger -Settings $settings -Principal $principal -Description ('灯台 Beacon 夜间值守：每日 {0} 运行 beacon run-night' -f $At) -Force | Out-Null
        $task = Get-BeaconTask
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Output ("已注册计划任务 {0}：每日 {1}，状态={2}，下次运行={3}" -f $TaskName, $At, $task.State, $info.NextRunTime)
        if ($ExportPath) {
            Export-ScheduledTask -TaskName $TaskName | Out-File -LiteralPath $ExportPath -Encoding UTF8
            Write-Output ("已导出任务 XML：{0}" -f $ExportPath)
        }
        exit 0
    }
    'Unregister' {
        $task = Get-BeaconTask
        if (-not $task) {
            Write-Output ("计划任务 {0} 不存在，无需卸载" -f $TaskName)
            exit 0
        }
        if ($DryRun) {
            Write-Output ("[dry-run] 将卸载计划任务 {0}" -f $TaskName)
            exit 0
        }
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output ("已卸载计划任务 {0}" -f $TaskName)
        exit 0
    }
    'Status' {
        $task = Get-BeaconTask
        if (-not $task) {
            Write-Output ("计划任务 {0} 未注册" -f $TaskName)
            exit 1
        }
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Output ("计划任务 {0}：状态={1}，上次运行={2} (结果 {3})，下次运行={4}" -f $TaskName, $task.State, $info.LastRunTime, $info.LastTaskResult, $info.NextRunTime)
        exit 0
    }
    'Export' {
        $task = Get-BeaconTask
        if (-not $task) {
            Write-Error ("计划任务 {0} 未注册，无法导出" -f $TaskName)
            exit 1
        }
        if (-not $ExportPath) {
            $ExportPath = Join-Path $RepoRoot 'reports\scheduler_task.xml'
        }
        $dir = Split-Path -Parent $ExportPath
        if ($dir -and -not (Test-Path -LiteralPath $dir)) {
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
        }
        Export-ScheduledTask -TaskName $TaskName | Out-File -LiteralPath $ExportPath -Encoding UTF8
        Write-Output ("已导出任务 XML：{0}" -f $ExportPath)
        exit 0
    }
}