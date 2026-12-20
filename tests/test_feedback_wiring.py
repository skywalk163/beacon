# -*- coding: utf-8 -*-
"""T-1112 · knowledge_feedback 接入夜跑收口测试。

硬验收：
- 收口引用知识条目的卡 100% 触发 adopted；失败引用 100% 触发 rejected；
- 无引用卡 0 反馈写入（零副作用）；
- 反馈失败 0 次中断收口（审计即可）；
- 反证：去掉反馈接线，断言必红（本文件即反证判据）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import closer  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402
from beacon import knowledge as kb  # noqa: E402
from beacon import knowledge_feedback as kfb  # noqa: E402
from beacon import orchestrator as orch  # noqa: E402


class _Completed:
    def __init__(self, rc, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _FakeHive:
    """hive 状态机：list 返回预置卡片，close 幂等成功。"""

    def __init__(self, cards=None):
        self.cards = list(cards or [])
        self.calls = []

    def __call__(self, cmd, cwd, timeout=120.0):
        cmd = list(cmd)
        self.calls.append(cmd)
        if "list" in cmd:
            return _Completed(0, json.dumps(self.cards, ensure_ascii=False), "")
        if "close" in cmd:
            return _Completed(0, "已关闭", "")
        return _Completed(0, "", "")


class _FakePoster:
    def __init__(self):
        self.calls = []

    def __call__(self, url, payload, token="", timeout=10.0):
        self.calls.append({"url": url, "payload": dict(payload)})
        return {"memory_id": f"mem-{len(self.calls):03d}"}


def _entry(eid: str, title: str = "夜跑 SOP") -> dict:
    return {
        "id": eid, "category": "sop", "title": title,
        "content": "夜跑 预检 收口 反馈", "source": "docs/runbook.md",
        "evidence": "T-1112", "confidence": 0.9,
        "applicability": "灯台全链路", "status": "admitted",
        "origin": "manual_seed", "org": "default", "team": "default",
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
        "reuse_count": 0, "ttl_days": 90, "feedback_score": 0.0,
        "feedback_history": [], "pipeline_state": "indexed",
    }


def _write_entries(root: Path, entries: list[dict]) -> Path:
    path = root / "knowledge" / "knowledge_entries.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n"
                            for e in entries), encoding="utf-8")
    return path


def _load_entry(root: Path, eid: str) -> dict:
    rows = kb.load_entries(root / "knowledge" / "knowledge_entries.jsonl")
    for row in rows:
        if row.get("id") == eid:
            return row
    raise AssertionError(f"条目不存在：{eid}")


def _write_shadow(root: Path, records: list[dict]) -> Path:
    path = root / "reports" / "knowledge_inject_shadow.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                            for r in records), encoding="utf-8")
    return path


def _write_result(root: Path, card_id: str, **fields) -> Path:
    path = root / "results" / f"{card_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"goal_id": "G-0001", "agent": "teleagent-win",
               "summary": "完成", "verify": "verify 0"}
    payload.update(fields)
    path.write_text(json.dumps(payload, ensure_ascii=False),
                    encoding="utf-8")
    return path


def _setup_goal(root: Path, title: str = "灯台夜跑目标") -> dict:
    return goals_mod.add_goal(root / "goals", title, priority="P1",
                              auto_decompose=False, owner="skywalk")


@pytest.fixture(autouse=True)
def _lightmem_env(monkeypatch):
    monkeypatch.setenv(closer.LIGHTMEM_TENANT_ENV, "tenant-test")
    monkeypatch.setenv(closer.LIGHTMEM_USER_ENV, "user-test")
    monkeypatch.setenv(closer.LIGHTMEM_TOKEN_ENV, "tok-test-secret")


def _run_once(root: Path, cards=None, poster=None):
    return orch.run_once(
        {"hive_dir": str(root / "hive")}, root=root,
        harness=None, hive_runner=_FakeHive(cards),
        poster=poster if poster is not None else _FakePoster())


# ---------------------------------------------------------------------------
# 收口成功 → adopted
# ---------------------------------------------------------------------------

def test_close_applies_adopted_feedback_from_result_refs(tmp_path):
    _setup_goal(tmp_path)
    _write_entries(tmp_path, [_entry("K-A")])
    _write_result(tmp_path, "T-9401", knowledge_refs=["K-A"])
    poster = _FakePoster()

    result = _run_once(tmp_path, poster=poster)

    closed = result["closed"]
    assert [c["card_id"] for c in closed] == ["T-9401"]
    feedback = closed[0]["feedback"]
    assert feedback["status"] == "adopted"
    assert feedback["applied"] == ["K-A"]
    assert feedback["failed"] == []
    # 反馈写在 lightmem 收口之后：第 1 次是收口记忆，第 2 次是反馈记忆
    assert len(poster.calls) == 2
    assert "知识反馈：adopted" in poster.calls[1]["payload"]["fact"]
    assert _load_entry(tmp_path, "K-A")["feedback_status"] == "adopted"
    log = tmp_path / "knowledge" / "feedback_log.jsonl"
    assert log.is_file()
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[0])[
        "status"] == "adopted"


def test_close_extracts_refs_from_shadow_log(tmp_path):
    _setup_goal(tmp_path, title="灯台夜跑目标")
    _write_entries(tmp_path, [_entry("K-B")])
    _write_shadow(tmp_path, [
        {"ts": "2026-12-19T01:00:00Z", "card_id": "T-9402",
         "query": "目标：灯台夜跑目标", "mode": "off",
         "candidates": [{"id": "K-B", "title": "夜跑 SOP", "score": 3.0}]},
        {"ts": "2026-12-19T01:00:00Z", "card_id": "T-OTHER",
         "query": "目标：别的目标",
         "candidates": [{"id": "K-A", "title": "无关", "score": 1.0}]},
    ])
    _write_result(tmp_path, "T-9402")

    result = _run_once(tmp_path)

    feedback = result["closed"][0]["feedback"]
    assert feedback["applied"] == ["K-B"]      # 只取对齐本卡的影子记录
    assert _load_entry(tmp_path, "K-B")["feedback_status"] == "adopted"


def test_no_refs_zero_side_effect(tmp_path):
    _setup_goal(tmp_path)
    entries_path = _write_entries(tmp_path, [_entry("K-A")])
    before = entries_path.read_text(encoding="utf-8")
    _write_result(tmp_path, "T-9403")
    poster = _FakePoster()

    result = _run_once(tmp_path, poster=poster)

    feedback = result["closed"][0]["feedback"]
    assert feedback["skipped"] is True
    assert feedback["applied"] == [] and feedback["entry_ids"] == []
    assert entries_path.read_text(encoding="utf-8") == before
    assert not (tmp_path / "knowledge" / "feedback_log.jsonl").exists()
    assert len(poster.calls) == 1               # 只有收口记忆，无反馈写回


# ---------------------------------------------------------------------------
# 看门狗判失败 → rejected
# ---------------------------------------------------------------------------

def test_failed_card_triggers_rejected_feedback(tmp_path):
    _setup_goal(tmp_path)
    _write_entries(tmp_path, [_entry("K-A")])
    _write_shadow(tmp_path, [
        {"ts": "2026-12-19T01:00:00Z", "card_id": "T-9500",
         "query": "目标：灯台夜跑目标", "mode": "off",
         "candidates": [{"id": "K-A", "title": "夜跑 SOP", "score": 3.0}]},
    ])
    card = {"id": "T-9500", "state": "done", "title": "夜跑卡",
            "result": "verify failed: 1 red"}

    result = _run_once(tmp_path, cards=[card])

    assert result["watchdog"]["actions"][0]["reason"].startswith(
        "verify_failed")
    feedback = result["watchdog"]["knowledge_feedback"][0]
    assert feedback["status"] == "rejected"
    assert feedback["applied"] == ["K-A"]
    assert _load_entry(tmp_path, "K-A")["feedback_status"] == "rejected"
    queue = tmp_path / "knowledge" / "review_queue.jsonl"
    assert queue.is_file()                      # 驳回 100% 进复核队列

    # 同一失败卡下一轮不重复降权（state/knowledge_feedback 去重）
    score = _load_entry(tmp_path, "K-A")["feedback_score"]
    again = _run_once(tmp_path, cards=[card])
    assert again["watchdog"].get("knowledge_feedback", []) == []
    assert _load_entry(tmp_path, "K-A")["feedback_score"] == score


# ---------------------------------------------------------------------------
# best-effort：反馈失败不中断收口
# ---------------------------------------------------------------------------

def test_feedback_failure_does_not_interrupt_close(tmp_path):
    _setup_goal(tmp_path)
    _write_entries(tmp_path, [_entry("K-A")])
    _write_result(tmp_path, "T-9404", knowledge_refs=["K-MISSING"])
    poster = _FakePoster()

    result = _run_once(tmp_path, poster=poster)

    closed = result["closed"]
    assert len(closed) == 1 and closed[0]["closed"] is True
    feedback = closed[0]["feedback"]
    assert feedback["applied"] == []
    assert feedback["failed"] and feedback["failed"][0]["entry_id"] == \
        "K-MISSING"
    assert len(poster.calls) == 1               # 收口记忆仍写入
    audit = tmp_path / "beacon.log"
    actions = [json.loads(line)["action"] for line in
               audit.read_text(encoding="utf-8").splitlines()
               if line.strip()]
    assert "knowledge.feedback_failed" in actions


# ---------------------------------------------------------------------------
# 反证：去掉接线（feedback_for_card 恒 skipped）断言必红
# ---------------------------------------------------------------------------

def test_counterproof_without_wiring_turns_red(tmp_path, monkeypatch):
    _setup_goal(tmp_path)
    _write_entries(tmp_path, [_entry("K-A")])
    _write_result(tmp_path, "T-9405", knowledge_refs=["K-A"])

    monkeypatch.setattr(
        closer, "feedback_for_card",
        lambda *a, **k: {"card_id": "", "status": "", "entry_ids": [],
                         "applied": [], "failed": [], "skipped": True})
    result = _run_once(tmp_path)
    feedback = result["closed"][0]["feedback"]
    # 接线被短路后 applied 必为空：真实接线下的断言在此刻必须红（反证）
    with pytest.raises(AssertionError):
        assert feedback["applied"] == ["K-A"]
    assert feedback["skipped"] is True


def test_referenced_ids_dedupe_and_ignore_bad_shadow(tmp_path):
    _write_shadow(tmp_path, [
        {"card_id": "T-9406", "candidates": [{"id": "K-A"}, {"id": "K-A"}]},
        {"card_id": "T-9406", "candidates": [{"id": "K-B"}]},
        "not-a-dict",
    ])
    ids = closer.referenced_knowledge_ids(
        {"knowledge_refs": ["K-A", {"id": "K-C"}]}, card_id="T-9406",
        root=tmp_path)
    assert ids == ["K-A", "K-C", "K-B"]

def test_feedback_status_rollup_uses_apply_feedback(tmp_path):
    """接线调用的是 knowledge_feedback.apply_feedback（同源，不另造反馈表）。"""
    called = []
    real = kfb.apply_feedback

    def _spy(entry_id, status, **kwargs):
        called.append((entry_id, status))
        return real(entry_id, status, **kwargs)

    import beacon.knowledge_feedback as kfb_mod
    orig = kfb_mod.apply_feedback
    kfb_mod.apply_feedback = _spy
    try:
        _setup_goal(tmp_path)
        _write_entries(tmp_path, [_entry("K-A")])
        _write_result(tmp_path, "T-9407", knowledge_refs=["K-A"])
        _run_once(tmp_path)
    finally:
        kfb_mod.apply_feedback = orig
    assert called == [("K-A", "adopted")]
