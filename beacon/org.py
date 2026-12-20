# -*- coding: utf-8 -*-
"""灯台 Beacon · 组织/岗位/角色数据模型与配置（V11 · T-1075）。

职责：
- 加载 ``config/org.yaml`` 并做 schema 校验（org 必填、team 可选、
  position 可扁平、role/权限矩阵可配）；
- 合法配置返回归一化模型；空配置/坏配置回退内置默认组织（default）且不崩；
- 热加载：每次调用按文件签名（mtime/size/内容哈希）判断是否变化，变化即重载，
  无需重启进程；
- 旧 owner → 默认 org/team/position/role 映射函数（``map_legacy_owner`` /
  ``map_legacy_record`` / ``apply_legacy_owner_mapping``），映射写回不丢正文、
  title/body/status/owner/result 逐字段 diff 为空。

只依赖标准库（YAML 子集复用 ``beacon.paths.parse_simple_yaml``），显式 UTF-8。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import paths as paths_mod

DEFAULT_ORG = "default"
DEFAULT_TEAM = "default"
DEFAULT_POSITION = "member"
DEFAULT_ROLE = "member"

# T-1076 权限矩阵的 8 类动作（角色 permissions 只能取这些）
VALID_ACTIONS = (
    "add_goal", "publish_draft", "approve", "dispatch",
    "land", "spend", "export", "read",
)

BUILTIN_ROLES: dict = {
    "admin": {"permissions": list(VALID_ACTIONS)},
    "operator": {"permissions": ["add_goal", "publish_draft", "dispatch",
                                 "read"]},
    "reviewer": {"permissions": ["approve", "export", "read"]},
    "member": {"permissions": ["add_goal", "read"]},
    "viewer": {"permissions": ["read"]},
    "finance": {"permissions": ["spend", "export", "read"]},
}

BUILTIN_POSITIONS: dict = {
    "owner": {"name": "负责人", "role": "admin", "flat": False},
    "lead": {"name": "组长", "role": "operator", "flat": False},
    "reviewer": {"name": "审批人", "role": "reviewer", "flat": True},
    "member": {"name": "成员", "role": "member", "flat": True},
    "viewer": {"name": "只读成员", "role": "viewer", "flat": True},
    "finance": {"name": "财务", "role": "finance", "flat": True},
}


class OrgConfigError(ValueError):
    """组织配置校验失败（仅在严格模式下抛出；默认加载走回退）。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_list(value, field: str, errors: list[str]) -> list:
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return value
    errors.append(f"{field} 必须是列表")
    return []


def _norm_roles(raw_roles, errors: list[str]) -> dict:
    raw = BUILTIN_ROLES if raw_roles is None else raw_roles
    if not isinstance(raw, dict) or not raw:
        errors.append("roles 必须是非空映射（role -> {permissions}）")
        return copy.deepcopy(BUILTIN_ROLES)
    roles: dict = {}
    for role_id, body in raw.items():
        rid = str(role_id).strip()
        if not rid:
            errors.append("role id 不能为空")
            continue
        if isinstance(body, list):
            perms = body
        elif isinstance(body, dict):
            perms = body.get("permissions", [])
        else:
            errors.append(f"roles.{rid} 必须是映射或权限列表")
            continue
        if not isinstance(perms, list):
            errors.append(f"roles.{rid}.permissions 必须是列表")
            perms = []
        clean_perms = []
        for perm in perms:
            action = str(perm).strip()
            if action not in VALID_ACTIONS:
                errors.append(
                    f"roles.{rid}.permissions 含未知动作 {action!r}"
                    f"（允许：{'/'.join(VALID_ACTIONS)}）")
                continue
            if action not in clean_perms:
                clean_perms.append(action)
        roles[rid] = {"permissions": clean_perms}
    if DEFAULT_ROLE not in roles:
        errors.append(f"roles 缺少默认角色 {DEFAULT_ROLE}")
    return roles


def _norm_positions(raw_positions, roles: dict,
                    errors: list[str]) -> dict:
    raw = BUILTIN_POSITIONS if raw_positions is None else raw_positions
    items: list[tuple[str, object]] = []
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                items.append((item, {}))
            elif isinstance(item, dict) and item.get("id"):
                items.append((str(item["id"]), item))
            else:
                errors.append("positions 列表项必须是 id 字符串或带 id 的映射")
    else:
        errors.append("positions 必须是映射或列表")
    if not items:
        if raw is None:
            items = list(BUILTIN_POSITIONS.items())
        else:
            errors.append("positions 不能为空（可省略走内置扁平岗位）")
            items = list(BUILTIN_POSITIONS.items())
    positions: dict = {}
    for pos_id, body in items:
        pid = str(pos_id).strip()
        if not pid:
            errors.append("position id 不能为空")
            continue
        if isinstance(body, str):
            body = {"name": body}
        if body is None:
            body = {}
        if not isinstance(body, dict):
            errors.append(f"positions.{pid} 必须是映射或名称字符串")
            continue
        role = str(body.get("role") or DEFAULT_ROLE).strip()
        if role not in roles:
            errors.append(f"positions.{pid}.role={role!r} 不在 roles 中")
        flat = body.get("flat", pid == DEFAULT_POSITION)
        if not isinstance(flat, bool):
            flat = str(flat).strip().lower() in ("true", "yes", "on", "1")
        positions[pid] = {
            "name": str(body.get("name") or pid),
            "role": role,
            "flat": flat,
        }
    return positions


def _norm_orgs(raw_orgs, errors: list[str]) -> dict:
    if not isinstance(raw_orgs, dict) or not raw_orgs:
        errors.append("orgs 必填（至少一个组织）")
        return {}
    orgs: dict = {}
    for org_id, body in raw_orgs.items():
        oid = str(org_id).strip()
        if not oid:
            errors.append("org id 不能为空")
            continue
        if body is None:
            body = {}
        if not isinstance(body, dict):
            errors.append(f"orgs.{oid} 必须是映射（name/teams 可选）")
            continue
        teams_raw = body.get("teams", [])
        if isinstance(teams_raw, dict):
            teams_raw = list(teams_raw.keys())
        elif isinstance(teams_raw, str):
            teams_raw = [teams_raw]
        teams: list[str] = []
        if teams_raw not in (None, ""):
            if not isinstance(teams_raw, list):
                errors.append(f"orgs.{oid}.teams 必须是列表或可省略")
                teams_raw = []
            for team in teams_raw:
                tid = str(team).strip()
                if not tid:
                    errors.append(f"orgs.{oid}.teams 含空 team id")
                    continue
                if tid in teams:
                    errors.append(f"orgs.{oid}.teams 重复：{tid}")
                    continue
                teams.append(tid)
        orgs[oid] = {"name": str(body.get("name") or oid),
                     "teams": teams}
    return orgs


def _norm_defaults(raw_defaults, orgs: dict, positions: dict,
                   roles: dict, errors: list[str]) -> dict:
    raw = raw_defaults if isinstance(raw_defaults, dict) else {}
    if raw_defaults not in (None, "") and not isinstance(raw_defaults, dict):
        errors.append("defaults 必须是映射")
    # defaults.org：缺省取 default 或第一个 org
    default_org = raw.get("org") or (
        DEFAULT_ORG if DEFAULT_ORG in orgs else
        (next(iter(orgs)) if orgs else DEFAULT_ORG))
    default_org = str(default_org).strip()
    if orgs and default_org not in orgs:
        errors.append(f"defaults.org={default_org!r} 不在 orgs 中")
    teams = orgs.get(default_org, {}).get("teams", []) if orgs else []
    raw_team = raw.get("team")
    if raw_team in (None, ""):
        if teams:
            default_team = (DEFAULT_TEAM if DEFAULT_TEAM in teams
                            else teams[0])
        else:
            default_team = DEFAULT_TEAM
    else:
        default_team = str(raw_team).strip()
        if teams and default_team not in teams:
            errors.append(
                f"defaults.team={default_team!r} 不在 {default_org} 的 teams 中")
    default_position = str(raw.get("position") or DEFAULT_POSITION).strip()
    if positions and default_position not in positions:
        errors.append(
            f"defaults.position={default_position!r} 不在 positions 中")
    derived_role = positions.get(default_position, {}).get(
        "role", DEFAULT_ROLE)
    default_role = str(raw.get("role") or derived_role).strip()
    if roles and default_role not in roles:
        errors.append(f"defaults.role={default_role!r} 不在 roles 中")
    return {"org": default_org, "team": default_team,
            "position": default_position, "role": default_role}


def _norm_members(raw_members, orgs: dict, positions: dict, roles: dict,
                  defaults: dict, errors: list[str]) -> list[dict]:
    if raw_members in (None, ""):
        return []
    if not isinstance(raw_members, list):
        errors.append("members 必须是列表（可省略）")
        return []
    members: list[dict] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_members):
        if isinstance(item, str):
            item = {"id": item}
        if not isinstance(item, dict):
            errors.append(f"members[{idx}] 必须是映射或 id 字符串")
            continue
        mid = str(item.get("id") or item.get("name") or "").strip()
        if not mid:
            errors.append(f"members[{idx}].id 不能为空")
            continue
        if mid in seen:
            errors.append(f"members 重复 id：{mid}")
            continue
        seen.add(mid)
        # org 必填（可由 defaults.org 兜底）；team 可选；position 可扁平省略
        org = str(item.get("org") or defaults["org"]).strip()
        if org not in orgs:
            errors.append(f"members[{mid}].org={org!r} 不在 orgs 中")
        team = str(item.get("team") or "").strip()
        teams = orgs.get(org, {}).get("teams", []) if org in orgs else []
        if team and teams and team not in teams:
            errors.append(f"members[{mid}].team={team!r} 不在 {org} 的 teams 中")
        position = str(item.get("position") or defaults["position"]).strip()
        if position not in positions:
            errors.append(
                f"members[{mid}].position={position!r} 不在 positions 中")
        role = str(item.get("role")
                   or positions.get(position, {}).get("role")
                   or defaults["role"]).strip()
        if role not in roles:
            errors.append(f"members[{mid}].role={role!r} 不在 roles 中")
        members.append({"id": mid, "org": org, "team": team,
                        "position": position, "role": role})
    return members


def validate_org_config(raw: dict) -> tuple[bool, list[str], dict]:
    """校验并归一化组织配置；返回 (ok, errors, model)。

    合法配置（最小只需 orgs 一段）→ ok=True；任何 schema 错误 → ok=False，
    model 仍带归一化结果（调用方 `load_org_config` 会回退默认组织）。
    """
    errors: list[str] = []
    if not isinstance(raw, dict) or not raw:
        return False, ["空配置（缺少 orgs）"], {}
    if "version" in raw:
        try:
            version = int(raw.get("version"))
        except (TypeError, ValueError):
            version = None
        if version != 1:
            errors.append(f"version 仅支持 1，得到 {raw.get('version')!r}")
    else:
        version = 1
    orgs = _norm_orgs(raw.get("orgs"), errors)
    roles = _norm_roles(raw.get("roles"), errors)
    positions = _norm_positions(raw.get("positions"), roles, errors)
    if positions and DEFAULT_POSITION not in positions:
        # 允许自定义岗位集，但 defaults.position 必须能在其中解析
        pass
    defaults = _norm_defaults(raw.get("defaults"), orgs, positions, roles,
                              errors)
    members = _norm_members(raw.get("members"), orgs, positions, roles,
                            defaults, errors)
    gray = raw.get("gray") if isinstance(raw.get("gray"), dict) else {}
    migration = raw.get("migration") \
        if isinstance(raw.get("migration"), dict) else {}
    model = {
        "version": version or 1,
        "orgs": orgs,
        "positions": positions,
        "roles": roles,
        "members": members,
        "defaults": defaults,
        "gray": gray,
        "migration": migration,
    }
    ok = not errors and bool(orgs)
    return ok, errors, model


def default_org_model(source: str = "", errors: list[str] | None = None) -> dict:
    """坏/空配置兜底：内置默认组织（default）最小可用模型。"""
    return {
        "version": 1,
        "orgs": {DEFAULT_ORG: {"name": "默认组织",
                               "teams": [DEFAULT_TEAM]}},
        "positions": copy.deepcopy(BUILTIN_POSITIONS),
        "roles": copy.deepcopy(BUILTIN_ROLES),
        "members": [],
        "defaults": {"org": DEFAULT_ORG, "team": DEFAULT_TEAM,
                     "position": DEFAULT_POSITION, "role": DEFAULT_ROLE},
        "gray": {"org_v2_enabled": False, "env": "ORG_V2_ENABLED"},
        "migration": {
            "strategy": "backfill_default_owner_preserved",
            "legacy_org": DEFAULT_ORG, "legacy_team": DEFAULT_TEAM,
            "idempotent": True,
        },
        "valid": False,
        "errors": list(errors or []),
        "fallback": True,
        "source": source,
        "loaded_at": _now_iso(),
    }


# ---------------------------------------------------------------------------
# 加载 + 热加载（文件签名变化即重载，无需重启进程）
# ---------------------------------------------------------------------------

_CACHE: dict[str, dict] = {}


def _file_signature(path: Path, text: str) -> tuple:
    try:
        st = path.stat()
    except OSError:
        return (None, None, None)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return (st.st_mtime_ns, st.st_size, digest)


def load_org_config(path: str | Path | None = None, *,
                    root: str | Path | None = None,
                    force: bool = False) -> dict:
    """加载 config/org.yaml（热加载）：文件未变走缓存，变了立即重载。

    - 合法配置 → valid=True / fallback=False；
    - 空配置/坏配置/缺失文件 → 回退默认组织（valid=False, fallback=True,
      errors 非空），绝不抛异常。
    """
    cfg_path = Path(path) if path is not None \
        else paths_mod.default_org_config_path(root)
    cache_key = str(cfg_path.resolve()) if cfg_path.exists() \
        else str(cfg_path)
    try:
        text = cfg_path.read_text(encoding="utf-8-sig")
    except OSError:
        model = default_org_model(source=str(cfg_path),
                                  errors=["配置文件不存在或不可读"])
        return copy.deepcopy(model)
    sig = _file_signature(cfg_path, text)
    cached = _CACHE.get(cache_key)
    if cached is not None and not force and cached.get("_sig") == sig:
        return copy.deepcopy(cached["model"])
    try:
        raw = paths_mod.parse_simple_yaml(text)
    except Exception as exc:  # noqa: BLE001 - 坏 YAML 回退默认
        raw = None
        parse_error = f"YAML 解析失败：{type(exc).__name__}: {exc}"
    else:
        parse_error = ""
    if parse_error:
        model = default_org_model(source=str(cfg_path),
                                  errors=[parse_error])
    else:
        ok, errors, norm = validate_org_config(raw)
        if ok:
            model = dict(norm)
            model.update({"valid": True, "errors": [], "fallback": False,
                          "source": str(cfg_path), "loaded_at": _now_iso()})
        else:
            model = default_org_model(source=str(cfg_path), errors=errors)
    _CACHE[cache_key] = {"_sig": sig, "model": model}
    return copy.deepcopy(model)


def clear_cache() -> None:
    _CACHE.clear()


def reload_org_config(path: str | Path | None = None, *,
                      root: str | Path | None = None) -> dict:
    """强制重载配置（等价于热加载命中变化，测试/CLI 可显式调用）。"""
    return load_org_config(path, root=root, force=True)


# ---------------------------------------------------------------------------
# 查询 helper
# ---------------------------------------------------------------------------

def get_org_config(model: dict | None = None) -> dict:
    return model if model is not None else load_org_config()


def find_member(actor_id: str, model: dict | None = None) -> dict | None:
    m = get_org_config(model)
    aid = str(actor_id or "").strip()
    for member in m.get("members", []):
        if member.get("id") == aid:
            return member
    return None


def position_info(position: str, model: dict | None = None) -> dict:
    m = get_org_config(model)
    pid = str(position or m["defaults"]["position"]).strip()
    return dict(m.get("positions", {}).get(pid, {}))


def role_permissions(role: str, model: dict | None = None) -> list[str]:
    m = get_org_config(model)
    rid = str(role or m["defaults"]["role"]).strip()
    return list(m.get("roles", {}).get(rid, {}).get("permissions", []))


def is_flat_position(position: str, model: dict | None = None) -> bool:
    return bool(position_info(position, model).get("flat", False))


# ---------------------------------------------------------------------------
# 旧 owner → 默认 org/team/position/role 映射
# ---------------------------------------------------------------------------

def map_legacy_owner(owner: str, model: dict | None = None) -> dict:
    """把旧记录的 owner 字段映射到组织/岗位/角色模型（不修改 owner 原值）。

    已登记成员（members 命中）→ 按成员配置映射；未登记/空 owner →
    默认组织 + 默认扁平岗位（defaults.org / defaults.team /
    defaults.position / defaults.role）。返回值含 ``mapped`` 标记来源。
    """
    m = get_org_config(model)
    meta = m.get("defaults", {})
    clean_owner = str(owner or "").strip()
    member = find_member(clean_owner, m) if clean_owner else None
    if member is not None:
        return {
            "owner": clean_owner,
            "org": member.get("org") or meta.get("org", DEFAULT_ORG),
            "team": member.get("team") or "",
            "position": member.get("position") or meta.get(
                "position", DEFAULT_POSITION),
            "role": member.get("role") or meta.get("role", DEFAULT_ROLE),
            "mapped": True,
        }
    return {
        "owner": clean_owner,
        "org": meta.get("org", DEFAULT_ORG),
        "team": meta.get("team", DEFAULT_TEAM),
        "position": meta.get("position", DEFAULT_POSITION),
        "role": meta.get("role", DEFAULT_ROLE),
        "mapped": False,
    }


def map_legacy_record(record: dict, model: dict | None = None) -> dict:
    """给旧记录 dict 补 org/team/position/role（已有值优先，不动其他字段）。"""
    m = get_org_config(model)
    out = dict(record or {})
    owner = out.get("owner") or out.get("actor") or ""
    mapped = map_legacy_owner(str(owner), m)
    if not out.get("org"):
        out["org"] = mapped["org"]
    if not out.get("team"):
        out["team"] = mapped["team"]
    if not out.get("position"):
        out["position"] = mapped["position"]
    if not out.get("role"):
        out["role"] = mapped["role"]
    if "owner" not in out and str(owner).strip():
        out["owner"] = str(owner).strip()
    return out


_MAPPING_KEYS = ("org", "team", "position", "role")


def _update_md_fields(path: Path, fields: dict) -> tuple[bool, list[str]]:
    """行级给 frontmatter 补缺失字段（保留既有行与正文逐字节不动）。"""
    text = path.read_text(encoding="utf-8")
    meta, _ = paths_mod._parse_md_simple(text)
    missing = {k: v for k, v in fields.items() if not meta.get(k)}
    if not missing:
        return False, []
    new_text, added = paths_mod._insert_fm_fields(text, missing)
    path.write_text(new_text, encoding="utf-8")
    return True, added


def update_record_fields(path: str | Path, updates: dict) -> dict:
    """行级读写 frontmatter 字段：只改 updates 里的键，其余行与正文逐字节保留。

    用于映射后「逐字段可读写」验证：写回后 fields/body 语义 diff 为空。
    """
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise OrgConfigError(f"记录缺少 frontmatter：{path}")
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        raise OrgConfigError(f"记录 frontmatter 未闭合：{path}")
    body = "".join(lines[end + 1:])
    header = lines[1:end]
    remaining = dict(updates)
    new_header = []
    for raw in header:
        line = raw.rstrip("\r\n")
        key = line.partition(":")[0].strip() if ":" in line else ""
        if key in remaining:
            value = remaining.pop(key)
            if isinstance(value, bool):
                value = "true" if value else "false"
            new_header.append(f"{key}: {value}\n")
        else:
            new_header.append(raw if raw.endswith("\n") else raw + "\n")
    for key, value in remaining.items():
        if isinstance(value, bool):
            value = "true" if value else "false"
        new_header.append(f"{key}: {value}\n")
    path.write_text("---\n" + "".join(new_header) + "---\n" + body,
                    encoding="utf-8")
    return paths_mod.snapshot_record("md", path)


def apply_legacy_owner_mapping(target, model: dict | None = None,
                               *, dry_run: bool = False,
                               log_file: str | Path | None = None) -> dict:
    """把旧 owner 字段映射写进 goals/drafts 记录（补 org/team/position/role）。

    target 可以是数据根目录（含 goals/ drafts/）或单个 .md 文件 / 文件列表。
    只补缺失字段，title/body/status/owner/result 等既有字段逐字节保留；
    迁移式幂等（第二次 changed=0）；返回逐记录字段 diff（必须为空）。
    """
    m = get_org_config(model)
    root = Path(target)
    files: list[Path] = []
    if root.is_dir():
        for sub in ("goals", "drafts"):
            d = root / sub
            if d.exists():
                files.extend(sorted(p for p in d.glob("*.md") if p.is_file()))
    elif root.is_file():
        files = [root]
    else:
        return {"ok": False, "changed": 0, "unchanged": 0,
                "records": [], "diffs": [],
                "errors": [f"路径不存在：{root}"]}
    report = {"ok": True, "dry_run": bool(dry_run), "changed": 0,
              "unchanged": 0, "records": [], "diffs": [], "errors": []}
    for path in files:
        before = paths_mod.snapshot_record("md", path)
        meta = before.get("meta", {})
        owner = str(meta.get("owner") or meta.get("actor") or "")
        mapped = map_legacy_owner(owner, m)
        fields = {k: mapped[k] for k in _MAPPING_KEYS if not meta.get(k)}
        if not fields:
            report["unchanged"] += 1
            continue
        if dry_run:
            after_meta = dict(meta)
            after_meta.update(fields)
            after = {"meta": after_meta, "body": before.get("body", "")}
            changed = True
            added = list(fields)
        else:
            changed, added = _update_md_fields(path, fields)
            after = paths_mod.snapshot_record("md", path) if changed else before
        if changed:
            report["changed"] += 1
            report["records"].append(
                {"path": str(path), "owner": owner, "fields": added,
                 "org": mapped["org"], "team": mapped["team"],
                 "position": mapped["position"], "role": mapped["role"]})
            for diff in paths_mod.diff_snapshots(
                    before, after,
                    ignore_keys=("org", "team", "position", "role")):
                report["diffs"].append({"path": str(path), "diff": diff})
        else:
            report["unchanged"] += 1
    report["ok"] = not report["diffs"] and not report["errors"]
    if log_file is not None and not dry_run:
        try:
            from . import log as log_mod
            log_mod.audit(log_file, "org.owner_mapping", ok=report["ok"],
                          changed=report["changed"],
                          unchanged=report["unchanged"])
        except Exception:  # noqa: BLE001
            pass
    return report


def export_model_summary(model: dict | None = None) -> dict:
    """配置摘要（供测试/看板展示，不含任何密钥值）。"""
    m = get_org_config(model)
    return {
        "valid": m.get("valid", False),
        "fallback": m.get("fallback", False),
        "errors": list(m.get("errors", [])),
        "orgs": sorted(m.get("orgs", {}).keys()),
        "positions": sorted(m.get("positions", {}).keys()),
        "roles": {k: list(v.get("permissions", []))
                  for k, v in m.get("roles", {}).items()},
        "members": [x.get("id") for x in m.get("members", [])],
        "defaults": dict(m.get("defaults", {})),
        "source": m.get("source", ""),
        "loaded_at": m.get("loaded_at", ""),
    }


def dump_model_json(model: dict | None = None) -> str:
    return json.dumps(export_model_summary(model), ensure_ascii=False,
                      indent=2)


if __name__ == "__main__":  # pragma: no cover - 手工查看配置摘要
    print(dump_model_json())