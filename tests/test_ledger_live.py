# -*- coding: utf-8 -*-
"""T-1049 · 成本账本真接入 tests（真实网关 usage 形态 → 落账 → 晨报 → 周报）。

注入 8326 OpenAI 兼容网关真实形态响应（choices + usage.prompt_tokens/
completion_tokens/total_tokens，含 cached_tokens details），覆盖：
- meter.parse_usage / response_to_frame 采集；
- ledger.record_gateway_usage / bind_card 落 card_bind + card_usage；
- cost_report 单价表 / BEACON_PRICE_TABLE 覆盖 / 缺价标「—」；
- 晨报成本列非空、无数据时明确标「—」；
- agent ROI 周报聚合与 reports/weekly-<date>.md 落盘；
- summarize_by_agent 按真实账本汇总（frame + card_usage，不重复计）。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import cost_report as cr  # noqa: E402
from beacon import ledger  # noqa: E402
from beacon import meter  # noqa: E402

PRICES = {
    "default": {"input_per_m": 2.0, "output_per_m": 8.0,
                "cache_read_per_m": 0.2, "cache_write_per_m": 2.0},
    "buddy/hy4flash-free": {"input_per_m": 0.0, "output_per_m": 0.0,
                            "cache_read_per_m": 0.0,
                            "cache_write_per_m": 0.0},
}


def _gateway_response(prompt=1200, completion=300, cached=None,
                      model="deepseek-chat"):
    """8326 网关 /v1/chat/completions 真实响应形态。"""
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if cached is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    return {
        "id": "chatcmpl-live-001",
        "object": "chat.completion",
        "created": 1766000000,
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "[]"},
            "finish_reason": "stop",
        }],
        "usage": usage,
    }


# -- 真实 usage 采集 ------------------------------------------------------

def test_parse_usage_openai_real_shape():
    usage = meter.parse_usage(_gateway_response(1200, 300))
    assert usage["input_tokens"] == 1200
    assert usage["output_tokens"] == 300
    assert usage["total_tokens"] == 1500
    assert usage["cache_read_tokens"] is None
    assert usage["model"] == "deepseek-chat"


def test_parse_usage_subtracts_cached_from_prompt():
    """OpenAI prompt_tokens 含 cached 子集：input_tokens 扣缓存读，不重复计。"""
    usage = meter.parse_usage(_gateway_response(1000, 200, cached=600))
    assert usage["cache_read_tokens"] == 600
    assert usage["input_tokens"] == 400
    assert usage["output_tokens"] == 200
    assert usage["total_tokens"] == 1200


def test_parse_usage_rejects_missing_usage():
    with pytest.raises(meter.MeterError):
        meter.parse_usage({"choices": []})
    with pytest.raises(meter.MeterError):
        meter.parse_usage({"usage": {"foo": 1}})


def test_response_to_frame_real_shape():
    frame = meter.response_to_frame(_gateway_response(1200, 300),
                                    session_id="s-dec-live", agent="beacon")
    parsed = meter.parse_frame(frame)
    assert parsed["turn"]["input_tokens"] == 1200
    assert parsed["turn"]["output_tokens"] == 300
    assert parsed.get("model") == "deepseek-chat"
    agg = meter.aggregate([parsed])
    assert agg["totals"]["turn_input_tokens"] == 1200


# -- 真落账：card_bind + card_usage ---------------------------------------

def test_record_gateway_usage_lands_card_usage_and_bind(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger.bind_card(path, "T-1049", decompose_session_id="s-dec-live",
                     memory_id="mem-001", goal_id="G-0001", agent="beacon")
    entry = ledger.record_gateway_usage(
        path, "T-1049", _gateway_response(1200, 300),
        session_id="s-dec-live", agent="beacon",
        ts="2026-12-18T02:00:00+08:00")
    assert entry["kind"] == "card_usage"
    assert entry["input_tokens"] == 1200
    assert entry["output_tokens"] == 300
    assert entry["total_tokens"] == 1500
    assert entry["model"] == "deepseek-chat"
    assert entry["agent"] == "beacon"
    assert entry["source"] == "llm_gateway"
    entries = ledger.read_entries(path)
    assert [e["kind"] for e in entries] == ["card_bind", "card_usage"]
    cost = ledger.card_cost(path, "T-1049")
    assert cost["memory_id"] == "mem-001"
    assert cost["total_tokens"] == 1500
    assert cost["models"] == ["deepseek-chat"]
    assert cost["usage_rows"] == 1


def test_summarize_by_agent_real_card_usage_only(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger.record_gateway_usage(
        path, "T-1049", _gateway_response(1200, 300),
        session_id="s-dec-live", agent="beacon",
        ts="2026-12-18T02:00:00+08:00")
    ledger.bind_card(path, "T-1049", decompose_session_id="s-dec-live",
                     agent="beacon")
    summary = ledger.summarize_by_agent(path)
    row = summary["beacon"]
    assert row["turn_input_tokens"] == 1200
    assert row["turn_output_tokens"] == 300
    assert row["total_tokens"] == 1500
    assert row["cards_done"] == 1
    assert row["sessions"] == 1
    # deepseek-chat 默认价：1200*2 + 300*8 = 4800 / 1e6
    assert row["cost"] == pytest.approx(0.0048, abs=1e-6)
    assert row["roi_cards_per_yuan"] == pytest.approx(1 / 0.0048, rel=1e-3)


def test_summarize_by_agent_avoids_double_count_same_session(tmp_path):
    path = tmp_path / "ledger.jsonl"
    frame = meter.response_to_frame(_gateway_response(100, 50),
                                    session_id="s-same", agent="a")
    ledger.record_frames(path, [frame])
    # 同一 session 同时有 card_usage：不重复叠加
    ledger.record_gateway_usage(path, "T-1", _gateway_response(100, 50),
                                session_id="s-same", agent="a")
    row = ledger.summarize_by_agent(path)["a"]
    assert row["turn_input_tokens"] == 100
    assert row["turn_output_tokens"] == 50
    assert row["total_tokens"] == 150


# -- 单价表 / env 覆盖 / 缺价降级 ----------------------------------------

def test_price_table_env_override_and_missing_price_dash(monkeypatch):
    response = _gateway_response(1_000_000, 500_000,
                                 model="custom-model-x")
    # 无内置单价且 env 未配置 → 标 —（cost=None）
    monkeypatch.delenv("BEACON_PRICE_TABLE", raising=False)
    unpriced = cr.calculate_cost(response)
    assert unpriced["cost"] is None
    assert unpriced["priced"] is False
    assert cr._fmt_cost(unpriced["cost"]) == "—"

    # env 覆盖单价（JSON 内联）
    monkeypatch.setenv("BEACON_PRICE_TABLE", json.dumps({
        "custom-model-x": {"input_per_m": 1.0, "output_per_m": 4.0,
                           "cache_read_per_m": 0.1,
                           "cache_write_per_m": 1.0}}))
    priced = cr.calculate_cost(response)
    assert priced["priced"] is True
    assert priced["cost"] == pytest.approx(1.0 + 2.0, abs=1e-6)


def test_price_table_env_file_override(tmp_path, monkeypatch):
    price_file = tmp_path / "prices.json"
    price_file.write_text(json.dumps({
        "m-file": {"input_per_m": 0.5, "output_per_m": 2.0,
                   "cache_read_per_m": 0.05, "cache_write_per_m": 0.5}}),
        encoding="utf-8")
    monkeypatch.setenv("BEACON_PRICE_TABLE", str(price_file))
    cost = cr.calculate_cost({"input_tokens": 1_000_000, "model": "m-file"})
    assert cost["cost"] == pytest.approx(0.5)


def test_calculate_cost_does_not_guess_unknown_model():
    cost = cr.calculate_cost({"input_tokens": 1000, "model": "no-such-model"},
                             PRICES)
    assert cost["cost"] is None
    assert cost["priced"] is False


def test_calculate_cost_builtin_models():
    free = cr.calculate_cost({"input_tokens": 1000, "model":
                              "buddy/hy4flash-free"})
    assert free["cost"] == 0.0 and free["priced"] is True
    ds = cr.calculate_cost({"input_tokens": 1_000_000, "model":
                            "deepseek-chat"})
    assert ds["cost"] == pytest.approx(2.0)


# -- 晨报成本列 -----------------------------------------------------------

def test_daily_cost_column_non_empty_from_live_ledger(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger.bind_card(path, "T-1049", decompose_session_id="s-dec-live",
                     memory_id="mem-001", agent="beacon")
    ledger.record_gateway_usage(
        path, "T-1049", _gateway_response(1200, 300),
        session_id="s-dec-live", agent="beacon",
        ts="2026-12-18T02:00:00+08:00")
    out = cr.write_daily_with_cost(
        tmp_path / "reports" / "daily.md",
        {"claimed": 1, "done": 1, "failed": 0}, path,
        conclusions=["T-1049 已收口"])
    text = out.read_text(encoding="utf-8")
    assert "## 成本列" in text
    assert "本夜 token：1500 / 费用（元）：0.0048" in text
    assert "| T-1049 | beacon | 1200 | 300 |" in text
    assert "| **合计** |" in text
    assert "—（账本无数据）" not in text


def test_daily_cost_column_missing_data_marks_dash(tmp_path):
    text = cr.render_cost_section([])
    assert "（本夜无记账）" in text
    assert "本夜 token：— / 费用（元）：—" in text


def test_daily_cost_column_unpriced_model_marks_dash(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger.record_gateway_usage(
        path, "T-1", _gateway_response(100, 20, model="unknown-model"),
        session_id="s-1", agent="beacon",
        ts="2026-12-18T02:00:00+08:00")
    rows = cr.card_cost_rows(path)
    assert rows[0]["cost"] is None
    text = cr.render_cost_section(rows)
    assert "| — |" in text
    assert "本夜 token：120 / 费用（元）：—" in text
    assert "缺单价" in text


# -- agent ROI 周报 -------------------------------------------------------

def test_weekly_roi_from_live_ledger_and_write_file(tmp_path):
    now = datetime(2026, 12, 18, 12, 0, 0)
    ts = (now - timedelta(hours=3)).isoformat(timespec="seconds")
    path = tmp_path / "ledger.jsonl"
    ledger.bind_card(path, "T-1049", decompose_session_id="s-dec",
                     agent="beacon", ts=ts)
    ledger.record_gateway_usage(
        path, "T-1049", _gateway_response(1_000_000, 500_000,
                                          model="deepseek-chat"),
        session_id="s-dec", agent="beacon", ts=ts)
    ledger.record_gateway_usage(
        path, "T-1050", _gateway_response(200_000, 100_000,
                                          model="deepseek-chat"),
        session_id="s-dec2", agent="beacon", ts=ts)
    table = cr.weekly_roi(path, prices=PRICES, now=now)
    row = table["beacon"]
    assert row["cards_done"] == 2
    assert row["sessions"] == 2
    assert row["input_tokens"] == 1_200_000
    assert row["output_tokens"] == 600_000
    assert row["total_tokens"] == 1_800_000
    # (1.2M*2 + 0.6M*8) / 1e6 = 2.4 + 4.8 = 7.2 元
    assert row["cost"] == pytest.approx(7.2, abs=1e-6)
    assert row["roi_cards_per_yuan"] == pytest.approx(2 / 7.2, rel=1e-4)
    assert row["cost_per_card"] == pytest.approx(3.6, rel=1e-4)

    out = cr.write_weekly_report(tmp_path / "reports", path,
                                 prices=PRICES, now=now)
    assert out.name == "weekly-2026-12-18.md"
    text = out.read_text(encoding="utf-8")
    assert "# Agent ROI 周报" in text
    assert "| beacon | 2 | 2 | 1200000 | 600000 |" in text
    assert "不作为考核唯一指标" in text


def test_weekly_roi_unknown_model_dash(tmp_path):
    now = datetime(2026, 12, 18, 12, 0, 0)
    ts = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    path = tmp_path / "ledger.jsonl"
    ledger.record_gateway_usage(
        path, "T-9", _gateway_response(1000, 200, model="mystery-model"),
        session_id="s-9", agent="beacon", ts=ts)
    table = cr.weekly_roi(path, prices=PRICES, now=now)
    row = table["beacon"]
    assert row["cost"] is None
    assert row["roi_cards_per_yuan"] is None
    assert row["cost_per_card"] is None
    text = cr.render_weekly(table)
    line = [l for l in text.splitlines() if l.startswith("| beacon ")][0]
    assert "| — | — | — |" in line


def test_weekly_roi_mixed_frames_and_card_usage_not_double_counted(tmp_path):
    now = datetime(2026, 12, 18, 12, 0, 0)
    ts = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    path = tmp_path / "ledger.jsonl"
    frame = meter.response_to_frame(_gateway_response(100, 40),
                                    session_id="s-mixed", agent="agent-m")
    ledger.append_entry(path, {"kind": "frame", "agent": "agent-m",
                               "session_id": "s-mixed", "raw": frame,
                               "ts": ts})
    ledger.record_gateway_usage(path, "T-1", _gateway_response(100, 40),
                                session_id="s-mixed", agent="agent-m", ts=ts)
    ledger.record_gateway_usage(path, "T-2", _gateway_response(50, 10),
                                session_id="s-extra", agent="agent-m", ts=ts)
    row = cr.weekly_roi(path, prices=PRICES, now=now)["agent-m"]
    assert row["input_tokens"] == 150
    assert row["output_tokens"] == 50
    assert row["sessions"] == 2
    assert row["cards_done"] == 2
    assert "agent-m" in cr.render_weekly(cr.weekly_roi(path, prices=PRICES,
                                                      now=now))