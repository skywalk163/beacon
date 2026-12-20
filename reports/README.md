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
## 有网关 vs 无网关：证据口径说明（W-5 / T-0970）

T-0960 的真夜跑（`reports/night-2026-12-17/`）通过临时兼容网关（lightharness 60282 / lightmem 18444）翻译协议才过了 P0 门禁；W-1~W-4 修复后必须关掉全部兼容网关，只靠灯台代码直连真服务再跑一夜，产物目录命名为 `reports/night-<date>-nogateway/`。两类证据口径差异如下：

| 判据 | 有网关（T-0960，历史参考） | 无网关（T-0970 必须满足） |
| --- | --- | --- |
| lightharness URL | 可为 `:60282` 协议翻译网关 | 必须为真实端口（如 `127.0.0.1:60270`），不得出现 60282 类端口或 `/gateway` `/compat` `/translate` 路径 |
| lightmem URL | 可为 `:18444` schema 兼容网关 | 必须为 `:18443`（真 lightmem 原生端口），不得出现 18444 |
| 鉴权头 | 网关可把 `X-Auth-Token` 翻译成 `Authorization: Bearer` | lightharness 原生 `X-Auth-Token`；trace 中出现 `Authorization` 判为翻译痕迹 |
| 请求字段 | 网关可把 `content` 翻译为 `fact` 等 schema | lightmem payload 原生字段：`tenant_id/user_id/memory_kind/fact/visibility/permission/tags`；不得含旧 `content`；响应含 `memory_id` |
| lightharness 会话 | 网关注入最近 session_id | chat payload 自身带 `session_id` |
| 网关声明 | 无要求 | 产物顶层 JSON / `gateway.json` 记录 `gateway_used: []`（非空或缺失均判红） |
| 请求 trace | 无要求 | `service_requests.jsonl` 每行一条脱敏请求记录（只写 URL、header 名、payload/response 字段名，**不写 token 值**） |

### 无网关产物新增文件

`reports/night-<date>-nogateway/` 在原有 P0 产物基础上，必须包含：

```
├── gateway.json              # {"gateway_used": []}（也可写在 run_night.json/preflight.json 顶层）
└── service_requests.jsonl    # 脱敏请求 trace，至少各 1 条 lightharness / lightmem 记录：
                              # lightharness: url + header_names 含 X-Auth-Token + payload_keys 含 session_id
                              # lightmem:   url 端口 18443 + payload_keys 含 fact/tenant_id/user_id/
                              #             memory_kind/visibility/permission/tags + response_keys 含 memory_id
```

### 证据由谁产出（T-0970 接线，禁止手写）

- `service_requests.jsonl`：由 `beacon/reqtrace.py` 在真实请求发出时自动追加
  （`harness_client._post` 记 lightharness、`closer._default_poster` 记 lightmem；
  只记字段名，不记 token 值）。run_night.sh 设 `BEACON_TRACE_PATH` 指向数据根
  `evidence/service_requests.jsonl`，跑完归档进产物目录；每次夜跑全新 trace。
- `gateway_used: []`：由 `beacon run-night` 顶层结果写入（beacon 自身无兼容网关
  代码路径），随 `run_night.json` 归档。
- 以上两个证据均不得手写或事后伪造；缺证据时 `verify_nogateway.py` 会如实判红
  （`request_trace_missing` / `gateway_used_field_missing`）。

### 验收命令

```sh
python scripts/verify_nogateway.py reports/night-<date>-nogateway --json
```

- 判据 = P0 硬门禁（复用 `verify_night_run.py`）+ 零网关判据（真实端口 / 原生契约 / `gateway_used: []` / 无翻译痕迹）。
- 退出码：`0` 通过；`1` 未通过（`reasons` 中以 `p0:` 前缀区分 P0 原因、`nogateway:` 前缀区分零网关原因）；`2` 产物目录不存在。
- 若真夜跑未达标，必须保留原始产物并如实记录缺口，不得用 mock 或兼容网关冒充直连，也不得调低口径。

> AI生成

## 真夜跑去网关实测摘要（T-0979，2026-12-17）

- 产物目录：`reports/night-2026-12-17-nogateway/`
- 预检：`preflight.json` ok=true（5/5）；lightharness `http://127.0.0.1:60270/health`，lightmem `http://192.168.0.88:18443/health`
- 领卡/完成：领 5 卡（T-1013、T-1014、T-1015、T-1016、T-1017）、完 5 张、失败 0 张；每卡 `verify_strength=strong-pass`
- lightmem 真写入 memory_id（visibility=tenant）：
  - T-1013 `001a2843e1cbc43907281af901eb9`
  - T-1014 `001a2843ec6b448df07368413abbc`
  - T-1015 `001a2843f70ea861b3c4b0f163f6c`
  - T-1016 `001a28440323db6615d38d77d4e6a`
  - T-1017 `001a28440e4bdf496c7d076e4a72d`
- 零人工：5 张草稿均走 `auto_decompose.auto_publish`；审计含 5 条 `closer.close`；人工动作 0 条
- 零网关：`gateway_used=[]`；`service_requests.jsonl` 含 2 条 lightharness（`X-Auth-Token`、chat 带 `session_id`）与 5 条 lightmem（原生字段、端口 18443、响应含 `memory_id`）；产物中无 60282/18444 引用
- 晨报原文：`昨夜灯台值守：领 5 卡、完 5 张、失败 0 张`
- 验收：`verify_nogateway.py --dir reports/night-2026-12-17-nogateway` rc=0；`verify_night_run.py` rc=0（见 `verify_nogateway.json` / `verify.json`）
- 运行说明：Windows 上 `sh scripts/run_night.sh` 的 MSYS 路径转换使 `PYTHONPATH` 不可用，本夜采用与脚本等价的 CLI 步骤（preflight → run-night → 归档 → 验收）直跑。`run_night.json` 保留首轮自动分解/发布记录（5 张草稿、`gateway_used=[]`），`run_night_resume.json` 为真实 worker 完成 5 卡后的续跑收口记录（closed 5、stop_reason=goals_done）。
