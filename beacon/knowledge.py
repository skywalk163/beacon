# -*- coding: utf-8 -*-
"""灯台 Beacon · 知识产品模型与分类法（V12 / K-1）。

5 类知识产品（SOP / 复盘 / 故障模式 / 最佳实践 / 决策记录）的数据模型、
YAML 分类法加载与校验（坏配置回退默认不崩）、条目 CRUD（load/validate/
save/find）、以及从 hive results 抽取候选的 ``extract_candidates()``。

约定：
- 分类法配置在 ``config/knowledge_taxonomy.yaml``（配置不是代码）；
- 种子:自动配比可配置，默认 1:1（见 ``get_ratio``）；
- 显式 UTF-8，仅依赖标准库 + 仓内 ``beacon.paths`` 的极简 YAML 解析器；
- 自动抽取候选 100% 带 ``source`` 与 ``confidence``，默认状态为 ``review``
  （冷启动期自动抽取不直接入库）。
"""
from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from . import log as log_mod
from . import paths as paths_mod
from . import permissions as perm_mod

CATEGORY_KEYS = ("sop", "retrospective", "failure_pattern", "best_practice",
                 "decision_record")
CATEGORY_LABELS = {
    "sop": "SOP",
    "retrospective": "复盘",
    "failure_pattern": "故障模式",
    "best_practice": "最佳实践",
    "decision_record": "决策记录",
}
ENTRY_STATUSES = ("candidate", "review", "admitted", "rejected", "retired")
VISIBILITIES = ("tenant", "project")
DEFAULT_VISIBILITY = "tenant"
SCOPES_REL = Path("knowledge") / "scopes"
ORIGINS = ("manual_seed", "auto_extract")
REQUIRED_ENTRY_FIELDS = ("id", "category", "title", "content", "source",
                         "evidence", "confidence", "applicability")
DEFAULT_TTL_DAYS = 90
DEFAULT_RATIO = {"seed": 1, "auto": 1}


class KnowledgeError(ValueError):
    """知识模型/分类法/存储校验失败。"""


# ---------------------------------------------------------------------------
# 默认分类法（与 config/knowledge_taxonomy.yaml 同口径；坏配置回退用）
# ---------------------------------------------------------------------------

def default_taxonomy() -> dict:
    return {
        "version": 1,
        "name": "beacon-knowledge-taxonomy",
        "ratios": dict(DEFAULT_RATIO),
        "cold_start": {"auto_extract_to_review": True, "auto_admit": False},
        "default_confidence_threshold": 0.6,
        "required_fields": ["source", "evidence", "confidence",
                            "applicability"],
        "categories": {
            "sop": {
                "label": "SOP",
                "description": "可照着执行的步骤、检查清单与运维流程",
                "keywords": ["步骤", "流程", "命令", "预检", "检查",
                             "runbook", "操作", "触发方式", "清单", "演练"],
                "confidence_threshold": 0.6,
                "required_fields": ["source", "evidence", "confidence",
                                    "applicability"],
            },
            "retrospective": {
                "label": "复盘",
                "description": "一次真实事件或迭代的事后总结：改前改后对比与教训",
                "keywords": ["复盘", "回放", "样本", "改前", "改后", "迭代",
                             "对比", "教训", "真实碰撞", "误拆率"],
                "confidence_threshold": 0.65,
                "required_fields": ["source", "evidence", "confidence",
                                    "applicability"],
            },
            "failure_pattern": {
                "label": "故障模式",
                "description": "可复现的故障现象、根因与处置模式",
                "keywords": ["根因", "故障", "失败", "假红", "误报", "异常",
                             "超时", "拒绝", "报错", "不一致"],
                "confidence_threshold": 0.7,
                "required_fields": ["source", "evidence", "confidence",
                                    "applicability"],
            },
            "best_practice": {
                "label": "最佳实践",
                "description": "跨场景推荐的工程做法、规范与验证方法",
                "keywords": ["最佳实践", "规范", "显式", "白名单", "只读",
                             "脱敏", "反证", "可注入", "统一", "回归"],
                "confidence_threshold": 0.65,
                "required_fields": ["source", "evidence", "confidence",
                                    "applicability"],
            },
            "decision_record": {
                "label": "决策记录",
                "description": "有约束力的定位、边界、口径与架构决策",
                "keywords": ["决策", "定位", "口径", "默认拒绝", "作用域",
                             "边界", "策略", "契约", "配置不是代码"],
                "confidence_threshold": 0.7,
                "required_fields": ["source", "evidence", "confidence",
                                    "applicability"],
            },
        },
    }


def default_taxonomy_path(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root) / "config" / "knowledge_taxonomy.yaml"
    return Path(__file__).resolve().parent.parent / "config" \
        / "knowledge_taxonomy.yaml"


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_taxonomy(taxonomy: dict) -> list[str]:
    """校验分类法结构；返回错误码列表（空 = 合法）。"""
    errors: list[str] = []
    if not isinstance(taxonomy, dict) or not taxonomy:
        return ["not_object"]
    cats = taxonomy.get("categories")
    if not isinstance(cats, dict) or not cats:
        errors.append("missing_categories")
        cats = {}
    for key in CATEGORY_KEYS:
        cfg = cats.get(key)
        if not isinstance(cfg, dict) or not cfg:
            errors.append(f"missing_category:{key}")
            continue
        label = cfg.get("label")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"bad_category_label:{key}")
        desc = cfg.get("description")
        if not isinstance(desc, str) or not desc.strip():
            errors.append(f"bad_category_description:{key}")
        keywords = cfg.get("keywords")
        if (not isinstance(keywords, list) or not keywords
                or any(not isinstance(k, str) or not k.strip()
                       for k in keywords)):
            errors.append(f"bad_category_keywords:{key}")
        threshold = cfg.get("confidence_threshold")
        if not _is_number(threshold) or not (0.0 <= float(threshold) <= 1.0):
            errors.append(f"bad_category_threshold:{key}")
    for key in cats:
        if key not in CATEGORY_KEYS:
            errors.append(f"unknown_category:{key}")
    ratios = taxonomy.get("ratios")
    if not isinstance(ratios, dict):
        errors.append("missing_ratios")
    else:
        for name in ("seed", "auto"):
            val = ratios.get(name)
            if not _is_number(val) or float(val) <= 0:
                errors.append(f"bad_ratio:{name}")
    return errors


def load_taxonomy(path: str | Path | None = None,
                  root: str | Path | None = None) -> dict:
    """加载分类法；缺失/空/坏配置一律回退默认分类法（不抛异常不崩）。"""
    cfg_path = Path(path) if path is not None else default_taxonomy_path(root)
    try:
        text = cfg_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        fallback = default_taxonomy()
        fallback["_source"] = "default"
        fallback["_fallback_reason"] = "missing_file"
        return fallback
    if not text.strip():
        fallback = default_taxonomy()
        fallback["_source"] = "default"
        fallback["_fallback_reason"] = "empty_file"
        return fallback
    try:
        parsed = paths_mod.parse_simple_yaml(text)
    except Exception as exc:  # noqa: BLE001 - 坏配置回退默认不崩
        fallback = default_taxonomy()
        fallback["_source"] = "default"
        fallback["_fallback_reason"] = f"parse_error:{type(exc).__name__}"
        return fallback
    errors = validate_taxonomy(parsed)
    if errors:
        fallback = default_taxonomy()
        fallback["_source"] = "default"
        fallback["_fallback_reason"] = ";".join(errors[:5])
        return fallback
    parsed = copy.deepcopy(parsed)
    parsed["_source"] = "file"
    return parsed


def get_ratio(taxonomy: dict | None = None) -> dict:
    """种子:自动配比；可配置，默认 1:1。"""
    taxonomy = taxonomy if isinstance(taxonomy, dict) else load_taxonomy()
    ratios = taxonomy.get("ratios") if isinstance(taxonomy, dict) else None
    out = dict(DEFAULT_RATIO)
    if isinstance(ratios, dict):
        for name in ("seed", "auto"):
            val = ratios.get(name)
            if _is_number(val) and float(val) > 0:
                out[name] = int(val) if float(val).is_integer() else float(val)
    return out


def category_threshold(taxonomy: dict, category: str) -> float:
    cats = taxonomy.get("categories", {}) if isinstance(taxonomy, dict) else {}
    cfg = cats.get(category, {}) if isinstance(cats, dict) else {}
    val = cfg.get("confidence_threshold") if isinstance(cfg, dict) else None
    if _is_number(val):
        return float(val)
    default = taxonomy.get("default_confidence_threshold", 0.6) \
        if isinstance(taxonomy, dict) else 0.6
    return float(default) if _is_number(default) else 0.6


# ---------------------------------------------------------------------------
# 知识条目模型
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class KnowledgeEntry:
    id: str
    category: str
    title: str
    content: str
    source: str
    evidence: str
    confidence: float
    applicability: str
    status: str = "candidate"
    origin: str = "manual_seed"
    org: str = "default"
    team: str = "default"
    created_at: str = ""
    updated_at: str = ""
    reuse_count: int = 0
    ttl_days: int = DEFAULT_TTL_DAYS
    feedback_score: float = 0.0
    feedback_history: list = field(default_factory=list)
    visibility: str = DEFAULT_VISIBILITY
    project: str = ""
    permission: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "category": self.category,
            "title": self.title,
            "content": self.content,
            "source": self.source,
            "evidence": self.evidence,
            "confidence": self.confidence,
            "applicability": self.applicability,
            "status": self.status,
            "origin": self.origin,
            "org": self.org,
            "team": self.team,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "reuse_count": self.reuse_count,
            "ttl_days": self.ttl_days,
            "feedback_score": self.feedback_score,
            "feedback_history": list(self.feedback_history or []),
            "visibility": self.visibility,
            "project": self.project,
            "permission": dict(self.permission or {}),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "KnowledgeEntry":
        data = data if isinstance(data, dict) else {}
        confidence = data.get("confidence", 0.0)
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            confidence = 0.0
        try:
            ttl_days = int(data.get("ttl_days", DEFAULT_TTL_DAYS))
        except (TypeError, ValueError):
            ttl_days = DEFAULT_TTL_DAYS
        try:
            reuse_count = int(data.get("reuse_count", 0))
        except (TypeError, ValueError):
            reuse_count = 0
        try:
            feedback_score = float(data.get("feedback_score", 0.0))
        except (TypeError, ValueError):
            feedback_score = 0.0
        history = data.get("feedback_history")
        raw_permission = data.get("permission")
        permission = dict(raw_permission) if isinstance(raw_permission, dict) \
            else {}
        owner = data.get("owner")
        if owner not in (None, "") and not permission.get("owner"):
            permission["owner"] = str(owner)
        vis = str(data.get("visibility") or DEFAULT_VISIBILITY).strip().lower()
        if vis not in VISIBILITIES:
            vis = DEFAULT_VISIBILITY
        return cls(
            id=str(data.get("id", "") or ""),
            category=str(data.get("category", "") or ""),
            title=str(data.get("title", "") or ""),
            content=str(data.get("content", "") or ""),
            source=str(data.get("source", "") or ""),
            evidence=str(data.get("evidence", "") or ""),
            confidence=confidence,
            applicability=str(data.get("applicability", "") or ""),
            status=str(data.get("status", "candidate") or "candidate"),
            origin=str(data.get("origin", "manual_seed") or "manual_seed"),
            org=str(data.get("org", "default") or "default"),
            team=str(data.get("team", "default") or "default"),
            created_at=str(data.get("created_at", "") or ""),
            updated_at=str(data.get("updated_at", "") or ""),
            reuse_count=reuse_count,
            ttl_days=ttl_days,
            feedback_score=feedback_score,
            feedback_history=list(history) if isinstance(history, list) else [],
            visibility=vis,
            project=str(data.get("project", "") or ""),
            permission=permission,
        )


def _as_dict(entry) -> dict:
    if isinstance(entry, KnowledgeEntry):
        return entry.to_dict()
    return entry if isinstance(entry, dict) else {}


def _is_blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def validate_entry(entry, taxonomy: dict | None = None) -> list[str]:
    """条目 schema 校验：必填字段 / 类别 / 置信度区间 / 状态 / 来源类型。"""
    data = _as_dict(entry)
    if not data:
        return ["not_object"]
    errors: list[str] = []
    for name in REQUIRED_ENTRY_FIELDS:
        if _is_blank(data.get(name)):
            errors.append(f"missing:{name}")
    taxonomy = taxonomy if isinstance(taxonomy, dict) else default_taxonomy()
    cats = taxonomy.get("categories") if isinstance(taxonomy, dict) else {}
    cats = cats if isinstance(cats, dict) else {}
    if "category" in data and data.get("category") not in cats:
        errors.append(f"unknown_category:{data.get('category')!r}")
    if "confidence" in data and not _is_blank(data.get("confidence")):
        conf = data.get("confidence")
        if not _is_number(conf):
            errors.append("bad_confidence_type")
        elif not (0.0 <= float(conf) <= 1.0):
            errors.append("confidence_out_of_range")
    status = data.get("status", "candidate")
    if status not in ENTRY_STATUSES:
        errors.append(f"bad_status:{status!r}")
    origin = data.get("origin", "manual_seed")
    if origin not in ORIGINS:
        errors.append(f"bad_origin:{origin!r}")
    # 双轨可见性：tenant（组织共享）/ project（项目私有）
    vis = data.get("visibility", DEFAULT_VISIBILITY)
    if vis in (None, ""):
        vis = DEFAULT_VISIBILITY
    if vis not in VISIBILITIES:
        errors.append(f"bad_visibility:{vis!r}")
    elif vis == "project":
        project = data.get("project", "")
        if _is_blank(project):
            perm = data.get("permission")
            if not (isinstance(perm, dict)
                    and not _is_blank(perm.get("project"))):
                errors.append("missing:project")
    return errors


# 兼容别名：validate(entry) / load(...) / save(...) / find(...)
validate = validate_entry


def normalize_entry(entry, taxonomy: dict | None = None, *,
                    now: str | None = None) -> dict:
    """补默认字段与时间戳，返回纯 dict（不修改入参）。"""
    data = KnowledgeEntry.from_dict(_as_dict(entry)).to_dict()
    now = now or _now_iso()
    if not data.get("created_at"):
        data["created_at"] = now
    if not data.get("updated_at"):
        data["updated_at"] = data["created_at"]
    return data


# ---------------------------------------------------------------------------
# 存储：JSONL load / save / find
# ---------------------------------------------------------------------------

def load_entries(path: str | Path) -> list[dict]:
    """读 JSONL 条目；文件不存在返回 []；坏行抛 KnowledgeError(带行号)。"""
    path = Path(path)
    if not path.exists():
        return []
    entries: list[dict] = []
    for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise KnowledgeError(f"{path} 第 {lineno} 行不是合法 JSON：{exc}") \
                from exc
        if not isinstance(data, dict):
            raise KnowledgeError(f"{path} 第 {lineno} 行不是 JSON 对象")
        entries.append(data)
    return entries


load = load_entries


def save_entries(path: str | Path, entries: Iterable) -> int:
    """原子写 JSONL（显式 UTF-8，ensure_ascii=False）；返回写入条数。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps(normalize_entry(e), ensure_ascii=False)
            for e in entries]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(row + "\n" for row in rows), encoding="utf-8")
    os.replace(tmp, path)
    return len(rows)


save = save_entries


def find_entries(entries: Iterable, *, query: str | None = None,
                 category: str | None = None,
                 status: str | None = None,
                 org: str | None = None,
                 team: str | None = None,
                 min_confidence: float | None = None,
                 applicability: str | None = None,
                 actor=None, project: str | None = None,
                 audit_log: str | Path | None = None,
                 permissions_config: str | Path | None = None) -> list[dict]:
    """按条件查条目：类别/状态/org/team/最小置信度/适用范围/关键词。

    传入 ``actor`` 时启用双轨可见性过滤（tenant 组织共享 / project 项目私有），
    并复用 T-1074 scope 与 T-1076 ``permissions.can(actor, "read")``；
    不传 ``actor`` 保持 V10 老语义（兼容旧调用）。
    """
    if actor is not None:
        return filter_entries_for_actor(
            entries, actor, query=query, category=category, status=status,
            org=org, team=team, project=project,
            min_confidence=min_confidence, applicability=applicability,
            log_file=audit_log, config_path=permissions_config)
    terms = [t.lower() for t in str(query or "").split() if t.strip()]
    out: list[dict] = []
    for raw in entries or []:
        item = _as_dict(raw)
        if not item:
            continue
        if category and item.get("category") != category:
            continue
        if status and item.get("status") != status:
            continue
        if org and item.get("org", "default") != org:
            continue
        if team and item.get("team", "default") != team:
            continue
        if min_confidence is not None:
            try:
                conf = float(item.get("confidence", 0.0))
            except (TypeError, ValueError):
                conf = 0.0
            if conf < float(min_confidence):
                continue
        if applicability and applicability not in str(
                item.get("applicability", "")):
            continue
        if terms:
            haystack = " ".join(str(item.get(k, "")) for k in (
                "id", "title", "content", "source", "evidence",
                "applicability")).lower()
            if not any(term in haystack for term in terms):
                continue
        out.append(item)
    return out


find = find_entries


# ---------------------------------------------------------------------------
# 双轨可见性（V12 / K-6）：tenant 组织共享 + project 项目私有
# ---------------------------------------------------------------------------

def entry_visibility(entry) -> str:
    """条目可见性轨：tenant（组织共享，默认）/ project（项目私有）。"""
    data = _as_dict(entry)
    vis = str(data.get("visibility") or DEFAULT_VISIBILITY).strip().lower()
    return vis if vis in VISIBILITIES else DEFAULT_VISIBILITY


def entry_scope(entry) -> dict:
    """条目的归属 scope：org/team/project/visibility/owner。"""
    data = _as_dict(entry)
    org, team = paths_mod.record_org_team(data)
    perm = data.get("permission")
    perm = perm if isinstance(perm, dict) else {}
    visibility = entry_visibility(data)
    project = str(data.get("project") or perm.get("project") or "").strip()
    if visibility == "project" and not project:
        project = team
    owner = str(perm.get("owner") or data.get("owner") or "").strip()
    return {
        "org": org,
        "team": team,
        "project": project if visibility == "project" else "",
        "visibility": visibility,
        "owner": owner,
    }


def _audit_scope_deny(log_file, actor: dict, resource: dict,
                      reason: str) -> dict | None:
    try:
        return log_mod.audit(
            log_file, perm_mod.AUDIT_ACTION_DENIED,
            actor=actor, requested_action="read", resource=resource,
            reason=reason)
    except OSError:
        return None


def visible_to(entry, actor, *, log_file: str | Path | None = None,
               config_path: str | Path | None = None,
               model: dict | None = None,
               audit: bool = True) -> dict:
    """判定 actor 是否可读条目：visibility + permission.owner + org/team。

    - tenant（组织共享）：同 org 成员 100% 可见（不看 team，仅需 read 权限）；
    - project（项目私有）：同 org + 同 project（或 permission.owner）才可见；
    - 跨 org / 跨项目 / 无 read 权限：0 放行且 100% 落 ``permission.denied`` 审计。
    """
    data = _as_dict(entry)
    scope = entry_scope(data)
    visibility = scope["visibility"]
    audit_file = Path(log_file) if log_file is not None else Path("beacon.log")
    if visibility == "tenant":
        resource = {"org": scope["org"], "visibility": "tenant"}
    else:
        resource = {"org": scope["org"], "team": scope["team"],
                    "project": scope["project"],
                    "visibility": "project",
                    "owner": scope["owner"]}
    decision = perm_mod.can(
        actor, "read", resource, model=model, log_file=audit_file,
        audit=audit, config_path=config_path)
    allow = bool(decision["allow"])
    reason = str(decision["reason"])
    audit_event = decision.get("audit_event")
    norm_actor = decision.get("actor") or {}

    if allow and visibility == "project":
        raw_actor = actor if isinstance(actor, dict) else {}
        owner = scope["owner"]
        actor_id = str(norm_actor.get("id") or "")
        is_owner = bool(owner) and actor_id == owner
        actor_project = str(
            raw_actor.get("project") or norm_actor.get("team")
            or raw_actor.get("team") or "")
        entry_project = scope["project"] or scope["team"]
        if not is_owner and actor_project != entry_project:
            allow = False
            reason = f"project_mismatch:{actor_project}->{entry_project}"
            if audit:
                audit_event = _audit_scope_deny(
                    audit_file, norm_actor, resource, reason)

    return {
        "allow": allow,
        "decision": "allow" if allow else "deny",
        "reason": reason,
        "visibility": visibility,
        "resource": resource,
        "actor": norm_actor,
        "scope": scope,
        "audit_event": audit_event,
    }


def filter_entries_for_actor(entries: Iterable, actor, *,
                             query: str | None = None,
                             category: str | None = None,
                             status: str | None = None,
                             org: str | None = None,
                             team: str | None = None,
                             project: str | None = None,
                             min_confidence: float | None = None,
                             applicability: str | None = None,
                             log_file: str | Path | None = None,
                             config_path: str | Path | None = None,
                             model: dict | None = None,
                             audit: bool = True) -> list[dict]:
    """检索按 actor scope 过滤：tenant 组织共享 + project 项目私有。

    复用 T-1074 ``paths.query_records_for_scope()`` 做 org 级门禁，
    复用 T-1076 ``permissions.can(actor, "read")`` 做角色 + org/team 判定，
    越权拒绝 100% 落审计。A 项目私有知识在 B 项目查询中 0 次出现。
    """
    base = find_entries(
        entries, query=query, category=category, status=status, org=org,
        team=team, min_confidence=min_confidence,
        applicability=applicability)
    if actor is None:
        return base
    audit_file = Path(log_file) if log_file is not None else Path("beacon.log")
    allowed: list[dict] = []
    actor_org = None
    for entry in base:
        verdict = visible_to(entry, actor, log_file=audit_file,
                             config_path=config_path, model=model,
                             audit=audit)
        if verdict["allow"]:
            allowed.append(entry)
            if actor_org is None:
                actor_org = verdict["actor"].get("org") or paths_mod.DEFAULT_ORG
    if not allowed:
        return []
    # 复用 T-1074 通用隔离查询（org 级门禁；tenant 为组织内全团队可见）
    scoped = paths_mod.query_records_for_scope(
        allowed, {"org": actor_org or paths_mod.DEFAULT_ORG, "team": "*"},
        enabled=True)
    if project is not None:
        want = str(project)
        scoped = [e for e in scoped
                  if entry_visibility(e) == "tenant"
                  or entry_scope(e)["project"] == want]
    return scoped


# 兼容别名
query_for_actor = filter_entries_for_actor
scoped_find = filter_entries_for_actor


def scope_file_path(root: str | Path, visibility: str, org: str,
                    project: str = "") -> Path:
    """按 visibility 落不同 scope 文件：
    tenant → knowledge/scopes/tenant-<org>.jsonl
    project → knowledge/scopes/project-<org>-<project>.jsonl
    """
    base = Path(root) / SCOPES_REL
    org_id = paths_mod.clean_tenant_id(org, paths_mod.DEFAULT_ORG)
    if visibility == "project":
        proj = paths_mod.clean_tenant_id(project, "default")
        return base / f"project-{org_id}-{proj}.jsonl"
    return base / f"tenant-{org_id}.jsonl"


def stamp_entry_scope(entry, actor, *, visibility: str | None = None,
                      project: str | None = None,
                      owner: str | None = None,
                      model: dict | None = None,
                      config_path: str | Path | None = None) -> dict:
    """写入前按 visibility 打标归属：org/team/project/permission.owner。"""
    data = normalize_entry(entry)
    vis = str(visibility or data.get("visibility") or DEFAULT_VISIBILITY) \
        .strip().lower()
    if vis not in VISIBILITIES:
        raise KnowledgeError(f"非法 visibility：{vis!r}")
    norm = perm_mod.can(actor, "read", None, model=model,
                        log_file=Path("beacon.log"), audit=False,
                        config_path=config_path)
    if not norm.get("allow"):
        raise KnowledgeError(f"actor 无写入归属权限：{norm.get('reason')}")
    act = norm["actor"]
    perm = dict(data.get("permission") or {})
    if owner:
        perm["owner"] = str(owner)
    elif not perm.get("owner"):
        raw_actor = actor if isinstance(actor, dict) else {}
        perm["owner"] = str(raw_actor.get("id") or act.get("id") or "")
    data["visibility"] = vis
    data["org"] = act.get("org") or paths_mod.DEFAULT_ORG
    data["team"] = act.get("team") or paths_mod.DEFAULT_TEAM
    if vis == "project":
        raw_actor = actor if isinstance(actor, dict) else {}
        proj = str(project or data.get("project")
                   or raw_actor.get("project") or act.get("team")
                   or "").strip()
        if not proj:
            raise KnowledgeError("project 可见性条目必须带 project")
        data["project"] = proj
        perm["project"] = proj
    else:
        data["project"] = ""
        perm.pop("project", None)
    data["permission"] = perm
    errors = validate_entry(data)
    if errors:
        raise KnowledgeError(f"条目校验失败：{', '.join(errors)}")
    return data


def write_scoped_entry(root: str | Path, entry, actor, *,
                       visibility: str | None = None,
                       project: str | None = None,
                       owner: str | None = None,
                       now: str | None = None,
                       model: dict | None = None,
                       config_path: str | Path | None = None) -> dict:
    """按 visibility 把条目写入对应 scope 文件（同 id 更新）。"""
    stamped = stamp_entry_scope(entry, actor, visibility=visibility,
                                project=project, owner=owner, model=model,
                                config_path=config_path)
    scope = entry_scope(stamped)
    target = scope_file_path(root, scope["visibility"], scope["org"],
                             scope["project"])
    rows = load_entries(target) if target.exists() else []
    replaced = False
    for idx, row in enumerate(rows):
        if str(row.get("id") or "") == stamped["id"]:
            rows[idx] = normalize_entry(stamped, now=now)
            replaced = True
            break
    if not replaced:
        rows.append(normalize_entry(stamped, now=now))
    save_entries(target, rows)
    return {"entry": normalize_entry(stamped, now=now),
            "path": str(target), "scope": scope}


def load_scoped_entries(root: str | Path, *, visibility: str | None = None,
                        org: str | None = None,
                        project: str | None = None) -> list[dict]:
    """读取按 scope 落盘的知识条目（可按 visibility/org/project 过滤）。"""
    base = Path(root) / SCOPES_REL
    if not base.exists():
        return []
    out: list[dict] = []
    for path in sorted(base.glob("*.jsonl")):
        for row in load_entries(path):
            sc = entry_scope(row)
            if visibility and sc["visibility"] != visibility:
                continue
            if org and sc["org"] != paths_mod.clean_tenant_id(org):
                continue
            if project and sc["project"] != project:
                continue
            out.append(row)
    return out


def search_knowledge_scoped(root: str | Path, actor, *,
                            query: str | None = None,
                            category: str | None = None,
                            status: str | None = None,
                            project: str | None = None,
                            log_file: str | Path | None = None,
                            config_path: str | Path | None = None,
                            model: dict | None = None,
                            audit: bool = True) -> list[dict]:
    """带 actor scope 的知识检索：scoped 存储 + 旧 JSONL 一并过滤。"""
    legacy = Path(root) / "knowledge" / "knowledge_entries.jsonl"
    entries = (load_entries(legacy) if legacy.exists() else []) + \
        load_scoped_entries(root)
    return filter_entries_for_actor(
        entries, actor, query=query, category=category, status=status,
        project=project, log_file=log_file or (Path(root) / "beacon.log"),
        config_path=config_path, model=model, audit=audit)


# ---------------------------------------------------------------------------
# CRUD：KnowledgeStore
# ---------------------------------------------------------------------------

class KnowledgeStore:
    """知识条目 JSONL 仓库（load / add / get / update / delete / find / save）。"""

    def __init__(self, path: str | Path | None = None,
                 entries: Iterable | None = None,
                 taxonomy: dict | None = None):
        self.path = Path(path) if path is not None else None
        self.taxonomy = taxonomy if isinstance(taxonomy, dict) \
            else load_taxonomy()
        self.entries: list[dict] = [normalize_entry(e) for e in (entries or [])]

    @classmethod
    def load(cls, path: str | Path, taxonomy: dict | None = None,
             root: str | Path | None = None) -> "KnowledgeStore":
        tax = taxonomy if taxonomy is not None else load_taxonomy(root=root)
        return cls(path=path, entries=load_entries(path), taxonomy=tax)

    def save(self, path: str | Path | None = None) -> int:
        target = Path(path) if path is not None else self.path
        if target is None:
            raise KnowledgeError("未指定存储路径，无法保存")
        return save_entries(target, self.entries)

    def add(self, entry, *, now: str | None = None) -> dict:
        data = _as_dict(entry)
        errors = validate_entry(data, self.taxonomy)
        if errors:
            raise KnowledgeError(f"条目校验失败：{', '.join(errors)}")
        if self.get_or_none(data.get("id")):
            raise KnowledgeError(f"条目 id 已存在：{data.get('id')}")
        normalized = normalize_entry(data, self.taxonomy, now=now)
        self.entries.append(normalized)
        return normalized

    def get_or_none(self, entry_id: str) -> dict | None:
        for item in self.entries:
            if item.get("id") == entry_id:
                return item
        return None

    def get(self, entry_id: str) -> dict:
        item = self.get_or_none(entry_id)
        if item is None:
            raise KeyError(f"知识条目不存在：{entry_id}")
        return item

    def update(self, entry_id: str, *, now: str | None = None,
               **changes) -> dict:
        item = self.get(entry_id)
        merged = dict(item)
        immutable = {"id", "origin", "created_at"}
        for key, value in changes.items():
            if key in immutable:
                continue
            merged[key] = value
        errors = validate_entry(merged, self.taxonomy)
        if errors:
            raise KnowledgeError(f"条目校验失败：{', '.join(errors)}")
        merged["updated_at"] = now or _now_iso()
        idx = self.entries.index(item)
        self.entries[idx] = normalize_entry(merged, self.taxonomy,
                                            now=now)
        return self.entries[idx]

    def delete(self, entry_id: str) -> bool:
        item = self.get_or_none(entry_id)
        if item is None:
            return False
        self.entries.remove(item)
        return True

    def find(self, **kwargs) -> list[dict]:
        return find_entries(self.entries, **kwargs)

    def find_for_actor(self, actor, **kwargs) -> list[dict]:
        return filter_entries_for_actor(self.entries, actor, **kwargs)


# ---------------------------------------------------------------------------
# 从 results 抽取候选
# ---------------------------------------------------------------------------

def _load_results(results) -> list[dict]:
    """results 支持目录（*.json）/结果列表/dict 映射。"""
    if results is None:
        return []
    if isinstance(results, (str, Path)):
        directory = Path(results)
        if not directory.exists():
            return []
        if directory.is_file():
            try:
                data = json.loads(directory.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                return []
            return [data] if isinstance(data, dict) else list(data or [])
        out: list[dict] = []
        for path in sorted(directory.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                out.append(data)
        return out
    if isinstance(results, dict):
        return [v for v in results.values() if isinstance(v, dict)]
    if isinstance(results, (list, tuple, set)):
        return [r for r in results if isinstance(r, dict)]
    return []


def _classify_text(text: str, taxonomy: dict) -> tuple[str | None, int]:
    """按分类法关键词命中计分选主类别；全零返回 (None, 0)。"""
    cats = taxonomy.get("categories", {}) if isinstance(taxonomy, dict) else {}
    best_key = None
    best_hits = 0
    for key in CATEGORY_KEYS:
        cfg = cats.get(key)
        if not isinstance(cfg, dict):
            continue
        keywords = cfg.get("keywords") or []
        hits = 0
        for kw in keywords:
            kw = str(kw).strip()
            if kw:
                hits += text.count(kw)
        if hits > best_hits:
            best_key = key
            best_hits = hits
    return best_key, best_hits


def _candidate_confidence(result: dict, hits: int) -> float:
    score = 0.5
    if str(result.get("status", "")) == "done":
        score += 0.2
    elif str(result.get("status", "")) in ("failed", "error"):
        score += 0.1
    verify = result.get("verify")
    if isinstance(verify, list) and verify:
        if all(isinstance(v, dict) and v.get("code", 0) == 0 for v in verify):
            score += 0.1
    elif str(result.get("verify_strength", "")) == "strong-pass":
        score += 0.1
    summary = str(result.get("summary") or "")
    if len(summary) >= 200:
        score += 0.1
    if not str(result.get("error") or "").strip():
        score += 0.05
    score += min(0.05, 0.01 * max(0, hits))
    return round(max(0.0, min(score, 0.95)), 2)


def _candidate_title(summary: str, task: str) -> str:
    for raw in summary.splitlines():
        line = raw.strip().lstrip("#").strip()
        if line:
            return line[:80]
    return f"{task} 结果洞察"


def _candidate_content(result: dict) -> str:
    summary = str(result.get("summary") or "").strip()
    error = str(result.get("error") or "").strip()
    parts = []
    if summary:
        parts.append(summary[:1200])
    if error and error not in summary:
        parts.append(f"错误：{error[:300]}")
    return "\n".join(parts).strip()


def extract_candidates(results, taxonomy: dict | None = None, *,
                       now: str | None = None) -> list[KnowledgeEntry]:
    """从真 results 抽取知识产品候选。

    - 按分类法关键词判定主类别（无命中则跳过，不硬造知识）；
    - 每条候选 100% 带 source（hive:results/<task>.json）与 confidence；
    - 冷启动期（taxonomy.cold_start.auto_extract_to_review）状态一律 review；
    - 返回 KnowledgeEntry 列表（可直接 to_dict 落盘/入复核队列）。
    """
    taxonomy = taxonomy if isinstance(taxonomy, dict) else load_taxonomy()
    cold = taxonomy.get("cold_start") if isinstance(taxonomy, dict) else {}
    cold_to_review = True
    if isinstance(cold, dict) and "auto_extract_to_review" in cold:
        cold_to_review = bool(cold.get("auto_extract_to_review"))
    now = now or _now_iso()
    candidates: list[KnowledgeEntry] = []
    seen_ids: set[str] = set()
    for idx, result in enumerate(_load_results(results), start=1):
        task = str(result.get("task") or result.get("id") or f"R-{idx:03d}")
        summary = str(result.get("summary") or "")
        error = str(result.get("error") or "")
        text = "\n".join(part for part in (summary, error) if part)
        if not text.strip():
            continue
        category, hits = _classify_text(text, taxonomy)
        if not category or hits <= 0:
            continue
        content = _candidate_content(result)
        if not content:
            continue
        confidence = _candidate_confidence(result, hits)
        verify = result.get("verify") if isinstance(result.get("verify"), list) \
            else []
        changed = result.get("changed_files") \
            if isinstance(result.get("changed_files"), list) else []
        source = f"hive:results/{task}.json"
        evidence = (
            f"hive result {task} status={result.get('status', '')}; "
            f"verify_entries={len(verify)}; "
            f"verify_codes={[v.get('code') for v in verify if isinstance(v, dict)]}; "
            f"changed_files={changed[:5]}; keyword_hits={hits}"
        )
        entry_id = f"K-AUTO-{task}"
        if entry_id in seen_ids:
            entry_id = f"{entry_id}-{idx}"
        seen_ids.add(entry_id)
        candidates.append(KnowledgeEntry(
            id=entry_id,
            category=category,
            title=_candidate_title(summary, task),
            content=content,
            source=source,
            evidence=evidence,
            confidence=confidence,
            applicability=f"beacon 项目经验（来源 {task}）",
            status="review" if cold_to_review else "candidate",
            origin="auto_extract",
            org=str(result.get("org", "default") or "default"),
            team=str(result.get("team", "default") or "default"),
            created_at=now,
            updated_at=now,
            ttl_days=DEFAULT_TTL_DAYS,
        ))
    return candidates