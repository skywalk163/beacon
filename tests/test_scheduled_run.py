# -*- coding: utf-8 -*-
"""T-1019 · 定时器无人值守一轮（合成 fixture，不依赖 Windows 计划任务）。

覆盖四件事：
1. 会话 env 为空时，凭据能从**持久化后端**（凭据管理器）取到；
2. 取到凭据后 preflight 5/5 全绿（hive/lightmem/lightharness/hiveteam/gitea）；
3. 夜跑一轮达标，产物按 ``reports/night-<date>-scheduled/`` 约定落盘；
4. 预检失败时无人值守路径**真的调用告警通道**（run_night.sh 真跑）。

真机部分（Windows 清空 env + Start-ScheduledTask 真触发）见 docs/runbook.md
「无人值守验证」章节；本文件只用合成 fixture 与本地脚本，不冒充真触发证据。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import credential as cred  # noqa: E402
from beacon import e2e  # noqa: E402
from beacon import preflight as pf  # noqa: E402

DATE = "2026-12-17"
LIGHTMEM_TOKEN = "scheduled-lm-token-01"
HARNESS_TOKEN = "scheduled-hs-token-02"


def _load_verifier():
    path = ROOT / "scripts" / "verify_nogateway.py"
    spec = importlib.util.spec_from_file_location("verify_nogateway", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify_mod = _load_verifier()


class FakeBackend:
    """假凭据后端（模拟 Windows Credential Manager 的持久化读取）。"""

    def __init__(self, name: str, values: dict | None = None,
                 available: bool = True):
        self.name = name
        self.values = dict(values or {})
        self._available = available

    def available(self) -> bool:
        return self._available

    def get(self, spec):
        return self.values.get(spec.env, "")


def _persistent_backends(values: dict) -> list:
    """空会话 env + 有值的持久化后端。"""
    return [
        FakeBackend(cred.SOURCE_ENV, {}),
        FakeBackend(cred.SOURCE_CREDENTIAL_MANAGER, values),
        FakeBackend(cred.SOURCE_USER_ENV, {}, available=False),
    ]


class _Completed:
    def __init__(self, rc: int, out: str, err: str = ""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def _fake_hive(cmd, cwd, timeout=60.0):
    return _Completed(0, json.dumps([{"id": "T-1", "state": "done"}]))


def _fake_http(url, timeout=5.0):
    return 200, '{"status": "ok"}'


def _plan_five_cards() -> list[dict]:
    return [
        {"title": f"值守卡 {i}", "verify": "pytest -q tests/test_goals.py",
         "depends_on": [], "needs": ["code"], "paths": ["beacon/goals.py"],
         "body": f"## 背景\n值守卡 {i}"}
        for i in range(1, 6)
    ]


# ---------------------------------------------------------------------------
# 1) 空会话 env → 持久化凭据
# ---------------------------------------------------------------------------

def test_empty_session_env_credential_require_succeeds(monkeypatch):
    for key in list(os.environ):
        if key.startswith("BEACON_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        cred, "default_backends",
        lambda environ=None: _persistent_backends({
            "BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN,
            "BEACON_HARNESS_TOKEN": HARNESS_TOKEN,
        }))
    assert cred.main(["--require", "--json"]) == 0
    values = cred.require()
    assert values == {"BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN,
                      "BEACON_HARNESS_TOKEN": HARNESS_TOKEN}


def test_load_into_environ_fills_from_credential_manager():
    env: dict[str, str] = {}
    loaded = cred.load_into_environ(
        environ=env,
        backends=_persistent_backends({
            "BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN,
            "BEACON_HARNESS_TOKEN": HARNESS_TOKEN,
        }))
    assert loaded == ["BEACON_LIGHTMEM_TOKEN", "BEACON_HARNESS_TOKEN"]
    assert env["BEACON_LIGHTMEM_TOKEN"] == LIGHTMEM_TOKEN
    assert env["BEACON_HARNESS_TOKEN"] == HARNESS_TOKEN


# ---------------------------------------------------------------------------
# 2) preflight 5/5（无会话 env）
# ---------------------------------------------------------------------------

def test_preflight_five_of_five_without_session_env(tmp_path):
    env: dict[str, str] = {}
    cred.load_into_environ(
        environ=env,
        backends=_persistent_backends({
            "BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN,
            "BEACON_HARNESS_TOKEN": HARNESS_TOKEN,
        }))
    report = pf.run_preflight({}, root=tmp_path, env=env,
                              http_get=_fake_http, hive_runner=_fake_hive)
    assert report["ok"] is True, pf.format_report(report)
    assert [p["name"] for p in report["probes"]] == list(pf.PROBE_NAMES)
    assert all(p["ok"] for p in report["probes"])
    tokens = {p["name"]: p["token"] for p in report["probes"]}
    assert tokens["lightmem"] == pf.TOKEN_PRESENT
    assert tokens["lightharness"] == pf.TOKEN_PRESENT


# ---------------------------------------------------------------------------
# 3) 夜跑一轮达标 + 产物布局
# ---------------------------------------------------------------------------

def test_night_run_meets_bar_and_writes_daily(tmp_path):
    result = e2e.run_p0_e2e(tmp_path, _plan_five_cards())
    assert result["stats"] == {"claimed": 5, "done": 5, "failed": 0}
    assert "昨夜灯台值守：领 5 卡、完 5 张、失败 0 张" in result["report_text"]
    assert result["report_path"].exists()
    assert len(result["memories"]) == 5


def test_scheduled_artifact_layout_matches_runbook(tmp_path):
    """run_night.sh 的产物约定：reports/night-<date>-scheduled/ 下四件套。"""
    result = e2e.run_p0_e2e(tmp_path, _plan_five_cards())
    night = tmp_path / "reports" / f"night-{DATE}-scheduled"
    night.mkdir(parents=True, exist_ok=True)
    shutil.copy(result["report_path"], night / "daily.md")
    (night / "preflight.json").write_text(
        json.dumps({"ok": True, "probes": [
            {"name": name, "ok": True, "target": "http://127.0.0.1:1/health"}
            for name in pf.PROBE_NAMES]}, ensure_ascii=False),
        encoding="utf-8")
    (night / "run_night.json").write_text(
        json.dumps({"ok": True, "stats": result["stats"]},
                   ensure_ascii=False), encoding="utf-8")
    (night / "beacon.log").write_text("", encoding="utf-8")
    assert sorted(p.name for p in night.iterdir()) == [
        "beacon.log", "daily.md", "preflight.json", "run_night.json"]
    assert (night / "daily.md").read_text(encoding="utf-8").count(
        "昨夜灯台值守：领 5 卡、完 5 张、失败 0 张") == 1


def test_scheduled_night_fixture_passes_nogateway(tmp_path):
    """合成一夜完整证据 → verify_nogateway rc=0（证明验收口径可复现）。"""
    night = _make_night_fixture(tmp_path)
    result = verify_mod.verify_nogateway(night)
    assert result["ok"] is True, result["reasons"]
    assert result["claimed"] == 5 and result["done"] == 5
    assert result["nogateway"]["ok"] is True


# ---------------------------------------------------------------------------
# 4) 失败告警真送达（run_night.sh 真跑，预检必然失败）
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not shutil.which("sh"), reason="需要 POSIX sh")
def test_run_night_script_alerts_when_preflight_fails(tmp_path):
    data = tmp_path / "data"
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("BEACON_")}
    env.update({
        "BEACON_CODE_ROOT": str(ROOT),
        "BEACON_DATA_ROOT": str(data),
        "BEACON_PYTHON": sys.executable,
        "BEACON_RUN_DATE": DATE,
        "PYTHONPATH": str(ROOT),
        # 全部指向必然拒绝的端口：预检失败要快且确定
        "BEACON_LIGHTMEM_URL": "http://127.0.0.1:9",
        "BEACON_HARNESS_URL": "http://127.0.0.1:9",
        "BEACON_HIVETEAM_URL": "http://127.0.0.1:9",
        "BEACON_GITEA_URL": "http://127.0.0.1:9",
        # 会话 env 里没有 token —— 这正是「无人值守新进程」的现场
        "BEACON_LIGHTMEM_TOKEN": "",
        "BEACON_HARNESS_TOKEN": "",
    })
    proc = subprocess.run(
        ["sh", str(ROOT / "scripts" / "run_night.sh")],
        cwd=str(tmp_path), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180)
    assert proc.returncode != 0
    report_dir = data / "reports" / f"night-{DATE}"
    preflight = json.loads(
        (report_dir / "preflight.json").read_text(encoding="utf-8"))
    assert preflight["ok"] is False
    tokens = {p["name"]: p["token"] for p in preflight["probes"]}
    assert tokens["lightmem"] == pf.TOKEN_MISSING
    assert tokens["lightharness"] == pf.TOKEN_MISSING
    alerts = (data / "alerts.jsonl").read_text(encoding="utf-8").strip()
    record = json.loads(alerts.splitlines()[-1])
    assert record["level"] == "error"
    assert "preflight" in record["title"]
    # 告警与产物里都不许出现 token 值
    assert LIGHTMEM_TOKEN not in alerts and HARNESS_TOKEN not in alerts


# ---------------------------------------------------------------------------
# fixture：一夜完整产物（5 卡 strong-pass + 真记忆 + 零网关 trace）
# ---------------------------------------------------------------------------

def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _make_night_fixture(tmp_path: Path,
                        name: str = f"night-{DATE}-scheduled") -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    _write_json(root / "preflight.json", {
        "ok": True,
        "gateway_used": [],
        "probes": [
            {"name": "hive", "ok": True,
             "target": "hive.py status --json", "token": "not_required"},
            {"name": "lightmem", "ok": True,
             "target": "http://192.168.0.88:18443/health",
             "token": "present"},
            {"name": "lightharness", "ok": True,
             "target": "http://127.0.0.1:60270/health", "token": "present"},
            {"name": "hiveteam", "ok": True,
             "target": "http://192.168.0.88:8787/api/status",
             "token": "not_required"},
            {"name": "gitea", "ok": True,
             "target": "http://192.168.1.5:3000/api/v1/version",
             "token": "not_required"},
        ],
    })

    cards, audit = [], []
    for idx in range(1, 6):
        cid, did = f"T-{9000 + idx}", f"D-{idx:04d}"
        cards.append({"id": cid, "title": f"值守卡 {idx}",
                      "state": "done", "owner": "teleagent-win",
                      "repo": "beacon"})
        audit.append({"ts": f"2026-12-17T02:0{idx}:00Z",
                      "action": "auto_decompose.auto_publish",
                      "draft_id": did, "confidence": 0.9,
                      "threshold": 0.8})
        audit.append({"ts": f"2026-12-17T03:0{idx}:00Z",
                      "action": "closer.close", "card_id": cid,
                      "memory_id": f"mem-{idx}"})
        _write_json(root / "hive_results" / f"{cid}.json", {
            "task": cid, "agent": "teleagent-win", "status": "done",
            "verify_strength": "strong-pass",
            "verify_entries": [{"cmd": "python -m pytest -q",
                                "code": 0, "strength": "strong"}],
        })

    (root / "beacon.log").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in audit),
        encoding="utf-8")
    _write_json(root / "hive_cards.json", {"cards": cards})
    _write_json(root / "lightmem_records.json", {"memories": [
        {"card_id": f"T-{9000 + i}", "memory_id": f"mem-{i}",
         "visibility": "tenant", "tenant_id": "beacon",
         "fact": f"[beacon 收口] T-{9000 + i}：完成",
         "tags": ["beacon", f"T-{9000 + i}"]}
        for i in range(1, 6)]})
    (root / "daily.md").write_text(
        "# 晨间日报 · 灯台值守\n\n"
        "昨夜灯台值守：领 5 卡、完 5 张、失败 0 张\n\n"
        "## 结论摘要\n- 收口完成\n", encoding="utf-8")
    _write_json(root / "run_night.json", {
        "ok": True, "dry_run": False, "stop_reason": "goals_done",
        "iterations": 2, "gateway_used": [],
        "stats": {"claimed": 5, "done": 5, "failed": 0},
        "preflight": {"ok": True},
        "runs": [{
            "approve": {"auto_published": [
                {"draft_id": f"D-{i:04d}", "confidence": 0.9}
                for i in range(1, 6)], "human_review": []},
            "dispatch": {"published": [
                {"id": f"T-{9000 + i}", "status": "published"}
                for i in range(1, 6)]},
            "closer": {"closed": [
                {"card_id": f"T-{9000 + i}", "memory_id": f"mem-{i}"}
                for i in range(1, 6)]},
        }],
    })
    trace = [
        {"service": "lightharness",
         "url": "http://127.0.0.1:60270/v1/chat/completions",
         "header_names": ["Content-Type", "X-Auth-Token"],
         "payload_keys": ["model", "session_id", "messages"],
         "response_keys": ["choices"]},
        {"service": "lightmem",
         "url": "http://192.168.0.88:18443/memories",
         "header_names": ["Content-Type", "Authorization"],
         "payload_keys": ["tenant_id", "user_id", "memory_kind", "fact",
                          "visibility", "permission", "tags"],
         "response_keys": ["memory_id"]},
    ]
    (root / "service_requests.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in trace),
        encoding="utf-8")
    return root
