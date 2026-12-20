# -*- coding: utf-8 -*-
"""灯台 Beacon · V13 预设计 A-3' 工作流产物 schema 与授权契约（T-1100）。

只提供「契约 API」，不接编排主链路、不执行任何阶段：

- ``load_schema(path)``  读 config/workflow_schema.yaml（显式 UTF-8，坏配置回退内置）；
- ``validate_workflow(raw, schema=None)``  七阶段 schema 校验：未知阶段 / 缺参数 /
  非法开关 / 非法枚举一律拒绝，合法返回规范化前的原始 dict；
- ``authorize_stages(actor, workflow, permissions, ...)``  逐阶段权限校验：每个 enabled
  阶段的 required_permission 必须经 ``permissions.can`` 判定通过，否则该阶段开关被拒
  并落审计（can 同源，diff 为空）；
- ``normalize_workflow(raw, schema=None)``  规范化：补齐七阶段默认值、固定阶段顺序、
  归一化字段，保证二次 normalize diff 为空（界面与 yaml 双向同步基础）。

本模块刻意不提供任何「执行阶段 / 编排调度」函数，调用方拿到的只有校验结果与决策 dict。
"""
from __future__ import annotations

from pathlib import Path

from . import paths as paths_mod

DEFAULT_SCHEMA_PATH = "config/workflow_schema.yaml"

# 内置兜底 schema（配置文件缺失或损坏时仍可用；字段与 yaml 保持一致）
_BUILTIN_SCHEMA: dict = {
    "stage_order": ["goal", "decompose", "approve", "dispatch", "watchdog",
                    "close", "report"],
    "valid_actions": ["add_goal", "publish_draft", "approve", "dispatch",
                      "land", "spend", "export", "read"],
    "stages": {
        "goal": {"enabled": True, "required_permission": "add_goal",
                 "params": {"min": 1, "max": 100, "mode": "manual"}},
        "decompose": {"enabled": True, "required_permission": "publish_draft",
                      "params": {"max_paths": 12, "strategy": "balanced"}},
        "approve": {"enabled": True, "required_permission": "approve",
                    "params": {"mode": "human"}},
        "dispatch": {"enabled": True, "required_permission": "dispatch",
                     "params": {"max_concurrency": 8, "strategy": "parallel"}},
        "watchdog": {"enabled": True, "required_permission": "read",
                     "params": {"timeout": 3600, "mode": "alert"}},
        "close": {"enabled": True, "required_permission": "land",
                  "params": {"strategy": "merge"}},
        "report": {"enabled": True, "required_permission": "export",
                   "params": {"channel": "daily", "mode": "markdown"}},
    },
    "enums": {
        "goal.mode": ["manual", "auto"],
        "decompose.strategy": ["balanced", "depth_first", "breadth_first"],
        "approve.mode": ["human", "auto"],
        "dispatch.strategy": ["parallel", "serial"],
        "watchdog.mode": ["alert", "block", "ignore"],
        "close.strategy": ["merge", "squash"],
        "report.channel": ["daily", "weekly"],
        "report.mode": ["markdown", "json"],
    },
}

# 整数参数必须为正数（0/负数视为非法）
_INTEGER_PARAMS = {"min", "max", "max_paths", "max_concurrency", "timeout"}


class ContractError(ValueError):
    """契约校验失败：workflow 不符合 schema（未知阶段 / 缺参数 / 非法开关 / 非法枚举）。"""


def load_schema(path: str | Path | None = None) -> dict:
    """读 schema 配置；文件缺失 / 损坏时回退内置 schema（不崩）。"""
    cfg_path = Path(path) if path is not None else \
        Path(__file__).resolve().parent.parent / DEFAULT_SCHEMA_PATH
    try:
        text = cfg_path.read_text(encoding="utf-8-sig")
    except OSError:
        return _copy_builtin()
    try:
        data = paths_mod.parse_simple_yaml(text)
    except Exception:  # noqa: BLE001 - 坏配置回退内置 schema
        return _copy_builtin()
    if not isinstance(data, dict) or not data.get("stages") or not data.get("stage_order"):
        return _copy_builtin()
    return data


def _copy_builtin() -> dict:
    # 深拷贝一层，避免调用方修改污染模块常量
    import copy
    return copy.deepcopy(_BUILTIN_SCHEMA)


def _stage_order(schema: dict) -> list[str]:
    order = schema.get("stage_order") or _BUILTIN_SCHEMA["stage_order"]
    return [str(s) for s in order]


def _stages(schema: dict) -> dict:
    stages = schema.get("stages")
    return stages if isinstance(stages, dict) and stages else _BUILTIN_SCHEMA["stages"]


def _enums(schema: dict) -> dict:
    enums = schema.get("enums")
    return enums if isinstance(enums, dict) else _BUILTIN_SCHEMA["enums"]


def _valid_actions(schema: dict) -> set[str]:
    acts = schema.get("valid_actions") or _BUILTIN_SCHEMA["valid_actions"]
    return {str(a) for a in acts}


def validate_workflow(raw, schema: dict | None = None) -> dict:
    """schema 校验：合法返回原始 workflow dict（未规范化），非法抛 ``ContractError``。

    逐项拒绝：非字典、缺 stages、未知阶段（含多余阶段）、阶段非字典、enabled 非 bool、
    缺 required_permission 或非法动作、缺参数 / 参数值非法（整数非正 / 枚举越界）。
    """
    schema = schema if isinstance(schema, dict) else load_schema()
    if not isinstance(raw, dict):
        raise ContractError("workflow 必须是字典")

    raw_stages = raw.get("stages")
    if not isinstance(raw_stages, dict):
        raise ContractError("workflow 缺 stages 或 stages 非字典")

    order = _stage_order(schema)
    stages_def = _stages(schema)
    enums = _enums(schema)
    actions = _valid_actions(schema)

    # 未知阶段：出现 schema 未定义的阶段名即拒
    unknown = [s for s in raw_stages if s not in order or s not in stages_def]
    if unknown:
        raise ContractError("未知阶段：" + ", ".join(map(str, unknown)))

    # 必须包含全部七阶段（缺阶段即缺参数来源）
    missing = [s for s in order if s not in raw_stages]
    if missing:
        raise ContractError("缺阶段：" + ", ".join(missing))

    for name in order:
        node = raw_stages[name]
        if not isinstance(node, dict):
            raise ContractError(f"阶段 {name} 必须是字典")
        if "enabled" not in node:
            raise ContractError(f"阶段 {name} 缺 enabled 开关")
        if not isinstance(node["enabled"], bool):
            raise ContractError(f"阶段 {name} 的 enabled 必须是布尔值")
        perm = node.get("required_permission")
        if perm in (None, ""):
            raise ContractError(f"阶段 {name} 缺 required_permission")
        if str(perm) not in actions:
            raise ContractError(f"阶段 {name} 非法权限动作：{perm!r}")

        params = node.get("params")
        if not isinstance(params, dict):
            raise ContractError(f"阶段 {name} 缺 params 或 params 非字典")
        expected = stages_def[name].get("params") or {}
        for key, default in expected.items():
            if key not in params:
                raise ContractError(f"阶段 {name} 缺参数：{key}")
            value = params[key]
            enum_key = f"{name}.{key}"
            if enum_key in enums:
                allowed = [str(v) for v in enums[enum_key]]
                if str(value) not in allowed:
                    raise ContractError(
                        f"阶段 {name} 参数 {key} 非法值：{value!r}（允许 {allowed}）")
            elif key in _INTEGER_PARAMS or isinstance(default, int):
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise ContractError(
                        f"阶段 {name} 参数 {key} 必须是正整数，得到 {value!r}")
    return raw


def normalize_workflow(raw, schema: dict | None = None) -> dict:
    """规范化 workflow：补齐七阶段默认参数、固定阶段顺序、归一化字段。

    幂等保证：对同一输入二次调用返回完全相等（diff 为空）的 dict。
    仅按 schema 默认值补齐缺失的可选字段，不覆盖调用方显式给出的合法值。
    """
    schema = schema if isinstance(schema, dict) else load_schema()
    # 先校验；非法 workflow 不参与规范化
    validate_workflow(raw, schema)
    order = _stage_order(schema)
    stages_def = _stages(schema)

    result = {"stages": {}}
    for name in order:
        node = raw["stages"][name]
        default = stages_def[name]
        params = dict(default.get("params") or {})
        # 用调用方显式值覆盖默认（已通过 validate，形态合法）
        params.update(node["params"])
        result["stages"][name] = {
            "enabled": bool(node["enabled"]),
            "required_permission": str(node["required_permission"]),
            "params": params,
        }
    # 保留调用方的其他顶层元字段（如 id/version/title），保持稳定顺序
    normalized = {k: v for k, v in raw.items() if k != "stages"}
    normalized["stages"] = result["stages"]
    return normalized


def authorize_stages(actor, workflow, permissions, *, model: dict | None = None,
                     log_file: str | Path = "beacon.log", audit: bool = True,
                     schema: dict | None = None) -> dict:
    """逐阶段权限校验：仅对 enabled 阶段校验 required_permission。

    每个阶段的权限判定直接调用注入的 ``permissions.can``（与 V11 集中权限单一决策点
    同源，diff 为空）；任一 enabled 阶段未授权 → 该阶段开关被拒（allow=False），
    越权由 ``permissions.can`` 统一写审计。返回可 JSON 序列化的决策 dict。
    """
    schema = schema if isinstance(schema, dict) else load_schema()
    try:
        validate_workflow(workflow, schema)
    except ContractError as exc:
        return {"allow": False, "decision": "deny", "reason": f"schema_invalid:{exc}",
                "actor": actor if isinstance(actor, dict) else str(actor),
                "stage_decisions": {}, "denied_stages": [], "audit_event": None}

    can = permissions.can
    can_kwargs = {}
    if model is not None:
        can_kwargs["model"] = model
    stage_decisions = {}
    denied = []
    for name, node in workflow["stages"].items():
        if not node.get("enabled"):
            stage_decisions[name] = {"enabled": False, "checked": False,
                                     "decision": "skipped", "allow": True}
            continue
        action = node["required_permission"]
        resource = {"kind": "workflow_stage", "stage": name}
        res = can(actor, action, resource, log_file=log_file, audit=audit,
                  **can_kwargs)
        stage_decisions[name] = {"enabled": True, "checked": True,
                                 "decision": res.get("decision"),
                                 "allow": bool(res.get("allow")),
                                 "reason": res.get("reason"),
                                 "audit_event": res.get("audit_event")}
        if not res.get("allow"):
            denied.append(name)

    allow = not denied
    return {
        "allow": allow,
        "decision": "allow" if allow else "deny",
        "reason": "allowed" if allow else "unauthorized_stages:" + ",".join(denied),
        "actor": actor if isinstance(actor, dict) else str(actor),
        "denied_stages": denied,
        "stage_decisions": stage_decisions,
        "audit_event": None,
    }


def is_allowed(actor, workflow, permissions, **kwargs) -> bool:
    """布尔快捷方式：与 ``authorize_stages()[allow]`` 完全同源。"""
    return bool(authorize_stages(actor, workflow, permissions, **kwargs)["allow"])
