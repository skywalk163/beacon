# -*- coding: utf-8 -*-
"""T-1081 控制台身份接入（本地 token / 系统用户）测试。

硬验收：
- 控制台与 CLI 对同一 actor/action/resource 的 can() 结果逐项一致（diff 为空）；
- 未登录访问受保护资源必拒（401）且 100% 落审计；
- 身份页显示的 org/team/position/role 与 config/org.yaml 一致（diff 为空）；
- 反证：故意让控制台绕过 can() 直接放行，测试必须红。
"""
from __future__ import annotations

import copy
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import console_auth as auth  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm  # noqa: E402
from beacon import webui  # noqa: E402

TOKENS = {
    "alice": "tok-alice-SUPERSECRET-0001",
    "lead-user": "tok-lead-SUPERSECRET-0002",
    "viewer-user": "tok-viewer-SUPERSECRET-0003",
    "owner-user": "tok-owner-SUPERSECRET-0004",
}


def _model():
    model = copy.deepcopy(org_mod.load_org_config())
    for item in (
            {"id": "lead-user", "org": "teamA", "team": "alpha",
             "position": "lead"},
            {"id": "viewer-user", "org": "teamA", "team": "alpha",
             "position": "viewer"},
            {"id": "owner-user", "org": "teamA", "team": "alpha",
             "position": "owner"}):
        model["members"].append(item)
    return model


def _env():
    return {"BEACON_CONSOLE_TOKENS": json.dumps(TOKENS, ensure_ascii=False)}


def _read_audit(path):
    if not Path(path).exists():
        return []
    return [json.loads(line) for line in
            Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _app(tmp_path):
    return webui.ConsoleApp(org_model=_model(),
                            sessions=auth.SessionStore(),
                            log_file=str(tmp_path / "beacon.log"),
                            env=_env())


def _sid_for(app, actor_id):
    actor = auth.resolve_actor(actor_id, app.model())
    assert actor is not None
    return app.sessions.create(actor)


def _cookie(sid):
    return {"Cookie": f"{auth.SESSION_COOKIE}={sid}"}


def _json_body(text):
    return json.loads(text)


# -- 1. 本地 token / 系统用户认证 ------------------------------------------

def test_authenticate_token_maps_to_org_actor(tmp_path):
    log_file = tmp_path / "beacon.log"
    actor = auth.authenticate_token(
        TOKENS["lead-user"], env=_env(), org_model=_model(),
        log_file=log_file)
    assert actor is not None
    assert actor["id"] == "lead-user"
    assert actor["org"] == "teamA" and actor["team"] == "alpha"
    assert actor["position"] == "lead" and actor["role"] == "operator"
    raw = log_file.read_text(encoding="utf-8")
    assert TOKENS["lead-user"] not in raw
    assert any(e.get("action") == "console.login" for e in _read_audit(log_file))


def test_authenticate_token_invalid_is_none_and_audited(tmp_path):
    log_file = tmp_path / "beacon.log"
    assert auth.authenticate_token(
        "wrong-token", env=_env(), org_model=_model(),
        log_file=log_file) is None
    entries = _read_audit(log_file)
    assert any(e.get("action") == "console.auth_failed"
               and e.get("reason") == "invalid_token" for e in entries)
    raw = log_file.read_text(encoding="utf-8")
    assert "wrong-token" not in raw
    assert TOKENS["alice"] not in raw


def test_system_user_login_requires_registered_member(tmp_path):
    log_file = tmp_path / "beacon.log"
    actor = auth.system_user_login("alice", org_model=_model(),
                                   log_file=log_file)
    assert actor is not None and actor["id"] == "alice"
    assert auth.system_user_login("nobody-xyz", org_model=_model(),
                                  log_file=log_file) is None
    assert any(e.get("action") == "console.auth_failed"
               and e.get("reason") == "unknown_system_user"
               for e in _read_audit(log_file))


def test_session_store_and_current_actor_from_cookie(tmp_path):
    app = _app(tmp_path)
    actor = auth.resolve_actor("alice", app.model())
    sid = app.sessions.create(actor)
    assert auth.get_session(sid, sessions=app.sessions)["id"] == "alice"
    got = auth.current_actor(headers=_cookie(sid), sessions=app.sessions)
    assert got is not None and got["id"] == "alice"
    assert auth.current_actor(headers={"Cookie": "beacon_session=bad"},
                              sessions=app.sessions) is None
    assert app.sessions.destroy(sid) is True
    assert auth.get_session(sid, sessions=app.sessions) is None


# -- 2. 登录流程 + 身份页 --------------------------------------------------

def test_login_flow_sets_cookie_and_identity_page_shows_who_and_can(tmp_path):
    app = _app(tmp_path)
    body = urllib.parse.urlencode({"token": TOKENS["lead-user"]})
    status, headers, _text = app.handle(
        "POST", "/login", headers={"Content-Type":
                                   "application/x-www-form-urlencoded"},
        body=body)
    assert status == 303 and headers.get("Location") == "/identity"
    set_cookie = headers.get("Set-Cookie", "")
    assert f"{auth.SESSION_COOKIE}=" in set_cookie and "HttpOnly" in set_cookie
    sid = set_cookie.split(";", 1)[0].split("=", 1)[1]

    status, headers, page = app.handle("GET", "/identity",
                                       headers=_cookie(sid))
    assert status == 200
    assert "teamA" in page and "alpha" in page
    assert "lead" in page and "operator" in page
    # 允许动作来自 permissions.matrix()：operator 不含 land/spend
    assert "dispatch" in page and "land" not in page
    assert TOKENS["lead-user"] not in page

    status, headers, raw = app.handle("GET", "/api/identity",
                                      headers=_cookie(sid))
    assert status == 200
    data = _json_body(raw)
    view = data["identity"]
    assert view["org"] == "teamA" and view["team"] == "alpha"
    assert view["position"] == "lead" and view["role"] == "operator"
    assert view["allowed_actions"] == perm.matrix(app.model())["operator"]


def test_login_bad_token_returns_401_and_audits(tmp_path):
    app = _app(tmp_path)
    status, _headers, _text = app.handle(
        "POST", "/login",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=urllib.parse.urlencode({"token": "bad-token"}))
    assert status == 401
    entries = _read_audit(app.log_file)
    assert any(e.get("action") == "console.auth_failed" for e in entries)


def test_identity_view_matches_org_yaml_diff_empty(tmp_path):
    model = _model()
    for actor_id in ("alice", "lead-user", "viewer-user", "owner-user"):
        member = auth.find_member(actor_id, model)
        view = auth.identity_view(actor_id, model)
        # 身份页字段与 config/org.yaml 成员配置逐字段 diff 为空
        expected = perm._norm_actor(member, model)
        assert view["org"] == expected["org"]
        assert view["team"] == expected["team"]
        assert view["position"] == expected["position"]
        assert view["role"] == expected["role"]
        assert view["allowed_actions"] == perm.allowed_actions(member, model)
        assert view["allowed_actions"] == \
            perm.matrix(model)[expected["role"]]


# -- 3. 未登录访问受保护资源必拒 + 100% 审计 --------------------------------

def test_unauthenticated_protected_resources_return_401_and_audit(tmp_path):
    app = _app(tmp_path)
    for path in ("/identity", "/api/identity",
                 "/protected?action=read&org=teamA&team=alpha"):
        status, headers, text = app.handle("GET", path)
        assert status == 401, path
        assert "application/json" in headers.get("Content-Type", "") \
            or "text/html" in headers.get("Content-Type", "")
        if path.startswith("/protected") or path == "/api/identity":
            data = _json_body(text)
            assert data["allow"] is False
            assert data["reason"] == "unauthenticated"
    entries = _read_audit(app.log_file)
    unauth = [e for e in entries if e.get("action") == "console.unauthorized"]
    assert len(unauth) == 3                     # 100% 落审计


# -- 4. can() 同源：控制台与 CLI 逐项一致（diff 为空） -----------------------

def test_console_and_cli_can_decisions_are_identical(tmp_path):
    app = _app(tmp_path)
    assert webui.authorize is perm.can
    assert webui.authorize is perm.cli_decision
    assert webui.authorize is perm.console_decision
    model = app.model()
    actions = ("read", "add_goal", "dispatch", "land", "spend", "export")
    resources = ({"org": "teamA", "team": "alpha"},
                 {"org": "teamB", "team": "beta"})
    diffs = []
    for actor_id in ("alice", "lead-user", "viewer-user", "owner-user"):
        for action in actions:
            for resource in resources:
                console = app.decide(actor_id, action, resource)
                cli = perm.can(actor_id, action, resource,
                               model=model, log_file=tmp_path / "cli.log",
                               audit=False)
                direct = perm.explain(actor_id, action, resource,
                                      model=model,
                                      log_file=tmp_path / "cli.log",
                                      audit=False)
                strip = lambda d: {k: v for k, v in d.items()
                                   if k != "audit_event"}
                if strip(console) != strip(cli) or strip(cli) != strip(direct):
                    diffs.append((actor_id, action, resource))
    assert diffs == []


def test_protected_endpoint_enforces_can_and_audits_denials(tmp_path):
    app = _app(tmp_path)
    # viewer 读本团队允许
    sid_viewer = _sid_for(app, "viewer-user")
    status, _h, raw = app.handle(
        "GET", "/protected?action=read&org=teamA&team=alpha",
        headers=_cookie(sid_viewer))
    assert status == 200 and _json_body(raw)["allow"] is True
    # viewer 越权 land 必拒 403
    status, _h, raw = app.handle(
        "GET", "/protected?action=land&org=teamA&team=alpha",
        headers=_cookie(sid_viewer))
    assert status == 403 and _json_body(raw)["allow"] is False
    # lead(operator) dispatch 本团队允许，land 拒
    sid_lead = _sid_for(app, "lead-user")
    status, _h, _raw = app.handle(
        "GET", "/protected?action=dispatch&org=teamA&team=alpha",
        headers=_cookie(sid_lead))
    assert status == 200
    status, _h, _raw = app.handle(
        "GET", "/protected?action=land&org=teamA&team=alpha",
        headers=_cookie(sid_lead))
    assert status == 403
    # owner(admin) 同组织跨团队 land 允许
    sid_owner = _sid_for(app, "owner-user")
    status, _h, _raw = app.handle(
        "GET", "/protected?action=land&org=teamA&team=beta",
        headers=_cookie(sid_owner))
    assert status == 200
    # alice 成员跨组织访问必拒
    sid_alice = _sid_for(app, "alice")
    status, _h, _raw = app.handle(
        "GET", "/protected?action=read&org=teamB&team=beta",
        headers=_cookie(sid_alice))
    assert status == 403
    entries = _read_audit(app.log_file)
    denied = [e for e in entries if e.get("action") == "permission.denied"]
    assert len(denied) >= 3          # viewer land / lead land / alice 跨组织
    assert all("resource" in e for e in denied)


# -- 5. 反证：故意让控制台绕过 can() 直接放行，测试必须红 --------------------

class _BypassApp(webui.ConsoleApp):
    """反证：绕过 permissions.can，受保护资源一律放行。"""

    def decide(self, actor, action, resource):
        return {"allow": True, "decision": "allow", "reason": "bypassed",
                "actor": actor, "action": action, "resource": resource,
                "audit_event": None}

    def require_access(self, actor, action, resource):
        return 200, {"allow": True, "decision": "allow", "reason": "bypassed"}


def _contract_violations(app):
    """独立契约检查器：检查 401 未登录拒绝、403 越权拒绝、允许放行。"""
    bad = []
    status, _h, _t = app.handle("GET", "/protected?action=read")
    if status != 401:
        bad.append("unauthenticated_allowed")
    sid_viewer = _sid_for(app, "viewer-user")
    status, _h, _t = app.handle(
        "GET", "/protected?action=land&org=teamA&team=alpha",
        headers=_cookie(sid_viewer))
    if status != 403:
        bad.append("forbidden_allowed")
    sid_lead = _sid_for(app, "lead-user")
    status, _h, _t = app.handle(
        "GET", "/protected?action=dispatch&org=teamA&team=alpha",
        headers=_cookie(sid_lead))
    if status != 200:
        bad.append("allowed_denied")
    return bad


def test_reverse_proof_bypassing_can_turns_red(tmp_path):
    good = _app(tmp_path)
    assert _contract_violations(good) == []          # 基线全绿
    broken = _BypassApp(org_model=_model(),
                        sessions=auth.SessionStore(),
                        log_file=str(tmp_path / "broken.log"),
                        env=_env())
    bad = _contract_violations(broken)
    assert "unauthenticated_allowed" in bad
    assert "forbidden_allowed" in bad