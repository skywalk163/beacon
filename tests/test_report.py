# -*- coding: utf-8 -*-
"""灯台 Beacon · 晨间日报 tests（渲染/落盘/stats 口径/webhook 可选）。"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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


# -- 渲染 --------------------------------------------------------------

def test_render_daily_headline():
    text = report.render_daily({"claimed": 5, "done": 5, "failed": 0},
                               ["T-0944 已收口"])
    assert "领 5 卡、完 5 张、失败 0 张" in text
    assert "T-0944 已收口" in text


def test_render_daily_sections():
    text = report.render_daily(
        {"claimed": 6, "done": 5, "failed": 1},
        ["结论 A", "结论 B"],
        ["建议 1", "建议 2"])
    assert "## 结论摘要" in text
    assert "## 下次建议" in text
    assert "- 建议 2" in text


def test_render_daily_empty_sections_omitted():
    text = report.render_daily({"claimed": 0, "done": 0, "failed": 0}, [])
    assert "结论摘要" not in text
    assert "下次建议" not in text


# -- 落盘 --------------------------------------------------------------

def test_write_daily_creates_file(tmp_path):
    path = report.write_daily(tmp_path / "reports" / "daily.md",
                             {"claimed": 5, "done": 5, "failed": 0},
                             ["T-0944 已收口"])
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert "领 5 卡" in text


# -- stats 口径 ---------------------------------------------------------

def test_build_stats_from_closed_and_failures():
    closed = [{"card_id": "T-0944"}, {"card_id": "T-0945"},
              {"card_id": "T-0946"}]
    failures = [{"card": "T-0947"}]
    stats = report.build_stats(closed, failures)
    assert stats == {"claimed": 4, "done": 3, "failed": 1}


def test_build_stats_no_failures():
    stats = report.build_stats([{"card_id": f"T-{i}"} for i in range(5)])
    assert stats == {"claimed": 5, "done": 5, "failed": 0}


# -- webhook 可选通道 ---------------------------------------------------

def test_send_webhook_skipped_when_no_env(monkeypatch):
    monkeypatch.delenv("BEACON_REPORT_WEBHOOK", raising=False)
    assert report.send_webhook({"claimed": 1}, ["x"]) is None


def test_send_webhook_posts_when_configured(monkeypatch, tmp_path):
    """webhook 密钥走环境变量（不进仓）；未配置时静默跳过。"""
    import http.server
    import threading

    captured = {}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", 0))
            captured["body"] = self.rfile.read(length).decode("utf-8")
            captured["auth"] = self.headers.get("Authorization", "")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"sent"}')

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("BEACON_REPORT_WEBHOOK",
                           f"http://127.0.0.1:{port}/hook")
        monkeypatch.setenv("BEACON_REPORT_WEBHOOK_TOKEN", "s3cret")
        result = report.send_webhook({"claimed": 2, "done": 2, "failed": 0},
                                     ["T-0944 done"])
        assert result is not None
        assert "claimed" in captured["body"]
        assert captured["auth"] == "Bearer s3cret"
    finally:
        server.shutdown()
