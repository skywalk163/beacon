# -*- coding: utf-8 -*-
"""灯台 Beacon · 知识反馈闭环（V12 / K-5 · lightmem feedback）。

接 lightmem feedback（adopted / rejected / edited）：

- ``apply_feedback(entry_id, status, ...)``：写回知识条目状态（adopted→
  admitted、rejected→rejected、edited 更新正文并留痕），并调用
  ``beacon.closer.persist_memory`` 把反馈写回 lightmem，返回 ``memory_id``
  回执；
- 反馈影响检索排序：``search_entries()`` / ``rank_entries()`` 在词元重合
  得分上叠加反馈权重（adopted 升权、rejected 降权，edited 直接用新正文
  匹配）；
- 驳回条目 100% 进复核队列（复用 K-3 ``beacon.knowledge_quality`` 的
  ``knowledge/review_queue.jsonl``：``enqueue_review``）。

显式 UTF-8，仅依赖标准库与仓内 ``beacon.knowledge`` /
``beacon.knowledge_quality`` / ``beacon.knowledge_pipeline`` /
``beacon.closer``。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import closer
from . import knowledge as kb
from . import knowledge_pipeline as kp
from . import knowledge_quality as kq

ENTRIES_REL = Path("knowledge") / "knowledge_entries.jsonl"
FEEDBACK_LOG_REL = Path("knowledge") / "feedback_log.jsonl"

FEEDBACK_STATUSES = ("adopted", "rejected", "edited")
# 条目状态写回映射
STATUS_WRITEBACK = {
    "adopted": "admitted",
    "rejected": "rejected",
}
# 反馈分变化：adopted 升权、rejected 降权、edited 轻微正向
FEEDBACK_DELTA = {
    "adopted": 1.0,
    "rejected": -3.0,
    "edited": 0.25,
}
# 排序附加权重：在 feedback_score 基础上再叠加（status 反馈状态）
STATUS_ADJUST = {
    "adopted": 2.0,
    "rejected": -4.0,
    "edited": 0.0,
}


class FeedbackError(ValueError):
    """反馈闭环错误（带 code 便于测试与上层判定）。"""

    def __init__(self, message: str, code: str = "feedback_error", **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def _now_iso(now: str | None = None) -> str:
    if now:
        return str(now)
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entries_path(root: str | Path | None,
                  entries_path: str | Path | None) -> Path:
    if entries_path is not None:
        return Path(entries_path)
    base = Path(root) if root is not None else Path(".")
    return base / ENTRIES_REL


def _feedback_log_path(root: str | Path | None,
                       log_path: str | Path | None) -> Path:
    if log_path is not None:
        return Path(log_path)
    base = Path(root) if root is not None else Path(".")
    return base / FEEDBACK_LOG_REL


def _load_entries(path: Path) -> list[dict]:
    """读知识条目，原样保留未知字段（如 pipeline_state/transitions）。"""
    return kb.load_entries(path) if path.exists() else []


def _write_entries(path: Path, entries: list[dict]) -> int:
    """原子写回 JSONL，原样保留所有字段，显式 UTF-8。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps(e, ensure_ascii=False) for e in entries]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(r + "\n" for r in rows), encoding="utf-8")
    os.replace(tmp, path)
    return len(rows)


def _append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_feedback_log(path: str | Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


# ---------------------------------------------------------------------------
# 检索排序：词元重合 + 反馈权重
# ---------------------------------------------------------------------------

def _haystack(entry: dict) -> str:
    return " ".join(str(entry.get(k, "")) for k in (
        "title", "content", "category", "applicability", "evidence", "id"))


def _entry_feedback_status(entry: dict) -> str:
    fb = entry.get("feedback_status")
    if fb in FEEDBACK_STATUSES:
        return str(fb)
    history = entry.get("feedback_history")
    if isinstance(history, list) and history:
        last = history[-1]
        if isinstance(last, dict) and last.get("status") in FEEDBACK_STATUSES:
            return str(last.get("status"))
    return ""


def feedback_adjustment(entry: dict) -> float:
    """反馈对检索排序的加减权：adopted 升、rejected 降。"""
    score = 0.0
    try:
        score += float(entry.get("feedback_score", 0.0) or 0.0)
    except (TypeError, ValueError):
        pass
    fb = _entry_feedback_status(entry)
    if fb in STATUS_ADJUST:
        score += STATUS_ADJUST[fb]
    # 状态为 rejected 的条目无条件降权（即便历史反馈丢失）
    if str(entry.get("status") or "") == "rejected":
        score -= 4.0
    return round(score, 6)


def rank_entries(query: str, entries: list[dict],
                 top_k: int | None = None) -> list[dict]:
    """按查询给条目打分排序：词元重合 + 整串命中 + 反馈权重。"""
    query = str(query or "").strip()
    if not query:
        return []
    q_terms = set(kp.tokenize(query))
    q_low = query.lower()
    scored: list[tuple[float, str, dict]] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        hay = _haystack(entry)
        terms = set(kp.tokenize(hay))
        overlap = len(q_terms & terms)
        base = float(overlap)
        if q_low and q_low in hay.lower():
            base += 3.0
        if base <= 0:
            continue
        adjust = feedback_adjustment(entry)
        total = base + adjust
        eid = str(entry.get("id") or "")
        scored.append((total, eid, {
            "id": eid,
            "title": str(entry.get("title") or ""),
            "category": str(entry.get("category") or ""),
            "status": str(entry.get("status") or ""),
            "content": str(entry.get("content") or ""),
            "source": str(entry.get("source") or ""),
            "feedback_status": _entry_feedback_status(entry),
            "feedback_score": entry.get("feedback_score", 0.0),
            "base_score": round(base, 3),
            "feedback_adjustment": round(adjust, 3),
            "score": round(total, 3),
        }))
    scored.sort(key=lambda item: (-item[0], item[1]))
    result = [item[2] for item in scored]
    if top_k is not None:
        result = result[:max(0, int(top_k))]
    return result


def search_entries(query: str, root: str | Path | None = None,
                   top_k: int | None = None,
                   entries: list[dict] | None = None,
                   entries_path: str | Path | None = None) -> list[dict]:
    """从知识库检索条目（受反馈排序影响）。"""
    rows = entries if entries is not None else _load_entries(
        _entries_path(root, entries_path))
    return rank_entries(query, rows, top_k=top_k)


# ---------------------------------------------------------------------------
# 反馈写回：条目状态 + 复核队列 + lightmem
# ---------------------------------------------------------------------------

def _persist_feedback_to_lightmem(entry: dict, status: str, note: str,
                                  *, endpoint: str | None,
                                  token: str, poster, env: dict | None,
                                  tenant_id: str | None,
                                  user_id: str | None,
                                  new_content: str | None) -> dict:
    fact_parts = [
        f"知识反馈：{status}",
        f"entry_id={entry.get('id', '')}",
        f"category={entry.get('category', '')}",
        f"title={entry.get('title', '')}",
    ]
    if new_content is not None:
        fact_parts.append(f"new_content={new_content}")
    if note:
        fact_parts.append(f"note={note}")
    fact = "；".join(fact_parts)
    goal = {
        "id": f"knowledge-feedback-{entry.get('id', '')}",
        "owner": str(user_id or entry.get("team") or "beacon"),
    }
    kwargs: dict = {"token": token}
    if endpoint is not None:
        kwargs["endpoint"] = endpoint
    if poster is not None:
        kwargs["poster"] = poster
    if env is not None:
        kwargs["env"] = env
    if tenant_id is not None:
        kwargs["tenant_id"] = tenant_id
    if user_id is not None:
        kwargs["user_id"] = user_id
    try:
        resp = closer.persist_memory(fact, goal, **kwargs)
    except closer.CloserError as exc:
        raise FeedbackError(f"lightmem 反馈写回失败：{exc}",
                            code=exc.code or "lightmem_error") from exc
    memory_id = str(resp.get("memory_id") or "")
    if not memory_id:
        raise FeedbackError("lightmem 未返回 memory_id 回执",
                            code="missing_memory_id")
    return {"memory_id": memory_id, "response": resp}


def apply_feedback(entry_id: str, status: str, *, root: str | Path | None = None,
                   new_content: str | None = None,
                   content: str | None = None,
                   note: str = "", reviewer: str = "",
                   now: str | None = None,
                   entries_path: str | Path | None = None,
                   queue_path: str | Path | None = None,
                   feedback_log_path: str | Path | None = None,
                   endpoint: str | None = None, token: str = "",
                   poster=None, env: dict | None = None,
                   tenant_id: str | None = None,
                   user_id: str | None = None) -> dict:
    """写回一条知识反馈（adopted / rejected / edited）。

    1. 更新条目状态与 ``feedback_history``（edited 同步更新 content 并保留
       旧正文于历史）；驳回条目 100% 入 K-3 复核队列；
    2. 写回 lightmem，必须拿到 ``memory_id`` 回执，并记入反馈日志；
    3. 返回 ``{"ok": True, "memory_id": ..., "entry": ..., ...}``。
    """
    status = str(status or "").strip().lower()
    if status not in FEEDBACK_STATUSES:
        raise FeedbackError(f"非法反馈状态：{status!r}",
                            code="bad_status")
    entry_id = str(entry_id or "").strip()
    if not entry_id:
        raise FeedbackError("entry_id 不能为空", code="missing_entry_id")
    at = _now_iso(now)
    if status == "edited":
        updated_text = new_content if new_content is not None else content
        if updated_text is None or not str(updated_text).strip():
            raise FeedbackError("edited 反馈必须提供非空正文",
                                code="missing_content")
        updated_text = str(updated_text)
    else:
        updated_text = None

    epath = _entries_path(root, entries_path)
    entries = _load_entries(epath)
    target = None
    for row in entries:
        if str(row.get("id") or "") == entry_id:
            target = row
            break
    if target is None:
        raise FeedbackError(f"知识条目不存在：{entry_id}",
                            code="not_found")

    old_status = str(target.get("status") or "candidate")
    old_content = str(target.get("content") or "")
    history = target.get("feedback_history")
    history = list(history) if isinstance(history, list) else []
    prev_score = 0.0
    try:
        prev_score = float(target.get("feedback_score", 0.0) or 0.0)
    except (TypeError, ValueError):
        prev_score = 0.0
    new_score = round(prev_score + FEEDBACK_DELTA[status], 6)

    # 先写 lightmem 拿回执；失败则不落库（避免无回执的脏写回）
    receipt = _persist_feedback_to_lightmem(
        target, status, note, endpoint=endpoint, token=token, poster=poster,
        env=env, tenant_id=tenant_id, user_id=user_id,
        new_content=updated_text)
    memory_id = receipt["memory_id"]

    event = {
        "at": at,
        "entry_id": entry_id,
        "status": status,
        "prev_status": old_status,
        "new_status": old_status,
        "note": str(note or ""),
        "reviewer": str(reviewer or ""),
        "memory_id": memory_id,
        "feedback_score_before": prev_score,
        "feedback_score_after": new_score,
    }
    if status == "edited":
        event["prev_content"] = old_content
        event["new_content"] = updated_text
        target["content"] = updated_text
        target["status"] = old_status if old_status in kb.ENTRY_STATUSES \
            and old_status != "rejected" else "review"
        event["new_status"] = target["status"]
    elif status == "adopted":
        target["status"] = STATUS_WRITEBACK["adopted"]
        event["new_status"] = target["status"]
    else:  # rejected
        target["status"] = STATUS_WRITEBACK["rejected"]
        event["new_status"] = target["status"]

    target["feedback_status"] = status
    target["feedback_score"] = new_score
    history.append(event)
    target["feedback_history"] = history
    target["updated_at"] = at
    # 保留未知字段，整表原子写回
    for idx, row in enumerate(entries):
        if row is target:
            entries[idx] = target
            break
    _write_entries(epath, entries)

    queue_record = None
    if status == "rejected":
        qpath = Path(queue_path) if queue_path is not None \
            else kq.review_queue_path(root)
        queue_record = kq.enqueue_review(
            target, path=qpath, decision="rejected",
            reasons=["feedback:rejected"],
            now=at)
        # 保证 100% 入队：enqueue 返回记录必须存在
        queued = any(
            (r.get("entry_id") == entry_id or r.get("id") == entry_id)
            for r in kq.load_review_queue(qpath))
        if not queued:  # pragma: no cover - 防御式兜底
            raise FeedbackError(
                f"驳回条目未能进入复核队列：{entry_id}",
                code="queue_failed")

    log_record = dict(event)
    if queue_record is not None:
        log_record["queue_status"] = queue_record.get("status", "")
    log_file = _feedback_log_path(root, feedback_log_path)
    _append_jsonl(log_file, log_record)

    return {
        "ok": True,
        "entry_id": entry_id,
        "status": status,
        "memory_id": memory_id,
        "lightmem_receipt": receipt["response"],
        "entry": target,
        "feedback": event,
        "queue_record": queue_record,
        "entries_path": str(epath),
        "feedback_log": str(log_file),
    }