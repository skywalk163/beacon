#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 影子期到期验收与转正判定（T-1794，只读）。

在 ``scripts/shadow_review.py``（T-1333）只读评估结果之上，给出两项影子开关的
到期验收三态结论（每项独立判定）：

    promote           建议转正（到期已到 + 影子时长/连续夜数达标 + 误拆率达标 + 无 mock 污染 + 当前为影子态）
    continue_shadow   续影子（未到期 / 时长不足 / 夜数不足 / 误拆样本不足或超阈值 / 有 mock 污染等，并列出缺口）
    insufficient_data 数据不足（关键影子日志缺失或为空，无法评估）

到期口径（《2027 年度开发计划》Q1 1.1 / runbook §7.2）：
    预算熔断影子   约 2027-01-01 到期
    知识注入影子   约 2027-01-02 到期
    阈值：影子累计 >= 336h；知识注入连续 >= 14 夜有候选引用；误拆率严格 < 5%
    到期判定时刻以 +08:00 的到期日 00:00 起算，可用 ``--as-of`` 指定评估时刻。

约束：**全程只读**——不修改 ``config/budget.yaml``、不修改 ``KNOWLEDGE_INJECT_ENABLED``
或任何配置/开关、不写日志/报告文件（报告由人按本卡落盘）；开关变更须人工确认拍板。
退出码：0=评估完成（结论看 items[*].state）；2=参数/读取错误。
"""
from __future__ import annotations

import sys

# 只读脚本：禁止 Python 写 __pycache__。
sys.dont_write_bytecode = True

import argparse  # noqa: E402
import json  # noqa: E402
from datetime import date, datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import shadow_review as sr  # noqa: E402

REPO_ROOT = SCRIPT_DIR.parent
SCHEMA = "beacon.shadow_expiry_accept.v1"
TZ_CN = timezone(timedelta(hours=8))
HOURS_THRESHOLD = sr.HOURS_THRESHOLD          # 336.0
MISDECOMPOSE_THRESHOLD = sr.MISDECOMPOSE_THRESHOLD  # 0.05
KNOWLEDGE_MIN_NIGHTS = sr.KNOWLEDGE_MIN_NIGHTS      # 14
BUDGET_MIN_NIGHTS = 14                              # 与影子期 14 夜口径一致
EXPIRY_DATES = {
    "budget": "2027-01-01",
    "knowledge_inject": "2027-01-02",
}
STATE_LABELS = {
    "promote": "建议转正（到期验收通过，待人工确认后改开关）",
    "continue_shadow": "续影子（条件未满足，列缺口）",
    "insufficient_data": "数据不足（关键日志缺失/为空，无法评估）",
}


def _parse_expiry_date(text: str) -> datetime:
    y, m, d = (int(x) for x in text.split("-"))
    return datetime(y, m, d, 0, 0, tzinfo=TZ_CN)


def _max_consecutive_nights(nights) -> int:
    """按自然日连续的最大夜数（与 shadow_review 连续夜口径一致）。"""
    dates = []
    for n in nights or []:
        try:
            dates.append(datetime.strptime(str(n), "%Y-%m-%d").date())
        except ValueError:
            continue
    dates = sorted(set(dates))
    best = 0
    cur = 0
    prev = None
    for d in dates:
        if prev is not None and (d - prev).days == 1:
            cur += 1
        else:
            cur = 1
        best = max(best, cur)
        prev = d
    return best


def _round(value, digits: int = 2):
    if value is None:
        return None
    return round(float(value), digits)


def _gap(code: str, detail: str, missing: float | None = None) -> dict:
    g = {"code": code, "detail": detail}
    if missing is not None:
        g["missing"] = _round(missing)
    return g


def _gateway_mock_evidence(report: dict) -> dict:
    gw = report.get("gateway") or {}
    reasons = list(gw.get("reasons") or [])
    mock = bool(gw.get("mock"))
    restored = bool(gw.get("restored"))
    is_example = bool(gw.get("source_is_example"))
    # 「mock 污染 / 非真实网关」证据：mock=true 或网关未恢复或仅为示例配置
    contaminated = mock or (not restored) or is_example
    return {
        "mock": mock,
        "restored": restored,
        "source_is_example": is_example,
        "contaminated": contaminated,
        "llm_model": gw.get("llm_model") or "",
        "llm_url": gw.get("llm_url") or "",
        "reasons": reasons,
    }


def _mock_gaps(gw_ev: dict, item_mock_entries: int, item_label: str) -> list[dict]:
    gaps: list[dict] = []
    if gw_ev["mock"]:
        gaps.append(_gap(
            "gateway_mock",
            f"网关为 mock（llm_model={gw_ev['llm_model'] or '(空)'}，"
            f"llm_url={gw_ev['llm_url'] or '(空)'}），mock 数据不作真实校准依据；需恢复真实网关并复跑",
        ))
    elif not gw_ev["restored"]:
        gaps.append(_gap(
            "gateway_not_restored",
            f"真实 LLM 网关未恢复/未配置（reasons={','.join(gw_ev['reasons']) or 'unknown'}）",
        ))
    if gw_ev["source_is_example"]:
        gaps.append(_gap(
            "gateway_config_is_example",
            "网关配置仅为 beacon.example.yaml 示例，不是真实部署配置",
        ))
    if item_mock_entries > 0:
        gaps.append(_gap(
            "item_mock_rows",
            f"{item_label}影子日志含 {item_mock_entries} 条 mock/模拟记录，存在 mock 污染",
            missing=float(item_mock_entries),
        ))
    return gaps


def _evaluate_item(name: str, report: dict, as_of_dt: datetime) -> dict:
    gw_ev = _gateway_mock_evidence(report)
    switches = report.get("switches") or {}
    expiry_date = EXPIRY_DATES[name]
    expiry_dt = _parse_expiry_date(expiry_date)
    due = as_of_dt.astimezone(timezone.utc) >= expiry_dt.astimezone(timezone.utc)
    due_gap_hours = max(0.0, (expiry_dt.astimezone(timezone.utc) - as_of_dt.astimezone(timezone.utc)).total_seconds() / 3600.0)

    if name == "budget":
        summary = report.get("budget_shadow") or {}
        log_path = summary.get("log")
        exists = bool(summary.get("exists"))
        total_entries = int(summary.get("entries_total") or 0)
        real_entries = int(summary.get("real_entries") or 0)
        mock_entries = int(summary.get("mock_entries") or 0)
        hours = float(summary.get("hours_accumulated") or 0.0)
        nights_list = list(summary.get("nights") or [])
        streak = _max_consecutive_nights(nights_list)
        min_nights = BUDGET_MIN_NIGHTS
        misdecompose = {
            "applicable": False,
            "rate": None,
            "threshold": MISDECOMPOSE_THRESHOLD,
            "ok": None,
            "sample_count": 0,
            "over_threshold_count": 0,
            "degraded_nights": [],
        }
        candidate_refs = None
        sw = switches.get("budget") or {}
        in_shadow = sw.get("enforce") is False
        switch_ev = {
            "key": "budget.enforce",
            "value": sw.get("enforce"),
            "mode": sw.get("mode"),
            "in_shadow": in_shadow,
            "source": sw.get("source"),
        }
        item_label = "预算"
        # 预算影子时长门槛即 336h；错误阈值同 5%（预算无此指标，标注不适用）
        log_missing_code = "budget_shadow_log_missing"
        log_empty_code = "budget_shadow_log_empty"
        log_mock_only_code = "budget_shadow_log_mock_only"
    else:
        summary = report.get("knowledge_inject") or {}
        log_path = summary.get("log")
        exists = bool(summary.get("exists"))
        total_entries = int(summary.get("records_total") or 0)
        real_entries = int(summary.get("real_records") or 0)
        mock_entries = int(summary.get("mock_records") or 0)
        hours = float(summary.get("hours_accumulated") or 0.0)
        nights_list = list(summary.get("nights") or [])
        streak = int(summary.get("streak_nights") or 0)
        min_nights = KNOWLEDGE_MIN_NIGHTS
        mis = summary.get("misdecompose") or {}
        misdecompose = {
            "applicable": True,
            "rate": summary.get("misdecompose_rate"),
            "threshold": MISDECOMPOSE_THRESHOLD,
            "ok": mis.get("ok"),
            "sample_count": int(mis.get("sample_count") or 0),
            "over_threshold_count": int(mis.get("over_threshold_count") or 0),
            "degraded_nights": list(mis.get("degraded_nights") or []),
        }
        candidate_refs = int(summary.get("candidate_refs") or 0)
        sw = switches.get("knowledge_inject") or {}
        in_shadow = not bool(sw.get("enabled", False))
        switch_ev = {
            "key": "KNOWLEDGE_INJECT_ENABLED",
            "value": sw.get("value"),
            "mode": sw.get("mode"),
            "in_shadow": in_shadow,
            "source": sw.get("source"),
        }
        item_label = "知识注入"
        log_missing_code = "knowledge_shadow_log_missing"
        log_empty_code = "knowledge_shadow_log_empty"
        log_mock_only_code = "knowledge_shadow_log_mock_only"

    hours_gap = max(0.0, HOURS_THRESHOLD - hours)
    nights_gap = max(0, min_nights - streak)
    evidence = {
        "shadow_hours": _round(hours),
        "shadow_hours_threshold": HOURS_THRESHOLD,
        "remaining_hours": _round(hours_gap),
        "consecutive_nights": streak,
        "nights_count": len(nights_list),
        "nights_threshold": min_nights,
        "remaining_nights": nights_gap,
        "misdecompose_rate": misdecompose["rate"],
        "misdecompose_threshold": MISDECOMPOSE_THRESHOLD,
        "misdecompose_ok": misdecompose["ok"],
        "misdecompose_samples": misdecompose["sample_count"],
        "mock_flag": bool(gw_ev["contaminated"] or mock_entries > 0),
        "mock_entries": mock_entries,
        "gateway_mock": gw_ev["mock"],
        "gateway_restored": gw_ev["restored"],
        "gateway_source_is_example": gw_ev["source_is_example"],
        "gateway_model": gw_ev["llm_model"],
        "gateway_url": gw_ev["llm_url"],
        "current_switch": switch_ev,
        "expiry_date": expiry_date,
        "due": due,
        "log_exists": exists,
        "log_path": log_path,
        "entries_total": total_entries,
        "real_entries": real_entries,
        "bad_lines": int(summary.get("bad_lines") or 0),
        "expired_by_hours": bool(summary.get("expired")),
        "legacy_location": bool(summary.get("legacy_location")),
    }
    if name == "knowledge_inject":
        evidence["candidate_refs"] = candidate_refs
        evidence["streak_nights"] = streak
        evidence["nights_with_refs"] = int(summary.get("nights_with_refs") or 0)
        evidence["misdecompose_degraded_nights"] = misdecompose["degraded_nights"]

    gaps: list[dict] = []
    # 1) 数据不足：关键日志缺失 / 为空 / 全为 mock（无真实数据）
    if not exists:
        gaps.append(_gap(log_missing_code, f"影子日志缺失: {log_path}"))
    elif total_entries == 0:
        gaps.append(_gap(log_empty_code, f"影子日志为空: {log_path}"))
    elif real_entries == 0:
        gaps.append(_gap(log_mock_only_code,
                         f"影子日志 {total_entries} 条全部为 mock/模拟记录，无真实数据可评估"))
    if not exists or real_entries == 0:
        state = "insufficient_data"
        if hours < HOURS_THRESHOLD:
            gaps.append(_gap("hours_short",
                             f"影子时长 {_round(hours)}h/{HOURS_THRESHOLD:g}h，距 336h 还差 {_round(hours_gap)}h",
                             missing=hours_gap))
        if streak < min_nights:
            gaps.append(_gap("nights_short",
                             f"连续夜数 {streak}/{min_nights} 夜，还差 {nights_gap} 夜",
                             missing=float(nights_gap)))
        if name == "knowledge_inject" and candidate_refs == 0:
            gaps.append(_gap("candidate_refs_zero", "影子日志无候选引用记录（candidate_refs=0）"))
        return _finish_item(name, state, evidence, gaps, item_label)

    # 2) 已有真实数据：逐条列缺口
    if not due:
        gaps.append(_gap(
            "not_due",
            f"未到到期日 {expiry_date}（--as-of={as_of_dt.isoformat()}，还差 {_round(due_gap_hours)}h）",
            missing=due_gap_hours,
        ))
    if hours < HOURS_THRESHOLD:
        gaps.append(_gap(
            "hours_short",
            f"影子时长 {_round(hours)}h/{HOURS_THRESHOLD:g}h，距 336h 还差 {_round(hours_gap)}h",
            missing=hours_gap,
        ))
    if streak < min_nights:
        gaps.append(_gap(
            "nights_short",
            f"连续夜数 {streak}/{min_nights} 夜，还差 {nights_gap} 夜",
            missing=float(nights_gap),
        ))
    if name == "knowledge_inject":
        if candidate_refs == 0:
            gaps.append(_gap("candidate_refs_zero", "影子日志无候选引用记录（candidate_refs=0）"))
        if misdecompose["sample_count"] == 0:
            gaps.append(_gap(
                "misdecompose_no_samples",
                "误拆率 misdecompose_rate 样本 0 条，无法证明严格 <5%",
            ))
        elif misdecompose["ok"] is not True:
            gaps.append(_gap(
                "misdecompose_over_threshold",
                f"误拆率未满足严格 <5%：max={misdecompose['rate']}，"
                f"超阈值样本 {misdecompose['over_threshold_count']}"
                f"（劣化夜={','.join(misdecompose['degraded_nights']) or '无'}）",
            ))
    gaps.extend(_mock_gaps(gw_ev, mock_entries, item_label))
    if not in_shadow:
        gaps.append(_gap(
            "switch_not_shadow",
            f"当前开关已非影子态（{switch_ev['key']}={switch_ev['value']}，mode={switch_ev['mode']}），"
            "不重复建议转正；如需变更/回退请人工核对",
        ))

    if not gaps:
        state = "promote"
    else:
        state = "continue_shadow"
    return _finish_item(name, state, evidence, gaps, item_label)


def _finish_item(name: str, state: str, evidence: dict, gaps: list[dict], label: str) -> dict:
    if state == "promote":
        reasons = [f"{label}：到期已到，影子时长/连续夜数/误拆率达标且无 mock 污染证据，建议转正（须人工确认后改开关）"]
    elif state == "insufficient_data":
        reasons = [f"{label}：数据不足——" + "；".join(g["detail"] for g in gaps)]
    else:
        reasons = [f"{label}：续影子——" + "；".join(g["detail"] for g in gaps)]
    return {
        "name": name,
        "label": label,
        "state": state,
        "state_label": STATE_LABELS[state],
        "reasons": reasons,
        "gaps": gaps,
        "gap_codes": [g["code"] for g in gaps],
        "evidence": evidence,
    }


def accept(*, root: str | Path | None = None, budget_config: str = "",
           gateway_config: str = "", as_of: str | None = None,
           env: dict | None = None) -> dict:
    """只读到期验收入口（返回 dict，不写任何文件）。"""
    as_of_raw = as_of or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    as_of_dt = sr._parse_iso(as_of_raw)
    if as_of_dt is None:
        raise ValueError(f"--as-of 不是合法 ISO 时间: {as_of_raw!r}")
    report = sr.evaluate(root=root, budget_config=budget_config,
                         gateway_config=gateway_config,
                         as_of=as_of_raw, env=env)
    items = {
        "budget": _evaluate_item("budget", report, as_of_dt),
        "knowledge_inject": _evaluate_item("knowledge_inject", report, as_of_dt),
    }
    states = {k: v["state"] for k, v in items.items()}
    if any(s == "promote" for s in states.values()):
        overall = "has_promote_candidate"
    elif any(s == "continue_shadow" for s in states.values()):
        overall = "continue_shadow"
    else:
        overall = "insufficient_data"
    return {
        "schema": SCHEMA,
        "generated_at": report.get("generated_at"),
        "as_of": report.get("generated_at"),
        "root": report.get("root"),
        "data_root_exists": report.get("data_root_exists"),
        "read_only": True,
        "auto_switch_change": False,
        "human_approval_required": True,
        "thresholds": {
            "shadow_hours": HOURS_THRESHOLD,
            "misdecompose_rate": MISDECOMPOSE_THRESHOLD,
            "knowledge_min_nights": KNOWLEDGE_MIN_NIGHTS,
            "budget_min_nights": BUDGET_MIN_NIGHTS,
        },
        "expiry_dates": dict(EXPIRY_DATES),
        "overall": {
            "code": overall,
            "states": states,
            "any_promote": any(s == "promote" for s in states.values()),
            "note": "只读评估；开关/配置变更须人工确认拍板，本脚本不落盘、不改任何开关",
        },
        "items": items,
        "shadow_review": {
            "recommendation": report.get("recommendation"),
            "conditions": report.get("conditions"),
            "gateway": report.get("gateway"),
            "switches": report.get("switches"),
        },
    }


def render_text(result: dict) -> str:
    lines = [
        f"灯台影子期到期验收（只读 · {result['generated_at']}）",
        f"数据根: {result['root']}",
        f"总判: {result['overall']['code']}（states={result['overall']['states']}）",
        "说明: 本脚本只读，不修改任何开关/配置、不写文件；转正须人工确认拍板。",
    ]
    for key in ("budget", "knowledge_inject"):
        item = result["items"][key]
        ev = item["evidence"]
        lines.append("")
        lines.append(f"[{key}] {item['label']} → {item['state']}（{item['state_label']}）")
        rate_txt = (ev["misdecompose_rate"] if ev["misdecompose_rate"] is not None
                    else ("不适用" if key == "budget" else "无样本"))
        lines.append(
            f"  证据: 到期日={ev['expiry_date']} 到期已到={ev['due']} "
            f"影子={ev['shadow_hours']}h/{ev['shadow_hours_threshold']:g}h "
            f"连续夜={ev['consecutive_nights']}/{ev['nights_threshold']} "
            f"误拆率={rate_txt}"
            f"(阈值<{ev['misdecompose_threshold']}) "
            f"mock标记={ev['mock_flag']}(网关mock={ev['gateway_mock']},mock条={ev['mock_entries']}) "
            f"当前开关={ev['current_switch']['key']}={ev['current_switch']['value']}"
            f"({ev['current_switch']['mode']},in_shadow={ev['current_switch']['in_shadow']}) "
            f"日志存在={ev['log_exists']} 真实条数={ev['real_entries']}"
        )
        if key == "knowledge_inject":
            lines.append(f"  候选引用={ev.get('candidate_refs')} 连续夜={ev.get('streak_nights')}")
        if item["gaps"]:
            lines.append("  缺口:")
            for g in item["gaps"]:
                lines.append(f"    - [{g['code']}] {g['detail']}")
        else:
            lines.append("  缺口: 无")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="灯台影子期到期验收与转正判定（只读，三态）")
    ap.add_argument("--root", default="", help="数据根（默认同 shadow_review）")
    ap.add_argument("--as-of", default="", help="评估时刻 ISO（默认当前 UTC）")
    ap.add_argument("--config", default="", help="透传 shadow_review：预算配置 config/budget.yaml 路径")
    ap.add_argument("--gateway-config", default="", help="透传 shadow_review：网关配置 beacon.yaml 路径")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = ap.parse_args(argv)
    try:
        result = accept(root=args.root or None,
                        budget_config=args.config,
                        gateway_config=args.gateway_config,
                        as_of=args.as_of or None)
    except ValueError as exc:
        print(f"shadow_expiry_accept 参数错误: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=False))
    else:
        print(render_text(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
