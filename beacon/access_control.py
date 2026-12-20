# -*- coding: utf-8 -*-
"""灯台 Beacon · 岗位权限隔离下沉：四类资源权限闸门（V14 · T-1097）。

V11 提供了集中判定 ``permissions.can(actor, action, resource)``；本模块把
权限判定下沉到四类资源的实际入口，统一走同一个 ``can()``，不自建权限表：

- ``guard_read_goal``       读目标      → action ``read``
- ``guard_read_knowledge``  读知识      → action ``read``
- ``guard_export_report``   导报告      → action ``export``
- ``guard_invoke_agent``    调 agent    → action ``dispatch``

主体归一化、租户/团队匹配全部复用 ``permissions.can``（与 V11 组织模型、
CLI/控制台同一函数对象，决策 diff 为空）；越权拒绝由 ``can`` 写
``permission.denied`` 审计日志，资源入参先脱敏，审计 0 值泄漏。
"""
from __future__ import annotations

import copy
import re
from pathlib import Path

from . import org as org_mod
from . import permissions as perm_mod

DEFAULT_LOG_FILE = perm_mod.DEFAULT_LOG_FILE
AUDIT_ACTION_DENIED = perm_mod.AUDIT_ACTION_DENIED

_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|credential|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|authorization|cookie)",
    re.IGNORECASE,
)
_INLINE_SECRET_RE = re.compile(
    r"(?i)((?:token|secret|password|passwd|api[_-]?key|access[_-]?key|key)=)"
    r"([^&\s\"']+)",
)
_LONG_SECRET_RE = re.compile(r"[A-Za-z0-9_\-]{24,}")

# 四类资源 → 权限动作（与 org.VALID_ACTIONS 对齐）
GATE_ACTIONS = {
    "read_goal": "read",
    "read_knowledge": "read",
    "export_report": "export",
    "invoke_agent": "dispatch",
}


def _scrub_string(value: str) -> str:
    value = _INLINE_SECRET_RE.sub(lambda m: m.group(1) + "***", value)

    def _mask(match: re.Match) -> str:
        token = match.group(0)
        if (any(ch.isdigit() for ch in token)
                and any(ch.isalpha() for ch in token)):
            return "***"
        return token

    return _LONG_SECRET_RE.sub(_mask, value)


def sanitize_resource(resource):
    """资源入参脱敏：敏感键置 ***，内嵌 key=value / 长随机串擦除。"""
    if isinstance(resource, dict):
        out = {}
        for k, v in resource.items():
            if _SENSITIVE_KEY_RE.search(str(k)):
                out[str(k)] = "***"
            else:
                out[str(k)] = sanitize_resource(v)
        return out
    if isinstance(resource, (list, tuple)):
        return [sanitize_resource(v) for v in resource]
    if isinstance(resource, str):
        return _scrub_string(resource)
    if isinstance(resource, Path):
        return _scrub_string(str(resource))
    return resource


def normalize_actor(actor, model: dict | None = None) -> dict:
    """主体归一化：直接复用 permissions 的同一实现（决策 diff 为空）。"""
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    return perm_mod._norm_actor(actor, model)


def _decide(gate: str, actor, resource=None, *, model: dict | None = None,
            log_file: str | Path = DEFAULT_LOG_FILE, audit: bool = True,
            config_path: str | Path | None = None) -> dict:
    """统一闸门：脱敏资源后调用 permissions.can()，原样返回其决策 dict。"""
    action = GATE_ACTIONS[gate]
    clean_resource = sanitize_resource(copy.deepcopy(resource))
    return perm_mod.can(actor, action, clean_resource, model=model,
                        log_file=log_file, audit=audit,
                        config_path=config_path)


def guard_read_goal(actor, resource=None, *, model: dict | None = None,
                    log_file: str | Path = DEFAULT_LOG_FILE,
                    audit: bool = True,
                    config_path: str | Path | None = None) -> dict:
    """读目标闸门（action=read）。"""
    return _decide("read_goal", actor, resource, model=model,
                   log_file=log_file, audit=audit, config_path=config_path)


def guard_read_knowledge(actor, resource=None, *, model: dict | None = None,
                         log_file: str | Path = DEFAULT_LOG_FILE,
                         audit: bool = True,
                         config_path: str | Path | None = None) -> dict:
    """读知识闸门（action=read）。"""
    return _decide("read_knowledge", actor, resource, model=model,
                   log_file=log_file, audit=audit, config_path=config_path)


def guard_export_report(actor, resource=None, *, model: dict | None = None,
                        log_file: str | Path = DEFAULT_LOG_FILE,
                        audit: bool = True,
                        config_path: str | Path | None = None) -> dict:
    """导报告闸门（action=export）。"""
    return _decide("export_report", actor, resource, model=model,
                   log_file=log_file, audit=audit, config_path=config_path)


def guard_invoke_agent(actor, resource=None, *, model: dict | None = None,
                       log_file: str | Path = DEFAULT_LOG_FILE,
                       audit: bool = True,
                       config_path: str | Path | None = None) -> dict:
    """调 agent 闸门（action=dispatch）。"""
    return _decide("invoke_agent", actor, resource, model=model,
                   log_file=log_file, audit=audit, config_path=config_path)


GATES = {
    "read_goal": guard_read_goal,
    "read_knowledge": guard_read_knowledge,
    "export_report": guard_export_report,
    "invoke_agent": guard_invoke_agent,
}


def guard(gate: str, actor, resource=None, **kwargs) -> dict:
    """按闸门名调用（gate ∈ GATES）。"""
    if gate not in GATES:
        raise ValueError(f"unknown gate: {gate!r}")
    return GATES[gate](actor, resource, **kwargs)


# 与 CLI / 控制台同源：直接引用 permission 的同一函数对象
cli_decision = perm_mod.cli_decision
console_decision = perm_mod.console_decision