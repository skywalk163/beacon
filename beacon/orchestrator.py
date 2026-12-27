# -*- coding: utf-8 -*-
"""灯台 Beacon · 真环境夜跑编排器（V-1）。

把已有六件串成一次可运行流程：
    goals → decomposer → (auto_decompose | 人审 approve) → dispatcher
          → watchdog → closer → report

对外暴露：
- run_once(...)  跑一轮；dry_run=True 时只读真服务状态、零写副作用
                 （不发卡、不建会话、不写记忆、不改目标/草稿/报告/状态文件）
- run_night(...) 夜跑入口：先做真服务连通性预检（report.ok=False 直接拒绝启动），
                 再循环 run_once 直到目标收口 / 无可推进工作 / 到达轮次或时限

所有 provider 均可依赖注入：
- harness           分解会话（默认 harness_client.HarnessClient 真服务）
- hive_runner       hive 子进程 runner（默认真 subprocess，派活/看门狗/收口共用）
- poster            lightmem 沉淀（默认 closer._default_poster 真 POST）
- context_provider  分解前上下文（默认 decomposer.gather_context）
- preflight_check   连通性预检（默认 preflight.run_preflight）

令牌只从环境变量读取：
- BEACON_HARNESS_TOKEN / BEACON_LIGHTMEM_TOKEN
- 任何 token 值都不会写进报告、日志或状态文件。
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from . import access_control as ac_mod
from . import auto_decompose as auto_dec_mod
from . import circuit_breaker as cb_mod
from . import closer as closer_mod
from . import config as cfg_mod
from . import decomposer as dec_mod
from . import approval as approval_mod
from . import dispatcher as disp_mod
from . import goals as goals_mod
from . import harness_client as hc_mod
from . import ledger as ledger_mod
from . import llm_client as llm_mod
from . import log as log_mod
from . import preflight as preflight_mod
from . import report as report_mod
from . import watchdog as wd_mod
from . import workflow_runner as wf_runner_mod

# 在途状态（看门狗 / 夜跑空闲判定用）
IN_FLIGHT_STATES = ("assigned", "claimed", "in_progress", "doing", "running",
                    "submitted")
P0_MIN_CARDS = 5

# T-1110：目标无 owner 时的系统 actor（收口读目标闸门主体）
SYSTEM_ACTOR = "beacon"


class OrchestratorError(RuntimeError):
    """编排器运行失败。"""


# ---------------------------------------------------------------------------
# 默认依赖
# ---------------------------------------------------------------------------

def _default_hive_runner(cmd: list[str], cwd: str | Path,
                         timeout: float = 120.0):
    return subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
        timeout=timeout, encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _merge_config(config: dict | None) -> dict:
    if config is None:
        return cfg_mod.load_config()
    merged = dict(cfg_mod.DEFAULTS)
    merged.update(config)
    return merged


def _resolve(base: Path, value) -> Path:
    path = Path(str(value))
    return path if path.is_absolute() else base / path


def _resolve_config_file(root: Path, value) -> Path:
    """配置/规则文件：优先 root 下，其次包所在仓根（测试 tmp root 时兜底）。"""
    candidate = _resolve(root, value)
    if candidate.exists():
        return candidate
    fallback = _resolve(Path(__file__).resolve().parent.parent, value)
    return fallback if fallback.exists() else candidate


def _env_url(config: dict, key: str, env_keys: tuple[str, ...],
             default: str) -> str:
    value = str(config.get(key) or "").strip()
    if value:
        return value.rstrip("/")
    for env_key in env_keys:
        value = str(os.environ.get(env_key) or "").strip()
        if value:
            return value.rstrip("/")
    return default.rstrip("/")


def _as_bool(value, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _as_list(value) -> list:
    """frontmatter 列表字段读回兼容：'[a, b]' → ['a', 'b']。"""
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        return list(value)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("[") and text.endswith("]"):
            return [p.strip() for p in text[1:-1].split(",") if p.strip()]
        return [text] if text else []
    return []


def _normalize_draft(draft: dict) -> dict:
    """草稿 frontmatter 读回后把列表字段归一成真 list（派活命令拼参用）。"""
    normalized = dict(draft)
    for key in ("needs", "depends_on", "paths"):
        normalized[key] = _as_list(draft.get(key, []))
    return normalized


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _state_file_path(root: Path, state_path=None) -> Path:
    return Path(state_path) if state_path else root / "state" / "orchestrator.json"


def _load_state(path: Path) -> dict:
    state = {"published": {}, "closed": []}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
    if not isinstance(state.get("published"), dict):
        state["published"] = {}
    if not isinstance(state.get("closed"), list):
        state["closed"] = []
    return state


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def _goal_has_drafts(drafts_dir: Path, goal_id: str) -> bool:
    for draft in dec_mod.list_drafts(drafts_dir):
        if str(draft.get("goal_id", "")) == goal_id:
            return True
    return False


def _goal_guard_resource(goal: dict, goal_id: str) -> dict:
    """收口闸门资源：目标 id + 目标自带 org/team（缺失时只做 RBAC）。"""
    resource = {"kind": "goal", "id": goal_id}
    for key in ("org", "team"):
        value = str((goal or {}).get(key) or "").strip()
        if value:
            resource[key] = value
    return resource


def _guard_goal_close(goal_id: str, goals_dir: Path, *,
                      log_file, audit: bool = True) -> dict:
    """收口前读目标闸门：actor 取目标 owner，无 owner 用系统 actor。"""
    goal: dict = {}
    if goal_id:
        try:
            goal = goals_mod.show_goal(goals_dir, goal_id)
        except goals_mod.GoalError:
            goal = {"id": goal_id}
    actor = str(goal.get("owner") or "").strip() or SYSTEM_ACTOR
    return ac_mod.guard_read_goal(
        actor, _goal_guard_resource(goal, goal_id), log_file=log_file,
        audit=audit)


def _collect_rejected_feedback(card_ids, *, results_dir, goals_dir, root_path,
                               endpoint, token, poster, env,
                               log_file) -> list[dict]:
    """T-1112：看门狗判失败的卡 → 引用知识条目写 rejected 反馈（best-effort）。"""
    out: list[dict] = []
    for card_id in card_ids:
        try:
            result = closer_mod.read_result(results_dir, card_id)
        except Exception:  # noqa: BLE001 —— 结果损坏按无引用处理
            result = {}
        goal_id = str((result or {}).get("goal_id", ""))
        goal: dict = {}
        if goal_id:
            try:
                goal = goals_mod.show_goal(goals_dir, goal_id)
            except goals_mod.GoalError:
                goal = {"id": goal_id}
        out.append(closer_mod.feedback_for_card(
            card_id, "rejected", root=root_path, result=result, goal=goal,
            endpoint=endpoint, token=token, poster=poster, env=env,
            log_file=log_file))
    return out


def _resolve_ledger_path(root: Path, config: dict,
                         env: dict | None = None) -> Path:
    """账本路径：配置 ledger_path（或 BEACON_LEDGER_PATH）优先，
    缺省指向数据根 ledger.jsonl（T-1060）。"""
    raw = str(config.get("ledger_path") or "").strip()
    if not raw and env:
        raw = str(env.get("BEACON_LEDGER_PATH") or "").strip()
    if not raw:
        return root / "ledger.jsonl"
    path = Path(raw)
    return path if path.is_absolute() else root / path


def _record_decompose_usage(ledger_path: Path, goal_id: str,
                            usage_records: list, *,
                            log_file: Path) -> list[dict]:
    """把分解阶段捕获的网关 usage 落成 card_usage（best-effort）。

    失败只写审计告警、不抛出：落账是增强步骤，绝不阻断分解主流程。
    """
    written: list[dict] = []
    for record in usage_records or []:
        payload = record.get("usage") if isinstance(record, dict) else None
        if not isinstance(payload, dict) or not payload:
            continue
        model = str(record.get("model") or payload.get("model") or "")
        response: dict = {"usage": dict(payload)}
        if model:
            response["model"] = model
        try:
            written.append(ledger_mod.record_gateway_usage(
                ledger_path, goal_id, response,
                session_id=f"decompose:{goal_id}", agent="beacon",
                model=model or None, goal_id=goal_id))
        except Exception as exc:  # noqa: BLE001 —— 落账失败不阻断分解
            try:
                log_mod.audit(log_file, "orchestrator.ledger_failed",
                              level="warning", goal_id=goal_id,
                              error=str(exc)[:200])
            except OSError:
                pass
    return written


# ---------------------------------------------------------------------------
# 各阶段
# ---------------------------------------------------------------------------

def _decompose_goal(goal: dict, *, harness, context_provider,
                    rules_path: Path, drafts_dir: Path,
                    log_file: Path, max_paths: int | None = None) -> list[dict]:
    rules = dec_mod.load_risk_rules(rules_path)
    context = context_provider(goal) if context_provider else {}
    goal_text = f"目标：{goal.get('title', '')}\n{goal.get('body', '')}"
    content = harness.decompose(goal_text, context)
    if isinstance(content, (list, tuple)):
        plan = list(content)
    else:
        try:
            plan = json.loads(content)
        except (TypeError, json.JSONDecodeError) as exc:
            raise dec_mod.DecomposeError(
                f"分解计划不是合法 JSON：{exc}") from exc
    if max_paths:
        plan = list(plan)[:int(max_paths)]
    drafts = dec_mod.build_drafts(goal, plan, rules, log_file)
    dec_mod.write_drafts(drafts_dir, drafts, log_file)
    return drafts


def _watchdog_stage(hive_dir: str | Path, rules: dict, *,
                    runner, log_file: Path, dry_run: bool,
                    now=None, auto_allowed=None) -> dict:
    """看门狗一轮：fetch_status → evaluate →（非 dry-run 才写审计日志）。

    auto_allowed: 可调用对象；返回 False（熔断打开）时 gc/重排动作被拦截，
    只记录 actions 供观测，不落自动动作审计。
    """
    cards = wd_mod.fetch_status(hive_dir, runner=runner)
    actions: list[dict] = []
    by_reason: dict[str, int] = {}
    blocked: list[dict] = []
    for card in cards:
        verdict = wd_mod.evaluate(card, rules, now=now)
        if verdict["action"] == wd_mod.ACT_OK:
            continue
        actions.append(verdict)
        key = verdict["reason"] or "other"
        by_reason[key] = by_reason.get(key, 0) + 1
        allowed = True if auto_allowed is None else bool(auto_allowed())
        if (not allowed
                and verdict["action"] in (wd_mod.ACT_GC, wd_mod.ACT_REQUEUE,
                                          wd_mod.ACT_RELEASE)):
            blocked.append(verdict)
            continue
        if not dry_run:
            log_mod.audit(log_file, "watchdog." + verdict["reason"],
                          card=verdict["card"],
                          detail=verdict["detail"][:120])
            if verdict["action"] in (wd_mod.ACT_GC, wd_mod.ACT_RELEASE):
                log_mod.audit(
                    log_file, "watchdog.gc_grace", card=verdict["card"],
                    grace_seconds=int(rules.get("gc_grace_seconds", 60)))
    in_flight = [str(c.get("id"))
                 for c in cards
                 if str(c.get("state", "")).strip().lower()
                 in IN_FLIGHT_STATES]
    return {
        "actions": actions,
        "summary": {
            "total": len(cards),
            "acted": len(actions) - len(blocked),
            "by_reason": by_reason,
        },
        "cards_total": len(cards),
        "in_flight": in_flight,
        "read_only": bool(dry_run),
        "circuit_blocked": blocked,
    }


# ---------------------------------------------------------------------------
# run_once
# ---------------------------------------------------------------------------

def run_once(config: dict | None = None, *,
             root: str | Path | None = None,
             dry_run: bool = False,
             harness=None,
             hive_runner=None,
             poster=None,
             context_provider=None,
             preflight: dict | None = None,
             state_path: str | Path | None = None,
             now=None,
             circuit_breaker=None,
             workflow=None) -> dict:
    """跑一轮完整编排；dry_run=True 时只读、零写副作用。

    workflow（可选）：workflow.yaml 路径 / 应用记录 / 内联 workflow dict。
    传入时按七阶段开关与参数决定 decompose/approve/dispatch/watchdog/close/report
    是否执行及参数；不传时行为与 V10 逐字节一致（默认全开）。
    """
    root_path = Path(root) if root else Path(__file__).resolve().parent.parent
    config = _merge_config(config)
    env = dict(os.environ)

    goals_dir = _resolve(root_path, config.get("goals_dir", "goals"))
    drafts_dir = _resolve(root_path, config.get("drafts_dir", "drafts"))
    results_dir = _resolve(root_path, config.get("results_dir", "results"))
    report_path = _resolve(root_path, config.get("daily_report",
                                                 "reports/daily.md"))
    log_file = _resolve(root_path, config.get("log_file", "beacon.log"))
    ledger_path = _resolve_ledger_path(root_path, config, env)
    # T-1336：发布台账（防重复门禁的持久化记录，独立于 orchestrator.json）
    publish_ledger_path = _resolve(
        root_path, config.get("publish_ledger", "state/publish_ledger.json"))
    dedupe_enabled = _as_bool(config.get("publish_dedupe", True), True)
    dedupe_force = _as_bool(config.get("publish_dedupe_force", False), False)
    agents_csv = _resolve_config_file(
        root_path, config.get("agents_csv", "config/agents.csv"))
    rules_path = _resolve_config_file(
        root_path, config.get("risk_rules", "config/risk_rules.yaml"))

    # 熔断器（T-0969）：文件持久化在 state/circuit_breaker.json，跨轮/重启有效
    if circuit_breaker is None:
        circuit_state_path = root_path / "state" / "circuit_breaker.json"
        circuit_breaker = cb_mod.CircuitBreaker.from_config(
            config, state_path=circuit_state_path, log_file=log_file,
            snapshot_dir=circuit_state_path.parent)

    hive_dir_raw = str(config.get("hive_dir") or "").strip()
    if hive_dir_raw:
        hive_dir = _resolve(root_path, hive_dir_raw)
    else:
        hive_dir = preflight_mod.resolve_hive_dir(config, root=root_path,
                                                  env=env)
    if str(hive_dir) == "":
        hive_dir = Path(".")

    harness_url = _env_url(
        config, "harness_url", ("BEACON_HARNESS_URL",),
        preflight_mod.DEFAULT_HARNESS_URL)
    lightmem_url = _env_url(
        config, "lightmem_url",
        ("BEACON_LIGHTMEM_URL", "LIGHTMEM_BASE_URL"),
        preflight_mod.DEFAULT_LIGHTMEM_URL)

    if hive_runner is None:
        hive_runner = _default_hive_runner
    if harness is None:
        harness = hc_mod.HarnessClient(base_url=harness_url)
    if poster is None:
        poster = closer_mod._default_poster
    if context_provider is None:
        def context_provider(goal):  # noqa: ANN001
            return dec_mod.gather_context(
                root_path, hive_dir, str(goal.get("title", "")))

    lightmem_token = (env.get(preflight_mod.LIGHTMEM_TOKEN_ENV)
                      or env.get("LIGHTMEM_TOKEN") or "")

    state_file = _state_file_path(root_path, state_path)
    state = _load_state(state_file)
    published_map: dict = state.setdefault("published", {})
    closed_list: list = state.setdefault("closed", [])
    # T-1112：已写 rejected 反馈的卡（防同一失败卡多轮重复降权）
    feedback_rejected: list = list(state.get("feedback_rejected") or [])

    errors: list[dict] = []

    def _record_error(stage: str, exc: Exception, **extra) -> None:
        item = {"stage": stage, "error": str(exc), **extra}
        errors.append(item)
        if not dry_run:
            try:
                log_mod.audit(log_file, "orchestrator.error", stage=stage,
                              error=str(exc)[:200], **extra)
            except OSError:
                pass
            try:
                circuit_breaker.record_failure(
                    f"{stage}: {str(exc)[:160]}")
            except Exception:  # noqa: BLE001 —— 熔断记账失败不覆盖原错误
                pass

    # T-1173：可选 workflow 驱动（不传 = wf None，后续每处都走原 V10 分支）
    wf = None
    if workflow is not None:
        wf = wf_runner_mod.load_workflow(workflow)

    def _wf_stage_on(name: str) -> bool:
        return True if wf is None else wf_runner_mod.stage_enabled(wf, name)

    def _wf_params(name: str) -> dict:
        return {} if wf is None else wf_runner_mod.stage_params(wf, name)

    active_goals = goals_mod.list_goals(goals_dir, status="active")
    if wf is not None:
        if not _wf_stage_on("goal"):
            active_goals = []
        else:
            try:
                max_goals = int(_wf_params("goal").get("max") or 0)
            except (TypeError, ValueError):
                max_goals = 0
            if max_goals > 0:
                active_goals = active_goals[:max_goals]

    # -- 1) 分解（目标 → 草稿）------------------------------------------
    decompose_info = {"planned": [], "decomposed": [], "skipped": [],
                      "errors": []}
    decompose_disabled = wf is not None and not _wf_stage_on("decompose")
    decompose_max_paths = None
    if decompose_disabled:
        decompose_info["skipped"].append(
            {"stage": "decompose", "reason": "workflow_stage_disabled"})
        decompose_info["disabled"] = True
    elif wf is not None:
        try:
            decompose_max_paths = int(
                _wf_params("decompose").get("max_paths") or 0) or None
        except (TypeError, ValueError):
            decompose_max_paths = None
    for goal in ([] if decompose_disabled else active_goals):
        goal_id = str(goal.get("id", ""))
        if not goal_id:
            continue
        if not _as_bool(goal.get("auto_decompose", True), True):
            decompose_info["skipped"].append(
                {"goal_id": goal_id, "reason": "auto_decompose_disabled"})
            continue
        if _goal_has_drafts(drafts_dir, goal_id):
            decompose_info["skipped"].append(
                {"goal_id": goal_id, "reason": "drafts_exist"})
            continue
        if dry_run:
            decompose_info["planned"].append(
                {"goal_id": goal_id, "title": str(goal.get("title", ""))})
            continue
        try:
            with llm_mod.capture_usage() as usage_records:
                drafts = _decompose_goal(
                    goal, harness=harness, context_provider=context_provider,
                    rules_path=rules_path, drafts_dir=drafts_dir,
                    log_file=log_file, max_paths=decompose_max_paths)
            ledger_entries = _record_decompose_usage(
                ledger_path, goal_id, usage_records, log_file=log_file)
            decompose_info["decomposed"].append(
                {"goal_id": goal_id, "count": len(drafts),
                 "draft_ids": [str(d.get("id")) for d in drafts],
                 "usage_entries": len(ledger_entries)})
        except Exception as exc:  # noqa: BLE001
            decompose_info["errors"].append(
                {"goal_id": goal_id, "error": str(exc)})
            _record_error("decompose", exc, goal_id=goal_id)

    # -- 2) 审批（低风险直发 / 高风险留人审；可关）-----------------------
    auto_enabled = _as_bool(
        config.get("auto_decompose",
                   os.environ.get("BEACON_AUTO_DECOMPOSE", "1")), True)
    approve_wf_off = wf is not None and not _wf_stage_on("approve")
    approve_human_only = (wf is not None and not approve_wf_off
                          and _wf_params("approve").get("mode") == "human")
    if approve_wf_off:
        approve_info = {"skipped": True, "reason": "workflow_stage_disabled"}
    elif approve_human_only:
        approve_info = {"skipped": True,
                        "reason": "workflow_approve_mode_human"}
    elif not auto_enabled:
        approve_info = {"skipped": True,
                        "reason": "auto_decompose_disabled"}
    elif not circuit_breaker.allow_auto():
        approve_info = {"skipped": True, "reason": "circuit_open"}
    else:
        try:
            # dry-run 用 apply=False：只读判定，不改草稿、不写审计
            approve_info = auto_dec_mod.process(
                drafts_dir, rules_path=rules_path, log_file=log_file,
                apply=not dry_run)
            approve_info["dry_run"] = bool(dry_run)
        except Exception as exc:  # noqa: BLE001
            approve_info = {"skipped": True, "error": str(exc)}
            _record_error("approve", exc)

    # -- 3) 派活（approved 草稿 → hive 卡片）----------------------------
    dispatch_disabled = wf is not None and not _wf_stage_on("dispatch")
    dispatch_limit = None
    if wf is not None and not dispatch_disabled:
        dp = _wf_params("dispatch")
        try:
            dispatch_limit = int(dp.get("max_concurrency") or 0) or None
        except (TypeError, ValueError):
            dispatch_limit = None
        if dp.get("strategy") == "serial":
            dispatch_limit = 1 if dispatch_limit is None \
                else min(dispatch_limit, 1)
    if dispatch_disabled:
        dispatch_info = {"planned": [], "published": [], "errors": [],
                         "skipped": True, "reason": "workflow_stage_disabled"}
        pending_approval = 0
    else:
        dispatch_info = {"planned": [], "published": [], "errors": [],
                         "deduped": [], "skipped_duplicate": []}
        try:
            pending_approval = approval_mod.count_pending(drafts_dir)
        except Exception as exc:  # noqa: BLE001
            pending_approval = 0
            _record_error("approval.pending", exc)
        dispatch_info["pending_approval"] = pending_approval
        # T-1336：只读扫描 hive tasks/ 存量活跃卡，供跨批防重复门禁比对
        existing_cards: list[dict] | None = None
        if not dry_run and dedupe_enabled:
            try:
                existing_cards = disp_mod.scan_hive_tasks(hive_dir)
            except Exception:  # noqa: BLE001 —— 扫描失败降级为台账门禁
                existing_cards = []
        try:
            approved = disp_mod.load_approved_drafts(drafts_dir)
        except Exception as exc:  # noqa: BLE001
            approved = []
            _record_error("dispatch.load", exc)
        pending = [d for d in approved
                   if str(d.get("id", "")) not in published_map]
        try:
            ordered = disp_mod.topo_sort(pending) if pending else []
        except Exception as exc:  # noqa: BLE001
            ordered = []
            _record_error("dispatch.topo", exc)
        if dispatch_limit is not None:
            ordered = ordered[:dispatch_limit]
        agents = disp_mod.load_agents(agents_csv)
        for raw_draft in ordered:
            draft = _normalize_draft(raw_draft)
            draft_id = str(draft.get("id", ""))
            agent = disp_mod.match_agent(draft, agents)
            if dry_run:
                dispatch_info["planned"].append({
                    "draft_id": draft_id,
                    "title": str(draft.get("title", "")),
                    "agent": agent,
                    "repo": str(draft.get("repo", "")),
                })
                continue
            # 自动动作前查熔断：熔断打开时禁止派活（publish）
            if not circuit_breaker.allow_auto():
                dispatch_info.setdefault("circuit_blocked", []).append(draft_id)
                continue
            try:
                published = disp_mod.publish_card(
                    draft, hive_dir=hive_dir, agent=agent, runner=hive_runner,
                    ledger_path=publish_ledger_path,
                    existing_cards=existing_cards,
                    dedupe=dedupe_enabled, force=dedupe_force)
                published["draft_id"] = draft_id
                if published.get("status") == "deduped":
                    item = {
                        "draft_id": draft_id,
                        "title": str(draft.get("title", "")),
                        "event": "skipped_duplicate",
                        "reason": published.get("reason", ""),
                        "detail": published.get("detail", ""),
                        "evidence": published.get("evidence", {}),
                    }
                    dispatch_info["deduped"].append(item)
                    dispatch_info["skipped_duplicate"].append(item)
                    continue
                dispatch_info["published"].append(published)
                if published.get("status") in ("published", "lost"):
                    published_map[draft_id] = {
                        "card_id": published.get("id"),
                        "status": published.get("status"),
                        "agent": agent,
                    }
            except Exception as exc:  # noqa: BLE001
                dispatch_info["errors"].append(
                    {"draft_id": draft_id, "error": str(exc)})
                _record_error("dispatch", exc, draft_id=draft_id)

    # -- 4) 看门狗值守（只读 status + 规则判定；dry-run 不落审计）--------
    rules = {
        "lease_minutes": int(config.get("lease_minutes", 120)),
        "max_retries": int(config.get("max_retries", 3)),
        "silence_minutes": int(config.get("silence_minutes", 30)),
        "gc_grace_seconds": int(config.get("gc_grace_seconds", 60)),
        "retry_counts": dict(state.get("retry_counts", {}) or {}),
    }
    watchdog_wf_off = wf is not None and not _wf_stage_on("watchdog")
    watchdog_mode_ignore = False
    if wf is not None and not watchdog_wf_off:
        wp = _wf_params("watchdog")
        watchdog_mode_ignore = wp.get("mode") == "ignore"
        try:
            timeout_s = int(wp.get("timeout") or 0)
        except (TypeError, ValueError):
            timeout_s = 0
        if timeout_s > 0:
            rules["lease_minutes"] = max(1, timeout_s // 60)
    if watchdog_wf_off or watchdog_mode_ignore:
        watchdog_info = {
            "actions": [], "summary": {"total": 0, "acted": 0,
                                       "by_reason": {}},
            "cards_total": 0, "in_flight": [], "read_only": bool(dry_run),
            "skipped": True,
            "reason": ("workflow_stage_disabled" if watchdog_wf_off
                       else "workflow_watchdog_mode_ignore"),
        }
    else:
        try:
            watchdog_info = _watchdog_stage(
                hive_dir, rules, runner=hive_runner, log_file=log_file,
                dry_run=dry_run, now=now,
                auto_allowed=circuit_breaker.allow_auto)
            if not dry_run:
                for action in watchdog_info.get("actions", []):
                    try:
                        circuit_breaker.record_alert(
                            f"watchdog {action.get('card')}: "
                            f"{action.get('reason')}")
                    except Exception:  # noqa: BLE001
                        pass
                # T-1112：看门狗判失败的卡 → 引用知识条目写 rejected 反馈
                failed_cards = [str(a.get("card")) for a in
                                watchdog_info.get("actions", [])
                                if str(a.get("reason", "")).startswith(
                                    "verify_failed")]
                failed_cards = [cid for cid in failed_cards
                                if cid not in feedback_rejected]
                if failed_cards:
                    try:
                        watchdog_info["knowledge_feedback"] = \
                            _collect_rejected_feedback(
                                failed_cards, results_dir=results_dir,
                                goals_dir=goals_dir, root_path=root_path,
                                endpoint=lightmem_url, token=lightmem_token,
                                poster=poster, env=env, log_file=log_file)
                        for item in watchdog_info["knowledge_feedback"]:
                            cid = str(item.get("card_id") or "")
                            if item.get("applied") and cid not in feedback_rejected:
                                feedback_rejected.append(cid)
                    except Exception as exc:  # noqa: BLE001 —— 反馈不中断夜跑
                        watchdog_info["knowledge_feedback"] = []
                        try:
                            log_mod.audit(log_file, "knowledge.feedback_failed",
                                          stage="watchdog",
                                          error=str(exc)[:200])
                        except OSError:
                            pass
        except Exception as exc:  # noqa: BLE001
            watchdog_info = {"actions": [], "summary": {
                "total": 0, "acted": 0, "by_reason": {}},
                "cards_total": 0, "in_flight": [], "read_only": bool(dry_run),
                "error": str(exc)}
            _record_error("watchdog", exc)

    # -- 5) 收口（results → close → lightmem 沉淀 → 目标状态）------------
    closer_info = {"planned": [], "closed": [], "denied": [], "errors": []}
    closer_disabled = wf is not None and not _wf_stage_on("close")
    if closer_disabled:
        closer_info = {"planned": [], "closed": [], "denied": [], "errors": [],
                       "skipped": True, "reason": "workflow_stage_disabled"}
    else:
        try:
            landed = closer_mod.list_landed(results_dir)
        except Exception as exc:  # noqa: BLE001
            landed = []
            _record_error("closer.list", exc)
        new_cards = [cid for cid in landed if cid not in closed_list]
        # T-1110：收口前逐个过读目标闸门；越权目标跳过收口，100% 落审计。
        allowed_cards: list[str] = []
        for card_id in new_cards:
            try:
                result = closer_mod.read_result(results_dir, card_id)
                goal_id = str((result or {}).get("goal_id", ""))
            except Exception:  # noqa: BLE001 —— 结果损坏交给 collect_close 原样报错
                goal_id = ""
            try:
                decision = _guard_goal_close(
                    goal_id, goals_dir, log_file=log_file, audit=not dry_run)
            except Exception as exc:  # noqa: BLE001 —— 闸门异常按拒绝处理，不中断收口
                decision = {"allow": False,
                            "reason": f"guard_error:{str(exc)[:160]}"}
            if decision.get("allow"):
                allowed_cards.append(card_id)
                continue
            closer_info["denied"].append({
                "card_id": card_id, "goal_id": goal_id,
                "reason": decision.get("reason", ""),
            })
            if not dry_run:
                try:
                    log_mod.audit(log_file, "closer.denied", card_id=card_id,
                                  goal_id=goal_id,
                                  reason=decision.get("reason", ""))
                except OSError:
                    pass
        if dry_run:
            for card_id in allowed_cards:
                try:
                    result = closer_mod.read_result(results_dir, card_id)
                except Exception:  # noqa: BLE001
                    result = {}
                closer_info["planned"].append({
                    "card_id": card_id,
                    "goal_id": str((result or {}).get("goal_id", "")),
                })
        elif allowed_cards and not circuit_breaker.allow_auto():
            # 自动动作前查熔断：熔断打开时禁止收口（close / lightmem 沉淀）
            closer_info["circuit_blocked"] = list(allowed_cards)
        elif allowed_cards:
            try:
                closed = closer_mod.collect_close(
                    results_dir, goals_dir, hive_dir=hive_dir,
                    cards=allowed_cards,
                    endpoint=lightmem_url, token=lightmem_token,
                    poster=poster, runner=hive_runner, log_file=log_file,
                    knowledge_root=root_path)
                closer_info["closed"] = closed
                for item in closed:
                    card_id = item.get("card_id")
                    if card_id and card_id not in closed_list:
                        closed_list.append(card_id)
            except Exception as exc:  # noqa: BLE001
                closer_info["errors"].append({"error": str(exc)})
                _record_error("closer", exc)
    if wf is not None:
        closer_info["strategy"] = str(_wf_params("close").get("strategy") or "")

    # -- 6) 晨报 ---------------------------------------------------------
    failures = [a for a in watchdog_info.get("actions", [])
                if "fail" in str(a.get("reason", ""))]
    closed_for_stats = closer_info["closed"] if not dry_run else [
        {"card_id": item["card_id"], "memory_id": ""}
        for item in closer_info["planned"]
    ]
    stats = report_mod.build_stats(closed_for_stats, failures=failures)
    conclusions = [
        f"{c.get('card_id')} 已收口（memory {c.get('memory_id', '')}）"
        if not dry_run else f"{c.get('card_id')} 待收口（dry-run 计划）"
        for c in closed_for_stats
    ]
    circuit_state = circuit_breaker.state
    auto_stopped = not circuit_breaker.allow_auto()
    suggestions = [
        f"看门狗动作 {len(watchdog_info.get('actions', []))} 条",
    ]
    if auto_stopped:
        snapshot_path = circuit_state.get("snapshot_path") or ""
        suggestions.append(
            "自动模式已停：熔断已触发（"
            f"{circuit_state.get('trip_reason') or '未知原因'}），"
            "需人工 recover(operator) 后恢复"
            + (f"；现场快照 {snapshot_path}" if snapshot_path else ""))
    if pending_approval > 0:
        suggestions.append(f"待审计：{pending_approval} 张待审")
    report_disabled = wf is not None and not _wf_stage_on("report")
    if report_disabled:
        report_info = {
            "path": str(report_path),
            "written": False,
            "stats": stats,
            "pending_approval": pending_approval,
            "ledger_path": str(ledger_path),
            "skipped": True,
            "reason": "workflow_stage_disabled",
        }
    elif dry_run:
        preview_cost_rows = None
        try:
            from . import cost_report as cost_mod
            preview_cost_rows = cost_mod.card_cost_rows(ledger_path)
        except Exception:  # noqa: BLE001 —— 成本列读账本失败不拖垮预演
            preview_cost_rows = None
        report_info = {
            "path": str(report_path),
            "written": False,
            "stats": stats,
            "pending_approval": pending_approval,
            "ledger_path": str(ledger_path),
            "preview": report_mod.render_daily(
                stats, conclusions, suggestions,
                pending_approval=pending_approval,
                cost_rows=preview_cost_rows),
        }
    else:
        report_mode_json = (wf is not None
                            and _wf_params("report").get("mode") == "json")
        if report_mode_json:
            try:
                report_path.parent.mkdir(parents=True, exist_ok=True)
                payload = {
                    "stats": stats,
                    "conclusions": conclusions,
                    "suggestions": suggestions,
                    "pending_approval": pending_approval,
                }
                report_path.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
                report_info = {"path": str(report_path), "written": True,
                               "stats": stats,
                               "pending_approval": pending_approval,
                               "ledger_path": str(ledger_path),
                               "mode": "json"}
            except Exception as exc:  # noqa: BLE001
                report_info = {"path": str(report_path), "written": False,
                               "stats": stats,
                               "pending_approval": pending_approval,
                               "error": str(exc)}
                _record_error("report", exc)
        else:
            try:
                written = report_mod.write_daily(
                    report_path, stats, conclusions, suggestions,
                    pending_approval=pending_approval,
                    ledger_path=ledger_path)
                report_info = {"path": str(written), "written": True,
                               "stats": stats,
                               "pending_approval": pending_approval,
                               "ledger_path": str(ledger_path)}
            except Exception as exc:  # noqa: BLE001
                report_info = {"path": str(report_path), "written": False,
                               "stats": stats,
                               "pending_approval": pending_approval,
                               "error": str(exc)}
                _record_error("report", exc)

    # -- 状态落盘（dry-run 绝不写）--------------------------------------
    if not dry_run:
        state["published"] = published_map
        state["closed"] = closed_list
        if feedback_rejected:
            state["feedback_rejected"] = feedback_rejected
        state["updated_at"] = _now_iso()
        try:
            _save_state(state_file, state)
        except OSError as exc:
            _record_error("state.save", exc)

    result = {
        "dry_run": bool(dry_run),
        "goals": len(active_goals),
        "decompose": decompose_info,
        "approve": approve_info,
        "dispatch": dispatch_info,
        "watchdog": watchdog_info,
        "closer": closer_info,
        "report": report_info,
        "stats": stats,
        "errors": errors,
        "circuit": {
            "open": bool(circuit_breaker.is_open),
            "allow_auto": bool(circuit_breaker.allow_auto()),
            "auto_mode": bool(circuit_state.get("auto_mode", True)),
            "tripped_at": circuit_state.get("tripped_at"),
            "trip_reason": circuit_state.get("trip_reason"),
            "snapshot_path": circuit_state.get("snapshot_path"),
            "consecutive_failures": circuit_state.get(
                "consecutive_failures", 0),
            "alerts": circuit_state.get("alerts", 0),
        },
        # 便捷字段
        "decomposed": decompose_info["decomposed"],
        "published": dispatch_info["published"],
        "closed": closer_info["closed"],
    }
    if wf is not None:
        result["workflow"] = {
            "id": str(wf.get("id") or ""),
            "stages": {name: bool(node.get("enabled"))
                       for name, node in (wf.get("stages") or {}).items()},
            "params": {name: dict(node.get("params") or {})
                       for name, node in (wf.get("stages") or {}).items()},
        }
    if preflight is not None:
        result["preflight"] = preflight
    return result


# ---------------------------------------------------------------------------
# run_night
# ---------------------------------------------------------------------------

def run_night(config: dict | None = None, *,
              root: str | Path | None = None,
              dry_run: bool = False,
              max_iterations: int = 12,
              max_hours: float | None = None,
              interval_seconds: float | None = None,
              sleep=time.sleep,
              clock=time.time,
              harness=None,
              hive_runner=None,
              poster=None,
              context_provider=None,
              preflight_check=None,
              state_path: str | Path | None = None,
              circuit_breaker=None) -> dict:
    """夜跑入口：预检 → 循环 run_once → 收口后出日报。

    dry_run=True 时只跑一轮只读演练（不推进状态、不写任何业务数据）。
    """
    root_path = Path(root) if root else Path(__file__).resolve().parent.parent
    config = _merge_config(config)

    if preflight_check is None:
        def preflight_check():
            return preflight_mod.run_preflight(config, root=root_path)
    preflight_report = (preflight_check() if callable(preflight_check)
                        else preflight_check)
    preflight_mod.ensure_ready(preflight_report)

    if interval_seconds is None:
        try:
            interval_seconds = float(
                config.get("watch_interval_seconds", 60) or 60)
        except (TypeError, ValueError):
            interval_seconds = 60.0
    deadline = None
    if max_hours is not None:
        deadline = clock() + float(max_hours) * 3600.0

    runs: list[dict] = []
    all_published: list[dict] = []
    all_closed: list[dict] = []
    all_errors: list[dict] = []
    iterations = 0
    stop_reason = "max_iterations"

    common = dict(
        root=root_path, harness=harness, hive_runner=hive_runner,
        poster=poster, context_provider=context_provider,
        state_path=state_path, circuit_breaker=circuit_breaker)

    if dry_run:
        one = run_once(config, dry_run=True, preflight=preflight_report,
                       **common)
        runs.append(one)
        iterations = 1
        stop_reason = "dry_run"
        all_errors.extend(one.get("errors", []))
        return {
            "ok": not one.get("errors"),
            "dry_run": True,
            "iterations": 1,
            "stop_reason": stop_reason,
            "preflight": preflight_report,
            "runs": runs,
            "published": one["dispatch"]["planned"],
            "closed": [],
            "stats": one.get("stats", {}),
            "errors": list(one.get("errors", [])),
            "min_cards": P0_MIN_CARDS,
            "min_cards_met": False,
            # T-0970 零网关声明：beacon 自身无任何兼容网关代码路径
            "gateway_used": [],
        }

    max_iterations = max(1, int(max_iterations))
    goals_dir = _resolve(root_path, config.get("goals_dir", "goals"))
    for index in range(max_iterations):
        if deadline is not None and clock() >= deadline:
            stop_reason = "deadline"
            break
        iterations += 1
        one = run_once(config, dry_run=False, **common)
        runs.append(one)
        all_published.extend(one.get("published", []))
        all_closed.extend(one.get("closed", []))
        all_errors.extend(one.get("errors", []))

        # 熔断触发：夜跑立即停摆（需人工 recover 才能恢复自动模式）
        if not (one.get("circuit") or {}).get("allow_auto", True):
            stop_reason = "circuit_open"
            break

        if len(goals_mod.list_goals(goals_dir, status="active")) == 0:
            stop_reason = "goals_done"
            break
        progressed = bool(
            one["decompose"]["decomposed"]
            or one["dispatch"]["published"]
            or one["closer"]["closed"]
            or (one.get("approve") or {}).get("auto_published")
            or (one.get("approve") or {}).get("healed")
        )
        in_flight = one.get("watchdog", {}).get("in_flight") or []
        if not progressed and not in_flight:
            stop_reason = "idle"
            break
        if index + 1 >= max_iterations:
            stop_reason = "max_iterations"
            break
        sleep(interval_seconds)

    stats = report_mod.build_stats(all_closed, failures=[])
    return {
        "ok": not all_errors,
        "dry_run": False,
        "iterations": iterations,
        "stop_reason": stop_reason,
        "preflight": preflight_report,
        "runs": runs,
        "published": all_published,
        "closed": all_closed,
        "stats": stats,
        "errors": all_errors,
        "min_cards": P0_MIN_CARDS,
        "min_cards_met": len(all_closed) >= P0_MIN_CARDS,
        # T-0970 零网关声明：本夜跑未使用任何协议翻译/兼容网关；
        # 请求级证据见 service_requests.jsonl（reqtrace 产出，run_night.sh 归档）。
        "gateway_used": [],
    }


# ---------------------------------------------------------------------------
# 文本渲染（CLI 用；不含任何 token 值）
# ---------------------------------------------------------------------------

def format_run_result(result: dict) -> str:
    mode = "dry-run（只读演练，零写副作用）" if result.get("dry_run") \
        else "真跑"
    lines = [f"beacon run-once [{mode}]",
             f"  目标：active {result.get('goals', 0)}"]
    dec = result.get("decompose", {})
    if result.get("dry_run"):
        lines.append(
            f"  分解计划：{len(dec.get('planned', []))} 个目标待分解"
            f"（skipped {len(dec.get('skipped', []))}）")
    else:
        lines.append(
            f"  分解：{len(dec.get('decomposed', []))} 个目标"
            f"（skipped {len(dec.get('skipped', []))}）")
    approve = result.get("approve", {})
    if approve.get("skipped"):
        lines.append(f"  审批：跳过（{approve.get('reason', '')}）")
    else:
        lines.append(
            f"  审批：自动批准 {len(approve.get('auto_published', []))} 张、"
            f"人审 {len(approve.get('human_review', []))} 张、"
            f"误拆自愈 {len(approve.get('healed', []))} 张")
    dispatch = result.get("dispatch", {})
    if result.get("dry_run"):
        lines.append(
            f"  派活计划：{len(dispatch.get('planned', []))} 张待发布"
            f"（不调用 hive task new / assign）")
        for item in dispatch.get("planned", []):
            lines.append(
                f"    - {item.get('draft_id')} {item.get('title', '')}"
                f" → agent={item.get('agent')}")
    else:
        lines.append(f"  派活：已发布 {len(dispatch.get('published', []))} 张")
        for item in dispatch.get("published", []):
            lines.append(
                f"    - {item.get('draft_id')} → {item.get('id')}"
                f"（{item.get('status')}）")
    wd = result.get("watchdog", {})
    lines.append(
        f"  看门狗：在途 {len(wd.get('in_flight', []))} 张、"
        f"动作 {len(wd.get('actions', []))} 条")
    closer = result.get("closer", {})
    if result.get("dry_run"):
        lines.append(
            f"  收口计划：{len(closer.get('planned', []))} 张待收口"
            f"（不 close、不写 lightmem、不改目标）")
        for item in closer.get("planned", []):
            lines.append(
                f"    - {item.get('card_id')} goal={item.get('goal_id')}")
    else:
        lines.append(f"  收口：已收口 {len(closer.get('closed', []))} 张")
    report = result.get("report", {})
    stats = result.get("stats", {})
    lines.append(
        f"  晨报：{'未写（dry-run）' if not report.get('written') else report.get('path')}"
        f"  领 {stats.get('claimed', 0)} 卡、完 {stats.get('done', 0)} 张、"
        f"失败 {stats.get('failed', 0)} 张")
    if result.get("errors"):
        lines.append(f"  错误：{len(result['errors'])} 条")
        for err in result["errors"]:
            lines.append(
                f"    - [{err.get('stage')}] {err.get('error', '')[:160]}")
    else:
        lines.append("  错误：0 条")
    return "\n".join(lines)


def format_night_result(result: dict) -> str:
    mode = "dry-run" if result.get("dry_run") else "夜跑"
    lines = [
        f"beacon run-night [{mode}]：{'通过' if result.get('ok') else '有错误'}",
        f"  停止原因：{result.get('stop_reason')}（轮次 {result.get('iterations')}）",
        f"  累计发布 {len(result.get('published', []))} 张、"
        f"收口 {len(result.get('closed', []))} 张、"
        f"错误 {len(result.get('errors', []))} 条",
        f"  P0 门槛 ≥{result.get('min_cards', P0_MIN_CARDS)} 张："
        f"{'达成' if result.get('min_cards_met') else '未达成'}",
    ]
    for run in result.get("runs", []):
        lines.append("  ---")
        lines.append(format_run_result(run))
    return "\n".join(lines)