# -*- coding: utf-8 -*-
"""T-1091 · V12/K-5 反馈闭环（lightmem feedback）测试。

覆盖：
- 三种反馈状态 adopted / rejected / edited 写回知识条目与 lightmem；
- 同查询反馈前后排序变化可证（adopted 升、rejected 降）；
- 驳回条目 100% 进 K-3 复核队列；
- edited 更新正文、保留旧正文留痕且检索命中用新正文；
- 反馈写回 lightmem 有 memory_id 回执（无回执/缺环境明确报错且不脏写）；
- 反证：让反馈不影响排序，测试必须红。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import closer  # noqa: E402
from beacon import knowledge_feedback as fb  # noqa: E402
from beacon import knowledge_quality as kq  # noqa: E402


class FakePoster:
    """lightmem 写回假 poster：记录请求并返回带 memory_id 的回执。"""

    def __init__(self, responses=None):
        self.calls: list[dict] = []
        self.responses = responses

    def __call__(self, url, payload, token=""):
        self.calls.append({"url": url, "payload": payload, "token": token})
        if self.responses is not None:
            if isinstance(self.responses, list):
                return self.responses[min(len(self.calls) - 1,
                                          len(self.responses) - 1)]
            return self.responses
        return {"memory_id": f"mem-{len(self.calls):03d}",
                "id": f"mem-{len(self.calls):03d}"}


def _env() -> dict:
    return {
        closer.LIGHTMEM_TENANT_ENV: "tenant-test",
        closer.LIGHTMEM_USER_ENV: "user-test",
        closer.LIGHTMEM_TOKEN_ENV: "token-test",
    }


def _entry(eid: str, title: str, content: str, **over) -> dict:
    data = {
        "id": eid,
        "category": "sop",
        "title": title,
        "content": content,
        "source": "docs/runbook.md",
        "evidence": "T-1052 summary",
        "confidence": 0.9,
        "applicability": "灯台全链路",
        "status": "admitted",
        "origin": "manual_seed",
        "org": "default",
        "team": "default",
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
        "reuse_count": 0,
        "ttl_days": 90,
        "feedback_score": 0.0,
        "feedback_history": [],
        "pipeline_state": "indexed",
    }
    data.update(over)
    return data


def _setup_root(tmp_path: Path) -> Path:
    """A 命中全部 3 个查询词（基线第一），B 只命中 1 个（基线第二）。"""
    root = tmp_path / "data"
    entries = [
        _entry("K-A", "夜跑预检 SOP", "预检 夜跑 值守 定时器 runbook 全链路"),
        _entry("K-B", "夜跑复盘", "夜跑 排障 复盘"),
        _entry("K-C", "备份恢复 SOP", "备份 恢复 演练"),
    ]
    path = root / "knowledge" / "knowledge_entries.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(
        json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8")
    return root


QUERY = "夜跑 预检 值守"


def _ids(rows: list[dict]) -> list[str]:
    return [r["id"] for r in rows]


def assert_rejected_downweight_flips(before: list[dict],
                                     after: list[dict]) -> None:
    """同查询 rejected 反馈后：被驳回条目必须降权并排到后面。"""
    assert _ids(before)[0] == "K-A"
    assert _ids(after)[0] != "K-A", "rejected 降权后排序未变化"
    target = next(r for r in after if r["id"] == "K-A")
    assert target["feedback_adjustment"] < 0
    assert target["score"] < next(
        r["score"] for r in after if r["id"] == "K-B")


def assert_adopted_upweight_flips(before: list[dict],
                                  after: list[dict]) -> None:
    """同查询 adopted 反馈后：被采纳条目必须升权并排到前面。"""
    assert _ids(before)[0] == "K-A"
    assert _ids(after)[0] == "K-B", "adopted 升权后排序未变化"
    target = next(r for r in after if r["id"] == "K-B")
    assert target["feedback_adjustment"] > 0
    assert target["score"] > next(
        r["score"] for r in after if r["id"] == "K-A")


# ---------------------------------------------------------------------------
# 排序变化：rejected 降 / adopted 升
# ---------------------------------------------------------------------------

def test_rejected_downweights_and_flips_same_query_ranking(tmp_path):
    root = _setup_root(tmp_path)
    poster = FakePoster()
    before = fb.search_entries(QUERY, root)
    assert _ids(before) == ["K-A", "K-B"]
    score_a_before = before[0]["score"]

    res = fb.apply_feedback("K-A", "rejected", root=root, poster=poster,
                            env=_env(), now="2026-12-19T03:00:00Z",
                            note="误拆导致，撤回")
    assert res["ok"] is True
    assert res["memory_id"] == "mem-001"
    assert res["entry"]["status"] == "rejected"
    assert res["entry"]["feedback_status"] == "rejected"
    assert res["entry"]["feedback_score"] < 0
    # 保留未知字段
    assert res["entry"]["pipeline_state"] == "indexed"

    after = fb.search_entries(QUERY, root)
    assert_rejected_downweight_flips(before, after)
    score_a_after = next(r["score"] for r in after if r["id"] == "K-A")
    assert score_a_after < score_a_before


def test_adopted_upweights_and_flips_same_query_ranking(tmp_path):
    root = _setup_root(tmp_path)
    poster = FakePoster()
    before = fb.search_entries(QUERY, root)
    assert _ids(before) == ["K-A", "K-B"]
    score_b_before = next(r["score"] for r in before if r["id"] == "K-B")

    res = fb.apply_feedback("K-B", "adopted", root=root, poster=poster,
                            env=_env(), now="2026-12-19T03:05:00Z",
                            note="复盘被引用于夜跑")
    assert res["ok"] is True
    assert res["memory_id"] == "mem-001"
    assert res["entry"]["status"] == "admitted"
    assert res["entry"]["feedback_status"] == "adopted"
    assert res["entry"]["feedback_score"] > 0

    after = fb.search_entries(QUERY, root)
    assert_adopted_upweight_flips(before, after)
    score_b_after = next(r["score"] for r in after if r["id"] == "K-B")
    assert score_b_after > score_b_before


# ---------------------------------------------------------------------------
# 驳回 100% 进复核队列（复用 K-3）
# ---------------------------------------------------------------------------

def test_rejected_entries_100_percent_enqueued_into_review_queue(tmp_path):
    root = _setup_root(tmp_path)
    poster = FakePoster()
    rejected = ["K-A", "K-B", "K-C"]
    for i, eid in enumerate(rejected):
        res = fb.apply_feedback(
            eid, "rejected", root=root, poster=poster, env=_env(),
            now=f"2026-12-19T04:0{i}:00Z", note="批量驳回")
        assert res["queue_record"] is not None
        assert res["queue_record"]["status"] == "pending_review"

    qpath = kq.review_queue_path(root)
    assert qpath == root / "knowledge" / "review_queue.jsonl"
    queue = kq.load_review_queue(qpath)
    queued_ids = {row["entry_id"] for row in queue}
    assert set(rejected) <= queued_ids
    for eid in rejected:
        row = next(r for r in queue if r["entry_id"] == eid)
        assert row["status"] == "pending_review"
        assert row["resolved"] is False
        assert row["decision"] == "rejected"
        assert "feedback:rejected" in row["reasons"]


# ---------------------------------------------------------------------------
# edited：更新正文、留痕、检索用新正文
# ---------------------------------------------------------------------------

def test_edited_updates_content_keeps_audit_and_retrieval_uses_new_text(
        tmp_path):
    root = _setup_root(tmp_path)
    poster = FakePoster()
    before = fb.search_entries(QUERY, root)
    assert "K-C" not in _ids(before)

    old_content = "备份 恢复 演练"
    new_content = "夜跑 预检 值守 runbook 全链路排障"
    res = fb.apply_feedback(
        "K-C", "edited", root=root, new_content=new_content, poster=poster,
        env=_env(), now="2026-12-19T05:00:00Z", reviewer="reviewer-1",
        note="补充夜跑排障步骤")
    assert res["ok"] is True
    assert res["memory_id"] == "mem-001"
    entry = res["entry"]
    assert entry["content"] == new_content
    assert entry["feedback_status"] == "edited"
    history = entry["feedback_history"]
    assert len(history) == 1
    assert history[0]["status"] == "edited"
    assert history[0]["prev_content"] == old_content
    assert history[0]["new_content"] == new_content
    assert history[0]["memory_id"] == "mem-001"
    assert history[0]["reviewer"] == "reviewer-1"

    # 落盘后重读同样保留正文与留痕
    disk = fb._load_entries(root / "knowledge" / "knowledge_entries.jsonl")
    disk_c = next(e for e in disk if e["id"] == "K-C")
    assert disk_c["content"] == new_content
    assert disk_c["feedback_history"][0]["prev_content"] == old_content
    # 反馈日志也留痕
    log = fb.load_feedback_log(root / "knowledge" / "feedback_log.jsonl")
    assert log[-1]["entry_id"] == "K-C"
    assert log[-1]["status"] == "edited"
    assert log[-1]["prev_content"] == old_content
    assert log[-1]["memory_id"] == "mem-001"

    # 检索用新正文：新词命中 K-C，旧正文已不在
    after = fb.search_entries(QUERY, root)
    assert "K-C" in _ids(after)
    hit = next(r for r in after if r["id"] == "K-C")
    assert hit["content"] == new_content
    assert hit["base_score"] >= 3
    # 旧正文词汇不再命中
    old_hits = fb.search_entries("演练", root)
    assert "K-C" not in _ids(old_hits)

    # edited 缺正文 → 明确报错且不写 lightmem、不改条目
    calls_before = len(poster.calls)
    with pytest.raises(fb.FeedbackError) as exc:
        fb.apply_feedback("K-C", "edited", root=root, poster=poster,
                          env=_env())
    assert exc.value.code == "missing_content"
    assert len(poster.calls) == calls_before
    assert fb.search_entries(QUERY, root)[0]["content"] != old_content


# ---------------------------------------------------------------------------
# 写回 lightmem 有 memory_id 回执
# ---------------------------------------------------------------------------

def test_feedback_writes_back_to_lightmem_with_memory_id_receipt(tmp_path):
    root = _setup_root(tmp_path)
    poster = FakePoster()
    res = fb.apply_feedback("K-B", "adopted", root=root, poster=poster,
                            env=_env(), note="采纳回执测试")
    assert res["memory_id"] == "mem-001"
    assert res["lightmem_receipt"]["memory_id"] == "mem-001"
    assert len(poster.calls) == 1
    call = poster.calls[0]
    assert call["url"].endswith("/memories")
    assert call["token"] == "token-test"
    payload = call["payload"]
    assert payload["tenant_id"] == "tenant-test"
    assert payload["user_id"] == "user-test"
    assert payload["memory_kind"] == "fact"
    assert "K-B" in payload["fact"] and "adopted" in payload["fact"]

    # 缺环境变量 → missing_env 且条目不被脏写
    snap = (root / "knowledge" / "knowledge_entries.jsonl").read_text(
        encoding="utf-8")
    with pytest.raises(fb.FeedbackError) as exc:
        fb.apply_feedback("K-B", "rejected", root=root, poster=poster,
                          env={})
    assert exc.value.code == "missing_env"
    assert (root / "knowledge" / "knowledge_entries.jsonl").read_text(
        encoding="utf-8") == snap

    # lightmem 响应无 memory_id → missing_memory_id 且不落库
    bad_poster = FakePoster(responses={"ok": True})
    with pytest.raises(fb.FeedbackError) as exc2:
        fb.apply_feedback("K-B", "rejected", root=root, poster=bad_poster,
                          env=_env())
    assert exc2.value.code == "missing_memory_id"
    assert (root / "knowledge" / "knowledge_entries.jsonl").read_text(
        encoding="utf-8") == snap


def test_bad_feedback_status_and_missing_entry_rejected(tmp_path):
    root = _setup_root(tmp_path)
    poster = FakePoster()
    with pytest.raises(fb.FeedbackError) as exc:
        fb.apply_feedback("K-A", "unknown", root=root, poster=poster,
                          env=_env())
    assert exc.value.code == "bad_status"
    with pytest.raises(fb.FeedbackError) as exc2:
        fb.apply_feedback("K-NOPE", "adopted", root=root, poster=poster,
                          env=_env())
    assert exc2.value.code == "not_found"
    assert poster.calls == []


# ---------------------------------------------------------------------------
# 反证：让反馈不影响排序，测试必须红
# ---------------------------------------------------------------------------

def test_counterexample_feedback_not_affecting_ranking_must_be_red(
        tmp_path, monkeypatch):
    # 正例：真实 feedback_adjustment 下两条判据都通过
    root_ok = _setup_root(tmp_path / "ok")
    poster = FakePoster()
    before = fb.search_entries(QUERY, root_ok)
    fb.apply_feedback("K-A", "rejected", root=root_ok, poster=poster,
                      env=_env())
    assert_rejected_downweight_flips(before, fb.search_entries(QUERY, root_ok))

    root_ok2 = _setup_root(tmp_path / "ok2")
    before2 = fb.search_entries(QUERY, root_ok2)
    fb.apply_feedback("K-B", "adopted", root=root_ok2, poster=poster,
                      env=_env())
    assert_adopted_upweight_flips(before2, fb.search_entries(QUERY, root_ok2))

    # 反证：若把反馈权重清零（反馈不影响排序），同样断言必须红
    monkeypatch.setattr(fb, "feedback_adjustment", lambda entry: 0.0)
    root_bad = _setup_root(tmp_path / "bad")
    snap_entries = copy.deepcopy(
        fb._load_entries(root_bad / "knowledge" / "knowledge_entries.jsonl"))
    before_bad = fb.search_entries(QUERY, root_bad)
    fb.apply_feedback("K-A", "rejected", root=root_bad, poster=poster,
                      env=_env())
    after_bad = fb.search_entries(QUERY, root_bad)
    # 反馈已写回条目，但若不影响排序则 K-A 依然稳居第一
    disk = fb._load_entries(root_bad / "knowledge" / "knowledge_entries.jsonl")
    assert next(e for e in disk if e["id"] == "K-A")["status"] == "rejected"
    with pytest.raises(AssertionError):
        assert_rejected_downweight_flips(before_bad, after_bad)

    # adopted 不升权也必须红
    root_bad2 = _setup_root(tmp_path / "bad2")
    before_bad2 = fb.search_entries(QUERY, root_bad2)
    fb.apply_feedback("K-B", "adopted", root=root_bad2, poster=poster,
                      env=_env())
    with pytest.raises(AssertionError):
        assert_adopted_upweight_flips(before_bad2,
                                       fb.search_entries(QUERY, root_bad2))
    assert snap_entries  # 保留基线快照非空