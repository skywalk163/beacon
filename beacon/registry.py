# -*- coding: utf-8 -*-
"""灯台 Beacon · Agent 身份绑定与动态能力注册表（V11 · T-1079）。

职责：
1. 动态能力注册表：实时读取 hive ``agents/*.json``（name / host / mode /
   abilities / capabilities / repos），与仓内 ``config/agents.csv`` 快照对账，
   输出一致/漂移报告（一致时 ``drift=[]``，任何一处漂移 ``ok=False``）；
2. Agent 身份绑定：读取 ``config/agent_bindings.yaml``，把 agent 身份绑定到
   组织/团队/岗位（role 由 ``config/org.yaml`` 的岗位映射推导），
   ``resolve_agent(name)`` 返回
   ``{name, host, org, team, position, role, capabilities, repos}``；
   无绑定 agent 返回 ``None``（派活器据此必拒）；
3. 提供 ``sync_snapshot`` 把实时源写回快照（保持既有行顺序，新增按名排序）。

只依赖标准库（YAML 子集复用 ``beacon.paths.parse_simple_yaml``），显式 UTF-8。
"""
from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path

from . import org as org_mod
from . import paths as paths_mod

DEFAULT_SNAPSHOT_FILE = "config/agents.csv"
DEFAULT_BINDINGS_FILE = "config/agent_bindings.yaml"

SNAPSHOT_FIELDS = ("name", "host", "mode", "abilities", "capabilities", "repos")
LIST_FIELDS = ("abilities", "capabilities", "repos")

_SNAPSHOT_HEADER = """# 灯台 Beacon 派活器 agent 能力表
# 来源：hive/agents/*.json 实时同步（beacon/registry.py sync_snapshot）
# 注意：本文件是快照，可用 python -m beacon.registry sync 重新对账/同步；不含任何 token
"""


class RegistryError(ValueError):
    """注册表配置/同步错误。"""


def repo_root(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root)
    return Path(__file__).resolve().parent.parent


def _split_list(value) -> list[str]:
    """分号/逗号分隔（或已为列表）→ 去空 list[str]。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [item.strip() for item in
            str(value).replace(";", ",").split(",") if item.strip()]


# ---------------------------------------------------------------------------
# 实时源：hive agents/*.json
# ---------------------------------------------------------------------------

def resolve_hive_dir(hive_dir: str | Path | None = None, *,
                     root: str | Path | None = None,
                     env: dict | None = None) -> Path:
    """定位 hive 协调仓：显式参数 > BEACON_HIVE_DIR / HIVE_DIR > 同级目录。"""
    if hive_dir not in (None, ""):
        return Path(hive_dir)
    env = os.environ if env is None else env
    candidates: list[Path] = []
    for key in ("BEACON_HIVE_DIR", "HIVE_DIR"):
        raw = str(env.get(key) or "").strip()
        if raw:
            candidates.append(Path(raw))
    base = repo_root(root)
    candidates.extend([
        base.parent / "hive",
        base / "hive",
        base.parent.parent / "hive",
    ])
    # git worktree：.git 是文件（gitdir: <主仓>/.git/worktrees/<name>），
    # 主线仓库的兄弟目录里找 hive（支持 .hive/wt/<agent>/T-XXXX 独立工作树）。
    git_marker = base / ".git"
    if git_marker.is_file():
        try:
            text = git_marker.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (base / gitdir).resolve()
                for parent in gitdir.parents:
                    if parent.name == ".git":
                        candidates.append(parent.parent.parent / "hive")
                        candidates.append(parent.parent / "hive")
                        break
        except OSError:
            pass
    for cand in candidates:
        if (cand / "agents").is_dir():
            return cand
    return candidates[0]


def load_live_agents(hive_dir: str | Path | None = None, *,
                     root: str | Path | None = None,
                     env: dict | None = None) -> list[dict]:
    """从 hive ``agents/*.json`` 实时读取 agent 登记（按 name 排序）。"""
    agents_dir = resolve_hive_dir(hive_dir, root=root, env=env) / "agents"
    if not agents_dir.is_dir():
        return []
    records: list[dict] = []
    for path in sorted(agents_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        name = str(data.get("name") or path.stem).strip()
        if not name:
            continue
        repos_raw = data.get("repos")
        if isinstance(repos_raw, dict):
            repos = [str(k).strip() for k in repos_raw.keys() if str(k).strip()]
        else:
            repos = _split_list(repos_raw)
        records.append({
            "name": name,
            "host": str(data.get("host") or "").strip(),
            "mode": str(data.get("mode") or "manual").strip(),
            "abilities": _split_list(data.get("abilities")),
            "capabilities": _split_list(data.get("capabilities")),
            "repos": repos,
        })
    records.sort(key=lambda r: r["name"])
    return records


# ---------------------------------------------------------------------------
# 快照：config/agents.csv
# ---------------------------------------------------------------------------

def default_snapshot_path(root: str | Path | None = None) -> Path:
    return repo_root(root) / DEFAULT_SNAPSHOT_FILE


def load_snapshot(path: str | Path | None = None, *,
                  root: str | Path | None = None) -> list[dict]:
    """读取 config/agents.csv 快照（容忍 # 注释行与 BOM）。"""
    csv_path = Path(path) if path not in (None, "") \
        else default_snapshot_path(root)
    if not csv_path.exists():
        return []
    with csv_path.open(encoding="utf-8-sig", newline="") as fh:
        lines = [line for line in fh
                 if line.strip() and not line.lstrip().startswith("#")]
    agents: list[dict] = []
    for row in csv.DictReader(lines):
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        agents.append({
            "name": name,
            "host": str(row.get("host") or "").strip(),
            "mode": str(row.get("mode") or "manual").strip(),
            "abilities": _split_list(row.get("abilities")),
            "capabilities": _split_list(row.get("capabilities")),
            "repos": _split_list(row.get("repos")),
        })
    return agents


# ---------------------------------------------------------------------------
# 对账：实时源 vs 快照
# ---------------------------------------------------------------------------

def reconcile(live: list[dict] | None = None,
              snapshot: list[dict] | None = None, *,
              hive_dir: str | Path | None = None,
              snapshot_path: str | Path | None = None,
              root: str | Path | None = None,
              env: dict | None = None) -> dict:
    """实时源与快照对账，返回报告 dict。

    - 完全一致：``{"ok": True, "consistent": True, "drift": [], ...}``；
    - 任何漂移（缺 agent / 多 agent / 字段不一致）：
      ``ok=False`` 且 ``drift`` 非空（每项含 agent/field/live/snapshot）。
    """
    live_list = live if live is not None else load_live_agents(
        hive_dir, root=root, env=env)
    snap_list = snapshot if snapshot is not None else load_snapshot(
        snapshot_path, root=root)
    live_map = {a["name"]: a for a in live_list}
    snap_map = {a["name"]: a for a in snap_list}

    drift: list[dict] = []
    only_live = sorted(set(live_map) - set(snap_map))
    only_snapshot = sorted(set(snap_map) - set(live_map))
    for name in only_live:
        drift.append({"agent": name, "field": "__agent__", "kind": "only_live",
                      "live": "present", "snapshot": "missing"})
    for name in only_snapshot:
        drift.append({"agent": name, "field": "__agent__",
                      "kind": "only_snapshot", "live": "missing",
                      "snapshot": "present"})
    for name in sorted(set(live_map) & set(snap_map)):
        lv, sv = live_map[name], snap_map[name]
        for field in ("host", "mode"):
            if str(lv.get(field) or "") != str(sv.get(field) or ""):
                drift.append({"agent": name, "field": field,
                              "kind": "field", "live": lv.get(field, ""),
                              "snapshot": sv.get(field, "")})
        for field in LIST_FIELDS:
            lset = set(_split_list(lv.get(field)))
            sset = set(_split_list(sv.get(field)))
            if lset != sset:
                drift.append({
                    "agent": name, "field": field, "kind": "field",
                    "live": sorted(lset), "snapshot": sorted(sset),
                    "missing_in_snapshot": sorted(lset - sset),
                    "extra_in_snapshot": sorted(sset - lset),
                })

    ok = not drift
    return {
        "ok": ok,
        "consistent": ok,
        "drift": drift,
        "live_count": len(live_map),
        "snapshot_count": len(snap_map),
        "only_live": only_live,
        "only_snapshot": only_snapshot,
    }


def format_reconcile_report(report: dict) -> str:
    """人读对账报告（一致/漂移一目了然）。"""
    if report.get("ok"):
        return (f"[OK] agent 注册表一致：live={report.get('live_count', 0)} "
                f"snapshot={report.get('snapshot_count', 0)} drift=[]")
    lines = [f"[DRIFT] agent 注册表漂移：{len(report.get('drift', []))} 处"
             f"（live={report.get('live_count', 0)} "
             f"snapshot={report.get('snapshot_count', 0)}）"]
    for item in report.get("drift", []):
        lines.append(
            f"  - {item.get('agent')}.{item.get('field')}: "
            f"live={item.get('live')!r} snapshot={item.get('snapshot')!r}")
    return "\n".join(lines)


def sync_snapshot(live: list[dict] | None = None,
                  snapshot_path: str | Path | None = None, *,
                  hive_dir: str | Path | None = None,
                  root: str | Path | None = None,
                  env: dict | None = None) -> Path:
    """把实时源写回快照 CSV（既有行顺序保留在前，新增 agent 按名排序）。"""
    live_list = live if live is not None else load_live_agents(
        hive_dir, root=root, env=env)
    if not live_list:
        raise RegistryError("实时源为空（hive agents/*.json 不可读），拒绝覆盖快照")
    csv_path = Path(snapshot_path) if snapshot_path not in (None, "") \
        else default_snapshot_path(root)
    live_map = {a["name"]: a for a in live_list}
    existing = [a["name"] for a in load_snapshot(csv_path)]
    order = [n for n in existing if n in live_map]
    order += sorted(n for n in live_map if n not in order)

    lines = [_SNAPSHOT_HEADER.rstrip("\n"),
             ",".join(SNAPSHOT_FIELDS)]
    for name in order:
        rec = live_map[name]
        row = [
            name,
            str(rec.get("host") or ""),
            str(rec.get("mode") or "manual"),
            "; ".join(_split_list(rec.get("abilities"))),
            "; ".join(_split_list(rec.get("capabilities"))),
            "; ".join(_split_list(rec.get("repos"))),
        ]
        lines.append(",".join(row))
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return csv_path


# ---------------------------------------------------------------------------
# 身份绑定：config/agent_bindings.yaml
# ---------------------------------------------------------------------------

def default_bindings_path(root: str | Path | None = None) -> Path:
    return repo_root(root) / DEFAULT_BINDINGS_FILE


def load_bindings(path: str | Path | None = None, *,
                  root: str | Path | None = None) -> dict[str, dict]:
    """读取 agent → 身份绑定（org/team/position/role 可省略走 defaults/org.yaml）。

    支持 ``bindings:`` / ``agents:`` 段；值可为映射或直接岗位名字符串。
    文件缺失/损坏返回空表（所有 agent 视为未绑定，派活器会拒绝）。
    """
    cfg_path = Path(path) if path not in (None, "") \
        else default_bindings_path(root)
    if not cfg_path.exists():
        return {}
    try:
        raw = paths_mod.parse_simple_yaml(
            cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 - 坏配置按无绑定处理
        return {}
    section = raw.get("bindings")
    if not isinstance(section, dict):
        section = raw.get("agents")
    if not isinstance(section, dict):
        return {}
    defaults = raw.get("defaults") if isinstance(raw.get("defaults"), dict) else {}

    bindings: dict[str, dict] = {}
    for name, body in section.items():
        agent = str(name or "").strip()
        if not agent:
            continue
        if isinstance(body, str):
            body = {"position": body}
        if not isinstance(body, dict):
            continue

        def pick(key: str, default: str = ""):
            val = body.get(key)
            if val in (None, ""):
                val = defaults.get(key, default)
            return str(val or "").strip()

        entry: dict = {
            "org": pick("org"),
            "team": pick("team"),
            "position": pick("position"),
            "role": pick("role"),
        }
        if "capabilities" in body:
            entry["capabilities"] = _split_list(body.get("capabilities"))
        if "repos" in body:
            entry["repos"] = _split_list(body.get("repos"))
        if body.get("host"):
            entry["host"] = str(body.get("host")).strip()
        bindings[agent] = entry
    return bindings


def is_bound(name: str, *, bindings_path: str | Path | None = None,
             root: str | Path | None = None) -> bool:
    return str(name or "").strip() in load_bindings(
        bindings_path, root=root)


def bound_agents(*, bindings_path: str | Path | None = None,
                 root: str | Path | None = None) -> list[str]:
    return sorted(load_bindings(bindings_path, root=root).keys())


def resolve_agent(name: str, *,
                  bindings_path: str | Path | None = None,
                  hive_dir: str | Path | None = None,
                  snapshot_path: str | Path | None = None,
                  root: str | Path | None = None,
                  org_model: dict | None = None,
                  env: dict | None = None) -> dict | None:
    """解析 agent 身份：绑定信息 + 实时能力（回落快照）。

    返回 ``{name, host, org, team, position, role, capabilities, repos, ...}``；
    **无绑定 agent 返回 ``None``**（不得接单/派活）。
    """
    agent = str(name or "").strip()
    if not agent:
        return None
    bindings = load_bindings(bindings_path, root=root)
    binding = bindings.get(agent)
    if not binding:
        return None

    live_map = {a["name"]: a for a in load_live_agents(
        hive_dir, root=root, env=env)}
    record = live_map.get(agent)
    source = "live"
    if record is None:
        snap_map = {a["name"]: a for a in load_snapshot(
            snapshot_path, root=root)}
        record = snap_map.get(agent)
        source = "snapshot" if record is not None else "binding"

    model = org_model if isinstance(org_model, dict) \
        else org_mod.load_org_config(root=root)
    defaults = model.get("defaults") if isinstance(model, dict) else {}
    if not isinstance(defaults, dict):
        defaults = {}
    org = binding.get("org") or str(defaults.get("org") or org_mod.DEFAULT_ORG)
    team = binding.get("team") or str(defaults.get("team")
                                       or org_mod.DEFAULT_TEAM)
    position = binding.get("position") or str(
        defaults.get("position") or org_mod.DEFAULT_POSITION)
    role = binding.get("role") or ""
    if not role:
        positions = model.get("positions") if isinstance(model, dict) else {}
        pinfo = positions.get(position) if isinstance(positions, dict) else None
        if isinstance(pinfo, dict) and pinfo.get("role"):
            role = str(pinfo["role"])
        elif isinstance(pinfo, str) and pinfo:
            role = pinfo
        else:
            role = str(defaults.get("role") or org_mod.DEFAULT_ROLE)

    capabilities = binding.get("capabilities")
    if capabilities is None:
        capabilities = (record or {}).get("capabilities") or []
    repos = binding.get("repos")
    if repos is None:
        repos = (record or {}).get("repos") or []
    host = binding.get("host") or (record or {}).get("host") or ""
    return {
        "name": agent,
        "host": host,
        "org": org,
        "team": team,
        "position": position,
        "role": role,
        "capabilities": list(capabilities),
        "repos": list(repos),
        "abilities": list((record or {}).get("abilities") or []),
        "mode": str((record or {}).get("mode") or ""),
        "bound": True,
        "source": source,
    }


# ---------------------------------------------------------------------------
# CLI：python -m beacon.registry check|sync|resolve|bindings
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="beacon.registry",
        description="灯台 Beacon · Agent 身份绑定与动态能力注册表")
    parser.add_argument("command", nargs="?", default="check",
                        choices=["check", "sync", "resolve", "bindings"])
    parser.add_argument("name", nargs="?", default="")
    parser.add_argument("--hive-dir", default="")
    parser.add_argument("--root", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    root = args.root or None
    hive_dir = args.hive_dir or None
    if args.command == "check":
        report = reconcile(hive_dir=hive_dir, root=root)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_reconcile_report(report))
        return 0 if report.get("ok") else 1
    if args.command == "sync":
        path = sync_snapshot(hive_dir=hive_dir, root=root)
        print(f"已同步快照：{path}")
        return 0
    if args.command == "bindings":
        data = load_bindings(root=root)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    info = resolve_agent(args.name, hive_dir=hive_dir, root=root)
    if info is None:
        print(f"[UNBOUND] {args.name or '(空)'} 未绑定，不得接单/派活")
        return 1
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())