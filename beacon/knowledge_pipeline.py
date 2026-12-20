# -*- coding: utf-8 -*-
"""灯台 Beacon · 知识生命周期管线（V12 / K-2）。

五阶段状态机：
    collect(采集) → validate(校验) → index(索引) → reuse(复用) → retire(淘汰)

- 每晚夜跑自动跑一轮：``run_pipeline(root)`` 供 orchestrator 调用
  （复用 closer 的 results 目录 ``<root>/results/*.json``，不改 closer 主链路）；
- 每阶段都有输入/输出统计；每次条目状态流转 100% 写入条目 ``transitions``
  与全局 ``knowledge/state_transitions.jsonl``（带时间戳）；
- 淘汰必须带 TTL 到期判定 + 非空理由（``retire_entry`` 理由为空必拒）；
- 重复跑管线幂等：第二次 ``changed == 0``（条目/索引/复用事件均不重复变更）；
- 显式 UTF-8，仅依赖标准库与 ``beacon.knowledge``。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import knowledge as kb

STAGES = ("collect", "validate", "index", "reuse", "retire")
STATE_COLLECTED = "collected"
STATE_VALIDATED = "validated"
STATE_INDEXED = "indexed"
STATE_REUSED = "reused"
STATE_RETIRED = "retired"
STATE_REJECTED = "rejected"
ACTIVE_STATES = (STATE_VALIDATED, STATE_INDEXED, STATE_REUSED)

KNOWLEDGE_DIR = "knowledge"
ENTRIES_FILE = "knowledge_entries.jsonl"
INDEX_FILE = "knowledge_index.json"
TRANSITIONS_FILE = "state_transitions.jsonl"
PIPELINE_LOG_FILE = "pipeline_log.jsonl"
PIPELINE_STATE_FILE = "pipeline_state.json"
REUSE_EVENTS_FILE = "reuse_events.jsonl"
SEED_REL_PATH = Path("knowledge") / "seed" / "seed_entries.jsonl"


class PipelineError(ValueError):
    """知识生命周期管线错误。"""


def _now_iso(now: str | None = None) -> str:
    if now:
        return str(now)
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _knowledge_dir(root: str | Path) -> Path:
    return Path(root) / KNOWLEDGE_DIR


def _read_jsonl(path: Path) -> list[dict]:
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
            raise PipelineError(f"{path} 第 {lineno} 行坏 JSON：{exc}") from exc
        if isinstance(data, dict):
            rows.append(data)
    return rows


def _append_jsonl(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _save_entries(path: Path, entries: list[dict]) -> int:
    """原子写条目 JSONL，保留管线扩展字段（pipeline_state/transitions 等）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(
        json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
        encoding="utf-8")
    os.replace(tmp, path)
    return len(entries)


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def _load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ---------------------------------------------------------------------------
# 状态流转（可追溯）
# ---------------------------------------------------------------------------

def _transition(entry: dict, stage: str, from_state: str, to_state: str,
                now: str, reason: str, run_id: str,
                trace_rows: list[dict] | None = None) -> None:
    """写一条状态流转：条目内 transitions + 全局 trace（均带时间戳）。"""
    row = {
        "entry_id": entry.get("id", ""),
        "stage": stage,
        "from": from_state,
        "to": to_state,
        "at": now,
        "reason": str(reason or ""),
        "run_id": run_id,
    }
    entry.setdefault("transitions", []).append(
        {k: row[k] for k in ("stage", "from", "to", "at", "reason", "run_id")})
    if trace_rows is not None:
        trace_rows.append(row)


def audit_trace(entries: list[dict]) -> dict:
    """审计状态流转可追溯性：每条流转必须有时间戳，淘汰必须有理由。"""
    missing_timestamps: list[str] = []
    missing_reasons: list[str] = []
    total = 0
    for entry in entries or []:
        eid = str(entry.get("id", ""))
        for tr in entry.get("transitions", []) or []:
            total += 1
            if not str(tr.get("at", "")).strip():
                missing_timestamps.append(eid)
            if (tr.get("stage") == "retire" or tr.get("to") == STATE_RETIRED) \
                    and not str(tr.get("reason", "")).strip():
                missing_reasons.append(eid)
    return {
        "ok": not missing_timestamps and not missing_reasons,
        "total": total,
        "missing_timestamps": missing_timestamps,
        "missing_reasons": missing_reasons,
    }


# ---------------------------------------------------------------------------
# 阶段 1：collect（复用 closer 的 results + 种子库）
# ---------------------------------------------------------------------------

def collect_stage(root: str | Path, existing: list[dict],
                  taxonomy: dict, *, now: str, run_id: str,
                  results_dir: str | Path | None = None,
                  seed_path: str | Path | None = None) -> tuple[list[dict], dict]:
    root_path = Path(root)
    results_path = Path(results_dir) if results_dir is not None \
        else root_path / "results"
    seed_file = Path(seed_path) if seed_path is not None \
        else root_path / SEED_REL_PATH
    known_ids = {str(e.get("id")) for e in existing if e.get("id")}
    new_entries: list[dict] = []
    trace_rows: list[dict] = []

    # 1) 人工种子
    seeds = kb.load_entries(seed_file) if seed_file.exists() else []
    seeds_new = 0
    for seed in seeds:
        eid = str(seed.get("id") or "").strip()
        if not eid or eid in known_ids:
            continue
        entry = kb.normalize_entry(seed, taxonomy, now=now)
        entry["pipeline_state"] = STATE_COLLECTED
        entry.setdefault("transitions", [])
        _transition(entry, "collect", "", STATE_COLLECTED, now,
                    f"seed:{seed_file.name}", run_id, trace_rows)
        new_entries.append(entry)
        known_ids.add(eid)
        seeds_new += 1

    # 2) 夜跑 results 自动抽取候选（复用 closer 的 results 目录）
    results = kb._load_results(results_path) if results_path.exists() else []
    candidates = kb.extract_candidates(results_path, taxonomy, now=now) \
        if results else []
    auto_new = 0
    for cand in candidates:
        data = cand.to_dict()
        eid = str(data.get("id") or "").strip()
        if not eid or eid in known_ids:
            continue
        data["pipeline_state"] = STATE_COLLECTED
        data.setdefault("transitions", [])
        _transition(data, "collect", "", STATE_COLLECTED, now,
                    f"results:{results_path.name}", run_id, trace_rows)
        new_entries.append(data)
        known_ids.add(eid)
        auto_new += 1

    info = {
        "stage": "collect",
        "results_input": len(results),
        "seed_input": len(seeds),
        "new_seed": seeds_new,
        "new_auto": auto_new,
        "new_total": len(new_entries),
        "existing": len(existing),
    }
    info["_trace"] = trace_rows
    return new_entries, info


# ---------------------------------------------------------------------------
# 阶段 2：validate（schema 校验；冷启动自动抽取留 review）
# ---------------------------------------------------------------------------

def validate_stage(entries: list[dict], taxonomy: dict, *, now: str,
                   run_id: str, trace_rows: list[dict] | None = None) -> dict:
    checked = valid = rejected = review = 0
    for entry in entries:
        if entry.get("pipeline_state") != STATE_COLLECTED:
            continue
        checked += 1
        errors = kb.validate_entry(entry, taxonomy)
        if errors:
            rejected += 1
            entry["pipeline_state"] = STATE_REJECTED
            entry["status"] = "rejected"
            entry["updated_at"] = now
            _transition(entry, "validate", STATE_COLLECTED, STATE_REJECTED,
                        now, "schema_invalid:" + ",".join(errors[:5]),
                        run_id, trace_rows)
            continue
        valid += 1
        entry["pipeline_state"] = STATE_VALIDATED
        entry["updated_at"] = now
        if entry.get("origin") == "auto_extract" and \
                entry.get("status") not in ("admitted", "retired"):
            # 冷启动策略：自动抽取条目进复核队列（不直接入库）
            entry["status"] = "review"
            review += 1
            reason = "validated:cold_start_review"
        else:
            reason = "validated:schema_ok"
        _transition(entry, "validate", STATE_COLLECTED, STATE_VALIDATED,
                    now, reason, run_id, trace_rows)
    return {"stage": "validate", "checked": checked, "valid": valid,
            "rejected": rejected, "review": review}


# ---------------------------------------------------------------------------
# 阶段 3：index（关键词倒排索引，仅已入库/活跃条目）
# ---------------------------------------------------------------------------

_ASCII_RE = re.compile(r"[0-9a-z_]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    """中英文混合分词：ASCII 词 + 中文二元组（确定性、可检索）。"""
    text = str(text or "").lower()
    terms: set[str] = set(_ASCII_RE.findall(text))
    for seg in _CJK_RE.findall(text):
        if len(seg) <= 2:
            terms.add(seg)
        else:
            for i in range(len(seg) - 1):
                terms.add(seg[i:i + 2])
    return sorted(terms)


def build_index_payload(entries: list[dict]) -> dict:
    index_entries: dict = {}
    postings: dict[str, list[str]] = {}
    active: list[dict] = []
    for entry in entries:
        if entry.get("pipeline_state") not in (STATE_INDEXED, STATE_REUSED):
            continue
        if entry.get("status") not in ("admitted",):
            continue
        active.append(entry)
    for entry in sorted(active, key=lambda e: str(e.get("id", ""))):
        eid = str(entry.get("id", ""))
        index_entries[eid] = {
            "category": entry.get("category", ""),
            "title": entry.get("title", ""),
            "status": entry.get("status", ""),
            "applicability": entry.get("applicability", ""),
        }
        haystack = " ".join(str(entry.get(k, "")) for k in (
            "title", "content", "category", "applicability", "evidence"))
        for term in tokenize(haystack):
            postings.setdefault(term, []).append(eid)
    postings = {k: sorted(set(v)) for k, v in sorted(postings.items())}
    return {"entries": index_entries, "postings": postings}


def index_stage(root: str | Path, entries: list[dict], *, now: str,
                run_id: str, trace_rows: list[dict] | None = None,
                index_path: str | Path | None = None) -> dict:
    newly_indexed = 0
    # 先处理 validate → index（仅已入库 admitted 的 validated 条目）
    for entry in entries:
        if entry.get("pipeline_state") != STATE_VALIDATED:
            continue
        if entry.get("status") != "admitted":
            continue
        if ttl_expired(entry, now):
            # 已过 TTL 的条目不再索引，直接留给 retire 阶段淘汰
            continue
        entry["pipeline_state"] = STATE_INDEXED
        entry["updated_at"] = now
        newly_indexed += 1
        _transition(entry, "index", STATE_VALIDATED, STATE_INDEXED, now,
                    "indexed:admitted", run_id, trace_rows)
    payload = build_index_payload(entries)
    target = Path(index_path) if index_path is not None \
        else _knowledge_dir(root) / INDEX_FILE
    old = _load_json(target, {})
    old_core = {"entries": old.get("entries", {}),
                "postings": old.get("postings", {})} if isinstance(old, dict) else {}
    changed = old_core != payload
    if changed:
        _write_json(target, {"built_at": now, **payload})
    return {
        "stage": "index",
        "newly_indexed": newly_indexed,
        "indexed_total": len(payload["entries"]),
        "terms": len(payload["postings"]),
        "changed": changed,
    }


# ---------------------------------------------------------------------------
# 阶段 4：reuse（消费复用事件、累计复用计数）
# ---------------------------------------------------------------------------

def record_reuse_event(root: str | Path, entry_id: str, query: str = "",
                       at: str | None = None) -> dict:
    """记录一次知识复用事件（写入 knowledge/reuse_events.jsonl）。"""
    event = {"entry_id": str(entry_id), "query": str(query or ""),
             "at": _now_iso(at)}
    _append_jsonl(_knowledge_dir(root) / REUSE_EVENTS_FILE, [event])
    return event


# 兼容别名
record_reuse = record_reuse_event


def reuse_stage(root: str | Path, entries: list[dict], *, now: str,
                run_id: str, trace_rows: list[dict] | None = None,
                state: dict | None = None,
                events_path: str | Path | None = None) -> dict:
    kdir = _knowledge_dir(root)
    events_file = Path(events_path) if events_path is not None \
        else kdir / REUSE_EVENTS_FILE
    events = _read_jsonl(events_file)
    state = dict(state) if isinstance(state, dict) else {}
    processed = int(state.get("reuse_events_processed", 0) or 0)
    if processed > len(events):
        processed = 0
    by_id = {str(e.get("id")): e for e in entries}
    updated = 0
    skipped = 0
    for event in events[processed:]:
        eid = str(event.get("entry_id") or "")
        entry = by_id.get(eid)
        if entry is None or entry.get("pipeline_state") not in (
                STATE_INDEXED, STATE_REUSED):
            skipped += 1
            continue
        from_state = entry.get("pipeline_state", STATE_INDEXED)
        entry["reuse_count"] = int(entry.get("reuse_count", 0) or 0) + 1
        entry["last_used_at"] = str(event.get("at") or now)
        entry["pipeline_state"] = STATE_REUSED
        entry["updated_at"] = now
        query = str(event.get("query") or "")
        _transition(entry, "reuse", from_state, STATE_REUSED, now,
                    f"reuse:{query[:60]}" if query else "reuse",
                    run_id, trace_rows)
        updated += 1
    return {
        "stage": "reuse",
        "events_total": len(events),
        "events_new": updated,
        "skipped": skipped,
        "updated": updated,
        "_state": {"reuse_events_processed": len(events)},
    }


# ---------------------------------------------------------------------------
# 阶段 5：retire（TTL 到期 + 非空理由）
# ---------------------------------------------------------------------------

def ttl_expired(entry: dict, now: str) -> bool:
    created = _parse_iso(entry.get("created_at"))
    if created is None:
        return False
    try:
        ttl_days = int(entry.get("ttl_days", kb.DEFAULT_TTL_DAYS))
    except (TypeError, ValueError):
        ttl_days = kb.DEFAULT_TTL_DAYS
    if ttl_days <= 0:
        return False
    now_dt = _parse_iso(now)
    if now_dt is None:
        return False
    return now_dt >= created + timedelta(days=ttl_days)


def retire_entry(entry: dict, reason: str, *, now: str, run_id: str = "",
                 trace_rows: list[dict] | None = None) -> None:
    """淘汰条目：必须给出非空理由（反证判据：无理由必须抛 PipelineError）。"""
    if not isinstance(reason, str) or not reason.strip():
        raise PipelineError("retire_reason_required：淘汰必须填写理由")
    from_state = str(entry.get("pipeline_state") or "")
    entry["pipeline_state"] = STATE_RETIRED
    entry["status"] = "retired"
    entry["retired_at"] = now
    entry["retire_reason"] = reason.strip()
    entry["updated_at"] = now
    _transition(entry, "retire", from_state, STATE_RETIRED, now,
                reason.strip(), run_id, trace_rows)


def retire_stage(entries: list[dict], *, now: str, run_id: str,
                 trace_rows: list[dict] | None = None) -> dict:
    retired = kept = 0
    for entry in entries:
        if entry.get("pipeline_state") not in ACTIVE_STATES:
            continue
        if not ttl_expired(entry, now):
            kept += 1
            continue
        created = entry.get("created_at", "")
        ttl_days = entry.get("ttl_days", kb.DEFAULT_TTL_DAYS)
        reason = f"ttl_expired:created={created};ttl_days={ttl_days}"
        retire_entry(entry, reason, now=now, run_id=run_id,
                     trace_rows=trace_rows)
        retired += 1
    return {"stage": "retire", "retired": retired, "kept": kept,
            "checked": retired + kept}


# ---------------------------------------------------------------------------
# 夜跑入口：run_pipeline(root)
# ---------------------------------------------------------------------------

def run_pipeline(root: str | Path, *, now: str | None = None,
                 taxonomy: dict | None = None,
                 taxonomy_path: str | Path | None = None,
                 results_dir: str | Path | None = None,
                 seed_path: str | Path | None = None,
                 entries_path: str | Path | None = None,
                 index_path: str | Path | None = None,
                 write_log: bool = True) -> dict:
    """每晚夜跑跑一轮五阶段管线；返回各阶段输入输出与总变更数。"""
    root_path = Path(root)
    kdir = _knowledge_dir(root_path)
    entries_file = Path(entries_path) if entries_path is not None \
        else kdir / ENTRIES_FILE
    now = _now_iso(now)
    run_id = f"K2-{now}-{os.getpid()}"
    taxonomy = taxonomy if isinstance(taxonomy, dict) else kb.load_taxonomy(
        taxonomy_path, root=root_path)

    existing = kb.load_entries(entries_file)
    trace_rows: list[dict] = []
    changed = 0
    stages: dict = {}

    # 1) collect
    new_entries, collect_info = collect_stage(
        root_path, existing, taxonomy, now=now, run_id=run_id,
        results_dir=results_dir, seed_path=seed_path)
    trace_rows.extend(collect_info.pop("_trace", []))
    changed += len(new_entries)
    entries = existing + new_entries
    stages["collect"] = collect_info

    # 2) validate
    v_info = validate_stage(entries, taxonomy, now=now, run_id=run_id,
                            trace_rows=trace_rows)
    changed += v_info["checked"]
    stages["validate"] = v_info

    # 3) index
    i_info = index_stage(root_path, entries, now=now, run_id=run_id,
                         trace_rows=trace_rows, index_path=index_path)
    changed += i_info["newly_indexed"] + (1 if i_info["changed"] else 0)
    stages["index"] = i_info

    # 4) reuse
    state_file = kdir / PIPELINE_STATE_FILE
    prev_state = _load_json(state_file, {})
    prev_state = prev_state if isinstance(prev_state, dict) else {}
    r_info = reuse_stage(root_path, entries, now=now, run_id=run_id,
                         trace_rows=trace_rows, state=prev_state)
    new_state = r_info.pop("_state")
    changed += r_info["updated"]
    stages["reuse"] = r_info

    # 5) retire
    t_info = retire_stage(entries, now=now, run_id=run_id,
                          trace_rows=trace_rows)
    changed += t_info["retired"]
    stages["retire"] = t_info

    # 落盘：条目 + 状态流转 + 管线日志 + 管线状态
    if changed > 0 or new_entries or not entries_file.exists():
        _save_entries(entries_file, entries)
    _append_jsonl(kdir / TRANSITIONS_FILE, trace_rows)
    if write_log:
        _append_jsonl(kdir / PIPELINE_LOG_FILE, [{
            "run_id": run_id, "ts": now, "changed": changed,
            "entries": len(entries), "stages": stages,
            "transitions": len(trace_rows),
        }])
    if new_state != prev_state:
        _write_json(state_file, {**prev_state, **new_state,
                                 "last_run_at": now})

    audit = audit_trace(entries)
    return {
        "ok": audit["ok"],
        "root": str(root_path),
        "run_id": run_id,
        "started_at": now,
        "finished_at": _now_iso(),
        "changed": changed,
        "entries": len(entries),
        "transitions": len(trace_rows),
        "stages": stages,
        "audit": audit,
    }