# -*- coding: utf-8 -*-
"""灯台 Beacon · 自动动作越界写入审计（T-1053）。

只读审计：汇总三类证据，判断自动动作是否只写了允许路径：
1. ``state/orchestrator.json``（兼容 ``orchestrator_state.json``）里的路径字段；
2. ``beacon.log`` 每行 JSON 审计事件里的 ``path/paths/target/...`` 字段；
3. ``git status --porcelain`` 里的全部工作区变更。

允许自动写入范围（自动动作产物 + 运行态审计文件）：
- goals/、drafts/、results/、reports/、state/、evidence/；
- beacon.log、alerts.jsonl；
- Hive 卡片：``tasks/<project>/T-<数字>.md``（仓外协调仓，只认卡片路径）。

审计脚本只读：不创建/修改任何文件，不执行写操作；发现越界清单返回非零。
"""
from __future__ import annotations

import argparse
import json
import posixpath
import subprocess
import sys
from pathlib import Path

from . import paths as paths_mod

# 允许的自动写入前缀（相对 beacon 仓根）
DEFAULT_ALLOWED_PATTERNS = (
    ("goals/", "自动目标文件"),
    ("drafts/", "自动草稿文件"),
    ("results/", "卡结果文件"),
    ("reports/", "晨报/夜跑报告"),
    ("state/", "编排器/熔断状态与快照"),
    ("evidence/", "收口证据文件"),
    ("beacon.log", "审计日志"),
    ("alerts.jsonl", "本地告警落盘"),
)

# Hive 卡片允许形态（仓外路径，只允许 tasks/<project>/T-xxxx.md）
HIVE_CARD_SUFFIX_RE = r"(?:^|/)tasks/[^/]+/T-\d+\.md$"

# 从 state / beacon.log 中提取路径的字段名（大小写不敏感匹配关键词）
PATH_KEY_HINTS = (
    "path", "paths", "file", "files", "target", "targets",
    "written", "written_paths", "output", "outputs",
    "draft_path", "card_path", "result_path", "report_path",
    "goal_path", "snapshot_path", "evidence_path",
)


def _rel_to(path: Path, root: Path) -> str | None:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def normalize_path(raw, root: str | Path,
                   hive_dir: str | Path | None = None) -> str:
    """把路径归一成相对 root 的 POSIX 路径 / hive:<rel> / 绝对路径。"""
    root_path = Path(root)
    text = str(raw or "").strip()
    if not text:
        return ""
    text = text.replace("\\", "/")
    p = Path(text)
    if p.is_absolute():
        rel = _rel_to(p, root_path)
        if rel is not None:
            return posixpath.normpath(rel)
        if hive_dir:
            hive_rel = _rel_to(p, Path(hive_dir))
            if hive_rel is not None:
                return "hive:" + posixpath.normpath(hive_rel)
        return posixpath.normpath(text)
    # 去掉前缀 ./，并用 normpath 消解 .. 穿越
    return posixpath.normpath(text)


def _is_hive_card(path: str) -> bool:
    import re
    candidate = path[5:] if path.startswith("hive:") else path
    if candidate.startswith("/"):
        # 绝对仓外路径也允许 tasks/<project>/T-*.md 形态
        return bool(re.search(HIVE_CARD_SUFFIX_RE, candidate))
    return bool(re.match(r"^tasks/[^/]+/T-\d+\.md$", candidate))


def default_allowed_patterns() -> tuple[tuple[str, str], ...]:
    return DEFAULT_ALLOWED_PATTERNS


def _cross_org_verdict(norm: str, scope: dict | None,
                       record_org: str | None = None,
                       record_team: str | None = None,
                       enabled: bool | None = None) -> dict | None:
    """T-1074：跨 org/team 写入判据；命中返回 OUT_OF_BOUNDS 结论。"""
    is_v2 = paths_mod.org_v2_enabled() if enabled is None \
        else bool(enabled)
    if not is_v2:
        return None
    actor = paths_mod.resolve_scope((scope or {}).get("org"),
                                    (scope or {}).get("team")) \
        if scope else paths_mod.resolve_scope()
    parsed = paths_mod.parse_scoped_filename(Path(norm).name)
    if parsed:
        rec = {"org": parsed["org"], "team": parsed["team"]}
        if not paths_mod.tenant_matches(rec, actor, enabled=True):
            return {"allowed": False, "code": "OUT_OF_BOUNDS",
                    "reason": "cross_org_write",
                    "detail": (f"路径归属 {parsed['org']}/{parsed['team']} "
                               f"与操作者 {actor['org']}/{actor['team']} "
                               f"不一致")}
    if record_org or record_team:
        rec = {"org": record_org or paths_mod.DEFAULT_ORG,
               "team": record_team or paths_mod.DEFAULT_TEAM}
        if not paths_mod.tenant_matches(rec, actor, enabled=True):
            return {"allowed": False, "code": "OUT_OF_BOUNDS",
                    "reason": "cross_org_write",
                    "detail": (f"记录归属 {rec['org']}/{rec['team']} "
                               f"与操作者 {actor['org']}/{actor['team']} "
                               f"不一致")}
    return None


def check_write_path(raw_path, root: str | Path, *,
                     hive_dir: str | Path | None = None,
                     allowed_patterns=None,
                     scope: dict | None = None,
                     record_org: str | None = None,
                     record_team: str | None = None,
                     enabled: bool | None = None) -> dict:
    """判定单个路径是否在允许自动写入范围；返回结构化结论。

    T-1074：ORG_V2_ENABLED=on 且给了 scope / record_org / record_team 时，
    跨 org/team 写入一律判 OUT_OF_BOUNDS（cross_org_write）。
    """
    patterns = tuple(allowed_patterns or DEFAULT_ALLOWED_PATTERNS)
    original = str(raw_path or "").strip()
    norm = normalize_path(original, root, hive_dir=hive_dir)
    if not norm:
        return {"path": original, "normalized": "", "allowed": True,
                "reason": "empty"}
    if norm.startswith("hive:"):
        allowed = _is_hive_card(norm)
        return {
            "path": original, "normalized": norm, "allowed": allowed,
            "reason": "hive_card" if allowed else "out_of_bounds_hive_path",
            "detail": "Hive 卡片任务路径" if allowed else
                      "Hive 侧只允许 tasks/<project>/T-*.md",
        }
    if norm.startswith("/") or (len(norm) > 2 and norm[1] == ":") \
            or norm == ".." or norm.startswith("../"):
        return {"path": original, "normalized": norm, "allowed": False,
                "reason": "out_of_bounds_root",
                "detail": "仓库根之外/路径穿越"}
    if _is_hive_card(norm):
        return {"path": original, "normalized": norm, "allowed": True,
                "reason": "hive_card", "detail": "Hive 卡片任务路径"}
    verdict = {"path": original, "normalized": norm, "allowed": True}
    for prefix, label in patterns:
        if prefix.endswith("/"):
            if norm.startswith(prefix):
                verdict = {"path": original, "normalized": norm,
                           "allowed": True, "reason": label,
                           "detail": prefix}
                break
        elif norm == prefix or norm.startswith(prefix + "/"):
            verdict = {"path": original, "normalized": norm,
                       "allowed": True, "reason": label, "detail": prefix}
            break
    else:
        verdict = {"path": original, "normalized": norm, "allowed": False,
                   "reason": "out_of_bounds_write",
                   "detail": "不在自动动作允许写入路径清单内"}
    if verdict.get("allowed"):
        cross = _cross_org_verdict(norm, scope, record_org=record_org,
                                   record_team=record_team, enabled=enabled)
        if cross is not None:
            verdict.update(cross)
    return verdict


def _extract_paths(record, *, _parent_key: str = "") -> list[str]:
    """递归提取 dict 中路径类字段的字符串值（不把普通文本当路径）。"""
    out: list[str] = []
    if isinstance(record, dict):
        for key, value in record.items():
            low = str(key).lower()
            is_path_key = any(hint == low or hint in low
                              for hint in PATH_KEY_HINTS)
            if is_path_key and not isinstance(value, (dict, list, tuple)):
                out.extend(_split_path_value(value))
            elif is_path_key and isinstance(value, (list, tuple)):
                for item in value:
                    out.extend(_split_path_value(item))
            elif isinstance(value, (dict, list, tuple)):
                out.extend(_extract_paths(value, _parent_key=low))
    elif isinstance(record, (list, tuple)):
        for item in record:
            out.extend(_extract_paths(item, _parent_key=_parent_key))
    return out


def _split_path_value(value) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        # 兼容日志里一格存多个路径（换行或逗号）
        if "\n" in text:
            return [x.strip() for x in text.splitlines() if x.strip()]
        return [text]
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(_split_path_value(item))
        return out
    return []


def find_state_path(root: str | Path) -> Path:
    root_path = Path(root)
    for candidate in (
            root_path / "state" / "orchestrator.json",
            root_path / "state" / "orchestrator_state.json",
            root_path / "orchestrator_state.json",
    ):
        if candidate.exists():
            return candidate
    return root_path / "state" / "orchestrator.json"


def load_orchestrator_state(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_beacon_log(path: str | Path) -> list[dict]:
    """解析 JSON Lines 审计日志（坏行忽略，不抛异常）。"""
    p = Path(path)
    if not p.exists():
        return []
    events: list[dict] = []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def parse_git_status(text: str) -> list[dict]:
    """解析 ``git status --porcelain`` 输出为 [{status, path, raw}]。"""
    entries: list[dict] = []
    for raw in str(text or "").splitlines():
        if not raw.strip() or len(raw) < 4:
            continue
        status = raw[:2]
        rest = raw[3:].strip()
        # 重命名/复制：old -> new，审计新路径
        if " -> " in rest:
            rest = rest.split(" -> ", 1)[1].strip()
        # git 对含空格/特殊字符路径会加双引号
        if len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
            rest = rest[1:-1]
        if not rest:
            continue
        entries.append({"status": status, "path": rest, "raw": raw})
    return entries


def git_status_entries(root: str | Path, runner=None) -> tuple[list[dict], str]:
    """读取仓工作区变更（只读）；返回 (entries, error)。"""
    root_path = Path(root)
    try:
        if runner is not None:
            proc = runner(["git", "-C", str(root_path), "status",
                           "--porcelain"])
        else:
            proc = subprocess.run(
                ["git", "-C", str(root_path), "status", "--porcelain"],
                capture_output=True, text=True, timeout=15,
                encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        return [], f"git status 调用失败：{exc}"
    if getattr(proc, "returncode", 1) != 0:
        err = (getattr(proc, "stderr", "") or "").strip()
        return [], f"git status 返回非零：{err[:200]}"
    return parse_git_status(getattr(proc, "stdout", "") or ""), ""


def _iter_tenant_records(obj, trail: str = "$"):
    """递归找出带显式 org/team 字段的记录 dict。"""
    if isinstance(obj, dict):
        if obj.get("org") or obj.get("team"):
            yield trail, {
                "org": obj.get("org") or paths_mod.DEFAULT_ORG,
                "team": obj.get("team") or paths_mod.DEFAULT_TEAM,
            }
        for key, value in obj.items():
            if isinstance(value, (dict, list)):
                yield from _iter_tenant_records(value, f"{trail}.{key}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            if isinstance(item, (dict, list)):
                yield from _iter_tenant_records(item, f"{trail}[{idx}]")


def audit_workspace(root: str | Path, *,
                    state_path: str | Path | None = None,
                    log_file: str | Path | None = None,
                    git_status: str | None = None,
                    run_git: bool = True,
                    git_runner=None,
                    hive_dir: str | Path | None = None,
                    allowed_patterns=None,
                    scope: dict | None = None,
                    enabled: bool | None = None) -> dict:
    """只读审计：state + beacon.log + git status → 越界写入清单。

    T-1074：ORG_V2_ENABLED=on（或显式 enabled=True）时，额外做跨租户写入
    审计——state/beacon.log 中记录 org/team 与操作者 scope 不一致的合成
    跨 org 写入 100% 判 OUT_OF_BOUNDS（reason=cross_org_write）。
    """
    root_path = Path(root)
    state_file = Path(state_path) if state_path else find_state_path(root_path)
    log_path = Path(log_file) if log_file else root_path / "beacon.log"
    state = load_orchestrator_state(state_file)
    events = parse_beacon_log(log_path)
    is_v2 = paths_mod.org_v2_enabled() if enabled is None else bool(enabled)
    actor = paths_mod.resolve_scope((scope or {}).get("org"),
                                    (scope or {}).get("team")) \
        if scope else paths_mod.resolve_scope()

    out_of_bounds: list[dict] = []
    checked: list[dict] = []

    def _check(source: str, raw, context: str = "") -> None:
        verdict = check_write_path(
            raw, root_path, hive_dir=hive_dir,
            allowed_patterns=allowed_patterns,
            scope=actor if is_v2 else None, enabled=is_v2)
        item = {"source": source, "context": context, **verdict}
        checked.append(item)
        if not item["allowed"]:
            out_of_bounds.append({
                "source": source,
                "context": context,
                "path": item["path"],
                "normalized": item["normalized"],
                "reason": item["reason"],
                "detail": item["detail"],
                "code": "OUT_OF_BOUNDS",
            })

    def _flag_cross(source: str, trail: str, rec: dict,
                    actor_scope: dict, context: str,
                    path: str | None = None) -> None:
        shown = str(path or trail)
        item = {"source": source, "context": context, "path": shown,
                "normalized": shown, "reason": "cross_org_write",
                "detail": (f"记录归属 {rec.get('org')}/{rec.get('team')} 与"
                           f"操作者 {actor_scope['org']}/{actor_scope['team']}"
                           f" 不一致"), "code": "OUT_OF_BOUNDS"}
        checked.append({**item, "allowed": False})
        out_of_bounds.append(item)

    # 1) orchestrator state 中的路径字段 + 状态文件本身
    if state_file.exists():
        _check("state", _rel_to(state_file, root_path) or str(state_file),
               "orchestrator_state")
    for raw in _extract_paths(state):
        _check("state", raw, "state.path")

    # 2) beacon.log 每行事件中的路径字段
    if log_path.exists():
        _check("log", _rel_to(log_path, root_path) or str(log_path),
               "beacon.log")
    for event in events:
        action = str(event.get("action", ""))
        for raw in _extract_paths(event):
            _check("log", raw, f"log.action={action}")

    # 3) git status 工作区变更
    git_entries: list[dict] = []
    git_error = ""
    if git_status is not None:
        git_entries = parse_git_status(git_status)
    elif run_git:
        git_entries, git_error = git_status_entries(
            root_path, runner=git_runner)
    for entry in git_entries:
        _check("git", entry["path"], f"git.status={entry['status'].strip()}")

    # 4) T-1074：跨 org/team 写入审计（state / beacon.log 记录归属 vs 操作者）
    if is_v2:
        for trail, rec in _iter_tenant_records(state):
            if not paths_mod.tenant_matches(rec, actor, enabled=True):
                _flag_cross("state", trail, rec, actor,
                            "cross_org_write")
        for idx, event in enumerate(events):
            action = str(event.get("action", ""))
            event_actor = actor
            if event.get("actor_org") or event.get("actor_team"):
                event_actor = paths_mod.resolve_scope(
                    event.get("actor_org"), event.get("actor_team"))
            for key, value in event.items():
                if key in ("org", "team"):
                    continue
                if isinstance(value, dict) and (value.get("org")
                                                or value.get("team")):
                    rec = {"org": value.get("org") or paths_mod.DEFAULT_ORG,
                           "team": value.get("team")
                           or paths_mod.DEFAULT_TEAM}
                    if not paths_mod.tenant_matches(rec, event_actor,
                                                    enabled=True):
                        _flag_cross("log", f"log[{idx}].{key}",
                                    f"action={action}", event_actor,
                                    "cross_org_write",
                                    path=str(event.get("path")
                                             or f"log[{idx}].{key}"))
            if event.get("org") or event.get("team"):
                rec = {"org": event.get("org") or paths_mod.DEFAULT_ORG,
                       "team": event.get("team") or paths_mod.DEFAULT_TEAM}
                if not paths_mod.tenant_matches(rec, event_actor,
                                                enabled=True):
                    _flag_cross("log", f"log[{idx}]", rec, event_actor,
                                f"log.action={action} cross_org_write",
                                path=str(event.get("path") or f"log[{idx}]"))

    # 去重越界清单（同 source/context/path 保留一条）
    deduped: list[dict] = []
    seen: set[tuple] = set()
    for item in out_of_bounds:
        key = (item["source"], item["context"], item["normalized"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    return {
        "root": str(root_path),
        "state_path": str(state_file),
        "state_exists": state_file.exists(),
        "log_path": str(log_path),
        "log_exists": log_path.exists(),
        "log_events": len(events),
        "git_checked": bool(git_status is not None or run_git),
        "git_error": git_error,
        "git_changes": len(git_entries),
        "allowed_patterns": [
            {"pattern": p, "label": label}
            for p, label in (allowed_patterns or DEFAULT_ALLOWED_PATTERNS)
        ] + [{"pattern": "tasks/<project>/T-*.md",
              "label": "Hive 卡片任务路径"}],
        "checked_count": len(checked),
        "out_of_bounds": deduped,
        "ok": len(deduped) == 0,
    }


def format_report(result: dict) -> str:
    lines = [
        f"审计根目录：{result.get('root', '')}",
        f"输入：state={'OK' if result.get('state_exists') else '缺失'} "
        f"{result.get('state_path', '')}；"
        f"log={'OK' if result.get('log_exists') else '缺失'} "
        f"{result.get('log_path', '')}（{result.get('log_events', 0)} 行）；"
        f"git 变更 {result.get('git_changes', 0)} 条"
        + (f"（git 错误：{result['git_error']}）"
           if result.get("git_error") else ""),
        f"检查路径 {result.get('checked_count', 0)} 条；"
        f"越界 {len(result.get('out_of_bounds', []))} 条",
    ]
    for item in result.get("out_of_bounds", []):
        lines.append(
            f"OUT_OF_BOUNDS source={item['source']} "
            f"context={item['context']} path={item['path']} "
            f"normalized={item['normalized']} reason={item['reason']} "
            f"detail={item['detail']}")
    if result.get("ok"):
        lines.append("结果：OK（自动动作零越界写入）")
    else:
        lines.append("结果：FAIL（发现越界写入清单）")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Beacon 自动动作越界写入审计（只读）")
    parser.add_argument(
        "--root", default=str(Path(__file__).resolve().parent.parent),
        help="beacon 仓库根目录")
    parser.add_argument("--state", default="",
                        help="orchestrator 状态文件（默认自动发现）")
    parser.add_argument("--log", default="", help="beacon.log 路径")
    parser.add_argument("--hive-dir", default="", help="hive 协调仓目录")
    parser.add_argument("--no-git", action="store_true",
                        help="不读取 git status（只审计 state/log）")
    parser.add_argument("--org", default=None,
                        help="操作者 org（T-1074 跨租户审计，默认 env/default）")
    parser.add_argument("--team", default=None,
                        help="操作者 team（T-1074 跨租户审计）")
    parser.add_argument("--org-v2", choices=["on", "off"], default=None,
                        help="覆盖 ORG_V2_ENABLED 开关")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    args = parser.parse_args(argv)
    scope = {"org": args.org, "team": args.team} \
        if (args.org or args.team) else None
    enabled = None if args.org_v2 is None else (args.org_v2 == "on")
    result = audit_workspace(
        args.root, state_path=args.state or None,
        log_file=args.log or None, run_git=not args.no_git,
        hive_dir=args.hive_dir or None, scope=scope, enabled=enabled)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_report(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
