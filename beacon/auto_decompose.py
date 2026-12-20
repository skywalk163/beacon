# -*- coding: utf-8 -*-
"""灯台 Beacon · P3-1 自动分解放开（低风险直发 + 置信度门槛 + 误拆自愈）。

规则（均由 config/risk_rules.yaml 配置，不写死）：
- 低风险草稿（risk=low, approval=auto_publish）且 confidence >= confidence_threshold
  → 自动 approved（跳过人审，直接进派活器）；
- 高风险草稿 / need_approval → 一律留人审，不自动发布；
- 低风险但置信度不足 → 回退 need_approval 等人审；
- 误拆自愈：草稿拆错（依赖环 / verify 为空 / 粒度过大：paths/正文/verify
  命令数超阈值）→ 自动回退人审队列（approval=need_approval）+ beacon.log 告警。

误拆率统计口径：
    misdecompose_rate = healed / attempted
    attempted = 自动通道处理过的草稿数（auto_published + escalated + healed）
    验收目标 < 5%（rate 字段同时给出，便于周报/晨报追踪）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from . import decomposer as dec
from . import goals as goals_mod
from . import log as log_mod

HUMAN_QUEUE = dec.APPROVAL_PENDING
AUTO_STATE = dec.APPROVAL_AUTO
APPROVED = dec.APPROVAL_APPROVED
TARGET_MISDECOMPOSE_RATE = 0.05
_DUMP_KEYS = ["id", "goal_id", "title", "repo", "series", "priority",
              "needs", "verify", "depends_on", "paths", "risk",
              "confidence", "approval"]

DEFAULT_ALLOWED_PATH_PREFIXES = [
    "beacon/", "config/", "docs/", "scripts/", "tests/", "drafts/",
    "goals/", "reports/", "README.md",
]
DEFAULT_PROTECTED_PATH_PATTERNS = [
    ".git/", ".env", "secrets/", "id_rsa", "api-key", "credentials",
]

# T-1052 分解质量：prompt 迭代后的 system/user 模板（回放入口见
# replay_with_quality_prompt；harness_client.py 不在本卡可改路径，本模块提供
# 可被 orchestrator 直接复用的 prompt 构造与质量评估）。
QUALITY_SYSTEM_PROMPT = (
    "你是任务分解器。只输出合法 JSON 数组，不要 Markdown 代码围栏，不要解释，"
    "不要调用工具。每张卡必须单一职责、verify 是非空可执行命令、依赖无环；"
    "paths 必须落在仓库允许前缀内，禁止绝对路径/.. 穿越，且不得与已有文件冲突"
    "（若确需改动已有文件，在 body 明确写修改点）。"
)
_QUALITY_PROMPT_CLAUSES = ("JSON 数组", "verify", "depends_on", "paths",
                           "允许", "已有文件冲突", "无环")


def dump_draft(meta: dict, body: str) -> str:
    """草稿写回：在 decomposer 固定键序基础上保留 confidence 等扩展字段。"""
    keys = list(_DUMP_KEYS) + [k for k in meta if k not in _DUMP_KEYS]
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


def load_rules(path: str | Path | None = None) -> dict:
    """加载审批分级表 + P3 置信度/误拆阈值（扩展字段由本模块解析）。"""
    rules_path = Path(path or "config/risk_rules.yaml")
    rules = dec.load_risk_rules(rules_path)
    meta = dec._parse_simple_yaml(
        rules_path.read_text(encoding="utf-8-sig"))

    def _num(key: str, default: float, cast=float):
        try:
            return cast(meta.get(key, default))
        except (TypeError, ValueError):
            return default

    rules["confidence_threshold"] = _num("confidence_threshold", 0.8)
    rules["low_confidence"] = _num("low_risk_confidence", 0.9)
    rules["high_confidence"] = _num("high_risk_confidence", 0.95)
    rules["max_paths_per_draft"] = _num("max_paths_per_draft", 12, int)
    rules["max_body_chars"] = _num("max_body_chars", 6000, int)
    rules["max_verify_commands"] = _num("max_verify_commands", 3, int)
    allowed = _as_list(meta.get("allowed_path_prefixes"))
    rules["allowed_path_prefixes"] = (allowed or
                                      list(DEFAULT_ALLOWED_PATH_PREFIXES))
    protected = _as_list(meta.get("protected_path_patterns"))
    rules["protected_path_patterns"] = (protected or
                                        list(DEFAULT_PROTECTED_PATH_PATTERNS))
    require_new = str(meta.get("require_new_test_files", "true")).strip().lower()
    rules["require_new_test_files"] = require_new not in ("0", "false", "no",
                                                          "off")
    return rules


def _as_list(value) -> list:
    """frontmatter 列表字段读回兼容：'[a, b]' → ['a', 'b']。"""
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("[") and text.endswith("]"):
            return [p.strip() for p in text[1:-1].split(",") if p.strip()]
        return [text] if text else []
    return []


def _verify_commands(verify: str) -> list[str]:
    """把 verify 判据拆成命令条数（换行 / ; / && 分隔）。"""
    import re
    parts = re.split(r"\n+|;|&&", str(verify or ""))
    return [p.strip() for p in parts if p.strip()]


def _normalize_rel_path(raw) -> str | None:
    """归一相对路径；绝对路径/.. 穿越/空路径返回 None（越界）。"""
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or text.startswith("~"):
        return None
    if re.match(r"^[A-Za-z]:/", text):
        return None
    if any(part == ".." for part in text.split("/")):
        return None
    while text.startswith("./"):
        text = text[2:]
    return text


def _repo_root_of(draft: dict, rules: dict, repo_root=None) -> Path | None:
    if repo_root is not None:
        return Path(repo_root)
    if not rules.get("require_new_test_files", True):
        return None
    # 默认用 beacon 仓根（本文件上一级目录的父目录）检查已有 tests 冲突
    return Path(__file__).resolve().parent.parent


def validate_paths(draft: dict, rules: dict, repo_root=None) -> list[str]:
    """path 越界判定：前缀白名单 / 保护路径 / 已有测试文件冲突。"""
    reasons: list[str] = []
    paths = _as_list(draft.get("paths", []))
    allowed = rules.get("allowed_path_prefixes") or \
        DEFAULT_ALLOWED_PATH_PREFIXES
    protected = rules.get("protected_path_patterns") or \
        DEFAULT_PROTECTED_PATH_PATTERNS
    root = _repo_root_of(draft, rules, repo_root)
    require_new = bool(rules.get("require_new_test_files", True))
    for raw in paths:
        norm = _normalize_rel_path(raw)
        if norm is None:
            if "out_of_bounds_path" not in reasons:
                reasons.append("out_of_bounds_path")
            continue
        if not any(norm == prefix.rstrip("/") or norm.startswith(prefix)
                   for prefix in allowed):
            if "out_of_bounds_path" not in reasons:
                reasons.append("out_of_bounds_path")
        if any(pat in norm for pat in protected):
            if "out_of_bounds_path" not in reasons:
                reasons.append("out_of_bounds_path")
        if (require_new and root is not None and norm.startswith("tests/")
                and (root / norm).exists()
                and "existing_test_path_collision" not in reasons):
            reasons.append("existing_test_path_collision")
    return reasons


def _confidence(draft: dict, rules: dict) -> float:
    raw = draft.get("confidence")
    risk = str(draft.get("risk", "high"))
    default = (rules.get("low_confidence", 0.9) if risk == "low"
               else rules.get("high_confidence", 0.95))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = float(default)
    return max(0.0, min(1.0, value))


def has_dependency_cycle(draft_id: str, deps_by_id: dict[str, list]) -> bool:
    """从 draft_id 出发检测依赖环（含自依赖）。"""
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for dep in deps_by_id.get(node, []):
            if dep == node:
                return True
            if dep in deps_by_id and dfs(dep):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return dfs(draft_id)


def validate_draft(draft: dict, deps_by_id: dict[str, list],
                   rules: dict, repo_root=None) -> list[str]:
    """误拆判定：返回原因列表（空 = 合法）。

    口径：verify 空/命令过多 + 依赖环/未知依赖 + 粒度过大（paths/正文）+ 越界
    paths（绝对路径/.. 穿越/不在允许前缀/保护路径/与已有 test 文件冲突）。
    """
    reasons: list[str] = []
    verify = str(draft.get("verify", "") or "").strip()
    if not verify:
        reasons.append("empty_verify")
    elif len(_verify_commands(verify)) > int(
            rules.get("max_verify_commands", 3)):
        reasons.append("too_large_verify")

    paths = _as_list(draft.get("paths", []))
    if len(paths) > int(rules.get("max_paths_per_draft", 12)):
        reasons.append("too_large_paths")

    body = str(draft.get("body", "") or "")
    if len(body) > int(rules.get("max_body_chars", 6000)):
        reasons.append("too_large_body")

    draft_id = str(draft.get("id", ""))
    deps = _as_list(draft.get("depends_on", []))
    for dep in deps:
        if dep not in deps_by_id:
            reasons.append("unknown_dependency")
            break
    if has_dependency_cycle(draft_id, deps_by_id):
        reasons.append("dependency_cycle")
    reasons.extend(validate_paths(draft, rules, repo_root=repo_root))
    return reasons


def _drafts_with_body(drafts_dir: str | Path) -> list[dict]:
    """list_drafts 只回 frontmatter；误拆的「粒度过大」判定还要正文。"""
    drafts = dec.list_drafts(drafts_dir)
    for draft in drafts:
        for path in sorted(Path(drafts_dir).glob(f"{draft['id']}-*.md")):
            _, body = goals_mod.parse_frontmatter(
                path.read_text(encoding="utf-8"))
            draft["body"] = body
            break
    return drafts


def _update_fields(drafts_dir: str | Path, draft_id: str,
                   log_file: str | Path = "beacon.log", **fields) -> dict:
    """改写草稿 frontmatter 字段（写回不丢正文）。"""
    path = None
    for candidate in sorted(Path(drafts_dir).glob(f"{draft_id}-*.md")):
        path = candidate
        break
    if path is None:
        raise dec.DecomposeError(f"草稿不存在：{draft_id}")
    meta, body = goals_mod.parse_frontmatter(
        path.read_text(encoding="utf-8"))
    meta.update(fields)
    path.write_text(dump_draft(meta, body), encoding="utf-8")
    return meta


# ---------------------------------------------------------------------------
# 误拆自愈（看门狗可调用）
# ---------------------------------------------------------------------------

def self_heal(drafts_dir: str | Path, rules_path: str | Path | None = None,
              rules: dict | None = None,
              log_file: str | Path = "beacon.log",
              apply: bool = True, repo_root: str | Path | None = None) -> dict:
    """扫描草稿：误拆（依赖环/verify 空/粒度过大）自动回退人审队列并告警。

    只回退处于自动通道（auto_publish / approved）的草稿；已在人审队列的不重复告警。
    """
    rules = rules or load_rules(rules_path)
    drafts = _drafts_with_body(drafts_dir)
    deps_by_id = {str(d["id"]): _as_list(d.get("depends_on", []))
                  for d in drafts}
    healed: list[dict] = []
    for draft in drafts:
        approval = str(draft.get("approval", ""))
        if approval not in (AUTO_STATE, APPROVED):
            continue
        reasons = validate_draft(draft, deps_by_id, rules,
                                 repo_root=repo_root)
        if not reasons:
            continue
        item = {"draft_id": draft["id"], "reasons": reasons,
                "previous_approval": approval}
        healed.append(item)
        if apply:
            _update_fields(drafts_dir, draft["id"], log_file=log_file,
                           approval=HUMAN_QUEUE)
            log_mod.audit(log_file, "auto_decompose.self_heal",
                          draft_id=draft["id"], reasons=reasons,
                          previous_approval=approval,
                          action_taken="revert_to_need_approval")
    return {"drafts": len(drafts), "healed": healed,
            "alerts": len(healed)}


def watchdog_self_heal(drafts_dir: str | Path,
                       rules_path: str | Path | None = None,
                       rules: dict | None = None,
                       log_file: str | Path = "beacon.log") -> dict:
    """看门狗入口别名：发现误拆自动回退人审队列并告警。"""
    return self_heal(drafts_dir, rules_path=rules_path, rules=rules,
                     log_file=log_file)


# ---------------------------------------------------------------------------
# 自动发布（低风险直发 + 人审拦截）
# ---------------------------------------------------------------------------

def quality_state_path(drafts_dir: str | Path) -> Path:
    """质量统计 state 文件：数据根 state/quality_stats.json。"""
    return Path(drafts_dir).resolve().parent / "state" / "quality_stats.json"


def write_quality_state(drafts_dir: str | Path, result: dict,
                        log_file: str | Path = "beacon.log") -> Path | None:
    """把本轮误拆自愈/质量统计落 state（供 verify_streak/审计读取）。

    字段与 process 返回值/verify_streak 口径一致（healed / attempted / rate）。
    写入失败只记审计，不影响处理结果。
    """
    from datetime import datetime
    path = quality_state_path(drafts_dir)
    payload = {
        "updated_at": datetime.now().astimezone().isoformat(
            timespec="seconds"),
        "drafts": int(result.get("drafts", 0) or 0),
        "attempted": int(result.get("attempted", 0) or 0),
        "auto_published": [item.get("draft_id")
                           for item in result.get("auto_published", [])],
        "escalated": [item.get("draft_id")
                      for item in result.get("escalated", [])],
        "healed": result.get("healed", []),
        "human_review": [item.get("draft_id")
                         for item in result.get("human_review", [])],
        "misdecompose_rate": result.get("misdecompose_rate", 0.0),
        "misdecompose_stats": result.get("misdecompose_stats", {}),
        "target": TARGET_MISDECOMPOSE_RATE,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, path)
        log_mod.audit(log_file, "auto_decompose.quality_state",
                      path=str(path), healed=len(payload["healed"]),
                      attempted=payload["attempted"],
                      rate=payload["misdecompose_rate"])
        return path
    except OSError as exc:
        try:
            log_mod.audit(log_file, "auto_decompose.quality_state_error",
                          error=str(exc)[:200])
        except OSError:
            pass
        return None


def process(drafts_dir: str | Path, rules_path: str | Path | None = None,
            rules: dict | None = None,
            log_file: str | Path = "beacon.log",
            apply: bool = True, repo_root: str | Path | None = None) -> dict:
    """处理一轮草稿：先误拆自愈，再低风险直发 / 高危及低置信留人审。"""
    rules = rules or load_rules(rules_path)
    threshold = float(rules.get("confidence_threshold", 0.8))
    drafts = _drafts_with_body(drafts_dir)
    deps_by_id = {str(d["id"]): _as_list(d.get("depends_on", []))
                  for d in drafts}

    auto_published: list[dict] = []
    escalated: list[dict] = []
    healed: list[dict] = []
    human_review: list[dict] = []

    for draft in drafts:
        draft_id = str(draft["id"])
        approval = str(draft.get("approval", ""))
        risk = str(draft.get("risk", "high"))

        # 1) 误拆自愈：自动通道里的坏草稿回退人审并告警
        if approval in (AUTO_STATE, APPROVED):
            reasons = validate_draft(draft, deps_by_id, rules,
                                     repo_root=repo_root)
            if reasons:
                healed.append({"draft_id": draft_id, "reasons": reasons,
                               "previous_approval": approval})
                if apply:
                    _update_fields(drafts_dir, draft_id, log_file=log_file,
                                   approval=HUMAN_QUEUE)
                    log_mod.audit(log_file, "auto_decompose.self_heal",
                                  draft_id=draft_id, reasons=reasons,
                                  previous_approval=approval,
                                  action_taken="revert_to_need_approval")
                continue

        # 2) 只自动处理「低风险 + auto_publish」；其余留人审/已批不动
        if approval != AUTO_STATE or risk != "low":
            if approval == AUTO_STATE and risk != "low":
                # 高风险草稿被错误标成 auto_publish：强制拦回人审队列
                human_review.append({"draft_id": draft_id, "risk": risk,
                                     "approval": HUMAN_QUEUE,
                                     "reason": "high_risk"})
                if apply:
                    _update_fields(drafts_dir, draft_id, log_file=log_file,
                                   approval=HUMAN_QUEUE)
                    log_mod.audit(log_file, "auto_decompose.high_risk_hold",
                                  draft_id=draft_id, risk=risk)
            elif approval in (AUTO_STATE, HUMAN_QUEUE):
                human_review.append({"draft_id": draft_id, "risk": risk,
                                     "approval": approval,
                                     "reason": "high_risk" if risk != "low"
                                     else "human_queue"})
            continue

        confidence = _confidence(draft, rules)
        if confidence < threshold:
            item = {"draft_id": draft_id, "confidence": confidence,
                    "threshold": threshold, "reason": "low_confidence"}
            escalated.append(item)
            human_review.append({"draft_id": draft_id, "risk": risk,
                                 "approval": HUMAN_QUEUE,
                                 "reason": "low_confidence"})
            if apply:
                _update_fields(drafts_dir, draft_id, log_file=log_file,
                               approval=HUMAN_QUEUE,
                               confidence=confidence)
                log_mod.audit(log_file, "auto_decompose.escalate",
                              draft_id=draft_id, confidence=confidence,
                              threshold=threshold)
            continue

        # 低风险 + 置信度达标 → 自动发布（跳过人审）
        item = {"draft_id": draft_id, "confidence": confidence,
                "threshold": threshold}
        auto_published.append(item)
        if apply:
            _update_fields(drafts_dir, draft_id, log_file=log_file,
                           approval=APPROVED, confidence=confidence)
            log_mod.audit(log_file, "auto_decompose.auto_publish",
                          draft_id=draft_id, confidence=confidence,
                          threshold=threshold)

    attempted = len(auto_published) + len(escalated) + len(healed)
    rate = round(len(healed) / attempted, 4) if attempted else 0.0
    result = {
        "drafts": len(drafts),
        "attempted": attempted,
        "auto_published": auto_published,
        "escalated": escalated,
        "healed": healed,
        "human_review": human_review,
        "misdecompose_rate": rate,
        "misdecompose_stats": {
            "healed": len(healed),
            "attempted": attempted,
            "rate": rate,
            "target": TARGET_MISDECOMPOSE_RATE,
            "formula": "healed / (auto_published + escalated + healed)",
        },
        "applied": apply,
    }
    if apply:
        result["quality_state"] = str(quality_state_path(drafts_dir))
        write_quality_state(drafts_dir, result, log_file=log_file)
    return result


def auto_publish(drafts_dir: str | Path, rules_path: str | Path | None = None,
                 rules: dict | None = None,
                 log_file: str | Path = "beacon.log",
                 apply: bool = True) -> dict:
    """process 的语义别名：低风险直发 / 高危及低置信人审 / 误拆自愈。"""
    return process(drafts_dir, rules_path=rules_path, rules=rules,
                   log_file=log_file, apply=apply)


# ---------------------------------------------------------------------------
# T-1052 分解质量闭环：prompt 构造 / 回放 / 质量评估 / 负例提示
# ---------------------------------------------------------------------------

def build_quality_prompt(goal_text: str, context: dict | None = None,
                         rules: dict | None = None,
                         repo_root: str | Path | None = None) -> dict:
    """构造迭代后的分解 prompt（system/user），返回 {"system", "user"}。"""
    rules = rules or load_rules()
    allowed = rules.get("allowed_path_prefixes") or \
        DEFAULT_ALLOWED_PATH_PREFIXES
    proposed_tests = sorted({str(Path(p).relative_to(repo_root)).replace(
        os.sep, "/") for p in Path(repo_root).glob("tests/test_*.py")}) \
        if repo_root and Path(repo_root).exists() else []
    ctx = dict(context or {})
    if proposed_tests and "existing_tests" not in ctx:
        ctx["existing_tests"] = proposed_tests[:80]
    ctx_text = json.dumps(ctx, ensure_ascii=False)
    user = (
        f"目标：\n{goal_text}\n\n"
        "请只输出一个合法 JSON 数组，按目标实际需要拆卡（不得机械凑固定张数）。"
        "每项字段：title(中文简短且单一职责)、repo(\"beacon\")、"
        "series(\"beacon-night\")、priority(\"P2\")、"
        "needs(数组，只能从 code/docs/verify/python/pytest 选)、"
        "verify(字符串，非空可执行命令，固定 python -m pytest -q tests/test_<英文小写>.py)、"
        "depends_on(空数组 [] 或前置卡的 title 数组，有顺序依赖必须填写)、"
        f"paths(数组，相对路径且只能落在允许前缀 {allowed} 内，禁止绝对路径与 ..；"
        "不得与已有文件冲突——若仓库已有同名 tests 文件，改用新的独立文件名，"
        "确需修改已有文件则在 body 写清修改点)、"
        "body(字符串，写清改动点/断言/不做什么)。"
        "每张卡必须有独立新 tests/test_<英文小写>.py 作为 verify 目标且与 paths 一致；"
        "禁止重复标题、依赖环和粒度过大（paths<=12、body<=6000、verify<=3 条）。\n"
        + (f"仓库上下文：{ctx_text}" if ctx else "")
        + "\n直接输出 JSON 数组。"
    )
    return {"system": QUALITY_SYSTEM_PROMPT, "user": user}


def prompt_quality_lint(prompt: dict | str,
                        rules: dict | None = None) -> dict:
    """检查 prompt 是否包含质量约束（坏 prompt 反证必须不过）。"""
    if isinstance(prompt, dict):
        text = f"{prompt.get('system', '')}\n{prompt.get('user', '')}"
    else:
        text = str(prompt or "")
    missing = [clause for clause in _QUALITY_PROMPT_CLAUSES
               if clause not in text]
    return {"ok": not missing, "missing": missing}


def replay_with_quality_prompt(goal_text: str, transport, *,
                               context: dict | None = None,
                               rules_path: str | Path | None = None,
                               rules: dict | None = None,
                               repo_root: str | Path | None = None,
                               prompt: dict | None = None) -> list:
    """用新 prompt 走 HarnessClient 协议回放（注入 transport，不花钱）。

    返回解析后的计划 list；网络/解析失败抛 DecomposeError。
    """
    from . import harness_client as hc_mod
    rules = rules or load_rules(rules_path)
    prompt = prompt or build_quality_prompt(goal_text, context, rules,
                                            repo_root=repo_root)
    client = hc_mod.HarnessClient(
        base_url="http://replay.invalid", model="replay-model", token="",
        env={}, transport=transport)
    try:
        session = client.create_session(
            "beacon-decompose-quality",
            **{"模式": "minimal", "权限预设": "全拒绝"})
        session_id = str(session.get("id") or session.get("session_id")
                         or "")
        if not session_id:
            raise dec.DecomposeError(f"回放建会话失败：{session!r}")
        message = client.chat(
            session_id,
            [{"role": "system", "content": prompt["system"]},
             {"role": "user", "content": prompt["user"]}],
            preset="minimal", **{"权限预设": "全拒绝"})
        content = str(message.get("content") or "")
        return hc_mod.HarnessClient._parse_plan(content)
    except dec.DecomposeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise dec.DecomposeError(f"回放分解失败：{exc}") from exc


def evaluate_plan_quality(plan: list, rules: dict | None = None, *,
                          repo_root: str | Path | None = None,
                          expected_risks: dict | None = None,
                          prompt: dict | str | None = None,
                          goal_id: str = "G-replay") -> dict:
    """回放质量评估：误拆率口径与 verify_streak 一致（process 实测值）。"""
    rules = rules or load_rules()
    prompt_lint = prompt_quality_lint(prompt, rules) if prompt is not None \
        else {"ok": True, "missing": []}
    items: list[dict] = []
    classification_total = 0
    classification_correct = 0
    build_error = ""
    drafts: list[dict] = []
    if isinstance(plan, list) and plan:
        try:
            drafts = dec.build_drafts({"id": goal_id, "title": "质量回放"},
                                      plan, rules, quality=False)
        except Exception as exc:  # noqa: BLE001 - 计划结构非法时逐项宽松评估
            build_error = str(exc)
            title_to_id: dict[str, str] = {}
            for idx, task in enumerate(plan, start=1):
                if isinstance(task, dict) and str(task.get("title", "")).strip():
                    title_to_id.setdefault(str(task["title"]).strip(),
                                           f"D-{idx:04d}")
            for idx, task in enumerate(plan, start=1):
                item = task if isinstance(task, dict) else {}
                deps = []
                for dep in _as_list(item.get("depends_on", [])):
                    deps.append(title_to_id.get(str(dep).strip(),
                                                str(dep).strip()))
                risk = dec.classify_risk(item, rules)
                drafts.append({
                    "id": title_to_id.get(str(item.get("title", "")).strip(),
                                          f"D-{idx:04d}"),
                    "goal_id": goal_id,
                    "title": str(item.get("title", "") or f"第 {idx} 项"),
                    "verify": str(item.get("verify", "") or ""),
                    "depends_on": deps,
                    "paths": list(item.get("paths", []) or []),
                    "body": str(item.get("body", "") or ""),
                    "risk": risk,
                    "approval": (dec.APPROVAL_AUTO if risk == "low"
                                 else dec.APPROVAL_PENDING),
                })
    else:
        return {
            "ok": False, "prompt_lint": prompt_lint, "plan_valid": False,
            "error": "分解计划不是非空数组", "total": 0, "invalid": 0,
            "misdecompose_stats": {
                "healed": 0, "attempted": 0, "rate": 1.0,
                "target": TARGET_MISDECOMPOSE_RATE,
                "formula": "healed / (auto_published + escalated + healed)"},
            "misdecompose_rate": 1.0, "classification_accuracy": 0.0,
            "items": [],
        }
    deps_by_id = {str(d["id"]): _as_list(d.get("depends_on", []))
                  for d in drafts}
    for draft in drafts:
        reasons = validate_draft(draft, deps_by_id, rules,
                                 repo_root=repo_root)
        risk = str(draft.get("risk", "high"))
        expected = None
        if expected_risks:
            expected = expected_risks.get(str(draft.get("title", "")))
        classification_ok = None
        if expected is not None:
            classification_total += 1
            classification_ok = (risk == expected)
            if classification_ok:
                classification_correct += 1
        items.append({
            "id": draft.get("id"), "title": draft.get("title"),
            "risk": risk, "expected_risk": expected,
            "classification_ok": classification_ok,
            "paths": list(draft.get("paths") or []),
            "depends_on": list(draft.get("depends_on") or []),
            "valid": not reasons, "reasons": reasons,
        })
    if not build_error:
        with tempfile.TemporaryDirectory(prefix="beacon_quality_") as td:
            drafts_dir = Path(td) / "drafts"
            dec.write_drafts(drafts_dir, drafts, log_file=Path(td) / "q.log")
            result = process(
                drafts_dir, rules=rules, log_file=Path(td) / "q.log",
                apply=False,
                repo_root=repo_root or Path(__file__).resolve().parent.parent)
        stats = result.get("misdecompose_stats") or {}
    else:
        # 结构非法（空 verify/环/重名等）无法 build_drafts：按同一公式估算
        auto_pub = sum(1 for i in items
                       if i["valid"] and i["risk"] == "low")
        healed = sum(1 for i in items if not i["valid"] and i["risk"] == "low")
        attempted = auto_pub + healed
        rate = round(healed / attempted, 4) if attempted else 1.0
        stats = {
            "healed": healed,
            "attempted": attempted,
            "rate": rate,
            "target": TARGET_MISDECOMPOSE_RATE,
            "formula": "healed / (auto_published + escalated + healed)",
        }
    rate = float(stats.get("rate", 0.0))
    accuracy = (classification_correct / classification_total
                if classification_total else 1.0)
    ok = bool(prompt_lint.get("ok")) and rate < TARGET_MISDECOMPOSE_RATE \
        and accuracy == 1.0 and all(i["valid"] for i in items)
    return {
        "ok": ok,
        "prompt_lint": prompt_lint,
        "plan_valid": not build_error,
        "build_error": build_error,
        "total": len(drafts),
        "invalid": sum(1 for i in items if not i["valid"]),
        "misdecompose_stats": stats,
        "misdecompose_rate": rate,
        "classification_accuracy": round(accuracy, 4),
        "classification_correct": classification_correct,
        "classification_total": classification_total,
        "items": items,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="灯台 Beacon · 自动分解（低风险直发 + 误拆自愈）")
    parser.add_argument("--drafts", default="drafts")
    parser.add_argument("--rules", default=None)
    parser.add_argument("--log-file", default="beacon.log")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = process(args.drafts, rules_path=args.rules,
                         log_file=args.log_file, apply=not args.dry_run)
    except dec.DecomposeError as exc:
        print(f"[auto_decompose] 失败：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())