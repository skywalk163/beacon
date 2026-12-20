# -*- coding: utf-8 -*-
"""灯台 Beacon · 分解器 tests（frontmatter 合法/拓扑无环/风险分级/审批流转，
mock harness 不依赖真服务）。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import goals  # noqa: E402
from beacon import decomposer as dec  # noqa: E402


@pytest.fixture()
def goals_dir(tmp_path):
    d = tmp_path / "goals"
    d.mkdir()
    goals.add_goal(d, "示例目标", priority="P1", owner="skywalk")
    return d


@pytest.fixture()
def drafts_dir(tmp_path):
    return tmp_path / "drafts"


@pytest.fixture()
def rules():
    return {"high": ["编译器核心", "main 分支", "删数据", "外发"],
            "low": ["docs", "测试", "薄封装"]}


def _plan_basic():
    return [
        {"title": "写文档", "verify": "python -m pytest -q tests/",
         "depends_on": [], "needs": ["docs"], "paths": ["docs/"]},
        {"title": "加薄封装", "verify": "pytest -q tests/test_x.py",
         "depends_on": ["写文档"], "needs": ["code", "python"]},
    ]


def _plan_cycle():
    return [
        {"title": "卡 A", "verify": "pytest -q", "depends_on": ["卡 B"]},
        {"title": "卡 B", "verify": "pytest -q", "depends_on": ["卡 A"]},
    ]


# -- 风险分级 ------------------------------------------------------------

def test_classify_high_pattern_wins(rules):
    task = {"title": "重构编译器核心", "body": "", "paths": []}
    assert dec.classify_risk(task, rules) == "high"


def test_classify_low_pattern(rules):
    task = {"title": "补测试", "body": "", "paths": []}
    assert dec.classify_risk(task, rules) == "low"


def test_classify_unknown_is_high_by_default(rules):
    task = {"title": "改网络层", "body": "", "paths": []}
    assert dec.classify_risk(task, rules) == "high"


def test_high_pattern_beats_low_pattern(rules):
    task = {"title": "删数据并重写文档", "body": "", "paths": []}
    assert dec.classify_risk(task, rules) == "high"


# -- 计划 → 草稿 -----------------------------------------------------------

def test_build_drafts_assigns_risk_and_approval(goals_dir, rules):
    goal = goals.show_goal(goals_dir, "G-0001")
    drafts = dec.build_drafts(goal, _plan_basic(), rules)
    assert [d["id"] for d in drafts] == ["D-0001", "D-0002"]
    assert drafts[0]["risk"] == "low"
    assert drafts[0]["approval"] == dec.APPROVAL_AUTO
    assert drafts[1]["risk"] == "low"
    assert drafts[1]["approval"] == dec.APPROVAL_AUTO
    # depends_on 归一到草稿 id
    assert drafts[1]["depends_on"] == ["D-0001"]


def test_build_drafts_high_risk_needs_approval(goals_dir, rules):
    goal = goals.show_goal(goals_dir, "G-0001")
    plan = [{"title": "动 main 分支", "verify": "pytest -q",
             "depends_on": [], "paths": ["src/main.c"]}]
    drafts = dec.build_drafts(goal, plan, rules)
    assert drafts[0]["risk"] == "high"
    assert drafts[0]["approval"] == dec.APPROVAL_PENDING


def test_build_drafts_rejects_empty_verify(goals_dir, rules):
    goal = goals.show_goal(goals_dir, "G-0001")
    plan = [{"title": "没有验收口径", "verify": "  ",
             "depends_on": []}]
    with pytest.raises(dec.DecomposeError):
        dec.build_drafts(goal, plan, rules)


def test_build_drafts_rejects_unknown_dep(goals_dir, rules):
    goal = goals.show_goal(goals_dir, "G-0001")
    plan = [{"title": "卡 A", "verify": "pytest -q",
             "depends_on": ["不存在的卡"]}]
    with pytest.raises(dec.DecomposeError):
        dec.build_drafts(goal, plan, rules)


def test_build_drafts_rejects_duplicate_titles(goals_dir, rules):
    goal = goals.show_goal(goals_dir, "G-0001")
    plan = [
        {"title": "重复", "verify": "pytest -q", "depends_on": []},
        {"title": "重复", "verify": "pytest -q", "depends_on": []},
    ]
    with pytest.raises(dec.DecomposeError):
        dec.build_drafts(goal, plan, rules)


def test_topology_cycle_rejected(goals_dir, rules):
    goal = goals.show_goal(goals_dir, "G-0001")
    with pytest.raises(dec.DecomposeError):
        dec.build_drafts(goal, _plan_cycle(), rules)


# -- 草稿 frontmatter -----------------------------------------------------

def test_draft_frontmatter_roundtrip(goals_dir, rules, drafts_dir):
    goal = goals.show_goal(goals_dir, "G-0001")
    drafts = dec.build_drafts(goal, _plan_basic(), rules)
    written = dec.write_drafts(drafts_dir, drafts)
    assert len(written) == 2
    text = written[0].read_text(encoding="utf-8")
    meta, body = goals.parse_frontmatter(text)
    assert meta["id"] == "D-0001"
    assert meta["goal_id"] == "G-0001"
    assert meta["verify"] == "python -m pytest -q tests/"
    assert meta["risk"] == "low"
    assert meta["approval"] == dec.APPROVAL_AUTO
    assert "needs" in meta and "docs" in str(meta["needs"])


def test_list_drafts_sorted(goals_dir, rules, drafts_dir):
    goal = goals.show_goal(goals_dir, "G-0001")
    dec.write_drafts(drafts_dir, dec.build_drafts(goal, _plan_basic(),
                                                  rules))
    ids = [d["id"] for d in dec.list_drafts(drafts_dir)]
    assert ids == ["D-0001", "D-0002"]


# -- 审批状态流转 ----------------------------------------------------------

def test_approve_flows_state(goals_dir, rules, drafts_dir):
    goal = goals.show_goal(goals_dir, "G-0001")
    dec.write_drafts(drafts_dir, dec.build_drafts(goal, _plan_basic(),
                                                  rules))
    result = dec.approve(drafts_dir, "D-0001")
    assert result["approval"] == dec.APPROVAL_APPROVED
    # 写回后正文仍在
    path = next(Path(drafts_dir).glob("D-0001-*.md"))
    _, body = goals.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert body == ""


def test_reject_flows_state(goals_dir, rules, drafts_dir):
    goal = goals.show_goal(goals_dir, "G-0001")
    dec.write_drafts(drafts_dir, dec.build_drafts(goal, _plan_basic(),
                                                  rules))
    result = dec.reject(drafts_dir, "D-0002")
    assert result["approval"] == dec.APPROVAL_REJECTED


def test_set_approval_rejects_invalid_state(goals_dir, rules, drafts_dir):
    goal = goals.show_goal(goals_dir, "G-0001")
    dec.write_drafts(drafts_dir, dec.build_drafts(goal, _plan_basic(),
                                                  rules))
    with pytest.raises(dec.DecomposeError):
        dec.set_approval(drafts_dir, "D-0001", "auto_publish")


def test_set_approval_missing_draft(goals_dir, rules, drafts_dir):
    with pytest.raises(dec.DecomposeError):
        dec.approve(drafts_dir, "D-9999")


# -- decompose 全链路（mock harness，不依赖真服务）-------------------------

class _FakeClient:
    """记录调用、按 canned 内容返回的假 harness 客户端。"""

    def __init__(self, content: str):
        self.content = content
        self.calls = []

    def decompose(self, goal_text, context):
        self.calls.append({"goal": goal_text, "context": context})
        return self.content


def test_decompose_end_to_end_with_fake_client(goals_dir, rules,
                                               drafts_dir, tmp_path):
    fake = _FakeClient(json.dumps(_plan_basic(), ensure_ascii=False))
    drafts = dec.decompose("G-0001", goals_dir,
                           repo="beacon", hive_dir=str(tmp_path),
                           rules_path=None, drafts_dir=drafts_dir,
                           log_file=tmp_path / "beacon.log",
                           client=fake)
    assert len(drafts) == 2
    assert fake.calls and "目标" in fake.calls[0]["goal"]
    # 上下文里带 git log / open 卡片 / lightmem 三段
    ctx = fake.calls[0]["context"]
    assert "git_log" in ctx and "open_cards" in ctx and "lightmem" in ctx
    # 落盘后可被审批队列读回
    assert [d["id"] for d in dec.list_drafts(drafts_dir)] == \
        ["D-0001", "D-0002"]


def test_decompose_rejects_bad_json(goals_dir, drafts_dir, tmp_path):
    fake = _FakeClient("这不是 JSON")
    with pytest.raises(dec.DecomposeError):
        dec.decompose("G-0001", goals_dir, drafts_dir=drafts_dir,
                      log_file=tmp_path / "beacon.log", client=fake)


def test_decompose_missing_goal(goals_dir, drafts_dir):
    with pytest.raises(goals.GoalError):
        dec.decompose("G-9999", goals_dir, drafts_dir=drafts_dir,
                      client=_FakeClient("[]"))


# -- 审批分级表加载 -------------------------------------------------------

def test_load_risk_rules(tmp_path):
    path = tmp_path / "risk_rules.yaml"
    path.write_text(
        "high_risk_patterns:\n  - 编译器核心\n  - 外发\n"
        "low_risk_patterns:\n  - docs\n  - 测试\n", encoding="utf-8")
    rules = dec.load_risk_rules(path)
    assert "编译器核心" in rules["high"]
    assert "docs" in rules["low"]
    task = {"title": "补测试", "body": "", "paths": []}
    assert dec.classify_risk(task, rules) == "low"
    task = {"title": "外发通道", "body": "", "paths": []}
    assert dec.classify_risk(task, rules) == "high"


def test_load_risk_rules_missing_file(tmp_path):
    with pytest.raises(dec.DecomposeError):
        dec.load_risk_rules(tmp_path / "absent.yaml")
