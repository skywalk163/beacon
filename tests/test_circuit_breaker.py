# -*- coding: utf-8 -*-
"""灯台 Beacon · P3-2 熔断 tests（连续失败/告警阈值触发、停自动、快照、人工恢复）。"""
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon.circuit_breaker import (  # noqa: E402
    CircuitBreaker, hive_in_flight)

NOW = datetime(2026, 12, 17, 12, 0, 0).astimezone()


def _make(tmp_path, **kwargs):
    params = dict(
        state_path=tmp_path / "state" / "circuit.json",
        log_file=tmp_path / "beacon.log",
        clock=lambda: NOW,
    )
    params.update(kwargs)
    return CircuitBreaker(**params)


# -- 阈值与默认 ---------------------------------------------------------

def test_default_thresholds_three_and_ten(tmp_path):
    cb = _make(tmp_path)
    assert cb.fail_threshold == 3
    assert cb.alert_threshold == 10
    assert cb.is_open is False
    assert cb.allow_auto() is True


def test_from_config_reads_thresholds(tmp_path):
    cfg = {"circuit_fail_threshold": 5, "circuit_alert_threshold": 20}
    cb = CircuitBreaker.from_config(
        cfg, state_path=tmp_path / "s.json",
        log_file=tmp_path / "b.log")
    assert cb.fail_threshold == 5
    assert cb.alert_threshold == 20


# -- 连续失败触发 -------------------------------------------------------

def test_three_consecutive_failures_trip_breaker(tmp_path):
    cb = _make(tmp_path)
    cb.record_failure("任务 A 超时")
    cb.record_failure("任务 B 超时")
    assert cb.is_open is False
    assert cb.state["consecutive_failures"] == 2
    cb.record_failure("任务 C 超时")
    assert cb.is_open is True
    assert cb.allow_auto() is False
    state = cb.state
    assert state["auto_mode"] is False
    assert state["consecutive_failures"] == 3
    assert state["tripped_at"].startswith("2026-12-17T12:00:00")
    assert "连续失败 3 次" in state["trip_reason"]
    assert "任务 C 超时" in state["trip_reason"]
    # 审计日志
    entries = [json.loads(line) for line in
               (tmp_path / "beacon.log").read_text(
                   encoding="utf-8").splitlines()]
    assert any(e["action"] == "circuit.open" for e in entries)


def test_success_resets_consecutive_failures(tmp_path):
    cb = _make(tmp_path)
    cb.record_failure("a")
    cb.record_failure("b")
    cb.record_success()
    assert cb.state["consecutive_failures"] == 0
    cb.record_failure("c")
    cb.record_failure("d")
    assert cb.is_open is False
    assert cb.allow_auto() is True
    cb.record_failure("e")
    assert cb.is_open is True


def test_trip_persists_state_to_disk(tmp_path):
    state_path = tmp_path / "state" / "circuit.json"
    cb = _make(tmp_path)
    for i in range(3):
        cb.record_failure(f"fail-{i}")
    assert state_path.exists()
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["open"] is True
    assert saved["auto_mode"] is False
    assert saved["tripped_at"].startswith("2026-12-17T12:00:00")


def test_reload_keeps_tripped_state(tmp_path):
    cb = _make(tmp_path)
    for i in range(3):
        cb.record_failure(f"fail-{i}")
    cb2 = _make(tmp_path)
    assert cb2.is_open is True
    assert cb2.allow_auto() is False
    # 熔断打开后继续 record_failure / record_alert 不重复计数/不重复触发
    before = cb2.state["failures_total"]
    cb2.record_failure("again")
    cb2.record_alert("alert")
    assert cb2.state["failures_total"] == before
    assert cb2.state["alerts"] == 0


# -- 告警阈值触发 -------------------------------------------------------

def test_ten_alerts_trip_breaker(tmp_path):
    cb = _make(tmp_path)
    for i in range(9):
        cb.record_alert(f"告警 {i}")
    assert cb.is_open is False
    assert cb.state["alerts"] == 9
    cb.record_alert("第 10 条告警")
    assert cb.is_open is True
    assert cb.allow_auto() is False
    assert "告警 10 条" in cb.state["trip_reason"]


def test_mixed_failures_and_alerts_use_separate_thresholds(tmp_path):
    cb = _make(tmp_path)
    cb.record_failure("f1")
    cb.record_alert("a1")
    cb.record_alert("a2")
    cb.record_failure("f2")
    cb.record_success()  # 连续失败清零
    cb.record_alert("a3")
    assert cb.is_open is False
    assert cb.state["consecutive_failures"] == 0
    assert cb.state["alerts"] == 3


# -- 现场快照 -----------------------------------------------------------

def test_trip_writes_snapshot_with_log_tail_and_in_flight(tmp_path):
    log_file = tmp_path / "beacon.log"
    log_file.write_text("\n".join(f"line-{i}" for i in range(80)) + "\n",
                        encoding="utf-8")
    cb = _make(tmp_path, log_tail_lines=5)
    cb.record_failure("f1", in_flight=["T-1"])
    cb.record_failure("f2")
    cb.record_failure("f3", in_flight=["T-7", "T-8"])
    snap_path = Path(cb.state["snapshot_path"])
    assert snap_path.exists()
    assert snap_path.parent == cb.snapshot_dir
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    assert snap["reason"].startswith("连续失败 3 次")
    assert snap["tripped_at"].startswith("2026-12-17T12:00:00")
    assert snap["thresholds"] == {"fail_threshold": 3,
                                  "alert_threshold": 10}
    assert snap["in_flight"] == ["T-7", "T-8"]
    # beacon.log 尾部行（含 circuit.open 审计）
    assert len(snap["log_tail"]) == 5
    assert any("circuit.open" in line for line in snap["log_tail"])


def test_snapshot_uses_in_flight_provider(tmp_path):
    cb = _make(tmp_path,
               in_flight_provider=lambda: ["T-11", "T-12", "T-13"])
    for i in range(3):
        cb.record_failure(f"f{i}")
    snap = json.loads(Path(cb.state["snapshot_path"]).read_text(
        encoding="utf-8"))
    assert snap["in_flight"] == ["T-11", "T-12", "T-13"]


# -- 人工恢复 -----------------------------------------------------------

def test_recover_requires_operator_and_re_enables_auto(tmp_path):
    cb = _make(tmp_path)
    for i in range(3):
        cb.record_failure(f"f{i}")
    assert cb.allow_auto() is False
    state = cb.recover(operator="skywalk")
    assert state["open"] is False
    assert state["auto_mode"] is True
    assert state["consecutive_failures"] == 0
    assert state["alerts"] == 0
    assert state["recovered_by"] == "skywalk"
    assert state["recovered_at"].startswith("2026-12-17T12:00:00")
    assert cb.allow_auto() is True
    # 恢复后重新计数
    cb.record_failure("new-1")
    assert cb.state["consecutive_failures"] == 1
    entries = [json.loads(line) for line in
               (tmp_path / "beacon.log").read_text(
                   encoding="utf-8").splitlines()]
    recover = [e for e in entries if e["action"] == "circuit.recover"]
    assert recover and recover[0]["operator"] == "skywalk"


# -- hive 在途卡片 ------------------------------------------------------

def _card(root, project, tid, state, owner="teleagent-win"):
    path = root / "tasks" / project / f"{tid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        f"id: {tid}\n"
        f"project: {project}\n"
        f"title: 卡 {tid}\n"
        f"state: {state}\n"
        f"owner: {owner}\n"
        "---\n正文\n", encoding="utf-8")


def test_hive_in_flight_reads_active_cards(tmp_path):
    _card(tmp_path, "beacon", "T-0001", "claimed")
    _card(tmp_path, "beacon", "T-0002", "in_progress")
    _card(tmp_path, "beacon", "T-0003", "assigned")
    _card(tmp_path, "beacon", "T-0004", "done")
    _card(tmp_path, "beacon", "T-0005", "ready")
    assert hive_in_flight(tmp_path) == ["T-0001", "T-0002", "T-0003"]


def test_hive_in_flight_missing_dir(tmp_path):
    assert hive_in_flight(tmp_path / "nope") == []