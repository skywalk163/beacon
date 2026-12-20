# -*- coding: utf-8 -*-
"""灯台 Beacon · 数据分级与出网白名单（V11 · T-1078 基础版）。

外发前策略检查入口：``check_egress(target, data_class, actor)``：
1. 数据分级：public（公开）/ internal（内部）/ confidential（机密），支持中文别名；
   未知分级按失败闭合拒绝；**confidential 一律拒绝出网（0 成功）**，无论目标
   是否在白名单、主体是否有权限；
2. 主体权限：复用 ``beacon.permissions.can(actor, "export", resource)``
   （T-1076 单一决策点）；
3. 出网白名单：读 ``config/data_residency.yaml``（8326 内部网关 host 白名单 +
   已审批 webhook 目标精确 URL 白名单，条目须 ``approved: true`` 且 ``allows``
   包含该分级）；白名单外一律拒绝；
4. 审计：白名单内允许外发与所有违规外发 100% 落 ``beacon.log``（action=
   ``egress.allowed`` / ``egress.denied``），target URL 去 query/末段密钥、敏感
   键值掩码后落盘，不泄漏 token/secret。

预留接入点（不改 webhook / 日报 / 看板模块，只提供策略 API）：
``guard_webhook`` / ``guard_report_export`` / ``guard_dashboard_push`` 与
``INTEGRATION_POINTS``，均委托同一个 ``check_egress``。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import log as log_mod
from . import paths as paths_mod
from . import permissions as permissions_mod

CANONICAL_CLASSES = ("public", "internal", "confidential")
CONFIDENTIAL = "confidential"
_CLASS_ALIASES = {
    "public": "public", "公开": "public", "公开级": "public",
    "internal": "internal", "内部": "internal", "内部级": "internal",
    "confidential": "confidential", "secret": "confidential",
    "机密": "confidential", "机密级": "confidential", "绝密": "confidential",
}
DEFAULT_CONFIG_PATH = Path("config") / "data_residency.yaml"
DEFAULT_LOG_FILE = "beacon.log"
_SAFE_URL_TAILS = {"hook", "send", "webhook", "alert", "notify", "v2", "bot",
                   "open-apis", "messages", "cards"}
_URL_KEYS = {"url", "target", "webhook", "endpoint", "href", "link"}
_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|credential|key)", re.IGNORECASE)


class DataPolicyError(ValueError):
    """数据分级/出网策略配置非法。"""


def _default_config() -> dict:
    return {
        "version": 1,
        "classes": {
            "public": {"level": 0, "label": "公开", "egress": True},
            "internal": {"level": 1, "label": "内部", "egress": True},
            "confidential": {"level": 2, "label": "机密", "egress": False},
        },
        "whitelist": [{
            "id": "gateway-8326", "kind": "internal_gateway",
            "approved": True,
            "hosts": ["127.0.0.1:8326", "localhost:8326",
                      "192.168.1.5:8326", "host.docker.internal:8326"],
            "allows": ["public", "internal"],
        }],
        "valid": False, "errors": [], "fallback": True, "source": "",
    }


def normalize_data_class(data_class) -> str | None:
    """归一化数据分级（中英文别名）；未知返回 None（调用方按失败闭合拒绝）。"""
    raw = str(data_class or "").strip().lower()
    return _CLASS_ALIASES.get(raw)


def validate_data_residency_config(raw) -> tuple[bool, list[str], dict]:
    """校验配置：三级 classes 必须齐全意图；confidential 必须 egress=false；
    白名单条目必须 approved=true 且不允许 confidential。非法回退默认安全配置。
    """
    errors: list[str] = []
    if not isinstance(raw, dict) or not raw:
        return False, ["数据合规定义配置为空或不是映射"], _default_config()
    classes = raw.get("classes")
    if not isinstance(classes, dict):
        errors.append("classes 必须是映射（public/internal/confidential）")
        classes = {}
    norm_classes: dict = {}
    for cls in CANONICAL_CLASSES:
        entry = classes.get(cls)
        if not isinstance(entry, dict):
            errors.append(f"classes.{cls} 必须是映射")
            continue
        egress = entry.get("egress")
        if not isinstance(egress, bool):
            errors.append(f"classes.{cls}.egress 必须是布尔值")
            egress = cls != CONFIDENTIAL
        if cls == CONFIDENTIAL and egress is True:
            errors.append("classes.confidential.egress 必须为 false（机密禁止出网）")
        norm_classes[cls] = {
            "level": entry.get("level", CANONICAL_CLASSES.index(cls)),
            "label": str(entry.get("label") or cls),
            "egress": egress,
        }
    whitelist = raw.get("whitelist")
    norm_wl: list = []
    if not isinstance(whitelist, list):
        errors.append("whitelist 必须是列表")
        whitelist = []
    for idx, item in enumerate(whitelist):
        if not isinstance(item, dict):
            errors.append(f"whitelist[{idx}] 必须是映射")
            continue
        if item.get("approved") is not True:
            errors.append(f"whitelist[{idx}] 未审批（approved 必须为 true）")
            continue
        kind = str(item.get("kind") or "webhook")
        if kind not in ("internal_gateway", "webhook"):
            errors.append(f"whitelist[{idx}].kind 非法：{kind}")
            continue
        allows = item.get("allows")
        if allows is None:
            allows = ["public", "internal"]
        if not isinstance(allows, list):
            errors.append(f"whitelist[{idx}].allows 必须是列表")
            continue
        norm_allows = []
        for c in allows:
            canon = normalize_data_class(c)
            if canon is None:
                errors.append(f"whitelist[{idx}].allows 含未知分级：{c}")
                continue
            if canon == CONFIDENTIAL:
                errors.append(f"whitelist[{idx}] 不允许放行 confidential")
                continue
            norm_allows.append(canon)
        hosts = item.get("hosts") or item.get("host") or []
        if isinstance(hosts, str):
            hosts = [hosts]
        urls = item.get("urls") or item.get("url") or []
        if isinstance(urls, str):
            urls = [urls]
        prefixes = item.get("prefixes") or []
        if isinstance(prefixes, str):
            prefixes = [prefixes]
        if not hosts and not urls and not prefixes:
            errors.append(f"whitelist[{idx}] 缺 hosts/urls/prefixes")
            continue
        norm_wl.append({
            "id": str(item.get("id") or f"wl-{idx}"),
            "kind": kind,
            "approved": True,
            "hosts": [str(h) for h in hosts],
            "urls": [str(u) for u in urls],
            "prefixes": [str(p) for p in prefixes],
            "allows": norm_allows,
        })
    if not norm_wl and not errors:
        errors.append("whitelist 不能为空（至少 8326 内部网关或已审批 webhook）")
    if errors:
        fallback = _default_config()
        fallback["errors"] = errors
        return False, errors, fallback
    return True, [], {
        "version": raw.get("version", 1),
        "classes": norm_classes,
        "whitelist": norm_wl,
        "valid": True, "errors": [], "fallback": False, "source": "",
    }


def _locate_config(path=None, root=None) -> Path:
    if path not in (None, ""):
        return Path(path)
    if root not in (None, ""):
        return Path(root) / DEFAULT_CONFIG_PATH
    cwd_candidate = Path.cwd() / DEFAULT_CONFIG_PATH
    if cwd_candidate.exists():
        return cwd_candidate
    return Path(__file__).resolve().parent.parent / DEFAULT_CONFIG_PATH


def load_data_residency_config(path=None, root=None) -> dict:
    """加载数据分级/白名单配置；缺失/空/非法回退内置安全默认，不抛异常。"""
    cfg_path = _locate_config(path, root)
    raw = None
    try:
        if cfg_path.is_file():
            text = cfg_path.read_text(encoding="utf-8-sig")
            raw = paths_mod.parse_simple_yaml(text) if text.strip() else {}
    except (OSError, ValueError):
        raw = None
    ok, errors, model = validate_data_residency_config(raw)
    model["source"] = str(cfg_path)
    if not ok:
        model["valid"] = False
        model["fallback"] = True
        model["errors"] = errors
    return model


# ---------------------------------------------------------------------------
# 脱敏（与 permissions/alert 同口径，绝不把 token/secret 写进日志或返回值）
# ---------------------------------------------------------------------------

def _safe_url(url: str) -> str:
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return ""
    segments = [seg for seg in (parts.path or "").split("/") if seg]
    if segments and segments[-1] not in _SAFE_URL_TAILS:
        segments[-1] = "***"
    safe_path = ("/" + "/".join(segments)) if segments else ""
    return f"{parts.scheme}://{parts.netloc}{safe_path}"


def _scrub(value, key: str = ""):
    low = str(key or "").lower()
    if isinstance(value, dict):
        return {k: _scrub(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    if key and _SENSITIVE_KEY_RE.search(str(key)):
        return "***"
    if isinstance(value, str):
        if low in _URL_KEYS or "://" in value:
            safe = _safe_url(value)
            if safe:
                # 查询串里的密钥（如企微 ?key=...）在 _safe_url 中已去 query
                return safe
        if len(value) >= 24 and re.search(r"[A-Za-z0-9_\-]{24,}", value):
            return "***"  # 疑似密钥/长随机串兜底脱敏
        try:
            parts = urlsplit(value)
            if parts.query:
                for _, secret in parse_qsl(parts.query, keep_blank_values=False):
                    if secret:
                        value = value.replace(secret, "***")
        except ValueError:
            pass
    return value


# ---------------------------------------------------------------------------
# 白名单匹配
# ---------------------------------------------------------------------------

def _parse_target(target) -> dict:
    """归一化目标：支持 str URL 或 dict(url/host/port)。"""
    if isinstance(target, dict):
        url = str(target.get("url") or "")
        host = str(target.get("host") or "").strip().lower()
        port = target.get("port")
        if url and not host:
            try:
                parts = urlsplit(url)
                host = (parts.hostname or "").lower()
                if port is None and parts.port is not None:
                    port = parts.port
                if port is None:
                    port = 443 if parts.scheme == "https" else 80
            except ValueError:
                pass
        meta = {str(k): v for k, v in target.items()
                if k not in ("url", "host", "port", "scheme")
                and v not in (None, "")}
    else:
        url = str(target or "")
        host, port = "", None
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            if parts.port is not None:
                port = parts.port
            elif parts.scheme:
                port = 443 if parts.scheme == "https" else 80
        except ValueError:
            pass
        meta = {}
    try:
        port_int = int(port) if port not in (None, "") else None
    except (TypeError, ValueError):
        port_int = None
    netloc = f"{host}:{port_int}" if host and port_int else host
    return {"url": url, "host": host, "port": port_int,
            "netloc": netloc.lower(), "meta": meta}


def _norm_url(url: str) -> str:
    """URL 归一化：scheme/netloc 小写，去 fragment 与末尾斜杠，path/query 保留。"""
    try:
        parts = urlsplit(str(url).strip())
    except ValueError:
        return ""
    path = (parts.path or "").rstrip("/")
    query = f"?{parts.query}" if parts.query else ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}{query}"


def _entry_matches(entry: dict, parsed: dict, data_class: str) -> bool:
    if entry.get("approved") is not True:
        return False
    if data_class not in (entry.get("allows") or []):
        return False
    host = parsed["host"]
    netloc = parsed["netloc"]
    for raw_host in entry.get("hosts") or []:
        h = str(raw_host).strip().lower()
        for prefix in ("http://", "https://"):
            if h.startswith(prefix):
                h = h[len(prefix):]
        h = h.rstrip("/")
        if not h:
            continue
        if ":" in h:
            if netloc == h:
                return True
        elif host and host == h:
            # 无端口 host 仅匹配默认端口或无端口
            if parsed["port"] in (None, 80, 443):
                return True
    target_url = _norm_url(parsed["url"]) if parsed["url"] else ""
    for raw in entry.get("urls") or []:
        if target_url and target_url == _norm_url(raw):
            return True
    for raw in entry.get("prefixes") or []:
        prefix = _norm_url(raw) if "://" in str(raw) else str(raw)
        if prefix and target_url.startswith(prefix):
            return True
    return False


def match_whitelist(parsed: dict, data_class: str, config: dict) -> dict | None:
    for entry in (config or {}).get("whitelist") or []:
        if isinstance(entry, dict) and _entry_matches(entry, parsed, data_class):
            return entry
    return None


def _must_deny_class(data_class: str, config: dict) -> bool:
    """机密级与未知分级一律硬拒绝（白名单/权限均不能放行）。"""
    if data_class == CONFIDENTIAL:
        return True
    classes = (config or {}).get("classes") or {}
    info = classes.get(data_class)
    return not (isinstance(info, dict) and info.get("egress") is True)


# ---------------------------------------------------------------------------
# 策略检查入口
# ---------------------------------------------------------------------------

def check_egress(target, data_class, actor, *, config=None,
                 config_path=None, root=None,
                 log_file: str | Path = DEFAULT_LOG_FILE,
                 audit: bool = True, model=None) -> dict:
    """外发前策略检查：返回 allow/deny + 审计事件（JSON 可序列化）。

    参数：
    - target：目标 URL（str）或 dict（url/host/port，可带 org/team 做 ABAC）；
    - data_class：public/internal/confidential 或中文别名；
    - actor：权限主体（同 permissions.can 的 str/dict）；
    - config：直接注入配置 dict（测试/嵌入用）；否则读 config/data_residency.yaml。
    """
    if not isinstance(config, dict):
        config = load_data_residency_config(path=config_path, root=root)
    canonical = normalize_data_class(data_class)
    parsed = _parse_target(target)
    raw_meta = dict(parsed.get("meta") or {})
    tenant_resource = {k: raw_meta[k] for k in ("org", "team") if raw_meta.get(k)}

    # 1) 主体导出权限（T-1076 单一决策点）
    perm = permissions_mod.can(actor, "export", tenant_resource or None,
                               model=model, log_file=log_file, audit=audit)
    norm_actor = dict(perm.get("actor") or {})

    # 2) 分级硬约束 + 白名单
    whitelist_match = None
    reason = ""
    allow = True
    if canonical is None:
        allow, reason = False, f"unknown_data_class:{data_class}"
    elif _must_deny_class(canonical, config):
        allow = False
        reason = ("confidential_egress_forbidden"
                  if canonical == CONFIDENTIAL
                  else f"class_egress_disabled:{canonical}")
    elif not perm.get("allow"):
        allow, reason = False, f"permission_denied:{perm.get('reason')}"
    else:
        whitelist_match = match_whitelist(parsed, canonical, config)
        if whitelist_match is None:
            allow, reason = False, "target_not_whitelisted"
        else:
            allow, reason = True, f"whitelisted:{whitelist_match.get('id')}"

    target_safe = {
        "url": _safe_url(parsed["url"]) if parsed["url"] else "",
        "host": parsed["host"],
        "netloc": parsed["netloc"],
    }
    if raw_meta:
        target_safe["meta"] = _scrub(raw_meta)
    fields = {
        "decision": "allow" if allow else "deny",
        "reason": reason,
        "data_class": canonical or str(data_class),
        "actor": _scrub({
            "id": norm_actor.get("id", ""), "org": norm_actor.get("org", ""),
            "team": norm_actor.get("team", ""),
            "position": norm_actor.get("position", ""),
            "role": norm_actor.get("role", ""),
        }),
        "target": target_safe,
        "whitelist_id": (whitelist_match or {}).get("id", ""),
        "permission_allow": bool(perm.get("allow")),
        "permission_reason": str(perm.get("reason", "")),
    }
    audit_event = None
    if audit:
        try:
            audit_event = log_mod.audit(
                log_file, "egress.allowed" if allow else "egress.denied",
                **fields)
        except OSError:
            audit_event = None

    return {
        "allow": bool(allow),
        "decision": "allow" if allow else "deny",
        "reason": reason,
        "data_class": canonical or str(data_class),
        "target": target_safe,
        "actor": fields["actor"],
        "whitelist_id": (whitelist_match or {}).get("id", ""),
        "permission": {
            "allow": bool(perm.get("allow")),
            "reason": str(perm.get("reason", "")),
            "role": norm_actor.get("role", ""),
        },
        "audit_event": audit_event,
    }


def is_egress_allowed(target, data_class, actor, **kwargs) -> bool:
    return bool(check_egress(target, data_class, actor, **kwargs)["allow"])


# 预留接入点：webhook / 日报 / 看板外发路径（本卡不改这些模块，只提供策略 API）
def guard_webhook(target, data_class, actor, **kwargs) -> dict:
    """webhook 外发接入点：发送前调用 check_egress。"""
    return check_egress(target, data_class, actor, **kwargs)


def guard_report_export(target, data_class, actor, **kwargs) -> dict:
    """日报/报告导出接入点：写出前调用 check_egress。"""
    return check_egress(target, data_class, actor, **kwargs)


def guard_dashboard_push(target, data_class, actor, **kwargs) -> dict:
    """看板推送接入点：推送前调用 check_egress。"""
    return check_egress(target, data_class, actor, **kwargs)


INTEGRATION_POINTS = {
    "webhook": guard_webhook,
    "daily_report": guard_report_export,
    "dashboard": guard_dashboard_push,
}
