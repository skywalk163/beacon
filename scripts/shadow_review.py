#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 影子期到期评估（T-1333，只读）。

读取：
- 预算影子流水 ``<root>/reports/budget_shadow.jsonl``（kind=budget_meter）；
- 知识注入影子日志 ``<root>/reports/knowledge_inject_shadow.jsonl``；
- 当前开关值：``config/budget.yaml`` 的 ``enforce`` 与 ``KNOWLEDGE_INJECT_ENABLED``；
- 网关配置（数据根 ``beacon.yaml`` 或仓库 ``config/beacon.yaml``）：是否 mock/已恢复；
- 日历时间（``--as-of``，默认当前 UTC）与 runbook 固定阈值（336h / 5% / 14 夜）。

约束：**全程只读**，不写任何文件，不修改环境变量/配置/开关，不自动开启任何能力。
输出结构化 JSON（``--json``）或中文文本；快照/结论由人手写入文档，脚本不落盘。

用法：
    python scripts/shadow_review.py [--root DATA_ROOT] [--config BUDGET_YAML]
                                    [--gateway-config YAML] [--as-of ISO] [--json]
退出码：0=评估完成（结论看 recommendation）；2=参数/读取错误。
"""
from __future__ import annotations

import sys

# 只读脚本：禁止 Python 写 __pycache__。
sys.dont_write_bytecode = True

import argparse  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402
from urllib.parse import urlsplit, urlunsplit  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
HOURS_THRESHOLD = 336.0          # 影子期 336h（两周）
MISDECOMPOSE_THRESHOLD = 0.05    # runbook §7.2：严格小于 5%
KNOWLEDGE_MIN_NIGHTS = 14        # knowledge_inject.canary_ready 默认连续夜数
BUDGET_LOG_REL = Path("reports") / "budget_shadow.jsonl"
KNOWLEDGE_LOG_REL = Path("reports") / "knowledge_inject_shadow.jsonl"
SCHEMA = "beacon.shadow_review.v1"
_MOCK_WORDS = ("mock", "fake", "synthetic", "fixture", "模拟", "假数据")
_MOCK_KEYS = ("mock", "is_mock", "synthetic", "is_synthetic", "fixture")
_MODEL_KEYS = ("model", "llm_model", "provider", "source")


def _parse_iso(text: str) -> datetime | None:
    if not text:
        return None
    raw = str(text).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _round(value, digits: int = 4):
    if value is None:
        return None
    return round(float(value), digits)


def _sanitize_url(url: str) -> str:
    """去掉 userinfo/query/fragment，避免把凭据/密钥带进输出。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return re.sub(r"//[^/@]+@", "//", raw.split("?", 1)[0])


def _read_yaml_scalars(path: Path) -> dict:
    """只读顶层 key: value 标量（够读 llm_url/llm_model 等；不写文件）。"""
    out: dict = {}
    if not path.is_file():
        return out
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        if line[:1].isspace():
            continue
        key, _, val = stripped.partition(":")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        out[key.strip()] = val
    return out


def _read_jsonl(path: Path) -> tuple[list[dict], int]:
    rows: list[dict] = []
    bad = 0
    if not path.is_file():
        return rows, bad
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return rows, bad
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            bad += 1
            continue
        if isinstance(item, dict):
            rows.append(item)
        else:
            bad += 1
    return rows, bad


def _is_mock_row(row: dict) -> bool:
    for key in _MOCK_KEYS:
        val = row.get(key)
        if val is True:
            return True
        if isinstance(val, str) and val.strip().lower() in ("1", "true", "yes", "on"):
            return True
    for key in _MODEL_KEYS:
        val = row.get(key)
        if isinstance(val, str):
            low = val.lower()
            if any(word in low for word in _MOCK_WORDS):
                return True
    return False


def _find_default_data_root() -> Path:
    """默认数据根：从仓库向上找 .beacon-data（worktree 也能找到主数据根）。"""
    for base in [REPO_ROOT, *REPO_ROOT.parents]:
        candidate = base / ".beacon-data"
        if candidate.is_dir():
            return candidate
    return REPO_ROOT


def _find_main_repo_root() -> Path | None:
    """worktree 场景下定位主仓（含 beacon/reports）；找不到返回 None。"""
    for base in REPO_ROOT.parents:
        if (base / "beacon" / "reports").is_dir() and base != REPO_ROOT:
            return base / "beacon"
    return None


def _resolve_switch_configs(root: Path, budget_config: str, gateway_config: str,
                            explicit_root: bool) -> dict:
    """定位配置；--root 显式给出时优先 root 下配置，否则回落仓内真实配置。"""
    if budget_config:
        budget_path = Path(budget_config)
    else:
        candidates = []
        if explicit_root:
            candidates.append(root / "config" / "budget.yaml")
            candidates.append(root / "budget.yaml")
        candidates.extend([REPO_ROOT / "config" / "budget.yaml"])
        budget_path = next((p for p in candidates if p.is_file()), candidates[-1])

    if gateway_config:
        gateway_path = Path(gateway_config)
    else:
        candidates = []
        if explicit_root:
            candidates.extend([root / "beacon.yaml", root / "config" / "beacon.yaml"])
        else:
            candidates.append(_find_default_data_root() / "beacon.yaml")
        candidates.extend([REPO_ROOT / "config" / "beacon.yaml",
                           REPO_ROOT / "config" / "beacon.example.yaml"])
        gateway_path = next((p for p in candidates if p.is_file()), candidates[-1])
    # 示例配置（beacon.example.yaml）不是真实部署配置，不能当作「网关已恢复」的证据。
    gateway_is_example = gateway_path.name == "beacon.example.yaml"
    return {"budget_config": budget_path, "gateway_config": gateway_path,
            "gateway_is_example": gateway_is_example}


def _load_budget_switch(config_path: Path) -> dict:
    """当前预算硬顶开关值（复用 beacon.budget 的校验口径，只读）。"""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    try:
        from beacon import budget as budget_mod  # noqa: E402
        cfg = budget_mod.load_budget_config(path=config_path)
        return {
            "enforce": bool(cfg.get("enforce", False)),
            "mode": "enforce" if cfg.get("enforce") else "shadow",
            "valid": bool(cfg.get("valid", False)),
            "fallback": bool(cfg.get("fallback", False)),
            "source": str(config_path),
            "alert_threshold": cfg.get("alert_threshold"),
            "over_limit_ratio": cfg.get("over_limit_ratio"),
            "errors": list(cfg.get("errors") or []),
        }
    except Exception as exc:  # noqa: BLE001 - 读取失败如实报，绝不改开关
        return {
            "enforce": None, "mode": "unknown", "valid": False,
            "fallback": True, "source": str(config_path),
            "errors": [f"load_failed:{type(exc).__name__}:{exc}"],
        }


def _load_knowledge_switch(env: dict | None = None) -> dict:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    try:
        from beacon import knowledge_inject as kinj  # noqa: E402
        mode = kinj.inject_mode(env)
    except Exception:  # noqa: BLE001
        raw = (env or os.environ).get("KNOWLEDGE_INJECT_ENABLED")
        if raw is None:
            raw = (env or os.environ).get("BEACON_KNOWLEDGE_INJECT_ENABLED")
        mode = "on" if str(raw or "off").strip().lower() in (
            "1", "on", "true", "yes", "enabled") else "off"
    raw_env = (env or os.environ).get("KNOWLEDGE_INJECT_ENABLED")
    if raw_env is None:
        raw_env = (env or os.environ).get("BEACON_KNOWLEDGE_INJECT_ENABLED")
    return {
        "mode": mode,
        "enabled": mode == "on",
        "env_var": "KNOWLEDGE_INJECT_ENABLED",
        "value": str(raw_env) if raw_env is not None else "(unset→off)",
        "source": "env" if raw_env is not None else "default_off",
    }


def _load_gateway(gateway_path: Path, env: dict | None = None, *,
                  is_example: bool = False) -> dict:
    """网关/模型来源：判断是否 mock、是否恢复真实网关（只读）。"""
    env = os.environ if env is None else env
    scalars = _read_yaml_scalars(gateway_path)
    url = env.get("BEACON_LLM_URL") or scalars.get("llm_url") or ""
    model = env.get("BEACON_LLM_MODEL") or scalars.get("llm_model") or ""
    low_model = str(model).lower()
    low_url = str(url).lower()
    mock_reasons: list[str] = []
    if not model:
        mock_reasons.append("llm_model_missing")
    if any(word in low_model for word in _MOCK_WORDS):
        mock_reasons.append(f"llm_model_mock:{model}")
    if any(word in low_url for word in _MOCK_WORDS) or ":18099" in low_url:
        mock_reasons.append("llm_url_points_to_mock_port")
    is_mock = bool(model) and bool(mock_reasons)
    if is_example:
        mock_reasons.append("gateway_config_is_example")
    if not model or is_example:
        restored = False
    else:
        restored = not is_mock
    return {
        "mock": is_mock,
        "restored": restored,
        "llm_model": str(model),
        "llm_url": _sanitize_url(str(url)),
        "source": str(gateway_path),
        "source_is_example": bool(is_example),
        "reasons": mock_reasons,
    }


def _summarize_budget(rows: list[dict], log_path: Path, as_of: datetime) -> dict:
    entries = [r for r in rows
               if r.get("kind", "budget_meter") == "budget_meter"]
    mock_entries = [r for r in entries if _is_mock_row(r)]
    real_entries = [r for r in entries if not _is_mock_row(r)]
    ts_list = [t for t in (_parse_iso(r.get("ts", "")) for r in real_entries)
               if t is not None]
    first_ts = min(ts_list) if ts_list else None
    last_ts = max(ts_list) if ts_list else None
    hours = ((last_ts - first_ts).total_seconds() / 3600.0
             if first_ts and last_ts else 0.0)
    nights = sorted({str(r.get("night") or str(r.get("ts") or "")[:10])
                     for r in real_entries
                     if (r.get("night") or r.get("ts"))})
    over_limit_count = sum(1 for r in real_entries if r.get("over_limit"))
    warning_count = sum(1 for r in real_entries
                        if r.get("action") == "threshold_warning"
                        or bool(r.get("warning_dimensions")))
    enforce_trip_count = sum(1 for r in real_entries
                             if r.get("tripped") or r.get("action") == "enforce_trip")
    actions: dict[str, int] = {}
    for row in real_entries:
        action = str(row.get("action") or "unknown")
        actions[action] = actions.get(action, 0) + 1
    tokens_total = sum(int(r.get("tokens_delta", 0) or 0) for r in real_entries)
    expiry_at = (first_ts + timedelta(hours=HOURS_THRESHOLD)
                 if first_ts else None)
    remaining_hours = max(0.0, HOURS_THRESHOLD - hours)
    return {
        "log": str(log_path),
        "exists": log_path.is_file(),
        "entries_total": len(entries),
        "real_entries": len(real_entries),
        "mock_entries": len(mock_entries),
        "mock_only": bool(entries) and not real_entries,
        "first_ts": _iso(first_ts),
        "last_ts": _iso(last_ts),
        "hours_accumulated": _round(hours, 2),
        "nights": nights,
        "nights_count": len(nights),
        "coverage": {
            "hours": _round(hours / HOURS_THRESHOLD),
            "nights": _round(len(nights) / KNOWLEDGE_MIN_NIGHTS),
        },
        "over_limit_count": over_limit_count,
        "warning_count": warning_count,
        "enforce_trip_count": enforce_trip_count,
        "tokens_delta_total": tokens_total,
        "action_counts": actions,
        "expiry_at": _iso(expiry_at),
        "expired": hours >= HOURS_THRESHOLD,
        "remaining_hours": _round(remaining_hours, 2),
        "calendar_expired": bool(expiry_at and as_of >= expiry_at),
        "calendar_remaining_hours": _round(max(
            0.0, (expiry_at - as_of).total_seconds() / 3600.0)
            if expiry_at else HOURS_THRESHOLD, 2),
    }


def _summarize_knowledge(rows: list[dict], log_path: Path, as_of: datetime) -> dict:
    mock_rows = [r for r in rows if _is_mock_row(r)]
    real_rows = [r for r in rows if not _is_mock_row(r)]
    ts_list = [t for t in (_parse_iso(r.get("ts", "")) for r in real_rows)
               if t is not None]
    first_ts = min(ts_list) if ts_list else None
    last_ts = max(ts_list) if ts_list else None
    hours = ((last_ts - first_ts).total_seconds() / 3600.0
             if first_ts and last_ts else 0.0)

    by_night: dict[str, dict] = {}
    by_entry: dict[str, int] = {}
    records_with_candidates = 0
    candidate_refs = 0
    rate_samples: list[float] = []
    rate_missing = 0
    for row in real_rows:
        night = str(row.get("night") or str(row.get("ts") or "")[:10])
        if night:
            info = by_night.setdefault(
                night, {"has_ref": False, "mode_on": False, "applied_ref": False})
        else:
            info = {"has_ref": False, "mode_on": False, "applied_ref": False}
        candidates = row.get("candidates") if isinstance(row.get("candidates"), list) else []
        if candidates:
            records_with_candidates += 1
            candidate_refs += len(candidates)
            info["has_ref"] = True
        if row.get("mode") == "on":
            info["mode_on"] = True
            if row.get("applied") and candidates:
                info["applied_ref"] = True
        for cand in candidates:
            cid = str((cand or {}).get("id") or "") if isinstance(cand, dict) else ""
            if cid:
                by_entry[cid] = by_entry.get(cid, 0) + 1
        rate = row.get("misdecompose_rate")
        if isinstance(rate, bool):
            rate = None
        if isinstance(rate, (int, float)):
            value = float(rate)
            rate_samples.append(value)
            if value >= MISDECOMPOSE_THRESHOLD:
                info["degraded"] = True
        else:
            rate_missing += 1

    nights_all = sorted(by_night)
    nights_with_refs = sorted(d for d, v in by_night.items() if v["has_ref"])
    degraded_nights = sorted(d for d, v in by_night.items() if v.get("degraded"))
    # 连续夜：以最新有引用夜结尾，按自然日连续，且该夜误拆率 < 5%
    streak = 0
    prev_date = None
    for night in nights_with_refs:
        if night in degraded_nights:
            prev_date = None
            streak = 0
            continue
        try:
            cur = datetime.strptime(night, "%Y-%m-%d").date()
        except ValueError:
            continue
        if prev_date is not None and (cur - prev_date).days == 1:
            streak += 1
        else:
            streak = 1
        prev_date = cur

    max_rate = max(rate_samples) if rate_samples else None
    min_rate = min(rate_samples) if rate_samples else None
    avg_rate = (sum(rate_samples) / len(rate_samples)) if rate_samples else None
    over_count = sum(1 for r in rate_samples if r >= MISDECOMPOSE_THRESHOLD)
    mis_ok = None if not rate_samples else over_count == 0
    expiry_at = (first_ts + timedelta(hours=HOURS_THRESHOLD)
                 if first_ts else None)
    remaining_hours = max(0.0, HOURS_THRESHOLD - hours)
    return {
        "log": str(log_path),
        "exists": log_path.is_file(),
        "records_total": len(rows),
        "real_records": len(real_rows),
        "mock_records": len(mock_rows),
        "mock_only": bool(rows) and not real_rows,
        "first_ts": _iso(first_ts),
        "last_ts": _iso(last_ts),
        "hours_accumulated": _round(hours, 2),
        "nights": nights_all,
        "nights_count": len(nights_all),
        "nights_with_refs": len(nights_with_refs),
        "nights_with_refs_list": nights_with_refs,
        "coverage": {
            "hours": _round(hours / HOURS_THRESHOLD),
            "nights": _round(len(nights_all) / KNOWLEDGE_MIN_NIGHTS),
            "candidate_nights": _round(
                len(nights_with_refs) / len(nights_all)) if nights_all else 0.0,
        },
        "records_with_candidates": records_with_candidates,
        "candidate_refs": candidate_refs,
        "candidate_coverage": _round(
            records_with_candidates / len(real_rows)) if real_rows else 0.0,
        "by_entry": dict(sorted(by_entry.items(), key=lambda kv: (-kv[1], kv[0]))),
        "misdecompose": {
            "threshold": MISDECOMPOSE_THRESHOLD,
            "sample_count": len(rate_samples),
            "missing_count": rate_missing,
            "over_threshold_count": over_count,
            "max_rate": _round(max_rate),
            "min_rate": _round(min_rate),
            "avg_rate": _round(avg_rate),
            "ok": mis_ok,
            "degraded_nights": degraded_nights,
        },
        "misdecompose_rate": _round(max_rate),
        "streak_nights": streak,
        "min_nights": KNOWLEDGE_MIN_NIGHTS,
        "nights_criterion_ok": streak >= KNOWLEDGE_MIN_NIGHTS,
        "expiry_at": _iso(expiry_at),
        "expired": hours >= HOURS_THRESHOLD,
        "remaining_hours": _round(remaining_hours, 2),
        "calendar_expired": bool(expiry_at and as_of >= expiry_at),
        "calendar_remaining_hours": _round(max(
            0.0, (expiry_at - as_of).total_seconds() / 3600.0)
            if expiry_at else HOURS_THRESHOLD, 2),
    }


def evaluate(*, root: str | Path | None = None, budget_config: str = "",
             gateway_config: str = "", as_of: str | None = None,
             env: dict | None = None) -> dict:
    """只读评估入口（返回 dict，不写任何文件）。"""
    explicit_root = root not in (None, "")
    if explicit_root:
        root_path = Path(root).resolve()
    else:
        root_path = _find_default_data_root()
    as_of_dt = _parse_iso(as_of) if as_of else datetime.now(timezone.utc)
    if as_of_dt is None:
        raise ValueError(f"--as-of 不是合法 ISO 时间: {as_of!r}")

    configs = _resolve_switch_configs(root_path, budget_config, gateway_config,
                                      explicit_root)
    switches = {
        "budget": _load_budget_switch(configs["budget_config"]),
        "knowledge_inject": _load_knowledge_switch(env),
    }
    gateway = _load_gateway(configs["gateway_config"], env,
                            is_example=bool(configs.get("gateway_is_example")))

    def _locate(rel: Path) -> tuple[Path, bool]:
        primary = root_path / rel
        if primary.is_file() or explicit_root:
            return primary, False
        legacy = REPO_ROOT / rel
        if legacy.is_file():
            return legacy, True
        main_repo = _find_main_repo_root()
        if main_repo is not None and (main_repo / rel).is_file():
            return main_repo / rel, True
        return primary, False

    budget_path, budget_legacy = _locate(BUDGET_LOG_REL)
    knowledge_path, knowledge_legacy = _locate(KNOWLEDGE_LOG_REL)
    budget_rows, budget_bad = _read_jsonl(budget_path)
    knowledge_rows, knowledge_bad = _read_jsonl(knowledge_path)
    budget_summary = _summarize_budget(budget_rows, budget_path, as_of_dt)
    budget_summary["legacy_location"] = budget_legacy
    budget_summary["bad_lines"] = budget_bad
    knowledge_summary = _summarize_knowledge(knowledge_rows, knowledge_path, as_of_dt)
    knowledge_summary["legacy_location"] = knowledge_legacy
    knowledge_summary["bad_lines"] = knowledge_bad

    budget_shadow_open = switches["budget"].get("enforce") is False
    knowledge_shadow_open = not switches["knowledge_inject"].get("enabled", False)
    required = []
    if budget_shadow_open:
        required.append("budget")
    if knowledge_shadow_open:
        required.append("knowledge_inject")

    missing: list[str] = []
    if gateway["mock"]:
        missing.append("gateway_mock_not_calibratable")
    if gateway.get("source_is_example"):
        missing.append("gateway_config_missing_or_example")
    if not gateway["restored"]:
        missing.append("gateway_not_restored")
    if budget_shadow_open and (not budget_summary["exists"]
                               or budget_summary["real_entries"] == 0):
        missing.append("budget_shadow_log_missing_or_empty")
    if knowledge_shadow_open:
        if not knowledge_summary["exists"] or knowledge_summary["real_records"] == 0:
            missing.append("knowledge_shadow_log_missing_or_empty")
        elif knowledge_summary["candidate_refs"] == 0:
            missing.append("knowledge_no_candidate_refs")

    expired_flags = []
    for name in required:
        summary = budget_summary if name == "budget" else knowledge_summary
        expired_flags.append(bool(summary.get("expired")))
    all_expired = bool(required) and all(expired_flags)

    knowledge_checks: dict = {}
    if "knowledge_inject" in required:
        k = knowledge_summary
        knowledge_checks = {
            "hours_336": bool(k["expired"]),
            "nights_14": bool(k["nights_criterion_ok"]),
            "misdecompose_lt_5pct": k["misdecompose"]["ok"] is True,
            "candidate_refs_nonzero": k["candidate_refs"] > 0,
        }

    if not required:
        code, label = "no_pending_shadow_switches", "两个开关均已开启，无待评估影子开关（变更仍须用户拍板）"
        reasons = ["预算硬顶 enforce=true 且知识注入 on"]
    elif all_expired:
        blockers: list[str] = []
        if gateway["mock"]:
            blockers.append("数据来自 mock 联调，不作真实成本/到期校准依据")
        if not gateway["restored"]:
            blockers.append("真实 LLM 网关未恢复")
        if "knowledge_inject" in required:
            k = knowledge_summary
            if k["misdecompose"]["sample_count"] == 0:
                blockers.append("知识注入影子日志缺 misdecompose_rate 样本，无法证明误拆率<5%")
            elif k["misdecompose"]["ok"] is not True:
                blockers.append("知识注入误拆率未满足严格<5%")
            if not k["nights_criterion_ok"]:
                blockers.append(
                    f"知识注入连续有候选引用夜数 {k['streak_nights']}/{KNOWLEDGE_MIN_NIGHTS} 不足")
        if blockers:
            code, label = "insufficient_data_rerun", "数据不足需复跑（到期但校准证据不完整）"
            reasons = blockers
        else:
            code, label = "ready_for_release_review", "可进入放行评审（仍须用户拍板才可改开关）"
            reasons = ["影子期已满 336h 且真实数据/网关/误拆率条件满足"]
    else:
        blockers = list(missing)
        if blockers:
            code, label = "insufficient_data_rerun", "数据不足需复跑（mock/日志缺失/网关未恢复）"
            reasons = blockers
        else:
            code, label = "continue_observe", "继续观察（未满 336h）"
            reasons = []
            for name in required:
                summary = budget_summary if name == "budget" else knowledge_summary
                reasons.append(
                    f"{name} 累计影子 {summary['hours_accumulated']}h/336h，"
                    f"距到期还差 {summary['remaining_hours']}h")

    return {
        "schema": SCHEMA,
        "generated_at": _iso(as_of_dt),
        "root": str(root_path),
        "data_root_exists": root_path.is_dir(),
        "read_only": True,
        "auto_switch_change": False,
        "thresholds": {
            "shadow_hours": HOURS_THRESHOLD,
            "misdecompose_rate": MISDECOMPOSE_THRESHOLD,
            "knowledge_min_nights": KNOWLEDGE_MIN_NIGHTS,
        },
        "switches": switches,
        "gateway": gateway,
        "budget_shadow": budget_summary,
        "knowledge_inject": knowledge_summary,
        "required_shadow_switches": required,
        "conditions": {
            "expired": all_expired,
            "required_expired": dict(zip(required, expired_flags)),
            "gateway_restored": bool(gateway["restored"]),
            "gateway_mock": bool(gateway["mock"]),
            "real_model_data_required": True,
            "data_sufficient": not missing and (not all_expired or code == "ready_for_release_review"),
            "missing": missing,
            "knowledge_checks": knowledge_checks,
        },
        "recommendation": {
            "code": code,
            "label": label,
            "reasons": reasons,
            "human_approval_required": True,
        },
        "release_conditions": {
            "budget_enforce": [
                "影子期累计≥336h 且流水为真实模型/真实网关（mock 不计）",
                "三级预算告警/超限比值经过真实用量校准，超限影子仅告警不熔断且无漏记",
                "时间优先真实网关恢复后复跑校准，用户明确拍板后才可把 enforce 改为 true",
                "回滚：config/budget.yaml enforce 改回 false（配置热加载），确认 circuit_breaker 不再因预算触发并留审计",
            ],
            "knowledge_inject_on": [
                "影子期累计≥336h 且为真实模型/真实网关数据（mock 不计）",
                "连续≥14 夜有候选引用且无误拆劣化（同 verify_streak 口径：misdecompose_rate<5%，严格小于）",
                "双轨可见性/私有 0 泄漏回归通过，候选引用可追溯",
                "用户明确拍板后才可设 KNOWLEDGE_INJECT_ENABLED=on；回滚即时改回 off",
            ],
        },
    }


def render_text(report: dict) -> str:
    sw = report["switches"]
    gw = report["gateway"]
    b = report["budget_shadow"]
    k = report["knowledge_inject"]
    rec = report["recommendation"]
    lines = [
        f"灯台影子期到期评估（只读 · {report['generated_at']}）",
        f"数据根: {report['root']}",
        f"开关: 预算 enforce={sw['budget'].get('enforce')} ({sw['budget'].get('mode')}) / "
        f"知识注入 {sw['knowledge_inject'].get('mode')}",
        f"网关: model={gw.get('llm_model') or '(空)'} url={gw.get('llm_url') or '(空)'} "
        f"mock={gw.get('mock')} restored={gw.get('restored')} "
        f"example={gw.get('source_is_example', False)}",
        f"预算影子: exists={b['exists']} entries={b['entries_total']} "
        f"real={b['real_entries']} mock={b['mock_entries']} "
        f"累计={b['hours_accumulated']}h/336h 差={b['remaining_hours']}h "
        f"夜数={b['nights_count']} 到期={b['expired']}",
        f"知识注入影子: exists={k['exists']} records={k['records_total']} "
        f"real={k['real_records']} mock={k['mock_records']} "
        f"累计={k['hours_accumulated']}h/336h 差={k['remaining_hours']}h "
        f"夜数={k['nights_count']} 有引用夜={k['nights_with_refs']} "
        f"连续={k['streak_nights']}/{k['min_nights']} "
        f"候选引用={k['candidate_refs']} 误拆率={k['misdecompose_rate']} "
        f"(样本={k['misdecompose']['sample_count']}) 到期={k['expired']}",
        f"建议: {rec['label']} [{rec['code']}]",
    ]
    for reason in rec.get("reasons") or []:
        lines.append(f"  - {reason}")
    lines.append("说明: 本脚本只读，不修改任何开关/配置；开关变更须用户拍板。")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="灯台影子期到期评估（只读）")
    ap.add_argument("--root", default="", help="数据根（默认 .beacon-data，缺失则仓库根）")
    ap.add_argument("--config", default="", help="预算配置 config/budget.yaml 路径")
    ap.add_argument("--gateway-config", default="", help="网关配置 beacon.yaml 路径")
    ap.add_argument("--as-of", default="", help="评估日历时间（ISO，默认当前 UTC）")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = ap.parse_args(argv)
    try:
        report = evaluate(root=args.root or None,
                          budget_config=args.config,
                          gateway_config=args.gateway_config,
                          as_of=args.as_of or None)
    except ValueError as exc:
        print(f"shadow_review 参数错误: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())