# 灯台影子期到期评估（2026-12-26 · T-1333）

> 只读评估，不改任何默认开关、env 或配置；所有开关变更必须由用户拍板。
> 评估口径与阈值保持 runbook 原值：影子期 **336h**、误拆率 **严格 <5%**、知识注入连续 **14 夜** 有候选引用。不改历史报告数字。

## 1. 决策摘要（先看结论）

- **当前未到期，也不具备「到期可评估」条件**：脚本建议 **`insufficient_data_rerun`（数据不足需复跑）**。
- **知识注入 `KNOWLEDGE_INJECT_ENABLED=off`**（环境变量未设置，默认 off）：真实影子日志累计 **85.09h / 336h**，距到期还差 **250.91h**；覆盖 4 夜（12-19～12-22），4 夜均有候选引用（连续 4/14 夜），333 条记录共 999 次候选引用；`misdecompose_rate` 样本 **0 条**（全部为 null），无法证明误拆率 <5%。
- **预算硬顶当前配置是 `enforce=true`（已不在影子模式）**：`config/budget.yaml` 为 V14/T-1181 已开硬顶的状态，脚本如实报告 `mode=enforce`；仓库与数据根均不存在 `reports/budget_shadow.jsonl`（0 条真实预算影子流水），因此无法从流水复核 2026-12-22 报告里的 90.2h。
- **网关未恢复真实模型**：数据根 `beacon.yaml` 仍是联调配置 `llm_model: mock-chat`、`llm_url: http://127.0.0.1:18099/v1`，脚本判定 `gateway.mock=true / restored=false`；mock 数据不作真实成本校准依据。
- **是否到期**：否（知识注入差 250.91h；预算影子当前没有流水可算）。**是否可进入放行评审**：否。**缺什么**：真实网关恢复、真实模型影子日志继续累计到 336h、知识注入误拆率样本及连续 14 夜证据（预算侧当前已是 enforce，无影子流水）。
- **需要用户拍板**：是否继续保持预算 `enforce=true`（或回退影子）；是否在真实网关恢复后复跑影子校准；未来是否把知识注入从 off 改为 on。

## 2. 当前开关与真实状态

| 项 | 当前值 | 来源 / 证据 | 评估 |
|---|---|---|---|
| 预算硬顶 `enforce` | **true（enforce）** | `config/budget.yaml`（校验 valid，alert_threshold=0.8，over_limit_ratio=1.0） | 已不是影子模式；无 `budget_shadow.jsonl` 流水可校准 |
| 知识注入 `KNOWLEDGE_INJECT_ENABLED` | **off** | 进程环境未设置 → 默认 off（`knowledge_inject.inject_mode`） | 影子期未满 336h；连续 4/14 夜；误拆样本 0 |
| 真实 LLM 网关 | **未恢复（mock）** | `G:\dswork\duan-light-merge\.beacon-data\beacon.yaml`：`llm_model: mock-chat`、`llm_url: http://127.0.0.1:18099/v1` | mock 联调只验证链路，不计真实校准 |
| 知识注入影子日志 | 333 条（真实行 333，mock 行 0） | 仓内旧路径 `beacon/reports/knowledge_inject_shadow.jsonl`；数据根 `reports/` 下没有该文件（脚本 `legacy_location=true`） | 12-19T02:34:36Z ~ 12-22T15:40:10Z（85.09h） |
| 预算影子日志 | **缺失**（exists=false，0 条） | 数据根 `reports/budget_shadow.jsonl` 与仓库内均未找到 | 无真实流水，不伪造时长 |

## 3. 真实脚本输出快照

执行命令（只读，不落盘）：

```powershell
cd G:\dswork\duan-light-merge\.worktrees\scnet-win\T-1333
$env:PYTHONUTF8='1'
python scripts\shadow_review.py
python scripts\shadow_review.py --json
```

文本输出（2026-12-26T05:34Z 实跑，路径随运行环境）：

```text
灯台影子期到期评估（只读 · 2026-12-26T05:31:08Z）
数据根: G:\dswork\duan-light-merge\.beacon-data
开关: 预算 enforce=True (enforce) / 知识注入 off
网关: model=mock-chat url=http://127.0.0.1:18099/v1 mock=True restored=False
预算影子: exists=False entries=0 real=0 mock=0 累计=0.0h/336h 差=336.0h 夜数=0 到期=False
知识注入影子: exists=True records=333 real=333 mock=0 累计=85.09h/336h 差=250.91h 夜数=4 有引用夜=4 连续=4/14 候选引用=999 误拆率=None (样本=0) 到期=False
建议: 数据不足需复跑（mock/日志缺失/网关未恢复） [insufficient_data_rerun]
  - gateway_mock_not_calibratable
  - gateway_not_restored
说明: 本脚本只读，不修改任何开关/配置；开关变更须用户拍板。
```

JSON 关键字段（实跑摘要）：

| 字段 | 实跑值 |
|---|---|
| `switches.budget.enforce / mode` | `true / enforce`（`valid=true`） |
| `switches.knowledge_inject.mode` | `off`（`source=default_off`） |
| `gateway.mock / restored` | `true / false`（`llm_model=mock-chat`、`:18099`） |
| `budget_shadow.exists / real_entries / hours_accumulated` | `false / 0 / 0.0` |
| `knowledge_inject.records_total / real_records / mock_records` | `333 / 333 / 0` |
| `knowledge_inject.first_ts ~ last_ts` | `2026-12-19T02:34:36Z ~ 2026-12-22T15:40:10Z` |
| `knowledge_inject.hours_accumulated / remaining_hours` | `85.09 / 250.91` |
| `knowledge_inject.nights_count / nights_with_refs` | `4 / 4`（12-19、12-20、12-21、12-22） |
| `knowledge_inject.candidate_refs / records_with_candidates` | `999 / 333`（候选覆盖率 1.0） |
| `knowledge_inject.misdecompose.sample_count / ok` | `0 / null` |
| `knowledge_inject.streak_nights / min_nights` | `4 / 14` |
| `knowledge_inject.expiry_at / expired` | `2027-01-02T02:34:36Z / false` |
| `conditions.gateway_restored / data_sufficient` | `false / false` |
| `conditions.missing` | `gateway_mock_not_calibratable`、`gateway_not_restored` |
| `recommendation.code / human_approval_required` | `insufficient_data_rerun / true` |
| `read_only / auto_switch_change` | `true / false` |

候选引用分布（按被引次数）：`K-SEED-009` 274、`K-SEED-023` 273、`K-SEED-019` 255、`K-SEED-001` 40、`K-SEED-002` 40、`K-SEED-012` 38、`K-SEED-011` 20、`K-SEED-017` 20、`K-SEED-025` 20、`K-SEED-014` 19。

与历史报告的差异（只解释，不改历史）：
- `docs/万序四能力达成报告.md` 2026-12-22 时点记录「预算影子 90.2h/336h、知识注入影子 79.9h/336h」，该历史数字保持不动。
- 本次脚本按「日志最早真实时间戳 → 最晚真实时间戳」计算，并已包含 12-22 后续新增记录：知识注入由报告时的 279 行增长到 333 行、时长 85.09h；预算影子流水当前不存在，故本次为 0h，不对 90.2h 做续算或伪造。

## 4. 放行条件清单（影子 → 开启前必须逐项满足）

### 4.1 预算硬顶（影子 → enforce）

判据：
1. 真实网关/真实模型下影子期累计 **≥336h**（mock 联调数据不计，不伪造时长）；
2. 三级预算（goal/team/agent）影子流水完整可导出，告警阈值（80%）与超限（100%）比值经真实用量校准，超限影子只告警不熔断、无漏记/重复记账；
3. 当前配置已为 `enforce=true` 的现状需用户确认是保留还是回退影子（脚本只报告，不自动改）；
4. 开关变更须 **用户明确拍板**，脚本不得自动改 env/配置；变更记录审计留痕。

回滚：
- 把 `config/budget.yaml` 的 `enforce` 改回 `false`（配置热加载），确认预算超限不再调用 `circuit_breaker`（仅告警 + 影子日志），保留快照/审计证据；
- 验证 `beacon.budget.load_budget_config()` 返回 `enforce=false`、`valid=true`，并复核下一轮用量日志 `action=shadow_alert`。

### 4.2 知识注入（off → on）

判据：
1. 真实网关/真实模型下影子期累计 **≥336h**（mock 数据不计）；
2. 连续 **≥14 夜** 有候选引用且无误拆劣化（复用 `verify_streak` 口径：`misdecompose_rate = healed / (auto_published + escalated + healed)`，严格 **<5%**，不允许事后调阈值）；
3. 候选引用统计可追溯（当前 333 条/999 次已可统计），双轨可见性/私有 **0 泄漏** 回归通过；
4. 开关变更须 **用户明确拍板**，脚本不得自动改 env/配置；开启后每夜 ≥1 条分解真引用（同 `knowledge_inject.canary_ready` 的 `on_criterion_ok`）。

回滚：
- 立即把 `KNOWLEDGE_INJECT_ENABLED` 改回 `off`（默认 off），确认 prompt/context 与 V10 基线逐字节一致、只写影子日志；
- 复核当夜误拆率、双轨可见性与私有数据泄漏回归（必须 0 泄漏），异常时保留影子日志与审计事件。

## 5. 现状结论（如实）

- **未到期**：知识注入 85.09h/336h，差 **250.91h**，连续 4/14 夜；预算影子无流水。
- **数据不足**：`misdecompose_rate` 样本 0 条，无法判定误拆率 <5%；数据根网关仍是 mock-chat（18099），真实网关未恢复。
- **当前动作**：继续观察，等真实网关恢复后复跑真实模型影子校准；先补齐预算影子流水（如仍要按影子期评估）与知识注入误拆率采样；到期且条件全部满足后，再进入放行评审并由用户拍板开关变更。
- 本工具与文档均未修改任何默认开关、阈值、历史报告数字或生产配置。

---

## 6. 2026-12-28 复跑记录（T-1349，只读）

> 本节只追加 2026-12-28 的复跑事实与逐条判定，不改动第 1–5 节 2026-12-26 的历史快照数字与结论。
> 未改任何开关/配置/阈值；未伪造影子时长、未把 mock/示例配置计入真实；开关变更仍须用户拍板。

### 6.1 本次复跑环境与命令

- 执行机：`fb98`（Linux 无头执行环境，工作树 `/home/skywalk/.hive/wt/T-1349`，基线 `main`）；
- 命令：`python scripts/shadow_review.py --json`（只读，不落盘）；
- 数据根：本机没有 Windows 数据根 `G:\dswork\duan-light-merge\.beacon-data`，也没有 `.beacon-data` 或真实影子日志（`reports/budget_shadow.jsonl`、`reports/knowledge_inject_shadow.jsonl` 均不存在），脚本按仓库根与仓内配置评估。**本机 0h 表示「本机无日志」，不是影子累计归零**。

### 6.2 本次脚本关键输出（fb98，2026-12-28T01:49Z）

| 字段 | 本次实跑值 |
|---|---|
| `switches.budget.enforce / mode` | `true / enforce`（`valid=true`，来源 `config/budget.yaml`） |
| `switches.knowledge_inject.mode` | `off`（环境变量未设置 → 默认 off） |
| `gateway.source_is_example / mock / restored` | `true / false / false`（仅回退到 `config/beacon.example.yaml`，不是真实部署配置；`reasons=gateway_config_is_example`） |
| `budget_shadow.exists / entries_total / hours_accumulated / remaining_hours` | `false / 0 / 0.0 / 336.0` |
| `knowledge_inject.exists / records_total / hours_accumulated / remaining_hours` | `false / 0 / 0.0 / 336.0` |
| `knowledge_inject.nights_count / nights_with_refs / streak_nights` | `0 / 0 / 0`（`min_nights=14`） |
| `knowledge_inject.candidate_refs / misdecompose.sample_count / misdecompose.ok` | `0 / 0 / null` |
| `conditions.missing` | `gateway_config_missing_or_example`、`gateway_not_restored`、`knowledge_shadow_log_missing_or_empty` |
| `recommendation.code / label` | `insufficient_data_rerun / 数据不足需复跑（mock/日志缺失/网关未恢复）` |
| `read_only / auto_switch_change` | `true / false` |

脚本修正（本轮，仍只读）：旧版在数据根与仓库都没有 `beacon.yaml` 时会回退到 `config/beacon.example.yaml`，并把示例模型误报为「真实网关已恢复（`restored=true`）」；本轮已修正为 `source_is_example=true` 且 `restored=false`，并在 `missing` 中加入 `gateway_config_missing_or_example`，避免把示例配置当作恢复证据。

### 6.3 最新真实数据快照（Windows 数据根，2026-12-26T05:31Z，T-1333）

本机无法读取 Windows 数据根；下列为最近一份真实快照（原样保留在第 1–3 节），任务卡（2026-12-28 创建）记录本轮复跑仍为该状态：

| 项 | 真实快照值 |
|---|---|
| 预算硬顶 `enforce` | `true`（enforce，已非影子；无 `budget_shadow.jsonl` 流水） |
| 知识注入 `KNOWLEDGE_INJECT_ENABLED` | `off`（默认） |
| 知识注入影子时长 | `85.09h / 336h`，距到期差 `250.91h`，到期时间 `2027-01-02T02:34:36Z` |
| 覆盖夜数 / 连续夜 | `4 / 14`（12-19～12-22，4 夜均有候选引用） |
| 记录 / 候选引用 | `333` 条 / `999` 次 |
| 误拆率样本 | `0` 条（`sample_count=0`，`ok=null`） |
| 网关 | `llm_model=mock-chat`、`llm_url=http://127.0.0.1:18099/v1` → `mock=true`、`restored=false` |
| `recommendation.code` | `insufficient_data_rerun`（数据不足需复跑） |

### 6.4 放行条件逐条判定（2026-12-28，no-go）

| 放行条件 | 当前判定 | 依据 |
|---|---|---|
| 真实网关恢复（非 mock） | **未满足** | 真实数据根仍为 `mock-chat:18099`（`mock=true/restored=false`）；本机无数据根，回退示例配置不算恢复 |
| 真实模型影子累计 ≥336h | **未满足** | 知识注入 `85.09h/336h`，差 `250.91h`；预算硬顶已 `enforce=true` 且无影子流水（0h）；本机无日志（0h） |
| 连续 ≥14 夜有候选引用 | **未满足** | `4/14`（12-19～12-22） |
| 误拆率严格 <5% 且有足够样本 | **未满足** | 样本 `0` 条，`ok=null`，无法证明 <5% |
| 是否可进入放行评审 | **否** | `recommendation=insufficient_data_rerun`，需真实网关恢复并继续累计 |

**结论：继续观察 / 数据不足（no-go）**。知识注入保持 `off`，预算硬顶保持 `enforce=true`；本轮未改任何开关、配置或阈值，未把 mock/示例/内部模拟计入真实时长。下一步：真实网关恢复后在真实数据根复跑影子校准，补齐误拆率样本与连续 14 夜证据，再由用户拍板是否进入放行评审。