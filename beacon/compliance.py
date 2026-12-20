# -*- coding: utf-8 -*-
"""灯台 Beacon · 合规驾驶舱数据聚合层（V14 · T-1098）。

把散落的合规数据聚合成单一视图快照（仅数据层，不做 UI）：

1. 数据边界：``config/data_residency.yaml`` 摘要（分级 / 出网白名单摘要）；
2. 权限矩阵：``permissions.matrix()``（与 can()/CLI/控制台同源）；
3. 成本水位：``reports/budget_shadow.jsonl`` 影子日志 + ``ledger.jsonl`` 账本；
4. 审批链：``reports/approval_chain.jsonl`` 经 ``approval_chain.verify_chain`` 摘要；
5. 告警：``alerts.jsonl`` 计数与分级分布；
6. 熔断：``state/circuit_breaker.json`` 状态。

原则：
- 六维全部来自真实产物/配置，不 mock；文件缺失时对应字段标 ``null``，不当 0；
- 快照按 actor 的 org/team scope 过滤（跨组织数据 0 泄漏），并落盘
  ``<root>/reports/compliance_snapshot.json``，带 actor scope 与生成时间。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from . import alert as alert_mod
from . import approval_chain as chain_mod
from . import budget as budget_mod
from . import data_policy as data_policy_mod
from . import ledger as ledger_mod
from . import org as org_mod
from . import permissions as perm_mod

DEFAULT_SNAPSHOT_REL = Path("reports") / "compliance_snapshot.json"
# T-1111：CLI 未显式 --actor 时从该环境变量取查看主体
COMPLIANCE_ACTOR_ENV = "BEACON_ACTOR"
APPROVAL_CHAIN_REL = Path("reports") / "approval_chain.jsonl"
BUDGET_SHADOW_REL = Path("reports") / "budget_shadow.jsonl"
LEDGER_REL = Path("ledger.jsonl")
ALERTS_REL = Path("alerts.jsonl")
CIRCUIT_STATE_REL = Path("state") / "circuit_breaker.json"
DATA_RESIDENCY_REL = Path("config") / "data_residency.yaml"
ORG_CONFIG_REL = Path("config") / "org.yaml"
BUDGET_CONFIG_REL = Path("config") / "budget.yaml"

_LEVELS = ("info", "warning", "error", "critical")


def _now_iso(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _allowed_teams(actor_norm: dict, model: dict) -> set[str]:
    """主体可访问的 team 集合：本团队 + 本组织名；admin 可跨同组织内全部 team。"""
    org = actor_norm["org"]
    team = actor_norm["team"]
    allowed = {team, org}
    if actor_norm.get("role") in perm_mod.CROSS_TEAM_ROLES:
        orgs = model.get("orgs") or {}
        info = orgs.get(org) if isinstance(orgs, dict) else None
        if isinstance(info, dict):
            for t in info.get("teams") or []:
                allowed.add(str(t))
    return allowed


def _scope_match(obj, actor_norm: dict, model: dict) -> bool:
    """租户/团队过滤：跨 org 恒拒；跨 team 仅 admin 可在同 org 内访问。"""
    if not isinstance(obj, dict):
        return False
    org = obj.get("org")
    team = obj.get("team")
    details = obj.get("details")
    if isinstance(details, dict):
        if not org:
            org = details.get("org")
        if not team:
            team = details.get("team")
    org = str(org) if org not in (None, "") else ""
    team = str(team) if team not in (None, "") else ""
    actor_org = actor_norm["org"]
    actor_team = actor_norm["team"]
    allowed_teams = _allowed_teams(actor_norm, model)

    if not org and not team:
        # 无租户标签的数据归属默认租户，仅默认租户主体可见
        return actor_org == org_mod.DEFAULT_ORG and \
            actor_team == org_mod.DEFAULT_TEAM
    if org and org != actor_org:
        return False
    if team and team not in allowed_teams:
        return False
    if not org and team and team == actor_org:
        # 预算团队维度常用组织名作 team key（如 teamA）
        return actor_norm.get("role") in perm_mod.CROSS_TEAM_ROLES or \
            team == actor_org
    return True


# ---------------------------------------------------------------------------
# 六维采集器（每个函数都是唯一真实数据源入口，便于反证测试）
# ---------------------------------------------------------------------------

def _dim_data_residency(root: Path) -> dict:
    cfg_path = root / DATA_RESIDENCY_REL
    if not cfg_path.is_file():
        return {"available": False, "valid": None, "version": None,
                "classes": None, "whitelist_count": None,
                "whitelist": None, "source": None}
    cfg = data_policy_mod.load_data_residency_config(path=cfg_path)
    if not cfg.get("valid"):
        return {"available": True, "valid": False, "version": None,
                "classes": None, "whitelist_count": None,
                "whitelist": None, "source": _rel(cfg_path, root)}
    classes = {}
    for name, info in sorted((cfg.get("classes") or {}).items()):
        info = info if isinstance(info, dict) else {}
        classes[str(name)] = {"level": info.get("level"),
                              "egress": bool(info.get("egress"))}
    whitelist = [
        {"id": w.get("id"), "kind": w.get("kind"),
         "approved": bool(w.get("approved")),
         "allows": list(w.get("allows") or [])}
        for w in (cfg.get("whitelist") or []) if isinstance(w, dict)
    ]
    return {"available": True, "valid": True,
            "version": cfg.get("version"),
            "classes": classes,
            "whitelist_count": len(whitelist),
            "whitelist": whitelist,
            "source": _rel(cfg_path, root)}


def _dim_permission_matrix(root: Path, model: dict) -> dict:
    cfg_path = root / ORG_CONFIG_REL
    if not cfg_path.is_file():
        return {"available": False, "valid": None, "matrix": None,
                "source": None}
    matrix = perm_mod.matrix(model)
    return {"available": True, "valid": bool(model.get("valid")),
            "matrix": matrix if model.get("valid") else None,
            "source": _rel(cfg_path, root)}


def _tokens_of(entry: dict) -> int:
    total = 0
    for key in ("input_tokens", "output_tokens", "cache_read_tokens",
                "cache_write_tokens", "total_tokens"):
        if key == "total_tokens" and any(
                k in entry for k in ("input_tokens", "output_tokens")):
            continue
        try:
            total += int(entry.get(key, 0) or 0)
        except (TypeError, ValueError):
            pass
    return total


def _dim_cost(root: Path, actor_norm: dict, model: dict) -> dict:
    shadow_path = root / BUDGET_SHADOW_REL
    if shadow_path.is_file():
        entries = budget_mod.read_shadow_log(shadow_path)
        scoped = [e for e in entries if _scope_match(e, actor_norm, model)]
        tokens_total = sum(int(e.get("tokens_delta", 0) or 0)
                           for e in scoped)
        over_count = sum(1 for e in scoped if e.get("over_limit"))
        warning_count = len({e.get("id") or i for i, e in enumerate(scoped)
                             if e.get("warning_dimensions")})
        shadow = {"available": True, "entries": len(scoped),
                  "tokens_total": tokens_total,
                  "over_limit_count": over_count,
                  "warning_count": warning_count}
    else:
        shadow = {"available": False, "entries": None,
                  "tokens_total": None, "over_limit_count": None,
                  "warning_count": None}

    ledger_path = root / LEDGER_REL
    if ledger_path.is_file():
        try:
            all_entries = ledger_mod.read_entries(ledger_path)
        except ledger_mod.LedgerError:
            all_entries = None
        if all_entries is None:
            ledger = {"available": True, "corrupted": True, "entries": None,
                      "usage_entries": None, "tokens_total": None}
        else:
            scoped = [e for e in all_entries
                      if isinstance(e, dict)
                      and _scope_match(e, actor_norm, model)]
            usage = [e for e in scoped if e.get("kind") == "card_usage"]
            ledger = {"available": True, "corrupted": False,
                      "entries": len(scoped),
                      "usage_entries": len(usage),
                      "tokens_total": sum(_tokens_of(e) for e in usage)}
    else:
        ledger = {"available": False, "corrupted": None, "entries": None,
                  "usage_entries": None, "tokens_total": None}

    budget_cfg_path = root / BUDGET_CONFIG_REL
    if budget_cfg_path.is_file():
        bcfg = budget_mod.load_budget_config(path=budget_cfg_path)
        budget_config = {"available": True, "valid": bool(bcfg.get("valid")),
                         "enforce": bool(bcfg.get("enforce")),
                         "alert_threshold": bcfg.get("alert_threshold")}
    else:
        budget_config = {"available": False, "valid": None, "enforce": None,
                         "alert_threshold": None}

    return {"available": bool(shadow["available"] or ledger["available"]),
            "shadow_log": shadow,
            "ledger": ledger,
            "budget_config": budget_config}


def _dim_approval_chain(root: Path, actor_norm: dict, model: dict) -> dict:
    chain_path = root / APPROVAL_CHAIN_REL
    if not chain_path.is_file():
        return {"available": False, "ok": None, "broken_at": None,
                "reason": None, "count": None, "scoped_count": None,
                "source": None}
    ver = chain_mod.verify_chain(chain_path)
    records, _errors = chain_mod._read_chain(chain_path)
    scoped_count = sum(
        1 for r in records
        if isinstance(r, dict) and _scope_match(r, actor_norm, model))
    return {"available": True, "ok": bool(ver.get("ok")),
            "broken_at": ver.get("broken_at"),
            "reason": ver.get("reason"),
            "count": ver.get("count"),
            "scoped_count": scoped_count,
            "source": _rel(chain_path, root)}


def _dim_alerts(root: Path, actor_norm: dict, model: dict) -> dict:
    alerts_path = root / ALERTS_REL
    if not alerts_path.is_file():
        return {"available": False, "count": None, "by_level": None,
                "latest_ts": None, "source": None}
    records: list[dict] = []
    for line in alerts_path.read_text(encoding="utf-8",
                                      errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict):
            records.append(item)
    scoped = [r for r in records if _scope_match(r, actor_norm, model)]
    by_level = {}
    for level in _LEVELS:
        n = sum(1 for r in scoped if str(r.get("level", "")) == level)
        if n:
            by_level[level] = n
    other = sum(1 for r in scoped
                if str(r.get("level", "")) not in _LEVELS)
    if other:
        by_level["other"] = other
    timestamps = [str(r.get("ts")) for r in scoped if r.get("ts")]
    return {"available": True, "count": len(scoped),
            "by_level": by_level,
            "latest_ts": max(timestamps) if timestamps else None,
            "source": _rel(alerts_path, root)}


def _dim_circuit_breaker(root: Path) -> dict:
    state_path = root / CIRCUIT_STATE_REL
    if not state_path.is_file():
        return {"available": False, "open": None, "auto_mode": None,
                "consecutive_failures": None, "failures_total": None,
                "alerts": None, "tripped_at": None, "trip_reason": None,
                "recovered_at": None, "recovered_by": None, "source": None}
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    if not isinstance(state, dict):
        return {"available": True, "corrupted": True, "open": None,
                "auto_mode": None, "consecutive_failures": None,
                "failures_total": None, "alerts": None, "tripped_at": None,
                "trip_reason": None, "recovered_at": None,
                "recovered_by": None, "source": _rel(state_path, root)}
    return {"available": True, "corrupted": False,
            "open": state.get("open"),
            "auto_mode": state.get("auto_mode"),
            "consecutive_failures": state.get("consecutive_failures"),
            "failures_total": state.get("failures_total"),
            "alerts": state.get("alerts"),
            "tripped_at": state.get("tripped_at"),
            "trip_reason": state.get("trip_reason"),
            "recovered_at": state.get("recovered_at"),
            "recovered_by": state.get("recovered_by"),
            "source": _rel(state_path, root)}


# ---------------------------------------------------------------------------
# 聚合入口
# ---------------------------------------------------------------------------

def collect_compliance(root: str | Path, actor, *,
                       now: datetime | None = None) -> dict:
    """聚合六维合规快照并落盘 ``<root>/reports/compliance_snapshot.json``。"""
    root_path = Path(root)
    org_cfg = root_path / ORG_CONFIG_REL
    model = org_mod.load_org_config(path=org_cfg, force=True)
    actor_norm = perm_mod._norm_actor(actor, model)

    dimensions = {
        "data_residency": _dim_data_residency(root_path),
        "permission_matrix": _dim_permission_matrix(root_path, model),
        "cost": _dim_cost(root_path, actor_norm, model),
        "approval_chain": _dim_approval_chain(root_path, actor_norm, model),
        "alerts": _dim_alerts(root_path, actor_norm, model),
        "circuit_breaker": _dim_circuit_breaker(root_path),
    }
    snapshot = {
        "generated_at": _now_iso(now),
        "actor": actor_norm,
        "scope": {"org": actor_norm["org"], "team": actor_norm["team"]},
        "dimensions": dimensions,
        "snapshot_path": DEFAULT_SNAPSHOT_REL.as_posix(),
    }
    out_path = root_path / DEFAULT_SNAPSHOT_REL
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    return snapshot


# ---------------------------------------------------------------------------
# 人读渲染（CLI 用；缺测字段显式 null，不当 0）
# ---------------------------------------------------------------------------

def _fmt(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def format_compliance(snapshot: dict) -> str:
    """六维合规视图的人读表格；缺测维度/字段一律显示 null。"""
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    actor = snapshot.get("actor") or {}
    dims = snapshot.get("dimensions") or {}
    lines = [
        f"合规快照 {_fmt(snapshot.get('generated_at'))}  "
        f"actor={_fmt(actor.get('id'))}"
        f"（{_fmt(actor.get('org'))}/{_fmt(actor.get('team'))}，"
        f"{_fmt(actor.get('role'))}）",
    ]

    dr = dims.get("data_residency") or {}
    classes = dr.get("classes")
    lines += [
        "",
        "== 数据边界 ==",
        f"  可用：{_fmt(dr.get('available'))}  有效：{_fmt(dr.get('valid'))}",
        f"  分级：{_fmt(len(classes) if isinstance(classes, dict) else None)}  "
        f"出网白名单：{_fmt(dr.get('whitelist_count'))}",
    ]

    pm = dims.get("permission_matrix") or {}
    matrix = pm.get("matrix")
    lines += [
        "",
        "== 权限矩阵 ==",
        f"  可用：{_fmt(pm.get('available'))}  有效：{_fmt(pm.get('valid'))}",
        f"  角色：{_fmt(len(matrix) if isinstance(matrix, dict) else None)}  "
        f"{_fmt(matrix)}",
    ]

    cost = dims.get("cost") or {}
    shadow = cost.get("shadow_log") or {}
    ledger = cost.get("ledger") or {}
    budget = cost.get("budget_config") or {}
    lines += [
        "",
        "== 成本水位 ==",
        f"  可用：{_fmt(cost.get('available'))}",
        f"  影子日志：条目 {_fmt(shadow.get('entries'))} / "
        f"tokens {_fmt(shadow.get('tokens_total'))} / "
        f"超限 {_fmt(shadow.get('over_limit_count'))} / "
        f"预警 {_fmt(shadow.get('warning_count'))}",
        f"  账本：条目 {_fmt(ledger.get('entries'))} / "
        f"usage {_fmt(ledger.get('usage_entries'))} / "
        f"tokens {_fmt(ledger.get('tokens_total'))}",
        f"  预算配置：可用 {_fmt(budget.get('available'))} / "
        f"有效 {_fmt(budget.get('valid'))} / "
        f"强制 {_fmt(budget.get('enforce'))} / "
        f"阈值 {_fmt(budget.get('alert_threshold'))}",
    ]

    chain = dims.get("approval_chain") or {}
    lines += [
        "",
        "== 审批链 ==",
        f"  可用：{_fmt(chain.get('available'))}  "
        f"校验：{_fmt(chain.get('ok'))}  断点：{_fmt(chain.get('broken_at'))}  "
        f"原因：{_fmt(chain.get('reason'))}",
        f"  记录：{_fmt(chain.get('count'))}（本 scope "
        f"{_fmt(chain.get('scoped_count'))}）",
    ]

    alerts = dims.get("alerts") or {}
    lines += [
        "",
        "== 告警 ==",
        f"  可用：{_fmt(alerts.get('available'))}  "
        f"条数：{_fmt(alerts.get('count'))}  "
        f"分级：{_fmt(alerts.get('by_level'))}",
        f"  最近：{_fmt(alerts.get('latest_ts'))}",
    ]

    cb = dims.get("circuit_breaker") or {}
    lines += [
        "",
        "== 熔断 ==",
        f"  可用：{_fmt(cb.get('available'))}  打开：{_fmt(cb.get('open'))}  "
        f"自动模式：{_fmt(cb.get('auto_mode'))}",
        f"  连续失败：{_fmt(cb.get('consecutive_failures'))} / "
        f"累计：{_fmt(cb.get('failures_total'))} / "
        f"告警：{_fmt(cb.get('alerts'))}",
        f"  触发：{_fmt(cb.get('tripped_at'))}  "
        f"原因：{_fmt(cb.get('trip_reason'))}",
    ]
    return "\n".join(lines)