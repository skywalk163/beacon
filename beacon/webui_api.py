# -*- coding: utf-8 -*-
"""灯台 Beacon · 控制台后端 JSON API 与 SSE（T-1143）。

设计约束：
- 只做「调用既有模块」的薄分发层，不重复实现业务逻辑；
- 每个端点先走 ``ConsoleApp.require_access``（未登录 401、越权 403 且审计），
  与 CLI 共用 ``permissions.can`` 单一决策点；
- 缺测字段一律 ``None``，不把「没数据」伪装成 0；
- 跨 org 记录 0 泄漏（有 org 标记的记录与 actor org 不一致即隐藏）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import approval as approval_mod
from . import approval_chain as chain_mod
from . import app_market as market_mod
from . import apps as apps_mod
from . import compliance as compliance_mod
from . import dashboard_bridge as dash_mod
from . import dispatcher as dispatch_mod
from . import goals as goals_mod
from . import intent as intent_mod
from . import knowledge as knowledge_mod
from . import log as log_mod
from . import paths as paths_mod
from . import permissions as perm_mod

CHAIN_REL = Path("reports") / "approval_chain.jsonl"

_APPROVAL_ACTION_RE = re.compile(
    r"^/api/approvals/(?P<draft_id>[^/]+)/(?P<action>approve|reject)$")
_APP_PUBLISH_RE = re.compile(r"^/api/apps/(?P<app_id>[^/]+)/publish$")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _root(app) -> Path:
    return Path(getattr(app, "root", Path.cwd()))


def _hive_dir(app):
    value = getattr(app, "hive_dir", None)
    return Path(value) if value is not None else None


def _env(app):
    return getattr(app, "env", None)


def _enabled(app) -> bool:
    """ORG_V2 灰度开关：ConsoleApp.env > 进程环境 > config/org.yaml。"""
    env = _env(app)
    return paths_mod.org_v2_enabled(env=env)


def _scope(app, actor: dict) -> dict:
    return paths_mod.resolve_scope(actor.get("org"), actor.get("team"),
                                   env=_env(app))


def _resource(actor: dict, **extra) -> dict:
    resource = {"org": actor.get("org", ""), "team": actor.get("team", "")}
    resource.update(extra)
    return resource


def _as_list(value) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    text = str(value or "")
    return [part.strip() for part in text.replace(";", ",").split(",")
            if part.strip()]


def _read_json(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _count_lines(path: Path) -> int:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return sum(1 for line in text.splitlines() if line.strip())


def _in_scope(app, actor: dict, record: dict) -> bool:
    """租户可见性：显式 org 不同恒隐藏；灰度开启时再按 org/team 全量过滤。"""
    if not isinstance(record, dict):
        return False
    rec_org = str(record.get("org") or "").strip()
    actor_org = str(actor.get("org") or "").strip()
    if rec_org and actor_org and rec_org != actor_org:
        return False
    if _enabled(app):
        return paths_mod.tenant_matches(record, _scope(app, actor),
                                        enabled=True)
    return True


def _draft_view(meta: dict) -> dict:
    return {
        "id": str(meta.get("id") or ""),
        "title": str(meta.get("title") or ""),
        "repo": str(meta.get("repo") or ""),
        "risk": str(meta.get("risk") or ""),
        "approval": str(meta.get("approval") or ""),
        "priority": str(meta.get("priority") or ""),
        "paths": _as_list(meta.get("paths")),
        "verify": str(meta.get("verify") or ""),
        "org": str(meta.get("org") or ""),
        "team": str(meta.get("team") or ""),
    }


def _goal_view(meta: dict) -> dict:
    return {
        "id": str(meta.get("id") or ""),
        "title": str(meta.get("title") or ""),
        "priority": str(meta.get("priority") or ""),
        "status": str(meta.get("status") or "active"),
        "deadline": str(meta.get("deadline") or ""),
        "owner": str(meta.get("owner") or ""),
        "org": str(meta.get("org") or ""),
        "team": str(meta.get("team") or ""),
    }


def _append_chain(app, actor: dict, action: str, decision: str,
                  reason: str, resource: dict, snapshot: dict) -> dict:
    """审批/发布写哈希链（不可篡改留痕）。"""
    record = {
        "actor": str(actor.get("id") or ""),
        "role": str(actor.get("role") or ""),
        "position": str(actor.get("position") or ""),
        "org": str(actor.get("org") or ""),
        "team": str(actor.get("team") or ""),
        "action": action,
        "resource": resource,
        "decision": decision,
        "reason": reason,
        "target_snapshot": snapshot,
    }
    return chain_mod.append_decision(record, _root(app) / CHAIN_REL)


# ---------------------------------------------------------------------------
# 各端点
# ---------------------------------------------------------------------------

def _goal_records(app, actor=None) -> list[dict]:
    goals_dir = _root(app) / "goals"
    enabled = _enabled(app)
    scope = _scope(app, actor) if actor else None
    records = goals_mod.list_goals(goals_dir,
                                   scope=scope if enabled else None,
                                   enabled=enabled)
    if actor is not None:
        records = [g for g in records if _in_scope(app, actor, g)]
    return [_goal_view(g) for g in records]


def _hive_summary(app) -> dict:
    hive_dir = _hive_dir(app)
    if hive_dir is not None:
        return dash_mod.summary_from_hive(hive_dir)
    return dash_mod.build_summary([])


def _overview(app, actor: dict) -> dict:
    root = _root(app)
    state = dash_mod.beacon_state_from_files(root, hive_dir=_hive_dir(app))
    summary = _hive_summary(app)
    snapshot = compliance_mod.collect_compliance(root, actor)
    dims = snapshot.get("dimensions") or {}
    return {
        "generated_at": snapshot.get("generated_at"),
        "night": state.get("night"),
        "progress": state.get("progress"),
        "circuit": state.get("circuit"),
        "orchestrator": state.get("orchestrator"),
        "in_flight": state.get("in_flight") or [],
        "cards": {
            "total": (summary.get("counts") or {}).get("total"),
            "by_state": (summary.get("counts") or {}).get("by_state"),
            "agents": summary.get("agents") or [],
        },
        "cost": dims.get("cost"),
        "compliance": {
            "generated_at": snapshot.get("generated_at"),
            "dimensions": dims,
        },
    }


def _night_items(root: Path) -> list[dict]:
    reports = root / "reports"
    if not reports.exists():
        return []
    items = []
    for night in sorted((p for p in reports.glob("night-*") if p.is_dir()),
                        key=lambda p: p.name, reverse=True):
        run = _read_json(night / "run_night.json") or {}
        verify = _read_json(night / "verify_nogateway.json") \
            or _read_json(night / "verify.json") or {}
        preflight = _read_json(night / "preflight.json") or {}
        stats = run.get("stats") if isinstance(run.get("stats"), dict) else {}
        items.append({
            "dir": night.name,
            "date": str(run.get("date") or night.name.replace("night-", "")
                        .split("T")[0]),
            "claimed": stats.get("claimed"),
            "done": stats.get("done"),
            "failed": stats.get("failed"),
            "iterations": run.get("iterations"),
            "ok": run.get("ok") if isinstance(run.get("ok"), bool) else None,
            "stop_reason": str(run.get("stop_reason") or ""),
            "verify_ok": verify.get("ok")
            if isinstance(verify.get("ok"), bool) else None,
            "preflight_ok": preflight.get("ok")
            if isinstance(preflight.get("ok"), bool) else None,
            "shadow_entries": _count_lines(night / "shadow.jsonl"),
        })
    return items


def _knowledge_view(entry: dict) -> dict:
    content = str(entry.get("content") or "")
    return {
        "id": str(entry.get("id") or ""),
        "title": str(entry.get("title") or ""),
        "category": str(entry.get("category") or ""),
        "status": str(entry.get("status") or ""),
        "source": str(entry.get("source") or ""),
        "confidence": entry.get("confidence"),
        "feedback_score": entry.get("feedback_score"),
        "visibility": knowledge_mod.entry_visibility(entry),
        "org": str(entry.get("org") or ""),
        "team": str(entry.get("team") or ""),
        "project": str(entry.get("project") or ""),
        "content": content[:300],
    }


def _apps_dir(app) -> Path:
    """我的应用数据目录：<data_root>/apps（市场在其下 market/）。"""
    return _root(app) / "apps"


def _apps_deny(app, status: int, decision: dict, hint: str):
    """应用端点统一拒绝响应：保留 decision 字段 + 中文提示（越权/未登录）。"""
    payload = dict(decision or {})
    payload["ok"] = False
    payload["message"] = "请先登录" if status == 401 else hint
    return app._json(status, payload)


def _apps_actor_id(actor) -> str:
    return str((actor or {}).get("id") or "") if isinstance(actor, dict) \
        else str(actor or "")


# ---------------------------------------------------------------------------
# 分发入口
# ---------------------------------------------------------------------------

def build_api(app, method: str, route: str, query: dict, body, actor):
    """处理 /api/*；不认识的路径返回 None（交回 ConsoleApp 走 404）。"""
    method = str(method or "GET").upper()
    route = str(route or "")
    body = body if isinstance(body, dict) else {}

    def deny(status: int, decision: dict):
        return app._json(status, decision)

    # -- 总览 ---------------------------------------------------------
    if route == "/api/overview":
        if method != "GET":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "read", _resource(actor or {}, kind="overview"))
        if status != 200:
            return deny(status, decision)
        return app._json(200, {"ok": True, "overview": _overview(app, actor)})

    # -- 我的应用（V13 A-6）：列表 / 创建（权限封顶）---------------------
    if route == "/api/apps":
        if method == "GET":
            status, decision = app.require_access(
                actor, "read", _resource(actor or {}, kind="apps"))
            if status != 200:
                return _apps_deny(app, status, decision,
                                  "权限不足：无法查看应用列表")
            items = apps_mod.list_apps(actor, None, _apps_dir(app),
                                       model=app.model())
            return app._json(200, {"ok": True, "apps": items,
                                   "count": len(items)})
        if method == "POST":
            status, decision = app.require_access(
                actor, "add_goal", _resource(actor or {}, kind="apps"))
            if status != 200:
                return _apps_deny(app, status, decision,
                                  "权限不足：无法创建应用")
            name = str(body.get("name") or "").strip()
            template_ref = str(body.get("template_ref")
                               or body.get("template") or "").strip()
            if not name:
                return app._json(400, {"ok": False,
                                       "message": "请填写应用名称",
                                       "reason": "missing_name"})
            if not template_ref:
                return app._json(400, {"ok": False,
                                       "message": "请选择应用模板",
                                       "reason": "missing_template"})
            spec = {"name": name, "template_ref": template_ref}
            for key in ("org", "team", "owner"):
                value = str(body.get(key) or "").strip()
                if value:
                    spec[key] = value
            try:
                created = apps_mod.create_app(
                    actor, spec, perm_mod, apps_dir=_apps_dir(app),
                    model=app.model(), log_file=app.log_file)
            except apps_mod.AppPermissionError as exc:
                log_mod.audit(app.log_file, "console.app_create_denied",
                              actor=_apps_actor_id(actor),
                              template_ref=template_ref,
                              reason=str(exc)[:200])
                return app._json(403, {
                    "ok": False, "message": f"创建应用被拒绝：{exc}",
                    "reason": str(exc), "status_code": 403})
            except apps_mod.AppError as exc:
                return app._json(400, {"ok": False,
                                       "message": f"创建应用失败：{exc}",
                                       "reason": str(exc)})
            log_mod.audit(app.log_file, "console.app_created",
                          app_id=created.get("id", ""),
                          actor=_apps_actor_id(actor))
            return app._json(201, {"ok": True, "app": created})
        return app._json(405, {"ok": False,
                               "message": "不支持的请求方法",
                               "reason": "method_not_allowed"})

    # -- 我的应用：自然语言 → 草稿（不消耗真 token）----------------------
    if route == "/api/apps/intent":
        if method != "POST":
            return app._json(405, {"ok": False,
                                   "message": "不支持的请求方法",
                                   "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "read", _resource(actor or {}, kind="apps"))
        if status != 200:
            return _apps_deny(app, status, decision,
                              "权限不足：无法解析自然语言意图")
        text = str(body.get("text") or body.get("input") or "").strip()
        if not text:
            return app._json(400, {"ok": False,
                                   "message": "请输入你的需求描述",
                                   "reason": "missing_text"})
        try:
            parsed = intent_mod.parse_intent(text)
        except intent_mod.IntentError as exc:
            return app._json(400, {"ok": False,
                                   "message": f"意图解析失败：{exc}",
                                   "reason": str(exc)})
        payload = {"ok": True, "intent": parsed,
                   "app_draft": None, "goal_draft": None}
        if parsed.get("kind") == "app":
            payload["app_draft"] = intent_mod.to_app_draft(parsed)
            payload["template_exists"] = intent_mod.suggested_template_exists(
                parsed)
        else:
            payload["goal_draft"] = intent_mod.to_goal_draft(parsed)
        log_mod.audit(app.log_file, "console.app_intent",
                      actor=_apps_actor_id(actor), kind=parsed.get("kind"),
                      source=parsed.get("source"))
        return app._json(200, payload)

    # -- 我的应用：模板市场（内置模板 + 已发布市场模板）------------------
    if route == "/api/apps/templates":
        if method != "GET":
            return app._json(405, {"ok": False,
                                   "message": "不支持的请求方法",
                                   "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "read", _resource(actor or {}, kind="apps"))
        if status != 200:
            return _apps_deny(app, status, decision,
                              "权限不足：无法查看模板市场")
        try:
            builtin = apps_mod.load_templates()
        except apps_mod.AppError as exc:
            return app._json(500, {"ok": False,
                                   "message": f"读取内置模板失败：{exc}",
                                   "reason": str(exc)})
        market = market_mod.list_templates(
            actor, None, _apps_dir(app) / "market", model=app.model())
        return app._json(200, {
            "ok": True, "templates": builtin, "market": market,
            "count": len(builtin), "market_count": len(market)})

    # -- 我的应用：发布模板（需 approve 权限）----------------------------
    match = _APP_PUBLISH_RE.match(route)
    if match:
        if method != "POST":
            return app._json(405, {"ok": False,
                                   "message": "不支持的请求方法",
                                   "reason": "method_not_allowed"})
        app_id = match.group("app_id")
        status, decision = app.require_access(
            actor, "approve",
            _resource(actor or {}, kind="app", app_id=app_id))
        if status != 200:
            return _apps_deny(app, status, decision,
                              "权限不足：发布模板需要审批权限")
        try:
            record = market_mod.publish_template(
                actor, app_id, _apps_dir(app) / "market",
                apps_dir=_apps_dir(app), permissions=perm_mod,
                model=app.model(), log_file=app.log_file)
        except apps_mod.AppPermissionError as exc:
            log_mod.audit(app.log_file, "console.app_publish_denied",
                          actor=_apps_actor_id(actor), app_id=app_id,
                          reason=str(exc)[:200])
            return app._json(403, {
                "ok": False,
                "message": f"发布模板被拒绝：当前账号无权限或应用不可见",
                "reason": str(exc), "status_code": 403})
        except apps_mod.AppError as exc:
            return app._json(404, {"ok": False,
                                   "message": f"应用不存在或无法发布：{exc}",
                                   "reason": str(exc)})
        log_mod.audit(app.log_file, "console.app_published",
                      actor=_apps_actor_id(actor), app_id=app_id,
                      template_id=record.get("id", ""))
        return app._json(201, {"ok": True, "template": record})

    # -- 目标 ---------------------------------------------------------
    if route == "/api/goals":
        if method == "GET":
            status, decision = app.require_access(
                actor, "read", _resource(actor or {}, kind="goals"))
            if status != 200:
                return deny(status, decision)
            items = _goal_records(app, actor)
            return app._json(200, {"ok": True, "goals": items,
                                   "count": len(items)})
        if method == "POST":
            status, decision = app.require_access(
                actor, "add_goal", _resource(actor or {}, kind="goals"))
            if status != 200:
                return deny(status, decision)
            title = str(body.get("title") or "").strip()
            if not title:
                return app._json(400, {"ok": False, "reason": "missing_title"})
            enabled = _enabled(app)
            scope = _scope(app, actor)
            priority = str(body.get("priority") or "P2")
            goal = goals_mod.add_goal(
                _root(app) / "goals", title, priority=priority,
                deadline=str(body.get("deadline") or ""),
                owner=str(actor.get("id") or ""),
                body=str(body.get("body") or ""),
                org=scope["org"] if enabled else "",
                team=scope["team"] if enabled else "")
            log_mod.audit(app.log_file, "goal.add", goal_id=goal.get("id"),
                          org=scope["org"], team=scope["team"])
            return app._json(201, {"ok": True, "goal": _goal_view(goal)})
        return app._json(405, {"ok": False, "reason": "method_not_allowed"})

    # -- 审批列表 -----------------------------------------------------
    if route == "/api/approvals":
        if method != "GET":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "read", _resource(actor or {}, kind="approvals"))
        if status != 200:
            return deny(status, decision)
        drafts = [d for d in
                  approval_mod.list_pending(_root(app) / "drafts")
                  if _in_scope(app, actor, d)]
        items = [_draft_view(d) for d in drafts]
        return app._json(200, {"ok": True, "approvals": items,
                               "count": len(items)})

    # -- 审批通过 / 驳回 ----------------------------------------------
    match = _APPROVAL_ACTION_RE.match(route)
    if match:
        if method != "POST":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        draft_id = match.group("draft_id")
        action = match.group("action")
        status, decision = app.require_access(
            actor, "approve",
            _resource(actor or {}, kind="draft", draft_id=draft_id))
        if status != 200:
            return deny(status, decision)
        drafts_dir = _root(app) / "drafts"
        try:
            current = approval_mod.show_draft(drafts_dir, draft_id)
        except approval_mod.ApprovalError:
            return app._json(404, {"ok": False, "reason": "draft_not_found"})
        meta, _ = goals_mod.parse_frontmatter(current)
        if not _in_scope(app, actor, meta):
            return app._json(403, {"ok": False, "reason": "org_mismatch"})
        reviewer = str(actor.get("id") or "")
        try:
            if action == "approve":
                updated = approval_mod.approve(
                    drafts_dir, draft_id, reviewer=reviewer,
                    log_file=app.log_file)
            else:
                updated = approval_mod.reject(
                    drafts_dir, draft_id, reviewer=reviewer,
                    log_file=app.log_file)
        except approval_mod.ApprovalError as exc:
            return app._json(409, {"ok": False, "reason": str(exc)})
        chain = _append_chain(
            app, actor, action, str(updated.get("approval") or action),
            "console_review", {"draft_id": draft_id},
            {"draft": _draft_view(updated)})
        return app._json(200, {"ok": True, "draft": _draft_view(updated),
                               "chain_seq": chain.get("seq")})

    # -- 派活预览（dry-run，不写 hive）--------------------------------
    if route == "/api/dispatch/preview":
        if method != "GET":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "dispatch", _resource(actor or {}, kind="dispatch"))
        if status != 200:
            return deny(status, decision)
        drafts = [d for d in
                  dispatch_mod.load_approved_drafts(_root(app) / "drafts")
                  if _in_scope(app, actor, d)]
        agents = dispatch_mod.load_agents(_root(app) / "config" / "agents.csv")
        items = []
        for draft in drafts:
            agent = dispatch_mod.match_agent(draft, agents)
            view = _draft_view(draft)
            view["agent"] = agent
            view["needs"] = _as_list(draft.get("needs"))
            view["depends_on"] = _as_list(draft.get("depends_on"))
            items.append(view)
        return app._json(200, {"ok": True, "dry_run": True,
                               "drafts": items, "count": len(items)})

    # -- 发布到 hive ---------------------------------------------------
    if route == "/api/dispatch/publish":
        if method != "POST":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        draft_id = str(body.get("draft_id") or "").strip()
        agent = str(body.get("agent") or "").strip()
        status, decision = app.require_access(
            actor, "dispatch",
            _resource(actor or {}, kind="dispatch", draft_id=draft_id,
                      agent=agent))
        if status != 200:
            return deny(status, decision)
        if not draft_id:
            return app._json(400, {"ok": False, "reason": "missing_draft_id"})
        drafts = dispatch_mod.load_approved_drafts(_root(app) / "drafts")
        draft = next((d for d in drafts
                      if str(d.get("id") or "") == draft_id), None)
        if draft is None:
            return app._json(404, {
                "ok": False, "reason": "draft_not_found_or_not_approved"})
        if not _in_scope(app, actor, draft):
            log_mod.audit(app.log_file, "dispatch.denied",
                          deny_reason="org_mismatch", draft_id=draft_id)
            return app._json(403, {"ok": False, "reason": "org_mismatch"})
        if not agent:
            log_mod.audit(app.log_file, "dispatch.denied",
                          deny_reason="agent_required", draft_id=draft_id)
            return app._json(403, {"ok": False, "reason": "agent_required"})

        hive_dir = _hive_dir(app)
        if hive_dir is None:
            return app._json(409, {"ok": False, "reason": "hive_dir_unset"})
        try:
            gate = dispatch_mod.check_dispatch_agent(
                agent, draft, hive_dir=hive_dir, org_model=app.model(),
                log_file=app.log_file, audit=True)
        except dispatch_mod.DispatchError as exc:
            return app._json(403, {"ok": False, "reason": str(exc)})
        if not gate.get("allow"):
            return app._json(403, {
                "ok": False, "reason": gate.get("reason") or "agent_denied",
                "decision": gate})

        runner = getattr(app, "dispatch_runner", None)
        try:
            if runner is not None:
                published = dispatch_mod.publish_card(
                    draft, hive_dir, agent=agent, runner=runner,
                    org_model=app.model(), log_file=app.log_file)
            else:
                published = dispatch_mod.publish_card(
                    draft, hive_dir, agent=agent, org_model=app.model(),
                    log_file=app.log_file)
        except dispatch_mod.DispatchError as exc:
            return app._json(502, {"ok": False, "reason": str(exc)})
        state = str(published.get("status") or "")
        if state == "denied":
            return app._json(403, {"ok": False, "reason": published.get(
                "reason") or "agent_denied"})
        if state == "lost":
            return app._json(409, {"ok": False, "reason": "lost",
                                   "detail": published.get("detail")})
        if state != "published":
            return app._json(502, {"ok": False, "reason": state or "failed"})

        card_id = published.get("id")
        log_mod.audit(app.log_file, "dispatch.published",
                      draft_id=draft_id, card_id=card_id, agent=agent,
                      actor=str((actor or {}).get("id") or ""))
        _append_chain(app, actor, "publish", "published", "console_publish",
                      {"draft_id": draft_id, "agent": agent},
                      {"card_id": card_id, "draft": _draft_view(draft)})
        return app._json(200, {"ok": True, "card_id": card_id,
                               "agent": agent, "status": "published"})

    # -- 卡片 ---------------------------------------------------------
    if route == "/api/cards":
        if method != "GET":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "read", _resource(actor or {}, kind="cards"))
        if status != 200:
            return deny(status, decision)
        summary = _hive_summary(app)
        cards = [{"id": str(c.get("id") or ""),
                  "title": str(c.get("title") or ""),
                  "state": str(c.get("state") or ""),
                  "owner": str(c.get("owner") or "")}
                 for c in summary.get("cards") or [] if isinstance(c, dict)]
        return app._json(200, {
            "ok": True, "cards": cards,
            "counts": {"total": (summary.get("counts") or {}).get("total"),
                       "by_state": (summary.get("counts") or {}).get("by_state")},
            "agents": summary.get("agents") or []})

    # -- 知识 ---------------------------------------------------------
    if route == "/api/knowledge":
        if method != "GET":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "read", _resource(actor or {}, kind="knowledge"))
        if status != 200:
            return deny(status, decision)
        entries = knowledge_mod.search_knowledge_scoped(
            _root(app), actor, query=query.get("q") or None,
            category=query.get("category") or None,
            project=query.get("project") or None,
            log_file=app.log_file, model=app.model())
        items = [_knowledge_view(e) for e in entries]
        return app._json(200, {"ok": True, "entries": items,
                               "count": len(items)})

    # -- 夜跑 ---------------------------------------------------------
    if route == "/api/nights":
        if method != "GET":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "read", _resource(actor or {}, kind="nights"))
        if status != 200:
            return deny(status, decision)
        items = _night_items(_root(app))
        return app._json(200, {"ok": True, "nights": items,
                               "count": len(items)})

    # -- 合规 ---------------------------------------------------------
    if route == "/api/compliance":
        if method != "GET":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "read", _resource(actor or {}, kind="compliance"))
        if status != 200:
            return deny(status, decision)
        snapshot = compliance_mod.collect_compliance(_root(app), actor)
        return app._json(200, {"ok": True, "compliance": snapshot})

    # -- SSE ----------------------------------------------------------
    if route == "/api/stream":
        if method != "GET":
            return app._json(405, {"ok": False, "reason": "method_not_allowed"})
        status, decision = app.require_access(
            actor, "read", _resource(actor or {}, kind="stream"))
        if status != 200:
            return deny(status, decision)
        state = dash_mod.beacon_state_from_files(
            _root(app), hive_dir=_hive_dir(app))
        summary = _hive_summary(app)
        payload = {"generated_at": state.get("generated_at"),
                   "night": state.get("night"),
                   "progress": state.get("progress"),
                   "circuit": state.get("circuit"),
                   "cards": summary.get("counts")}
        text = dash_mod.render_summary_sse(payload) + \
            dash_mod.format_heartbeat()
        return 200, {"Content-Type": "text/event-stream; charset=utf-8",
                     "Cache-Control": "no-cache",
                     "Connection": "keep-alive"}, text

    return None
