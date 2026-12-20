# 灯台 Beacon · 连续值守只读观察脚本（T-1063 / W-4）
#
# 作用：只读列出 reports/night-* 的日期与 verify 状态，显示当前连续夜数
#      （来自 check_streak.py 产出的 streak_status.json，缺失时按真实产物现算），
#      对缺口日期与被剔除的合成夜给出提示；达到目标 N 时提示到期汇总命令。
#
# 约束：只读观察——不写任何文件、不改 streak_status.json、不发 hive 卡/不调写接口。
#      「发汇总短卡」由人 / total lead 决定，本脚本只提示命令。
#
# 用法（Windows PowerShell，仓库根目录）：
#   powershell -ExecutionPolicy Bypass -File scripts\observe_streak.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\observe_streak.ps1 -ReportsDir <DATA_ROOT>\reports
#   powershell -ExecutionPolicy Bypass -File scripts\observe_streak.ps1 -Json
#
# 参数：
#   -ReportsDir  夜跑产物目录（默认 $env:BEACON_DATA_ROOT\reports 或 reports）
#   -DataRoot    数据根（默认 reports 的上一级；用于读 streak_status.json）
#   -Nights      目标连续达标夜数 N（默认 3，也读 $env:BEACON_STREAK_NIGHTS）
#   -Json        输出结构化 JSON
param(
    [string]$ReportsDir = "",
    [string]$DataRoot = "",
    [int]$Nights = 0,
    [switch]$Json
)

$ErrorActionPreference = "Stop"
$observeCode = @'
# OBSERVE_PY_BEGIN
import argparse
import json
import os
import re
import sys
from datetime import date as _date, timedelta
from pathlib import Path

SYNTHETIC_MARKERS = ("synthetic", "fake", "mock", "fixture", "example")
SYNTHETIC_FILES = ("verify_nogateway.json", "run_night.json", "preflight.json")
NIGHT_RE = re.compile(r"night-(\d{4}-\d{2}-\d{2})")
DEFAULT_NIGHTS = 3


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _night_date(name: str) -> str:
    match = NIGHT_RE.search(name)
    return match.group(1) if match else ""


def _parse_date(value: str):
    try:
        return _date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _synthetic_reason(night: Path) -> str:
    low = night.name.lower()
    for marker in SYNTHETIC_MARKERS:
        if marker in low:
            return "dir_name:" + marker
    for fname in SYNTHETIC_FILES:
        data = _load_json(night / fname)
        if isinstance(data, dict):
            for marker in SYNTHETIC_MARKERS:
                if data.get(marker) is True:
                    return fname + ":" + marker
    return ""


def _inspect_night(night: Path) -> dict:
    verify = _load_json(night / "verify_nogateway.json") or {}
    run = _load_json(night / "run_night.json") or {}
    zero_human = bool((verify.get("zero_human") or {}).get("ok"))
    nogateway = verify.get("nogateway") or {}
    zero_gateway = bool(nogateway.get("ok")) and not (
        run.get("gateway_used") or [])
    verify_ok = bool(verify.get("ok"))
    reason = _synthetic_reason(night)
    synthetic = bool(reason)
    qualifies = bool(verify_ok and zero_human and zero_gateway
                     and not synthetic)
    return {
        "dir": night.name,
        "date": _night_date(night.name),
        "verify_ok": verify_ok,
        "zero_human": zero_human,
        "zero_gateway": zero_gateway,
        "qualifies": qualifies,
        "synthetic": synthetic,
        "synthetic_reason": reason,
    }


def _compute_streak(real_nights: list[dict]) -> dict:
    by_date: dict[str, list[dict]] = {}
    for item in real_nights:
        if item["date"]:
            by_date.setdefault(item["date"], []).append(item)
    dates = sorted(by_date)
    qualified = {d for d, items in by_date.items()
                 if any(i["qualifies"] for i in items)}
    streak = 0
    used: list[str] = []
    broken_at = ""
    if dates:
        cursor = _parse_date(dates[-1])
        earliest = _parse_date(dates[0])
        while cursor is not None and earliest is not None and cursor >= earliest:
            key = cursor.isoformat()
            if key in qualified:
                streak += 1
                used.append(key)
            else:
                broken_at = key
                break
            cursor -= timedelta(days=1)
    missing: list[str] = []
    for first, second in zip(dates, dates[1:]):
        da, db = _parse_date(first), _parse_date(second)
        if da is None or db is None:
            continue
        cur = da + timedelta(days=1)
        while cur < db:
            missing.append(cur.isoformat())
            cur += timedelta(days=1)
    return {
        "streak": streak,
        "streak_dates": list(reversed(used)),
        "broken_at": broken_at,
        "missing_dates": missing,
        "latest_night": dates[-1] if dates else "",
    }


def _resolve_paths(args) -> tuple[Path, Path]:
    if args.reports:
        reports = Path(args.reports)
    else:
        env_data = str(os.environ.get("BEACON_DATA_ROOT") or "").strip()
        reports = (Path(env_data) / "reports") if env_data else Path("reports")
    if args.data_root:
        data_root = Path(args.data_root)
    else:
        data_root = reports.parent if reports.name == "reports" else reports
    return reports, data_root


def _load_status(data_root: Path, reports: Path):
    for path in (data_root / "streak_status.json",
                 reports / "streak_status.json"):
        data = _load_json(path)
        if isinstance(data, dict) and not data.get("error"):
            return data, path
    return None, None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="灯台 Beacon · 连续值守只读观察（T-1063）")
    parser.add_argument("--reports", default="")
    parser.add_argument("--data-root", default="")
    parser.add_argument("--nights", type=int, default=0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    reports, data_root = _resolve_paths(args)
    dirs = sorted(
        [p for p in reports.glob("night-*") if p.is_dir()],
        key=lambda p: (_night_date(p.name), p.name)) if reports.is_dir() else []
    nights = [_inspect_night(p) for p in dirs]
    real_nights = [n for n in nights if not n["synthetic"]]
    synthetic_nights = [n for n in nights if n["synthetic"]]

    status, status_path = _load_status(data_root, reports)
    target = args.nights if args.nights and args.nights > 0 else 0
    if not target:
        env_n = str(os.environ.get("BEACON_STREAK_NIGHTS") or "").strip()
        if env_n.isdigit() and int(env_n) > 0:
            target = int(env_n)
    if not target and status:
        try:
            target = int(status.get("target_nights")
                         or status.get("required_nights") or 0)
        except (TypeError, ValueError):
            target = 0
    if not target:
        target = DEFAULT_NIGHTS

    computed = _compute_streak(real_nights)
    streak = computed["streak"]
    achieved = streak >= target
    warnings: list[str] = []
    source = "streak_status.json" if status else "computed(no streak_status.json)"
    if status:
        try:
            status_streak = int(status.get("streak", 0) or 0)
        except (TypeError, ValueError):
            status_streak = 0
        if status_streak > streak:
            warnings.append(
                "streak_status.json 记录 %d 夜高于真实产物现算 %d 夜"
                "（疑似把合成夜计入或目录缺失），以真实产物 %d 夜为准"
                % (status_streak, streak, streak))
        elif status_streak < streak:
            warnings.append(
                "streak_status.json 记录 %d 夜落后于现算 %d 夜，"
                "建议重跑 python scripts/check_streak.py 刷新"
                % (status_streak, streak))
    else:
        warnings.append("未找到 streak_status.json：已按真实 night-* 现算；"
                        "请确认已跑过 scripts/check_streak.py")

    missing = set(computed["missing_dates"])
    if status:
        for item in status.get("missing_dates") or []:
            if isinstance(item, str) and item:
                missing.add(item)
    missing_dates = sorted(missing)
    broken_at = computed["broken_at"]
    mis_rate = None
    idem_ok = None
    if status:
        try:
            mis_rate = float(status.get("misdecompose_rate"))
        except (TypeError, ValueError):
            mis_rate = None
        idem = status.get("idempotency") or {}
        if isinstance(idem, dict):
            idem_ok = bool(idem.get("ok"))

    aggregate_cmd = (
        "python scripts/verify_streak.py %s --nights %d --json"
        % (reports, target))
    hints: list[str] = []
    for item in synthetic_nights:
        hints.append("合成夜不计入：%s（%s）"
                     % (item["dir"], item["synthetic_reason"]))
    if missing_dates:
        gap_hint = "缺口提示：缺少 %s" % ",".join(missing_dates)
        if broken_at:
            gap_hint += "（连续链在 %s 断开）" % broken_at
        hints.append(gap_hint)
    if achieved:
        hints.append(
            "达标提示：已连续 %d/%d 夜达标——可发一张分钟级汇总短卡执行：%s"
            "（rc=0 收口；不自动发卡，由人/total lead 决定）"
            % (streak, target, aggregate_cmd))
    else:
        hints.append(
            "未达目标：当前 %d/%d 夜，还差 %d 夜；等待 BeaconNightly 每日 22:00 "
            "自动产证据，不手工伪造/不发跨天卡"
            % (streak, target, max(target - streak, 0)))
    for warning in warnings:
        hints.append("提示：" + warning)

    result = {
        "ok": True,
        "read_only": True,
        "reports_dir": str(reports),
        "data_root": str(data_root),
        "target_nights": target,
        "streak": streak,
        "achieved": achieved,
        "label": "连续值守：%d/%d 夜" % (streak, target),
        "source": source,
        "status_path": str(status_path) if status_path else "",
        "streak_dates": computed["streak_dates"],
        "broken_at": broken_at,
        "missing_dates": missing_dates,
        "latest_night": computed["latest_night"],
        "misdecompose_rate": mis_rate,
        "idempotency_ok": idem_ok,
        "excluded_synthetic": [
            {"dir": n["dir"], "reason": n["synthetic_reason"]}
            for n in synthetic_nights],
        "nights": nights,
        "aggregate_command": aggregate_cmd if achieved else "",
        "hints": hints,
        "warnings": warnings,
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print("灯台连续值守观察（只读）")
    print("  数据根：%s" % data_root)
    print("  报表目录：%s" % reports)
    print("  目标：连续 %d 夜" % target)
    if nights:
        print("  夜产物清单：")
        for item in nights:
            if item["synthetic"]:
                print("    [合成-剔除] %s（%s）"
                      % (item["dir"], item["synthetic_reason"]))
            else:
                mark = "达标" if item["qualifies"] else "未达标"
                print("    [%s] %s verify=%s zero_human=%s zero_gateway=%s"
                      % (mark, item["dir"],
                         "ok" if item["verify_ok"] else "fail",
                         "ok" if item["zero_human"] else "fail",
                         "ok" if item["zero_gateway"] else "fail"))
    else:
        print("  夜产物清单：（无 night-* 目录）")
    print("  %s（来源：%s）" % (result["label"], source))
    print("  缺口日期：%s" % (",".join(missing_dates) if missing_dates else "无"))
    mis_text = ("%.1f%%" % (mis_rate * 100)) if mis_rate is not None else "—"
    idem_text = "OK" if idem_ok else ("FAIL" if idem_ok is False else "—")
    print("  误拆率：%s  幂等：%s" % (mis_text, idem_text))
    if hints:
        print("  提示：")
        for hint in hints:
            print("    - %s" % hint)
    return 0


if __name__ == "__main__":
    sys.exit(main())
# OBSERVE_PY_END
'@

$pyExe = if ($env:BEACON_PYTHON) { $env:BEACON_PYTHON } else { "python" }
$pyArgs = @("-")
if ($ReportsDir) { $pyArgs += @("--reports", $ReportsDir) }
if ($DataRoot) { $pyArgs += @("--data-root", $DataRoot) }
if ($Nights -gt 0) { $pyArgs += @("--nights", [string]$Nights) }
if ($Json) { $pyArgs += "--json" }

$observeCode | & $pyExe @pyArgs
exit $LASTEXITCODE