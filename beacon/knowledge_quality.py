# -*- coding: utf-8 -*-
"""灯台 Beacon · 知识质量门（V12 / K-3）。

知识条目必须带 来源 / 证据 / 置信度 / 适用范围 四项；低质量条目不进共脑；
冷启动期自动抽取条目 100% 进复核队列、0 条直接入库；人工种子通过校验与
置信度门槛后可直接入库（admit）。

对外主要接口：
- ``quality_gate(entry, config=None)`` → ``{"decision": "admit"|"review"|"reject",
  "reasons": [...], ...}``；
- 复核队列：``knowledge/review_queue.jsonl``（``enqueue_review`` /
  ``load_review_queue`` / ``mark_reviewed`` / ``process_entries``）。

显式 UTF-8，仅依赖标准库与 ``beacon.knowledge``。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import knowledge as kb

REVIEW_QUEUE_REL = Path("knowledge") / "review_queue.jsonl"
REQUIRED_CHECKS = (
    ("source", "missing_source"),
    ("evidence", "missing_evidence"),
    ("confidence", "missing_confidence"),
    ("applicability", "missing_applicability"),
)


def _now_iso(now: str | None = None) -> str:
    if now:
        return str(now)
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_dict(entry) -> dict:
    if isinstance(entry, kb.KnowledgeEntry):
        return entry.to_dict()
    return dict(entry) if isinstance(entry, dict) else {}


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


# ---------------------------------------------------------------------------
# 质量门配置
# ---------------------------------------------------------------------------

def default_gate_config(taxonomy: dict | None = None) -> dict:
    tax = taxonomy if isinstance(taxonomy, dict) else kb.default_taxonomy()
    cats = tax.get("categories", {}) if isinstance(tax, dict) else {}
    category_thresholds = {}
    for key in kb.CATEGORY_KEYS:
        category_thresholds[key] = kb.category_threshold(tax, key)
    cold = tax.get("cold_start") if isinstance(tax, dict) else {}
    cold = cold if isinstance(cold, dict) else {}
    return {
        "confidence_threshold": None,
        "default_threshold": 0.6,
        "category_thresholds": category_thresholds,
        "cold_start": True,
        "auto_extract_to_review": bool(
            cold.get("auto_extract_to_review", True)),
        "auto_admit_auto_extract": bool(cold.get("auto_admit", False)),
        "required_fields": [name for name, _ in REQUIRED_CHECKS],
        "_source": tax.get("_source", "default") if isinstance(tax, dict)
        else "default",
    }


def load_gate_config(root: str | Path | None = None,
                     taxonomy_path: str | Path | None = None,
                     taxonomy: dict | None = None) -> dict:
    tax = taxonomy if isinstance(taxonomy, dict) \
        else kb.load_taxonomy(taxonomy_path, root=root)
    return default_gate_config(tax)


def resolve_gate_config(config: dict | None = None,
                        root: str | Path | None = None) -> dict:
    base = load_gate_config(root=root)
    if not isinstance(config, dict):
        return base
    merged = dict(base)
    # 冷启动开关：支持 bool 或 dict
    if "cold_start" in config:
        raw_cold = config.get("cold_start")
        if isinstance(raw_cold, dict):
            merged["cold_start"] = True
            if "auto_extract_to_review" in raw_cold:
                merged["auto_extract_to_review"] = bool(
                    raw_cold["auto_extract_to_review"])
            if "auto_admit" in raw_cold:
                merged["auto_admit_auto_extract"] = bool(
                    raw_cold["auto_admit"])
        else:
            merged["cold_start"] = bool(raw_cold)
    if "auto_extract_to_review" in config:
        merged["auto_extract_to_review"] = bool(
            config.get("auto_extract_to_review"))
    if "auto_admit" in config:
        merged["auto_admit_auto_extract"] = bool(config.get("auto_admit"))
    # 置信度门槛：全局显式 > 分类覆盖 > 分类法默认
    if _is_number(config.get("confidence_threshold")):
        merged["confidence_threshold"] = float(config["confidence_threshold"])
    if isinstance(config.get("category_thresholds"), dict):
        for key, val in config["category_thresholds"].items():
            if _is_number(val):
                merged["category_thresholds"][key] = float(val)
    if _is_number(config.get("category_threshold")) and \
            isinstance(config.get("category"), str):
        merged["category_thresholds"][config["category"]] = float(
            config["category_threshold"])
    if isinstance(config.get("required_fields"), (list, tuple)):
        merged["required_fields"] = list(config["required_fields"])
    return merged


def threshold_for(entry: dict, cfg: dict) -> float:
    if _is_number(cfg.get("confidence_threshold")):
        return float(cfg["confidence_threshold"])
    category = str(entry.get("category") or "")
    thresholds = cfg.get("category_thresholds") or {}
    if isinstance(thresholds, dict) and _is_number(thresholds.get(category)):
        return float(thresholds[category])
    default = cfg.get("default_threshold", 0.6)
    return float(default) if _is_number(default) else 0.6


# ---------------------------------------------------------------------------
# 质量门：quality_gate(entry, config)
# ---------------------------------------------------------------------------

def quality_gate(entry, config: dict | None = None, *,
                 root: str | Path | None = None) -> dict:
    """四项必填校验 + 置信度门槛 + 冷启动策略。

    返回 ``{"decision": "admit"|"review"|"reject", "reasons": [...], ...}``：
    - 缺来源/缺证据/缺置信度/缺适用范围/置信度非法/低于门槛 → ``reject``；
    - 冷启动期自动抽取（origin=auto_extract）质量合格 → ``review``（100% 进复核）；
    - 人工种子质量合格 → ``admit``。
    """
    data = _as_dict(entry)
    cfg = resolve_gate_config(config, root=root)
    required = set(cfg.get("required_fields") or [])
    reasons: list[str] = []

    for field, err_code in REQUIRED_CHECKS:
        # 默认四项全检；仅当配置显式把某字段移出 required_fields 时跳过
        if field != "confidence" and field not in required:
            continue
        if _is_blank(data.get(field)):
            reasons.append(err_code)

    conf_raw = data.get("confidence")
    conf_val = 0.0
    if not _is_blank(conf_raw):
        if not _is_number(conf_raw) or not (0.0 <= float(conf_raw) <= 1.0):
            reasons.append("bad_confidence")
        else:
            conf_val = float(conf_raw)
    threshold = threshold_for(data, cfg)
    below_threshold = False
    if "missing_confidence" not in reasons and "bad_confidence" not in reasons:
        if conf_val < threshold:
            reasons.append(f"below_threshold:{conf_val:.2f}<{threshold:.2f}")
            below_threshold = True

    origin = str(data.get("origin") or "manual_seed")
    cold_start = bool(cfg.get("cold_start", True))
    auto_to_review = bool(cfg.get("auto_extract_to_review", True))
    auto_admit = bool(cfg.get("auto_admit_auto_extract", False))

    if reasons:
        decision = "reject"
    elif origin == "auto_extract" and cold_start and auto_to_review \
            and not auto_admit:
        decision = "review"
        reasons.append("cold_start:auto_extract_to_review")
    elif origin == "auto_extract" and cold_start and not auto_admit \
            and auto_to_review:
        decision = "review"
        reasons.append("cold_start:auto_extract_to_review")
    else:
        decision = "admit"
        reasons.append("quality_ok:manual_seed" if origin != "auto_extract"
                       else "quality_ok:auto_extract")

    return {
        "entry_id": str(data.get("id") or ""),
        "category": str(data.get("category") or ""),
        "decision": decision,
        "reasons": reasons,
        "threshold": threshold,
        "confidence": conf_val,
        "below_threshold": below_threshold,
        "origin": origin,
        "cold_start": cold_start,
    }


# 兼容别名
gate = quality_gate


# ---------------------------------------------------------------------------
# 复核队列：knowledge/review_queue.jsonl
# ---------------------------------------------------------------------------

def review_queue_path(root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None else Path(".")
    return base / REVIEW_QUEUE_REL


def load_review_queue(path: str | Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    rows: list[dict] = []
    for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise kb.KnowledgeError(
                f"{path} 第 {lineno} 行不是合法 JSON：{exc}") from exc
        if isinstance(data, dict):
            rows.append(data)
    return rows


def _write_review_queue(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(
        json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8")
    os.replace(tmp, path)


def _queue_record(entry, decision: str, reasons: list[str],
                  now: str) -> dict:
    data = _as_dict(entry)
    return {
        "id": str(data.get("id") or ""),
        "entry_id": str(data.get("id") or ""),
        "category": str(data.get("category") or ""),
        "title": str(data.get("title") or ""),
        "content": str(data.get("content") or ""),
        "source": str(data.get("source") or ""),
        "evidence": str(data.get("evidence") or ""),
        "confidence": data.get("confidence", 0.0),
        "applicability": str(data.get("applicability") or ""),
        "origin": str(data.get("origin") or "manual_seed"),
        "org": str(data.get("org") or "default"),
        "team": str(data.get("team") or "default"),
        "decision": str(decision),
        "reasons": list(reasons or []),
        "reason": ";".join(str(r) for r in (reasons or [])),
        "status": "pending_review",
        "resolved": False,
        "queued_at": now,
    }


def enqueue_review(entry, *, root: str | Path | None = None,
                   path: str | Path | None = None,
                   decision: str = "review",
                   reasons: list[str] | None = None,
                   now: str | None = None) -> dict:
    """待确认条目入复核队列（同 entry_id 已有 pending 记录则去重）。"""
    queue_file = Path(path) if path is not None else review_queue_path(root)
    rows = load_review_queue(queue_file)
    data = _as_dict(entry)
    eid = str(data.get("id") or "")
    for row in rows:
        if (row.get("entry_id") == eid or row.get("id") == eid) and \
                row.get("status") == "pending_review":
            return row
    record = _queue_record(entry, decision, list(reasons or []),
                           _now_iso(now))
    rows.append(record)
    _write_review_queue(queue_file, rows)
    return record


# 兼容别名：append_review
append_review = enqueue_review


def mark_reviewed(entry_id: str, decision: str, *,
                  root: str | Path | None = None,
                  path: str | Path | None = None,
                  reviewer: str = "", now: str | None = None) -> dict | None:
    """复核完成：把 pending 记录标为 resolved/reviewed 并记录复核决定。"""
    queue_file = Path(path) if path is not None else review_queue_path(root)
    rows = load_review_queue(queue_file)
    target = None
    for row in rows:
        if (row.get("entry_id") == entry_id or row.get("id") == entry_id) \
                and row.get("status") == "pending_review":
            row["status"] = "reviewed"
            row["resolved"] = True
            row["review_decision"] = str(decision)
            row["reviewer"] = str(reviewer or "")
            row["reviewed_at"] = _now_iso(now)
            target = row
            break
    if target is not None:
        _write_review_queue(queue_file, rows)
    return target


# ---------------------------------------------------------------------------
# 批量过质量门（gate + 入队）
# ---------------------------------------------------------------------------

def process_entries(entries, config: dict | None = None, *,
                    root: str | Path | None = None,
                    queue_path: str | Path | None = None,
                    now: str | None = None) -> dict:
    """对一批条目跑质量门；review 决策 100% 入复核队列。"""
    queue_file = Path(queue_path) if queue_path is not None \
        else review_queue_path(root)
    accepted: list[str] = []
    review: list[str] = []
    rejected: list[str] = []
    tallies = {"admit": 0, "review": 0, "reject": 0}
    decisions: list[dict] = []
    for entry in entries or []:
        data = _as_dict(entry)
        if not data:
            continue
        result = quality_gate(data, config, root=root)
        decisions.append(result)
        tallies[result["decision"]] += 1
        if result["decision"] == "admit":
            accepted.append(result["entry_id"])
        elif result["decision"] == "review":
            review.append(result["entry_id"])
            enqueue_review(data, path=queue_file, decision="review",
                           reasons=result["reasons"], now=now)
        else:
            rejected.append(result["entry_id"])
    total = max(1, len(decisions))
    return {
        "ok": True,
        "decisions": decisions,
        "admitted": accepted,
        "review": review,
        "rejected": rejected,
        "counts": tallies,
        "review_queue_rate": (tallies["review"] + tallies["reject"]) / total
        if decisions else 0.0,
        "queue": str(queue_file),
    }