# -*- coding: utf-8 -*-
"""灯台 Beacon · 人审队列闭环（T-0981）。

职责：
- list_pending()：列出 approval=need_approval 的待审草稿；
- show_draft()：展示待审草稿全文（frontmatter + 正文）；
- approve()/reject()：人审流转，写回审批人 reviewed_by 与时间 reviewed_at，
  保留正文与其余 frontmatter 字段不丢；
- approve_all()：批量批准全部待审草稿；
- count_pending()/pending_note()：给编排器/日报提供「N 张待审」注记。

已批准的草稿由 dispatcher.load_approved_drafts() 消费；need_approval 未决的
草稿不会被派活（调度器只读 approval=approved），并在日报注明待审计数。
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from . import decomposer as dec_mod
from . import goals as goals_mod
from . import log as log_mod

PENDING = dec_mod.APPROVAL_PENDING
APPROVED = dec_mod.APPROVAL_APPROVED
REJECTED = dec_mod.APPROVAL_REJECTED

_REVIEW_KEYS = ("approval", "reviewed_by", "reviewed_at",
                "approved_by", "approved_at", "rejected_by", "rejected_at")


class ApprovalError(ValueError):
    """审批操作非法（草稿不存在 / 状态不允许流转）。"""


def _now_iso(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_reviewer(reviewer: str | None = None) -> str:
    if reviewer:
        return str(reviewer)
    import os
    return (os.environ.get("BEACON_REVIEWER")
            or os.environ.get("BEACON_APPROVER")
            or os.environ.get("USERNAME")
            or os.environ.get("USER")
            or "human")


def _find_draft_path(drafts_dir: str | Path, draft_id: str) -> Path:
    drafts_dir = Path(drafts_dir)
    for candidate in sorted(drafts_dir.glob(f"{draft_id}-*.md")):
        meta, _ = goals_mod.parse_frontmatter(
            candidate.read_text(encoding="utf-8"))
        if str(meta.get("id", "")) == str(draft_id):
            return candidate
    # 兼容文件名就是 <id>.md
    direct = drafts_dir / f"{draft_id}.md"
    if direct.exists():
        return direct
    raise ApprovalError(f"草稿不存在：{draft_id}")


def list_pending(drafts_dir: str | Path) -> list[dict]:
    """待审队列：approval=need_approval 的草稿（按 id 排序）。"""
    return [d for d in dec_mod.list_drafts(drafts_dir)
            if str(d.get("approval", "")) == PENDING]


def count_pending(drafts_dir: str | Path) -> int:
    return len(list_pending(drafts_dir))


def pending_note(drafts_dir: str | Path) -> str:
    """待审注记文本；无待审返回空串。"""
    n = count_pending(drafts_dir)
    return f"{n} 张待审" if n else ""


def show_draft(drafts_dir: str | Path, draft_id: str) -> str:
    """展示待审草稿全文（frontmatter + 正文原样）。"""
    path = _find_draft_path(drafts_dir, draft_id)
    return path.read_text(encoding="utf-8")


def _rewrite_frontmatter(text: str, updates: dict) -> str:
    """行级更新 frontmatter，保留键序、未知字段与正文原文。"""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise ApprovalError("草稿缺少 frontmatter")
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        raise ApprovalError("草稿 frontmatter 未闭合")
    header = lines[1:end]
    body = "".join(lines[end + 1:])
    kept = []
    for raw in header:
        line = raw.rstrip("\r\n")
        key = line.partition(":")[0].strip() if ":" in line else ""
        if key in _REVIEW_KEYS:
            continue
        kept.append(raw if raw.endswith("\n") else raw + "\n")
    for key, value in updates.items():
        kept.append(f"{key}: {value}\n")
    return "---\n" + "".join(kept) + "---\n" + body


def review(drafts_dir: str | Path, draft_id: str, decision: str, *,
           reviewer: str | None = None, now: datetime | None = None,
           log_file: str | Path = "beacon.log") -> dict:
    """人审流转：decision ∈ {approved, rejected}（或 approve/reject 别名）。"""
    decision = str(decision).lower()
    if decision in ("approve", "approved"):
        decision = APPROVED
    elif decision in ("reject", "rejected"):
        decision = REJECTED
    else:
        raise ApprovalError(f"非法审批结果：{decision!r}（只能 approved/rejected）")
    path = _find_draft_path(drafts_dir, draft_id)
    text = path.read_text(encoding="utf-8")
    meta, _ = goals_mod.parse_frontmatter(text)
    current = str(meta.get("approval", ""))
    if current in (APPROVED, REJECTED):
        raise ApprovalError(f"草稿 {draft_id} 已是 {current}，不重复审批")
    who = _default_reviewer(reviewer)
    ts = _now_iso(now)
    updates = {
        "approval": decision,
        "reviewed_by": who,
        "reviewed_at": ts,
    }
    if decision == APPROVED:
        updates["approved_by"] = who
        updates["approved_at"] = ts
    else:
        updates["rejected_by"] = who
        updates["rejected_at"] = ts
    path.write_text(_rewrite_frontmatter(text, updates), encoding="utf-8")
    log_mod.audit(log_file, "draft.approve" if decision == APPROVED
                  else "draft.reject", draft_id=draft_id,
                  approval=decision, reviewer=who)
    updated, _ = goals_mod.parse_frontmatter(
        path.read_text(encoding="utf-8"))
    updated["_path"] = str(path)
    return updated


def approve(drafts_dir: str | Path, draft_id: str, *,
            reviewer: str | None = None, now: datetime | None = None,
            log_file: str | Path = "beacon.log") -> dict:
    return review(drafts_dir, draft_id, APPROVED, reviewer=reviewer,
                  now=now, log_file=log_file)


def reject(drafts_dir: str | Path, draft_id: str, *,
           reviewer: str | None = None, now: datetime | None = None,
           log_file: str | Path = "beacon.log") -> dict:
    return review(drafts_dir, draft_id, REJECTED, reviewer=reviewer,
                  now=now, log_file=log_file)


def approve_all(drafts_dir: str | Path, *, reviewer: str | None = None,
                now: datetime | None = None,
                log_file: str | Path = "beacon.log") -> list[dict]:
    """批量批准全部待审草稿，返回已批准列表。"""
    approved = []
    for d in list_pending(drafts_dir):
        did = str(d.get("id", ""))
        if not did:
            continue
        approved.append(approve(drafts_dir, did, reviewer=reviewer,
                                now=now, log_file=log_file))
    return approved