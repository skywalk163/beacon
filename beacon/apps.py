# -*- coding: utf-8 -*-
"""灯台 Beacon · V13 A-1 应用实体与 CRUD（T-1170）。

把 ``beacon/app_contract.py`` 的模板契约落地为可持久化的应用对象：

- 存储：``apps/A-0001.json``（JSON，显式 UTF-8，ensure_ascii=False）；
- 创建：``create_app(actor, spec, permissions)`` 先走 ``validate_template`` 再走
  ``can_create``（权限封顶），越权一律 403（``AppPermissionError``）+ 审计；
- 查询：``list_apps(actor, scope)`` 按 org/team 过滤（跨 org 恒 0 泄漏）；
  ``show_app(app_id, ...)`` 单查（跨租户不可见）；
- 修改：``update_app`` / ``archive_app``（仅名称/状态/负责人可变，模板派生字段不可改，
  保证应用与模板 schema 逐项一致）。

本模块只做实体与 CRUD，不接编排主链路（那是 A-3 卡）；权限判定不复制权限表，
一律调用注入的 ``permissions.can``（与 V11 集中权限单一决策点同源）。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from . import app_contract as app_contract_mod
from . import log as log_mod
from . import org as org_mod
from . import paths as paths_mod

DEFAULT_APPS_DIR = "apps"
DEFAULT_TEMPLATES_DIR = "config/app_templates"
DEFAULT_LOG_FILE = "beacon.log"

APP_ID_RE = re.compile(r"^A-\d{4}$")
VALID_STATUSES = ("active", "archived")

# 应用实体字段（顺序即落盘顺序）
APP_FIELDS = (
    "id", "name", "template_ref", "owner", "org", "team", "risk_level",
    "permissions", "budget_defaults", "workflow_ref", "status", "created_at",
)

# 模板派生字段：创建后再改会破坏「应用与模板逐项一致」，因此 update 不接收
_IMMUTABLE_FIELDS = (
    "id", "template_ref", "risk_level", "permissions", "budget_defaults",
    "workflow_ref", "created_at",
)
_MUTABLE_FIELDS = ("name", "status", "owner")


class AppError(ValueError):
    """应用实体操作失败（不存在 / 非法字段 / 存储损坏等）。"""


class AppPermissionError(AppError):
    """应用权限拒绝：HTTP 语义 403，携带 can_create 决策 dict。"""

    status_code = 403

    def __init__(self, message: str, *, decision: dict | None = None):
        super().__init__(message)
        self.decision = decision or {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_apps_dir(apps_dir: str | Path | None = None) -> Path:
    """应用存储目录：显式参数 > BEACON_DATA_ROOT/apps > 仓库根/apps。"""
    if apps_dir is not None:
        return Path(apps_dir)
    env_root = str(os.environ.get("BEACON_DATA_ROOT") or "").strip()
    root = Path(env_root).expanduser() if env_root else _repo_root()
    return root / DEFAULT_APPS_DIR


def _resolve_templates_dir(templates_dir: str | Path | None = None) -> Path:
    if templates_dir is not None:
        return Path(templates_dir)
    return _repo_root() / DEFAULT_TEMPLATES_DIR


def _resolve_log_file(log_file: str | Path | None = None) -> Path:
    if log_file is not None:
        return Path(log_file)
    env_root = str(os.environ.get("BEACON_DATA_ROOT") or "").strip()
    root = Path(env_root).expanduser() if env_root else _repo_root()
    return root / DEFAULT_LOG_FILE


# ---------------------------------------------------------------------------
# 模板加载（内置 3 模板 + 校验）
# ---------------------------------------------------------------------------

def load_templates(templates_dir: str | Path | None = None) -> list[dict]:
    """读取 config/app_templates/*.yaml 并逐个过 validate_template。"""
    directory = _resolve_templates_dir(templates_dir)
    if not directory.exists():
        return []
    templates: list[dict] = []
    for path in sorted(directory.glob("*.yaml")):
        raw = paths_mod.parse_simple_yaml(path.read_text(encoding="utf-8-sig"))
        try:
            tpl = app_contract_mod.validate_template(raw)
        except app_contract_mod.ContractError as exc:
            raise AppError(f"模板 {path.name} 不符合 schema：{exc}") from exc
        templates.append(tpl)
    return templates


def get_template(template_ref: str,
                 templates_dir: str | Path | None = None) -> dict:
    """按模板 id（或文件名 stem）取已校验模板；不存在抛 AppError。"""
    ref = str(template_ref or "").strip()
    if not ref:
        raise AppError("模板引用不能为空")
    for tpl in load_templates(templates_dir):
        if tpl.get("id") == ref or tpl.get("title") == ref:
            return tpl
    directory = _resolve_templates_dir(templates_dir)
    for path in sorted(directory.glob("*.yaml")) if directory.exists() else []:
        if path.stem == ref:
            raw = paths_mod.parse_simple_yaml(
                path.read_text(encoding="utf-8-sig"))
            return app_contract_mod.validate_template(raw)
    raise AppError(f"未知模板：{ref}")


def template_field_diff(app: dict, template: dict) -> dict:
    """应用字段与模板 schema 逐项比对；返回差异 dict（空 = 完全一致）。"""
    expected = {
        "template_ref": template.get("id"),
        "risk_level": template.get("risk_level"),
        "permissions": list(template.get("max_permissions") or []),
        "budget_defaults": dict(template.get("budget_defaults") or {}),
        "workflow_ref": template.get("workflow_ref"),
    }
    diff: dict = {}
    for key, want in expected.items():
        got = app.get(key)
        if got != want:
            diff[key] = {"app": got, "template": want}
    return diff


# ---------------------------------------------------------------------------
# 主体 / 租户辅助
# ---------------------------------------------------------------------------

def _actor_info(actor, model: dict) -> dict:
    """归一化操作者：id/org/team/position/role（与 org 模型同源）。"""
    defaults = model.get("defaults") or {}
    if isinstance(actor, dict):
        raw = dict(actor)
    elif actor in (None, ""):
        raw = {}
    else:
        raw = {"id": str(actor)}
    actor_id = str(raw.get("id") or raw.get("owner") or raw.get("actor")
                   or "anonymous")
    member: dict = {}
    for m in model.get("members") or []:
        if isinstance(m, dict) and str(m.get("id")) == actor_id:
            member = m
            break

    def pick(*keys, default=""):
        for k in keys:
            val = raw.get(k)
            if val not in (None, ""):
                return str(val)
            val = member.get(k)
            if val not in (None, ""):
                return str(val)
        return default

    org = pick("org", default=str(defaults.get("org") or org_mod.DEFAULT_ORG))
    team = pick("team", default=str(defaults.get("team")
                                    or org_mod.DEFAULT_TEAM))
    position = pick("position", default=str(defaults.get("position")
                                            or org_mod.DEFAULT_POSITION))
    role = pick("role")
    if not role:
        positions = model.get("positions") or {}
        pinfo = positions.get(position) if isinstance(positions, dict) else None
        if isinstance(pinfo, dict) and pinfo.get("role"):
            role = str(pinfo["role"])
        elif isinstance(pinfo, str):
            role = pinfo
        else:
            role = str(member.get("role") or defaults.get("role")
                       or org_mod.DEFAULT_ROLE)
    return {"id": actor_id, "org": org, "team": team,
            "position": position, "role": role}


def _scope_of(actor, scope, model: dict) -> dict | None:
    """把 actor/scope 归一成 {org, team, role}；都为 None 时返回 None（不过滤）。"""
    info = _actor_info(actor, model) if actor is not None else None
    if isinstance(scope, str):
        scope = {"org": scope}
    scope = dict(scope or {})
    org = scope.get("org") or (info["org"] if info else "")
    team = scope.get("team") or (info["team"] if info else "") or "*"
    if not org:
        return None
    return {
        "org": paths_mod.clean_tenant_id(org, org_mod.DEFAULT_ORG),
        "team": ("*" if str(team).strip() in ("*", "all")
                 else paths_mod.clean_tenant_id(team, org_mod.DEFAULT_TEAM)),
        "role": info["role"] if info else str(scope.get("role") or ""),
    }


def _app_visible(app: dict, scope: dict | None) -> bool:
    """租户可见性：org 必须一致（跨 org 恒不可见）；同 org 内 admin 可跨团队。"""
    if not scope:
        return True
    app_org = paths_mod.clean_tenant_id(app.get("org"), org_mod.DEFAULT_ORG)
    if app_org != scope["org"]:
        return False
    if scope.get("team") == "*" or scope.get("role") == "admin":
        return True
    app_team = paths_mod.clean_tenant_id(app.get("team"), org_mod.DEFAULT_TEAM)
    return app_team == scope["team"]


def _can_manage(app: dict, info: dict) -> bool:
    """管理权：同 org 且（应用 owner 本人或 admin 角色）。"""
    app_org = paths_mod.clean_tenant_id(app.get("org"), org_mod.DEFAULT_ORG)
    if app_org != info["org"]:
        return False
    return info["id"] == app.get("owner") or info["role"] == "admin"


def _audit(log_file, action: str, audit: bool, **fields) -> None:
    if audit:
        log_mod.audit(log_file, action, **fields)


# ---------------------------------------------------------------------------
# 存储读写
# ---------------------------------------------------------------------------

def _next_id(apps_dir: Path) -> str:
    max_no = 0
    if apps_dir.exists():
        for path in apps_dir.glob("A-*.json"):
            m = re.match(r"^A-(\d{4})\.json$", path.name)
            if m:
                max_no = max(max_no, int(m.group(1)))
    return f"A-{max_no + 1:04d}"


def _app_path(apps_dir: Path, app_id: str) -> Path:
    if not APP_ID_RE.match(str(app_id or "")):
        raise AppError(f"非法应用 id：{app_id!r}（应为 A-0001 形式）")
    return apps_dir / f"{app_id}.json"


def _write_app(path: Path, app: dict) -> None:
    fields = {key: app[key] for key in APP_FIELDS if key in app}
    fields.update({k: v for k, v in app.items() if k not in fields})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(fields, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")


def _read_app(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AppError(f"应用文件损坏：{path.name}（{exc}）") from exc
    if not isinstance(data, dict):
        raise AppError(f"应用文件损坏：{path.name}")
    return data


def _load(app_id: str, apps_dir: Path) -> tuple[dict, Path]:
    path = _app_path(apps_dir, app_id)
    if not path.exists():
        raise AppError(f"应用不存在：{app_id}")
    return _read_app(path), path


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

def create_app(actor, spec, permissions, *, apps_dir: str | Path | None = None,
               templates_dir: str | Path | None = None, model: dict | None = None,
               log_file: str | Path | None = None, audit: bool = True) -> dict:
    """创建应用：validate_template → can_create（权限封顶）→ 落盘 JSON。

    - 创建者岗位权限不足（角色未覆盖 / max_permissions 越权）→ 403 + 审计；
    - 跨 org 指定（spec.org 与 actor 不一致）→ 403 + 审计；
    - 应用的风险等级 / 权限 / 预算默认值 / workflow_ref 逐项取自模板，保证一致。
    """
    directory = _resolve_apps_dir(apps_dir)
    log_path = _resolve_log_file(log_file)
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    info = _actor_info(actor, model)

    if not isinstance(spec, dict):
        raise AppError("应用规格 spec 必须是字典")
    name = str(spec.get("name") or "").strip()
    if not name:
        raise AppError("应用名称不能为空")
    template_ref = str(spec.get("template_ref") or spec.get("template")
                       or spec.get("template_id") or "").strip()
    if not template_ref:
        raise AppError("缺少模板引用 template_ref")
    template = get_template(template_ref, templates_dir)
    try:
        template = app_contract_mod.validate_template(template)
    except app_contract_mod.ContractError as exc:
        _audit(log_path, "app.create_denied", audit, app=name,
               template=template_ref, actor=info["id"], org=info["org"],
               team=info["team"], reason=f"schema_invalid:{exc}")
        raise AppPermissionError(f"403 模板不合法：{exc}") from exc

    # 租户归属：只能给自己所在 org 建应用；跨团队仅 admin 允许
    req_org = str(spec.get("org") or "").strip()
    req_team = str(spec.get("team") or "").strip()
    org = info["org"]
    team = info["team"]
    if req_org and req_org != info["org"]:
        _audit(log_path, "app.create_denied", audit, app=name,
               template=template["id"], actor=info["id"], org=info["org"],
               team=info["team"], requested_org=req_org, reason="org_mismatch")
        raise AppPermissionError(
            f"403 跨组织创建被拒绝：{info['org']} -> {req_org}")
    if req_team and req_team != info["team"]:
        if info["role"] != "admin":
            _audit(log_path, "app.create_denied", audit, app=name,
                   template=template["id"], actor=info["id"], org=info["org"],
                   team=info["team"], requested_team=req_team,
                   reason="team_mismatch")
            raise AppPermissionError(
                f"403 跨团队创建被拒绝：{info['team']} -> {req_team}")
        team = req_team

    decision = app_contract_mod.can_create(
        actor, template, permissions, model=model, log_file=log_path,
        audit=audit)
    if not decision.get("allow"):
        _audit(log_path, "app.create_denied", audit, app=name,
               template=template["id"], actor=info["id"], org=org, team=team,
               risk_level=template["risk_level"], reason=decision.get("reason"))
        raise AppPermissionError(
            f"403 创建应用被拒绝：{decision.get('reason')}", decision=decision)

    app = {
        "id": _next_id(directory),
        "name": name,
        "template_ref": template["id"],
        "owner": str(spec.get("owner") or info["id"]),
        "org": org,
        "team": team,
        "risk_level": template["risk_level"],
        "permissions": list(template["max_permissions"]),
        "budget_defaults": dict(template["budget_defaults"]),
        "workflow_ref": template["workflow_ref"],
        "status": "active",
        "created_at": _now_iso(),
    }
    path = _app_path(directory, app["id"])
    _write_app(path, app)
    _audit(log_path, "app.create", audit, app_id=app["id"], name=name,
           template=template["id"], actor=info["id"], org=org, team=team,
           risk_level=app["risk_level"])
    return app


def list_apps(actor=None, scope=None, apps_dir: str | Path | None = None, *,
              status: str | None = None, model: dict | None = None) -> list[dict]:
    """列出可见应用：按 org 严格隔离（跨 org 0 泄漏），同 org 内按 team 过滤。"""
    directory = _resolve_apps_dir(apps_dir)
    if not directory.exists():
        return []
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    resolved = _scope_of(actor, scope, model)
    apps: list[dict] = []
    for path in sorted(directory.glob("A-*.json")):
        try:
            app = _read_app(path)
        except AppError:
            continue
        if resolved is not None and not _app_visible(app, resolved):
            continue
        if status is not None and app.get("status") != status:
            continue
        apps.append(app)
    apps.sort(key=lambda a: str(a.get("id", "")))
    return apps


def show_app(app_id: str, actor=None, apps_dir: str | Path | None = None,
             scope=None, *, model: dict | None = None) -> dict:
    """查单个应用；跨租户或不存在一律按不可见拒绝（403）。"""
    directory = _resolve_apps_dir(apps_dir)
    app, _ = _load(app_id, directory)
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    resolved = _scope_of(actor, scope, model)
    if resolved is not None and not _app_visible(app, resolved):
        raise AppPermissionError("403 应用不存在或当前租户不可见")
    return app


def update_app(actor, app_id: str, patch: dict, *,
               apps_dir: str | Path | None = None, model: dict | None = None,
               log_file: str | Path | None = None,
               audit: bool = True) -> dict:
    """更新应用：仅允许 name / status / owner；模板派生字段不可修改。"""
    directory = _resolve_apps_dir(apps_dir)
    log_path = _resolve_log_file(log_file)
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    info = _actor_info(actor, model)
    app, path = _load(app_id, directory)
    if not _can_manage(app, info):
        _audit(log_path, "app.update_denied", audit, app_id=app_id,
               actor=info["id"], org=info["org"], team=info["team"],
               reason="not_owner_or_admin")
        raise AppPermissionError(f"403 无权修改应用：{app_id}")
    if not isinstance(patch, dict):
        raise AppError("patch 必须是字典")
    for key in patch:
        if key in _IMMUTABLE_FIELDS:
            raise AppError(f"字段不可修改（模板派生字段）：{key}")
        if key not in _MUTABLE_FIELDS:
            raise AppError(f"未知应用字段：{key}")
    if "name" in patch:
        name = str(patch["name"] or "").strip()
        if not name:
            raise AppError("应用名称不能为空")
        app["name"] = name
    if "status" in patch:
        if patch["status"] not in VALID_STATUSES:
            raise AppError(f"非法状态：{patch['status']!r}（可选 "
                           f"{'/'.join(VALID_STATUSES)}）")
        app["status"] = patch["status"]
    if "owner" in patch:
        owner = str(patch["owner"] or "").strip()
        if not owner:
            raise AppError("owner 不能为空")
        app["owner"] = owner
    _write_app(path, app)
    _audit(log_path, "app.update", audit, app_id=app_id, actor=info["id"],
           fields=sorted(patch.keys()))
    return app


def archive_app(actor, app_id: str, *, apps_dir: str | Path | None = None,
                model: dict | None = None, log_file: str | Path | None = None,
                audit: bool = True) -> dict:
    """归档应用（status → archived）；跨租户/非 owner/admin → 403 + 审计。"""
    directory = _resolve_apps_dir(apps_dir)
    log_path = _resolve_log_file(log_file)
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    info = _actor_info(actor, model)
    app, path = _load(app_id, directory)
    if not _can_manage(app, info):
        _audit(log_path, "app.archive_denied", audit, app_id=app_id,
               actor=info["id"], org=info["org"], team=info["team"],
               reason="not_owner_or_admin")
        raise AppPermissionError(f"403 无权归档应用：{app_id}")
    app["status"] = "archived"
    _write_app(path, app)
    _audit(log_path, "app.archive", audit, app_id=app_id, actor=info["id"])
    return app