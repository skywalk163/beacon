# 灯台 Beacon

> **把「目标」自动翻译成「卡片流」的 OPC 编排层。**
> 灯台不产生光，只决定光投向哪条航线——它与执行体 lightharness 的关系，是「灯台与灯」。

灯台是 OPC（One-Person Company）底座的**编排层与治理层**：不写代码、不干活，只做五件事——**收目标、拆任务、派卡片、看进度、收结果**。所有执行仍走既有链路（hive 派活 → agent 干活 → lightmem 沉淀 → 看板展示），灯台是它们的调度大脑。

**核心命题**：你不在的时候，公司是否还在运转？灯台用真机夜跑给出了答案——定时器自动触发、领 5 卡、完 5 张、零人工干预。

![灯台 Beacon 三步上手：定目标 → 只读演练 → 夜跑·晨报](docs/images/beacon-quickstart.gif)

## 发布信息 · 三远端公开仓库

| 平台 | 仓库地址 | 说明 |
|---|---|---|
| GitHub | [skywalk163/beacon](https://github.com/skywalk163/beacon) | 公开主仓库，推荐从这里阅读与克隆 |
| GitCode | [skywalk163/beacon](https://gitcode.com/skywalk163/beacon) | 国内镜像，公开 |
| Gitea（内网） | [skywalk/beacon](http://192.168.1.5:3000/skywalk/beacon) | 开发主仓（内网可达时） |

三个仓库同步同一份 `main`（当前基线：1031 passed / 1 skipped / 0 failed）。源码、文档、测试全部公开。

---

## 一、它解决什么问题

一人公司或小团队用 AI 干活时，常见困境是：组件都有（任务总线、Agent、记忆、看板），但**人肉当总线**——手动领卡、手动沉淀、手动汇总。灯台把这根线自动化：

```
一句话目标 → 目标队列 → LLM 分解 → 风险分级审批 → 派活 → 看门狗值守 → 收口 → 共脑沉淀 → 晨间日报
```

整个过程人只出现在两处：**高风险草稿审批**和**晨报阅读**。

## 二、能力一览

| 能力 | 说明 |
|---|---|
| 目标队列 | 一个目标一个 Markdown 文件（frontmatter + 正文），支持 CLI / cron / webhook 三种入口 |
| 智能分解 | 读目标 + 仓状态 + lightmem 共脑，拆成「一个 agent 一个会话」粒度的卡片草稿 |
| 风险分级审批 | 配置驱动（不是代码）：低风险自动发布，高风险（编译器核心/main/删数据/外发/凭据）人审 |
| 派活器 | 按 agent 能力表 + 拓扑排序发布到 hive，agent 身份绑定校验，无绑定拒单 |
| 看门狗 | 轮询 hive 状态：超时/阻塞/失败/沉默四类异常值守，心跳 + 租约双判据 |
| 收口器 | landed → 读结果 → lightmem 沉淀（visibility=tenant）→ 更新目标状态 → 知识反馈 |
| 共脑知识库 | 五类知识产品 + 生命周期 + 质量门 + 检索增强分解 + 反馈闭环 + 双轨可见性 |
| 汇报器 | 实时状态走看板 SSE，阶段结果走晨间日报（文件 + webhook 双通道） |
| 账本与成本 | 三级预算影子（目标/团队/agent），成本归属到卡，晨报带成本列 |
| 安全治理 | 审批哈希链、岗位权限矩阵、租户隔离、密钥零泄漏扫描、越界审计、熔断快照 |
| Web 控制台 | 八视图（总览 / 目标 / 审批 / 派活 / 卡片 / 知识 / 夜跑 / 合规）统筹全局；本地登录（`BEACON_CONSOLE_TOKENS` 或 `config/org.yaml` 成员），只绑 `127.0.0.1`，不对外暴露 |

## 三、快速开始

```bash
# 1. 安装（Python 3.10+，无需外部服务即可跑通最小闭环）
pip install -r requirements.txt   # 或按需安装 pyyaml / pytest

# 2. 新增一个目标
python -m beacon.cli add "跑通灯台最小闭环" --priority P1 --owner skywalk

# 3. 查看目标队列 / 草稿队列
python -m beacon.cli status
python -m beacon.cli drafts

# 4. 只读演练（不写任何外部服务）
python -m beacon.cli run-once --dry-run

# 5. 真服务连通性预检（只探不写）
python -m beacon.cli preflight

# 6. 跑一次真实编排（需配置 hive / lightharness / lightmem）
python -m beacon.cli run-night

# 7. 启动 Web 控制台（本地浏览器里看全局、审草稿、派活）
python -m beacon.webui --host 127.0.0.1 --port 8080
# 浏览器打开 http://127.0.0.1:8080/console ，用本地 Token 或 org.yaml 成员登录
```

> 完整安装与配置见 [安装文档](docs/installation.md)；生产值守见 [runbook](docs/runbook.md)；控制台登录、权限与八视图见 [控制台文档](docs/console.md)。

## 四、目录结构

```
beacon/
  beacon/                 核心模块（22+）
    cli.py                CLI 入口
    goals.py              目标队列
    decomposer.py         分解器
    auto_decompose.py     风险分级与自动发布
    dispatcher.py         派活器 + agent 身份绑定
    watchdog.py           看门狗
    closer.py             收口器（含知识反馈接线）
    report.py             晨报生成
    llm_client.py         LLM 网关兜底
    meter.py / ledger.py / budget.py   计量、账本、预算影子
    org.py / permissions.py / paths.py / access_control.py   组织、权限、租户隔离、闸门
    knowledge*.py         共脑知识库（模型/管线/质量门/注入/反馈）
    approval_chain.py     审批哈希链
    compliance.py         合规驾驶舱数据聚合
    console_auth.py / webui.py   控制台身份与轻量 Web 入口
    webui/                控制台前端静态资源（app.js / index.html / style.css / views 八视图）
    app_contract.py / workflow_contract.py / plugin_contract.py   V13 预设计契约
  scripts/                安装、值守、验收、审计脚本（含 live_console_smoke.py 控制台 HTTP 冒烟）
  docs/                   安装 / 运维 / 安全 / 质量 / 备份文档
  tests/                  1031 个用例（Windows / macOS / FreeBSD 多平台实测）
  config/                 配置示例（示例文件，密钥不进仓）
```

## 五、配置与密钥

优先级：**环境变量 `BEACON_*` > `config/beacon.yaml` > 内置默认值**。

密钥（webhook / 日报 / lightmem / harness token）**只走环境变量或系统凭据库**，不进仓、不进日志——`log.py` 落盘前对 token/secret 类字段脱敏。Windows 值守用 Credential Manager（DPAPI），新进程也能按需读取。

## 六、验证与质量

```bash
python -m pytest -q                       # 全量回归（1104 passed / 1 skipped）
python scripts/security_scan.py --root .  # 密钥零泄漏扫描
python scripts/audit_realistic.py         # 贴近现实的自动化验收（真实 CLI / 产物 / 接线）
python scripts/simulate_cycle.py --json reports/simulate_cycle.json  # 分钟级全链路模拟（约 25 秒）
```

**分钟级模拟**：不等夜跑、不按天计——白天随时跑一次完整无人值守闭环（起本地 mock LLM → preflight → 完整夜跑链路 → verify 门禁 → 清理），约 25 秒给出 `ok / gate_ok / artifacts_ok` 三结论。详见 [分钟级模拟文档](docs/simulate-cycle.md)。

质量纪律：**判据先行 + 故意改坏必须红 + 多平台同用例 + 全量红逐条归因**。详见 [质量文档](docs/quality.md)。

## 七、文档索引

- [安装文档](docs/installation.md)——从零到跑通
- [分钟级模拟](docs/simulate-cycle.md)——白天随时跑的无人值守闭环验收（25 秒）
- [控制台文档](docs/console.md)——Web 控制台八视图、登录、权限与发布到 hive
- [OPC 与小型公司场景](docs/opc-small-company.md)——真实落地用法
- [案例集](docs/cases.md)——从无人值守到共脑进化
- [runbook](docs/runbook.md)——生产值守 SOP
- [安全治理](docs/security.md)——五条治理自证
- [质量文档](docs/quality.md)——判据与反跑纪律
- [备份恢复](docs/backup.md)——容灾演练

---

> 灯台的叙事不在「更聪明的 Agent」，而在「更可靠的组织能力」——让一个人的公司，也能像一支团队一样运转、沉淀和进化。
