# -*- coding: utf-8 -*-
"""灯台 Beacon · 夜跑编排器 tests（provider 注入 / 编排顺序 / dry-run 零写）。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import circuit_breaker as cb_mod  # noqa: E402
from beacon import auto_decompose as auto_dec_mod  # noqa: E402
from beacon import cli  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402
from beacon import orchestrator as orch  # noqa: E402
from beacon import preflight  # noqa: E402
from beacon import report as report_mod  # noqa: E402


@pytest.fixture(autouse=True)
def _lightmem_env(monkeypatch):
    """T-0967 起 closer 要求 lightmem 三环境变量（缺失显式报错）。"""
    monkeypatch.setenv("BEACON_LIGHTMEM_TENANT", "tenant-test")
    monkeypatch.setenv("BEACON_LIGHTMEM_USER", "user-test")
    monkeypatch.setenv("BEACON_LIGHTMEM_TOKEN", "tok-test-secret")


class _Completed:
    def __init__(self, rc, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def _flag(cmd: list, flag: str) -> str:
    if flag in cmd:
        idx = cmd.index(flag)
        if idx + 1 < len(cmd):
            return cmd[idx + 1]
    return ""


def _plan_two_low_risk():
    """两张低风险卡（文档/测试）→ 自动批准通道。"""
    return [
        {"title": "文档卡片一", "verify": "python -m pytest -q tests/test_goals.py",
         "depends_on": [], "needs": ["code"], "paths": ["docs/a.md"],
         "body": "文档/示例"},
        {"title": "测试卡片二", "verify": "python -m pytest -q tests/test_config.py",
         "depends_on": ["文档卡片一"], "needs": ["code"],
         "paths": ["tests/test_config.py"], "body": "测试"},
    ]


class _FakeHarness:
    def __init__(self, plan, events=None, fail=False):
        self.plan = plan
        self.events = events if events is not None else []
        self.fail = fail
        self.calls = []

    def decompose(self, goal_text, context):
        self.calls.append({"goal_text": goal_text, "context": dict(context)})
        self.events.append("harness:decompose")
        if self.fail:
            raise RuntimeError("harness 不可用")
        return json.dumps(self.plan, ensure_ascii=False)


class _NoCallHarness:
    def __init__(self):
        self.calls = []

    def decompose(self, goal_text, context):
        self.calls.append(goal_text)
        raise AssertionError("dry-run 不应创建分解会话")


class _FakePoster:
    def __init__(self, events=None, fail=False):
        self.events = events if events is not None else []
        self.fail = fail
        self.calls = []

    def __call__(self, url, payload, token="", timeout=10.0):
        self.calls.append({"url": url, "payload": dict(payload),
                           "token": token})
        self.events.append("poster:memory")
        if self.fail:
            raise RuntimeError("lightmem 不可用")
        return {"id": f"mem-{len(self.calls):03d}"}


class _NoCallPoster:
    def __call__(self, url, payload, token="", timeout=10.0):
        raise AssertionError("dry-run 不应写 lightmem")


class _FakeHive:
    """hive 状态机：task new → assign → list（可定时完成）→ close。"""

    def __init__(self, root, *, events=None, next_id=9500,
                 goal_id="G-0001", finish_after_lists=None,
                 pre_cards=None, auto_results_on_new=False):
        self.root = Path(root)
        self.results_dir = self.root / "results"
        self.events = events if events is not None else []
        self.next_id = next_id
        self.goal_id = goal_id
        self.finish_after_lists = finish_after_lists
        self.auto_results_on_new = auto_results_on_new
        self.cards = {c["id"]: dict(c) for c in (pre_cards or [])}
        self.calls = []
        self.list_calls = 0

    def _write_result(self, card_id, title=""):
        self.results_dir.mkdir(parents=True, exist_ok=True)
        payload = {"goal_id": self.goal_id, "agent": "teleagent-win",
                   "summary": f"{title or card_id} 完成", "verify": "verify 0"}
        (self.results_dir / f"{card_id}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8")

    def __call__(self, cmd, cwd, timeout=120.0):
        cmd = list(cmd)
        self.calls.append({"cmd": cmd, "cwd": str(cwd), "timeout": timeout})
        if "new" in cmd:
            self.next_id += 1
            card_id = f"T-{self.next_id}"
            title = _flag(cmd, "--title")
            self.cards[card_id] = {"id": card_id, "state": "ready",
                                   "title": title, "goal_id": self.goal_id}
            if self.auto_results_on_new:
                self._write_result(card_id, title)
            self.events.append(f"hive:new:{card_id}")
            return _Completed(0, f"已创建 {card_id}", "")
        if "assign" in cmd:
            card_id = _flag_pos(cmd, "assign")
            if card_id in self.cards:
                self.cards[card_id]["state"] = "assigned"
            self.events.append(f"hive:assign:{card_id}")
            return _Completed(0, "", "")
        if "list" in cmd:
            self.list_calls += 1
            if (self.finish_after_lists is not None
                    and self.list_calls >= self.finish_after_lists):
                for cid, card in self.cards.items():
                    if card["state"] in ("ready", "assigned", "claimed"):
                        card["state"] = "done"
                        self._write_result(cid, card.get("title", ""))
            self.events.append("hive:list")
            return _Completed(0, json.dumps(list(self.cards.values()),
                                            ensure_ascii=False), "")
        if "close" in cmd:
            card_id = _flag_pos(cmd, "close")
            if card_id in self.cards:
                self.cards[card_id]["state"] = "done"
            self.events.append(f"hive:close:{card_id}")
            return _Completed(0, f"已关闭 {card_id}", "")
        return _Completed(0, "", "")


def _flag_pos(cmd: list, sub: str) -> str:
    if sub in cmd:
        idx = cmd.index(sub)
        if idx + 1 < len(cmd):
            return cmd[idx + 1]
    return ""


class _ReadOnlyHive:
    """dry-run 用：只允许 task list（读状态），任何写命令直接失败。"""

    def __init__(self, cards=None):
        self.cards = list(cards or [])
        self.calls = []

    def __call__(self, cmd, cwd, timeout=120.0):
        cmd = list(cmd)
        self.calls.append(cmd)
        if "list" in cmd:
            return _Completed(0, json.dumps(self.cards, ensure_ascii=False), "")
        raise AssertionError(f"dry-run 不允许 hive 写命令：{cmd}")


def _setup_agents(root: Path, repo="beacon", agent="teleagent-win"):
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "agents.csv").write_text(
        f"name,host,mode,repos\n{agent},win10,manual,{repo};light\n",
        encoding="utf-8")


def _setup_goal(root: Path, title="灯台夜跑目标", **kwargs):
    params = dict(priority="P1", owner="skywalk", body="验收：夜间 ≥5 张卡")
    params.update(kwargs)
    return goals_mod.add_goal(root / "goals", title, **params)


def _result_file(results_dir: Path, card_id: str, goal_id="G-0001",
                 summary="完成"):
    results_dir.mkdir(parents=True, exist_ok=True)
    payload = {"goal_id": goal_id, "agent": "teleagent-win",
               "summary": summary, "verify": "verify 0"}
    (results_dir / f"{card_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return results_dir / f"{card_id}.json"


def _snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


def _ok_preflight():
    return {"ok": True, "checked_at": "2026-12-17T00:00:00+08:00",
            "probes": [], "failed": [], "missing_tokens": []}


# -- run_once 全链路与 provider 注入 ---------------------------------------

def test_run_once_full_pipeline_and_provider_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root)
    _setup_agents(root)
    _result_file(root / "results", "T-9501")
    _result_file(root / "results", "T-9502")
    events: list[str] = []
    harness = _FakeHarness(_plan_two_low_risk(), events=events)
    hive = _FakeHive(root, events=events, next_id=9500)
    poster = _FakePoster(events=events)

    result = orch.run_once(
        {"hive_dir": str(root / "fake-hive")}, root=root,
        harness=harness, hive_runner=hive, poster=poster,
        context_provider=lambda goal: {"git_log": "ok", "open_cards": ""})

    assert result["dry_run"] is False
    assert result["errors"] == []
    assert result["goals"] == 1

    # 1) 分解：harness 被调用一次，写 2 张草稿
    assert len(harness.calls) == 1
    assert "灯台夜跑目标" in harness.calls[0]["goal_text"]
    assert harness.calls[0]["context"] == {"git_log": "ok",
                                           "open_cards": ""}
    assert len(result["decompose"]["decomposed"]) == 1
    assert result["decompose"]["decomposed"][0]["count"] == 2

    # 2) 审批：T-1052 质量门禁接入后按「测试文件必须新建」判定——
    #    第 1 张（docs/a.md）低风险直发；第 2 张 paths 命中仓里已存在的
    #    tests/test_config.py（existing_test_path_collision）被判误拆，
    #    自愈回退人审。这是门禁生效的正确语义，不是放宽断言。
    assert (Path(orch.__file__).resolve().parent.parent
            / "tests" / "test_config.py").exists(), \
        "用例前提：本仓 tests/test_config.py 已存在，第 2 张才会判测试文件碰撞"
    approve = result["approve"]
    assert [i["draft_id"] for i in approve["auto_published"]] == ["D-0001"]
    assert [i["draft_id"] for i in approve["healed"]] == ["D-0002"]
    assert approve["healed"][0]["reasons"] == ["existing_test_path_collision"]
    assert approve["healed"][0]["previous_approval"] == "auto_publish"
    assert approve["applied"] is True
    assert approve["misdecompose_stats"] == {
        "healed": 1, "attempted": 2, "rate": 0.5,
        "target": auto_dec_mod.TARGET_MISDECOMPOSE_RATE,
        "formula": "healed / (auto_published + escalated + healed)"}
    # 质量统计落盘：state/quality_stats.json（verify_streak / 审计同口径）
    qs_path = Path(approve["quality_state"])
    assert qs_path == root / "state" / "quality_stats.json"
    qs = json.loads(qs_path.read_text(encoding="utf-8"))
    assert qs["auto_published"] == ["D-0001"]
    assert [i["draft_id"] for i in qs["healed"]] == ["D-0002"]
    assert qs["healed"][0]["reasons"] == ["existing_test_path_collision"]
    assert qs["misdecompose_rate"] == 0.5
    assert qs["attempted"] == 2

    # 3) 派活：只有直发的 D-0001 落成卡并 assign；被自愈的 D-0002 留在人审队列
    published = result["dispatch"]["published"]
    assert [p["id"] for p in published] == ["T-9501"]
    assert [p["draft_id"] for p in published] == ["D-0001"]
    assert all(p["status"] == "published" for p in published)
    assert all(p["agent"] == "teleagent-win" for p in published)
    assert result["dispatch"]["pending_approval"] == 1
    assert result["report"]["pending_approval"] == 1
    # 列表字段已归一成真 list（不是把 "[docs/a.md]" 按字符拆开）
    new_cmds = [c["cmd"] for c in hive.calls if "new" in c["cmd"]]
    assert len(new_cmds) == 1
    path_values = []
    for cmd in new_cmds:
        for i, token in enumerate(cmd):
            if token == "--paths" and i + 1 < len(cmd):
                path_values.append(cmd[i + 1])
    assert path_values == ["docs/a.md"]
    assert "[docs/a.md]" not in new_cmds[0]

    # 4) 看门狗：读 status，无异常动作（在途只有 T-9501 一张）
    assert result["watchdog"]["actions"] == []
    assert result["watchdog"]["summary"]["total"] == 1

    # 5) 收口：close + lightmem 沉淀 + 目标状态 done
    closed = result["closed"]
    assert [c["card_id"] for c in closed] == ["T-9501", "T-9502"]
    assert all(c["closed"] for c in closed)
    assert all(c["memory_id"].startswith("mem-") for c in closed)
    assert len(poster.calls) == 2
    for call in poster.calls:
        payload = call["payload"]
        assert payload["visibility"] == "tenant"
        assert payload["permission"]["owner"] == "skywalk"
        assert "G-0001" in payload["tags"]
    goal = goals_mod.show_goal(root / "goals", "G-0001")
    assert goal["status"] == "done"

    # 6) 晨报：落盘且统计正确
    assert result["report"]["written"] is True
    report_path = Path(result["report"]["path"])
    assert report_path.exists()
    text = report_path.read_text(encoding="utf-8")
    assert "领 2 卡、完 2 张、失败 0 张" in text
    assert result["stats"] == {"claimed": 2, "done": 2, "failed": 0}

    # 7) 编排顺序：harness → hive new/assign → hive list → close → poster
    first_harness = events.index("harness:decompose")
    first_new = events.index("hive:new:T-9501")
    first_list = events.index("hive:list")
    first_close = events.index("hive:close:T-9501")
    first_poster = events.index("poster:memory")
    assert first_harness < first_new < first_list < first_close < first_poster

    # 8) 状态文件记录已发布/已收口（防重复）：只登记直发成功的 D-0001
    state = json.loads((root / "state" / "orchestrator.json")
                       .read_text(encoding="utf-8"))
    assert set(state["published"]) == {"D-0001"}
    assert state["closed"] == ["T-9501", "T-9502"]


def test_run_once_rerun_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root)
    _setup_agents(root)
    _result_file(root / "results", "T-9501")
    _result_file(root / "results", "T-9502")
    events: list[str] = []
    harness = _FakeHarness(_plan_two_low_risk(), events=events)
    hive = _FakeHive(root, events=events)
    poster = _FakePoster(events=events)

    first = orch.run_once({"hive_dir": str(root / "hive")}, root=root,
                          harness=harness, hive_runner=hive, poster=poster,
                          context_provider=lambda goal: {})
    # 质量门禁：D-0001 直发、D-0002 判测试文件碰撞自愈（见全链路用例）
    assert len(first["published"]) == 1
    assert [i["draft_id"] for i in first["approve"]["healed"]] == ["D-0002"]
    second = orch.run_once({"hive_dir": str(root / "hive")}, root=root,
                           harness=harness, hive_runner=hive, poster=poster,
                           context_provider=lambda goal: {})
    # 第二次：不重复分解、不重复发卡、不重复收口，也不重复自愈告警
    assert second["errors"] == []
    assert second["decompose"]["decomposed"] == []
    assert second["dispatch"]["published"] == []
    assert second["closed"] == []
    assert second["approve"]["auto_published"] == []
    assert second["approve"]["healed"] == []
    new_calls = [c for c in hive.calls if "new" in c["cmd"]]
    assert len(new_calls) == 1
    close_calls = [c for c in hive.calls if "close" in c["cmd"]]
    assert len(close_calls) == 2
    assert len(poster.calls) == 2


def test_run_once_watchdog_actions_surfaced(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root, auto_decompose=False)
    _setup_agents(root)
    hive = _FakeHive(root, pre_cards=[
        {"id": "T-9002", "state": "shelved",
         "shelve_reason": "等外部资源到位"},
    ])
    result = orch.run_once({"hive_dir": str(root / "hive")}, root=root,
                           harness=_NoCallHarness(), hive_runner=hive,
                           poster=_NoCallPoster(),
                           context_provider=lambda goal: {})
    assert result["errors"] == []
    actions = result["watchdog"]["actions"]
    assert len(actions) == 1
    assert actions[0]["card"] == "T-9002"
    assert actions[0]["reason"] == "blocked"


def test_run_once_decompose_error_captured_not_fatal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root)
    _setup_agents(root)
    events: list[str] = []
    harness = _FakeHarness([], events=events, fail=True)
    hive = _FakeHive(root, events=events)
    result = orch.run_once({"hive_dir": str(root / "hive")}, root=root,
                           harness=harness, hive_runner=hive,
                           poster=_FakePoster(events=events),
                           context_provider=lambda goal: {})
    assert result["errors"]
    assert any(e["stage"] == "decompose" for e in result["errors"])
    assert "harness 不可用" in result["errors"][0]["error"]
    # 后续阶段仍继续执行（看门狗读了 status，晨报照常产出）
    assert result["watchdog"]["summary"]["total"] == 0
    assert result["report"]["written"] is True


# -- dry-run：连真服务读状态但零写副作用 -------------------------------------

def test_run_once_dry_run_zero_writes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root, title="目标一")
    _setup_goal(root, title="目标二")
    _setup_agents(root)
    drafts = root / "drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    (drafts / "D-0001-文档卡.md").write_text(
        "---\nid: D-0001\ngoal_id: G-0001\ntitle: 文档卡\n"
        "repo: beacon\npriority: P1\nneeds: [code]\n"
        "verify: python -m pytest -q tests/test_goals.py\n"
        "depends_on: []\npaths: [docs/a.md]\nrisk: low\n"
        "approval: approved\n---\n示例文档\n", encoding="utf-8")
    _result_file(root / "results", "T-9001")

    before = _snapshot(root)
    hive = _ReadOnlyHive(cards=[
        {"id": "T-9001", "state": "assigned", "title": "文档卡"}])
    harness = _NoCallHarness()
    result = orch.run_once(
        {"hive_dir": str(root / "hive")}, root=root, dry_run=True,
        harness=harness, hive_runner=hive, poster=_NoCallPoster())

    assert result["dry_run"] is True
    assert result["errors"] == []
    # 只读读状态：watchdog 调了 task list，没有任何写命令
    assert len(hive.calls) == 1 and "list" in hive.calls[0]
    # 已存在目标的草稿被跳过；另一个目标只列计划、不建会话
    planned_goals = [p["goal_id"] for p in result["decompose"]["planned"]]
    assert planned_goals == ["G-0002"]
    assert harness.calls == []
    # 已批准草稿只列派活计划（不发卡）
    assert len(result["dispatch"]["planned"]) == 1
    assert result["dispatch"]["planned"][0]["draft_id"] == "D-0001"
    assert result["dispatch"]["published"] == []
    # 待收口只列计划（不 close / 不写 lightmem）
    assert [p["card_id"] for p in result["closer"]["planned"]] == ["T-9001"]
    assert result["closer"]["closed"] == []
    # 晨报只在内存渲染，不落盘
    assert result["report"]["written"] is False
    assert "晨间日报" in result["report"]["preview"]
    # 零写副作用：文件系统逐字节不变，无状态文件 / 报告 / 日志新增
    assert _snapshot(root) == before
    assert not (root / "state").exists()
    assert not (root / "reports").exists()


def test_run_once_dry_run_reports_watchdog_actions_without_logging(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root, auto_decompose=False)
    _setup_agents(root)
    before = _snapshot(root)
    hive = _ReadOnlyHive(cards=[
        {"id": "T-9003", "state": "shelved", "shelve_reason": "等人"}])
    result = orch.run_once({"hive_dir": str(root / "hive")}, root=root,
                           dry_run=True, harness=_NoCallHarness(),
                           hive_runner=hive, poster=_NoCallPoster(),
                           context_provider=lambda goal: {})
    assert result["watchdog"]["read_only"] is True
    assert [a["reason"] for a in result["watchdog"]["actions"]] == ["blocked"]
    assert _snapshot(root) == before


# -- run_night：预检门禁、dry-run、循环收口 ---------------------------------

def test_run_night_preflight_failure_refuses_to_start(tmp_path):
    root = tmp_path
    _setup_goal(root)
    called = {"harness": 0, "hive": 0, "preflight": 0}

    def bad_preflight():
        called["preflight"] += 1
        return {"ok": False, "probes": [], "failed": ["lightmem"],
                "missing_tokens": [preflight.LIGHTMEM_TOKEN_ENV]}

    class _TripwireHarness:
        def decompose(self, *a, **kw):
            called["harness"] += 1
            raise AssertionError("preflight 失败不应进入分解")

    def tripwire_hive(cmd, cwd, timeout=120.0):
        called["hive"] += 1
        raise AssertionError("preflight 失败不应调用 hive")

    with pytest.raises(preflight.PreflightError) as info:
        orch.run_night({"hive_dir": str(root / "hive")}, root=root,
                       harness=_TripwireHarness(), hive_runner=tripwire_hive,
                       poster=_NoCallPoster(),
                       preflight_check=bad_preflight)
    assert "lightmem" in str(info.value)
    assert called == {"harness": 0, "hive": 0, "preflight": 1}


def test_run_night_dry_run_single_iteration_no_writes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root)
    _setup_agents(root)
    before = _snapshot(root)
    preflight_calls = []

    def ok_preflight():
        preflight_calls.append(1)
        return _ok_preflight()

    result = orch.run_night(
        {"hive_dir": str(root / "hive")}, root=root, dry_run=True,
        harness=_NoCallHarness(), hive_runner=_ReadOnlyHive(),
        poster=_NoCallPoster(), preflight_check=ok_preflight)

    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["iterations"] == 1
    assert result["stop_reason"] == "dry_run"
    assert len(preflight_calls) == 1
    assert len(result["runs"]) == 1
    assert result["runs"][0]["dry_run"] is True
    assert _snapshot(root) == before


def test_run_night_loops_until_goal_done(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root)
    _setup_agents(root)
    events: list[str] = []
    harness = _FakeHarness(_plan_two_low_risk(), events=events)
    # 第一次 list：卡片仍在途；第二次 list：卡片完成并落 results
    hive = _FakeHive(root, events=events, next_id=9500,
                     finish_after_lists=2)
    poster = _FakePoster(events=events)
    sleeps: list[float] = []

    result = orch.run_night(
        {"hive_dir": str(root / "hive")}, root=root,
        max_iterations=5, interval_seconds=0.25,
        sleep=sleeps.append,
        harness=harness, hive_runner=hive, poster=poster,
        context_provider=lambda goal: {},
        preflight_check=_ok_preflight)

    assert result["ok"] is True
    assert result["iterations"] == 2
    assert result["stop_reason"] == "goals_done"
    assert sleeps == [0.25]
    # 第一次发布 1 张（第 2 张被质量门禁自愈回人审），第二次收口 1 张；不重复发卡
    assert len(result["published"]) == 1
    assert len(result["closed"]) == 1
    assert result["stats"] == {"claimed": 1, "done": 1, "failed": 0}
    assert result["min_cards"] == 5
    assert result["min_cards_met"] is False
    assert len([c for c in hive.calls if "new" in c["cmd"]]) == 1
    goal = goals_mod.show_goal(root / "goals", "G-0001")
    assert goal["status"] == "done"
    # 只分解一次
    assert len(harness.calls) == 1


def test_run_night_stops_idle_when_no_inflight_no_progress(tmp_path,
                                                          monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root, auto_decompose=False)
    _setup_agents(root)
    # 没人能推进：无草稿、无在途卡 → 一轮后 idle 退出，不空转
    sleeps: list[float] = []
    result = orch.run_night(
        {"hive_dir": str(root / "hive")}, root=root,
        max_iterations=5, interval_seconds=0.01, sleep=sleeps.append,
        harness=_NoCallHarness(), hive_runner=_FakeHive(root),
        poster=_NoCallPoster(), preflight_check=_ok_preflight)
    assert result["iterations"] == 1
    assert result["stop_reason"] == "idle"
    assert sleeps == []


def test_run_night_max_iterations_and_max_hours(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root, auto_decompose=False)
    _setup_agents(root)
    # 有在途卡 → 不算 idle；只靠 max_iterations 停
    cards = [{"id": "T-9009", "state": "claimed", "claimed_at": ""}]
    hive = _FakeHive(root, pre_cards=cards)
    sleeps: list[float] = []
    result = orch.run_night(
        {"hive_dir": str(root / "hive")}, root=root,
        max_iterations=3, interval_seconds=0.5, sleep=sleeps.append,
        harness=_NoCallHarness(), hive_runner=hive,
        poster=_NoCallPoster(), preflight_check=_ok_preflight)
    assert result["iterations"] == 3
    assert result["stop_reason"] == "max_iterations"
    assert len(sleeps) == 2

    # max_hours 到点后不再开新一轮
    ticks = iter([0.0, 0.0, 10.0])
    result2 = orch.run_night(
        {"hive_dir": str(root / "hive")}, root=root,
        max_iterations=5, max_hours=0.001, clock=lambda: next(ticks),
        sleep=sleeps.append, harness=_NoCallHarness(),
        hive_runner=_FakeHive(root, pre_cards=cards),
        poster=_NoCallPoster(), preflight_check=_ok_preflight)
    assert result2["stop_reason"] == "deadline"
    assert result2["iterations"] == 1


# -- CLI 子命令接线 ---------------------------------------------------------

def test_cli_parser_has_new_subcommands():
    parser = cli.build_parser()
    args = parser.parse_args(["preflight", "--json"])
    assert args.command == "preflight" and args.json is True
    assert args.func is cli.cmd_preflight

    args = parser.parse_args(["run-once", "--dry-run"])
    assert args.command == "run-once" and args.dry_run is True
    assert args.func is cli.cmd_run_once

    args = parser.parse_args(["run-night", "--dry-run", "--max-iterations",
                              "3", "--max-hours", "8", "--interval", "5"])
    assert args.command == "run-night"
    assert args.max_iterations == 3
    assert args.max_hours == 8.0
    assert args.interval == 5.0
    assert args.func is cli.cmd_run_night


def test_cli_preflight_returns_nonzero_when_failed(tmp_path, monkeypatch,
                                                   capsys):
    root = tmp_path
    (root / "hive").mkdir()
    (root / "hive" / "hive.py").write_text("# fake\n", encoding="utf-8")
    monkeypatch.setenv("BEACON_LIGHTMEM_TOKEN", "lm-secret-value-123456")
    monkeypatch.delenv("BEACON_HARNESS_TOKEN", raising=False)
    # 不连真服务：把 http_get / hive runner 换掉
    monkeypatch.setattr(preflight, "_default_http_get",
                        lambda url, timeout=5.0, headers=None:
                        (200, json.dumps({"status": "ok"})))
    monkeypatch.setattr(
        preflight, "_default_hive_runner",
        lambda cmd, cwd, timeout=60.0: _Completed(
            0, json.dumps([{"id": "T-1"}])))
    rc = cli.main(["preflight", "--json", "--root", str(root)])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "lightharness" in payload["failed"]
    assert "lm-secret-value-123456" not in json.dumps(payload)


def test_cli_run_once_refuses_real_run_when_preflight_fails(tmp_path,
                                                            monkeypatch,
                                                            capsys):
    monkeypatch.delenv("BEACON_LIGHTMEM_TOKEN", raising=False)
    monkeypatch.delenv("BEACON_HARNESS_TOKEN", raising=False)
    monkeypatch.setattr(
        preflight, "_default_http_get",
        lambda url, timeout=5.0, headers=None:
        (200, json.dumps({"status": "ok"})))
    monkeypatch.setattr(
        preflight, "_default_hive_runner",
        lambda cmd, cwd, timeout=60.0: _Completed(0, "[]"))
    # 真跑路径必须被预检拦住，任何 provider 都不应被触达
    rc = cli.main(["run-once", "--root", str(tmp_path)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "预检未通过" in captured.out + captured.err


def test_cli_run_once_dry_run_still_produces_plan_on_preflight_fail(
        tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("BEACON_LIGHTMEM_TOKEN", raising=False)
    monkeypatch.delenv("BEACON_HARNESS_TOKEN", raising=False)
    monkeypatch.setattr(
        preflight, "_default_http_get",
        lambda url, timeout=5.0, headers=None:
        (200, json.dumps({"status": "ok"})))
    monkeypatch.setattr(
        preflight, "_default_hive_runner",
        lambda cmd, cwd, timeout=60.0: _Completed(0, "[]"))
    monkeypatch.setattr(
        orch, "_default_hive_runner",
        lambda cmd, cwd, timeout=120.0: _Completed(0, "[]"))
    rc = cli.main(["run-once", "--dry-run", "--root", str(tmp_path)])
    assert rc == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "预检未通过" in combined
    assert "dry-run（只读演练，零写副作用）" in combined


def test_format_run_result_is_human_readable():
    result = {
        "dry_run": True, "goals": 1,
        "decompose": {"planned": [{"goal_id": "G-0001"}], "skipped": []},
        "approve": {"skipped": False, "auto_published": [],
                    "human_review": [], "healed": []},
        "dispatch": {"planned": [{"draft_id": "D-0001", "title": "文档卡",
                                  "agent": "teleagent-win"}]},
        "watchdog": {"in_flight": [], "actions": []},
        "closer": {"planned": [{"card_id": "T-1", "goal_id": "G-0001"}]},
        "report": {"written": False},
        "stats": {"claimed": 1, "done": 1, "failed": 0},
        "errors": [],
    }
    text = orch.format_run_result(result)
    assert "dry-run" in text
    assert "D-0001" in text
    assert "T-1" in text
    assert "未写（dry-run）" in text

# -- T-0969：主循环接熔断 + 夜跑门禁加固 -------------------------------------

def _trip_breaker(root: Path, n: int = 3):
    cb = cb_mod.CircuitBreaker(
        state_path=root / "state" / "circuit_breaker.json",
        log_file=root / "beacon.log",
        snapshot_dir=root / "state")
    for i in range(n):
        cb.record_failure(f"test-fail-{i + 1}", now="2026-12-17T02:0%d:00+08:00" % i)
    return cb


def _write_approved_draft(root: Path, draft_id="D-0001"):
    drafts = root / "drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    (drafts / f"{draft_id}-卡片.md").write_text(
        f"---\nid: {draft_id}\ngoal_id: G-0001\ntitle: 文档卡\n"
        "repo: beacon\npriority: P1\nneeds: [code]\n"
        "verify: python -m pytest -q tests/test_goals.py\n"
        "depends_on: []\npaths: [docs/a.md]\nrisk: low\n"
        "approval: approved\n---\n示例\n", encoding="utf-8")


def test_circuit_open_blocks_publish_watchdog_gc_and_close(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root)
    _setup_agents(root)
    _write_approved_draft(root)
    _result_file(root / "results", "T-9501")
    cb = _trip_breaker(root)
    assert cb.is_open and not cb.allow_auto()
    # 一张租约超时卡（看门狗会判 requeue/gc）应被熔断拦截
    hive = _FakeHive(root, pre_cards=[
        {"id": "T-9002", "state": "claimed",
         "claimed_at": "2026-12-16T00:00:00+08:00",
         "lease_until": "2026-12-16T01:00:00+08:00"},
    ])
    result = orch.run_once({"hive_dir": str(root / "hive")}, root=root,
                           harness=_NoCallHarness(), hive_runner=hive,
                           poster=_NoCallPoster(),
                           context_provider=lambda goal: {},
                           circuit_breaker=cb)
    assert result["circuit"]["open"] is True
    assert result["circuit"]["allow_auto"] is False
    # 派活被拦截：不调用 hive task new
    assert result["dispatch"]["published"] == []
    assert result["dispatch"]["circuit_blocked"] == ["D-0001"]
    assert not any("new" in c["cmd"] for c in hive.calls)
    # 收口被拦截：不 close、不写 lightmem
    assert result["closer"]["closed"] == []
    assert result["closer"]["circuit_blocked"] == ["T-9501"]
    assert not any("close" in c["cmd"] for c in hive.calls)
    # 看门狗 gc/重排动作被拦截（只观测不落自动动作）
    assert result["watchdog"]["circuit_blocked"]
    assert result["watchdog"]["summary"]["acted"] == 0
    # 日报注明自动模式已停
    text = Path(result["report"]["path"]).read_text(encoding="utf-8")
    assert "自动模式已停" in text
    assert result["circuit"]["snapshot_path"]


def test_failure_counts_accumulate_until_circuit_trips(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root)
    _setup_agents(root)
    harness = _FakeHarness([], fail=True)
    hive = _FakeHive(root)
    poster = _FakePoster()

    r1 = orch.run_once({"hive_dir": str(root / "hive")}, root=root,
                       harness=harness, hive_runner=hive, poster=poster,
                       context_provider=lambda goal: {})
    assert r1["circuit"]["consecutive_failures"] == 1
    assert r1["circuit"]["open"] is False
    r2 = orch.run_once({"hive_dir": str(root / "hive")}, root=root,
                       harness=harness, hive_runner=hive, poster=poster,
                       context_provider=lambda goal: {})
    assert r2["circuit"]["consecutive_failures"] == 2
    assert r2["circuit"]["open"] is False
    r3 = orch.run_once({"hive_dir": str(root / "hive")}, root=root,
                       harness=harness, hive_runner=hive, poster=poster,
                       context_provider=lambda goal: {})
    assert r3["circuit"]["consecutive_failures"] == 3
    assert r3["circuit"]["open"] is True
    assert r3["circuit"]["allow_auto"] is False
    state = json.loads(
        (root / "state" / "circuit_breaker.json").read_text(encoding="utf-8"))
    assert state["open"] is True and state["auto_mode"] is False
    assert state["consecutive_failures"] == 3
    assert state["snapshot_path"]


def test_night_run_stops_immediately_when_circuit_trips(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root)
    _setup_agents(root)
    result = orch.run_night(
        {"hive_dir": str(root / "hive"), "circuit_fail_threshold": 1},
        root=root, max_iterations=5, interval_seconds=0.01,
        sleep=lambda s: None, harness=_FakeHarness([], fail=True),
        hive_runner=_FakeHive(root), poster=_FakePoster(),
        context_provider=lambda goal: {}, preflight_check=_ok_preflight)
    assert result["iterations"] == 1
    assert result["stop_reason"] == "circuit_open"
    run0 = result["runs"][0]
    assert run0["circuit"]["open"] is True
    # 现场快照落盘（复用 circuit_breaker._write_snapshot）
    snapshot = Path(run0["circuit"]["snapshot_path"])
    assert snapshot.exists()
    snap = json.loads(snapshot.read_text(encoding="utf-8"))
    assert snap["reason"] and "thresholds" in snap
    # 日报注明「自动模式已停」
    daily = (root / "reports" / "daily.md").read_text(encoding="utf-8")
    assert "自动模式已停" in daily


def test_manual_recover_then_continue_after_circuit_trip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_goal(root)
    _setup_agents(root)
    # 1) 熔断触发 → 夜跑停摆
    tripped = orch.run_night(
        {"hive_dir": str(root / "hive"), "circuit_fail_threshold": 1},
        root=root, max_iterations=3, interval_seconds=0.01,
        sleep=lambda s: None, harness=_FakeHarness([], fail=True),
        hive_runner=_FakeHive(root), poster=_FakePoster(),
        context_provider=lambda goal: {}, preflight_check=_ok_preflight)
    assert tripped["stop_reason"] == "circuit_open"
    cb = cb_mod.CircuitBreaker(
        state_path=root / "state" / "circuit_breaker.json",
        log_file=root / "beacon.log", snapshot_dir=root / "state")
    assert not cb.allow_auto()
    # 2) 人工恢复（需 operator）
    cb.recover("ops-human")
    assert cb.allow_auto()
    assert cb.state["recovered_by"] == "ops-human"
    # 3) 恢复后继续夜跑：正常发卡→收口
    events: list[str] = []
    good_hive = _FakeHive(root, events=events, finish_after_lists=2)
    continued = orch.run_night(
        {"hive_dir": str(root / "hive")}, root=root,
        max_iterations=4, interval_seconds=0.01, sleep=lambda s: None,
        harness=_FakeHarness(_plan_two_low_risk(), events=events),
        hive_runner=good_hive, poster=_FakePoster(events=events),
        context_provider=lambda goal: {}, preflight_check=_ok_preflight)
    assert continued["ok"] is True
    assert continued["stop_reason"] == "goals_done"
    # 恢复后仍按质量门禁走：1 张直发 + 1 张自愈回人审 → 1 卡在途、1 卡收口
    assert len(continued["published"]) == 1
    first_round = continued["runs"][0]
    assert [i["draft_id"] for i in first_round["approve"]["healed"]] == ["D-0002"]
    assert first_round["approve"]["misdecompose_rate"] == 0.5
    assert len(continued["closed"]) == 1
    assert continued["stats"] == {"claimed": 1, "done": 1, "failed": 0}
    assert continued["runs"][0]["circuit"]["allow_auto"] is True
