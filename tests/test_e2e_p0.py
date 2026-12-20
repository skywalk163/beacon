# -*- coding: utf-8 -*-
"""灯台 Beacon · P0 全链路 e2e tests。

验收口径：跑一夜 ≥5 张卡零人工干预（分解除外）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import e2e  # noqa: E402


def _plan_five_cards():
    """夜间 5 张卡的分解计划（每张一 agent 会话粒度）。"""
    return [
        {"title": "灯台地基目标队列", "verify": "pytest -q tests/test_goals.py",
         "depends_on": [], "needs": ["code"], "paths": ["beacon/goals.py"],
         "body": "## 背景\n地基卡"},
        {"title": "灯台配置骨架", "verify": "pytest -q tests/test_config.py",
         "depends_on": ["灯台地基目标队列"], "needs": ["code"],
         "paths": ["beacon/config.py"], "body": "## 背景\n配置卡"},
        {"title": "分解器人审版", "verify": "pytest -q tests/test_decomposer.py",
         "depends_on": ["灯台地基目标队列"], "needs": ["code"],
         "paths": ["beacon/decomposer.py"], "body": "## 背景\n分解卡"},
        {"title": "派活器看门狗", "verify": "pytest -q tests/test_dispatcher.py",
         "depends_on": ["灯台地基目标队列"], "needs": ["code"],
         "paths": ["beacon/dispatcher.py"], "body": "## 背景\n派活卡"},
        {"title": "收口器与晨报", "verify": "pytest -q tests/test_closer.py",
         "depends_on": ["派活器看门狗"], "needs": ["code"],
         "paths": ["beacon/closer.py"], "body": "## 背景\n收口卡"},
    ]


def test_p0_e2e_five_cards_one_night(tmp_path):
    """全链路：goals→分解→派活→看门狗→收口→日报，5 卡零人工干预。"""
    result = e2e.run_p0_e2e(tmp_path, _plan_five_cards())

    # 1) 分解产出 5 张草稿（分解除外：人审 approve 在口径内）
    assert len(result["drafts"]) == 5
    # 2) 派活发布 5 张卡（零人工：repo 匹配 + 拓扑）
    assert len(result["published"]) == 5
    assert all(p["status"] == "published" for p in result["published"])
    # 3) 看门狗值守：夜间正常，无需动作
    assert result["watchdog_actions"] == []
    # 4) 收口 5 张卡（零人工：close + lightmem 沉淀 + 目标状态）
    assert len(result["closed"]) == 5
    assert all(c["closed"] for c in result["closed"])
    assert all(c["memory_id"].startswith("mem-") for c in result["closed"])
    # 5) lightmem 契约：visibility=tenant + permission.owner=目标 owner
    assert len(result["memories"]) == 5
    for payload in result["memories"]:
        assert payload["visibility"] == "tenant"
        assert payload["permission"]["owner"] == "skywalk"
    # 6) 目标状态 → done
    assert result["goal"]["status"] == "done"
    # 7) 日报：领 5 卡、完 5 张、失败 0 张
    assert result["stats"] == {"claimed": 5, "done": 5, "failed": 0}
    assert "领 5 卡、完 5 张、失败 0 张" in result["report_text"]
    assert result["report_path"].exists()


def test_p0_e2e_goal_queue_files(tmp_path):
    """goals/ 一个目标一个文件，全链路不丢正文与状态。"""
    from beacon import goals as goals_mod
    result = e2e.run_p0_e2e(tmp_path, _plan_five_cards())
    goal = goals_mod.show_goal(tmp_path / "goals", "G-0001")
    assert goal["status"] == "done"
    files = list((tmp_path / "goals").glob("G-*.md"))
    assert len(files) == 1


def test_p0_e2e_timeline_order(tmp_path):
    """时间线：drafts(5) → published(5) → closed(5) 单调推进。"""
    result = e2e.run_p0_e2e(tmp_path, _plan_five_cards())
    ids = [d["id"] for d in result["drafts"]]
    assert ids == [f"D-{i:04d}" for i in range(1, 6)]
    card_ids = [p["id"] for p in result["published"]]
    assert len(set(card_ids)) == 5
    closed_ids = [c["card_id"] for c in result["closed"]]
    assert sorted(closed_ids) == sorted(card_ids)
