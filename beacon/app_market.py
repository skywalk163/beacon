# -*- coding: utf-8 -*-
"""灯台 Beacon · V13 A-2 应用模板市场（T-1171）。

在 ``beacon/apps.py``（应用实体，A-1）之上提供模板市场：

- ``publish_template(actor, app_id, market_dir)``：从已有应用生成模板（risk_level 等
  字段继承应用，模板需 ``approve`` 权限；生成后状态 ``pending`` 等待审批）；
- ``approve_template(actor, template_id, market_dir)`` / ``reject_template``：
  发布审批（同样需 ``approve`` 权限）；
- ``list_templates(actor, scope)``：按 org/team 过滤（跨 org 0 泄漏）；
- ``subscribe_template(actor, template_id, team, permissions)``：未审批模板 0 订阅；
  权限封顶（``app_contract.can_create``）通过后实例化应用（权限/预算与模板逐项一致）；
- ``rate_template(actor, template_id, score)``：评分（1-5）。

存储落 ``apps/market/<template_id>.json``（显式 UTF-8）；发布/订阅/评分/审批
100% 写审计日志。所有权限判定复用 ``permissions.can`` 与 ``app_contract.can_create``，
不复制权限表。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import app_contract as app_contract_mod
from . import apps as apps_mod
from . import log as log_mod
from . import org as org_mod
from . import paths as paths_mod
from . import permissions as perm_mod

DEFAULT_LOG_FILE = "beacon.log"
DEFAULT_MARKET_SUBDIR = "market"
TEMPLATE_ID_PREFIX = "mkt-"
TEMPLATE_ID_RE = re.compile(r"^mkt-[A-Za-z0-9_.-]+$")
VALID_SCORES = (1, 2, 3, 4, 5)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_market_dir(market_dir: str | Path | None = None,
                        apps_dir: str | Path | None = None) -> Path:
    """市场存储目录：显式 market_dir > apps_dir/market > BEACON_DATA_ROOT/apps/market。"""
    if market_dir is not None:
        return Path(market_dir)
    if apps_dir is not None:
        return Path(apps_dir) / DEFAULT_MARKET_SUBDIR
    return apps_mod._resolve_apps_dir(None) / DEFAULT_MARKET_SUBDIR


def _template_path(market_dir: Path, template_id: str) -> Path:
    if not TEMPLATE_ID_RE.match(str(template_id or "")):
        raise apps_mod.AppError(f"非法模板 id：{template_id!r}")
    return market_dir / f"{template_id}.json"


def _read_template_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise apps_mod.AppError(f"模板文件损坏：{path.name}（{exc}）") from exc
    if not isinstance(data, dict):
        raise apps_mod.AppError(f"模板文件损坏：{path.name}")
    return data


def _write_template_file(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")


def _load_template(market_dir: Path, template_id: str) -> tuple[dict, Path]:
    path = _template_path(market_dir, template_id)
    if not path.exists():
        raise apps_mod.AppError(f"市场模板不存在：{template_id}")
    return _read_template_file(path), path


def _audit(log_file, action: str, audit: bool, **fields) -> None:
    if audit:
        log_mod.audit(log_file, action, **fields)


def _check_permission(actor, action: str, resource: dict, permissions,
                      model: dict, log_file, audit: bool) -> dict:
    return permissions.can(actor, action, resource, model=model,
                           log_file=log_file, audit=audit)


# ---------------------------------------------------------------------------
# 发布 / 审批
# ---------------------------------------------------------------------------

def publish_template(actor, app_id: str, market_dir: str | Path | None = None, *,
                     apps_dir: str | Path | None = None, permissions=None,
                     model: dict | None = None, log_file: str | Path | None = None,
                     audit: bool = True) -> dict:
    """从应用生成市场模板（状态 pending，等待审批）。

    - 应用对 actor 不可见（跨 org）→ 403 + 审计；
    - actor 无 ``approve`` 权限 → 403 + 审计；
    - 模板字段（risk_level / max_permissions / budget_defaults / workflow_ref）
      逐项继承自应用（应用本身与模板 schema 一致）。
    """
    permissions = permissions if permissions is not None else perm_mod
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    log_path = apps_mod._resolve_log_file(log_file)
    directory = _resolve_market_dir(market_dir, apps_dir)
    info = apps_mod._actor_info(actor, model)

    try:
        app = apps_mod.show_app(app_id, actor=actor, apps_dir=apps_dir,
                                model=model)
    except apps_mod.AppPermissionError:
        _audit(log_path, "market.publish_denied", audit, app_id=app_id,
               actor=info["id"], org=info["org"], team=info["team"],
               reason="app_not_visible")
        raise
    except apps_mod.AppError as exc:
        _audit(log_path, "market.publish_denied", audit, app_id=app_id,
               actor=info["id"], org=info["org"], team=info["team"],
               reason=f"app_error:{exc}")
        raise

    resource = {"kind": "app_market", "id": app_id, "org": app["org"],
                "team": app["team"]}
    decision = _check_permission(actor, "approve", resource, permissions,
                                 model, log_path, audit)
    if not decision.get("allow"):
        _audit(log_path, "market.publish_denied", audit, app_id=app_id,
               actor=info["id"], org=app["org"], team=app["team"],
               reason=decision.get("reason"))
        raise apps_mod.AppPermissionError(
            f"403 发布模板需要 approve 权限：{decision.get('reason')}",
            decision=decision)

    # 继承源模板的 required_roles / depends_knowledge（应用记录只保存核心字段）
    required_roles = ["member"]
    depends_knowledge: list = []
    try:
        source = apps_mod.get_template(app["template_ref"])
        required_roles = list(source.get("required_roles") or required_roles)
        depends_knowledge = list(source.get("depends_knowledge") or [])
    except apps_mod.AppError:
        pass

    record = {
        "id": f"{TEMPLATE_ID_PREFIX}{app['id']}",
        "title": app["name"],
        "source_app_id": app["id"],
        "publisher": info["id"],
        "org": app["org"],
        "team": app["team"],
        "status": "pending",
        "risk_level": app["risk_level"],
        "required_roles": required_roles,
        "max_permissions": list(app["permissions"]),
        "budget_defaults": dict(app["budget_defaults"]),
        "workflow_ref": app["workflow_ref"],
        "depends_knowledge": depends_knowledge,
        "created_at": _now_iso(),
        "approved_by": "",
        "approved_at": "",
        "ratings": [],
        "subscribe_count": 0,
    }
    try:
        app_contract_mod.validate_template(record)
    except app_contract_mod.ContractError as exc:
        _audit(log_path, "market.publish_denied", audit, app_id=app_id,
               actor=info["id"], org=app["org"], team=app["team"],
               reason=f"schema_invalid:{exc}")
        raise apps_mod.AppPermissionError(f"403 模板不合法：{exc}") from exc

    path = _template_path(directory, record["id"])
    _write_template_file(path, record)
    _audit(log_path, "market.publish", audit, template_id=record["id"],
           app_id=app["id"], actor=info["id"], org=record["org"],
           team=record["team"], risk_level=record["risk_level"])
    return record


def _review_template(actor, template_id: str, status: str,
                     market_dir: str | Path | None, *,
                     apps_dir: str | Path | None = None, permissions=None,
                     model: dict | None = None,
                     log_file: str | Path | None = None,
                     audit: bool = True) -> dict:
    permissions = permissions if permissions is not None else perm_mod
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    log_path = apps_mod._resolve_log_file(log_file)
    directory = _resolve_market_dir(market_dir, apps_dir)
    info = apps_mod._actor_info(actor, model)
    record, path = _load_template(directory, template_id)

    resource = {"kind": "market_template", "id": template_id,
                "org": record.get("org"), "team": record.get("team")}
    decision = _check_permission(actor, "approve", resource, permissions,
                                 model, log_path, audit)
    if not decision.get("allow"):
        _audit(log_path, "market.approve_denied", audit,
               template_id=template_id, actor=info["id"], org=info["org"],
               team=info["team"], reason=decision.get("reason"))
        raise apps_mod.AppPermissionError(
            f"403 审批模板需要 approve 权限：{decision.get('reason')}",
            decision=decision)

    record["status"] = status
    record["approved_by"] = info["id"] if status == "approved" else ""
    record["approved_at"] = _now_iso() if status == "approved" else ""
    _write_template_file(path, record)
    _audit(log_path, "market.approve" if status == "approved"
           else "market.reject", audit, template_id=template_id,
           actor=info["id"], org=record.get("org"), team=record.get("team"),
           status=status)
    return record


def approve_template(actor, template_id: str,
                     market_dir: str | Path | None = None, *,
                     apps_dir: str | Path | None = None, permissions=None,
                     model: dict | None = None,
                     log_file: str | Path | None = None,
                     audit: bool = True) -> dict:
    """审批通过模板（需 approve 权限，写审计）。"""
    return _review_template(actor, template_id, "approved", market_dir,
                            apps_dir=apps_dir, permissions=permissions,
                            model=model, log_file=log_file, audit=audit)


def reject_template(actor, template_id: str,
                    market_dir: str | Path | None = None, *,
                    apps_dir: str | Path | None = None, permissions=None,
                    model: dict | None = None,
                    log_file: str | Path | None = None,
                    audit: bool = True) -> dict:
    """驳回模板（需 approve 权限，写审计）。"""
    return _review_template(actor, template_id, "rejected", market_dir,
                            apps_dir=apps_dir, permissions=permissions,
                            model=model, log_file=log_file, audit=audit)


# ---------------------------------------------------------------------------
# 市场列表 / 评分
# ---------------------------------------------------------------------------

def _template_visible(record: dict, scope: dict | None) -> bool:
    if not scope:
        return True
    rec_org = paths_mod.clean_tenant_id(record.get("org"),
                                        org_mod.DEFAULT_ORG)
    if rec_org != scope["org"]:
        return False
    if scope.get("team") == "*" or scope.get("role") == "admin":
        return True
    rec_team = paths_mod.clean_tenant_id(record.get("team"),
                                        org_mod.DEFAULT_TEAM)
    return rec_team == scope["team"]


def list_templates(actor=None, scope=None, market_dir: str | Path | None = None,
                   *, apps_dir: str | Path | None = None, status: str | None = None,
                   model: dict | None = None) -> list[dict]:
    """列出可见市场模板：跨 org 0 泄漏；同 org 内按 team 过滤（admin 可跨团队）。"""
    directory = _resolve_market_dir(market_dir, apps_dir)
    if not directory.exists():
        return []
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    resolved = apps_mod._scope_of(actor, scope, model)
    out: list[dict] = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = _read_template_file(path)
        except apps_mod.AppError:
            continue
        if resolved is not None and not _template_visible(record, resolved):
            continue
        if status is not None and record.get("status") != status:
            continue
        out.append(record)
    out.sort(key=lambda r: str(r.get("id", "")))
    return out


def _rating_summary(record: dict) -> dict:
    ratings = [r for r in (record.get("ratings") or [])
               if isinstance(r, dict) and isinstance(r.get("score"), (int, float))]
    count = len(ratings)
    total = sum(float(r["score"]) for r in ratings)
    return {"template_id": record.get("id", ""), "count": count,
            "average": round(total / count, 2) if count else 0.0}


def rate_template(actor, template_id: str, score, *,
                  market_dir: str | Path | None = None,
                  apps_dir: str | Path | None = None, model: dict | None = None,
                  log_file: str | Path | None = None,
                  audit: bool = True) -> dict:
    """给模板评分（1-5 整数），返回聚合摘要；跨 org / 非法分值拒绝并审计。"""
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    log_path = apps_mod._resolve_log_file(log_file)
    directory = _resolve_market_dir(market_dir, apps_dir)
    info = apps_mod._actor_info(actor, model)
    resolved = apps_mod._scope_of(actor, None, model)
    if isinstance(score, bool):
        raise apps_mod.AppError("评分必须是 1-5 的整数")
    try:
        score_int = int(score)
    except (TypeError, ValueError):
        raise apps_mod.AppError("评分必须是 1-5 的整数") from None
    if score_int not in VALID_SCORES or str(score_int) != str(score).strip():
        raise apps_mod.AppError("评分必须是 1-5 的整数")

    record, path = _load_template(directory, template_id)
    if not _template_visible(record, resolved):
        _audit(log_path, "market.rate_denied", audit, template_id=template_id,
               actor=info["id"], org=info["org"], team=info["team"],
               score=score_int, reason="cross_tenant")
        raise apps_mod.AppPermissionError("403 模板不存在或当前租户不可见")

    ratings = list(record.get("ratings") or [])
    ratings.append({"actor": info["id"], "score": score_int,
                    "at": _now_iso()})
    record["ratings"] = ratings
    _write_template_file(path, record)
    summary = _rating_summary(record)
    summary["score"] = score_int
    _audit(log_path, "market.rate", audit, template_id=template_id,
           actor=info["id"], org=info["org"], team=info["team"],
           score=score_int, count=summary["count"],
           average=summary["average"])
    return summary


# ---------------------------------------------------------------------------
# 订阅 / 实例化
# ---------------------------------------------------------------------------

def subscribe_template(actor, template_id: str, team: str | None = None,
                       permissions=None, *,
                       market_dir: str | Path | None = None,
                       apps_dir: str | Path | None = None,
                       model: dict | None = None,
                       log_file: str | Path | None = None,
                       audit: bool = True) -> dict:
    """订阅已审批模板并实例化到团队。

    - 未审批（pending/rejected）模板订阅 **必拒**（403 + 审计，0 成功）；
    - 跨 org / 跨团队（非 admin）→ 403 + 审计；
    - 权限封顶走 app_contract.can_create；越权 → 403 + 审计；
    - 实例化应用字段与模板默认值逐项一致（permissions/budget/workflow_ref）。
    """
    permissions = permissions if permissions is not None else perm_mod
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    log_path = apps_mod._resolve_log_file(log_file)
    directory = _resolve_market_dir(market_dir, apps_dir)
    target_apps_dir = (Path(apps_dir) if apps_dir is not None
                       else apps_mod._resolve_apps_dir(None))
    info = apps_mod._actor_info(actor, model)

    record, path = _load_template(directory, template_id)
    rec_org = paths_mod.clean_tenant_id(record.get("org"),
                                        org_mod.DEFAULT_ORG)
    if rec_org != info["org"]:
        _audit(log_path, "market.subscribe_denied", audit,
               template_id=template_id, actor=info["id"], org=info["org"],
               team=info["team"], reason="cross_org")
        raise apps_mod.AppPermissionError("403 模板不存在或当前租户不可见")

    if record.get("status") != "approved":
        _audit(log_path, "market.subscribe_denied", audit,
               template_id=template_id, actor=info["id"], org=info["org"],
               team=info["team"], status=record.get("status"),
               reason="unapproved_template")
        raise apps_mod.AppPermissionError(
            f"403 模板未审批，不能订阅：{template_id}（status={record.get('status')}）")

    dest_team = str(team or info["team"]).strip() or info["team"]
    if dest_team != info["team"] and info["role"] != "admin":
        _audit(log_path, "market.subscribe_denied", audit,
               template_id=template_id, actor=info["id"], org=info["org"],
               team=info["team"], dest_team=dest_team,
               reason="team_mismatch")
        raise apps_mod.AppPermissionError(
            f"403 跨团队订阅被拒绝：{info['team']} -> {dest_team}")

    try:
        app_contract_mod.validate_template(record)
    except app_contract_mod.ContractError as exc:
        _audit(log_path, "market.subscribe_denied", audit,
               template_id=template_id, actor=info["id"], org=info["org"],
               team=dest_team, reason=f"schema_invalid:{exc}")
        raise apps_mod.AppPermissionError(f"403 模板不合法：{exc}") from exc

    decision = app_contract_mod.can_create(
        actor, record, permissions, model=model, log_file=log_path,
        audit=audit)
    if not decision.get("allow"):
        _audit(log_path, "market.subscribe_denied", audit,
               template_id=template_id, actor=info["id"], org=info["org"],
               team=dest_team, reason=decision.get("reason"))
        raise apps_mod.AppPermissionError(
            f"403 订阅被拒绝：{decision.get('reason')}", decision=decision)

    app = {
        "id": apps_mod._next_id(target_apps_dir),
        "name": str(record.get("title") or template_id),
        "template_ref": record["id"],
        "owner": info["id"],
        "org": rec_org,
        "team": dest_team,
        "risk_level": record["risk_level"],
        "permissions": list(record["max_permissions"]),
        "budget_defaults": dict(record["budget_defaults"]),
        "workflow_ref": record["workflow_ref"],
        "status": "active",
        "created_at": _now_iso(),
    }
    app_path = apps_mod._app_path(target_apps_dir, app["id"])
    apps_mod._write_app(app_path, app)

    record["subscribe_count"] = int(record.get("subscribe_count") or 0) + 1
    _write_template_file(path, record)
    _audit(log_path, "market.subscribe", audit, template_id=template_id,
           app_id=app["id"], actor=info["id"], org=rec_org, team=dest_team)
    return app