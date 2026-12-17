# -*- coding: utf-8 -*-
"""灯台 Beacon · 系统告警（T-0980）。

通道：
1. 本地 alerts.jsonl（一行一条 JSON，永不丢告警）；
2. beacon.log 审计（action=alert，敏感字段脱敏）；
3. webhook：仅当环境变量 BEACON_ALERT_WEBHOOK 已配置时才发送；
   token 走 BEACON_ALERT_TOKEN / BEACON_ALERT_WEBHOOK_TOKEN（不进仓、不进日志）；
   发送失败不抛异常，只记审计日志 alert.webhook_failed（error，脱敏）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import log as log_mod

DEFAULT_ALERTS_PATH = "alerts.jsonl"
LEVELS = ("info", "warning", "error", "critical")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_url(url: str) -> str:
    try:
        parts = urlsplit(str(url))
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except ValueError:
        return ""


def _sanitize(text: str, token: str = "") -> str:
    s = str(text or "")
    if token:
        s = s.replace(token, "***")
    return s[:500]


def send_alert(level: str, title: str, message: str = "", *,
               details: dict | None = None,
               alerts_path: str | Path = DEFAULT_ALERTS_PATH,
               log_file: str | Path = "beacon.log",
               webhook_url: str | None = None,
               webhook_token: str | None = None,
               opener=None) -> dict:
    """发一条告警：本地 JSONL + 审计日志 + 可选 webhook；绝不抛异常。"""
    level = str(level or "error").lower()
    record = {
        "ts": _now_iso(),
        "kind": "alert",
        "level": level,
        "title": str(title),
        "message": str(message),
        "details": details or {},
    }
    local_ok = True
    local_error = ""
    try:
        alerts_path = Path(alerts_path)
        alerts_path.parent.mkdir(parents=True, exist_ok=True)
        with alerts_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        local_ok = False
        local_error = str(exc)

    try:
        log_mod.audit(log_file, "alert", level=level, title=str(title),
                      message=str(message), local_ok=local_ok,
                      local_error=local_error)
    except OSError:
        pass

    webhook_result = None
    url = webhook_url if webhook_url is not None else \
        os.environ.get("BEACON_ALERT_WEBHOOK", "")
    token = webhook_token if webhook_token is not None else (
        os.environ.get("BEACON_ALERT_TOKEN")
        or os.environ.get("BEACON_ALERT_WEBHOOK_TOKEN", ""))
    if url:
        import urllib.request
        payload = dict(record)
        payload["type"] = "beacon-alert"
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
                    parsed = json.loads(raw) if raw else {"status": "sent"}
                except (ValueError, TypeError):
                    parsed = {"status": "sent"}
                if not isinstance(parsed, dict):
                    parsed = {"status": "sent"}
                parsed.setdefault("status", "sent")
            webhook_result = parsed
            log_mod.audit(log_file, "alert.webhook_sent",
                          url=_safe_url(url),
                          status=webhook_result.get("status"))
        except Exception as exc:  # noqa: BLE001 - 告警通道失败绝不抛
            code = getattr(exc, "code", None)
            error = _sanitize(f"{type(exc).__name__}: {exc}", token)
            webhook_result = {"status": "failed", "error": error,
                              "code": code}
            try:
                log_mod.audit(log_file, "alert.webhook_failed", level="error",
                              url=_safe_url(url), status=code, error=error)
            except OSError:
                pass
    return {"alert": record, "local_ok": local_ok,
            "local_error": local_error, "webhook": webhook_result}


def alert(level: str, title: str, message: str = "", **kwargs) -> dict:
    """send_alert 别名（短调用）。"""
    return send_alert(level, title, message, **kwargs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="beacon.alert",
                                     description="灯台 Beacon 告警入口")
    parser.add_argument("--level", default="error", choices=LEVELS)
    parser.add_argument("--title", required=True)
    parser.add_argument("--message", default="")
    parser.add_argument("--alerts-path", default=DEFAULT_ALERTS_PATH)
    parser.add_argument("--log-file", default="beacon.log")
    args = parser.parse_args(argv)
    result = send_alert(args.level, args.title, args.message,
                        alerts_path=args.alerts_path,
                        log_file=args.log_file)
    print(json.dumps({"level": args.level, "title": args.title,
                      "local_ok": result["local_ok"],
                      "webhook": result["webhook"]}, ensure_ascii=False))
    return 0 if result["local_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())