# -*- coding: utf-8 -*-
"""灯台 Beacon · 成本报表 tests（晨报成本列 + agent ROI 周报口径）。"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import cost_report as cr  # noqa: E402
from beacon import ledger  # noqa: E402

PRICES = {"default": {"input_per_m": 2.0, "output_per_m": 8.0,
                      "cache_read_per_m": 0.2, "cache_write_per_m": 2.0}}


def _frame(sid="s-1", agent="teleagent-win", turn=None, session=None):
    return {"session_id": sid, "agent": agent,
            "turn": turn or {}, "session": session or {}}


# -- 成本计算 -----------------------------------------------------------

def test_calculate_cost_prices_and_totals():
    usage = {"input_tokens": 1_000_000, "output_tokens": 500_000,
             "cache_read_tokens": 2_000_000, "cache_write_tokens": 100_000}
    cost = cr.calculate_cost(usage, PRICES)
    # 2 + 4 + 0.4 + 0.2 = 6.6 元
    assert cost["total_tokens"] == 3_600_000
    assert cost["cost"] == pytest.approx(6.6)
    assert cost["input_tokens"] == 1_000_000


def test_calculate_cost_accepts_meter_turn_keys():
    usage = {"turn_input_tokens": 1000, "turn_output_tokens": 500,
             "turn_cache_read_tokens": 200, "turn_cache_write_tokens": 0,
             "turn_model_seconds": 3.0, "turn_tool_seconds": 1.0}
    cost = cr.calculate_cost(usage, PRICES)
    expected = (1000 * 2 + 500 * 8 + 200 * 0.2) / 1_000_000
    assert cost["cost"] == pytest.approx(expected, abs=1e-6)
    assert cost["model_seconds"] == 3.0


def test_calculate_cost_output_speed_null_not_zero():
    cost = cr.calculate_cost({"input_tokens": 10, "output_speed": None},
                             PRICES)
    assert cost["output_speed"] is None


def test_resolve_prices_flat_and_nested():
    flat = {"input_per_m": 1, "output_per_m": 2,
            "cache_read_per_m": 0.1, "cache_write_per_m": 1}
    assert cr.resolve_prices(flat)["output_per_m"] == 2.0
    assert cr.resolve_prices(PRICES)["input_per_m"] == 2.0
    assert cr.resolve_prices(None)["input_per_m"] == \
        cr.DEFAULT_PRICE_TABLE["default"]["input_per_m"]


def test_resolve_prices_rejects_bad_table():
    with pytest.raises(cr.CostReportError):
        cr.resolve_prices({"foo": "bar"})


# -- 缓存命中率：累计桶同源，缺测 None ------------------------------------

def test_cache_hit_rate_from_same_session_bucket():
    # 缓存读与输入都来自 session 累计桶：1200 / (900 + 1200)
    assert cr.cache_hit_rate({"session_input_tokens": 900,
                              "session_cache_read_tokens": 1200}) == \
        round(1200 / 2100, 4)


def test_cache_hit_rate_missing_is_none_not_zero():
    assert cr.cache_hit_rate({}) is None
    assert cr.cache_hit_rate({"session_input_tokens": 0,
                              "session_cache_read_tokens": 0}) is None


# -- 晨报成本列 ---------------------------------------------------------

def _seed_ledger(path):
    ledger.bind_card(path, "T-0944", decompose_session_id="s-dec",
                     exec_session_id="s-exec")
    ledger.record_usage(path, "T-0944", {
        "turn_input_tokens": 1000, "turn_output_tokens": 500,
        "turn_cache_read_tokens": 300, "turn_cache_write_tokens": 40,
        "turn_model_seconds": 12.5, "turn_tool_seconds": 3.2},
        session_id="s-exec")
    ledger.record_frames(path, [
        _frame(sid="s-exec", agent="teleagent-win",
               turn={"input_tokens": 1000, "output_tokens": 500,
                     "cache_read_tokens": 300},
               session={"input_tokens": 1000, "output_tokens": 500,
                        "cache_read_tokens": 300, "output_speed": None}),
    ])


def test_card_cost_rows_joins_agent_and_hit_rate(tmp_path):
    path = tmp_path / "ledger.jsonl"
    _seed_ledger(path)
    rows = cr.card_cost_rows(path, prices=PRICES)
    assert len(rows) == 1
    row = rows[0]
    assert row["card_id"] == "T-0944"
    assert row["agent"] == "teleagent-win"
    assert row["input_tokens"] == 1000
    assert row["total_tokens"] == 1840
    assert row["cache_hit_rate"] == round(300 / 1300, 4)
    assert row["output_speed"] is None


def test_card_cost_rows_no_speed_yields_none_not_zero(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger.record_usage(path, "T-0945",
                        {"turn_input_tokens": 10, "turn_output_tokens": 5})
    rows = cr.card_cost_rows(path)
    assert rows[0]["agent"] == "?"
    assert rows[0]["cache_hit_rate"] is None
    assert rows[0]["output_speed"] is None


def test_render_cost_section_table_and_placeholders(tmp_path):
    path = tmp_path / "ledger.jsonl"
    _seed_ledger(path)
    rows = cr.card_cost_rows(path, prices=PRICES)
    text = cr.render_cost_section(rows)
    assert "## 成本列" in text
    assert "| T-0944 | teleagent-win |" in text
    assert "| **合计** |" in text
    assert "费用（元）" in text


def test_render_cost_section_empty():
    text = cr.render_cost_section([])
    assert "（本夜无记账）" in text


def test_render_daily_with_cost_keeps_headline_and_cost(tmp_path):
    path = tmp_path / "ledger.jsonl"
    _seed_ledger(path)
    rows = cr.card_cost_rows(path, prices=PRICES)
    text = cr.render_daily_with_cost(
        {"claimed": 5, "done": 5, "failed": 0}, rows,
        conclusions=["T-0944 已收口"], suggestions=["观察成本趋势"])
    assert "领 5 卡、完 5 张、失败 0 张" in text
    assert "## 结论摘要" in text
    assert "## 成本列" in text
    assert "T-0944" in text


def test_write_daily_with_cost_creates_file(tmp_path, monkeypatch):
    path = tmp_path / "ledger.jsonl"
    _seed_ledger(path)
    out = cr.write_daily_with_cost(
        tmp_path / "reports" / "daily.md",
        {"claimed": 1, "done": 1, "failed": 0}, path,
        conclusions=["完成 T-0944"])
    assert out.exists()
    text = out.read_text(encoding="utf-8")
    assert "成本列" in text and "T-0944" in text


# -- agent ROI 周报 -----------------------------------------------------

def _seed_weekly(path, now):
    ts = (now - timedelta(hours=2)).isoformat(timespec="seconds")
    old = (now - timedelta(days=30)).isoformat(timespec="seconds")
    frames_a = [
        _frame(sid="s-a1", agent="agent-a",
               turn={"input_tokens": 100, "output_tokens": 50,
                     "cache_read_tokens": 200, "cache_write_tokens": 10,
                     "model_seconds": 5.0, "tool_seconds": 5.0},
               session={"input_tokens": 400, "output_tokens": 200,
                        "cache_read_tokens": 600, "output_speed": 20.0}),
        _frame(sid="s-a1", agent="agent-a",
               turn={"input_tokens": 100, "output_tokens": 50,
                     "cache_read_tokens": 200, "cache_write_tokens": 10,
                     "model_seconds": 5.0, "tool_seconds": 5.0},
               session={"input_tokens": 800, "output_tokens": 400,
                        "cache_read_tokens": 1200, "output_speed": 30.0}),
    ]
    frames_b = [
        _frame(sid="s-b1", agent="agent-b",
               turn={"input_tokens": 50, "output_tokens": 10,
                     "cache_read_tokens": 0, "cache_write_tokens": 0,
                     "model_seconds": 2.0, "tool_seconds": 0.0},
               session={"input_tokens": 50, "output_tokens": 10,
                        "cache_read_tokens": 0, "output_speed": None}),
    ]
    for frame in frames_a + frames_b:
        ledger.append_entry(path, {"kind": "frame", "agent": frame["agent"],
                                   "session_id": frame["session_id"],
                                   "raw": frame, "ts": ts})
    # agent-a 完成两张卡，agent-b 完成一张卡
    ledger.append_entry(path, {"kind": "card_bind", "card_id": "T-1",
                               "exec_session_id": "s-a1", "ts": ts})
    ledger.append_entry(path, {"kind": "card_bind", "card_id": "T-2",
                               "exec_session_id": "s-a1", "ts": ts})
    ledger.append_entry(path, {"kind": "card_bind", "card_id": "T-3",
                               "exec_session_id": "s-b1", "ts": ts})
    # 窗口外的旧帧不应计入
    ledger.append_entry(path, {
        "kind": "frame", "agent": "agent-a", "session_id": "s-old",
        "raw": _frame(sid="s-old", agent="agent-a",
                      turn={"input_tokens": 999999}),
        "ts": old})


def test_weekly_roi_per_agent_throughput_and_roi(tmp_path):
    now = datetime(2026, 12, 17, 12, 0, 0)
    path = tmp_path / "ledger.jsonl"
    _seed_weekly(path, now)
    table = cr.weekly_roi(path, prices=PRICES, now=now)
    a = table["agent-a"]
    # 本轮增量求和：input 200, output 100, cache_read 400
    assert a["input_tokens"] == 200
    assert a["output_tokens"] == 100
    assert a["cache_read_tokens"] == 400
    assert a["sessions"] == 1
    assert a["frames"] == 2
    assert a["cards_done"] == 2
    assert a["model_seconds"] == 10.0
    # 窗口外 old 帧不计入
    assert a["input_tokens"] != 999999 + 200
    # 累计桶同源：1200 / (800 + 1200)
    assert a["cache_hit_rate"] == round(1200 / 2000, 4)
    # 输出速度按会话取最后非空值（缺测不当 0）
    assert a["output_speed"] == 30.0
    expected_cost = (200 * 2 + 100 * 8 + 400 * 0.2 + 20 * 2) / 1_000_000
    assert a["cost"] == pytest.approx(expected_cost, abs=1e-6)
    assert a["roi_cards_per_yuan"] == pytest.approx(
        2 / expected_cost, rel=1e-3)
    assert a["cost_per_card"] == pytest.approx(expected_cost / 2, rel=1e-3)

    b = table["agent-b"]
    # 输出速度 null 不当 0
    assert b["output_speed"] is None
    assert b["cards_done"] == 1
    # 缓存读 0 且输入非 0 → 命中率 0.0（有分母才是 0，不是缺测）
    assert b["cache_hit_rate"] == 0.0


def test_weekly_roi_window_filter(tmp_path):
    now = datetime(2026, 12, 17, 12, 0, 0)
    path = tmp_path / "ledger.jsonl"
    ledger.append_entry(path, {
        "kind": "frame", "agent": "agent-x", "session_id": "s-x",
        "raw": _frame(sid="s-x", agent="agent-x",
                      turn={"input_tokens": 10}),
        "ts": (now - timedelta(days=30)).isoformat()})
    table = cr.weekly_roi(path, now=now, window_days=7)
    assert table == {}


def test_weekly_roi_empty_ledger(tmp_path):
    assert cr.weekly_roi(tmp_path / "nope.jsonl") == {}


def test_render_weekly_table_and_dash_for_null(tmp_path):
    now = datetime(2026, 12, 17, 12, 0, 0)
    path = tmp_path / "ledger.jsonl"
    _seed_weekly(path, now)
    table = cr.weekly_roi(path, prices=PRICES, now=now)
    text = cr.render_weekly(table)
    assert "# Agent ROI 周报" in text
    assert "| agent-a | 2 |" in text
    assert "每元卡数(ROI)" in text
    # agent-b output_speed None 显示「—」不是 0
    b_line = [l for l in text.splitlines() if l.startswith("| agent-b ")][0]
    assert "| — |" in b_line


def test_render_weekly_empty():
    assert "（窗口内无记账）" in cr.render_weekly({})