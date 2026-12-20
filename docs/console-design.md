# 灯台 Web 控制台 · 设计方案

> 目标：让「人操作、全盘统筹」不再依赖终端命令。参考 lightharness `webui/`（前端模块化）与 `src/web服务器.light`（路由壳 + JSON API + SSE），但灯台用 Python 标准库实现后端，不引入前端构建链。

## 一、现状与定位

- **已有基础**（V11/T-1081）：`beacon/webui.py` 的 `ConsoleApp` 提供登录（token/系统用户）、session Cookie、身份页；`console_auth` 提供本地 token 认证与 actor 归一化；所有访问走 `permissions.can()`，与 CLI 同源。
- **缺口**：只有登录页 + 身份页，没有「看全局、做操作」的控制台；人仍需用终端跑 `status/drafts/approval/compliance`。
- **定位**：控制台是**编排与治理视图**，不重复 lightharness 的会话/聊天 UI；不发明新协议，后端直接调用既有模块 API。

## 二、页面结构（八视图）

| 视图 | 路由 | 数据来源 | 关键操作 |
|---|---|---|---|
| 总览驾驶舱 | `/` | `dashboard_bridge.beacon_state_from_files` + `compliance.collect_compliance` | 一眼看夜跑状态、卡片流、成本、合规水位 |
| 目标队列 | `/goals` | `goals.list_goals/show_goal` | 新增目标、查看状态、切换收件范围 |
| 草稿审批 | `/approvals` | `approval.list_pending/show_draft` | 通过/驳回草稿（高风险必审） |
| 派活中心 | `/dispatch` | `dispatcher.load_approved_drafts` + `registry.resolve_agent` | **一键发布到 hive**、查看 agent 绑定与路由 |
| 任务看板 | `/cards` | `hive status --json`（经 dashboard_bridge 汇总） | 查看卡片状态、超时/失败告警 |
| 知识库 | `/knowledge` | `knowledge.find_entries` + feedback 排序 | 检索共脑、查看引用/反馈、人工确认复核队列 |
| 夜跑记录 | `/nights` | `reports/night-*/` 产物 | 查看晨报、verify 门禁、影子日志 |
| 合规与成本 | `/compliance` | `compliance.collect_compliance` + `ledger` | 六维合规视图、成本水位、审批链 |

## 三、后端 API（JSON，全部带权限判定）

沿用 `ConsoleApp.handle` 的路由分发，新增 `/api/*`：

```
GET  /api/overview          → 夜跑状态 + 卡片统计 + 成本 + 合规摘要
GET  /api/goals             → 目标列表（按 org/team scope）
POST /api/goals             → 新增目标（add_goal，需 add_goal 权限）
GET  /api/approvals         → 待审草稿
POST /api/approvals/<id>/approve|reject  → 审批（需 approve 权限，落哈希链）
GET  /api/dispatch/preview  → 已批准草稿 + 可派 agent 匹配预览
POST /api/dispatch/publish  → 【发布到 hive】走 dispatcher.publish_card（需 dispatch 权限 + agent 绑定校验）
GET  /api/cards             → hive 卡片状态
GET  /api/knowledge         → 共脑检索（按 visibility scope 过滤）
GET  /api/nights            → 夜跑产物列表与门禁结论
GET  /api/compliance        → 六维合规快照
GET  /api/stream            → SSE 实时状态（复用 dashboard_bridge.render_summary_sse）
```

每个 `/api/*` 都走 `require_access(actor, action, resource)`；未登录 401、越权 403、审计落 `beacon.log`。

## 四、发布到 hive 的关键链路

用户在「派活中心」点「发布」按钮时：

```
POST /api/dispatch/publish  {draft_id, agent?}
  → require_access(actor, "dispatch", resource)
  → dispatcher.load_approved_drafts() 校验草稿已批准
  → registry.resolve_agent(agent) 校验身份绑定（与 CLI 同源）
  → check_dispatch_agent() 走 access_control.guard_invoke_agent
  → dispatcher.publish_card() 调 hive task new + assign
  → 审计 dispatch.published + 返回卡片 id
```

**权限与边界**：无绑定 agent 拒发；越权 actor 拒发；发布动作 100% 落审计与审批哈希链；dry-run 预览不写 hive。

## 五、前端组织（参考 lightharness webui 模块化思路）

```
beacon/webui/            （新增目录）
  index.html             控制台外壳（单页 + 侧边栏导航）
  app.js                 路由/状态/事件总线
  api.js                 统一 fetch 封装（带 session Cookie）
  views/overview.js      总览驾驶舱
  views/goals.js         目标队列
  views/approvals.js     草稿审批
  views/dispatch.js      派活中心（发布到 hive）
  views/cards.js         任务看板
  views/knowledge.js     知识库
  views/nights.js        夜跑记录
  views/compliance.js    合规与成本
  style.css              样式（不依赖外部 CDN，离线可用）
```

后端由 `webui.py` 的 `ConsoleApp` 提供静态文件服务（`/static/*`）+ JSON API；仅标准库，不需要 npm/构建。

## 六、实施分期（ hive 卡）

1. **C-1 设计冻结与骨架**：本文档 + `webui/` 目录骨架 + 静态服务路由（1 卡）
2. **C-2 后端 JSON API**：`/api/*` 全部端点 + 权限判定 + SSE（1 卡）
3. **C-3 前端外壳与驾驶舱**：index.html + app.js + overview + 侧边栏（1 卡）
4. **C-4 审批与派活中心**：approvals + dispatch（含发布到 hive）+ cards（2 卡）
5. **C-5 知识/夜跑/合规视图 + 端到端验收**：三个只读视图 + 真实浏览器走查 + 文档（1~2 卡）

每卡验收：`python -m pytest -q tests/test_webui_*.py` + 真实 HTTP 请求（`curl`/浏览器）+ 全量回归 0 failed。
