# -*- coding: utf-8 -*-
"""T-0970 · 直连模型网关兜底（beacon/llm_client.py + decompose 回退）测试。

全部 mock，不连真网关 / 真服务。
"""
from __future__ import annotations

import json

import pytest

from beacon import harness_client
from beacon import llm_client


PLAN = [{"title": "补文档A", "repo": "beacon", "verify": "pytest -q tests/"}]


def _fake_llm_transport(content: str):
    def transport(url, payload, headers, timeout):
        assert "Authorization" in headers
        assert payload["messages"][0]["role"] == "system"
        return {"choices": [{"message": {"content": content}}]}
    return transport


# -- llm_client.resolve_config ------------------------------------------

def test_resolve_config_disabled_without_key(tmp_path, monkeypatch):
    monkeypatch.delenv("BEACON_LLM_KEY", raising=False)
    monkeypatch.setenv("BEACON_LLM_KEY_FILE", str(tmp_path / "missing"))
    monkeypatch.setenv("BEACON_LLM_MODEL", "m")
    cfg = llm_client.resolve_config({})
    assert cfg["enabled"] is False
    assert cfg["url"].endswith("8326/v1")


def test_resolve_config_key_file_and_env(monkeypatch, tmp_path):
    keyfile = tmp_path / "key"
    keyfile.write_text("sk-test-123\n", encoding="utf-8")
    cfg = llm_client.resolve_config({
        "BEACON_LLM_URL": "http://127.0.0.1:9/v1",
        "BEACON_LLM_KEY_FILE": str(keyfile),
        "BEACON_LLM_MODEL": "hy4-flash",
        "BEACON_LLM_TIMEOUT": "30",
    })
    assert cfg["enabled"] is True
    assert cfg["key"] == "sk-test-123"
    assert cfg["model"] == "hy4-flash"
    assert cfg["timeout"] == 30.0


def test_chat_not_configured_raises():
    with pytest.raises(llm_client.LLMError) as exc:
        llm_client.chat("s", "u", env={"BEACON_LLM_KEY": "",
                                       "BEACON_LLM_KEY_FILE": "/no/such",
                                       "BEACON_LLM_MODEL": ""})
    assert exc.value.code == "llm_not_configured"


def test_chat_ok_with_transport():
    out = llm_client.chat(
        "sys", "user", env={"BEACON_LLM_KEY": "k", "BEACON_LLM_MODEL": "m"},
        transport=_fake_llm_transport("hello"))
    assert out == "hello"


def test_chat_empty_content_raises():
    with pytest.raises(llm_client.LLMError) as exc:
        llm_client.chat(
            "s", "u", env={"BEACON_LLM_KEY": "k", "BEACON_LLM_MODEL": "m"},
            transport=_fake_llm_transport(""))
    assert exc.value.code == "empty_content"


# -- decompose 兜底 ------------------------------------------------------

class _BoomTransport:
    def __call__(self, *, url, payload, headers, timeout):
        raise harness_client.HarnessError("超时", code="request_error")


class _SessionTransport:
    """create_session 成功，chat 抛错（模拟真服务超时后超时）。"""

    def __init__(self):
        self.calls = 0

    def __call__(self, *, url, payload, headers, timeout):
        self.calls += 1
        if "/api/sessions" in url:
            return {"id": "S-1", "session_id": "S-1"}
        raise harness_client.HarnessError("chat 超时", code="request_error")


def _client(transport, env):
    return harness_client.HarnessClient(
        base_url="http://127.0.0.1:60270", token="t", model="m",
        transport=transport, env=env)


def test_decompose_fallback_to_llm_gateway(monkeypatch):
    env = {"BEACON_HARNESS_URL": "http://127.0.0.1:60270",
           "BEACON_HARNESS_TOKEN": "t", "BEACON_HARNESS_MODEL": "m",
           "BEACON_LLM_KEY": "k", "BEACON_LLM_MODEL": "hy4-flash"}
    client = _client(_SessionTransport(), env)
    monkeypatch.setattr(
        harness_client.llm_mod, "chat",
        lambda system, user, env=None: json.dumps(PLAN, ensure_ascii=False))
    out = client.decompose("目标：补文档", {"repo": "beacon"})
    assert json.loads(out) == PLAN


def test_decompose_raises_when_fallback_disabled():
    env = {"BEACON_HARNESS_URL": "http://127.0.0.1:60270",
           "BEACON_HARNESS_TOKEN": "t", "BEACON_HARNESS_MODEL": "m"}
    # 未配置 BEACON_LLM_*，且默认密钥文件不存在（CI）
    client = _client(_BoomTransport(), dict(env, BEACON_LLM_KEY_FILE="/no/such"))
    with pytest.raises(harness_client.HarnessError):
        client.decompose("目标", {})


def test_decompose_harness_success_skips_fallback(monkeypatch):
    env = {"BEACON_HARNESS_URL": "http://127.0.0.1:60270",
           "BEACON_HARNESS_TOKEN": "t", "BEACON_HARNESS_MODEL": "m",
           "BEACON_LLM_KEY": "k", "BEACON_LLM_MODEL": "m"}
    called = {"llm": 0}

    class _GoodTransport:
        def __call__(self, *, url, payload, headers, timeout):
            if "/api/sessions" in url:
                return {"id": "S-1"}
            assert payload["session_id"] == "S-1"
            return {"choices": [{"message": {
                "content": json.dumps(PLAN, ensure_ascii=False)}}]}

    def _no_llm(*a, **kw):
        called["llm"] += 1
        raise AssertionError("harness 成功时不应走兜底")

    monkeypatch.setattr(harness_client.llm_mod, "chat", _no_llm)
    client = _client(_GoodTransport(), env)
    out = client.decompose("目标", {})
    assert json.loads(out) == PLAN
    assert called["llm"] == 0


# -- 容错解析：extract_json_array ---------------------------------------

def test_extract_json_array_from_prose():
    text = ("好的，以下是分解计划：\n```json\n"
            + json.dumps(PLAN, ensure_ascii=False)
            + "\n```\n如需调整请告知。")
    cleaned = harness_client.strip_code_fence(text)
    out = harness_client.extract_json_array(cleaned)
    assert json.loads(out) == PLAN


def test_extract_json_array_brackets_inside_strings():
    text = ("前言：" + json.dumps(
        [{"title": "含[括号]的标题", "body": "值里有 \"引号[]\" 和 ] }"}],
        ensure_ascii=False) + " 后记")
    out = harness_client.extract_json_array(text)
    assert json.loads(out)[0]["title"] == "含[括号]的标题"


def test_extract_json_array_no_array_returns_original():
    assert harness_client.extract_json_array("没有任何数组") == "没有任何数组"


def test_decompose_tolerates_prose_wrapped_plan(monkeypatch):
    """端到端容错：兜底网关返回带前言的数组也能解析成功。"""
    env = {"BEACON_HARNESS_URL": "http://127.0.0.1:60270",
           "BEACON_HARNESS_TOKEN": "t", "BEACON_HARNESS_MODEL": "m",
           "BEACON_LLM_KEY": "k", "BEACON_LLM_MODEL": "m"}

    class _IntentTextTransport:
        """harness 返回侦察意图文本（非 JSON）→ 触发兜底。"""

        def __call__(self, *, url, payload, headers, timeout):
            if "/api/sessions" in url:
                return {"id": "S-1"}
            return {"choices": [{"message": {"content": "我先侦察项目结构。"}}]}

    wrapped = ("以下是分解计划：\n"
               + json.dumps(PLAN, ensure_ascii=False)
               + "\n以上共 1 张卡。")
    monkeypatch.setattr(
        harness_client.llm_mod, "chat",
        lambda system, user, env=None: wrapped)
    client = _client(_IntentTextTransport(), env)
    out = client.decompose("目标", {})
    assert json.loads(out) == PLAN
