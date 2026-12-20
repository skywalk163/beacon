# -*- coding: utf-8 -*-
"""T-0966：harness_client 直连契约回归测试（全 mock transport，不连真服务）。"""
from __future__ import annotations

import json

import pytest

from beacon.harness_client import (
    AUTH_HEADER_X,
    HarnessClient,
    HarnessError,
    DecomposeParseError,
    strip_code_fence,
)


class FakeTransport:
    """记录每次调用并返回预置 JSON。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, *, url, payload, headers, timeout):
        self.calls.append({"url": url, "payload": payload,
                           "headers": dict(headers), "timeout": timeout})
        if not self.responses:
            return {"choices": [{"message": {"content": "[]"}}]}
        return self.responses.pop(0)


def make_client(transport, **env):
    base_env = {"BEACON_HARNESS_URL": "http://127.0.0.1:60270",
                "BEACON_HARNESS_TOKEN": "tok-test",
                "BEACON_HARNESS_MODEL": "buddy/hy4flash-free"}
    base_env.update(env)
    return HarnessClient(transport=transport, env=base_env)


# ---------------------------------------------------------------------------
# 1) 鉴权头
# ---------------------------------------------------------------------------

def test_default_auth_header_is_x_auth_token():
    t = FakeTransport({"id": "s1"})
    c = make_client(t)
    c.create_session("demo")
    headers = t.calls[0]["headers"]
    assert headers[AUTH_HEADER_X] == "tok-test"
    assert "Authorization" not in headers


def test_bearer_compat_switch_param_and_env():
    t = FakeTransport({"id": "s1"}, {"id": "s2"})
    c1 = make_client(t, BEACON_HARNESS_AUTH="bearer")
    c1.create_session("a")
    assert t.calls[0]["headers"]["Authorization"] == "Bearer tok-test"
    assert AUTH_HEADER_X not in t.calls[0]["headers"]

    t2 = FakeTransport({"id": "s3"})
    c2 = HarnessClient(
        transport=t2, auth_scheme="bearer",
        env={"BEACON_HARNESS_URL": "http://127.0.0.1:60270",
             "BEACON_HARNESS_TOKEN": "tok-test",
             "BEACON_HARNESS_MODEL": "buddy/hy4flash-free"})
    c2.create_session("b")
    assert t2.calls[0]["headers"]["Authorization"] == "Bearer tok-test"


def test_invalid_auth_scheme_rejected():
    with pytest.raises(HarnessError) as ei:
        make_client(FakeTransport(), BEACON_HARNESS_AUTH="bogus")
    assert ei.value.code == "auth_scheme_invalid"


# ---------------------------------------------------------------------------
# 2) URL 缺失明确报错（不再回退 8787）
# ---------------------------------------------------------------------------

def test_missing_url_raises_explicit_error_no_8787_default():
    with pytest.raises(HarnessError) as ei:
        HarnessClient(transport=FakeTransport(), env={})
    err = ei.value
    assert err.code == "url_missing"
    assert "BEACON_HARNESS_URL" in str(err)
    assert "preflight" in str(err)
    assert "8787" in str(err)  # 明确告知不再用错误默认值


def test_url_from_env_used_verbatim():
    t = FakeTransport({"id": "s1"})
    c = make_client(t, BEACON_HARNESS_URL="http://127.0.0.1:60270/")
    c.create_session("x")
    assert c.base_url == "http://127.0.0.1:60270"
    assert t.calls[0]["url"] == "http://127.0.0.1:60270/api/sessions"


# ---------------------------------------------------------------------------
# 3) session_id 透传
# ---------------------------------------------------------------------------

def test_chat_puts_session_id_in_payload():
    t = FakeTransport({"choices": [{"message": {"content": "ok"}}]})
    c = make_client(t)
    msg = c.chat("sess-42", [{"role": "user", "content": "hi"}])
    assert msg["content"] == "ok"
    call = t.calls[0]
    assert call["url"] == "http://127.0.0.1:60270/v1/chat/completions"
    assert call["payload"]["session_id"] == "sess-42"
    assert call["payload"]["messages"][0]["content"] == "hi"


def test_chat_empty_session_id_rejected():
    c = make_client(FakeTransport())
    with pytest.raises(HarnessError) as ei:
        c.chat("", [{"role": "user", "content": "hi"}])
    assert ei.value.code == "session_id_missing"


# ---------------------------------------------------------------------------
# 4) model 走 env / 覆盖 / 缺失报错
# ---------------------------------------------------------------------------

def test_model_from_env_and_chat_override():
    t = FakeTransport({"choices": [{"message": {"content": "a"}}]},
                      {"choices": [{"message": {"content": "b"}}]})
    c = make_client(t)
    c.chat("s1", [{"role": "user", "content": "x"}])
    assert t.calls[0]["payload"]["model"] == "buddy/hy4flash-free"
    c.chat("s1", [{"role": "user", "content": "x"}], model="other/model")
    assert t.calls[1]["payload"]["model"] == "other/model"


def test_missing_model_raises_not_hardcoded_light():
    env = {"BEACON_HARNESS_URL": "http://127.0.0.1:60270"}
    c = HarnessClient(transport=FakeTransport(), env=env)
    assert c.model == ""
    with pytest.raises(HarnessError) as ei:
        c.chat("s1", [{"role": "user", "content": "x"}])
    assert ei.value.code == "model_missing"
    assert "BEACON_HARNESS_MODEL" in str(ei.value)


# ---------------------------------------------------------------------------
# 5) 超时可配
# ---------------------------------------------------------------------------

def test_timeout_default_and_env_override():
    t = FakeTransport({"id": "s1"}, {"id": "s2"})
    c1 = make_client(t)
    c1.create_session("a")
    assert t.calls[0]["timeout"] == 30.0

    t2 = FakeTransport({"id": "s3"})
    c2 = make_client(t2, BEACON_HARNESS_TIMEOUT="7.5")
    c2.create_session("b")
    assert c2.timeout == 7.5
    assert t2.calls[0]["timeout"] == 7.5


def test_timeout_invalid_env_raises():
    with pytest.raises(HarnessError) as ei:
        make_client(FakeTransport(), BEACON_HARNESS_TIMEOUT="abc")
    assert ei.value.code == "timeout_invalid"


# ---------------------------------------------------------------------------
# 6) 围栏剥离 + decompose 结构化错误
# ---------------------------------------------------------------------------

def test_strip_code_fence_variants():
    raw = '```json\n[{"title": "a"}]\n```'
    assert strip_code_fence(raw) == '[{"title": "a"}]'
    assert strip_code_fence('```\n[1,2]\n```') == '[1,2]'
    assert strip_code_fence('  [1,2]  ') == '[1,2]'
    assert strip_code_fence('前言\n```json\n[1]\n```\n后记') == '[1]'
    assert strip_code_fence("") == ""


def test_decompose_strips_fence_and_passes_session_and_model():
    plan = [{"title": "卡1", "verify": "pytest", "paths": ["a.py"]}]
    fenced = "```json\n" + json.dumps(plan, ensure_ascii=False) + "\n```"
    t = FakeTransport(
        {"id": "sess-9"},
        {"choices": [{"message": {"content": fenced}}]},
    )
    c = make_client(t)
    out = c.decompose("目标文本", {"git_log": "abc"})
    assert json.loads(out) == plan
    # 建会话 + 聊天 各一次
    assert len(t.calls) == 2
    chat_payload = t.calls[1]["payload"]
    assert chat_payload["session_id"] == "sess-9"
    assert chat_payload["model"] == "buddy/hy4flash-free"
    # 纯文本直白提示：用户消息不再整段 JSON 包住目标
    user_msg = chat_payload["messages"][1]["content"]
    assert user_msg.startswith("目标：")
    assert "目标文本" in user_msg


def test_decompose_invalid_json_raises_structured_error():
    t = FakeTransport(
        {"id": "sess-1"},
        {"choices": [{"message": {"content": "这不是 JSON"}}]},
    )
    with pytest.raises(DecomposeParseError) as ei:
        make_client(t).decompose("目标", {})
    err = ei.value
    assert err.code == "decompose_invalid_json"
    d = err.to_dict()
    assert d["code"] == "decompose_invalid_json"
    assert "这不是 JSON" in d["raw"]


def test_decompose_non_array_raises_structured_error():
    t = FakeTransport(
        {"id": "sess-1"},
        {"choices": [{"message": {"content": '{"title": "obj"}'}}]},
    )
    with pytest.raises(DecomposeParseError) as ei:
        make_client(t).decompose("目标", {})
    assert ei.value.code == "decompose_not_array"


def test_decompose_empty_content_raises_structured_error():
    t = FakeTransport(
        {"id": "sess-1"},
        {"choices": [{"message": {"content": "   "}}]},
    )
    with pytest.raises(DecomposeParseError) as ei:
        make_client(t).decompose("目标", {})
    assert ei.value.code == "decompose_empty"


def test_decompose_session_create_failure():
    t = FakeTransport({"id": ""})
    with pytest.raises(HarnessError) as ei:
        make_client(t).decompose("目标", {})
    assert ei.value.code == "session_create_failed"