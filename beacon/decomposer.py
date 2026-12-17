# -*- coding: utf-8 -*-
"""灯台 Beacon · 分解器（P0 人审版）。

流程：读目标 + 仓状态（git log / open 卡片 / lightmem 检索）
→ lightharness 会话产分解计划（JSON）
→ 逐条生成草稿（frontmatter 同 hive 任务卡格式）
→ 风险分级（config/risk_rules.yaml）：低风险 auto_publish、高风险 need_approval
→ 校验（verify 非空、依赖拓扑无环）→ 落 drafts/

P0 保守口径：不放开全自动发布——auto_publish 的草稿也只是「待派活」，
人审 approve/reject 走本模块（python -m beacon.decomposer approve D-0001）。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from . import goals as goals_mod
from . import log as log_mod

# 草稿 approval 状态机
APPROVAL_AUTO = "auto_publish"      # 低风险：待人审后进派活器（P0 不直发）
APPROVAL_PENDING = "need_approval"  # 高风险：等人审
APPROVAL_APPROVED = "approved"
APPROVAL_REJECTED = "rejected"

VALID_APPROVALS = (APPROVAL_AUTO, APPROVAL_PENDING, APPROVAL_APPROVED,
                   APPROVAL_REJECTED)


class DecomposeError(ValueError):
    """分解失败（计划非法 / 草稿校验不过 / 目标不存在）。"""


# ---------------------------------------------------------------------------
# 审批分级表（配置不是代码）
# ---------------------------------------------------------------------------

def _parse_simple_yaml(text: str) -> dict:
    """极简 YAML 解析：顶层标量 + 单层列表项（与 config.py 同款风格）。"""
    meta: dict = {}
    current_list_key = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- "):
            if current_list_key is not None:
                meta.setdefault(current_list_key, [])
                if isinstance(meta[current_list_key], list):
                    meta[current_list_key].append(
                        line[2:].strip().strip('"'))
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if value == "":
            # 空值 = 列表头（后续 - 行为元素）
            current_list_key = key
            meta[key] = []
            continue
        current_list_key = None
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1]
        meta[key] = value
    return meta


def load_risk_rules(path: str | Path | None = None) -> dict:
    """加载审批分级表；缺省 config/risk_rules.yaml。"""
    path = Path(path or "config/risk_rules.yaml")
    if not path.exists():
        raise DecomposeError(f"审批分级表不存在：{path}")
    meta = _parse_simple_yaml(path.read_text(encoding="utf-8-sig"))
    rules = {
        "high": [str(p) for p in meta.get("high_risk_patterns", [])],
        "low": [str(p) for p in meta.get("low_risk_patterns", [])],
    }
    # 兼容行内列表写法：high_risk_patterns: a, b
    if not rules["high"] and meta.get("high_risk_patterns"):
        rules["high"] = [p.strip() for p in
                         str(meta["high_risk_patterns"]).split(",") if p]
    if not rules["low"] and meta.get("low_risk_patterns"):
        rules["low"] = [p.strip() for p in
                        str(meta["low_risk_patterns"]).split(",") if p]
    return rules


def _haystack(task: dict) -> str:
    parts = [str(task.get("title", "")), str(task.get("body", "")),
             " ".join(str(p) for p in task.get("paths", []))]
    return "\n".join(parts)


def classify_risk(task: dict, rules: dict) -> str:
    """风险分级：高风险模式优先命中 → high；否则 → low。"""
    hay = _haystack(task)
    if any(p and p in hay for p in rules.get("high", [])):
        return "high"
    if any(p and p in hay for p in rules.get("low", [])):
        return "low"
    # 未命中任何规则：保守按高风险（P0 人审口径）
    return "high"


# ---------------------------------------------------------------------------
# 仓状态上下文（全部可注入，测试 mock）
# ---------------------------------------------------------------------------

def git_log(repo: str | Path, limit: int = 10) -> str:
    """相关仓近期提交（oneline）。"""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "log", "--oneline", f"-{limit}"],
            capture_output=True, text=True, timeout=10,
            encoding="utf-8", errors="replace")
        return out.stdout.strip() or "(无提交记录)"
    except Exception:  # noqa: BLE001
        return "(git 不可用)"


def open_cards(hive_dir: str | Path) -> str:
    """hive 协调仓 open 卡片面（state=ready/assigned 的卡）。"""
    hive_dir = Path(hive_dir)
    if not hive_dir.exists():
        return "(协调仓不可用)"
    lines = []
    for card in sorted(hive_dir.glob("tasks/*/T-*.md")):
        try:
            meta, _ = goals_mod.parse_frontmatter(
                card.read_text(encoding="utf-8"))
        except OSError:
            continue
        state = str(meta.get("state", ""))
        if state in ("ready", "assigned", "claimed"):
            lines.append(f"{meta.get('id', card.stem)} [{state}] "
                         f"{meta.get('title', '')}")
    return "\n".join(lines) or "(无 open 卡片)"


def lightmem_recall(query: str, endpoint: str = "http://192.168.0.88:18443") -> str:
    """lightmem 检索（REST recall；失败静默降级，不阻塞分解）。"""
    try:
        import urllib.request
        req = urllib.request.Request(
            f"{endpoint.rstrip('/')}/recall",
            data=json.dumps({"query": query}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        items = data.get("memories") or data.get("items") or []
        return "\n".join(str(i.get("content", i)) for i in items[:5]) \
            or "(无记忆命中)"
    except Exception:  # noqa: BLE001
        return "(lightmem 不可用)"


def gather_context(repo: str | Path, hive_dir: str | Path,
                   goal_title: str) -> dict:
    """分解前上下文：git log + open 卡片 + lightmem 检索。"""
    return {
        "git_log": git_log(repo),
        "open_cards": open_cards(hive_dir),
        "lightmem": lightmem_recall(goal_title),
    }


# ---------------------------------------------------------------------------
# 计划 → 草稿
# ---------------------------------------------------------------------------

def _slug(text: str) -> str:
    slug = re.sub(r"[\\/:*?\"<>|\s]+", "-", text).strip("-")
    return slug[:40] or "untitled"


def build_drafts(goal: dict, plan: list[dict], rules: dict,
                 log_file: str | Path = "beacon.log") -> list[dict]:
    """把分解计划转成草稿列表（含风险分级与 approval 状态）。

    校验：verify 非空、depends_on 引用存在、拓扑无环。
    """
    if not isinstance(plan, list) or not plan:
        raise DecomposeError("分解计划为空或不是数组")
    titles = [str(t.get("title", "")) for t in plan]
    if len(set(titles)) != len(titles):
        raise DecomposeError("分解计划存在重复标题")

    drafts: list[dict] = []
    title_to_id: dict[str, str] = {}
    for idx, task in enumerate(plan, start=1):
        if not isinstance(task, dict):
            raise DecomposeError(f"计划第 {idx} 项不是对象")
        title = str(task.get("title", "")).strip()
        verify = str(task.get("verify", "")).strip()
        if not title:
            raise DecomposeError(f"计划第 {idx} 项缺 title")
        if not verify:
            raise DecomposeError(f"「{title}」缺 verify 判据（自动判定必需）")
        title_to_id[title] = f"D-{idx:04d}"

    for idx, task in enumerate(plan, start=1):
        title = str(task.get("title", "")).strip()
        verify = str(task.get("verify", "")).strip()
        # depends_on 归一到草稿 id（计划里写的是标题）
        deps = []
        for dep in task.get("depends_on", []):
            dep = str(dep).strip()
            if dep in title_to_id:
                deps.append(title_to_id[dep])
            elif dep in [t for t in title_to_id]:
                deps.append(title_to_id[dep])
            else:
                raise DecomposeError(
                    f"「{title}」依赖未出现的卡：{dep}")
        risk = classify_risk(task, rules)
        approval = (APPROVAL_AUTO if risk == "low"
                    else APPROVAL_PENDING)
        drafts.append({
            "id": title_to_id[title],
            "goal_id": str(goal.get("id", "")),
            "title": title,
            "repo": str(task.get("repo", goal.get("repo", "beacon"))),
            "series": str(task.get("series", "")),
            "priority": str(task.get("priority", "P2")),
            "needs": list(task.get("needs", [])),
            "verify": verify,
            "depends_on": deps,
            "paths": list(task.get("paths", [])),
            "risk": risk,
            "approval": approval,
            "body": str(task.get("body", "")),
        })

    # 拓扑无环校验（depends_on 指向草稿 id）
    by_id = {d["id"]: d for d in drafts}
    state: dict[str, int] = {}

    def visit(did: str) -> int:
        if state.get(did) == 1:
            raise DecomposeError(f"依赖环：{did}")
        if state.get(did) == 2:
            return 2
        state[did] = 1
        for dep in by_id[did]["depends_on"]:
            if dep in by_id:
                visit(dep)
        state[did] = 2
        return 2

    for d in drafts:
        visit(d["id"])

    log_mod.audit(log_file, "decompose.produce",
                  goal_id=goal.get("id"), drafts=len(drafts),
                  high_risk=sum(1 for d in drafts if d["risk"] == "high"))
    return drafts


def draft_frontmatter(draft: dict) -> str:
    """草稿 frontmatter（同 hive 任务卡格式 + 风险/审批字段）。"""
    lines = ["---"]
    lines.append(f"id: {draft['id']}")
    lines.append(f"goal_id: {draft['goal_id']}")
    lines.append(f"title: {draft['title']}")
    if draft.get("repo"):
        lines.append(f"repo: {draft['repo']}")
    if draft.get("series"):
        lines.append(f"series: {draft['series']}")
    lines.append(f"priority: {draft.get('priority', 'P2')}")
    if draft.get("needs"):
        lines.append("needs: [" + ", ".join(draft["needs"]) + "]")
    lines.append(f"verify: {draft['verify']}")
    if draft.get("depends_on"):
        lines.append("depends_on: [" + ", ".join(draft["depends_on"]) + "]")
    if draft.get("paths"):
        lines.append("paths: [" + ", ".join(draft["paths"]) + "]")
    lines.append(f"risk: {draft.get('risk', 'high')}")
    lines.append(f"approval: {draft.get('approval', APPROVAL_PENDING)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def write_drafts(drafts_dir: str | Path, drafts: list[dict],
                 log_file: str | Path = "beacon.log") -> list[Path]:
    """落 drafts/：一个草稿一个文件，命名 D-0001-<标题>.md。"""
    drafts_dir = Path(drafts_dir)
    drafts_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for draft in drafts:
        path = drafts_dir / f"{draft['id']}-{_slug(draft['title'])}.md"
        path.write_text(draft_frontmatter(draft) + draft["body"],
                        encoding="utf-8")
        written.append(path)
    log_mod.audit(log_file, "drafts.write", count=len(written))
    return written


# ---------------------------------------------------------------------------
# 分解入口（默认走 lightharness；可注入 client / plan）
# ---------------------------------------------------------------------------

def decompose(goal_id: str, goals_dir: str | Path,
              repo: str | Path = "beacon", hive_dir: str | Path = "",
              rules_path: str | Path | None = None,
              drafts_dir: str | Path = "drafts",
              log_file: str | Path = "beacon.log",
              client=None, plan: list[dict] | None = None) -> list[dict]:
    """分解一个目标 → 草稿列表（并落盘）。

    plan 非 None 时跳过 harness（测试/离线口径）；否则用 client 产计划。
    """
    goal = goals_mod.show_goal(Path(goals_dir), goal_id)
    rules = load_risk_rules(rules_path)
    context = gather_context(repo, hive_dir, goal.get("title", ""))
    if plan is None:
        if client is None:
            from . import harness_client as hc_mod
            client = hc_mod.HarnessClient()
        content = client.decompose(
            f"目标：{goal.get('title')}\n{goal.get('body', '')}", context)
        try:
            plan = json.loads(content)
        except json.JSONDecodeError as exc:
            raise DecomposeError(f"分解计划不是合法 JSON：{exc}") from exc
    drafts = build_drafts(goal, plan, rules, log_file)
    write_drafts(drafts_dir, drafts, log_file)
    return drafts


# ---------------------------------------------------------------------------
# 审批队列
# ---------------------------------------------------------------------------

def list_drafts(drafts_dir: str | Path) -> list[dict]:
    """读 drafts/ 全部草稿（按 id 排序）。"""
    drafts_dir = Path(drafts_dir)
    if not drafts_dir.exists():
        return []
    drafts = []
    for path in sorted(drafts_dir.glob("D-*.md")):
        meta, _ = goals_mod.parse_frontmatter(
            path.read_text(encoding="utf-8"))
        if meta.get("id"):
            drafts.append(meta)
    return drafts


def load_draft(drafts_dir: str | Path, draft_id: str) -> dict:
    for draft in list_drafts(drafts_dir):
        if draft["id"] == draft_id:
            return draft
    raise DecomposeError(f"草稿不存在：{draft_id}")


def set_approval(drafts_dir: str | Path, draft_id: str,
                 approval: str, log_file: str | Path = "beacon.log") -> dict:
    """流转审批状态（approved/rejected），写回不丢正文。"""
    if approval not in (APPROVAL_APPROVED, APPROVAL_REJECTED):
        raise DecomposeError(
            f"非法审批状态 {approval!r}，只能 approve/reject")
    path = None
    for candidate in Path(drafts_dir).glob(f"{draft_id}-*.md"):
        path = candidate
        break
    if path is None:
        raise DecomposeError(f"草稿不存在：{draft_id}")
    text = path.read_text(encoding="utf-8")
    meta, body = goals_mod.parse_frontmatter(text)
    meta["approval"] = approval
    path.write_text(dump_draft(meta, body), encoding="utf-8")
    log_mod.audit(log_file, "draft.approve" if approval == APPROVAL_APPROVED
                  else "draft.reject", draft_id=draft_id, approval=approval)
    return meta


def dump_draft(meta: dict, body: str) -> str:
    """草稿写回（键序固定，正文保留）。"""
    keys = ["id", "goal_id", "title", "repo", "series", "priority",
            "needs", "verify", "depends_on", "paths", "risk", "approval"]
    lines = ["---"]
    for key in keys:
        if key not in meta:
            continue
        value = meta[key]
        if isinstance(value, list):
            rendered = "[" + ", ".join(str(v) for v in value) + "]"
        else:
            rendered = str(value)
        lines.append(f"{key}: {rendered}")
    lines.append("---")
    return "\n".join(lines) + "\n" + body


def approve(drafts_dir: str | Path, draft_id: str,
            log_file: str | Path = "beacon.log") -> dict:
    return set_approval(drafts_dir, draft_id, APPROVAL_APPROVED, log_file)


def reject(drafts_dir: str | Path, draft_id: str,
           log_file: str | Path = "beacon.log") -> dict:
    return set_approval(drafts_dir, draft_id, APPROVAL_REJECTED, log_file)


# ---------------------------------------------------------------------------
# python -m beacon.decomposer approve|reject|list D-0001
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ("approve", "reject", "list"):
        print("用法：python -m beacon.decomposer {approve|reject|list} [D-0001]",
              file=sys.stderr)
        return 2
    action, draft_id = argv[0], argv[1] if len(argv) > 1 else None
    if action == "list":
        for d in list_drafts("drafts"):
            print(f"{d['id']}  risk={d.get('risk')}  "
                  f"approval={d.get('approval')}  {d.get('title', '')}")
        return 0
    if not draft_id:
        print("approve/reject 需要草稿 id", file=sys.stderr)
        return 2
    fn = approve if action == "approve" else reject
    result = fn("drafts", draft_id)
    print(f"{draft_id} → {result['approval']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
