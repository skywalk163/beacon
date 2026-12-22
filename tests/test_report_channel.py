# -*- coding: utf-8 -*-
"""T-0982 · 晨报纯文本摘要 + 文件/webhook 双通道 + 成本列 tests。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import cost_report as cr  # noqa: E402
from beacon import ledger  # noqa: E402
from beacon import report  # noqa: E402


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


def _seed_ledger(path: Path):
    ledger.bind_card(path, "T-0944", exec_session_id="s-exec")
    ledger.record_usage(path, "T-0944", {
        "turn_input_tokens": 1000, "turn_output_tokens": 500,
        "turn_cache_read_tokens": 300, "turn_cache_write_tokens": 40},
        session_id="s-exec")


class _Resp:
    def __init__(self, body=b'{"ok": true}'):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_render_digest_is_plain_text_with_pending_and_cost():
    rows = [{"card_id": "T-1", "cost": 0.1234, "total_tokens": 1000}]
    text = report.render_digest(
        {"claimed": 2, "done": 1, "failed": 1},
        ["T-0944 已收口"], ["看门狗动作 1 条"],
        pending_approval=3, cost_rows=rows)
    assert "领 2 卡、完 1 张、失败 1 张" in text
    assert "结论：T-0944 已收口" in text
    assert "建议：看门狗动作 1 条" in text
    assert "3 张待审" in text
    assert "合计 1000 tok / 0.1234 元" in text
    assert "#" not in text
    assert "\n- " not in text


def test_render_daily_pending_and_cost_section(tmp_path):
    path = tmp_path / "ledger.jsonl"
    _seed_ledger(path)
    rows = cr.card_cost_rows(path)
    text = report.render_daily(
        {"claimed": 5, "done": 5, "failed": 0}, ["T-0944 已收口"],
        ["建议 A"], pending_approval=2, cost_rows=rows)
    assert "2 张待审" in text
    assert "## 成本列" in text
    assert "| **合计** |" in text
    assert "T-0944" in text


def test_write_daily_file_plus_webhook_success(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BEACON_REPORT_WEBHOOK", raising=False)
    calls = []

    def opener(req, timeout=10):
        calls.append({
            "url": req.full_url,
            "auth": req.headers.get("Authorization", ""),
            "body": json.loads(req.data.decode("utf-8")),
        })
        return _Resp()

    ledger_path = tmp_path / "ledger.jsonl"
    _seed_ledger(ledger_path)
    out = report.write_daily(
        tmp_path / "reports" / "daily.md",
        {"claimed": 1, "done": 1, "failed": 0}, ["完成 T-0944"],
        ["继续"], pending_approval=1, ledger_path=ledger_path,
        webhook_url="http://127.0.0.1:9/hook?token=leakme",
        webhook_token="s3cret-token-value", opener=opener)
    text = out.read_text(encoding="utf-8")
    assert "1 张待审" in text and "成本列" in text
    assert len(calls) == 1
    assert calls[0]["auth"] == "Bearer s3cret-token-value"
    assert "digest" in calls[0]["body"]
    log_text = (tmp_path / "beacon.log").read_text(encoding="utf-8")
    assert "report.webhook_sent" in log_text
    assert "s3cret-token-value" not in log_text
    assert "leakme" not in log_text


def test_webhook_failure_does_not_raise_and_logs_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def opener(req, timeout=10):
        raise OSError("connection refused token=s3cret-token-value")

    result = report.send_webhook(
        {"claimed": 1, "done": 0, "failed": 1}, ["失败"],
        url="http://127.0.0.1:9/hook",
        token="s3cret-token-value", opener=opener)
    assert result["status"] == "failed"
    log_text = (tmp_path / "beacon.log").read_text(encoding="utf-8")
    assert "report.webhook_failed" in log_text
    assert "s3cret-token-value" not in log_text
    assert "***" in log_text

    # write_daily 在 webhook 失败时仍落盘成功、不抛异常
    out = report.write_daily(
        tmp_path / "reports" / "daily.md",
        {"claimed": 1, "done": 1, "failed": 0}, ["ok"],
        webhook_url="http://127.0.0.1:9/hook",
        webhook_token="s3cret-token-value", opener=opener)
    assert out.exists()


def test_write_daily_skips_webhook_when_unconfigured(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BEACON_REPORT_WEBHOOK", raising=False)
    out = report.write_daily(
        tmp_path / "reports" / "daily.md",
        {"claimed": 0, "done": 0, "failed": 0}, [])
    assert out.exists()
    log_text = (tmp_path / "beacon.log").read_text(encoding="utf-8")
    assert "report.webhook" not in log_text