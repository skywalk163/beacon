# -*- coding: utf-8 -*-
"""T-1092 · V12/K-6 双轨可见性（组织共享 + 项目私有）测试。

硬验收：
- A 项目私有知识在 B 项目检索中 0 次出现；
- 组织共享（tenant）知识对所有同 org 成员 100% 可见；
- 跨 org 读取 0 成功且 100% 落 permission.denied 审计；
- 写入按 visibility 落不同 scope 文件并打标 org/team/project/owner；
- 反证：去掉 scope 过滤让私有知识泄漏，测试必须红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import knowledge as kb  # noqa: E402
from beacon import paths as paths_mod  # noqa: E402


def _entry(eid: str, title: str, content: str, **over) -> dict:
    data = {
        "id": eid,
        "category": "sop",
        "title": title,
        "content": content,
        "source": "docs/runbook.md",
        "evidence": "T-1052 summary",
        "confidence": 0.9,
        "applicability": "灯台夜跑全链路",
        "status": "admitted",
        "origin": "manual_seed",
        "org": "teamA",
        "team": "alpha",
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
    }
    data.update(over)
    return data


def _alice() -> dict:
    # A 项目成员（org=teamA, team/project=alpha）
    return {"id": "alice", "org": "teamA", "team": "alpha",
            "position": "member", "project": "alpha"}


def _bob() -> dict:
    # B 项目成员（同 org，不同项目/团队）
    return {"id": "bob", "org": "teamA", "team": "default",
            "position": "member", "project": "beta"}


def _carol_admin() -> dict:
    # 同 org 管理员（跨团队可读 tenant，但不得读他人项目私有）
    return {"id": "carol", "org": "teamA", "team": "default",
            "position": "owner", "project": "beta"}


def _mallory_cross_org() -> dict:
    return {"id": "mallory", "org": "teamB", "team": "beta",
            "position": "owner", "project": "beta"}


def _read_audit(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _ids(rows: list[dict]) -> list[str]:
    return [str(r.get("id") or "") for r in rows]


def _seed_dual_track(root: Path) -> dict:
    """写入 tenant 共享 + A 项目私有 + B 项目私有三条知识。"""
    shared = kb.write_scoped_entry(
        root, _entry("K-TEN-001", "夜跑预检共享 SOP",
                     "夜跑 预检 值守 组织共享"),
        _alice(), visibility="tenant", now="2026-12-19T01:00:00Z")
    priv_a = kb.write_scoped_entry(
        root, _entry("K-PRIV-A", "夜跑预检 A 项目私有",
                     "夜跑 预检 值守 A 项目 私有方案"),
        _alice(), visibility="project", project="alpha",
        now="2026-12-19T01:01:00Z")
    priv_b = kb.write_scoped_entry(
        root, _entry("K-PRIV-B", "夜跑预检 B 项目私有",
                     "夜跑 预检 值守 B 项目 私有方案"),
        _bob(), visibility="project", project="beta",
        now="2026-12-19T01:02:00Z")
    return {"shared": shared, "priv_a": priv_a, "priv_b": priv_b}


# ---------------------------------------------------------------------------
# 模型：visibility 字段 / 校验 / 向后兼容
# ---------------------------------------------------------------------------

def test_visibility_model_defaults_roundtrip_and_validation():
    legacy = _entry("K-LEGACY", "老条目", "旧知识")
    assert kb.validate_entry(legacy) == []
    norm = kb.normalize_entry(legacy, now="2026-12-19T00:00:00Z")
    assert norm["visibility"] == "tenant"
    assert norm["project"] == ""
    assert norm["permission"] == {}

    proj = _entry("K-P", "项目私有", "私有知识", visibility="project",
                  project="alpha",
                  permission={"owner": "alice", "project": "alpha"})
    assert kb.validate_entry(proj) == []
    entry = kb.KnowledgeEntry.from_dict(proj)
    assert entry.visibility == "project"
    assert entry.project == "alpha"
    assert entry.permission["owner"] == "alice"
    assert kb.KnowledgeEntry.from_dict(entry.to_dict()).to_dict() == \
        entry.to_dict()

    missing_project = _entry("K-P2", "缺项目", "私有",
                             visibility="project", project="")
    assert "missing:project" in kb.validate_entry(missing_project)
    bad_vis = _entry("K-P3", "坏可见性", "x", visibility="world")
    assert any(e.startswith("bad_visibility") for e in
               kb.validate_entry(bad_vis))


# ---------------------------------------------------------------------------
# 写入：按 visibility 落不同 scope 文件
# ---------------------------------------------------------------------------

def test_write_scoped_entry_lands_in_different_scope_files(tmp_path):
    root = tmp_path / "data"
    seeded = _seed_dual_track(root)

    tenant_path = Path(seeded["shared"]["path"])
    priv_a_path = Path(seeded["priv_a"]["path"])
    priv_b_path = Path(seeded["priv_b"]["path"])
    assert tenant_path != priv_a_path != priv_b_path
    assert tenant_path.name == "tenant-teamA.jsonl"
    assert priv_a_path.name.startswith("project-teamA-")
    assert priv_b_path.name.startswith("project-teamA-")
    assert priv_a_path.parent == root / "knowledge" / "scopes"

    ten_entry = seeded["shared"]["entry"]
    assert ten_entry["visibility"] == "tenant"
    assert ten_entry["project"] == ""
    assert ten_entry["org"] == "teamA"
    assert ten_entry["permission"]["owner"] == "alice"

    pa = seeded["priv_a"]["entry"]
    assert pa["visibility"] == "project"
    assert pa["project"] == "alpha"
    assert pa["permission"]["project"] == "alpha"
    assert pa["permission"]["owner"] == "alice"

    # tenant 文件里不含项目私有条目；project 文件互不混入
    tenant_ids = _ids(kb.load_entries(tenant_path))
    assert tenant_ids == ["K-TEN-001"]
    assert "K-PRIV-A" not in _ids(kb.load_entries(priv_b_path))
    assert "K-PRIV-B" not in _ids(kb.load_entries(priv_a_path))

    # 同 id 再写是更新不是重复
    kb.write_scoped_entry(
        root, _entry("K-PRIV-A", "夜跑预检 A 项目私有 v2",
                     "更新正文", visibility="project"),
        _alice(), visibility="project", project="alpha",
        now="2026-12-19T02:00:00Z")
    rows = kb.load_entries(priv_a_path)
    ids = _ids(rows)
    assert ids.count("K-PRIV-A") == 1
    assert next(r for r in rows if r["id"] == "K-PRIV-A")["title"].endswith(
        "v2")

    with pytest.raises(kb.KnowledgeError):
        kb.write_scoped_entry(root, _entry("K-BAD", "坏", "x"),
                              _alice(), visibility="world")


# ---------------------------------------------------------------------------
# 硬验收 1：A 项目私有知识在 B 项目检索中 0 次出现
# ---------------------------------------------------------------------------

def test_project_private_a_never_appears_in_b_project_query(tmp_path):
    root = tmp_path / "data"
    _seed_dual_track(root)
    audit = root / "audit" / "bob.jsonl"

    res_bob = kb.search_knowledge_scoped(
        root, _bob(), query="夜跑 预检 值守", log_file=audit)
    ids_bob = _ids(res_bob)
    assert "K-PRIV-A" not in ids_bob       # 0 次出现
    assert ids_bob.count("K-PRIV-A") == 0
    assert "K-PRIV-B" in ids_bob
    assert "K-TEN-001" in ids_bob

    # 换任意查询词（命中私有正文）同样 0 次出现
    assert kb.search_knowledge_scoped(
        root, _bob(), query="私有方案", log_file=audit) == [] or \
        "K-PRIV-A" not in _ids(kb.search_knowledge_scoped(
            root, _bob(), query="私有方案", log_file=audit))
    assert "K-PRIV-A" not in _ids(kb.search_knowledge_scoped(
        root, _bob(), query="A 项目", log_file=audit))

    # 即便同 org 管理员也不能读他人项目私有
    admin_hits = kb.search_knowledge_scoped(
        root, _carol_admin(), query="夜跑 预检", log_file=audit)
    assert "K-PRIV-A" not in _ids(admin_hits)
    assert "K-TEN-001" in _ids(admin_hits)

    # A 自己 100% 可见自己的私有 + 共享
    alice_ids = _ids(kb.search_knowledge_scoped(
        root, _alice(), query="夜跑 预检", log_file=audit))
    assert "K-PRIV-A" in alice_ids and "K-TEN-001" in alice_ids

    # B 项目读取 A 私有被拒应落审计
    denials = _read_audit(audit)
    assert denials and all(
        d.get("action") == "permission.denied" for d in denials)
    assert any("K-PRIV-A" in json.dumps(d, ensure_ascii=False)
               or d.get("actor", {}).get("id") in ("bob", "carol")
               for d in denials)


# ---------------------------------------------------------------------------
# 硬验收 2：组织共享知识对所有同 org 成员 100% 可见
# ---------------------------------------------------------------------------

def test_tenant_shared_visible_to_all_same_org_members_100_percent(
        tmp_path):
    root = tmp_path / "data"
    _seed_dual_track(root)
    same_org_actors = [
        _alice(),
        _bob(),
        _carol_admin(),
        {"id": "dave-viewer", "org": "teamA", "team": "alpha",
         "position": "viewer", "project": "alpha"},
        {"id": "erin-lead", "org": "teamA", "team": "default",
         "position": "lead", "project": "beta"},
    ]
    hits = 0
    for actor in same_org_actors:
        rows = kb.search_knowledge_scoped(
            root, actor, query="夜跑 预检 值守",
            log_file=tmp_path / f"audit-{actor['id']}.jsonl")
        assert "K-TEN-001" in _ids(rows), actor
        hits += 1
    assert hits == len(same_org_actors)  # 100% 同 org 成员可见

    # tenant 条目对同 org 不同 team 不受 team 限制（组织共享）
    tenant_entry = kb.load_entries(
        root / "knowledge" / "scopes" / "tenant-teamA.jsonl")[0]
    verdict_b = kb.visible_to(
        tenant_entry, _bob(), log_file=tmp_path / "audit-tenant.jsonl")
    assert verdict_b["allow"] is True
    verdict_admin = kb.visible_to(
        tenant_entry, _carol_admin(),
        log_file=tmp_path / "audit-tenant.jsonl")
    assert verdict_admin["allow"] is True
    # 允许不写越权审计
    assert _read_audit(tmp_path / "audit-tenant.jsonl") == []


# ---------------------------------------------------------------------------
# 硬验收 3：跨 org 读取 0 成功且 100% 落审计
# ---------------------------------------------------------------------------

def test_cross_org_read_zero_success_and_100_percent_audited(tmp_path):
    root = tmp_path / "data"
    _seed_dual_track(root)
    audit = tmp_path / "cross-org-audit.jsonl"
    mallory = _mallory_cross_org()

    rows = kb.search_knowledge_scoped(root, mallory, query="夜跑 预检",
                                      log_file=audit)
    assert rows == []                       # 0 成功
    entries = kb.load_scoped_entries(root)
    assert len(entries) == 3
    denials = _read_audit(audit)
    # 三条候选条目全部判定拒绝并逐条落审计
    assert len(denials) == len(entries)
    for event in denials:
        assert event["action"] == "permission.denied"
        assert event["actor"]["org"] == "teamB"
        assert str(event["reason"]).startswith("org_mismatch")

    # 单条读取同样 0 成功 + 100% 审计
    single_audit = tmp_path / "single.jsonl"
    for entry in entries:
        verdict = kb.visible_to(entry, mallory, log_file=single_audit)
        assert verdict["allow"] is False
        assert verdict["audit_event"] is not None
    assert len(_read_audit(single_audit)) == len(entries)


# ---------------------------------------------------------------------------
# 反证：去掉 scope 过滤让私有知识泄漏，测试必须红
# ---------------------------------------------------------------------------

def _assert_private_not_leaked(rows: list[dict], private_id: str) -> None:
    assert private_id not in _ids(rows), \
        f"私有知识 {private_id} 泄漏到无权限检索结果"


def test_counterexample_removing_scope_filter_leaks_and_must_be_red(
        tmp_path, monkeypatch):
    root = tmp_path / "data"
    _seed_dual_track(root)
    audit = tmp_path / "leak.jsonl"

    # 正例：真实 scope 过滤下 B 项目检索看不到 A 项目私有
    real_rows = kb.search_knowledge_scoped(
        root, _bob(), query="夜跑 预检 值守", log_file=audit)
    _assert_private_not_leaked(real_rows, "K-PRIV-A")

    # 反证 1：去掉可见性判定（visible_to 恒放行）→ 私有知识泄漏，断言必红
    monkeypatch.setattr(kb, "visible_to", lambda entry, actor, **kw: {
        "allow": True, "decision": "allow", "reason": "allowed",
        "visibility": kb.entry_visibility(entry),
        "resource": {}, "actor": {"org": "teamA", "team": "default",
                                   "id": "bob"},
        "scope": kb.entry_scope(entry), "audit_event": None})
    leaked_rows = kb.search_knowledge_scoped(
        root, _bob(), query="夜跑 预检 值守", log_file=audit)
    assert "K-PRIV-A" in _ids(leaked_rows)  # 确实发生泄漏
    with pytest.raises(AssertionError):
        _assert_private_not_leaked(leaked_rows, "K-PRIV-A")

    # 反证 2：若同时绕过 T-1074 scope 门禁，直接无过滤检索也会泄漏
    monkeypatch.setattr(paths_mod, "query_records_for_scope",
                        lambda records, scope, enabled=None: list(records))
    raw_entries = kb.load_scoped_entries(root)
    raw_hits = kb.find_entries(raw_entries, query="夜跑")
    assert "K-PRIV-A" in _ids(raw_hits)
    with pytest.raises(AssertionError):
        _assert_private_not_leaked(raw_hits, "K-PRIV-A")