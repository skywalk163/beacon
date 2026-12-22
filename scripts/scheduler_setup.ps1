#requires -Version 5.1
<#
.SYNOPSIS
  灯台 Beacon · Windows 计划任务配置脚本（T-0980）。

.DESCRIPTION
  注册/卸载/查询/导出/立即运行 Beacon 夜间值守计划任务。
  - Register   ：注册每日定时任务（默认 22:00），任务动作调用本脚本 -Action RunNow；
                 把生效的 LLM 模型名（非密钥）写入启动参数 -LlmModel（T-1027）
  - Unregister ：卸载任务
  - Status     ：查询任务状态、上次/下次运行时间与当前生效的 LLM 网关模型（脱敏）
  - Export     ：导出任务 XML（Task Scheduler 原生格式）
  - RunNow     ：加载环境凭据后经 POSIX sh 执行 scripts\run_night.sh 完整链路
                 （preflight → run-night → 归档 → verify_night_run + verify_nogateway），
                 失败/验收未通过发告警；无 sh 时才回退裸 CLI run-night（T-1047）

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
    [string]$LlmModel = '',
    [string]$DataRoot = '',
    [string]$ShPath = '',
    [string]$RunMode = '',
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

function Get-BeaconConfigValue {
    # 极简读取 yaml 顶层标量（与 beacon/config.py 的 _parse_yaml 同口径）；
    # 只用于 llm_url / llm_model / llm_key_file 这类非密钥配置。
    param([string]$Key)
    if (-not $ConfigPath -or -not (Test-Path -LiteralPath $ConfigPath)) { return '' }
    $pattern = '^\s*' + [regex]::Escape($Key) + '\s*:\s*(.*)$'
    foreach ($line in Get-Content -LiteralPath $ConfigPath -ErrorAction SilentlyContinue) {
        if ($line -match $pattern) {
            $value = $Matches[1].Trim()
            if ($value -match '^"(.*)"') { return $Matches[1] }
            if ($value -match "^'(.*)'") { return $Matches[1] }
            return ($value -split '\s+#')[0].Trim()
        }
    }
    return ''
}

function Resolve-BeaconLlmModel {
    # T-1027：LLM 模型解析——进程 env 优先，其次 -LlmModel 参数，其次 config yaml。
    if ($env:BEACON_LLM_MODEL) { return $env:BEACON_LLM_MODEL.Trim() }
    if ($LlmModel) { return $LlmModel.Trim() }
    return (Get-BeaconConfigValue 'llm_model')
}

function Get-BeaconLlmKeyState {
    # 只报告密钥是否可读/已配置，绝不读取或回显密钥内容（脱敏）。
    if ($env:BEACON_LLM_KEY) { return '环境变量已配置' }
    $keyFile = $env:BEACON_LLM_KEY_FILE
    if (-not $keyFile) { $keyFile = Get-BeaconConfigValue 'llm_key_file' }
    if (-not $keyFile) { return '未配置' }
    $expanded = $keyFile
    if ($expanded -eq '~' -or $expanded.StartsWith('~/') -or $expanded.StartsWith('~\')) {
        $expanded = Join-Path $HOME $expanded.Substring(2)
    }
    if (Test-Path -LiteralPath $expanded) { return '密钥文件可读' }
    return '密钥文件缺失'
}

function Test-BeaconGatewayFallback {
    # T-1039：网关兜底可用性判定——有 llm_model 即视为兜底可用
    # （T-1038 已把 yaml 的 llm_model 映射进 env，Resolve 可见）。
    # 只看模型名是否解析到，不读取也不回显密钥内容。
    return [bool](Resolve-BeaconLlmModel)
}

function Get-BeaconCredentialRequireArgs {
    # T-1039：按值守模式裁剪 credential.require 的必需凭据。
    # - 网关兜底可用（有 llm_model）：只要求 lightmem_token（收口强步骤必须）；
    #   harness_token 非必需——零 harness token 是网关兜底的合法形态，不拦。
    # - 直连模式（无 llm_model）：要求 lightmem_token + harness_token（默认）。
    # fail-closed：既无 llm_model（兜底）又无 harness_token 时仍走双凭据 require，
    # 缺 harness_token 会被拦下并告警，不会裸跑。
    if (Test-BeaconGatewayFallback) {
        return @('--require', '--names', 'lightmem_token')
    }
    return @('--require')
}

function ConvertTo-BeaconShPath {
    # Git Bash / POSIX sh 对 Windows 反斜杠路径敏感：统一成正斜杠（G:/...）。
    param([string]$PathValue)
    if (-not $PathValue) { return '' }
    return ($PathValue -replace '\\', '/')
}

function Resolve-BeaconDataRoot {
    # T-1047：run_night.sh 需要明确的数据根（goals/drafts/state/reports/evidence）。
    # 优先级：-DataRoot 参数 > 进程 env BEACON_DATA_ROOT >
    #         配置文件所在目录（其下有 goals/，即值守数据根布局）>
    #         配置 yaml goals_dir 的父目录 > RepoRoot（默认同根部署）。
    if ($DataRoot) { return (Resolve-Path -LiteralPath $DataRoot).Path }
    if ($env:BEACON_DATA_ROOT) { return $env:BEACON_DATA_ROOT }
    if ($ConfigPath -and (Test-Path -LiteralPath $ConfigPath)) {
        $cfgDir = Split-Path -Parent $ConfigPath
        if ($cfgDir -and (Test-Path -LiteralPath (Join-Path $cfgDir 'goals'))) {
            return $cfgDir
        }
    }
    $goalsDir = Get-BeaconConfigValue 'goals_dir'
    if ($goalsDir -and [System.IO.Path]::IsPathRooted($goalsDir)) {
        return (Split-Path -Parent $goalsDir)
    }
    return $RepoRoot
}

function Resolve-BeaconShell {
    # T-1047：优先真实 Git for Windows sh.exe，其次 PATH 上的 sh.exe / sh。
    param([string]$ExplicitPath)
    if ($ExplicitPath) { return $ExplicitPath }
    $candidates = @()
    if ($env:ProgramFiles) {
        $candidates += (Join-Path $env:ProgramFiles 'Git\bin\sh.exe')
        $candidates += (Join-Path $env:ProgramFiles 'Git\usr\bin\sh.exe')
    }
    if (${env:ProgramFiles(x86)}) {
        $candidates += (Join-Path ${env:ProgramFiles(x86)} 'Git\bin\sh.exe')
        $candidates += (Join-Path ${env:ProgramFiles(x86)} 'Git\usr\bin\sh.exe')
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    $shExe = Get-Command sh.exe -ErrorAction SilentlyContinue
    if ($shExe) { return $shExe.Source }
    $shCmd = Get-Command sh -ErrorAction SilentlyContinue
    if ($shCmd) { return $shCmd.Source }
    return ''
}

switch ($Action) {
    'RunNow' {
        Set-Location -LiteralPath $RepoRoot
        # T-1047：外部命令（python/sh）往 stderr 写日志时，PS 5.1 在
        # ErrorActionPreference=Stop 下会把原生命令 stderr 当终止错误，
        # 导致脚本在 run-night 之后直接崩掉（历史 LastTaskResult=1）。
        # RunNow 内部全部改用 Continue，退出码一律由 $LASTEXITCODE 显式判定。
        $ErrorActionPreference = 'Continue'
        # 计划任务新进程默认控制台编码是 GBK：hive 状态 JSON 含 Unicode 减号等
        # 字符时子进程 print 会 UnicodeEncodeError（preflight hive 探针假红）。
        # 强制子进程 UTF-8，不依赖交互会话的 PYTHONUTF8（T-1047 真触发发现）。
        $env:PYTHONUTF8 = '1'
        $env:PYTHONIOENCODING = 'utf-8'
        # T-1047：closer 写 lightmem 记录要求 tenant/user 非空（不静默用空值）；
        # 计划任务新进程没有交互会话里的环境变量。未显式配置时按部署约定
        # 回落：tenant=仓库目录名（beacon）、user=当前 Windows 账号。
        if (-not $env:BEACON_LIGHTMEM_TENANT) {
            $tenantDefault = Split-Path -Leaf $RepoRoot
            if ($tenantDefault) { $env:BEACON_LIGHTMEM_TENANT = $tenantDefault }
        }
        if (-not $env:BEACON_LIGHTMEM_USER) {
            $userDefault = if ($env:USERNAME) { $env:USERNAME } elseif ($env:USER) { $env:USER } else { 'operator' }
            $env:BEACON_LIGHTMEM_USER = $userDefault
        }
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
        # T-1027：LLM 网关兜底配置落位。env 优先，缺失时从 config yaml 的
        # llm_url / llm_model / llm_key_file 映射到 BEACON_LLM_*；只传路径与
        # 模型名，不读取也不写进日志/任务 XML 的密钥内容。BEACON_LLM_MODEL
        # 必须显式设置（llm_client 的 opt-in 语义），未配置则兜底不启用。
        $resolvedModel = Resolve-BeaconLlmModel
        if (-not $env:BEACON_LLM_MODEL -and $resolvedModel) { $env:BEACON_LLM_MODEL = $resolvedModel }
        if (-not $env:BEACON_LLM_URL) {
            $cfgLlmUrl = Get-BeaconConfigValue 'llm_url'
            if ($cfgLlmUrl) { $env:BEACON_LLM_URL = $cfgLlmUrl }
        }
        if (-not $env:BEACON_LLM_KEY_FILE) {
            $cfgKeyFile = Get-BeaconConfigValue 'llm_key_file'
            if ($cfgKeyFile) { $env:BEACON_LLM_KEY_FILE = $cfgKeyFile }
        }
        $llmModelShown = if ($env:BEACON_LLM_MODEL) { $env:BEACON_LLM_MODEL } else { '未配置（兜底未启用）' }
        $llmKeyState = Get-BeaconLlmKeyState
        Add-Content -LiteralPath $LogPath -Encoding UTF8 `
            -Value ("[{0}] LLM 网关兜底：model={1}，key={2}" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $llmModelShown, $llmKeyState)
        # T-1018/T-1039：值守级凭据自检。计划任务拉起的是全新进程，这里不依赖
        # 任何手工 export；缺凭据就立刻失败并发 critical 告警，别带着空 token 跑一夜。
        # T-1039：按兜底模式裁剪凭据要求——网关兜底（有 llm_model）只要求
        # lightmem_token，零 harness_token 放行；直连/无兜底仍要求双凭据（fail-closed）。
        $credRequireArgs = Get-BeaconCredentialRequireArgs
        $credRequireMode = if (Test-BeaconGatewayFallback) { '网关兜底（仅 lightmem_token）' } else { '直连（lightmem_token + harness_token）' }
        Add-Content -LiteralPath $LogPath -Encoding UTF8 `
            -Value ("[{0}] credential.require 模式：{1}" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $credRequireMode)
        & $PythonPath -m beacon.credential --status --json *>> $LogPath
        & $PythonPath -m beacon.credential @credRequireArgs *>> $LogPath
        if ($LASTEXITCODE -ne 0) {
            Add-Content -LiteralPath $LogPath -Encoding UTF8 `
                -Value ("[{0}] credential.require 失败（exit {1}，模式={2}）" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $LASTEXITCODE, $credRequireMode)
            & $PythonPath -m beacon.alert --level critical `
                --title 'beacon 值守凭据缺失，夜跑拒绝启动' `
                --message 'credential.require 失败：先跑 scripts/install_credentials.ps1 -Action Status 查看脱敏来源' `
                --log-file (Join-Path $RepoRoot 'beacon.log') *>> $LogPath
            exit $LASTEXITCODE
        }
        # T-1047：RunNow 走 scripts/run_night.sh 完整链路（preflight → run-night →
        # 归档产物 → verify_night_run + verify_nogateway），不再是裸 CLI 一轮。
        # 产物落 <DataRoot>/reports/night-<date>/；退出码语义：
        #   0=夜跑+验收通过；20=夜跑成功但验收未通过；21=夜跑成功但验收不可得；
        #   其余=夜跑/preflight/凭据失败的原退出码。
        # T-1166：配置指向 mock 网关（llm_url 含 18099）时改走自包含脚本
        # scripts/run_night_with_mock.py（同进程起 mock → run_night.sh → 退出清理）；
        # 真网关仍严格走原 run_night.sh 路径，不引入 mock。
        $resolvedDataRoot = Resolve-BeaconDataRoot
        $runNightScript = Join-Path $RepoRoot 'scripts\run_night.sh'
        $runNightWithMockScript = Join-Path $RepoRoot 'scripts\run_night_with_mock.py'
        $modeLlmUrl = Get-BeaconConfigValue 'llm_url'
        if (-not $modeLlmUrl -and $env:BEACON_LLM_URL) { $modeLlmUrl = $env:BEACON_LLM_URL }
        $isMockGateway = [bool]($modeLlmUrl -and ($modeLlmUrl -match '18099'))
        # T-1188：无新卡夜不再误报 rc=20——RunNow 统一注入 BEACON_RUN_MODE
        # （-RunMode 参数 > 进程 env BEACON_RUN_MODE > 默认 cycle）。cycle 仅放宽
        # verify 的无新卡夜晨报门禁；显式 -RunMode night 可恢复严格夜跑口径。
        # 取值只允许 cycle|night，非法值回落 night 并留日志（不静默传垃圾）。
        $resolvedRunMode = if ($RunMode) { $RunMode } elseif ($env:BEACON_RUN_MODE) { $env:BEACON_RUN_MODE } else { 'cycle' }
        $resolvedRunMode = $resolvedRunMode.Trim().ToLowerInvariant()
        if ($resolvedRunMode -notin @('cycle', 'night')) {
            Add-Content -LiteralPath $LogPath -Encoding UTF8 `
                -Value ("[{0}] BEACON_RUN_MODE 非法取值 '{1}'，回落 night" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $resolvedRunMode)
            $resolvedRunMode = 'night'
        }
        $shRun = Resolve-BeaconShell -ExplicitPath $ShPath
        if ($isMockGateway) {
            $env:BEACON_CODE_ROOT = ConvertTo-BeaconShPath $RepoRoot
            $env:BEACON_DATA_ROOT = ConvertTo-BeaconShPath $resolvedDataRoot
            if ($ConfigPath) { $env:BEACON_CONFIG = ConvertTo-BeaconShPath $ConfigPath }
            $env:BEACON_PYTHON = ConvertTo-BeaconShPath $PythonPath
            $env:BEACON_RUN_DATE = (Get-Date).ToString('yyyy-MM-dd')
            $env:BEACON_VERIFY = '1'
            $env:BEACON_RUN_MODE = $resolvedRunMode
            Add-Content -LiteralPath $LogPath -Encoding UTF8 `
                -Value ("[{0}] mock 网关联调模式（llm_url 含 18099）：python={1} script={2} data={3} run_mode={4}" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $PythonPath, $runNightWithMockScript, $resolvedDataRoot, $resolvedRunMode)
            & $PythonPath $runNightWithMockScript *>> $LogPath
            $code = $LASTEXITCODE
        } elseif ($shRun -and (Test-Path -LiteralPath $runNightScript)) {
            $env:BEACON_CODE_ROOT = ConvertTo-BeaconShPath $RepoRoot
            $env:BEACON_DATA_ROOT = ConvertTo-BeaconShPath $resolvedDataRoot
            if ($ConfigPath) { $env:BEACON_CONFIG = ConvertTo-BeaconShPath $ConfigPath }
            $env:BEACON_PYTHON = ConvertTo-BeaconShPath $PythonPath
            $env:BEACON_RUN_DATE = (Get-Date).ToString('yyyy-MM-dd')
            $env:BEACON_VERIFY = '1'
            $env:BEACON_RUN_MODE = $resolvedRunMode
            Add-Content -LiteralPath $LogPath -Encoding UTF8 `
                -Value ("[{0}] run_night.sh 完整链路：sh={1} script={2} data={3} run_mode={4}" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $shRun, $runNightScript, $resolvedDataRoot, $resolvedRunMode)
            & $shRun (ConvertTo-BeaconShPath $runNightScript) *>> $LogPath
            $code = $LASTEXITCODE
        } else {
            Add-Content -LiteralPath $LogPath -Encoding UTF8 `
                -Value ("[{0}] 未找到 POSIX sh 或 run_night.sh，回退裸 CLI run-night（无归档/verify，run_mode={1}）" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $resolvedRunMode)
            $env:BEACON_RUN_MODE = $resolvedRunMode
            & $PythonPath -m beacon.cli run-night *>> $LogPath
            $code = $LASTEXITCODE
        }
        Add-Content -LiteralPath $LogPath -Encoding UTF8 `
            -Value ("[{0}] beacon run-night 退出 code={1}" -f (Get-Date).ToString('yyyy-MM-ddTHH:mm:ssK'), $code)
        if ($code -ne 0) {
            $failTitle = 'beacon run-night 失败'
            $failMessage = ("exit code " + $code)
            if ($code -eq 20) {
                $failTitle = 'beacon 夜跑成功但验收未通过'
                $failMessage = 'run_night.sh exit code 20（夜跑成功，verify 未通过）'
            } elseif ($code -eq 21) {
                $failTitle = 'beacon 夜跑成功但验收不可得'
                $failMessage = 'run_night.sh exit code 21（夜跑成功，验收证据缺失未执行）'
            }
            & $PythonPath -m beacon.alert --level error `
                --title $failTitle `
                --message $failMessage `
                --log-file (Join-Path $RepoRoot 'beacon.log') *>> $LogPath
        }
        exit $code
    }
    'Register' {
        $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        if (-not (Test-Path -LiteralPath $psExe)) { $psExe = 'powershell.exe' }
        $argStr = ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" -Action RunNow -RepoRoot "{1}" -ConfigPath "{2}" -PythonPath "{3}" -LogPath "{4}"' -f $PSCommandPath, $RepoRoot, $ConfigPath, $PythonPath, $LogPath)
        # T-1027：LLM 模型名（非密钥）随任务启动参数注入，保证定时器拉起的
        # 新进程能拿到 BEACON_LLM_MODEL；密钥只传文件路径，不进任务 XML。
        $resolvedModel = Resolve-BeaconLlmModel
        if ($resolvedModel) {
            $argStr += (' -LlmModel "{0}"' -f $resolvedModel)
        }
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
        $llmModelShown = if ($resolvedModel) { $resolvedModel } else { '未配置（兜底未启用）' }
        Write-Output ("LLM 网关兜底：模型={0}，key={1}" -f $llmModelShown, (Get-BeaconLlmKeyState))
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
        $effectiveModel = Resolve-BeaconLlmModel
        $modelSource = if ($env:BEACON_LLM_MODEL) { '进程环境 BEACON_LLM_MODEL' } elseif ($effectiveModel) { '配置 yaml llm_model' } else { '未配置' }
        $modelShown = if ($effectiveModel) { $effectiveModel } else { '未配置（兜底未启用）' }
        $llmStatusLine = ("LLM 网关兜底：模型={0}（来源={1}），key={2}" -f $modelShown, $modelSource, (Get-BeaconLlmKeyState))
        if (-not $task) {
            Write-Output ("计划任务 {0} 未注册" -f $TaskName)
            Write-Output $llmStatusLine
            exit 1
        }
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Output ("计划任务 {0}：状态={1}，上次运行={2} (结果 {3})，下次运行={4}" -f $TaskName, $task.State, $info.LastRunTime, $info.LastTaskResult, $info.NextRunTime)
        Write-Output $llmStatusLine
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