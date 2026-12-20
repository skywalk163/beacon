# -*- coding: utf-8 -*-
"""T-1028 · 无人值守网关兜底模式合成复验（不冒充 Windows 真触发证据）。

覆盖：
1. 会话 env 清空 BEACON_HARNESS_TOKEN、LLM 网关模型已配 → preflight degraded 绿；
2. lightmem 凭据来自 credential_manager（无需 harness token）；
3. 夜跑分解走 8326 LLM 网关（不连真服务，注入 transport/chat）→ 5 卡达标 →
   日报产出 → 告警静默；
4. 网关 trace 结构（8326、无 60282/18444 兼容网关痕迹、密钥脱敏）。

真机部分（Windows 清空 env + Start-ScheduledTask BeaconNightly 真触发）见
docs/runbook.md 6.3 / 6.5；本文件只用合成 fixture，不冒充真触发证据。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.error import URLError

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import closer as closer_mod  # noqa: E402
from beacon import credential as cred  # noqa: E402
from beacon import decomposer as dec_mod  # noqa: E402
from beacon import dispatcher as disp_mod  # noqa: E402
from beacon import e2e  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402
from beacon import harness_client as hc_mod  # noqa: E402
from beacon import llm_client  # noqa: E402
from beacon import preflight as pf  # noqa: E402
from beacon import report as report_mod  # noqa: E402
from beacon import reqtrace  # noqa: E402
from beacon import watchdog as wd_mod  # noqa: E402

LLM_KEY = "gw-unattended-secret-1234567890"
LLM_MODEL = "buddy/hy4flash-free"
LLM_URL = "http://127.0.0.1:8326/v1"
LIGHTMEM_TOKEN = "unattended-lm-token-01"
RULES = ROOT / "config" / "risk_rules.yaml"


def _gateway_env() -> dict:
    """值守新进程的合成 env：没有任何 BEACON_HARNESS_TOKEN。"""
    return {
        "BEACON_LLM_URL": LLM_URL,
        "BEACON_LLM_MODEL": LLM_MODEL,
        "BEACON_LLM_KEY": LLM_KEY,
        "BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN,
    }


class _Completed:
    def __init__(self, rc, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def _fake_hive_runner(cmd, cwd, timeout=60.0):
    return _Completed(0, json.dumps([{"id": "T-1", "state": "done"}]))


def _degraded_http(url, timeout=5.0, headers=None):
    """harness 端口不可达，8326 LLM 网关可达，其余健康。"""
    if "60270" in url:
        raise URLError("connection refused")
    if "8326" in url and url.endswith("/models"):
        return 200, json.dumps({"data": [{"id": LLM_MODEL}]})
    if url.endswith("/health"):
        return 200, json.dumps({"status": "ok"})
    if url.endswith("/api/status"):
        return 200, json.dumps({"tasks": []})
    if url.endswith("/api/v1/version"):
        return 200, json.dumps({"version": "1.24.2"})
    return 200, "{}"


class FakeBackend:
    def __init__(self, name: str, values: dict | None = None,
                 available: bool = True):
        self.name = name
        self.values = dict(values or {})
        self._available = available

    def available(self) -> bool:
        return self._available

    def get(self, spec):
        return self.values.get(spec.env, "")


def _gateway_plan() -> list[dict]:
    return [
        {"title": f"值守卡 {i}", "repo": "beacon", "series": "beacon-night",
         "priority": "P2", "needs": ["code"],
         "verify": "python -m pytest -q tests/test_goals.py",
         "depends_on": [], "paths": ["beacon/goals.py"],
         "body": f"## 背景\n网关兜底值守合成卡 {i}"}
        for i in range(1, 6)
    ]


# ---------------------------------------------------------------------------
# 1) 零 harness token + 网关已配 → preflight degraded 绿
# ---------------------------------------------------------------------------

def test_no_harness_token_gateway_configured_preflight_degraded_green(
        tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("BEACON_"):
            monkeypatch.delenv(key, raising=False)
    env = _gateway_env()
    assert "BEACON_HARNESS_TOKEN" not in env
    report = pf.run_preflight(
        {}, root=tmp_path, env=env, hive_runner=_fake_hive_runner,
        http_get=_degraded_http)

    assert report["ok"] is True, pf.format_report(report)
    assert report["failed"] == []
    assert report["missing_tokens"] == []
    assert report["degraded"] is True
    assert report["degraded_probes"] == ["lightharness"]
    assert report["fallback"] == "llm_gateway"

    names = [p["name"] for p in report["probes"]]
    assert names == ["hive", "lightmem", "lightharness", "hiveteam",
                     "gitea", "llm_gateway"]
    by_name = {p["name"]: p for p in report["probes"]}
    harness = by_name["lightharness"]
    assert harness["ok"] is True and harness["degraded"] is True
    assert harness["fallback"] == "llm_gateway"
    assert harness["token"] == "not_required"
    assert "harness 不可达，分解走 LLM 网关兜底" in harness["detail"]
    gateway = by_name["llm_gateway"]
    assert gateway["ok"] is True and gateway["reachable"] is True
    assert gateway["model"] == LLM_MODEL
    assert gateway["model_found"] is True

    text = pf.format_report(report)
    assert "灯台 preflight：通过（6/6，降级 1：lightharness）" in text
    assert "llm_gateway" in text and "[DEG ]" in text
    assert LLM_KEY not in json.dumps(report, ensure_ascii=False)
    assert LLM_KEY not in text
    # ensure_ready 放行 degraded 模式
    assert pf.ensure_ready(report) is report


# ---------------------------------------------------------------------------
# 2) 值守凭据：lightmem 来自 credential_manager，无需 harness token
# ---------------------------------------------------------------------------

def test_lightmem_credential_from_credential_manager_without_harness_token():
    backends = [
        FakeBackend(cred.SOURCE_ENV, {}),
        FakeBackend(cred.SOURCE_CREDENTIAL_MANAGER,
                    {"BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN}),
        FakeBackend(cred.SOURCE_USER_ENV, {}, available=False),
    ]
    env: dict = {}
    values = cred.require(names=["lightmem_token"], backends=backends,
                          environ=env)
    assert values == {"BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN}
    report = cred.mask_report(names=["lightmem_token"],
                              backends=backends, environ=env)
    item = report["BEACON_LIGHTMEM_TOKEN"]
    assert item["present"] is True
    assert item["source"] == cred.SOURCE_CREDENTIAL_MANAGER
    # 会话 env 里没有任何 harness token
    assert "BEACON_HARNESS_TOKEN" not in env
    assert LIGHTMEM_TOKEN not in json.dumps(report, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 3) 夜跑：分解走 8326 网关 → 5 卡达标 → 日报产出 → 告警静默
# ---------------------------------------------------------------------------

def test_night_run_decompose_via_gateway_five_cards_daily_silent(
        tmp_path, monkeypatch):
    env = _gateway_env()
    assert "BEACON_HARNESS_TOKEN" not in env

    # 3.1 分解走网关：harness 传输不可达 → llm_client 兜底（mock chat，
    #     不连真服务；同时断言兜底配置指向 8326 且 opt-in 模型已配）。
    llm_cfg = llm_client.resolve_config(env)
    assert llm_cfg["enabled"] is True
    assert llm_cfg["url"].rstrip("/") == LLM_URL
    assert llm_cfg["model"] == LLM_MODEL

    captured: list[dict] = []

    def fake_gateway_chat(system, user, *, env=None, opener=None,
                          transport=None):
        cfg = llm_client.resolve_config(env)
        captured.append({"config": cfg, "system": system, "user": user})
        return json.dumps(_gateway_plan(), ensure_ascii=False)

    monkeypatch.setattr(llm_client, "chat", fake_gateway_chat)

    def dead_harness_transport(*, url, payload, headers, timeout):
        raise hc_mod.HarnessError(f"无法连接 {url}：connection refused",
                                  code="transport_error")

    client = hc_mod.HarnessClient(
        env={**env, "BEACON_HARNESS_URL": "http://127.0.0.1:60270",
             "BEACON_HARNESS_MODEL": LLM_MODEL},
        transport=dead_harness_transport)

    goals_dir = tmp_path / "goals"
    drafts_dir = tmp_path / "drafts"
    results_dir = tmp_path / "results"
    for d in (goals_dir, drafts_dir, results_dir):
        d.mkdir(parents=True, exist_ok=True)
    goal = goals_mod.add_goal(goals_dir, "网关兜底值守目标", priority="P1",
                              owner="skywalk", body="无人值守复验")
    drafts = dec_mod.decompose(
        goal["id"], goals_dir, repo=ROOT, drafts_dir=drafts_dir,
        rules_path=RULES, log_file=tmp_path / "beacon.log", client=client)
    assert len(drafts) == 5
    assert len(captured) == 1
    assert captured[0]["config"]["url"].rstrip("/") == LLM_URL
    assert captured[0]["config"]["model"] == LLM_MODEL
    assert llm_cfg["key"] not in captured[0]["user"]

    for draft in drafts:
        if draft["approval"] != dec_mod.APPROVAL_APPROVED:
            dec_mod.set_approval(drafts_dir, draft["id"],
                                 dec_mod.APPROVAL_APPROVED,
                                 log_file=tmp_path / "beacon.log")

    # 3.2 派活 → 看门狗 → 认领/完成 → 收口 → 晨报（全零人工）
    fake_hive = e2e.FakeHive()
    published = disp_mod.dispatch(drafts_dir, hive_dir=".",
                                  agents_csv=tmp_path / "agents.csv",
                                  runner=fake_hive)
    assert len(published) == 5
    verdicts = wd_mod.run_once(
        hive_dir=".", rules={"lease_minutes": 120, "max_retries": 3,
                             "silence_minutes": 30},
        runner=e2e._StatusRunner(fake_hive))
    assert verdicts["actions"] == [] or all(
        a.get("action") not in ("kill", "alert") for a in verdicts["actions"])
    fake_hive.claim_all()
    fake_hive.finish_all(results_dir, goal["id"])
    memories: list[dict] = []
    closed = closer_mod.collect_close(
        results_dir, goals_dir, hive_dir="",
        poster=e2e.fake_poster(memories),
        log_file=tmp_path / "beacon.log",
        env={"BEACON_LIGHTMEM_TENANT": "beacon",
             "BEACON_LIGHTMEM_USER": "skywalk",
             "BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN})
    stats = report_mod.build_stats(closed)
    report_path = report_mod.write_daily(
        tmp_path / "reports" / "daily.md", stats,
        conclusions=[f"{c['card_id']} 已收口" for c in closed],
        suggestions=["继续观察"])
    report_text = report_path.read_text(encoding="utf-8")

    assert stats == {"claimed": 5, "done": 5, "failed": 0}
    assert "昨夜灯台值守：领 5 卡、完 5 张、失败 0 张" in report_text
    assert report_path.exists()
    assert len(memories) == 5

    # 3.3 告警静默：无 alerts.jsonl，无 alert 审计事件
    assert not (tmp_path / "alerts.jsonl").exists()
    log_text = (tmp_path / "beacon.log").read_text(encoding="utf-8")
    assert '"action": "alert' not in log_text
    assert '"action": "circuit' not in log_text


def test_gateway_call_uses_8326_and_never_needs_harness_token():
    env = _gateway_env()
    calls: list[dict] = []

    def transport(url, payload, headers, timeout):
        calls.append({"url": url, "payload": payload, "headers": headers})
        return {"choices": [{"message": {
            "content": json.dumps(_gateway_plan(), ensure_ascii=False)}}]}

    out = llm_client.chat("sys", "user", env=env, transport=transport)
    assert json.loads(out) == _gateway_plan()
    assert len(calls) == 1
    assert calls[0]["url"] == "http://127.0.0.1:8326/v1/chat/completions"
    assert calls[0]["payload"]["model"] == LLM_MODEL
    assert calls[0]["headers"]["Authorization"] == "Bearer " + LLM_KEY
    assert "BEACON_HARNESS_TOKEN" not in env


# ---------------------------------------------------------------------------
# 4) 网关 trace 结构：8326、无 60282/18444 兼容网关痕迹、脱敏
# ---------------------------------------------------------------------------

def test_gateway_trace_on_8326_without_compat_gateway_markers(tmp_path):
    trace_path = tmp_path / "service_requests.jsonl"
    entry = reqtrace.record(
        "llm_gateway", "http://127.0.0.1:8326/v1/chat/completions",
        {"Content-Type": "application/json",
         "Authorization": "Bearer " + LLM_KEY},
        {"model": LLM_MODEL, "messages": []},
        {"choices": [], "id": "chatcmpl-1"},
        path=str(trace_path))
    assert entry is not None
    raw = trace_path.read_text(encoding="utf-8")
    entries = reqtrace.read_entries(trace_path)
    assert len(entries) == 1
    item = entries[0]
    assert item["service"] == "llm_gateway"
    assert ":8326/" in item["url"]
    assert "Authorization" in item["header_names"]
    assert "model" in item["payload_keys"]
    assert "choices" in item["response_keys"]
    # 脱敏：密钥值、Bearer 值不进 trace；无 60282/18444 兼容网关痕迹
    assert LLM_KEY not in raw
    assert "Bearer " not in raw
    for marker in ("60282", "18444", "compat", "translate"):
        assert marker not in raw


# ---------------------------------------------------------------------------
# 5) 兜底未配置时仍判红（不放宽安全门槛）
# ---------------------------------------------------------------------------

def test_no_gateway_model_keeps_harness_red(tmp_path):
    env = {k: v for k, v in _gateway_env().items()
           if not k.startswith("BEACON_LLM_")}
    report = pf.run_preflight(
        {}, root=tmp_path, env=env, hive_runner=_fake_hive_runner,
        http_get=_degraded_http)
    assert report["ok"] is False
    assert "lightharness" in report["failed"]
    assert report["degraded"] is False
    assert "llm_gateway" not in [p["name"] for p in report["probes"]]
    with pytest.raises(pf.PreflightError):
        pf.ensure_ready(report)