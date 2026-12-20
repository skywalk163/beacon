#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 每日连续值守轻检查（T-1062 W-3）。

用户洞察：hive 卡是小时级租约，不能发一张「连续 3 夜」跨天大卡。正确模式是：
定时器每天自动产 `reports/night-<date>/` 证据；本脚本在每日夜跑结束后追加一次
**轻量检查**——读 `reports/night-*` 判日历连续性，把当前连续夜数、缺口日期、
误拆率、幂等与是否达到目标 N 写到数据根 `streak_status.json`，供晨报/观察脚本读取。
达到目标 N 后另发一张分钟级汇总短卡跑 `verify_streak.py` 收口即可。

要点：
- 不阻塞夜跑：任何检查异常只发告警/写审计，不抛给调用方、不回滚夜跑产物；
- 不把合成 night 目录计入连续达标：目录名带 synthetic/fake/mock/fixture/example，
  或 `verify_nogateway.json` / `run_night.json` 里带同名布尔标记 → 一律剔除；
- 日历连续性/误拆率/幂等口径全部复用 `scripts/verify_streak.py`，不另造口径。

用法：
    python scripts/check_streak.py reports [--nights 3]
        [--max-misdecompose-rate 0.05] [--data-root <dir>] [--json]

退出码：0 = 检查完成且 streak_status.json 已落盘（无论是否达标）；1 = 检查自身异常。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

DEFAULT_NIGHTS = 3
DEFAULT_MAX_RATE = 0.05
STATUS_FILENAME = "streak_status.json"
SYNTHETIC_MARKERS = ("synthetic", "fake", "mock", "fixture", "example")
_SYNTHETIC_FILES = ("verify_nogateway.json", "run_night.json", "preflight.json")


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _load_verify_streak():
    script = Path(__file__).resolve().parent / "verify_streak.py"
    spec = importlib.util.spec_from_file_location("beacon_verify_streak",
                                                  str(script))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 verify_streak.py：{script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def synthetic_reason(night: Path) -> str:
    """合成夜判定：返回原因；空串 = 真实可计入连续达标的夜跑目录。"""
    low = night.name.lower()
    for marker in SYNTHETIC_MARKERS:
        if marker in low:
            return f"dir_name:{marker}"
    for fname in _SYNTHETIC_FILES:
        data = _load_json(night / fname)
        if isinstance(data, dict):
            for marker in SYNTHETIC_MARKERS:
                if data.get(marker) is True:
                    return f"{fname}:{marker}"
    return ""


def _reports_dir(reports: str | Path) -> Path:
    return Path(reports)


def _data_root(reports: Path, data_root: str | Path | None = None) -> Path:
    if data_root:
        return Path(data_root)
    return reports.parent if reports.name == "reports" else reports


def _resolve_target_nights(target_nights: int | None) -> int:
    if target_nights is not None:
        return int(target_nights)
    raw = str(os.environ.get("BEACON_STREAK_NIGHTS", "")).strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return DEFAULT_NIGHTS


def _missing_dates(dates: list[str], vs) -> list[str]:
    """连续日期列表里的「缺口日期」（中间缺失的每一天）。"""
    missing: list[str] = []
    for first, second in zip(dates, dates[1:]):
        da, db = vs._parse_date(first), vs._parse_date(second)
        if da is None or db is None:
            continue
        cursor = da + timedelta(days=1)
        while cursor < db:
            missing.append(cursor.isoformat())
            cursor += timedelta(days=1)
    return missing


def build_status(reports: str | Path = "reports", *,
                 data_root: str | Path | None = None,
                 target_nights: int | None = None,
                 max_misdecompose_rate: float = DEFAULT_MAX_RATE,
                 drill_dates=(),
                 now=None) -> dict:
    """只读计算连续值守状态（不写盘、不告警），返回 streak_status 字典。"""
    vs = _load_verify_streak()
    reports_path = _reports_dir(reports)
    data = _data_root(reports_path, data_root)
    target = _resolve_target_nights(target_nights)
    all_dirs = vs._night_dirs(reports_path) if reports_path.is_dir() else []

    real_dirs: list[Path] = []
    excluded: list[dict] = []
    for night in all_dirs:
        reason = synthetic_reason(night)
        if reason:
            excluded.append({"dir": night.name, "reason": reason})
        else:
            real_dirs.append(night)

    summaries = [vs._night_summary(path) for path in real_dirs]
    summary_by_dir = {s["dir"]: s for s in summaries}
    root_by_dir = {path.name: path for path in real_dirs}
    drill_set = {str(d) for d in (drill_dates or ()) if str(d)}
    streak_info = vs._streak_dates(summaries, drill_set)

    dates = sorted({s["date"] for s in summaries if s.get("date")})
    missing = _missing_dates(dates, vs)
    selected_summaries = (summaries[-target:] if target > 0 else summaries)
    selected = [summary_by_dir[s["dir"]] for s in selected_summaries
                if s["dir"] in summary_by_dir]

    if selected:
        mis = vs._misdecompose(selected)
        idem = vs._idempotency(selected, root_by_dir)
    else:
        mis = {"auto_published": 0, "escalated": 0, "healed": 0,
               "attempted": 0, "rate": 0.0, "ids": [],
               "formula": "healed / (auto_published + escalated + healed)，按夜求和"}
        idem = {"ok": True, "duplicate_memory_ids": [], "duplicate_card_ids": [],
                "reasons": []}

    streak = int(streak_info.get("streak", 0))
    achieved = streak >= target
    mis_ok = float(mis.get("rate", 0.0)) < float(max_misdecompose_rate)
    enough = len({s["date"] for s in summaries if s.get("date")}) >= target

    reasons: list[str] = []
    if not reports_path.is_dir():
        reasons.append(f"reports_dir_missing:{reports_path}")
    if not achieved:
        reasons.append(f"streak_below_target:{streak}/{target}")
    if missing:
        reasons.append("night_gaps:" + ",".join(missing))
    if not mis_ok:
        reasons.append(
            f"misdecompose_rate_over_threshold:{mis.get('rate')}"
            f">={float(max_misdecompose_rate)}")
    if not idem.get("ok"):
        reasons.extend(idem.get("reasons") or ["idempotency_failed"])

    latest = dates[-1] if dates else ""
    report_cmd = (f"python scripts/verify_streak.py {reports_path} "
                  f"--nights {target} --json")
    return {
        "updated_at": datetime.now().astimezone().isoformat(
            timespec="seconds") if now is None else str(now),
        "reports_dir": str(reports_path),
        "data_root": str(data),
        "target_nights": target,
        "required_nights": target,
        "streak": streak,
        "achieved": achieved,
        "ok": bool(achieved and mis_ok and idem.get("ok") and enough),
        "label": f"连续值守：{streak}/{target} 夜",
        "streak_dates": list(streak_info.get("dates") or []),
        "broken_at": streak_info.get("broken_at", ""),
        "gaps": list(streak_info.get("gaps") or []),
        "missing_dates": missing,
        "latest_night": latest,
        "nights_total": len(summaries),
        "misdecompose_rate": float(mis.get("rate", 0.0)),
        "misdecompose": mis,
        "idempotency": idem,
        "threshold": float(max_misdecompose_rate),
        "excluded_synthetic": excluded,
        "reasons": reasons,
        "aggregate_command": report_cmd,
        "aggregate_card_hint": (
            f"已连续 {streak} 夜达标：发一张分钟级汇总短卡执行 "
            f"`{report_cmd}`（rc=0 即收口；不发跨天卡）"
            if achieved else ""),
    }


def _emit_alert(data_root: Path, *, level: str, title: str, message: str,
                details: dict | None = None, kind: str = "verify") -> None:
    """告警落盘（永不抛异常）：本模块不引入主流程依赖。"""
    try:
        alerts_path = data_root / "alerts.jsonl"
        log_file = data_root / "beacon.log"
        try:
            from beacon import alert as alert_mod
            alert_mod.send_alert(
                level, title, message, details=details or {},
                alerts_path=alerts_path, log_file=log_file, kind=kind,
                root=data_root)
            return
        except Exception:  # noqa: BLE001 —— 包不可用时直接写本地 JSONL
            pass
        record = {
            "ts": datetime.now().astimezone().strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "kind": "alert",
            "level": level,
            "title": title,
            "message": message,
            "details": details or {},
        }
        alerts_path.parent.mkdir(parents=True, exist_ok=True)
        with alerts_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 —— 告警失败也不能拖垮检查/夜跑
        pass


def _audit(data_root: Path, action: str, **fields) -> None:
    try:
        from beacon import log as log_mod
        log_mod.audit(data_root / "beacon.log", action, **fields)
    except Exception:  # noqa: BLE001
        pass


def run_check(reports: str | Path = "reports", *,
              data_root: str | Path | None = None,
              target_nights: int | None = None,
              max_misdecompose_rate: float = DEFAULT_MAX_RATE,
              drill_dates=(),
              alert_on_gap: bool = True,
              write: bool = True) -> dict:
    """每日轻检查入口（report.write_daily 与 CLI 共用）；永不抛出。

    成功：写 `<data_root>/streak_status.json`，缺口/断链时追加一条告警；
    失败：只写告警与审计，保留旧状态文件（不回滚夜跑）。
    """
    reports_path = _reports_dir(reports)
    data = _data_root(reports_path, data_root)
    try:
        status = build_status(
            reports_path, data_root=data, target_nights=target_nights,
            max_misdecompose_rate=max_misdecompose_rate,
            drill_dates=drill_dates)
        if write:
            data.mkdir(parents=True, exist_ok=True)
            status_file = data / STATUS_FILENAME
            tmp = status_file.with_name(status_file.name + ".tmp")
            tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2)
                           + "\n", encoding="utf-8")
            os.replace(tmp, status_file)
            status["status_path"] = str(status_file)
        if alert_on_gap and status.get("missing_dates"):
            _emit_alert(
                data, level="warning", title="连续值守出现缺口日期",
                message=(f"缺少 {','.join(status['missing_dates'])}；"
                         f"当前连续值守 {status['streak']}/"
                         f"{status['target_nights']} 夜"),
                details={"missing_dates": status["missing_dates"],
                         "broken_at": status.get("broken_at", ""),
                         "streak": status.get("streak", 0)})
        _audit(data, "check_streak.done", streak=status.get("streak"),
               target=status.get("target_nights"),
               achieved=status.get("achieved"), gaps=status.get("gaps"),
               synthetic=len(status.get("excluded_synthetic") or []))
        return status
    except Exception as exc:  # noqa: BLE001 —— 轻检查失败只告警，不阻断夜跑
        error = f"{type(exc).__name__}: {exc}"
        _emit_alert(data, level="error", title="连续值守每日检查失败",
                    message=error[:300],
                    details={"error": error[:500],
                             "reports_dir": str(reports_path)})
        _audit(data, "check_streak.failed", level="error",
               error=error[:300])
        return {"ok": False, "error": error,
                "status_path": str(data / STATUS_FILENAME)}


def format_status(status: dict) -> str:
    if status.get("error"):
        return f"连续值守检查失败：{status['error']}"
    lines = [
        f"{status.get('label', '')}"
        f"（{'已达目标' if status.get('achieved') else '未达目标'}，"
        f"共 {status.get('nights_total', 0)} 夜真实产物）",
        f"  缺口日期：{','.join(status.get('missing_dates') or []) or '无'}",
        f"  误拆率：{float(status.get('misdecompose_rate', 0)) * 100:.1f}%"
        f"（阈值 <{float(status.get('threshold', 0)) * 100:.1f}%）",
        f"  幂等：{'OK' if (status.get('idempotency') or {}).get('ok') else 'FAIL'}",
    ]
    excluded = status.get("excluded_synthetic") or []
    if excluded:
        lines.append("  已剔除合成夜："
                     + ", ".join(f"{x['dir']}({x['reason']})"
                                 for x in excluded))
    if status.get("aggregate_card_hint"):
        lines.append("  到期汇总：" + status["aggregate_card_hint"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="灯台 Beacon · 每日连续值守轻检查（读夜产物 → streak_status.json）")
    parser.add_argument("reports", nargs="?", default="reports",
                        help="夜跑产物根目录（默认 reports）")
    parser.add_argument("--data-root", default=None,
                        help="数据根（默认 reports 的上一级）")
    parser.add_argument("--nights", type=int, default=None,
                        help=f"目标连续达标夜数 N（默认 {DEFAULT_NIGHTS}）")
    parser.add_argument("--max-misdecompose-rate", type=float,
                        default=DEFAULT_MAX_RATE,
                        help="误拆率上限（严格小于，默认 0.05）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    status = run_check(args.reports, data_root=args.data_root,
                       target_nights=args.nights,
                       max_misdecompose_rate=args.max_misdecompose_rate)
    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        print(format_status(status))
    return 1 if status.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())