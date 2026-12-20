# -*- coding: utf-8 -*-
"""灯台 Beacon · P2-2 恢复演练 tests（mock ZFS 流程 + 只读派生 + 条数一致性）。"""
import importlib.util
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location(
    "beacon_restore", ROOT / "scripts" / "restore.py")
restore = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(restore)

SNAP = "tank/lims@hourly-20261217100000"
TARGET = "tank/lims-restore-20261217"


class _Completed:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _FakeZfs:
    """按命令类型响应的假 zfs runner。"""

    def __init__(self, exists=False, clone_rc=0, readonly="on",
                 destroy_rc=0, timeout_clone=False):
        self.exists = exists
        self.clone_rc = clone_rc
        self.readonly = readonly
        self.destroy_rc = destroy_rc
        self.timeout_clone = timeout_clone
        self.calls = []

    def __call__(self, cmd, timeout=300.0):
        self.calls.append(list(cmd))
        if "list" in cmd:
            return _Completed(0, TARGET, "") if self.exists \
                else _Completed(1, "", "dataset does not exist")
        if "clone" in cmd:
            if self.timeout_clone:
                raise restore.subprocess.TimeoutExpired(cmd, timeout)
            return _Completed(self.clone_rc,
                              "" if self.clone_rc else "cloned",
                              "clone failed" if self.clone_rc else "")
        if "get" in cmd:
            return _Completed(0, self.readonly + "\n", "")
        if "destroy" in cmd:
            return _Completed(self.destroy_rc,
                              "" if self.destroy_rc == 0 else "",
                              "busy" if self.destroy_rc else "")
        return _Completed(0, "", "")


def _make_db(path: Path, count: int):
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, fact TEXT)")
    conn.executemany("INSERT INTO memories (fact) VALUES (?)",
                     [(f"m{i}",) for i in range(count)])
    conn.commit()
    conn.close()
    return path


# -- 快照名校验 -----------------------------------------------------------

def test_parse_snapshot_ok():
    ds, snap = restore.parse_snapshot(SNAP)
    assert ds == "tank/lims"
    assert snap == "hourly-20261217100000"


@pytest.mark.parametrize("bad", ["", "tank/lims", "@hourly-x", "tank/lims@"])
def test_parse_snapshot_invalid(bad):
    with pytest.raises(restore.RestoreError):
        restore.parse_snapshot(bad)


# -- 只读派生恢复成功 -----------------------------------------------------

def test_restore_success_readonly_and_count_matched(tmp_path):
    db = _make_db(tmp_path / "lims.sqlite", 1287)
    zfs = _FakeZfs()
    result = restore.restore(SNAP, TARGET, expected_count=1287,
                             execute=True, db_path=db, runner=zfs)
    assert result["ok"] is True
    assert result["matched"] is True
    assert result["executed"] is True
    assert result["read_only"] is True
    assert result["actual_count"] == 1287
    assert result["expected_count"] == 1287
    # 命令顺序：list（确认不存在）→ clone -o readonly=on → get readonly
    cmds = zfs.calls
    assert cmds[0][:3] == ["zfs", "list", "-H"]
    assert cmds[1][:4] == ["zfs", "clone", "-o", "readonly=on"]
    assert SNAP in cmds[1] and TARGET in cmds[1]
    assert cmds[2][1] == "get" and TARGET in cmds[2]
    assert result["rollback_cmd"] == ["zfs", "destroy", "-r", TARGET]


def test_restore_with_injected_counter_and_mismatch():
    zfs = _FakeZfs()
    result = restore.restore(SNAP, TARGET, expected_count=100,
                             execute=True, runner=zfs,
                             counter=lambda t: 99)
    assert result["ok"] is False
    assert result["matched"] is False
    assert result["expected_count"] == 100
    assert result["actual_count"] == 99
    # 不一致时仍返回回滚命令供清理派生节点
    assert result["rollback_hint"] == f"zfs destroy -r {TARGET}"


# -- 不覆盖现网 -----------------------------------------------------------

def test_restore_refuses_target_equals_source():
    zfs = _FakeZfs()
    with pytest.raises(restore.RestoreError) as exc:
        restore.restore(SNAP, "tank/lims", expected_count=1, execute=True,
                        runner=zfs, counter=lambda t: 1)
    assert "覆盖现网" in str(exc.value)
    assert zfs.calls == []


def test_restore_refuses_target_already_exists():
    zfs = _FakeZfs(exists=True)
    with pytest.raises(restore.RestoreError) as exc:
        restore.restore(SNAP, TARGET, expected_count=1, execute=True,
                        runner=zfs, counter=lambda t: 1)
    assert "已存在" in str(exc.value)
    # 只跑了 list，绝不执行 clone
    assert len(zfs.calls) == 1
    assert "clone" not in zfs.calls[0]


def test_restore_refuses_snapshot_as_target():
    with pytest.raises(restore.RestoreError):
        restore.restore(SNAP, SNAP, expected_count=1, execute=True,
                        runner=_FakeZfs(), counter=lambda t: 1)


# -- 失败路径 -----------------------------------------------------------

def test_restore_clone_failure():
    zfs = _FakeZfs(clone_rc=1)
    with pytest.raises(restore.RestoreError) as exc:
        restore.restore(SNAP, TARGET, expected_count=1, execute=True,
                        runner=zfs, counter=lambda t: 1)
    assert "zfs clone 失败" in str(exc.value)


def test_restore_clone_timeout():
    zfs = _FakeZfs(timeout_clone=True)
    with pytest.raises(restore.RestoreError) as exc:
        restore.restore(SNAP, TARGET, expected_count=1, execute=True,
                        runner=zfs, counter=lambda t: 1)
    assert "zfs clone 失败" in str(exc.value)


def test_restore_readonly_not_effective():
    zfs = _FakeZfs(readonly="off")
    with pytest.raises(restore.RestoreError) as exc:
        restore.restore(SNAP, TARGET, expected_count=1, execute=True,
                        runner=zfs, counter=lambda t: 1)
    msg = str(exc.value)
    assert "只读属性未生效" in msg
    assert f"zfs destroy -r {TARGET}" in msg


def test_restore_requires_counter_or_db_and_expected():
    with pytest.raises(restore.RestoreError):
        restore.restore(SNAP, TARGET, expected_count=1, execute=True,
                        runner=_FakeZfs())
    with pytest.raises(restore.RestoreError):
        restore.restore(SNAP, TARGET, expected_count=None, execute=True,
                        runner=_FakeZfs(), counter=lambda t: 1)


def test_restore_counter_failure_wrapped():
    def bad_counter(t):
        raise RuntimeError("db locked")

    with pytest.raises(restore.RestoreError) as exc:
        restore.restore(SNAP, TARGET, expected_count=1, execute=True,
                        runner=_FakeZfs(), counter=bad_counter)
    assert "记忆条数统计失败" in str(exc.value)


# -- 计划（dry-run）-------------------------------------------------------

def test_restore_dry_run_plans_without_executing():
    zfs = _FakeZfs()
    result = restore.restore(SNAP, TARGET, expected_count=10,
                             execute=False, runner=zfs)
    assert result["executed"] is False
    assert result["ok"] is True
    assert result["matched"] is None
    assert zfs.calls == []
    assert any("clone" in cmd for cmd in result["planned_commands"])
    assert result["rollback_cmd"] == ["zfs", "destroy", "-r", TARGET]


# -- SQLite 计数器 --------------------------------------------------------

def test_sqlite_memory_counter(tmp_path):
    db = _make_db(tmp_path / "lims.sqlite", 5)
    counter = restore.sqlite_memory_counter(db)
    assert counter(TARGET) == 5


def test_sqlite_memory_counter_missing_db(tmp_path):
    with pytest.raises(restore.RestoreError):
        restore.sqlite_memory_counter(tmp_path / "nope.sqlite")(TARGET)


def test_sqlite_memory_counter_missing_table(tmp_path):
    db = tmp_path / "empty.sqlite"
    sqlite3.connect(str(db)).close()
    with pytest.raises(restore.RestoreError):
        restore.sqlite_memory_counter(db)(TARGET)


# -- 回滚 ---------------------------------------------------------------

def test_rollback_destroys_derived_dataset():
    zfs = _FakeZfs()
    out = restore.rollback(TARGET, execute=True, runner=zfs)
    assert out["ok"] is True
    assert out["executed"] is True
    assert zfs.calls == [["zfs", "destroy", "-r", TARGET]]


def test_rollback_dry_run_no_execute():
    zfs = _FakeZfs()
    out = restore.rollback(TARGET, execute=False, runner=zfs)
    assert out["executed"] is False
    assert zfs.calls == []


def test_rollback_failure_raises():
    zfs = _FakeZfs(destroy_rc=1)
    with pytest.raises(restore.RestoreError):
        restore.rollback(TARGET, execute=True, runner=zfs)


def test_rollback_requires_target():
    with pytest.raises(restore.RestoreError):
        restore.rollback("", execute=True, runner=_FakeZfs())


# -- 演练记录台账 --------------------------------------------------------

def test_record_drill_and_read(tmp_path):
    result = restore.restore(SNAP, TARGET, expected_count=3, execute=True,
                             runner=_FakeZfs(), counter=lambda t: 3)
    ledger = tmp_path / "restore_drills.jsonl"
    entry = restore.record_drill(ledger, result,
                                 now=datetime(2026, 12, 17, 11, 0, 0)
                                 .astimezone())
    assert entry["kind"] == "restore_drill"
    assert entry["snapshot"] == SNAP
    assert entry["target"] == TARGET
    assert entry["read_only"] is True
    assert entry["expected_count"] == 3
    assert entry["actual_count"] == 3
    assert entry["matched"] is True
    assert entry["ok"] is True
    assert entry["rollback_cmd"] == f"zfs destroy -r {TARGET}"
    assert entry["ts"].startswith("2026-12-17T11:00:00")
    saved = restore.read_drills(ledger)
    assert len(saved) == 1 and saved[0]["snapshot"] == SNAP


def test_read_drills_missing(tmp_path):
    assert restore.read_drills(tmp_path / "nope.jsonl") == []


# -- CLI 退出码 ----------------------------------------------------------

def test_cli_dry_run_returns_zero(monkeypatch, capsys):
    rc = restore.main(["--snapshot", SNAP, "--target", TARGET,
                       "--expected-count", "10"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["executed"] is False


def test_cli_execute_success_and_failure_exit_codes(tmp_path, monkeypatch,
                                                    capsys):
    db = _make_db(tmp_path / "lims.sqlite", 4)
    monkeypatch.setattr(restore, "default_runner", _FakeZfs())
    ledger = tmp_path / "restore_drills.jsonl"
    rc = restore.main(["--snapshot", SNAP, "--target", TARGET,
                       "--expected-count", "4", "--db", str(db),
                       "--execute", "--ledger", str(ledger)])
    assert rc == 0
    assert len(restore.read_drills(ledger)) == 1

    # 条数不一致 → 非零（1）
    rc = restore.main(["--snapshot", SNAP, "--target", TARGET,
                       "--expected-count", "999", "--db", str(db),
                       "--execute", "--ledger", str(ledger)])
    capsys.readouterr()
    assert rc == 1


def test_cli_error_returns_two(capsys):
    rc = restore.main(["--snapshot", "bad", "--target", TARGET,
                       "--expected-count", "1"])
    assert rc == 2