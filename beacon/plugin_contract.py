# -*- coding: utf-8 -*-
"""灯台 Beacon · V13 预设计 A-4' 插件 SDK 契约（T-1101）。

只提供「契约 + 加载前校验器」，**不加载、不执行第三方插件**（V13 开卡受预算影子校准期约束）：

- ``load_schema(path)``                 读 config/plugin_contract.yaml（显式 UTF-8）；
- ``validate_plugin_manifest(raw, schema=None)``  声明 schema 正反例校验（缺字段 /
  非法版本 / 无权限声明 / 越权权限声明一律拒绝）；
- ``check_plugin_permissions(manifest, actor, permissions, ...)``  权限声明核验：
  无声明 / 越权声明必拒，逐动作交注入的 ``permissions.can()``（与 V11 集中权限
  单一决策点同源，越权由 can() 写审计）；
- ``EXAMPLE_MANIFEST``                   tests 复用的示例 manifest（合法且权限可核验）。

本模块刻意不提供任何「加载 / 执行插件」函数，调用方拿到的只有 True/False 与决策 dict。
"""
from __future__ import annotations

import re
from pathlib import Path

from . import org as org_mod
from . import paths as paths_mod

DEFAULT_SCHEMA_PATH = "config/plugin_contract.yaml"

# 内置兜底 schema（配置文件缺失时仍可用；字段与 yaml 保持一致）
_BUILTIN_SCHEMA: dict = {
    "required_fields": ["name", "version", "inputs", "outputs",
                        "required_permissions", "budget_hint", "trust_level"],
    "name_pattern": r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$",
    "version_pattern": r"^\d+\.\d+\.\d+$",
    "valid_permissions": list(org_mod.VALID_ACTIONS),
    "trust_levels": {
        "community": {"max_permissions": ["read", "add_goal", "publish_draft"]},
        "partner": {"max_permissions": ["read", "add_goal", "publish_draft",
                                        "dispatch", "export"]},
        "trusted": {"max_permissions": list(org_mod.VALID_ACTIONS)},
    },
    "budget_hint_fields": ["unit", "limit"],
    "io_name_pattern": r"^[A-Za-z_][A-Za-z0-9_]{0,63}$",
}

# 示例 manifest（合法、权限声明齐全、可被 check_plugin_permissions 核验）。
EXAMPLE_MANIFEST: dict = {
    "name": "demo_plugin",
    "version": "1.0.0",
    "inputs": ["goal_id", "budget"],
    "outputs": ["report"],
    "required_permissions": ["read", "add_goal"],
    "budget_hint": {"unit": "tokens", "limit": 1000},
    "trust_level": "community",
}


class ContractError(ValueError):
    """契约校验失败：插件声明不符合 schema（缺字段 / 非法枚举 / 权限越界）。"""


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


def validate_plugin_manifest(raw, schema: dict | None = None) -> dict:
    """manifest schema 校验：合法返回归一化 manifest，非法抛 ``ContractError``。

    逐项拒绝：非字典、缺字段、name/version 形态非法、inputs/outputs 非法元素、
    required_permissions 缺失或非法动作、权限声明超出 trust_level 上界（越权声明）、
    budget_hint 形状不合法、trust_level 非法枚举。
    """
    schema = schema if isinstance(schema, dict) else load_schema()
    if not isinstance(raw, dict):
        raise ContractError("manifest 必须是字典")

    required = _as_list(schema.get("required_fields")) or \
        _BUILTIN_SCHEMA["required_fields"]
    missing = [k for k in required if k not in raw or raw[k] in (None, "")]
    if missing:
        raise ContractError(f"manifest 缺字段：{', '.join(missing)}")

    manifest = dict(raw)

    # name / version 形态
    name_re = re.compile(str(schema.get("name_pattern") or
                             _BUILTIN_SCHEMA["name_pattern"]))
    if not name_re.match(str(manifest["name"])):
        raise ContractError(f"非法插件名：{manifest['name']!r}")
    version_re = re.compile(str(schema.get("version_pattern") or
                                _BUILTIN_SCHEMA["version_pattern"]))
    if not version_re.match(str(manifest["version"])):
        raise ContractError(f"非法版本号：{manifest['version']!r}")

    # inputs / outputs：允许空列表，但元素须是合法参数名
    io_re = re.compile(str(schema.get("io_name_pattern") or
                           _BUILTIN_SCHEMA["io_name_pattern"]))
    for field in ("inputs", "outputs"):
        values = _as_list(manifest[field]) \
            if manifest[field] not in (None, "") else []
        bad = [v for v in values if not io_re.match(v)]
        if bad:
            raise ContractError(f"非法 {field}：{', '.join(bad)}")
        manifest[field] = list(dict.fromkeys(values))

    # 权限声明：必须非空、全部合法、且不超出 trust_level 上界
    levels = schema.get("trust_levels") or _BUILTIN_SCHEMA["trust_levels"]
    trust = str(manifest["trust_level"]).strip().lower()
    if trust not in levels:
        raise ContractError(f"非法信任等级：{manifest['trust_level']!r}")
    manifest["trust_level"] = trust

    valid_perms = set(_as_list(schema.get("valid_permissions")) or
                      org_mod.VALID_ACTIONS)
    perms = _as_list(manifest["required_permissions"])
    if not perms:
        raise ContractError("required_permissions 不能为空（无权限声明的插件必拒）")
    bad_perms = [p for p in perms if p not in valid_perms]
    if bad_perms:
        raise ContractError(f"非法权限动作：{', '.join(bad_perms)}")
    ceiling_entry = levels.get(trust) or {}
    ceiling = set(_as_list(ceiling_entry.get("max_permissions"))) \
        if isinstance(ceiling_entry, dict) else set()
    over = [p for p in perms if p not in ceiling]
    if over:
        raise ContractError(
            f"越权权限声明：信任等级 {trust} 不允许 {', '.join(over)}")
    manifest["required_permissions"] = list(dict.fromkeys(perms))

    # 预算声明：字典且含 unit/limit 形状字段
    budget = manifest["budget_hint"]
    if not isinstance(budget, dict):
        raise ContractError("budget_hint 必须是字典")
    need_fields = _as_list(schema.get("budget_hint_fields")) or \
        _BUILTIN_SCHEMA["budget_hint_fields"]
    missing_budget = [k for k in need_fields if k not in budget]
    if missing_budget:
        raise ContractError(f"budget_hint 缺字段：{', '.join(missing_budget)}")
    if "limit" in budget and not str(budget["limit"]).strip().lstrip("-").isdigit():
        raise ContractError("budget_hint.limit 必须是整数")

    return manifest


def _actor_positions(actor, model: dict) -> list[str]:
    """把 actor 解析为岗位列表：显式 position 优先，其次成员表/默认岗位。"""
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


def check_plugin_permissions(manifest, actor, permissions, *, model: dict | None = None,
                             log_file: str | Path = "beacon.log",
                             audit: bool = True) -> dict:
    """权限声明核验：返回可 JSON 序列化的决策 dict（``allow`` 为 True 才允许加载）。

    规则：
    1. manifest 先过 schema（非法声明恒拒，含无权限声明）；
    2. manifest 每个 ``required_permissions`` 动作都必须由 actor 通过
       ``permissions.can`` 判定通过（越权声明必拒）；
    3. 任一环节拒绝即 allow=False，审计由 ``permissions.can`` 统一写（同源，diff 为空）。

    本函数只判定、不加载执行插件。``permissions`` 为注入的权限提供者，须实现
    ``can(actor, action, resource=None, **kwargs) -> dict``。
    """
    try:
        m = validate_plugin_manifest(manifest)
    except ContractError as exc:
        return {"allow": False, "decision": "deny", "reason": f"schema_invalid:{exc}",
                "actor": actor if isinstance(actor, dict) else str(actor),
                "plugin": manifest.get("name", "") if isinstance(manifest, dict) else "",
                "action": "load_plugin", "denied_actions": [], "audit_event": None}

    model = model if isinstance(model, dict) else org_mod.load_org_config()
    resource = {"kind": "plugin", "name": m["name"],
                "trust_level": m["trust_level"]}

    denied = []
    decisions = {}
    for action in m["required_permissions"]:
        res = permissions.can(actor, action, resource, model=model,
                              log_file=log_file, audit=audit)
        decisions[action] = res
        if not res.get("allow"):
            denied.append(action)
    allow = not denied
    actor_positions = set(_actor_positions(actor, model))
    return {
        "allow": allow,
        "decision": "allow" if allow else "deny",
        "reason": "allowed" if allow else "permission_declared:" + ",".join(denied),
        "actor": actor if isinstance(actor, dict) else str(actor),
        "role": role_from_position(sorted(actor_positions)[0], model)
                if actor_positions else "",
        "plugin": m["name"],
        "trust_level": m["trust_level"],
        "action": "load_plugin",
        "denied_actions": denied,
        "decisions": decisions,
        "audit_event": None,
    }


def is_allowed(actor, manifest, permissions, **kwargs) -> bool:
    """布尔快捷方式：与 ``check_plugin_permissions()[allow]`` 完全同源。"""
    return bool(check_plugin_permissions(manifest, actor, permissions, **kwargs)["allow"])
