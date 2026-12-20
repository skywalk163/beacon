# -*- coding: utf-8 -*-
"""灯台 Beacon · 计量器（lightharness 统计帧解析与聚合）。

lightharness 计量器已有数据（模型用时/工具用时/首 token/输出速度/上下文三桶），
灯台只做聚合与归属，**不改计量口径**。

口径约定：
- 本轮（turn）：单次统计帧增量字段
- 累计（session）：统计帧的 session 级累计字段
- 输出速度 null 不当 0（缺测就是缺测）
- 累计缓存命中与累计 token 同源（同一个 session 累计桶）
"""
from __future__ import annotations

import json
from pathlib import Path


class MeterError(ValueError):
    """统计帧解析失败。"""


# ---------------------------------------------------------------------------
# 统计帧解析
# ---------------------------------------------------------------------------

# 统计帧字段（lightharness 计量器口径，键缺失=缺测）
REQUIRED_KEYS = ("session_id", "agent")
TOKEN_KEYS = ("input_tokens", "output_tokens",
              "cache_read_tokens", "cache_write_tokens")


def parse_frame(raw: str | dict) -> dict:
    """解析一帧 lightharness 统计帧（JSON 字符串或 dict）。

    返回归一化帧：{session_id, agent, turn: {...}, session: {...}}。
    """
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise MeterError(f"统计帧不是合法 JSON：{exc}") from exc
    elif isinstance(raw, dict):
        data = raw
    else:
        raise MeterError(f"统计帧类型非法：{type(raw)!r}")
    if not isinstance(data, dict):
        raise MeterError("统计帧顶层不是对象")
    for key in REQUIRED_KEYS:
        if not data.get(key):
            raise MeterError(f"统计帧缺必需字段 {key}")
    frame = {
        "session_id": str(data["session_id"]),
        "agent": str(data["agent"]),
        "turn": _pick_numbers(data.get("turn") or {}),
        "session": _pick_numbers(data.get("session") or {}),
    }
    if data.get("model"):
        frame["model"] = str(data["model"])
    # 允许平铺写法（不带 turn/session 嵌套）
    if not frame["turn"] and not frame["session"]:
        flat = _pick_numbers(data)
        frame["turn"] = {k: v for k, v in flat.items()
                        if k in TOKEN_KEYS or k in ("model_seconds",
                                                    "tool_seconds")}
    return frame


def _pick_numbers(bucket: dict) -> dict:
    """取数值字段：None 保留为 None（缺测不当 0），非数值丢弃。"""
    out: dict = {}
    for key, value in bucket.items():
        if value is None:
            out[key] = None
        elif isinstance(value, bool):
            continue
        elif isinstance(value, (int, float)):
            out[key] = value
    return out


# ---------------------------------------------------------------------------
# 聚合口径
# ---------------------------------------------------------------------------

def aggregate(frames: list[dict]) -> dict:
    """按 agent 会话聚合统计帧：本轮增量求和 vs 累计桶取尾值（同源）。

    返回 {sessions: {sid: {...}}, totals: {...}}：
    - turns_*：各帧 turn 增量之和（本轮口径）
    - session_*：最后帧的 session 累计（累计口径，含缓存命中同源）
    - output_speed：None 不当 0，取最后一个非空值
    """
    sessions: dict[str, dict] = {}
    for frame in frames:
        sid = frame["session_id"]
        acc = sessions.setdefault(sid, {
            "agent": frame["agent"], "frames": 0,
            "turn_input_tokens": 0, "turn_output_tokens": 0,
            "turn_cache_read_tokens": 0, "turn_cache_write_tokens": 0,
            "turn_model_seconds": 0.0, "turn_tool_seconds": 0.0,
            "session_input_tokens": 0, "session_output_tokens": 0,
            "session_cache_read_tokens": 0,
            "output_speed": None,
        })
        acc["frames"] += 1
        turn = frame["turn"]
        acc["turn_input_tokens"] += _num(turn.get("input_tokens"))
        acc["turn_output_tokens"] += _num(turn.get("output_tokens"))
        acc["turn_cache_read_tokens"] += _num(turn.get("cache_read_tokens"))
        acc["turn_cache_write_tokens"] += \
            _num(turn.get("cache_write_tokens"))
        acc["turn_model_seconds"] += _num(turn.get("model_seconds"))
        acc["turn_tool_seconds"] += _num(turn.get("tool_seconds"))
        sess = frame["session"]
        for src, dst in (("input_tokens", "session_input_tokens"),
                         ("output_tokens", "session_output_tokens"),
                         ("cache_read_tokens",
                          "session_cache_read_tokens")):
            if src in sess and sess[src] is not None:
                acc[dst] = sess[src]  # 累计桶：取尾值（同源累计）
        speed = sess.get("output_speed", turn.get("output_speed"))
        if speed is not None:
            acc["output_speed"] = speed  # 缺测保留 None，不当 0
    totals = _totals(sessions)
    return {"sessions": sessions, "totals": totals}


def _num(value) -> float:
    """None → 0 用于求和展示；缺测统计另行保留 None。"""
    return float(value or 0)


def _totals(sessions: dict) -> dict:
    """全部会话汇总（成本归属用）。"""
    totals = {
        "sessions": len(sessions),
        "turn_input_tokens": 0, "turn_output_tokens": 0,
        "turn_cache_read_tokens": 0, "turn_cache_write_tokens": 0,
        "turn_model_seconds": 0.0, "turn_tool_seconds": 0.0,
    }
    for acc in sessions.values():
        for key in totals:
            if key == "sessions":
                continue
            totals[key] += acc.get(key, 0) or 0
    return totals


# ---------------------------------------------------------------------------
# 会话帧读取（从文件/列表）
# ---------------------------------------------------------------------------

def load_frames(path: str | Path) -> list[dict]:
    """从 JSONL 文件读统计帧序列（一帧一行）。"""
    path = Path(path)
    if not path.exists():
        return []
    frames = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        frames.append(parse_frame(line))
    return frames


# ---------------------------------------------------------------------------
# 真实网关 usage 采集（T-1049）
# ---------------------------------------------------------------------------

def _first_int(container: dict, *keys: str) -> int | None:
    """按顺序取第一个非空整数值；缺失/非法返回 None（缺测不当 0）。"""
    if not isinstance(container, dict):
        return None
    for key in keys:
        if key not in container or container[key] is None:
            continue
        try:
            return int(container[key])
        except (TypeError, ValueError):
            continue
    return None


def parse_usage(raw: dict) -> dict:
    """归一化 OpenAI 兼容网关的 usage（真实形态：prompt/completion_tokens）。

    接受完整响应（带 ``usage``，如 8326 网关 /v1/chat/completions 返回）或
    单独的 usage 对象。返回：
        {input_tokens, output_tokens, cache_read_tokens,
         cache_write_tokens, total_tokens, model}
    字段缺失保留 None（缺测不当 0）；无任何 token 字段抛 MeterError。
    """
    if not isinstance(raw, dict):
        raise MeterError(f"网关响应/usage 类型非法：{type(raw)!r}")
    if isinstance(raw.get("usage"), dict):
        usage = raw["usage"]
        model = raw.get("model")
    else:
        usage = raw
        model = raw.get("model")
    if not isinstance(usage, dict) or not usage:
        raise MeterError("网关响应缺 usage 字段")
    prompt_tokens = _first_int(usage, "prompt_tokens")
    input_tokens = _first_int(usage, "input_tokens")
    output_tokens = _first_int(usage, "completion_tokens", "output_tokens")
    total_tokens = _first_int(usage, "total_tokens")
    cache_read = _first_int(
        usage, "cache_read_tokens", "cache_read_input_tokens")
    if cache_read is None:
        for details_key in ("prompt_tokens_details",
                            "input_tokens_details"):
            details = usage.get(details_key)
            if isinstance(details, dict):
                cache_read = _first_int(
                    details, "cached_tokens", "cache_read_tokens")
                if cache_read is not None:
                    break
    cache_write = _first_int(
        usage, "cache_write_tokens", "cache_creation_input_tokens")
    # OpenAI 兼容口径：prompt_tokens 含 cached_tokens 子集；meter 的
    # input_tokens 是未命中缓存的输入桶，需扣除 cached 避免与 cache_read
    # 重复计数。Anthropic 式单独给 input_tokens 的保持不变。
    if input_tokens is None and prompt_tokens is not None:
        input_tokens = prompt_tokens
        if cache_read is not None and 0 <= cache_read <= prompt_tokens:
            input_tokens = prompt_tokens - cache_read
    if input_tokens is None and output_tokens is None and total_tokens is None:
        raise MeterError(f"usage 无 token 字段：{str(usage)[:120]}")
    if (total_tokens is None and input_tokens is not None
            and output_tokens is not None):
        total_tokens = input_tokens + output_tokens
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "total_tokens": total_tokens,
        "model": str(model or usage.get("model") or ""),
    }


def usage_to_turn(usage: dict) -> dict:
    """把归一化 usage 转成 meter 本轮（turn）字段形态。"""
    return {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_tokens"),
        "cache_write_tokens": usage.get("cache_write_tokens"),
    }


def response_to_frame(response: dict, session_id: str, agent: str,
                      model: str | None = None) -> dict:
    """把一次真实网关响应转成统计帧（供账本/聚合直接消费）。"""
    if not session_id:
        raise MeterError("response_to_frame 需要 session_id")
    if not agent:
        raise MeterError("response_to_frame 需要 agent")
    usage = parse_usage(response)
    turn = usage_to_turn(usage)
    frame = {
        "session_id": str(session_id),
        "agent": str(agent),
        "turn": turn,
        # 单次调用即一次会话累计桶（缓存读与输入同源）
        "session": dict(turn),
    }
    resolved_model = model or usage.get("model") or ""
    if resolved_model:
        frame["model"] = resolved_model
    return frame


# ---------------------------------------------------------------------------
# T-1077 预算计量接入（可选；不改变既有计量口径与成本列）
# ---------------------------------------------------------------------------

def usage_tokens(usage_or_frame: dict) -> int:
    """统一 token 口径（与账本 _usage_tokens 一致）：输入+输出+缓存读+缓存写。

    兼容 meter 聚合键（turn_*）、账本键与统计帧嵌套（turn/session 取 turn）。
    """
    data = usage_or_frame if isinstance(usage_or_frame, dict) else {}
    if isinstance(data.get("turn"), dict):
        data = data["turn"]

    def pick(*keys) -> int:
        for key in keys:
            if key in data and data[key] is not None:
                try:
                    return int(data[key] or 0)
                except (TypeError, ValueError):
                    return 0
        return 0

    return (pick("input_tokens", "turn_input_tokens")
            + pick("output_tokens", "turn_output_tokens")
            + pick("cache_read_tokens", "turn_cache_read_tokens")
            + pick("cache_write_tokens", "turn_cache_write_tokens"))


def meter_budget(frame_or_usage: dict, *, goal: str = "", team: str = "",
                 agent: str | None = None, budget_config=None,
                 budget_log=None, alerts_path="alerts.jsonl",
                 log_file="beacon.log", root=None, config_path=None,
                 circuit_breaker=None, now=None) -> dict:
    """把一帧统计帧/usage 接入三级预算计量（可选入口，默认不被调用）。

    不修改任何既有 meter 聚合/成本列口径，仅把 token 增量交给
    ``beacon.budget.meter_usage`` 做影子预算判定。
    """
    from . import budget as budget_mod  # 延迟导入避免循环依赖

    data = frame_or_usage if isinstance(frame_or_usage, dict) else {}
    resolved_agent = agent if agent not in (None, "") else str(
        data.get("agent") or "default")
    return budget_mod.meter_usage(
        tokens=usage_tokens(data), goal=goal or "default",
        team=team or "default", agent=resolved_agent,
        config=budget_config if isinstance(budget_config, dict) else None,
        shadow_log=budget_log, alerts_path=alerts_path, log_file=log_file,
        circuit_breaker=circuit_breaker, config_path=config_path, root=root,
        now=now)
