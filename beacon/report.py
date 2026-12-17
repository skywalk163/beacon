# -*- coding: utf-8 -*-
"""灯台 Beacon · 晨间日报（文件 + webhook 双通道 + 纯文本摘要 + 成本列）。

「昨夜灯台值守：领 X 卡、完 Y 张、失败 Z 张」+ 结论摘要 + 下次建议 +
待审计数 + 成本列（账本可选）。webhook 通道的密钥只走环境变量
BEACON_REPORT_WEBHOOK / BEACON_REPORT_WEBHOOK_TOKEN（不进仓、不进日志）；
webhook 发送失败不抛异常、不中断夜跑，只记审计日志 error（脱敏）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from . import log as log_mod


def _headline(stats: dict) -> str:
    return (f"昨夜灯台值守：领 {stats.get('claimed', 0)} 卡、"
            f"完 {stats.get('done', 0)} 张、失败 {stats.get('failed', 0)} 张")


def render_daily(stats: dict, conclusions: list[str],
                 suggestions: list[str] | None = None,
                 pending_approval: int | None = None,
                 cost_rows: list[dict] | None = None,
                 prices: dict | None = None) -> str:
    """渲染晨间日报正文（Markdown）。

    stats: {claimed, done, failed} + 任意扩展键。
    pending_approval: 待审草稿数（>0 时正文注明「N 张待审」）。
    cost_rows: 成本列数据（可选；提供时追加「## 成本列」与合计）。
    """
    suggestions = suggestions or []
    lines = [
        "# 晨间日报 · 灯台值守",
        "",
        _headline(stats),
        "",
    ]
    if pending_approval is not None and int(pending_approval) > 0:
        lines.append(f"待审计：{int(pending_approval)} 张待审")
        lines.append("")
    if conclusions:
        lines.append("## 结论摘要")
        lines.extend(f"- {c}" for c in conclusions)
        lines.append("")
    if suggestions:
        lines.append("## 下次建议")
        lines.extend(f"- {s}" for s in suggestions)
        lines.append("")
    if cost_rows is not None:
        from . import cost_report as cost_mod
        lines.append(cost_mod.render_cost_section(cost_rows,
                                                  prices=prices))
    return "\n".join(lines)


def render_digest(stats: dict, conclusions: list[str],
                  suggestions: list[str] | None = None,
                  pending_approval: int | None = None,
                  cost_rows: list[dict] | None = None,
                  prices: dict | None = None) -> str:
    """晨报纯文本摘要（无 Markdown 标记，适合 IM / 短信 / 推送）。"""
    suggestions = suggestions or []
    parts = [_headline(stats)]
    if conclusions:
        parts.append("结论：" + "；".join(str(c) for c in conclusions))
    if suggestions:
        parts.append("建议：" + "；".join(str(s) for s in suggestions))
    if pending_approval is not None and int(pending_approval) > 0:
        parts.append(f"待审计：{int(pending_approval)} 张待审")
    if cost_rows is not None:
        total_cost = sum(float(r.get("cost", 0) or 0) for r in cost_rows)
        total_tok = sum(int(r.get("total_tokens", 0) or 0)
                        for r in cost_rows)
        parts.append(
            f"成本：合计 {total_tok} tok / {total_cost:.4f} 元")
    return "\n".join(parts)


def _cost_rows(ledger_path: str | Path | None,
               prices: dict | None) -> list[dict] | None:
    if not ledger_path:
        return None
    try:
        from . import cost_report as cost_mod
        return cost_mod.card_cost_rows(ledger_path, prices=prices)
    except Exception as exc:  # noqa: BLE001
        # 成本列读账本失败不应拖垮晨报
        log_mod.audit("beacon.log", "report.cost_failed",
                      error=str(exc), ledger=str(ledger_path))
        return None


def _safe_url(url: str) -> str:
    """审计用 URL：去掉 query（可能有 token），只留 scheme/host/path。"""
    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except ValueError:
        return ""


def _sanitize(text: str, token: str = "") -> str:
    if token:
        text = text.replace(token, "***")
    return text[:500]


def write_daily(report_path: str | Path, stats: dict,
                conclusions: list[str],
                suggestions: list[str] | None = None,
                *, pending_approval: int | None = None,
                ledger_path: str | Path | None = None,
                prices: dict | None = None,
                webhook: bool = True,
                webhook_url: str | None = None,
                webhook_token: str | None = None,
                opener=None) -> Path:
    """晨报落盘并尝试 webhook 双通道投递，返回日报文件路径。

    - 文件通道：始终落盘（reports/daily.md 等），含待审计数与成本列（有账本时）。
    - webhook 通道：可选；未配置时静默跳过；发送失败不抛异常，
      只记审计日志 report.webhook_failed（脱敏），夜跑继续。
    """
    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    cost_rows = _cost_rows(ledger_path, prices)
    text = render_daily(stats, conclusions, suggestions,
                        pending_approval=pending_approval,
                        cost_rows=cost_rows, prices=prices)
    report_path.write_text(text, encoding="utf-8")
    log_mod.audit("beacon.log", "report.daily",
                  path=str(report_path),
                  claimed=stats.get("claimed", 0),
                  done=stats.get("done", 0),
                  failed=stats.get('failed', 0),
                  pending_approval=(int(pending_approval)
                                    if pending_approval is not None else None))
    if webhook:
        digest = render_digest(stats, conclusions, suggestions,
                               pending_approval=pending_approval,
                               cost_rows=cost_rows, prices=prices)
        send_webhook(stats, conclusions, url=webhook_url,
                     token=webhook_token, suggestions=suggestions,
                     digest=digest, opener=opener)
    return report_path


def send_webhook(stats: dict, conclusions: list[str],
                 url: str | None = None,
                 token: str | None = None,
                 suggestions: list[str] | None = None,
                 digest: str | None = None,
                 opener=None,
                 log_file: str | Path = "beacon.log") -> dict | None:
    """webhook 通道（可选；密钥走环境变量，未配置时静默跳过返回 None）。

    发送失败不抛异常：返回 {"status": "failed", ...} 并记审计 error。
    """
    url = url if url is not None else os.environ.get("BEACON_REPORT_WEBHOOK", "")
    token = token if token is not None else \
        os.environ.get("BEACON_REPORT_WEBHOOK_TOKEN", "")
    if not url:
        return None
    payload = {"stats": stats, "conclusions": conclusions,
               "suggestions": suggestions or [],
               "digest": digest or render_digest(
                   stats, conclusions, suggestions or []),
               "type": "beacon-daily-report"}
    import urllib.request
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8") if resp.read else ""
            try:
                result = json.loads(raw) if raw else {"status": "sent"}
            except (ValueError, TypeError):
                result = {"status": "sent"}
            result.setdefault("status", "sent")
        log_mod.audit(log_file, "report.webhook_sent",
                      url=_safe_url(url), status=result.get("status"))
        return result
    except Exception as exc:  # noqa: BLE001 - 发送失败绝不中断夜跑
        code = getattr(exc, "code", None)
        error = _sanitize(f"{type(exc).__name__}: {exc}", token or "")
        log_mod.audit(log_file, "report.webhook_failed", level="error",
                      url=_safe_url(url), status=code, error=error)
        return {"status": "failed", "error": error, "code": code}


def build_stats(closed: list[dict], failures: list[dict] | None = None
                ) -> dict:
    """从收口清单与看门狗失败清单产日报 stats。"""
    failures = failures or []
    return {
        "claimed": len(closed) + len(failures),
        "done": len(closed),
        "failed": len(failures),
    }