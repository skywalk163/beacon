# -*- coding: utf-8 -*-
"""T-0970 · 零网关证据生产者（beacon/reqtrace.py）与接线测试。

- 脱敏：只写 URL / header 名 / payload·response 字段名，绝不写 token 值；
- 未设置 BEACON_TRACE_PATH 时静默关闭，不产生任何文件；
- harness_client._post / closer._default_poster 真实请求路径自动记录；
- 记录格式与 scripts/verify_nogateway.py 的判据字段严格对齐。
"""
from __future__ import annotations

import json
from pathlib import Path

from beacon import harness_client
from beacon import reqtrace


def _read_lines(path: Path) -> list[dict]:
    return reqtrace.read_entries(path)


# -- 基础行为 ----------------------------------------------------------

def test_record_disabled_without_env(tmp_path, monkeypatch):
    monkeypatch.delenv("BEACON_TRACE_PATH", raising=False)
    target = tmp_path / "service_requests.jsonl"
    out = reqtrace.record("lightharness", "http://127.0.0.1:60270/v1/chat",
                          {"X-Auth-Token": "secret"}, {"model": "m"}, {})
    assert out is None
    assert not target.exists()


def test_record_writes_sanitized_entry(tmp_path, monkeypatch):
    target = tmp_path / "service_requests.jsonl"
    monkeypatch.setenv("BEACON_TRACE_PATH", str(target))
    entry = reqtrace.record(
        "lightharness", "http://127.0.0.1:60270/v1/chat/completions",
        {"Content-Type": "application/json", "X-Auth-Token": "topsecret"},
        {"model": "m", "session_id": "S1", "messages": [{"role": "user"}]},
        {"choices": [{"message": {"content": "秘密内容"}}]})
    assert entry is not None
    lines = _read_lines(target)
    assert len(lines) == 1
    row = lines[0]
    assert row["service"] == "lightharness"
    assert row["url"] == "http://127.0.0.1:60270/v1/chat/completions"
    assert row["header_names"] == ["Content-Type", "X-Auth-Token"]
    assert row["payload_keys"] == ["messages", "model", "session_id"]
    assert row["response_keys"] == ["choices"]
    # 脱敏：整行不含 token 值与业务内容
    raw = target.read_text(encoding="utf-8")
    assert "topsecret" not in raw
    assert "秘密内容" not in raw


def test_record_io_failure_swallowed(tmp_path, monkeypatch, capsys):
    # 目录被文件占位 → mkdir/open 失败也绝不抛异常
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("BEACON_TRACE_PATH", str(blocker / "sub" / "t.jsonl"))
    out = reqtrace.record("lightmem", "http://192.168.0.88:18443/memories",
                          {"Content-Type": "application/json"},
                          {"fact": "f"}, {"memory_id": "m1"})
    assert out is None
    assert "reqtrace" in capsys.readouterr().err


def test_record_explicit_path_overrides_env(tmp_path, monkeypatch):
    monkeypatch.setenv("BEACON_TRACE_PATH", str(tmp_path / "env.jsonl"))
    explicit = tmp_path / "explicit.jsonl"
    reqtrace.record("lightmem", "http://h/memories", {}, {}, {},
                    path=str(explicit))
    assert explicit.exists()
    assert not (tmp_path / "env.jsonl").exists()


# -- 接线：harness_client ----------------------------------------------

class _OkTransport:
    """返回固定 dict 的假 transport（真实路径走 _post 内部，含 trace 接线）。"""

    def __call__(self, *, url, payload, headers, timeout):
        assert "X-Auth-Token" in headers
        return {"choices": [{"message": {"content": "ok"}}]}


def test_harness_client_records_trace(tmp_path, monkeypatch):
    target = tmp_path / "service_requests.jsonl"
    monkeypatch.setenv("BEACON_TRACE_PATH", str(target))
    client = harness_client.HarnessClient(
        base_url="http://127.0.0.1:60270", token="tok-xyz",
        model="buddy/hy4flash-free", transport=_OkTransport(),
        env={})
    client.chat("S-42", [{"role": "user", "content": "你好"}])
    lines = _read_lines(target)
    assert len(lines) == 1
    row = lines[0]
    assert row["service"] == "lightharness"
    assert row["url"] == "http://127.0.0.1:60270/v1/chat/completions"
    assert "X-Auth-Token" in row["header_names"]
    assert "session_id" in row["payload_keys"]
    assert row["response_keys"] == ["choices"]
    assert "tok-xyz" not in target.read_text(encoding="utf-8")


def test_harness_client_no_trace_without_env(tmp_path, monkeypatch):
    monkeypatch.delenv("BEACON_TRACE_PATH", raising=False)
    target = tmp_path / "service_requests.jsonl"
    client = harness_client.HarnessClient(
        base_url="http://127.0.0.1:60270", token="t",
        model="m", transport=_OkTransport(), env={})
    client.chat("S-1", [{"role": "user", "content": "hi"}])
    assert not target.exists()


# -- 接线：closer._default_poster --------------------------------------

def test_default_poster_records_trace(tmp_path, monkeypatch):
    """_default_poster 真实 HTTP 路径记录 trace（opener 打桩）。"""
    target = tmp_path / "service_requests.jsonl"
    monkeypatch.setenv("BEACON_TRACE_PATH", str(target))

    captured = {}

    class _Resp:
        def read(self):
            return json.dumps({"memory_id": "mem-1"}).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_open(req, timeout=None):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        return _Resp()

    import urllib.request
    real_build = urllib.request.build_opener

    def fake_build(*handlers):
        class _Opener:
            def open(self, req, timeout=None):
                return fake_open(req, timeout=timeout)
        return _Opener()

    urllib.request.build_opener = fake_build
    try:
        from beacon.closer import _default_poster
        resp = _default_poster(
            "http://192.168.0.88:18443/memories",
            {"tenant_id": "t", "fact": "f", "visibility": "tenant"},
            token="tok-abc")
    finally:
        urllib.request.build_opener = real_build
    assert resp["memory_id"] == "mem-1"
    row = _read_lines(target)[0]
    assert row["service"] == "lightmem"
    assert row["url"] == "http://192.168.0.88:18443/memories"
    assert "Authorization" in row["header_names"]
    assert "fact" in row["payload_keys"]
    assert "memory_id" in row["response_keys"]
    assert "tok-abc" not in target.read_text(encoding="utf-8")


# -- 与验收器判据对齐 ---------------------------------------------------

def test_trace_entry_passes_verifier_trace_check(tmp_path, monkeypatch):
    """reqtrace 产出的记录喂给 verify_nogateway 的 _check_request_trace 应零缺口。"""
    import importlib.util
    from pathlib import Path as _P

    script = (_P(__file__).resolve().parent.parent / "scripts"
              / "verify_nogateway.py")
    spec = importlib.util.spec_from_file_location("verify_ng", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    target = tmp_path / "service_requests.jsonl"
    monkeypatch.setenv("BEACON_TRACE_PATH", str(target))
    reqtrace.record(
        "lightharness", "http://127.0.0.1:60270/v1/chat/completions",
        {"Content-Type": "application/json", "X-Auth-Token": "s"},
        {"model": "m", "session_id": "S", "messages": []},
        {"choices": []})
    reqtrace.record(
        "lightmem", "http://192.168.0.88:18443/memories",
        {"Content-Type": "application/json", "Authorization": "Bearer s"},
        {"tenant_id": "t", "user_id": "u", "memory_kind": "fact",
         "fact": "f", "visibility": "tenant", "permission": {"owner": "u"},
         "tags": ["beacon"]},
        {"memory_id": "mem-1"})
    reasons = mod._check_request_trace(target.parent)["reasons"]
    assert reasons == []
