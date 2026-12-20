# -*- coding: utf-8 -*-
"""T-1048 · 连续 3 夜值守 + 断网恢复演练验收测试（scripts/verify_streak.py）。

这些用例**真实调用** `scripts/verify_streak.py`（import + 子进程两种入口），
喂给它的产物目录按 `scripts/run_night.sh` 的真实落盘布局构造
（preflight.json / run_night.json / verify_nogateway.json / lightmem_records.json
/ orchestrator_state.json / service_requests.jsonl / daily.md / alerts.jsonl），
**不连任何真服务**，也不生成假的 `reports/night-*` 提交进仓库。

覆盖四组判据：
1. 连续达标夜：日历必须连续（缺一天即断链），三夜全绿才 rc=0；
2. 误拆率：`healed / (auto_published + escalated + healed)` 严格 <5%；
3. 幂等：memory_id / card_id 重复、同日重跑交集都要判红；
4. 断网演练夜：preflight 红 + 0 发卡 + 0 沉淀 + 告警真发且脱敏，
   演练夜不计入连续达标但次日必须达标（恢复验证）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "verify_streak.py"


def _load_streak():
    spec = importlib.util.spec_from_file_location("verify_streak_live", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


streak = _load_streak()


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def _drafts(prefix: str, count: int) -> list[dict]:
    return [{"draft_id": f"{prefix}{i:03d}"} for i in range(1, count + 1)]


def make_night(root: Path, date: str, *, suffix: str = "",
               preflight_ok: bool = True, verify_ok: bool = True,
               zero_human: bool = True, zero_gateway: bool = True,
               done: int = 5, auto: int = 8, escalated: int = 0,
               healed: int = 0, published: int | None = None,
               memories: int | None = None,
               alerts: list[dict] | None = None,
               alert_raw: str = "") -> Path:
    """按 run_night.sh 的真实产物布局造一夜（默认是达标夜）。"""
    night = root / f"night-{date}{suffix}"
    published = done if published is None else published
    memories = done if memories is None else memories

    _write_json(night / "preflight.json", {
        "ok": preflight_ok,
        "checks": [
            {"name": "hive", "ok": True, "status": "200"},
            {"name": "lightmem", "ok": True, "status": "200"},
            {"name": "llm_gateway", "ok": preflight_ok, "status": "200"},
        ],
        "reasons": [] if preflight_ok else ["llm_gateway 不可达"],
    })
    _write_json(night / "credentials.json", {
        "BEACON_LIGHTMEM_TOKEN": {"present": True, "source": "env", "length": 38},
        "BEACON_HARNESS_TOKEN": {"present": False, "source": "", "length": 0},
    })
    _write_json(night / "run_night.json", {
        "ok": verify_ok,
        "gateway_used": [] if zero_gateway else ["gw-compat-1"],
        "stats": {"claimed": 5, "done": done, "failed": 0},
        "runs": [{"approve": {
            "auto_published": _drafts("D-", auto),
            "escalated": _drafts("E-", escalated),
            "healed": _drafts("H-", healed),
        }}],
    })
    _write_json(night / "verify_nogateway.json", {
        "ok": verify_ok,
        "zero_human": {"ok": zero_human},
        "nogateway": {"ok": zero_gateway},
        "claimed": 5, "done": done, "failed": 0,
        "reasons": [] if verify_ok else ["p0:done_below_min"],
        "request_trace": {"entries": 6, "harness_requests": 0,
                          "lightmem_requests": 5, "llm_gateway_requests": 1,
                          "llm_gateway_legal": 1},
    })
    _write_json(night / "lightmem_records.json", {
        "memories": [{"card_id": f"T-{date}-{i}", "memory_id": f"mem-{date}-{i}",
                      "visibility": "tenant"}
                     for i in range(1, memories + 1)]})
    _write_json(night / "orchestrator_state.json", {
        "published": {f"D-{i:03d}": {"card_id": f"T-{date}-{i}"}
                      for i in range(1, published + 1)}})
    _write_json(night / "hive_cards.json", {
        "cards": [{"card_id": f"T-{date}-{i}", "state": "done"}
                  for i in range(1, published + 1)]})
    (night / "service_requests.jsonl").write_text(
        json.dumps({"service": "lightmem",
                    "url": "http://192.168.0.88:18443/memories",
                    "status": 200}, ensure_ascii=False) + "\n",
        encoding="utf-8")
    (night / "daily.md").write_text(
        f"# 晨间日报 · 灯台值守\n\n昨夜灯台值守：领 5 卡、完 {done} 张、失败 0 张\n",
        encoding="utf-8")
    (night / "run_night.log").write_text(
        f"[run_night] code=/repo data=/data report={night}\n"
        f"[run_night] preflight {'通过' if preflight_ok else '未通过'}\n",
        encoding="utf-8")

    alert_lines = list(alerts or [])
    if alert_raw:
        (night.parent / "alerts.jsonl").write_text(alert_raw, encoding="utf-8")
    elif alert_lines:
        (night.parent / "alerts.jsonl").write_text(
            "\n".join(json.dumps(a, ensure_ascii=False) for a in alert_lines) + "\n",
            encoding="utf-8")
    return night


def make_drill_night(root: Path, date: str, *, suffix: str = "-drill",
                     alert: dict | None = None, alert_raw: str = "",
                     published: int = 0, memories: int = 0,
                     preflight_ok: bool = False,
                     auto: int = 0, healed: int = 0) -> Path:
    """断网演练夜：preflight 红、0 发卡、0 沉淀、告警脱敏落盘。"""
    alert = alert if alert is not None else {
        "ts": "2026-12-19T00:00:05Z",
        "kind": "alert",
        "level": "error",
        "title": "beacon preflight 未通过，夜跑未启动",
        "message": "preflight rc=1；详见 /data/reports/night-2026-12-19-drill/preflight.json",
        "details": {},
        "idempotency_key": "drill-key",
    }
    night = make_night(root, date, suffix=suffix, preflight_ok=preflight_ok,
                       verify_ok=False, done=0, auto=auto, healed=healed,
                       published=published, memories=memories,
                       alerts=[alert] if alert else [], alert_raw=alert_raw)
    return night


def three_nights(root: Path, **kwargs) -> None:
    for date in ("2026-12-16", "2026-12-17", "2026-12-18"):
        make_night(root, date, **kwargs)


# ---------------------------------------------------------------------------
# 1) 连续达标夜（真实布局）
# ---------------------------------------------------------------------------

def test_three_consecutive_nights_pass_with_real_layout(tmp_path):
    three_nights(tmp_path)
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["ok"] is True, result["reasons"]
    assert result["streak"] == 3
    assert result["streak_dates"] == ["2026-12-16", "2026-12-17", "2026-12-18"]
    assert result["misdecompose"]["rate"] == 0.0
    assert result["idempotency"]["ok"] is True
    assert result["drill"]["ok"] is True and result["drill"]["dates"] == []
    # 每夜的真产物字段都要被读到
    night = result["nights"][-1]
    assert night["preflight_ok"] is True
    assert night["published"] == 5 and night["memories"] == 5


def test_calendar_gap_breaks_streak(tmp_path):
    """15/16/18 三夜都绿也不是「连续 3 夜」——缺 17 日即断链。"""
    for date in ("2026-12-15", "2026-12-16", "2026-12-18"):
        make_night(tmp_path, date)
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["ok"] is False
    assert result["streak"] == 1
    assert any("night_dates_not_consecutive" in r for r in result["reasons"])
    assert any("streak_below_required" in r for r in result["reasons"])


def test_latest_night_missing_breaks_streak(tmp_path):
    """只有 15/16/17，而 18 日产物缺失：从最新一夜往回走仍算 3 夜连续。"""
    for date in ("2026-12-15", "2026-12-16", "2026-12-17"):
        make_night(tmp_path, date)
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["ok"] is True, result["reasons"]
    assert result["streak"] == 3


# ---------------------------------------------------------------------------
# 2) 误拆率口径（严格 <5%）
# ---------------------------------------------------------------------------

def test_misdecompose_rate_must_be_strictly_below_5pct(tmp_path):
    # 2 healed / (38 auto + 2 healed) = 5.0% → 不满足「<5%」
    make_night(tmp_path, "2026-12-16", auto=38, healed=2)
    make_night(tmp_path, "2026-12-17", auto=0)
    make_night(tmp_path, "2026-12-18", auto=0)
    bad = streak.verify_streak(tmp_path, nights=3)
    assert bad["misdecompose"]["rate"] == 0.05
    assert bad["misdecompose"]["healed"] == 2
    assert bad["misdecompose"]["attempted"] == 40
    assert bad["ok"] is False
    assert any("misdecompose_rate_over_threshold" in r for r in bad["reasons"])

    # 1 healed / (39 auto + 1 healed) = 2.5% → 通过
    other = tmp_path / "ok"
    make_night(other, "2026-12-16", auto=39, healed=1)
    make_night(other, "2026-12-17", auto=0)
    make_night(other, "2026-12-18", auto=0)
    good = streak.verify_streak(other, nights=3)
    assert good["misdecompose"]["rate"] == 0.025
    assert good["ok"] is True, good["reasons"]


def test_misdecompose_denominator_counts_escalated(tmp_path):
    """escalated 进分母：9 auto + 1 escalated + 1 healed = 1/11 ≈ 9.1%。"""
    make_night(tmp_path, "2026-12-16", auto=9, escalated=1, healed=1)
    make_night(tmp_path, "2026-12-17", auto=0)
    make_night(tmp_path, "2026-12-18", auto=0)
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["misdecompose"]["attempted"] == 11
    assert result["misdecompose"]["rate"] == 0.0909
    assert result["ok"] is False


# ---------------------------------------------------------------------------
# 3) 幂等（零重复）
# ---------------------------------------------------------------------------

def test_same_night_rerun_duplicate_memory_ids_are_red(tmp_path):
    three_nights(tmp_path)
    rerun = tmp_path / "night-2026-12-18-rerun"
    make_night(tmp_path, "2026-12-18", suffix="-rerun")
    assert rerun.is_dir()
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["idempotency"]["ok"] is False
    assert any("repeat_night_memory_duplicate" in r for r in result["reasons"])


def test_duplicate_card_id_for_two_drafts_is_red(tmp_path):
    night = make_night(tmp_path, "2026-12-16")
    _write_json(night / "orchestrator_state.json", {"published": {
        "D-001": {"card_id": "T-dup"},
        "D-002": {"card_id": "T-dup"},
    }})
    make_night(tmp_path, "2026-12-17")
    make_night(tmp_path, "2026-12-18")
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["idempotency"]["ok"] is False
    assert any("duplicate_card_id" in r for r in result["reasons"])


# ---------------------------------------------------------------------------
# 4) 断网演练夜 + 恢复判定
# ---------------------------------------------------------------------------

def _drill_week(root: Path) -> None:
    """16/17 达标 + 18 断网演练 + 19 恢复达标。"""
    make_night(root, "2026-12-16")
    make_night(root, "2026-12-17")
    make_drill_night(root, "2026-12-18")
    make_night(root, "2026-12-19")


def test_drill_night_and_recovery_pass(tmp_path):
    _drill_week(tmp_path)
    result = streak.verify_streak(tmp_path, nights=3,
                                  drill_dates=["2026-12-18"])
    assert result["ok"] is True, result["reasons"]
    # 演练夜不计数：连续达标夜是 16/17/19
    assert result["streak"] == 3
    assert result["streak_dates"] == ["2026-12-16", "2026-12-17",
                                      "2026-12-19"]
    drill = result["drill"]
    assert drill["ok"] is True
    assert drill["nights"][0]["alerts"] == 1
    assert drill["nights"][0]["published"] == 0
    # 演练夜本身不是达标夜，但不应被记成 night_not_qualified
    assert not any("night_not_qualified:night-2026-12-18" in r
                   for r in result["reasons"])


def test_drill_requires_flag_otherwise_night_is_just_broken(tmp_path):
    """不声明演练夜时，preflight 红的一夜按普通失败夜处理（不许静默放过）。"""
    _drill_week(tmp_path)
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["ok"] is False
    assert any("night_not_qualified:night-2026-12-18-drill" in r
               for r in result["reasons"])


def test_drill_night_without_alert_fails(tmp_path):
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    make_drill_night(tmp_path, "2026-12-18", alert={})
    make_night(tmp_path, "2026-12-19")
    result = streak.verify_streak(tmp_path, nights=3,
                                  drill_dates=["2026-12-18"])
    assert result["drill"]["ok"] is False
    assert any("drill_alert_missing" in r for r in result["reasons"])
    assert result["ok"] is False


def test_drill_night_publishing_cards_is_misdecompose(tmp_path):
    """演练夜必须 0 发卡：发了卡就是误拆，直接判红。"""
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    make_drill_night(tmp_path, "2026-12-18", published=2, memories=2, auto=2)
    make_night(tmp_path, "2026-12-19")
    result = streak.verify_streak(tmp_path, nights=3,
                                  drill_dates=["2026-12-18"])
    reasons = " ".join(result["reasons"])
    assert result["drill"]["ok"] is False
    assert "drill_published_cards" in reasons
    assert "drill_misdecomposed" in reasons


def test_drill_alert_must_be_desensitized(tmp_path):
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    make_drill_night(tmp_path, "2026-12-18", alert={
        "ts": "2026-12-19T00:00:05Z",
        "title": "beacon preflight 未通过，夜跑未启动",
        "message": "llm_gateway 401，Authorization: Bearer "
                   "abcdef0123456789abcdef0123456789",
    })
    make_night(tmp_path, "2026-12-19")
    result = streak.verify_streak(tmp_path, nights=3,
                                  drill_dates=["2026-12-18"])
    assert result["drill"]["ok"] is False
    assert any("drill_alert_not_desensitized" in r for r in result["reasons"])


def test_drill_night_must_be_preflight_red(tmp_path):
    """preflight 绿的一夜不能冒充演练夜（避免用演练口径放过真失败）。"""
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    make_drill_night(tmp_path, "2026-12-18", preflight_ok=True)
    make_night(tmp_path, "2026-12-19")
    result = streak.verify_streak(tmp_path, nights=3,
                                  drill_dates=["2026-12-18"])
    assert any("drill_preflight_not_red" in r for r in result["reasons"])
    assert result["ok"] is False


def test_same_date_production_night_does_not_spoil_drill(tmp_path):
    """同日既有生产夜跑又有演练目录：演练证据成立，不被生产目录拖红。"""
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    make_drill_night(tmp_path, "2026-12-18")
    make_night(tmp_path, "2026-12-18", suffix="-prod")
    make_night(tmp_path, "2026-12-19")
    result = streak.verify_streak(tmp_path, nights=3,
                                  drill_dates=["2026-12-18"])
    assert result["drill"]["ok"] is True, result["reasons"]
    assert result["ok"] is True, result["reasons"]


def test_drill_recovery_night_missing_fails(tmp_path):
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    make_drill_night(tmp_path, "2026-12-18")
    result = streak.verify_streak(tmp_path, nights=2,
                                  drill_dates=["2026-12-18"])
    assert any("drill_recovery_night_missing" in r for r in result["reasons"])
    assert result["ok"] is False


def test_drill_recovery_night_not_qualified_fails(tmp_path):
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    make_drill_night(tmp_path, "2026-12-18")
    make_night(tmp_path, "2026-12-19", verify_ok=False)
    result = streak.verify_streak(tmp_path, nights=2,
                                  drill_dates=["2026-12-18"])
    assert any("drill_recovery_night_not_qualified:2026-12-19" in r
               for r in result["reasons"])


def test_drill_date_without_night_dir_fails(tmp_path):
    three_nights(tmp_path)
    result = streak.verify_streak(tmp_path, nights=3,
                                  drill_dates=["2026-12-20"])
    assert any("drill_night_missing:2026-12-20" in r for r in result["reasons"])
    assert result["ok"] is False


def test_drill_date_format_is_validated(tmp_path):
    with pytest.raises(ValueError):
        streak.verify_streak(tmp_path, nights=3, drill_dates=["2026-13-40"])
    with pytest.raises(SystemExit) as excinfo:
        streak.main([str(tmp_path), "--drill-date", "not-a-date"])
    assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# 5) 真入口（子进程）与「仓库里不许有合成夜跑目录」
# ---------------------------------------------------------------------------

def _run_cli(*args: str) -> subprocess.CompletedProcess:
    """统一 UTF-8 解码 + 强制子进程 UTF-8 输出（Windows GBK 控制台不假红）。"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, timeout=120)


def test_cli_three_nights_exit_zero(tmp_path):
    three_nights(tmp_path)
    proc = _run_cli(str(tmp_path), "--nights", "3", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True and payload["streak"] == 3


def test_cli_drill_week_exit_zero(tmp_path):
    _drill_week(tmp_path)
    proc = _run_cli(str(tmp_path), "--nights", "3",
                    "--drill-date", "2026-12-18", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["drill"]["ok"] is True
    assert payload["drill"]["nights"][0]["date"] == "2026-12-18"


def test_cli_reports_failure_with_exit_one(tmp_path):
    for date in ("2026-12-15", "2026-12-16", "2026-12-18"):
        make_night(tmp_path, date)
    proc = _run_cli(str(tmp_path), "--nights", "3")
    assert proc.returncode == 1
    assert "未通过" in proc.stdout


def test_cli_missing_dir_exit_two(tmp_path):
    proc = _run_cli(str(tmp_path / "nope"))
    assert proc.returncode == 2


_SYNTHETIC_MARKERS = ("synthetic", "fake", "mock", "fixture", "example")


def _night_dir_problem(night: Path) -> str:
    """返回判红原因；空串表示可验证的真产物夜跑目录。"""
    low = night.name.lower()
    if any(marker in low for marker in _SYNTHETIC_MARKERS):
        return "目录名带合成标记"
    verify = night / "verify_nogateway.json"
    if not verify.is_file():
        return "缺少 verify_nogateway.json"
    try:
        data = json.loads(verify.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"verify_nogateway.json 无法解析: {exc}"
    if not isinstance(data, dict) or data.get("ok") is not True:
        return "verify_nogateway.json 的 ok 不是 true"
    if any(data.get(k) is True for k in _SYNTHETIC_MARKERS):
        return "verify 产物带合成标记"
    return ""


def _night_dir_problems(reports: Path) -> dict[str, str]:
    problems: dict[str, str] = {}
    for night in sorted(reports.glob("night-*")):
        if not night.is_dir():
            continue
        problem = _night_dir_problem(night)
        if problem:
            problems[night.name] = problem
    return problems


def test_repo_reports_has_no_committed_fake_night_dirs():
    """仓库内 night 目录必须是可验证的真产物（允许真值机产物，拒绝合成伪造）。"""
    reports = ROOT / "reports"
    if not reports.is_dir():
        pytest.skip("reports/ 不存在")
    problems = _night_dir_problems(reports)
    assert problems == {}, (
        "仓库内的 night 目录必须是可验证的真产物"
        f"（含 verify_nogateway.json 且 ok=true）：{problems}")


def test_night_dir_whitelist_accepts_verified_real_artifact_and_rejects_fake(tmp_path):
    """白名单规则自证：真产物放行；缺 verify / ok=false / 合成标记判红。"""
    real = tmp_path / "night-2026-12-17-nogateway"
    _write_json(real / "verify_nogateway.json", {
        "ok": True, "claimed": 5, "done": 5, "failed": 0,
    })
    assert _night_dir_problem(real) == ""

    missing = tmp_path / "night-2026-12-18"
    missing.mkdir()
    assert "缺少 verify_nogateway.json" in _night_dir_problem(missing)

    failed = tmp_path / "night-2026-12-19"
    _write_json(failed / "verify_nogateway.json", {"ok": False})
    assert "ok 不是 true" in _night_dir_problem(failed)

    synthetic = tmp_path / "night-2026-12-20-synthetic"
    _write_json(synthetic / "verify_nogateway.json", {"ok": True})
    assert "合成标记" in _night_dir_problem(synthetic)

    flagged = tmp_path / "night-2026-12-21"
    _write_json(flagged / "verify_nogateway.json", {
        "ok": True, "synthetic": True,
    })
    assert "合成标记" in _night_dir_problem(flagged)


def test_run_cli_decodes_utf8_under_simulated_gbk_console(monkeypatch):
    """跨平台回归：模拟 Windows GBK 控制台子进程输出 UTF-8 中文。

    反证：若 _run_cli 去掉 encoding='utf-8'（text=True 按 GBK 严格解码），
    此处 raw.decode('gbk') 会抛 UnicodeDecodeError，本用例必红。
    """
    raw = '{"ok": false, "reason": "连续三夜未通过: 中文 JSON"}\n'.encode("utf-8")
    seen: dict = {}
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        # Windows GBK 控制台：未显式指定 encoding 时 text=True 按 GBK 解码
        encoding = kwargs.get("encoding") or (
            "gbk" if kwargs.get("text") else None)
        errors = kwargs.get("errors") or "strict"
        stdout = raw.decode(encoding, errors) if encoding else raw
        return subprocess.CompletedProcess(cmd, 1, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    proc = _run_cli("ignored", "--json")
    monkeypatch.setattr(subprocess, "run", real_run)

    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["reason"] == "连续三夜未通过: 中文 JSON"
    assert seen.get("encoding") == "utf-8"
    assert seen.get("errors") == "replace"
    env = seen.get("env") or {}
    assert env.get("PYTHONUTF8") == "1"
    assert env.get("PYTHONIOENCODING") == "utf-8"


def test_reports_readme_documents_that_night_dirs_stay_out_of_git():
    readme = ROOT / "reports" / "README.md"
    assert readme.is_file()
    text = readme.read_text(encoding="utf-8")
    assert re.search(r"不入库|\.git/info/exclude", text), \
        "reports/README.md 必须说明 night-* 产物目录不入库（避免合成目录冒充真夜跑）"
