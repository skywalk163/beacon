# -*- coding: utf-8 -*-
"""T-1165 BEACON_DATA_ROOT 隔离：CLI 相对路径基准根认 env，不再写回仓库 goals/。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = {"goals_dir": "goals", "drafts_dir": "drafts",
       "log_file": "beacon.log"}


def _goal_names(goals_dir: Path) -> list[str]:
    return sorted(p.name for p in goals_dir.glob("G-*.md"))


def _repo_goals_snapshot() -> list[str]:
    return _goal_names(ROOT / "goals")


def test_cli_add_respects_data_root(tmp_path):
    """子进程 BEACON_DATA_ROOT=tmp_path：目标写进 tmp_path，仓库 goals/ 不变。"""
    (tmp_path / "goals").mkdir()
    (tmp_path / "drafts").mkdir()
    before = _repo_goals_snapshot()
    env = os.environ.copy()
    env.update({"PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",
                "BEACON_DATA_ROOT": str(tmp_path)})
    cp = subprocess.run(
        [sys.executable, "-m", "beacon.cli", "add", "数据根隔离目标",
         "--priority", "P1"],
        cwd=tmp_path, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60)
    assert cp.returncode == 0, cp.stderr
    new_goals = _goal_names(tmp_path / "goals")
    assert any("数据根隔离目标" in name for name in new_goals), new_goals
    assert _repo_goals_snapshot() == before


def test_resolve_paths_uses_data_root_env(tmp_path, monkeypatch):
    """_resolve_paths：BEACON_DATA_ROOT 非空时作为相对路径基准根。"""
    sys.path.insert(0, str(ROOT))
    from beacon import cli  # noqa: E402
    monkeypatch.setenv("BEACON_DATA_ROOT", str(tmp_path))
    paths = cli._resolve_paths(CFG)
    assert paths["goals_dir"] == tmp_path / "goals"
    assert paths["drafts_dir"] == tmp_path / "drafts"
    assert paths["log_file"] == tmp_path / "beacon.log"


def test_resolve_paths_defaults_to_repo_root(monkeypatch):
    """不设 BEACON_DATA_ROOT 时解析回仓库根（只做单测，不写仓库）。"""
    sys.path.insert(0, str(ROOT))
    from beacon import cli  # noqa: E402
    monkeypatch.delenv("BEACON_DATA_ROOT", raising=False)
    paths = cli._resolve_paths(CFG)
    assert paths["goals_dir"] == ROOT / "goals"
    assert paths["drafts_dir"] == ROOT / "drafts"
    assert paths["log_file"] == ROOT / "beacon.log"


def test_resolve_paths_absolute_config_unchanged(tmp_path, monkeypatch):
    """config 里绝对路径不受 BEACON_DATA_ROOT 影响。"""
    sys.path.insert(0, str(ROOT))
    from beacon import cli  # noqa: E402
    monkeypatch.setenv("BEACON_DATA_ROOT", str(tmp_path / "data"))
    abs_goals = tmp_path / "abs-goals"
    cfg = {"goals_dir": str(abs_goals), "drafts_dir": "drafts",
           "log_file": str(tmp_path / "abs.log")}
    paths = cli._resolve_paths(cfg)
    assert paths["goals_dir"] == abs_goals
    assert paths["drafts_dir"] == tmp_path / "data" / "drafts"
    assert paths["log_file"] == tmp_path / "abs.log"


def test_operational_audit_cli_test_leaves_repo_goals_clean():
    """回归：运营验收的真实 CLI 用例不再往仓库 goals/ 写残留。"""
    before = _repo_goals_snapshot()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    cp = subprocess.run(
        [sys.executable, "-m", "pytest", "-q",
         "tests/test_operational_audit.py::test_real_cli_add_status_drafts"],
        cwd=ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    after = _repo_goals_snapshot()
    assert after == before
    assert [n for n in after if not n.startswith("G-0001")] == []