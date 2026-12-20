# -*- coding: utf-8 -*-
"""灯台 Beacon · V13 预设计 A-1' 应用模板 schema 与风险权限封顶契约（T-1099）。

只提供「契约 API」，不创建应用实体、不放开全员自造、不接主链路：

- ``load_schema(path)``      读 config/app_template_schema.yaml（显式 UTF-8）；
- ``validate_template(raw, schema=None)``  schema 正反例校验（缺字段 / 非法风险等级 /
  权限越界一律拒绝）；
- ``can_create(actor, template, permissions, ...)`` 权限封顶判定：创建者岗位角色必须覆盖
  模板 required_roles，且所需权限不得超过自身岗位权限；判定一律走注入的
  ``permissions.can()``（与 V11 集中权限单一决策点同源，diff 为空），越权由 can() 写审计。

本模块刻意不提供任何「实例化 / 创建应用」函数，调用方拿到的只有 True/False 与决策 dict。
"""
from __future__ import annotations

import re
from pathlib import Path

from . import org as org_mod
from . import paths as paths_mod

DEFAULT_SCHEMA_PATH = "config/app_template_schema.yaml"

# 内置兜底 schema（配置文件缺失时仍可用；字段与 yaml 保持一致）
_BUILTIN_SCHEMA: dict = {
    "required_fields": ["id", "title", "risk_level", "required_roles",
                        "max_permissions", "budget_defaults", "workflow_ref",
                        "depends_knowledge"],
    "risk_levels": {
        "low": {"max_permissions": ["add_goal", "read", "publish_draft"]},
        "medium": {"max_permissions": ["add_goal", "read", "publish_draft", "dispatch"]},
        "high": {"max_permissions": list(org_mod.VALID_ACTIONS)},
        "critical": {"max_permissions": list(org_mod.VALID_ACTIONS)},
    },
    "valid_roles": ["owner", "lead", "reviewer", "member", "viewer", "finance"],
    "valid_permissions": list(org_mod.VALID_ACTIONS),
    "budget_defaults_fields": ["unit", "limit"],
    "workflow_ref_pattern": r"^wf-[A-Za-z0-9_-]+$",
    "knowledge_id_pattern": r"^K-[A-Za-z0-9_-]+$",
}


class ContractError(ValueError):
    """契约校验失败：模板不符合 schema（缺字段 / 非法枚举 / 权限越界）。"""


def load_schema(path: str | Path | None = None) -> dict:
    """读 schema 配置；文件缺失 / 损坏时回退内置 schema（不崩）。"""
    cfg_path = Path(path) if path is not None else \
        Path(__file__).resolve().parent.parent / DEFAULT_SCHEMA_PATH
    try:
        text = cfg_path.read_text(encoding="utf-8-sig")
    except OSError:
        return dict(_BUILTIN_SCHEMA)
    try:
        data = paths_mod.parse_simple_yaml(text)
    except Exception:  # noqa: BLE001 - 坏配置回退内置 schema
        return dict(_BUILTIN_SCHEMA)
    if not isinstance(data, dict) or not data.get("required_fields"):
        return dict(_BUILTIN_SCHEMA)
    return data


def _as_list(value) -> list:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return []


def validate_template(raw, schema: dict | None = None) -> dict:
    """schema 校验：合法返回归一化模板 dict，非法抛 ``ContractError``。

    逐项拒绝：非字典、缺字段、risk_level 非法、required_roles/max_permissions 非法元素、
    max_permissions 超出 risk_level 对应上界（权限越界）、budget_defaults 形状不合法、
    workflow_ref / depends_knowledge 形态非法。
    """
    schema = schema if isinstance(schema, dict) else load_schema()
    if not isinstance(raw, dict):
        raise ContractError("模板必须是字典")

    required = _as_list(schema.get("required_fields")) or _BUILTIN_SCHEMA["required_fields"]
    missing = [k for k in required if k not in raw or raw[k] in (None, "")]
    if missing:
        raise ContractError(f"模板缺字段：{', '.join(missing)}")

    template = dict(raw)

    # 风险等级
    levels = schema.get("risk_levels") or _BUILTIN_SCHEMA["risk_levels"]
    risk = str(template["risk_level"]).strip().lower()
    if risk not in levels:
        raise ContractError(f"非法风险等级：{template['risk_level']!r}")
    template["risk_level"] = risk

    # 角色
    valid_roles = set(_as_list(schema.get("valid_roles")) or
                      _BUILTIN_SCHEMA["valid_roles"])
    roles = _as_list(template["required_roles"])
    if not roles:
        raise ContractError("required_roles 不能为空")
    bad_roles = [r for r in roles if r not in valid_roles]
    if bad_roles:
        raise ContractError(f"非法角色：{', '.join(bad_roles)}")
    template["required_roles"] = list(dict.fromkeys(roles))

    # 权限：必须都是合法动作，且不得超出风险等级上界（权限越界）
    valid_perms = set(_as_list(schema.get("valid_permissions")) or
                      org_mod.VALID_ACTIONS)
    perms = _as_list(template["max_permissions"])
    if not perms:
        raise ContractError("max_permissions 不能为空")
    bad_perms = [p for p in perms if p not in valid_perms]
    if bad_perms:
        raise ContractError(f"非法权限动作：{', '.join(bad_perms)}")
    ceiling_entry = levels.get(risk) or {}
    ceiling = set(_as_list(ceiling_entry.get("max_permissions"))) \
        if isinstance(ceiling_entry, dict) else set()
    over = [p for p in perms if p not in ceiling]
    if over:
        raise ContractError(
            f"权限越界：风险等级 {risk} 不允许 {', '.join(over)}")
    template["max_permissions"] = list(dict.fromkeys(perms))

    # 预算默认值：字典且至少含 unit/limit 形状字段（字段名可配）
    budget = template["budget_defaults"]
    if not isinstance(budget, dict):
        raise ContractError("budget_defaults 必须是字典")
    need_fields = _as_list(schema.get("budget_defaults_fields")) or \
        _BUILTIN_SCHEMA["budget_defaults_fields"]
    missing_budget = [k for k in need_fields if k not in budget]
    if missing_budget:
        raise ContractError(f"budget_defaults 缺字段：{', '.join(missing_budget)}")
    if "limit" in budget and not str(budget["limit"]).strip().lstrip("-").isdigit():
        raise ContractError("budget_defaults.limit 必须是整数")

    # workflow_ref 形态
    wf_re = re.compile(str(schema.get("workflow_ref_pattern") or
                           _BUILTIN_SCHEMA["workflow_ref_pattern"]))
    if not wf_re.match(str(template["workflow_ref"])):
        raise ContractError(f"非法 workflow_ref：{template['workflow_ref']!r}")

    # depends_knowledge：允许空列表（模板可不依赖知识），但元素须合法 K- 形态
    know = _as_list(template["depends_knowledge"]) \
        if template["depends_knowledge"] not in (None, "") else []
    k_re = re.compile(str(schema.get("knowledge_id_pattern") or
                          _BUILTIN_SCHEMA["knowledge_id_pattern"]))
    bad_know = [k for k in know if not k_re.match(k)]
    if bad_know:
        raise ContractError(f"非法 depends_knowledge：{', '.join(bad_know)}")
    template["depends_knowledge"] = list(dict.fromkeys(know))

    return template


def _actor_positions(actor, model: dict) -> list[str]:
    """把 actor 解析为岗位列表：显式 position 优先，其次成员表/默认岗位。"""
    norm = org_mod  # 引用以保持与 org 模型同源
    positions = set(model.get("positions") or norm.BUILTIN_POSITIONS)
    if isinstance(actor, dict):
        pos = actor.get("position")
        if pos not in (None, ""):
            return [str(pos)]
        actor_id = str(actor.get("id") or actor.get("owner") or actor.get("actor") or "")
        for m in model.get("members") or []:
            if isinstance(m, dict) and str(m.get("id")) == actor_id \
                    and m.get("position") not in (None, ""):
                return [str(m["position"])]
    return [str((model.get("defaults") or {}).get("position")
                or org_mod.DEFAULT_POSITION)]


def role_from_position(position: str, model: dict) -> str:
    """岗位 → 角色（与 org/permissions 的映射同源，不自建表）。"""
    positions = model.get("positions") or org_mod.BUILTIN_POSITIONS
    info = positions.get(position) if isinstance(positions, dict) else None
    if isinstance(info, dict) and info.get("role"):
        return str(info["role"])
    if isinstance(info, str):
        return info
    return str((model.get("defaults") or {}).get("role") or org_mod.DEFAULT_ROLE)


def can_create(actor, template, permissions, *, model: dict | None = None,
               log_file: str | Path = "beacon.log", audit: bool = True) -> dict:
    """权限封顶判定：返回可 JSON 序列化的决策 dict（``allow`` 为 True 才允许）。

    规则：
    1. 模板先过 schema（非法模板恒拒）；
    2. 创建者岗位角色必须覆盖 required_roles（所需角色对应的岗位权限不得低于
       模板要求的角色）——用 ``permissions.can`` 对每个 required_role 对应的岗位做
       ``read`` 判定，角色顺序以 org 岗位为准；
    3. 模板 max_permissions 中每个动作都必须由 actor 通过 ``permissions.can`` 判定通过；
    4. 任一环节拒绝即 allow=False，审计由 ``permissions.can`` 统一写（同源，diff 为空）。

    ``permissions`` 为注入的权限提供者，须实现 ``can(actor, action, resource=None,
    **kwargs) -> dict``（如 ``beacon.permissions`` 模块）。本模块不自建权限表。
    """
    schema = load_schema()
    try:
        tpl = validate_template(template, schema)
    except ContractError as exc:
        return {"allow": False, "decision": "deny", "reason": f"schema_invalid:{exc}",
                "actor": actor if isinstance(actor, dict) else str(actor),
                "template": str(template.get("id", "")) if isinstance(template, dict) else "",
                "action": "create_app", "denied_actions": [], "audit_event": None}

    model = model if isinstance(model, dict) else org_mod.load_org_config()
    can = permissions.can
    resource = {"kind": "app_template", "id": tpl["id"],
                "risk_level": tpl["risk_level"]}

    # 角色覆盖：required_roles 是岗位名（org 的 position）。创建者角色必须「覆盖」
    # 每个要求角色 = 创建者角色的权限集 ⊇ 要求角色的权限集（owner/admin 覆盖 member）。
    # 权限集取自 permissions.matrix（与 can 同一模型，同源，不自建权限表）。
    actor_positions = set(_actor_positions(actor, model))
    actor_role = role_from_position(sorted(actor_positions)[0], model) \
        if actor_positions else ""
    matrix = permissions.matrix(model) if hasattr(permissions, "matrix") else {}
    actor_perms = set(matrix.get(actor_role, []))
    uncovered = []
    for required in tpl["required_roles"]:
        req_role = role_from_position(required, model)
        req_perms = set(matrix.get(req_role, []))
        if not req_perms <= actor_perms:
            uncovered.append(required)
    if uncovered:
        return {"allow": False, "decision": "deny",
                "reason": "role_not_covered:" + ",".join(uncovered),
                "actor": actor if isinstance(actor, dict) else str(actor),
                "template": tpl["id"], "action": "create_app",
                "denied_actions": [], "audit_event": None,
                "role": actor_role, "positions": sorted(actor_positions)}

    # 逐动作判定：每一个 max_permissions 动作都必须过 permissions.can
    denied = []
    decisions = {}
    for action in tpl["max_permissions"]:
        res = can(actor, action, resource, model=model, log_file=log_file,
                  audit=audit)
        decisions[action] = res
        if not res.get("allow"):
            denied.append(action)
    allow = not denied
    return {
        "allow": allow,
        "decision": "allow" if allow else "deny",
        "reason": "allowed" if allow else "permission_cap:" + ",".join(denied),
        "actor": actor if isinstance(actor, dict) else str(actor),
        "role": role_from_position(sorted(actor_positions)[0], model)
                if actor_positions else "",
        "template": tpl["id"],
        "risk_level": tpl["risk_level"],
        "action": "create_app",
        "denied_actions": denied,
        "decisions": decisions,
        "audit_event": None,
    }


def is_allowed(actor, template, permissions, **kwargs) -> bool:
    """布尔快捷方式：与 ``can_create()[allow]`` 完全同源。"""
    return bool(can_create(actor, template, permissions, **kwargs)["allow"])
