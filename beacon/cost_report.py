# -*- coding: utf-8 -*-
"""灯台 Beacon · 成本报表（P1-2 / T-1049）：晨报成本列 + agent ROI 周报。

口径与 lightharness 一致（只聚合，不改计量口径）：
- 本轮（turn）增量求和 vs 累计（session）桶取尾值（同源）；
- 输出速度 null 不当 0（缺测保留 None，展示为「—」）；
- 累计缓存命中与累计 tok 同源（都取 session 累计桶）。

费用按「元 / 百万 token」单价表换算；单价表可注入（默认见 DEFAULT_PRICE_TABLE），
环境变量 ``BEACON_PRICE_TABLE`` 可覆盖（JSON 字符串或 JSON 文件路径）。
**不猜价格**：模型不在表里且没有显式单价时费用/ROI/每卡成本一律返回 None，
展示为「—」。成本数据仅作运营参考，不作为考核唯一指标。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

from . import ledger as ledger_mod
from . import meter as meter_mod
from . import report as report_mod

PRICE_TABLE_ENV = "BEACON_PRICE_TABLE"

# 默认单价表（元 / 百万 token）。"default" 用于未带 model 的旧账本；
# 带 model 的记账只按模型名精确匹配，缺失单价标「—」不回落猜数。
DEFAULT_PRICE_TABLE: dict = {
    "default": {
        "input_per_m": 2.0,
        "output_per_m": 8.0,
        "cache_read_per_m": 0.2,
        "cache_write_per_m": 2.0,
    },
    # 常见模型内置价（部署可按真实账单用 BEACON_PRICE_TABLE 覆盖）
    "deepseek-chat": {
        "input_per_m": 2.0,
        "output_per_m": 8.0,
        "cache_read_per_m": 0.2,
        "cache_write_per_m": 2.0,
    },
    "buddy/hy4flash-free": {
        "input_per_m": 0.0,
        "output_per_m": 0.0,
        "cache_read_per_m": 0.0,
        "cache_write_per_m": 0.0,
    },
}

_TOKEN_ALIASES = {
    "input_tokens": ("input_tokens", "turn_input_tokens"),
    "output_tokens": ("output_tokens", "turn_output_tokens"),
    "cache_read_tokens": ("cache_read_tokens", "turn_cache_read_tokens"),
    "cache_write_tokens": ("cache_write_tokens", "turn_cache_write_tokens"),
}

_PRICE_KEYS = ("input_per_m", "output_per_m",
               "cache_read_per_m", "cache_write_per_m")


class CostReportError(ValueError):
    """成本报表计算失败（单价表非法等）。"""


# ---------------------------------------------------------------------------
# 单价表与成本计算
# ---------------------------------------------------------------------------

def _normalize_price_row(row) -> dict:
    if not isinstance(row, dict) or not any(k in row for k in _PRICE_KEYS):
        raise CostReportError(f"单价行非法（缺 {_PRICE_KEYS}）：{row!r}")
    out = {}
    for key in _PRICE_KEYS:
        try:
            out[key] = float(row.get(key, 0) or 0)
        except (TypeError, ValueError) as exc:
            raise CostReportError(f"单价 {key} 非法：{row.get(key)!r}") from exc
    return out


def _load_env_price_table(env: dict | None = None) -> dict:
    source = os.environ if env is None else env
    raw = str(source.get(PRICE_TABLE_ENV) or "").strip()
    if not raw:
        return {}
    text = raw
    if not raw.startswith("{"):
        path = Path(raw).expanduser()
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise CostReportError(f"单价表文件读取失败：{path}（{exc}）") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CostReportError(
            f"环境变量 {PRICE_TABLE_ENV} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise CostReportError(f"{PRICE_TABLE_ENV} 必须是 JSON 对象")
    return data


def load_price_table(prices: dict | None = None,
                     env: dict | None = None) -> dict:
    """合并内置单价表与环境覆盖，返回 {model: 单价行}。

    ``BEACON_PRICE_TABLE`` 支持：
    - {"model-a": {"input_per_m": ..., ...}, ...} 追加/覆盖模型；
    - {"default": {...}} 覆盖默认行；
    - {"models": {...}} 包裹写法；
    - 扁平 {"input_per_m": ...} 覆盖 default。
    """
    table = {model: dict(row) for model, row in DEFAULT_PRICE_TABLE.items()}
    if prices is not None:
        if not isinstance(prices, dict):
            raise CostReportError("单价表必须是 dict")
        if "input_per_m" in prices:
            table["default"] = dict(prices)
        else:
            nested = prices.get("models") if isinstance(
                prices.get("models"), dict) else None
            for model, row in prices.items():
                if model == "models":
                    continue
                if not isinstance(row, dict):
                    raise CostReportError(f"模型 {model} 的单价行必须是 dict")
                table[str(model)] = dict(row)
            if nested:
                for model, row in nested.items():
                    if not isinstance(row, dict):
                        raise CostReportError(
                            f"模型 {model} 的单价行必须是 dict")
                    table[str(model)] = dict(row)
    override = _load_env_price_table(env)
    if override:
        if "input_per_m" in override:
            table["default"] = dict(override)
        else:
            if isinstance(override.get("models"), dict):
                for model, row in override["models"].items():
                    if not isinstance(row, dict):
                        raise CostReportError(
                            f"模型 {model} 的单价行必须是 dict")
                    table[str(model)] = dict(row)
            else:
                for model, row in override.items():
                    if model == "models":
                        continue
                    if not isinstance(row, dict):
                        raise CostReportError(
                            f"模型 {model} 的单价行必须是 dict")
                    table[str(model)] = dict(row)
    # 校验全部行
    out = {}
    for model, row in table.items():
        out[str(model)] = _normalize_price_row(row)
    return out


def resolve_price_row(prices: dict | None = None, model: str | None = None,
                      env: dict | None = None) -> dict | None:
    """解析某模型的单价行；模型无单价返回 None（不猜价）。"""
    table = load_price_table(prices, env=env)
    if model:
        row = table.get(str(model))
        return _normalize_price_row(row) if isinstance(row, dict) else None
    row = table.get("default")
    if row is None:
        # 老口径：没有 default 键但表里有模型行时取第一行（仅无 model 调用）
        model_rows = [r for r in table.values() if isinstance(r, dict)]
        row = model_rows[0] if model_rows else None
    return _normalize_price_row(row) if isinstance(row, dict) else None


def resolve_prices(prices: dict | None = None, model: str | None = None,
                   env: dict | None = None) -> dict:
    """归一化单价表：支持 None / 嵌套 {model: {...}} / 扁平 {...}。

    指定 model 时只返回该模型的单价；无单价抛 CostReportError。
    """
    row = resolve_price_row(prices, model=model, env=env)
    if row is None:
        raise CostReportError(f"模型无单价：{model!r}")
    return row


def _pick(usage: dict, key: str) -> float:
    """usage 里取 token 数：兼容卡片账本键名与 meter 聚合键名。"""
    for alias in _TOKEN_ALIASES[key]:
        if alias in usage and usage[alias] is not None:
            return float(usage[alias] or 0)
    return 0.0


def calculate_cost(usage: dict, prices: dict | None = None,
                   model: str | None = None) -> dict:
    """按单价表计算一份用量的 token 合计与费用（元）。

    费用行按 ``model``（参数或 usage["model"]）精确查表；无单价时
    ``cost=None``、``priced=False``（调用方展示「—」，不猜数）。
    也接受完整网关响应（带嵌套 ``usage``）直接换算。
    """
    if isinstance(usage, dict) and isinstance(usage.get("usage"), dict):
        normalized = meter_mod.parse_usage(usage)
        merged = dict(usage)
        merged.update(normalized)
        if model:
            merged["model"] = model or normalized.get("model") or ""
        usage = merged
    resolved_model = model or usage.get("model") or ""
    unit = resolve_price_row(prices, model=resolved_model or None)
    tokens = {key: _pick(usage, key) for key in _TOKEN_ALIASES}
    total_tokens = sum(tokens.values())
    if unit is None:
        cost = None
        priced = False
    else:
        cost = round((
            tokens["input_tokens"] * unit["input_per_m"]
            + tokens["output_tokens"] * unit["output_per_m"]
            + tokens["cache_read_tokens"] * unit["cache_read_per_m"]
            + tokens["cache_write_tokens"] * unit["cache_write_per_m"]
        ) / 1_000_000.0, 6)
        priced = True
    return {
        "input_tokens": int(tokens["input_tokens"]),
        "output_tokens": int(tokens["output_tokens"]),
        "cache_read_tokens": int(tokens["cache_read_tokens"]),
        "cache_write_tokens": int(tokens["cache_write_tokens"]),
        "total_tokens": int(total_tokens),
        "cost": cost,
        "priced": priced,
        "model": str(resolved_model),
        "model_seconds": round(float(usage.get(
            "model_seconds", usage.get("turn_model_seconds", 0)) or 0), 3),
        "tool_seconds": round(float(usage.get(
            "tool_seconds", usage.get("turn_tool_seconds", 0)) or 0), 3),
        # 输出速度缺测保持 None，不当 0
        "output_speed": usage.get("output_speed"),
    }


def _fmt_cost(value) -> str:
    return "—" if value is None else f"{float(value):.4f}"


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
    """session_id → agent（从账本 frame / card_usage 记账里取）。"""
    mapping: dict[str, str] = {}
    for entry in entries:
        sid = ""
        agent = ""
        if entry.get("kind") == "frame":
            raw = entry.get("raw") or {}
            sid = str(entry.get("session_id") or raw.get("session_id", "") or "")
            agent = str(entry.get("agent") or raw.get("agent", "") or "")
        elif entry.get("kind") == "card_usage":
            sid = str(entry.get("session_id", "") or "")
            agent = str(entry.get("agent", "") or "")
        if sid and agent and agent != "?":
            mapping[sid] = agent
    return mapping


def card_cost_rows(ledger_path: str | Path,
                   prices: dict | None = None) -> list[dict]:
    """读账本产出晨报成本列：每张卡的 token / 费用 / 缓存命中率。

    每张卡按实际 card_usage 行（含 model）逐行计价再汇总；任一行模型无单价
    则整卡费用 None（展示「—」），不拿默认价糊弄。
    """
    entries = ledger_mod.read_entries(ledger_path)
    session_agent = _agent_by_session(entries)
    card_sessions: dict[str, set[str]] = {}
    card_usage_rows: dict[str, list[dict]] = {}
    card_ids: list[str] = []
    for entry in entries:
        if entry.get("kind") == "card_usage":
            cid = str(entry.get("card_id", ""))
            if cid:
                if cid not in card_ids:
                    card_ids.append(cid)
                card_usage_rows.setdefault(cid, []).append(entry)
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
        usage_rows = card_usage_rows.get(cid, [])
        agent = "?"
        hit_rate = None
        for sid in sorted(card_sessions.get(cid, ())):
            if sid in session_agent:
                agent = session_agent[sid]
                break
        if agent == "?":
            for row in usage_rows:
                if row.get("agent"):
                    agent = str(row["agent"])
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
        per_row = [calculate_cost(row, prices) for row in usage_rows]
        if not per_row:
            per_row = [calculate_cost({}, prices)]
        tokens = {key: sum(r[key] for r in per_row) for key in _TOKEN_ALIASES}
        tokens["total_tokens"] = sum(r["total_tokens"] for r in per_row)
        if any(r["cost"] is None for r in per_row):
            cost = None
            priced = False
        else:
            cost = round(sum(r["cost"] for r in per_row), 6)
            priced = True
        models = []
        for row in usage_rows:
            model = str(row.get("model") or "")
            if model and model not in models:
                models.append(model)
        rows.append({
            "card_id": cid,
            "agent": agent,
            "input_tokens": int(tokens["input_tokens"]),
            "output_tokens": int(tokens["output_tokens"]),
            "cache_read_tokens": int(tokens["cache_read_tokens"]),
            "cache_write_tokens": int(tokens["cache_write_tokens"]),
            "total_tokens": int(tokens["total_tokens"]),
            "cost": cost,
            "priced": priced,
            "models": models,
            "model_seconds": round(sum(r["model_seconds"] for r in per_row), 3),
            "tool_seconds": round(sum(r["tool_seconds"] for r in per_row), 3),
            "output_speed": None,
            "cache_hit_rate": hit_rate,
            "usage_rows": len(usage_rows),
        })
    return rows


def render_cost_section(rows: list[dict], prices: dict | None = None) -> str:
    """渲染晨报「成本列」段落（本夜汇总 + Markdown 表格 + 合计行）。"""
    lines = ["## 成本列", ""]
    if not rows:
        lines.append("（本夜无记账）")
        lines.append("本夜 token：— / 费用（元）：—（账本无数据）")
        return "\n".join(lines) + "\n"
    totals = {"input_tokens": 0, "output_tokens": 0,
              "cache_read_tokens": 0, "cache_write_tokens": 0,
              "total_tokens": 0}
    all_priced = True
    total_cost = 0.0
    for row in rows:
        for key in totals:
            totals[key] += row.get(key, 0) or 0
        if row.get("cost") is None:
            all_priced = False
        else:
            total_cost += float(row["cost"])
    night_cost = round(total_cost, 6) if all_priced else None
    lines.append(
        f"本夜 token：{int(totals['total_tokens'])} / "
        f"费用（元）：{_fmt_cost(night_cost)}")
    lines.append("")
    lines.append("| 卡片 | agent | 输入 tok | 输出 tok | 缓存读 tok | "
                 "缓存写 tok | 合计 tok | 费用（元） | 缓存命中率 |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for row in rows:
        hit = row.get("cache_hit_rate")
        hit_text = "—" if hit is None else f"{hit:.1%}"
        lines.append(
            f"| {row['card_id']} | {row.get('agent', '?')} | "
            f"{row['input_tokens']} | {row['output_tokens']} | "
            f"{row['cache_read_tokens']} | {row['cache_write_tokens']} | "
            f"{row['total_tokens']} | {_fmt_cost(row.get('cost'))} | "
            f"{hit_text} |")
    lines.append(
        f"| **合计** | — | {int(totals['input_tokens'])} | "
        f"{int(totals['output_tokens'])} | "
        f"{int(totals['cache_read_tokens'])} | "
        f"{int(totals['cache_write_tokens'])} | "
        f"{int(totals['total_tokens'])} | {_fmt_cost(night_cost)} | — |")
    if not all_priced:
        lines.append("")
        lines.append("说明：存在缺单价的模型，费用标「—」（可用 "
                     f"{PRICE_TABLE_ENV} 补价目后重算）。")
    return "\n".join(lines) + "\n"


def render_daily_with_cost(stats: dict, rows: list[dict],
                           conclusions: list[str] | None = None,
                           suggestions: list[str] | None = None,
                           prices: dict | None = None) -> str:
    """晨报正文 = P0 日报 + 成本列（本夜 token / 费用）。"""
    base = report_mod.render_daily(stats, conclusions or [],
                                  suggestions or [])
    if "## 成本列" in base:
        return base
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
    priced_costs = [r["cost"] for r in rows if r.get("cost") is not None]
    cost_total = (round(sum(priced_costs), 6)
                  if len(priced_costs) == len(rows) else None)
    log_mod.audit("beacon.log", "report.daily_cost", path=str(report_path),
                  cards=len(rows), cost=cost_total)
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


def _row_tokens(row: dict) -> dict:
    def pick(*keys) -> int:
        for key in keys:
            if key in row and row[key] is not None:
                return int(row[key] or 0)
        return 0

    return {
        "input_tokens": pick("input_tokens", "turn_input_tokens"),
        "output_tokens": pick("output_tokens", "turn_output_tokens"),
        "cache_read_tokens": pick("cache_read_tokens",
                                  "turn_cache_read_tokens"),
        "cache_write_tokens": pick("cache_write_tokens",
                                   "turn_cache_write_tokens"),
    }


def weekly_roi(ledger_path: str | Path, prices: dict | None = None,
               now: datetime | None = None,
               window_days: int = 7) -> dict[str, dict]:
    """按 agent 汇总窗口内吞吐与 ROI（真实账本 frame + card_usage）。

    ROI 口径：每元完成卡数 = cards_done / cost（元）；同时给 cost_per_card。
    吞吐：sessions / cards_done / token / 用时 / output_speed（None 不当 0）。
    - frame：meter.aggregate 本轮口径；
    - card_usage：按记录 agent 归属（缺省回落 session→agent），同 session
      已有 frame 时不重复计入；
    - 费用按行内 model 精确查价，任一行缺单价该 agent cost ROI 均 None。
    成本仅作运营参考，不作为考核唯一指标。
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
        agent = str(entry.get("agent") or frame["agent"])
        frames_by_agent.setdefault(agent, []).append(frame)

    rows_by_agent: dict[str, list[dict]] = {}
    cards_by_agent: dict[str, set[str]] = {}
    for entry in entries:
        cid = str(entry.get("card_id", "") or "")
        kind = entry.get("kind")
        if kind == "card_usage":
            sid = str(entry.get("session_id", "") or "")
            agent = str(entry.get("agent") or session_agent.get(sid, "")
                        or "?")
            rows_by_agent.setdefault(agent, []).append(entry)
            if cid:
                cards_by_agent.setdefault(agent, set()).add(cid)
        elif kind == "card_bind":
            sid = str(entry.get("exec_session_id", "") or
                      entry.get("decompose_session_id", "") or "")
            agent = str(entry.get("agent") or session_agent.get(sid, "")
                        or "")
            if agent and cid:
                cards_by_agent.setdefault(agent, set()).add(cid)

    table: dict[str, dict] = {}
    all_agents = sorted(set(frames_by_agent) | set(rows_by_agent)
                        | set(cards_by_agent))
    for agent in all_agents:
        frames = frames_by_agent.get(agent, [])
        frame_sids = {str(f["session_id"]) for f in frames}
        extra_rows = [
            row for row in rows_by_agent.get(agent, [])
            if not (row.get("session_id")
                    and str(row.get("session_id")) in frame_sids)
        ]
        if frames:
            agg = meter_mod.aggregate(frames)
            frame_totals = agg["totals"]
            sessions = agg["sessions"]
        else:
            frame_totals = {
                "sessions": 0, "turn_input_tokens": 0,
                "turn_output_tokens": 0, "turn_cache_read_tokens": 0,
                "turn_cache_write_tokens": 0, "turn_model_seconds": 0.0,
                "turn_tool_seconds": 0.0}
            sessions = {}
        row_tokens = {"input_tokens": 0, "output_tokens": 0,
                      "cache_read_tokens": 0, "cache_write_tokens": 0}
        for row in extra_rows:
            for key, value in _row_tokens(row).items():
                row_tokens[key] += value
        input_tokens = int(frame_totals.get("turn_input_tokens", 0) or 0) \
            + row_tokens["input_tokens"]
        output_tokens = int(frame_totals.get("turn_output_tokens", 0) or 0) \
            + row_tokens["output_tokens"]
        cache_read_tokens = int(
            frame_totals.get("turn_cache_read_tokens", 0) or 0) \
            + row_tokens["cache_read_tokens"]
        cache_write_tokens = int(
            frame_totals.get("turn_cache_write_tokens", 0) or 0) \
            + row_tokens["cache_write_tokens"]
        total_tokens = (input_tokens + output_tokens + cache_read_tokens
                        + cache_write_tokens)
        extra_sids = {str(r.get("session_id")) for r in extra_rows
                      if r.get("session_id")}
        session_count = int(frame_totals.get("sessions", 0) or 0) + \
            len(extra_sids - frame_sids)
        model_seconds = round(
            float(frame_totals.get("turn_model_seconds", 0) or 0)
            + sum(float(r.get("model_seconds", 0) or 0)
                  for r in extra_rows), 3)
        tool_seconds = round(
            float(frame_totals.get("turn_tool_seconds", 0) or 0)
            + sum(float(r.get("tool_seconds", 0) or 0)
                  for r in extra_rows), 3)
        if frames:
            cum = {
                "session_input_tokens": sum(
                    acc.get("session_input_tokens", 0) or 0
                    for acc in sessions.values()),
                "session_cache_read_tokens": sum(
                    acc.get("session_cache_read_tokens", 0) or 0
                    for acc in sessions.values()),
            }
            hit_rate = cache_hit_rate(cum)
        else:
            hit_rate = cache_hit_rate({
                "input_tokens": input_tokens,
                "cache_read_tokens": cache_read_tokens})
        if frames:
            frame_cost = calculate_cost(frame_totals, prices)["cost"]
        else:
            frame_cost = 0.0
        row_costs = [calculate_cost(row, prices)["cost"]
                     for row in extra_rows]
        if frame_cost is None or any(c is None for c in row_costs):
            cost = None
        else:
            cost = round(frame_cost + sum(row_costs), 6)
        cards_done = len(cards_by_agent.get(agent, ()))
        total_seconds = model_seconds + tool_seconds
        speed = _mean_speed(sessions)
        table[agent] = {
            "agent": agent,
            "sessions": session_count,
            "frames": len(frames),
            "usage_rows": len(extra_rows),
            "cards_done": cards_done,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read_tokens,
            "cache_write_tokens": cache_write_tokens,
            "total_tokens": total_tokens,
            "session_input_tokens": int(cum["session_input_tokens"])
            if frames else 0,
            "session_cache_read_tokens": int(
                cum["session_cache_read_tokens"]) if frames else 0,
            "cache_hit_rate": hit_rate,
            "model_seconds": model_seconds,
            "tool_seconds": tool_seconds,
            "output_speed": speed,
            "tokens_per_second": (
                round(output_tokens / model_seconds, 3)
                if model_seconds > 0 else None),
            "cards_per_hour": (
                round(cards_done / (total_seconds / 3600.0), 3)
                if total_seconds > 0 and cards_done else None),
            "cost": cost,
            "roi_cards_per_yuan": (
                round(cards_done / cost, 6)
                if cost is not None and cost > 0 and cards_done else None),
            "cost_per_card": (
                round(cost / cards_done, 6)
                if cost is not None and cards_done else None),
        }
    return table


def render_weekly(table: dict[str, dict]) -> str:
    """渲染 agent ROI 周报（Markdown 表格）。"""
    lines = ["# Agent ROI 周报", ""]
    if not table:
        lines.append("（窗口内无记账）")
        lines.append("")
        lines.append(f"> 口径：成本仅作运营参考，不作为考核唯一指标；"
                     f"缺单价模型费用与 ROI 标「—」（可用 {PRICE_TABLE_ENV} "
                     "补价目）。")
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
            f"{_fmt_cost(row.get('cost'))} | {roi_text} | {cpc_text} |")
    lines.append("")
    lines.append(f"> 口径：成本仅作运营参考，不作为考核唯一指标；"
                 f"缺单价模型费用与 ROI 标「—」（可用 {PRICE_TABLE_ENV} 补价目）。")
    return "\n".join(lines) + "\n"


def write_weekly_report(reports_dir: str | Path, ledger_path: str | Path,
                        prices: dict | None = None,
                        now: datetime | None = None,
                        window_days: int = 7,
                        date_label: str | None = None) -> Path:
    """产出 agent ROI 周报并落盘 reports/weekly-<date>.md。"""
    now_dt = now or datetime.now()
    if now_dt.tzinfo:
        now_dt = now_dt.replace(tzinfo=None)
    label = date_label or now_dt.strftime("%Y-%m-%d")
    out = Path(reports_dir)
    path = out if out.suffix.lower() == ".md" else out / f"weekly-{label}.md"
    table = weekly_roi(ledger_path, prices=prices, now=now_dt,
                       window_days=window_days)
    text = render_weekly(table)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    from . import log as log_mod
    log_mod.audit("beacon.log", "report.weekly", path=str(path),
                  agents=len(table), window_days=window_days)
    return path