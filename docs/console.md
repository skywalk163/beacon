# 灯台控制台使用文档

> 控制台是灯台的「人操作、全盘统筹」入口：看全局状态、审草稿、把活发布到 hive。
> 全部页面离线可用，仅依赖 Python 标准库；不引入 npm / 构建链 / CDN。

## 一、启动与登录

```bash
python -m beacon.webui --host 127.0.0.1 --port 8080
```

浏览器打开 `http://127.0.0.1:8080/console`。

- 未登录访问 `/console` 会 302 跳到 `/login`；
- 登录方式二选一：
  1. **本地 Token**：`BEACON_CONSOLE_TOKENS` 环境变量（JSON：`{"成员id": "token"}`）；
  2. **系统用户**：填 `config/org.yaml` 中已登记的成员 id。
- 登录成功后 session 写入 `beacon_session` Cookie（HttpOnly / SameSite=Lax）；
- 顶部身份条显示当前 `org / team / role / actor`，数据来自 `/api/identity`；
- 「退出登录」POST `/logout`，清 Cookie 回登录页。

## 二、八视图

| 视图 | hash | 用途 |
|---|---|---|
| 总览驾驶舱 | `#overview` | 昨夜值守、卡片流、成本水位、合规、影子期进度；SSE 实时刷新 |
| 目标队列 | `#goals` | 按 org/team 查看目标（后端已做租户过滤） |
| 草稿审批 | `#approvals` | 待审草稿列表，通过 / 驳回 |
| 派活中心 | `#dispatch` | 已批准草稿 + agent 匹配预览，一键发布到 hive |
| 任务看板 | `#cards` | 卡片状态（ready/running/done/failed），失败/超时高亮 |
| 知识库 | `#knowledge` | 关键词共脑检索，显示类别/来源/置信度/反馈分，标记待复核 |
| 夜跑记录 | `#nights` | 夜跑产物、verify 门禁、影子日志条数，查看晨报摘要 |
| 合规与成本 | `#compliance` | 六维合规快照 + 成本水位条；缺测显示 `null` |

## 三、审批与发布到 hive（人工操作步骤）

1. 打开 `#approvals`，核对草稿的**标题 / 风险等级 / 允许路径 / verify**；
2. 点「通过」或「驳回」；`risk: high` 的草稿会弹二次确认；
3. 通过后打开 `#dispatch`，在「已批准草稿」里点「预览」，确认：
   - 将派给哪个 agent（无匹配 agent 时不能发布）；
   - 目标仓库（repo）；
   - 验收命令（verify）。
4. 点「发布到 hive」，二次确认后后端执行：
   `dispatcher.check_dispatch_agent`（绑定 + 权限）→ `dispatcher.publish_card`（hive task new + assign）；
5. 成功后页面显示返回的 `card_id`，到 `#cards` 即可看到该卡。

> 预览是 dry-run：只读草稿与 agent 匹配，不写 hive；只有「发布」会真正建卡。

## 四、权限说明

- 所有 `/api/*` 与 `/console` 都走 `permissions.can`（与 CLI 同一函数对象，决策 diff 为空）；
- 动作固定 8 类：`add_goal / publish_draft / approve / dispatch / land / spend / export / read`；
- 常见角色：
  - `admin`（owner）：全部动作；
  - `operator`（lead）：add_goal、publish_draft、dispatch、read；
  - `reviewer`：approve、export、read；
  - `member`：add_goal、read；
  - `viewer`：read；
- 未登录访问任一 API → 401；越权 → 403，并 100% 落 `beacon.log` 审计；
- 跨 org 数据 0 泄漏；审批/发布额外写入 `reports/approval_chain.jsonl` 哈希链。

## 五、冒烟自检（live_console_smoke.py）

不想开浏览器时，用真实 HTTP 服务跑一遍控制台主链路：

```bash
python scripts/live_console_smoke.py
```

脚本在临时目录里造数据、起一个绑定到 `127.0.0.1` 随机端口的控制台服务，自动完成
「未登录探测 → 登录 → 逐视图请求 → 退出服务」，全程不写仓库（goals/、drafts/ 等都在
`tempfile.TemporaryDirectory` 里），不需要 npm 或外部服务。预期输出口径：

- `1) 未登录 /api/overview: 401`——未登录访问任一 API 返回 401（`/console` 302 跳 `/login`）；
- `2) 登录状态: 303 cookie: beacon_session=...`——用临时 token 登录，`beacon_session` Cookie 写入；
- `3) /console`、`/api/overview`、`/api/goals`、`/api/approvals`、`/api/dispatch/preview`、
  `/api/cards`、`/api/knowledge`、`/api/nights`、`/api/compliance`、`/static/index.html`
  全部 `200 OK`（每行带 `len=` 响应字节数）；
- 最后一行 `冒烟完成`。

> 说明：当前脚本覆盖「登录 + 八视图 + 派活预览 + 未登录 401」的正向路径；**越权 403**
> 由 `tests/test_webui_e2e.py` 与权限矩阵用例覆盖（见第四节），脚本本身不主动制造越权请求。
> 把脚本内的临时 token 换成自己的 `BEACON_CONSOLE_TOKENS` 后，可复测真机权限分层。

## 六、真人走查记录（待执行）

> 任务卡要求「1 位非开发者 5 分钟内完成：登录 → 看驾驶舱 → 审批一张草稿 → 发布到 hive → 看板确认」，并记录计时与卡点原话。**执行 agent 不得冒充真人**，以下为待填模板。

| 项 | 记录 |
|---|---|
| 走查人（非开发者） | 待填 |
| 开始时间 / 完成时间 | 待填 |
| 总耗时（要求 ≤ 5 分钟） | 待填 |
| 卡点原话 1 | 待填 |
| 卡点原话 2 | 待填 |
| 结论（可独立完成 / 需帮助） | 待填 |

自动化替代验证：`tests/test_webui_e2e.py` 用真实 HTTP 服务跑通同一条路径并计时
（登录 → 八视图 → 审批 → 发布 → 看板），但它不能替代上面的真人记录。
