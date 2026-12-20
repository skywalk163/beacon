# -*- coding: utf-8 -*-
"""T-1146 灯台控制台 · 知识/夜跑/合规视图 + 端到端验收测试。

硬验收：
- 八视图全部可访问且渲染非空（真实 HTTP 请求）；
- 端到端：登录 → 看驾驶舱 → 审批一张草稿 → 发布到 hive → 看板确认；
- 知识库私有知识 0 泄漏；合规视图缺测 null 不当 0；
- node --check 全部 JS exit 0；
- 反证：绕过登录直达任一视图，测试必须红。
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
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import console_auth as auth  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import webui  # noqa: E402

TOKENS = {
    "alice": "tok-alice-SUPERSECRET-0001",
    "reviewer-user": "tok-reviewer-SUPERSECRET-0002",
    "lead-user": "tok-lead-SUPERSECRET-0003",
}
NODE = shutil.which("node")
VIEWS = ["overview", "goals", "approvals", "dispatch",
         "cards", "knowledge", "nights", "compliance"]


# ---------------------------------------------------------------------------
# 造数据 / 造 app
# ---------------------------------------------------------------------------

def _model() -> dict:
    model = copy.deepcopy(org_mod.load_org_config())
    for member in (
            {"id": "reviewer-user", "org": "teamA", "team": "alpha",
             "position": "reviewer"},
            {"id": "lead-user", "org": "teamA", "team": "alpha",
             "position": "lead"}):
        model["members"].append(member)
    return model


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _draft(root: Path, draft_id: str, *, approval="need_approval",
           title="草稿", org="teamA", team="alpha") -> None:
    lines = [
        "---", f"id: {draft_id}", "goal_id: G-0001", f"title: {title}",
        "repo: beacon", "series: demo", "priority: P1",
        "needs: python, pytest",
        "verify: python -m pytest -q tests/example.py",
        "paths: beacon/example.py", "risk: high", f"approval: {approval}",
        f"org: {org}", f"team: {team}", "---", "正文",
    ]
    _write(root / "drafts" / f"{draft_id}-demo.md", "\n".join(lines) + "\n")


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root / "config" / "org.yaml",
           (ROOT / "config" / "org.yaml").read_text(encoding="utf-8"))
    _write(root / "config" / "agents.csv",
           "name,host,mode,abilities,capabilities,repos\n"
           "doubao-mac,host,manual,code,linux,beacon\n")
    _write(root / "goals" / "G-0001-demo.md",
           "---\nid: G-0001\ntitle: 团队目标\npriority: P1\nstatus: active\n"
           "org: teamA\nteam: alpha\n---\n")
    _draft(root, "D-0001", title="待审草稿")
    _draft(root, "D-0002", approval="approved", title="已批准草稿")
    day = datetime.now().astimezone().strftime("%Y-%m-%d")
    _write(root / "reports" / f"night-{day}" / "run_night.json",
           json.dumps({"ok": True,
                       "stats": {"claimed": 3, "done": 2, "failed": 1},
                       "iterations": 4, "stop_reason": "max_iterations"}))
    _write(root / "reports" / f"night-{day}" / "verify.json",
           json.dumps({"ok": True}))
    _write(root / "reports" / f"night-{day}" / "shadow.jsonl",
           '{"id": 1}\n{"id": 2}\n')
    _write(root / "hive" / "tasks" / "beacon" / "T-8001.md",
           "---\nid: T-8001\ntitle: 既有卡\nowner: doubao-mac\n"
           "state: ready\n---\n")
    entries = [
        {"id": "K-1", "title": "可检索知识", "content": "审批与夜跑",
         "category": "ops", "source": "night", "confidence": 0.9,
         "feedback_score": 1, "status": "active", "org": "teamA",
         "team": "alpha", "visibility": "tenant"},
        {"id": "K-2", "title": "跨组织私有", "content": "不可见",
         "category": "ops", "status": "active", "org": "teamB",
         "team": "beta", "visibility": "tenant"},
    ]
    _write(root / "knowledge" / "knowledge_entries.jsonl",
           "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    return root


class _FakeRunner:
    """模拟 hive task new：写入卡片文件并返回 card_id（不调用真实 hive）。"""

    def __init__(self, root: Path):
        self.root = root
        self.calls = []

    def __call__(self, cmd, cwd, timeout=120.0):
        self.calls.append(list(cmd))
        if "new" in cmd:
            _write(self.root / "hive" / "tasks" / "beacon" / "T-9001.md",
                   "---\nid: T-9001\ntitle: 已发布卡\nowner: doubao-mac\n"
                   "state: ready\n---\n")
            return _Proc("已创建 T-9001\n")
        return _Proc("已指派\n")


class _Proc:
    def __init__(self, stdout=""):
        self.returncode = 0
        self.stdout = stdout
        self.stderr = ""


def _app(tmp_path, root, runner=None):
    return webui.ConsoleApp(
        org_model=_model(), sessions=auth.SessionStore(),
        log_file=str(tmp_path / "beacon.log"),
        env={"BEACON_CONSOLE_TOKENS": json.dumps(TOKENS, ensure_ascii=False)},
        root=root, hive_dir=root / "hive", dispatch_runner=runner)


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


def _login(base, token):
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


# ---------------------------------------------------------------------------
# 1. 端到端（真实 HTTP）
# ---------------------------------------------------------------------------

def test_end_to_end_login_approve_publish_board(tmp_path):
    root = _make_root(tmp_path)
    runner = _FakeRunner(root)
    app = _app(tmp_path, root, runner)
    started = time.time()
    with _Server(app) as base:
        # 登录（reviewer 审批）
        reviewer, reviewer_headers = _login(base, TOKENS["reviewer-user"])
        # 驾驶舱
        status, _headers, text = _request(
            reviewer, base + "/console", headers=reviewer_headers)
        assert status == 200
        for view in VIEWS:
            assert f'href="#{view}"' in text, view
        status, _headers, text = _request(
            reviewer, base + "/api/overview", headers=reviewer_headers)
        assert status == 200 and json.loads(text)["overview"]["night"]["phase"] == "done"
        # 八视图数据接口全部可访问且非空
        for path in ("/api/goals", "/api/approvals", "/api/cards",
                     "/api/knowledge", "/api/nights", "/api/compliance"):
            status, _headers, text = _request(
                reviewer, base + path, headers=reviewer_headers)
            assert status == 200, path
            payload = json.loads(text)
            assert payload.get("ok") is True, path
            assert len(text) > 2, path
        status, _headers, text = _request(
            reviewer, base + "/api/stream", headers=reviewer_headers)
        assert status == 200 and "data: " in text

        # 审批一张草稿
        status, _headers, text = _request(
            reviewer, base + "/api/approvals/D-0001/approve",
            data=json.dumps({}).encode("utf-8"),
            headers={**reviewer_headers, "Content-Type": "application/json"})
        assert status == 200
        assert json.loads(text)["draft"]["approval"] == "approved"

        # 派活预览（lead 有 dispatch 权限）
        lead, lead_headers = _login(base, TOKENS["lead-user"])
        status, _headers, text = _request(
            lead, base + "/api/dispatch/preview", headers=lead_headers)
        assert status == 200
        ids = sorted(d["id"] for d in json.loads(text)["drafts"])
        assert ids == ["D-0001", "D-0002"]

        # 发布到 hive
        status, _headers, text = _request(
            lead, base + "/api/dispatch/publish",
            data=json.dumps({"draft_id": "D-0002",
                             "agent": "doubao-mac"}).encode("utf-8"),
            headers={**lead_headers, "Content-Type": "application/json"})
        assert status == 200
        card_id = json.loads(text)["card_id"]
        assert card_id == "T-9001"

        # 看板确认
        status, _headers, text = _request(
            lead, base + "/api/cards", headers=lead_headers)
        assert status == 200
        assert card_id in [c["id"] for c in json.loads(text)["cards"]]

        # 三个只读视图 JS 可访问且非空
        for name in ("knowledge", "nights", "compliance"):
            status, headers, text = _request(
                lead, base + "/static/views/" + name + ".js",
                headers=lead_headers)
            assert status == 200 and "javascript" in headers.get(
                "Content-Type", "") and text.strip()
    elapsed = time.time() - started
    assert runner.calls and elapsed < 300


def test_unauthenticated_cannot_reach_any_view(tmp_path):
    """反证：绕过登录直达任一视图/接口，测试必须红。"""
    root = _make_root(tmp_path)
    app = _app(tmp_path, root, _FakeRunner(root))
    opener = urllib.request.build_opener(
        _NoRedirect, urllib.request.ProxyHandler({}))
    with _Server(app) as base:
        status, headers, _text = _request(opener, base + "/console")
        assert status == 302 and headers.get("Location") == "/login"
        for path in ("/api/overview", "/api/goals", "/api/approvals",
                     "/api/dispatch/preview", "/api/cards", "/api/knowledge",
                     "/api/nights", "/api/compliance"):
            status, _headers, text = _request(opener, base + path)
            assert status == 401, path
            assert json.loads(text)["reason"] == "unauthenticated", path


# ---------------------------------------------------------------------------
# 2. 视图数据正确性
# ---------------------------------------------------------------------------

def test_knowledge_private_entries_do_not_leak(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root, _FakeRunner(root))
    sid = app.sessions.create(auth.resolve_actor("alice", app.model()))
    status, _headers, text = app.handle(
        "GET", "/api/knowledge",
        headers={"Cookie": f"{auth.SESSION_COOKIE}={sid}"})
    assert status == 200
    ids = [e["id"] for e in json.loads(text)["entries"]]
    assert "K-1" in ids and "K-2" not in ids


def test_compliance_missing_values_are_null_not_zero(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root, _FakeRunner(root))
    sid = app.sessions.create(auth.resolve_actor("alice", app.model()))
    status, _headers, text = app.handle(
        "GET", "/api/compliance",
        headers={"Cookie": f"{auth.SESSION_COOKIE}={sid}"})
    assert status == 200
    dims = json.loads(text)["compliance"]["dimensions"]
    assert dims["data_residency"]["available"] is False
    assert dims["data_residency"]["valid"] is None
    assert dims["approval_chain"]["count"] is None
    assert dims["alerts"]["count"] is None
    assert dims["circuit_breaker"]["open"] is None


# ---------------------------------------------------------------------------
# 3. JS 语法 / 文档
# ---------------------------------------------------------------------------

@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_all_view_scripts_pass_node_check():
    scripts = [ROOT / "beacon/webui/app.js"] + \
        sorted((ROOT / "beacon/webui/views").glob("*.js"))
    assert len(scripts) >= 8                      # app + 7 视图
    for script in scripts:
        proc = subprocess.run([NODE, "--check", str(script)],
                              capture_output=True, text=True)
        assert proc.returncode == 0, f"{script.name}: {proc.stderr}"


def test_console_docs_cover_login_views_and_publish():
    doc = (ROOT / "docs" / "console.md").read_text(encoding="utf-8")
    for keyword in ("登录", "八视图", "审批", "发布到 hive", "权限",
                    "真人走查"):
        assert keyword in doc, keyword
    for view in VIEWS:
        assert "#" + view in doc, view
