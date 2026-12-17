#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 连续值守稳定性验收（S-4 / T-1021）。

汇总最近 N 夜（默认 3）的夜跑产物，回答三个问题：

1. **连续达标**：每夜 `verify_nogateway.json` 为 ok（P0 + 零网关）、
   `zero_human.ok` 为真、`gateway_used` 为空；
2. **自动分解误拆率**（口径与 `beacon/auto_decompose.py` 一致，写进 runbook）：
       misdecompose_rate = healed / (auto_published + escalated + healed)
   误拆 = 依赖环 / verify 为空 / 粒度过大，被自愈回退人审的草稿；
   阈值默认 5%，要求 **严格小于**（`rate < 0.05`），不允许事后调阈值；
3. **幂等性**：同一夜重复跑不重复发卡/沉淀——
   `orchestrator_state.json` 的 card_id 不得一对一撞车，
   `lightmem_records.json` 的 memory_id 不得重复；同一日期的多份夜跑
   目录之间 memory_id / card_id 也不得相交。

用法：
    python scripts/verify_streak.py reports [--nights 3]
        [--max-misdecompose-rate 0.05] [--json]

退出码：0 = 通过；1 = 未通过；2 = 目录不存在/没有夜跑产物。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

DEFAULT_NIGHTS = 3
DEFAULT_MAX_RATE = 0.05
NIGHT_RE = re.compile(r"night-(\d{4}-\d{2}-\d{2})")


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _night_date(name: str) -> str:
    match = NIGHT_RE.search(name)
    return match.group(1) if match else ""


def _night_dirs(root: Path) -> list[Path]:
    dirs = [p for p in root.glob("night-*") if p.is_dir()]
    return sorted(dirs, key=lambda p: (_night_date(p.name), p.name))


def _as_items(raw, key: str) -> list:
    if isinstance(raw, dict):
        value = raw.get(key)
        return value if isinstance(value, list) else []
    return raw if isinstance(raw, list) else []


def _draft_id(item) -> str:
    if isinstance(item, dict):
        return str(item.get("draft_id") or item.get("id") or "").strip()
    return str(item or "").strip()


def _approve_lists(run: dict) -> tuple[set, set, set]:
    approve = (run or {}).get("approve") or {}
    auto = {_draft_id(x) for x in (approve.get("auto_published") or [])}
    escalated = {_draft_id(x) for x in (approve.get("escalated") or [])}
    healed = {_draft_id(x) for x in (approve.get("healed") or [])}
    return ({x for x in auto if x}, {x for x in escalated if x},
            {x for x in healed if x})


def _memory_ids(root: Path) -> list[str]:
    raw = _load_json(root / "lightmem_records.json")
    ids = []
    for record in _as_items(raw, "memories"):
        if isinstance(record, dict) and str(record.get("memory_id") or "").strip():
            ids.append(str(record["memory_id"]).strip())
    return ids


def _published_cards(root: Path) -> dict[str, str]:
    """orchestrator_state.json：draft_id → card_id（兼容 dict/list 两种形状）。"""
    raw = _load_json(root / "orchestrator_state.json")
    mapping: dict[str, str] = {}
    published = raw.get("published") if isinstance(raw, dict) else None
    if isinstance(published, dict):
        for draft_id, value in published.items():
            card_id = ""
            if isinstance(value, dict):
                card_id = str(value.get("card_id") or "").strip()
            else:
                card_id = str(value or "").strip()
            if card_id:
                mapping[str(draft_id)] = card_id
    elif isinstance(published, list):
        for item in published:
            if isinstance(item, dict):
                card_id = str(item.get("card_id") or item.get("id") or "").strip()
                draft_id = str(item.get("draft_id") or "").strip()
                if card_id:
                    mapping[draft_id or card_id] = card_id
    return mapping


def _night_summary(root: Path) -> dict:
    verify = _load_json(root / "verify_nogateway.json") or {}
    run = _load_json(root / "run_night.json") or {}
    zero_human = bool((verify.get("zero_human") or {}).get("ok"))
    nogateway = verify.get("nogateway") or {}
    zero_gateway = bool(nogateway.get("ok")) and not (run.get("gateway_used") or [])
    verify_ok = bool(verify.get("ok"))
    stats = run.get("stats") or {}
    return {
        "dir": root.name,
        "date": _night_date(root.name),
        "verify_ok": verify_ok,
        "zero_human": zero_human,
        "zero_gateway": zero_gateway,
        "claimed": int(verify.get("claimed", stats.get("claimed", 0)) or 0),
        "done": int(verify.get("done", stats.get("done", 0)) or 0),
        "failed": int(verify.get("failed", stats.get("failed", 0)) or 0),
        "qualifies": verify_ok and zero_human and zero_gateway,
        "reasons": list(verify.get("reasons") or []),
        "_run": run,
    }


def _misdecompose(nights: list[dict]) -> dict:
    """按夜汇总：先在同夜内去重（多轮循环会重复处理同一草稿），再跨夜相加。

    不能跨夜用全局 set：不同夜可能复用同一个草稿号（D-0001），全局去重会
    把真实分母缩小、把误拆率算高。
    """
    auto_total = escalated_total = healed_total = 0
    healed_ids: list[str] = []
    for night in nights:
        auto, escalated, healed = set(), set(), set()
        for run in (night["_run"].get("runs") or []):
            a, e, h = _approve_lists(run)
            auto |= a
            escalated |= e
            healed |= h
        auto_total += len(auto)
        escalated_total += len(escalated)
        healed_total += len(healed)
        healed_ids.extend(f"{night['date']}:{draft_id}"
                          for draft_id in sorted(healed))
    attempted = auto_total + escalated_total + healed_total
    rate = round(healed_total / attempted, 4) if attempted else 0.0
    return {
        "auto_published": auto_total,
        "escalated": escalated_total,
        "healed": healed_total,
        "attempted": attempted,
        "rate": rate,
        "ids": healed_ids,
        "formula": "healed / (auto_published + escalated + healed)，按夜求和",
    }


def _idempotency(nights: list[dict], root_by_dir: dict[str, Path]) -> dict:
    reasons: list[str] = []
    duplicate_memory: list[str] = []
    duplicate_cards: list[str] = []
    by_date: dict[str, list[str]] = {}

    for night in nights:
        path = root_by_dir[night["dir"]]
        memory_ids = _memory_ids(path)
        seen_mem: set[str] = set()
        for memory_id in memory_ids:
            if memory_id in seen_mem:
                duplicate_memory.append(f"{night['dir']}:{memory_id}")
                reasons.append(f"duplicate_memory_id:{night['dir']}:{memory_id}")
            seen_mem.add(memory_id)

        cards = _published_cards(path)
        reverse: dict[str, str] = {}
        for draft_id, card_id in cards.items():
            if card_id in reverse and reverse[card_id] != draft_id:
                duplicate_cards.append(f"{night['dir']}:{card_id}")
                reasons.append(
                    f"duplicate_card_id:{night['dir']}:{card_id}"
                    f"({reverse[card_id]}/{draft_id})")
            reverse[card_id] = draft_id
        by_date.setdefault(night["date"], []).append(night["dir"])

    # 同一日期重复跑：集合相交即视为重复发卡/沉淀
    for date, dirs in by_date.items():
        if len(dirs) < 2:
            continue
        mem_sets = {d: set(_memory_ids(root_by_dir[d])) for d in dirs}
        card_sets = {d: set(_published_cards(root_by_dir[d]).values())
                     for d in dirs}
        for idx, first in enumerate(dirs):
            for second in dirs[idx + 1:]:
                shared_mem = mem_sets[first] & mem_sets[second]
                if shared_mem:
                    duplicate_memory.extend(
                        f"{date}:{mid}" for mid in sorted(shared_mem))
                    reasons.append(
                        f"repeat_night_memory_duplicate:{date}:"
                        f"{len(shared_mem)}")
                shared_cards = card_sets[first] & card_sets[second]
                if shared_cards:
                    duplicate_cards.extend(
                        f"{date}:{cid}" for cid in sorted(shared_cards))
                    reasons.append(
                        f"repeat_night_card_duplicate:{date}:"
                        f"{len(shared_cards)}")

    return {
        "ok": not reasons,
        "duplicate_memory_ids": sorted(set(duplicate_memory)),
        "duplicate_card_ids": sorted(set(duplicate_cards)),
        "reasons": list(dict.fromkeys(reasons)),
    }


def verify_streak(root: str | Path = "reports", *, nights: int = DEFAULT_NIGHTS,
                  max_misdecompose_rate: float = DEFAULT_MAX_RATE) -> dict:
    root_path = Path(root)
    if not root_path.exists():
        return {"ok": False, "error": f"目录不存在：{root_path}",
                "night_dir": str(root_path)}
    dirs = _night_dirs(root_path)
    selected = dirs[-int(nights):] if nights > 0 else dirs
    summaries = [_night_summary(path) for path in selected]
    root_by_dir = {path.name: path for path in selected}

    reasons: list[str] = []
    if len(selected) < int(nights):
        reasons.append(f"not_enough_nights:{len(selected)}/{int(nights)}")

    streak = 0
    for summary in reversed(summaries):
        if not summary["qualifies"]:
            break
        streak += 1
    if streak < int(nights):
        reasons.append(f"streak_below_required:{streak}/{int(nights)}")
    for summary in summaries:
        if not summary["qualifies"]:
            reasons.append(f"night_not_qualified:{summary['dir']}")

    mis = _misdecompose(summaries)
    mis_ok = mis["rate"] < float(max_misdecompose_rate)
    if not mis_ok:
        reasons.append(
            f"misdecompose_rate_over_threshold:{mis['rate']}"
            f">={float(max_misdecompose_rate)}")

    idem = _idempotency(summaries, root_by_dir)
    reasons.extend(idem["reasons"])

    result = {
        "ok": (streak >= int(nights)) and mis_ok and idem["ok"]
              and len(selected) >= int(nights),
        "night_dir": str(root_path),
        "required_nights": int(nights),
        "nights_total": len(selected),
        "streak": streak,
        "threshold": float(max_misdecompose_rate),
        "misdecompose": {**mis, "ok": mis_ok},
        "idempotency": idem,
        "nights": [{k: v for k, v in s.items() if not k.startswith("_")}
                   for s in summaries],
        "reasons": list(dict.fromkeys(reasons)),
    }
    return result


def format_result(result: dict) -> str:
    if result.get("error"):
        return f"连续值守验收：错误——{result['error']}"
    mis = result.get("misdecompose") or {}
    idem = result.get("idempotency") or {}
    lines = [
        f"连续值守验收：{'通过' if result.get('ok') else '未通过'}",
        f"  夜数：{result.get('streak')}/{result.get('required_nights')} 连续达标"
        f"（共检查 {result.get('nights_total')} 夜）",
        f"  误拆率：{float(mis.get('rate', 0)) * 100:.1f}%"
        f"（healed {mis.get('healed', 0)} / attempted {mis.get('attempted', 0)}，"
        f"阈值 <{float(result.get('threshold', 0)) * 100:.1f}%）",
        f"  幂等：{'OK' if idem.get('ok') else 'FAIL'}"
        f"（memory_id 重复 {len(idem.get('duplicate_memory_ids') or [])}，"
        f"card_id 重复 {len(idem.get('duplicate_card_ids') or [])}）",
    ]
    for night in result.get("nights") or []:
        mark = "OK  " if night.get("qualifies") else "FAIL"
        lines.append(
            f"  [{mark}] {night.get('dir')}  领 {night.get('claimed')} / "
            f"完 {night.get('done')} / 失败 {night.get('failed')}"
            f"  zero_human={night.get('zero_human')}"
            f"  zero_gateway={night.get('zero_gateway')}")
    if result.get("reasons"):
        lines.append("  未通过原因：")
        for reason in result["reasons"]:
            lines.append(f"    - {reason}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="灯台 Beacon · 连续值守稳定性验收（达标夜数/误拆率/幂等）")
    parser.add_argument("root", nargs="?", default="reports",
                        help="夜跑产物根目录（默认 reports）")
    parser.add_argument("--nights", type=int, default=DEFAULT_NIGHTS,
                        help=f"要求连续达标的夜数（默认 {DEFAULT_NIGHTS}）")
    parser.add_argument("--max-misdecompose-rate", type=float,
                        default=DEFAULT_MAX_RATE,
                        help="误拆率上限（严格小于，默认 0.05）")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args(argv)

    result = verify_streak(args.root, nights=args.nights,
                           max_misdecompose_rate=args.max_misdecompose_rate)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_result(result))
    if result.get("error"):
        return 2
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
