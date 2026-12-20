# -*- coding: utf-8 -*-
"""T-1062 · W-3 连续 N 夜正确模式：每日自动证据 + 到期汇总短卡 tests。

覆盖：
- 逐日追加：每夜产物落盘后跑 check_streak → streak_status.json 的连续夜数 1→2→3；
- 缺口检测：隔天断链不计连续，缺口日期列出，并落告警 alerts.jsonl；
- 晨报行：beacon/report.py 晨报顶部含「连续值守：X/N 夜」，数据来自 streak_status.json；
- 到期汇总判定：连续 N 夜达标后给出分钟级汇总命令，verify_streak 收口 rc=0；
- 反证：合成夜（目录名/verify 产物带 synthetic 标记）不算达标；
- 不阻塞：检查失败只告警/写审计，晨报照常落盘、旧状态文件保留。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import report  # noqa: E402

CHECK_SCRIPT = ROOT / "scripts" / "check_streak.py"
VERIFY_SCRIPT = ROOT / "scripts" / "verify_streak.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_streak = _load_module("beacon_check_streak_test", CHECK_SCRIPT)


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def make_night(root: Path, date: str, *, suffix: str = "",
               verify_ok: bool = True, zero_human: bool = True,
               zero_gateway: bool = True, done: int = 5,
               auto: int = 8, escalated: int = 0, healed: int = 0,
               synthetic: bool = False,
               published: int | None = None,
               memories: int | None = None) -> Path:
    """按 run_night.sh 真实产物布局造一夜（默认达标·真实夜）。"""
    night = root / f"night-{date}{suffix}"
    published = done if published is None else published
    memories = done if memories is None else memories
    _write_json(night / "preflight.json", {"ok": True, "reasons": []})
    _write_json(night / "run_night.json", {
        "ok": verify_ok,
        "gateway_used": [] if zero_gateway else ["gw-1"],
        "stats": {"claimed": 5, "done": done, "failed": 0},
        "runs": [{"approve": {
            "auto_published": [{"draft_id": f"D-{i:03d}"}
                               for i in range(1, auto + 1)],
            "escalated": [{"draft_id": f"E-{i:03d}"}
                          for i in range(1, escalated + 1)],
            "healed": [{"draft_id": f"H-{i:03d}"}
                       for i in range(1, healed + 1)],
        }}],
    })
    verify = {
        "ok": verify_ok,
        "zero_human": {"ok": zero_human},
        "nogateway": {"ok": zero_gateway},
        "claimed": 5, "done": done, "failed": 0,
        "reasons": [] if verify_ok else ["p0:done_below_min"],
    }
    if synthetic:
        verify["synthetic"] = True
    _write_json(night / "verify_nogateway.json", verify)
    _write_json(night / "lightmem_records.json", {
        "memories": [{"card_id": f"T-{date}-{i}",
                      "memory_id": f"mem-{date}-{i}",
                      "visibility": "tenant"}
                     for i in range(1, memories + 1)]})
    _write_json(night / "orchestrator_state.json", {
        "published": {f"D-{i:03d}": {"card_id": f"T-{date}-{i}"}
                      for i in range(1, published + 1)}})
    (night / "daily.md").write_text(
        "# 晨间日报 · 灯台值守\n\n"
        "昨夜灯台值守：领 5 卡、完 5 张、失败 0 张\n", encoding="utf-8")
    return night


def _status(root: Path) -> dict:
    return json.loads((root / "streak_status.json").read_text(encoding="utf-8"))


# -- 1) 逐日追加：连续夜数 1 → 2 → 3，达标后提示到期汇总 ---------------------

def test_daily_append_increments_streak_until_target(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    expected = [("2026-12-17", 1, False), ("2026-12-18", 2, False),
                ("2026-12-19", 3, True)]
    for date, streak_n, achieved in expected:
        make_night(reports, date)
        status = check_streak.run_check(reports, data_root=tmp_path,
                                        target_nights=3)
        assert status["streak"] == streak_n
        assert status["target_nights"] == 3
        assert status["achieved"] is achieved
        assert status["ok"] is achieved
        assert status["misdecompose_rate"] == 0.0
        assert status["idempotency"]["ok"] is True
        assert status["missing_dates"] == []
        assert status["latest_night"] == date
        assert status["label"] == f"连续值守：{streak_n}/3 夜"
        on_disk = _status(tmp_path)  # 数据根 streak_status.json 每次刷新
        assert on_disk["streak"] == streak_n
        assert on_disk["achieved"] is achieved
        if achieved:
            assert "verify_streak.py" in on_disk["aggregate_command"]
            assert "分钟级" in on_disk["aggregate_card_hint"]
        else:
            assert "streak_below_target" in " ".join(on_disk["reasons"])
            assert on_disk["aggregate_card_hint"] == ""


# -- 2) 缺口检测：隔天不算连续，缺口日期落状态并告警 -------------------------

def test_gap_breaks_streak_and_alerts(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    make_night(reports, "2026-12-15")
    make_night(reports, "2026-12-17")
    status = check_streak.run_check(reports, data_root=tmp_path,
                                    target_nights=3)
    assert status["streak"] == 1  # 只能从 12-17 往回数到 12-16 缺日即断
    assert status["achieved"] is False
    assert status["missing_dates"] == ["2026-12-16"]
    assert status["broken_at"] == "2026-12-16"
    assert "2026-12-15->2026-12-17" in status["gaps"]
    assert any(r.startswith("night_gaps:2026-12-16")
               for r in status["reasons"])
    # 缺口告警落 alerts.jsonl（脱敏、可读）
    alerts_text = (tmp_path / "alerts.jsonl").read_text(encoding="utf-8")
    assert "连续值守出现缺口日期" in alerts_text
    assert "2026-12-16" in alerts_text


# -- 3) 晨报行：连续值守：X/N 夜（来自 streak_status.json） --------------------

def test_morning_report_contains_streak_line_from_status(tmp_path,
                                                          monkeypatch):
    monkeypatch.chdir(tmp_path)
    reports = tmp_path / "reports"
    reports.mkdir()
    make_night(reports, "2026-12-17")
    make_night(reports, "2026-12-18")
    daily = report.write_daily(
        reports / "daily.md", {"claimed": 5, "done": 5, "failed": 0},
        ["T-1062 示例"], webhook=False)
    text = daily.read_text(encoding="utf-8")
    assert "连续值守：2/3 夜" in text
    # 晨报行数据来自落盘的 streak_status.json
    status = _status(tmp_path)
    assert status["streak"] == 2 and status["target_nights"] == 3
    # 补第 3 夜后再落晨报 → 3/3
    make_night(reports, "2026-12-19")
    report.write_daily(reports / "daily.md",
                       {"claimed": 5, "done": 5, "failed": 0}, [],
                       webhook=False)
    assert "连续值守：3/3 夜" in daily.read_text(encoding="utf-8")
    # 摘要通道也带该行；render_daily 无 status 时不凭空生成
    digest = report.render_digest({"claimed": 5, "done": 5, "failed": 0},
                                  [], streak_status=status)
    assert "连续值守：2/3 夜" in digest
    plain = report.render_daily({"claimed": 5, "done": 5, "failed": 0}, [])
    assert "连续值守" not in plain


# -- 4) 到期汇总判定：N 夜达标 → 分钟级汇总短卡 + verify_streak rc=0 ---------

def test_expiry_aggregate_command_and_verify_streak_zero(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    for date in ("2026-12-17", "2026-12-18", "2026-12-19"):
        make_night(reports, date)
    status = check_streak.run_check(reports, data_root=tmp_path,
                                    target_nights=3)
    assert status["achieved"] is True and status["ok"] is True
    cmd_text = status["aggregate_command"]
    assert f"--nights 3" in cmd_text and "--json" in cmd_text
    assert "verify_streak.py" in cmd_text

    # 到期汇总短卡：分钟级 verify_streak 收口（真实子进程入口）
    proc = subprocess.run(
        [sys.executable, str(VERIFY_SCRIPT), str(reports),
         "--nights", "3", "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True and payload["streak"] == 3

    # check_streak CLI 入口：rc=0 且落 streak_status.json
    cli = subprocess.run(
        [sys.executable, str(CHECK_SCRIPT), str(reports),
         "--data-root", str(tmp_path), "--nights", "3", "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert cli.returncode == 0, cli.stderr
    out = json.loads(cli.stdout)
    assert out["achieved"] is True
    assert _status(tmp_path)["streak"] == 3


# -- 5) 反证：合成夜不算达标（目录名或产物带 synthetic 标记） -----------------

def test_synthetic_nights_excluded_from_streak(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    make_night(reports, "2026-12-17")
    make_night(reports, "2026-12-18")
    # 反证 1：目录名带 synthetic 标记的「第 3 夜」
    make_night(reports, "2026-12-19", suffix="-synthetic")
    # 反证 2：产物带 synthetic=true 的「第 4 夜」
    make_night(reports, "2026-12-20", synthetic=True)
    status = check_streak.run_check(reports, data_root=tmp_path,
                                    target_nights=3)
    assert status["streak"] == 2  # 只数 12-17/12-18 两夜真产物
    assert status["achieved"] is False
    assert status["ok"] is False
    excluded_dirs = {x["dir"] for x in status["excluded_synthetic"]}
    assert excluded_dirs == {"night-2026-12-19-synthetic",
                             "night-2026-12-20"}
    # 反证 3：假如不剔除，verify_streak 口径会数到 4 夜 —— 说明剔除真生效
    vs = _load_module("verify_streak_cadence_check", VERIFY_SCRIPT)
    raw = vs.verify_streak(reports, nights=3)
    assert raw["streak"] == 4 and raw["ok"] is True
    assert status["streak"] == 2


# -- 6) 不阻塞：检查失败只告警/写审计，晨报夜跑不回滚 ------------------------

def test_check_failure_alerts_without_raising(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    reports.mkdir()
    make_night(reports, "2026-12-18")
    # 先有一份旧状态文件（失败时必须保留，不被覆盖/回滚）
    old = {"streak": 1, "target_nights": 3, "achieved": False}
    _write_json(tmp_path / "streak_status.json", old)

    def _boom(*a, **kw):
        raise RuntimeError("simulated check failure")

    monkeypatch.setattr(check_streak, "build_status", _boom)
    result = check_streak.run_check(reports, data_root=tmp_path)
    assert result["ok"] is False and "simulated check failure" in result["error"]
    # 旧 status 文件保留
    assert _status(tmp_path) == old
    # 告警落 alerts.jsonl
    alerts = (tmp_path / "alerts.jsonl").read_text(encoding="utf-8")
    assert "连续值守每日检查失败" in alerts


def test_report_not_blocked_when_streak_check_raises(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.chdir(tmp_path)

    def _boom(*a, **kw):
        raise RuntimeError("check module broken")

    monkeypatch.setattr(report, "refresh_streak_status", _boom)
    path = report.write_daily(
        reports / "daily.md", {"claimed": 5, "done": 5, "failed": 0},
        ["夜跑结论"], webhook=False)
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert "昨夜灯台值守" in text and "夜跑结论" in text
    log_text = (tmp_path / "beacon.log").read_text(encoding="utf-8")
    assert "report.streak_check_failed" in log_text