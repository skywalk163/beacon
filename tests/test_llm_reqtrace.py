# -*- coding: utf-8 -*-
"""T-1040 · llm_client 网关请求 reqtrace + verify_nogateway 网关兜底判定。

覆盖：
1. llm_client.chat() 成功/失败都写 reqtrace，脱敏（只记字段名，密钥值不落盘）；
2. verify_nogateway 对「合法 8326 模型网关兜底」（harness degraded）判绿，
   报告含 fallback.llm_gateway 段（model / 可达 / 请求条数）；
3. 反证：违规协议翻译兼容网关（60282/18444）、非法 llm_gateway URL 仍判红；
4. 8326 绝不进 GATEWAY_PORTS。

全部合成 fixture，不连真网关。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import llm_client  # noqa: E402
from beacon import reqtrace  # noqa: E402


def _load_module(name: str, filename: str):
    path = ROOT / "scripts" / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


verify_ng = _load_module("verify_nogateway_t1040", "verify_nogateway.py")

LLM_KEY = "sk-super-secret-gateway-key-1234567890"
LLM_URL = "http://127.0.0.1:8326/v1"
LLM_MODEL = "buddy/hy4flash-free"


def _env(trace_path: Path) -> dict:
    return {
        "BEACON_LLM_KEY": LLM_KEY,
        "BEACON_LLM_URL": LLM_URL,
        "BEACON_LLM_MODEL": LLM_MODEL,
        "BEACON_TRACE_PATH": str(trace_path),
    }


def _ok_transport(url, payload, headers, timeout):
    return {"choices": [{"message": {"content": "done"}}]}


# -- 1) llm_client.chat() 写 reqtrace -------------------------------------

def test_chat_success_writes_redacted_trace(tmp_path):
    trace = tmp_path / "requests.jsonl"
    llm_client.chat("sys", "user", env=_env(trace), transport=_ok_transport)
    entries = reqtrace.read_entries(trace)
    assert len(entries) == 1
    e = entries[0]
    assert e["service"] == "llm_gateway"
    assert e["url"] == "http://127.0.0.1:8326/v1/chat/completions"
    assert "Authorization" in e["header_names"]  # reqtrace 保留 header 名原样
    assert "model" in e["payload_keys"] and "messages" in e["payload_keys"]
    assert "choices" in e["response_keys"]
    # 密钥值 / 正文绝不落盘
    text = trace.read_text(encoding="utf-8")
    assert LLM_KEY not in text
    assert "Bearer" not in text
    assert "done" not in text


def test_chat_failure_writes_trace(tmp_path):
    trace = tmp_path / "requests.jsonl"

    def bad_transport(url, payload, headers, timeout):
        return {"choices": []}  # 触发 bad_response LLMError

    with pytest.raises(llm_client.LLMError):
        llm_client.chat("sys", "user", env=_env(trace), transport=bad_transport)
    entries = reqtrace.read_entries(trace)
    assert len(entries) == 1
    assert entries[0]["service"] == "llm_gateway"
    # bad_response 有真实响应 → 记真实响应字段名（choices），不重复记 error
    assert "choices" in entries[0]["response_keys"]
    assert LLM_KEY not in trace.read_text(encoding="utf-8")


def test_chat_http_error_writes_trace(tmp_path):
    from urllib.error import HTTPError
    trace = tmp_path / "requests.jsonl"

    def http_transport(url, payload, headers, timeout):
        raise HTTPError(url, 500, "err", {}, None)

    with pytest.raises(llm_client.LLMError):
        llm_client.chat("sys", "user", env=_env(trace), transport=http_transport)
    entries = reqtrace.read_entries(trace)
    assert len(entries) == 1
    assert entries[0]["response_keys"] == ["error"]


def test_trace_disabled_without_path(tmp_path, monkeypatch):
    env = _env(tmp_path / "x.jsonl")
    env.pop("BEACON_TRACE_PATH")
    monkeypatch.setenv("BEACON_TRACE_PATH", "")
    # 未设置 trace path（显式空 dict 场景）→ 不写文件、不阻塞
    llm_client.chat("sys", "user", env=env, transport=_ok_transport)
    assert not (tmp_path / "x.jsonl").exists()


# -- 2/3) verify_nogateway 网关兜底判定 ----------------------------------

def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _llm_gateway_entry(url: str = LLM_URL + "/chat/completions") -> dict:
    return {
        "service": "llm_gateway",
        "url": url,
        "header_names": ["Content-Type", "Authorization"],
        "payload_keys": ["model", "messages"],
        "response_keys": ["choices"],
    }


def _make_fallback_fixture(tmp_path: Path, *, trace_entries=None,
                           harness_degraded=True, llm_ok=True):
    """基于完整 P0 产物 + harness degraded + llm_gateway trace 的兜底场景。"""
    from test_verify_nogateway import make_fixture, native_trace
    root = make_fixture(tmp_path)
    # 覆盖 preflight：lightharness degraded→llm_gateway，追加 llm_gateway 探针
    pf = json.loads((root / "preflight.json").read_text(encoding="utf-8"))
    for probe in pf["probes"]:
        if probe["name"] == "lightharness":
            probe["ok"] = True
            probe["degraded"] = harness_degraded
            probe["fallback"] = "llm_gateway" if harness_degraded else None
    pf["probes"].append({
        "name": "llm_gateway", "ok": llm_ok,
        "target": LLM_URL, "model": LLM_MODEL, "degraded": False,
    })
    _write_json(root / "preflight.json", pf)
    # trace：用 native（含 harness+lightmem）或自定义（含 llm_gateway）
    entries = trace_entries if trace_entries is not None else (
        [t for t in native_trace() if t["service"] != "lightharness"]
        + [_llm_gateway_entry()])
    (root / "service_requests.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8")
    return root


def test_legal_llm_gateway_fallback_passes(tmp_path):
    """harness degraded + 合法 8326 llm_gateway 兜底 → 绿灯（degraded）。"""
    root = _make_fallback_fixture(tmp_path)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is True, res["reasons"]
    lg = res["nogateway"]["fallback"]["llm_gateway"]
    assert lg["model"] == LLM_MODEL
    assert lg["reachable"] is True
    assert lg["requests"] == 1
    assert lg["legal_requests"] == 1
    assert lg["harness_degraded"] is True
    assert lg["active"] is True


def test_llm_gateway_not_in_gateway_ports():
    assert 8326 not in verify_ng.GATEWAY_PORTS
    assert verify_ng.GATEWAY_PORTS == {60282, 18444}


def test_counterproof_translation_gateway_still_fails(tmp_path):
    """违规协议翻译网关（60282）即便服务名 llm_gateway 也判红。"""
    bad = _llm_gateway_entry("http://127.0.0.1:60282/v1/chat/completions")
    root = _make_fallback_fixture(tmp_path, trace_entries=[
        t for t in [
            {"service": "lightmem", "url": "http://192.168.0.88:18443/memories",
             "header_names": ["Content-Type", "Authorization"],
             "payload_keys": ["tenant_id", "user_id", "memory_kind", "fact",
                              "visibility", "permission", "tags"],
             "response_keys": ["memory_id"]},
            bad,
        ]])
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert any("llm_gateway_url_illegal" in r for r in res["reasons"])


def test_counterproof_illegal_llm_gateway_url_fails(tmp_path):
    """llm_gateway 出现在非 8326 的 URL（如 9999）→ 判红。"""
    bad = _llm_gateway_entry("http://127.0.0.1:9999/v1/chat/completions")
    root = _make_fallback_fixture(tmp_path, trace_entries=[
        {"service": "lightmem", "url": "http://192.168.0.88:18443/memories",
         "header_names": ["Content-Type", "Authorization"],
         "payload_keys": ["tenant_id", "user_id", "memory_kind", "fact",
                          "visibility", "permission", "tags"],
         "response_keys": ["memory_id"]},
        bad,
    ])
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert any("llm_gateway_url_illegal" in r for r in res["reasons"])


def test_no_harness_no_fallback_still_fails(tmp_path):
    """harness 无请求且无 llm_gateway 兜底 → 仍判红（不放宽门槛）。"""
    from test_verify_nogateway import native_trace
    root = _make_fallback_fixture(
        tmp_path, trace_entries=[
            t for t in native_trace() if t["service"] == "lightmem"],
        harness_degraded=False)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert any("no_harness_request_evidence" in r for r in res["reasons"])
