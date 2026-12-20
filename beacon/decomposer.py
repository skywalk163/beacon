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
import os
import re
import subprocess
import sys
from datetime import datetime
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
    rules["rules_path"] = str(path)
    # T-1061：规则表加载时就把「分解质量 prompt」接到真 HarnessClient 上
    # （默认开；BEACON_DECOMPOSE_QUALITY=0 可回到旧 prompt 行为）。
    install_quality_decompose_hook()
    return rules


# ---------------------------------------------------------------------------
# T-1061 分解质量接线：新 prompt + validate_paths/evaluate_plan_quality
# ---------------------------------------------------------------------------

def quality_enabled() -> bool:
    """分解质量接线开关：默认开；BEACON_DECOMPOSE_QUALITY=0/false/no/off 回旧版。"""
    raw = str(os.environ.get("BEACON_DECOMPOSE_QUALITY", "1")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def _repo_default_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_rules_path(rules_path=None) -> Path | None:
    """风险规则路径：显式路径优先，否则 cwd/config 或仓根 config 兜底。"""
    if rules_path:
        return Path(rules_path)
    for candidate in (Path("config/risk_rules.yaml"),
                      _repo_default_root() / "config/risk_rules.yaml"):
        if candidate.exists():
            return candidate
    return None


def _quality_rules(rules: dict | None = None, rules_path=None) -> dict:
    """取带质量字段的规则表（allowed_path_prefixes 等）；失败回落传入 rules。"""
    from . import auto_decompose as auto_dec
    path = None
    if isinstance(rules, dict) and rules.get("rules_path"):
        path = rules.get("rules_path")
    path = _resolve_rules_path(path or rules_path)
    if path is not None:
        try:
            return auto_dec.load_rules(path)
        except Exception:  # noqa: BLE001 —— 规则文件损坏时回落硬默认
            pass
    qrules = dict(rules or {})
    qrules.setdefault("allowed_path_prefixes",
                      list(auto_dec.DEFAULT_ALLOWED_PATH_PREFIXES))
    qrules.setdefault("protected_path_patterns",
                      list(auto_dec.DEFAULT_PROTECTED_PATH_PATTERNS))
    for key, default in (
            ("confidence_threshold", 0.8), ("low_confidence", 0.9),
            ("high_confidence", 0.95), ("max_paths_per_draft", 12),
            ("max_body_chars", 6000), ("max_verify_commands", 3),
            ("require_new_test_files", True)):
        qrules.setdefault(key, default)
    return qrules


def _default_knowledge_root(repo_root=None) -> Path:
    """知识库/影子日志根：BEACON_DATA_ROOT > 传入 repo_root > 代码仓根。"""
    env_root = str(os.environ.get("BEACON_DATA_ROOT") or "").strip()
    if env_root:
        return Path(env_root)
    return Path(repo_root) if repo_root else _repo_default_root()


def apply_knowledge_injection(prompt: dict, goal_text: str, *,
                              knowledge_root=None, repo_root=None,
                              inject_env=None, inject_at=None,
                              inject_log_path=None,
                              misdecompose_rate=None) -> dict:
    """V12/K-4 分解前知识注入钩子（影子开关默认 off）。

    - off：只写影子日志 reports/knowledge_inject_shadow.jsonl，返回原 prompt
      对象（不改任何 key/文本 → 与 V10 基线逐字节一致）；
    - on：把候选知识参考块追加到 prompt["user"] 末尾（其余字段不动）。
    """
    try:
        from . import knowledge_inject as kinj
        root = knowledge_root if knowledge_root is not None \
            else _default_knowledge_root(repo_root)
        result = kinj.inject_for_decompose(
            goal_text, root=root, env=inject_env, at=inject_at,
            log_path=inject_log_path, misdecompose_rate=misdecompose_rate)
    except Exception:  # noqa: BLE001 - 注入失败绝不阻塞分解（off 行为不变）
        return prompt
    # 双保险：只有显式 mode == "on" 才允许改 prompt；off 下即使误返回
    # prompt_addition 也一律忽略。
    if result.get("mode") != "on" or not result.get("prompt_addition"):
        return prompt
    injected = dict(prompt)
    injected["user"] = str(prompt.get("user", "")) + "\n\n" + str(
        result["prompt_addition"])
    return injected


def _quality_prompt_for(goal_text: str, context: dict | None = None, *,
                        rules_path=None, rules=None,
                        repo_root=None, knowledge_root=None,
                        inject_env=None, inject_at=None,
                        inject_log_path=None,
                        misdecompose_rate=None) -> dict:
    from . import auto_decompose as auto_dec
    rules = _quality_rules(rules, rules_path)
    root = Path(repo_root) if repo_root else _repo_default_root()
    prompt = auto_dec.build_quality_prompt(goal_text, context or {}, rules,
                                           repo_root=root)
    return apply_knowledge_injection(
        prompt, goal_text, knowledge_root=knowledge_root, repo_root=root,
        inject_env=inject_env, inject_at=inject_at,
        inject_log_path=inject_log_path,
        misdecompose_rate=misdecompose_rate)


def decompose_with_prompt(client, prompt: dict) -> str:
    """用给定 prompt 走真分解（HarnessClient 形态 → 新会话 + chat）。"""
    from . import harness_client as hc_mod
    system, user = prompt["system"], prompt["user"]
    env = getattr(client, "_env", None)
    try:
        session = client.create_session(
            "beacon-decompose", **{"模式": "minimal", "权限预设": "全拒绝"})
        session_id = str(session.get("id") or session.get("session_id") or "")
        if not session_id:
            raise hc_mod.HarnessError(
                f"建会话失败：{session!r}",
                code="session_create_failed", raw=repr(session))
        message = client.chat(session_id, [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ], preset="minimal", **{"权限预设": "全拒绝"})
        plan = hc_mod.HarnessClient._parse_plan(
            str(message.get("content") or ""))
    except (hc_mod.HarnessError, hc_mod.DecomposeParseError) as exc:
        from . import llm_client as llm_mod
        config = llm_mod.resolve_config(env)
        if not config.get("enabled"):
            raise
        print(f"[decompose] harness 分解失败（{getattr(exc, 'code', '')}），"
              "直连模型网关兜底", file=sys.stderr)
        content = llm_mod.chat(system, user, env=env)
        plan = hc_mod.HarnessClient._parse_plan(content)
    return json.dumps(plan, ensure_ascii=False)


def decompose_with_quality_prompt(client, goal_text: str,
                                  context: dict | None = None,
                                  *, rules_path=None, rules=None,
                                  repo_root=None, knowledge_root=None,
                                  inject_env=None, inject_at=None,
                                  inject_log_path=None,
                                  misdecompose_rate=None) -> tuple[str, dict]:
    """用新质量 prompt（auto_decompose.build_quality_prompt）走真分解。

    返回 ``(计划 JSON 文本, prompt)``：
    - client 具备 create_session/chat（HarnessClient 形态）→ 用新 prompt 建会话
      并聊天，解析计划；失败时按原口径走 llm_client 网关兜底（若已配置）；
    - client 只有 decompose（旧 fake harness / 测试替身）→ 保持旧调用，向后兼容
      （此时传入旧口径 goal_text，非 system/user）；
    - V12/K-4：分解前经 ``apply_knowledge_injection`` 钩子（默认影子 off：
      prompt/上下文与 V10 逐字节一致，只写影子日志；on 才注入知识参考块）。
    """
    prompt = _quality_prompt_for(
        goal_text, context, rules_path=rules_path, rules=rules,
        repo_root=repo_root, knowledge_root=knowledge_root,
        inject_env=inject_env, inject_at=inject_at,
        inject_log_path=inject_log_path,
        misdecompose_rate=misdecompose_rate)
    if not (hasattr(client, "create_session") and hasattr(client, "chat")):
        legacy_ctx = context or {}
        user_text = str(prompt.get("user", ""))
        marker = "【共脑知识参考"
        if marker in user_text:
            legacy_ctx = dict(legacy_ctx)
            legacy_ctx["knowledge_injection"] = user_text[
                user_text.index(marker):]
        return str(client.decompose(goal_text, legacy_ctx)), prompt
    return decompose_with_prompt(client, prompt), prompt


def install_quality_decompose_hook() -> bool:
    """把 HarnessClient.decompose 接到新质量 prompt（幂等，默认开）。

    真夜跑 orchestrator 直接调 harness.decompose；在规则表加载时（每次分解前
    都会调 load_risk_rules）完成接线，避免改 harness_client.py 本体。
    """
    if not quality_enabled():
        return False
    try:
        from . import harness_client as hc_mod
    except Exception:  # noqa: BLE001
        return False
    cls = hc_mod.HarnessClient
    current = cls.decompose
    if getattr(current, "_beacon_quality_hook", False):
        return True
    original = current

    def _quality_decompose(self, goal_text, context):
        # 只有「构造新 prompt」本身失败才回落旧实现；网络/解析错误按原样抛。
        try:
            prompt = _quality_prompt_for(goal_text, context,
                                         repo_root=_repo_default_root())
        except Exception:  # noqa: BLE001
            if os.environ.get("BEACON_DECOMPOSE_QUALITY_STRICT") == "1":
                raise
            return original(self, goal_text, context)
        return decompose_with_prompt(self, prompt)

    _quality_decompose._beacon_quality_hook = True
    _quality_decompose._beacon_original = original
    cls.decompose = _quality_decompose
    return True


def _run_quality_gate(goal: dict, plan: list, rules: dict,
                      log_file: str | Path, *,
                      repo_root=None, prompt=None) -> dict | None:
    """产草稿后的质量评估（validate_paths 进 evaluate_plan_quality + prompt lint）。

    best-effort：评估失败只记审计，不阻断分解；不改 approval（误拆由
    auto_decompose.process 统一自愈回退人审并计入 healed，与 verify_streak 同口径）。
    """
    if not quality_enabled():
        return None
    try:
        from . import auto_decompose as auto_dec
        qrules = _quality_rules(rules)
        root = Path(repo_root) if repo_root else _repo_default_root()
        stats = auto_dec.evaluate_plan_quality(
            plan, qrules, repo_root=root, prompt=prompt,
            goal_id=str(goal.get("id", "")))
        log_mod.audit(
            log_file, "decompose.quality",
            goal_id=goal.get("id"), ok=bool(stats.get("ok")),
            total=stats.get("total"), invalid=stats.get("invalid"),
            misdecompose_rate=stats.get("misdecompose_rate"),
            prompt_lint_ok=(stats.get("prompt_lint") or {}).get("ok"))
        return stats
    except Exception as exc:  # noqa: BLE001 —— 评估失败不阻断分解
        try:
            log_mod.audit(log_file, "decompose.quality_error",
                          error=str(exc)[:200])
        except OSError:
            pass
        return None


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
                 log_file: str | Path = "beacon.log",
                 *, repo_root=None, prompt=None,
                 quality: bool | None = None) -> list[dict]:
    """把分解计划转成草稿列表（含风险分级与 approval 状态）。

    校验：verify 非空、depends_on 引用存在、拓扑无环。
    T-1061：默认（quality_enabled）附带跑分解质量评估
    （validate_paths / evaluate_plan_quality）；不合格草稿仍保持原 approval，
    由 auto_decompose.process 自愈回退人审并计入 healed（与 verify_streak 口径一致）。
    quality=False 或 BEACON_DECOMPOSE_QUALITY=0 时与旧版完全一致。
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
    run_quality = quality_enabled() if quality is None else bool(quality)
    if run_quality:
        stats = _run_quality_gate(goal, plan, rules, log_file,
                                  repo_root=repo_root, prompt=prompt)
        if stats is not None and drafts:
            # 私有键：write_drafts 落 state 用，不进 frontmatter
            drafts[0]["_quality_stats"] = stats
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
    """落 drafts/：一个草稿一个文件，命名 D-0001-<标题>.md。

    T-1061：若 build_drafts 附带了质量统计（私有键 _quality_stats），同步落
    state/decompose_quality.json（数据根 state/，供审计与连续值守读取）。
    """
    drafts_dir = Path(drafts_dir)
    drafts_dir.mkdir(parents=True, exist_ok=True)
    quality_stats = None
    for draft in drafts:
        if "_quality_stats" in draft:
            quality_stats = draft.pop("_quality_stats")
            break
    written = []
    for draft in drafts:
        path = drafts_dir / f"{draft['id']}-{_slug(draft['title'])}.md"
        path.write_text(draft_frontmatter(draft) + draft["body"],
                        encoding="utf-8")
        written.append(path)
    log_mod.audit(log_file, "drafts.write", count=len(written))
    if quality_stats is not None:
        state_dir = drafts_dir.resolve().parent / "state"
        state_file = state_dir / "decompose_quality.json"
        payload = {
            "updated_at": datetime.now().astimezone().isoformat(
                timespec="seconds"),
            "drafts": len(written),
            "quality": quality_stats,
        }
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            tmp = state_file.with_name(state_file.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, state_file)
            log_mod.audit(log_file, "decompose.quality_state",
                          path=str(state_file),
                          ok=bool(quality_stats.get("ok")),
                          invalid=quality_stats.get("invalid"))
        except OSError as exc:
            log_mod.audit(log_file, "decompose.quality_state_error",
                          error=str(exc)[:200])
    return written


# ---------------------------------------------------------------------------
# 分解入口（默认走 lightharness；可注入 client / plan）
# ---------------------------------------------------------------------------

def decompose(goal_id: str, goals_dir: str | Path,
              repo: str | Path = "beacon", hive_dir: str | Path = "",
              rules_path: str | Path | None = None,
              drafts_dir: str | Path = "drafts",
              log_file: str | Path = "beacon.log",
              client=None, plan: list[dict] | None = None,
              knowledge_root: str | Path | None = None,
              inject_env: dict | None = None,
              inject_at: str | None = None,
              misdecompose_rate: float | None = None) -> list[dict]:
    """分解一个目标 → 草稿列表（并落盘）。

    plan 非 None 时跳过 harness（测试/离线口径）；否则用 client 产计划。
    T-1061：默认用新质量 prompt（auto_decompose.build_quality_prompt）走真分解，
    产草稿后跑 validate_paths / evaluate_plan_quality 并把质量统计落 state。
    """
    goal = goals_mod.show_goal(Path(goals_dir), goal_id)
    rules = load_risk_rules(rules_path)
    context = gather_context(repo, hive_dir, goal.get("title", ""))
    prompt = None
    if plan is None:
        if client is None:
            from . import harness_client as hc_mod
            client = hc_mod.HarnessClient()
        goal_text = f"目标：{goal.get('title')}\n{goal.get('body', '')}"
        if quality_enabled():
            content, prompt = decompose_with_quality_prompt(
                client, goal_text, context, rules_path=rules_path,
                rules=rules, repo_root=repo, knowledge_root=knowledge_root,
                inject_env=inject_env, inject_at=inject_at,
                misdecompose_rate=misdecompose_rate)
        else:
            try:
                from . import knowledge_inject as kinj
                hook = kinj.inject_for_decompose(
                    goal_text,
                    root=knowledge_root if knowledge_root is not None
                    else _default_knowledge_root(repo),
                    env=inject_env, at=inject_at,
                    misdecompose_rate=misdecompose_rate)
                if hook.get("mode") == "on" and hook.get("prompt_addition"):
                    context = {**context,
                               "knowledge_injection": hook["prompt_addition"]}
            except Exception:  # noqa: BLE001 - 注入失败不阻塞分解
                pass
            content = client.decompose(goal_text, context)
        try:
            plan = json.loads(content)
        except json.JSONDecodeError as exc:
            raise DecomposeError(f"分解计划不是合法 JSON：{exc}") from exc
    drafts = build_drafts(goal, plan, rules, log_file,
                          repo_root=repo, prompt=prompt)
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
