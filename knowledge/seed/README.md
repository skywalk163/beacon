# 灯台 Beacon · 种子知识录入规范（V12 / K-0）

`knowledge/seed/seed_entries.jsonl` 是共脑（知识库）冷启动的人工种子库。每一行是一条
UTF-8 JSON 对象，**不允许多行对象、不允许空行**；读取时按 `utf-8` 解码、`json.loads`
逐行解析。

冷启动期（种子库上线、夜跑自动抽取样本质量尚未验证）执行以下硬策略：

- 人工录入的种子条目（`origin="manual_seed"`）经字段校验通过后可入库；
- **夜跑自动抽取条目 100% 进入复核队列（`knowledge/review_queue.jsonl`），自动入库率恒为 0**；
- 自动抽取条目在复核通过前不得改写种子库。

## 字段定义

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `id` | string | 是 | 全局唯一，种子条目固定 `K-SEED-NNN`（三位序号） |
| `category` | string | 是 | 五类口径之一，见下表 |
| `title` | string | 是 | 一句话标题，≤ 80 字 |
| `content` | string | 是 | 可复用的知识正文：做法、判据或结论，自包含 |
| `source` | string | 是 | 来源定位（仓库文件路径 + 章节 / hive 卡号 / memory id），必须可回查，禁止编造 |
| `evidence` | string | 是 | 来源中的证据摘述（原文要点或真结果指标） |
| `confidence` | number | 是 | 置信度，范围 `[0, 1]`，保留两位小数 |
| `applicability` | string | 是 | 适用范围（什么场景、什么平台/模块下适用） |
| `status` | string | 是 | 生命周期状态；种子条目入库为 `admitted` |
| `origin` | string | 是 | 来源类型：`manual_seed`（人工录入）；自动抽取只能是 `auto_extract` 且进复核队列 |
| `org` | string | 否 | 归属组织，缺省 `default`（与 `beacon/paths.py` 口径一致） |
| `team` | string | 否 | 归属团队，缺省 `default` |

## 类别口径（与 V12/K-1 五类知识产品一致）

| `category` | 中文 | 判定口径 | 典型关键词 |
|---|---|---|---|
| `sop` | SOP | 可照着执行的步骤、检查清单、运维流程 | 步骤、预检、runbook、执行、检查 |
| `retrospective` | 复盘 | 一次真实事件/迭代的事后总结：改前改后对比与教训 | 复盘、回放、误拆率、改前、改后 |
| `failure_pattern` | 故障模式 | 可复现的故障现象 + 根因 + 处置 | 失败、红、超时、422、假红、根因 |
| `best_practice` | 最佳实践 | 跨场景推荐的工程做法或规范 | 统一、显式、可注入、配置不是代码 |
| `decision_record` | 决策记录 | 有约束力的定位/边界/架构决策及其理由 | 定位、决定、口径、不放开、契约 |

## 来源要求

1. `source` 必须能回查到仓内真实文件（`docs/`、`reports/`、`README.md`、
   `DEVELOPMENT_PLAN.md`、`beacon/*.py`、`config/*.yaml` 等）或真实 hive 卡号 /
   lightmem `memory_id`；**不接受「经验之谈」或无法回查的来源**。
2. `evidence` 必须写出该来源里的关键原文要点或真实指标，不能只重复标题。
3. 每条种子必须写清 `applicability`，避免把单机/单平台的结论误用为全局规则。
4. 置信度建议：有真机产物或测试固定口径佐证 0.9–0.98；仅文档约定 0.8–0.9；
   低于 0.8 的条目不建议作为种子入库（应进复核队列）。

## 冷启动策略（硬约束）

- 自动抽取（`origin="auto_extract"`）在冷启动期 **100% 进复核队列，0 条自动入库**；
- 复核队列复用 V12/K-3 质量门的 `knowledge/review_queue.jsonl`；
- 种子条目字段校验失败（缺来源、缺证据、缺适用范围、置信度越界、类别非法）一律拒收；
- 反证口径：删除任意一条种子条目的 `source` 字段，schema 校验测试必须变红。