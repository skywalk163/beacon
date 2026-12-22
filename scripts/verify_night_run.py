#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 夜跑验收器（V-2）。

读取一次夜跑产物目录（reports/night-<date>/），输出结构化验收结论：

P0 硬门禁：
  - 领卡数 claimed >= 5，完成数 done >= 5；
  - 每张完成卡都有 hive res 结果，且 verify 强度为 strong-pass；
  - 每张完成卡都有 lightmem 沉淀 memory_id，且 visibility=tenant；
  - 晨报含「昨夜灯台值守：领 X 卡、完 Y 张、失败 Z 张」且数字满足门禁；
  - 零人工干预（分解阶段人审除外）：人审必须有 draft.approve 记录，
    审批之后不得再出现人工动作；
  - 失败卡记录在案（记录不否决，只列出）。

产物约定（缺省文件名）：
  preflight.json           preflight --json 输出
  run_night.json           run-night --json 输出
  beacon.log               编排审计日志（JSON lines）
  hive_cards.json          本夜相关卡片列表（list 或 {"cards": [...]}）
  hive_results/<tid>.json  每张卡的 hive result --json 输出
  lightmem_records.json    lightmem 写入证据（list 或 {"memories": [...]}）
  daily.md                 晨报原文

用法：
  python scripts/verify_night_run.py reports/night-2026-12-17 [--json]
退出码：0 = 门禁通过；1 = 未通过；2 = 输入目录不存在。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

MIN_CLAIMED = 5
MIN_DONE = 5

CARD_RE = re.compile(r"T-\d+")
DAILY_RE = re.compile(
    r"昨夜灯台值守：\s*领\s*(\d+)\s*卡、完\s*(\d+)\s*张、失败\s*(\d+)\s*张")
MANUAL_ACTION_RE = re.compile(
    r"(manual|human[._-]?action|human[._-]?override|operator|手工|人工干预)",
    re.IGNORECASE)
FAILED_STATES = {"failed", "fail", "blocked", "timeout", "error"}


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _as_items(data: Any, key: str) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        value = data.get(key)
        if isinstance(value, list):
            return value
        if isinstance(data.get("items"), list):
            return data["items"]
    return []


def _card_id(item: dict) -> str:
    return str(item.get("card_id") or item.get("id") or item.get("task")
               or item.get("tid") or "").strip()


def _is_strong_pass(result: dict) -> bool:
    """hive result 是否 verify strong-pass。"""
    if not isinstance(result, dict):
        return False
    strength = str(result.get("verify_strength") or "").strip().lower()
    if strength == "strong-pass":
        return True
    if strength:
        # 明确写出的非 strong-pass（weak-pass / strong-fail 等）一律不认
        return False
    entries = result.get("verify_entries") or result.get("verify") or []
    if not isinstance(entries, list) or not entries:
        return False
    saw_strong = False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if int(entry.get("code", 1) or 0) != 0:
            return False
        if str(entry.get("strength") or "").lower() == "strong":
            saw_strong = True
    return saw_strong


def _record_card_id(record: dict) -> str:
    for key in ("card_id", "task", "tid", "task_id"):
        value = str(record.get(key) or "").strip()
        if value:
            m = CARD_RE.search(value)
            return m.group(0) if m else value
    tags = record.get("tags") or []
    if isinstance(tags, list):
        for tag in tags:
            m = CARD_RE.search(str(tag))
            if m:
                return m.group(0)
    for key in ("fact", "content", "summary"):
        m = CARD_RE.search(str(record.get(key) or ""))
        if m:
            return m.group(0)
    return ""


def _memory_ok(record: dict) -> tuple[bool, str]:
    memory_id = str(record.get("memory_id") or record.get("id") or "").strip()
    visibility = str(record.get("visibility") or "").strip()
    problems = []
    if not memory_id:
        problems.append("memory_id_missing")
    if visibility != "tenant":
        problems.append(f"visibility={visibility or 'missing'}")
    return (not problems), ",".join(problems)


def _load_audit(path: Path) -> tuple[list[dict], list[int]]:
    entries: list[dict] = []
    bad_lines: list[int] = []
    if not path.exists():
        return entries, bad_lines
    for lineno, raw in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            bad_lines.append(lineno)
            continue
        if isinstance(item, dict):
            entries.append(item)
        else:
            bad_lines.append(lineno)
    return entries, bad_lines


def _run_approve_lists(run_night: Any) -> tuple[list[str], list[str]]:
    """从 run_night.json 汇总自动发布/人审草稿 id。"""
    auto: list[str] = []
    human: list[str] = []
    if not isinstance(run_night, dict):
        return auto, human
    runs = run_night.get("runs")
    if not isinstance(runs, list):
        runs = [run_night] if run_night.get("approve") else []
    for run in runs:
        if not isinstance(run, dict):
            continue
        approve = run.get("approve") or {}
        if not isinstance(approve, dict):
            continue
        for item in approve.get("auto_published") or []:
            did = str(item.get("draft_id") if isinstance(item, dict)
                      else item or "").strip()
            if did:
                auto.append(did)
        for item in approve.get("human_review") or []:
            did = str(item.get("draft_id") if isinstance(item, dict)
                      else item or "").strip()
            if did:
                human.append(did)
    return sorted(set(auto)), sorted(set(human))


def _check_zero_human(audit: list[dict], auto_drafts: list[str],
                      human_drafts: list[str], card_ids: list[str]) -> dict:
    """检查零人工口径（分解人审除外：审批有记录，审批后无人工动作）。"""
    reasons: list[str] = []
    by_draft: dict[str, list[dict]] = {}
    by_card: dict[str, list[dict]] = {}
    for idx, entry in enumerate(audit):
        action = str(entry.get("action") or "")
        did = str(entry.get("draft_id") or "").strip()
        cid = str(entry.get("card_id") or "").strip()
        if did:
            by_draft.setdefault(did, []).append({"idx": idx, **entry})
        if cid:
            by_card.setdefault(cid, []).append({"idx": idx, **entry})

    # 1) 人审草稿必须有 draft.approve 记录
    approved_at: dict[str, int] = {}
    for did in human_drafts:
        approvals = [e for e in by_draft.get(did, [])
                     if str(e.get("action") or "") == "draft.approve"]
        if not approvals:
            reasons.append(f"human_review_without_approval_record:{did}")
        else:
            approved_at[did] = int(approvals[-1].get("idx", 0))

    # 2) 审批之后不得再出现人工动作
    manual_entries = []
    for idx, entry in enumerate(audit):
        action = str(entry.get("action") or "")
        if action == "draft.approve":
            continue  # 分解人审审批记录本身
        if MANUAL_ACTION_RE.search(action):
            manual_entries.append((idx, action, entry))
    if manual_entries and not human_drafts:
        for idx, action, _entry in manual_entries:
            reasons.append(f"manual_action_without_human_review:{action}@{idx}")
    else:
        for idx, action, entry in manual_entries:
            did = str(entry.get("draft_id") or "").strip()
            if did and did in approved_at:
                if idx > approved_at[did]:
                    reasons.append(
                        f"manual_action_after_approval:{did}:{action}@{idx}")
            else:
                # 没有对应审批记录的人审草稿，则人工动作只能出现在审批之前
                if not approved_at or idx > max(approved_at.values()):
                    reasons.append(f"manual_action_after_approval:{action}@{idx}")

    # 3) 每张卡需要有发布记录（自动路径需有 auto_publish 或人审批准记录）
    for did in auto_drafts:
        if not any(str(e.get("action") or "") == "auto_decompose.auto_publish"
                   for e in by_draft.get(did, [])):
            reasons.append(f"auto_publish_record_missing:{did}")

    # 4) 完成/领卡在审计里应有 closer.close / dispatch.publish 记录（有则更好，
    #    缺 dispatch.publish 时如果 run_night.json 有 published 证据则容忍）
    for cid in card_ids:
        close_records = [e for e in by_card.get(cid, [])
                         if str(e.get("action") or "") == "closer.close"]
        if not close_records:
            reasons.append(f"closer_close_record_missing:{cid}")

    return {
        "ok": not reasons,
        "human_review_drafts": human_drafts,
        "approved_drafts": sorted(approved_at),
        "manual_actions": [a for _i, a, _e in manual_entries],
        "reasons": reasons,
    }


def _stats_all_zero(run_night) -> bool:
    """run_night.json.stats 三项全 0 且是合法 dict（T-1167 cycle 无新卡夜）。"""
    if not isinstance(run_night, dict):
        return False
    stats = run_night.get("stats")
    if not isinstance(stats, dict):
        return False
    for key in ("claimed", "done", "failed"):
        try:
            if int(stats.get(key, 0) or 0) != 0:
                return False
        except (TypeError, ValueError):
            return False
    return True


def verify_night_run(night_dir: str | Path, *,
                     min_claimed: int = MIN_CLAIMED,
                     min_done: int = MIN_DONE,
                     mode: str = "night") -> dict:
    """校验一个夜跑产物目录，返回结构化验收结论。

    mode="night"（默认）保持标准夜跑门禁（晨报领/完须 ≥ min_claimed/min_done）；
    mode="cycle"（T-1167 分钟级模拟 cycle）：仅当 run_night.json.stats 三项全 0
    且 stop_reason=goals_done（无新卡夜）时，晨报门禁改为「晨报数字与 stats
    一致（都是 0）」；其余证据判据不变。
    """
    if mode not in ("night", "cycle"):
        raise ValueError(f"未知验收模式：{mode}")
    root = Path(night_dir)
    reasons: list[str] = []

    preflight = _load_json(root / "preflight.json")
    preflight_ok = isinstance(preflight, dict) and bool(preflight.get("ok"))
    if preflight is None:
        reasons.append("preflight_missing")
    elif not preflight_ok:
        reasons.append("preflight_not_ok")

    run_night = _load_json(root / "run_night.json")
    if not isinstance(run_night, dict):
        reasons.append("run_night_missing")

    cards_raw = _load_json(root / "hive_cards.json")
    cards = [c for c in _as_items(cards_raw, "cards") if isinstance(c, dict)]
    if not cards:
        reasons.append("hive_cards_empty")

    # 去重卡片
    seen: set[str] = set()
    card_items: list[dict] = []
    for card in cards:
        cid = _card_id(card)
        if not cid or cid in seen:
            continue
        seen.add(cid)
        card_items.append(card)
    card_ids = [ _card_id(c) for c in card_items ]
    claimed = len(card_ids)

    memories_raw = _load_json(root / "lightmem_records.json")
    memory_by_card: dict[str, dict] = {}
    for rec in _as_items(memories_raw, "memories"):
        if not isinstance(rec, dict):
            continue
        cid = _record_card_id(rec)
        if cid:
            memory_by_card[cid] = rec

    result_dir = root / "hive_results"
    done_cards: list[dict] = []
    failed_cards: list[dict] = []
    card_details: list[dict] = []
    for card in card_items:
        cid = _card_id(card)
        state = str(card.get("state") or card.get("status") or "").lower()
        result_path = result_dir / f"{cid}.json"
        result = _load_json(result_path)
        if result is None and isinstance(card.get("result"), dict):
            result = card["result"]
        strong = _is_strong_pass(result) if isinstance(result, dict) else False
        mem = memory_by_card.get(cid)
        mem_ok, mem_problem = _memory_ok(mem) if isinstance(mem, dict) \
            else (False, "memory_missing")
        is_done = bool(strong and mem_ok)
        if is_done:
            done_cards.append({
                "card_id": cid,
                "verify_strength": "strong-pass",
                "memory_id": str((mem or {}).get("memory_id")
                                 or (mem or {}).get("id") or ""),
                "visibility": str((mem or {}).get("visibility") or ""),
            })
        elif state in FAILED_STATES or card.get("failed"):
            failed_cards.append({
                "card_id": cid,
                "state": state or "failed",
                "reason": str(card.get("error") or card.get("reason") or ""),
            })
        problems = []
        if not isinstance(result, dict):
            problems.append("hive_result_missing")
        elif not strong:
            problems.append("verify_not_strong_pass")
        if not mem_ok:
            problems.append(mem_problem)
        card_details.append({
            "card_id": cid,
            "claimed": True,
            "done": is_done,
            "verify_strength": "strong-pass" if strong else (
                str((result or {}).get("verify_strength") or "")
                if isinstance(result, dict) else ""),
            "memory_id": str((mem or {}).get("memory_id")
                             or (mem or {}).get("id") or "") if mem else "",
            "visibility": str((mem or {}).get("visibility") or "") if mem else "",
            "problems": problems,
        })

    # 失败记录：卡片状态 + 收敛 run_night/stats 中的 failed（记录不否决）
    failed = len(failed_cards)
    if isinstance(run_night, dict):
        stats = run_night.get("stats")
        if isinstance(stats, dict):
            try:
                failed = max(failed, int(stats.get("failed", 0) or 0))
            except (TypeError, ValueError):
                pass
        elif run_night.get("failed"):
            try:
                failed = max(failed, int(run_night.get("failed") or 0))
            except (TypeError, ValueError):
                pass

    done = len(done_cards)

    # 晨报
    daily_path = root / "daily.md"
    daily_text = ""
    if daily_path.exists():
        daily_text = daily_path.read_text(encoding="utf-8", errors="replace")
    m = DAILY_RE.search(daily_text)
    daily_info = {"present": bool(daily_text), "matched": bool(m)}
    daily_ok = False
    cycle_no_card = (
        mode == "cycle"
        and _stats_all_zero(run_night)
        and str((run_night or {}).get("stop_reason") or "") == "goals_done"
    )
    daily_info["cycle_no_card"] = bool(cycle_no_card)
    if m:
        daily_claimed, daily_done, daily_failed = map(int, m.groups())
        daily_info.update({
            "claimed": daily_claimed,
            "done": daily_done,
            "failed": daily_failed,
        })
        if cycle_no_card:
            stats = (run_night or {}).get("stats") or {}
            stats_claimed = int(stats.get("claimed", 0) or 0)
            stats_done = int(stats.get("done", 0) or 0)
            stats_failed = int(stats.get("failed", 0) or 0)
            daily_ok = (
                daily_claimed == stats_claimed
                and daily_done == stats_done
                and daily_failed == stats_failed
            )
            if not daily_ok:
                reasons.append(
                    "daily_stats_mismatch:"
                    f"daily={daily_claimed}/{daily_done}/{daily_failed},"
                    f"stats={stats_claimed}/{stats_done}/{stats_failed}")
        else:
            daily_ok = (daily_claimed >= min_claimed and daily_done >= min_done)
            if not daily_ok:
                reasons.append(
                    f"daily_gate_unmet:claimed={daily_claimed},done={daily_done}")
    else:
        reasons.append("daily_line_missing")

    # 审计与零人工
    audit, bad_lines = _load_audit(root / "beacon.log")
    if bad_lines:
        reasons.append(f"beacon_log_invalid_lines:{bad_lines[:5]}")
    auto_drafts, human_drafts = _run_approve_lists(run_night)
    zero_human = _check_zero_human(
        audit, auto_drafts, human_drafts, [c["card_id"] for c in done_cards])
    reasons.extend(zero_human["reasons"])

    if claimed < min_claimed:
        reasons.append(f"claimed_below_min:{claimed}<{min_claimed}")
    if done < min_done:
        reasons.append(f"done_below_min:{done}<{min_done}")

    failed_ids = {item["card_id"] for item in failed_cards}
    non_failed = [d for d in card_details
                  if d["card_id"] not in failed_ids]
    checks = {
        "preflight_ok": preflight_ok,
        "claimed_ok": claimed >= min_claimed,
        "done_ok": done >= min_done,
        "results_ok": bool(non_failed) and all(
            "verify_not_strong_pass" not in d["problems"]
            and "hive_result_missing" not in d["problems"]
            for d in non_failed),
        "memories_ok": bool(non_failed) and all(
            not any(p == "memory_missing" or p.startswith("visibility=")
                    or p == "memory_id_missing" for p in d["problems"])
            for d in non_failed),
        "daily_ok": daily_ok,
        "zero_human_ok": zero_human["ok"],
    }
    # results_ok / memories_ok 按门禁口径：至少所有完成卡各字段齐全；
    # 若 claimed≥min 且 done≥min 时结果/记忆问题已计入 done；这里保留细项。
    ok = not reasons
    return {
        "ok": ok,
        "mode": mode,
        "cycle_no_card": bool(cycle_no_card),
        "night_dir": str(root),
        "min_claimed": min_claimed,
        "min_done": min_done,
        "claimed": claimed,
        "done": done,
        "failed": failed,
        "failures": failed_cards,
        "cards": card_details,
        "daily": daily_info,
        "zero_human": zero_human,
        "checks": checks,
        "reasons": reasons,
    }


def format_result(result: dict) -> str:
    lines = [
        f"夜跑验收：{'通过' if result.get('ok') else '未通过'}",
        f"  目录：{result.get('night_dir', '')}",
        f"  领 {result.get('claimed', 0)} 卡、完 {result.get('done', 0)} 张、"
        f"失败 {result.get('failed', 0)} 张",
    ]
    daily = result.get("daily") or {}
    if daily.get("matched"):
        lines.append(
            f"  日报：领 {daily.get('claimed')} 卡、完 {daily.get('done')} 张、"
            f"失败 {daily.get('failed')} 张")
    zh = result.get("zero_human") or {}
    lines.append(
        f"  零人工：{'是' if zh.get('ok') else '否'}"
        f"（人审草稿={len(zh.get('human_review_drafts') or [])}，"
        f"审批记录={len(zh.get('approved_drafts') or [])}，"
        f"人工动作={len(zh.get('manual_actions') or [])}）")
    failures = result.get("failures") or []
    if failures:
        lines.append("  失败卡（记录不否决）：")
        for item in failures:
            lines.append(
                f"    - {item.get('card_id')} [{item.get('state')}] "
                f"{item.get('reason', '')}")
    reasons = result.get("reasons") or []
    if reasons:
        lines.append("  未通过原因：")
        for reason in reasons:
            lines.append(f"    - {reason}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="灯台 Beacon · 夜跑验收（P0 硬门禁证据核验）")
    parser.add_argument("night_dir", help="夜跑产物目录，例如 reports/night-2026-12-17")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    parser.add_argument("--min-claimed", type=int, default=MIN_CLAIMED)
    parser.add_argument("--min-done", type=int, default=MIN_DONE)
    parser.add_argument(
        "--mode", choices=("night", "cycle"), default="night",
        help="验收模式：night=标准夜跑门禁（默认）；cycle=分钟级模拟（无新卡夜放宽晨报门禁）")
    args = parser.parse_args(argv)
    root = Path(args.night_dir)
    if not root.exists() or not root.is_dir():
        if args.json:
            print(json.dumps({
                "ok": False, "night_dir": str(root),
                "reasons": ["night_dir_missing"],
            }, ensure_ascii=False, indent=2))
        else:
            print(f"夜跑产物目录不存在：{root}", file=sys.stderr)
        return 2
    result = verify_night_run(
        root, min_claimed=args.min_claimed, min_done=args.min_done,
        mode=args.mode)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_result(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())