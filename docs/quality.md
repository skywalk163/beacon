# T-1052 · 分解质量攻坚记录（误拆样本回放 / prompt 迭代 / 分级表校准）

## 1. 样本来源与口径

- 历史目标文本：`goals/G-0001-示例目标：跑通灯台最小闭环.md`（测试读取时脱敏，只取 `title` 与正文，不读 `owner`）。
- 历史发布草稿：2026-12-18 夜跑 `night-2026-12-18` 真实产物 `D-0001`~`D-0005`，归档于 Hive 协调仓 `tasks/beacon/T-1042.md`~`T-1046.md` 的草稿 frontmatter（`docs/runbook.md` §6.3.3 佐证发布链）。仓内 `drafts/` 仅保留 `.gitkeep`，未伪造草稿文件；回放元数据逐字段取自这 5 张真实发布卡，测试固定 `source=hive:T-1042..T-1046`。
- 误拆定义（与 `beacon/auto_decompose.py::validate_draft` 一致）：`verify` 为空、依赖环/未知依赖、粒度过大（`paths > 12` 或 `body > 6000` 字符或 `verify > 3` 条）、越界 `paths`（绝对路径/盘符/`~`/`..` 穿越、不在 `allowed_path_prefixes`、命中 `protected_path_patterns`），以及**已有 tests 文件碰撞**（`existing_test_path_collision`：旧 prompt 要求“新增独立测试文件”，但 `paths` 落到仓库已有测试文件，属于路径契约边界）。
- 误拆率口径与 `verify_streak` 完全一致：`healed / (auto_published + escalated + healed)`，目标 `< 5%`（`TARGET_MISDECOMPOSE_RATE = 0.05`）。高风险卡进入人审 `need_approval`，不进入自动通道分母。

## 2. 真实历史样本表

| 样本 | 标题 | 历史 paths | 历史 verify | 历史 risk/approval | 2026-12-18 回放判定（改前） | 迭代后判定（改后） |
|---|---|---|---|---|---|---|
| D-0001 / T-1042 | 凭据预检 | `tests/test_preflight.py`（仓内已存在） | `python -m pytest -q tests/test_preflight.py` | low / auto_publish | 误拆：已有文件碰撞 + 分级偏低（凭据类应 high） | 正确：新路径 `tests/test_credential_preflight.py`；risk=high 转人审 |
| D-0002 / T-1043 | 夜间执行 | `tests/test_night_run.py` | `python -m pytest -q tests/test_night_run.py` | low / auto_publish | 可用但 `depends_on` 全空（机械分卡） | 正确：新路径 `tests/test_night_execution.py`，依赖凭据预检 |
| D-0003 / T-1044 | 定时告警 | `tests/test_scheduler.py` | `python -m pytest -q tests/test_scheduler.py` | low / auto_publish | 可用但 `depends_on` 全空 | 正确：新路径 `tests/test_scheduler_alert.py`，依赖夜间执行 |
| D-0004 / T-1045 | 人审回路 | `tests/test_approval.py`（仓内已存在） | `python -m pytest -q tests/test_approval.py` | low / auto_publish | 误拆：已有文件碰撞 | 正确：新路径 `tests/test_approval_loop.py`，依赖夜间执行 |
| D-0005 / T-1046 | 日报投递 | `tests/test_daily_report.py` | `python -m pytest -q tests/test_daily_report.py` | low / auto_publish | 可用但 `depends_on` 全空 | 正确：新路径 `tests/test_daily_digest.py`，依赖人审回路、定时告警 |

## 3. 迭代内容

1. **Prompt 迭代**（`beacon/auto_decompose.py::build_quality_prompt` / `QUALITY_SYSTEM_PROMPT`）：旧 prompt 写死“正好 5 项 / depends_on 空数组 / 固定 tests 命名”，且不提供仓库已有测试清单。新 prompt 改为按目标实际拆卡（不得机械凑固定张数）、显式要求 `depends_on` 表达真实依赖且无环、给出 `allowed_path_prefixes` 与保护路径、要求避让已有测试文件冲突，并自动注入 `existing_tests` 上下文；`prompt_quality_lint` 用 7 条子句做静态门禁。
   - 路径边界说明：任务卡允许修改路径不含 `beacon/harness_client.py`，因此新 prompt、协议回放入口 `replay_with_quality_prompt` 与评估器 `evaluate_plan_quality` 落在 `beacon/auto_decompose.py`，未越界修改 `harness_client.py`；主链路将 `build_quality_prompt` 接入 `decompose` 的后续接线列入遗留风险。
2. **分级表校准**（`config/risk_rules.yaml`）：`high_risk_patterns` 增加 `凭据 / 密钥 / credential / token / secret / .env`；新增 `allowed_path_prefixes`、`protected_path_patterns`、`require_new_test_files: true`。真实样本 D-0001“凭据预检”由 low 校准为 high（走人审），其余 4 张低风险保持自动通道。
3. **路径校验**（`beacon/auto_decompose.py::validate_paths`）：在 `validate_draft` 中追加越界/保护路径/已有测试文件碰撞判定，`process(..., repo_root=...)` 实测误拆并统计。

## 4. 回放前后对比（真实样本，注入 transport 不花钱）

| 指标 | 迭代前（真实历史 5 草稿） | 迭代后（新 prompt 回放修正计划） |
|---|---|---|
| 参与自动通道分母 | 5（全部 low/auto_publish） | 4（D-0001 凭据类转 high 人审，不计入） |
| healed 误拆 | 2（D-0001、D-0004 已有 tests 碰撞） | 0 |
| 误拆率 | **2/5 = 40% ≥ 5%（红）** | **0/4 = 0.0% < 5%（绿）** |
| 结构非法项 | 2/5 | 0/5（全部 valid） |
| 风险分类正确率 | 4/5 = 80%（D-0001 应为 high） | **5/5 = 100%** |
| prompt 质量门禁 | 旧 prompt lint 红（缺允许前缀/已有文件冲突/无环等子句） | 新 prompt lint 绿（7/7 子句齐全） |

反证（测试内固定）：注入旧 prompt 时 fake transport 返回历史坏计划，评估必须 `ok=False`、`existing_test_path_collision` 命中且误拆率 ≥5%；空 `verify`/依赖环/13 路径粒度过大样本必须全部判非法（`invalid=4`）。

## 5. 验证命令与结果

```bash
python -m pytest -q tests/test_decompose_quality.py
# 7 passed
python -m pytest -q tests/test_auto_decompose.py tests/test_decomposer.py
# 45 passed
```

遗留风险：新 prompt 尚未替换 `harness_client.decompose` 主调用（受本卡允许路径限制），需在后续卡接线并以同样真实样本做在线 A/B；`drafts/` 历史运行产物未入库，长期样本归档建议放到受控 artifact 目录而非回写仓库。
