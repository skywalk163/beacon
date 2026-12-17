# -*- coding: utf-8 -*-
"""灯台 Beacon · 成本报表（P1-2）：晨报成本列 + agent ROI 周报。

口径与 lightharness 一致（只聚合，不改计量口径）：
- 本轮（turn）增量求和 vs 累计（session）桶取尾值（同源）；
- 输出速度 null 不当 0（缺测保留 None，展示为「—」）；
- 累计缓存命中与累计 tok 同源（都取 session 累计桶）。

费用按「元 / 百万 token」单价表换算；单价表可注入（默认见 DEFAULT_PRICE_TABLE）。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from . import ledger as ledger_mod
from . import meter as meter_mod
from . import report as report_mod

# 默认单价表（元 / 百万 token）；实际部署可按模型覆盖后传入。
DEFAULT_PRICE_TABLE: dict = {
    "default": {
        "input_per_m": 2.0,
        "output_per_m": 8.0,
        "cache_read_per_m": 0.2,
        "cache_write_per_m": 2.0,
    },
}

_TOKEN_ALIASES = {
    "input_tokens": ("input_tokens", "turn_input_tokens"),
    "output_tokens": ("output_tokens", "turn_output_tokens"),
    "cache_read_tokens": ("cache_read_tokens", "turn_cache_read_tokens"),
    "cache_write_tokens": ("cache_write_tokens", "turn_cache_write_tokens"),
}


class CostReportError(ValueError):
    """成本报表计算失败（单价表非法等）。"""


# ---------------------------------------------------------------------------
# 单价表与成本计算
# ---------------------------------------------------------------------------

def resolve_prices(prices: dict | None = None) -> dict:
    """归一化单价表：支持 None / 嵌套 {model: {...}} / 扁平 {...}。"""
    if prices is None:
        return dict(DEFAULT_PRICE_TABLE["default"])
    if not isinstance(prices, dict):
        raise CostReportError("单价表必须是 dict")
    if "input_per_m" in prices:
        row = prices
    elif "default" in prices:
        row = prices["default"]
    elif prices and all(isinstance(v, dict) for v in prices.values()):
        row = next(iter(prices.values()))
    else:
        raise CostReportError("单价表缺 input_per_m / default")
    out = {}
    for key in ("input_per_m", "output_per_m",
                "cache_read_per_m", "cache_write_per_m"):
        try:
            out[key] = float(row.get(key, 0) or 0)
        except (TypeError, ValueError) as exc:
            raise CostReportError(f"单价 {key} 非法：{row.get(key)!r}") from exc
    return out


def _pick(usage: dict, key: str) -> float:
    """usage 里取 token 数：兼容卡片账本键名与 meter 聚合键名。"""
    for alias in _TOKEN_ALIASES[key]:
        if alias in usage and usage[alias] is not None:
            return float(usage[alias] or 0)
    return 0.0


def calculate_cost(usage: dict, prices: dict | None = None) -> dict:
    """按单价表计算一份用量的 token 合计与费用（元）。"""
    unit = resolve_prices(prices)
    tokens = {key: _pick(usage, key) for key in _TOKEN_ALIASES}
    total_tokens = sum(tokens.values())
    cost = (
        tokens["input_tokens"] * unit["input_per_m"]
        + tokens["output_tokens"] * unit["output_per_m"]
        + tokens["cache_read_tokens"] * unit["cache_read_per_m"]
        + tokens["cache_write_tokens"] * unit["cache_write_per_m"]
    ) / 1_000_000.0
    return {
        "input_tokens": int(tokens["input_tokens"]),
        "output_tokens": int(tokens["output_tokens"]),
        "cache_read_tokens": int(tokens["cache_read_tokens"]),
        "cache_write_tokens": int(tokens["cache_write_tokens"]),
        "total_tokens": int(total_tokens),
        "cost": round(cost, 6),
        "model_seconds": round(float(usage.get(
            "model_seconds", usage.get("turn_model_seconds", 0)) or 0), 3),
        "tool_seconds": round(float(usage.get(
            "tool_seconds", usage.get("turn_tool_seconds", 0)) or 0), 3),
        # 输出速度缺测保持 None，不当 0
        "output_speed": usage.get("output_speed"),
    }


def cache_hit_rate(cumulative: dict) -> float | None:
    """累计缓存命中率：只用同一 session 累计桶（缓存读 / (输入+缓存读)）。

    缺测（分母为 0 或字段缺失）返回 None，不当 0。
    """
    cache_read = cumulative.get("session_cache_read_tokens")
    if cache_read is None:
        cache_read = cumulative.get("cache_read_tokens")
    input_tokens = cumulative.get("session_input_tokens")
    if input_tokens is None:
        input_tokens = cumulative.get("input_tokens")
    if cache_read is None and input_tokens is None:
        return None
    cache_read = float(cache_read or 0)
    input_tokens = float(input_tokens or 0)
    denom = input_tokens + cache_read
    if denom <= 0:
        return None
    return round(cache_read / denom, 4)


# ---------------------------------------------------------------------------
# 晨报成本列（按卡片）
# ---------------------------------------------------------------------------

def _agent_by_session(entries: list[dict]) -> dict[str, str]:
    """session_id → agent（从账本 frame 记账里取）。"""
    mapping: dict[str, str] = {}
    for entry in entries:
        if entry.get("kind") != "frame":
            continue
        sid = entry.get("session_id") or (entry.get("raw") or {}).get(
            "session_id", "")
        agent = entry.get("agent") or (entry.get("raw") or {}).get("agent", "")
        if sid and agent and agent != "?":
            mapping[str(sid)] = str(agent)
    return mapping


def card_cost_rows(ledger_path: str | Path,
                   prices: dict | None = None) -> list[dict]:
    """读账本产出晨报成本列：每张卡的 token / 费用 / 缓存命中率。"""
    entries = ledger_mod.read_entries(ledger_path)
    session_agent = _agent_by_session(entries)
    card_sessions: dict[str, set[str]] = {}
    card_ids: list[str] = []
    for entry in entries:
        if entry.get("kind") == "card_usage":
            cid = str(entry.get("card_id", ""))
            if cid:
                if cid not in card_ids:
                    card_ids.append(cid)
                sid = str(entry.get("session_id", "") or "")
                if sid:
                    card_sessions.setdefault(cid, set()).add(sid)
        elif entry.get("kind") == "card_bind":
            cid = str(entry.get("card_id", ""))
            if cid and cid not in card_ids:
                card_ids.append(cid)
            for key in ("exec_session_id", "decompose_session_id"):
                sid = str(entry.get(key, "") or "")
                if sid:
                    card_sessions.setdefault(cid, set()).add(sid)

    frames_by_session: dict[str, list[dict]] = {}
    for entry in entries:
        if entry.get("kind") == "frame":
            raw = entry.get("raw") or {}
            try:
                frame = meter_mod.parse_frame(raw)
            except meter_mod.MeterError:
                continue
            frames_by_session.setdefault(frame["session_id"], []).append(frame)

    rows = []
    for cid in sorted(card_ids):
        cost = ledger_mod.card_cost(ledger_path, cid)
        agent = "?"
        hit_rate = None
        for sid in sorted(card_sessions.get(cid, ())):
            if sid in session_agent:
                agent = session_agent[sid]
                break
        # 命中率：卡片关联会话的累计桶（同源），没有就留 None（不当 0）
        related_frames = []
        for sid in sorted(card_sessions.get(cid, ())):
            related_frames.extend(frames_by_session.get(sid, []))
        if related_frames:
            agg = meter_mod.aggregate(related_frames)
            for acc in agg["sessions"].values():
                hit_rate = cache_hit_rate(acc)
                if hit_rate is not None:
                    break
        usage_cost = calculate_cost(cost, prices)
        rows.append({
            "card_id": cid,
            "agent": agent,
            **usage_cost,
            "cache_hit_rate": hit_rate,
            "usage_rows": cost.get("usage_rows", 0),
        })
    return rows


def render_cost_section(rows: list[dict], prices: dict | None = None) -> str:
    """渲染晨报「成本列」段落（Markdown 表格 + 合计行）。"""
    lines = ["## 成本列", ""]
    if not rows:
        lines.append("（本夜无记账）")
        return "\n".join(lines) + "\n"
    lines.append("| 卡片 | agent | 输入 tok | 输出 tok | 缓存读 tok | "
                 "缓存写 tok | 合计 tok | 费用（元） | 缓存命中率 |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    totals = {"input_tokens": 0, "output_tokens": 0,
              "cache_read_tokens": 0, "cache_write_tokens": 0,
              "total_tokens": 0, "cost": 0.0}
    for row in rows:
        hit = row.get("cache_hit_rate")
        hit_text = "—" if hit is None else f"{hit:.1%}"
        lines.append(
            f"| {row['card_id']} | {row.get('agent', '?')} | "
            f"{row['input_tokens']} | {row['output_tokens']} | "
            f"{row['cache_read_tokens']} | {row['cache_write_tokens']} | "
            f"{row['total_tokens']} | {row['cost']:.4f} | {hit_text} |")
        for key in totals:
            totals[key] += row.get(key, 0) or 0
    lines.append(
        f"| **合计** | — | {int(totals['input_tokens'])} | "
        f"{int(totals['output_tokens'])} | "
        f"{int(totals['cache_read_tokens'])} | "
        f"{int(totals['cache_write_tokens'])} | "
        f"{int(totals['total_tokens'])} | {totals['cost']:.4f} | — |")
    return "\n".join(lines) + "\n"


def render_daily_with_cost(stats: dict, rows: list[dict],
                           conclusions: list[str] | None = None,
                           suggestions: list[str] | None = None,
                           prices: dict | None = None) -> str:
    """晨报正文 = P0 日报 + 成本列（本夜 token / 费用）。"""
    base = report_mod.render_daily(stats, conclusions or [],
                                  suggestions or [])
    return base + "\n" + render_cost_section(rows, prices=prices)


def write_daily_with_cost(report_path: str | Path, stats: dict,
                          ledger_path: str | Path,
                          conclusions: list[str] | None = None,
                          suggestions: list[str] | None = None,
                          prices: dict | None = None) -> Path:
    """带成本列的晨报落盘（文件通道，与 P0 日报同口径）。"""
    rows = card_cost_rows(ledger_path, prices=prices)
    text = render_daily_with_cost(stats, rows, conclusions=conclusions,
                                  suggestions=suggestions, prices=prices)
    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(text, encoding="utf-8")
    from . import log as log_mod
    log_mod.audit("beacon.log", "report.daily_cost", path=str(report_path),
                  cards=len(rows), cost=round(sum(r["cost"] for r in rows), 6))
    return report_path


# ---------------------------------------------------------------------------
# agent ROI 周报
# ---------------------------------------------------------------------------

def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed


def _entry_in_window(entry: dict, now: datetime, window_days: int) -> bool:
    """按记账 ts 过滤；无 ts 的历史记账视为窗口内（向后兼容）。"""
    ts = _parse_ts(entry.get("ts"))
    if ts is None:
        return True
    start = now - timedelta(days=window_days)
    return start <= ts <= now


def _mean_speed(sessions: dict) -> float | None:
    """输出速度：只平均非空值；全缺测返回 None（不当 0）。"""
    values = [acc.get("output_speed") for acc in sessions.values()
              if acc.get("output_speed") is not None]
    if not values:
        return None
    return round(sum(float(v) for v in values) / len(values), 3)


def weekly_roi(ledger_path: str | Path, prices: dict | None = None,
               now: datetime | None = None,
               window_days: int = 7) -> dict[str, dict]:
    """按 agent 汇总窗口内吞吐与 ROI。

    ROI 口径：每元完成卡数 = cards_done / cost（元）；同时给 cost_per_card。
    吞吐：sessions / cards_done / token / 用时 / output_speed（None 不当 0）。
    累计口径全部取自 session 累计桶（与 meter.aggregate 同源）。
    """
    now = now or datetime.now()
    if now.tzinfo:
        now = now.replace(tzinfo=None)
    entries = [e for e in ledger_mod.read_entries(ledger_path)
               if _entry_in_window(e, now, window_days)]
    session_agent = _agent_by_session(entries)

    frames_by_agent: dict[str, list[dict]] = {}
    for entry in entries:
        if entry.get("kind") != "frame":
            continue
        try:
            frame = meter_mod.parse_frame(entry.get("raw") or {})
        except meter_mod.MeterError:
            continue
        agent = frame["agent"]
        frames_by_agent.setdefault(agent, []).append(frame)

    # 卡片归属：card_usage / card_bind 的 session → agent
    cards_by_agent: dict[str, set[str]] = {}
    for entry in entries:
        cid = str(entry.get("card_id", "") or "")
        if not cid:
            continue
        kind = entry.get("kind")
        if kind == "card_usage":
            sid = str(entry.get("session_id", "") or "")
        elif kind == "card_bind":
            sid = str(entry.get("exec_session_id", "") or
                      entry.get("decompose_session_id", "") or "")
        else:
            continue
        agent = session_agent.get(sid, "")
        if agent:
            cards_by_agent.setdefault(agent, set()).add(cid)

    table: dict[str, dict] = {}
    for agent in sorted(set(frames_by_agent) | set(cards_by_agent)):
        frames = frames_by_agent.get(agent, [])
        agg = meter_mod.aggregate(frames) if frames else {
            "sessions": {}, "totals": {
                "sessions": 0, "turn_input_tokens": 0,
                "turn_output_tokens": 0, "turn_cache_read_tokens": 0,
                "turn_cache_write_tokens": 0, "turn_model_seconds": 0.0,
                "turn_tool_seconds": 0.0}}
        totals = agg["totals"]
        sessions = agg["sessions"]
        cum = {
            "session_input_tokens": sum(
                acc.get("session_input_tokens", 0) or 0
                for acc in sessions.values()),
            "session_cache_read_tokens": sum(
                acc.get("session_cache_read_tokens", 0) or 0
                for acc in sessions.values()),
        }
        cost_row = calculate_cost(totals, prices)
        cards_done = len(cards_by_agent.get(agent, ()))
        total_seconds = (float(totals.get("turn_model_seconds", 0) or 0)
                         + float(totals.get("turn_tool_seconds", 0) or 0))
        speed = _mean_speed(sessions)
        cost = cost_row["cost"]
        table[agent] = {
            "agent": agent,
            "sessions": int(totals.get("sessions", 0)),
            "frames": len(frames),
            "cards_done": cards_done,
            "input_tokens": cost_row["input_tokens"],
            "output_tokens": cost_row["output_tokens"],
            "cache_read_tokens": cost_row["cache_read_tokens"],
            "cache_write_tokens": cost_row["cache_write_tokens"],
            "total_tokens": cost_row["total_tokens"],
            "session_input_tokens": int(cum["session_input_tokens"]),
            "session_cache_read_tokens": int(
                cum["session_cache_read_tokens"]),
            "cache_hit_rate": cache_hit_rate(cum),
            "model_seconds": cost_row["model_seconds"],
            "tool_seconds": cost_row["tool_seconds"],
            "output_speed": speed,
            "tokens_per_second": (
                round(cost_row["output_tokens"]
                      / cost_row["model_seconds"], 3)
                if cost_row["model_seconds"] > 0 else None),
            "cards_per_hour": (
                round(cards_done / (total_seconds / 3600.0), 3)
                if total_seconds > 0 and cards_done else None),
            "cost": cost,
            "roi_cards_per_yuan": (
                round(cards_done / cost, 6) if cost > 0 and cards_done
                else None),
            "cost_per_card": (
                round(cost / cards_done, 6) if cards_done else None),
        }
    return table


def render_weekly(table: dict[str, dict]) -> str:
    """渲染 agent ROI 周报（Markdown 表格）。"""
    lines = ["# Agent ROI 周报", ""]
    if not table:
        lines.append("（窗口内无记账）")
        return "\n".join(lines) + "\n"
    lines.append("| agent | 完成卡 | 会话 | 输入 tok | 输出 tok | 缓存读 tok | "
                 "输出速度 | 缓存命中率 | 费用（元） | 每元卡数(ROI) | 每卡成本 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for row in sorted(table.values(), key=lambda r: r["agent"]):
        speed = row.get("output_speed")
        speed_text = "—" if speed is None else f"{speed:.2f}"
        hit = row.get("cache_hit_rate")
        hit_text = "—" if hit is None else f"{hit:.1%}"
        roi = row.get("roi_cards_per_yuan")
        roi_text = "—" if roi is None else f"{roi:.4f}"
        cpc = row.get("cost_per_card")
        cpc_text = "—" if cpc is None else f"{cpc:.4f}"
        lines.append(
            f"| {row['agent']} | {row['cards_done']} | {row['sessions']} | "
            f"{row['input_tokens']} | {row['output_tokens']} | "
            f"{row['cache_read_tokens']} | {speed_text} | {hit_text} | "
            f"{row['cost']:.4f} | {roi_text} | {cpc_text} |")
    return "\n".join(lines) + "\n"