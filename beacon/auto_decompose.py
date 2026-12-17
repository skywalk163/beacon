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
import sys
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
                   rules: dict) -> list[str]:
    """误拆判定：返回原因列表（空 = 合法）。"""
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
              apply: bool = True) -> dict:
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
        reasons = validate_draft(draft, deps_by_id, rules)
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

def process(drafts_dir: str | Path, rules_path: str | Path | None = None,
            rules: dict | None = None,
            log_file: str | Path = "beacon.log",
            apply: bool = True) -> dict:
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
            reasons = validate_draft(draft, deps_by_id, rules)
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
    return {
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


def auto_publish(drafts_dir: str | Path, rules_path: str | Path | None = None,
                 rules: dict | None = None,
                 log_file: str | Path = "beacon.log",
                 apply: bool = True) -> dict:
    """process 的语义别名：低风险直发 / 高危及低置信人审 / 误拆自愈。"""
    return process(drafts_dir, rules_path=rules_path, rules=rules,
                   log_file=log_file, apply=apply)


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