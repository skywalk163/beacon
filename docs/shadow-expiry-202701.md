# 灯台影子期到期验收报告（2027-01 · T-1794）

> 只读验收：`scripts/shadow_expiry_accept.py` 不修改任何配置/开关、不写日志/报告文件。
> 本报告由本卡手动落盘，记录两次 `--as-of` 的如实输出与结论；开关变更仍须用户/维护者拍板。

## 1. 到期口径与判据

依据《2027 年度开发计划》Q1 1.1（beacon 两个影子期转正）与 runbook §7.2 / `docs/shadow-review-20261226.md`：

| 影子项 | 到期日 | 判据（全部满足才可判 `promote`） |
|--------|--------|----------------------------------|
| 预算熔断影子（`budget.enforce`） | **2027-01-01**（+08:00 日界） | 到期已到 + 影子累计 **≥336h** + 连续夜数 **≥14 夜** + 无 mock 污染证据 + 网关已恢复真实模型 + 当前为影子态（`enforce=false`） |
| 知识注入影子（`KNOWLEDGE_INJECT_ENABLED`） | **2027-01-02**（+08:00 日界） | 到期已到 + 影子累计 **≥336h** + 连续 **≥14 夜**有候选引用 + 误拆率 **严格 <5%**（`misdecompose_rate` 有样本且全部低于阈值） + 无 mock 污染证据 + 网关已恢复真实模型 + 当前为影子态（off） |

三态定义（`scripts/shadow_expiry_accept.py`）：

- `promote`：建议转正（以上条件全部满足；仍须人工确认后改开关）。
- `continue_shadow`：续影子（未到期 / 时长不足 / 连续夜数不足 / 误拆样本不足或超阈值 / 有 mock 污染 / 当前非影子态等），逐条列出缺口与差值。
- `insufficient_data`：数据不足（关键影子日志缺失、为空或全为 mock 记录，无法评估），同时列出缺失的时长/夜数缺口。

每项证据字段：影子小时数、连续夜数、误拆率（预算项不适用）、mock 标记（网关 mock/未恢复 + 日志 mock 条数）、当前开关值、到期日、日志存在与真实条数。

## 2. 实跑命令

在 `beacon` 仓 worktree（`G:\dswork\duan-light-merge\.worktrees\scnet-win\T-1794`）执行，只读、不落盘：

```sh
python scripts/shadow_expiry_accept.py --as-of 2027-01-01T00:00:00+08:00
python scripts/shadow_expiry_accept.py --as-of 2027-01-02T00:00:00+08:00
```

## 3. 实跑输出原文

### 3.1 `--as-of 2027-01-01T00:00:00+08:00`

```text
灯台影子期到期验收（只读 · 2026-12-31T16:00:00Z）
数据根: G:\dswork\duan-light-merge\.beacon-data
总判: continue_shadow（states={'budget': 'insufficient_data', 'knowledge_inject': 'continue_shadow'}）
说明: 本脚本只读，不修改任何开关/配置、不写文件；转正须人工确认拍板。

[budget] 预算 → insufficient_data（数据不足（关键日志缺失/为空，无法评估））
  证据: 到期日=2027-01-01 到期已到=True 影子=0.0h/336h 连续夜=0/14 误拆率=不适用(阈值<0.05) mock标记=True(网关mock=True,mock条=0) 当前开关=budget.enforce=True(enforce,in_shadow=False) 日志存在=False 真实条数=0
  缺口:
    - [budget_shadow_log_missing] 影子日志缺失: G:\dswork\duan-light-merge\.beacon-data\reports\budget_shadow.jsonl
    - [hours_short] 影子时长 0.0h/336h，距 336h 还差 336.0h
    - [nights_short] 连续夜数 0/14 夜，还差 14 夜

[knowledge_inject] 知识注入 → continue_shadow（续影子（条件未满足，列缺口））
  证据: 到期日=2027-01-02 到期已到=False 影子=85.09h/336h 连续夜=4/14 误拆率=无样本(阈值<0.05) mock标记=True(网关mock=True,mock条=0) 当前开关=KNOWLEDGE_INJECT_ENABLED=(unset→off)(off,in_shadow=True) 日志存在=True 真实条数=333
  候选引用=999 连续夜=4
  缺口:
    - [not_due] 未到到期日 2027-01-02（--as-of=2026-12-31T16:00:00+00:00，还差 24.0h）
    - [hours_short] 影子时长 85.09h/336h，距 336h 还差 250.91h
    - [nights_short] 连续夜数 4/14 夜，还差 10 夜
    - [misdecompose_no_samples] 误拆率 misdecompose_rate 样本 0 条，无法证明严格 <5%
    - [gateway_mock] 网关为 mock（llm_model=mock-chat，llm_url=http://127.0.0.1:18099/v1），mock 数据不作真实校准依据；需恢复真实网关并复跑
```

### 3.2 `--as-of 2027-01-02T00:00:00+08:00`

```text
灯台影子期到期验收（只读 · 2027-01-01T16:00:00Z）
数据根: G:\dswork\duan-light-merge\.beacon-data
总判: continue_shadow（states={'budget': 'insufficient_data', 'knowledge_inject': 'continue_shadow'}）
说明: 本脚本只读，不修改任何开关/配置、不写文件；转正须人工确认拍板。

[budget] 预算 → insufficient_data（数据不足（关键日志缺失/为空，无法评估））
  证据: 到期日=2027-01-01 到期已到=True 影子=0.0h/336h 连续夜=0/14 误拆率=不适用(阈值<0.05) mock标记=True(网关mock=True,mock条=0) 当前开关=budget.enforce=True(enforce,in_shadow=False) 日志存在=False 真实条数=0
  缺口:
    - [budget_shadow_log_missing] 影子日志缺失: G:\dswork\duan-light-merge\.beacon-data\reports\budget_shadow.jsonl
    - [hours_short] 影子时长 0.0h/336h，距 336h 还差 336.0h
    - [nights_short] 连续夜数 0/14 夜，还差 14 夜

[knowledge_inject] 知识注入 → continue_shadow（续影子（条件未满足，列缺口））
  证据: 到期日=2027-01-02 到期已到=True 影子=85.09h/336h 连续夜=4/14 误拆率=无样本(阈值<0.05) mock标记=True(网关mock=True,mock条=0) 当前开关=KNOWLEDGE_INJECT_ENABLED=(unset→off)(off,in_shadow=True) 日志存在=True 真实条数=333
  候选引用=999 连续夜=4
  缺口:
    - [hours_short] 影子时长 85.09h/336h，距 336h 还差 250.91h
    - [nights_short] 连续夜数 4/14 夜，还差 10 夜
    - [misdecompose_no_samples] 误拆率 misdecompose_rate 样本 0 条，无法证明严格 <5%
    - [gateway_mock] 网关为 mock（llm_model=mock-chat，llm_url=http://127.0.0.1:18099/v1），mock 数据不作真实校准依据；需恢复真实网关并复跑
```

## 4. 结论摘要（如实）

- **总判**：两次实跑均为 `continue_shadow`，**没有任何一项达到 `promote`**；本报告不改变、也不建议立即变更任何开关。
- **预算熔断影子**：`insufficient_data`。`reports/budget_shadow.jsonl` 在数据根与仓内均缺失（0 条真实流水），影子时长 0.0h/336h、连续 0/14 夜；当前 `config/budget.yaml` 为 `enforce=true`（已非影子态，历史已开硬顶）；网关仍为 mock。缺口：补预算影子流水或由维护者确认硬顶保持现状（`budget_shadow_log_missing`、`hours_short` 差 336h、`nights_short` 差 14 夜）。
- **知识注入影子**：`continue_shadow`。真实日志 333 条、候选引用 999 次；影子时长 **85.09h/336h**（差 **250.91h**），连续 **4/14 夜**（差 **10 夜**）；`misdecompose_rate` 样本 **0 条**，无法证明严格 <5%；网关为 `mock-chat`（`127.0.0.1:18099`），mock 数据不作真实校准依据。
  - `2027-01-01T00:00:00+08:00`：未到期（`not_due`，距到期日 24.0h），其余缺口同上。
  - `2027-01-02T00:00:00+08:00`：到期日已到，但时长/夜数/误拆样本/网关 mock 四项缺口仍在，仍为 `continue_shadow`。
- **当前开关**：`budget.enforce=true`（enforce），`KNOWLEDGE_INJECT_ENABLED` 未设置 → off；两次实跑均未修改开关/配置，也未写任何日志或报告文件（除本报告由人工落盘）。
- **下一步**：恢复真实 LLM 网关（替换 `mock-chat`/`18099`）→ 继续累计知识注入真实影子至 336h 且连续 ≥14 夜有候选引用、补齐 `misdecompose_rate` 样本 → 预算侧补齐影子流水（如仍需按影子期评估）或人工确认保持 `enforce=true` → 重跑 `shadow_expiry_accept.py` 全部满足后再由维护者拍板。

## 5. 人工确认记录（空表，由维护者在到期日按结论执行后填）

| 到期日 | 影子项 | 脚本结论 | 维护者决定（转正/续影子/回退） | 执行人 | 确认时间 | 变更/回退证据（提交/审计/快照） | 备注 |
|--------|--------|----------|-------------------------------|--------|----------|--------------------------------|------|
| 2027-01-01 | 预算熔断影子 | `insufficient_data`（续影子/保持现状待确认） |  |  |  |  | 待维护者确认：保持 `enforce=true` 或回退影子后补流水 |
| 2027-01-02 | 知识注入影子 | `continue_shadow` |  |  |  |  | 待真实网关恢复 + 补齐 336h/14 夜/误拆样本后重跑 |

> 空表说明：本卡（T-1794）只读验收，不代替维护者做开关变更；以上两行由维护者在实际执行转正/续影子/回退后如实补填并附证据链接。

## 6. 诚实边界

- 本报告是只读评估输出，不构成开关变更，也不得被视为相关影子项已经完成转正；两项的真实结论分别是 `insufficient_data`（预算）与 `continue_shadow`（知识注入）。
- 预算影子日志缺失、知识注入日志来自历史路径（主仓 `reports/knowledge_inject_shadow.jsonl`，333 条）、网关仍为 mock 配置：这些客观缺口均如实保留，未编造时长/夜数/误拆率。
- 阈值与到期日沿用 runbook/年度计划口径（336h、误拆率严格 <5%、连续 14 夜、预算 1-01 / 知识注入 1-02），未改任何配置、开关、历史报告数字或 `scripts/shadow_review.py`。
- 未写 token/密钥；测试只使用临时夹具数据，真实数据仅在只读实跑中读取。
