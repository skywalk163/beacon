# -*- coding: utf-8 -*-
"""灯台 Beacon · 三级预算影子模式（V11 · T-1077）。

- 三级预算：目标（goal）/ 团队（team）/ agent，配置在 ``config/budget.yaml``；
- ``enforce=false``（影子模式，默认）：达到告警阈值只发 warning 告警，超限只发
  critical 告警并写影子日志，**绝不调用 circuit_breaker**，不阻断执行；
- ``enforce=true``：超限时触发熔断（为 V14 硬顶预留，合法可验证）；
- 影子日志 JSONL（默认 ``reports/budget_shadow.jsonl``），每条含 goal/team/agent
  三维归属、用量/上限/比值/告警/是否熔断，可导出为 JSONL/JSON/CSV 供阈值校准；
- 告警复用 ``beacon.alert.send_alert``（本地 alerts.jsonl + beacon.log 脱敏）。

meter/ledger 为可选接入（传 ``budget=True`` 或配置 dict 才启用），不传时既有
记账口径与产物逐字节不变。
"""
from __future__ import annotations

import csv
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from . import alert as alert_mod
from . import paths as paths_mod

DIMENSIONS = ("goal", "team", "agent")
DEFAULT_LIMIT = 300000
DEFAULT_CONFIG_PATH = Path("config") / "budget.yaml"
DEFAULT_SHADOW_LOG = Path("reports") / "budget_shadow.jsonl"
BUDGET_ACTIONS = [
    "查看影子日志 reports/budget_shadow.jsonl 的用量/上限/比值，校准 config/budget.yaml 阈值",
    "影子模式只告警不熔断；enforce=true 的硬顶熔断留到 V14 验证",
]


class BudgetConfigError(ValueError):
    """预算配置非法。"""


def _now_iso(now=None) -> str:
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_config() -> dict:
    return {
        "version": 1,
        "enforce": False,
        "unit": "tokens",
        "alert_threshold": 0.8,
        "over_limit_ratio": 1.0,
        "level": "warning",
        "shadow_log": str(DEFAULT_SHADOW_LOG),
        "limits": {
            "goal": {"default": DEFAULT_LIMIT},
            "team": {"default": DEFAULT_LIMIT},
            "agent": {"default": DEFAULT_LIMIT},
        },
        "valid": False,
        "errors": [],
        "fallback": True,
        "source": "",
    }


def _locate_config(path=None, root=None) -> Path:
    if path not in (None, ""):
        return Path(path)
    if root not in (None, ""):
        return Path(root) / DEFAULT_CONFIG_PATH
    cwd_candidate = Path.cwd() / DEFAULT_CONFIG_PATH
    if cwd_candidate.exists():
        return cwd_candidate
    return Path(__file__).resolve().parent.parent / DEFAULT_CONFIG_PATH


def _as_ratio(value, field: str, errors: list) -> float:
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        errors.append(f"{field} 必须是数值：{value!r}")
        return 0.8
    if ratio <= 0:
        errors.append(f"{field} 必须 > 0：{value!r}")
        return 0.8
    return ratio


def _as_bool(value, field: str, errors: list) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
    errors.append(f"{field} 必须是布尔值：{value!r}")
    return False


def validate_budget_config(raw) -> tuple[bool, list[str], dict]:
    """校验预算配置：返回 (ok, errors, normalized)。非法回退默认影子配置。"""
    errors: list[str] = []
    if not isinstance(raw, dict) or not raw:
        return False, ["预算配置为空或不是映射"], _default_config()
    enforce = _as_bool(raw.get("enforce", False), "enforce", errors)
    threshold = _as_ratio(raw.get("alert_threshold", 0.8),
                          "alert_threshold", errors)
    over_ratio = _as_ratio(raw.get("over_limit_ratio", 1.0),
                           "over_limit_ratio", errors)
    if over_ratio < threshold:
        errors.append("over_limit_ratio 不能小于 alert_threshold")
    limits_raw = raw.get("limits")
    limits: dict = {}
    if not isinstance(limits_raw, dict):
        errors.append("limits 必须是映射（含 goal/team/agent）")
        limits_raw = {}
    for dim in DIMENSIONS:
        section = limits_raw.get(dim)
        if not isinstance(section, dict) or not section:
            errors.append(f"limits.{dim} 必须是非空映射")
            continue
        norm_section: dict = {}
        for key, val in section.items():
            try:
                number = int(val)
            except (TypeError, ValueError):
                errors.append(f"limits.{dim}.{key} 必须是整数：{val!r}")
                continue
            if number <= 0:
                errors.append(f"limits.{dim}.{key} 必须 > 0：{val!r}")
                continue
            norm_section[str(key)] = number
        if "default" not in norm_section:
            errors.append(f"limits.{dim} 缺少 default 上限")
        limits[dim] = norm_section
    if errors:
        fallback = _default_config()
        fallback["errors"] = errors
        return False, errors, fallback
    return True, [], {
        "version": raw.get("version", 1),
        "enforce": enforce,
        "unit": str(raw.get("unit") or "tokens"),
        "alert_threshold": threshold,
        "over_limit_ratio": over_ratio,
        "level": str(raw.get("level") or "warning"),
        "shadow_log": str(raw.get("shadow_log") or DEFAULT_SHADOW_LOG),
        "limits": limits,
        "valid": True,
        "errors": [],
        "fallback": False,
        "source": "",
    }


def load_budget_config(path=None, root=None, force: bool = False) -> dict:
    """加载预算配置；缺失/空/非法一律回退默认影子配置（enforce=false），不抛异常。

    每次调用直接读文件（配置很小），天然热加载；``force`` 仅为接口一致性保留。
    """
    cfg_path = _locate_config(path, root)
    raw = None
    try:
        if cfg_path.is_file():
            text = cfg_path.read_text(encoding="utf-8-sig")
            raw = paths_mod.parse_simple_yaml(text) if text.strip() else {}
    except (OSError, ValueError):
        raw = None
    ok, errors, model = validate_budget_config(raw)
    model["source"] = str(cfg_path)
    if not ok:
        model["valid"] = False
        model["fallback"] = True
        model["errors"] = errors
    return model


def resolve_limits(config: dict, goal=None, team=None, agent=None) -> dict:
    """解析三维归属对应上限：精确 key 优先，缺省回落该级 default。"""
    keys = {"goal": str(goal or "default"),
            "team": str(team or "default"),
            "agent": str(agent or "default")}
    limits = (config or {}).get("limits") or {}
    out = {}
    for dim in DIMENSIONS:
        section = limits.get(dim) or {}
        limit = section.get(keys[dim], section.get("default",
                                                   DEFAULT_LIMIT))
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
        out[dim] = {"key": keys[dim], "limit": limit}
    return out


def read_shadow_log(shadow_log) -> list[dict]:
    """读影子日志（JSONL），损坏行跳过（日志只用于校准，不阻塞主流程）。"""
    path = Path(shadow_log)
    if not path.exists():
        return []
    entries: list[dict] = []
    for line in path.read_text(encoding="utf-8-sig",
                                errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict) and item.get("kind", "budget_meter") == \
                "budget_meter":
            entries.append(item)
    return entries


def _cumulative(entries: list[dict]) -> dict:
    totals = {dim: {} for dim in DIMENSIONS}
    for item in entries:
        delta = int(item.get("tokens_delta", 0) or 0)
        for dim in DIMENSIONS:
            key = str(item.get(dim) or "default")
            totals[dim][key] = totals[dim].get(key, 0) + delta
    return totals


def _attach_budget_snapshot(circuit_breaker, details: dict) -> dict | None:
    """把预算超限维度写进熔断快照与状态（快照必须可核对 goal/team/agent）。"""
    if not isinstance(details, dict) or not details:
        return None
    state = getattr(circuit_breaker, "state", None)
    if not isinstance(state, dict):
        state = {}
    snapshot_path = state.get("snapshot_path")
    updated = None
    if snapshot_path:
        try:
            snap_path = Path(str(snapshot_path))
            payload = {}
            if snap_path.is_file():
                payload = json.loads(snap_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                payload = {}
            payload["budget"] = dict(details)
            payload["budget_over_dimensions"] = list(
                details.get("over_dimensions") or [])
            payload["over_dimensions"] = list(
                details.get("over_dimensions") or [])
            snap_path.parent.mkdir(parents=True, exist_ok=True)
            snap_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8")
            updated = str(snap_path)
        except (OSError, ValueError, TypeError):
            updated = None
    raw_state = getattr(circuit_breaker, "_state", None)
    if isinstance(raw_state, dict):
        try:
            raw_state["budget"] = dict(details)
            raw_state["budget_over_dimensions"] = list(
                details.get("over_dimensions") or [])
            save = getattr(circuit_breaker, "_save", None)
            if callable(save):
                save()
        except Exception:  # noqa: BLE001 - 状态附加失败不影响已触发的熔断
            pass
    return updated


def _trip_breaker(circuit_breaker, reason: str, now=None,
                  details: dict | None = None) -> bool:
    """enforce=true 超限时触发熔断：优先 CircuitBreaker._trip（立即熔断）。

    ``details`` 为预算维度快照（goal/team/agent 的 used/limits/ratios 与
    over_dimensions）；熔断成功后附加进快照与状态，便于审计核对。
    """
    if circuit_breaker is None:
        return False
    try:
        if hasattr(circuit_breaker, "_trip"):
            circuit_breaker._trip(reason, now=now)
        elif hasattr(circuit_breaker, "record_alert"):
            circuit_breaker.record_alert(reason, now=now)
        elif callable(circuit_breaker):
            circuit_breaker(reason)
        else:
            return False
        state = getattr(circuit_breaker, "state", None)
        tripped = (bool(state.get("open")) if isinstance(state, dict)
                   else bool(getattr(circuit_breaker, "is_open", False)))
        if tripped and details:
            _attach_budget_snapshot(circuit_breaker, details)
        return tripped
    except Exception:  # noqa: BLE001 - 熔断失败不吞告警/不崩计量
        return False


def _emit_alert(level: str, title: str, message: str, *, details: dict,
                alerts_path, log_file, idempotency_key: str, now=None) -> dict:
    result = alert_mod.send_alert(
        level, title, message, details=details, alerts_path=alerts_path,
        log_file=log_file, kind="budget", actions=list(BUDGET_ACTIONS),
        idempotency_key=idempotency_key, dedup_window_minutes=0, now=now)
    return {"alert": result.get("alert", {}),
            "local_ok": result.get("local_ok", False),
            "idempotency_key": idempotency_key}


def meter_usage(*, tokens: int, goal=None, team=None, agent=None,
                config=None, shadow_log=None, alerts_path="alerts.jsonl",
                log_file="beacon.log", circuit_breaker=None,
                config_path=None, root=None, now=None,
                project: str = "") -> dict:
    """记录一次用量并做三级预算判定（影子模式默认只告警不熔断）。

    返回判定 dict：``{ok, enforce, tripped, tokens_delta, dimensions, limits,
    used, ratios, over_dimensions, warning_dimensions, alerts, entry,
    shadow_log}``；同时把一条 ``kind=budget_meter`` 影子日志追加到
    ``shadow_log``（含 goal/team/agent 三维归属）。
    """
    if not isinstance(config, dict):
        config = load_budget_config(path=config_path, root=root)
    enforce = bool(config.get("enforce", False))
    threshold = float(config.get("alert_threshold", 0.8))
    over_ratio = float(config.get("over_limit_ratio", 1.0))
    config_root = Path(root) if root not in (None, "") else None
    log_path = Path(shadow_log) if shadow_log not in (None, "") else (
        (config_root / str(config.get("shadow_log") or DEFAULT_SHADOW_LOG))
        if config_root is not None
        else Path(str(config.get("shadow_log") or DEFAULT_SHADOW_LOG)))
    goals = {"goal": str(goal or "default"), "team": str(team or "default"),
             "agent": str(agent or "default")}
    try:
        delta = int(tokens or 0)
    except (TypeError, ValueError):
        delta = 0
    if delta < 0:
        delta = 0
    prior = _cumulative(read_shadow_log(log_path))
    limits = resolve_limits(config, goals["goal"], goals["team"],
                            goals["agent"])
    used: dict = {}
    ratios: dict = {}
    over_dims: list[str] = []
    warn_dims: list[str] = []
    alerts: list[dict] = []
    ts = _now_iso(now)
    seq_hash = hashlib.sha1(
        f"{ts}|{goals['goal']}|{goals['team']}|{goals['agent']}|{delta}"
        f"|{len(read_shadow_log(log_path))}".encode("utf-8")).hexdigest()[:12]

    for dim in DIMENSIONS:
        key = goals[dim]
        limit = int(limits[dim]["limit"])
        prev = int(prior[dim].get(key, 0))
        new_total = prev + delta
        used[dim] = {"key": key, "used": new_total, "limit": limit}
        ratio = (new_total / limit) if limit > 0 else None
        ratios[dim] = round(ratio, 6) if ratio is not None else None
        if ratio is None:
            continue
        if ratio >= over_ratio:
            over_dims.append(dim)
            alerts.append(_emit_alert(
                "critical",
                f"预算超限（影子模式）：{dim}={key}",
                f"{dim} {key} 累计 {new_total} / 预算 {limit}"
                f"（{ratio:.0%}，本次 +{delta}），enforce={enforce}",
                details={"dimension": dim, "key": key,
                         "used": new_total, "limit": limit,
                         "ratio": round(ratio, 6), "tokens_delta": delta,
                         "goal": goals["goal"], "team": goals["team"],
                         "agent": goals["agent"], "enforce": enforce,
                         "mode": "enforce" if enforce else "shadow"},
                alerts_path=alerts_path, log_file=log_file,
                idempotency_key=f"budget:over:{dim}:{key}:{seq_hash}",
                now=now))
        elif ratio >= threshold:
            prev_ratio = (prev / limit) if limit > 0 else 0.0
            if prev_ratio < threshold:
                warn_dims.append(dim)
                alerts.append(_emit_alert(
                    str(config.get("level") or "warning"),
                    f"预算告警阈值：{dim}={key}",
                    f"{dim} {key} 累计 {new_total} / 预算 {limit}"
                    f"（{ratio:.0%} ≥ 阈值 {threshold:.0%}，本次 +{delta}）",
                    details={"dimension": dim, "key": key,
                             "used": new_total, "limit": limit,
                             "ratio": round(ratio, 6),
                             "tokens_delta": delta,
                             "goal": goals["goal"], "team": goals["team"],
                             "agent": goals["agent"], "enforce": enforce,
                             "mode": "enforce" if enforce else "shadow"},
                    alerts_path=alerts_path, log_file=log_file,
                    idempotency_key=f"budget:warn:{dim}:{key}:{seq_hash}",
                    now=now))

    tripped = False
    action = "ok"
    if over_dims:
        if enforce:
            # 硬顶（V14 预留）：enforce=true 超限必须熔断
            reason = ("预算超限（enforce=true）："
                      + ", ".join(f"{d}={goals[d]}" for d in over_dims)
                      + f" 本次 +{delta} token")
            budget_details = {
                "enforce": True,
                "dimensions": dict(goals),
                "over_dimensions": list(over_dims),
                "used": {dim: used[dim]["used"] for dim in DIMENSIONS},
                "limits": {dim: limits[dim]["limit"] for dim in DIMENSIONS},
                "ratios": dict(ratios),
                "tokens_delta": delta,
            }
            tripped = _trip_breaker(circuit_breaker, reason, now=now,
                                    details=budget_details)
            action = "enforce_trip" if tripped else "enforce_trip_failed"
        else:
            # 影子模式：只告警不熔断，绝不调用 circuit_breaker
            action = "shadow_alert"
    elif alerts:
        action = "threshold_warning"

    entry = {
        "ts": ts,
        "kind": "budget_meter",
        "goal": goals["goal"],
        "team": goals["team"],
        "agent": goals["agent"],
        "tokens_delta": delta,
        "used": {dim: used[dim]["used"] for dim in DIMENSIONS},
        "limits": {dim: limits[dim]["limit"] for dim in DIMENSIONS},
        "ratios": ratios,
        "threshold": threshold,
        "over_ratio": over_ratio,
        "over_limit": bool(over_dims),
        "over_dimensions": over_dims,
        "warning_dimensions": warn_dims,
        "enforce": enforce,
        "action": action,
        "tripped": tripped,
        "alert_count": len(alerts),
        "alerts": [{"level": a["alert"].get("level"),
                    "title": a["alert"].get("title"),
                    "idempotency_key": a.get("idempotency_key")}
                   for a in alerts],
    }
    if project:
        entry["project"] = str(project)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return {
        "ok": True,
        "enforce": enforce,
        "tripped": tripped,
        "action": action,
        "tokens_delta": delta,
        "dimensions": goals,
        "limits": {dim: limits[dim]["limit"] for dim in DIMENSIONS},
        "used": {dim: used[dim]["used"] for dim in DIMENSIONS},
        "ratios": ratios,
        "over_dimensions": over_dims,
        "warning_dimensions": warn_dims,
        "alerts": alerts,
        "entry": entry,
        "shadow_log": str(log_path),
    }


def meter_tokens(tokens: int, config=None, **kwargs) -> dict:
    """纯 token 计量别名（供 meter/ledger 接入）。"""
    kwargs.pop("tokens", None)
    return meter_usage(tokens=tokens, config=config, **kwargs)


def export_shadow_log(shadow_log=None, out_path=None, fmt: str = "jsonl",
                      *, root=None, config=None) -> dict:
    """导出影子日志供阈值校准：每条含 goal/team/agent 三维归属。

    返回 ``{"count", "entries", "dimensions", "out_path", "format"}``；
    ``out_path`` 给定时按后缀/``fmt`` 写 jsonl/json/csv。
    """
    if shadow_log in (None, ""):
        if not isinstance(config, dict):
            config = load_budget_config(root=root)
        rel = str(config.get("shadow_log") or DEFAULT_SHADOW_LOG)
        shadow_log = (Path(root) / rel) if root not in (None, "") else Path(rel)
    entries = read_shadow_log(shadow_log)
    # 兜底：每条都必须带三维归属（缺失写 default，不丢记录）
    for entry in entries:
        for dim in DIMENSIONS:
            if not entry.get(dim):
                entry[dim] = "default"
    dims = {dim + "s": sorted({str(e[dim]) for e in entries})
            for dim in DIMENSIONS}
    written = None
    if out_path not in (None, ""):
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        kind = (fmt or out.suffix.lstrip(".") or "jsonl").lower()
        if kind == "csv":
            cols = ["ts", "goal", "team", "agent", "tokens_delta",
                    "over_limit", "action", "enforce", "tripped",
                    "alert_count"]
            with out.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=cols,
                                        extrasaction="ignore")
                writer.writeheader()
                for e in entries:
                    row = {k: e.get(k, "") for k in cols}
                    row["over_limit"] = ("true" if row["over_limit"]
                                         else "false") if "over_limit" in e else ""
                    row["enforce"] = ("true" if row["enforce"]
                                      else "false") if "enforce" in e else ""
                    row["tripped"] = ("true" if row["tripped"]
                                      else "false") if "tripped" in e else ""
                    writer.writerow(row)
        elif kind == "json":
            out.write_text(json.dumps(entries, ensure_ascii=False, indent=2),
                           encoding="utf-8")
        else:
            with out.open("w", encoding="utf-8") as fh:
                for e in entries:
                    fh.write(json.dumps(e, ensure_ascii=False) + "\n")
        written = str(out)
    return {"count": len(entries), "entries": entries, "dimensions": dims,
            "out_path": written,
            "format": (fmt or "jsonl")}
