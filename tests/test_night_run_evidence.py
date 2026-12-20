# -*- coding: utf-8 -*-
"""T-0960 · 夜跑验收器（scripts/verify_night_run.py）判据测试。

全部使用合成 fixture（临时目录），不连接真 hive / lightmem / lightharness。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def _load_verifier():
    path = Path(__file__).resolve().parent.parent / "scripts" / "verify_night_run.py"
    spec = importlib.util.spec_from_file_location("verify_night_run", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


verify_mod = _load_verifier()


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _write_audit(path: Path, entries: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8")


def make_fixture(tmp_path: Path, *, claimed: int = 5, done: int = 5,
                 failed_extra: int = 0, daily_claimed: int | None = None,
                 daily_done: int | None = None, daily_failed: int = 0,
                 strong: bool = True, visibility: str = "tenant",
                 human_review: bool = False, approve_record: bool = True,
                 manual_after_approval: bool = False) -> Path:
    """构造一个完整夜跑产物目录。"""
    root = tmp_path / "night-2026-12-17"
    root.mkdir(parents=True, exist_ok=True)
    _write_json(root / "preflight.json", {
        "ok": True, "probes": [
            {"name": "hive", "ok": True},
            {"name": "lightmem", "ok": True},
            {"name": "lightharness", "ok": True},
            {"name": "hiveteam", "ok": True},
            {"name": "gitea", "ok": True},
        ]})

    cards = []
    audit = []
    for idx in range(1, claimed + 1):
        cid = f"T-{9000 + idx}"
        did = f"D-{idx:04d}"
        cards.append({
            "id": cid, "title": f"夜跑文档 {idx}", "series": "beacon-night",
            "repo": "beacon", "state": "done", "owner": "teleagent-win",
        })
        audit.append({"ts": f"2026-12-17T02:0{idx}:00Z",
                      "action": "dispatch.publish", "draft_id": did,
                      "card_id": cid, "agent": None})
        if human_review:
            if approve_record:
                audit.append({"ts": f"2026-12-17T02:1{idx}:00Z",
                              "action": "draft.approve", "draft_id": did,
                              "approval": "approved"})
        else:
            audit.append({"ts": f"2026-12-17T02:1{idx}:00Z",
                          "action": "auto_decompose.auto_publish",
                          "draft_id": did, "confidence": 0.9,
                          "threshold": 0.8})
        if idx <= done:
            result = {
                "task": cid, "agent": "teleagent-win", "status": "done",
                "verify_strength": "strong-pass" if strong else "weak-pass",
                "verify_entries": [{
                    "cmd": "python -m pytest -q tests/test_night_doc.py",
                    "code": 0, "strength": "strong" if strong else "weak",
                }],
            }
            _write_json(root / "hive_results" / f"{cid}.json", result)
            audit.append({"ts": f"2026-12-17T03:0{idx}:00Z",
                          "action": "closer.close", "card_id": cid,
                          "goal_id": "G-0001", "memory_id": f"mem-{idx}"})

    for j in range(failed_extra):
        cards.append({
            "id": f"T-{9100 + j}", "title": f"失败卡 {j}", "series": "beacon-night",
            "repo": "beacon", "state": "failed", "owner": "teleagent-win",
            "error": "verify timeout",
        })

    if manual_after_approval:
        audit.append({"ts": "2026-12-17T03:10:00Z",
                      "action": "manual.human_fix", "draft_id": "D-0001"})

    _write_audit(root / "beacon.log", audit)
    _write_json(root / "hive_cards.json", {"cards": cards})
    memories = []
    for idx in range(1, done + 1):
        cid = f"T-{9000 + idx}"
        memories.append({
            "card_id": cid, "memory_id": f"mem-{idx}",
            "visibility": visibility, "tenant_id": "beacon",
            "fact": f"[beacon 收口] {cid}：完成",
            "tags": ["beacon", cid],
        })
    _write_json(root / "lightmem_records.json", {"memories": memories})

    q_claimed = claimed if daily_claimed is None else daily_claimed
    q_done = done if daily_done is None else daily_done
    (root / "daily.md").write_text(
        "# 晨间日报 · 灯台值守\n\n"
        f"昨夜灯台值守：领 {q_claimed} 卡、完 {q_done} 张、"
        f"失败 {daily_failed} 张\n\n"
        "## 结论摘要\n- 收口完成\n",
        encoding="utf-8")

    runs = [{
        "dry_run": False,
        "approve": {
            "auto_published": [] if human_review else [
                {"draft_id": f"D-{i:04d}", "confidence": 0.9}
                for i in range(1, claimed + 1)],
            "human_review": [
                {"draft_id": f"D-{i:04d}", "risk": "high",
                 "approval": "need_approval"}
                for i in range(1, claimed + 1)] if human_review else [],
        },
        "dispatch": {"published": [{"id": f"T-{9000 + i}", "status": "published"}
                                  for i in range(1, claimed + 1)]},
        "closer": {"closed": [{"card_id": f"T-{9000 + i}",
                               "memory_id": f"mem-{i}"}
                              for i in range(1, claimed + 1)]},
    }]
    _write_json(root / "run_night.json", {
        "ok": True, "dry_run": False, "stop_reason": "goals_done",
        "iterations": 2, "runs": runs,
        "stats": {"claimed": daily_claimed if daily_claimed is not None else claimed,
                  "done": daily_done if daily_done is not None else done,
                  "failed": daily_failed},
        "preflight": {"ok": True},
    })
    return root


def test_pass_fixture_meets_p0_gate(tmp_path):
    root = make_fixture(tmp_path)
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is True, res["reasons"]
    assert res["claimed"] == 5
    assert res["done"] == 5
    assert res["failed"] == 0
    assert res["daily"]["claimed"] == 5
    assert res["daily"]["done"] == 5
    assert res["zero_human"]["ok"] is True
    assert all(res["checks"].values())


def test_failed_cards_are_recorded_but_not_veto(tmp_path):
    root = make_fixture(tmp_path, claimed=5, done=5, failed_extra=1,
                        daily_claimed=6, daily_done=5, daily_failed=1)
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is True, res["reasons"]
    assert res["claimed"] == 6
    assert res["done"] == 5
    assert res["failed"] >= 1
    assert res["failures"]
    assert res["failures"][0]["card_id"] == "T-9100"


def test_claimed_below_five_fails(tmp_path):
    root = make_fixture(tmp_path, claimed=4, done=4,
                        daily_claimed=4, daily_done=4)
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is False
    assert any("claimed_below_min" in r for r in res["reasons"])
    assert any("done_below_min" in r for r in res["reasons"])


def test_done_below_five_even_if_claimed_ok_fails(tmp_path):
    root = make_fixture(tmp_path, claimed=5, done=4, daily_done=4)
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is False
    assert any("done_below_min" in r for r in res["reasons"])


def test_weak_verify_does_not_count_done(tmp_path):
    root = make_fixture(tmp_path, strong=False)
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is False
    assert res["done"] == 0
    assert any("done_below_min" in r for r in res["reasons"])


def test_memory_visibility_must_be_tenant(tmp_path):
    root = make_fixture(tmp_path, visibility="private")
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is False
    assert res["done"] == 0
    assert res["checks"]["memories_ok"] is False


def test_daily_report_line_and_gate_must_match(tmp_path):
    root = make_fixture(tmp_path, daily_claimed=4, daily_done=4)
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is False
    assert res["daily"]["matched"] is True
    assert any("daily_gate_unmet" in r for r in res["reasons"])

    root2 = make_fixture(tmp_path / "second")
    (root2 / "daily.md").write_text("# 晨报\n\n没有标准行\n", encoding="utf-8")
    res2 = verify_mod.verify_night_run(root2)
    assert res2["ok"] is False
    assert any("daily_line_missing" in r for r in res2["reasons"])


def test_human_review_exempt_with_approval_record(tmp_path):
    root = make_fixture(tmp_path, human_review=True, approve_record=True)
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is True, res["reasons"]
    assert len(res["zero_human"]["human_review_drafts"]) == 5
    assert len(res["zero_human"]["approved_drafts"]) == 5


def test_human_review_without_approval_record_fails(tmp_path):
    root = make_fixture(tmp_path, human_review=True, approve_record=False)
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is False
    assert any("human_review_without_approval_record" in r
               for r in res["reasons"])


def test_manual_action_after_approval_fails(tmp_path):
    root = make_fixture(tmp_path, human_review=True,
                        approve_record=True, manual_after_approval=True)
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is False
    assert any("manual_action_after_approval" in r for r in res["reasons"])


def test_manual_action_without_human_review_fails(tmp_path):
    root = make_fixture(tmp_path, human_review=False)
    with (root / "beacon.log").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": "2026-12-17T04:00:00Z",
                             "action": "manual.hotfix"}) + "\n")
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is False
    assert any("manual_action" in r for r in res["reasons"])


def test_preflight_not_ok_fails(tmp_path):
    root = make_fixture(tmp_path)
    _write_json(root / "preflight.json", {"ok": False, "failed": ["lightharness"]})
    res = verify_mod.verify_night_run(root)
    assert res["ok"] is False
    assert "preflight_not_ok" in res["reasons"]


def test_cli_exit_codes_and_json(tmp_path, capsys):
    root = make_fixture(tmp_path)
    rc = verify_mod.main([str(root), "--json"])
    out = capsys.readouterr().out
    data = json.loads(out)
    assert rc == 0
    assert data["ok"] is True

    rc_missing = verify_mod.main([str(tmp_path / "nope")])
    assert rc_missing == 2


def test_run_night_script_contract_order():
    script = (Path(__file__).resolve().parent.parent / "scripts"
              / "run_night.sh").read_text(encoding="utf-8")
    pre_idx = script.index("beacon.cli preflight")
    run_idx = script.index("beacon.cli run-night")
    assert pre_idx < run_idx, "必须先 preflight 再 run-night"
    assert "reports/night-" in script
    assert "ensure_ready" not in script  # 预检由 CLI preflight 显式执行