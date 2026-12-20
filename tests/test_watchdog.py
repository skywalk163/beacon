# -*- coding: utf-8 -*-
"""灯台 Beacon · 看门狗 tests（四类规则 / 心跳+lease 双判据，mock status）。"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import watchdog as wd  # noqa: E402

NOW = datetime(2026, 12, 17, 12, 0, 0)


def _rules(**over):
    rules = {
        "lease_minutes": 120,
        "max_retries": 3,
        "silence_minutes": 30,
        "gc_grace_seconds": 60,
        "retry_counts": {},
    }
    rules.update(over)
    return rules


def _card(**over):
    card = {
        "id": "T-0944", "state": "ready", "owner": "",
        "shelve_reason": "", "lease_until": "", "claimed_at": "",
        "result": "",
    }
    card.update(over)
    return card


# -- 四类规则 -------------------------------------------------------------

def test_blocked_shelved_with_reason_alerts_only():
    card = _card(state="shelved", shelve_reason="等人裁决：需求不清")
    verdict = wd.evaluate(card, _rules(), now=NOW)
    assert verdict["action"] == wd.ACT_ALERT
    assert verdict["reason"] == "blocked"
    assert "等人裁决" in verdict["detail"]


def test_blocked_shelved_without_reason_is_ok():
    card = _card(state="shelved", shelve_reason="")
    verdict = wd.evaluate(card, _rules(), now=NOW)
    assert verdict["action"] == wd.ACT_OK


def test_timeout_requeues_within_max_retries():
    card = _card(state="claimed", claimed_at="2026-12-17T10:00:00+08:00",
                 lease_until="2026-12-17T10:30:00+08:00")
    verdict = wd.evaluate(card, _rules(), now=NOW)
    assert verdict["action"] == wd.ACT_REQUEUE
    assert verdict["reason"] == "timeout"


def test_timeout_exhausted_escalates_alert():
    rules = _rules(retry_counts={"T-0944": 3})
    card = _card(state="claimed", lease_until="2026-12-17T10:30:00+08:00")
    verdict = wd.evaluate(card, rules, now=NOW)
    assert verdict["action"] == wd.ACT_ALERT
    assert verdict["reason"] == "timeout_exhausted"


def test_verify_failed_requeues_with_reason():
    card = _card(state="failed",
                 result="verify 0: 2 failed（tests/test_x.py 红）")
    verdict = wd.evaluate(card, _rules(), now=NOW)
    assert verdict["action"] == wd.ACT_REQUEUE
    assert verdict["reason"] == "verify_failed"
    assert "verify" in verdict["detail"]


def test_verify_passed_is_ok():
    card = _card(state="done", result="verify 0: 20 passed")
    verdict = wd.evaluate(card, _rules(), now=NOW)
    assert verdict["action"] == wd.ACT_OK


def test_silent_claimed_no_res_releases():
    card = _card(state="claimed",
                 claimed_at="2026-12-17T11:00:00+08:00")  # 60 分钟前 claim
    verdict = wd.evaluate(card, _rules(silence_minutes=30), now=NOW)
    assert verdict["action"] == wd.ACT_RELEASE
    assert verdict["reason"] == "silent"


def test_heartbeat_and_lease_dual_criteria():
    """心跳 + lease 双判据：lease 未到期但心跳缺失也判沉默。"""
    rules = _rules(silence_minutes=30)
    card = _card(state="claimed",
                 claimed_at="2026-12-17T11:00:00+08:00",
                 lease_until="2026-12-17T14:00:00+08:00")  # lease 还有效
    verdict = wd.evaluate(card, rules, now=NOW)
    assert verdict["action"] == wd.ACT_RELEASE  # 心跳缺失仍判沉默


def test_active_card_is_ok():
    card = _card(state="claimed", claimed_at="2026-12-17T11:50:00+08:00",
                 lease_until="2026-12-17T14:00:00+08:00")
    verdict = wd.evaluate(card, _rules(), now=NOW)
    assert verdict["action"] == wd.ACT_OK


# -- run_once --------------------------------------------------------------

class _FakeRunner:
    def __init__(self, cards):
        self.cards = cards
        self.calls = []

    def __call__(self, cmd, cwd, timeout=60.0):
        self.calls.append(list(cmd))
        import json
        return _FakeResult(0, json.dumps(self.cards), "")


class _FakeResult:
    def __init__(self, rc, out, err):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def test_run_once_aggregates_four_rules():
    cards = [
        _card(id="T-0001", state="shelved", shelve_reason="等人裁决"),
        _card(id="T-0002", state="claimed",
              claimed_at="2026-12-17T10:00:00+08:00",
              lease_until="2026-12-17T10:30:00+08:00"),
        _card(id="T-0003", state="failed",
              result="verify 0: 2 failed"),
        _card(id="T-0004", state="claimed",
              claimed_at="2026-12-17T11:00:00+08:00"),
        _card(id="T-0005", state="ready"),
    ]
    result = wd.run_once(hive_dir=".", rules=_rules(),
                         runner=_FakeRunner(cards), now=NOW)
    reasons = {a["reason"] for a in result["actions"]}
    assert {"blocked", "timeout", "verify_failed", "silent"} <= reasons
    assert result["summary"]["acted"] == 4
    assert result["summary"]["total"] == 5


def test_run_once_all_ok():
    cards = [_card(state="ready"), _card(state="done", result="verify 0")]
    result = wd.run_once(hive_dir=".", rules=_rules(),
                         runner=_FakeRunner(cards), now=NOW)
    assert result["actions"] == []
    assert result["summary"]["acted"] == 0


def test_fetch_status_bad_json_raises():
    class _BadRunner:
        def __call__(self, cmd, cwd, timeout=60.0):
            return _FakeResult(0, "not-json", "")
    with pytest.raises(wd.WatchdogError):
        wd.fetch_status(".", runner=_BadRunner())
