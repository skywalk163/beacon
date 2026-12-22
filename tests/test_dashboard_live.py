# -*- coding: utf-8 -*-
"""T-1051 · 看板直连真联通：hiveteam SSE 真订阅 + 灯台状态实时推送端到端。

全部用本地 http.server 起真实的 text/event-stream 服务端（真实 socket 连接），
覆盖：真 SSE 收 summary+heartbeat、字段解析、断线重连、超时可控、灯台状态读取
（orchestrator_state/circuit_breaker/今日夜跑产物）、看板可见文件落盘、可选 POST
推送、脱敏（token/绝对路径不泄漏）、夜跑期间 running→done 的端到端帧变化。
"""
from __future__ import annotations

import http.server
import json
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import dashboard_bridge as db  # noqa: E402


def _with_test_egress_whitelist(fn, prefixes):
    """测试专用：在真实白名单基础上追加测试接收端前缀（仍走真实 data_policy 守卫）。"""
    from beacon import data_policy as _dp

    original = _dp.load_data_residency_config

    def _load(path=None, root=None):
        cfg = dict(original(path=path, root=root))
        entries = list(cfg.get("whitelist") or [])
        entries.append({
            "id": "test-local-receiver", "kind": "webhook",
            "approved": True, "hosts": [], "urls": [],
            "prefixes": [
        'http://127.0.0.1',
        'http://localhost'
            ],
            "allows": ["public", "internal"],
        })
        cfg["whitelist"] = entries
        return cfg

    fn.setattr(_dp, "load_data_residency_config", _load)


@pytest.fixture(autouse=True)
def _allow_test_egress_targets(monkeypatch):
    _with_test_egress_whitelist(monkeypatch, [
        'http://127.0.0.1',
        'http://localhost'
    ])

def _today_label() -> str:
    """当天日期标签，与 dashboard_bridge._day_label() 同口径。"""
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def _night_dir(reports_dir: Path) -> Path:
    """今日夜跑目录（动态当天日期，避免测试与运行日期耦合）。"""
    return reports_dir / f"night-{_today_label()}"


NOW = datetime.now().astimezone().replace(hour=6, minute=0, second=0,
                                          microsecond=0)


def _summary_payload() -> dict:
    return {
        "generated_at": "2026-12-18T06:00:00+00:00",
        "source": "status-file",
        "counts": {
            "ready": 2, "assigned": 1, "running": 1, "submitted": 0,
            "done": 10, "shelved": 1, "blocked": 0, "closed": 1,
            "total": 16,
        },
        "cards": [
            {"id": "T-2001", "state": "running"},
            {"id": "T-2002", "state": "done"},
        ],
        "agents": [
            {"id": "worker-a", "state": "busy", "done": 4},
        ],
        "series": [
            {"date": "2026-12-17", "done": 8},
            {"date": "2026-12-18", "done": 10},
        ],
        "meta": {"version": 3, "online": True},
    }


def _heartbeat_payload() -> dict:
    return {"type": "heartbeat", "ts": 1790000000, "age_s": 1.2,
            "snapshot": True}


class LocalDashboardServer:
    """真实 HTTP 服务端：GET /api/stream (SSE) + GET /api/summary + POST /api/push。"""

    def __init__(self, summary: dict | None = None, *, sse_plans=None,
                 push_response=(200, '{"ok":true}')):
        self.summary = summary or _summary_payload()
        # 每个连接一份 plan，元素: summary / heartbeat / hold
        self.sse_plans = list(sse_plans) if sse_plans is not None else None
        self.push_response = push_response
        self.sse_requests: list[dict] = []
        self.push_requests: list[dict] = []
        self.lock = threading.Lock()
        self.release = threading.Event()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def _send(self, status: int, body: bytes, content_type: str):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                path = urlsplit(self.path).path
                if path == "/api/summary":
                    payload = json.dumps({
                        "summary": outer.summary,
                        "generated_at": outer.summary.get("generated_at"),
                    }, ensure_ascii=False).encode("utf-8")
                    self._send(200, payload, "application/json")
                    return
                if path != "/api/stream":
                    self._send(404, b'{"error":"not found"}', "application/json")
                    return

                with outer.lock:
                    idx = len(outer.sse_requests)
                    outer.sse_requests.append({
                        "path": path,
                        "accept": self.headers.get("Accept", ""),
                        "index": idx,
                    })
                    if outer.sse_plans is None:
                        plan = ["summary", "heartbeat"]
                    elif idx < len(outer.sse_plans):
                        plan = list(outer.sse_plans[idx])
                    else:
                        plan = list(outer.sse_plans[-1])

                self.send_response(200)
                self.send_header("Content-Type",
                                 "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    self.wfile.write(b"retry: 3000\n\n")
                    self.wfile.flush()
                    for item in plan:
                        if item == "hold":
                            outer.release.wait(2.0)
                            break
                        if item == "sleep":
                            time.sleep(0.05)
                            continue
                        if item == "summary":
                            frame = {"summary": outer.summary}
                        elif item == "heartbeat":
                            frame = _heartbeat_payload()
                        else:
                            frame = {"type": "other"}
                        chunk = (db.format_sse_data(frame)).encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        time.sleep(0.01)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_POST(self):  # noqa: N802
                path = urlsplit(self.path).path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8", "replace")
                try:
                    parsed = json.loads(raw) if raw else {}
                except ValueError:
                    parsed = {}
                with outer.lock:
                    outer.push_requests.append({
                        "path": path,
                        "headers": dict(self.headers.items()),
                        "raw": raw,
                        "json": parsed,
                    })
                status, body = outer.push_response
                self._send(status, str(body).encode("utf-8"), "application/json")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                      Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def sse_count(self) -> int:
        with self.lock:
            return len(self.sse_requests)

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ("BEACON_DASHBOARD_PUSH_URL", "BEACON_DASHBOARD_PUSH_TOKEN"):
        monkeypatch.delenv(key, raising=False)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _prepare_root(tmp_path: Path, *, running: bool = True) -> Path:
    root = tmp_path / "data"
    night = _night_dir(root / "reports")
    night.mkdir(parents=True, exist_ok=True)
    if running:
        _write_json(night / "preflight.json", {"ok": True})
    else:
        _write_json(night / "run_night.json", {
            "ok": True, "stop_reason": "goals_done", "iterations": 3,
            "stats": {"claimed": 5, "done": 4, "failed": 1},
        })
        _write_json(night / "verify_nogateway.json", {"ok": True})
    _write_json(root / "state" / "orchestrator.json", {
        "published": {
            "D-1": {"card_id": "T-1001", "status": "published",
                    "agent": "worker-a"},
            "D-2": {"card_id": "T-1002", "status": "published",
                    "agent": "worker-a"},
            "D-3": {"card_id": "T-1003", "status": "lost"},
        },
        "closed": ["T-1003"],
        "updated_at": "2026-12-18T05:58:00+08:00",
    })
    _write_json(root / "state" / "circuit_breaker.json", {
        "open": True,
        "auto_mode": False,
        "consecutive_failures": 3,
        "failures_total": 9,
        "alerts": 2,
        "tripped_at": "2026-12-18T05:50:00+08:00",
        "trip_reason": "连续失败 3 次（token=live-secret-abc at "
                       "/Users/skywalk/private/beacon.log）",
        "thresholds": {"max_consecutive_failures": 3},
    })
    return root


def test_collect_real_sse_summary_and_heartbeat_fields():
    summary = _summary_payload()
    with LocalDashboardServer(summary) as srv:
        client = db.HiveTeamSSEClient(srv.url, timeout=3.0,
                                      max_retries=0, retry_backoff=0)
        res = client.collect_frames(timeout=3.0, max_frames=2)

    assert res["ok"] is True
    assert res["frame_count"] == 2
    assert res["summary_count"] == 1
    assert res["heartbeat_count"] == 1
    assert res["attempts"] == 1 and res["reconnects"] == 0
    assert res["errors"] == []
    assert res["stream_url"] == f"{srv.url}/api/stream"
    assert res["summary"]["counts"]["total"] == 16
    fields = res["summary_fields"]
    assert {"counts", "cards", "agents", "series", "meta"} <= set(fields)
    assert fields["counts"]["done"] == 10
    assert fields["cards"][0]["id"] == "T-2001"
    assert fields["agents"][0]["id"] == "worker-a"
    assert fields["series"][-1]["date"] == "2026-12-18"
    assert fields["meta"]["version"] == 3
    assert db.frame_kind(res["frames"][0]) == "summary"
    assert db.frame_kind(res["frames"][1]) == "heartbeat"
    assert res["heartbeat"]["type"] == "heartbeat"
    assert srv.sse_count == 1
    assert srv.sse_requests[0]["path"] == "/api/stream"
    assert "text/event-stream" in srv.sse_requests[0]["accept"]


def test_collect_reconnects_after_stream_drop():
    plans = [["summary"], ["heartbeat"]]
    with LocalDashboardServer(_summary_payload(), sse_plans=plans) as srv:
        client = db.HiveTeamSSEClient(srv.url, timeout=3.0,
                                      max_retries=2, retry_backoff=0.01)
        res = client.collect_frames(timeout=3.0, max_frames=2,
                                    max_retries=2, retry_backoff=0.01)

    assert res["ok"] is True
    assert res["summary_count"] == 1
    assert res["heartbeat_count"] == 1
    assert res["attempts"] == 2
    assert res["reconnects"] == 1
    assert srv.sse_count == 2
    assert res["summary"]["counts"]["total"] == 16


def test_collect_timeout_and_retries_are_bounded():
    with LocalDashboardServer(_summary_payload(),
                              sse_plans=[["summary", "hold"]]) as srv:
        client = db.HiveTeamSSEClient(srv.url, timeout=0.25,
                                      max_retries=1, retry_backoff=0.01)
        started = time.monotonic()
        res = client.collect_frames(timeout=0.6, max_frames=2,
                                    max_retries=1, retry_backoff=0.01)
        elapsed = time.monotonic() - started

    assert res["ok"] is False
    assert res["summary_count"] >= 1
    assert res["heartbeat_count"] == 0
    assert res["attempts"] <= 2
    assert res["reconnects"] <= 1
    assert res["errors"]
    assert elapsed < 2.0
    assert srv.sse_count >= 1


def test_beacon_state_reads_orchestrator_circuit_and_night_progress(monkeypatch):
    monkeypatch.setenv("BEACON_LIVE_TEST_TOKEN", "topsecret-token-xyz")
    tmp = Path(__file__).parent
    # 使用 pytest tmp_path 由夹具注入，见下方封装以避免全局 state 污染
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        root = _prepare_root(Path(td), running=True)
        state = db.beacon_state_from_files(root, now=NOW)
        assert state["source"] == "beacon"
        assert state["phase"] == "running"
        assert state["night"]["date"] == _today_label()
        assert state["night"]["dir"] == f"night-{_today_label()}"
        assert state["night"]["preflight_ok"] is True
        assert state["progress"]["phase"] == "running"
        assert state["orchestrator"]["published"] == 3
        assert state["orchestrator"]["closed"] == 1
        assert state["orchestrator"]["in_flight_count"] == 2
        assert sorted(c["id"] for c in state["in_flight"]) == ["T-1001",
                                                               "T-1002"]
        assert all(c["source"] == "orchestrator" for c in state["in_flight"])
        assert all("agent" not in c for c in state["in_flight"])
        circuit = state["circuit"]
        assert circuit["open"] is True
        assert circuit["auto_mode"] is False
        assert circuit["consecutive_failures"] == 3
        assert circuit["alerts"] == 2
        assert circuit["thresholds"]["max_consecutive_failures"] == 3
        dumped = json.dumps(state, ensure_ascii=False)
        assert "live-secret-abc" not in dumped
        assert "topsecret-token-xyz" not in dumped
        assert str(root) not in dumped
        assert "/Users/skywalk" not in dumped

        # 夜跑完成：run_night.json + verify_nogateway.json 落盘 → done + 进度统计
        night = _night_dir(root / "reports")
        _write_json(night / "run_night.json", {
            "ok": True, "stop_reason": "goals_done", "iterations": 3,
            "stats": {"claimed": 5, "done": 4, "failed": 1},
        })
        _write_json(night / "verify_nogateway.json", {"ok": True})
        done = db.beacon_state_from_files(root, now=NOW)
        assert done["phase"] == "done"
        assert done["night"]["ok"] is True
        assert done["night"]["verify_ok"] is True
        assert done["night"]["stop_reason"] == "goals_done"
        assert done["progress"] == {
            "phase": "done", "claimed": 5, "done": 4, "failed": 1,
            "iterations": 3,
        }

        # run_night.json ok=false → failed
        _write_json(night / "run_night.json", {"ok": False, "stats": {}})
        failed = db.beacon_state_from_files(root, now=NOW)
        assert failed["phase"] == "failed"

        # 无今日夜跑目录 → idle
        empty_root = Path(td) / "empty"
        empty_root.mkdir()
        idle = db.beacon_state_from_files(empty_root, now=NOW)
        assert idle["phase"] == "idle"
        assert idle["night"]["exists"] is False
        assert idle["circuit"]["open"] is False
        assert idle["circuit"]["auto_mode"] is True


def test_publish_writes_visible_files_and_posts_without_leaking_token(tmp_path):
    root = _prepare_root(tmp_path, running=True)
    token = "dashboard-push-secret-8888"
    summary = _summary_payload()
    with LocalDashboardServer(summary) as srv:
        result = db.publish_beacon_state(
            root, base_summary=summary, push_url=f"{srv.url}/api/push",
            push_token=token, log_file=root / "beacon.log", now=NOW)

    assert result["ok"] is True
    assert result["mode"] == "http"
    assert result["phase"] == "running"
    assert result["http"]["status"] == "sent"
    assert result["http"]["http_status"] == 200
    assert result["http"]["url"].endswith("/api/push")
    req = srv.push_requests[0]
    assert req["path"] == "/api/push"
    body = req["json"]
    assert body["summary"]["counts"]["total"] == 16
    assert body["summary"]["beacon"]["phase"] == "running"
    assert body["summary"]["beacon"]["in_flight"][0]["id"] == "T-1001"
    assert body["summary"]["beacon"]["circuit"]["open"] is True
    assert req["headers"]["Authorization"] == f"Bearer {token}"
    assert token not in req["raw"]

    json_path = root / "reports" / "beacon_live.json"
    sse_path = root / "reports" / "beacon_live.sse"
    assert json_path.exists() and sse_path.exists()
    snapshot = json.loads(json_path.read_text(encoding="utf-8"))
    assert snapshot["summary"]["counts"]["done"] == 10
    assert snapshot["summary"]["beacon"]["phase"] == "running"
    assert snapshot["beacon"]["progress"]["phase"] == "running"
    sse_text = sse_path.read_text(encoding="utf-8")
    assert sse_text.startswith("retry: 3000")
    frames = db.parse_sse_lines(sse_text.splitlines())
    assert len(frames) == 1
    assert frames[0]["summary"]["beacon"]["phase"] == "running"
    assert frames[0]["summary"]["counts"]["total"] == 16

    # 公开面文件/日志不含 token、URL 密钥、绝对路径
    for text in (json_path.read_text(encoding="utf-8"), sse_text,
                 (root / "beacon.log").read_text(encoding="utf-8")):
        assert token not in text
        assert "live-secret-abc" not in text
        assert str(root) not in text
        assert "/Users/skywalk" not in text
    log_text = (root / "beacon.log").read_text(encoding="utf-8")
    assert "dashboard.publish" in log_text
    assert '"mode": "http"' in log_text


def test_publish_without_endpoint_uses_file_channel_and_failure_falls_back(tmp_path):
    root = _prepare_root(tmp_path, running=True)
    summary = _summary_payload()
    result = db.publish_beacon_state(root, base_summary=summary, now=NOW)
    assert result["mode"] == "file"
    assert result["http"] is None
    assert (root / "reports" / "beacon_live.sse").exists()

    # push 端点返回 503：不抛异常，回落文件通道
    with LocalDashboardServer(summary,
                              push_response=(503, '{"error":"down"}')) as srv:
        fallback = db.publish_beacon_state(
            root, base_summary=summary, push_url=f"{srv.url}/api/push",
            push_token="push-secret-fallback", now=NOW)
    assert fallback["ok"] is True
    assert fallback["mode"] == "file_fallback"
    assert fallback["http"]["status"] == "failed"
    assert fallback["http"]["http_status"] == 503
    assert (root / "reports" / "beacon_live.json").exists()
    assert "push-secret-fallback" not in json.dumps(fallback,
                                                     ensure_ascii=False)


def test_end_to_end_night_run_running_to_done_in_dashboard_sse_frames(tmp_path):
    root = _prepare_root(tmp_path, running=True)
    reports_dir = root / "reports"
    now_holder = [NOW]
    summary = _summary_payload()

    with LocalDashboardServer(summary) as srv:
        live = db.LiveDashboardBridge(
            root, hiveteam_url=srv.url, reports_dir=reports_dir,
            now_fn=lambda: now_holder[0], max_retries=0, retry_backoff=0)

        # 1) 真订阅 hiveteam SSE，收 summary + heartbeat
        collect = live.collect_hiveteam(timeout=3.0, max_frames=2)
        assert collect["ok"] is True
        assert collect["summary_fields"]["counts"]["total"] == 16
        assert collect["heartbeat_count"] == 1

        # 2) 夜跑进行中：running
        rec1 = live.refresh()
        assert rec1["phase"] == "running"
        sse_path = reports_dir / "beacon_live.sse"
        frames1 = db.parse_sse_lines(sse_path.read_text(encoding="utf-8").splitlines())
        b1 = frames1[0]["summary"]
        assert b1["counts"]["total"] == 16  # hiveteam 基底保留
        assert b1["beacon"]["phase"] == "running"
        assert b1["beacon"]["in_flight"][0]["id"] == "T-1001"
        assert b1["beacon"]["circuit"]["open"] is True
        relay1 = db.parse_sse_lines(
            "".join(live.bridge.relay_frames(max_frames=2)).splitlines())
        relay_summary1 = [f["summary"] for f in relay1 if "summary" in f][0]
        assert relay_summary1["beacon"]["phase"] == "running"

        # 3) 夜跑结束：写今日夜跑产物 → done
        night = _night_dir(reports_dir)
        _write_json(night / "run_night.json", {
            "ok": True, "stop_reason": "goals_done", "iterations": 3,
            "stats": {"claimed": 5, "done": 5, "failed": 0},
        })
        _write_json(night / "verify_nogateway.json", {"ok": True})
        now_holder[0] = NOW + timedelta(minutes=12)

        rec2 = live.refresh()
        assert rec2["phase"] == "done"
        frames2 = db.parse_sse_lines(sse_path.read_text(encoding="utf-8").splitlines())
        b2 = frames2[0]["summary"]
        assert b2["beacon"]["phase"] == "done"
        assert b2["beacon"]["progress"]["done"] == 5
        assert b2["beacon"]["night"]["verify_ok"] is True
        assert b2["beacon"]["night"]["stop_reason"] == "goals_done"
        relay2 = db.parse_sse_lines(
            "".join(live.bridge.relay_frames(max_frames=2)).splitlines())
        relay_summary2 = [f["summary"] for f in relay2 if "summary" in f][0]
        assert relay_summary2["beacon"]["phase"] == "done"
        assert relay_summary2["beacon"]["progress"]["done"] == 5

        # 4) 历史帧文件完整记录 running→done
        history_path = reports_dir / "beacon_live_history.jsonl"
        history = [json.loads(line) for line in
                   history_path.read_text(encoding="utf-8").splitlines()]
        assert [item["phase"] for item in history] == ["running", "done"]
        assert [item["summary"]["beacon"]["phase"] for item in history] == [
            "running", "done"]
        assert {"from": "running", "to": "done",
                "ts": (NOW + timedelta(minutes=12)).isoformat(timespec="seconds"),
                } in live.transitions
        assert live.phases == ["running", "done"]
        assert live.bridge.version >= 2
        assert srv.sse_count >= 3  # collect + 2 次 relay
        assert srv.sse_requests[0]["path"] == "/api/stream"


def test_cli_live_subscribes_and_publishes_json(tmp_path, capsys):
    root = _prepare_root(tmp_path, running=True)
    with LocalDashboardServer(_summary_payload()) as srv:
        rc = db.main([
            "--live", "--root", str(root), "--hiveteam-url", srv.url,
            "--frames", "2", "--timeout", "3",
            "--reports-dir", str(root / "reports"),
            "--max-retries", "0",
        ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["live"] is True
    assert out["collect"]["ok"] is True
    assert out["collect"]["frame_count"] == 2
    assert out["collect"]["heartbeat_count"] == 1
    assert out["phases"] == ["running"]
    assert out["publishes"][0]["phase"] == "running"
    assert out["publishes"][0]["published"]["mode"] == "file"
    assert (root / "reports" / "beacon_live.json").exists()
    assert (root / "reports" / "beacon_live.sse").exists()
