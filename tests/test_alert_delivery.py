# -*- coding: utf-8 -*-
"""T-1050 · 外部告警通道真送达：飞书/企微协议、真 POST、到达率、去重、脱敏、失败重试。

全部用本地 http.server 起协议兼容接收端（真实网络 POST，不是 mock opener），
接收端只落脱敏审计行（路径密钥/query 已擦除，且记录 secret_leak 标志）。
"""
from __future__ import annotations

import http.server
import json
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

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

_SAFE_TAILS = {"hook", "send", "webhook", "alert", "notify", "v2", "bot",
               "open-apis"}


def _masked_path(path: str) -> str:
    segments = [seg for seg in (path or "").split("/") if seg]
    if segments and segments[-1] not in _SAFE_TAILS:
        segments[-1] = "***"
    return ("/" + "/".join(segments)) if segments else "/"


class Receiver:
    """本地协议兼容接收端：真实 HTTP POST，统计请求并落脱敏日志。"""

    def __init__(self, tmp_path: Path, *, responses=None,
                 default_response=(200, '{"code":0,"msg":"success"}'),
                 forbidden=()):
        self.responses = list(responses or [])
        self.default_response = default_response
        self.forbidden = [str(x) for x in forbidden if str(x)]
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.log_path = tmp_path / "receiver.log"
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8", "replace")
                try:
                    parsed = json.loads(raw) if raw else {}
                except ValueError:
                    parsed = {}
                with outer.lock:
                    idx = len(outer.requests)
                    if idx < len(outer.responses):
                        status, body = outer.responses[idx]
                    else:
                        status, body = outer.default_response
                    outer.requests.append({
                        "path": urlsplit(self.path).path,
                        "query": urlsplit(self.path).query,
                        "headers": dict(self.headers.items()),
                        "raw": raw,
                        "json": parsed,
                        "status": status,
                    })
                body_bytes = str(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)
                msg_type = (parsed.get("msg_type") or parsed.get("msgtype")
                            or parsed.get("type") or "generic")
                leaked = any(secret in raw for secret in outer.forbidden)
                line = (f"POST {_masked_path(urlsplit(self.path).path)} -> "
                        f"{status} kind={msg_type} "
                        f"bytes={len(raw.encode('utf-8'))} "
                        f"secret_leak={'true' if leaked else 'false'}\n")
                with outer.lock:
                    outer.log_path.parent.mkdir(parents=True, exist_ok=True)
                    with outer.log_path.open("a", encoding="utf-8") as fh:
                        fh.write(line)

            def log_message(self, *args):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                      Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def count(self) -> int:
        with self.lock:
            return len(self.requests)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


@pytest.fixture(autouse=True)
def _clean_webhook_env(monkeypatch):
    for key in ("BEACON_ALERT_WEBHOOK", "BEACON_ALERT_TOKEN",
                "BEACON_ALERT_WEBHOOK_TOKEN",
                "BEACON_ALERT_WEBHOOK_PROVIDER"):
        monkeypatch.delenv(key, raising=False)


def test_provider_detection_from_url_and_explicit():
    assert alert.detect_webhook_provider(
        "https://open.feishu.cn/open-apis/bot/v2/hook/xxx") == "feishu"
    assert alert.detect_webhook_provider(
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx") == "wecom"
    assert alert.detect_webhook_provider(
        "http://127.0.0.1:1234/hook") == "generic"
    assert alert.detect_webhook_provider(
        "http://127.0.0.1:1234/anything", "wecom") == "wecom"
    assert alert.detect_webhook_provider(
        "http://127.0.0.1:1234/feishu/hook", "auto") == "feishu"


def test_feishu_critical_real_post_delivery(tmp_path, monkeypatch):
    hook_secret = "feishu-hook-secret-123456"
    token = "feishu-sign-secret-abcdef"
    alerts_path = tmp_path / "alerts.jsonl"
    log_file = tmp_path / "beacon.log"
    snapshot = tmp_path / "state" / "circuit_snapshot_1.json"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text("{}", encoding="utf-8")

    with Receiver(
        tmp_path,
        responses=[(200, '{"code":0,"msg":"success"}')],
        forbidden=[token, hook_secret],
    ) as rx:
        url = (f"http://127.0.0.1:{rx.port}/open-apis/bot/v2/hook/"
               f"{hook_secret}")
        monkeypatch.setenv("BEACON_ALERT_WEBHOOK", url)
        monkeypatch.setenv("BEACON_ALERT_WEBHOOK_TOKEN", token)
        monkeypatch.setenv("BEACON_ALERT_WEBHOOK_PROVIDER", "feishu")
        result = alert.send_alert(
            "critical", "熔断触发", "自动模式已停止",
            alerts_path=alerts_path, log_file=log_file,
            kind="circuit", circuit_open=True,
            snapshot_links={"circuit_snapshot": {
                "path": str(snapshot), "exists": True}},
            actions=["查看熔断快照",
                     "确认根因已修复后执行：beacon circuit recover --operator skywalk"],
            idempotency_key="feishu:critical:1",
            webhook_retry_backoff=0)

    assert rx.count == 1
    assert result["local_ok"] is True
    assert result["deduped"] is False
    assert result["webhook"]["status"] == "sent"
    assert result["webhook"]["provider"] == "feishu"
    assert result["webhook"]["http_status"] == 200
    assert result["webhook"]["attempts"] == 1

    req = rx.requests[0]
    assert req["status"] == 200
    body = req["json"]
    assert body["msg_type"] == "interactive"
    card = body["card"]
    assert card["header"]["template"] == "red"
    title = card["header"]["title"]["content"]
    assert "CRITICAL" in title and "熔断触发" in title
    elements_text = json.dumps(card["elements"], ensure_ascii=False)
    assert "自动模式已停止" in elements_text
    assert "beacon circuit recover --operator skywalk" in elements_text
    assert "feishu:critical:1" in elements_text
    assert "timestamp" in body and "sign" in body
    # token / URL 密钥绝不进消息体
    assert token not in req["raw"]
    assert hook_secret not in req["raw"]
    assert req["headers"].get("Authorization") == f"Bearer {token}"

    # 文件通道兜底仍在 + 日志脱敏
    rec = json.loads(alerts_path.read_text(encoding="utf-8").strip())
    assert rec["level"] == "critical"
    assert rec["idempotency_key"] == "feishu:critical:1"
    beacon_log = log_file.read_text(encoding="utf-8")
    assert "alert.webhook_sent" in beacon_log
    assert '"provider": "feishu"' in beacon_log
    assert token not in beacon_log
    assert hook_secret not in beacon_log
    assert "/open-apis/bot/v2/hook/***" in beacon_log

    rlog = rx.log_path.read_text(encoding="utf-8")
    assert "POST /open-apis/bot/v2/hook/*** -> 200" in rlog
    assert "kind=interactive" in rlog
    assert "secret_leak=false" in rlog
    assert token not in rlog and hook_secret not in rlog


def test_wecom_critical_real_post_delivery(tmp_path, monkeypatch):
    key_secret = "wecom-key-secret-98765"
    token = "wecom-token-xyz-123456"
    alerts_path = tmp_path / "alerts.jsonl"
    log_file = tmp_path / "beacon.log"

    with Receiver(
        tmp_path,
        responses=[(200, '{"errcode":0,"errmsg":"ok"}')],
        forbidden=[token, key_secret],
    ) as rx:
        url = (f"http://127.0.0.1:{rx.port}/cgi-bin/webhook/send"
               f"?key={key_secret}")
        monkeypatch.setenv("BEACON_ALERT_WEBHOOK", url)
        monkeypatch.setenv("BEACON_ALERT_WEBHOOK_TOKEN", token)
        monkeypatch.setenv("BEACON_ALERT_WEBHOOK_PROVIDER", "wecom")
        result = alert.send_alert(
            "critical", "灯台熔断：自动模式已停止", "触发原因：连续失败 3 次",
            alerts_path=alerts_path, log_file=log_file,
            kind="circuit", circuit_open=True,
            actions=["查看熔断快照", "beacon circuit recover --operator skywalk"],
            idempotency_key="wecom:critical:1",
            webhook_retry_backoff=0)

    assert rx.count == 1
    assert result["webhook"]["status"] == "sent"
    assert result["webhook"]["provider"] == "wecom"
    assert result["webhook"]["http_status"] == 200
    req = rx.requests[0]
    body = req["json"]
    assert body["msgtype"] == "markdown"
    content = body["markdown"]["content"]
    assert "### 【CRITICAL】灯台熔断：自动模式已停止" in content
    assert "触发原因：连续失败 3 次" in content
    assert "beacon circuit recover --operator skywalk" in content
    assert "ID: wecom:critical:1" in content
    assert token not in req["raw"]
    assert key_secret not in req["raw"]

    beacon_log = log_file.read_text(encoding="utf-8")
    assert "alert.webhook_sent" in beacon_log
    assert '"provider": "wecom"' in beacon_log
    assert token not in beacon_log
    assert key_secret not in beacon_log
    assert "?key=" not in beacon_log
    rlog = rx.log_path.read_text(encoding="utf-8")
    assert "POST /cgi-bin/webhook/send -> 200" in rlog
    assert "kind=markdown" in rlog
    assert "secret_leak=false" in rlog
    assert token not in rlog and key_secret not in rlog


def test_arrival_rate_and_duplicate_key_dedup(tmp_path):
    n = 6
    hook_secret = "arrival-hook-secret-0001"
    token = "arrival-token-0001"
    alerts_path = tmp_path / "alerts.jsonl"
    log_file = tmp_path / "beacon.log"
    delivered = 0

    with Receiver(
        tmp_path,
        default_response=(200, '{"code":0,"msg":"success"}'),
        forbidden=[token, hook_secret],
    ) as rx:
        url = (f"http://127.0.0.1:{rx.port}/open-apis/bot/v2/hook/"
               f"{hook_secret}")
        for i in range(n):
            result = alert.send_alert(
                "error", f"夜跑失败 #{i}", f"rc={i}",
                alerts_path=alerts_path, log_file=log_file,
                webhook_url=url, webhook_token=token,
                webhook_provider="feishu",
                idempotency_key=f"arrival-{i}",
                webhook_retry_backoff=0)
            assert result["deduped"] is False
            if result["webhook"] and result["webhook"]["status"] == "sent":
                delivered += 1
        assert rx.count == n
        assert delivered == n
        assert delivered / n == 1.0  # 到达率 100%

        keys = [r["json"]["card"]["elements"][-1]["elements"][0]["content"]
                for r in rx.requests]
        assert len(set(keys)) == n
        assert all(f"ID: arrival-{i}" in k for i, k in enumerate(keys))

        # 重复幂等键：去重，不再 POST，接收端计数不变
        dup = alert.send_alert(
            "error", "夜跑失败 #2", "rc=2",
            alerts_path=alerts_path, log_file=log_file,
            webhook_url=url, webhook_token=token,
            webhook_provider="feishu",
            idempotency_key="arrival-2",
            webhook_retry_backoff=0)
        assert dup["deduped"] is True
        assert dup["webhook"] is None
        assert rx.count == n

    assert len(alerts_path.read_text(encoding="utf-8").strip().splitlines()) == n
    rlog = rx.log_path.read_text(encoding="utf-8")
    assert rlog.count(" -> 200 ") == n
    assert "secret_leak=false" in rlog
    assert token not in rlog and hook_secret not in rlog


def test_token_and_url_secret_scrubbed_from_body_record_and_log(tmp_path):
    hook_secret = "redaction-hook-secret-7777"
    token = "redaction-token-7777"
    alerts_path = tmp_path / "alerts.jsonl"
    log_file = tmp_path / "beacon.log"

    with Receiver(
        tmp_path,
        responses=[(200, '{"code":0,"msg":"success"}')],
        forbidden=[token, hook_secret],
    ) as rx:
        url = (f"http://127.0.0.1:{rx.port}/open-apis/bot/v2/hook/"
               f"{hook_secret}")
        result = alert.send_alert(
            "error", f"失败 token={token}", f"请求携带 {token} 与 {hook_secret}",
            alerts_path=alerts_path, log_file=log_file,
            webhook_url=url, webhook_token=token,
            webhook_provider="feishu", idempotency_key="redact-1",
            webhook_retry_backoff=0)

    assert result["webhook"]["status"] == "sent"
    raw = rx.requests[0]["raw"]
    assert token not in raw
    assert hook_secret not in raw
    assert "***" in raw
    rec = json.loads(alerts_path.read_text(encoding="utf-8").strip())
    assert token not in rec["message"] and token not in rec["title"]
    assert "***" in rec["message"]
    beacon_log = log_file.read_text(encoding="utf-8")
    assert token not in beacon_log and hook_secret not in beacon_log
    rlog = rx.log_path.read_text(encoding="utf-8")
    assert "secret_leak=false" in rlog
    assert token not in rlog and hook_secret not in rlog


def test_failure_retry_then_success(tmp_path):
    hook_secret = "retry-hook-secret-5555"
    token = "retry-token-5555"
    alerts_path = tmp_path / "alerts.jsonl"
    log_file = tmp_path / "beacon.log"

    with Receiver(
        tmp_path,
        responses=[
            (500, '{"code":500,"msg":"internal error"}'),
            (502, '{"code":502,"msg":"bad gateway"}'),
            (200, '{"code":0,"msg":"success"}'),
        ],
        forbidden=[token, hook_secret],
    ) as rx:
        url = (f"http://127.0.0.1:{rx.port}/open-apis/bot/v2/hook/"
               f"{hook_secret}")
        result = alert.send_alert(
            "critical", "重试后送达", "前两次 5xx",
            alerts_path=alerts_path, log_file=log_file,
            webhook_url=url, webhook_token=token,
            webhook_provider="feishu", idempotency_key="retry-1",
            webhook_max_attempts=3, webhook_retry_backoff=0.01)

    assert rx.count == 3
    assert result["local_ok"] is True
    assert result["webhook"]["status"] == "sent"
    assert result["webhook"]["attempts"] == 3
    assert result["webhook"]["http_status"] == 200
    beacon_log = log_file.read_text(encoding="utf-8")
    assert beacon_log.count("alert.webhook_retry") == 2
    assert "alert.webhook_sent" in beacon_log
    assert token not in beacon_log and hook_secret not in beacon_log
    rlog = rx.log_path.read_text(encoding="utf-8")
    assert rlog.count(" -> ") == 3
    assert "secret_leak=false" in rlog
    assert token not in rlog and hook_secret not in rlog


def test_failure_exhausted_never_raises_and_logs_redacted(tmp_path):
    hook_secret = "fail-hook-secret-3333"
    token = "fail-token-3333"
    alerts_path = tmp_path / "alerts.jsonl"
    log_file = tmp_path / "beacon.log"

    with Receiver(
        tmp_path,
        default_response=(503, '{"code":503,"msg":"unavailable"}'),
        forbidden=[token, hook_secret],
    ) as rx:
        url = (f"http://127.0.0.1:{rx.port}/open-apis/bot/v2/hook/"
               f"{hook_secret}")
        result = alert.send_alert(
            "error", "通道不可用", f"error token={token}",
            alerts_path=alerts_path, log_file=log_file,
            webhook_url=url, webhook_token=token,
            webhook_provider="feishu", idempotency_key="fail-1",
            webhook_max_attempts=2, webhook_retry_backoff=0)

    assert rx.count == 2
    assert result["local_ok"] is True  # 本地文件通道兜底成功
    assert result["webhook"]["status"] == "failed"
    assert result["webhook"]["attempts"] == 2
    assert result["webhook"]["http_status"] == 503
    assert token not in (result["webhook"].get("error") or "")
    beacon_log = log_file.read_text(encoding="utf-8")
    assert "alert.webhook_failed" in beacon_log
    assert "alert.webhook_retry" in beacon_log
    assert token not in beacon_log and hook_secret not in beacon_log
    assert "/open-apis/bot/v2/hook/***" in beacon_log
    rlog = rx.log_path.read_text(encoding="utf-8")
    assert "secret_leak=false" in rlog
    assert token not in rlog and hook_secret not in rlog
    # 本地告警仍落盘
    assert alerts_path.exists()
    assert len(alerts_path.read_text(encoding="utf-8").strip().splitlines()) == 1


def test_provider_business_error_counts_as_failure_and_retries(tmp_path):
    hook_secret = "biz-hook-secret-2222"
    alerts_path = tmp_path / "alerts.jsonl"
    log_file = tmp_path / "beacon.log"
    with Receiver(
        tmp_path,
        responses=[
            (200, '{"code":19001,"msg":"param invalid"}'),
            (200, '{"code":0,"msg":"success"}'),
        ],
        forbidden=[hook_secret],
    ) as rx:
        url = (f"http://127.0.0.1:{rx.port}/open-apis/bot/v2/hook/"
               f"{hook_secret}")
        result = alert.send_alert(
            "error", "业务码重试", "飞书返回非 0 code",
            alerts_path=alerts_path, log_file=log_file,
            webhook_url=url, webhook_provider="feishu",
            idempotency_key="biz-1", webhook_max_attempts=2,
            webhook_retry_backoff=0)

    assert rx.count == 2
    assert result["webhook"]["status"] == "sent"
    assert result["webhook"]["attempts"] == 2
    beacon_log = log_file.read_text(encoding="utf-8")
    assert "alert.webhook_retry" in beacon_log
    assert "alert.webhook_sent" in beacon_log
    assert hook_secret not in beacon_log
    assert rx.log_path.read_text(encoding="utf-8").count("secret_leak=false") == 2


def test_generic_webhook_payload_backwards_compatible(tmp_path):
    hook_secret = "generic-hook-secret-1111"
    alerts_path = tmp_path / "alerts.jsonl"
    log_file = tmp_path / "beacon.log"
    with Receiver(
        tmp_path,
        default_response=(200, '{"status":"ok"}'),
        forbidden=[hook_secret],
    ) as rx:
        url = f"http://127.0.0.1:{rx.port}/hook/{hook_secret}"
        result = alert.send_alert(
            "warning", "兼容旧通道", "body 仍是 beacon-alert",
            alerts_path=alerts_path, log_file=log_file,
            webhook_url=url, webhook_provider="generic",
            idempotency_key="generic-1", webhook_retry_backoff=0)

    assert result["webhook"]["status"] in ("sent", "ok")
    body = rx.requests[0]["json"]
    assert body["type"] == "beacon-alert"
    assert body["level"] == "warning"
    assert body["title"] == "兼容旧通道"
    assert hook_secret not in rx.requests[0]["raw"]
    assert hook_secret not in log_file.read_text(encoding="utf-8")
