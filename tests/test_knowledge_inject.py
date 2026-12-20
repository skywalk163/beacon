# -*- coding: utf-8 -*-
"""T-1090 · V12/K-4 检索增强分解（影子开关 · 关键路径）测试。

覆盖：
- off（默认）行为与 V10 基线逐字节一致（prompt / 消息 / 输出 JSON 全同），
  只写影子日志 reports/knowledge_inject_shadow.jsonl 记录候选引用；
- 影子期每夜日志 ≥1 条候选引用，候选引用可统计（by_entry/nights）；
- on 时真注入 prompt（候选引用进入 user 消息），质量 prompt lint 仍过；
- 误拆率 ≤ V10 基线 0%（真实质量评估器 evaluate_plan_quality 验证）；
- 开主链路判据：连续 14 夜有引用且无误拆劣化；开后每夜 ≥1 条真引用；
- 反证：off 状态下让 inject 改变 prompt，测试必须红。
"""
from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import auto_decompose as ad  # noqa: E402
from beacon import decomposer as dec  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402
from beacon import knowledge_inject as kinj  # noqa: E402

RULES_PATH = ROOT / "config" / "risk_rules.yaml"
SEED_PATH = ROOT / "knowledge" / "seed" / "seed_entries.jsonl"

GOAL_TEXT = (
    "目标：跑通灯台最小闭环夜跑\n"
    "夜跑启动前补齐 preflight 预检与定时器真触发值守，"
    "失败时按 runbook 排障并保留 verify 产物。")

CORRECTED_PLAN = [
    {"title": "凭据预检", "repo": "beacon", "series": "beacon-night",
     "priority": "P1", "needs": ["code", "python", "pytest"],
     "verify": "python -m pytest -q tests/test_credential_preflight.py",
     "depends_on": [], "paths": ["tests/test_credential_preflight.py"],
     "body": "新增凭据预检独立测试，断言缺失凭据时 preflight 拒绝启动。"},
    {"title": "夜间执行", "repo": "beacon", "series": "beacon-night",
     "priority": "P1", "needs": ["code", "python", "pytest"],
     "verify": "python -m pytest -q tests/test_night_execution.py",
     "depends_on": ["凭据预检"],
     "paths": ["tests/test_night_execution.py"],
     "body": "新增夜间执行独立测试，覆盖 run-night 主流程与退出码。"},
    {"title": "定时告警", "repo": "beacon", "series": "beacon-night",
     "priority": "P1", "needs": ["code", "python", "pytest"],
     "verify": "python -m pytest -q tests/test_scheduler_alert.py",
     "depends_on": ["夜间执行"],
     "paths": ["tests/test_scheduler_alert.py"],
     "body": "新增定时告警触发独立测试，断言失败时写告警审计行。"},
    {"title": "人审回路", "repo": "beacon", "series": "beacon-night",
     "priority": "P1", "needs": ["code", "python", "pytest"],
     "verify": "python -m pytest -q tests/test_approval_loop.py",
     "depends_on": ["夜间执行"],
     "paths": ["tests/test_approval_loop.py"],
     "body": "新增人审回路独立测试，断言 approve/reject 状态流转。"},
    {"title": "日报投递", "repo": "beacon", "series": "beacon-night",
     "priority": "P1", "needs": ["docs", "python", "pytest"],
     "verify": "python -m pytest -q tests/test_daily_digest.py",
     "depends_on": ["人审回路", "定时告警"],
     "paths": ["tests/test_daily_digest.py", "docs/quality.md"],
     "body": "新增日报投递独立测试，断言晨报落盘与统计字段。"},
]


class _FakeHarness:
    """HarnessClient 形态假客户端：记录 messages，返回固定计划 JSON。"""

    def __init__(self, plan=None):
        self.plan = plan or CORRECTED_PLAN
        self.sessions: list[str] = []
        self.messages: list[list[dict]] = []

    def create_session(self, name, **kwargs):
        sid = f"sess-{len(self.sessions) + 1}"
        self.sessions.append(sid)
        return {"id": sid}

    def chat(self, session_id, messages, **kwargs):
        self.messages.append(messages)
        return {"content": json.dumps(self.plan, ensure_ascii=False)}

    def decompose(self, goal_text, context):
        self.messages.append([{"role": "user",
                               "content": goal_text},
                              {"role": "context",
                               "content": json.dumps(context,
                                                     ensure_ascii=False)}])
        return json.dumps(self.plan, ensure_ascii=False)


def _knowledge_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    seed_dst = root / "knowledge" / "seed" / "seed_entries.jsonl"
    seed_dst.parent.mkdir(parents=True, exist_ok=True)
    seed_dst.write_text(SEED_PATH.read_text(encoding="utf-8"),
                        encoding="utf-8")
    return root


def _rules() -> dict:
    return ad.load_rules(RULES_PATH)


def _baseline_prompt(context: dict | None = None) -> dict:
    """V10 基线 prompt（不经过 inject 钩子）。"""
    return ad.build_quality_prompt(GOAL_TEXT, context or {}, _rules(),
                                   repo_root=ROOT)


def test_off_prompt_and_output_byte_identical_to_v10_baseline(tmp_path):
    kroot = _knowledge_root(tmp_path)
    context = {"git_log": "(基线上下文)", "open_cards": "(基线开卡)",
               "lightmem": "(无记忆命中)"}
    off_env = {"KNOWLEDGE_INJECT_ENABLED": "off"}
    at = "2026-12-19T00:00:00Z"

    baseline_prompt = _baseline_prompt(context)
    off_prompt = dec._quality_prompt_for(
        GOAL_TEXT, context, rules=_rules(), repo_root=ROOT,
        knowledge_root=kroot, inject_env=off_env, inject_at=at,
        misdecompose_rate=0.0)
    # prompt 逐字节一致（diff 为空）
    assert json.dumps(off_prompt, ensure_ascii=False, sort_keys=False) == \
        json.dumps(baseline_prompt, ensure_ascii=False, sort_keys=False)
    assert off_prompt == baseline_prompt

    # 实际分解输出与消息逐字节一致
    base_client = _FakeHarness()
    baseline_out = dec.decompose_with_prompt(base_client, baseline_prompt)
    off_client = _FakeHarness()
    off_out, returned_prompt = dec.decompose_with_quality_prompt(
        off_client, GOAL_TEXT, context, rules=_rules(), repo_root=ROOT,
        knowledge_root=kroot, inject_env=off_env, inject_at=at,
        misdecompose_rate=0.0)
    assert off_out.encode("utf-8") == baseline_out.encode("utf-8")
    assert [[m["role"] + ":" + m["content"] for m in msgs]
            for msgs in off_client.messages] == \
        [[m["role"] + ":" + m["content"] for m in msgs]
         for msgs in base_client.messages]
    assert returned_prompt == baseline_prompt

    # 影子日志已写：off 只记录候选引用，不改 prompt
    log_path = kroot / "reports" / "knowledge_inject_shadow.jsonl"
    assert log_path.exists()
    rows = kinj.read_shadow_log(log_path)
    # _quality_prompt_for 与 decompose_with_quality_prompt 各写一条影子记录
    assert len(rows) == 2
    for row in rows:
        assert row["mode"] == "off" and row["applied"] is False
        assert row["night"] == "2026-12-19"
        assert row["candidate_count"] >= 1
        assert row["candidates"], "影子期每夜日志至少 1 条候选引用"
        for cand in row["candidates"]:
            assert cand["id"].startswith("K-")
            assert cand["title"] and cand["score"] > 0
    stats = kinj.shadow_stats(log_path)
    assert stats["records"] == 2
    assert stats["candidate_refs"] >= 2
    assert stats["nights_with_refs"] == 1
    assert stats["on_nights"] == 0


def test_decompose_entry_writes_shadow_and_keeps_off_behavior(tmp_path):
    """decompose() 主入口在 off 下走影子路径且草稿正常产出。"""
    kroot = _knowledge_root(tmp_path)
    goals_dir = tmp_path / "goals"
    goals_dir.mkdir()
    goal = goals_mod.add_goal(goals_dir, "夜跑最小闭环", priority="P1",
                              body="夜跑启动前做 preflight 预检。")
    drafts_dir = tmp_path / "drafts"
    client = _FakeHarness()
    drafts = dec.decompose(
        goal["id"], goals_dir, repo=ROOT, hive_dir="",
        rules_path=RULES_PATH, drafts_dir=drafts_dir,
        log_file=tmp_path / "beacon.log", client=client,
        knowledge_root=kroot,
        inject_env={"KNOWLEDGE_INJECT_ENABLED": "off"},
        inject_at="2026-12-19T01:00:00Z", misdecompose_rate=0.0)
    assert len(drafts) == len(CORRECTED_PLAN)
    assert (drafts_dir / "D-0001-凭据预检.md").exists()
    rows = kinj.read_shadow_log(
        kroot / "reports" / "knowledge_inject_shadow.jsonl")
    assert len(rows) == 1 and rows[0]["mode"] == "off"
    assert rows[0]["candidate_count"] >= 1
    # off 时发给模型的 user 消息不包含知识注入块
    assert all("【共脑知识参考" not in m["content"]
               for m in client.messages[0])


def test_on_mode_injects_knowledge_into_prompt_and_messages(tmp_path):
    kroot = _knowledge_root(tmp_path)
    context = {"git_log": "(基线上下文)"}
    at = "2026-12-19T02:00:00Z"
    off_prompt = dec._quality_prompt_for(
        GOAL_TEXT, context, rules=_rules(), repo_root=ROOT,
        knowledge_root=kroot, inject_env={"KNOWLEDGE_INJECT_ENABLED": "off"},
        inject_at=at)
    on_prompt = dec._quality_prompt_for(
        GOAL_TEXT, context, rules=_rules(), repo_root=ROOT,
        knowledge_root=kroot, inject_env={"KNOWLEDGE_INJECT_ENABLED": "on"},
        inject_at=at)
    assert on_prompt["system"] == off_prompt["system"]
    assert on_prompt["user"] != off_prompt["user"]
    assert on_prompt["user"].startswith(off_prompt["user"])
    assert "【共脑知识参考" in on_prompt["user"]
    # on prompt 仍通过质量 prompt 静态门禁
    rules = _rules()
    assert ad.prompt_quality_lint(on_prompt, rules)["ok"] is True
    assert ad.prompt_quality_lint(off_prompt, rules)["ok"] is True

    client = _FakeHarness()
    out, returned_prompt = dec.decompose_with_quality_prompt(
        client, GOAL_TEXT, context, rules=rules, repo_root=ROOT,
        knowledge_root=kroot, inject_env={"KNOWLEDGE_INJECT_ENABLED": "on"},
        inject_at=at)
    assert returned_prompt == on_prompt
    parsed = json.loads(out)
    assert len(parsed) == len(CORRECTED_PLAN)
    messages = client.messages[0]
    user_msg = next(m["content"] for m in messages if m["role"] == "user")
    assert "【共脑知识参考" in user_msg
    assert "K-SEED-" in user_msg

    rows = kinj.read_shadow_log(
        kroot / "reports" / "knowledge_inject_shadow.jsonl")
    on_rows = [r for r in rows if r["mode"] == "on"]
    assert len(on_rows) == 2
    for row in on_rows:
        assert row["applied"] is True
        assert row["candidate_count"] >= 1
    stats = kinj.shadow_stats(
        kroot / "reports" / "knowledge_inject_shadow.jsonl")
    assert stats["on_nights"] == 1
    assert stats["candidate_refs"] >= 3  # off 1 条 + on 2 条


def test_candidate_refs_countable_and_14_nights_canary(tmp_path):
    kroot = _knowledge_root(tmp_path)
    start = date(2026, 12, 1)
    for i in range(14):
        day = start + timedelta(days=i)
        kinj.inject_for_decompose(
            GOAL_TEXT, root=kroot,
            env={"KNOWLEDGE_INJECT_ENABLED": "off"},
            at=f"{day.isoformat()}T02:00:00Z", misdecompose_rate=0.0)
    log_path = kroot / "reports" / "knowledge_inject_shadow.jsonl"
    stats = kinj.shadow_stats(log_path)
    assert stats["records"] == 14
    assert stats["records_with_candidates"] == 14
    assert stats["candidate_refs"] >= 14
    assert len(stats["nights"]) == 14
    assert stats["by_entry"] and all(v >= 1 for v in stats["by_entry"].values())

    ready = kinj.canary_ready(log_path, min_nights=14)
    assert ready["consecutive_nights"] == 14
    assert ready["nights_with_refs"] == 14
    assert ready["degraded_nights"] == []
    assert ready["ready"] is True
    # 只有 13 夜时判据不满足
    assert kinj.canary_ready(log_path, min_nights=15)["ready"] is False

    # 有一夜误拆率劣化（>0% 基线）→ 必须判未就绪并列入 degraded_nights
    kinj.inject_for_decompose(
        GOAL_TEXT, root=kroot, env={"KNOWLEDGE_INJECT_ENABLED": "off"},
        at="2026-12-15T03:00:00Z", misdecompose_rate=0.02)
    degraded = kinj.canary_ready(log_path, min_nights=14)
    assert degraded["ready"] is False
    assert "2026-12-15" in degraded["degraded_nights"]

    # on 观察：开启后每夜 ≥1 条 applied 真引用 → on_criterion_ok
    kinj.inject_for_decompose(
        GOAL_TEXT, root=kroot, env={"KNOWLEDGE_INJECT_ENABLED": "on"},
        at="2026-12-16T02:00:00Z", misdecompose_rate=0.0)
    on_ready = kinj.canary_ready(log_path, min_nights=14)
    assert on_ready["on_nights"] == 1
    assert on_ready["on_nights_with_refs"] == 1
    assert on_ready["on_criterion_ok"] is True


def test_misdecompose_rate_not_worse_than_v10_baseline_zero(tmp_path):
    kroot = _knowledge_root(tmp_path)
    rules = _rules()
    off_prompt = dec._quality_prompt_for(
        GOAL_TEXT, {}, rules=rules, repo_root=ROOT, knowledge_root=kroot,
        inject_env={"KNOWLEDGE_INJECT_ENABLED": "off"},
        inject_at="2026-12-19T00:00:00Z", misdecompose_rate=0.0)
    on_prompt = dec._quality_prompt_for(
        GOAL_TEXT, {}, rules=rules, repo_root=ROOT, knowledge_root=kroot,
        inject_env={"KNOWLEDGE_INJECT_ENABLED": "on"},
        inject_at="2026-12-19T00:00:00Z", misdecompose_rate=0.0)

    eval_off = ad.evaluate_plan_quality(CORRECTED_PLAN, rules, repo_root=ROOT,
                                        prompt=off_prompt)
    eval_on = ad.evaluate_plan_quality(CORRECTED_PLAN, rules, repo_root=ROOT,
                                       prompt=on_prompt)
    baseline = kinj.BASELINE_MISDECOMPOSE_RATE
    assert baseline == 0.0
    assert eval_off["misdecompose_rate"] == 0.0
    assert eval_on["misdecompose_rate"] <= baseline
    assert eval_off["misdecompose_rate"] <= baseline
    assert eval_off["ok"] is True and eval_on["ok"] is True
    assert eval_on["prompt_lint"]["ok"] is True

    # 影子日志记录误拆率，供 14 夜判据使用
    rows = kinj.read_shadow_log(
        kroot / "reports" / "knowledge_inject_shadow.jsonl")
    assert rows and all(r["misdecompose_rate"] == 0.0 for r in rows)


def test_counterexample_off_inject_changing_prompt_must_be_red(tmp_path,
                                                               monkeypatch):
    kroot = _knowledge_root(tmp_path)
    context = {"git_log": "(基线上下文)"}
    baseline_prompt = _baseline_prompt(context)
    off_prompt = dec._quality_prompt_for(
        GOAL_TEXT, context, rules=_rules(), repo_root=ROOT,
        knowledge_root=kroot, inject_env={"KNOWLEDGE_INJECT_ENABLED": "off"},
        inject_at="2026-12-19T00:00:00Z")
    assert off_prompt == baseline_prompt

    def assert_off_prompt_identical(candidate: dict, baseline: dict):
        assert json.dumps(candidate, ensure_ascii=False, sort_keys=False) == \
            json.dumps(baseline, ensure_ascii=False, sort_keys=False), \
            "off 状态下 inject 改变了 prompt"

    assert_off_prompt_identical(off_prompt, baseline_prompt)
    # 反证：如果 off 状态下 inject 私自追加了知识块，断言必须红
    broken = dict(baseline_prompt)
    broken["user"] = broken["user"] + "\n\n【共脑知识参考】不该出现"
    with pytest.raises(AssertionError):
        assert_off_prompt_identical(broken, baseline_prompt)

    # 双保险：即使 inject 模块在 off 模式下违规返回 prompt_addition，
    # decomposer.apply_knowledge_injection 也必须忽略（只认 mode == "on"）
    calls = []

    def fake_inject(goal_text, context=None, **kwargs):
        calls.append(kwargs)
        return {"mode": "off", "applied": False,
                "prompt_addition": "【共脑知识参考】越权注入块",
                "candidates": [], "shadow_logged": False}

    monkeypatch.setattr(kinj, "inject_for_decompose", fake_inject)
    guarded = dec.apply_knowledge_injection(
        baseline_prompt, GOAL_TEXT, knowledge_root=kroot, repo_root=ROOT,
        inject_env={"KNOWLEDGE_INJECT_ENABLED": "off"})
    assert calls, "inject 钩子必须被调用"
    assert_off_prompt_identical(guarded, baseline_prompt)
    assert guarded["user"] == baseline_prompt["user"]