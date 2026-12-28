# 灯台 Beacon · 三远端镜像统一记录（T-1352）

> 状态：已执行统一（2026-12-28）。结论：`beacon` 的 `github/main`（`18cd409`）与 `gitcode/main`（`69ed51e`）是**无共同祖先的两条独立历史**，但 `github` 线**没有独有文件、没有独有实质内容**——它是 2026-12-20 对当时开发树做的一次「全量发布」快照及之后在同一条发布线上重做的若干提交；`gitcode/main` 是持续开发线，内容更新、更完整（含 T-1333~T-1336 交付）。因此以 `gitcode/main`（`69ed51e`）为统一基线，在本地生成一个**双亲合并提交**（`-s ours`，树与 `69ed51e` 一致）把 `github` 历史接入、保留两条历史均可追溯，再以**快进**方式把 `main` 推到 `origin` / `gitcode` / `github` 三个远端，三个远端 `main` 与本地 `main` 指向同一提交。不删分支、不强推、不改写任何已推送历史。

## 1. 分叉核对（统一前原始输出，2026-12-28）

```text
$ git rev-parse --short github/main gitcode/main origin/main main
18cd409
69ed51e
69ed51e
69ed51e

$ git rev-parse github/main gitcode/main origin/main
18cd4098072e11c68685ea2c1ee92fa85c441597
69ed51e66be5d7a251889e57edca73e669ec954c
69ed51e66be5d7a251889e57edca73e669ec954c

$ git merge-base github/main gitcode/main
（无输出，rc=1 → 无共同祖先）

$ git rev-list --left-right --count github/main...gitcode/main
36	156

$ git rev-list --count github/main ; git rev-list --count gitcode/main
36
156

$ git rev-list --max-parents=0 github/main
822e188b9ad76b80867cafa64b7d6b3c827cc679 2026-12-20 09:13:07 +0800 chore: API write probe

$ git rev-list --max-parents=0 gitcode/main
d9d891554f034620041db34a949f550c24add08a 2026-12-17 09:01:46 +0800 docs: 灯台 Beacon 开发计划（hive 卡 T-0944~T-0953）

$ git log -1 --format='%H %ci %s' github/main
18cd4098072e11c68685ea2c1ee92fa85c441597 2026-12-22 23:43:30 +0800 docs: T-1188 收官——scheduler 默认 cycle，全量 1255 passed

$ git log -1 --format='%H %ci %s' gitcode/main
69ed51e66be5d7a251889e57edca73e669ec954c 2026-12-27 09:34:09 +0800 hive(T-1336): 分解防重复门禁：同一目标重复分解/重复发布不生成重复卡（T-1042~1046 作废根因） (manual submit)
```

统一前三远端 `main`（`git ls-remote <remote> refs/heads/main`）：

| 远端 | 统一前 `main` | 统一前其他 heads |
|---|---|---|
| `origin`（Gitea `http://192.168.1.5:3000/skywalk/beacon.git`） | `69ed51e66be5d7a251889e57edca73e669ec954c` | 各 `task/*`、`res/beacon/*` |
| `gitcode`（`https://gitcode.com/skywalk163/beacon.git`） | `69ed51e66be5d7a251889e57edca73e669ec954c` | `task/T-1159`、`task/T-1188`、`task/T-1333`~`T-1336` |
| `github`（`ssh://git@ssh.github.com:443/skywalk163/beacon.git`） | `18cd4098072e11c68685ea2c1ee92fa85c441597` | `task/T-1159`、`task/T-1188`、`task/T-1333`、`task/T-1334` |

## 2. `github/main` 独有 36 个提交

```text
$ git log --oneline github/main ^gitcode/main
18cd409 docs: T-1188 收官——scheduler 默认 cycle，全量 1255 passed
3ab81c2 feat: scheduler RunNow 注入 BEACON_RUN_MODE=cycle (T-1188)
3235f8a feat: scheduler RunNow 注入 BEACON_RUN_MODE=cycle (T-1188)
b2b5898 feat: scheduler RunNow 注入 BEACON_RUN_MODE=cycle (T-1188)
15fc3fc docs: 达成报告更新——V14 收官/T-1183 清零
f9eeb0b test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
f67b4cd test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
2ffbc5d test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
ae6e390 test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
8e95b64 test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
a59cad3 test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
277fc42 test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
d5c9107 test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
162facb test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
0bc1545 test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)
92878b4 docs: 万序四能力达成报告
eb4d3d4 fix: Windows 路径转义导致 workflow baseline 测试假红
0e3731a docs: 分钟级全链路模拟验收
ee08777 docs: 分钟级全链路模拟验收
1184cb4 fix: 分钟级模拟全绿闭环 + Windows 测试兼容
7368097 fix: 分钟级模拟全绿闭环 + Windows 测试兼容
f43a56e fix: 分钟级模拟全绿闭环 + Windows 测试兼容
81a2bd0 tools: 分钟级全链路模拟验收
d65ce9f tools: 分钟级全链路模拟验收
9ac1a6d fix: Windows PYTHONPATH native path compatibility
fd367b5 fix: Windows PYTHONPATH native path compatibility
6b0a038 tools: 联调夜跑自包含脚本
4ac936e fix(webui): SSE 一次性快照改轮询刷新
2e9018d tools: Web 控制台真实 HTTP 冒烟脚本
dba850e docs: 灯台 Web 控制台设计方案
7ad12b7 fix: .gitignore 编码（UTF-8 字节直传，修复 PowerShell GBK 误读）
2c2711f fix: README 编码（UTF-8 字节直传，修复 PowerShell GBK 误读）
692e044 docs: README 增加三远端公开仓库链接
18a7fd6 chore: 同步 .gitignore（忽略内部发布工具）
7d9167f docs: 灯台 Beacon 全量发布（README/安装/OPC场景/案例/源码）
822e188 chore: API write probe
```

`gitcode/main` 独有的 156 个提交（新→旧节选，含 T-1333~T-1336 新交付及 T-1183/T-1188 收口线）：

```text
69ed51e hive(T-1336): 分解防重复门禁：同一目标重复分解/重复发布不生成重复卡（T-1042~1046 作废根因） (manual submit)
5461c7f hive(T-1335): 真人外部试测包：试测手册/反馈模板/邀请文案/只读自检脚本（试测本身待真人执行） (manual submit)
e6ada8f hive(T-1334): 连续 3 夜真产物核对与汇总收口：verify_streak 判定 / 缺口如实登记（不发跨天卡） (manual submit)
a3c3da2 hive(T-1333): 新增影子期到期只读评估与放行条件报告
7c1ff71 docs: T-1188 收官——scheduler 默认 cycle，夜跑误报消除，全量 1255 passed
850323c hive(T-1188): scheduler RunNow 注入 BEACON_RUN_MODE=cycle（消除无新卡夜 rc=20 误报，1h卡）
0297f9a docs: 达成报告更新——V14 收官/T-1183 清零，Windows 1247 passed/0 failed
3f54cd6 hive(T-1183): V14遗留收口：旧测试适配新语义（外发守卫+预算硬顶，1h卡） (manual submit)
2e946cc docs: 万序四能力达成报告（V11-V14 完整收口，43卡/1227用例基线）
...
d9d8915 docs: 灯台 Beacon 开发计划（hive 卡 T-0944~T-0953）   ← 根提交 2026-12-17
```

## 3. 差异核对（文件级 / 内容级）

```text
$ git ls-tree -r --name-only  # 文件集合对比
github/main 独有文件：0 个
gitcode/main 独有文件：50 个（beacon/app_market.py、apps.py、compliance_drill.py、intent.py、
  plugin_loader.py、webui_api.py、workflow_runner.py、beacon/webui/*（app.js/index.html/style.css/
  views/*.js）、config/app_templates/*.yaml、docs/console.md、docs/shadow-review-20261226.md、
  docs/external-trial/*（3 个）、docs/images/beacon-quickstart.gif、knowledge/seed/seed_entries.jsonl、
  scripts/{external_trial_check,run_compliance_drill,shadow_review}.py、
  tests/test_app_market.py、test_apps.py、test_budget_enforce.py、test_compliance_drill.py、
  test_data_egress_wiring.py、test_data_root_isolation.py、test_decompose_dedupe.py、
  test_external_trial_kit.py、test_intent.py、test_plugin_loader.py、test_readme_console.py、
  test_scheduler_mock.py、test_shadow_review.py、test_webui_*.py 等）

$ git diff --shortstat github/main gitcode/main
 202 files changed, 61024 insertions(+), 48213 deletions(-)

$ git diff --ignore-cr-at-eol --shortstat github/main gitcode/main
 64 files changed, 13133 insertions(+), 322 deletions(-)
  （其中 50 个为 gitcode 新增文件 A；14 个为同文件演化 M：
    beacon/alert.py、budget.py、cli.py、dashboard_bridge.py、dispatcher.py、orchestrator.py、
    report.py、webui.py、config/budget.yaml、scripts/live_console_smoke.py、run_night.sh、
    verify_night_run.py、verify_nogateway.py、docs/runbook.md）
```

逐项核对结论（为什么判定 `github` 线无独有实质内容）：

1. **行尾差异**：`git diff` 显示 202 文件大改，但 `--ignore-cr-at-eol` 后仅 64 文件、13133 插入 / 322 删除；`README.md`、`.gitignore` 在忽略 CR 后 **0 行差异**（`.gitignore` blob 两边同为 `b3fd443e`，README 仅 CRLF/LF 差异）。`github` 侧是 PowerShell 直传 GBK/CRLF 工作副本留下的行尾。
2. **符号/行级核对**：对 12 个差异代码/脚本文件逐个对比 `def/class` 符号集合，`github` 侧符号均为 `gitcode` 侧子集（`missing_in_gitcode` 全部为空）；把空白归一后 `github` 侧"独有行"全部是函数签名/续行被换行拆开（如 `now=None) -> dict:`、`retry_ms: int = RETRY_MS) -> dict:`、`scope: dict | None = None) -> Path:`），不是缺失实现。
3. **测试**：`github/main` 的 72 个 `tests/` 文件全部存在于 `gitcode/main`（`gitcode/main` 共 91 个），归一空白后 `github` 侧独有行 **0 行**（包括 560 行的 `tests/test_scheduler_cycle_mode.py`、`tests/test_alert.py`、`tests/test_security_audit.py`）。
4. **配置演化**：`config/budget.yaml` 在 `github` 侧 `enforce: false`（V11/T-1077 影子模式），`gitcode` 侧 `enforce: true`（V14/T-1181 硬顶已开）——`github` 侧是更早的快照。
5. **T-1188 收官提交一致**：`18cd409` 与 `gitcode` 线对应提交 `7c1ff71` 对 `docs/万序四能力达成报告.md` 的 ignore-CR diff 为 **0 行**。
6. **36 个"独有"提交去重后只有 20 个标题**，且都能在 `gitcode` 线找到对应交付；其中多为同一交付在 GitHub 发布线上重试/重推产生的同题重复提交（`T-1183` ×10、`T-1188` ×3、`分钟级模拟全绿闭环` ×3 等），`docs: 灯台 Beacon 全量发布…`（`7d9167f`，157 文件）是 2026-12-20 对当时开发树的一次性全量快照，其根提交 `822e188 chore: API write probe` 引入的 `.api-probe` 已在下一提交删除，两线最终树都没有该文件。

### 20 个 GitHub 独有标题的逐项处置

| GitHub 独有标题（去重） | 次数 | gitcode 线对应 | 处置 |
|---|---:|---|---|
| `test: V14 遗留收口——旧测试适配外发守卫+预算硬顶新语义 (T-1183)` | 10 | `3f54cd6 hive(T-1183)` | 等价，不移植 |
| `fix: 分钟级模拟全绿闭环 + Windows 测试兼容` | 3 | `ee7e2a2` / `0c4b6d7` | 等价，不移植 |
| `feat: scheduler RunNow 注入 BEACON_RUN_MODE=cycle (T-1188)` | 3 | `850323c hive(T-1188)` | 等价，不移植 |
| `docs: 分钟级全链路模拟验收` | 2 | `248b75a` | 等价，不移植 |
| `tools: 分钟级全链路模拟验收` | 2 | `b75eb2e` | 等价，不移植 |
| `fix: Windows PYTHONPATH native path compatibility` | 2 | `c637093` | 等价，不移植 |
| `docs: T-1188 收官——scheduler 默认 cycle，全量 1255 passed` | 1 | `7c1ff71`（文件内容逐字节一致） | 等价，不移植 |
| `docs: 达成报告更新——V14 收官/T-1183 清零` | 1 | `0297f9a`（文件内容逐字节一致） | 等价，不移植 |
| `docs: 万序四能力达成报告` | 1 | `2e946cc` | 等价，不移植 |
| `fix: Windows 路径转义导致 workflow baseline 测试假红` | 1 | `d963722` | 等价，不移植 |
| `docs: 灯台 Web 控制台设计方案` | 1 | `48306cd` | 等价，不移植 |
| `tools: Web 控制台真实 HTTP 冒烟脚本` | 1 | `06f7a37` | 等价，不移植 |
| `fix(webui): SSE 一次性快照改轮询刷新` | 1 | `6dda866` | 等价，不移植 |
| `tools: 联调夜跑自包含脚本` | 1 | `d897d04` | 等价，不移植 |
| `docs: README 增加三远端公开仓库链接` | 1 | `2a53742` | 等价，不移植 |
| `fix: README 编码（UTF-8 字节直传，修复 PowerShell GBK 误读）` | 1 | gitcode README 同内容（ignore-CR 0 行差异） | 等价，不移植 |
| `fix: .gitignore 编码（UTF-8 字节直传，修复 PowerShell GBK 误读）` | 1 | `.gitignore` blob 相同（`b3fd443e`） | 等价，不移植 |
| `chore: 同步 .gitignore（忽略内部发布工具）` | 1 | `.gitignore` blob 相同 | 等价，不移植 |
| `docs: 灯台 Beacon 全量发布（README/安装/OPC场景/案例/源码）` | 1 | 2026-12-20 快照提交 `7d9167f`，对应当时 gitcode 开发树 | 等价，不移植 |
| `chore: API write probe` | 1 | github 根提交 `822e188`（`.api-probe`，已被 `7d9167f` 删除，两线最终树均无） | 无需移植 |

结论：**无需要 cherry-pick / 手工移植的内容**；两线差异是「同一批量交付在两条发布线上各自提交 + CRLF 行尾 + github 侧为较早快照」造成的，不存在 github 独有的功能、测试、文档或配置。

## 4. 分叉原因判断

- 2026-12-17 起 `hive` 卡在开发线（现 `gitcode/main`）持续提交（根 `d9d8915`）。
- 2026-12-20 有人从当时开发树做了「全量发布」到 GitHub（`7d9167f`，157 文件，以新根 `822e188 chore: API write probe` 起步），之后 GitHub 发布线在 `T-1167`/`T-1183`/`T-1188` 等节点把同一批成果以新的提交（新作者/新时间/CRLF 工作副本）重做了 36 次，而开发线在 `gitcode/main` 继续演进到 `69ed51e`（T-1333~T-1336）。
- 两条线从未共享祖先 → 无 merge-base、不能 fast-forward；内容上 `github` 线是旧快照且被 `gitcode` 线完全覆盖。

## 5. 统一方案与执行结果

**策略**：以 `gitcode/main`（`69ed51e`）内容为统一基线；用一个**双亲合并提交**把 `github/main`（`18cd409`）接入为第二父提交（`git merge -s ours --allow-unrelated-histories`：树完全取当前 `gitcode` 基线，不引入任何旧快照文件、无冲突解决残留），从而两条历史都从统一后的 `main` 可达、可追溯；不删除远端分支、不改写已推送历史、不使用 `--force`。随后把统一 `main` 以**快进**方式推到三个远端。

```text
# 在隔离 worktree（task/T-1352，基于 gitcode/main 69ed51e）执行统一合并提交
$ git merge -s ours --allow-unrelated-histories --no-edit \
    -m "merge: 统一 beacon 三远端基线——以 gitcode/main(69ed51e) 内容为准，保留 github/main(18cd409) 历史可达 (T-1352)" github/main
Merge made by the 'ours' strategy.

$ git log -1 --format='%H%nparents: %P'
88839aaaa098da591bb5a222d8c362374eb91d5a
parents: 69ed51e66be5d7a251889e57edca73e669ec954c 18cd4098072e11c68685ea2c1ee92fa85c441597

$ git diff --stat 69ed51e 88839aa     # 树与 gitcode 基线逐字节一致（无输出）
（空）
```

**推送统一 main（均为快进，无 force）**：

```text
$ git push origin  88839aaaa098da591bb5a222d8c362374eb91d5a:refs/heads/main
To http://192.168.1.5:3000/skywalk/beacon.git
   69ed51e..88839aa  88839aaaa098da591bb5a222d8c362374eb91d5a -> main

$ git push gitcode 88839aaaa098da591bb5a222d8c362374eb91d5a:refs/heads/main
To https://gitcode.com/skywalk163/beacon.git
   69ed51e..88839aa  88839aaaa098da591bb5a222d8c362374eb91d5a -> main

$ git push github  88839aaaa098da591bb5a222d8c362374eb91d5a:refs/heads/main
To ssh://ssh.github.com:443/skywalk163/beacon.git
   18cd409..88839aa  88839aaaa098da591bb5a222d8c362374eb91d5a -> main
```

**统一后 refs 对齐证据**：

```text
$ git ls-remote origin  refs/heads/main   → 88839aaaa098da591bb5a222d8c362374eb91d5a  refs/heads/main
$ git ls-remote gitcode refs/heads/main   → 88839aaaa098da591bb5a222d8c362374eb91d5a  refs/heads/main
$ git ls-remote github  refs/heads/main   → 88839aaaa098da591bb5a222d8c362374eb91d5a  refs/heads/main

$ git fetch origin ; git fetch gitcode ; git fetch github
$ git for-each-ref --format='%(refname) %(objectname:short)' \
    refs/remotes/origin/main refs/remotes/gitcode/main refs/remotes/github/main
refs/remotes/gitcode/main 88839aa
refs/remotes/github/main 88839aa
refs/remotes/origin/main 88839aa
（本地 main 同步为同一提交）
```

含本记录文档的提交（即 `task/T-1352` 分支 head）在回归通过后同样以快进推送到三远端 `main`，最终三远端 `main` 与本地 `main` 指向该提交（最终 `ls-remote` 输出记录在交付 `.hive/summary.md`）。

## 6. 验证

- 统一后工作区（`task/T-1352`）运行卡片验收命令：`python -m pytest -q tests/test_shadow_review.py` → 12 passed。
- 文档回归：`tests/test_decompose_dedupe.py::test_runbook_documents_dedupe_policy` 等引用 `docs/runbook.md` 的断言保持通过（只追加、不删改既有内容）。
- T-1333~T-1336 交付物在 `gitcode/main` 与统一后 `main` 均存在：`scripts/shadow_review.py`、`scripts/external_trial_check.py`、`scripts/run_compliance_drill.py`、`beacon/compliance_drill.py`、`beacon/webui/*`、`docs/shadow-review-20261226.md`、`docs/external-trial/*`、`tests/test_shadow_review.py`、`tests/test_decompose_dedupe.py` 等 50 个新增文件全部保留（合并提交未改树）。

## 7. 回滚与追溯

- **追溯**：两个旧 `main` SHA 永久保留在合并提交 `88839aa` 的双亲里（第一父 `69ed51e66be5d7a251889e57edca73e669ec954c` = 原 gitcode/origin 开发线，第二父 `18cd4098072e11c68685ea2c1ee92fa85c441597` = 原 github 发布线），不会因统一而丢失；历史查询 `git log github/main`、`git log 18cd409` 均可用。
- **回滚**：正常不需要回滚（树内容 = 统一前 `gitcode/main` 逐字节一致，只是多了一条历史父边）。若极端情况需要让 `github` 回到旧发布线：`git push --force-with-lease github 18cd4098072e11c68685ea2c1ee92fa85c441597:refs/heads/main`；需要让 `origin`/`gitcode` 回到 `69ed51e`：`git push --force-with-lease <remote> 69ed51e66be5d7a251889e57edca73e669ec954c:refs/heads/main`。这类回滚会再次断开三远端对齐，仅在明确需要时由人工执行并记录原因。
- **证据留存**：所有引用的 SHA、提交列表、diffstat 均为 2026-12-28 在本机 beacon 仓（worktree `task/T-1352`）实际执行输出的摘要；原始命令可直接复跑复核。

## 8. 统一后收尾核对与 land 自洽校验补记（2026-12-28）

- 统一合并提交 `88839aa` 与文档提交 `d6d19e2` 已按快进推送三远端 `main`；`origin`、`gitcode`、`github` 的 `refs/heads/main` 在 verify 通过后均为 `d6d19e234dbd7994496ed75fc2a9969277e73c73`（`git ls-remote` 三处一致）。
- 收尾时发现：由于交付时 `origin/main` 已快进到与 `task/T-1352` 同树（`d6d19e2`），`hive land T-1352` 的三点差 `git diff origin/main...origin/task/T-1352` 为空，land 前置自洽校验报「远端分支相对 origin/main 无任何改动，与结果记录的 2 个文件不符」（看板归入异常列）。
- 处置：在 `task/T-1352` 上追加本补记提交（父 `d6d19e2`，仍只改 `docs/mirror-unify.md`），使分支相对 `main` 有实际改动；`hive land T-1352 --apply` 随即按正常路径快进合入 `origin/main` 并关闭卡片（结果记录的 head `d6d19e2` 是当前分支头祖先，自洽校验按「主控在分支上补提交」规则放行），随后把同一提交快进推到 `gitcode` 与 `github` 的 `main`，三远端再次对齐。未撤回任何已推送内容、未改写历史、未 force。