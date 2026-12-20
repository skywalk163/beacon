# -*- coding: utf-8 -*-
"""T-1063 · W-4 连续值守只读观察脚本 tests（scripts/observe_streak.ps1）。

覆盖率方式：macOS/Linux 无 Windows PowerShell，故把 observe_streak.ps1 内嵌的
观察逻辑（OBSERVE_PY_BEGIN..END，Windows 上由 ps1 原样管道给 python 执行）抽出来
用 Python 子进程真跑，喂按 run_night.sh 真实布局构造的 mock 产物：
- 观察输出：列出 reports/night-* 日期与 verify 状态；
- 缺口提示：日历缺口日期 / 断链；
- 达标提示：连续 N 夜达标 → 提示分钟级汇总命令（不自动发卡）；
- 不误判合成夜：目录名/产物带 synthetic 标记不计入，status 文件虚高也会被纠正；
- 读取 streak_status.json（缺失时按真实产物现算并提示）；
- 静态契约：只读（不写文件/不发 hive 卡）、runbook 有跨日夜观察 SOP。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PS1 = ROOT / "scripts" / "observe_streak.ps1"
RUNBOOK = ROOT / "docs" / "runbook.md"


def _embedded_python() -> str:
    text = PS1.read_text(encoding="utf-8")
    start = text.index("# OBSERVE_PY_BEGIN")
    end = text.index("# OBSERVE_PY_END")
    return text[start:end]


OBSERVE_CODE = _embedded_python()


def run_observe(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-", *args], input=OBSERVE_CODE,
        capture_output=True, text=True, encoding="utf-8", timeout=60)


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def make_night(root: Path, date: str, *, suffix: str = "",
               verify_ok: bool = True, zero_human: bool = True,
               zero_gateway: bool = True, synthetic_flag: bool = False) -> Path:
    night = root / f"night-{date}{suffix}"
    _write_json(night / "preflight.json", {"ok": True})
    _write_json(night / "verify_nogateway.json", {
        "ok": verify_ok,
        "zero_human": {"ok": zero_human},
        "nogateway": {"ok": zero_gateway},
        "claimed": 5, "done": 5, "failed": 0,
        "reasons": [] if verify_ok else ["p0:done_below_min"],
        **({"synthetic": True} if synthetic_flag else {}),
    })
    _write_json(night / "run_night.json", {
        "ok": verify_ok,
        "gateway_used": [] if zero_gateway else ["gw-compat-1"],
        "stats": {"claimed": 5, "done": 5, "failed": 0},
        "runs": [],
    })
    return night


def make_status(data_root: Path, **overrides) -> dict:
    status = {
        "updated_at": "2026-12-18T23:30:00+08:00",
        "target_nights": 3,
        "required_nights": 3,
        "streak": 0,
        "achieved": False,
        "ok": False,
        "streak_dates": [],
        "broken_at": "",
        "gaps": [],
        "missing_dates": [],
        "misdecompose_rate": 0.0,
        "idempotency": {"ok": True, "reasons": []},
        "excluded_synthetic": [],
        "reasons": [],
    }
    status.update(overrides)
    _write_json(data_root / "streak_status.json", status)
    return status


# -- 1) 观察输出：夜产物日期与 verify 状态 ---------------------------------

def test_observe_lists_nights_and_verify_status(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    make_night(reports, "2026-12-17", verify_ok=True)
    make_night(reports, "2026-12-18", verify_ok=False, zero_human=False,
               zero_gateway=False)
    proc = run_observe("--reports", str(reports), "--data-root",
                       str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True and data["read_only"] is True
    assert [n["date"] for n in data["nights"]] == ["2026-12-17", "2026-12-18"]
    good, bad = data["nights"]
    assert good["verify_ok"] is True and good["qualifies"] is True
    assert bad["verify_ok"] is False and bad["zero_human"] is False
    assert bad["zero_gateway"] is False and bad["qualifies"] is False
    # 最新一夜未达标 → 连续链断在 2026-12-18，连续 0 夜
    assert data["streak"] == 0
    assert data["broken_at"] == "2026-12-18"

    # 人类可读输出同样列出每夜状态
    human = run_observe("--reports", str(reports), "--data-root",
                        str(tmp_path))
    assert human.returncode == 0, human.stderr
    assert "[达标] night-2026-12-17" in human.stdout
    assert "[未达标] night-2026-12-18" in human.stdout
    assert "zero_gateway=fail" in human.stdout
    assert "连续值守：0/3 夜" in human.stdout


# -- 2) 缺口提示 ------------------------------------------------------------

def test_observe_gap_hint(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    make_night(reports, "2026-12-15")
    make_night(reports, "2026-12-17")
    proc = run_observe("--reports", str(reports), "--data-root",
                       str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["streak"] == 1  # 12-17 达标，但 12-16 缺日即断
    assert data["achieved"] is False
    assert data["missing_dates"] == ["2026-12-16"]
    assert data["broken_at"] == "2026-12-16"
    assert any("缺口提示" in h and "2026-12-16" in h for h in data["hints"])
    human = run_observe("--reports", str(reports), "--data-root",
                        str(tmp_path))
    assert "缺口日期：2026-12-16" in human.stdout
    assert "缺口提示" in human.stdout


# -- 3) 达标提示（只提示命令，不自动发卡） ---------------------------------

def test_observe_achieved_hint(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    for date in ("2026-12-17", "2026-12-18", "2026-12-19"):
        make_night(reports, date)
    make_status(tmp_path, streak=3, achieved=True, ok=True,
                streak_dates=["2026-12-17", "2026-12-18", "2026-12-19"],
                misdecompose_rate=0.0)
    proc = run_observe("--reports", str(reports), "--data-root",
                       str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["streak"] == 3 and data["target_nights"] == 3
    assert data["achieved"] is True
    assert data["label"] == "连续值守：3/3 夜"
    assert "--nights 3 --json" in data["aggregate_command"]
    assert "verify_streak.py" in data["aggregate_command"]
    achieved_hints = [h for h in data["hints"] if h.startswith("达标提示")]
    assert len(achieved_hints) == 1
    assert "分钟级汇总短卡" in achieved_hints[0]
    assert "不自动发卡" in achieved_hints[0]
    human = run_observe("--reports", str(reports), "--data-root",
                        str(tmp_path))
    assert "达标提示" in human.stdout
    assert "verify_streak.py" in human.stdout


# -- 4) 不误判合成夜（目录名 / 产物标记 / status 虚高） ----------------------

def test_observe_synthetic_nights_not_counted(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    make_night(reports, "2026-12-17")
    make_night(reports, "2026-12-18")
    # 合成夜 1：目录名带 synthetic 标记
    make_night(reports, "2026-12-19", suffix="-synthetic")
    # 合成夜 2：产物带 synthetic=true 标记
    make_night(reports, "2026-12-20", synthetic_flag=True)
    # 反证：即使 streak_status.json 被写虚高成 4 夜，观察也必须按真实产物纠正
    make_status(tmp_path, streak=4, target_nights=3, achieved=True, ok=True,
                excluded_synthetic=[])
    proc = run_observe("--reports", str(reports), "--data-root",
                       str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["streak"] == 2          # 只算 12-17 / 12-18 两夜真产物
    assert data["achieved"] is False
    assert data["label"] == "连续值守：2/3 夜"
    excluded = {x["dir"]: x["reason"]
                for x in data["excluded_synthetic"]}
    assert set(excluded) == {"night-2026-12-19-synthetic", "night-2026-12-20"}
    assert "dir_name:synthetic" in excluded["night-2026-12-19-synthetic"]
    assert "verify_nogateway.json:synthetic" in excluded["night-2026-12-20"]
    assert data["nights"][2]["synthetic"] is True
    assert data["nights"][2]["qualifies"] is False
    assert any("合成夜不计入" in h for h in data["hints"])
    assert any("以真实产物" in w for w in data["warnings"])
    human = run_observe("--reports", str(reports), "--data-root",
                        str(tmp_path))
    assert "[合成-剔除] night-2026-12-19-synthetic" in human.stdout
    assert "连续值守：2/3 夜" in human.stdout


# -- 5) 读取 streak_status.json；缺失时现算并提示 ---------------------------

def test_observe_reads_status_and_falls_back(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    make_night(reports, "2026-12-17")
    make_night(reports, "2026-12-18")
    make_status(tmp_path, streak=2, target_nights=3, achieved=False,
                misdecompose_rate=0.004, idempotency={"ok": True},
                missing_dates=[])
    proc = run_observe("--reports", str(reports), "--data-root",
                       str(tmp_path), "--json")
    data = json.loads(proc.stdout)
    assert data["source"] == "streak_status.json"
    assert data["status_path"].endswith("streak_status.json")
    assert data["misdecompose_rate"] == 0.004
    assert data["idempotency_ok"] is True
    assert data["streak"] == 2 and data["achieved"] is False

    # 删掉 status 文件 → 按真实 night-* 现算并提示需补跑 check_streak.py
    (tmp_path / "streak_status.json").unlink()
    proc2 = run_observe("--reports", str(reports), "--data-root",
                        str(tmp_path), "--json")
    data2 = json.loads(proc2.stdout)
    assert data2["source"].startswith("computed")
    assert data2["streak"] == 2
    assert data2["misdecompose_rate"] is None
    assert any("streak_status.json" in w for w in data2["warnings"])
    assert any("未达目标" in h for h in data2["hints"])


# -- 6) 静态契约：只读观察，不写文件/不发卡 ---------------------------------

def test_ps1_static_contract_read_only():
    text = PS1.read_text(encoding="utf-8")
    for needle in ("param(", "$ReportsDir", "$DataRoot", "$Nights", "$Json",
                   "BEACON_PYTHON", "python", "# OBSERVE_PY_BEGIN",
                   "# OBSERVE_PY_END", "streak_status.json",
                   "check_streak.py", "verify_streak.py"):
        assert needle in text, f"observe_streak.ps1 缺少 {needle}"
    # 只读：不得出现写文件 / 改状态 / 发卡 / 调用 hive 的命令
    forbidden = (
        r"hive\.py", r"\bhive\b.*\btask\b", r"Set-Content", r"Out-File",
        r"Add-Content", r"New-Item", r"Remove-Item", r"Set-Item",
        r"write_text", r"write_bytes", r"json\.dump\(", r"open\([^)]*['\"]w",
        r"Invoke-RestMethod", r"curl\b",
    )
    for pattern in forbidden:
        assert not re.search(pattern, text, re.I), \
            f"只读观察脚本不应包含写操作/发卡：{pattern}"


# -- 7) runbook 有跨日夜观察 SOP --------------------------------------------

def test_runbook_has_observe_sop():
    text = RUNBOOK.read_text(encoding="utf-8")
    for needle in ("跨日夜观察 SOP", "observe_streak.ps1",
                   "连续值守：X/N 夜", "分钟级", "不自动发卡",
                   "verify_streak.py", "streak_status.json"):
        assert needle in text, f"runbook 缺少 SOP 要素：{needle}"