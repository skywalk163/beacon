# -*- coding: utf-8 -*-
"""T-0980 · 系统告警 tests（本地 JSONL/日志 + 可选 webhook + 失败不抛异常）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import alert  # noqa: E402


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
    assert result["webhook"]["status"] == "sent"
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