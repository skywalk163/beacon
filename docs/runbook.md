# 灯台 Beacon 运维 Runbook

> 面向值守人的操作手册：凭据装载 → 预检 5/5 → 审批 → 夜跑 → 告警 → 晨报。
> 约定：所有 token/密钥只走环境变量，不进仓、不进日志、不进计划任务 XML。

## 1. 凭据配置与预检 5/5

### 1.1 凭据来源

| 环境变量 | 用途 | 凭据源（按优先级） |
|---|---|---|
| `BEACON_LIGHTMEM_TOKEN` | lightmem 写入记忆（`Authorization: Bearer`） | 已有环境变量 → DSH lightmem MCP 配置（默认 `%USERPROFILE%\.dsh\profiles\desktop\cordis.patch.yml`，`id: mcp-lightmem` 段里的 `Bearer` token） |
| `BEACON_HARNESS_TOKEN` | lightharness 会话（`X-Auth-Token`） | 已有环境变量 → harness `.env` 的 `HARNESS_TOKEN`/`HARNESS_WEB_TOKEN` → 运行中 lightharness 进程环境（`-AutoDetectHarnessPid`） |
| `BEACON_LIGHTMEM_TENANT` / `BEACON_LIGHTMEM_USER` | 收口写记忆的 tenant/user 作用域 | 显式参数或已有环境变量 |
| `BEACON_HARNESS_URL` / `BEACON_HARNESS_MODEL` | lightharness 地址与模型 | 已有环境变量或 `config/beacon.yaml` |

### 1.2 装载凭据（不落盘、不回显 token）

PowerShell（推荐，stdout 是赋值语句，stderr 是长度与来源状态）：

```powershell
cd G:\dswork\duan-light-merge\beacon
$assign = & .\scripts\setup_env.ps1 -AutoDetectHarnessPid `
          -LightmemTenant beacon -LightmemUser skywalk 2>$null
Invoke-Expression ($assign -join "`n")
```

Bash（WSL/Linux 侧读取同样的 DSH 配置/harness .env）：

```sh
eval "$(powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/setup_env.ps1 -Format sh -AutoDetectHarnessPid)"
```

只检查不赋值：`powershell -ExecutionPolicy Bypass -File scripts\setup_env.ps1 -Check`
（stderr 打印「已配置（长度 N，来源 …）」或「缺失」，stdout 为空；缺任一令牌退出码 1）。

安全约定：
- 脚本不写任何文件；状态行只报长度与来源，不回显 token 值。
- `config/beacon.yaml` 不出现密钥；`beacon.example.yaml` 已列出全部 `BEACON_*` 环境变量清单。

### 1.3 预检 5/5

```powershell
python -m beacon.cli preflight
```

通过时应看到（退出码 0）：

```
灯台 preflight：通过（5/5）
  [OK  ] hive         ...hive.py status --json  N 张卡
  [OK  ] lightmem     http://192.168.0.88:18443/health  HTTP 200 status=ok  token=已配置
  [OK  ] lightharness http://127.0.0.1:60270/health  HTTP 200 status=ok  token=已配置
  [OK  ] hiveteam     http://192.168.0.88:8787/api/status  HTTP 200
  [OK  ] gitea        http://<gitea-host>/api/v1/version  HTTP 200 version=...
```

排查：
- `token=缺失(BEACON_*)`：回到 1.2；确认 `setup_env.ps1` 已 `Invoke-Expression` 到当前会话。
- lightharness `/health` 不可达：检查本机 60270 服务是否在跑（TeleAgent 启动）；URL 可经 `BEACON_HARNESS_URL` 覆盖。
- hive 探针失败：检查 `hive_dir` 配置 / `hive/hive.py` 是否存在。

### 1.4 值守凭据（Credential Manager，T-1018）

**为什么会话 env 不够**：1.2 的 `setup_env.ps1` 只把令牌装进**当前 PowerShell
会话**。计划任务 `BeaconNightly` 到点拉起的是**全新进程**，既没有那次
`Invoke-Expression`，也不会继承你白天的窗口——明晚自动跑时 preflight 会因
`token=缺失` 拒绝启动。凭据必须从「会话级」升级为「值守级」。

解析优先级（`beacon/credential.py`，高 → 低）：

| 优先级 | 来源 | 适用场景 |
|---|---|---|
| 1 | 进程环境变量 | 手工排障、一次性覆盖 |
| 2 | **Windows 凭据管理器**（`beacon/lightmem_token`、`beacon/harness_token`，DPAPI 加密） | **值守级，推荐** |
| 3 | 用户级环境变量（`HKCU\Environment`，只读 User scope） | 兼容旧装机方式 |

一次性安装（交互输入，不回显、不落盘）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_credentials.ps1 -Action Install
powershell -ExecutionPolicy Bypass -File scripts\install_credentials.ps1 -Action Status
powershell -ExecutionPolicy Bypass -File scripts\install_credentials.ps1 -Action Rotate   # 轮换
powershell -ExecutionPolicy Bypass -File scripts\install_credentials.ps1 -Action Remove   # 吊销
```

`Status` 只输出「来源 + 长度」，例如：

```
灯台值守凭据（脱敏：只报来源与长度）
  [OK  ] BEACON_LIGHTMEM_TOKEN       长度 40   来源 credential_manager
  [OK  ] BEACON_HARNESS_TOKEN        长度 32   来源 credential_manager
```

运行时无需再手工 export：`beacon.cli` 启动即调用
`credential.load_into_environ()`（进程 env → 凭据管理器 → 用户 env），
preflight / harness_client / lightmem 客户端照旧只读环境变量。
`python -m beacon.credential --status --json` 可随时查看脱敏来源；
`--require` 缺失即退出码 1（计划任务 RunNow 用它做启动前自检并告警）。

安全红线：令牌**绝不**写进 beacon 仓、`config/`、`reports/`、计划任务命令行
或任务 XML；安装脚本只把 SecureString 交给 `CredWriteW`。

## 2. 人审队列闭环（`beacon approval`）

草稿状态机：`auto_publish`（低风险自动通道，编排器自动判为 `approved`）/
`need_approval`（待审）/ `approved`（人审通过，进派活器）/ `rejected`（驳回）。

```powershell
python -m beacon.cli approval list                 # 待审队列（N 张待审）
python -m beacon.cli approval show D-0001          # 全文（frontmatter + 正文）
python -m beacon.cli approval approve D-0001 --by skywalk
python -m beacon.cli approval reject  D-0001 --by skywalk
python -m beacon.cli approval approve --all --by skywalk
```

- 审批结果写回草稿 frontmatter：`approval`、`reviewed_by`、`reviewed_at`
  （通过另写 `approved_by/approved_at`，驳回另写 `rejected_by/rejected_at`），正文与未知字段不丢。
- 派活器（`dispatcher.load_approved_drafts`）**只读取 `approval: approved`**；
  `need_approval` 未决草稿不会发卡，编排器在晨报注明「待审计：N 张待审」，并把
  `dispatch.pending_approval` 写入运行结果 JSON。
- 已 `approved`/`rejected` 的草稿不重复审批（CLI 返回码 2）。

## 3. 告警与定时任务

### 3.1 告警通道（`beacon/alert.py`）

```powershell
python -m beacon.alert --level error --title "run-night 失败" --message "exit code=1"
```

- 本地通道：追加 `alerts.jsonl`（`level/title/message/details/ts`）并写 `beacon.log`（`action=alert`）。
- webhook：仅当 `BEACON_ALERT_WEBHOOK` 已配置时 POST；token 走 `BEACON_ALERT_WEBHOOK_TOKEN`
  （兼容 `BEACON_ALERT_TOKEN`）加到 `Authorization: Bearer`（飞书通道同时用作签名 secret）。
- webhook 发送失败**不抛异常**：默认最多 3 次重试（指数退避），每次失败写
  `alert.webhook_retry`，最终失败写 `alert.webhook_failed`（`level=error`，token、URL query
  与路径密钥已脱敏为 `***`）；本地 `alerts.jsonl` 始终落盘兜底。

#### 3.1.1 外部通道配置（飞书 / 企微，T-1050）

告警默认落 `alerts.jsonl` + `beacon.log`（文件通道兜底永不丢）；配置以下环境变量后，
同一条告警会再**真 POST** 到外部群机器人：

| 环境变量 | 必填 | 说明 |
|---|---|---|
| `BEACON_ALERT_WEBHOOK` | 是 | 群机器人 webhook URL；只放环境变量/值守凭据，不写进仓、文档或日志 |
| `BEACON_ALERT_WEBHOOK_TOKEN` | 否 | 通道 token/飞书签名 secret（兼容 `BEACON_ALERT_TOKEN`）；只走 `Authorization: Bearer` 与飞书 `sign`，**不进消息体、不进日志** |
| `BEACON_ALERT_WEBHOOK_PROVIDER` | 否 | `auto`（默认，按 URL 识别）/ `feishu` / `wecom` / `generic` |

- **飞书自定义机器人**：URL 形如 `https://open.feishu.cn/open-apis/bot/v2/hook/<hook-token>`，
  自动识别为 `feishu`；发 `msg_type=interactive` 消息卡片（critical 红色标题，正文含描述、
  建议动作、幂等键与时间；配置 token 时附带 `timestamp`+`sign` 签名，不暴露 secret）。
- **企业微信群机器人**：URL 形如
  `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=<key>`，自动识别为 `wecom`；
  发 `msgtype=markdown` 消息。`key` 只在 URL query 中，日志只记录脱敏后的
  `https://qyapi.weixin.qq.com/cgi-bin/webhook/send`。
- **旧通道/兜底**：`generic` 消息体仍是 `type=beacon-alert` JSON（向后兼容）。
- **去重**：同一幂等键在去重窗口（默认 60 分钟）内不会重复 POST；不同幂等键逐条送达。

配置示例（占位符，切勿把真实 URL/token 写进仓）：

```powershell
$env:BEACON_ALERT_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/<hook-token>"
$env:BEACON_ALERT_WEBHOOK_TOKEN = "<sign-secret>"
$env:BEACON_ALERT_WEBHOOK_PROVIDER = "feishu"   # 企微改为 wecom
```

```sh
export BEACON_ALERT_WEBHOOK="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=<key>"
export BEACON_ALERT_WEBHOOK_TOKEN="<optional-token>"
export BEACON_ALERT_WEBHOOK_PROVIDER="wecom"
```

#### 3.1.2 换 token / secret 后如何复验

1. 更新进程环境变量或值守凭据里的 `BEACON_ALERT_WEBHOOK` / `BEACON_ALERT_WEBHOOK_TOKEN`
   （token 不进仓、不落盘明文）。
2. **离线协议验收**（本地 `http.server` 起飞书/企微兼容接收端，真实网络 POST，覆盖送达、
   到达率、去重、脱敏、失败重试）：
   ```sh
   python -m pytest -q tests/test_alert_delivery.py
   ```
   全绿表示协议格式、token 脱敏和重试链路正常。
3. **真通道冒烟**（会向群里发一条 critical 测试告警，用唯一幂等键避免被去重）：
   ```sh
   python -m beacon.alert --level critical --title "告警通道复验"      --message "token 轮换后复验" --idempotency-key "verify-$(date +%Y%m%d%H%M%S)"      --alerts-path reports/webhook_verify/alerts.jsonl      --log-file reports/webhook_verify/beacon.log
   ```
   PowerShell 把 `--idempotency-key` 换成 `verify-202612180001` 这类固定唯一值。
4. 核对四件事：
   - 群里收到 critical 卡片/消息（标题、描述、建议动作齐全）；
   - 命令输出 `webhook.status=sent`（或 `ok`）、`webhook.http_status=200`、`webhook.attempts=1`、
     `webhook.provider` 与预期通道一致；
   - `reports/webhook_verify/beacon.log` 有 `alert.webhook_sent`，且日志中搜不到 token/secret
     或 URL query（飞书路径末段应为 `/***`，企微只到 `/cgi-bin/webhook/send`）；
   - 失败时看 `alert.webhook_failed` / `alert.webhook_retry` 的 `http_status` 与 `error`
     （已脱敏），确认 `BEACON_ALERT_WEBHOOK_PROVIDER` 与 URL 匹配、机器人仍在群里。
5. **到达率核对**：用 N 个不同幂等键连发 N 条，接收端/群内应收到 N 条（到达率 100%）；
   重复同一幂等键计数不增。离线验收见
   `tests/test_alert_delivery.py::test_arrival_rate_and_duplicate_key_dedup`。

### 3.2 Windows 计划任务（`scripts/scheduler_setup.ps1`）

```powershell
# 注册每日 22:00 夜间值守（真实任务名 BeaconNightly）
powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Register `
  -ConfigPath G:\dswork\duan-light-merge\.beacon-data\beacon.yaml

# 查询状态 / 导出任务 XML（证据）
powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Status
powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Export `
  -ExportPath reports\scheduler_task.xml

# 卸载
powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Unregister
```

- 任务动作调用 `scheduler_setup.ps1 -Action RunNow`：先由 `setup_env.ps1 -AutoDetectHarnessPid`
  做文件级兜底，再由 `beacon.credential` 从凭据管理器补齐（T-1018），然后执行
  `python -m beacon.cli run-night`，日志追加到 `reports/scheduler.log`。
  启动前 `credential.require` 失败会直接发 critical 告警并退出，不会带着空 token 跑一夜；
  夜跑退出码非 0 时再调用 `beacon.alert` 发告警。
- 任务 XML（`reports/scheduler_task.xml`）只含命令行与日程，不含任何 token。
- 注册参数 `-PythonPath` 建议显式传系统 Python（如 `C:\Python314\python.exe`），
  避免指向临时运行时路径；`-At` 可改触发时间。

## 4. 晨报双通道与成本列

- 文件通道：`daily_report`（默认 `reports/daily.md`）始终落盘；可用
  `python -m beacon.cli run-once` / `run-night` 生成，或直接调用
  `beacon.report.write_daily(...)`。
- 纯文本摘要：`beacon.report.render_digest(stats, conclusions, suggestions, pending_approval, cost_rows)`
  输出无 Markdown 标记的单段文本（适合 IM / 短信 / webhook）。
- webhook 通道：配置 `BEACON_REPORT_WEBHOOK`（及可选 `BEACON_REPORT_WEBHOOK_TOKEN`）后
  `write_daily` 自动双通道投递；未配置静默跳过；发送失败不抛异常、不中断夜跑，
  只记 `beacon.log` 的 `report.webhook_failed`（token/URL query 已脱敏）。
- 成本列：配置 `ledger_path`（或传 `ledger_path=`）后，晨报追加「## 成本列」表格与
  「**合计**」行（复用 `cost_report.card_cost_rows` / `render_cost_section`）；
  纯文本摘要附「成本：合计 X tok / Y 元」；账本读取失败只记 `report.cost_failed`，晨报照常落盘。

## 5. 夜跑验收（零网关 P0 门禁）

- 验收器：`python scripts/verify_nogateway.py reports/night-<date>/ [--json]`
  （rc=0 通过；P0 硬门禁 + 零网关原生契约：lightharness `X-Auth-Token`/port 60270、
  lightmem `:18443`/`fact`+`memory_id`、`gateway_used: []`）。
- 产物目录约定见 `reports/README.md`：`preflight.json`、`daily.md`、`cards.json`、
  `lightmem_records.json`、`evidence/service_requests.jsonl`、`verify.json` 等。
- 真跑前先完成第 1 节预检 5/5；真跑后必须 rc=0 才算通过，缺口如实记录，不 mark done。
## 6. 无人值守验证（定时器真触发，T-1019）

「你不在的时候公司是否还在运转」不能只靠手工夜跑证明。本节验证：**清空会话
环境变量后，由计划任务拉起的新进程仍能靠值守凭据自己跑完一夜**。

### 6.1 步骤（Windows 值守机）

```powershell
# 1) 证明会话里确实没有 BEACON_*（应输出空/报错，代表新进程将拿不到任何手工注入）
Get-ChildItem Env: | Where-Object Name -like 'BEACON_*'
Remove-Item Env:BEACON_* -ErrorAction SilentlyContinue

# 2) 由计划任务真触发（不是手工 sh run_night.sh）
$t0 = Get-Date
Start-ScheduledTask -TaskName BeaconNightly
do { Start-Sleep 30; $info = Get-ScheduledTaskInfo -TaskName BeaconNightly }
while ($info.LastTaskResult -eq 267009)   # 0x41301 = 正在运行
$t0; $info | Format-List LastRunTime,LastTaskResult,NextRunTime

# 3) 核对产物与验收
$d = Get-Date -Format 'yyyy-MM-dd'
Get-ChildItem "reports\night-$d*"          # preflight.json / run_night.json / daily.md / verify_nogateway.json
python scripts\verify_nogateway.py "reports\night-$d" --json
echo $LASTEXITCODE                          # 必须 0
Get-Content "reports\night-$d\daily.md" -TotalCount 8
Get-Content "reports\night-$d\credentials.json"   # 脱敏：来源应是 credential_manager
```

判定：`verify_nogateway.py` rc=0 + `daily.md` 含「昨夜灯台值守：领 X 卡、
完 Y 张、失败 Z 张」+ `credentials.json` 来源为 `credential_manager`
（不是 `env`）——三者同时成立才算「无人值守真触发通过」。

### 6.2 失败处置（如实记录，不 mark done）

| 现象 | 首查 | 处置 |
|---|---|---|
| preflight `token=缺失` | `install_credentials.ps1 -Action Status` | 凭据未装/被吊销：重装后重触发 |
| 预检服务不可达 | `preflight.json` 的 `probes[].target` | 服务侧问题，修好再触发 |
| 夜跑 rc≠0 | `run_night.log` / `beacon.log` | 按日志定位；开新卡修，不降低验收口径 |
| 告警没发出 | `alerts.jsonl` / `beacon.log` 的 `alert.webhook_failed` / `BEACON_ALERT_WEBHOOK` | 按 3.1.1 核对通道配置与 `BEACON_ALERT_WEBHOOK_PROVIDER`，按 3.1.2 换 token 复验 |

### 6.3 验证记录

| 日期 | 触发方式 | 清空 env 证明 | 产物 | verify_nogateway | 结论 |
|---|---|---|---|---|---|
| 2026-12-17 | agent 在 Linux 开发机（fb98）——无 Windows 计划任务/Credential Manager | — | — | — | 未执行，移至 Windows 值机 |
| 2026-12-18 | **Windows 值机（部分）**：lightmem token 已装 Credential Manager；harness token 无源 | 会话 `BEACON_*` 为空 | — | — | **阻塞**：harness token 缺失，preflight 不可能 5/5，未触发 |
| 2026-12-18 | 开发机（macOS）合成 fixture `tests/test_unattended_gateway.py` | 合成 env 无 `BEACON_HARNESS_TOKEN`，LLM 网关已配 | 合成产物（tmp）：preflight degraded、日报、5 卡 | —（合成，非真触发） | **合成通过 6/6**；Windows `Start-ScheduledTask BeaconNightly` 真触发未执行（本机无 Windows 任务计划程序），不 mark 真触发通过 |
| 2026-12-18 | Windows 值机（desktop-ic6rtq4）合成链路 `tests/test_unattended_final.py`（T-1041） | 合成 env 无 `BEACON_HARNESS_TOKEN`，仅靠配置 llm_* 映射启用兜底 | 合成产物（tmp）：preflight degraded、8326 网关 trace、日报、5 卡 | 合成 trace 认可兜底（合法 8326，gateway_used 空） | **合成通过 6/6**（Y-1 配置映射→Y-2 RunNow 放行→Y-3 网关 trace→夜间达标→verify 认可→日报→无告警 + 反证）；真触发未执行：本机 `BeaconNightly` 计划任务未注册、无 8326/18443 监听网关服务，不具备真触发条件，不 mark 真触发通过 |

### 6.3.1 Windows 值机记录（2026-12-18）

**已完成**：
- `python -m beacon.credential --status` → `[OK] BEACON_LIGHTMEM_TOKEN 长度 38 来源 Windows 凭据管理器`
  （token 取自 DSH desktop cordis 配置，经 setup_env → CredWrite 写入，全程不落盘不回显）。
- 计划任务 `BeaconNightly` 状态 Ready、触发器 22:00（此前已注册）。

**阻塞项（harness token 无源）**：
- `BEACON_HARNESS_TOKEN` 三个来源全部失败：进程 env 无、lightharness/.env 无 `HARNESS_TOKEN`、
  运行中 lightharness 进程环境跨进程读取失败（setup_env `-HarnessPid` / `-AutoDetectHarnessPid` 均报缺失）。
- 该 lightharness 以随机 token 启动（token 仅在内存），`/api/sessions` 无 token 返回 401。
- 端口为自适应随机（已观察到 60270 → 51648 变化），不可写死。
- **解除办法（2026-12-18 更新）**：发现 beacon 自带 LLM 网关兜底（`beacon/llm_client.py`），
  默认 URL `http://127.0.0.1:8326/v1` + 密钥文件 `~/.dsh/openai-gateway/api-key`（均存在），
  只需显式设 `BEACON_LLM_MODEL=buddy/hy4flash-free` 即启用。已端到端验证：网关 200、
  能产出分解 JSON 计划，**分解无需 lightharness token**。
  但 `preflight` 仍把 lightharness 探针当硬门禁（缺 token + URL 60270 不可达 → 4/5 判红），
  不认网关兜底路径 —— 这是新发现的代码缺口，已发卡修（preflight 支持 llm_gateway 兜底模式）。
  旧办法（固定 token 重启 lightharness）保留为备选，但不再是必须。

### 6.3.2 LLM 网关兜底配置（2026-12-18 值机）

- `BEACON_LLM_URL=http://127.0.0.1:8326/v1`（llm_client 默认值，无需显式设）；
- `BEACON_LLM_KEY_FILE=~/.dsh/openai-gateway/api-key`（默认值，密钥长度 43，值守进程可读）；
- `BEACON_LLM_MODEL=buddy/hy4flash-free`（**必须显式设**，否则兜底不启用——llm_client 刻意不静默回退）；
- 实测 `llm_client.chat()` 返回合法分解 JSON；`beacon preflight` 目前仍判红（见上，待卡修）。

### 6.3.3 真触发实证（2026-12-18 11:00，win10）

**已真做**（`Start-ScheduledTask -TaskName BeaconNightly`，LastRunTime 2026-12-18 10:59:59）：
- 纯配置（清空所有 BEACON_* env）、零 harness token 下 `beacon preflight` **6/6 通过（降级1）**：
  lightharness `[DEG] fallback=llm_gateway`，llm_gateway `8326/v1/models HTTP200 models=67 buddy/hy4flash-free 可用`，
  hive/lightmem/hiveteam/gitea 全 OK。
- `credential.require` 网关兜底模式（仅 lightmem_token）通过，lightmem 来源 env 长度38。
- `beacon run-night` 退出 code=0（scheduler.log 实证）：网关兜底分解出 D-0001~0005，
  发布为 T-1042~1046（hive 中 ready），晨报已写。

**未达标项（发卡 T-1047 修）**：
- 任务 `LastTaskResult=1`，且没有 `night-2026-12-18*` 归档目录、没有 verify_nogateway.json/网关 trace 证据。
- 根因：scheduler_setup.ps1 RunNow 调的是裸 `python -m beacon.cli run-night`（CLI 一轮），
  不是 `scripts/run_night.sh`（后者才做归档+双 verify），所以夜跑成功但无可验收产物链。
- T-1047 把 RunNow 改为调 run_night.sh 完整链路后重触发收口。

自动化覆盖（不替代真触发）：`tests/test_scheduled_run.py` 用合成 fixture 覆盖
「空会话 env → 持久化凭据 → preflight 5/5 → 夜跑达标 → 产物布局 → 预检失败真发告警」。
真触发证据必须来自 Windows 任务计划程序，禁止用 mock 冒充。

### 6.3.4 T-1047 最终真触发记录（2026-12-18 11:48:48，win10）

**触发**：`Start-ScheduledTask -TaskName BeaconNightly`
（`LastRunTime 2026-12-18 11:48:48`，`LastTaskResult=0`）。

**产物目录**：`G:\dswork\duan-light-merge\.beacon-data\reports\night-2026-12-18\`
（`preflight.json`、`credentials.json`、`run_night.json`、`run_night.log`、
`service_requests.jsonl`、`hive_cards.json`、`hive_results/T-1013..1017.json`、
`lightmem_records.json`、`daily.md`、`beacon.log`、`orchestrator_state.json`、
`verify.json`、`verify_nogateway.json`）。

**verify 关键字段**：
- `verify.json`：`ok=true`，`claimed=5`、`done=5`、`failed=0`，5 张卡均 `verify_strength=strong-pass`，
  `checks` 全 true（preflight/claimed/done/results/memories/daily/zero_human）。
- `verify_nogateway.json`：`ok=true`，`checks` 全 true，`reasons=[]`；
  `nogateway.fallback.llm_gateway = {model: "buddy/hy4flash-free", reachable: true,
  requests: 1, legal_requests: 1, harness_degraded: true, active: true}`；
  `request_trace = {entries: 6, harness_requests: 0, lightmem_requests: 5,
  llm_gateway_requests: 1, llm_gateway_legal: 1}`；
  `gateway_used=[]`，无非 18443/8326 兼容网关痕迹。

**8326 trace**：`service_requests.jsonl` 第 1 条
`{"service":"llm_gateway","url":"http://127.0.0.1:8326/v1/chat/completions",...}`
（harness 不可达走直连模型网关兜底；其余 5 条为 `192.168.0.88:18443/memories` 原生 lightmem）。

**晨报原文**（`night-2026-12-18\daily.md`）：
```
# 晨间日报 · 灯台值守

昨夜灯台值守：领 5 卡、完 5 张、失败 0 张

## 结论摘要
- T-1013 已收口（memory 001a287455697825fa656cf30f6da）
- T-1014 已收口（memory 001a287456702f2f11be8de87e491）
- T-1015 已收口（memory 001a2874576b2faa9b63e4bb72b8f）
- T-1016 已收口（memory 001a28745838d9666f386fb3cb0bf）
- T-1017 已收口（memory 001a287459145d955144e8bb49f31）
```

**与 scheduler.log 一致性**：`reports/scheduler.log` 记录 `run_night.sh 完整链路 ... data=...\.beacon-data`
→ `beacon run-night 退出 code=0`，与 Windows 计划任务 `LastTaskResult=0` 一致。

**真触发暴露并修复的链路缺口**（均随 T-1047 提交）：
1. `scheduler_setup.ps1` RunNow 改走 `sh scripts/run_night.sh`，按配置 `goals_dir`/配置目录推导
   `BEACON_DATA_ROOT`，注入 `BEACON_CODE_ROOT/CONFIG/PYTHON/RUN_DATE/VERIFY`；
   `ErrorActionPreference=Continue` 避免 PS5.1 把原生命令 stderr 当终止错误。
2. 计划任务新进程默认 GBK 导致 `hive status` JSON 中 Unicode 符号 `print` 抛
   `UnicodeEncodeError`（preflight hive 假红）：RunNow 与 run_night.sh 统一注入
   `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`。
3. 非交互进程缺 `BEACON_LIGHTMEM_TENANT/USER` 导致 closer 连续失败 3 次熔断：
   未显式配置时回落 `tenant=仓库目录名(beacon)`、`user=当前 Windows 账号`。
4. `scripts/verify_nogateway.py` 从 preflight 探针 `target`（带 `/models`）取 `llm_url` 做 base 比较，
   导致真实 8326 trace 永远判 `llm_gateway_url_illegal`：在 `_read_llm_gateway_fallback`
   去掉探针追加的 `/models` 后再比较（回归用例在 `tests/test_scheduler_full_chain.py`）。
5. `run_night.sh` 退出码语义：`0=夜跑+验收通过`、`20=夜跑成功但验收未通过`、
   `21=夜跑成功但验收不可得（缺证据未执行）`、其余为夜跑失败原码；RunNow 针对 20/21 发明确告警。


## 6.4 LLM 网关兜底值守配置（T-1027）

> 配套：preflight 兜底判定见 T-1026（`beacon/preflight.py`）。目标：不设
> `BEACON_HARNESS_TOKEN`、lightharness 端口随机不可达时，值守仍能靠 LLM 网关跑通。

### 6.4.1 值守配置（`config/beacon.yaml` 片段，无密钥值）

```yaml
# LLM 网关兜底（密钥只写路径，绝不写值）
llm_url: http://127.0.0.1:8326/v1
llm_model: buddy/hy4flash-free
llm_key_file: ~/.dsh/openai-gateway/api-key
```

- 优先级：进程环境变量 `BEACON_LLM_URL / BEACON_LLM_MODEL / BEACON_LLM_KEY_FILE`
  > 配置文件 `llm_url / llm_model / llm_key_file` > llm_client 内置默认值。
- `BEACON_LLM_MODEL` 必须显式有值（env 或 yaml `llm_model`）才会启用兜底；
  未配置时不回退 `BEACON_HARNESS_MODEL`（llm_client 的 opt-in 语义不变）。

### 6.4.2 计划任务注入（Windows 值机）

`scripts/scheduler_setup.ps1` 在 Register/RunNow 时确保模型名进入进程环境：

```powershell
# 注册：模型名（非密钥）写入任务启动参数 -LlmModel；密钥只传文件路径，不进任务 XML
powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Register
# 未设环境变量时从 config/beacon.yaml 的 llm_model 解析；env 优先
$env:BEACON_LLM_MODEL = 'buddy/hy4flash-free'
powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Register
# 查看状态与当前生效模型（脱敏：只显示模型名/来源/密钥是否可读）
powershell -ExecutionPolicy Bypass -File scripts\scheduler_setup.ps1 -Action Status
```

`-Action Status` 的 LLM 输出格式（值机回填时贴真输出）：

```
LLM 网关兜底：模型=buddy/hy4flash-free（来源=配置 yaml llm_model），key=密钥文件可读
```

执行顺序（Register/RunNow 一致）：进程 env `BEACON_LLM_MODEL` → `-LlmModel` 参数
→ `config/beacon.yaml` 的 `llm_model`（yaml 缺失则不启用兜底）。
RunNow 启动 `beacon run-night` 前会把解析到的 `llm_url / llm_model / llm_key_file`
映射进当前进程的 `BEACON_LLM_URL / BEACON_LLM_MODEL / BEACON_LLM_KEY_FILE`；
密钥文件只检查是否可读，不读取内容、不落日志、不写任务 XML。

> 说明：卡面「要做什么 3」要求 `beacon/config.py` 的 `load_config` 映射
> `llm_url/llm_model/llm_key_file`，但该文件不在本卡 `paths` 白名单内（路径闸门
> 会拒绝越界提交），本卡未改动；定时器值守路径由 scheduler_setup.ps1 注入补位。
> `beacon/config.py` 的 yaml→env 映射需另开卡补齐。

### 6.4.3 验证记录

| 日期 | 环境 | 检查项 | 结果 | 证据/备注 |
|---|---|---|---|---|
| 2026-12-18 | 开发机（macOS）+ 合成 fixture | `tests/test_scheduler_env.py`（yaml 示例、模型解析 env>yaml、非密钥脱敏、PS 脚本静态契约） | 待跑 | T-1027 verify 命令 |
| 2026-12-18 | Windows 值机 | `.beacon-data/beacon.yaml` LLM 片段 + `scheduler_setup.ps1 -Action Status` 真输出 | 待值机执行 | 本机为 macOS，无 Windows 任务计划程序/pwsh，不伪造输出 |


## 6.5 网关兜底无人值守复验（T-1028）

合成 fixture 验收入口：

```bash
python -m pytest -q tests/test_unattended_gateway.py
```

覆盖（全部 mock/注入，不连真服务，不冒充真触发证据）：

- **零 harness token + 网关已配**：会话 env 无 `BEACON_HARNESS_TOKEN`，
  `BEACON_LLM_MODEL=buddy/hy4flash-free` + 8326 网关可达 →
  `preflight` 6/6 且 `lightharness degraded fallback=llm_gateway`，`ensure_ready` 放行；
- **凭据**：lightmem token 来自 `credential_manager`，不依赖 harness token；
- **夜跑链路**：harness 传输不可达 → `decomposer` 走 `llm_client` 兜底（8326）产出 5 卡 →
  派活/看门狗/收口 → 晨报「昨夜灯台值守：领 5 卡、完 5 张、失败 0 张」→
  `alerts.jsonl` 不存在、无 alert/circuit 审计事件；
- **trace 结构**：`llm_gateway` 条目 URL 为 `http://127.0.0.1:8326/v1/chat/completions`，
  Bearer 密钥不落盘，无 60282/18444/compat/translate 痕迹；
- **兜底未配**：不设 `BEACON_LLM_MODEL` 时 harness 红仍整体红（不放宽门槛）。

### 6.5.1 真触发（Windows 值机）待办与已知缺口

以下为 2026-12-18 开发机（macOS，<agent-host>）复验结论，**真触发尚未执行**：

1. 值机执行 `Remove-Item Env:BEACON_HARNESS_TOKEN` →
   `Start-ScheduledTask -TaskName BeaconNightly`，等结束后核对
   `reports\night-<date>*/preflight.json`（lightharness degraded + llm_gateway OK）、
   `credentials.json`（lightmem 来源 credential_manager）、8326 网关 trace 与晨报；
2. **已知缺口 A**：`scripts/scheduler_setup.ps1 -Action RunNow` 仍调用
   `python -m beacon.credential --require`（默认要求 lightmem_token + harness_token）；
   零 harness token 时会在启动 run-night 前被凭据闸门拦下。需另开卡把
   `--names lightmem_token`（网关兜底模式下）或 credential 的必填集合改为可配置；
3. **已知缺口 B**：`beacon/llm_client.py` 的网关请求尚未写 `reqtrace`（当前只有
   harness_client._post 记录）；`verify_nogateway.py` 仍按「零网关」口径验收，
   网关兜底模式需要新的验收口径（或扩展 `verify_nogateway.py` / `llm_client`）；
4. **已知缺口 C**：`beacon/config.py` 尚未把 yaml `llm_*` 映射到 `BEACON_LLM_*`（T-1027
   paths 未含该文件）；定时器路径由 `scheduler_setup.ps1` 注入补位。

> 真触发证据必须来自 Windows 任务计划程序；未执行前不得把合成 fixture 当
> 真触发通过，也不得 mark 该真触发项为 done。

**缺口 A/B/C 已补齐（2026-12-18，T-1038/T-1039/T-1040）**：
- 缺口 A（RunNow 凭据闸门）→ **T-1039**：`scheduler_setup.ps1` 按兜底模式裁剪
  `credential.require`——有 llm_model 时只 `--names lightmem_token`，零 harness token
  放行；无兜底仍要求双凭据（fail-closed）。
- 缺口 B（网关 trace + 验收口径）→ **T-1040**：`llm_client.chat()` 写 `llm_gateway`
  reqtrace（脱敏）；`verify_nogateway.py` 认合法 8326 模型网关兜底（harness degraded
  + 合法 llm_gateway 请求 → 降级绿），60282/18444 协议翻译网关仍禁，8326 不入
  GATEWAY_PORTS。
- 缺口 C（config.py llm_*→env 映射）→ **T-1038**：`load_config()` 把 yaml 的
  `llm_*` 映射进 `BEACON_LLM_*`（env 优先），仅靠配置文件即可启用兜底。

**T-1041 真触发复验状态**：合成链路 `tests/test_unattended_final.py` 6/6 通过，
但 2026-12-18 在 Windows 值机 desktop-ic6rtq4 实测 `BeaconNightly` 计划任务
未注册、无 8326/18443 监听服务，不具备真触发条件。按卡面「若失败如实记录根因，
不 mark done」——真触发项仍为待办，须在已注册计划任务且网关/lightmem 服务在线的
值机执行 `Remove-Item Env:BEACON_HARNESS_TOKEN` → `Start-ScheduledTask -TaskName
BeaconNightly` 后按第 6 章核对产物，不得用合成 fixture 冒充。

## 7. 连续值守稳定性与误拆率（T-1021）

一夜成功可能是偶然。`scripts/verify_streak.py` 汇总最近 N 夜（默认 3）产物，
给出四个可核验的结论：连续达标夜数（按日历连续）、误拆率、幂等、断网演练/恢复。

```bash
python scripts/verify_streak.py reports --nights 3 --json
python scripts/verify_streak.py reports --nights 3 --drill-date 2026-12-19 --json
# rc=0 通过；1 未通过；2 目录不存在/没有夜跑产物/参数非法
```

### 7.1 达标夜数

每夜必须同时满足（缺一不算达标）：

- `verify_nogateway.json` 的 `ok=true`（P0 硬门禁 + 零网关）；
- `zero_human.ok=true`（除分解人审外零人工）；
- `gateway_used` 为空（`run_night.json` / `verify_nogateway.json`）。

`streak` 从最新一夜往回 **逐日** 数连续达标数；要求 `streak >= --nights`。

「连续」按日历判：`night-2026-12-15` 与 `night-2026-12-17` 之间缺 16 日即断链
（`night_dates_not_consecutive`），不会把「隔天各成功一次」算成连续 3 夜。
断网演练夜（`--drill-date`）占位但不计数，见 7.4。

### 7.2 自动分解误拆率（口径固定，不许事后调阈值）

```
misdecompose_rate = healed / (auto_published + escalated + healed)
```

- `healed`：自动通道里的坏草稿被自愈回退人审（依赖环 `dependency_cycle`、
  `verify_empty`、`granularity` 粒度过大）；
- `escalated`：低置信度升级人审；`auto_published`：低风险直发；
- 阈值默认 **5%**，判定为**严格小于**（`rate < 0.05`）；改阈值必须改卡面
  并留审计，不允许在验收时临时放宽。

### 7.3 幂等性（重复跑同一夜不重复发卡/沉淀）

- `lightmem_records.json` 的 `memory_id` 必须唯一（同夜内 + 同日重跑目录之间）；
- `orchestrator_state.json` 的 `published` 里一个 `card_id` 不能对应两个
  `draft_id`；同日重跑目录之间 `card_id` 集合不得相交。

任一命中即 `idempotency.ok=false`，整卡验收不通过。

### 7.4 断网恢复演练（T-1048）

目的：证明外部依赖断掉时「宁可不发卡，也不误拆」，并且恢复后能自己爬起来。
只改 **一个夜跑环境变量**，不动生产配置、不停生产服务。

步骤（值守机执行）：

1. 把夜跑进程的 LLM 入口指到死端口（等价于停 8326）：
   `set BEACON_LLM_URL=http://127.0.0.1:1/v1`（PowerShell：`$env:BEACON_LLM_URL=...`）；
2. 真触发 `BeaconNightly`（或 `sh scripts/run_night.sh`），等它退出。
   预期：`preflight` 判红 → `run_night.sh` **拒绝启动夜跑** → 不发卡、不写 memory
   → 告警落到数据根 `alerts.jsonl`（脱敏，不含令牌本体）；
3. 恢复：`BEACON_LLM_URL` 改回 `http://127.0.0.1:8326/v1`（或重启网关），
   确认 `beacon preflight` 回到 6/6，再触发下一夜；
4. 验收时把演练夜显式声明出来（既不许它冒充达标夜，也不许它被静默放过）：

```bash
python scripts/verify_streak.py reports --nights 3 --drill-date 2026-12-19 --json
```

判据（全部满足才算演练通过，任一不满足即 rc=1）：

| 判据 | 读取字段 | 期望 |
|---|---|---|
| 预检真红 | `preflight.json.ok` | `false` |
| 不误拆 | `orchestrator_state.json.published` | 0 条 |
| 不沉淀 | `lightmem_records.json.memories` | 0 条 |
| 告警真发 | `alerts.jsonl` | ≥1 条，`ts` 属于本次演练（早于夜跑日期 1 天以上判 `drill_alert_stale`） |
| 告警脱敏 | 告警正文 | 不含 `Bearer <令牌>`、`sk-*`、`token=…` 赋值 |
| 恢复验证 | 演练次日目录 | 存在且 `qualifies=true`，否则 `drill_recovery_night_missing/not_qualified` |

演练夜 **不计入** 连续达标夜（它本来就不该达标），但它在日期链上占位：
「17 达标 / 18 演练 / 19 达标」= 连续 2 夜达标，不会被误判成断链。

### 7.6 跨日夜观察 SOP（T-1063 / W-4）

正确姿势：**证据由定时器每日自动产，汇总卡分钟级**——不需要人工守 3 天，也不发
lease>1 天的跨天卡。每天只读观察一次，到 N 夜再发一张分钟级汇总短卡收口。

**每天怎么观察（只读）**

1. 看晨报顶部的「连续值守：X/N 夜」一行（来自 `beacon/report.py` + `streak_status.json`）；
2. 需要细看夜产物时，在 Windows 值守机仓库根目录运行只读观察脚本（不写文件、不发卡）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\observe_streak.ps1
powershell -ExecutionPolicy Bypass -File scripts\observe_streak.ps1 -ReportsDir G:\dswork\duan-light-merge\.beacon-data\reports -Json
```

脚本输出：`reports/night-*` 日期与 verify 状态（`verify_ok` / `zero_human` /
`zero_gateway`）、当前连续夜数（读 `check_streak.py` 的 `streak_status.json`，缺失时按
真实产物现算并提示）、缺口日期、被剔除的合成夜（目录名或 `verify_nogateway.json`
带 `synthetic/fake/mock/fixture/example` 标记均不计入）、达标提示与汇总命令。

若 `streak_status.json` 缺失或落后（提示里会写明），补跑一次轻检查刷新：

```bash
python scripts/check_streak.py <DATA_ROOT>/reports --nights 3 --json
```

**到 N 夜时怎么收口（汇总短卡）**

观察脚本输出 `达标提示：已连续 N/N 夜达标` 时：

1. 发一张**分钟级汇总短卡**（租约小时级，绝不发跨天卡），卡内 verify 只需：

```bash
python scripts/verify_streak.py <DATA_ROOT>/reports --nights N --json   # rc=0 收口
```

2. 观察脚本**只提示命令、不自动发卡**——是否发卡、何时发卡由人 / total lead 决定；
3. 若未达标或出现缺口日期（`缺口提示：缺少 YYYY-MM-DD`）：如实保留缺口与
   `streak_status.json` 的 `reasons`，等待 `BeaconNightly` 下一夜自动补证，不手工伪造。

**边界（不要做）**

- 不用 sleep/poll 等两夜（那会变成跨天卡）；不手工伪造 12-19/12-20 产物；
- `observe_streak.ps1` 是只读脚本：不写 state、不改 status、不调用 hive 写接口；
- 合成 fixture 目录永远不计入连续达标，也不要入库 `reports/night-*`。

### 7.5 验证记录（真产物逐条可核，合成 fixture 单独标注）

| 日期 | 环境 | 内容 | 结果 | 证据 |
|---|---|---|---|---|
| 2026-12-18 | win10 值守机（生产） | 真夜跑 `night-2026-12-18`（T-1047 收口） | `verify ok`、零网关、零人工、5 卡全收口 | `G:\dswork\duan-light-merge\.beacon-data\reports\night-2026-12-18\`（第 6.3.4 节） |
| 2026-12-19 | win10 值守机（生产） | 第 2 夜 | **待跑**（本卡交付时日历未到） | — |
| 2026-12-20 | win10 值守机（生产） | 第 3 夜 | **待跑**（本卡交付时日历未到） | — |
| 2026-12-18 | fb98（非生产数据根） | 断网演练：`BEACON_LLM_URL=http://127.0.0.1:1/v1` | preflight 红、0 发卡、0 沉淀、告警 1 条（脱敏） | 见下 |
| 2026-12-18 | 任意开发机 | 合成 fixture：`tests/test_streak_live.py`（24 例）+ `tests/test_streak.py`（10 例） | 全绿（`python -m pytest -q tests/test_streak_live.py`） | 只覆盖口径，**不计入**真连续达标 |
| 2026-12-22 ~ 2026-12-27 | win10 值守机（生产） | T-1334 到期汇总：核对 `.beacon-data/reports` 全部真夜产物 | 连续 6 夜达标（`verify_nogateway.ok=true`、`zero_human.ok=true`、`gateway_used=[]`、无误拆 rate=0.0、幂等 OK、无合成目录）；`verify_streak.py --nights 3 --json` **rc=0**，`streak=6` | `G:\dswork\duan-light-merge\.beacon-data\reports\night-2026-12-22`～`night-2026-12-27`（各含 verify_nogateway.json/run_night.json/preflight.json/daily.md）；`streak_status.json` 同步为 `连续值守：6/3 夜` |
| 2026-12-18 ~ 2026-12-21 | win10 值守机（生产） | 历史真夜（配置/网关口径修正前） | 未计达标（12-18 verify 未过；12-19~21 零人工/零网关未达成），如实留档，连续链断在 12-21，非缺口（`missing_dates=[]`） | 同目录 `night-2026-12-18`～`night-2026-12-21` |

**T-1334 汇总原始关键输出（2026-12-27，`python scripts/verify_streak.py G:\dswork\duan-light-merge\.beacon-data\reports --nights 3 --json`，rc=0）**

```text
ok=true  required_nights=3  nights_total=3  streak=6
streak_dates=["2026-12-22","2026-12-23","2026-12-24","2026-12-25","2026-12-26","2026-12-27"]  streak_broken_at="2026-12-21"
misdecompose: auto_published=0 escalated=0 healed=0 attempted=0 rate=0.0 ok=true (threshold=0.05)
idempotency: ok=true  duplicate_memory_ids=[]  duplicate_card_ids=[]
nights[12-25/12-26/12-27]: verify_ok=true zero_human=true zero_gateway=true claimed=5 done=5 failed=0 preflight_ok=true published=5 memories=15 qualifies=true reasons=[]
```

**断网演练原文（2026-12-18 05:52Z，fb98 非生产数据根）**

```text
[run_night] preflight 未通过（rc=1），拒绝启动夜跑。
preflight 检查：llm_gateway 不可达（Connection refused，死端口）、
                lightharness 不可达、hive 调用超时
产物：preflight.json（ok=false）、credentials.json、preflight.err；
      orchestrator_state.json / run_night.json 未生成（0 发卡、0 memory）
alerts.jsonl（1 条，脱敏）：
{"ts": "2026-12-18T05:52:42Z", "kind": "alert", "level": "error",
 "title": "beacon preflight 未通过，夜跑未启动",
 "message": "preflight rc=1；详见 <data>/reports/night-2026-12-18-drill/preflight.json",
 "idempotency_key": "33f0ae369850ff89"}
```

对这套真产物跑验收器：
`python scripts/verify_streak.py <data>/reports --nights 1 --drill-date 2026-12-18 --json`
→ `drill.nights[0].ok=true`（预检红 / 0 发卡 / 0 沉淀 / 告警 1 条且脱敏），
`drill.reasons=["drill_recovery_night_missing:2026-12-18->2026-12-19"]`，rc=1
（恢复夜尚未发生，如实判红，不补假目录）。

**未完成的真证据（不硬凑，写在这里）**

- **连续 3 夜**：仓库内与 fb98 上只有 `night-2026-12-18` 一夜真产物；
  12-19、12-20 是未来日历夜，本卡 180 分钟预算内不可能产出。
  真 `verify_streak.py reports --nights 3 --json` 的 rc=0 必须等这两夜在
  win10 值守机跑完后回填本表——合成目录一律不得入库（`tests/test_streak_live.py`
  的 `test_repo_reports_has_no_committed_fake_night_dirs` 会拦）。
- **恢复夜**：同样受日历约束。本次演练只证明了「断网夜不误拆 + 告警真发」，
  「恢复后下一夜自动成功」要等 12-19 夜跑补证。
- 本机（fb98）无法直连 win10 的 `G:\` 数据根，未复制 Windows 夜跑产物；
  上表 12-18 一行引用第 6.3.4 节的真触发记录，不是本机重跑。

## 8. 连续 N 夜正确模式：每日自动证据 + 到期汇总短卡（T-1062 / W-3）

**先记住结论：不发跨天卡。** hive 卡是小时级租约，一张卡持有 3 天会被 gc 回收；
「连续 3 夜验收」的正确模式是——定时器（`BeaconNightly` 每日 22:00）每天自动产
`reports/night-<date>/` 证据，`scripts/check_streak.py` 每天自动追加一次轻检查写入
数据根 `streak_status.json`；达到目标 N 夜后，另发一张**分钟级汇总短卡**跑
`scripts/verify_streak.py` 收口即可，不需要人工守 3 天。

### 8.1 每日自动证据（不阻塞夜跑）

- `beacon/report.py::write_daily` 落晨报时自动调用 `scripts/check_streak.py` 刷新
  `<DATA_ROOT>/streak_status.json`；检查失败只写告警/审计，不回滚晨报与夜跑产物。
- 归档完 `night-<date>/` 之后（或由定时器/观察脚本）可再追加一次（推荐）：

```bash
python scripts/check_streak.py <DATA_ROOT>/reports --nights 3 --json
# rc=0 = 检查完成并已落 streak_status.json（是否达标看 achieved/ok）；1 = 检查自身异常
```

`streak_status.json` 关键字段（口径完全复用 `verify_streak.py`，不另造）：

| 字段 | 含义 |
|---|---|
| `streak` / `target_nights` / `achieved` | 当前连续达标夜数 / 目标 N / 是否达到目标 N |
| `ok` | `achieved` 且误拆率 `<5%` 且幂等 OK |
| `streak_dates` / `broken_at` / `gaps` | 连续日期链 / 断链缺日 / 缺口区间 |
| `missing_dates` | 中间缺失的具体日期列表 |
| `misdecompose_rate` / `misdecompose` | 误拆率与明细（healed / attempted） |
| `idempotency` | memory_id / card_id 幂等结论 |
| `excluded_synthetic` | 被剔除的合成夜目录及原因（不计入连续达标） |
| `aggregate_command` / `aggregate_card_hint` | 到期汇总命令 / 汇总短卡提示 |

**合成夜不入连续**：目录名带 `synthetic`/`fake`/`mock`/`fixture`/`example`，或
`verify_nogateway.json`/`run_night.json`/`preflight.json` 里带同名 `true` 标记的
`night-*` 一律剔除，并在 `excluded_synthetic` 留痕（反证：同目录跑 `verify_streak.py`
会把它算进去，`check_streak` 不会）。

### 8.2 晨报连续值守行

`beacon/report.py` 晨报顶部新增一行（数据来自 `streak_status.json`）：

```text
连续值守：X/N 夜
```

`N` 默认 3，可用 `check_streak.py --nights N` 或环境变量 `BEACON_STREAK_NIGHTS` 调整；
断夜/缺口在晨报产出的同时会向数据根 `alerts.jsonl` 追加「连续值守出现缺口日期」告警。

### 8.3 到期汇总短卡（分钟级，不发跨天卡）

当 `streak_status.json` 的 `achieved=true`（`aggregate_card_hint` 已给出命令）时，
由人 / total lead 发一张**分钟级短卡**，卡内 verify 只需一条命令：

```bash
python scripts/verify_streak.py reports --nights N --json   # rc=0 收口
```

- 不要求任何一张卡持有超过 1 天；不 sleep/poll 等夜，不做跨日夜卡；
- 证据由 `BeaconNightly` 每日自动产出，汇总卡只做验收；
- 若缺口或未达标，如实保留 `streak_status.json` / `reasons`，不得补假目录或调低口径。

### 8.4 当前进度（如实记录）

截至 2026-12-18：仓库与 fb98 上只有 `night-2026-12-18` 一夜真产物，
12-19 / 12-20 由 `BeaconNightly` 每天 22:00 自动产出；在它们落盘前不得伪造，
`streak_status.json` 当前为 `连续值守：1/3 夜`（待 12-19/12-20 自动追上）。

**2026-12-27（T-1334 到期汇总更新）**：`.beacon-data/reports` 已有 10 个真实 `night-*` 目录（12-18～12-27，无合成夜），其中 12-22～12-27 连续 6 夜达标（`verify_streak.py --nights 3 --json` rc=0，`streak=6`，误拆率 0.0，幂等 OK，`missing_dates=[]`）；12-18～12-21 为修正前历史夜，如实不计达标。`streak_status.json` 已由每日检查刷新为 `连续值守：6/3 夜`（updated_at=2026-12-27T08:00:30+08:00）。真 3 夜已达成，无待补缺口。

## 9. 影子期到期评估（只读，T-1333）

预算硬顶与知识注入进入正式开关前，用只读脚本对照 336h/14 夜/5% 口径检查影子证据；**脚本不写任何文件、不改 env/配置/开关，变更必须由用户拍板**。

```powershell
# 默认数据根 .beacon-data（找不到时回退旧仓 reports 并标注 legacy_location）
python scripts\shadow_review.py                 # 中文文本摘要
python scripts\shadow_review.py --json          # 结构化 JSON（不落盘）
python scripts\shadow_review.py --root G:\dswork\duan-light-merge\.beacon-data --as-of 2026-12-26T00:00:00Z --json
```

读取与判定口径：
- 日志：`<root>/reports/budget_shadow.jsonl`（预算影子流水 `kind=budget_meter`）与 `<root>/reports/knowledge_inject_shadow.jsonl`（知识注入影子）；缺失如实报 `exists=false`，不伪造时长；
- 累计影子时长：真实日志（mock 标记行剔除）最早→最晚时间戳跨度；**mock 联调数据不计**；距 336h 差额 = `max(0, 336 - hours_accumulated)`；`expired = hours_accumulated >= 336`；
- 知识注入：候选引用覆盖、逐条目引用次数、`misdecompose_rate`（严格 `< 0.05` 才通过，无样本记 `null` 且不可放行）、连续有候选引用夜数需 `>= 14`；
- 网关：读取 `beacon.yaml` 的 `llm_url/llm_model`（env `BEACON_LLM_URL/BEACON_LLM_MODEL` 优先）；模型/URL 含 mock 或 18099 判 mock，数据不可用于真实校准，需真实网关恢复后复跑；数据根与仓库均无 `beacon.yaml` 时回退 `config/beacon.example.yaml` 会标 `source_is_example=true` 且 `restored=false`（示例配置不算恢复证据，`missing` 含 `gateway_config_missing_or_example`）；
- 当前开关：预算读 `config/budget.yaml` 的 `enforce`（true=enforce，false=shadow）；知识注入读 `KNOWLEDGE_INJECT_ENABLED`（默认 off）；
- 建议码：`continue_observe`（未满 336h 且无缺失）、`ready_for_release_review`（到期且真实数据/网关/误拆率/连续夜全部满足）、`insufficient_data_rerun`（mock/日志缺失/误拆样本不足需复跑）。

放行与回滚边界：
- 预算 `enforce=false→true`：真实数据满 336h、告警/超限校准完成、用户拍板；回滚把 `config/budget.yaml` 的 `enforce` 改回 `false`（热加载），确认预算超限只告警不熔断（`action=shadow_alert`）并留审计；
- 知识注入 `off→on`：真实数据满 336h、连续 ≥14 夜有候选引用、误拆率严格 <5%（同 `verify_streak` 口径）、双轨可见性/私有 0 泄漏回归通过、用户拍板；回滚立即改回 `off`，核对 prompt 与 V10 基线逐字节一致；
- 阈值 336h / 5% / 14 夜固定，不在验收时临时调整；2026-12-26 快照与 2026-12-28 复跑结论（仍为 `insufficient_data_rerun` / no-go）见 `docs/shadow-review-20261226.md`；外部试测状态（`pending_human_trial`，待真人执行）与阻塞原因见 `docs/external-trial/试测台账.md`。


## 10. 分解防重复门禁（T-1336）

### 10.1 重复卡成因（2026-12-22 清理复盘的 G-0001 事故）

`tasks/beacon` 子板 **T-1042~T-1046** 五张卡（凭据预检 / 夜间执行 / 定时告警 / 人审回路 / 日报投递）是对目标 G-0001 **重复分解生成的第二份**：与已完成 T-1013~T-1017 同题、同 repo、同 paths。根因是发卡链路缺少幂等键——同一目标重新分解（草稿被清理/重建成新批次）或同夜重跑派活时，`dispatcher` 只按 `draft_id` 过滤已发布（`state/orchestrator.json` 的 `published`），不比对「目标+标题+paths」，于是又调 `hive task new` 发了一轮同名卡，浪费领取池并污染统计。

### 10.2 去重口径（发卡前门禁，三层判据）

派活器 `beacon/dispatcher.py::publish_card` 在调用 `hive task new` **之前**做只读防重复检查（默认开启）：

| 判据 | 命中条件 | 结果 / reason |
|---|---|---|
| 台账同目标 | 持久化发布台账 `state/publish_ledger.json` 已有同 `goal_id + 标题 + repo + paths` 记录（draft_id 不参与指纹） | 跳过，`status=deduped`，`reason=same_goal_title_paths` |
| 台账跨批 | 台账已有同 `repo + paths + title`（goal_id 不同）记录 | 跳过，`reason=cross_batch_title_paths` |
| 存量活跃卡 | `hive_dir/tasks/`（跳过 `archive/`）存在同 `repo + paths + title` 且状态**非 closed/done/archived/failed** 的卡 | 跳过，`reason=existing_active_card`，证据带 card_id |

- **跳过证据**：审计 `dispatch.deduped`（`beacon.log`）+ 台账 `deduped[]` 追加 `event=skipped_duplicate` 条目 + `run_once` 结果 `dispatch.deduped` / `dispatch.skipped_duplicate`（含 reason/evidence）；不调用 `hive task new`，不写 `published_map`。
- **显式放行**：`dispatcher.publish_card(..., force=True)` / `dispatcher.dispatch(..., force=True)` / 编排配置 `publish_dedupe_force: true`（记审计 `dispatch.dedupe_forced`，台账条目 `forced=true`）。
- **关闭门禁（排障/反证用）**：`publish_card(..., dedupe=False)` 或编排配置 `publish_dedupe: false`；清空台账且无存量活跃卡时也会重新放行（测试 `tests/test_decompose_dedupe.py` 以此做反证）。
- **不误伤**：同目标不同 paths、新目标且不同标题/paths 的合法新卡正常发布；`paths` 归一（反斜杠转 `/`、去尾 `/`、排序去重）只影响比较，不改卡面。
- **同夜重跑幂等**：`drafts_exist` 跳过重复分解 + `published_map` 过滤已发 draft + 台账按 goal+标题+paths 拦截新批次，三层叠加后重跑 0 新卡。
- **配置项**：`publish_dedupe`（默认 `true`）、`publish_dedupe_force`（默认 `false`）、`publish_ledger`（默认 `state/publish_ledger.json`，相对数据根）。
- **台账位置与 schema**：`<数据根>/state/publish_ledger.json` → `{version, updated_at, entries: {<sha1(goal_id,title,repo,paths)>: {goal_id,title,repo,paths,key,cross_key,card_id,draft_id,status,agent,forced,published_at}}, deduped: [...]}`；`entries` 只记 `published` 成功卡，`deduped` 最多保留最近 500 条。

### 10.3 存量重复处理与统计口径

- **已存在的重复卡**（如 T-1042~T-1046）按重复卡「关闭作废」（即 `state=closed` 作废 / closed 作废）：保留原始关闭说明与日期，不删卡；关闭作废**不等于失败**，不参与成功/失败统计（周报/汇总里单列 `closed`，与 `done` / `failed` 区分），也不再占用领取池。
- 已被判 `closed` / `done` / `archived` 的历史卡不触发存量活跃卡拦截（只拦未收口的同题卡）；它们的防复发由台账（后续新发布的卡都会入账）和三层判据保证。
- 上线本门禁后，同一目标再次分解/同夜重跑只会在 `dispatch.deduped` 与台账 `deduped[]` 留痕，**0 新卡**；确需重发（例如改题改路径后的合法新任务）调整 paths 或显式 `force`。

## 11. 三远端镜像统一（T-1352）

beacon 仓的 GitHub 发布线（`github/main`，旧 `18cd409`）与开发线（`gitcode/main` / `origin/main`，`69ed51e`）曾是无共同祖先的两条独立历史；2026-12-28 的 T-1352 已核对并统一：

- **基线**：以 `gitcode/main`（`69ed51e`，含 T-1333~T-1336 交付）内容为准；`github` 线是 2026-12-20 全量发布快照加若干同题重做提交，无独有文件/实质内容，无需 cherry-pick。
- **统一方式**：本地双亲合并提交 `88839aa`（`git merge -s ours --allow-unrelated-histories github/main`，树与 `69ed51e` 逐字节一致，两个旧 `main` 均成为可达历史），再以快进推到 `origin` / `gitcode` / `github` 三远端 `main`；不删分支、不强推、不改写已推送历史。
- **运维注意**：三远端以 `main` 为唯一基准；发布线不要再从旧工作副本直推（CRLF/GBK 残留会制造假 diff），统一用 `git push <remote> main` 或从主线快进。
- 详细核对输出（SHA / ahead-behind / 差异 / 逐项处置 / 回滚追溯）见 `docs/mirror-unify.md`；复核：`git ls-remote <remote> refs/heads/main` 三远端一致、`git merge-base github/main gitcode/main` 有输出（= 统一提交）。
