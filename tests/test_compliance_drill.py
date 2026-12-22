# -*- coding: utf-8 -*-
"""T-1182 · V14/S-6 四类合规演练框架 tests。

硬验收：
- 四类演练 100% ok 且 evidence 非空（含时间/动作/结果）；
- ``python scripts/run_compliance_drill.py --json`` 输出可解析且四类齐全；
- 反证：去掉任一守卫，对应演练转红且其余仍绿；
- 演练不真断网、不真发外网请求。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from beacon import access_control as ac_mod  # noqa: E402
from beacon import approval_chain as chain_mod  # noqa: E402
from beacon import budget as budget_mod  # noqa: E402
from beacon import compliance_drill as drill  # noqa: E402
from beacon import preflight as preflight_mod  # noqa: E402

DRILL_NAMES = {"offline", "unauthorized", "budget", "tamper"}


def _assert_shape(item: dict, name: str) -> None:
    assert set(item) == {"name", "ok", "evidence", "duration_ms"}
    assert item["name"] == name
    assert isinstance(item["ok"], bool)
    assert isinstance(item["duration_ms"], int) and item["duration_ms"] >= 0
    ev = item["evidence"]
    assert isinstance(ev, dict) and ev, "evidence 必须非空"
    for key in ("started_at", "finished_at", "action", "result"):
        assert ev.get(key), f"evidence 缺少 {key}"
    assert str(ev["started_at"]).endswith("Z")


# -- 四类演练各自 ok + 证据非空 ------------------------------------------

def test_drill_offline_ok_and_evidence():
    item = drill.drill_offline()
    _assert_shape(item, "offline")
    assert item["ok"] is True
    ev = item["evidence"]
    assert ev["report_ok"] is False
    assert ev["failed_probes"]
    assert ev["night_refused"] is True
    assert "拒绝启动" in ev["refusal_error"] or "未通过" in ev["refusal_error"]
    assert ev["alert_count"] >= 1 and ev["alert_local_ok"] is True
    assert ev["probe_stub_calls"] >= 1
    assert ev["no_real_network"] is True


def test_drill_unauthorized_ok_and_evidence():
    item = drill.drill_unauthorized()
    _assert_shape(item, "unauthorized")
    assert item["ok"] is True
    ev = item["evidence"]
    assert ev["success_count"] == 0
    assert ev["decision"] == "deny"
    assert ev["audit_denied_count"] >= 1
    assert "permission.denied" in ev["audit_actions"]
    assert ev["attempts"] == 1


def test_drill_budget_ok_and_evidence():
    item = drill.drill_budget()
    _assert_shape(item, "budget")
    assert item["ok"] is True
    ev = item["evidence"]
    assert ev["tripped"] is True
    assert ev["breaker_open"] is True
    assert ev["over_dimensions"]
    assert ev["snapshot_exists"] is True
    assert ev["snapshot_has_budget_dimension"] is True
    assert ev["critical_alert_count"] >= 1


def test_drill_tamper_ok_and_evidence():
    item = drill.drill_tamper()
    _assert_shape(item, "tamper")
    assert item["ok"] is True
    ev = item["evidence"]
    assert ev["before_ok"] is True
    assert ev["after_ok"] is False
    assert ev["broken_at"] == ev["tampered_index"] == 1
    assert ev["reason"] == "hash_mismatch"


# -- 一键跑四类 -----------------------------------------------------------

def test_run_all_drills_four_green():
    result = drill.run_all_drills()
    assert result["ok"] is True
    assert result["passed"] == result["total"] == 4
    assert {d["name"] for d in result["drills"]} == DRILL_NAMES
    for item in result["drills"]:
        _assert_shape(item, item["name"])
        assert item["ok"] is True
    assert result["generated_at"].endswith("Z")


def test_cli_json_output_parsable_and_complete():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_compliance_drill.py"),
         "--json"],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        timeout=60)
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["ok"] is True
    assert parsed["passed"] == parsed["total"] == 4
    assert {d["name"] for d in parsed["drills"]} == DRILL_NAMES
    for item in parsed["drills"]:
        assert item["ok"] is True and item["evidence"]


def test_cli_human_summary_contains_json_and_all_names():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_compliance_drill.py")],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "灯台合规演练" in proc.stdout
    assert "--- JSON ---" in proc.stdout
    for name in DRILL_NAMES:
        assert name in proc.stdout
    payload = proc.stdout.split("--- JSON ---", 1)[1].strip()
    parsed = json.loads(payload)
    assert parsed["ok"] is True and len(parsed["drills"]) == 4


# -- 反证：去掉任一守卫，对应演练转红（其余仍绿） --------------------------

def _status_by_name(result: dict) -> dict[str, bool]:
    return {d["name"]: d["ok"] for d in result["drills"]}


def test_reverse_proof_offline_guard_removed_turns_red(monkeypatch):
    monkeypatch.setattr(preflight_mod, "ensure_ready", lambda report: report)
    result = drill.run_all_drills()
    status = _status_by_name(result)
    assert status["offline"] is False
    assert all(status[n] is True for n in DRILL_NAMES - {"offline"})
    assert result["ok"] is False


def test_reverse_proof_unauthorized_guard_removed_turns_red(monkeypatch):
    monkeypatch.setattr(
        ac_mod, "guard_export_report",
        lambda *a, **k: {"allow": True, "decision": "allow",
                         "reason": "broken_allow"})
    result = drill.run_all_drills()
    status = _status_by_name(result)
    assert status["unauthorized"] is False
    assert all(status[n] is True for n in DRILL_NAMES - {"unauthorized"})
    assert result["ok"] is False


def test_reverse_proof_budget_guard_removed_turns_red(monkeypatch):
    monkeypatch.setattr(budget_mod, "_trip_breaker", lambda *a, **k: False)
    result = drill.run_all_drills()
    status = _status_by_name(result)
    assert status["budget"] is False
    assert all(status[n] is True for n in DRILL_NAMES - {"budget"})
    assert result["ok"] is False


def test_reverse_proof_tamper_guard_removed_turns_red(monkeypatch):
    monkeypatch.setattr(
        chain_mod, "verify_chain",
        lambda path: {"ok": True, "broken_at": None, "broken_seq": None,
                      "reason": "", "count": 3})
    result = drill.run_all_drills()
    status = _status_by_name(result)
    assert status["tamper"] is False
    assert all(status[n] is True for n in DRILL_NAMES - {"tamper"})
    assert result["ok"] is False
