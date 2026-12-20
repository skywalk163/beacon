# -*- coding: utf-8 -*-
"""灯台 Beacon · 检索增强分解（V12 / K-4 · 影子开关）。

decomposer 分解前 recall 共脑（复用 lightmem / 知识库：种子库 + K-2 知识条目），
把相关 SOP / 复盘 / 故障模式 / 最佳实践 / 决策记录作为候选引用：

- ``KNOWLEDGE_INJECT_ENABLED=off``（默认）：只写影子日志
  ``reports/knowledge_inject_shadow.jsonl``（记录「如果注入会引用哪条」），
  **绝不改 prompt / context**，decomposer 输出与 V10 基线逐字节一致；
- ``KNOWLEDGE_INJECT_ENABLED=on``：把候选知识块真注入分解 prompt（若调用方
  负责拼接），并在影子日志中标记 ``mode=on, applied=true``；
- ``shadow_stats()`` / ``canary_ready()``：候选引用可统计；开主链路判据=
  连续 14 夜无误拆劣化（baseline 0%）且开后每夜 ≥1 条分解真引用共脑条目。

显式 UTF-8，仅依赖标准库与 ``beacon.knowledge`` / ``beacon.knowledge_pipeline``。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import knowledge as kb
from . import knowledge_pipeline as kp

ENV_FLAG = "KNOWLEDGE_INJECT_ENABLED"
SHADOW_REL = Path("reports") / "knowledge_inject_shadow.jsonl"
DEFAULT_TOP_K = 3
BASELINE_MISDECOMPOSE_RATE = 0.0

_TRUTHY = {"1", "on", "true", "yes", "enabled"}
_FALSY = {"0", "off", "false", "no", "disabled", ""}


def _now_iso(at: str | None = None) -> str:
    if at:
        return str(at)
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def inject_mode(env: dict | None = None) -> str:
    """影子开关：默认 off；仅显式真值才 on。"""
    env = os.environ if env is None else env
    raw = env.get(ENV_FLAG)
    if raw is None:
        raw = env.get("BEACON_" + ENV_FLAG)
    text = str(raw if raw is not None else "off").strip().lower()
    return "on" if text in _TRUTHY else "off"


def inject_enabled(env: dict | None = None) -> bool:
    return inject_mode(env) == "on"


def shadow_log_path(root: str | Path | None = None,
                    log_path: str | Path | None = None) -> Path:
    if log_path is not None:
        return Path(log_path)
    base = Path(root) if root is not None else Path(".")
    return base / SHADOW_REL


# ---------------------------------------------------------------------------
# 共脑加载与 recall
# ---------------------------------------------------------------------------

def load_knowledge(root: str | Path | None = None) -> list[dict]:
    """加载可召回共脑条目：K-2 知识库（admitted/active）+ 种子库（admitted）。"""
    base = Path(root) if root is not None else Path(".")
    store_path = base / "knowledge" / "knowledge_entries.jsonl"
    seed_path = base / "knowledge" / "seed" / "seed_entries.jsonl"
    out: list[dict] = []
    seen: set[str] = set()
    for path in (store_path, seed_path):
        try:
            rows = kb.load_entries(path) if path.exists() else []
        except Exception:  # noqa: BLE001 - 损坏知识文件不阻塞分解
            rows = []
        for row in rows:
            eid = str(row.get("id") or "")
            if not eid or eid in seen:
                continue
            if row.get("pipeline_state") in ("retired", "rejected"):
                continue
            status = row.get("status")
            if status not in (None, "", "admitted"):
                continue
            seen.add(eid)
            out.append(row)
    return out


def _entry_haystack(entry: dict) -> str:
    return " ".join(str(entry.get(k, "")) for k in (
        "title", "content", "category", "applicability", "evidence", "id"))


def recall_knowledge(query: str, root: str | Path | None = None,
                     top_k: int = DEFAULT_TOP_K,
                     entries: list[dict] | None = None) -> list[dict]:
    """按查询词与条目文本的词元重合度召回候选知识（纯本地、确定性）。"""
    query = str(query or "").strip()
    if not query:
        return []
    rows = entries if entries is not None else load_knowledge(root)
    q_terms = set(kp.tokenize(query))
    q_low = query.lower()
    scored: list[tuple[float, str, dict]] = []
    for entry in rows:
        hay = _entry_haystack(entry)
        hay_low = hay.lower()
        terms = set(kp.tokenize(hay))
        overlap = len(q_terms & terms)
        score = float(overlap)
        if q_low and q_low in hay_low:
            score += 3.0
        if score <= 0:
            continue
        scored.append((score, str(entry.get("id") or ""), entry))
    scored.sort(key=lambda item: (-item[0], item[1]))
    candidates: list[dict] = []
    for score, eid, entry in scored[:max(0, int(top_k))]:
        candidates.append({
            "id": eid,
            "title": str(entry.get("title") or ""),
            "category": str(entry.get("category") or ""),
            "source": str(entry.get("source") or ""),
            "content": str(entry.get("content") or ""),
            "score": round(score, 3),
        })
    return candidates


# ---------------------------------------------------------------------------
# 候选引用记录（影子日志）与注入块
# ---------------------------------------------------------------------------

def _candidate_ref(candidate: dict) -> dict:
    return {
        "id": candidate.get("id", ""),
        "title": candidate.get("title", ""),
        "category": candidate.get("category", ""),
        "source": candidate.get("source", ""),
        "score": candidate.get("score", 0.0),
    }


def _append_shadow(log_file: Path, record: dict) -> bool:
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def build_injection_block(candidates: list[dict]) -> str:
    """把候选知识拼成注入分解 prompt 的参考块（仅 on 模式使用）。"""
    if not candidates:
        return ""
    lines = [
        "【共脑知识参考 · 检索增强】（来自灯台知识库的 SOP/复盘/决策，仅供分解参考，与目标无关可忽略）：",
    ]
    for cand in candidates:
        content = str(cand.get("content") or "").replace("\n", " ")
        if len(content) > 180:
            content = content[:180] + "…"
        lines.append(
            f"- [{cand.get('id', '')}][{cand.get('category', '')}] "
            f"{cand.get('title', '')}：{content}")
    return "\n".join(lines)


def inject_for_decompose(goal_text: str, context: dict | None = None, *,
                         root: str | Path | None = None,
                         env: dict | None = None,
                         at: str | None = None,
                         log_path: str | Path | None = None,
                         top_k: int = DEFAULT_TOP_K,
                         misdecompose_rate: float | None = None) -> dict:
    """分解前钩子：recall 候选 + 写影子日志；off 时不产生任何 prompt 变更。

    返回：
      {"mode": "off"|"on", "applied": bool, "candidates": [...],
       "prompt_addition": "" | <注入块>, "shadow_logged": bool,
       "context_updated": False, "shadow_record": {...}}
    """
    mode = inject_mode(env)
    ts = _now_iso(at)
    candidates = recall_knowledge(goal_text, root, top_k=top_k)
    block = build_injection_block(candidates) if mode == "on" else ""
    applied = bool(mode == "on" and block)
    record = {
        "ts": ts,
        "night": ts[:10],
        "mode": mode,
        "applied": applied,
        "query": str(goal_text or "")[:200],
        "candidate_count": len(candidates),
        "candidates": [_candidate_ref(c) for c in candidates],
        "misdecompose_rate": misdecompose_rate,
    }
    logged = _append_shadow(shadow_log_path(root, log_path), record)
    return {
        "mode": mode,
        "applied": applied,
        "candidates": candidates,
        "prompt_addition": block if mode == "on" else "",
        "shadow_logged": logged,
        "context_updated": False,
        "shadow_record": record,
    }


# ---------------------------------------------------------------------------
# 统计与开主链路判据
# ---------------------------------------------------------------------------

def read_shadow_log(log_path: str | Path) -> list[dict]:
    path = Path(log_path)
    if not path.exists():
        return []
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            rows.append(data)
    return rows


def shadow_stats(log_path: str | Path) -> dict:
    """候选引用统计：记录数、有候选引用的记录/夜数、逐条被引次数。"""
    rows = read_shadow_log(log_path)
    by_entry: dict[str, int] = {}
    nights_with_refs: set[str] = set()
    on_nights_with_refs: set[str] = set()
    records_with_candidates = 0
    candidate_refs = 0
    for row in rows:
        night = str(row.get("night") or str(row.get("ts") or "")[:10])
        candidates = row.get("candidates") if isinstance(
            row.get("candidates"), list) else []
        count = len(candidates)
        if count > 0:
            records_with_candidates += 1
            candidate_refs += count
            nights_with_refs.add(night)
            if row.get("mode") == "on" and row.get("applied"):
                on_nights_with_refs.add(night)
        for cand in candidates:
            cid = str(cand.get("id") or "")
            if cid:
                by_entry[cid] = by_entry.get(cid, 0) + 1
    return {
        "records": len(rows),
        "records_with_candidates": records_with_candidates,
        "candidate_refs": candidate_refs,
        "by_entry": by_entry,
        "nights": sorted(nights_with_refs),
        "nights_with_refs": len(nights_with_refs),
        "on_nights": len(on_nights_with_refs),
    }


def _date_of(row: dict) -> str:
    night = str(row.get("night") or "")
    if night:
        return night
    return str(row.get("ts") or "")[:10]


def canary_ready(log_path: str | Path, *, min_nights: int = 14,
                 baseline_rate: float = BASELINE_MISDECOMPOSE_RATE) -> dict:
    """开主链路判据：影子期连续 min_nights 夜有候选引用且无误拆劣化。

    另给出 on 模式观察：``on_criterion_ok`` = 开启后每夜 ≥1 条 applied 真引用。
    """
    rows = read_shadow_log(log_path)
    by_night: dict[str, dict] = {}
    degraded: set[str] = set()
    for row in rows:
        night = _date_of(row)
        if not night:
            continue
        info = by_night.setdefault(night, {
            "has_ref": False, "applied_ref": False, "mode_on": False})
        candidates = row.get("candidates") if isinstance(
            row.get("candidates"), list) else []
        if row.get("candidate_count", len(candidates)) and len(candidates) > 0:
            info["has_ref"] = True
        if row.get("mode") == "on":
            info["mode_on"] = True
            if row.get("applied") and len(candidates) > 0:
                info["applied_ref"] = True
        rate = row.get("misdecompose_rate")
        if isinstance(rate, (int, float)) and float(rate) > float(baseline_rate):
            degraded.add(night)

    def _parse(date_text: str):
        try:
            return datetime.strptime(date_text, "%Y-%m-%d").date()
        except ValueError:
            return None

    valid_nights = sorted(
        (d for d in by_night if d not in degraded and by_night[d]["has_ref"]),
        key=lambda d: d)
    # 计算以最新一夜结尾的连续自然日 streak
    streak = 0
    prev = None
    for d in valid_nights:
        cur = _parse(d)
        if cur is None:
            continue
        if prev is not None and cur - prev == timedelta(days=1):
            streak += 1
        else:
            streak = 1
        prev = cur
    on_nights = sorted(d for d, v in by_night.items() if v["mode_on"])
    on_ok_nights = [d for d in on_nights if by_night[d]["applied_ref"]]
    on_criterion_ok = bool(on_nights) and len(on_ok_nights) == len(on_nights)
    return {
        "ready": streak >= int(min_nights) and not degraded,
        "consecutive_nights": streak,
        "nights_with_refs": len(valid_nights),
        "min_nights": int(min_nights),
        "degraded_nights": sorted(degraded),
        "baseline_rate": float(baseline_rate),
        "on_nights": len(on_nights),
        "on_nights_with_refs": len(on_ok_nights),
        "on_criterion_ok": on_criterion_ok,
    }