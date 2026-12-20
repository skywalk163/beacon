# 灯台 Beacon · 安装与配置指南

> 目标：从零到「跑通一次真实夜跑」。全程约 15 分钟（不含外部服务部署时间）。

## 0. 两种玩法

| 玩法 | 需要什么 | 能做什么 |
|---|---|---|
| **只读演练** | Python 3.10+ | `run-once --dry-run`、目标队列、草稿、审批、合规视图 |
| **真实夜跑** | hive + lightharness + lightmem 三个服务 | 自动分解、派活、值守、收口、共脑沉淀、晨报 |

建议先用只读演练熟悉，再接真服务。

## 1. 安装

```bash
# 克隆仓库（三远端任选其一）
git clone <仓库地址> beacon
cd beacon

# 创建虚拟环境（推荐）
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# 安装依赖
pip install pyyaml pytest        # 核心仅依赖标准库 + pyyaml；pytest 用于验收
```

> 灯台核心模块尽量用标准库实现，`requirements.txt` 保持精简；不需要数据库、不需要消息队列。

## 2. 最小闭环（无需外部服务）

```bash
# 初始化数据根（一个目录放 goals/drafts/results/reports/state）
mkdir -p .beacon-data && cd .beacon-data

# 新增目标
python -m beacon.cli add "跑通灯台最小闭环" --priority P1 --owner skywalk

# 查看队列
python -m beacon.cli status
python -m beacon.cli drafts

# 只读演练：走一遍分解→审批→派活的计划，不写外部服务
python -m beacon.cli run-once --dry-run
```

此时你应看到：目标文件落在 `goals/`、草稿落在 `drafts/`、审计落在 `beacon.log`。

## 3. 接真实服务

灯台不发明新协议，消费三个既有服务：

| 服务 | 用途 | 必需配置 |
|---|---|---|
| **hive** | 任务总线（git-as-queue） | `BEACON_HIVE_DIR` 指向协调仓 |
| **lightharness** | LLM 分解会话 | `BEACON_HARNESS_URL` + `BEACON_HARNESS_MODEL` |
| **lightmem** | 长期记忆（共脑底座） | `BEACON_LIGHTMEM_URL` + token + tenant/user |

### 3.1 配置文件

复制示例并按需修改：

```bash
cp config/beacon.example.yaml config/beacon.yaml
```

优先级：**环境变量 > config/beacon.yaml > 内置默认值**。密钥**只走环境变量或系统凭据库**，绝不写进配置文件。

### 3.2 环境变量清单（常用）

```bash
# 路径
export BEACON_HIVE_DIR=/path/to/hive
export BEACON_HARNESS_URL=http://127.0.0.1:<port>
export BEACON_HARNESS_MODEL=<可用模型名>
export BEACON_LIGHTMEM_URL=http://127.0.0.1:18443

# 凭据（示例，真值由部署方注入）
export BEACON_LIGHTMEM_TOKEN=...
export BEACON_LIGHTMEM_TENANT=my-company
export BEACON_LIGHTMEM_USER=operator
export BEACON_HARNESS_TOKEN=...
```

**LLM 网关兜底**（lightharness 不可达时，分解走直连 OpenAI 兼容网关）：

```bash
export BEACON_LLM_MODEL=<模型名>       # 必须显式设置才启用
export BEACON_LLM_URL=http://127.0.0.1:8326/v1
export BEACON_LLM_KEY_FILE=~/.dsh/openai-gateway/api-key   # 只写路径，不写值
```

> 这是无人值守的关键：lightharness 端口/token 随机时，分解不依赖它，用网关兜底即可。

### 3.3 Windows 值守凭据

计划任务拉起的是全新进程，拿不到会话级环境变量。用系统凭据库持久化：

```powershell
powershell -File scripts\install_credentials.ps1
python -m beacon.credential --status     # 只报来源/长度，绝不打印值
```

## 4. 预检

```bash
python -m beacon.cli preflight
```

预检只读探测五个服务，任一失败会明确报出缺什么。**未通过 preflight 时 run-night 拒绝启动**——这是硬门禁。

## 5. 第一次夜跑

```bash
# 手动触发一次（看产物）
bash scripts/run_night.sh

# 产物在 reports/night-<date>/：
#   preflight.json / run_night.json / hive_cards.json /
#   hive_results/ / lightmem_records.json / daily.md /
#   beacon.log / verify.json / verify_nogateway.json
```

### 无人值守（Windows 计划任务）

```powershell
powershell -File scripts\scheduler_setup.ps1
```

`BeaconNightly` 定时器每天自动触发完整链路。详见 [runbook](runbook.md) §6。

## 6. 验收

```bash
# 夜跑产物门禁验收
python scripts/verify_night_run.py reports/night-<date> --json

# 零网关证据验收（若使用 LLM 网关兜底）
python scripts/verify_nogateway.py reports/night-<date> --json

# 全量回归
python -m pytest -q

# 安全扫描
python scripts/security_scan.py --root .
```

## 7. 多用户/组织配置（V11+）

```bash
# config/org.yaml：org 必填、team 可选、position 可扁平
# config/risk_rules.yaml：审批分级词表
# config/credential_scope.yaml：凭据按岗位收窄
# config/budget.yaml：三级预算（enforce=false 影子模式）
# config/data_residency.yaml：数据分级与出网白名单
```

租户隔离灰度开关 `ORG_V2_ENABLED`：off 时完全等同老语义，on 时按 org/team 过滤。老数据默认映射 `default/default`，回退演练见 `reports/org_v2_rollback.json`。

## 8. 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| preflight 红 | 先看报告缺哪一项；服务未起或凭据未注入 |
| `unrecognized arguments: --json` | `status` 子命令不支持 `--json`，用文本输出 |
| 夜跑产物 `领 0 卡` | 该夜可能无新卡；真收口在 `run_night_resume.json`，晨报以它为准 |
| Windows 中文乱码 | 设 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`（run_night.sh 已内置） |
| pyc 进仓 | 已加 `.gitignore`；若历史残留，`git rm --cached -r __pycache__` |
