# -*- coding: utf-8 -*-
"""灯台 Beacon · P3-2 看板桥接 tests（复用 hiveteam SSE 协议，只喂数据）。"""
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import dashboard_bridge as db  # noqa: E402

NOW = datetime(2026, 12, 17, 12, 0, 0).astimezone()


# -- SSE 协议格式化 / 解析 ----------------------------------------------

def test_format_functions_match_hiveteam_contract():
    assert db.format_retry() == "retry: 3000\n\n"
    assert db.format_heartbeat() == 'data: {"heartbeat": 1}\n\n'
    frame = db.format_sse_data({"summary": {"counts": {"total": 1}}})
    assert frame.startswith("data: ")
    assert frame.endswith("\n\n")
    assert json.loads(frame[6:]) == {"summary": {"counts": {"total": 1}}}


def test_parse_sse_lines_ignores_retry_comments_and_bad_json():
    lines = [
        "retry: 3000\n",
        "\n",
        ": keepalive\n",
        'data: {"heartbeat": 1}\n',
        "\n",
        "data: not-json\n",
        "\n",
        b'data: {"summary": {"x": 1}}\n',
        b"\n",
    ]
    frames = db.parse_sse_lines(lines)
    assert frames == [{"heartbeat": 1}, {"summary": {"x": 1}}]


def test_parse_sse_lines_multiline_data():
    lines = ['data: {"summary":', 'data:  {"x": 2}}', "", ""]
    assert db.parse_sse_lines(lines) == [{"summary": {"x": 2}}]


# -- HiveTeamSSEClient ------------------------------------------------

class _FakeResp:
    def __init__(self, payload):
        raw = payload if isinstance(payload, (bytes, bytearray)) \
            else json.dumps(payload).encode("utf-8")
        self._raw = raw
        self.closed = False

    def read(self):
        return self._raw

    def close(self):
        self.closed = True


def test_client_iter_frames_reads_stream_url():
    calls = []
    stream = [
        b"retry: 3000\n", b"\n",
        b'data: {"heartbeat": 1}\n', b"\n",
        b'data: {"summary": {"counts": {"total": 5}}}\n', b"\n",
    ]

    def opener(url, timeout):
        calls.append((url, timeout))
        return list(stream)

    client = db.HiveTeamSSEClient("http://hiveteam.local:8500/",
                                  timeout=3.0, opener=opener)
    frames = list(client.iter_frames())
    assert frames == [{"heartbeat": 1},
                      {"summary": {"counts": {"total": 5}}}]
    assert calls[0][0] == "http://hiveteam.local:8500/api/stream"
    assert calls[0][1] == 3.0


def test_client_iter_frames_respects_max_frames_and_closes():
    class Resp:
        def __init__(self):
            self.lines = [
                b'data: {"heartbeat": 1}\n', b"\n",
                b'data: {"summary": {"n": 1}}\n', b"\n",
                b'data: {"summary": {"n": 2}}\n', b"\n"]
            self.closed = False

        def __iter__(self):
            return iter(self.lines)

        def close(self):
            self.closed = True

    resp = Resp()
    client = db.HiveTeamSSEClient("http://h", opener=lambda u, t: resp)
    frames = list(client.iter_frames(max_frames=2))
    assert len(frames) == 2
    assert resp.closed is True


def test_client_fetch_summary_unwraps_and_closes():
    calls = []
    resp = _FakeResp({"summary": {"counts": {"total": 3}, "agents": ["a"]}})

    def opener(url, timeout):
        calls.append(url)
        return resp

    client = db.HiveTeamSSEClient("http://hiveteam.local", opener=opener)
    summary = client.fetch_summary()
    assert summary == {"counts": {"total": 3}, "agents": ["a"]}
    assert calls == ["http://hiveteam.local/api/summary"]
    assert resp.closed is True


def test_client_fetch_summary_plain_object():
    client = db.HiveTeamSSEClient(
        "http://h", opener=lambda u, t: {"counts": {"total": 7}})
    assert client.fetch_summary() == {"counts": {"total": 7}}


# -- 摘要构造 / 合并 ----------------------------------------------------

def test_build_summary_counts_and_fields():
    cards = [
        {"id": "T-1", "state": "done"},
        {"id": "T-2", "state": "claimed"},
        {"id": "T-3", "state": "claimed"},
    ]
    summary = db.build_summary(cards=cards, agents=["teleagent-win"],
                               circuit={"open": True}, now=NOW)
    assert summary["source"] == "beacon"
    assert summary["generated_at"].startswith("2026-12-17T12:00:00")
    assert summary["counts"]["total"] == 3
    assert summary["counts"]["by_state"] == {"done": 1, "claimed": 2}
    assert summary["agents"] == ["teleagent-win"]
    assert summary["circuit"] == {"open": True}
    assert summary["updated_at"].startswith("2026-12-17T12:00:00")


def test_summary_from_hive(tmp_path):
    for tid, state, owner in [
            ("T-0001", "claimed", "agent-a"),
            ("T-0002", "done", "agent-a"),
            ("T-0003", "ready", "")]:
        path = tmp_path / "tasks" / "beacon" / f"{tid}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "---\n"
            f"id: {tid}\ntitle: 卡 {tid}\nstate: {state}\nowner: {owner}\n"
            "---\n", encoding="utf-8")
    summary = db.summary_from_hive(tmp_path, now=NOW)
    assert summary["counts"]["total"] == 3
    assert summary["counts"]["by_state"]["claimed"] == 1
    assert summary["agents"] == ["agent-a"]
    assert summary["cards"][0]["id"] == "T-0001"


def test_merge_summary_keeps_base_and_adds_beacon():
    base = {"counts": {"total": 10}, "agents": ["x"], "generated_at":
            "2026-12-17T11:00:00+08:00"}
    beacon = {"source": "beacon", "updated_at":
              "2026-12-17T12:00:00+08:00", "circuit": {"open": False}}
    merged = db.merge_summary(base, beacon)
    assert merged["counts"] == {"total": 10}
    assert merged["agents"] == ["x"]
    assert merged["beacon"] == beacon
    assert merged["updated_at"] == "2026-12-17T12:00:00+08:00"


# -- DashboardBridge ----------------------------------------------------

def _bridge(**kwargs):
    state = db.build_summary(
        cards=[{"id": "T-1", "state": "claimed"}], now=NOW)
    params = dict(state=state, clock=lambda: NOW)
    params.update(kwargs)
    return db.DashboardBridge(**params)


def test_bridge_publish_updates_snapshot_and_version():
    bridge = _bridge()
    assert bridge.version == 0
    snap = bridge.snapshot()
    assert snap["beacon"]["counts"]["total"] == 1
    bridge.publish(db.build_summary(
        cards=[{"id": "T-1", "state": "done"}], now=NOW))
    assert bridge.version == 1
    assert bridge.snapshot()["beacon"]["counts"]["by_state"] == {"done": 1}
    bridge.update(circuit={"open": True})
    assert bridge.version == 2
    assert bridge.snapshot()["beacon"]["circuit"] == {"open": True}


def test_bridge_iter_frames_retry_summary_heartbeat():
    bridge = _bridge()
    chunks = list(bridge.iter_frames(max_frames=3))
    assert chunks[0] == "retry: 3000\n\n"
    frames = db.parse_sse_lines(chunks[1:])
    assert len(frames) == 3
    assert "summary" in frames[0]
    assert frames[0]["summary"]["beacon"]["source"] == "beacon"
    assert frames[1] == {"heartbeat": 1}
    assert frames[2] == {"heartbeat": 1}


def test_bridge_iter_frames_pushes_on_change_via_on_tick():
    bridge = _bridge()

    def on_tick(b, idx):
        if idx == 2:
            b.publish(db.build_summary(
                cards=[{"id": "T-9", "state": "done"}], now=NOW))

    chunks = list(bridge.iter_frames(max_frames=4, on_tick=on_tick))
    frames = db.parse_sse_lines(chunks[1:])
    assert len(frames) == 4
    assert "summary" in frames[0]
    assert frames[1] == {"heartbeat": 1}
    assert "summary" in frames[2]
    assert frames[2]["summary"]["beacon"]["cards"][0]["id"] == "T-9"
    assert frames[3] == {"heartbeat": 1}


def test_bridge_ingest_and_pull_hiveteam():
    class FakeClient:
        def __init__(self):
            self.pulled = 0

        def fetch_summary(self):
            self.pulled += 1
            return {"counts": {"total": 42}, "agents": ["hive-a"]}

        def iter_frames(self, max_frames=None):
            yield {"heartbeat": 1}
            yield {"summary": {"counts": {"total": 42},
                               "agents": ["hive-a"]}}

    client = FakeClient()
    bridge = _bridge(client=client)
    summary = bridge.pull_hiveteam()
    assert client.pulled == 1
    assert summary["counts"]["total"] == 42
    snap = bridge.snapshot()
    assert snap["counts"]["total"] == 42
    assert snap["agents"] == ["hive-a"]
    assert snap["beacon"]["source"] == "beacon"


def test_bridge_relay_frames_merges_summary_and_forwards_heartbeat():
    class FakeClient:
        def iter_frames(self, max_frames=None):
            yield {"heartbeat": 1}
            yield {"summary": {"counts": {"total": 42},
                               "agents": ["hive-a"]}}

    bridge = _bridge(client=FakeClient())
    chunks = list(bridge.relay_frames(max_frames=2))
    assert chunks[0] == "retry: 3000\n\n"
    frames = db.parse_sse_lines(chunks[1:])
    assert frames[0] == {"heartbeat": 1}
    assert frames[1]["summary"]["counts"]["total"] == 42
    assert frames[1]["summary"]["beacon"]["source"] == "beacon"


def test_bridge_relay_without_client_falls_back_to_summary():
    bridge = _bridge(client=None)
    chunks = list(bridge.relay_frames())
    assert chunks[0] == "retry: 3000\n\n"
    frames = db.parse_sse_lines(chunks[1:])
    assert frames[0]["summary"]["beacon"]["counts"]["total"] == 1


# -- CLI ----------------------------------------------------------------

def test_cli_frames_outputs_sse(capsys):
    rc = db.main(["--frames", "2"])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.startswith("retry: 3000\n\n")
    frames = db.parse_sse_lines(out.split("\n"))
    assert "summary" in frames[0]