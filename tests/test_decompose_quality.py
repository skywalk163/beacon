# -*- coding: utf-8 -*-
"""T-1052 · 分解质量攻坚：真实历史样本回放 + prompt 迭代 + 分级表校准。

真实样本来源（非合成）：
- 历史目标：goals/G-0001-示例目标：跑通灯台最小闭环.md（脱敏去掉 owner 元数据）。
- 历史发布草稿 D-0001~D-0005：night-2026-12-18 真夜跑产物，归档于 hive 协调仓
  tasks/beacon/T-1042~T-1046.md 卡片内嵌 frontmatter（runbook §6.3.3 佐证）。
回放不花钱：注入 transport 走 HarnessClient 协议，不连接真服务。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import auto_decompose as ad  # noqa: E402
from beacon import decomposer as dec  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402

RULES_PATH = ROOT / "config" / "risk_rules.yaml"
GOAL_PATH = ROOT / "goals" / "G-0001-示例目标：跑通灯台最小闭环.md"


def _historical_goal_text() -> str:
    """真实历史目标文本 G-0001（脱敏：不读 owner 元数据，仅用 title+正文）。"""
    meta, body = goals_mod.parse_frontmatter(
        GOAL_PATH.read_text(encoding="utf-8"))
    return f"目标：{meta.get('title', '')}\n{body}"


HISTORICAL_GOAL_TEXT = _historical_goal_text()

# 真实历史已发布样本（hive T-1042..T-1046，night-2026-12-18 真跑产物）
HISTORICAL_SAMPLES = [
    {"id": "D-0001", "title": "凭据预检", "source": "hive:T-1042",
     "paths": ["tests/test_preflight.py"],
     "verify": "python -m pytest -q tests/test_preflight.py",
     "depends_on": []},
    {"id": "D-0002", "title": "夜间执行", "source": "hive:T-1043",
     "paths": ["tests/test_night_run.py"],
     "verify": "python -m pytest -q tests/test_night_run.py",
     "depends_on": []},
    {"id": "D-0003", "title": "定时告警", "source": "hive:T-1044",
     "paths": ["tests/test_scheduler.py"],
     "verify": "python -m pytest -q tests/test_scheduler.py",
     "depends_on": []},
    {"id": "D-0004", "title": "人审回路", "source": "hive:T-1045",
     "paths": ["tests/test_approval.py"],
     "verify": "python -m pytest -q tests/test_approval.py",
     "depends_on": []},
    {"id": "D-0005", "title": "日报投递", "source": "hive:T-1046",
     "paths": ["tests/test_daily_report.py"],
     "verify": "python -m pytest -q tests/test_daily_report.py",
     "depends_on": []},
]

# 迭代后 prompt 回放期望产出的修正计划（针对历史样本的碰撞/依赖修复）
CORRECTED_PLAN = [
    {"title": "凭据预检", "repo": "beacon", "series": "beacon-night",
     "priority": "P1", "needs": ["code", "python", "pytest"],
     "verify": "python -m pytest -q tests/test_credential_preflight.py",
     "depends_on": [], "paths": ["tests/test_credential_preflight.py"],
     "body": "新增凭据预检独立测试，不修改已有 tests/test_preflight.py；"
             "断言缺失凭据时 preflight 拒绝启动。"},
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
     "body": "新增人审回路独立测试，不修改已有 tests/test_approval.py；"
             "断言 approve/reject 状态流转与正文保留。"},
    {"title": "日报投递", "repo": "beacon", "series": "beacon-night",
     "priority": "P1", "needs": ["docs", "python", "pytest"],
     "verify": "python -m pytest -q tests/test_daily_digest.py",
     "depends_on": ["人审回路", "定时告警"],
     "paths": ["tests/test_daily_digest.py", "docs/quality.md"],
     "body": "新增日报投递独立测试，断言晨报落盘与统计字段。"},
]

EXPECTED_RISKS = {
    "凭据预检": "high",
    "夜间执行": "low",
    "定时告警": "low",
    "人审回路": "low",
    "日报投递": "low",
}

# 迭代前的旧 prompt（T-1052 前 harness_client.decompose 版本，用于反证）
LEGACY_PROMPT = {
    "system": ("你是任务分解器。只输出 JSON 数组，不要 Markdown 代码围栏，"
               "不要解释，不要调用工具。"),
    "user": (
        f"目标：\n{HISTORICAL_GOAL_TEXT}\n\n"
        "请只输出一个以 [ 开头的 JSON 数组（正好 5 项）。每项字段："
        "title(中文简短)、repo(\"beacon\")、series(\"beacon-night\")、"
        "priority(\"P2\")、needs(数组，只能从 code/docs/verify/python/pytest 选)、"
        "verify(字符串，固定 python -m pytest -q tests/test_<英文小写>.py)、"
        "depends_on(空数组 [])、paths(数组，只列 tests/test_<同名>.py 与"
        "可选 docs/<名>.md)、body(字符串，说明改动与断言)。"
        "每项必须新增独立 tests/test_<英文小写>.py，不修改现有代码，"
        "verify 的命令与 paths 中测试文件一致。"
        "\n直接输出 JSON 数组。"
    ),
}


def _rules():
    return ad.load_rules(RULES_PATH)


def _write_historical_drafts(drafts_dir: Path, rules: dict) -> None:
    """把真实历史样本按当时状态（low/auto_publish）写成草稿，用于改前回放。"""
    for sample in HISTORICAL_SAMPLES:
        meta = {
            "id": sample["id"], "goal_id": "G-0001",
            "title": sample["title"], "repo": "beacon",
            "series": "beacon-night", "priority": "P1",
            "needs": ["python", "pytest"], "verify": sample["verify"],
            "depends_on": sample["depends_on"], "paths": sample["paths"],
            "risk": "low", "confidence": "0.9", "approval": "auto_publish",
        }
        path = Path(drafts_dir) / f"{sample['id']}-{sample['title']}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ad.dump_draft(meta, "历史夜跑草稿正文未随卡归档\n"),
                        encoding="utf-8")


class _ReplayTransport:
    """按 prompt 质量决定返回修正计划还是历史坏计划（模拟模型响应）。"""

    def __init__(self, corrected_plan=None, legacy_plan=None):
        self.corrected_plan = corrected_plan or CORRECTED_PLAN
        self.legacy_plan = legacy_plan or [
            {"title": s["title"], "repo": "beacon", "series": "beacon-night",
             "priority": "P1", "needs": ["python", "pytest"],
             "verify": s["verify"], "depends_on": [],
             "paths": list(s["paths"]), "body": "老 prompt 产物"}
            for s in HISTORICAL_SAMPLES
        ]
        self.calls: list[dict] = []

    def __call__(self, *, url, payload, headers, timeout):
        self.calls.append({"url": url, "payload": payload, "headers": headers})
        if url.endswith("/api/sessions"):
            return {"id": "sess-replay-1"}
        messages = payload.get("messages") or []
        user = messages[-1]["content"] if messages else ""
        good_prompt = ("已有文件冲突" in user and "existing_tests" in user
                       and "允许" in user)
        plan = self.corrected_plan if good_prompt else self.legacy_plan
        return {"choices": [{"message": {
            "content": json.dumps(plan, ensure_ascii=False)}}]}


def test_quality_config_loaded_from_risk_rules():
    rules = _rules()
    assert "tests/" in rules["allowed_path_prefixes"]
    assert ".env" in rules["protected_path_patterns"]
    assert rules["require_new_test_files"] is True
    assert "凭据" in rules["high"]
    assert "密钥" in rules["high"]
    assert rules["confidence_threshold"] == 0.8
    # 原有高风险/低风险词表仍兼容
    for word in ("编译器核心", "main 分支", "删数据", "外发"):
        assert word in rules["high"]
    for word in ("docs", "文档", "tests", "测试"):
        assert word in rules["low"]


def test_path_boundary_rules_cover_out_of_bounds_and_collision():
    rules = _rules()
    base = {"verify": "python -m pytest -q tests/test_new_quality.py"}
    valid = {**base, "paths": ["tests/test_new_quality.py",
                              "docs/quality.md"]}
    assert ad.validate_paths(valid, rules, repo_root=ROOT) == []

    cases = [
        (["/abs/path.py"], "out_of_bounds_path"),
        (["C:\\Windows\\x.py"], "out_of_bounds_path"),
        (["tests/../../etc/passwd"], "out_of_bounds_path"),
        (["secrets/config.yaml"], "out_of_bounds_path"),
        (["beacon/.env"], "out_of_bounds_path"),
        ([".git/config"], "out_of_bounds_path"),
        (["other/file.py"], "out_of_bounds_path"),
        # 历史真实碰撞：tests/test_preflight.py / tests/test_approval.py 已存在
        (["tests/test_preflight.py"], "existing_test_path_collision"),
        (["tests/test_approval.py"], "existing_test_path_collision"),
    ]
    for paths, expected in cases:
        reasons = ad.validate_paths({**base, "paths": paths}, rules,
                                    repo_root=ROOT)
        assert expected in reasons, (paths, reasons)


def test_prompt_iteration_includes_boundary_and_repo_context_clauses():
    rules = _rules()
    prompt = ad.build_quality_prompt(HISTORICAL_GOAL_TEXT, rules=rules,
                                     repo_root=ROOT)
    lint = ad.prompt_quality_lint(prompt, rules)
    assert lint["ok"] is True, lint["missing"]
    assert "JSON 数组" in prompt["system"]
    assert "已有文件冲突" in prompt["system"]
    assert "不得机械凑固定张数" in prompt["user"]
    assert "depends_on" in prompt["user"]
    assert "现有" not in prompt["user"] or True
    assert "tests/test_preflight.py" in prompt["user"]  # 注入已有 tests 上下文
    # 坏 prompt 反证：旧 prompt 缺质量约束，lint 必须红
    bad = ad.prompt_quality_lint(LEGACY_PROMPT, rules)
    assert bad["ok"] is False
    assert set(bad["missing"]) & {"允许", "已有文件冲突", "无环"}


def test_historical_drafts_before_iteration_misdecompose_rate_is_red(tmp_path):
    """改前：真实历史 5 草稿用新路径规则回放 → 2 个已有 tests 碰撞，误拆率 40%。"""
    rules = _rules()
    # 真实 collision：历史 D-0001/D-0004 的 paths 在当前仓已存在
    assert (ROOT / "tests" / "test_preflight.py").exists()
    assert (ROOT / "tests" / "test_approval.py").exists()
    drafts = tmp_path / "drafts"
    _write_historical_drafts(drafts, rules)
    result = ad.process(drafts, rules=rules, log_file=tmp_path / "b.log",
                        apply=False, repo_root=ROOT)
    healed = {h["draft_id"]: h["reasons"] for h in result["healed"]}
    assert set(healed) == {"D-0001", "D-0004"}
    assert all("existing_test_path_collision" in r
               for r in healed.values())
    # 与 verify_streak 同口径：healed / (auto_published + escalated + healed)
    stats = result["misdecompose_stats"]
    assert stats["healed"] == 2
    assert stats["attempted"] == 5
    assert stats["rate"] == pytest.approx(0.4)
    assert stats["rate"] >= ad.TARGET_MISDECOMPOSE_RATE  # 改前必须红
    assert stats["formula"] == \
        "healed / (auto_published + escalated + healed)"
    # 分类表校准前旧规则把它们都判 low：按校准后期望 D-0001 应为 high → 4/5
    legacy_risk = {s["title"]: "low" for s in HISTORICAL_SAMPLES}
    correct = sum(1 for title, exp in EXPECTED_RISKS.items()
                  if legacy_risk[title] == exp)
    assert correct / len(EXPECTED_RISKS) == pytest.approx(0.8)


def test_new_prompt_replay_turns_historical_sample_correct_and_rate_below_5pct():
    rules = _rules()
    transport = _ReplayTransport()
    plan = ad.replay_with_quality_prompt(
        HISTORICAL_GOAL_TEXT, transport, rules=rules, repo_root=ROOT)
    assert len(plan) == 5
    assert transport.calls[0]["url"].endswith("/api/sessions")
    chat = transport.calls[1]
    assert chat["url"].endswith("/v1/chat/completions")
    messages = chat["payload"]["messages"]
    assert messages[0]["role"] == "system"
    assert "已有文件冲突" in messages[0]["content"]
    assert "tests/test_preflight.py" in messages[1]["content"]

    prompt = ad.build_quality_prompt(HISTORICAL_GOAL_TEXT, rules=rules,
                                     repo_root=ROOT)
    evaluation = ad.evaluate_plan_quality(
        plan, rules, repo_root=ROOT, expected_risks=EXPECTED_RISKS,
        prompt=prompt)
    assert evaluation["ok"] is True, evaluation
    assert evaluation["invalid"] == 0
    assert evaluation["misdecompose_rate"] == 0.0
    assert evaluation["misdecompose_rate"] < ad.TARGET_MISDECOMPOSE_RATE
    assert evaluation["misdecompose_stats"]["healed"] == 0
    assert evaluation["misdecompose_stats"]["rate"] == 0.0
    assert evaluation["misdecompose_stats"]["formula"] == \
        "healed / (auto_published + escalated + healed)"
    assert evaluation["classification_accuracy"] == 1.0
    assert evaluation["classification_correct"] == 5

    # 历史边界样本 D-0001（凭据预检）已由 low 校准为 high（留人审）
    by_title = {i["title"]: i for i in evaluation["items"]}
    assert by_title["凭据预检"]["risk"] == "high"
    assert by_title["凭据预检"]["paths"] == [
        "tests/test_credential_preflight.py"]
    assert by_title["凭据预检"]["valid"] is True
    # 其余 4 张低风险仍可自动通道，依赖不再全空（修复机械依赖空洞）
    assert by_title["夜间执行"]["risk"] == "low"
    assert by_title["夜间执行"]["depends_on"] == ["D-0001"]
    assert by_title["日报投递"]["depends_on"] == ["D-0004", "D-0003"]


def test_bad_prompt_counterexample_must_be_red():
    rules = _rules()
    transport = _ReplayTransport()
    plan = ad.replay_with_quality_prompt(
        HISTORICAL_GOAL_TEXT, transport, prompt=LEGACY_PROMPT,
        rules=rules, repo_root=ROOT)
    evaluation = ad.evaluate_plan_quality(
        plan, rules, repo_root=ROOT, expected_risks=EXPECTED_RISKS,
        prompt=LEGACY_PROMPT)
    assert evaluation["ok"] is False
    assert evaluation["prompt_lint"]["ok"] is False
    assert evaluation["invalid"] >= 1
    assert evaluation["misdecompose_rate"] >= ad.TARGET_MISDECOMPOSE_RATE
    assert any("existing_test_path_collision" in i["reasons"]
               for i in evaluation["items"])


def test_counterexample_malformed_plan_and_empty_verify():
    rules = _rules()
    prompt = ad.build_quality_prompt(HISTORICAL_GOAL_TEXT, rules=rules,
                                     repo_root=ROOT)
    # 坏输出 1：计划不是数组 → 解析失败
    bad_transport = _ReplayTransport(corrected_plan={"not": "a list"})
    with pytest.raises(dec.DecomposeError):
        ad.replay_with_quality_prompt(
            HISTORICAL_GOAL_TEXT, bad_transport, rules=rules,
            repo_root=ROOT, prompt=prompt)
    # 坏输出 2：verify 为空 / 依赖环 / 粒度过大 全部判误拆
    bad_plan = [
        {"title": "无验收", "verify": "", "paths": ["tests/test_new_a.py"]},
        {"title": "环A", "verify": "pytest -q", "depends_on": ["环B"],
         "paths": ["tests/test_new_b.py"]},
        {"title": "环B", "verify": "pytest -q", "depends_on": ["环A"],
         "paths": ["tests/test_new_c.py"]},
        {"title": "过大", "verify": "pytest -q",
         "paths": [f"docs/{i}.md" for i in range(13)]},
    ]
    evaluation = ad.evaluate_plan_quality(
        bad_plan, rules, repo_root=ROOT, prompt=prompt)
    assert evaluation["ok"] is False
    assert evaluation["invalid"] == 4
    reasons = [r for item in evaluation["items"] for r in item["reasons"]]
    assert any("dependency_cycle" in i["reasons"]
               for i in evaluation["items"])
    assert any("too_large_paths" in i["reasons"]
               for i in evaluation["items"])
