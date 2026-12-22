# -*- coding: utf-8 -*-
"""T-1181 · V14/S-3 预算硬顶（enforce=true，超限真熔断）tests。

硬验收：
- 仓库 config/budget.yaml 已切 enforce=true（硬顶），三级限额与告警阈值保留；
- enforce=true 且超限 → 100% 熔断（circuit_breaker.open=true）+ 含预算维度的快照
  + critical 告警；
- 未超限 0 次熔断；enforce=false 时仍只告警不熔断（旧影子语义保留）；
- 熔断快照含预算超限维度（goal/team/agent 任一）；
- 反证：关掉 _trip_breaker 测试必须红。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from beacon import budget as bg
from beacon import circuit_breaker as cb_mod

ROOT = Path(__file__).resolve().parent.parent


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _cfg(enforce: bool = True, limit: int = 100, threshold: float = 0.8,
         extra: dict | None = None) -> dict:
    extra = extra or {}
    return {
        "version": 1, "enforce": enforce, "unit": "tokens",
        "alert_threshold": threshold, "over_limit_ratio": 1.0,
        "level": "warning", "shadow_log": "reports/budget_shadow.jsonl",
        "limits": {
            "goal": {"default": limit, **((extra.get("goal") or {}))},
            "team": {"default": limit, **((extra.get("team") or {}))},
            "agent": {"default": limit, **((extra.get("agent") or {}))},
        },
        "valid": True, "errors": [], "fallback": False, "source": "inline",
    }


def _breaker(tmp_path: Path, name: str = "cb") -> cb_mod.CircuitBreaker:
    return cb_mod.CircuitBreaker(
        state_path=tmp_path / name / "state" / "circuit_breaker.json",
        log_file=tmp_path / name / "beacon.log")


def _meter(tmp_path: Path, tokens: int, cfg: dict, breaker=None,
           name: str = "run", **kw) -> dict:
    kw.setdefault("goal", "G-1")
    kw.setdefault("team", "teamA")
    kw.setdefault("agent", "beacon")
    kw.setdefault("circuit_breaker", breaker)
    kw.setdefault("shadow_log", tmp_path / name / "shadow.jsonl")
    kw.setdefault("alerts_path", tmp_path / name / "alerts.jsonl")
    kw.setdefault("log_file", tmp_path / name / "beacon.log")
    return bg.meter_usage(tokens=tokens, config=cfg, **kw)


# -- 配置：硬顶开关与限额保留 --------------------------------------------

def test_repo_config_enforce_true_and_limits_preserved():
    cfg = bg.load_budget_config(path=ROOT / "config" / "budget.yaml")
    assert cfg["valid"] is True and cfg["fallback"] is False
    assert cfg["enforce"] is True, "config/budget.yaml 必须开启硬顶 enforce=true"
    assert cfg["unit"] == "tokens"
    assert cfg["alert_threshold"] == 0.8
    assert cfg["over_limit_ratio"] == 1.0
    assert set(cfg["limits"]) == {"goal", "team", "agent"}
    for dim in ("goal", "team", "agent"):
        assert cfg["limits"][dim]["default"] > 0
    # enforce 来自配置读取，不是模块里的硬编码常量
    src = (ROOT / "beacon" / "budget.py").read_text(encoding="utf-8")
    assert 'config.get("enforce"' in src or "config.get('enforce'" in src


# -- enforce=true：超限必熔断 + 快照含预算维度 + critical 告警 ------------

@pytest.mark.parametrize("dimension,kwargs,extra", [
    ("goal", {"goal": "G-OVER", "team": "teamB", "agent": "ok-a"},
     {"goal": {"G-OVER": 100}}),
    ("team", {"goal": "G-ok", "team": "team-OVER", "agent": "ok-a"},
     {"team": {"team-OVER": 100}}),
    ("agent", {"goal": "G-ok", "team": "teamB", "agent": "agent-OVER"},
     {"agent": {"agent-OVER": 100}}),
])
def test_enforce_true_over_limit_trips_real_breaker_with_snapshot(
        tmp_path, dimension, kwargs, extra):
    breaker = _breaker(tmp_path, f"cb-{dimension}")
    cfg = _cfg(enforce=True, limit=1_000_000, extra=extra)
    res = _meter(tmp_path, 150, cfg, breaker,
                 name=f"run-{dimension}", **kwargs)
    assert res["enforce"] is True
    assert res["entry"]["over_limit"] is True
    assert res["over_dimensions"] == [dimension]
    assert res["tripped"] is True
    assert res["action"] == "enforce_trip"
    assert breaker.is_open is True and breaker.allow_auto() is False

    state = json.loads(Path(breaker.state_path).read_text(encoding="utf-8"))
    assert state["open"] is True
    assert state["auto_mode"] is False
    assert "预算超限" in state["trip_reason"]
    assert dimension in state["trip_reason"]
    assert state.get("budget_over_dimensions") == [dimension]

    snap_path = Path(state["snapshot_path"])
    assert snap_path.is_file()
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    assert snap["reason"] == state["trip_reason"]
    budget_snap = snap.get("budget")
    assert isinstance(budget_snap, dict)
    assert budget_snap["enforce"] is True
    assert budget_snap["over_dimensions"] == [dimension]
    assert set(budget_snap["dimensions"]) == {"goal", "team", "agent"}
    assert set(budget_snap["used"]) == {"goal", "team", "agent"}
    assert set(budget_snap["limits"]) == {"goal", "team", "agent"}
    assert set(budget_snap["ratios"]) == {"goal", "team", "agent"}
    assert dimension in snap["budget_over_dimensions"]
    assert dimension in snap["over_dimensions"]
    # critical 告警 100% 落盘（enforce 模式）
    alerts = _read_jsonl(tmp_path / f"run-{dimension}" / "alerts.jsonl")
    assert alerts and alerts[0]["level"] == "critical"
    assert alerts[0]["details"]["mode"] == "enforce"
    assert alerts[0]["details"]["dimension"] == dimension
    assert alerts[0]["details"]["enforce"] is True


def test_enforce_true_under_limit_zero_trip(tmp_path):
    breaker = _breaker(tmp_path, "cb-under")
    cfg = _cfg(enforce=True, limit=100)
    res = _meter(tmp_path, 50, cfg, breaker, name="under")
    assert res["tripped"] is False
    assert res["action"] == "ok"
    assert breaker.is_open is False
    assert not (tmp_path / "under" / "alerts.jsonl").exists()


def test_enforce_true_at_threshold_warns_but_does_not_trip(tmp_path):
    breaker = _breaker(tmp_path, "cb-warn")
    cfg = _cfg(enforce=True, limit=100, threshold=0.8)
    res = _meter(tmp_path, 80, cfg, breaker, name="warn")
    assert res["tripped"] is False
    assert res["action"] == "threshold_warning"
    assert "goal" in res["warning_dimensions"]
    assert breaker.is_open is False


# -- enforce=false：旧影子语义保留（只告警不熔断） -------------------------

def test_enforce_false_shadow_semantics_unchanged(tmp_path):
    breaker = _breaker(tmp_path, "cb-shadow")
    cfg = _cfg(enforce=False, limit=100)
    res = _meter(tmp_path, 150, cfg, breaker, name="shadow")
    assert res["enforce"] is False
    assert res["entry"]["over_limit"] is True
    assert res["tripped"] is False
    assert res["action"] == "shadow_alert"
    assert breaker.is_open is False
    assert not Path(breaker.state_path).exists()
    alerts = _read_jsonl(tmp_path / "shadow" / "alerts.jsonl")
    assert alerts and alerts[0]["level"] == "critical"
    assert alerts[0]["details"]["mode"] == "shadow"
    assert alerts[0]["details"]["enforce"] is False


# -- 反证：关掉 _trip_breaker 不变量必红 -----------------------------------

def _assert_enforce_trip_invariant(res: dict, breaker) -> None:
    assert res["entry"]["over_limit"] is True
    assert res["tripped"] is True, "enforce=true 超限未熔断"
    assert breaker.is_open is True, "熔断器未打开"


def test_reverse_proof_disabling_trip_turns_red(tmp_path, monkeypatch):
    cfg = _cfg(enforce=True, limit=100)
    ok_breaker = _breaker(tmp_path, "cb-ok")
    ok = _meter(tmp_path, 150, cfg, ok_breaker, name="ok")
    _assert_enforce_trip_invariant(ok, ok_breaker)

    monkeypatch.setattr(bg, "_trip_breaker", lambda *a, **k: False)
    broken_breaker = _breaker(tmp_path, "cb-broken")
    broken = _meter(tmp_path, 150, cfg, broken_breaker, name="broken")
    with pytest.raises(AssertionError):
        _assert_enforce_trip_invariant(broken, broken_breaker)
