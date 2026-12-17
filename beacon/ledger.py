# -*- coding: utf-8 -*-
"""灯台 Beacon · 账本（JSONL 落盘 + 卡片成本归属）。

每张 hive 卡三段映射：卡片 id ↔ 分解/执行会话 id ↔ token 用量。
成本数据是记账不是考核唯一指标（口径见任务卡「不要做什么」）。
"""
from __future__ import annotations

import json
from pathlib import Path

from . import meter as meter_mod


class LedgerError(ValueError):
    """账本读写失败。"""


# ---------------------------------------------------------------------------
# 账本落盘（JSONL：一行一条记账）
# ---------------------------------------------------------------------------

def append_entry(ledger_path: str | Path, entry: dict) -> dict:
    """追加一条记账（JSONL）。返回写入的 entry（补 ts 由调用方给）。"""
    ledger_path = Path(ledger_path)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_entries(ledger_path: str | Path) -> list[dict]:
    """读全部记账行。"""
    ledger_path = Path(ledger_path)
    if not ledger_path.exists():
        return []
    entries = []
    for line in ledger_path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise LedgerError(f"账本行损坏：{line[:80]}（{exc}）") from exc
    return entries


# ---------------------------------------------------------------------------
# 卡片成本归属：卡片 id ↔ 分解/执行会话 id ↔ token 用量
# ---------------------------------------------------------------------------

def bind_card(ledger_path: str | Path, card_id: str,
              decompose_session_id: str = "",
              exec_session_id: str = "") -> dict:
    """登记卡片与会话的绑定（三段映射第一段）。"""
    entry = {
        "kind": "card_bind", "card_id": card_id,
        "decompose_session_id": decompose_session_id,
        "exec_session_id": exec_session_id,
    }
    return append_entry(ledger_path, entry)


def record_usage(ledger_path: str | Path, card_id: str,
                 usage: dict, session_id: str = "") -> dict:
    """登记卡片 token 用量（三段映射第三段；usage 来自 meter.aggregate）。"""
    entry = {
        "kind": "card_usage", "card_id": card_id,
        "session_id": session_id,
        "input_tokens": int(usage.get("turn_input_tokens", 0) or 0),
        "output_tokens": int(usage.get("turn_output_tokens", 0) or 0),
        "cache_read_tokens": int(usage.get("turn_cache_read_tokens", 0) or 0),
        "cache_write_tokens": int(usage.get("turn_cache_write_tokens", 0)
                                  or 0),
        "model_seconds": round(float(usage.get("turn_model_seconds", 0) or 0), 3),
        "tool_seconds": round(float(usage.get("turn_tool_seconds", 0) or 0), 3),
    }
    return append_entry(ledger_path, entry)


def card_cost(ledger_path: str | Path, card_id: str) -> dict:
    """卡片成本归属：读回该卡三段映射与 token 汇总。"""
    bind = {}
    usage_rows = []
    for entry in read_entries(ledger_path):
        if entry.get("card_id") != card_id:
            continue
        if entry.get("kind") == "card_bind":
            bind = entry
        elif entry.get("kind") == "card_usage":
            usage_rows.append(entry)
    if not bind and not usage_rows:
        raise LedgerError(f"卡片无记账：{card_id}")
    totals = {
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0,
        "model_seconds": 0.0, "tool_seconds": 0.0,
    }
    for row in usage_rows:
        for key in totals:
            totals[key] += row.get(key, 0) or 0
    return {
        "card_id": card_id,
        "decompose_session_id": bind.get("decompose_session_id", ""),
        "exec_session_id": bind.get("exec_session_id", ""),
        "usage_rows": len(usage_rows),
        **{k: (round(v, 3) if isinstance(v, float) else v)
           for k, v in totals.items()},
    }


def summarize_by_agent(ledger_path: str | Path) -> dict[str, dict]:
    """按 agent 汇总记账（ROI 周报口径由 T-0949 消费）。"""
    frames_by_agent: dict[str, list] = {}
    for entry in read_entries(ledger_path):
        if entry.get("kind") == "frame":
            frames_by_agent.setdefault(entry.get("agent", "?"), []).append(
                meter_mod.parse_frame(entry.get("raw") or {}))
    summary = {}
    for agent, frames in frames_by_agent.items():
        agg = meter_mod.aggregate(frames)
        summary[agent] = agg["totals"]
    return summary


def record_frames(ledger_path: str | Path, frames: list[dict]) -> int:
    """把统计帧原样落账本（kind=frame，供按 agent 汇总）。"""
    count = 0
    for frame in frames:
        append_entry(ledger_path, {"kind": "frame",
                                   "agent": frame.get("agent", "?"),
                                   "session_id": frame.get("session_id", ""),
                                   "raw": frame})
        count += 1
    return count
