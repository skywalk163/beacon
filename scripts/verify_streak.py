#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 连续值守稳定性验收（S-4 / T-1021 / T-1048）。

汇总最近 N 夜（默认 3）的夜跑产物，回答四个问题：

1. **连续达标**：每夜 `verify_nogateway.json` 为 ok（P0 + 零网关）、
   `zero_human.ok` 为真、`gateway_used` 为空；且要求 **日历连续**
   （`night-2026-12-15` 与 `night-2026-12-17` 之间缺 16 日 ⇒ 不算连续，
   由最新一夜往回逐日走，遇到缺口即断链）；
2. **自动分解误拆率**（口径与 `beacon/auto_decompose.py` 一致，写进 runbook）：
       misdecompose_rate = healed / (auto_published + escalated + healed)
   误拆 = 依赖环 / verify 为空 / 粒度过大，被自愈回退人审的草稿；
   阈值默认 5%，要求 **严格小于**（`rate < 0.05`），不允许事后调阈值；
3. **幂等性**：同一夜重复跑不重复发卡/沉淀——
   `orchestrator_state.json` 的 card_id 不得一对一撞车，
   `lightmem_records.json` 的 memory_id 不得重复；同一日期的多份夜跑
   目录之间 memory_id / card_id 也不得相交；
4. **断网演练夜（可选，`--drill-date`）**：演练夜必须 preflight 红
   （`preflight.json.ok=false`）、0 发卡（`orchestrator_state.json` 无
   published）、0 沉淀（无 memory_id）、告警真发且 **脱敏**
   （`alerts.jsonl` 至少一条，正文不得出现 Bearer 令牌 / `sk-*` /
   `token=…` 赋值）；演练夜不计入连续达标夜，但 **次日必须达标**，
   否则判定「恢复未验证」。

用法：
    python scripts/verify_streak.py reports [--nights 3]
        [--max-misdecompose-rate 0.05] [--drill-date 2026-12-19] [--json]

退出码：0 = 通过；1 = 未通过；2 = 目录不存在/没有夜跑产物/参数非法。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date as _date, timedelta
from pathlib import Path

DEFAULT_NIGHTS = 3
DEFAULT_MAX_RATE = 0.05
NIGHT_RE = re.compile(r"night-(\d{4}-\d{2}-\d{2})")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# 告警脱敏判据：正文只允许出现路径/计数/结论，不允许出现凭据本体。
SECRET_PATTERNS = (
    ("bearer", re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("sk_key", re.compile(r"sk-[A-Za-z0-9]{12,}")),
    ("credential_assign", re.compile(
        r"(?i)(token|secret|password|passwd|api[_-]?key)\s*[=:]\s*"
        r"[\"']?[A-Za-z0-9._~+/=-]{16,}")),
)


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


def _parse_date(value: str):
    try:
        return _date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _alerts(root: Path) -> list:
    """`alerts.jsonl`：一行一条；坏行保留原文，不静默丢弃。

    真布局里告警写在 **数据根**（`$DATA_ROOT/alerts.jsonl`），夜跑目录是
    `$DATA_ROOT/reports/night-<date>/`；因此按 夜跑目录 → `reports/` →
    数据根 三级查找（第一处存在即用）。
    """
    candidates = [root / "alerts.jsonl", root.parent / "alerts.jsonl",
                  root.parent.parent / "alerts.jsonl"]
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            out.append({"raw": line})
    return out


def _alert_dates(alerts: list) -> list[str]:
    """告警时间戳里的 UTC 日期（只取 YYYY-MM-DD 前缀，判「是不是这次演练的」）。"""
    dates = set()
    for alert in alerts:
        ts = str((alert or {}).get("ts") or "") if isinstance(alert, dict) else ""
        if DATE_RE.match(ts[:10]):
            dates.add(ts[:10])
    return sorted(dates)


def _secret_hits(text: str) -> list[str]:
    """返回命中的凭据模式名；空列表 = 脱敏合格。"""
    return [name for name, pattern in SECRET_PATTERNS if pattern.search(text or "")]


def _approve_counts(run: dict) -> dict:
    auto, escalated, healed = set(), set(), set()
    for item in (run or {}).get("runs") or []:
        a, e, h = _approve_lists(item)
        auto |= a
        escalated |= e
        healed |= h
    return {"auto_published": len(auto), "escalated": len(escalated),
            "healed": len(healed)}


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
    preflight = _load_json(root / "preflight.json")
    zero_human = bool((verify.get("zero_human") or {}).get("ok"))
    nogateway = verify.get("nogateway") or {}
    zero_gateway = bool(nogateway.get("ok")) and not (run.get("gateway_used") or [])
    verify_ok = bool(verify.get("ok"))
    stats = run.get("stats") or {}
    alerts = _alerts(root)
    alert_hits: list[str] = []
    for alert in alerts:
        alert_hits.extend(_secret_hits(json.dumps(alert, ensure_ascii=False)))
    preflight_ok = None
    if isinstance(preflight, dict) and "ok" in preflight:
        preflight_ok = bool(preflight.get("ok"))
    return {
        "dir": root.name,
        "date": _night_date(root.name),
        "verify_ok": verify_ok,
        "zero_human": zero_human,
        "zero_gateway": zero_gateway,
        "claimed": int(verify.get("claimed", stats.get("claimed", 0)) or 0),
        "done": int(verify.get("done", stats.get("done", 0)) or 0),
        "failed": int(verify.get("failed", stats.get("failed", 0)) or 0),
        "preflight_ok": preflight_ok,
        "published": len(_published_cards(root)),
        "memories": len(_memory_ids(root)),
        "alerts": len(alerts),
        "alert_dates": _alert_dates(alerts),
        "alert_secret_hits": sorted(set(alert_hits)),
        "qualifies": verify_ok and zero_human and zero_gateway,
        "reasons": list(verify.get("reasons") or []),
        "_mis": _approve_counts(run),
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


def _normalize_drill_dates(values) -> list[str]:
    """接受 str / 可迭代；格式非法直接 ValueError（CLI 会以参数错误退出）。"""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for value in values:
        text = str(value).strip()
        if not text:
            continue
        if not DATE_RE.match(text) or _parse_date(text) is None:
            raise ValueError(f"演练夜日期格式非法：{text!r}（应为 YYYY-MM-DD）")
        if text not in out:
            out.append(text)
    return out


def _streak_dates(summaries: list[dict], drill_dates: set[str]) -> dict:
    """从最新一夜往回逐日走：达标夜计数，演练夜只「占位」不计数，缺日即断。

    这样 15/17 两夜即使都达标也不是连续 2 夜；15/16(演练)/17 则是连续 2 夜
    且演练夜不缺位。
    """
    dates = sorted({s["date"] for s in summaries if s["date"]})
    qualified = {s["date"] for s in summaries
                 if s["qualifies"] and s["date"] not in drill_dates}
    streak = 0
    used: list[str] = []
    broken_at = ""
    if dates:
        cursor = _parse_date(dates[-1])
        earliest = _parse_date(dates[0])
        while cursor >= earliest:
            key = cursor.isoformat()
            if key in qualified:
                streak += 1
                used.append(key)
            elif key in drill_dates:
                pass  # 演练夜不断链，但不计入达标夜
            else:
                broken_at = key
                break
            cursor -= timedelta(days=1)
    return {"streak": streak, "dates": list(reversed(used)),
            "broken_at": broken_at,
            "gaps": [f"{a}->{b}" for a, b in zip(dates, dates[1:])
                     if (_parse_date(b) - _parse_date(a)).days > 1]}


def _drill_night(night: dict) -> dict:
    """演练夜判据：preflight 红、0 发卡、0 沉淀、告警真发且脱敏、无误拆。"""
    reasons: list[str] = []
    name = night["dir"]
    if night["preflight_ok"] is not False:
        reasons.append(f"drill_preflight_not_red:{name}")
    if night["published"]:
        reasons.append(f"drill_published_cards:{name}:{night['published']}")
    if night["memories"]:
        reasons.append(f"drill_wrote_memories:{name}:{night['memories']}")
    mis = night.get("_mis") or {}
    if mis.get("healed") or mis.get("auto_published"):
        reasons.append(
            f"drill_misdecomposed:{name}:healed={mis.get('healed', 0)}"
            f",auto={mis.get('auto_published', 0)}")
    if not night["alerts"]:
        reasons.append(f"drill_alert_missing:{name}")
    else:
        # 告警必须是这次演练留下的：ts 是 UTC，允许比夜跑日期早 1 天（时区差）
        night_date = _parse_date(night["date"])
        alert_dates = [d for d in night.get("alert_dates") or [] if _parse_date(d)]
        if alert_dates and night_date is not None:
            newest = max(_parse_date(d) for d in alert_dates)
            if newest < night_date - timedelta(days=1):
                reasons.append(f"drill_alert_stale:{name}:{newest.isoformat()}")
    if night["alert_secret_hits"]:
        reasons.append(
            f"drill_alert_not_desensitized:{name}:"
            f"{','.join(night['alert_secret_hits'])}")
    return {"dir": name, "date": night["date"], "ok": not reasons,
            "alerts": night["alerts"], "published": night["published"],
            "reasons": reasons}


def _drill_block(all_summaries: list[dict], drill_dates: list[str]) -> dict:
    """演练夜判定 + 恢复判定（演练次日必须达标）。"""
    by_date: dict[str, list[dict]] = {}
    for summary in all_summaries:
        by_date.setdefault(summary["date"], []).append(summary)
    nights: list[dict] = []
    reasons: list[str] = []
    for drill_date in sorted(drill_dates):
        candidates = by_date.get(drill_date) or []
        if not candidates:
            reason = f"drill_night_missing:{drill_date}"
            reasons.append(reason)
            nights.append({"date": drill_date, "dir": "", "ok": False,
                           "alerts": 0, "published": 0, "reasons": [reason]})
            continue
        checks = [_drill_night(summary) for summary in candidates]
        good = [check for check in checks if check["ok"]]
        bad = [check for check in checks if not check["ok"]]
        if good:
            # 同一天可能既有生产夜跑又有演练目录：只要有一份满足演练判据即算
            # 演练证据成立；同日重复发卡/沉淀由幂等判据单独拦截。
            chosen = good[0]
            nights.append({"date": drill_date, "dir": chosen["dir"], "ok": True,
                           "alerts": chosen["alerts"],
                           "published": chosen["published"], "reasons": []})
        else:
            for check in bad:
                reasons.extend(check["reasons"])
            nights.append({
                "date": drill_date,
                "dir": ",".join(check["dir"] for check in checks),
                "ok": False,
                "alerts": sum(check["alerts"] for check in checks),
                "published": sum(check["published"] for check in checks),
                "reasons": [r for check in bad for r in check["reasons"]],
            })
        next_day = (_parse_date(drill_date) + timedelta(days=1)).isoformat()
        recovery = by_date.get(next_day)
        if not recovery:
            reasons.append(f"drill_recovery_night_missing:{drill_date}->{next_day}")
        elif not any(summary["qualifies"] for summary in recovery):
            reasons.append(f"drill_recovery_night_not_qualified:{next_day}")
    return {"dates": sorted(drill_dates), "ok": not reasons,
            "nights": nights, "reasons": list(dict.fromkeys(reasons))}


def verify_streak(root: str | Path = "reports", *, nights: int = DEFAULT_NIGHTS,
                  max_misdecompose_rate: float = DEFAULT_MAX_RATE,
                  drill_dates=()) -> dict:
    root_path = Path(root)
    if not root_path.exists():
        return {"ok": False, "error": f"目录不存在：{root_path}",
                "night_dir": str(root_path)}
    drill_list = _normalize_drill_dates(drill_dates)
    drill_set = set(drill_list)
    dirs = _night_dirs(root_path)
    selected = dirs[-int(nights):] if nights > 0 else dirs
    summaries = [_night_summary(path) for path in selected]
    all_summaries = [_night_summary(path) for path in dirs]
    root_by_dir = {path.name: path for path in selected}

    reasons: list[str] = []
    streak_info = _streak_dates(all_summaries, drill_set)
    streak = streak_info["streak"]
    non_drill_dates = {s["date"] for s in all_summaries
                       if s["date"] not in drill_set}
    if len(non_drill_dates) < int(nights):
        reasons.append(f"not_enough_nights:{len(non_drill_dates)}/{int(nights)}")
    if streak < int(nights):
        reasons.append(f"streak_below_required:{streak}/{int(nights)}")
        if streak_info["gaps"]:
            reasons.append("night_dates_not_consecutive:"
                           + ",".join(streak_info["gaps"]))
    for summary in summaries:
        if summary["date"] in drill_set:
            continue  # 演练夜按演练判据验收，不要求达标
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

    drill = _drill_block(all_summaries, drill_list)
    reasons.extend(drill["reasons"])

    result = {
        "ok": (streak >= int(nights)) and mis_ok and idem["ok"]
              and len(non_drill_dates) >= int(nights) and drill["ok"],
        "night_dir": str(root_path),
        "required_nights": int(nights),
        "nights_total": len(selected),
        "streak": streak,
        "streak_dates": streak_info["dates"],
        "streak_broken_at": streak_info["broken_at"],
        "threshold": float(max_misdecompose_rate),
        "misdecompose": {**mis, "ok": mis_ok},
        "idempotency": idem,
        "drill": drill,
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
    drill = result.get("drill") or {}
    if drill.get("dates"):
        parts = [f"{n.get('date')} {'OK' if n.get('ok') else 'FAIL'}"
                 for n in drill.get("nights") or []]
        lines.append(f"  断网演练：{'通过' if drill.get('ok') else '未通过'}"
                     f"（{', '.join(parts)}）")
    if result.get("reasons"):
        lines.append("  未通过原因：")
        for reason in result["reasons"]:
            lines.append(f"    - {reason}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="灯台 Beacon · 连续值守稳定性验收"
                    "（连续达标夜数/误拆率/幂等/断网演练）")
    parser.add_argument("root", nargs="?", default="reports",
                        help="夜跑产物根目录（默认 reports）")
    parser.add_argument("--nights", type=int, default=DEFAULT_NIGHTS,
                        help=f"要求连续达标的夜数（默认 {DEFAULT_NIGHTS}）")
    parser.add_argument("--max-misdecompose-rate", type=float,
                        default=DEFAULT_MAX_RATE,
                        help="误拆率上限（严格小于，默认 0.05）")
    parser.add_argument("--drill-date", action="append", default=[],
                        metavar="YYYY-MM-DD",
                        help="断网演练夜日期（可多次）；该夜须 preflight 红、"
                             "0 发卡、0 沉淀、告警脱敏落盘，且次日达标")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args(argv)
    try:
        drill_dates = _normalize_drill_dates(args.drill_date)
    except ValueError as exc:
        parser.error(str(exc))
    if args.nights < 0:
        parser.error("--nights 不能为负")

    result = verify_streak(args.root, nights=args.nights,
                           max_misdecompose_rate=args.max_misdecompose_rate,
                           drill_dates=drill_dates)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_result(result))
    if result.get("error"):
        return 2
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
