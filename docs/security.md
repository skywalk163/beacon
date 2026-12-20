# T-1053 · 全链路安全审计自证（五条治理）

审计工具均只读，不修改产物、不写仓外文件；测试令牌全部为 `SYNTHETIC*` 明显合成假值，不含真实密钥。

## 1. 五条治理逐条自证

| 治理条 | 代码位置 | 验证命令 | 真结果（2026-12-18 本机） |
|---|---|---|---|
| 审批分级 | `config/risk_rules.yaml`（high/low 词表 + 凭据类 high）、`beacon/auto_decompose.py::classify_risk/process`、`beacon/approval.py` | `python -m pytest -q tests/test_auto_decompose.py tests/test_approval.py` | `31 passed`：高风险留人审、低风险自动通道/自愈、待审队列状态流转全绿 |
| 权限边界 | `beacon/audit.py::check_write_path/audit_workspace`（自动写入白名单 + Hive 卡形态约束） | `python -m pytest -q tests/test_security_audit.py`；`python -m beacon.audit --root .` | `8 passed`；真实仓干净工作区审计 `0` 越界；合成样本命中 `beacon/orchestrator.py`、`../outside.txt`、`tests/test_hack.py`、`config/hacked.yaml` 越界清单 |
| 密钥不进仓 | `scripts/security_scan.py::scan_text/scan_repo`（9 类正则 + 高熵令牌检测 + 白名单显式标注） | `python scripts/security_scan.py --root .` | 扫描 `86` 文件：`疑似泄露 0 条`；白名单命中 `37` 条均带原因（`tests/` 合成假值 fixture、`api-key` 路径文本）→ `OK（零非白名单泄露）`；合成泄漏样本命中 `LEAK beacon/leak.py:2/3/4/5` 且退出码 `1` |
| 可审计 | `beacon/log.py::audit/_redact`（JSONL，敏感键值 → `***`）、`beacon/audit.py`（state + beacon.log + git status 三源交叉） | `python -m pytest -q tests/test_security_audit.py` | `8 passed`；state/log/git 任一来源的越界路径都进入 `OUT_OF_BOUNDS` 清单；审计前后目录字节与 mtime 不变（只读断言） |
| 熔断 | `beacon/circuit_breaker.py::CircuitBreaker`（阈值触发/快照/人工恢复）、`beacon/alert.py::send_alert`（critical 升级/URL+token 脱敏） | `python -m pytest -q tests/test_security_audit.py tests/test_circuit_breaker.py` | 安全审计 `8 passed` + 熔断单测 `13 passed`：连续失败 2 次触发，快照含 `in_flight=["T-9001"]`/`log_tail`/`reason`/`thresholds`；告警升级 critical 且告警/正文/日志/消息体/URL 无合成密钥；`recover(operator)` 后 `auto_mode=true`、`allow_auto=true` |

## 2. 密钥扫描真实输出（摘录）

```text
$ python scripts/security_scan.py --root .
扫描文件 86 个；疑似泄露 0 条；白名单命中 37 条
WHITELISTED beacon/llm_client.py:14 [api_key_path_mention] ~/.***(len=29) -- api-key 路径文本（只含路径/文件名，非密钥值）
WHITELISTED tests/test_llm_reqtrace.py:40 [openai_sk] sk-*** (len=38) -- 测试合成假值 fixture（OWASP 风格假令牌，非真实凭据）
结果：OK（零非白名单泄露）
```

- 检测规则覆盖：`sk-` 前缀、`Bearer <值>`、`api_key/api-key` 赋值、`gitea_token`、GitHub/GitLab/Slack 令牌、私钥块、通用 `secret/token/password` 赋值，以及长度 ≥24、Shannon 熵 ≥4.3（hex ≥3.7）且含数字+字母的随机串；路径/环境变量/占位符降噪。
- 命中输出只给 `文件:行号` 与掩码（前缀+长度），不回显完整疑似密钥；发现非白名单泄露时退出码 `1`。
- 白名单不是静默忽略：命中项仍逐条输出 `WHITELISTED` 与原因。

### 2.1 上下文字段白名单（T-1059：git SHA / 租约 ID / 系统标识非密钥）

高熵规则不能把合法的 hex 标识符当密钥。`scripts/security_scan.py::_context_whitelist_reason` 采用 **JSON key 上下文 + 值形态** 双条件白名单（两者同时满足才放行）：

| key 上下文 | 值形态（必须完整匹配） | 含义 |
|---|---|---|
| `head` / `base` / `parent` / `commit` / `sha` | `^[0-9a-fA-F]{40}$` | git commit SHA |
| `lease_id` / `fence` / `claim_fence` / `result_fence` | `^[0-9a-fA-F]{32}$` | hive 租约 / fencing token |
| `memory_id` / `task` / `card_id` / `agent` | `T-<数字>` / `mem-...` / 小写字母数字 `._-` 标识符 | 系统标识符 |

- 只认相邻的 JSON 键值（`"head": "..."`）；命中仍逐条输出 `WHITELISTED ... -- 上下文字段白名单：head 为 git SHA（40 位 hex），非密钥`，不静默跳过。
- 覆盖 `reports/night-2026-12-17-nogateway/hive_results/*.json` 这类真值机产物，但**不按路径/长度一刀切**：同产物目录里不在白名单的 key（如 `blob`/`payload`）或无 key 上下文的裸 32/40 位 hex 仍判 `LEAK`；把真密钥塞进 `head` 字段（如 `sk-...`，非 40 位 hex）不满足形态条件，仍会命中 `openai_sk`/高熵规则。
- 反证（2026-12-18 macOS 实跑）：合成 hive_result 产物（`head` 40hex + `lease_id` 32hex）→ `扫描文件 1 个；疑似泄露 0 条；白名单命中 2 条 ... 结果：OK（零非白名单泄露）` exit=0；同目录注入 `"head": "sk-<合成假密钥>"`（完整值不入文档） → `LEAK .../T-1014.json:2 [openai_sk] sk-*** (len=32)`，`结果：FAIL` exit=1。
- 当前 beacon 仓真扫描（macOS，无真夜跑产物）：`python scripts/security_scan.py --root .` → `扫描文件 90 个；疑似泄露 0 条；白名单命中 43 条`、`结果：OK（零非白名单泄露）` exit=0；`tests/test_security_audit.py` 11 passed。

## 3. 越界写入审计真实输出

允许自动写入范围：`goals/`、`drafts/`、`results/`、`reports/`、`state/`、`evidence/`、`beacon.log`、`alerts.jsonl`，以及 Hive 卡片 `tasks/<project>/T-<数字>.md`；其它路径一律视为越界。

```text
$ python -m beacon.audit --root .
审计根目录：...
检查路径 0 条；越界 0 条（当前干净工作区无运行态 state/log 写入）
结果：OK（自动动作零越界写入）
```

负向用例（`tests/test_security_audit.py`）注入 `written_paths`、`beacon.log` 与 `git status` 中的越界路径，输出 `OUT_OF_BOUNDS source=log/git ... reason=out_of_bounds_write|out_of_bounds_root`，退出码 `1`；`orchestrator_state.json` 文件名在 `state/` 与仓根均兼容发现。CLI 参数：`--state`、`--log`、`--hive-dir`、`--no-git`、`--json`。

## 4. 熔断现场取证演练样例

- 触发：`CircuitBreaker(fail_threshold=2, in_flight_provider=hive_in_flight)`，连续两次 `record_failure("任务 A/B 超时")` → `open=true`、`auto_mode=false`、`allow_auto()=false`。
- 现场快照 `state/circuit_snapshot_<ts>.json` 含：`reason="连续失败 2 次：任务 B 超时"`、`thresholds={"fail_threshold":2,"alert_threshold":10}`、`in_flight=["T-9001"]`（真实扫描临时 hive 卡得到，`done` 卡 T-9002 不入列）、`log_tail`（含 `circuit.open` 审计行）。
- 脱敏：触发前审计日志中 `token=<合成值>` 落盘为 `"token": "***"`，快照 `log_tail` 与日志全文均不含该值；`send_alert(..., circuit_open=True)` 升级 `critical`，告警 JSONL、`beacon.log`、飞书卡片消息体与签名均不含合成 token / webhook URL 末段密钥。
- 恢复：`recover(operator="SRE-oncall")` → `open=false`、`auto_mode=true`、`allow_auto()=true`，追加 `circuit.recover` 审计；恢复后单次失败仅计数 1，不再次熔断。

## 5. 遗留风险

- 熔断 `reason` 文本由调用方拼装，`beacon/circuit_breaker.py` 未在本卡允许修改路径内，未对 reason 内的自由文本做额外脱敏；调用方不得把凭据拼进失败原因（日志字段级脱敏已覆盖 `token/secret` 键）。
- 扫描器白名单 `tests/` 假定测试目录只含合成假值；若未来真实密钥误入测试目录，需人工复核 `WHITELISTED` 清单（当前已逐条展示）。
- 越界审计的 `git status` 覆盖当前工作区变更；开发者在任务分支上的源码修改会被如实列为越界（本卡交付提交后工作区干净，审计为 0）。
