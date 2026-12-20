# -*- coding: utf-8 -*-
"""T-1021 · 连续值守稳定性验收（scripts/verify_streak.py）测试。

合成 3 夜 fixture 覆盖：连续达标、误拆率阈值、幂等反证（重复 memory_id /
重复 card_id / 同日重跑）、夜数不足、CLI 退出码。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_streak():
    path = ROOT / "scripts" / "verify_streak.py"
    spec = importlib.util.spec_from_file_location("verify_streak", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


streak = _load_streak()


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _drafts(prefix: str, count: int) -> list[dict]:
    return [{"draft_id": f"{prefix}{i:03d}"} for i in range(1, count + 1)]


def make_night(root: Path, date: str, *, suffix: str = "",
               verify_ok: bool = True, zero_human: bool = True,
               zero_gateway: bool = True, done: int = 5,
               auto: int = 8, escalated: int = 0, healed: int = 0,
               memory_ids: list[str] | None = None,
               published: dict | None = None) -> Path:
    night = root / f"night-{date}{suffix}"
    _write_json(night / "verify_nogateway.json", {
        "ok": verify_ok,
        "zero_human": {"ok": zero_human},
        "nogateway": {"ok": zero_gateway},
        "claimed": 5, "done": done, "failed": 0,
        "reasons": [] if verify_ok else ["p0:done_below_min"],
    })
    _write_json(night / "run_night.json", {
        "ok": verify_ok, "gateway_used": [] if zero_gateway else ["gw-1"],
        "stats": {"claimed": 5, "done": done, "failed": 0},
        "runs": [{"approve": {
            "auto_published": _drafts("D-", auto),
            "escalated": _drafts("E-", escalated),
            "healed": _drafts("H-", healed),
        }}],
    })
    mem = memory_ids if memory_ids is not None else [
        f"mem-{date}-{i}" for i in range(1, done + 1)]
    _write_json(night / "lightmem_records.json", {
        "memories": [{"card_id": f"T-{date}-{i}", "memory_id": mid,
                      "visibility": "tenant"}
                     for i, mid in enumerate(mem, 1)]})
    pub = published if published is not None else {
        f"D-{i:03d}": {"card_id": f"T-{date}-{i}"}
        for i in range(1, done + 1)}
    _write_json(night / "orchestrator_state.json", {"published": pub})
    return night


def three_nights(root: Path, **kwargs) -> None:
    make_night(root, "2026-12-15", **kwargs)
    make_night(root, "2026-12-16", **kwargs)
    make_night(root, "2026-12-17", **kwargs)


def test_three_qualifying_nights_pass(tmp_path):
    three_nights(tmp_path)
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["ok"] is True, result["reasons"]
    assert result["streak"] == 3
    assert result["misdecompose"]["rate"] == 0.0
    assert result["idempotency"]["ok"] is True


def test_rate_threshold_is_strict(tmp_path):
    # 2 healed / (38 auto + 2 healed) = 5.0% → 不满足「<5%」
    make_night(tmp_path, "2026-12-15", auto=38, healed=2)
    make_night(tmp_path, "2026-12-16", auto=0)
    make_night(tmp_path, "2026-12-17", auto=0)
    bad = streak.verify_streak(tmp_path, nights=3)
    assert bad["misdecompose"]["rate"] == 0.05
    assert bad["ok"] is False
    assert any("misdecompose_rate_over_threshold" in r for r in bad["reasons"])

    # 1 healed / 40 = 2.5% → 通过
    other = tmp_path / "ok"
    make_night(other, "2026-12-15", auto=39, healed=1)
    make_night(other, "2026-12-16", auto=0)
    make_night(other, "2026-12-17", auto=0)
    good = streak.verify_streak(other, nights=3)
    assert good["misdecompose"]["rate"] == 0.025
    assert good["ok"] is True, good["reasons"]


def test_duplicate_memory_id_is_red(tmp_path):
    three_nights(tmp_path)
    make_night(tmp_path, "2026-12-17", suffix="-rerun",
               memory_ids=["mem-2026-12-17-1", "mem-2026-12-17-1",
                           "mem-2026-12-17-3", "mem-2026-12-17-4",
                           "mem-2026-12-17-5"])
    result = streak.verify_streak(tmp_path, nights=4)
    assert result["idempotency"]["ok"] is False
    assert any("duplicate_memory_id" in r for r in result["reasons"])
    assert result["ok"] is False


def test_repeat_same_night_duplicates_across_dirs(tmp_path):
    make_night(tmp_path, "2026-12-15")
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    make_night(tmp_path, "2026-12-17", suffix="-rerun")
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["idempotency"]["ok"] is False
    assert any("repeat_night_memory_duplicate" in r
               for r in result["reasons"])


def test_duplicate_card_id_in_state_is_red(tmp_path):
    published = {
        "D-001": {"card_id": "T-same"},
        "D-002": {"card_id": "T-same"},
    }
    make_night(tmp_path, "2026-12-15", published=published)
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["idempotency"]["ok"] is False
    assert any("duplicate_card_id" in r for r in result["reasons"])


def test_non_qualifying_night_breaks_streak(tmp_path):
    make_night(tmp_path, "2026-12-15")
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17", verify_ok=False)
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["streak"] == 0
    assert result["ok"] is False
    assert any("night_not_qualified" in r for r in result["reasons"])


def test_zero_gateway_false_breaks_qualification(tmp_path):
    three_nights(tmp_path)
    make_night(tmp_path, "2026-12-17", suffix="-gw", zero_gateway=False)
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["ok"] is False


def test_not_enough_nights(tmp_path):
    make_night(tmp_path, "2026-12-16")
    make_night(tmp_path, "2026-12-17")
    result = streak.verify_streak(tmp_path, nights=3)
    assert result["ok"] is False
    assert any("not_enough_nights" in r for r in result["reasons"])


def test_cli_exit_codes(tmp_path, capsys):
    three_nights(tmp_path)
    assert streak.main([str(tmp_path), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["streak"] == 3

    make_night(tmp_path, "2026-12-18", verify_ok=False)
    assert streak.main([str(tmp_path), "--nights", "3"]) == 1

    assert streak.main([str(tmp_path / "missing")]) == 2


def test_cli_rejects_over_threshold(tmp_path):
    make_night(tmp_path, "2026-12-15", auto=38, healed=2)
    make_night(tmp_path, "2026-12-16", auto=0)
    make_night(tmp_path, "2026-12-17", auto=0)
    assert streak.main([str(tmp_path), "--json"]) == 1
