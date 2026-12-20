# -*- coding: utf-8 -*-
"""灯台 Beacon · 目标队列 goals/。

一个目标一个 Markdown 文件，命名 goals/G-0001-<标题>.md；
frontmatter 字段：id/title/priority/deadline/auto_decompose/owner，
正文写目标描述与验收口径。解析与写回不丢正文。
"""
from __future__ import annotations

import re
from pathlib import Path

from . import paths as paths_mod

# 目标状态：新增时不写 status（视为 active），update_status 写入这三个之一
VALID_STATUSES = ("done", "partial", "blocked")
DEFAULT_PRIORITY = "P2"
ID_PATTERN = re.compile(r"^G-\d{4}$")


class GoalError(ValueError):
    """目标队列操作失败（重复 id / 非法状态 / 文件损坏等）。"""


# ---------------------------------------------------------------------------
# frontmatter 解析与写回（不丢正文）
# ---------------------------------------------------------------------------

def parse_frontmatter(text: str) -> tuple[dict, str]:
    """拆出 frontmatter 字典与正文原文。正文逐字节保留。"""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines(keepends=True)
    # 找第二个 ---
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            meta: dict = {}
            for raw in lines[1:i]:
                line = raw.rstrip("\r\n")
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                if ":" not in line:
                    continue
                key, _, value = line.partition(":")
                meta[key.strip()] = _coerce(value.strip())
            body = "".join(lines[i + 1:])
            return meta, body
    return {}, text


def _coerce(value: str):
    """标量弱类型化：true/false、整数、其余当字符串。"""
    low = value.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if value.isdigit():
        return int(value)
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        return value[1:-1]
    return value


def dump_frontmatter(meta: dict, body: str) -> str:
    """把 frontmatter 字典写回文件，键序固定，正文原样保留。"""
    keys = ["id", "title", "priority", "deadline", "auto_decompose",
            "owner", "org", "team", "status"]
    lines = ["---"]
    for key in keys:
        if key not in meta:
            continue
        value = meta[key]
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, int):
            rendered = str(value)
        else:
            rendered = str(value)
        lines.append(f"{key}: {rendered}")
    lines.append("---")
    return "\n".join(lines) + "\n" + body


def find_goal_file(goals_dir: Path, goal_id: str) -> Path:
    """按 frontmatter 的 id 定位目标文件（文件名前缀 = id）。"""
    if not ID_PATTERN.match(goal_id):
        raise GoalError(f"非法目标 id：{goal_id!r}（应为 G-0001 形式）")
    matches = sorted(goals_dir.glob(f"{goal_id}-*.md"))
    if not matches:
        raise GoalError(f"目标不存在：{goal_id}")
    return matches[0]


def _ensure_visible(meta: dict, scope: dict | None,
                    enabled: bool | None, goal_id: str) -> None:
    """T-1074：ORG_V2_ENABLED=on 时按 org/team 隔离，越界视为不可见。"""
    if not paths_mod.tenant_matches(meta, scope, enabled=enabled):
        raise GoalError(f"目标不存在或当前租户不可见：{goal_id}")


def read_goal(goals_dir: Path, goal_id: str, scope: dict | None = None,
              enabled: bool | None = None) -> dict:
    """读目标：{meta, body, path}。无 status 字段时补 active。

    T-1074：传 scope 且 ORG_V2_ENABLED=on 时做租户隔离（越界抛 GoalError）。
    """
    path = find_goal_file(goals_dir, goal_id)
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    meta.setdefault("status", "active")
    meta["_path"] = str(path)
    _ensure_visible(meta, scope, enabled, goal_id)
    return meta


# ---------------------------------------------------------------------------
# 目标增删查改
# ---------------------------------------------------------------------------

def _next_id(goals_dir: Path) -> str:
    """扫描现有 G-#### 取最大号 +1。"""
    max_no = 0
    for path in goals_dir.glob("G-*.md"):
        m = re.match(r"G-(\d{4})-", path.name)
        if m:
            max_no = max(max_no, int(m.group(1)))
    return f"G-{max_no + 1:04d}"


def _slug(title: str) -> str:
    """标题转安全文件名片段：中文保留，去路径分隔符与空白。"""
    slug = re.sub(r"[\\/:*?\"<>|\s]+", "-", title).strip("-")
    return slug[:40] or "untitled"


def add_goal(goals_dir: Path, title: str, priority: str = DEFAULT_PRIORITY,
             deadline: str = "", auto_decompose: bool = True,
             owner: str = "", body: str = "",
             org: str = "", team: str = "") -> dict:
    """新增目标：生成 id、写 frontmatter + 正文，返回读回的目标字典。

    T-1074：ORG_V2_ENABLED=on 或显式传入 org/team 时，记录与文件名都带
    org/team 维度；否则保持 V10 老语义（文件名/字段逐字节一致）。
    """
    if not title or not title.strip():
        raise GoalError("目标标题不能为空")
    goals_dir.mkdir(parents=True, exist_ok=True)
    goal_id = _next_id(goals_dir)
    meta = {
        "id": goal_id,
        "title": title.strip(),
        "priority": priority,
        "deadline": deadline,
        "auto_decompose": auto_decompose,
        "owner": owner,
    }
    enabled = paths_mod.org_v2_enabled()
    use_tenant = bool(org or team or enabled)
    legacy_name = f"{goal_id}-{_slug(title)}.md"
    if use_tenant:
        scope = paths_mod.resolve_scope(org or None, team or None)
        meta["org"] = scope["org"]
        meta["team"] = scope["team"]
        filename = paths_mod.scoped_filename(
            legacy_name, scope["org"], scope["team"])
    else:
        filename = legacy_name
    path = goals_dir / filename
    path.write_text(dump_frontmatter(meta, body), encoding="utf-8")
    return read_goal(goals_dir, goal_id)


def list_goals(goals_dir: Path, status: str | None = None,
               scope: dict | None = None,
               enabled: bool | None = None) -> list[dict]:
    """列出全部目标，按 priority（P1 优先）与 id 排序；可过滤状态/租户。"""
    if not goals_dir.exists():
        return []
    goals = []
    for path in sorted(goals_dir.glob("G-*.md")):
        meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        if not meta.get("id"):
            continue
        meta.setdefault("status", "active")
        meta["_path"] = str(path)
        if status is not None and meta["status"] != status:
            continue
        if not paths_mod.tenant_matches(meta, scope, enabled=enabled):
            continue
        goals.append(meta)
    order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    goals.sort(key=lambda g: (order.get(str(g.get("priority", "P2")), 9),
                              str(g.get("id", ""))))
    return goals


def show_goal(goals_dir: Path, goal_id: str, scope: dict | None = None,
              enabled: bool | None = None) -> dict:
    """查单个目标（不存在或越界抛 GoalError）。"""
    return read_goal(goals_dir, goal_id, scope=scope, enabled=enabled)


def update_status(goals_dir: Path, goal_id: str, status: str,
                  scope: dict | None = None,
                  enabled: bool | None = None) -> dict:
    """更新目标状态（done|partial|blocked），写回不丢正文。"""
    if status not in VALID_STATUSES:
        raise GoalError(
            f"非法状态 {status!r}，可选：{'/'.join(VALID_STATUSES)}")
    path = find_goal_file(goals_dir, goal_id)
    text = path.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(text)
    _ensure_visible(meta, scope, enabled, goal_id)
    meta["status"] = status
    path.write_text(dump_frontmatter(meta, body), encoding="utf-8")
    return read_goal(goals_dir, goal_id)


def goal_summary(goals_dir: Path, scope: dict | None = None,
                 enabled: bool | None = None) -> dict:
    """队列总览：各状态计数 + 总数（可按租户隔离）。"""
    goals = list_goals(goals_dir, scope=scope, enabled=enabled)
    counts = {"active": 0, "done": 0, "partial": 0, "blocked": 0}
    for g in goals:
        key = str(g.get("status", "active"))
        counts[key] = counts.get(key, 0) + 1
    return {"total": len(goals), **counts}
