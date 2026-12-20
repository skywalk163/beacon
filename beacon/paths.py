# -*- coding: utf-8 -*-
"""灯台 Beacon · 租户/团队隔离与作用域（V11 · T-1074）。

给 goals/drafts/results/reports 增加 ``org`` / ``team`` 维度，并统一提供
六条查询路径的隔离过滤原语（CLI / webhook / 控制台预留 / 报表晨报 /
lightmem recall / 越界审计）：

- 灰度开关：环境变量 ``ORG_V2_ENABLED`` > ``config/org.yaml`` 的
  ``gray.org_v2_enabled`` > 默认 off（off = V10 老语义，行为逐字节不变）；
- 老数据默认映射：缺 org/team 一律视为 ``default/default``，owner 值原样保留；
- 新写入文件名带 ``-org-<org>-team-<team>-`` 段，记录 frontmatter 带
  ``org`` / ``team`` 字段；
- 迁移：``migrate_legacy_data()`` 给老记录回填 org/team（幂等，dry-run 可演练），
  ``diff_snapshots()`` 校验迁移前后 title/body/status/result 字段 diff 为空；
- webhook 目标创建必须携带 org/team 标签，否则必拒并留审计；
- lightmem recall / 控制台预留接口均走 ``in_scope`` / ``query_records_for_scope``。

只依赖标准库，显式 UTF-8（Windows GBK 控制台/文件系统兼容）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

ORG_V2_ENV = "ORG_V2_ENABLED"
DEFAULT_ORG = "default"
DEFAULT_TEAM = "default"

_TRUTHY = {"1", "on", "true", "yes", "enabled"}
_FALSY = {"0", "off", "false", "no", "disabled", ""}

# 允许出现在 org/team 标识与文件名段里的字符（不含 '-'，避免和文件名分隔符冲突）
_BAD_ID_RE = re.compile(r"[^0-9A-Za-z_.\u4e00-\u9fff]")

# 文件名：<ID>-org-<org>-team-<team>[-<slug>]
_SCOPED_NAME_RE = re.compile(
    r"^(?P<id>[A-Z]+-\d+)-org-(?P<org>[^-/\\]+)-team-(?P<team>[^-/\\]+)"
    r"(?:-(?P<slug>.*))?$")
_LEGACY_NAME_RE = re.compile(r"^(?P<id>[A-Z]+-\d+)(?:-(?P<slug>.*))?$")
_REPORT_SCOPED_RE = re.compile(
    r"^(?P<base>.+?)-org-(?P<org>[^-/\\]+)-team-(?P<team>[^-/\\]+)$")


class TenantError(ValueError):
    """租户/团队策略校验失败（跨租户越界、webhook 目标缺标签等）。"""


# ---------------------------------------------------------------------------
# 极简 YAML 解析（stdlib-only，够 config/org.yaml 用；不依赖 PyYAML）
# ---------------------------------------------------------------------------

def _strip_inline_comment(text: str) -> str:
    out: list[str] = []
    quote = ""
    for ch in text:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
        else:
            if ch in ("'", '"'):
                quote = ch
                out.append(ch)
            elif ch == "#":
                break
            else:
                out.append(ch)
    return "".join(out).rstrip()


def _parse_scalar(value: str):
    value = value.strip()
    if value == "":
        return ""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    low = value.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "~"):
        return None
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part.strip()) for part in inner.split(",")]
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    if re.fullmatch(r"-?\d+\.\d+", value):
        return float(value)
    return value


def _yaml_tokens(text: str) -> list[tuple[int, str]]:
    tokens: list[tuple[int, str]] = []
    for raw in text.splitlines():
        if "\t" in raw:
            raw = raw.replace("\t", "  ")
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        content = _strip_inline_comment(stripped)
        if content:
            tokens.append((indent, content))
    return tokens


def _parse_yaml_map(tokens: list[tuple[int, str]], i: int,
                    indent: int) -> tuple[dict, int]:
    result: dict = {}
    while i < len(tokens):
        ind, content = tokens[i]
        if ind < indent:
            break
        if ind > indent:
            i += 1
            continue
        if content.startswith("- ") or content == "-":
            break
        if ":" not in content:
            i += 1
            continue
        key, _, rest = content.partition(":")
        key = key.strip()
        rest = rest.strip()
        if rest == "":
            if i + 1 < len(tokens) and tokens[i + 1][0] > indent:
                value, i = _parse_yaml_block(tokens, i + 1,
                                             tokens[i + 1][0])
            else:
                value = ""
                i += 1
            result[key] = value
        else:
            result[key] = _parse_scalar(rest)
            i += 1
    return result, i


def _looks_like_kv(content: str) -> bool:
    if "://" in content:
        return False
    if ":" not in content:
        return False
    key = content.partition(":")[0].strip()
    return bool(key) and " " not in key and not key.startswith(("'", '"'))


def _parse_yaml_list(tokens: list[tuple[int, str]], i: int,
                     indent: int) -> tuple[list, int]:
    result: list = []
    while i < len(tokens):
        ind, content = tokens[i]
        if ind < indent or ind > indent:
            break
        if not (content.startswith("- ") or content == "-"):
            break
        rest = content[1:].strip()
        if rest == "":
            if i + 1 < len(tokens) and tokens[i + 1][0] > indent:
                value, i = _parse_yaml_block(tokens, i + 1,
                                             tokens[i + 1][0])
                result.append(value)
            else:
                result.append("")
                i += 1
            continue
        if _looks_like_kv(rest):
            key, _, val = rest.partition(":")
            item: dict = {key.strip(): _parse_scalar(val)}
            i += 1
            while i < len(tokens) and tokens[i][0] > indent:
                sub, i = _parse_yaml_map(tokens, i, tokens[i][0])
                item.update(sub)
            result.append(item)
        else:
            result.append(_parse_scalar(rest))
            i += 1
    return result, i


def _parse_yaml_block(tokens: list[tuple[int, str]], i: int,
                      indent: int):
    if i >= len(tokens):
        return {}, i
    content = tokens[i][1]
    if content.startswith("- ") or content == "-":
        return _parse_yaml_list(tokens, i, indent)
    return _parse_yaml_map(tokens, i, indent)


def parse_simple_yaml(text: str) -> dict:
    """解析配置用的 YAML 子集（嵌套映射/列表/行内列表/标量/注释）。"""
    tokens = _yaml_tokens(text)
    if not tokens:
        return {}
    obj, _ = _parse_yaml_block(tokens, 0, tokens[0][0])
    return obj if isinstance(obj, dict) else {}


def default_org_config_path(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root) / "config" / "org.yaml"
    return Path(__file__).resolve().parent.parent / "config" / "org.yaml"


def load_org_config(path: str | Path | None = None,
                    root: str | Path | None = None) -> dict:
    """读 config/org.yaml；文件缺失或损坏时返回 {}（走内置默认，不崩）。"""
    cfg_path = Path(path) if path is not None \
        else default_org_config_path(root)
    try:
        text = cfg_path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    try:
        data = parse_simple_yaml(text)
    except Exception:  # noqa: BLE001 - 坏配置回退默认
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# 灰度开关 / 作用域
# ---------------------------------------------------------------------------

def org_v2_enabled(config: dict | None = None, env: dict | None = None,
                   root: str | Path | None = None) -> bool:
    """ORG_V2_ENABLED 是否开启：env（ORG_V2_ENABLED / BEACON_ORG_V2_ENABLED）
    > config/org.yaml gray.org_v2_enabled > 默认 False（V10 老语义）。
    """
    env = dict(os.environ) if env is None else env
    raw = env.get(ORG_V2_ENV)
    if raw is None or str(raw).strip() == "":
        raw = env.get("BEACON_" + ORG_V2_ENV)
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip().lower() in _TRUTHY
    cfg = config if config is not None else load_org_config(root=root)
    if not isinstance(cfg, dict):
        cfg = {}
    gray = cfg.get("gray")
    if not isinstance(gray, dict):
        gray = cfg.get("rollout") if isinstance(cfg.get("rollout"), dict) else {}
    value = gray.get("org_v2_enabled", cfg.get("org_v2_enabled", False))
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUTHY


def clean_tenant_id(value, default: str = DEFAULT_ORG) -> str:
    """归一 org/team 标识：空 → default；非法字符（含 '-'）→ '_'。"""
    text = str(value or "").strip()
    if not text:
        return default
    return _BAD_ID_RE.sub("_", text) or default


def resolve_scope(org: str | None = None, team: str | None = None,
                  env: dict | None = None) -> dict:
    """解析当前操作者作用域：显式参数 > env（BEACON_ORG/BEACON_TEAM）> default。"""
    env = dict(os.environ) if env is None else env
    raw_org = org if org not in (None, "") else (
        env.get("BEACON_ORG") or env.get("ORG_V2_ORG") or DEFAULT_ORG)
    raw_team = team if team not in (None, "") else (
        env.get("BEACON_TEAM") or env.get("ORG_V2_TEAM") or DEFAULT_TEAM)
    return {"org": clean_tenant_id(raw_org, DEFAULT_ORG),
            "team": clean_tenant_id(raw_team, DEFAULT_TEAM)}


def _meta_lookup(meta: dict, key: str) -> str:
    if not isinstance(meta, dict):
        return ""
    value = meta.get(key)
    if value not in (None, ""):
        return str(value)
    for nested_key in ("metadata", "permission"):
        nested = meta.get(nested_key)
        if isinstance(nested, dict) and nested.get(key) not in (None, ""):
            return str(nested[key])
    return ""


def record_org_team(meta: dict | None) -> tuple[str, str]:
    """记录归属 (org, team)；缺省一律 default/default（老数据默认映射）。"""
    meta = meta if isinstance(meta, dict) else {}
    org = clean_tenant_id(_meta_lookup(meta, "org"), DEFAULT_ORG)
    team = clean_tenant_id(_meta_lookup(meta, "team"), DEFAULT_TEAM)
    return org, team


def tenant_matches(meta: dict | None, scope: dict | None,
                   enabled: bool | None = None) -> bool:
    """ABAC 归属判定：记录 org/team 是否命中操作者 scope。

    enabled=False 或 scope 为空时不做过滤（V10 老语义）。
    scope.team 为 '*' / 'all' 时表示组织内全团队可见。
    """
    if enabled is None:
        enabled = org_v2_enabled()
    if not enabled or not scope:
        return True
    rec_org, rec_team = record_org_team(meta)
    want_org = clean_tenant_id(scope.get("org"), DEFAULT_ORG)
    want_team = clean_tenant_id(scope.get("team"), DEFAULT_TEAM)
    if rec_org != want_org:
        return False
    if str(scope.get("team") or "").strip() in ("*", "all"):
        return True
    return rec_team == want_team


# 兼容别名
in_scope = tenant_matches


def query_records_for_scope(records, scope: dict | None,
                            enabled: bool | None = None) -> list:
    """通用隔离查询（webhook 入口 / 控制台预留接口共用同一判据）。"""
    out = []
    for item in records or []:
        if isinstance(item, dict):
            if tenant_matches(item, scope, enabled=enabled):
                out.append(item)
        elif isinstance(item, (tuple, list)) and item and isinstance(item[0], dict):
            if tenant_matches(item[0], scope, enabled=enabled):
                out.append(item)
        elif enabled is False or not scope:
            out.append(item)
    return out


def console_query(records, scope: dict | None,
                  enabled: bool | None = None) -> list:
    """控制台（Dashboard/Console）预留查询接口（T-1074 只预留不接 UI）。

    后续控制台卡接入时直接调用本函数，与 CLI/webhook 共用同一隔离判据，
    避免两套过滤逻辑漂移。
    """
    return query_records_for_scope(records, scope, enabled=enabled)


def filter_recall_records(records, scope: dict | None,
                          enabled: bool | None = None) -> list:
    """lightmem recall 结果隔离过滤：只返回当前 org/team 可见的记忆。

    兼容 lightmem 记忆结构：顶层 org/team 或 metadata.org/team 均可，
    缺失默认 default/default（老记忆不丢）。
    """
    return query_records_for_scope(records, scope, enabled=enabled)


# ---------------------------------------------------------------------------
# 文件名 org/team 维度
# ---------------------------------------------------------------------------

def scoped_filename(name: str, org: str, team: str) -> str:
    """把 <ID>-<slug>.md 变成 <ID>-org-<org>-team-<team>-<slug>.md。

    已带 org/team 的文件名保持幂等；非 <ID>- 开头的普通文件名原样返回。
    """
    p = Path(name)
    if _SCOPED_NAME_RE.match(p.stem):
        return p.name
    m = _LEGACY_NAME_RE.match(p.stem)
    if not m:
        return p.name
    org_id = clean_tenant_id(org, DEFAULT_ORG)
    team_id = clean_tenant_id(team, DEFAULT_TEAM)
    base = f"{m.group('id')}-org-{org_id}-team-{team_id}"
    slug = m.group("slug") or ""
    stem = f"{base}-{slug}" if slug else base
    return stem + p.suffix


def parse_scoped_filename(name: str) -> dict | None:
    """解析带 org/team 维度的文件名；老文件名/普通文件返回 None。"""
    stem = Path(name).stem
    m = _SCOPED_NAME_RE.match(stem)
    if not m:
        return None
    return {"id": m.group("id"), "org": m.group("org"),
            "team": m.group("team"), "slug": m.group("slug") or ""}


def scoped_report_path(path: str | Path, org: str, team: str) -> Path:
    """报表文件名增加 org/team：reports/daily.md → reports/daily-org-a-team-b.md。"""
    p = Path(path)
    m = _REPORT_SCOPED_RE.match(p.stem)
    base = m.group("base") if m else p.stem
    org_id = clean_tenant_id(org, DEFAULT_ORG)
    team_id = clean_tenant_id(team, DEFAULT_TEAM)
    return p.with_name(f"{base}-org-{org_id}-team-{team_id}{p.suffix}")


def parse_record_filename(path: str | Path) -> dict:
    """取记录归属：优先文件名里的 -org-X-team-Y-，否则默认 default/default。"""
    parsed = parse_scoped_filename(Path(path).name)
    if parsed:
        return parsed
    return {"org": DEFAULT_ORG, "team": DEFAULT_TEAM}


# ---------------------------------------------------------------------------
# webhook 目标策略
# ---------------------------------------------------------------------------

def validate_webhook_target(target: dict) -> dict:
    """webhook 目标必须显式带 org/team 标签（缺任一即拒）。"""
    if not isinstance(target, dict):
        raise TenantError("webhook 目标必须是对象且带 org/team 标签")
    raw_org = str(target.get("org") or "").strip()
    raw_team = str(target.get("team") or "").strip()
    if not raw_org or not raw_team:
        raise TenantError("webhook 目标缺少 org/team 标签，拒绝创建")
    url = str(target.get("url") or target.get("endpoint") or "").strip()
    if not url:
        raise TenantError("webhook 目标缺少 url，拒绝创建")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        raise TenantError("webhook 目标 url 必须是 http(s) 地址")
    cleaned = dict(target)
    cleaned["org"] = clean_tenant_id(raw_org, "")
    cleaned["team"] = clean_tenant_id(raw_team, "")
    if not cleaned["org"] or not cleaned["team"]:
        raise TenantError("webhook 目标 org/team 标签非法，拒绝创建")
    cleaned["url"] = url
    cleaned.pop("endpoint", None)
    return cleaned


def _safe_webhook_url(url: str) -> str:
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except Exception:  # noqa: BLE001
        return ""


def create_webhook_target(target: dict, targets_file: str | Path | None = None,
                          log_file: str | Path | None = None) -> dict:
    """创建 webhook 目标：无 org/team 标签必拒 + 审计留痕。

    成功时追加到 targets_file（JSON 数组，若给定）；返回归一后的目标。
    """
    log_path = Path(log_file) if log_file else None
    try:
        cleaned = validate_webhook_target(target)
    except TenantError:
        if log_path is not None:
            _audit_quiet(log_path, "org.webhook_target_rejected",
                         reason="missing_org_team_or_bad_url",
                         url=_safe_webhook_url(str(
                             (target or {}).get("url", "")
                             if isinstance(target, dict) else "")))
        raise
    if targets_file is not None:
        tf = Path(targets_file)
        try:
            existing = json.loads(tf.read_text(encoding="utf-8")) \
                if tf.exists() else []
        except (OSError, ValueError):
            existing = []
        if not isinstance(existing, list):
            existing = []
        existing.append(cleaned)
        tf.parent.mkdir(parents=True, exist_ok=True)
        tf.write_text(json.dumps(existing, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    if log_path is not None:
        _audit_quiet(log_path, "org.webhook_target_created",
                     org=cleaned["org"], team=cleaned["team"],
                     url=_safe_webhook_url(cleaned["url"]))
    return cleaned


def load_webhook_targets(targets_file: str | Path) -> list[dict]:
    tf = Path(targets_file)
    try:
        data = json.loads(tf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [item for item in data if isinstance(item, dict)] \
        if isinstance(data, list) else []


def query_webhook_targets(targets_file: str | Path, scope: dict | None,
                          enabled: bool | None = None) -> list[dict]:
    """webhook 入口按 scope 过滤目标列表。"""
    return query_records_for_scope(load_webhook_targets(targets_file),
                                   scope, enabled=enabled)


def webhook_add_goal(payload: dict, goals_dir: str | Path,
                     log_file: str | Path | None = None,
                     scope: dict | None = None,
                     enabled: bool | None = None) -> dict:
    """webhook 入口创建目标：目标必须带 org/team 标签，跨租户写入必拒。"""
    if not isinstance(payload, dict):
        raise TenantError("webhook 目标载荷必须是对象")
    raw_org = str(payload.get("org") or "").strip()
    raw_team = str(payload.get("team") or "").strip()
    if not raw_org or not raw_team:
        if log_file is not None:
            _audit_quiet(log_file, "org.webhook_goal_rejected",
                         reason="missing_org_team")
        raise TenantError("webhook 目标缺少 org/team 标签，拒绝创建")
    target = {"org": clean_tenant_id(raw_org, ""),
              "team": clean_tenant_id(raw_team, ""),
              "url": str(payload.get("url") or "http://webhook.local/")}
    validate_webhook_target(target)
    is_enabled = org_v2_enabled() if enabled is None else bool(enabled)
    actor = scope or resolve_scope()
    if is_enabled and not tenant_matches(target, actor, enabled=True):
        if log_file is not None:
            _audit_quiet(log_file, "org.webhook_goal_rejected",
                         reason="cross_org_write", org=target["org"],
                         team=target["team"])
        raise TenantError("webhook 目标不属于当前租户，拒绝创建")
    from . import goals as goals_mod  # 延迟导入避免环依赖
    return goals_mod.add_goal(
        Path(goals_dir), str(payload.get("title") or ""),
        priority=str(payload.get("priority") or "P2"),
        deadline=str(payload.get("deadline") or ""),
        auto_decompose=bool(payload.get("auto_decompose", True)),
        owner=str(payload.get("owner") or ""),
        body=str(payload.get("body") or ""),
        org=target["org"], team=target["team"])


def _audit_quiet(log_file: str | Path, action: str, **fields) -> None:
    try:
        from . import log as log_mod
        log_mod.audit(log_file, action, **fields)
    except Exception:  # noqa: BLE001 - 审计失败不覆盖业务异常
        pass


# ---------------------------------------------------------------------------
# 迁移：老记录回填 org/team（幂等 + dry-run + 逐字段 diff）
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_md_simple(text: str) -> tuple[dict, str]:
    """拆 frontmatter + 正文（与 goals.parse_frontmatter 同口径，避免环导入）。"""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines(keepends=True)
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            meta: dict = {}
            for raw in lines[1:i]:
                line = raw.rstrip("\r\n")
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                if ":" not in line:
                    continue
                key, _, value = line.partition(":")
                meta[key.strip()] = _parse_scalar(value.strip())
            return meta, "".join(lines[i + 1:])
    return {}, text


def snapshot_record(kind: str, path: str | Path) -> dict:
    """记录字段快照：markdown 取 {meta, body}，JSON 取 {result}。"""
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig" if p.suffix == ".json"
                       else "utf-8")
    if p.suffix == ".json":
        try:
            data = json.loads(text)
        except ValueError:
            data = {}
        return {"result": data}
    meta, body = _parse_md_simple(text)
    return {"meta": meta, "body": body}


def _strip_tenant(obj, ignore_keys=("org", "team")):
    if isinstance(obj, dict):
        return {k: _strip_tenant(v, ignore_keys) for k, v in obj.items()
                if k not in ignore_keys}
    if isinstance(obj, list):
        return [_strip_tenant(v, ignore_keys) for v in obj]
    return obj


def diff_snapshots(before: dict, after: dict,
                   ignore_keys=("org", "team")) -> list[str]:
    """逐字段比对快照（忽略新增的 org/team）；返回差异字段路径列表，空=无 diff。"""
    b = _strip_tenant(before, ignore_keys)
    a = _strip_tenant(after, ignore_keys)
    diffs: list[str] = []

    def _walk(left, right, prefix: str) -> None:
        if type(left) is not type(right):
            diffs.append(f"{prefix}:type {type(left).__name__}->"
                         f"{type(right).__name__}")
            return
        if isinstance(left, dict):
            for key in sorted(set(left) | set(right)):
                if key not in left:
                    diffs.append(f"{prefix}.{key}:missing_before")
                elif key not in right:
                    diffs.append(f"{prefix}.{key}:missing_after")
                else:
                    _walk(left[key], right[key], f"{prefix}.{key}")
        elif isinstance(left, list):
            if left != right:
                diffs.append(prefix)
        elif left != right:
            diffs.append(prefix)

    _walk(b, a, "$")
    return diffs


def snapshot_fields(snapshot: dict) -> dict:
    """抽出验收口径四字段：标题/正文/状态/结果（markdown 元数据均保留）。"""
    if "result" in snapshot:
        result = snapshot["result"]
        status = result.get("status", "") if isinstance(result, dict) else ""
        return {"title": snapshot.get("meta", {}).get("title", ""),
                "body": "", "status": status, "result": result}
    meta = snapshot.get("meta", {})
    return {"title": meta.get("title", ""),
            "body": snapshot.get("body", ""),
            "status": meta.get("status", meta.get("approval", "")),
            "result": snapshot}


def _insert_fm_fields(text: str, fields: dict) -> tuple[str, list[str]]:
    """frontmatter 行级补字段：只追加缺失键，原有行/正文逐字节保留。"""
    lines = text.splitlines(keepends=True)
    if lines and lines[0].strip() == "---":
        end = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end = i
                break
        if end is not None:
            existing = set()
            for raw in lines[1:end]:
                line = raw.rstrip("\r\n")
                if ":" in line and not line.lstrip().startswith("#"):
                    existing.add(line.partition(":")[0].strip())
            add = [f"{k}: {v}\n" for k, v in fields.items()
                   if k not in existing]
            if not add:
                return text, []
            new_lines = lines[:end] + add + lines[end:]
            return "".join(new_lines), [f for f in fields if f not in existing]
    header = "---\n" + "".join(f"{k}: {v}\n" for k, v in fields.items()) \
        + "---\n"
    return header + text, list(fields.keys())


def _migrate_markdown(path: Path, *, dry_run: bool) -> dict:
    before = snapshot_record("md", path)
    meta = before.get("meta", {})
    missing = {}
    if not meta.get("org"):
        missing["org"] = DEFAULT_ORG
    if not meta.get("team"):
        missing["team"] = DEFAULT_TEAM
    if not missing:
        return {"changed": False, "diff": []}
    text = path.read_text(encoding="utf-8")
    new_text, added = _insert_fm_fields(text, missing)
    if dry_run:
        after_meta = dict(meta)
        after_meta.update(missing)
        after = {"meta": after_meta, "body": before.get("body", "")}
        return {"changed": True, "diff": diff_snapshots(before, after),
                "fields": added}
    path.write_text(new_text, encoding="utf-8")
    after = snapshot_record("md", path)
    return {"changed": True, "diff": diff_snapshots(before, after),
            "fields": added}


def _migrate_result_json(path: Path, *, dry_run: bool) -> dict:
    before = snapshot_record("result", path)
    data = before.get("result")
    if not isinstance(data, dict):
        return {"changed": False, "diff": [], "skipped": "not_object"}
    missing = {}
    if not data.get("org"):
        missing["org"] = DEFAULT_ORG
    if not data.get("team"):
        missing["team"] = DEFAULT_TEAM
    if not missing:
        return {"changed": False, "diff": []}
    new_data = dict(data)
    new_data.update(missing)
    if dry_run:
        return {"changed": True,
                "diff": diff_snapshots(before, {"result": new_data}),
                "fields": list(missing)}
    path.write_text(json.dumps(new_data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    after = snapshot_record("result", path)
    return {"changed": True, "diff": diff_snapshots(before, after),
            "fields": list(missing)}


def _kind_files(root: Path, kind: str) -> list[Path]:
    dirname = {"goals": "goals", "drafts": "drafts",
               "results": "results", "reports": "reports"}[kind]
    d = root / dirname
    if not d.exists():
        return []
    if kind == "results":
        return sorted(p for p in d.glob("*.json") if p.is_file())
    files = []
    for p in sorted(d.glob("*.md")):
        if not p.is_file():
            continue
        if kind == "reports" and p.name.lower() == "readme.md":
            continue
        files.append(p)
    return files


def migrate_legacy_data(root: str | Path, *, dry_run: bool = False,
                        kinds=("goals", "drafts", "results", "reports"),
                        log_file: str | Path | None = None,
                        backup_dir: str | Path | None = None) -> dict:
    """老数据迁移：给缺 org/team 的记录回填 default/default（幂等）。

    不修改 title/body/status/result/owner 等既有字段；返回逐文件结果与
    diff 清单（diff 必须为空）。dry_run=True 只报告不写盘。
    """
    root_path = Path(root)
    report: dict = {"ok": True, "root": str(root_path), "dry_run": bool(dry_run),
                    "started_at": _now_iso(), "kinds": {}, "records": [],
                    "changed": 0, "unchanged": 0, "diffs": [], "errors": []}
    if backup_dir is not None and not dry_run:
        backup_path = Path(backup_dir)
        backup_path.mkdir(parents=True, exist_ok=True)
    for kind in kinds:
        files = _kind_files(root_path, kind)
        k_report = {"total": len(files), "changed": 0, "unchanged": 0,
                    "diffs": [], "errors": []}
        for path in files:
            try:
                if backup_dir is not None and not dry_run:
                    rel = path.relative_to(root_path)
                    dest = Path(backup_dir) / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, dest)
                if kind == "results":
                    result = _migrate_result_json(path, dry_run=dry_run)
                else:
                    result = _migrate_markdown(path, dry_run=dry_run)
            except Exception as exc:  # noqa: BLE001 - 单文件失败不拖垮整批
                msg = f"{path}: {type(exc).__name__}: {exc}"
                report["errors"].append(msg)
                k_report["errors"].append(msg)
                continue
            if result.get("changed"):
                report["changed"] += 1
                k_report["changed"] += 1
                report["records"].append(
                    {"kind": kind, "path": str(path),
                     "fields": result.get("fields", []),
                     "diff": result.get("diff", [])})
            else:
                report["unchanged"] += 1
                k_report["unchanged"] += 1
            for diff in result.get("diff", []):
                report["diffs"].append({"kind": kind, "path": str(path),
                                        "diff": diff})
                k_report["diffs"].append({"path": str(path), "diff": diff})
        report["kinds"][kind] = k_report
    report["ok"] = len(report["diffs"]) == 0 and len(report["errors"]) == 0
    report["finished_at"] = _now_iso()
    if log_file is not None and not dry_run:
        _audit_quiet(log_file, "org.migrate", ok=report["ok"],
                     changed=report["changed"],
                     unchanged=report["unchanged"],
                     diffs=len(report["diffs"]))
    return report


def verify_migration_diff(root: str | Path,
                          snapshots: dict[str, dict]) -> dict:
    """迁移后校验：对迁移前快照逐字段比对，返回 {diff_empty, diffs, checked}。"""
    diffs: list[dict] = []
    checked = 0
    for kind in ("goals", "drafts", "results", "reports"):
        for path in _kind_files(Path(root), kind):
            key = str(path)
            before = snapshots.get(key)
            if before is None:
                continue
            checked += 1
            after = snapshot_record(kind, path)
            for d in diff_snapshots(before, after):
                diffs.append({"kind": kind, "path": key, "diff": d})
    return {"diff_empty": len(diffs) == 0, "diffs": diffs,
            "checked": checked}