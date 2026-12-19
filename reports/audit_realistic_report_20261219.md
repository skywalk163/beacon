# 灯台 Beacon · 贴近现实的自动化验收报告

> 日期：2026-12-19 ｜ 工具：`scripts/audit_realistic.py`（只读，不改产品代码）｜ 基线：commit 61e5a43 / 1004 passed

## 一、方法与原则

不满足于单元测试全绿，用**真实 CLI、真实夜跑产物、真实配置文件、真实模块调用**做 6 组巡检，专找单测覆盖不到的缺口：

1. 真实 CLI 端到端（add → status → drafts → approval）
2. 真实夜跑产物用官方验收器复验（自动选对产物）
3. 新模块接线扫描（V10「造好没接」坑）
4. 配置热加载与跨模块一致性（org/permissions/budget/data_policy）
5. 影子期状态（两个开关 + 真实日志）
6. 跨模块权限判定同源（access_control vs permissions.can）

## 二、巡检结果

| 级别 | 区域 | 发现 | 判定 |
|---|---|---|---|
| INFO | night | 夜跑产物 run_night.json + run_night_resume.json 两阶段并存 | 已让审计脚本按「晨报 done 数 + closed 数」自动选对产物，非产品缺陷 |
| INFO | wiring | V12/K-3 质量门已接线（knowledge_feedback 调用） | 正常 |
| INFO | shadow | 知识注入影子日志 70 条在增长 | 正常，影子期运作中 |
| **GAP** | wiring | **V14/S-2 岗位隔离闸门（access_control）未接入主链路** | 卡面写「接入另卡」但另卡未发——真实缺口 |
| **GAP** | wiring | **V14/S-5 合规驾驶舱（compliance）无 CLI/控制台入口** | 数据层已落地但无消费入口——真实缺口 |
| **GAP** | wiring | **V12/K-5 反馈闭环（knowledge_feedback）未接入夜跑主链路** | 卡面 summary 说主链路接线不在允许路径——真实缺口 |

## 三、深挖过程（两个曾被误判的"疑似缺陷"，已排除）

### 3.1 晨报「领 0 卡」疑似 bug —— 排除
- 现象：`night-2026-12-18` 的 `daily.md` 写「领 0 卡、完 0 张」，但 `orchestrator_state.json` 有 5 张 closed。
- 深挖：`run_night.json` 显示 `iterations=1, published=0, closed=0, stop_reason=goals_done`——该夜本就无新卡；state 里 5 张是更早夜跑（V8）的历史状态。
- 对照：`night-2026-12-17-nogateway` 的 `run_night_resume.json` 才是真收口那次（closed=5, stats=5/5/0, 晨报 5/5/0），官方验收器 `verify_night_run.py` 判 `ok=true`。
- 结论：晨报 0 是**正确**的（本夜无新收口）。根因是审计脚本选错产物目录；已修脚本按晨报 done 数自动选对。
- 副产品：确认 `verify_night_run.py` 以 `hive_cards.json` + 晨报为准，不依赖 `run_night.json` 的 stats——验收器设计正确。

### 3.2 `run_night.stats` 只算本轮增量 —— 设计如此，非 bug
- 用 `repro_stats_drift.py` 复现了「state.closed 有 5 张但 run_night.stats=0」。
- 查 `test_manual_recover_then_continue_after_circuit_trip` 显式断言 `stats={claimed:1, done:1}`——**「只统计本轮新收口」是有意语义**（每夜交接口径）。
- 结论：不改。

## 四、结论与建议

灯台在「真实跑」层面没有发现功能性 bug；3 个 GAP 全是**已知分卡的接线遗留**——模块和判据都造好了，但主链路尚未调用。这正是 V10 已经踩过并专门立卡修过的坑（`T-1060~T-1063` 把成本账本/质量门接进主链路）。

建议发 3 张接线卡（不新增功能，只做主链路调用 + 端到端判据）：
1. `access_control` 接入派活器/编排器：派单前 `guard_invoke_agent`，收口前 `guard_read_goal`；
2. `compliance` 接入 CLI 合规视图：`beacon compliance` 打印六维快照；
3. `knowledge_feedback` 接入夜跑收口：closer 沉淀后对知识条目应用反馈。

## 五、产物
- 审计脚本：`scripts/audit_realistic.py`（只读，可重复运行）
- 结构化结果：`reports/audit_realistic_20261219.json`
- 复现脚本：`scripts/repro_stats_drift.py`（stats 语义验证）
