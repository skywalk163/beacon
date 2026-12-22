# -*- coding: utf-8 -*-
"""灯台 Beacon · V13 A-4 工作流执行器（T-1173）。

把 ``beacon/workflow_contract.py`` 的契约接到编排主链路：

- ``load_workflow(app_or_path)``：读 ``workflow.yaml``（或应用记录 / 内联 dict），
  走 ``validate_workflow`` + ``normalize_workflow``，返回规范化后的 workflow；
- ``stage_enabled(workflow, stage)`` / ``stage_params(workflow, stage)``：
  查询七阶段开关与参数；
- ``authorize_workflow(actor, workflow, permissions)``：逐阶段走
  ``authorize_stages``（与 permissions.can 同源）；有越权阶段 → 403
  （``WorkflowPermissionError``）+ 审计（workflow.authorize_denied）。

只做加载 / 开关 / 授权，不改 decompose 等核心算法。
"""
from __future__ import annotations

import os
from pathlib import Path

from . import log as log_mod
from . import paths as paths_mod
from . import permissions as perm_mod
from . import workflow_contract as wc

DEFAULT_WORKFLOW_FILENAME = "workflow.yaml"
DEFAULT_LOG_FILE = "beacon.log"


class WorkflowError(ValueError):
    """工作流加载 / 规范化失败（文件缺失或 schema 不合法）。"""


class WorkflowPermissionError(WorkflowError):
    """工作流阶段越权：HTTP 语义 403，携带 authorize_stages 决策 dict。"""

    status_code = 403

    def __init__(self, message: str, *, decision: dict | None = None):
        super().__init__(message)
        self.decision = decision or {}


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_log_file(log_file: str | Path | None = None) -> Path:
    if log_file is not None:
        return Path(log_file)
    env_root = str(os.environ.get("BEACON_DATA_ROOT") or "").strip()
    root = Path(env_root).expanduser() if env_root else _repo_root()
    return root / DEFAULT_LOG_FILE


def _validate_normalize(raw, schema: dict | None = None) -> dict:
    try:
        wc.validate_workflow(raw, schema)
        return wc.normalize_workflow(raw, schema)
    except wc.ContractError as exc:
        raise WorkflowError(f"workflow 不符合 schema：{exc}") from exc


def _read_yaml_file(path: Path, schema: dict | None = None) -> dict:
    if not path.exists():
        raise WorkflowError(f"workflow 文件不存在：{path}")
    try:
        raw = paths_mod.parse_simple_yaml(
            path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise WorkflowError(f"读取 workflow 失败：{path}（{exc}）") from exc
    return _validate_normalize(raw, schema)


def _workflow_candidates_for_ref(ref: str, search_dir: Path | None = None) -> list[Path]:
    name = str(ref or "").strip()
    roots: list[Path] = []
    if search_dir is not None:
        roots.append(Path(search_dir))
    roots.extend([
        _repo_root() / "config" / "workflows",
        _repo_root() / "workflows",
        Path.cwd() / "config" / "workflows",
        Path.cwd() / "workflows",
        Path.cwd(),
    ])
    candidates: list[Path] = []
    for root in roots:
        for filename in (f"{name}.yaml", f"{name}.yml"):
            candidates.append(root / filename)
    # 同目录下的 workflow.yaml 也可作为应用工作流
    for root in roots:
        candidates.append(root / DEFAULT_WORKFLOW_FILENAME)
    return candidates


def load_workflow(app_or_path, *, schema: dict | None = None,
                  search_dir: str | Path | None = None) -> dict:
    """加载并规范化 workflow。

    支持三种入参：
    - ``workflow.yaml`` 路径（或目录，自动找目录下 workflow.yaml）；
    - 应用记录 dict：优先取 ``workflow``（内联 dict 或路径）/ ``workflow_path``，
      其次按 ``workflow_ref`` 在 config/workflows 等目录找 ``<ref>.yaml``；
    - 已内联的 workflow dict（含 ``stages``）。

    一律经过 validate_workflow + normalize_workflow；非法即抛 WorkflowError。
    """
    if app_or_path is None:
        raise WorkflowError("缺少 workflow（路径或 dict）")
    if isinstance(app_or_path, (str, Path)):
        path = Path(app_or_path).expanduser()
        if path.is_dir():
            path = path / DEFAULT_WORKFLOW_FILENAME
        return _read_yaml_file(path, schema)
    if not isinstance(app_or_path, dict):
        raise WorkflowError(f"不支持的 workflow 入参：{type(app_or_path).__name__}")

    if "stages" in app_or_path:
        return _validate_normalize(app_or_path, schema)

    inline = app_or_path.get("workflow")
    if isinstance(inline, dict):
        return _validate_normalize(inline, schema)
    for key in ("workflow", "workflow_path", "workflow_yaml"):
        value = app_or_path.get(key)
        if value in (None, ""):
            continue
        path = Path(str(value)).expanduser()
        if not path.is_absolute():
            # 相对路径按 search_dir（若有）或仓库根解析
            base = Path(search_dir) if search_dir is not None else _repo_root()
            if not path.exists():
                path = base / path
        return _read_yaml_file(path, schema)

    ref = str(app_or_path.get("workflow_ref") or "").strip()
    if not ref:
        raise WorkflowError("应用记录缺 workflow / workflow_path / workflow_ref")
    for candidate in _workflow_candidates_for_ref(
            ref, Path(search_dir) if search_dir is not None else None):
        if candidate.exists():
            return _read_yaml_file(candidate, schema)
    raise WorkflowError(f"找不到 workflow_ref={ref} 对应的 workflow.yaml")


def normalize(workflow: dict, *, schema: dict | None = None) -> dict:
    """规范化（幂等）；非法 workflow 抛 WorkflowError。"""
    return _validate_normalize(workflow, schema)


def active_stages(workflow: dict, *, schema: dict | None = None) -> list[str]:
    """返回 enabled 的阶段名（按 schema 固定阶段顺序）。"""
    wf = normalize(workflow, schema=schema) if not _is_normalized(workflow) \
        else workflow
    order = list((workflow and wf.get("stages") and list(wf["stages"])) or [])
    return [name for name in order if bool(wf["stages"][name].get("enabled"))]


def _is_normalized(workflow: dict) -> bool:
    if not isinstance(workflow, dict):
        return False
    stages = workflow.get("stages")
    if not isinstance(stages, dict) or not stages:
        return False
    return all(isinstance(node, dict) and isinstance(node.get("enabled"), bool)
               and isinstance(node.get("params"), dict)
               and node.get("required_permission")
               for node in stages.values())


def stage_enabled(workflow: dict, stage: str, *,
                  schema: dict | None = None) -> bool:
    """查询某阶段开关；未知阶段抛 WorkflowError。"""
    wf = workflow if _is_normalized(workflow) else normalize(workflow, schema=schema)
    stages = wf.get("stages") or {}
    if stage not in stages:
        raise WorkflowError(f"未知工作流阶段：{stage}")
    return bool(stages[stage].get("enabled"))


def stage_params(workflow: dict, stage: str, *,
                 schema: dict | None = None) -> dict:
    """查询某阶段参数（返回副本）；未知阶段抛 WorkflowError。"""
    wf = workflow if _is_normalized(workflow) else normalize(workflow, schema=schema)
    stages = wf.get("stages") or {}
    if stage not in stages:
        raise WorkflowError(f"未知工作流阶段：{stage}")
    return dict((stages[stage].get("params") or {}))


def authorize_workflow(actor, workflow, permissions=None, *,
                       model: dict | None = None,
                       log_file: str | Path | None = None,
                       audit: bool = True,
                       schema: dict | None = None) -> dict:
    """逐阶段权限校验：越权阶段开关 → 403（WorkflowPermissionError）+ 审计。

    权限判定直接复用 ``workflow_contract.authorize_stages``（内部走
    ``permissions.can``，与 V11 集中权限单一决策点同源）。
    """
    permissions = permissions if permissions is not None else perm_mod
    wf = workflow if _is_normalized(workflow) else normalize(workflow, schema=schema)
    log_path = _resolve_log_file(log_file)
    decision = wc.authorize_stages(
        actor, wf, permissions, model=model, log_file=log_path, audit=audit,
        schema=schema)
    actor_id = actor.get("id") if isinstance(actor, dict) else str(actor or "")
    if not decision.get("allow"):
        if audit:
            try:
                log_mod.audit(log_path, "workflow.authorize_denied",
                              actor=actor_id,
                              denied_stages=list(decision.get("denied_stages")
                                                 or []),
                              reason=decision.get("reason", ""))
            except OSError:
                pass
        raise WorkflowPermissionError(
            f"403 工作流阶段越权：{decision.get('reason', '')}",
            decision=decision)
    if audit:
        try:
            log_mod.audit(log_path, "workflow.authorize", actor=actor_id,
                          enabled_stages=active_stages(wf))
        except OSError:
            pass
    return decision