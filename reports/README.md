# 灯台 Beacon · reports/ 目录规范

`reports/` 存放灯台夜跑的可核验产物与验收口径说明；本文件是唯一随卡提交的目录说明，夜跑产物目录（`reports/night-<date>/`）通过 `.git/info/exclude` 做本地归档，不入库、不写任何 token / 密钥。

## 目录布局

```
reports/
├── README.md                 # 本文件：产物规范与 P0 验收口径
└── night-<YYYY-MM-DD>/       # 一次真夜跑的完整产物（按日期命名）
    ├── preflight.json        # `beacon preflight --json` 输出（脱敏，无令牌值）
    ├── run_night.json        # `beacon run-night --json` 输出（含 runs/published/closed/stats/errors）
    ├── run_night.log         # run-night 人类可读输出
    ├── daily.md              # 晨报原文（「昨夜灯台值守：领 X 卡、完 Y 张、失败 Z 张」）
    ├── beacon.log            # 审计日志副本（JSON lines，自动动作/审批记录）
    ├── orchestrator_state.json # 编排状态副本（published / closed）
    ├── hive_cards.json       # 本夜相关 hive 卡片列表（真 hive 输出）
    ├── hive_results/
    │   └── <T-XXXX>.json     # 每张卡的 `hive result <tid> --json` 真结果（含 verify_strength）
    ├── lightmem_records.json # 真 lightmem 写入记录（memory_id / visibility=tenant / tags / fact）
    └── verify.json           # `scripts/verify_night_run.py` 结构化验收结论
```

## 产物生成方式

1. `scripts/run_night.sh` 先跑 `beacon preflight --json`；预检未通过立即退出，绝不启动夜跑。
2. 预检通过后执行 `beacon run-night --json`，随后把数据根的 `reports/daily.md`、`beacon.log`、`state/orchestrator.json` 及 `evidence/` 下的真服务证据归档到 `reports/night-<date>/`。
3. `scripts/verify_night_run.py reports/night-<date> [--json]` 读取产物并输出结构化验收结论。

环境变量约定：

- `BEACON_CODE_ROOT`：含 `beacon` 包的代码根（V-1 夜跑器代码）。
- `BEACON_DATA_ROOT`：`goals/`、`drafts/`、`results/`、`state/`、`reports/` 所在数据根。
- `BEACON_REPORT_DIR`：产物目录，默认 `$BEACON_DATA_ROOT/reports/night-<date>`。
- 令牌只从环境变量读取（`BEACON_LIGHTMEM_TOKEN` / `BEACON_HARNESS_TOKEN`），绝不写入仓库、日志或 `reports/`。

## 真夜跑证据要求（禁止 mock 冒充）

- `preflight.json`：必须来自真 hive CLI / 真 lightmem `/health` / 真 lightharness `/health` / 真 hiveteam `/api/status` / 真 gitea `/api/v1/version` 的只读探针且 `ok=true`。
- `hive_cards.json` 与 `hive_results/<tid>.json`：必须来自真 hive 协调仓/集群的任务列表与结果（`hive result <tid> --json`）；完成卡的 `verify_strength` 必须为 `strong-pass`。
- `lightmem_records.json`：必须来自真 lightmem `POST /memories` 的响应记录；每张完成卡的 `memory_id` 非空且 `visibility="tenant"`。
- `daily.md`：必须由 V-1 `report.py` 真实落盘，包含「昨夜灯台值守：领 X 卡、完 Y 张、失败 Z 张」。
- `beacon.log`：必须来自真夜跑编排审计日志；分解阶段的人审属于例外，但人审必须有 `draft.approve` 记录，审批之后不得再有人工动作。
- 真夜跑若失败（`claimed < 5` 或 `done < 5` 或出现人工干预），必须如实保留产物并在总结写明根因与卡住位置，**不得调低验收口径或用 mock 数据补齐**。

## P0 硬门禁验收口径（`verify_night_run.py`）

| 判据 | 要求 | 失败处理 |
| --- | --- | --- |
| 领卡数 `claimed` | ≥ 5（本夜 `hive_cards.json` 去重卡数） | 未通过，列原因 |
| 完成数 `done` | ≥ 5（每张同时满足 hive strong-pass + lightmem 证据） | 未通过，列原因 |
| hive 验证 | 每张完成卡 `hive_results/<tid>.json` 为 `verify_strength=strong-pass`（或 verify entries 全 0 且含 strong） | 该卡不计 done |
| lightmem 沉淀 | 每张完成卡有 `memory_id` 且 `visibility=tenant` | 该卡不计 done |
| 晨报 | 含「昨夜灯台值守：领 X 卡、完 Y 张、失败 Z 张」，且 X≥5、Y≥5 | 未通过 |
| 零人工干预 | 分解人审除外：人审草稿须有 `draft.approve` 审计记录，审批后无人工动作；自动路径有 `auto_decompose.auto_publish` 记录；完成卡有 `closer.close` 记录 | 未通过 |
| 失败记录 | 失败/超时/阻塞卡如实列出（`failed`、`failures`），**记录不否决** | 仅展示，不单独否决 |

退出码：`0` 通过；`1` 门禁未通过；`2` 产物目录不存在。

## 输出字段（`verify_night_run.py --json`）

- `ok`：总门禁是否通过
- `claimed` / `done` / `failed`：领卡、完成、失败计数
- `failures`：失败卡列表（记录不否决）
- `cards`：逐卡明细（`card_id` / `done` / `verify_strength` / `memory_id` / `visibility` / `problems`）
- `daily`：晨报匹配结果（`claimed` / `done` / `failed`）
- `zero_human`：零人工结论（人审草稿、审批记录、人工动作、原因）
- `checks`：`preflight_ok` / `claimed_ok` / `done_ok` / `results_ok` / `memories_ok` / `daily_ok` / `zero_human_ok`
- `reasons`：未通过原因列表