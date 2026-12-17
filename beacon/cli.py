# -*- coding: utf-8 -*-
"""灯台 Beacon · CLI 入口：beacon add / drafts / status。

用法：
    beacon add "目标标题" --priority P1 --deadline 2026-12-31
    beacon drafts            # 草稿队列（P0 骨架：目录未建则提示后续卡）
    beacon status            # 目标队列总览
    beacon status --goal G-0001   # 查单个目标
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import config as cfg_mod
from . import goals as goals_mod
from . import log as log_mod


def _resolve_paths(config: dict) -> dict:
    """把相对路径配置解析为（相对仓库根）路径。"""
    root = Path(__file__).resolve().parent.parent
    return {
        "goals_dir": (root / config["goals_dir"])
        if not Path(config["goals_dir"]).is_absolute()
        else Path(config["goals_dir"]),
        "drafts_dir": (root / config["drafts_dir"])
        if not Path(config["drafts_dir"]).is_absolute()
        else Path(config["drafts_dir"]),
        "log_file": (root / config["log_file"])
        if not Path(config["log_file"]).is_absolute()
        else Path(config["log_file"]),
    }


def cmd_add(args: argparse.Namespace, config: dict) -> int:
    paths = _resolve_paths(config)
    goal = goals_mod.add_goal(
        paths["goals_dir"], args.title,
        priority=args.priority, deadline=args.deadline or "",
        auto_decompose=not args.no_auto_decompose,
        owner=args.owner or "",
        body=args.body or "",
    )
    log_mod.audit(paths["log_file"], "goal.add",
                  goal_id=goal["id"], priority=goal["priority"])
    print(f"已新增目标 {goal['id']}：{goal['title']}")
    print(f"  文件：{goal['_path']}")
    return 0


def cmd_drafts(args: argparse.Namespace, config: dict) -> int:
    paths = _resolve_paths(config)
    drafts = paths["drafts_dir"]
    if not drafts.exists():
        print(f"草稿目录 {drafts} 尚未建立（分解器在后续卡 T-0945 落地）。")
        return 0
    files = sorted(drafts.glob("*.md"))
    if not files:
        print("草稿队列为空。")
        return 0
    print(f"草稿队列（{len(files)} 条）：")
    for path in files:
        meta, _ = goals_mod.parse_frontmatter(
            path.read_text(encoding="utf-8"))
        risk = meta.get("risk", "?")
        print(f"  {meta.get('id', path.stem)}  risk={risk}  {path.name}")
    return 0


def cmd_status(args: argparse.Namespace, config: dict) -> int:
    paths = _resolve_paths(config)
    if args.goal:
        goal = goals_mod.show_goal(paths["goals_dir"], args.goal)
        body = Path(goal["_path"]).read_text(encoding="utf-8")
        _, body = goals_mod.parse_frontmatter(body)
        print(f"== {goal['id']} {goal['title']} ==")
        for key in ("priority", "deadline", "auto_decompose", "owner",
                    "status"):
            if key in goal:
                print(f"  {key}: {goal[key]}")
        if body.strip():
            print("\n" + body.strip())
        return 0
    summary = goals_mod.goal_summary(paths["goals_dir"])
    print(f"目标队列：共 {summary['total']} 个 "
          f"（active {summary['active']} / done {summary['done']} / "
          f"partial {summary['partial']} / blocked {summary['blocked']}）")
    for goal in goals_mod.list_goals(paths["goals_dir"]):
        print(f"  {goal['id']}  [{goal.get('status', 'active')}]  "
              f"{goal.get('priority', 'P2')}  {goal['title']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="beacon", description="灯台 Beacon · OPC 编排层 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="新增目标")
    p_add.add_argument("title", help="目标标题")
    p_add.add_argument("--priority", default="P2",
                       choices=["P0", "P1", "P2", "P3"])
    p_add.add_argument("--deadline", default="", help="截止日期（自由文本）")
    p_add.add_argument("--owner", default="", help="目标 owner")
    p_add.add_argument("--no-auto-decompose", action="store_true",
                       help="关闭自动分解（P3 放开前的保守开关）")
    p_add.add_argument("--body", default="", help="目标正文（描述与验收口径）")
    p_add.set_defaults(func=cmd_add)

    p_drafts = sub.add_parser("drafts", help="查看草稿队列")
    p_drafts.set_defaults(func=cmd_drafts)

    p_status = sub.add_parser("status", help="目标队列总览 / 查单个目标")
    p_status.add_argument("--goal", default=None, help="目标 id（如 G-0001）")
    p_status.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = cfg_mod.load_config()
    try:
        return args.func(args, config)
    except goals_mod.GoalError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())