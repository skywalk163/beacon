# -*- coding: utf-8 -*-
"""灯台 Beacon · 派活器 tests（派活拓扑 / agents 匹配 / 竞争去重，mock hive）。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import dispatcher as disp  # noqa: E402


class _FakeRunner:
    """记录调用、按 canned stdout 响应的假 hive runner。"""

    def __init__(self, outputs: list[str]):
        self.outputs = list(outputs)
        self.calls = []

    def __call__(self, cmd, cwd, timeout=120.0):
        self.calls.append(list(cmd))
        if "assign" in cmd:
            return _FakeResult(0, "", "")
        out = self.outputs.pop(0) if self.outputs else "已创建 T-0944"
        return _FakeResult(0, out, "")


class _FakeResult:
    def __init__(self, rc, out, err):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


@pytest.fixture()
def agents_csv(tmp_path):
    path = tmp_path / "agents.csv"
    path.write_text(
        "name,host,mode,repos\n"
        "teleagent-win,win10,manual,beacon;light\n"
        "fb98-dsh,fb98,manual,light\n",
        encoding="utf-8")
    return path


# -- agents.csv -----------------------------------------------------------

def test_load_agents_csv(tmp_path):
    path = tmp_path / "agents.csv"
    path.write_text(
        "name,host,mode,repos\n"
        "teleagent-win,win10,manual,beacon;light\n",
        encoding="utf-8")
    agents = disp.load_agents(path)
    assert len(agents) == 1
    assert agents[0]["name"] == "teleagent-win"
    assert agents[0]["repos"] == ["beacon", "light"]


def test_load_agents_missing_file(tmp_path):
    assert disp.load_agents(tmp_path / "absent.csv") == []


# -- 匹配 -----------------------------------------------------------------

def test_match_agent_by_repo(agents_csv):
    agents = disp.load_agents(agents_csv)
    draft = {"repo": "beacon", "title": "t"}
    assert disp.match_agent(draft, agents) == "teleagent-win"


def test_match_agent_public_pool(agents_csv):
    agents = disp.load_agents(agents_csv)
    draft = {"repo": "unknown-repo", "title": "t"}
    assert disp.match_agent(draft, agents) is None


# -- 拓扑排序 -------------------------------------------------------------

def _draft(did, priority="P2", deps=()):
    return {"id": did, "priority": priority, "depends_on": list(deps),
            "approval": "approved", "title": f"草稿{did}"}


def test_topo_sort_respects_deps_and_priority():
    drafts = [_draft("D-0003", "P1"), _draft("D-0001", "P1", ["D-0002"]),
              _draft("D-0002", "P1")]
    ordered = [d["id"] for d in disp.topo_sort(drafts)]
    # P1 优先；D-0001 依赖 D-0002 → D-0002 先
    assert ordered == ["D-0002", "D-0001", "D-0003"]


def test_topo_sort_cycle_rejected():
    drafts = [_draft("D-0001", deps=["D-0002"]),
              _draft("D-0002", deps=["D-0001"])]
    with pytest.raises(disp.DispatchError):
        disp.topo_sort(drafts)


# -- load_approved_drafts -------------------------------------------------

def test_load_approved_only(tmp_path):
    from beacon import goals as goals_mod
    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir()
    for did, approval in (("D-0001", "approved"), ("D-0002", "need_approval")):
        (drafts_dir / f"{did}-x.md").write_text(
            f"---\nid: {did}\napproval: {approval}\ntitle: t\n---\nbody\n",
            encoding="utf-8")
    approved = disp.load_approved_drafts(drafts_dir)
    assert [d["id"] for d in approved] == ["D-0001"]


# -- publish --------------------------------------------------------------

def _draft_full(did="D-0001"):
    return {
        "id": did, "goal_id": "G-0001", "title": "示例卡",
        "repo": "beacon", "series": "beacon-p0", "priority": "P1",
        "needs": ["code"], "verify": "python -m pytest -q tests/",
        "depends_on": [], "paths": ["beacon/x.py"], "risk": "low",
        "approval": "approved", "body": "## 背景\n示例。",
    }


def test_publish_card_ok(tmp_path):
    runner = _FakeRunner(["已创建 T-0944"])
    result = disp.publish_card(_draft_full(), hive_dir=tmp_path,
                              agent="teleagent-win", runner=runner)
    assert result["status"] == "published"
    assert result["id"] == "T-0944"
    assert result["agent"] == "teleagent-win"
    # 两次调用：task new + assign
    assert len(runner.calls) == 2
    assert "task" in runner.calls[0] and "new" in runner.calls[0]
    assert "assign" in runner.calls[1]


def test_publish_card_lost_on_push_reject(tmp_path):
    """push 被拒 = 被抢（git-as-queue 天然去重）→ status=lost 交看门狗。"""
    runner = _FakeRunner(["! [remote rejected] (被别的 agent 抢走)"])
    result = disp.publish_card(_draft_full(), hive_dir=tmp_path,
                              agent=None, runner=runner)
    assert result["status"] == "lost"
    assert result["id"] is None


def test_publish_card_failed(tmp_path):
    runner = _FakeRunner(["usage: hive task ... 错误：项目名非法"])
    with pytest.raises(disp.DispatchError):
        disp.publish_card(_draft_full(), hive_dir=tmp_path, runner=runner)


def test_publish_card_no_assign_when_public_pool(tmp_path):
    runner = _FakeRunner(["已创建 T-0945"])
    result = disp.publish_card(_draft_full(), hive_dir=tmp_path,
                              agent=None, runner=runner)
    assert result["status"] == "published"
    assert len(runner.calls) == 1  # 公共池不 assign


# -- dispatch 全链路 ------------------------------------------------------

def test_dispatch_end_to_end(tmp_path, agents_csv):
    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir()
    from beacon import goals as goals_mod
    for did, deps in (("D-0001", "[]"), ("D-0002", "[D-0001]")):
        (drafts_dir / f"{did}-x.md").write_text(
            f"---\nid: {did}\napproval: approved\ntitle: 已批准草稿{did}\n"
            f"repo: beacon\npriority: P1\nverify: pytest -q\ndepends_on: {deps}\n"
            f"needs: [code]\npaths: [a.py]\n---\nbody\n", encoding="utf-8")
    runner = _FakeRunner(["已创建 T-0944", "已创建 T-0945"])
    results = disp.dispatch(drafts_dir, hive_dir=tmp_path,
                            agents_csv=agents_csv, runner=runner)
    assert [r["id"] for r in results] == ["T-0944", "T-0945"]
    assert all(r["status"] == "published" for r in results)
    assert results[0]["agent"] == "teleagent-win"  # repo=beacon 匹配上


# -- T-0968：多 paths 一次传全（反证：改回循环多传必须红） --------------------

def _flag_occurrences(cmd: list, flag: str) -> int:
    return sum(1 for token in cmd if token == flag)


def _flag_values(cmd: list, flag: str) -> list:
    if flag not in cmd:
        return []
    idx = cmd.index(flag)
    values = []
    for token in cmd[idx + 1:]:
        if str(token).startswith("--"):
            break
        values.append(token)
    return values


def test_publish_card_merges_all_paths_into_single_flag(tmp_path):
    draft = _draft_full()
    draft["paths"] = ["beacon/a.py", "beacon/b.py", "tests/test_a.py"]
    draft["needs"] = ["code", "python", "pytest"]
    draft["depends_on"] = ["T-0900", "T-0901"]
    runner = _FakeRunner(["已创建 T-0968"])
    disp.publish_card(draft, hive_dir=tmp_path, agent=None, runner=runner)
    cmd = runner.calls[0]
    assert _flag_occurrences(cmd, "--paths") == 1
    assert _flag_values(cmd, "--paths") == draft["paths"]
    assert _flag_occurrences(cmd, "--needs") == 1
    assert _flag_values(cmd, "--needs") == draft["needs"]
    assert _flag_occurrences(cmd, "--depends") == 1
    assert _flag_values(cmd, "--depends") == draft["depends_on"]


def test_old_multi_flag_loop_would_fail_single_flag_assertion(tmp_path):
    """反证：旧实现 for p in paths: cmd += ["--paths", p] 会重复 --paths。"""
    draft = _draft_full()
    draft["paths"] = ["beacon/a.py", "beacon/b.py"]
    broken: list[str] = []
    for path in draft["paths"]:
        broken += ["--paths", path]
    # 旧 cmd 违反新断言（出现 2 次），修复后必须只出现 1 次且值完整
    assert _flag_occurrences(broken, "--paths") == 2
    runner = _FakeRunner(["已创建 T-0968"])
    disp.publish_card(draft, hive_dir=tmp_path, agent=None, runner=runner)
    cmd = runner.calls[0]
    assert _flag_occurrences(cmd, "--paths") == 1
    assert _flag_values(cmd, "--paths") == ["beacon/a.py", "beacon/b.py"]


# -- T-0968：config/agents.csv 落位 + 加载/repos 匹配 -------------------------

def test_repo_agents_csv_loads_and_matches_beacon_agents():
    csv_path = Path(__file__).resolve().parent.parent / "config" / "agents.csv"
    assert csv_path.exists()
    agents = disp.load_agents(csv_path)
    by_name = {a["name"]: a for a in agents}
    for name in ("teleagent-win", "deepseek-win", "fb98-dsh"):
        assert name in by_name
        assert "beacon" in by_name[name]["repos"]
        assert by_name[name]["abilities"]
        assert by_name[name]["capabilities"]
    for name in ("teleagent-win", "deepseek-win", "fb98-dsh"):
        assert disp.match_agent({"repo": "beacon"}, agents) == "teleagent-win"
    # 匹配逻辑本身对任一 agent 的 repos 生效
    assert disp.match_agent({"repo": "beacon"}, [by_name["fb98-dsh"]]) == "fb98-dsh"
