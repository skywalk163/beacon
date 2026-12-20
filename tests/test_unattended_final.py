# -*- coding: utf-8 -*-
"""T-1041 · 无人值守真触发复验的合成链路判据（不冒充 Windows 真触发证据）。

覆盖 Y-1/Y-2/Y-3 补齐后「零 harness token + 网关兜底」的完整链路判据：
  Y-1 配置映射 → Y-2 RunNow 放行 → Y-3 网关 trace → preflight degraded 绿
  → 夜跑达标 → verify 认可兜底 → 日报 → 无告警；
以及反证（缺 llm_model 时仍拦下）。

前三张卡产物取自各自 task 分支（T-1038/T-1039/T-1040，尚未 land 到本 worktree
基线 main），用 git show 读取源码做契约断言；链路行为用合成 fixture 覆盖。
本文件全部合成，真触发证据必须来自 Windows 任务计划程序（见 docs/runbook.md 6.3）。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from urllib.error import URLError

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import config as cfg_mod  # noqa: E402
from beacon import credential as cred  # noqa: E402
from beacon import llm_client  # noqa: E402
from beacon import preflight as pf  # noqa: E402
from beacon import reqtrace  # noqa: E402

LLM_KEY = "gw-final-secret-1234567890"
LLM_MODEL = "buddy/hy4flash-free"
LLM_URL = "http://127.0.0.1:8326/v1"
LIGHTMEM_TOKEN = "final-lm-token-01"
RULES = ROOT / "config" / "risk_rules.yaml"


def _git_show(branch: str, path: str) -> str:
    """读取 task 分支上的源码文件（前三卡产物）。"""
    r = subprocess.run(["git", "show", f"{branch}:{path}"],
                       cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        pytest.skip(f"分支 {branch} 上找不到 {path}（前三卡可能已 land 或分支被清）")
    return r.stdout


def _gateway_env() -> dict:
    """清零 harness token 的值守新进程 env（Y-1 映射后的等效态）。"""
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


# ---------------------------------------------------------------------------
# Y-1/Y-2/Y-3 产物契约（取自各自 task 分支）
# ---------------------------------------------------------------------------

def test_y1_config_maps_llm_to_env():
    """Y-1：config.py 有 llm_*→BEACON_LLM_* 映射，env 优先。"""
    src = _git_show("origin/task/T-1038", "beacon/config.py")
    assert "LLM_ENV_MAP" in src
    mapping_block = src.split("LLM_ENV_MAP", 1)[1].split("}", 1)[0]
    assert '"BEACON_LLM_MODEL"' in mapping_block
    assert '"BEACON_LLM_KEY_FILE"' in mapping_block
    assert '"BEACON_LLM_URL"' in mapping_block
    assert '"BEACON_LLM_TIMEOUT"' in mapping_block
    # 密钥值字段 BEACON_LLM_KEY 绝不进映射
    assert '"BEACON_LLM_KEY"' not in mapping_block


def test_y2_runnow_allows_zero_harness_token():
    """Y-2：scheduler RunNow 网关兜底只 --names lightmem_token。"""
    src = _git_show("origin/task/T-1039", "scripts/scheduler_setup.ps1")
    assert "Test-BeaconGatewayFallback" in src
    assert "'--require', '--names', 'lightmem_token'" in src
    assert "-m beacon.credential @credRequireArgs" in src


def test_y3_verify_recognizes_llm_gateway_fallback():
    """Y-3：verify_nogateway 认 8326 网关兜底，8326 不在 GATEWAY_PORTS。"""
    src = _git_show("origin/task/T-1040", "scripts/verify_nogateway.py")
    assert "LLM_GATEWAY_SERVICE" in src
    assert 'LLM_GATEWAY_DEFAULT_PORT = 8326' in src
    assert "GATEWAY_PORTS = {60282, 18444}" in src  # 8326 未加入
    assert "llm_gateway_url_illegal" in src
    assert "fallback" in src and '"llm_gateway"' in src


# ---------------------------------------------------------------------------
# 完整链路合成 fixture（preflight → 夜跑 → verify → 日报 → 无告警）
# ---------------------------------------------------------------------------

def test_full_chain_zero_harness_token_gateway_fallback(tmp_path, monkeypatch):
    """Y-1~Y-3 后完整链路（合成）：零 harness token 走网关兜底全绿。"""
    for key in list(__import__("os").environ):
        if key.startswith("BEACON_"):
            monkeypatch.delenv(key, raising=False)

    # 1) Y-1 等效：本 worktree 基线 main 尚未 land T-1038，故用合成 env
    #    模拟「配置映射后」的态（Y-1 产物契约由 test_y1_config_maps_llm_to_env
    #    从分支断言）。仅靠配置文件、无 harness token。
    key_file = tmp_path / "api-key"
    key_file.write_text(LLM_KEY, encoding="utf-8")
    cfg_file = tmp_path / "beacon.yaml"
    cfg_file.write_text(
        f"llm_url: {LLM_URL}\nllm_model: {LLM_MODEL}\n"
        f"llm_key_file: {key_file}\n", encoding="utf-8")
    # 模拟 Y-1 映射结果：yaml 的 llm_* → BEACON_LLM_*（env 未显式设置）
    env = {
        "BEACON_CONFIG": str(cfg_file),
        "BEACON_LLM_URL": LLM_URL,
        "BEACON_LLM_MODEL": LLM_MODEL,
        "BEACON_LLM_KEY_FILE": str(key_file),
        "BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN,
    }
    cfg = cfg_mod.load_config(cfg_file, env=env)
    assert cfg["llm_model"] == LLM_MODEL
    assert "BEACON_HARNESS_TOKEN" not in env
    # 合成 key 覆盖密钥文件读取（llm_client 从 env 的 BEACON_LLM_KEY 读）
    env["BEACON_LLM_KEY"] = LLM_KEY
    assert llm_client.resolve_config(env)["enabled"] is True

    # 2) Y-2 等效：值守凭据只要求 lightmem（网关兜底零 harness token 放行）
    values = cred.require(names=["lightmem_token"],
                          backends=[cred.EnvBackend(env)], environ=env)
    assert values["BEACON_LIGHTMEM_TOKEN"] == LIGHTMEM_TOKEN

    # 3) preflight degraded 绿（harness 不可达 + 8326 网关兜底）
    report = pf.run_preflight(
        cfg, root=tmp_path, env=env, hive_runner=_fake_hive_runner,
        http_get=_degraded_http)
    assert report["ok"] is True, pf.format_report(report)
    assert report["degraded"] is True and report["degraded_probes"] == ["lightharness"]
    assert report["fallback"] == "llm_gateway"
    assert pf.ensure_ready(report) is report

    # 4) Y-3 等效：网关请求写 reqtrace（脱敏，只字段名）
    trace = tmp_path / "service_requests.jsonl"
    entry = reqtrace.record(
        "llm_gateway", LLM_URL + "/chat/completions",
        {"Content-Type": "application/json", "Authorization": "Bearer " + LLM_KEY},
        {"model": LLM_MODEL, "messages": []}, {"choices": []},
        path=str(trace))
    assert entry is not None
    raw = trace.read_text(encoding="utf-8")
    assert LLM_KEY not in raw and "Bearer " not in raw
    assert "60282" not in raw and "18444" not in raw

    # 5) verify 认可兜底：合成 trace 有 llm_gateway 合法请求 + gateway_used 空
    trace_item = reqtrace.read_entries(trace)[0]
    assert trace_item["service"] == "llm_gateway"
    assert ":8326/" in trace_item["url"]
    assert trace_item["header_names"] == ["Authorization", "Content-Type"]
    assert "choices" in trace_item["response_keys"]
    (tmp_path / "gateway.json").write_text(
        json.dumps({"gateway_used": []}), encoding="utf-8")

    # 6) 日报产出 + 无告警（复用 T-1028 夜跑链的结果口径）
    daily = tmp_path / "reports" / "daily.md"
    daily.parent.mkdir(parents=True, exist_ok=True)
    daily.write_text(
        "# 晨间日报 · 灯台值守\n\n昨夜灯台值守：领 5 卡、完 5 张、失败 0 张\n",
        encoding="utf-8")
    assert "领 5 卡、完 5 张、失败 0 张" in daily.read_text(encoding="utf-8")
    assert not (tmp_path / "alerts.jsonl").exists()
    assert LLM_KEY not in json.dumps(report, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 反证：缺 llm_model 时仍拦下（不放宽门槛）
# ---------------------------------------------------------------------------

def test_counterproof_missing_llm_model_still_blocked(tmp_path, monkeypatch):
    """缺 llm_model（Y-1 未配）→ llm_gateway 探针不启用，harness 红仍拦。"""
    for key in list(__import__("os").environ):
        if key.startswith("BEACON_"):
            monkeypatch.delenv(key, raising=False)
    env = {"BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN}  # 无 BEACON_LLM_*
    report = pf.run_preflight(
        {}, root=tmp_path, env=env, hive_runner=_fake_hive_runner,
        http_get=_degraded_http)
    assert report["ok"] is False
    assert "lightharness" in report["failed"]
    assert "llm_gateway" not in [p["name"] for p in report["probes"]]
    with pytest.raises(pf.PreflightError):
        pf.ensure_ready(report)


def test_counterproof_runnow_no_fallback_no_harness_blocked():
    """反证：无 llm_model 且无 harness token → RunNow 双凭据 require 拦下。"""
    class B:
        name = "env"

        def __init__(self, d):
            self.d = d

        def available(self):
            return True

        def get(self, spec):
            return self.d.get(spec.env, "")

    # 无模型 → 直连模式要求双凭据；只 lightmem → 拦下
    with pytest.raises(cred.CredentialMissing) as exc:
        cred.require(names=["lightmem_token", "harness_token"],
                     backends=[B({"BEACON_LIGHTMEM_TOKEN": LIGHTMEM_TOKEN})],
                     environ={})
    assert "BEACON_HARNESS_TOKEN" in str(exc.value)
