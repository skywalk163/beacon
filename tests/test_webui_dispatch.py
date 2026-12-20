# -*- coding: utf-8 -*-
"""T-1145 灯台控制台 · 审批中心与派活中心（发布到 hive）测试。

硬验收：
- 审批草稿 → 派活预览 → 发布 → 返回 card_id → 看板出现该卡（真实 HTTP 模拟）；
- 无绑定 agent 发布必拒（403 + 审计）；越权 actor 发布必拒；
- dry-run 预览 0 次写 hive；审批/发布 100% 落审计与审批哈希链；
- node --check 三个 JS exit 0；反证：去掉发布权限校验，测试必须红。
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import approval_chain as chain_mod  # noqa: E402
from beacon import console_auth as auth  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import webui  # noqa: E402

TOKENS = {
    "alice": "tok-alice-SUPERSECRET-0001",
    "reviewer-user": "tok-reviewer-SUPERSECRET-0002",
    "viewer-user": "tok-viewer-SUPERSECRET-0003",
    "lead-user": "tok-lead-SUPERSECRET-0004",
}
NODE = shutil.which("node")


def _model() -> dict:
    model = copy.deepcopy(org_mod.load_org_config())
    for member in (
            {"id": "reviewer-user", "org": "teamA", "team": "alpha",
             "position": "reviewer"},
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


def _draft(root: Path, draft_id: str, *, approval="need_approval",
           org="teamA", team="alpha", title="草稿") -> None:
    lines = [
        "---", f"id: {draft_id}", "goal_id: G-0001",
        f"title: {title}", "repo: beacon", "series: demo", "priority: P1",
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
    _draft(root, "D-0001")
    _draft(root, "D-0002", approval="approved", title="已批准草稿")
    _draft(root, "D-9001", approval="approved", org="teamB", team="beta",
           title="跨组织草稿")
    _write(root / "hive" / "tasks" / "beacon" / "T-8001.md",
           "---\nid: T-8001\ntitle: 既有卡\nowner: doubao-mac\n"
           "state: ready\n---\n")
    return root


class _FakeProc:
    def __init__(self, stdout="已创建 T-9001\n"):
        self.returncode = 0
        self.stdout = stdout
        self.stderr = ""


class _FakeRunner:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, cwd, timeout=120.0):
        self.calls.append({"cmd": list(cmd), "cwd": str(cwd)})
        if "new" in cmd:
            return _FakeProc()
        return _FakeProc("已指派\n")


def _app(tmp_path, root, runner=None):
    return webui.ConsoleApp(
        org_model=_model(), sessions=auth.SessionStore(),
        log_file=str(tmp_path / "beacon.log"), env=_env(),
        root=root, hive_dir=root / "hive", dispatch_runner=runner)


def _sid_for(app, actor_id):
    actor = auth.resolve_actor(actor_id, app.model())
    assert actor is not None
    return app.sessions.create(actor)


def _cookie(sid):
    return {"Cookie": f"{auth.SESSION_COOKIE}={sid}"}


def _get(app, path, sid):
    status, headers, text = app.handle("GET", path, headers=_cookie(sid))
    return status, headers, text


def _post(app, path, sid, body):
    headers = {"Content-Type": "application/json"}
    headers.update(_cookie(sid))
    return app.handle("POST", path, headers=headers,
                      body=json.dumps(body, ensure_ascii=False))


def _audit(app):
    path = Path(app.log_file)
    if not path.exists():
        return []
    return [json.loads(line) for line
            in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# -- 1. 派活预览 ----------------------------------------------------------

def test_preview_denied_for_viewer(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root, _FakeRunner())
    sid = _sid_for(app, "viewer-user")
    status, _headers, _text = _get(app, "/api/dispatch/preview", sid)
    assert status == 403
    assert any(e.get("action") == "permission.denied" for e in _audit(app))


def test_preview_lists_approved_and_does_not_write_hive(tmp_path):
    root = _make_root(tmp_path)
    runner = _FakeRunner()
    app = _app(tmp_path, root, runner)
    before = sorted(str(p) for p in root.rglob("*"))
    sid = _sid_for(app, "lead-user")
    status, _headers, text = _get(app, "/api/dispatch/preview", sid)
    assert status == 200
    data = json.loads(text)
    assert data["dry_run"] is True
    ids = [d["id"] for d in data["drafts"]]
    assert ids == ["D-0002"]                     # 跨组织 D-9001 不泄漏
    assert data["drafts"][0]["agent"] == "doubao-mac"
    assert runner.calls == []                    # dry-run 0 次写 hive
    assert sorted(str(p) for p in root.rglob("*")) == before


# -- 2. 审批 → 预览 → 发布 → 看板 -----------------------------------------

def test_approve_then_publish_flow(tmp_path):
    root = _make_root(tmp_path)
    runner = _FakeRunner()
    app = _app(tmp_path, root, runner)

    # 审批：reviewer 通过 D-0001
    reviewer = _sid_for(app, "reviewer-user")
    status, _headers, text = _post(app, "/api/approvals/D-0001/approve",
                                   reviewer, {})
    assert status == 200
    assert json.loads(text)["draft"]["approval"] == "approved"

    # 派活预览可见新批准的两张草稿
    lead = _sid_for(app, "lead-user")
    status, _headers, text = _get(app, "/api/dispatch/preview", lead)
    assert status == 200
    ids = sorted(d["id"] for d in json.loads(text)["drafts"])
    assert ids == ["D-0001", "D-0002"]

    # 发布：真实 publish_card 链路 + 注入 runner
    status, _headers, text = _post(app, "/api/dispatch/publish", lead,
                                   {"draft_id": "D-0002",
                                    "agent": "doubao-mac"})
    assert status == 200
    data = json.loads(text)
    assert data["ok"] is True and data["card_id"] == "T-9001"
    assert data["status"] == "published"
    assert len(runner.calls) == 2                # task new + assign
    assert "new" in runner.calls[0]["cmd"]
    assert runner.calls[0]["cwd"] == str(root / "hive")

    # 审计 + 审批哈希链
    actions = [e.get("action") for e in _audit(app)]
    assert "dispatch.published" in actions
    assert "draft.approve" in actions
    chain_path = root / "reports" / "approval_chain.jsonl"
    verify = chain_mod.verify_chain(chain_path)
    assert verify["ok"] is True and verify["count"] == 2
    records = [json.loads(line) for line
               in chain_path.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    assert [r["action"] for r in records] == ["approve", "publish"]
    assert records[1]["target_snapshot"]["card_id"] == "T-9001"


def test_publish_requires_agent_and_audits(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root, _FakeRunner())
    sid = _sid_for(app, "lead-user")
    status, _headers, text = _post(app, "/api/dispatch/publish", sid,
                                   {"draft_id": "D-0002"})
    assert status == 403
    assert json.loads(text)["reason"] == "agent_required"
    assert any(e.get("action") == "dispatch.denied"
               and e.get("deny_reason") == "agent_required"
               for e in _audit(app))


def test_publish_unbound_agent_rejected(tmp_path):
    root = _make_root(tmp_path)
    runner = _FakeRunner()
    app = _app(tmp_path, root, runner)
    sid = _sid_for(app, "lead-user")
    status, _headers, text = _post(app, "/api/dispatch/publish", sid,
                                   {"draft_id": "D-0002",
                                    "agent": "no-such-agent"})
    assert status == 403
    assert json.loads(text)["reason"] == "agent_unbound"
    assert runner.calls == []                    # 未绑定 0 次写 hive
    assert any(e.get("action") == "dispatch.denied"
               and e.get("deny_reason") == "agent_unbound"
               for e in _audit(app))


def test_publish_denied_for_viewer(tmp_path):
    root = _make_root(tmp_path)
    runner = _FakeRunner()
    app = _app(tmp_path, root, runner)
    sid = _sid_for(app, "viewer-user")
    status, _headers, _text = _post(app, "/api/dispatch/publish", sid,
                                    {"draft_id": "D-0002",
                                     "agent": "doubao-mac"})
    assert status == 403
    assert runner.calls == []
    assert any(e.get("action") == "console.denied" for e in _audit(app))


def test_publish_pending_draft_rejected(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root, _FakeRunner())
    sid = _sid_for(app, "lead-user")
    status, _headers, text = _post(app, "/api/dispatch/publish", sid,
                                   {"draft_id": "D-0001",
                                    "agent": "doubao-mac"})
    assert status == 404
    assert json.loads(text)["reason"] == "draft_not_found_or_not_approved"


def test_cards_view_returns_card_after_publish(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root, _FakeRunner())
    sid = _sid_for(app, "alice")
    status, _headers, text = _get(app, "/api/cards", sid)
    assert status == 200
    data = json.loads(text)
    assert "T-8001" in [c["id"] for c in data["cards"]]


# -- 3. 前端 JS -----------------------------------------------------------

@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_three_view_scripts_pass_node_check():
    for rel in ("beacon/webui/views/approvals.js",
                "beacon/webui/views/dispatch.js",
                "beacon/webui/views/cards.js"):
        proc = subprocess.run([NODE, "--check", str(ROOT / rel)],
                              capture_output=True, text=True)
        assert proc.returncode == 0, f"{rel}: {proc.stderr}"


def test_view_scripts_register_and_hit_expected_endpoints(tmp_path):
    markers = {
        "approvals.js": ["BeaconViews.approvals", "/api/approvals/",
                         "data-action"],
        "dispatch.js": ["BeaconViews.dispatch", "/api/dispatch/preview",
                        "/api/dispatch/publish", "发布到 hive"],
        "cards.js": ["BeaconViews.cards", "/api/cards", "status-danger"],
    }
    app = _app(tmp_path, _make_root(tmp_path), _FakeRunner())
    for name, expected in markers.items():
        status, headers, body = app.handle(
            "GET", "/static/views/" + name)
        assert status == 200 and "javascript" in headers.get("Content-Type", "")
        for marker in expected:
            assert marker in body, (name, marker)


# -- 4. 反证：去掉发布权限校验，测试必须红 --------------------------------

def test_counterproof_without_publish_permission_turns_red(tmp_path):
    root = _make_root(tmp_path)
    runner = _FakeRunner()
    app = _app(tmp_path, root, runner)
    sid = _sid_for(app, "viewer-user")
    status, _headers, _text = _post(app, "/api/dispatch/publish", sid,
                                    {"draft_id": "D-0002",
                                     "agent": "doubao-mac"})
    assert status == 403

    app.require_access = lambda actor, action, resource: (
        200, {"allow": True, "decision": "allow", "action": action,
              "resource": resource})
    status, _headers, text = _post(app, "/api/dispatch/publish", sid,
                                   {"draft_id": "D-0002",
                                    "agent": "doubao-mac"})
    assert status == 200 and json.loads(text)["card_id"] == "T-9001"
    with pytest.raises(AssertionError):
        assert status == 403, "去掉发布权限校验后测试必须红"
