# -*- coding: utf-8 -*-
"""灯台 Beacon · 集中权限判定 can(actor, action, resource)（V11 · T-1076）。

单一决策点：CLI / 控制台 / 后续模块一律调用本模块 ``can()``，不得各自
复制权限表。规则来源：
- RBAC：岗位 → 角色 → 动作白名单，读取 ``config/org.yaml``（T-1075 组织模型，
  支持热加载）；动作固定 8 类：add_goal / publish_draft / approve / dispatch /
  land / spend / export / read。
- ABAC（租户条件）：资源的 org 必须等于主体的 org（跨组织恒拒）；资源带 team
  时要求 team 一致，仅 admin 角色可在同组织内跨团队访问（owner 管理岗）。
- 越权拒绝 100% 写审计日志（复用 ``beacon/log.py`` 脱敏落盘），审计字段里的
  URL/凭据先经二次擦除，不落 token/secret 明文。

``can()`` 返回结构化决策 dict（JSON 可序列化）：
``{"allow", "decision", "reason", "actor", "role", "position", "org", "team",
"action", "resource", "audit_event"}``。
"""
from __future__ import annotations

import copy
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import log as log_mod
from . import org as org_mod

# 8 类动作（与组织模型 VALID_ACTIONS 一致）
ACTIONS = tuple(org_mod.VALID_ACTIONS)

AUDIT_ACTION_DENIED = "permission.denied"
DEFAULT_LOG_FILE = "beacon.log"

# ABAC：可跨团队（仍在同组织内）访问的角色
CROSS_TEAM_ROLES = frozenset({"admin"})

_SAFE_URL_TAILS = {"hook", "send", "webhook", "alert", "notify", "v2", "bot",
                   "open-apis", "messages", "cards"}
_URL_KEYS = {"url", "target", "webhook", "endpoint", "href", "link"}


def _safe_url(url: str) -> str:
    """URL 脱敏：去掉 query/fragment，并把疑似密钥的末段路径替换为 ***。"""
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
    """递归擦除：敏感键值 -> ***；URL 形态字段走 _safe_url；查询串密钥擦除。"""
    low = str(key or "").lower()
    if isinstance(value, dict):
        return {k: _scrub(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    if isinstance(value, str):
        if low in _URL_KEYS or "://" in value:
            scrubbed = _safe_url(value)
            # 若是纯文本里夹带 URL，也把 query 密钥清掉
            return scrubbed if scrubbed else "***"
        try:
            parts = urlsplit(value)
            if parts.query:
                for _, secret in parse_qsl(parts.query, keep_blank_values=False):
                    if secret:
                        value = value.replace(secret, "***")
        except ValueError:
            pass
    return value


def _norm_actor(actor, model: dict) -> dict:
    """归一化主体：支持 str(id) 或 dict；缺省字段按成员表/默认值补齐。"""
    defaults = dict(model.get("defaults") or {})
    raw = dict(actor) if isinstance(actor, dict) else (
        {"id": str(actor)} if actor not in (None, "") else {})
    actor_id = str(raw.get("id") or raw.get("owner") or raw.get("actor") or "")
    members = {}
    for m in model.get("members") or []:
        if isinstance(m, dict) and m.get("id"):
            members[str(m["id"])] = m
    member = members.get(actor_id, {}) if actor_id else {}

    def pick(*keys, default=""):
        for k in keys:
            v = raw.get(k)
            if v not in (None, ""):
                return str(v)
        return default

    org = pick("org", default=str(member.get("org") or defaults.get("org")
                                   or org_mod.DEFAULT_ORG))
    team = pick("team", default=str(member.get("team") or defaults.get("team")
                                    or org_mod.DEFAULT_TEAM))
    position = pick("position", default=str(member.get("position")
                                            or defaults.get("position")
                                            or org_mod.DEFAULT_POSITION))
    # 角色：显式 role 优先；否则 position -> positions[position].role；再退默认
    role = pick("role", default="")
    positions = model.get("positions") or {}
    if not role:
        pinfo = positions.get(position) if isinstance(positions, dict) else None
        if isinstance(pinfo, dict) and pinfo.get("role"):
            role = str(pinfo["role"])
        elif isinstance(pinfo, str):
            role = pinfo
        else:
            role = str(member.get("role") or defaults.get("role")
                       or org_mod.DEFAULT_ROLE)
    return {"id": actor_id or "anonymous", "org": org, "team": team,
            "position": position, "role": role}


def _norm_resource(resource) -> dict:
    if resource is None:
        return {}
    if isinstance(resource, (str, Path)):
        return {"path": str(resource)}
    if isinstance(resource, dict):
        out = {}
        for k, v in resource.items():
            out[str(k)] = v if isinstance(v, (str, int, float, bool)) or v is None \
                else str(v)
        # 兼容 tenant 别名
        if "org" not in out and out.get("tenant"):
            out["org"] = out["tenant"]
        if "org" not in out and isinstance(out.get("tenant"), str):
            out["org"] = out["tenant"]
        return out
    return {"value": str(resource)}


def _role_permissions(role: str, model: dict) -> set[str]:
    roles = model.get("roles") or {}
    entry = roles.get(role) if isinstance(roles, dict) else None
    if isinstance(entry, dict):
        perms = entry.get("permissions") or entry.get("actions") or []
    elif isinstance(entry, (list, tuple)):
        perms = entry
    else:
        perms = []
    return {str(p) for p in perms if str(p) in ACTIONS}


def matrix(model: dict | None = None) -> dict:
    """导出 角色 → 允许动作列表（供测试逐格核对与后续 CLI/控制台共用）。"""
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    roles = model.get("roles") or {}
    return {str(role): [a for a in ACTIONS if a in _role_permissions(str(role), model)]
            for role in roles}


def allowed_actions(actor, model: dict | None = None) -> list[str]:
    """T-1081：返回 actor 对应角色允许的动作清单（与 matrix/can 同源）。

    控制台身份页直接用本函数展示「我能做什么」，不另复制权限表。
    """
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    norm = _norm_actor(actor, model)
    return list(matrix(model).get(norm["role"], []))


def _audit_deny(log_file, actor: dict, action: str, resource: dict,
                reason: str) -> dict | None:
    """越权拒绝统一写审计（敏感字段/URL 先擦除，log.audit 再兜底脱敏）。"""
    fields = _scrub({
        "actor": actor,
        "requested_action": str(action),
        "resource": resource,
        "reason": reason,
    })
    try:
        return log_mod.audit(log_file, AUDIT_ACTION_DENIED,
                             **fields)
    except OSError:
        return None


def can(actor, action, resource=None, *, model: dict | None = None,
        log_file: str | Path = DEFAULT_LOG_FILE, audit: bool = True,
        config_path: str | Path | None = None) -> dict:
    """集中权限判定：返回决策 dict（``allow`` 为 True 才允许执行）。

    - actor：str（成员 id）或 dict（id/org/team/position/role 任意子集）；
    - action：8 类动作之一（大小写/空格归一化，未知动作恒拒）；
    - resource：dict（org/team 等）或路径；缺 org 时只做 RBAC，带 org 时做
      ABAC 租户匹配（跨组织恒拒；跨团队仅 admin 角色允许）；
    - 越权时写 ``permission.denied`` 审计，日志文件为 ``log_file``。
    """
    if not isinstance(model, dict):
        if config_path is not None:
            model = org_mod.load_org_config(path=config_path, force=False)
        else:
            model = org_mod.load_org_config()
    act = str(action or "").strip().lower()
    norm_actor = _norm_actor(actor, model)
    norm_res = _norm_resource(resource)
    role = norm_actor["role"]

    reason = "allowed"
    allow = True
    if act not in ACTIONS:
        allow, reason = False, f"unknown_action:{action}"
    else:
        perms = _role_permissions(role, model)
        if act not in perms:
            allow = False
            reason = f"role_denied:{role}:{act}"
        else:
            res_org = str(norm_res.get("org") or "").strip()
            res_team = str(norm_res.get("team") or "").strip()
            if res_org and res_org != norm_actor["org"]:
                allow = False
                reason = (f"org_mismatch:{norm_actor['org']}->{res_org}")
            elif (res_team and res_team != norm_actor["team"]
                  and role not in CROSS_TEAM_ROLES):
                allow = False
                reason = (f"team_mismatch:{norm_actor['team']}->{res_team}")

    audit_event = None
    if not allow and audit:
        audit_event = _audit_deny(log_file, norm_actor, act, norm_res, reason)

    return {
        "allow": bool(allow),
        "decision": "allow" if allow else "deny",
        "reason": reason,
        "actor": norm_actor,
        "role": role,
        "position": norm_actor["position"],
        "org": norm_actor["org"],
        "team": norm_actor["team"],
        "action": act,
        "resource": norm_res,
        "audit_event": audit_event,
    }


def is_allowed(actor, action, resource=None, **kwargs) -> bool:
    """布尔快捷方式：与 ``can()[``allow``]`` 完全同源。"""
    return bool(can(actor, action, resource, **kwargs)["allow"])


def explain(actor, action, resource=None, **kwargs) -> dict:
    """CLI / 控制台共用入口：直接返回 ``can()`` 同一份决策 dict。"""
    return can(actor, action, resource, **kwargs)


# CLI / 控制台接入约定：两边只引用同一个函数对象（diff 为空）
cli_decision = can
console_decision = can
