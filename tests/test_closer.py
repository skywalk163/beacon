# -*- coding: utf-8 -*-
"""灯台 Beacon · 收口器 tests（close/读结果/lightmem 真机 schema 沉淀/目标状态）。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import closer  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402

LIGHTMEM_ENV = {
    "BEACON_LIGHTMEM_TENANT": "tenant-demo",
    "BEACON_LIGHTMEM_USER": "user-demo",
    "BEACON_LIGHTMEM_TOKEN": "token-demo-secret",
}


@pytest.fixture()
def goals_dir(tmp_path):
    d = tmp_path / "goals"
    goals_mod.add_goal(d, "示例目标", owner="skywalk")
    return d


class _Poster:
    def __init__(self, fail: bool = False, fail_exc: BaseException | None = None,
                 legacy_id: bool = False):
        self.calls = []
        self.fail = fail
        self.fail_exc = fail_exc
        self.legacy_id = legacy_id

    def __call__(self, url, payload, token="", timeout=10.0):
        if self.fail_exc is not None:
            raise self.fail_exc
        if self.fail:
            raise RuntimeError("lightmem 不可用")
        self.calls.append({"url": url, "payload": dict(payload),
                           "token": token})
        if self.legacy_id:
            return {"id": f"mem-{len(self.calls):03d}"}
        return {"memory_id": f"mem-{len(self.calls):03d}"}


class _HttpError(Exception):
    def __init__(self, code, msg="error"):
        super().__init__(msg)
        self.code = code


class _Runner:
    def __init__(self, rc=0, out=""):
        self.rc = rc
        self.out = out
        self.calls = []

    def __call__(self, cmd, cwd, timeout=60.0):
        self.calls.append(list(cmd))
        return _Result(self.rc, self.out, "")


class _Result:
    def __init__(self, rc, out, err):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def _result_file(tmp_path, card_id="T-0944", goal_id="G-0001"):
    results = tmp_path / "results"
    results.mkdir(exist_ok=True)
    result = {"goal_id": goal_id, "agent": "teleagent-win",
              "summary": "灯台地基完成", "verify": "verify 0"}
    (results / f"{card_id}.json").write_text(
        json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return results


# -- 结果读取 ----------------------------------------------------------

def test_read_result_json(tmp_path):
    results = _result_file(tmp_path)
    result = closer.read_result(results, "T-0944")
    assert result["goal_id"] == "G-0001"
    assert result["summary"] == "灯台地基完成"


def test_read_result_missing_returns_empty(tmp_path):
    assert closer.read_result(tmp_path, "T-9999") == {}


def test_read_result_corrupt_raises(tmp_path):
    results = tmp_path / "results"
    results.mkdir()
    (results / "T-0944.json").write_text("not-json", encoding="utf-8")
    with pytest.raises(closer.CloserError):
        closer.read_result(results, "T-0944")


def test_list_landed(tmp_path):
    results = _result_file(tmp_path, "T-0944")
    _result_file(tmp_path, "T-0945")
    assert closer.list_landed(results) == ["T-0944", "T-0945"]


# -- lightmem 沉淀（真机 schema）---------------------------------------

def test_persist_memory_payload_real_lightmem_schema(goals_dir):
    goal = goals_mod.show_goal(goals_dir, "G-0001")
    poster = _Poster()
    result = closer.persist_memory("结论 A", goal, poster=poster,
                                   env=LIGHTMEM_ENV)
    # 响应 memory_id 读回
    assert result["memory_id"] == "mem-001"
    call = poster.calls[0]
    payload = call["payload"]
    # 真机 schema 字段名：fact / tenant_id / user_id / memory_kind / visibility /
    # permission.owner / tags；不再发 content
    assert payload["fact"] == "结论 A"
    assert "content" not in payload
    assert payload["tenant_id"] == "tenant-demo"
    assert payload["user_id"] == "user-demo"
    assert payload["memory_kind"] == "fact"
    assert payload["visibility"] == "tenant"
    assert payload["permission"]["owner"] == "skywalk"
    assert payload["tags"] == ["beacon", "G-0001"]
    # token 走 env 注入
    assert call["token"] == "token-demo-secret"


def test_persist_memory_env_injection_from_os(goals_dir, monkeypatch):
    goal = goals_mod.show_goal(goals_dir, "G-0001")
    monkeypatch.setenv("BEACON_LIGHTMEM_TENANT", "t-os")
    monkeypatch.setenv("BEACON_LIGHTMEM_USER", "u-os")
    monkeypatch.setenv("BEACON_LIGHTMEM_TOKEN", "tok-os")
    poster = _Poster()
    closer.persist_memory("结论", goal, poster=poster)
    payload = poster.calls[0]["payload"]
    assert payload["tenant_id"] == "t-os"
    assert payload["user_id"] == "u-os"
    assert poster.calls[0]["token"] == "tok-os"


def test_persist_memory_reads_legacy_id_as_memory_id(goals_dir):
    goal = goals_mod.show_goal(goals_dir, "G-0001")
    result = closer.persist_memory("结论", goal, poster=_Poster(legacy_id=True),
                                   env=LIGHTMEM_ENV)
    assert result["memory_id"] == "mem-001"


@pytest.mark.parametrize("missing_key", [
    "BEACON_LIGHTMEM_TENANT",
    "BEACON_LIGHTMEM_USER",
    "BEACON_LIGHTMEM_TOKEN",
])
def test_persist_memory_missing_env_raises(goals_dir, missing_key):
    goal = goals_mod.show_goal(goals_dir, "G-0001")
    env = dict(LIGHTMEM_ENV)
    env.pop(missing_key)
    with pytest.raises(closer.CloserError) as ei:
        closer.persist_memory("结论", goal, poster=_Poster(), env=env)
    assert ei.value.code == "missing_env"
    assert missing_key in str(ei.value)


def test_persist_memory_422_raises_explicit(goals_dir):
    goal = goals_mod.show_goal(goals_dir, "G-0001")
    with pytest.raises(closer.CloserError) as ei:
        closer.persist_memory(
            "结论", goal, env=LIGHTMEM_ENV,
            poster=_Poster(fail_exc=_HttpError(422, "permission missing")))
    assert ei.value.http_status == 422
    assert ei.value.code == "http_422"
    assert "422" in str(ei.value)


def test_persist_memory_failure_raises(goals_dir):
    goal = goals_mod.show_goal(goals_dir, "G-0001")
    with pytest.raises(closer.CloserError):
        closer.persist_memory("结论", goal, poster=_Poster(fail=True),
                              env=LIGHTMEM_ENV)


# -- close 卡片 ---------------------------------------------------------

def test_close_card_runs_hive_close(tmp_path):
    runner = _Runner()
    assert closer.close_card("T-0944", hive_dir=tmp_path, runner=runner)
    assert "close" in runner.calls[0] and "T-0944" in runner.calls[0]


def test_close_card_idempotent(tmp_path):
    runner = _Runner(0, "T-0944 已经关闭")
    assert closer.close_card("T-0944", hive_dir=tmp_path, runner=runner)


def test_close_card_failure_raises(tmp_path):
    runner = _Runner(1, "boom")
    with pytest.raises(closer.CloserError):
        closer.close_card("T-0944", hive_dir=tmp_path, runner=runner)


# -- 收口全链路 ---------------------------------------------------------

def test_collect_close_full_flow(tmp_path, goals_dir, monkeypatch):
    for k, v in LIGHTMEM_ENV.items():
        monkeypatch.setenv(k, v)
    results = _result_file(tmp_path)
    poster = _Poster()
    runner = _Runner()
    closed = closer.collect_close(
        results, goals_dir, hive_dir=tmp_path, poster=poster,
        runner=runner, log_file=tmp_path / "beacon.log")
    assert len(closed) == 1
    assert closed[0]["card_id"] == "T-0944"
    assert closed[0]["memory_id"] == "mem-001"
    assert closed[0]["closed"] is True
    # close 被调
    assert any("close" in c for c in runner.calls)
    # lightmem 落真机 schema + visibility=tenant
    payload = poster.calls[0]["payload"]
    assert payload["visibility"] == "tenant"
    assert payload["memory_kind"] == "fact"
    assert "fact" in payload and "content" not in payload
    # 目标状态 → done
    goal = goals_mod.show_goal(goals_dir, "G-0001")
    assert goal["status"] == "done"


def test_collect_close_missing_goal_does_not_block(tmp_path, goals_dir):
    results = _result_file(tmp_path, "T-0944", goal_id="G-9999")
    closed = closer.collect_close(
        results, goals_dir, hive_dir="", poster=_Poster(),
        log_file=tmp_path / "beacon.log", env=LIGHTMEM_ENV)
    assert len(closed) == 1  # 目标缺失不阻塞收口清单