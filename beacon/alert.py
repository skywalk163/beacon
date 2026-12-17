# -*- coding: utf-8 -*-
"""灯台 Beacon · 系统告警（T-0980 / T-1020 升级）。

通道（保持 T-0980 契约）：
1. 本地 alerts.jsonl（一行一条 JSON，永不丢告警）；
2. beacon.log 审计（action=alert，敏感字段脱敏）；
3. webhook：仅当 BEACON_ALERT_WEBHOOK 已配置时才发送；token 走
   BEACON_ALERT_TOKEN / BEACON_ALERT_WEBHOOK_TOKEN（不进仓、不进日志）；
   发送失败不抛异常，只记审计日志 alert.webhook_failed（error，脱敏）。

T-1020 升级（告警要让人 5 分钟内能判断）：
- 现场快照链接：熔断快照 / verify.json / verify_nogateway.json / preflight.json；
- 建议动作：按 kind（credential / preflight / night / verify / circuit）给出下一步；
- 升级规则：连续 2 夜失败 → critical；熔断触发 → 立即 critical 并附
  `beacon circuit recover --operator <人>`；
- 幂等键：同一事件（同级别+同标题+同一天）只发一次，避免刷屏。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import log as log_mod

DEFAULT_ALERTS_PATH = "alerts.jsonl"
LEVELS = ("info", "warning", "error", "critical")
DEFAULT_DEDUP_WINDOW_MINUTES = 60
CRITICAL_AFTER_NIGHTS = 2

# 建议动作库：key = kind
ACTION_LIBRARY: dict[str, list[str]] = {
    "credential": [
        "运行 scripts/install_credentials.ps1 -Action Status（脱敏：来源+长度）",
        "缺失则 -Action Install 重装值守凭据后重触发",
    ],
    "preflight": [
        "打开 snapshot_links.preflight，按 probes[].target / error 定位",
        "服务恢复后再触发计划任务，不要手工 export 掩盖",
    ],
    "night": [
        "打开 snapshot_links.run_night / verify，先看 reasons 与失败卡",
        "按 runbook 第 6 章核对产物与告警，必要时人工接管",
    ],
    "verify": [
        "打开 snapshot_links.verify_nogateway，逐条核对 reasons",
        "失败卡如实保留，不调低验收口径",
    ],
    "circuit": [
        "查看 snapshot_links.circuit_snapshot（触发原因/在途卡/日志尾部）",
        "确认根因已修复后执行：beacon circuit recover --operator <人>",
    ],
}

SNAPSHOT_ORDER = ("circuit_snapshot", "circuit_state", "verify_nogateway",
                  "verify", "preflight", "run_night", "alerts")


def _now(now=None) -> datetime:
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _now_iso(now=None) -> str:
    return _now(now).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_url(url: str) -> str:
    try:
        parts = urlsplit(str(url))
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except ValueError:
        return ""


def _secret_values() -> list[str]:
    """当前环境里的令牌值（用于兜底擦除，绝不输出）。"""
    values = []
    for key, value in os.environ.items():
        upper = key.upper()
        if ("TOKEN" in upper or "SECRET" in upper) and len(str(value)) >= 6:
            values.append(str(value))
    return values


def _sanitize(text: str, token: str = "") -> str:
    s = str(text or "")
    if token:
        s = s.replace(token, "***")
    for secret in _secret_values():
        if secret and secret in s:
            s = s.replace(secret, "***")
    return s[:500]


def _rel(path: Path, root: Path | None) -> str:
    if root is not None:
        try:
            return str(path.relative_to(root))
        except ValueError:
            pass
    return str(path)


def _discover_snapshot_links(root: str | Path | None = None,
                             paths: dict | None = None) -> dict:
    """现场快照链接：``{kind: {path, exists}}``，只报路径不读内容。"""
    if paths is not None:
        return {str(k): {"path": str(v), "exists": Path(v).exists()}
                for k, v in paths.items() if str(v or "").strip()}
    if root is None:
        return {}
    root_path = Path(root)
    found: dict[str, Path] = {}

    state_dir = root_path / "state"
    snapshots = sorted(state_dir.glob("circuit_snapshot_*.json"))
    if snapshots:
        found["circuit_snapshot"] = snapshots[-1]
    if (state_dir / "circuit_breaker.json").exists():
        found["circuit_state"] = state_dir / "circuit_breaker.json"

    night_dirs = sorted(
        p for p in (root_path / "reports").glob("night-*") if p.is_dir())
    if night_dirs:
        latest = night_dirs[-1]
        for name, filename in (("verify_nogateway", "verify_nogateway.json"),
                               ("verify", "verify.json"),
                               ("preflight", "preflight.json"),
                               ("run_night", "run_night.json")):
            candidate = latest / filename
            if candidate.exists():
                found[name] = candidate
    alerts = root_path / DEFAULT_ALERTS_PATH
    if alerts.exists():
        found["alerts"] = alerts

    return {kind: {"path": _rel(path, root_path), "exists": True}
            for kind, path in found.items()}


def snapshot_links(root: str | Path | None = None,
                   paths: dict | None = None) -> dict:
    """公开别名（供 CLI / 测试直接调用）。"""
    return _discover_snapshot_links(root=root, paths=paths)


def escalate_level(level: str, consecutive_failures: int = 0,
                   circuit_open: bool = False) -> str:
    """升级规则：熔断立即 critical；连续 ≥2 夜失败升 critical。"""
    base = str(level or "error").lower()
    if base not in LEVELS:
        base = "error"
    if circuit_open:
        return "critical"
    if int(consecutive_failures or 0) >= CRITICAL_AFTER_NIGHTS:
        return "critical"
    return base


def default_actions(kind: str, *, level: str = "error",
                    circuit_open: bool = False) -> list[str]:
    actions = list(ACTION_LIBRARY.get(str(kind or "night"),
                                      ACTION_LIBRARY["night"]))
    if circuit_open and not any("circuit recover" in a for a in actions):
        actions.insert(0, "确认根因已修复后执行："
                          "beacon circuit recover --operator <人>")
    if level == "critical":
        actions.append("critical：请人工在 30 分钟内确认现场，勿只依赖次日晨报")
    return actions


def idempotency_key_for(title: str, level: str, day: str = "",
                        now=None) -> str:
    day = day or _now(now).strftime("%Y-%m-%d")
    raw = f"{level}|{title}|{day}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def _seen_recent(alerts_path: Path, key: str, window_minutes: int,
                 now=None) -> bool:
    if not key or window_minutes <= 0 or not alerts_path.exists():
        return False
    cutoff = _now(now) - timedelta(minutes=int(window_minutes))
    try:
        lines = alerts_path.read_text(encoding="utf-8",
                                      errors="replace").splitlines()
    except OSError:
        return False
    for raw in reversed(lines[-200:]):
        try:
            item = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(item, dict) or item.get("idempotency_key") != key:
            continue
        ts = str(item.get("ts") or "")
        try:
            moment = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return True
        if moment >= cutoff:
            return True
    return False


def send_alert(level: str, title: str, message: str = "", *,
               details: dict | None = None,
               alerts_path: str | Path = DEFAULT_ALERTS_PATH,
               log_file: str | Path = "beacon.log",
               webhook_url: str | None = None,
               webhook_token: str | None = None,
               opener=None,
               kind: str = "night",
               snapshot_links: dict | None = None,
               actions: list[str] | None = None,
               consecutive_failures: int = 0,
               circuit_open: bool = False,
               idempotency_key: str = "",
               dedup_window_minutes: int = DEFAULT_DEDUP_WINDOW_MINUTES,
               root: str | Path | None = None,
               now=None) -> dict:
    """发一条告警：本地 JSONL + 审计日志 + 可选 webhook；绝不抛异常。

    返回 ``{"alert", "local_ok", "local_error", "webhook", "deduped"}``。
    """
    base_level = str(level or "error").lower()
    effective = escalate_level(base_level, consecutive_failures, circuit_open)
    title = _sanitize(title)
    message = _sanitize(message)
    links = snapshot_links if snapshot_links is not None \
        else _discover_snapshot_links(root=root)
    actions = list(actions) if actions is not None \
        else default_actions(kind, level=effective, circuit_open=circuit_open)
    key = str(idempotency_key or idempotency_key_for(title, effective,
                                                     now=now))

    record = {
        "ts": _now_iso(now),
        "kind": "alert",
        "level": effective,
        "base_level": base_level,
        "title": title,
        "message": message,
        "details": details or {},
        "snapshot_links": links or {},
        "actions": actions,
        "idempotency_key": key,
        "escalation": {
            "base_level": base_level,
            "level": effective,
            "consecutive_failures": int(consecutive_failures or 0),
            "circuit_open": bool(circuit_open),
            "rule": "circuit_open→critical; consecutive>=2→critical",
        },
    }

    alerts_path = Path(alerts_path)
    if _seen_recent(alerts_path, key, dedup_window_minutes, now=now):
        try:
            log_mod.audit(log_file, "alert.deduped", level=effective,
                          title=title, idempotency_key=key)
        except OSError:
            pass
        return {"alert": record, "local_ok": True, "local_error": "",
                "webhook": None, "deduped": True}

    local_ok = True
    local_error = ""
    try:
        alerts_path.parent.mkdir(parents=True, exist_ok=True)
        with alerts_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        local_ok = False
        local_error = str(exc)

    try:
        log_mod.audit(log_file, "alert", level=effective, title=title,
                      message=message, local_ok=local_ok,
                      local_error=local_error,
                      snapshot_count=len(links or {}),
                      idempotency_key=key)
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
            "local_error": local_error, "webhook": webhook_result,
            "deduped": False}


def alert(level: str, title: str, message: str = "", **kwargs) -> dict:
    """send_alert 别名（短调用）。"""
    return send_alert(level, title, message, **kwargs)


def alert_circuit_trip(circuit_state: dict, *, operator_hint: str = "<人>",
                       root: str | Path | None = None,
                       **kwargs) -> dict:
    """熔断触发告警：立即 critical + 现场快照 + 恢复命令。"""
    state = dict(circuit_state or {})
    reason = str(state.get("trip_reason") or "未知原因")
    tripped_at = str(state.get("tripped_at") or "")
    snapshot = str(state.get("snapshot_path") or "")
    links = {}
    if snapshot:
        links["circuit_snapshot"] = {
            "path": snapshot, "exists": Path(snapshot).exists()}
    if state.get("state_path"):
        state_path = str(state["state_path"])
        links["circuit_state"] = {
            "path": state_path, "exists": Path(state_path).exists()}
    if root is not None and not links:
        links = _discover_snapshot_links(root=root)
    actions = [
        "查看熔断快照（触发原因/在途卡/日志尾部）："
        f"{snapshot or 'snapshot_links.circuit_snapshot'}",
        f"确认根因已修复后执行：beacon circuit recover --operator {operator_hint}",
    ]
    key = "circuit:" + (tripped_at or _now_iso())
    return send_alert(
        "critical", "灯台熔断：自动模式已停止",
        f"触发原因：{reason}；时间：{tripped_at}",
        details={"circuit": {k: state.get(k) for k in
                             ("tripped_at", "trip_reason", "snapshot_path",
                              "consecutive_failures", "alerts")}},
        kind="circuit", circuit_open=True, snapshot_links=links,
        actions=actions, idempotency_key=key, **kwargs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="beacon.alert",
                                     description="灯台 Beacon 告警入口")
    parser.add_argument("--level", default="error", choices=LEVELS)
    parser.add_argument("--title", required=True)
    parser.add_argument("--message", default="")
    parser.add_argument("--kind", default="night",
                        choices=sorted(ACTION_LIBRARY))
    parser.add_argument("--root", default=None,
                        help="自动发现现场快照的根目录（默认当前目录）")
    parser.add_argument("--snapshot", action="append", default=[],
                        metavar="KIND=PATH", help="显式快照链接（可多次）")
    parser.add_argument("--consecutive-failures", type=int, default=0)
    parser.add_argument("--circuit-open", action="store_true")
    parser.add_argument("--idempotency-key", default="")
    parser.add_argument("--dedup-window-minutes", type=int,
                        default=DEFAULT_DEDUP_WINDOW_MINUTES)
    parser.add_argument("--alerts-path", default=DEFAULT_ALERTS_PATH)
    parser.add_argument("--log-file", default="beacon.log")
    args = parser.parse_args(argv)

    links = {}
    for item in args.snapshot:
        kind, _, path = str(item).partition("=")
        if kind and path:
            links[kind.strip()] = path.strip()
    result = send_alert(
        args.level, args.title, args.message,
        kind=args.kind, root=args.root,
        snapshot_links=links or None,
        consecutive_failures=args.consecutive_failures,
        circuit_open=bool(args.circuit_open),
        idempotency_key=args.idempotency_key,
        dedup_window_minutes=args.dedup_window_minutes,
        alerts_path=args.alerts_path, log_file=args.log_file)
    print(json.dumps({"level": result["alert"]["level"],
                      "title": args.title,
                      "local_ok": result["local_ok"],
                      "deduped": result.get("deduped", False),
                      "snapshot_links": result["alert"]["snapshot_links"],
                      "webhook": result["webhook"]}, ensure_ascii=False))
    return 0 if result["local_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
