# -*- coding: utf-8 -*-
"""T-1077 三级预算影子模式测试（只告警不熔断 · V13 硬前置）。

硬验收：
- 合成超限场景 100% 产生告警且 0 次熔断（shadow enforce=false）；
- 真实夜跑成本列仍非空且与 V10 基线口径一致（diff 为空）；
- 影子日志可导出且含 goal/team/agent 三维归属；
- 反证：超限不告警必红；enforce=true 超限必须熔断（V14 预留验证）。
"""
from __future__ import annotations

import json

import pytest

from beacon import budget as bg
from beacon import circuit_breaker as cb_mod
from beacon import cost_report as cr
from beacon import ledger
from beacon import meter


def _cfg(enforce=False, limit=100, threshold=0.8, extra=None):
    cfg = {
        "version": 1, "enforce": enforce, "unit": "tokens",
        "alert_threshold": threshold, "over_limit_ratio": 1.0,
        "level": "warning", "shadow_log": "reports/budget_shadow.jsonl",
        "limits": {
            "goal": {"default": limit, **((extra or {}).get("goal") or {})},
            "team": {"default": limit, **((extra or {}).get("team") or {})},
            "agent": {"default": limit, **((extra or {}).get("agent") or {})},
        },
        "valid": True, "errors": [], "fallback": False, "source": "inline",
    }
    return cfg


class FakeBreaker:
    """记录任何熔断调用（影子模式必须 0 次调用）。"""

    def __init__(self):
        self.trip_calls = 0
        self.alert_calls = 0
        self.is_open = False
        self.state = {"open": False}

    def _trip(self, reason="", now=None):
        self.trip_calls += 1
        self.is_open = True
        self.state = {"open": True, "trip_reason": reason}

    def record_alert(self, message="", now=None):
        self.alert_calls += 1

    def __call__(self, reason=""):
        self.trip_calls += 1


def _read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(x) for x in
            path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _meter(tmp_path, tokens, cfg=None, **kw):
    kw.setdefault("goal", "G-1")
    kw.setdefault("team", "teamA")
    kw.setdefault("agent", "beacon")
    kw.setdefault("config", cfg if cfg is not None else _cfg())
    kw.setdefault("shadow_log", tmp_path / "shadow.jsonl")
    kw.setdefault("alerts_path", tmp_path / "alerts.jsonl")
    kw.setdefault("log_file", tmp_path / "beacon.log")
    return bg.meter_usage(tokens=tokens, **kw)


# -- 配置 ---------------------------------------------------------------

def test_repo_budget_config_valid_shadow_default():
    cfg = bg.load_budget_config()
    assert cfg["valid"] is True and cfg["fallback"] is False
    assert cfg["enforce"] is True                  # V14/T-1181 硬顶已开：仓库配置 enforce=true
    assert set(cfg["limits"]) == {"goal", "team", "agent"}
    assert cfg["alert_threshold"] == 0.8
    for dim in ("goal", "team", "agent"):
        assert cfg["limits"][dim]["default"] > 0


@pytest.mark.parametrize("raw", [
    None, {}, {"enforce": "maybe"},
    {"limits": {"goal": {"default": 100}}},
    {"limits": {"goal": {"default": 0}, "team": {"default": 1},
                "agent": {"default": 1}}},
    {"limits": {"goal": {"default": 100}, "team": {"default": 100},
                "agent": {"default": 100}}, "alert_threshold": 1.2,
     "over_limit_ratio": 1.0},
])
def test_bad_budget_config_falls_back_to_shadow(raw):
    ok, errors, model = bg.validate_budget_config(raw)
    assert ok is False and errors
    assert model["enforce"] is False and model["fallback"] is True
    assert set(model["limits"]) == {"goal", "team", "agent"}


def test_missing_config_file_falls_back_shadow(tmp_path):
    cfg = bg.load_budget_config(path=tmp_path / "nope.yaml")
    assert cfg["valid"] is False and cfg["fallback"] is True
    assert cfg["enforce"] is False


def test_resolve_limits_specific_key_and_default():
    cfg = _cfg(limit=100, extra={"team": {"teamA": 300}})
    lim = bg.resolve_limits(cfg, goal="G-9", team="teamA", agent="x")
    assert lim["goal"] == {"key": "G-9", "limit": 100}
    assert lim["team"] == {"key": "teamA", "limit": 300}
    assert lim["agent"] == {"key": "x", "limit": 100}


# -- 影子模式：超限只告警不熔断 -----------------------------------------

@pytest.mark.parametrize("dimension,kwargs", [
    ("goal", {"goal": "G-OVER", "team": "teamB", "agent": "a-ok"}),
    ("team", {"goal": "G-ok", "team": "team-OVER", "agent": "a-ok"}),
    ("agent", {"goal": "G-ok", "team": "teamB", "agent": "agent-OVER"}),
])
def test_synthetic_over_limit_alerts_and_zero_breaker_calls(tmp_path, dimension, kwargs):
    cfg = _cfg(enforce=False, limit=1_000_000, extra={
        "goal": {"G-OVER": 100}, "team": {"team-OVER": 100},
        "agent": {"agent-OVER": 100}})
    breaker = FakeBreaker()
    res = _meter(tmp_path, 150, cfg=cfg, circuit_breaker=breaker, **kwargs)
    assert res["over_dimensions"] == [dimension]
    assert res["entry"]["over_limit"] is True
    assert res["tripped"] is False
    assert res["action"] == "shadow_alert"
    # 0 次熔断
    assert breaker.trip_calls == 0 and breaker.alert_calls == 0
    assert breaker.is_open is False and breaker.state["open"] is False
    # 100% 产生告警：alerts.jsonl + beacon.log
    alerts = _read_jsonl(tmp_path / "alerts.jsonl")
    assert len(alerts) == 1
    assert alerts[0]["level"] == "critical"
    assert "预算超限" in alerts[0]["title"]
    assert alerts[0]["details"]["dimension"] == dimension
    assert alerts[0]["details"]["mode"] == "shadow"
    assert alerts[0]["details"]["enforce"] is False
    audit = _read_jsonl(tmp_path / "beacon.log")
    assert any(e.get("action") == "alert" for e in audit)
    # 影子日志落盘且含三维归属
    entries = bg.read_shadow_log(tmp_path / "shadow.jsonl")
    assert len(entries) == 1
    for dim in ("goal", "team", "agent"):
        assert entries[0][dim]


def test_over_limit_100_percent_across_many_scenarios(tmp_path):
    cfg = _cfg(enforce=False, limit=1_000_000)
    cfg["limits"]["goal"].update({f"G-{i}": 100 for i in range(5)})
    breaker = FakeBreaker()
    for i, tokens in enumerate((101, 150, 500, 1000, 9999)):
        res = _meter(tmp_path, tokens, cfg=cfg, goal=f"G-{i}",
                     team="teamA", agent="beacon", circuit_breaker=breaker)
        assert res["entry"]["over_limit"] is True
        assert res["alerts"], f"scenario {i} over-limit produced no alert"
        assert res["tripped"] is False
    assert breaker.trip_calls == 0 and breaker.alert_calls == 0
    alerts = _read_jsonl(tmp_path / "alerts.jsonl")
    assert len(alerts) == 5


def test_cumulative_usage_crosses_threshold_then_over_limit(tmp_path):
    cfg = _cfg(enforce=False, limit=1_000_000, threshold=0.8,
               extra={"goal": {"G-C": 100}})
    breaker = FakeBreaker()
    # 40+50=90 → 达 80% 阈值触发 warning（一次）
    r1 = _meter(tmp_path, 40, cfg=cfg, goal="G-C", circuit_breaker=breaker)
    assert r1["action"] == "ok" and r1["alerts"] == []
    r2 = _meter(tmp_path, 50, cfg=cfg, goal="G-C", circuit_breaker=breaker)
    assert "goal" in r2["warning_dimensions"]
    assert r2["entry"]["over_limit"] is False
    alerts = _read_jsonl(tmp_path / "alerts.jsonl")
    assert len(alerts) == 1 and alerts[0]["level"] == "warning"
    # 再来 20 → 累计 110 超限 → critical
    r3 = _meter(tmp_path, 20, cfg=cfg, goal="G-C", circuit_breaker=breaker)
    assert "goal" in r3["over_dimensions"]
    assert r3["entry"]["over_limit"] is True
    alerts2 = _read_jsonl(tmp_path / "alerts.jsonl")
    assert len(alerts2) == 2 and alerts2[-1]["level"] == "critical"
    assert breaker.trip_calls == 0


def test_under_threshold_no_alert_no_trip(tmp_path):
    breaker = FakeBreaker()
    res = _meter(tmp_path, 50, circuit_breaker=breaker)
    assert res["action"] == "ok" and res["alerts"] == []
    assert res["entry"]["over_limit"] is False and res["tripped"] is False
    assert not (tmp_path / "alerts.jsonl").exists()
    assert breaker.trip_calls == 0


# -- enforce=true：硬顶必须熔断（V14 预留验证） --------------------------

def test_enforce_true_over_limit_trips_circuit_breaker(tmp_path):
    cfg = _cfg(enforce=True, limit=100)
    breaker = cb_mod.CircuitBreaker(
        state_path=tmp_path / "state" / "circuit_breaker.json",
        log_file=tmp_path / "beacon.log")
    assert breaker.is_open is False
    res = _meter(tmp_path, 150, cfg=cfg, circuit_breaker=breaker)
    assert res["entry"]["enforce"] is True
    assert res["entry"]["over_limit"] is True
    assert res["tripped"] is True
    assert res["action"] == "enforce_trip"
    assert breaker.is_open is True and breaker.allow_auto() is False
    state = json.loads((tmp_path / "state" / "circuit_breaker.json")
                       .read_text(encoding="utf-8"))
    assert state["open"] is True
    assert "预算超限" in state["trip_reason"]
    alerts = _read_jsonl(tmp_path / "alerts.jsonl")
    assert alerts and alerts[0]["level"] == "critical"
    assert alerts[0]["details"]["mode"] == "enforce"


def test_enforce_true_under_limit_does_not_trip(tmp_path):
    cfg = _cfg(enforce=True, limit=100)
    breaker = cb_mod.CircuitBreaker(
        state_path=tmp_path / "state" / "circuit_breaker.json",
        log_file=tmp_path / "beacon.log")
    res = _meter(tmp_path, 50, cfg=cfg, circuit_breaker=breaker)
    assert res["tripped"] is False and breaker.is_open is False


# -- 影子日志导出（三维归属） --------------------------------------------

def test_shadow_log_export_contains_three_dimensions(tmp_path):
    cfg = _cfg(enforce=False, limit=1000)
    breaker = FakeBreaker()
    _meter(tmp_path, 1200, cfg=cfg, goal="G-1", team="teamA",
           agent="beacon", circuit_breaker=breaker)
    _meter(tmp_path, 10, cfg=cfg, goal="G-2", team="teamB",
           agent="teleagent-win", circuit_breaker=breaker)
    out_jsonl = tmp_path / "export" / "shadow.jsonl"
    res = bg.export_shadow_log(tmp_path / "shadow.jsonl", out_jsonl)
    assert res["count"] == 2
    assert res["dimensions"]["goals"] == ["G-1", "G-2"]
    assert res["dimensions"]["teams"] == ["teamA", "teamB"]
    assert res["dimensions"]["agents"] == ["beacon", "teleagent-win"]
    for entry in res["entries"]:
        assert entry["goal"] and entry["team"] and entry["agent"]
    exported = _read_jsonl(out_jsonl)
    assert len(exported) == 2
    assert exported[0]["goal"] == "G-1" and exported[0]["team"] == "teamA"
    assert exported[0]["agent"] == "beacon"
    assert exported[0]["over_limit"] is True
    # JSON / CSV 导出同样可用
    out_json = tmp_path / "export" / "shadow.json"
    r2 = bg.export_shadow_log(tmp_path / "shadow.jsonl", out_json, fmt="json")
    assert r2["format"] == "json"
    assert len(json.loads(out_json.read_text(encoding="utf-8"))) == 2
    out_csv = tmp_path / "export" / "shadow.csv"
    r3 = bg.export_shadow_log(tmp_path / "shadow.jsonl", out_csv, fmt="csv")
    text = out_csv.read_text(encoding="utf-8")
    assert "goal,team,agent" in text.splitlines()[0]
    assert "G-1" in text and "teamA" in text and "beacon" in text
    assert r3["count"] == 2


def test_export_missing_shadow_log_returns_empty(tmp_path):
    res = bg.export_shadow_log(tmp_path / "none.jsonl")
    assert res["count"] == 0 and res["entries"] == []


# -- 真实夜跑成本列口径不变（V10 diff 为空） ----------------------------

PRICES = {"default": {"input_per_m": 2.0, "output_per_m": 8.0,
                      "cache_read_per_m": 0.2, "cache_write_per_m": 2.0}}


def _seed_night_ledger(path):
    ledger.bind_card(path, "T-0944", decompose_session_id="s-dec",
                     exec_session_id="s-exec")
    ledger.record_usage(path, "T-0944", {
        "turn_input_tokens": 1000, "turn_output_tokens": 500,
        "turn_cache_read_tokens": 300, "turn_cache_write_tokens": 40,
        "turn_model_seconds": 12.5, "turn_tool_seconds": 3.2},
        session_id="s-exec", agent="teleagent-win")
    ledger.record_frames(path, [{
        "session_id": "s-exec", "agent": "teleagent-win",
        "turn": {"input_tokens": 1000, "output_tokens": 500,
                 "cache_read_tokens": 300},
        "session": {"input_tokens": 1000, "output_tokens": 500,
                    "cache_read_tokens": 300, "output_speed": None}}])


def test_night_cost_column_nonempty_and_unchanged_with_budget_disabled(tmp_path):
    path = tmp_path / "ledger.jsonl"
    _seed_night_ledger(path)
    rows = cr.card_cost_rows(path, prices=PRICES)
    assert len(rows) == 1
    row = rows[0]
    assert row["card_id"] == "T-0944"
    assert row["cost"] is not None and row["cost"] > 0   # 成本列仍非空
    assert row["total_tokens"] == 1840
    text = cr.render_daily_with_cost(
        {"claimed": 1, "done": 1, "failed": 0}, rows,
        conclusions=["完成 T-0944"])
    assert "## 成本列" in text and "| T-0944 | teleagent-win |" in text
    assert "—" not in text.split("## 成本列")[1].split("\n")[3]


def test_budget_enabled_does_not_change_cost_columns(tmp_path):
    plain = tmp_path / "plain.jsonl"
    with_budget = tmp_path / "budget.jsonl"
    usage = {"turn_input_tokens": 1000, "turn_output_tokens": 500,
             "turn_cache_read_tokens": 300, "turn_cache_write_tokens": 40,
             "turn_model_seconds": 12.5, "turn_tool_seconds": 3.2}
    e1 = ledger.record_usage(plain, "T-1", usage, session_id="s-1",
                             agent="beacon")
    e2 = ledger.record_usage(
        with_budget, "T-1", usage, session_id="s-1", agent="beacon",
        goal_id="G-1", team="teamA", budget=_cfg(enforce=False, limit=100),
        budget_log=tmp_path / "shadow.jsonl")
    # 默认未启用 budget 的返回键集合与旧版一致（不新增包装字段）
    assert set(e1) == {"kind", "card_id", "session_id", "input_tokens",
                       "output_tokens", "cache_read_tokens",
                       "cache_write_tokens", "total_tokens",
                       "model_seconds", "tool_seconds", "agent"}
    assert "_budget" in e2 and "_budget" not in e1
    rows_plain = cr.card_cost_rows(plain, prices=PRICES)
    rows_budget = cr.card_cost_rows(with_budget, prices=PRICES)
    # 成本列完全相同（diff 为空）
    assert rows_plain == rows_budget
    assert rows_plain[0]["cost"] == rows_budget[0]["cost"]
    assert rows_plain[0]["total_tokens"] == rows_budget[0]["total_tokens"]
    # 预算影子日志已产生三维归属，且只告警不熔断
    entries = bg.read_shadow_log(tmp_path / "shadow.jsonl")
    assert len(entries) == 1
    assert entries[0]["goal"] == "G-1" and entries[0]["team"] == "teamA"
    assert entries[0]["agent"] == "beacon"
    assert entries[0]["tripped"] is False


def test_meter_and_gateway_ledger_integrate_budget(tmp_path):
    cfg = _cfg(enforce=False, limit=100)
    shadow = tmp_path / "shadow.jsonl"
    alerts = tmp_path / "alerts.jsonl"
    log = tmp_path / "beacon.log"
    # meter 入口
    frame = {"session_id": "s-1", "agent": "beacon",
             "turn": {"input_tokens": 80, "output_tokens": 30,
                      "cache_read_tokens": 5}}
    assert meter.usage_tokens(frame) == 115
    r = meter.meter_budget(frame, goal="G-M", team="teamA",
                           budget_config=cfg, budget_log=shadow,
                           alerts_path=alerts, log_file=log)
    assert r["entry"]["over_limit"] is True and r["tripped"] is False
    # ledger 入口（record_gateway_usage）
    response = {"model": "deepseek-chat",
                "usage": {"prompt_tokens": 120, "completion_tokens": 30,
                          "total_tokens": 150}}
    e = ledger.record_gateway_usage(
        tmp_path / "ledger.jsonl", "T-G", response, agent="beacon",
        goal_id="G-G", team="teamB", budget=cfg, budget_log=shadow,
        budget_now=None)
    assert e["_budget"]["action"] == "shadow_alert"
    assert e["input_tokens"] + e["output_tokens"] == 150
    entries = bg.read_shadow_log(shadow)
    assert len(entries) == 2
    assert entries[0]["goal"] == "G-M" and entries[0]["agent"] == "beacon"
    assert entries[1]["goal"] == "G-G" and entries[1]["team"] == "teamB"
    # 告警均落盘
    alerts_rows = _read_jsonl(alerts)
    assert len(alerts_rows) >= 2
    # 未传 budget 的 gateway 记账仍与旧版字段一致（无 _budget）
    e_plain = ledger.record_gateway_usage(
        tmp_path / "ledger2.jsonl", "T-P", response, agent="beacon")
    assert "_budget" not in e_plain and "team" not in e_plain


# -- 反证 ---------------------------------------------------------------

def _assert_over_limit_alert_invariant(res, alerts_path, shadow_log):
    """不变量：影子模式超限必须产生告警并落盘；否则断言失败。"""
    assert res["entry"]["over_limit"] is True
    assert res["tripped"] is False
    assert res["alerts"], "超限事件没有告警"
    rows = _read_jsonl(alerts_path)
    assert rows, "超限告警没有落盘到 alerts.jsonl"
    assert any("预算超限" in str(r.get("title", "")) for r in rows)
    entries = bg.read_shadow_log(shadow_log)
    assert entries and entries[-1]["alert_count"] >= 1


def test_reverse_proof_over_limit_without_alert_turns_red(tmp_path, monkeypatch):
    cfg = _cfg(enforce=False, limit=100)
    shadow = tmp_path / "shadow.jsonl"
    alerts = tmp_path / "alerts.jsonl"
    # 基线：正常实现满足不变量
    ok = _meter(tmp_path, 150, cfg=cfg, shadow_log=shadow,
                alerts_path=alerts)
    _assert_over_limit_alert_invariant(ok, alerts, shadow)
    # 破坏：故意让超限不告警（_emit_alert 变成空操作），不变量必须红
    shadow2 = tmp_path / "shadow2.jsonl"
    alerts2 = tmp_path / "alerts2.jsonl"
    monkeypatch.setattr(bg, "_emit_alert",
                        lambda *a, **k: {"alert": {}, "local_ok": True,
                                         "idempotency_key": "noop"})
    broken = _meter(tmp_path, 150, cfg=cfg, shadow_log=shadow2,
                    alerts_path=alerts2)
    with pytest.raises(AssertionError):
        _assert_over_limit_alert_invariant(broken, alerts2, shadow2)


def test_reverse_proof_enforce_true_must_trip_or_test_red(tmp_path, monkeypatch):
    cfg = _cfg(enforce=True, limit=100)

    def _assert_enforce_trip_invariant(res, breaker):
        assert res["entry"]["over_limit"] is True
        assert res["tripped"] is True, "enforce=true 超限未熔断"
        assert breaker.is_open is True, "熔断器未打开"

    # 基线：enforce=true 必须熔断
    b1 = cb_mod.CircuitBreaker(
        state_path=tmp_path / "s1" / "cb.json",
        log_file=tmp_path / "beacon.log")
    ok = _meter(tmp_path, 150, cfg=cfg, circuit_breaker=b1,
                shadow_log=tmp_path / "shadow1.jsonl",
                alerts_path=tmp_path / "alerts1.jsonl")
    _assert_enforce_trip_invariant(ok, b1)
    # 破坏：故意让熔断失效（_trip_breaker 空操作），不变量必须红
    monkeypatch.setattr(bg, "_trip_breaker", lambda *a, **k: False)
    b2 = cb_mod.CircuitBreaker(
        state_path=tmp_path / "s2" / "cb.json",
        log_file=tmp_path / "beacon.log")
    broken = _meter(tmp_path, 150, cfg=cfg, circuit_breaker=b2,
                    shadow_log=tmp_path / "shadow2.jsonl",
                    alerts_path=tmp_path / "alerts2.jsonl")
    with pytest.raises(AssertionError):
        _assert_enforce_trip_invariant(broken, b2)
