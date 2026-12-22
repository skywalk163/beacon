# -*- coding: utf-8 -*-
"""T-1175 · V13 A-6 控制台「我的应用」页面（全员自造入口）测试。

硬验收：
- 非开发者 5 分钟内完成「登录→建应用→发布模板」全链路（真实 HTTP 请求，9 步以内）；
- 越权创建必拒（403 + 中文提示 + 审计）；跨 org 应用 0 泄漏；
- node --check apps.js exit 0；全量回归 0 failed；
- 反证：绕过权限创建测试必须红。
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import apps as apps_mod  # noqa: E402
from beacon import console_auth as auth  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm_mod  # noqa: E402
from beacon import webui  # noqa: E402
from beacon import webui_api  # noqa: E402

TOKENS = {
    "alice": "tok-alice-SUPERSECRET-0001",
    "bob": "tok-bob-SUPERSECRET-0002",
    "owner-user": "tok-owner-SUPERSECRET-0003",
    "owner-b": "tok-ownerb-SUPERSECRET-0004",
    "viewer-user": "tok-viewer-SUPERSECRET-0005",
    "lead-user": "tok-lead-SUPERSECRET-0006",
}
NODE = shutil.which("node")


def _model() -> dict:
    model = copy.deepcopy(org_mod.load_org_config())
    for member in (
            {"id": "owner-user", "org": "teamA", "team": "alpha",
             "position": "owner"},
            {"id": "owner-b", "org": "teamB", "team": "beta",
             "position": "owner"},
            {"id": "viewer-user", "org": "teamA", "team": "alpha",
             "position": "viewer"},
            {"id": "lead-user", "org": "teamA", "team": "alpha",
             "position": "lead"}):
        model["members"].append(member)
    return model


def _env() -> dict:
    return {"BEACON_CONSOLE_TOKENS": json.dumps(TOKENS, ensure_ascii=False)}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root / "config" / "org.yaml",
           (ROOT / "config" / "org.yaml").read_text(encoding="utf-8"))
    return root


def _app(tmp_path: Path, root: Path) -> webui.ConsoleApp:
    return webui.ConsoleApp(
        org_model=_model(), sessions=auth.SessionStore(),
        log_file=str(tmp_path / "beacon.log"), env=_env(), root=root,
        hive_dir=root / "hive")


def _audit_entries(log_file: Path) -> list[dict]:
    if not Path(log_file).exists():
        return []
    return [json.loads(line)
            for line in Path(log_file).read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _audit_actions(log_file: Path) -> list[str]:
    return [e.get("action") for e in _audit_entries(log_file)]


# ---------------------------------------------------------------------------
# 真实 HTTP 服务
# ---------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(opener, url, *, data=None, headers=None, timeout=10):
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data is not None else "GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8")


def _login(base: str, token: str):
    opener = urllib.request.build_opener(
        _NoRedirect, urllib.request.ProxyHandler({}))
    body = urllib.parse.urlencode({"token": token}).encode("utf-8")
    status, headers, _text = _request(
        opener, base + "/login", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert status == 303, status
    cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
    assert auth.SESSION_COOKIE + "=" in cookie
    return opener, {"Cookie": cookie}


class _Server:
    def __init__(self, app):
        handler = type("_BoundHandler", (webui._Handler,), {"app": app})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)

    def __enter__(self):
        self.thread.start()
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def _post_json(opener, url, payload, headers):
    return _request(
        opener, url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"})


# ---------------------------------------------------------------------------
# 1. 非开发者 5 分钟全链路（真实 HTTP，9 步以内）
# ---------------------------------------------------------------------------

def test_non_developer_login_create_app_publish_template(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    started = time.time()
    rows = []
    with _Server(app) as base:
        # 第 1 步：登录（token 换 session）
        opener, headers = _login(base, TOKENS["owner-user"])
        rows.append("login")
        # 第 2 步：打开控制台（侧栏含第九项「我的应用」）
        status, _h, page = _request(opener, base + "/console",
                                    headers=headers)
        assert status == 200
        assert 'href="#apps"' in page and 'data-view="apps"' in page
        assert "我的应用" in page
        rows.append("console")
        # 第 3 步：取模板（内置 3 个）
        status, _h, text = _request(opener, base + "/api/apps/templates",
                                    headers=headers)
        assert status == 200
        templates = json.loads(text)["templates"]
        assert [t["id"] for t in templates] and "tpl-finance-reconcile" in \
            [t["id"] for t in templates]
        rows.append("templates")
        # 第 4 步：填表创建应用
        status, _h, text = _post_json(
            opener, base + "/api/apps",
            {"name": "财务对账应用", "template_ref": "tpl-finance-reconcile"},
            headers)
        assert status == 201, text
        created = json.loads(text)["app"]
        assert created["id"] == "A-0001"
        assert created["name"] == "财务对账应用"
        assert created["org"] == "teamA" and created["team"] == "alpha"
        rows.append("create")
        # 第 5 步：列表出现新应用
        status, _h, text = _request(opener, base + "/api/apps",
                                    headers=headers)
        assert status == 200
        payload = json.loads(text)
        assert payload["count"] == 1
        assert payload["apps"][0]["id"] == "A-0001"
        rows.append("list")
        # 第 6 步：发布模板
        status, _h, text = _post_json(
            opener, base + "/api/apps/A-0001/publish", {}, headers)
        assert status == 201, text
        record = json.loads(text)["template"]
        assert record["id"] == "mkt-A-0001"
        assert record["status"] == "pending"
        rows.append("publish")
        # 第 7 步：模板市场可见新模板
        status, _h, text = _request(opener, base + "/api/apps/templates",
                                    headers=headers)
        assert status == 200
        market = json.loads(text)["market"]
        assert [m["id"] for m in market] == ["mkt-A-0001"]
        rows.append("market")
    elapsed = time.time() - started
    assert len(rows) <= 9
    assert elapsed < 300
    actions = _audit_actions(tmp_path / "beacon.log")
    assert "console.login" in actions
    assert "app.create" in actions and "console.app_created" in actions
    assert "market.publish" in actions and "console.app_published" in actions


# ---------------------------------------------------------------------------
# 2. 权限：合法创建成功 / 越权创建 403 + 中文提示 + 审计
# ---------------------------------------------------------------------------

def test_member_can_create_doc_app_but_finance_denied(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    with _Server(app) as base:
        opener, headers = _login(base, TOKENS["alice"])
        # member 建低风险文档整理应用 → 合规，成功
        status, _h, text = _post_json(
            opener, base + "/api/apps",
            {"name": "文档整理助手", "template_ref": "tpl-doc-organize"},
            headers)
        assert status == 201, text
        created = json.loads(text)["app"]
        tpl = apps_mod.get_template("tpl-doc-organize")
        assert apps_mod.template_field_diff(created, tpl) == {}
        # member 建需要 dispatch 的财务对账应用 → 403 + 中文提示 + 审计
        status, _h, text = _post_json(
            opener, base + "/api/apps",
            {"name": "越权对账应用", "template_ref": "tpl-finance-reconcile"},
            headers)
        assert status == 403, text
        body = json.loads(text)
        assert body["ok"] is False
        assert "拒绝" in body["message"] or "权限" in body["message"]
        # 仍只有 1 个应用，越权创建未落盘
        status, _h, text = _request(opener, base + "/api/apps",
                                    headers=headers)
        assert json.loads(text)["count"] == 1
    actions = _audit_actions(tmp_path / "beacon.log")
    assert "app.create_denied" in actions
    assert "console.app_create_denied" in actions


def test_viewer_create_denied_403_chinese_and_audit(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    with _Server(app) as base:
        opener, headers = _login(base, TOKENS["viewer-user"])
        # 只读成员可读列表
        status, _h, text = _request(opener, base + "/api/apps",
                                    headers=headers)
        assert status == 200 and json.loads(text)["count"] == 0
        # 写操作必拒 403 + 中文提示
        status, _h, text = _post_json(
            opener, base + "/api/apps",
            {"name": "只读成员的非法应用", "template_ref": "tpl-doc-organize"},
            headers)
        assert status == 403
        body = json.loads(text)
        assert body["ok"] is False and "权限" in body["message"]
    entries = _audit_entries(tmp_path / "beacon.log")
    actions = [e.get("action") for e in entries]
    assert "permission.denied" in actions
    assert "console.denied" in actions


def test_lead_cannot_publish_template_403_chinese_and_audit(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    with _Server(app) as base:
        opener, headers = _login(base, TOKENS["lead-user"])
        # lead(operator) 可创建财务对账应用（具备 add_goal/publish_draft/dispatch/read）
        status, _h, text = _post_json(
            opener, base + "/api/apps",
            {"name": "组长创建的应用", "template_ref": "tpl-finance-reconcile"},
            headers)
        assert status == 201, text
        app_id = json.loads(text)["app"]["id"]
        # 但发布模板需要 approve 权限 → 403 + 中文提示
        status, _h, text = _post_json(
            opener, base + f"/api/apps/{app_id}/publish", {}, headers)
        assert status == 403, text
        body = json.loads(text)
        assert body["ok"] is False and "权限" in body["message"]
        status, _h, text = _request(opener, base + "/api/apps/templates",
                                    headers=headers)
        assert json.loads(text)["market"] == []
    actions = _audit_actions(tmp_path / "beacon.log")
    assert "console.denied" in actions
    assert "permission.denied" in actions


# ---------------------------------------------------------------------------
# 3. 自然语言 → 草稿
# ---------------------------------------------------------------------------

def test_intent_endpoint_app_and_goal_drafts(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    with _Server(app) as base:
        opener, headers = _login(base, TOKENS["alice"])
        status, _h, text = _post_json(
            opener, base + "/api/apps/intent",
            {"text": "建个财务对账应用"}, headers)
        assert status == 200, text
        payload = json.loads(text)
        assert payload["ok"] is True
        assert payload["intent"]["kind"] == "app"
        assert payload["intent"]["source"] == "rule"
        assert payload["intent"]["suggested_template"] == "tpl-finance-reconcile"
        assert payload["app_draft"]["template_ref"] == "tpl-finance-reconcile"
        assert payload["template_exists"] is True
        assert payload["goal_draft"] is None

        status, _h, text = _post_json(
            opener, base + "/api/apps/intent",
            {"text": "帮我每天巡检三个仓的 CI"}, headers)
        assert status == 200, text
        payload = json.loads(text)
        assert payload["intent"]["kind"] == "goal"
        draft = payload["goal_draft"]
        assert set(draft) == {"title", "priority", "deadline",
                              "auto_decompose", "owner", "body"}
        assert "巡检" in draft["title"] and draft["priority"] == "P2"
        assert payload["app_draft"] is None

        # 空文本 → 400 中文提示
        status, _h, text = _post_json(
            opener, base + "/api/apps/intent", {"text": "  "}, headers)
        assert status == 400
        assert "请输入" in json.loads(text)["message"]


# ---------------------------------------------------------------------------
# 4. 跨租户 0 泄漏
# ---------------------------------------------------------------------------

def test_cross_org_apps_and_market_zero_leak(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    with _Server(app) as base:
        owner, owner_headers = _login(base, TOKENS["owner-user"])
        status, _h, text = _post_json(
            owner, base + "/api/apps",
            {"name": "A 团队应用", "template_ref": "tpl-finance-reconcile"},
            owner_headers)
        assert status == 201
        app_id = json.loads(text)["app"]["id"]
        status, _h, text = _post_json(
            owner, base + f"/api/apps/{app_id}/publish", {}, owner_headers)
        assert status == 201
        template_id = json.loads(text)["template"]["id"]

        # B 组织 owner：列表 0 泄漏、市场 0 泄漏、跨 org 发布必拒
        bob, bob_headers = _login(base, TOKENS["owner-b"])
        status, _h, text = _request(bob, base + "/api/apps",
                                    headers=bob_headers)
        assert status == 200 and json.loads(text)["count"] == 0
        status, _h, text = _request(bob, base + "/api/apps/templates",
                                    headers=bob_headers)
        assert status == 200
        payload = json.loads(text)
        assert len(payload["templates"]) == 3  # 内置模板全局可见
        assert payload["market"] == [] and payload["market_count"] == 0
        status, _h, text = _post_json(
            bob, base + f"/api/apps/{app_id}/publish", {}, bob_headers)
        assert status == 403, text
        assert json.loads(text)["ok"] is False
        # 市场仍只有 A 团队 1 个模板
        status, _h, text = _request(owner, base + "/api/apps/templates",
                                    headers=owner_headers)
        market = json.loads(text)["market"]
        assert [m["id"] for m in market] == [template_id]
    actions = _audit_actions(tmp_path / "beacon.log")
    assert "market.publish_denied" in actions


# ---------------------------------------------------------------------------
# 5. 未登录 / 错误方法 / JS 语法 / 静态资源
# ---------------------------------------------------------------------------

def test_unauthenticated_new_endpoints_401_chinese(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    opener = urllib.request.build_opener(
        _NoRedirect, urllib.request.ProxyHandler({}))
    with _Server(app) as base:
        for method, path in (
                ("GET", "/api/apps"),
                ("GET", "/api/apps/templates"),
                ("POST", "/api/apps/intent"),
                ("POST", "/api/apps/A-0001/publish")):
            status, _h, text = _request(
                opener, base + path,
                data=b"{}" if method == "POST" else None,
                headers={"Content-Type": "application/json"})
            assert status == 401, path
            body = json.loads(text)
            assert body["ok"] is False and body["message"] == "请先登录"
    assert "console.unauthorized" in _audit_actions(tmp_path / "beacon.log")


def test_js_syntax_and_apps_view_assets(tmp_path):
    if NODE:
        cp = subprocess.run(
            [NODE, "--check", str(ROOT / "beacon" / "webui" / "views" / "apps.js")],
            capture_output=True, text=True)
        assert cp.returncode == 0, cp.stderr
    index = (ROOT / "beacon" / "webui" / "index.html").read_text(
        encoding="utf-8")
    assert 'href="#apps"' in index and 'data-view="apps"' in index
    assert "我的应用" in index
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    with _Server(app) as base:
        opener, headers = _login(base, TOKENS["alice"])
        status, resp_headers, text = _request(
            opener, base + "/static/views/apps.js", headers=headers)
        assert status == 200
        assert "javascript" in resp_headers.get("Content-Type", "")
        assert "BeaconViews.apps" in text
        status, _h, page = _request(opener, base + "/console", headers=headers)
        assert status == 200 and 'href="#apps"' in page


def test_wrong_method_returns_405_chinese(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    with _Server(app) as base:
        opener, headers = _login(base, TOKENS["alice"])
        status, _h, text = _request(opener, base + "/api/apps/intent",
                                    headers=headers)
        assert status == 405
        assert "不支持" in json.loads(text)["message"]


# ---------------------------------------------------------------------------
# 6. 反证：绕过权限检查，测试必须红
# ---------------------------------------------------------------------------

def test_counterproof_bypass_create_permission_turns_red(tmp_path):
    def _alice_finance_create_rejected(base: Path) -> bool:
        root = _make_root(base)
        app = _app(base, root)
        with _Server(app) as url:
            opener, headers = _login(url, TOKENS["alice"])
            status, _h, _text = _post_json(
                opener, url + "/api/apps",
                {"name": "越权对账应用", "template_ref": "tpl-finance-reconcile"},
                headers)
            return status == 403

    # 基线：权限封顶生效，member 建财务对账应用必拒（绿）
    assert _alice_finance_create_rejected(tmp_path / "ok") is True

    # 反证：把权限判定换成恒允许（绕过 require_access + can_create）→ 必拒断言变红
    allow = {"allow": True, "decision": "allow", "reason": "bypassed"}
    import pytest as _pytest  # noqa: F401
    mp = _pytest.MonkeyPatch()
    mp.setattr(webui, "authorize", lambda *a, **k: dict(allow))
    mp.setattr(perm_mod, "can", lambda *a, **k: dict(allow))
    try:
        with pytest.raises(AssertionError):
            assert _alice_finance_create_rejected(tmp_path / "bad") is True
    finally:
        mp.undo()