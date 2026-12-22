# -*- coding: utf-8 -*-
"""T-0980 · 系统告警 tests（本地 JSONL/日志 + 可选 webhook + 失败不抛异常）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import alert  # noqa: E402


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


class _Resp:
    def __init__(self, body=b'{"ok": true}'):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_send_alert_writes_local_jsonl_and_log(tmp_path, monkeypatch):
    monkeypatch.delenv("BEACON_ALERT_WEBHOOK", raising=False)
    alerts_path = tmp_path / "alerts.jsonl"
    log_path = tmp_path / "beacon.log"
    result = alert.send_alert(
        "error", "run-night 失败", "exit code 1",
        details={"card": "T-1"}, alerts_path=alerts_path, log_file=log_path)
    assert result["local_ok"] is True
    assert result["webhook"] is None
    rec = json.loads(alerts_path.read_text(encoding="utf-8").strip())
    assert rec["level"] == "error"
    assert rec["title"] == "run-night 失败"
    assert rec["details"] == {"card": "T-1"}
    log = log_path.read_text(encoding="utf-8")
    assert '"action": "alert"' in log
    assert "run-night 失败" in log
    assert "alert.webhook" not in log


def test_webhook_success_and_token_not_logged(tmp_path):
    calls = []

    def opener(req, timeout=10):
        calls.append({
            "url": req.full_url,
            "auth": req.headers.get("Authorization", ""),
            "body": json.loads(req.data.decode("utf-8")),
        })
        return _Resp()

    alerts_path = tmp_path / "alerts.jsonl"
    log_path = tmp_path / "beacon.log"
    result = alert.send_alert(
        "warning", "卡片超时", "lease 过期",
        alerts_path=alerts_path, log_file=log_path,
        webhook_url="http://127.0.0.1:9/hook?token=leakme",
        webhook_token="s3cret-alert-token", opener=opener)
    assert result["webhook"]["status"] in ("sent", "ok")
    assert len(calls) == 1
    assert calls[0]["auth"] == "Bearer s3cret-alert-token"
    assert calls[0]["body"]["type"] == "beacon-alert"
    assert calls[0]["body"]["title"] == "卡片超时"
    log = log_path.read_text(encoding="utf-8")
    assert "alert.webhook_sent" in log
    assert "s3cret-alert-token" not in log
    assert "leakme" not in log


def test_webhook_failure_never_raises_and_logs_error(tmp_path):
    def opener(req, timeout=10):
        raise OSError("connection refused token=s3cret-alert-token")

    alerts_path = tmp_path / "alerts.jsonl"
    log_path = tmp_path / "beacon.log"
    result = alert.send_alert(
        "error", "吊灯告警", "webhook 挂了",
        alerts_path=alerts_path, log_file=log_path,
        webhook_url="http://127.0.0.1:9/hook",
        webhook_token="s3cret-alert-token", opener=opener)
    assert result["local_ok"] is True
    assert result["webhook"]["status"] == "failed"
    rec = json.loads(alerts_path.read_text(encoding="utf-8").strip())
    assert rec["title"] == "吊灯告警"
    log = log_path.read_text(encoding="utf-8")
    assert "alert.webhook_failed" in log
    assert "s3cret-alert-token" not in log
    assert "***" in log


def test_cli_alert_main(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("BEACON_ALERT_WEBHOOK", raising=False)
    alerts_path = tmp_path / "alerts.jsonl"
    log_path = tmp_path / "beacon.log"
    rc = alert.main(["--level", "error", "--title", "定时任务失败",
                     "--message", "rc=1", "--alerts-path", str(alerts_path),
                     "--log-file", str(log_path)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["level"] == "error" and out["local_ok"] is True
    assert alerts_path.exists()
    assert "定时任务失败" in log_path.read_text(encoding="utf-8")

# ---------------------------------------------------------------------------
# T-1020：现场快照 / 建议动作 / 升级规则 / 幂等 / 真 webhook 送达
# ---------------------------------------------------------------------------

def test_escalation_two_consecutive_failures_becomes_critical(tmp_path):
    result = alert.send_alert(
        "error", "夜跑连续失败", "第 2 夜仍失败",
        alerts_path=tmp_path / "alerts.jsonl",
        log_file=tmp_path / "beacon.log",
        consecutive_failures=2)
    rec = result["alert"]
    assert rec["level"] == "critical"
    assert rec["base_level"] == "error"
    assert rec["escalation"]["consecutive_failures"] == 2
    assert any("critical" in a for a in rec["actions"])


def test_one_failure_stays_error(tmp_path):
    rec = alert.send_alert(
        "error", "夜跑失败", "", alerts_path=tmp_path / "a.jsonl",
        log_file=tmp_path / "b.log", consecutive_failures=1)["alert"]
    assert rec["level"] == "error"


def test_circuit_trip_is_critical_with_snapshot_and_recover_command(tmp_path):
    snapshot = tmp_path / "state" / "circuit_snapshot_1.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text('{"reason": "连续失败 3 次"}', encoding="utf-8")
    result = alert.alert_circuit_trip(
        {"trip_reason": "连续失败 3 次", "tripped_at": "2026-12-17T10:00:00+08:00",
         "snapshot_path": str(snapshot), "consecutive_failures": 3},
        operator_hint="skywalk",
        alerts_path=tmp_path / "alerts.jsonl",
        log_file=tmp_path / "beacon.log")
    rec = result["alert"]
    assert rec["level"] == "critical"
    assert rec["snapshot_links"]["circuit_snapshot"]["path"] == str(snapshot)
    assert any("beacon circuit recover --operator skywalk" in a
               for a in rec["actions"])
    assert rec["idempotency_key"].startswith("circuit:")
    assert result["deduped"] is False


def test_snapshot_links_discovery(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "circuit_snapshot_20261217.json").write_text("{}", encoding="utf-8")
    night = tmp_path / "reports" / "night-2026-12-17-scheduled"
    night.mkdir(parents=True)
    for name in ("verify_nogateway.json", "verify.json", "preflight.json"):
        (night / name).write_text("{}", encoding="utf-8")
    (tmp_path / "alerts.jsonl").write_text("", encoding="utf-8")
    links = alert.snapshot_links(root=tmp_path)
    assert links["circuit_snapshot"]["exists"] is True
    assert links["verify_nogateway"]["path"].endswith("verify_nogateway.json")
    assert links["preflight"]["path"].endswith("preflight.json")
    assert "alerts" in links


def test_idempotency_key_dedupes_repeated_alert(tmp_path):
    alerts_path = tmp_path / "alerts.jsonl"
    first = alert.send_alert(
        "error", "定时任务失败", "rc=1", alerts_path=alerts_path,
        log_file=tmp_path / "beacon.log", idempotency_key="k-1")
    second = alert.send_alert(
        "error", "定时任务失败", "rc=1", alerts_path=alerts_path,
        log_file=tmp_path / "beacon.log", idempotency_key="k-1")
    assert first["deduped"] is False and second["deduped"] is True
    lines = alerts_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    third = alert.send_alert(
        "error", "定时任务失败", "rc=1", alerts_path=alerts_path,
        log_file=tmp_path / "beacon.log", idempotency_key="k-2")
    assert third["deduped"] is False
    assert len(alerts_path.read_text(encoding="utf-8").strip().splitlines()) == 2


def test_message_scrubbed_of_env_token(tmp_path, monkeypatch):
    monkeypatch.setenv("BEACON_HARNESS_TOKEN", "very-secret-token-123")
    result = alert.send_alert(
        "error", "失败", "request failed with very-secret-token-123",
        alerts_path=tmp_path / "alerts.jsonl",
        log_file=tmp_path / "beacon.log")
    rec = result["alert"]
    assert "very-secret-token-123" not in rec["message"]
    assert "***" in rec["message"]
    assert "very-secret-token-123" not in \
        (tmp_path / "beacon.log").read_text(encoding="utf-8")


def test_mock_webhook_receives_masked_payload(tmp_path):
    import http.server
    import threading

    received: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8")
            received.append({"json": json.loads(body),
                             "auth": self.headers.get("Authorization", ""),
                             "raw": body})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status": "ok"}')

        def log_message(self, *args):  # 静音
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/hook"
        result = alert.send_alert(
            "critical", "熔断触发", "自动模式已停止",
            alerts_path=tmp_path / "alerts.jsonl",
            log_file=tmp_path / "beacon.log",
            webhook_url=url, webhook_token="hook-token-abc",
            kind="circuit", circuit_open=True,
            snapshot_links={"circuit_snapshot": {
                "path": "state/circuit_snapshot_1.json", "exists": True}})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result["webhook"]["status"] in ("sent", "ok")
    assert len(received) == 1
    body = received[0]["json"]
    assert body["type"] == "beacon-alert"
    assert body["level"] == "critical"
    assert body["snapshot_links"]["circuit_snapshot"]["path"].endswith(
        "circuit_snapshot_1.json")
    assert any("circuit recover" in a for a in body["actions"])
    assert received[0]["auth"] == "Bearer hook-token-abc"
    assert "hook-token-abc" not in received[0]["raw"]


def test_circuit_breaker_cli_recover(tmp_path):
    from beacon import circuit_breaker as cb

    state_path = tmp_path / "state" / "circuit_breaker.json"
    log_file = tmp_path / "beacon.log"
    breaker = cb.CircuitBreaker(state_path=state_path, log_file=log_file,
                                snapshot_dir=state_path.parent)
    for _ in range(3):
        breaker.record_failure("夜跑失败")
    assert breaker.is_open is True
    rc = cb.main(["recover", "--operator", "skywalk",
                  "--state", str(state_path), "--log-file", str(log_file)])
    assert rc == 0
    recovered = cb.CircuitBreaker(state_path=state_path, log_file=log_file)
    assert recovered.is_open is False
    assert recovered.state["recovered_by"] == "skywalk"


def test_cli_circuit_recover_subcommand(tmp_path):
    from beacon import cli as cli_mod
    from beacon import circuit_breaker as cb

    state_path = tmp_path / "state" / "circuit_breaker.json"
    breaker = cb.CircuitBreaker(state_path=state_path,
                                log_file=tmp_path / "beacon.log",
                                snapshot_dir=state_path.parent)
    for _ in range(3):
        breaker.record_failure("x")
    rc = cli_mod.main(["circuit", "recover", "--operator", "skywalk",
                       "--state", str(state_path),
                       "--log-file", str(tmp_path / "beacon.log")])
    assert rc == 0
    assert cb.CircuitBreaker(state_path=state_path).is_open is False
