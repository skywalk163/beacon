# -*- coding: utf-8 -*-
"""灯台 Beacon · 目标队列 tests（goals 增删查改 / frontmatter 往返）。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import goals  # noqa: E402


@pytest.fixture()
def goals_dir(tmp_path):
    return tmp_path / "goals"


def test_add_creates_file_with_frontmatter(goals_dir):
    goal = goals.add_goal(goals_dir, "跑通最小闭环", priority="P1",
                          owner="skywalk")
    assert goal["id"] == "G-0001"
    assert goal["title"] == "跑通最小闭环"
    assert goal["priority"] == "P1"
    assert goal["auto_decompose"] is True
    assert goal["status"] == "active"
    files = list(goals_dir.glob("G-0001-*.md"))
    assert len(files) == 1


def test_add_increments_id(goals_dir):
    goals.add_goal(goals_dir, "第一个目标")
    goal = goals.add_goal(goals_dir, "第二个目标")
    assert goal["id"] == "G-0002"


def test_add_rejects_empty_title(goals_dir):
    with pytest.raises(goals.GoalError):
        goals.add_goal(goals_dir, "   ")


def test_add_with_body_roundtrip(goals_dir):
    body = "## 目标描述\n夜间跑批零干预。\n\n## 验收\nverify 全绿。\n"
    goals.add_goal(goals_dir, "带正文的目标", body=body)
    goal = goals.show_goal(goals_dir, "G-0001")
    path = Path(goal["_path"])
    text = path.read_text(encoding="utf-8")
    _, parsed_body = goals.parse_frontmatter(text)
    assert parsed_body == body  # 正文逐字节保留


def test_list_sorted_by_priority_then_id(goals_dir):
    goals.add_goal(goals_dir, "P2 目标", priority="P2")
    goals.add_goal(goals_dir, "P1 目标", priority="P1")
    goals.add_goal(goals_dir, "P1 目标二", priority="P1")
    ids = [g["id"] for g in goals.list_goals(goals_dir)]
    # priority 优先：P1 的 G-0002/G-0003 排在 P2 的 G-0001 前，同级按 id
    assert ids == ["G-0002", "G-0003", "G-0001"]


def test_list_filter_by_status(goals_dir):
    goals.add_goal(goals_dir, "目标甲")
    goals.add_goal(goals_dir, "目标乙")
    goals.update_status(goals_dir, "G-0001", "done")
    assert [g["id"] for g in goals.list_goals(goals_dir, "done")] == ["G-0001"]
    assert len(goals.list_goals(goals_dir, "active")) == 1


def test_show_missing_raises(goals_dir):
    with pytest.raises(goals.GoalError):
        goals.show_goal(goals_dir, "G-9999")


def test_update_status_validates(goals_dir):
    goals.add_goal(goals_dir, "状态流转")
    with pytest.raises(goals.GoalError):
        goals.update_status(goals_dir, "G-0001", "archived")
    goal = goals.update_status(goals_dir, "G-0001", "blocked")
    assert goal["status"] == "blocked"
    # 写回后正文仍在
    text = Path(goal["_path"]).read_text(encoding="utf-8")
    assert "状态流转" in text


def test_update_status_missing_goal(goals_dir):
    with pytest.raises(goals.GoalError):
        goals.update_status(goals_dir, "G-0001", "done")


def test_frontmatter_roundtrip_preserves_body_and_meta(goals_dir):
    body = "# 正文\n多行内容\n第二段\n"
    goals.add_goal(goals_dir, "往返测试", body=body)
    goal = goals.show_goal(goals_dir, "G-0001")
    goals.update_status(goals_dir, "G-0001", "partial")
    text = Path(goal["_path"]).read_text(encoding="utf-8")
    meta, parsed_body = goals.parse_frontmatter(text)
    assert parsed_body == body
    assert meta["status"] == "partial"
    assert meta["id"] == "G-0001"
    assert meta["title"] == "往返测试"


def test_summary_counts(goals_dir):
    goals.add_goal(goals_dir, "甲")
    goals.add_goal(goals_dir, "乙")
    goals.update_status(goals_dir, "G-0001", "done")
    summary = goals.goal_summary(goals_dir)
    assert summary == {"total": 2, "active": 1, "done": 1,
                       "partial": 0, "blocked": 0}


def test_list_missing_dir_returns_empty(tmp_path):
    assert goals.list_goals(tmp_path / "nope") == []
    assert goals.goal_summary(tmp_path / "nope")["total"] == 0


def test_parse_frontmatter_handles_quoted_and_booleans():
    text = '---\nid: G-0001\ntitle: "带引号标题"\nauto_decompose: false\n---\n正文\n'
    meta, body = goals.parse_frontmatter(text)
    assert meta["id"] == "G-0001"
    assert meta["title"] == "带引号标题"
    assert meta["auto_decompose"] is False
    assert body == "正文\n"
