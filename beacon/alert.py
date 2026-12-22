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
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import data_policy as data_policy_mod
from . import log as log_mod

DEFAULT_ALERTS_PATH = "alerts.jsonl"
LEVELS = ("info", "warning", "error", "critical")
DEFAULT_DEDUP_WINDOW_MINUTES = 60
CRITICAL_AFTER_NIGHTS = 2

# 外部告警通道（T-1050）：
# - feishu：飞书自定义机器人 interactive 卡片（可选签名校验用 TOKEN 当 secret）；
# - wecom ：企业微信群机器人 markdown 消息（key 在 URL query，绝不进 body/日志）；
# - generic：兼容旧版 beacon-alert JSON（默认，未知 URL 时使用）。
WEBHOOK_PROVIDERS = ("auto", "generic", "feishu", "wecom")
WEBHOOK_MAX_ATTEMPTS = 3
WEBHOOK_RETRY_BACKOFF_SECONDS = 0.2
FEISHU_TEMPLATES = {
    "critical": "red",
    "error": "orange",
    "warning": "yellow",
    "info": "blue",
}
_SAFE_URL_TAILS = {"hook", "send", "webhook", "alert", "notify", "v2", "bot",
                   "open-apis", "messages", "cards"}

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
    """脱敏 URL：去 query/fragment，并把疑似密钥的末段路径替换成 ***。

    飞书机器人把 webhook token 放在路径末段（/open-apis/bot/v2/hook/<token>），
    企微把 key 放在 query（?key=<secret>），两者都不能进日志。
    """
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return ""
    segments = [seg for seg in (parts.path or "").split("/") if seg]
    if segments and segments[-1] not in _SAFE_URL_TAILS:
        segments[-1] = "***"
    safe_path = ("/" + "/".join(segments)) if segments else ""
    return f"{parts.scheme}://{parts.netloc}{safe_path}"


def _url_secrets(url: str) -> list[str]:
    """URL 里可能携带的密钥片段（query 值 + 非固定末段路径），用于日志/报错擦除。"""
    out: list[str] = []
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return out
    for _, value in parse_qsl(parts.query, keep_blank_values=False):
        if len(value) >= 4:
            out.append(value)
    segments = [seg for seg in (parts.path or "").split("/") if seg]
    if segments and len(segments[-1]) >= 8 and segments[-1] not in _SAFE_URL_TAILS:
        out.append(segments[-1])
    return out


def _secret_values() -> list[str]:
    """当前环境里的令牌值（用于兜底擦除，绝不输出）。"""
    values = []
    for key, value in os.environ.items():
        upper = key.upper()
        if ("TOKEN" in upper or "SECRET" in upper) and len(str(value)) >= 6:
            values.append(str(value))
    return values



_DEFAULT_EGRESS_ACTOR = {
    "id": "beacon-egress", "org": "default", "team": "default",
    "position": "owner"}


def _resolve_egress_actor(actor=None):
    """外发守卫主体：显式参数 > BEACON_EGRESS_ACTOR（JSON/成员 id）> 系统 owner。"""
    if isinstance(actor, dict) and actor:
        return dict(actor)
    if isinstance(actor, str) and actor.strip():
        return actor.strip()
    raw = str(os.environ.get("BEACON_EGRESS_ACTOR") or "").strip()
    if raw:
        if raw.startswith("{"):
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    return loaded
            except ValueError:
                pass
        return raw
    return dict(_DEFAULT_EGRESS_ACTOR)


def _resolve_data_class(explicit=None, env_key: str = "",
                        payload=None) -> str:
    """数据分级：显式参数 > 路径专属 env > 全局 env > 载荷标记 > internal。"""
    for candidate in (explicit, os.environ.get(env_key) if env_key else None,
                      os.environ.get("BEACON_EGRESS_DATA_CLASS")):
        if candidate not in (None, ""):
            return str(candidate)
    if isinstance(payload, dict):
        for marker in (payload.get("data_class"),
                       (payload.get("details") or {}).get("data_class")
                       if isinstance(payload.get("details"), dict) else None):
            if marker not in (None, ""):
                return str(marker)
    return "internal"


def _sanitize(text: str, token: str = "", url: str = "") -> str:
    s = str(text or "")
    if token:
        s = s.replace(token, "***")
    if url:
        safe = _safe_url(url)
        if safe and str(url) != safe:
            s = s.replace(str(url), safe)
        for secret in _url_secrets(url):
            if secret and secret in s:
                s = s.replace(secret, "***")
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


def _normalize_provider(provider: str | None = None, url: str = "") -> str:
    """解析外部通道协议：显式参数/环境变量优先，其次按 URL 特征自动识别。"""
    explicit = (provider if provider is not None else
                os.environ.get("BEACON_ALERT_WEBHOOK_PROVIDER", "")).strip().lower()
    aliases = {
        "feishu": "feishu", "lark": "feishu",
        "wecom": "wecom", "weixin": "wecom", "wechat": "wecom",
        "qyapi": "wecom", "wecom-bot": "wecom", "wecom_bot": "wecom",
        "generic": "generic", "json": "generic", "beacon": "generic",
        "default": "generic",
    }
    if explicit and explicit != "auto":
        if explicit in aliases:
            return aliases[explicit]
    low = str(url or "").lower()
    if any(k in low for k in ("open.feishu.cn", "/bot/v2/hook", "feishu",
                              "lark")):
        return "feishu"
    if any(k in low for k in ("qyapi.weixin.qq.com", "/cgi-bin/webhook/send",
                              "wecom", "weixin", "wechat")):
        return "wecom"
    return "generic"


def detect_webhook_provider(url: str = "", provider: str | None = None) -> str:
    """公开别名：给测试/CLI 核对 URL 会被识别成哪种协议。"""
    return _normalize_provider(provider, url)


def _feishu_payload(record: dict) -> dict:
    level = str(record.get("level") or "error").lower()
    title = str(record.get("title") or "")
    message = str(record.get("message") or "")
    actions = list(record.get("actions") or [])
    key = str(record.get("idempotency_key") or "")
    ts = str(record.get("ts") or "")
    elements: list[dict] = []
    lines = [message or "（无详情）"]
    details = record.get("details")
    if details:
        try:
            lines.append("```json\n" +
                         json.dumps(details, ensure_ascii=False)[:1200] + "\n```")
        except (TypeError, ValueError):
            pass
    elements.append({
        "tag": "div",
        "text": {"tag": "lark_md", "content": "\n".join(lines)[:3000]},
    })
    if actions:
        action_text = "**建议动作**\n" + "\n".join(f"- {a}" for a in actions)
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": action_text[:2000]},
        })
    footer = f"级别: {level} · ID: {key} · 时间: {ts}"
    elements.append({
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": footer[:500]}],
    })
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": FEISHU_TEMPLATES.get(level, "orange"),
                "title": {
                    "tag": "plain_text",
                    "content": f"【{level.upper()}】{title}"[:200],
                },
            },
            "elements": elements,
        },
    }


def _apply_feishu_sign(payload: dict, token: str) -> dict:
    """飞书自定义机器人签名：body 只放 timestamp/sign，不放 secret 明文。"""
    if not token:
        return payload
    timestamp = str(int(time.time()))
    string_to_sign = f"{timestamp}\n{token}"
    digest = hmac.new(string_to_sign.encode("utf-8"),
                      digestmod=hashlib.sha256).digest()
    payload["timestamp"] = timestamp
    payload["sign"] = base64.b64encode(digest).decode("utf-8")
    return payload


def _wecom_payload(record: dict) -> dict:
    level = str(record.get("level") or "error").lower()
    title = str(record.get("title") or "")
    message = str(record.get("message") or "")
    actions = list(record.get("actions") or [])
    key = str(record.get("idempotency_key") or "")
    ts = str(record.get("ts") or "")
    lines = [f"### 【{level.upper()}】{title}",
             f"> {message or '（无详情）'}"]
    if actions:
        lines.append("**建议动作**")
        lines.extend(f"- {a}" for a in actions)
    links = record.get("snapshot_links") or {}
    if links:
        lines.append("**现场快照**")
        for kind, value in links.items():
            path = value.get("path") if isinstance(value, dict) else value
            lines.append(f"- {kind}: {path}")
    lines.append(
        f'<font color="comment">级别: {level} · ID: {key} · 时间: {ts}</font>')
    content = "\n".join(lines)
    if len(content.encode("utf-8")) > 4000:
        content = (content.encode("utf-8")[:3900]
                   .decode("utf-8", "ignore") + "\n…")
    return {"msgtype": "markdown", "markdown": {"content": content}}


def build_webhook_payload(record: dict, provider: str = "generic",
                          token: str = "") -> dict:
    """按通道协议构造消息体；任何协议都不把 token 写进 body。"""
    provider = _normalize_provider(provider)
    if provider == "feishu":
        payload = _feishu_payload(record)
        if token:
            _apply_feishu_sign(payload, token)
        return payload
    if provider == "wecom":
        return _wecom_payload(record)
    payload = dict(record)
    payload["type"] = "beacon-alert"
    return payload


def _scrub_body(body_text: str, token: str = "", url: str = "") -> str:
    """最后一道兜底：序列化后的消息体里也不允许出现 token / URL 密钥。"""
    s = body_text
    if token:
        escaped = json.dumps(token, ensure_ascii=False)[1:-1]
        if escaped and escaped != token:
            s = s.replace(escaped, "***")
        s = s.replace(token, "***")
    if url:
        for secret in _url_secrets(url):
            if not secret:
                continue
            escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
            if escaped and escaped != secret:
                s = s.replace(escaped, "***")
            s = s.replace(secret, "***")
    return s


def _parse_response_body(raw: str) -> dict:
    if not raw or not str(raw).strip():
        return {"status": "sent"}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {"status": "sent"}
    if not isinstance(parsed, dict):
        return {"status": "sent"}
    return parsed


def _provider_response_error(provider: str, parsed: dict) -> str:
    if provider == "feishu":
        code = parsed.get("code", parsed.get("StatusCode"))
        if code not in (None, 0, "0"):
            msg = parsed.get("msg") or parsed.get("StatusMessage") or ""
            return f"feishu code={code} {msg}".strip()
    elif provider == "wecom":
        errcode = parsed.get("errcode")
        if errcode not in (None, 0, "0"):
            return (f"wecom errcode={errcode} "
                    f"{parsed.get('errmsg') or ''}").strip()
    return ""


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
               webhook_provider: str | None = None,
               webhook_max_attempts: int = WEBHOOK_MAX_ATTEMPTS,
               webhook_retry_backoff: float = WEBHOOK_RETRY_BACKOFF_SECONDS,
               opener=None,
               kind: str = "night",
               snapshot_links: dict | None = None,
               actions: list[str] | None = None,
               consecutive_failures: int = 0,
               circuit_open: bool = False,
               idempotency_key: str = "",
               dedup_window_minutes: int = DEFAULT_DEDUP_WINDOW_MINUTES,
               root: str | Path | None = None,
               now=None,
               data_class: str | None = None,
               actor=None,
               egress_config: dict | None = None) -> dict:
    """发一条告警：本地 JSONL + 审计日志 + 可选 webhook；绝不抛异常。

    返回 ``{"alert", "local_ok", "local_error", "webhook", "deduped"}``。
    """
    base_level = str(level or "error").lower()
    effective = escalate_level(base_level, consecutive_failures, circuit_open)
    raw_url = webhook_url if webhook_url is not None else \
        os.environ.get("BEACON_ALERT_WEBHOOK", "")
    url = str(raw_url or "").strip()
    token = webhook_token if webhook_token is not None else (
        os.environ.get("BEACON_ALERT_TOKEN")
        or os.environ.get("BEACON_ALERT_WEBHOOK_TOKEN", ""))
    token = str(token or "")
    title = _sanitize(title, token, url)
    message = _sanitize(message, token, url)
    links = snapshot_links if snapshot_links is not None \
        else _discover_snapshot_links(root=root)
    actions = list(actions) if actions is not None \
        else default_actions(kind, level=effective, circuit_open=circuit_open)
    actions = [_sanitize(a, token, url) for a in actions]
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
    if url:
        provider = _normalize_provider(webhook_provider, url)
        payload = build_webhook_payload(record, provider, token=token)
        resolved_class = _resolve_data_class(
            data_class, "BEACON_ALERT_DATA_CLASS", record)
        resolved_actor = _resolve_egress_actor(actor)
        policy = None
        guard_error = ""
        try:
            policy = data_policy_mod.guard_webhook(
                url, resolved_class, resolved_actor, config=egress_config,
                log_file=log_file)
        except Exception as exc:  # noqa: BLE001 - 守卫失败不抛、失败闭合拒发
            guard_error = _sanitize(f"{type(exc).__name__}: {exc}",
                                    token, url)
            try:
                log_mod.audit(log_file, "alert.egress_guard_failed",
                              level="error", url=_safe_url(url),
                              error=guard_error)
            except OSError:
                pass
        allowed = (isinstance(policy, dict) and bool(policy.get("allow"))
                   and not guard_error)
        if guard_error:
            webhook_result = {
                "status": "blocked", "blocked": True, "allow": False,
                "decision": "deny", "reason": "guard_failed",
                "url": _safe_url(url), "provider": provider,
                "data_class": resolved_class, "guard_error": guard_error,
            }
        elif not allowed:
            reason = (policy or {}).get("reason", "guard_denied") if isinstance(
                policy, dict) else "guard_denied"
            try:
                log_mod.audit(log_file, "alert.webhook_blocked",
                              level="warning", url=_safe_url(url),
                              provider=provider, reason=reason,
                              data_class=(policy or {}).get(
                                  "data_class", resolved_class)
                              if isinstance(policy, dict) else resolved_class,
                              mode="data_policy")
            except OSError:
                pass
            webhook_result = {
                "status": "blocked", "blocked": True, "allow": False,
                "decision": "deny", "reason": reason,
                "url": _safe_url(url), "provider": provider,
                "data_class": resolved_class,
                "policy": policy if isinstance(policy, dict) else {},
            }
        else:
            body_text = _scrub_body(
                json.dumps(payload, ensure_ascii=False), token=token, url=url)
            body_bytes = body_text.encode("utf-8")
            headers = {"Content-Type": "application/json; charset=utf-8"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            max_attempts = max(1, int(webhook_max_attempts or 1))
            backoff = max(0.0, float(webhook_retry_backoff or 0.0))
            open_fn = opener or urllib.request.urlopen
            last_error = ""
            last_code = None
            last_http_status = None
            parsed: dict = {}
            attempts = 0
            for attempt in range(1, max_attempts + 1):
                attempts = attempt
                attempt_status = None
                try:
                    req = urllib.request.Request(url, data=body_bytes,
                                                 headers=headers, method="POST")
                    with open_fn(req, timeout=10) as resp:
                        attempt_status = getattr(resp, "status", None)
                        if attempt_status is None:
                            getcode = getattr(resp, "getcode", None)
                            attempt_status = (getcode()
                                              if callable(getcode) else None)
                        read = getattr(resp, "read", None)
                        raw = (read().decode("utf-8", errors="replace")
                               if callable(read) else "")
                    parsed = _parse_response_body(raw)
                    if attempt_status is not None and int(attempt_status) >= 400:
                        last_http_status = attempt_status
                        raise RuntimeError(f"HTTP {attempt_status}")
                    provider_error = _provider_response_error(provider, parsed)
                    if provider_error:
                        last_http_status = attempt_status
                        raise RuntimeError(provider_error)
                    parsed.setdefault("status", "sent")
                    last_http_status = attempt_status
                    last_error = ""
                    break
                except Exception as exc:  # noqa: BLE001 - 告警通道失败绝不抛
                    code = getattr(exc, "code", None)
                    last_code = code if code is not None else last_code
                    if code is not None and attempt_status is None:
                        attempt_status = code
                    last_http_status = attempt_status if attempt_status is not None \
                        else last_http_status
                    last_error = _sanitize(
                        f"{type(exc).__name__}: {exc}", token, url)
                    if attempt < max_attempts:
                        if backoff:
                            time.sleep(backoff * (2 ** (attempt - 1)))
                        try:
                            log_mod.audit(log_file, "alert.webhook_retry",
                                          level="warning", url=_safe_url(url),
                                          provider=provider, attempt=attempt,
                                          status=code, error=last_error)
                        except OSError:
                            pass
            if not last_error:
                webhook_result = dict(parsed)
                webhook_result.setdefault("status", "sent")
                webhook_result["provider"] = provider
                webhook_result["attempts"] = attempts
                if last_http_status is not None:
                    webhook_result["http_status"] = last_http_status
                try:
                    log_mod.audit(log_file, "alert.webhook_sent",
                                  url=_safe_url(url), provider=provider,
                                  status=webhook_result.get("status"),
                                  http_status=last_http_status,
                                  attempts=attempts)
                except OSError:
                    pass
            else:
                webhook_result = {"status": "failed", "error": last_error,
                                  "code": last_code, "provider": provider,
                                  "attempts": attempts}
                if last_http_status is not None:
                    webhook_result["http_status"] = last_http_status
                try:
                    log_mod.audit(log_file, "alert.webhook_failed", level="error",
                                  url=_safe_url(url), provider=provider,
                                  status=last_code,
                                  http_status=last_http_status,
                                  attempts=attempts, error=last_error)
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
    parser.add_argument("--provider", default=None,
                        help="外部告警通道协议：auto/feishu/wecom/generic"
                             "（默认读 BEACON_ALERT_WEBHOOK_PROVIDER 或按 URL 识别）")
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
        alerts_path=args.alerts_path, log_file=args.log_file,
        webhook_provider=args.provider)
    print(json.dumps({"level": result["alert"]["level"],
                      "title": args.title,
                      "local_ok": result["local_ok"],
                      "deduped": result.get("deduped", False),
                      "snapshot_links": result["alert"]["snapshot_links"],
                      "webhook": result["webhook"]}, ensure_ascii=False))
    return 0 if result["local_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
