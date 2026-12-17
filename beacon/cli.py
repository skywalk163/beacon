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
import json
import sys
from pathlib import Path

from . import approval as approval_mod
from . import config as cfg_mod
from . import credential as credential_mod
from . import goals as goals_mod
from . import log as log_mod
from . import orchestrator as orch_mod
from . import preflight as preflight_mod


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


def cmd_approval(args: argparse.Namespace, config: dict) -> int:
    """beacon approval：人审队列 list / show / approve / reject（含 --all）。"""
    paths = _resolve_paths(config)
    drafts = paths["drafts_dir"]
    log_file = paths["log_file"]
    action = getattr(args, "approval_action", None)
    if action == "list":
        pending = approval_mod.list_pending(drafts)
        if not pending:
            print("待审队列为空。")
            return 0
        print(f"待审队列（{len(pending)} 张待审）：")
        for d in pending:
            print(f"  {d.get('id')}  risk={d.get('risk', '?')}  "
                  f"title={d.get('title', '')}")
        return 0
    if action == "show":
        if not args.draft_id:
            print("show 需要草稿 id", file=sys.stderr)
            return 2
        text = approval_mod.show_draft(drafts, args.draft_id)
        sys.stdout.write(text)
        if not text.endswith("\n"):
            sys.stdout.write("\n")
        return 0
    if action == "approve":
        if getattr(args, "all_pending", False):
            done = approval_mod.approve_all(
                drafts, reviewer=args.by, log_file=log_file)
            print(f"已批准 {len(done)} 张待审草稿")
            return 0
        if not args.draft_id:
            print("approve 需要草稿 id 或 --all", file=sys.stderr)
            return 2
        result = approval_mod.approve(
            drafts, args.draft_id, reviewer=args.by, log_file=log_file)
        print(f"{args.draft_id} → {result.get('approval')} "
              f"（审批人 {result.get('reviewed_by')}）")
        return 0
    if action == "reject":
        if not args.draft_id:
            print("reject 需要草稿 id", file=sys.stderr)
            return 2
        result = approval_mod.reject(
            drafts, args.draft_id, reviewer=args.by, log_file=log_file)
        print(f"{args.draft_id} → {result.get('approval')} "
              f"（审批人 {result.get('reviewed_by')}）")
        return 0
    print("用法：beacon approval {list|show|approve|reject} ...",
          file=sys.stderr)
    return 2


def cmd_preflight(args: argparse.Namespace, config: dict) -> int:
    """beacon preflight：五类真服务只读连通性预检。"""
    root = args.root or None
    report = preflight_mod.run_preflight(config, root=root)
    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(preflight_mod.format_report(report))
    return 0 if report.get("ok") else 1


def cmd_run_once(args: argparse.Namespace, config: dict) -> int:
    """beacon run-once：真跑一轮（--dry-run 只读演练，零写副作用）。

    真跑前预检未通过直接拒绝；dry-run 是只读安全演练，预检未通过仍会
    把报告显式打出来，并继续产出只读计划（绝不写任何业务数据）。
    """
    root = args.root or None
    report = preflight_mod.run_preflight(config, root=root)
    if not report.get("ok") and not args.dry_run:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "preflight": report},
                             ensure_ascii=False, indent=2))
        else:
            print(preflight_mod.format_report(report))
            print("预检未通过，拒绝启动 run-once。", file=sys.stderr)
        return 1
    result = orch_mod.run_once(
        config, root=root, dry_run=bool(args.dry_run), preflight=report)
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(preflight_mod.format_report(report))
        if not report.get("ok"):
            print("警告：预检未通过，dry-run 只输出只读计划，"
                  "不会启动真跑。", file=sys.stderr)
        print(orch_mod.format_run_result(result))
    return 0 if not result.get("errors") else 1


def cmd_run_night(args: argparse.Namespace, config: dict) -> int:
    """beacon run-night：预检 → 夜跑循环 → 晨报。"""
    root = args.root or None
    try:
        result = orch_mod.run_night(
            config, root=root, dry_run=bool(args.dry_run),
            max_iterations=args.max_iterations, max_hours=args.max_hours,
            interval_seconds=args.interval)
    except preflight_mod.PreflightError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(preflight_mod.format_report(result.get("preflight") or {}))
        print(orch_mod.format_night_result(result))
    return 0 if result.get("ok") else 1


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

    p_approval = sub.add_parser(
        "approval", help="人审队列闭环：list / show / approve / reject")
    ap_sub = p_approval.add_subparsers(dest="approval_action", required=True)
    ap_list = ap_sub.add_parser("list", help="列出待审草稿")
    ap_list.set_defaults(func=cmd_approval)

    ap_show = ap_sub.add_parser("show", help="展示草稿全文（frontmatter+正文）")
    ap_show.add_argument("draft_id", help="草稿 id（D-0001）")
    ap_show.set_defaults(func=cmd_approval)

    ap_approve = ap_sub.add_parser("approve", help="批准草稿（或 --all 批量）")
    ap_approve.add_argument("draft_id", nargs="?", default=None,
                            help="草稿 id（D-0001）")
    ap_approve.add_argument("--all", dest="all_pending", action="store_true",
                            help="批准全部待审草稿")
    ap_approve.add_argument("--by", default=None, help="审批人（默认当前用户）")
    ap_approve.set_defaults(func=cmd_approval)

    ap_reject = ap_sub.add_parser("reject", help="驳回草稿")
    ap_reject.add_argument("draft_id", help="草稿 id（D-0001）")
    ap_reject.add_argument("--by", default=None, help="审批人（默认当前用户）")
    ap_reject.set_defaults(func=cmd_approval)

    p_preflight = sub.add_parser(
        "preflight", help="真服务连通性预检（只探不写）")
    p_preflight.add_argument("--json", action="store_true",
                             help="输出结构化 JSON 报告")
    p_preflight.add_argument("--root", default=None,
                             help="beacon 数据根目录（默认仓根）")
    p_preflight.set_defaults(func=cmd_preflight)

    p_run_once = sub.add_parser(
        "run-once", help="真跑一轮编排（--dry-run 只读演练）")
    p_run_once.add_argument("--dry-run", action="store_true",
                            help="连真服务读状态但不发卡/不建会话/不写记忆")
    p_run_once.add_argument("--json", action="store_true",
                            help="输出结构化 JSON")
    p_run_once.add_argument("--root", default=None,
                            help="beacon 数据根目录（默认仓根）")
    p_run_once.set_defaults(func=cmd_run_once)

    p_run_night = sub.add_parser(
        "run-night", help="夜跑入口：预检 → 循环编排 → 晨报")
    p_run_night.add_argument("--dry-run", action="store_true",
                             help="只跑一轮只读演练")
    p_run_night.add_argument("--max-iterations", type=int, default=12,
                             help="最大轮次（默认 12）")
    p_run_night.add_argument("--max-hours", type=float, default=None,
                             help="最长运行小时数（默认不限）")
    p_run_night.add_argument("--interval", type=float, default=None,
                             help="轮次间隔秒数（默认配置 watch_interval_seconds）")
    p_run_night.add_argument("--json", action="store_true",
                             help="输出结构化 JSON")
    p_run_night.add_argument("--root", default=None,
                             help="beacon 数据根目录（默认仓根）")
    p_run_night.set_defaults(func=cmd_run_night)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # T-1018：值守级凭据（进程 env → Credential Manager → 用户级 env）。
    # 计划任务拉起的是全新进程，这一步让 preflight/harness 不依赖手工 export。
    credential_mod.load_into_environ()
    config = cfg_mod.load_config()
    try:
        return args.func(args, config)
    except (goals_mod.GoalError, approval_mod.ApprovalError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())