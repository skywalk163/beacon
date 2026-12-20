# -*- coding: utf-8 -*-
"""灯台 Beacon · 账本（JSONL 落盘 + 卡片成本归属）。

每张 hive 卡三段映射：卡片 id ↔ 分解/执行会话 id ↔ token 用量。
成本数据是记账不是考核唯一指标（口径见任务卡「不要做什么」）。

T-1049 真接入补充：
- ``record_gateway_usage`` 直接消费 OpenAI 兼容网关（8326）真实响应里的
  ``usage``（prompt_tokens/completion_tokens 等）落 ``card_usage``；
- ``record_usage`` / ``bind_card`` 保持向后兼容，新写入可带 ts / model /
  agent / memory_id（lightmem 沉淀绑定）；
- ``summarize_by_agent`` 同时聚合 frame 与 card_usage 两类真实记账。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from . import meter as meter_mod


class LedgerError(ValueError):
    """账本读写失败。"""


def _now_iso() -> str:
    """当前本地时间（ISO8601，带时区偏移）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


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
              exec_session_id: str = "",
              *, memory_id: str = "", goal_id: str = "",
              agent: str = "", ts: str | None = None) -> dict:
    """登记卡片与会话的绑定（三段映射第一段）。

    新字段 memory_id（lightmem 沉淀）与 goal_id 可选；不传时输出与旧版一致。
    """
    entry = {
        "kind": "card_bind", "card_id": card_id,
        "decompose_session_id": decompose_session_id,
        "exec_session_id": exec_session_id,
    }
    if memory_id:
        entry["memory_id"] = memory_id
    if goal_id:
        entry["goal_id"] = goal_id
    if agent:
        entry["agent"] = agent
    if ts:
        entry["ts"] = ts
    return append_entry(ledger_path, entry)


def _usage_tokens(usage: dict) -> dict:
    """兼容 meter 聚合键与卡片账本键，取四类 token 与合计。"""
    def pick(short: str, turn: str) -> int:
        for key in (short, turn):
            if key in usage and usage[key] is not None:
                return int(usage[key] or 0)
        return 0

    input_tokens = pick("input_tokens", "turn_input_tokens")
    output_tokens = pick("output_tokens", "turn_output_tokens")
    cache_read = pick("cache_read_tokens", "turn_cache_read_tokens")
    cache_write = pick("cache_write_tokens", "turn_cache_write_tokens")
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "total_tokens": input_tokens + output_tokens + cache_read + cache_write,
    }


def _maybe_budget(entry: dict, card_id: str, *, budget=None,
                  budget_log=None, budget_root=None, goal_id: str = "",
                  team: str = "", budget_now=None) -> dict | None:
    """T-1077 可选预算计量钩子：budget 为 None/False 时零副作用（旧口径不变）。

    budget=True 读默认 config/budget.yaml；budget=dict 直接用；budget=str/Path
    视为配置文件路径。仅把 token 增量交给 budget.meter_usage，不改 entry 字段。
    """
    if budget in (None, False):
        return None
    from . import budget as budget_mod  # 延迟导入避免循环依赖

    if isinstance(budget, dict):
        cfg = budget
    elif isinstance(budget, (str, Path)):
        cfg = budget_mod.load_budget_config(path=budget)
    else:
        cfg = budget_mod.load_budget_config(root=budget_root)
    tokens = (int(entry.get("input_tokens", 0) or 0)
              + int(entry.get("output_tokens", 0) or 0)
              + int(entry.get("cache_read_tokens", 0) or 0)
              + int(entry.get("cache_write_tokens", 0) or 0))
    return budget_mod.meter_usage(
        tokens=tokens, goal=goal_id or "default",
        team=team or entry.get("team") or "default",
        agent=str(entry.get("agent") or "default"), config=cfg,
        shadow_log=budget_log, root=budget_root, now=budget_now,
        project=card_id)


def record_usage(ledger_path: str | Path, card_id: str,
                 usage: dict, session_id: str = "", *,
                 model: str = "", agent: str = "", source: str = "",
                 ts: str | None = None, goal_id: str = "", team: str = "",
                 budget=None, budget_log=None, budget_root=None,
                 budget_now=None) -> dict:
    """登记卡片 token 用量（三段映射第三段；usage 来自 meter.aggregate）。

    可选带 model/agent/source/ts 便于按模型计价与按 agent 归属。
    T-1077：可选 goal_id/team + budget（默认 None 不启用）接入预算影子计量；
    不启用时返回的 entry 键与旧版逐字段一致。
    """
    tokens = _usage_tokens(usage)
    entry = {
        "kind": "card_usage", "card_id": card_id,
        "session_id": session_id,
        **tokens,
        "model_seconds": round(float(usage.get("turn_model_seconds", 0)
                                     or usage.get("model_seconds", 0) or 0), 3),
        "tool_seconds": round(float(usage.get("turn_tool_seconds", 0)
                                    or usage.get("tool_seconds", 0) or 0), 3),
    }
    if model:
        entry["model"] = model
    if agent:
        entry["agent"] = agent
    if source:
        entry["source"] = source
    if ts:
        entry["ts"] = ts
    if goal_id:
        entry["goal_id"] = goal_id
    if team:
        entry["team"] = team
    written = append_entry(ledger_path, entry)
    if budget not in (None, False):
        result = _maybe_budget(written, card_id, budget=budget,
                               budget_log=budget_log,
                               budget_root=budget_root,
                               goal_id=goal_id, team=team,
                               budget_now=budget_now)
        if result is not None:
            written["_budget"] = {k: result.get(k) for k in
                                  ("action", "over_dimensions",
                                   "tripped", "used", "limits")}
    return written


def record_gateway_usage(ledger_path: str | Path, card_id: str,
                         response: dict, *, session_id: str = "",
                         agent: str = "beacon", model: str | None = None,
                         source: str = "llm_gateway", ts: str | None = None,
                         memory_id: str = "", goal_id: str = "",
                         team: str = "", budget=None, budget_log=None,
                         budget_root=None, budget_now=None) -> dict:
    """把一次真实 LLM 网关响应（含 usage）落成 card_usage 记账。

    真实形态（8326 网关）::

        {"id": "...", "model": "buddy/hy4flash-free",
         "choices": [...],
         "usage": {"prompt_tokens": 123, "completion_tokens": 45,
                   "total_tokens": 168}}

    缺字段保留 0（token 求和口径）；模型名写入 model 供按模型计价，
    模型无单价时由 cost_report 标「—」而不猜价。
    """
    usage = meter_mod.parse_usage(response)
    resolved_model = model or usage.get("model") or ""
    entry = {
        "kind": "card_usage", "card_id": card_id,
        "session_id": session_id,
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "cache_read_tokens": int(usage.get("cache_read_tokens") or 0),
        "cache_write_tokens": int(usage.get("cache_write_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens")
                            or (int(usage.get("input_tokens") or 0)
                                + int(usage.get("output_tokens") or 0))),
        "model": str(resolved_model),
        "agent": str(agent or ""),
        "source": source,
        "ts": ts or _now_iso(),
    }
    if memory_id:
        entry["memory_id"] = memory_id
    if goal_id:
        entry["goal_id"] = goal_id
    if team:
        entry["team"] = team
    written = append_entry(ledger_path, entry)
    if budget not in (None, False):
        result = _maybe_budget(written, card_id, budget=budget,
                               budget_log=budget_log,
                               budget_root=budget_root,
                               goal_id=goal_id, team=team,
                               budget_now=budget_now)
        if result is not None:
            written["_budget"] = {k: result.get(k) for k in
                                  ("action", "over_dimensions",
                                   "tripped", "used", "limits")}
    return written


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
        "total_tokens": 0,
        "model_seconds": 0.0, "tool_seconds": 0.0,
    }
    models: list[str] = []
    for row in usage_rows:
        for key in totals:
            totals[key] += row.get(key, 0) or 0
        model = str(row.get("model") or "")
        if model and model not in models:
            models.append(model)
    out = {
        "card_id": card_id,
        "decompose_session_id": bind.get("decompose_session_id", ""),
        "exec_session_id": bind.get("exec_session_id", ""),
        "memory_id": bind.get("memory_id", ""),
        "goal_id": bind.get("goal_id", ""),
        "usage_rows": len(usage_rows),
        "models": models,
        **{k: (round(v, 3) if isinstance(v, float) else v)
           for k, v in totals.items()},
    }
    return out


def summarize_by_agent(ledger_path: str | Path,
                       prices: dict | None = None) -> dict[str, dict]:
    """按 agent 汇总真实账本（frame + card_usage），含 token/费用/完成卡数。

    口径：
    - frame：meter.aggregate 本轮增量求和（与 P1 一致）；
    - card_usage：按记录里的 agent（缺省回落到 session→agent 映射）归属，
      同一 session 已有 frame 时不重复计入；
    - 费用用 cost_report.calculate_cost（按模型查表，无单价返回 None 不猜）；
    - 完成卡数 = 归属到该 agent 的 card_id 去重数。
    """
    entries = read_entries(ledger_path)
    frames_by_agent: dict[str, list] = {}
    session_agent: dict[str, str] = {}
    for entry in entries:
        if entry.get("kind") != "frame":
            continue
        try:
            frame = meter_mod.parse_frame(entry.get("raw") or {})
        except meter_mod.MeterError:
            continue
        agent = str(entry.get("agent") or frame["agent"])
        frames_by_agent.setdefault(agent, []).append(frame)
        session_agent[str(frame["session_id"])] = agent

    rows_by_agent: dict[str, list[dict]] = {}
    cards_by_agent: dict[str, set[str]] = {}
    for entry in entries:
        kind = entry.get("kind")
        cid = str(entry.get("card_id") or "")
        if kind == "card_usage":
            sid = str(entry.get("session_id") or "")
            agent = str(entry.get("agent") or session_agent.get(sid, "")
                        or "?")
            rows_by_agent.setdefault(agent, []).append(entry)
            if cid:
                cards_by_agent.setdefault(agent, set()).add(cid)
        elif kind == "card_bind":
            sid = str(entry.get("exec_session_id")
                      or entry.get("decompose_session_id") or "")
            agent = str(entry.get("agent")
                        or session_agent.get(sid, "") or "")
            if agent and cid:
                cards_by_agent.setdefault(agent, set()).add(cid)

    from . import cost_report as cost_mod  # 延迟导入避免循环依赖

    summary: dict[str, dict] = {}
    for agent in sorted(set(frames_by_agent) | set(rows_by_agent)
                        | set(cards_by_agent)):
        frames = frames_by_agent.get(agent, [])
        frame_sids = {str(f["session_id"]) for f in frames}
        extra_rows = [
            row for row in rows_by_agent.get(agent, [])
            if not (row.get("session_id")
                    and str(row.get("session_id")) in frame_sids)
        ]
        if frames:
            agg = meter_mod.aggregate(frames)
            frame_totals = dict(agg["totals"])
        else:
            frame_totals = {
                "sessions": 0, "turn_input_tokens": 0,
                "turn_output_tokens": 0, "turn_cache_read_tokens": 0,
                "turn_cache_write_tokens": 0,
                "turn_model_seconds": 0.0, "turn_tool_seconds": 0.0,
            }
        totals = dict(frame_totals)
        for row in extra_rows:
            totals["turn_input_tokens"] += int(row.get("input_tokens", 0) or 0)
            totals["turn_output_tokens"] += int(row.get("output_tokens", 0)
                                                or 0)
            totals["turn_cache_read_tokens"] += int(
                row.get("cache_read_tokens", 0) or 0)
            totals["turn_cache_write_tokens"] += int(
                row.get("cache_write_tokens", 0) or 0)
            totals["turn_model_seconds"] += float(
                row.get("model_seconds", 0) or 0)
            totals["turn_tool_seconds"] += float(
                row.get("tool_seconds", 0) or 0)
        extra_sids = {str(r.get("session_id")) for r in extra_rows
                      if r.get("session_id")}
        totals["sessions"] = int(frame_totals.get("sessions", 0) or 0) + \
            len(extra_sids - frame_sids)
        total_tokens = (int(totals["turn_input_tokens"])
                        + int(totals["turn_output_tokens"])
                        + int(totals["turn_cache_read_tokens"])
                        + int(totals["turn_cache_write_tokens"]))
        frame_cost = (cost_mod.calculate_cost(frame_totals, prices)["cost"]
                      if frames else 0.0)
        row_costs = [cost_mod.calculate_cost(row, prices)["cost"]
                     for row in extra_rows]
        if frame_cost is None or any(c is None for c in row_costs):
            cost = None
        else:
            cost = round(frame_cost + sum(row_costs), 6)
        cards_done = len(cards_by_agent.get(agent, set()))
        totals.update({
            "frames": len(frames) + len(extra_rows),
            "usage_rows": len(extra_rows),
            "cards_done": cards_done,
            "input_tokens": int(totals["turn_input_tokens"]),
            "output_tokens": int(totals["turn_output_tokens"]),
            "cache_read_tokens": int(totals["turn_cache_read_tokens"]),
            "cache_write_tokens": int(totals["turn_cache_write_tokens"]),
            "total_tokens": total_tokens,
            "cost": cost,
            "roi_cards_per_yuan": (
                round(cards_done / cost, 6)
                if cost is not None and cost > 0 and cards_done else None),
        })
        summary[agent] = totals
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