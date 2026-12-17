# 灯台 Beacon

OPC 一人公司底座的**编排层**：把「目标」自动翻译成 hive 卡片流。
不写代码、不干活，只做五件事——收目标、拆任务、派卡片、看进度、收结果。

> 灯台与灯的关系：灯台不产生光，只决定光投向哪条航线。

## 目录结构

```
beacon/
  __init__.py      包入口（版本）
  cli.py           CLI：beacon add / drafts / status
  config.py        配置：env(BEACON_*) > config/beacon.yaml > 默认
  goals.py         目标队列 goals/（增删查改 + frontmatter 往返）
  log.py           审计日志 beacon.log（敏感字段脱敏落盘）
goals/             目标队列：一个目标一个 Markdown 文件
config/            beacon.example.yaml（示例；密钥不进仓）
tests/             pytest 测试
```

## 快速开始

```bash
# 新增目标
python -m beacon.cli add "跑通灯台最小闭环" --priority P1 --owner skywalk

# 目标队列总览 / 查单个目标
python -m beacon.cli status
python -m beacon.cli status --goal G-0001

# 草稿队列（分解器落地后填充）
python -m beacon.cli drafts
```

## 目标文件格式

`goals/G-0001-<标题>.md`，frontmatter 字段：

| 字段 | 说明 |
|---|---|
| id | `G-0001` 形式，自动分配 |
| title | 目标标题 |
| priority | P0/P1/P2/P3 |
| deadline | 截止日期（自由文本） |
| auto_decompose | 是否允许自动分解（P3 放开） |
| owner | 目标 owner |
| status | active/done/partial/blocked（update_status 写入） |

正文写目标描述与验收口径；frontmatter 解析与写回不丢正文。

## 配置与密钥

优先级：**环境变量 `BEACON_<键名大写>` > `config/beacon.yaml` > 内置默认值**。
webhook / 日报通道密钥只走环境变量（如 `BEACON_WEBHOOK_TOKEN`），
不进仓、不进日志——`log.py` 落盘前对 token/secret 类字段脱敏。

## 运行测试

```bash
python -m pytest -q tests/test_goals.py tests/test_config.py
```

> AI生成
