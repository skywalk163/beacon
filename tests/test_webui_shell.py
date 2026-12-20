# -*- coding: utf-8 -*-
"""T-1142 灯台 Web 控制台 · 骨架与静态服务路由测试。

硬验收：
- /console 未登录 302 到 /login；登录后 200 且含八视图导航；
- /static/app.js 返回正确 Content-Type 与内容；/static/../secret 必拒（404/403）；
- 所有受保护路由走 permissions.can（与 CLI 同源，diff 为空）；
- 反证：放行路径穿越，测试必须红。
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
    "bob": "tok-bob-SUPERSECRET-0002",
}

VIEWS = ["overview", "goals", "approvals", "dispatch",
         "cards", "knowledge", "nights", "compliance"]


def _model() -> dict:
    return copy.deepcopy(org_mod.load_org_config())


def _env() -> dict:
    return {"BEACON_CONSOLE_TOKENS": json.dumps(TOKENS, ensure_ascii=False)}


def _read_audit(path):
    if not Path(path).exists():
        return []
    return [json.loads(line) for line in
            Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _app(tmp_path, *, root=None, static_dir=None):
    return webui.ConsoleApp(
        org_model=_model(), sessions=auth.SessionStore(),
        log_file=str(tmp_path / "beacon.log"), env=_env(),
        root=root, static_dir=static_dir)


def _sid_for(app, actor_id):
    actor = auth.resolve_actor(actor_id, app.model())
    assert actor is not None
    return app.sessions.create(actor)


def _cookie(sid):
    return {"Cookie": f"{auth.SESSION_COOKIE}={sid}"}


# -- 1. 静态资源 -----------------------------------------------------------

def test_static_app_js_served_with_content_type(tmp_path):
    app = _app(tmp_path)
    status, headers, body = app.handle("GET", "/static/app.js")
    assert status == 200
    assert "javascript" in headers.get("Content-Type", "")
    assert "BeaconConsole" in body


def test_static_style_css_served(tmp_path):
    app = _app(tmp_path)
    status, headers, body = app.handle("GET", "/static/style.css")
    assert status == 200
    assert "text/css" in headers.get("Content-Type", "")
    assert ".console-nav" in body


def test_static_unknown_file_404(tmp_path):
    app = _app(tmp_path)
    status, _headers, _body = app.handle("GET", "/static/nope.js")
    assert status == 404


def test_static_path_traversal_is_rejected(tmp_path):
    """反证：放行路径穿越（../secret.txt 可读），本测试必须红。"""
    root = tmp_path
    static = root / "webui"
    static.mkdir()
    (static / "app.js").write_text("window.ok = 1;\n", encoding="utf-8")
    (root / "secret.txt").write_text("TOP-SECRET\n", encoding="utf-8")
    app = _app(tmp_path, root=root, static_dir=static)

    # 合法文件可读
    status, _headers, body = app.handle("GET", "/static/app.js")
    assert status == 200 and "window.ok" in body

    for path in (
            "/static/../secret.txt",
            "/static/%2e%2e/secret.txt",
            "/static/..%2fsecret.txt",
            "/static/./../secret.txt",
            "/static/%2e%2e%2fsecret.txt",
            "/static/..\\secret.txt"):
        status, _headers, body = app.handle("GET", path)
        assert status in (403, 404), path
        assert "TOP-SECRET" not in body, path
    assert app.resolve_static("../secret.txt") is None


# -- 2. /console 登录与导航 ------------------------------------------------

def test_console_unauthenticated_redirects_to_login(tmp_path):
    app = _app(tmp_path)
    status, headers, _body = app.handle("GET", "/console")
    assert status == 302
    assert headers.get("Location") == "/login"


def test_console_logged_in_renders_eight_view_nav(tmp_path):
    app = _app(tmp_path)
    sid = _sid_for(app, "alice")
    status, headers, page = app.handle("GET", "/console",
                                       headers=_cookie(sid))
    assert status == 200
    assert "text/html" in headers.get("Content-Type", "")
    for view in VIEWS:
        assert f'href="#{view}"' in page, view
        assert f'data-view="{view}"' in page, view
    assert 'id="identity-bar"' in page
    for field in ("org", "team", "role", "actor"):
        assert f'data-identity="{field}"' in page


def test_console_denied_actor_gets_403_and_audit(tmp_path):
    """受保护路由确实走 permissions.can：去掉 read 权限后必拒并落审计。"""
    model = _model()
    model["roles"]["member"]["permissions"] = ["add_goal"]
    app = webui.ConsoleApp(org_model=model, sessions=auth.SessionStore(),
                           log_file=str(tmp_path / "beacon.log"), env=_env())
    sid = _sid_for(app, "alice")
    status, _headers, _body = app.handle("GET", "/console",
                                         headers=_cookie(sid))
    assert status == 403
    entries = _read_audit(app.log_file)
    assert any(e.get("action") == "permission.denied" for e in entries)


def test_console_authorization_is_same_function_as_cli(tmp_path):
    assert webui.authorize is perm.can
    assert webui.authorize is perm.console_decision
    assert webui.authorize is perm.cli_decision


def test_login_flow_still_works_after_static_routes(tmp_path):
    app = _app(tmp_path)
    body = urllib.parse.urlencode({"token": TOKENS["alice"]})
    status, headers, _text = app.handle(
        "POST", "/login",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=body)
    assert status == 303 and headers.get("Location") == "/identity"
