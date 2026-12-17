# -*- coding: utf-8 -*-
"""灯台 Beacon · 晨间日报（P0 单通道：文件输出）。

「昨夜灯台值守：领 X 卡、完 Y 张、失败 Z 张」+ 结论摘要 + 下次建议。
webhook 通道的密钥只走环境变量 BEACON_REPORT_WEBHOOK（不进仓、不进日志）。
"""
from __future__ import annotations

import os
from pathlib import Path

from . import log as log_mod


def render_daily(stats: dict, conclusions: list[str],
                 suggestions: list[str] | None = None) -> str:
    """渲染晨间日报正文（Markdown）。

    stats: {claimed, done, failed} + 任意扩展键。
    """
    suggestions = suggestions or []
    lines = [
        "# 晨间日报 · 灯台值守",
        "",
        f"昨夜灯台值守：领 {stats.get('claimed', 0)} 卡、"
        f"完 {stats.get('done', 0)} 张、失败 {stats.get('failed', 0)} 张",
        "",
    ]
    if conclusions:
        lines.append("## 结论摘要")
        lines.extend(f"- {c}" for c in conclusions)
        lines.append("")
    if suggestions:
        lines.append("## 下次建议")
        lines.extend(f"- {s}" for s in suggestions)
        lines.append("")
    return "\n".join(lines)


def write_daily(report_path: str | Path, stats: dict,
                conclusions: list[str],
                suggestions: list[str] | None = None) -> Path:
    """日报落盘（P0 单通道：文件输出），返回文件路径。"""
    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    text = render_daily(stats, conclusions, suggestions)
    report_path.write_text(text, encoding="utf-8")
    log_mod.audit("beacon.log", "report.daily",
                  path=str(report_path),
                  claimed=stats.get("claimed", 0),
                  done=stats.get("done", 0),
                  failed=stats.get('failed', 0))
    return report_path


def send_webhook(stats: dict, conclusions: list[str],
                 url: str | None = None,
                 token: str | None = None) -> dict | None:
    """webhook 通道（可选；密钥走环境变量，未配置时静默跳过返回 None）。"""
    url = url or os.environ.get("BEACON_REPORT_WEBHOOK", "")
    token = token if token is not None else \
        os.environ.get("BEACON_REPORT_WEBHOOK_TOKEN", "")
    if not url:
        return None
    import json
    import urllib.request
    payload = {"stats": stats, "conclusions": conclusions,
               "type": "beacon-daily-report"}
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8")) \
            if resp.read else {"status": "sent"}


def build_stats(closed: list[dict], failures: list[dict] | None = None
                ) -> dict:
    """从收口清单与看门狗失败清单产日报 stats。"""
    failures = failures or []
    return {
        "claimed": len(closed) + len(failures),
        "done": len(closed),
        "failed": len(failures),
    }
