# -*- coding: utf-8 -*-
"""灯台 Beacon · 派活器。

消费 drafts/ 已批准草稿（approval=approved）：
1. 按 priority 与 depends_on 拓扑排序；
2. 按 agents.csv 的 repos 字段匹配 agent（匹配不到进公共池，agent=None）；
3. 调 hive task new 发布 + assign（认领竞争交给 git-as-queue 天然去重：
   push 被拒 = 被抢，交看门狗处理，本模块只如实上报 lost）。
"""
from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
from pathlib import Path

from . import access_control as ac_mod
from . import goals as goals_mod
from . import log as log_mod
from . import org as org_mod
from . import permissions as perm_mod
from . import registry as registry_mod

# 草稿 approval=approved 才进派活器（P0 人审口径）
APPROVED = "approved"

CARD_ID_RE = re.compile(r"已创建\s+(T-\d+)")


def _as_list(value) -> list:
    """草稿 frontmatter 读回的列表字段兼容：字符串 "[a, b]" → list。"""
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("[") and text.endswith("]"):
            return [p.strip() for p in text[1:-1].split(",") if p.strip()]
        return [text] if text else []
    return []


class DispatchError(ValueError):
    """派活失败（草稿非法 / agents 表缺失 / 发布被拒）。"""


class DispatchDenied(DispatchError):
    """派活被拒（agent 未绑定 / 角色无 dispatch 权限）。"""


# ---------------------------------------------------------------------------
# T-1079：派活前身份校验（registry 绑定 + permissions.can 同源决策）
# ---------------------------------------------------------------------------

def check_dispatch_agent(agent: str | None, draft: dict | None = None, *,
                         bindings_path=None, hive_dir=None, snapshot_path=None,
                         root=None, org_model=None, log_file="beacon.log",
                         audit: bool = True) -> dict:
    """派活前校验：agent 必须已绑定身份，且 permissions.can(actor,"dispatch",resource) 放行。

    返回与 ``permissions.can()`` 同构的决策 dict（``allow`` 为 False 即必拒）：
    - 公共池（agent 为 None）：不涉及具体 agent，直接放行（reason=public_pool）；
    - agent 未绑定：拒绝，reason=agent_unbound，100% 落脱敏审计；
    - 已绑定但角色无 dispatch 权限：由 can() 拒绝并写 permission.denied 审计；
    - 已绑定且有权限：放行。
    """
    if not agent:
        return {
            "allow": True, "decision": "allow", "reason": "public_pool",
            "actor": None, "role": "", "position": "", "org": "", "team": "",
            "action": "dispatch", "resource": {}, "audit_event": None,
        }

    draft = draft if isinstance(draft, dict) else {}
    resource = {str(k): v for k, v in {
        "repo": str(draft.get("repo", "") or ""),
        "draft_id": str(draft.get("id", "") or ""),
    }.items() if v}

    identity = registry_mod.resolve_agent(
        agent, bindings_path=bindings_path, hive_dir=hive_dir,
        snapshot_path=snapshot_path, root=root, org_model=org_model)
    if identity is None:
        event = None
        if audit:
            fields = perm_mod._scrub({
                "agent": str(agent),
                "resource": resource,
                "reason": "agent_unbound",
            })
            try:
                event = log_mod.audit(log_file, "dispatch.denied",
                                      deny_reason="agent_unbound",
                                      **fields)
            except OSError:
                event = None
        return {
            "allow": False, "decision": "deny", "reason": "agent_unbound",
            "actor": None, "role": "", "position": "", "org": "", "team": "",
            "action": "dispatch", "resource": resource,
            "audit_event": event,
        }

    actor = {
        "id": identity["name"],
        "org": identity.get("org", ""),
        "team": identity.get("team", ""),
        "position": identity.get("position", ""),
        "role": identity.get("role", ""),
    }
    # T-1110：派活主链路必须经过 access_control 闸门（与 permissions.can 同源，
    # 决策 diff 为空）；绑定校验仍在上面，闸门不重复判定身份。
    decision = ac_mod.guard_invoke_agent(
        actor, resource, model=org_model, log_file=log_file, audit=audit)
    decision = dict(decision)
    decision["identity"] = identity
    if not decision.get("allow") and audit:
        # can() 已写 permission.denied；这里补一条派活侧审计（同源决策原因）
        fields = perm_mod._scrub({
            "agent": identity["name"], "actor": actor,
            "resource": resource, "reason": decision.get("reason", ""),
        })
        try:
            decision["dispatch_audit_event"] = log_mod.audit(
                log_file, "dispatch.denied",
                deny_reason=decision.get("reason", ""), **fields)
        except OSError:
            decision["dispatch_audit_event"] = None
    return decision


# ---------------------------------------------------------------------------
# agents.csv（能力表：派活匹配用）
# ---------------------------------------------------------------------------

def _split_list(value) -> list[str]:
    """分号/逗号分隔列表字段 → list（如 abilities / capabilities / repos）。"""
    return [item.strip() for item in
            str(value or "").replace(";", ",").split(",") if item.strip()]


def load_agents(path: str | Path) -> list[dict]:
    """解析 agents.csv：name,host,abilities,capabilities,repos,mode。

    文件头可含 ``#`` 注释行（快照说明）；缺文件返回空表（全部进公共池）。
    """
    path = Path(path)
    if not path.exists():
        return []
    agents = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        lines = [line for line in fh
                 if line.strip() and not line.lstrip().startswith("#")]
    for row in csv.DictReader(lines):
        if not row.get("name"):
            continue
        agents.append({
            "name": row["name"].strip(),
            "host": str(row.get("host", "")).strip(),
            "mode": str(row.get("mode", "manual")).strip(),
            "abilities": _split_list(row.get("abilities", "")),
            "capabilities": _split_list(row.get("capabilities", "")),
            "repos": _split_list(row.get("repos", "")),
        })
    return agents


def match_agent(draft: dict, agents: list[dict]) -> str | None:
    """按草稿 repo 匹配 agents.csv repos 字段；匹配不到返回 None（公共池）。"""
    repo = str(draft.get("repo", ""))
    if not repo:
        return None
    for agent in agents:
        if repo in agent["repos"]:
            return agent["name"]
    return None


def sanitize_needs(draft: dict, agents: list[dict]) -> list[str]:
    """needs 消毒：LLM 常把句子塞进 needs，hive 校验会整卡拒收。

    只保留 agents.csv 里声明过的能力词（abilities+capabilities 并集）；
    一个都不剩时回落 ``["docs"]``（夜间卡全是文档/测试类，docs 必有承接）。
    """
    known: set[str] = set()
    for agent in agents:
        known.update(agent.get("abilities") or [])
        known.update(agent.get("capabilities") or [])
    needs = [str(n).strip() for n in _as_list(draft.get("needs", []))]
    kept = [n for n in needs if n in known]
    return kept or ["docs"]


def sanitize_verify(draft: dict) -> str:
    """verify 消毒：LLM 常把口径说明写进 verify，hive 只收可执行命令。

    从文本中抠出 pytest 命令（优先 python -m pytest 形态），规范化为
    ``python -m pytest -q <tests路径>``；找不到测试路径时回落全量
    ``python -m pytest -q tests``。口径说明留在 body，不丢信息。
    """
    text = str(draft.get("verify", "")).strip()
    m = (re.search(r"python3?\s+-m\s+pytest\s+(?:-[a-zA-Z]\s+)*"
                   r"(tests/[A-Za-z0-9_\-./]+\.py)", text)
         or re.search(r"pytest\s+(?:-[a-zA-Z]+\s+)*"
                      r"(tests/[A-Za-z0-9_\-./]+\.py)", text)
         or re.search(r"(tests/[A-Za-z0-9_\-./]+\.py)", text))
    if m:
        return "python -m pytest -q " + m.group(1)
    return "python -m pytest -q tests"


# ---------------------------------------------------------------------------
# 草稿读取与拓扑排序
# ---------------------------------------------------------------------------

def load_approved_drafts(drafts_dir: str | Path) -> list[dict]:
    """读 drafts/ 中 approval=approved 的草稿（按 id 排序）。"""
    drafts_dir = Path(drafts_dir)
    if not drafts_dir.exists():
        return []
    approved = []
    for path in sorted(drafts_dir.glob("D-*.md")):
        meta, _ = goals_mod.parse_frontmatter(
            path.read_text(encoding="utf-8"))
        if meta.get("id") and meta.get("approval") == APPROVED:
            approved.append(meta)
    return approved


def topo_sort(drafts: list[dict]) -> list[dict]:
    """按 priority（P1 优先）与 depends_on 拓扑排序（Kahn 算法）；成环抛错。"""
    by_id = {d["id"]: d for d in drafts}
    order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    indegree = {d["id"]: 0 for d in drafts}
    children: dict[str, list[str]] = {d["id"]: [] for d in drafts}
    for d in drafts:
        for dep in _as_list(d.get("depends_on", [])):
            if dep in by_id:
                indegree[d["id"]] += 1
                children[dep].append(d["id"])

    def key(did: str):
        d = by_id[did]
        return (order.get(str(d.get("priority", "P2")), 9), str(did))

    ready = sorted([did for did, n in indegree.items() if n == 0], key=key)
    result = []
    while ready:
        did = ready.pop(0)
        result.append(by_id[did])
        for child in children[did]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort(key=key)
    if len(result) != len(drafts):
        leftover = [d["id"] for d in drafts if d["id"] not in
                    {r["id"] for r in result}]
        raise DispatchError(f"依赖环：{leftover}")
    return result


# ---------------------------------------------------------------------------
# hive 发布（唯一外部命令，可注入 runner 测试）
# ---------------------------------------------------------------------------

def _default_runner(cmd: list[str], cwd: str | Path,
                    timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True,
                          text=True, timeout=timeout,
                          encoding="utf-8", errors="replace")


def publish_card(draft: dict, hive_dir: str | Path,
                 agent: str | None = None,
                 runner=_default_runner,
                 *, bindings_path=None, snapshot_path=None,
                 org_model=None, log_file="beacon.log",
                 audit: bool = True) -> dict:
    """调 hive task new 发布一张草稿，assign 给匹配到的 agent。

    返回 {"id": T-XXXX, "agent": ..., "status": published|lost|failed|denied}。
    push 被拒（被抢）→ status=lost，交给看门狗，不算失败。
    T-1079：派活前先做身份绑定 + permissions.can("dispatch") 校验，
    未绑定或越权一律拒绝（status=denied）并落脱敏审计。
    """
    if agent:
        gate = check_dispatch_agent(
            agent, draft, bindings_path=bindings_path, hive_dir=hive_dir,
            snapshot_path=snapshot_path, org_model=org_model,
            log_file=log_file, audit=audit)
        if not gate.get("allow"):
            return {"id": None, "agent": agent, "status": "denied",
                    "reason": gate.get("reason", ""), "decision": gate}
    # series 消毒：LLM 分解产出的 series 常拿目标中文名，而 hive 系列名
    # 规则是 [a-z0-9][a-z0-9-]{0,31}；非法时回落 beacon-night，不让整卡丢失。
    series = str(draft.get("series", "")).strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", series):
        series = "beacon-night"
    cmd = [
        sys.executable, "hive.py", "--dir", str(hive_dir), "task", "new",
        "--project", "beacon",
        "--repo", str(draft.get("repo", "beacon")),
        "--series", series,
        "--title", str(draft["title"]),
        "--verify", str(draft["verify"]),
    ]
    # hive task new 的 --paths / --needs / --depends 都是 nargs="*"，
    # 多次传同名参数只会保留最后一个（T-0968 修复）：必须合并一次传全。
    depends = _as_list(draft.get("depends_on", []))
    if depends:
        cmd += ["--depends", *depends]
    paths = _as_list(draft.get("paths", []))
    if paths:
        cmd += ["--paths", *paths]
    needs = _as_list(draft.get("needs", []))
    if needs:
        cmd += ["--needs", *needs]
    # 参数断言：合并后同名参数只出现一次且值完整
    for flag, expected in (("--paths", paths), ("--needs", needs),
                           ("--depends", depends)):
        if not expected:
            continue
        assert cmd.count(flag) == 1, f"{flag} 应只出现一次：{cmd}"
        idx = cmd.index(flag)
        assert cmd[idx + 1: idx + 1 + len(expected)] == expected, (
            f"{flag} 值不完整：{cmd}")
    body_path = _write_body(draft)
    cmd += ["--body-file", str(body_path)]
    try:
        result = runner(cmd, cwd=hive_dir)
    except Exception as exc:  # noqa: BLE001
        raise DispatchError(f"hive task new 调用异常：{exc}") from exc
    out = (result.stdout or "") + "\n" + (result.stderr or "")
    m = CARD_ID_RE.search(out)
    if not m:
        if "被拒" in out or "reject" in out.lower() or result.returncode != 0:
            # push 被拒 = 被别的 agent 抢走（git-as-queue 天然去重）
            log_mod.audit("beacon.log", "dispatch.lost",
                         draft_id=draft.get("id"), reason=out[-200:])
            return {"id": None, "agent": agent,
                    "status": "lost", "detail": out[-200:]}
        raise DispatchError(f"hive task new 失败：{out[-300:]}")
    card_id = m.group(1)
    if agent:
        runner([sys.executable, "hive.py", "--dir", str(hive_dir),
               "task", "assign", card_id, "--agent", agent],
              cwd=hive_dir)
    log_mod.audit("beacon.log", "dispatch.publish",
                  draft_id=draft.get("id"), card_id=card_id, agent=agent)
    return {"id": card_id, "agent": agent, "status": "published"}


def _write_body(draft: dict) -> Path:
    """把草稿正文落成 body 文件（hive task new --body-file）。"""
    import tempfile
    text = (f"---\nid: {draft['id']}\ngoal_id: {draft.get('goal_id', '')}\n"
            f"title: {draft['title']}\nrisk: {draft.get('risk', '')}\n"
            f"approval: {draft.get('approval', '')}\n---\n"
            + str(draft.get("body", "")))
    fd, name = tempfile.mkstemp(suffix=".md", prefix="beacon-draft-")
    os.close(fd)
    path = Path(name)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 派活全链路
# ---------------------------------------------------------------------------

def dispatch(drafts_dir: str | Path, hive_dir: str | Path,
             agents_csv: str | Path = "config/agents.csv",
             runner=_default_runner,
             *, bindings_path=None, snapshot_path=None,
             org_model=None, log_file="beacon.log",
             audit: bool = True) -> list[dict]:
    """读已批准草稿 → 拓扑排序 → 匹配 agent → 身份校验 → 发布。

    未绑定/越权的 agent 派单必拒：结果项 status=denied 且不调用 hive 发布命令。
    """
    agents = load_agents(agents_csv)
    drafts = topo_sort(load_approved_drafts(drafts_dir))
    results = []
    for draft in drafts:
        agent = match_agent(draft, agents)
        # needs 消毒：句子型 needs 会被 hive 校验整卡拒收（T-0970 实测）
        draft["needs"] = sanitize_needs(draft, agents)
        # verify 消毒：口径说明混进 verify 同样整卡拒收；只留机器命令
        draft["verify"] = sanitize_verify(draft)
        results.append(publish_card(
            draft, hive_dir, agent=agent, runner=runner,
            bindings_path=bindings_path, snapshot_path=snapshot_path,
            org_model=org_model, log_file=log_file, audit=audit))
    return results
