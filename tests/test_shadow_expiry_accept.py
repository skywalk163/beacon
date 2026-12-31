# -*- coding: utf-8 -*-
"""T-1794 验收：scripts/shadow_expiry_accept.py（影子期到期验收三态，只读）。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "shadow_expiry_accept.py"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import shadow_expiry_accept as sea  # noqa: E402

BUDGET_YAML = """version: 1
enforce: {enforce}
unit: tokens
alert_threshold: 0.8
over_limit_ratio: 1.0
level: warning
shadow_log: reports/budget_shadow.jsonl
limits:
  goal:
    default: 200000
  team:
    default: 500000
  agent:
    default: 300000
"""

REAL_GATEWAY = "llm_url: http://127.0.0.1:8326/v1\nllm_model: real-model\n"
MOCK_GATEWAY = "llm_url: http://127.0.0.1:18099/v1\nllm_model: mock-chat\n"
BASE = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
AS_OF_AFTER_EXPIRY = "2027-01-03T00:00:00+08:00"
AS_OF_BEFORE_EXPIRY = "2026-12-31T00:00:00+08:00"


def _make_root(tmp_path: Path, *, enforce: bool = False,
               gateway: str = REAL_GATEWAY, name: str = "data") -> Path:
    root = tmp_path / name
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "reports").mkdir(parents=True, exist_ok=True)
    (root / "config" / "budget.yaml").write_text(
        BUDGET_YAML.format(enforce="true" if enforce else "false"), encoding="utf-8")
    (root / "beacon.yaml").write_text(gateway, encoding="utf-8")
    return root


def _ts(hours: float) -> str:
    return (BASE + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _night(i: int) -> str:
    return (BASE + timedelta(days=i)).date().isoformat()


def _write_budget(root: Path, rows: list[dict]) -> None:
    (root / "reports" / "budget_shadow.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _write_knowledge(root: Path, rows: list[dict]) -> None:
    (root / "reports" / "knowledge_inject_shadow.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _budget_rows(nights: int = 15, *, mock: bool = False) -> list[dict]:
    rows = []
    for i in range(nights):
        row = {"ts": _ts(i * 24), "kind": "budget_meter", "night": _night(i),
               "goal": "g", "team": "t", "agent": "a", "tokens_delta": 100,
               "over_limit": False, "action": "ok", "warning_dimensions": [],
               "tripped": False}
        if mock:
            row["mock"] = True
        rows.append(row)
    return rows


def _knowledge_rows(nights: int = 15, rate=0.01, *, mock: bool = False) -> list[dict]:
    rows = []
    for i in range(nights):
        row = {"ts": _ts(i * 24 + 1), "night": _night(i), "mode": "on", "applied": True,
               "candidates": [{"id": f"k{i}"}], "misdecompose_rate": rate}
        if mock:
            row["mock"] = True
        rows.append(row)
    return rows


def _complete_root(tmp_path: Path, *, enforce: bool = False,
                   gateway: str = REAL_GATEWAY, name: str = "data",
                   budget_nights: int = 15, knowledge_nights: int = 15,
                   rate=0.01, budget_mock: bool = False,
                   knowledge_mock: bool = False) -> Path:
    root = _make_root(tmp_path, enforce=enforce, gateway=gateway, name=name)
    _write_budget(root, _budget_rows(budget_nights, mock=budget_mock))
    _write_knowledge(root, _knowledge_rows(knowledge_nights, rate=rate, mock=knowledge_mock))
    return root


def _clean_env() -> dict:
    env = os.environ.copy()
    for key in ("KNOWLEDGE_INJECT_ENABLED", "BEACON_KNOWLEDGE_INJECT_ENABLED",
                "BEACON_LLM_URL", "BEACON_LLM_MODEL"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=_clean_env())


def _json(p: subprocess.CompletedProcess) -> dict:
    assert p.stdout.strip(), p.stdout + p.stderr
    return json.loads(p.stdout)


def _snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_promote_when_all_criteria_met(tmp_path: Path):
    root = _complete_root(tmp_path)
    snap = _snapshot(root)
    p = _run("--root", str(root), "--as-of", AS_OF_AFTER_EXPIRY, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    assert d["schema"] == "beacon.shadow_expiry_accept.v1"
    assert d["read_only"] is True and d["auto_switch_change"] is False
    assert d["human_approval_required"] is True
    assert d["expiry_dates"] == {"budget": "2027-01-01", "knowledge_inject": "2027-01-02"}
    assert d["overall"]["any_promote"] is True
    b = d["items"]["budget"]
    k = d["items"]["knowledge_inject"]
    assert b["state"] == "promote" and b["gaps"] == []
    assert k["state"] == "promote" and k["gaps"] == []
    for item in (b, k):
        ev = item["evidence"]
        assert ev["due"] is True
        assert ev["shadow_hours"] >= 336.0
        assert ev["consecutive_nights"] >= 14
        assert ev["mock_flag"] is False
        assert ev["gateway_mock"] is False and ev["gateway_restored"] is True
        assert ev["log_exists"] is True and ev["real_entries"] > 0
        assert "current_switch" in ev and "expiry_date" in ev
    assert b["evidence"]["current_switch"]["key"] == "budget.enforce"
    assert b["evidence"]["current_switch"]["value"] is False
    assert k["evidence"]["current_switch"]["key"] == "KNOWLEDGE_INJECT_ENABLED"
    assert k["evidence"]["misdecompose_rate"] < 0.05
    assert k["evidence"]["candidate_refs"] > 0
    assert _snapshot(root) == snap  # 只读：配置与日志零改动、无新文件


def test_continue_shadow_when_hours_or_nights_short_lists_gaps(tmp_path: Path):
    # 10 夜（10 天 = 216h / 连续 10 夜），均未达标
    root = _complete_root(tmp_path, budget_nights=10, knowledge_nights=10)
    p = _run("--root", str(root), "--as-of", AS_OF_AFTER_EXPIRY, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    for key in ("budget", "knowledge_inject"):
        item = d["items"][key]
        assert item["state"] == "continue_shadow"
        codes = item["gap_codes"]
        assert "hours_short" in codes, codes
        assert "nights_short" in codes, codes
        hours_gap = [g for g in item["gaps"] if g["code"] == "hours_short"][0]
        assert "还差" in hours_gap["detail"] and hours_gap["missing"] > 0
        nights_gap = [g for g in item["gaps"] if g["code"] == "nights_short"][0]
        assert "还差" in nights_gap["detail"] and nights_gap["missing"] > 0
        assert item["evidence"]["shadow_hours"] < 336.0
        assert item["evidence"]["consecutive_nights"] < 14
    assert d["overall"]["any_promote"] is False
    assert d["overall"]["code"] == "continue_shadow"


def test_continue_shadow_when_not_due_lists_not_due(tmp_path: Path):
    root = _complete_root(tmp_path)
    p = _run("--root", str(root), "--as-of", AS_OF_BEFORE_EXPIRY, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    for key in ("budget", "knowledge_inject"):
        item = d["items"][key]
        assert item["state"] == "continue_shadow"
        assert item["evidence"]["due"] is False
        assert "not_due" in item["gap_codes"]
        ng = [g for g in item["gaps"] if g["code"] == "not_due"][0]
        assert item["evidence"]["expiry_date"] in ng["detail"]


@pytest.mark.parametrize("mode", ["missing", "empty", "mock_only"])
def test_insufficient_data_when_log_missing_or_empty(tmp_path: Path, mode: str):
    root = _make_root(tmp_path)
    if mode == "empty":
        _write_budget(root, [])
        _write_knowledge(root, [])
    elif mode == "mock_only":
        _write_budget(root, _budget_rows(15, mock=True))
        _write_knowledge(root, _knowledge_rows(15, mock=True))
    p = _run("--root", str(root), "--as-of", AS_OF_AFTER_EXPIRY, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    for key in ("budget", "knowledge_inject"):
        item = d["items"][key]
        assert item["state"] == "insufficient_data", item
        assert item["gap_codes"], item["gaps"]
        assert item["evidence"]["real_entries"] == 0
        assert any(c in item["gap_codes"] for c in (
            "budget_shadow_log_missing", "budget_shadow_log_empty", "budget_shadow_log_mock_only",
            "knowledge_shadow_log_missing", "knowledge_shadow_log_empty",
            "knowledge_shadow_log_mock_only")), item["gap_codes"]
    assert d["overall"]["code"] == "insufficient_data"
    assert d["overall"]["any_promote"] is False


def test_mock_gateway_pollution_blocks_promote(tmp_path: Path):
    root = _complete_root(tmp_path, gateway=MOCK_GATEWAY)
    p = _run("--root", str(root), "--as-of", AS_OF_AFTER_EXPIRY, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    for key in ("budget", "knowledge_inject"):
        item = d["items"][key]
        assert item["state"] == "continue_shadow"
        assert item["state"] != "promote"
        assert item["evidence"]["mock_flag"] is True
        assert item["evidence"]["gateway_mock"] is True
        assert "gateway_mock" in item["gap_codes"]
    assert d["overall"]["any_promote"] is False


def test_mock_rows_in_log_block_promote(tmp_path: Path):
    # 真实数据达标 + 日志中混入 1 条 mock 记录：有真实数据但存在 mock 污染 → 不得 promote
    root = _make_root(tmp_path)
    budget_rows = _budget_rows(15) + _budget_rows(1, mock=True)
    knowledge_rows = _knowledge_rows(15) + _knowledge_rows(1, mock=True)
    _write_budget(root, budget_rows)
    _write_knowledge(root, knowledge_rows)
    p = _run("--root", str(root), "--as-of", AS_OF_AFTER_EXPIRY, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    for key in ("budget", "knowledge_inject"):
        item = d["items"][key]
        assert item["state"] == "continue_shadow"
        assert item["evidence"]["mock_flag"] is True
        assert item["evidence"]["mock_entries"] > 0
        assert "item_mock_rows" in item["gap_codes"]
    assert d["overall"]["any_promote"] is False


def test_misdecompose_over_threshold_blocks_promote(tmp_path: Path):
    rows = _knowledge_rows(15, rate=0.01)
    rows[-1]["misdecompose_rate"] = 0.06  # 超 5% 阈值
    root = _make_root(tmp_path)
    _write_budget(root, _budget_rows(15))
    _write_knowledge(root, rows)
    p = _run("--root", str(root), "--as-of", AS_OF_AFTER_EXPIRY, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    k = d["items"]["knowledge_inject"]
    assert k["state"] == "continue_shadow"
    assert k["state"] != "promote"
    assert "misdecompose_over_threshold" in k["gap_codes"]
    assert k["evidence"]["misdecompose_ok"] is False
    assert k["evidence"]["misdecompose_rate"] >= 0.05
    # 预算侧不受知识误拆率影响，仍可 promote
    assert d["items"]["budget"]["state"] == "promote"


def test_misdecompose_missing_samples_blocks_knowledge_promote(tmp_path: Path):
    rows = _knowledge_rows(15, rate=0.01)
    for r in rows:
        r["misdecompose_rate"] = None
    root = _make_root(tmp_path)
    _write_budget(root, _budget_rows(15))
    _write_knowledge(root, rows)
    p = _run("--root", str(root), "--as-of", AS_OF_AFTER_EXPIRY, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    k = d["items"]["knowledge_inject"]
    assert k["state"] == "continue_shadow"
    assert "misdecompose_no_samples" in k["gap_codes"]
    assert k["evidence"]["misdecompose_samples"] == 0


def test_switch_already_on_not_promoted(tmp_path: Path):
    root = _complete_root(tmp_path, enforce=True)
    p = _run("--root", str(root), "--as-of", AS_OF_AFTER_EXPIRY, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    b = d["items"]["budget"]
    assert b["state"] == "continue_shadow"
    assert b["evidence"]["current_switch"]["in_shadow"] is False
    assert "switch_not_shadow" in b["gap_codes"]


def test_text_output_and_invalid_as_of_exit2(tmp_path: Path):
    root = _complete_root(tmp_path)
    p = _run("--root", str(root), "--as-of", AS_OF_AFTER_EXPIRY)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "影子期到期验收" in p.stdout
    assert "promote" in p.stdout and "预算" in p.stdout and "知识注入" in p.stdout
    assert "只读" in p.stdout
    bad = _run("--root", str(root), "--as-of", "not-a-date", "--json")
    assert bad.returncode == 2


def test_script_is_read_only_no_write_calls():
    src = SCRIPT.read_text(encoding="utf-8")
    for forbidden in ("write_text", "write_bytes", "open(", "json.dump(", "os.environ["):
        assert forbidden not in src, forbidden
    assert "sys.dont_write_bytecode = True" in src
    assert "auto_switch_change\": False" in src


def test_real_repo_two_as_of_outputs_are_not_promoted():
    """本仓真实数据实跑：2027-01-01 / 2027-01-02 两时刻均不得判 promote。"""
    for as_of in ("2027-01-01T00:00:00+08:00", "2027-01-02T00:00:00+08:00"):
        p = _run("--as-of", as_of, "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        d = _json(p)
        assert d["read_only"] is True and d["auto_switch_change"] is False
        assert d["overall"]["any_promote"] is False, d
        assert d["items"]["budget"]["state"] == "insufficient_data"
        assert d["items"]["knowledge_inject"]["state"] == "continue_shadow"
        # 真实知识注入证据：85.09h / 4 夜 / 0 误拆样本 / 网关 mock
        k = d["items"]["knowledge_inject"]
        assert k["evidence"]["shadow_hours"] < 336.0
        assert k["evidence"]["consecutive_nights"] < 14
        assert "hours_short" in k["gap_codes"]
        assert "misdecompose_no_samples" in k["gap_codes"]
        assert k["evidence"]["mock_flag"] is True
    # 1-01 时知识注入未到期；1-02 时到期日已到但仍续影子
    d1 = _json(_run("--as-of", "2027-01-01T00:00:00+08:00", "--json"))
    d2 = _json(_run("--as-of", "2027-01-02T00:00:00+08:00", "--json"))
    assert d1["items"]["knowledge_inject"]["evidence"]["due"] is False
    assert "not_due" in d1["items"]["knowledge_inject"]["gap_codes"]
    assert d2["items"]["knowledge_inject"]["evidence"]["due"] is True
    assert "not_due" not in d2["items"]["knowledge_inject"]["gap_codes"]
