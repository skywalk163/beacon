# -*- coding: utf-8 -*-
"""T-1143 灯台控制台 · 后端 JSON API 与 SSE 测试。

硬验收：
- 9 个端点全部返回可解析 JSON（或 SSE 帧）；
- 未登录访问任一 /api/* → 401；越权 → 403 且 100% 落审计；
- 跨 org 数据 0 泄漏；缺测为 null；SSE 帧含 data: 前缀与心跳；
- 反证：去掉某端点权限判定，测试必须红。
"""
from __future__ import annotations

import copy
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import approval_chain as chain_mod  # noqa: E402
from beacon import console_auth as auth  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import webui  # noqa: E402
from beacon import webui_api  # noqa: E402

TOKENS = {
    "alice": "tok-alice-SUPERSECRET-0001",
    "bob": "tok-bob-SUPERSECRET-0002",
    "reviewer-user": "tok-reviewer-SUPERSECRET-0003",
    "viewer-user": "tok-viewer-SUPERSECRET-0004",
    "lead-user": "tok-lead-SUPERSECRET-0005",
}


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
           org="", team="", repo="beacon") -> None:
    meta = [
        "---",
        f"id: {draft_id}",
        "goal_id: G-0001",
        f"title: 草稿 {draft_id}",
        f"repo: {repo}",
        "series: demo",
        "priority: P1",
        "needs: python, pytest",
        "verify: python -m pytest -q tests/example.py",
        "paths: beacon/example.py",
        "risk: high",
        f"approval: {approval}",
    ]
    if org:
        meta.append(f"org: {org}")
    if team:
        meta.append(f"team: {team}")
    meta.append("---")
    _write(root / "drafts" / f"{draft_id}-demo.md",
           "\n".join(meta) + "\n正文\n")


def _goal(root: Path, goal_id: str, *, org="", team="", title="目标") -> None:
    meta = ["---", f"id: {goal_id}", f"title: {title}", "priority: P1",
            "status: active"]
    if org:
        meta.append(f"org: {org}")
    if team:
        meta.append(f"team: {team}")
    meta.append("---")
    _write(root / "goals" / f"{goal_id}-{title}.md", "\n".join(meta) + "\n")


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    # 组织配置（compliance 读 root/config/org.yaml）
    _write(root / "config" / "org.yaml",
           (ROOT / "config" / "org.yaml").read_text(encoding="utf-8"))
    _write(root / "config" / "agents.csv",
           "name,host,mode,abilities,capabilities,repos\n"
           "agent-a,host-a,manual,code,linux,beacon\n")
    _goal(root, "G-0001", org="teamA", team="alpha", title="团队目标")
    _goal(root, "G-9001", org="teamB", team="beta", title="跨组织目标")
    _draft(root, "D-0001", org="teamA", team="alpha")
    _draft(root, "D-0002", approval="approved", org="teamA", team="alpha")
    _draft(root, "D-9001", org="teamB", team="beta")
    # 夜跑产物（beacon_state_from_files 按「今天」找 night-<date>*）
    day = datetime.now().astimezone().strftime("%Y-%m-%d")
    _write(root / "reports" / f"night-{day}" / "run_night.json",
           json.dumps({"ok": True, "stats": {"claimed": 3, "done": 2,
                                             "failed": 1},
                       "iterations": 4, "stop_reason": "max_iterations"}))
    _write(root / "reports" / f"night-{day}" / "verify.json",
           json.dumps({"ok": True}))
    _write(root / "reports" / f"night-{day}" / "shadow.jsonl",
           '{"id": 1}\n{"id": 2}\n')
    # hive 卡片
    _write(root / "hive" / "tasks" / "beacon" / "T-9001.md",
           "---\nid: T-9001\ntitle: 卡片\nowner: agent-a\nstate: ready\n---\n")
    # 知识条目
    entries = [
        {"id": "K-1", "title": "灯塔知识", "content": "可见",
         "category": "ops", "org": "teamA", "team": "alpha",
         "visibility": "tenant"},
        {"id": "K-2", "title": "跨组织知识", "content": "不可见",
         "category": "ops", "org": "teamB", "team": "beta",
         "visibility": "tenant"},
        {"id": "K-3", "title": "项目私有", "content": "own",
         "category": "ops", "org": "teamA", "team": "alpha",
         "visibility": "project", "project": "alpha",
         "permission": {"owner": "alice", "project": "alpha"}},
        {"id": "K-4", "title": "别人项目", "content": "hidden",
         "category": "ops", "org": "teamA", "team": "alpha",
         "visibility": "project", "project": "beta",
         "permission": {"owner": "bob", "project": "beta"}},
    ]
    _write(root / "knowledge" / "knowledge_entries.jsonl",
           "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    return root


def _app(tmp_path, root=None):
    return webui.ConsoleApp(
        org_model=_model(), sessions=auth.SessionStore(),
        log_file=str(tmp_path / "beacon.log"), env=_env(),
        root=root if root is not None else tmp_path / "repo",
        hive_dir=(root if root is not None else tmp_path / "repo") / "hive")


def _sid_for(app, actor_id):
    actor = auth.resolve_actor(actor_id, app.model())
    assert actor is not None
    return app.sessions.create(actor)


def _cookie(sid):
    return {"Cookie": f"{auth.SESSION_COOKIE}={sid}"}


def _get(app, path, sid=None, **kw):
    headers = _cookie(sid) if sid else {}
    status, hdrs, text = app.handle("GET", path, headers=headers, **kw)
    return status, hdrs, text


def _post(app, path, sid, body):
    headers = {"Content-Type": "application/json"}
    if sid:
        headers.update(_cookie(sid))
    return app.handle("POST", path, headers=headers,
                      body=json.dumps(body, ensure_ascii=False))


def _read_audit(path):
    if not Path(path).exists():
        return []
    return [json.loads(line) for line in
            Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


API_PATHS = [
    "/api/overview", "/api/goals", "/api/approvals",
    "/api/dispatch/preview", "/api/cards", "/api/knowledge",
    "/api/nights", "/api/compliance", "/api/stream",
]


# -- 1. 未登录 401 + 100% 审计 --------------------------------------------

def test_unauthenticated_api_returns_401_and_audits(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    for path in API_PATHS:
        status, headers, text = _get(app, path)
        assert status == 401, path
        assert "application/json" in headers.get("Content-Type", "")
        data = json.loads(text)
        assert data["allow"] is False
        assert data["reason"] == "unauthenticated"
    entries = _read_audit(app.log_file)
    assert len([e for e in entries
                if e.get("action") == "console.unauthorized"]) == len(API_PATHS)


# -- 2. 逐端点正常返回 -----------------------------------------------------

def test_overview_returns_state_and_compliance(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    sid = _sid_for(app, "alice")
    status, _headers, text = _get(app, "/api/overview", sid)
    assert status == 200
    data = json.loads(text)
    overview = data["overview"]
    assert overview["night"]["phase"] == "done"
    assert overview["cards"]["total"] == 1
    assert set(overview["compliance"]["dimensions"]) == {
        "data_residency", "permission_matrix", "cost", "approval_chain",
        "alerts", "circuit_breaker"}
    # 缺测不当 0：没有数据边界配置时 valid/classes 必须是 None
    residency = overview["compliance"]["dimensions"]["data_residency"]
    assert residency["available"] is False
    assert residency["valid"] is None
    assert residency["classes"] is None


def test_goals_list_hides_cross_org(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    sid = _sid_for(app, "alice")
    status, _headers, text = _get(app, "/api/goals", sid)
    assert status == 200
    data = json.loads(text)
    ids = [g["id"] for g in data["goals"]]
    assert "G-0001" in ids
    assert "G-9001" not in ids


def test_goals_post_adds_and_permission_denied(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    # viewer 无 add_goal：403 + 审计
    viewer_sid = _sid_for(app, "viewer-user")
    status, _headers, text = _post(app, "/api/goals", viewer_sid,
                                   {"title": "越权目标"})
    assert status == 403
    assert json.loads(text)["allow"] is False
    assert any(e.get("action") == "permission.denied"
               for e in _read_audit(app.log_file))
    # alice（member）有 add_goal：201 且落盘
    alice_sid = _sid_for(app, "alice")
    status, _headers, text = _post(app, "/api/goals", alice_sid,
                                   {"title": "新增目标", "priority": "P1"})
    assert status == 201
    data = json.loads(text)
    assert data["goal"]["title"] == "新增目标"
    assert (root / "goals" / f"{data['goal']['id']}.md").exists() or any(
        root.glob(f"goals/{data['goal']['id']}-*.md"))


def test_approvals_list_and_approve_writes_chain(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    alice_sid = _sid_for(app, "alice")
    status, _headers, text = _get(app, "/api/approvals", alice_sid)
    assert status == 200
    ids = [d["id"] for d in json.loads(text)["approvals"]]
    assert ids == ["D-0001"]                     # 跨组织 D-9001 不泄漏

    reviewer_sid = _sid_for(app, "reviewer-user")
    status, _headers, text = _post(app, "/api/approvals/D-0001/approve",
                                   reviewer_sid, {})
    assert status == 200
    data = json.loads(text)
    assert data["draft"]["approval"] == "approved"
    chain_path = root / "reports" / "approval_chain.jsonl"
    assert chain_path.exists()
    verify = chain_mod.verify_chain(chain_path)
    assert verify["ok"] is True and verify["count"] == 1
    record = json.loads(chain_path.read_text(encoding="utf-8").splitlines()[0])
    assert record["action"] == "approve"
    assert record["actor"] == "reviewer-user"
    assert record["target_snapshot"]["draft"]["id"] == "D-0001"


def test_approve_denied_for_viewer_and_audited(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    sid = _sid_for(app, "viewer-user")
    status, _headers, _text = _post(app, "/api/approvals/D-0001/approve",
                                    sid, {})
    assert status == 403
    assert any(e.get("action") == "permission.denied"
               for e in _read_audit(app.log_file))


def test_dispatch_preview_dry_run_does_not_write_hive(tmp_path):
    root = _make_root(tmp_path)
    app = _app(tmp_path, root)
    before = sorted(str(p) for p in (root / "hive").rglob("*"))
    viewer_sid = _sid_for(app, "viewer-user")
    status, _headers, _text = _get(app, "/api/dispatch/preview", viewer_sid)
    assert status == 403

    lead_sid = _sid_for(app, "lead-user")
    status, _headers, text = _get(app, "/api/dispatch/preview", lead_sid)
    assert status == 200
    data = json.loads(text)
    assert data["dry_run"] is True
    assert [d["id"] for d in data["drafts"]] == ["D-0002"]
    assert data["drafts"][0]["agent"] == "agent-a"
    after = sorted(str(p) for p in (root / "hive").rglob("*"))
    assert before == after                     # dry-run 0 次写 hive


def test_cards_returns_hive_summary(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    sid = _sid_for(app, "alice")
    status, _headers, text = _get(app, "/api/cards", sid)
    assert status == 200
    data = json.loads(text)
    assert data["counts"]["total"] == 1
    assert data["cards"][0]["id"] == "T-9001"
    assert data["cards"][0]["state"] == "ready"


def test_knowledge_filters_private_and_cross_org(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    sid = _sid_for(app, "alice")
    status, _headers, text = _get(app, "/api/knowledge", sid)
    assert status == 200
    ids = sorted(e["id"] for e in json.loads(text)["entries"])
    assert ids == ["K-1", "K-3"]               # 跨 org / 别人项目 0 泄漏


def test_nights_returns_verify_and_shadow(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    sid = _sid_for(app, "alice")
    status, _headers, text = _get(app, "/api/nights", sid)
    assert status == 200
    items = json.loads(text)["nights"]
    assert len(items) == 1
    night = items[0]
    assert night["date"] == datetime.now().astimezone().strftime("%Y-%m-%d")
    assert night["claimed"] == 3 and night["done"] == 2
    assert night["failed"] == 1
    assert night["verify_ok"] is True
    assert night["shadow_entries"] == 2


def test_compliance_returns_six_dimensions(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    sid = _sid_for(app, "alice")
    status, _headers, text = _get(app, "/api/compliance", sid)
    assert status == 200
    dims = json.loads(text)["compliance"]["dimensions"]
    assert set(dims) == {"data_residency", "permission_matrix", "cost",
                         "approval_chain", "alerts", "circuit_breaker"}
    assert dims["approval_chain"]["available"] is False
    assert dims["approval_chain"]["count"] is None   # 缺测 null 不当 0


def test_stream_sse_frames_have_data_and_heartbeat(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    sid = _sid_for(app, "alice")
    status, headers, text = _get(app, "/api/stream", sid)
    assert status == 200
    assert "text/event-stream" in headers.get("Content-Type", "")
    assert text.startswith("retry: ")
    assert "data: " in text and '"heartbeat": 1' in text
    frame_lines = [line for line in text.splitlines()
                   if line.startswith("data: ")]
    assert len(frame_lines) >= 2
    for line in frame_lines:
        json.loads(line[len("data: "):])


# -- 3. 反证：去掉权限判定，测试必须红 ------------------------------------

def test_counterproof_without_permission_check_turns_red(tmp_path):
    app = _app(tmp_path, _make_root(tmp_path))
    sid = _sid_for(app, "viewer-user")

    # 基线：viewer 无 dispatch 权限 → 403
    status, _headers, _text = _get(app, "/api/dispatch/preview", sid)
    assert status == 403

    # 若把权限判定替换为恒真，同一请求会变 200 —— 上面的 403 断言必须失败
    app.require_access = lambda actor, action, resource: (
        200, {"allow": True, "decision": "allow", "action": action,
              "resource": resource})
    status, _headers, _text = _get(app, "/api/dispatch/preview", sid)
    assert status == 200
    with pytest.raises(AssertionError):
        assert status == 403, "去掉权限判定后测试必须红"


def test_build_api_returns_none_for_unknown_route():
    app = _app(Path("/tmp"), Path("/tmp"))
    assert webui_api.build_api(app, "GET", "/api/unknown", {}, {}, None) is None
