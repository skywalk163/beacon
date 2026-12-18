# 灯台 Beacon · 开发计划

> 依据：`OPC-Autopilot编排器方案.html`（评审稿 2026-12-16）
> 项目：灯台 / Beacon，代码仓：`beacon`（`http://192.168.1.5:3000/skywalk/beacon`）
> 编排层定位：不写代码、不干活，只做五件事——收目标、拆任务、派卡片、看进度、收结果。
> 灯台与 lightharness 的关系是「灯台与灯」，而非「两盏灯」。

## 一、hive 任务卡一览

项目组 `beacon`，系列 `beacon-p0/p1/p2/p3`，卡号 T-0944 ~ T-0953。

| 卡号 | 阶段 | 内容 | 依赖 |
|---|---|---|---|
| T-0944 | P0-1 | 目标队列 goals/ + beacon CLI + 配置/日志骨架 | — |
| T-0945 | P0-2 | 分解器（人审版）：目标拆草稿 + 风险分级审批队列 | T-0944 |
| T-0946 | P0-3 | 派活器 + 看门狗：drafts 发布与四类异常值守 | T-0944 |
| T-0947 | P0-4 | 收口器 + 晨间日报 + 无人值守最小闭环验收 | T-0945 T-0946 |
| T-0948 | P1-1 | 账本：跨会话 token/成本/吞吐记账与卡片成本归属 | T-0944 |
| T-0949 | P1-2 | 晨报成本列 + agent ROI 周报 | T-0947 T-0948 |
| T-0950 | P2-1 | lightmem 异地备份：定时快照 + zfs send 容灾 | T-0944 |
| T-0951 | P2-2 | 恢复演练：只读派生恢复 + 备份 runbook | T-0950 |
| T-0952 | P3-1 | 自动分解放开：低风险直发 + 分级表 + 误拆自愈 | T-0947 |
| T-0953 | P3-2 | 熔断 + hiveteam 看板直连 | T-0947 T-0949 |
| T-0959 | V-1 | 真环境夜跑器：orchestrator 接真 provider + 连通性预检 + dry-run | — |
| T-0960 | V-2 | 真实夜跑执行 + P0 硬门禁验收证据（领≥5/完≥5/零人工） | T-0959 |

> 说明：前 10 张卡是「积木级完成」（231 单测全绿、代码落 main），但 P0 唯一硬门禁
> 「跑一夜 ≥5 张卡零人工干预」此前只在 mock（FakeHarness/FakeHive/FakePoster）里过。
> V-1/V-2 把这条验收从 mock 变成真 hive / 真 lightmem / 真 lightharness 上的证据。
>
> **V3 去网关化（T-0966~T-0970）**：V-2 真夜跑是靠 60282/18444 两个临时兼容网关
> 翻译协议才过的。W-1~W-4 把 6 个接线缺口焊死（harness 鉴权头/session_id/model/URL、
> lightmem schema、dispatcher --paths、主循环接熔断），W-5 补齐零网关验收器与证据生产者。
> **但真夜跑本体尚未执行**（T-0970 summary 明说），代码与验收器就绪，缺真跑。
>
> **V4 落地最后一公里（T-0978~T-0982）**：R-1 凭据/env 落地让 preflight 5/5 全绿；
> R-2 关网关真跑一夜（唯一硬门禁的真证据）；R-3 定时器接线让夜跑无人值守（方案核心命题
> 「你不在的时候公司是否还在运转」）；R-4 审批通道 D2（控制台人审回路）；
> R-5 日报通道 D3（webhook 投递 + 文件兜底）。
> **V4 已验收**：`reports/night-2026-12-17-nogateway/verify_nogateway.json` ok=true——
> 5 卡 strong-pass + 5 真记忆 + 零网关 + preflight 5/5，P0 硬门禁首次零网关真跑过关。
>
> **V5 值守可靠性（T-1018~T-1021）**：一夜成功不等于持续无人值守。发现关键风险——
> 定时器 `BeaconNightly` 拉起的是全新进程环境，拿不到手工注入的会话级 `BEACON_*` token，
> 明晚自动跑很可能 preflight 红却无人知。S-1 把凭据持久化（Credential Manager），
> S-2 清空 env 真触发定时器验证，S-3 告警升级闭环，S-4 三夜连跑 + 幂等 + 误拆率统计。
>
> **Windows 值机（2026-12-18）+ V6 解阻塞（T-1026~T-1028）**：值机发现值守死结——
> lightharness 端口/token 都随机、只在内存，preflight 硬门禁判红（4/5），夜跑拒绝启动。
> 但 beacon 自带 LLM 网关兜底（`llm_client.py`，默认 8326 网关 + api-key 文件，均已验证可用，
> 只需显式 `BEACON_LLM_MODEL=buddy/hy4flash-free`），分解根本不需要 harness token。
> 值机已装 lightmem 凭据（Credential Manager），并把发现写入 runbook 6.3.1/6.3.2。
> V6：X-1 让 preflight 认网关兜底（lightharness 降级为非硬门禁）、X-2 配置落值守+定时器、
> X-3 零 harness token 真触发复验。解完这个结，无人值守才真正成立。
>
> **V7 补缺（T-1038~T-1041）**：V6 的 X-3（doubao-mac，macOS）只交了合成测试，真触发没做，
> 且 summary 明确列出真触发前必须修的 3 个缺口：A) scheduler RunNow 的 credential.require 仍要求
> harness_token，零 token 会被拦；B) llm_client 网关请求未写 reqtrace、verify_nogateway 不认合法
> 8326 网关兜底；C) config.py 的 llm_*→env 映射缺失（X-2 越界未改）。Y-1/2/3 逐个补齐，
> Y-4 再做 Windows 值机真触发（零 harness token + 网关兜底）。T-1029 是 lightharness 原生编译卡，与 beacon 无关。
>
> **V7 已 land + 真触发实证（2026-12-18 11:00）**：T-1038~1041 全部 land 进 main。Windows 值机真触发
> BeaconNightly：preflight 6/6 degraded 绿（纯配置零 harness token）、run-night code=0、网关兜底分解
> 5 卡（T-1042~1046 已发布）——无人值守**核心链路真跑通**。但 RunNow 调裸 CLI run-night 不做归档+verify，
> 任务 result=1、无 night 归档目录/verify 证据。**V8（T-1047）**：RunNow 改调 run_night.sh 完整链路
> （归档+双 verify），重新真触发收口，拿到「任务 result=0 + verify_nogateway ok=true + 8326 trace」的最终证据。

## ✅ 项目状态：无人值守闭环已达成（2026-12-18）

**V8 收官实证**：T-1047 land 后，Windows 值机真触发 `BeaconNightly`（11:48:48）：
- 任务 `LastTaskResult=0`（此前 1 的错配已消除）；
- 产物 `G:\dswork\duan-light-merge\.beacon-data\reports\night-2026-12-18\` 齐全：
  preflight.json / credentials.json / run_night.json / service_requests.jsonl /
  hive_cards.json / hive_results/T-1013..1017.json / lightmem_records.json /
  daily.md / verify.json / verify_nogateway.json；
- `verify_nogateway.json`：`ok=true, reasons=[]`，`gateway_used=[]`，
  `fallback.llm_gateway={model: buddy/hy4flash-free, reachable: true, requests: 1, legal_requests: 1, harness_degraded: true}`；
  trace 6 条（1 llm_gateway + 5 lightmem 原生 18443），无兼容网关痕迹；
- `verify.json`：`ok=true, claimed=5, done=5, failed=0`，5 卡 strong-pass；
- 晨报「昨夜灯台值守：领 5 卡、完 5 张、失败 0 张」+ 5 条真 lightmem memory_id。

**方案核心命题兑现**：零 harness token、纯配置网关兜底、定时器自动触发、全程无人工干预——
「你不在的时候公司是否还在运转」首次有真机闭环证据。全部代码在 beacon main（`acbfbc6`）。

**剩余可选优化（非阻塞）**：三夜连跑稳定性（T-1021 的 verify_streak 真 3 夜）、
真实外部 webhook 日报通道（当前文件通道权威）、hiveteam 看板直连日报。
方案 P0~P3 硬指标均已达，进入维护期。

## 三、V9 运营强化（2026-12-18，上强度）

无人值守闭环达成后，进入「运营级可靠」攻坚：**6 张高门槛硬卡 T-1048~T-1053**，
每张都要求真机证据、不可 mock 冒充、带反证（与早期"单测过"拉开档次）：

| 卡号 | 任务 | 硬指标 |
|---|---|---|
| T-1048 | O-1 连续3夜值守 | streak 真跑 + 误拆率<5% + 幂等零重复 + 断网恢复演练 |
| T-1049 | O-2 成本账本真接入 | token/费用落账 + 晨报成本列非空 + agent ROI 周报 |
| T-1050 | O-3 告警通道真送达 | 外部 webhook 真 POST + 到达率核对（本地协议兼容接收端） |
| T-1051 | O-4 看板直连真联通 | hiveteam SSE 真订阅 + 灯台状态实时推送端到端 |
| T-1052 | O-5 分解质量攻坚 | 历史样本回放 + prompt 迭代 + 误拆率<5% 可证 |
| T-1053 | O-6 全链路安全审计 | 密钥零泄漏扫描 + 越界审计 + 熔断取证演练 |

进度已存入光明记忆：event 001a287795f2… / goal 001a28779bae… / procedure 001a2877a1bb…、001a2877a736…。

**V9 收官实证（全部 land + Windows 真机验证）**：6 张硬卡 + 2 张真机假红修复卡全绿：
- T-1048（连续3夜验收器+断网演练）、T-1049（成本账本真接入）、T-1050（飞书/企微告警真送达
  到达率6/6）、T-1051（hiveteam SSE 真订阅，真看板是 hiveteam.quye.com 而非本地8787）、
  T-1052（分解质量：误拆率 40%→0%），T-1053（安全审计五条治理自证）；
- T-1058（修 streak_live 测试在 Windows GBK 下的假红：UTF-8 解码 + 真产物白名单）、
  T-1059（修安全扫描把 git SHA/lease_id 误判为密钥：JSON key 上下文 + hex 形态双判定）。
- Windows 真机复核：`test_streak_live + test_dashboard_live` 34 passed、
  `security_scan.py` 零非白名单泄露 exit=0、`test_security_audit` 11 passed。
- 经验：agent 在 macOS/Linux 干净环境 verify 全绿的东西，到 Windows 真机（GBK 控制台 + 真夜跑产物）
  会暴露环境耦合缺陷——V9 用两张修复卡把这类假红焊死，验收门槛再次抬升。

## 四、V10 接线遗留 + 连续N夜正确模式（2026-12-18）

用户洞察：**hive 卡是小时级租约，一张卡持有3天会被 gc 回收——「连续3夜」不能用一张跑3天的卡。**
正确模式是「定时器每天自动产 night-* 证据（分钟级夜跑）+ 到期一次性汇总验收（分钟级短卡）」，
该约束已存入光明记忆（procedure 001a2883a631…）。V10 四张短卡：

| 卡号 | 任务 | 接线什么 |
|---|---|---|
| T-1060 | W-1 夜跑自动落账 | llm_client 暴露 usage + orchestrator 接 meter/ledger（成本列真非空） |
| T-1061 | W-2 分解质量主链路 | 新 prompt/validate_paths 进真 decomposer（40%→0% 落地） |
| T-1062 | W-3 连续N夜正确模式 | 每日自动证据 streak_status.json + 晨报连续值守行 + 到期汇总短卡模式 |
| T-1063 | W-4 未来两夜观察 | observe_streak.ps1 只读观察 + 跨日夜 SOP（不等两夜、不发跨天卡） |

> T-1049/T-1052 的 summary 都诚实交代了「工具造好但主链路没接」——V10 把这些遗留接线焊死，
> 让成本列、质量改进、连续夜验收从"API 可用"变成"夜跑自动生效"。
>
> **V10 查收**：4 卡已 land 进 main（91f2fb0 等）。Windows 全量回归 579 passed / 4 failed——
> 用 git worktree 在 V10 前基线 7a02b79 上复现同样 4 红，确认非 V10 引入；根因是 V9 的 T-1052
> 质量门禁（validate_paths）改了审批语义（第2张草稿因测试碰撞被判误拆回退人审，
> auto_published 2→1、healed 0→1），旧测试断言没跟上。发 T-1069（F-3）修测试到新语义
> （要求 auto_published==1 且 healed>=1 + 质量统计佐证，不许放宽断言或关质量门禁）。
> **T-1069 已 land（e9202dc）**：20 passed，生产代码一行未改；Windows 全量回归
> **583 passed / 1 skipped / 0 failed**——灯台测试基线在 Windows 真机环境全绿。
> 唯一 skip 是 POSIX-only 用例（PATH 里的 sh 垫片导致，按设计跳过）。

## 二、实施阶段（会话数口径）

| 阶段 | 会话数 | 内容 | 验收 |
|---|---|---|---|
| P0 最小闭环 | 4 | 目标队列 + 分解器（人审版）+ 派活器 + 看门狗 + 收口器 + 晨间日报（单通道） | 夜间跑批 ≥5 张卡零人工干预（分解除外） |
| P1 账本 | 2 | 跨会话 token/成本/吞吐记账，晨报带成本列 | 每张卡有成本归属；周报可算 agent ROI |
| P2 备份 | 2 | lightmem 异地备份（记忆是命根子） | 备份演练通过，恢复演练通过 |
| P3 打磨 | 2 | 自动分解放开 + 审批分级表 + 熔断 + hiveteam 看板直连 | 自动分解误拆率 <5% 且误拆可自愈 |

关键路径 8–10 个会话。P1/P2 有独立价值可插空并行（记账与备份互不依赖）。

## 三、核心模块（六件）

1. **目标队列 goals/**——一个目标一个 Markdown 文件（frontmatter: id/title/priority/deadline/auto_decompose），入口 `beacon add` / cron / webhook。
2. **分解器**——一次 lightharness 会话：读目标 + 仓状态（git log / open 卡 / lightmem 检索）→ drafts/ 草稿（带 verify 与 depends_on）→ 低风险自动、高风险审批。
3. **派活器**——按 agents.csv 的 repos 匹配 + priority/depends_on 拓扑排序 → `hive task new` + `assign`；公共池负载均衡。
4. **看门狗**——轮询 `hive status --json`：超时（gc + 重排）/ 阻塞（shelved 告警等人）/ 失败（带原因重排）/ 沉默（心跳缺失回收）；心跳 + lease 双判据。
5. **收口器**——landed → close → 读 results → lightmem 沉淀（visibility=tenant, permission.owner=目标 owner）→ 更新目标状态。
6. **汇报器**——实时走 hiveteam 看板 SSE（/api/stream），阶段结果走晨间日报（「昨夜灯台值守：领 X 卡、完 Y 张、失败 Z 张」）。

## 四、接口契约（不发明新协议）

- hive：`task new` / `assign` / `status --json` / `close` / `gc`；认领 = push claim 分支，结果 = res 分支 + results/<task>.json
- 任务卡：YAML frontmatter + Markdown 正文
- lightmem：REST（recall/search/save），写必带 visibility + permission.owner
- lightharness：`POST /api/sessions` + `POST /v1/chat/completions`，token 走环境变量
- hiveteam：只读看板 SSE + {lv} 频道审批回写（D10/D11）

## 五、安全与治理

- 审批分级表是配置不是代码（config/risk_rules.yaml）：低风险自动发布，高风险（编译器核心 / main 改动 / 删数据 / 外发）必须人审
- 权限边界：灯台只写 goals/、drafts/、hive 卡与结果，不碰 agent worktree 与租约
- 密钥不进仓：webhook / 日报凭据走环境变量
- 可审计：每次自动动作落 beacon.log + 决策点记录
- 熔断：连续 N 次失败或告警超阈值 → 停自动模式转人工 + 现场快照

## 六、待拍板决策点

- D1 分解器自主度：P0 人审草稿、P3 放开（推荐）
- D2 高风险审批通道：控制台（最简）/ hiveteam Buzz 频道反向审批
- D3 日报通道：Buzz 频道 / webhook（飞书企微）/ 邮件
- D4 熔断阈值：连续 3 次失败 / 5 次 / 告警 10 条
