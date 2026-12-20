# -*- coding: utf-8 -*-
"""灯台 Beacon · 计量器/账本 tests（帧解析/聚合口径/卡片成本归属）。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import ledger  # noqa: E402
from beacon import meter  # noqa: E402


def _frame(sid="s-001", agent="teleagent-win", turn=None, session=None,
           flat=None):
    if flat is not None:
        return {"session_id": sid, "agent": agent, **flat}
    return {"session_id": sid, "agent": agent,
            "turn": turn or {}, "session": session or {}}


# -- 统计帧解析 -----------------------------------------------------------

def test_parse_frame_nested():
    frame = meter.parse_frame(_frame(
        turn={"input_tokens": 100, "output_tokens": 50,
              "cache_read_tokens": 200, "cache_write_tokens": 10,
              "model_seconds": 3.2, "tool_seconds": 1.1},
        session={"input_tokens": 1000, "output_tokens": 500,
                 "cache_read_tokens": 4000, "output_speed": 28.5}))
    assert frame["session_id"] == "s-001"
    assert frame["turn"]["input_tokens"] == 100
    assert frame["session"]["cache_read_tokens"] == 4000


def test_parse_frame_flat_layout():
    frame = meter.parse_frame(_frame(flat={
        "input_tokens": 120, "output_tokens": 30,
        "cache_read_tokens": 0, "cache_write_tokens": 5}))
    assert frame["turn"]["input_tokens"] == 120


def test_parse_frame_rejects_missing_session_id():
    with pytest.raises(meter.MeterError):
        meter.parse_frame({"agent": "a", "turn": {}})


def test_parse_frame_rejects_bad_json():
    with pytest.raises(meter.MeterError):
        meter.parse_frame("not-json")


def test_parse_frame_keeps_none_not_zero():
    """输出速度 null 不当 0：缺测就是缺测。"""
    frame = meter.parse_frame(_frame(
        session={"output_speed": None, "input_tokens": 10}))
    assert frame["session"]["output_speed"] is None


# -- 聚合口径 -----------------------------------------------------------

def test_aggregate_turns_sum_and_session_tail():
    """本轮增量求和 vs 累计桶取尾值（同源）。"""
    frames = [
        _frame(turn={"input_tokens": 100, "output_tokens": 40,
                     "cache_read_tokens": 100},
               session={"input_tokens": 500, "output_tokens": 200,
                        "cache_read_tokens": 700}),
        _frame(turn={"input_tokens": 80, "output_tokens": 60,
                     "cache_read_tokens": 300},
               session={"input_tokens": 900, "output_tokens": 400,
                        "cache_read_tokens": 1200}),
    ]
    result = meter.aggregate(frames)
    acc = result["sessions"]["s-001"]
    assert acc["frames"] == 2
    # 本轮口径：求和
    assert acc["turn_input_tokens"] == 180
    assert acc["turn_output_tokens"] == 100
    assert acc["turn_cache_read_tokens"] == 400
    # 累计口径：取尾值（同源）
    assert acc["session_input_tokens"] == 900
    assert acc["session_output_tokens"] == 400
    assert acc["session_cache_read_tokens"] == 1200


def test_aggregate_output_speed_null_stays_null():
    frames = [_frame(session={"output_speed": None,
                              "input_tokens": 5})]
    acc = meter.aggregate(frames)["sessions"]["s-001"]
    assert acc["output_speed"] is None


def test_aggregate_output_speed_last_non_null():
    frames = [
        _frame(session={"output_speed": None}),
        _frame(session={"output_speed": 30.5}),
        _frame(session={}),  # 后续帧缺测不覆盖
    ]
    acc = meter.aggregate(frames)["sessions"]["s-001"]
    assert acc["output_speed"] == 30.5


def test_aggregate_multiple_sessions():
    frames = [
        _frame(sid="s-001", agent="a", turn={"input_tokens": 10}),
        _frame(sid="s-002", agent="b", turn={"input_tokens": 20}),
        _frame(sid="s-001", agent="a", turn={"input_tokens": 5}),
    ]
    result = meter.aggregate(frames)
    assert result["sessions"]["s-001"]["turn_input_tokens"] == 15
    assert result["sessions"]["s-002"]["turn_input_tokens"] == 20
    assert result["totals"]["turn_input_tokens"] == 35
    assert result["totals"]["sessions"] == 2


# -- JSONL 帧读取 --------------------------------------------------------

def test_load_frames_jsonl(tmp_path):
    path = tmp_path / "frames.jsonl"
    lines = [json.dumps(_frame(sid=f"s-00{i}",
                               turn={"input_tokens": i * 10}))
             for i in (1, 2)]
    path.write_text("\n".join(lines), encoding="utf-8")
    frames = meter.load_frames(path)
    assert len(frames) == 2
    assert frames[1]["turn"]["input_tokens"] == 20


def test_load_frames_missing_returns_empty(tmp_path):
    assert meter.load_frames(tmp_path / "nope.jsonl") == []


# -- 账本落盘与卡片成本归属 -----------------------------------------------

def test_ledger_roundtrip_and_card_cost(tmp_path):
    ledger_path = tmp_path / "ledger.jsonl"
    # 三段映射：卡片 ↔ 会话 ↔ token 用量
    ledger.bind_card(ledger_path, "T-0944",
                     decompose_session_id="s-dec-001",
                     exec_session_id="s-exec-001")
    usage = {"turn_input_tokens": 1000, "turn_output_tokens": 500,
             "turn_cache_read_tokens": 300, "turn_cache_write_tokens": 40,
             "turn_model_seconds": 12.5, "turn_tool_seconds": 3.2}
    ledger.record_usage(ledger_path, "T-0944", usage,
                        session_id="s-exec-001")
    ledger.record_usage(ledger_path, "T-0944", usage)  # 第二段执行
    cost = ledger.card_cost(ledger_path, "T-0944")
    assert cost["decompose_session_id"] == "s-dec-001"
    assert cost["exec_session_id"] == "s-exec-001"
    assert cost["usage_rows"] == 2
    assert cost["input_tokens"] == 2000
    assert cost["output_tokens"] == 1000
    assert cost["model_seconds"] == 25.0


def test_card_cost_missing_card(tmp_path):
    ledger_path = tmp_path / "ledger.jsonl"
    with pytest.raises(ledger.LedgerError):
        ledger.card_cost(ledger_path, "T-9999")


def test_ledger_corrupt_line_raises(tmp_path):
    ledger_path = tmp_path / "ledger.jsonl"
    ledger_path.write_text("not-json\n", encoding="utf-8")
    with pytest.raises(ledger.LedgerError):
        ledger.read_entries(ledger_path)


# -- 按 agent 汇总 -------------------------------------------------------

def test_summarize_by_agent(tmp_path):
    ledger_path = tmp_path / "ledger.jsonl"
    frames = [
        _frame(sid="s-1", agent="a", turn={"input_tokens": 10,
                                            "output_tokens": 5}),
        _frame(sid="s-2", agent="b", turn={"input_tokens": 30}),
    ]
    ledger.record_frames(ledger_path, frames)
    summary = ledger.summarize_by_agent(ledger_path)
    assert summary["a"]["turn_input_tokens"] == 10
    assert summary["b"]["turn_input_tokens"] == 30
    assert "turn_output_tokens" in summary["a"]


def test_read_entries_empty_missing(tmp_path):
    assert ledger.read_entries(tmp_path / "nope.jsonl") == []
