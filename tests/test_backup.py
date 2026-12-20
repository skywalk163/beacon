# -*- coding: utf-8 -*-
"""灯台 Beacon · lightmem 异地备份 tests（mock zfs_backup.sh / SSH / 记忆计数）。"""
import importlib.util
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location(
    "beacon_backup", ROOT / "scripts" / "backup.py")
backup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backup)


class _Completed:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _Runner:
    """记录命令、按队列/函数返回结果的假 runner。"""

    def __init__(self, responses=None, handler=None):
        self.calls = []
        self.responses = list(responses or [])
        self.handler = handler

    def __call__(self, cmd, timeout=1800.0):
        self.calls.append({"cmd": list(cmd), "timeout": timeout})
        if self.handler is not None:
            return self.handler(cmd, timeout)
        item = self.responses.pop(0) if self.responses else _Completed()
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture()
def fake_script(tmp_path):
    script = tmp_path / "zfs_backup.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return script


# -- 命令拼装 -----------------------------------------------------------

def test_build_command_snapshot(fake_script):
    cmd = backup.build_command("snapshot", fake_script, src="tank/lims",
                               snap_type="daily", keep=7)
    assert cmd[:3] == ["sh", str(fake_script), "snapshot"]
    assert "-p" in cmd and "tank/lims" in cmd
    assert "-t" in cmd and "daily" in cmd
    assert "-r" in cmd
    assert "-k" in cmd and "7" in cmd
    assert "-d" not in cmd


def test_build_command_send_requires_dest(fake_script):
    with pytest.raises(backup.BackupError):
        backup.build_command("send", fake_script)


def test_build_command_rejects_bad_action_and_type(fake_script):
    with pytest.raises(backup.BackupError):
        backup.build_command("destroy", fake_script)
    with pytest.raises(backup.BackupError):
        backup.build_command("snapshot", fake_script, snap_type="monthly")


def test_build_command_missing_script(tmp_path):
    with pytest.raises(backup.BackupError):
        backup.build_command("snapshot", tmp_path / "nope.sh")


def test_build_command_dry_run_adds_n(fake_script):
    cmd = backup.build_command("all", fake_script, dest="fb98:tank/lims",
                               dry_run=True)
    assert cmd[-1] == "-n"


# -- 成功 / 失败 / 超时 --------------------------------------------------

def test_run_snapshot_success_parses_snapshots(fake_script):
    out = ("SNAP   tank/lims@hourly-20261217100000\n"
           "SKIP   exists  tank/lims@hourly-20261217090000\n")
    runner = _Runner([_Completed(0, out, "")])
    result = backup.run_backup("snapshot", script=fake_script, runner=runner)
    assert result["ok"] is True
    assert result["returncode"] == 0
    assert result["timed_out"] is False
    assert result["snapshots"] == [
        "tank/lims@hourly-20261217100000",
        "tank/lims@hourly-20261217090000"]
    assert runner.calls[0]["cmd"][2] == "snapshot"


def test_run_backup_failure_nonzero(fake_script):
    runner = _Runner([_Completed(1, "", "ERR: zfs send failed")])
    result = backup.run_backup("snapshot", script=fake_script, runner=runner)
    assert result["ok"] is False
    assert result["returncode"] == 1
    assert "zfs send failed" in result["stderr"]


def test_run_backup_timeout(fake_script):
    runner = _Runner([subprocess.TimeoutExpired(cmd=["sh"], timeout=5)])
    result = backup.run_backup("snapshot", script=fake_script, timeout=5,
                               runner=runner)
    assert result["ok"] is False
    assert result["timed_out"] is True
    assert result["returncode"] == 124


def test_run_send_preflights_ssh_passwordless(fake_script):
    out = "INC    hourly-1 -> hourly-2  tank/lims@hourly-20261217100000\n"
    runner = _Runner([_Completed(0, "", ""), _Completed(0, out, "")])
    result = backup.run_backup("send", script=fake_script,
                               dest="fb98:tank/lims-dr", runner=runner)
    assert result["ok"] is True
    # 第一条是 SSH 免密预检，第二条才是 zfs_backup.sh send
    assert runner.calls[0]["cmd"][0] == "ssh"
    assert "BatchMode=yes" in runner.calls[0]["cmd"]
    assert "fb98" in runner.calls[0]["cmd"]
    assert runner.calls[1]["cmd"][0] == "sh"
    assert "-d" in runner.calls[1]["cmd"]
    assert "fb98:tank/lims-dr" in runner.calls[1]["cmd"]


def test_run_send_ssh_preflight_failure(fake_script):
    runner = _Runner([_Completed(255, "", "Permission denied (publickey)")])
    with pytest.raises(backup.BackupError) as exc:
        backup.run_backup("send", script=fake_script,
                          dest="fb98:tank/lims-dr", runner=runner)
    assert "SSH" in str(exc.value)
    # 预检失败不应继续执行 zfs 备份
    assert len(runner.calls) == 1


def test_run_send_local_dest_no_ssh(fake_script):
    runner = _Runner([_Completed(0, "FULL tank/lims@hourly-20261217100000\n",
                                 "")])
    result = backup.run_backup("send", script=fake_script,
                               dest="backup/lims", runner=runner)
    assert result["ok"] is True
    assert len(runner.calls) == 1
    assert runner.calls[0]["cmd"][0] == "sh"


# -- 记忆条数 -----------------------------------------------------------

def test_fetch_memory_count_exported():
    captured = {}

    def poster(url, payload, token="", timeout=10.0):
        captured["url"] = url
        captured["payload"] = payload
        captured["token"] = token
        return {"exported": 42, "memories": []}

    count = backup.fetch_memory_count(
        endpoint="http://lm:18443", tenant_id="tenant-a", user_id="owner-b",
        token="tok", poster=poster)
    assert count == 42
    assert captured["url"] == "http://lm:18443/api/v1/gdpr/export"
    assert captured["payload"] == {"tenant_id": "tenant-a",
                                   "user_id": "owner-b"}
    assert captured["token"] == "tok"


def test_fetch_memory_count_falls_back_to_memories_list():
    def poster(url, payload, token="", timeout=10.0):
        return {"memories": [{"id": 1}, {"id": 2}, {"id": 3}]}

    assert backup.fetch_memory_count(poster=poster) == 3


def test_fetch_memory_count_failure_raises():
    def poster(url, payload, token="", timeout=10.0):
        raise OSError("connection refused")

    with pytest.raises(backup.BackupError):
        backup.fetch_memory_count(poster=poster)


def test_fetch_memory_count_bad_payload_raises():
    with pytest.raises(backup.BackupError):
        backup.fetch_memory_count(poster=lambda *a, **k: {"foo": 1})


# -- 台账与去重 ---------------------------------------------------------

def _manifest_entry(snapshot="tank/lims@hourly-20261217100000", ok=True,
                    action="all", count=123):
    result = {"action": action, "ok": ok, "snapshots": [snapshot],
              "src": "tank/lims", "dest": "fb98:tank/lims-dr",
              "returncode": 0 if ok else 1, "timed_out": False,
              "duration_s": 1.2}
    return backup.build_manifest_entry(
        result, memory_count=count,
        now=datetime(2026, 12, 17, 10, 0, 0).astimezone())


def test_manifest_entry_fields():
    entry = _manifest_entry()
    assert entry["memory_count"] == 123
    assert entry["snapshot"] == "tank/lims@hourly-20261217100000"
    assert entry["snapshots"] == ["tank/lims@hourly-20261217100000"]
    assert entry["ts"].startswith("2026-12-17T10:00:00")
    assert entry["kind"] == "backup_manifest"


def test_record_manifest_appends_and_dedupes(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    entry = _manifest_entry()
    first = backup.record_manifest(ledger, entry)
    assert first["deduped"] is False
    second = backup.record_manifest(ledger, entry)
    assert second["deduped"] is True
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    # 不同快照照常追加
    other = _manifest_entry(snapshot="tank/lims@hourly-20261217110000")
    third = backup.record_manifest(ledger, other)
    assert third["deduped"] is False
    assert len(backup.read_manifest(ledger)) == 2


def test_record_manifest_same_snapshot_different_result_not_deduped(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    backup.record_manifest(ledger, _manifest_entry(ok=True, count=10))
    failed = _manifest_entry(ok=False, count=None)
    res = backup.record_manifest(ledger, failed)
    assert res["deduped"] is False
    assert len(backup.read_manifest(ledger)) == 2


def test_record_manifest_failure_without_snapshot_not_deduped(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    entry = _manifest_entry(snapshot="", ok=False, count=None)
    backup.record_manifest(ledger, entry)
    backup.record_manifest(ledger, entry)
    assert len(backup.read_manifest(ledger)) == 2


def test_read_manifest_missing_file(tmp_path):
    assert backup.read_manifest(tmp_path / "nope.jsonl") == []


# -- 备份 + 台账全链路 ---------------------------------------------------

def test_backup_and_record_success_writes_manifest(tmp_path, fake_script):
    ledger = tmp_path / "reports" / "backup_ledger.jsonl"
    out = "SNAP   tank/lims@hourly-20261217100000\n"
    runner = _Runner([_Completed(0, out, "")])
    outcome = backup.backup_and_record(
        "snapshot", ledger, script=fake_script, runner=runner,
        memory_counter=lambda: 88)
    assert outcome["result"]["ok"] is True
    assert outcome["deduped"] is False
    entry = outcome["entry"]
    assert entry["ok"] is True
    assert entry["memory_count"] == 88
    assert entry["snapshot"] == "tank/lims@hourly-20261217100000"
    assert entry["ts"]
    saved = backup.read_manifest(ledger)
    assert len(saved) == 1 and saved[0]["memory_count"] == 88


def test_backup_and_record_dedupes_same_snapshot(tmp_path, fake_script):
    ledger = tmp_path / "ledger.jsonl"
    out = "SNAP   tank/lims@hourly-20261217100000\n"
    for _ in range(2):
        runner = _Runner([_Completed(0, out, "")])
        outcome = backup.backup_and_record(
            "snapshot", ledger, script=fake_script, runner=runner,
            memory_counter=lambda: 88)
    assert outcome["deduped"] is True
    assert len(backup.read_manifest(ledger)) == 1


def test_backup_and_record_records_failure_without_counter(tmp_path,
                                                           fake_script):
    ledger = tmp_path / "ledger.jsonl"
    runner = _Runner([_Completed(1, "", "boom")])
    called = {"n": 0}

    def counter():
        called["n"] += 1
        return 1

    outcome = backup.backup_and_record(
        "snapshot", ledger, script=fake_script, runner=runner,
        memory_counter=counter)
    assert outcome["result"]["ok"] is False
    assert outcome["entry"]["ok"] is False
    assert outcome["entry"]["memory_count"] is None
    assert called["n"] == 0  # 失败不查记忆条数


def test_backup_and_record_records_timeout(tmp_path, fake_script):
    ledger = tmp_path / "ledger.jsonl"
    runner = _Runner([subprocess.TimeoutExpired(cmd=["sh"], timeout=1)])
    outcome = backup.backup_and_record("snapshot", ledger, script=fake_script,
                                       runner=runner, timeout=1,
                                       memory_counter=lambda: 5)
    assert outcome["result"]["timed_out"] is True
    assert outcome["entry"]["timed_out"] is True
    assert outcome["entry"]["returncode"] == 124


# -- CLI 退出码（失败/超时非零便于告警）----------------------------------

def test_cli_success_returns_zero(tmp_path, fake_script, monkeypatch,
                                  capsys):
    out = "SNAP   tank/lims@hourly-20261217100000\n"
    runner = _Runner([_Completed(0, out, "")])
    monkeypatch.setattr(backup, "default_runner", runner)
    rc = backup.main(["snapshot", "--script", str(fake_script),
                      "--ledger", str(tmp_path / "ledger.jsonl"),
                      "--memory-count", "12"])
    assert rc == 0
    entry = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert entry["memory_count"] == 12
    assert entry["ok"] is True


def test_cli_failure_returns_nonzero(tmp_path, fake_script, monkeypatch):
    runner = _Runner([_Completed(1, "", "boom")])
    monkeypatch.setattr(backup, "default_runner", runner)
    rc = backup.main(["snapshot", "--script", str(fake_script),
                      "--ledger", str(tmp_path / "ledger.jsonl")])
    assert rc == 1


def test_cli_timeout_returns_nonzero(tmp_path, fake_script, monkeypatch):
    runner = _Runner([subprocess.TimeoutExpired(cmd=["sh"], timeout=1)])
    monkeypatch.setattr(backup, "default_runner", runner)
    rc = backup.main(["snapshot", "--script", str(fake_script),
                      "--ledger", str(tmp_path / "ledger.jsonl"),
                      "--timeout", "1"])
    assert rc == 1


def test_cli_bad_args_returns_two(tmp_path, fake_script):
    rc = backup.main(["send", "--script", str(fake_script),
                      "--ledger", str(tmp_path / "ledger.jsonl")])
    assert rc == 2