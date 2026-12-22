# -*- coding: utf-8 -*-
"""T-1180 · V14/S-1 数据分级正式熔断接入真外发路径 tests。

硬验收：
- 机密 / 非白名单目标在 report / dashboard / alert 三条外发路径 100% 拒发
  （0 成功）且 100% 审计（egress.denied + 路径 blocked 事件）；
- 白名单目标放行且请求行为与旧版一致（payload/header 不漂移）；
- 守卫失败（抛异常）不抛给调用方、0 次中断夜跑，只记审计并失败闭合；
- 文件落盘路径不受看板推送守卫影响；
- 反证：去掉任一外发守卫，对应断言必须红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from beacon import alert as alert_mod  # noqa: E402
from beacon import dashboard_bridge as db  # noqa: E402
from beacon import data_policy as dp  # noqa: E402
from beacon import report as report_mod  # noqa: E402

# config/data_residency.yaml 中已审批白名单目标（public/internal）
FEISHU_OK = "https://open.feishu.cn/open-apis/bot/v2/hook/approved-beacon-ops"
WECOM_OK = ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=approved-beacon-ops")
GATEWAY = "http://127.0.0.1:8326/v1/chat/completions"
EVIL = "https://evil.example.com/exfil/upload"


class _Resp:
    status = 200

    def __init__(self, body: bytes = b'{"ok": true}'):
        self._body = body

    def read(self):
        return self._body

    def getcode(self):
        return 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _SpyOpener:
    def __init__(self, body: bytes = b'{"ok": true}'):
        self.calls: list[dict] = []
        self._body = body

    def __call__(self, req, *args, **kwargs):
        data = getattr(req, "data", b"") or b""
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            parsed = None
        self.calls.append({
            "url": getattr(req, "full_url", ""),
            "method": getattr(req, "get_method", lambda: "")() or "",
            "headers": dict(getattr(req, "headers", {}) or {}),
            "body": parsed,
        })
        return _Resp(self._body)


class _RaisingOpener:
    def __init__(self):
        self.calls = 0

    def __call__(self, req, *args, **kwargs):
        self.calls += 1
        raise OSError("connection refused")


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


def _actions(path: Path) -> list[str]:
    return [str(e.get("action") or "") for e in _read_jsonl(path)]


# ---------------------------------------------------------------------------
# 1) 日报 webhook（report.send_webhook / write_daily）
# ---------------------------------------------------------------------------

def test_report_webhook_non_whitelisted_blocked_and_audited(tmp_path):
    opener = _SpyOpener()
    log = tmp_path / "beacon.log"
    res = report_mod.send_webhook(
        {"claimed": 1, "done": 1, "failed": 0}, ["完成"], url=EVIL,
        token="secret-token-xyz", opener=opener, log_file=log)
    assert res["status"] == "blocked" and res["blocked"] is True
    assert res["allow"] is False and res["decision"] == "deny"
    assert res["reason"] == "target_not_whitelisted"
    assert opener.calls == []                    # 0 成功外发
    actions = _actions(log)
    assert "egress.denied" in actions
    assert "report.webhook_blocked" in actions
    text = log.read_text(encoding="utf-8")
    assert "secret-token-xyz" not in text
    assert "egress.allowed" not in actions


def test_report_webhook_confidential_blocked_even_whitelisted(tmp_path):
    opener = _SpyOpener()
    log = tmp_path / "beacon.log"
    res = report_mod.send_webhook(
        {"claimed": 2}, ["机密结论"], url=FEISHU_OK, opener=opener,
        log_file=log, data_class="confidential")
    assert res["status"] == "blocked"
    assert res["reason"] == "confidential_egress_forbidden"
    assert res["data_class"] == "confidential"
    assert opener.calls == []
    actions = _actions(log)
    assert "egress.denied" in actions and "report.webhook_blocked" in actions


def test_report_webhook_whitelisted_allowed_same_behavior(tmp_path):
    opener = _SpyOpener()
    log = tmp_path / "beacon.log"
    res = report_mod.send_webhook(
        {"claimed": 3, "done": 2, "failed": 1}, ["完成 A"],
        url=FEISHU_OK, token="tok-whitelisted", suggestions=["继续 B"],
        opener=opener, log_file=log)
    assert res["status"] == "sent"
    assert len(opener.calls) == 1
    call = opener.calls[0]
    assert call["url"] == FEISHU_OK
    assert call["method"] == "POST"
    assert call["headers"].get("Authorization") == "Bearer tok-whitelisted"
    assert call["body"]["type"] == "beacon-daily-report"
    assert call["body"]["stats"] == {"claimed": 3, "done": 2, "failed": 1}
    assert call["body"]["conclusions"] == ["完成 A"]
    assert call["body"]["suggestions"] == ["继续 B"]
    assert "digest" in call["body"]
    actions = _actions(log)
    assert "egress.allowed" in actions
    assert "report.webhook_sent" in actions
    assert "egress.denied" not in actions


def test_report_guard_failure_does_not_break_write_daily(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BEACON_REPORT_WEBHOOK", raising=False)

    def _boom(*args, **kwargs):
        raise RuntimeError("guard internal failure")

    monkeypatch.setattr(dp, "guard_report_export", _boom)
    opener = _SpyOpener()
    out = report_mod.write_daily(
        tmp_path / "reports" / "daily.md",
        {"claimed": 1, "done": 1, "failed": 0}, ["ok"],
        webhook_url=FEISHU_OK, opener=opener)
    assert out.exists()                          # 夜跑/晨报落盘不中断
    assert opener.calls == []                    # 守卫失败 → 失败闭合拒发
    log = tmp_path / "beacon.log"
    actions = _actions(log)
    assert "report.egress_guard_failed" in actions
    assert "egress.allowed" not in actions


def test_report_webhook_confidential_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("BEACON_REPORT_DATA_CLASS", "机密")
    opener = _SpyOpener()
    log = tmp_path / "beacon.log"
    res = report_mod.send_webhook(
        {"claimed": 1}, ["x"], url=WECOM_OK, opener=opener, log_file=log)
    assert res["status"] == "blocked"
    assert res["reason"] == "confidential_egress_forbidden"
    assert opener.calls == []


# ---------------------------------------------------------------------------
# 2) 看板状态推送（dashboard_bridge.publish_beacon_state POST 分支）
# ---------------------------------------------------------------------------

def _publish_kwargs(tmp_path, push_url, opener=None, **over):
    root = tmp_path / "root"
    root.mkdir(parents=True, exist_ok=True)
    kw = {
        "root": root,
        "state": {"phase": "running", "source": "beacon",
                  "updated_at": "2026-12-22T00:00:00+08:00"},
        "base_summary": {"counts": {"total": 1, "done": 1}},
        "push_url": push_url, "push_token": "push-secret-token",
        "opener": opener, "log_file": root / "beacon.log",
        "now": __import__("datetime").datetime(
            2026, 12, 22, 0, 0, 0,
            tzinfo=__import__("datetime").timezone.utc),
    }
    kw.update(over)
    return root, kw


def test_dashboard_push_non_whitelisted_blocked_files_intact(tmp_path):
    opener = _SpyOpener()
    root, kw = _publish_kwargs(tmp_path, EVIL, opener=opener)
    res = db.publish_beacon_state(**kw)
    assert res["ok"] is True
    assert res["mode"] == "file_fallback"
    assert res["http"]["status"] == "blocked"
    assert res["http"]["blocked"] is True
    assert res["http"]["reason"] == "target_not_whitelisted"
    assert opener.calls == []                    # 0 成功 POST
    # 文件落盘路径不受影响
    assert Path(res["files"]["json"]).is_file()
    assert Path(res["files"]["sse"]).is_file()
    snap = json.loads(Path(res["files"]["json"]).read_text(encoding="utf-8"))
    assert snap["summary"]["beacon"]["phase"] == "running"
    log = root / "beacon.log"
    actions = _actions(log)
    assert "egress.denied" in actions
    assert "dashboard.push_blocked" in actions
    assert "dashboard.publish" in actions
    text = log.read_text(encoding="utf-8")
    assert "push-secret-token" not in text


def test_dashboard_push_confidential_blocked_even_whitelisted(tmp_path):
    opener = _SpyOpener()
    root, kw = _publish_kwargs(tmp_path, FEISHU_OK, opener=opener,
                               data_class="confidential")
    res = db.publish_beacon_state(**kw)
    assert res["http"]["status"] == "blocked"
    assert res["http"]["reason"] == "confidential_egress_forbidden"
    assert opener.calls == []
    assert Path(res["files"]["json"]).is_file()


def test_dashboard_push_whitelisted_posts_same_payload(tmp_path):
    opener = _SpyOpener()
    root, kw = _publish_kwargs(tmp_path, FEISHU_OK, opener=opener)
    res = db.publish_beacon_state(**kw)
    assert res["mode"] == "http" and res["http"]["status"] == "sent"
    assert len(opener.calls) == 1
    call = opener.calls[0]
    assert call["url"] == FEISHU_OK
    assert call["method"] == "POST"
    assert call["headers"].get("Authorization") == "Bearer push-secret-token"
    assert call["body"]["summary"]["counts"]["total"] == 1
    assert call["body"]["summary"]["beacon"]["phase"] == "running"
    assert call["body"]["beacon"]["phase"] == "running"
    actions = _actions(root / "beacon.log")
    assert "egress.allowed" in actions
    assert "dashboard.publish" in actions
    assert "egress.denied" not in actions


def test_dashboard_guard_failure_still_writes_files(tmp_path, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("guard boom")

    monkeypatch.setattr(dp, "guard_dashboard_push", _boom)
    opener = _SpyOpener()
    root, kw = _publish_kwargs(tmp_path, FEISHU_OK, opener=opener)
    res = db.publish_beacon_state(**kw)
    assert res["ok"] is True
    assert Path(res["files"]["json"]).is_file()
    assert res["http"]["status"] == "blocked"
    assert res["http"]["reason"] == "guard_failed"
    assert opener.calls == []
    actions = _actions(root / "beacon.log")
    assert "dashboard.egress_guard_failed" in actions
    assert "download" not in actions


# ---------------------------------------------------------------------------
# 3) 告警 webhook（alert.send_alert）
# ---------------------------------------------------------------------------

def test_alert_webhook_non_whitelisted_blocked_local_alert_kept(tmp_path):
    opener = _SpyOpener()
    alerts_path = tmp_path / "alerts.jsonl"
    log = tmp_path / "beacon.log"
    res = alert_mod.send_alert(
        "critical", "熔断触发", "自动模式已停止",
        alerts_path=alerts_path, log_file=log, webhook_url=EVIL,
        webhook_token="alert-secret-token", opener=opener,
        idempotency_key="alert-blocked-1", kind="circuit")
    assert res["local_ok"] is True
    assert res["webhook"]["status"] == "blocked"
    assert res["webhook"]["blocked"] is True
    assert res["webhook"]["reason"] == "target_not_whitelisted"
    assert opener.calls == []                    # 0 成功外发
    rows = _read_jsonl(alerts_path)
    assert len(rows) == 1 and rows[0]["title"] == "熔断触发"
    actions = _actions(log)
    assert "egress.denied" in actions
    assert "alert.webhook_blocked" in actions
    assert "egress.allowed" not in actions
    text = log.read_text(encoding="utf-8")
    assert "alert-secret-token" not in text


def test_alert_webhook_confidential_blocked_even_whitelisted(tmp_path):
    opener = _SpyOpener()
    log = tmp_path / "beacon.log"
    res = alert_mod.send_alert(
        "warning", "机密告警", "内容机密",
        alerts_path=tmp_path / "alerts.jsonl", log_file=log,
        webhook_url=FEISHU_OK, opener=opener, data_class="confidential",
        idempotency_key="alert-conf-1")
    assert res["webhook"]["status"] == "blocked"
    assert res["webhook"]["reason"] == "confidential_egress_forbidden"
    assert opener.calls == []
    actions = _actions(log)
    assert "egress.denied" in actions and "alert.webhook_blocked" in actions


def test_alert_webhook_whitelisted_allowed_same_payload(tmp_path):
    opener = _SpyOpener()
    log = tmp_path / "beacon.log"
    res = alert_mod.send_alert(
        "warning", "卡片超时", "lease 过期",
        alerts_path=tmp_path / "alerts.jsonl", log_file=log,
        webhook_url=GATEWAY, webhook_token="tok-ok", opener=opener,
        idempotency_key="alert-ok-1")
    assert res["webhook"]["status"] in ("sent", "ok")
    assert len(opener.calls) == 1
    call = opener.calls[0]
    assert call["url"] == GATEWAY
    assert call["method"] == "POST"
    assert call["headers"].get("Authorization") == "Bearer tok-ok"
    assert call["body"]["type"] == "beacon-alert"
    assert call["body"]["title"] == "卡片超时"
    assert call["body"]["level"] == "warning"
    actions = _actions(log)
    assert "egress.allowed" in actions
    assert "alert.webhook_sent" in actions
    assert "egress.denied" not in actions


def test_alert_guard_failure_never_raises_and_blocks(tmp_path, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("guard exploded")

    monkeypatch.setattr(dp, "guard_webhook", _boom)
    opener = _SpyOpener()
    log = tmp_path / "beacon.log"
    res = alert_mod.send_alert(
        "error", "吊灯告警", "webhook 挂了",
        alerts_path=tmp_path / "alerts.jsonl", log_file=log,
        webhook_url=FEISHU_OK, opener=opener, idempotency_key="alert-guard-1")
    assert res["local_ok"] is True
    assert res["webhook"]["status"] == "blocked"
    assert res["webhook"]["reason"] == "guard_failed"
    assert opener.calls == []
    actions = _actions(log)
    assert "alert.egress_guard_failed" in actions


# ---------------------------------------------------------------------------
# 反证：去掉任一守卫，对应不变量断言必须红
# ---------------------------------------------------------------------------

def _assert_report_never_escapes(tmp_path):
    log = tmp_path / "beacon.log"
    opener = _SpyOpener()
    res = report_mod.send_webhook(
        {"claimed": 1}, ["机密"], url=EVIL, opener=opener, log_file=log)
    assert res["status"] == "blocked", "非白名单日报 webhook 被放行"
    assert not opener.calls, "非白名单日报 webhook 实际发出"
    assert "egress.denied" in _actions(log), "违规日报外发未审计"


def _assert_dashboard_never_escapes(tmp_path):
    opener = _SpyOpener()
    root, kw = _publish_kwargs(tmp_path, EVIL, opener=opener)
    res = db.publish_beacon_state(**kw)
    assert res["http"]["status"] == "blocked", "非白名单看板推送被放行"
    assert not opener.calls, "非白名单看板推送实际发出"
    assert "egress.denied" in _actions(root / "beacon.log"), "违规推送未审计"


def _assert_alert_never_escapes(tmp_path):
    log = tmp_path / "beacon.log"
    opener = _SpyOpener()
    res = alert_mod.send_alert(
        "critical", "x", "y", alerts_path=tmp_path / "alerts.jsonl",
        log_file=log, webhook_url=EVIL, opener=opener,
        idempotency_key="cp-alert-1")
    assert res["webhook"]["status"] == "blocked", "非白名单告警 webhook 被放行"
    assert not opener.calls, "非白名单告警 webhook 实际发出"
    assert "egress.denied" in _actions(log), "违规告警外发未审计"


def _allow(*args, **kwargs):
    return {"allow": True, "decision": "allow", "reason": "guard_removed"}


def test_reverse_proof_report_guard_removed_turns_red(tmp_path, monkeypatch):
    _assert_report_never_escapes(tmp_path / "ok")
    monkeypatch.setattr(dp, "guard_report_export", _allow)
    with pytest.raises(AssertionError):
        _assert_report_never_escapes(tmp_path / "broken")


def test_reverse_proof_dashboard_guard_removed_turns_red(tmp_path, monkeypatch):
    _assert_dashboard_never_escapes(tmp_path / "ok")
    monkeypatch.setattr(dp, "guard_dashboard_push", _allow)
    with pytest.raises(AssertionError):
        _assert_dashboard_never_escapes(tmp_path / "broken")


def test_reverse_proof_alert_guard_removed_turns_red(tmp_path, monkeypatch):
    _assert_alert_never_escapes(tmp_path / "ok")
    monkeypatch.setattr(dp, "guard_webhook", _allow)
    with pytest.raises(AssertionError):
        _assert_alert_never_escapes(tmp_path / "broken")
