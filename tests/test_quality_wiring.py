# -*- coding: utf-8 -*-
"""T-1061 · W-2 分解质量主链路接线 tests（新 prompt / validate_paths / 质量统计落 state）。

覆盖：
- 真 decomposer 走 auto_decompose.build_quality_prompt（新 prompt 被真实使用）；
- orchestrator 真夜跑默认 HarnessClient 经接线后同样用新 prompt；
- 坏草稿被 validate_paths 拦下（已有测试碰撞 / 越界路径）→ 自愈回退人审 healed；
- 好草稿正常走低风险自动发布；
- 质量统计写入 state（decompose_quality.json / quality_stats.json），口径与 verify_streak 一致；
- 反证：旧 prompt 回放必须红（lint 失败 + 历史坏计划误拆率 ≥5%）；
- BEACON_DECOMPOSE_QUALITY=0 时回到旧行为（向后兼容）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import auto_decompose as auto_dec  # noqa: E402
from beacon import decomposer as dec  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402
from beacon import harness_client as hc_mod  # noqa: E402
from beacon import orchestrator as orch  # noqa: E402

RULES_PATH = ROOT / "config" / "risk_rules.yaml"


class _Completed:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _IdleHive:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, cwd=None, timeout=120.0):
        self.calls.append(list(cmd))
        return _Completed(0, "[]", "")


def _good_plan():
    """合规计划：新测试文件（不存在）+ 允许前缀路径 + 单一职责。"""
    return [{
        "title": "补质量接线文档示例",
        "repo": "beacon", "series": "beacon-night", "priority": "P2",
        "needs": ["code", "docs"],
        "verify": "python -m pytest -q tests/test_quality_good_wire.py",
        "depends_on": [],
        "paths": ["tests/test_quality_good_wire.py",
                  "docs/quality-wire.md"],
        "body": "新增质量接线说明文档与对应校验。",
    }]


def _bad_plan():
    """坏计划：已有测试碰撞 + .. 越界路径（两条都是低风险词命中 → 自动通道）。"""
    return [
        {"title": "测试配置碰撞",
         "verify": "python -m pytest -q tests/test_config.py",
         "depends_on": [], "needs": ["code"],
         "paths": ["tests/test_config.py"], "body": "改动已有测试文件。"},
        {"title": "测试越界路径",
         "verify": "python -m pytest -q tests/test_evil_wire.py",
         "depends_on": [], "needs": ["code"],
         "paths": ["../evil_wire.py"], "body": "越界路径样本。"},
    ]


class _FakeTransport:
    """模拟 lightharness：建会话 + 聊天，并记录 chat 的 messages。"""

    def __init__(self, plan):
        self.plan = plan
        self.calls = []

    def __call__(self, *, url, payload, headers, timeout):
        self.calls.append({"url": url, "payload": payload})
        if "/api/sessions" in url:
            return {"id": "sess-quality-1"}
        return {"choices": [{"message": {
            "content": json.dumps(self.plan, ensure_ascii=False)}}]}


class _PlanHarness:
    """简易假 harness（仅 decompose 接口，测试 orchestrator 注入路径）。"""

    def __init__(self, plan):
        self.plan = plan
        self.calls = []

    def decompose(self, goal_text, context):
        self.calls.append({"goal_text": goal_text, "context": context})
        return json.dumps(self.plan, ensure_ascii=False)


def _setup_root(tmp_path: Path) -> Path:
    goals_mod.add_goal(tmp_path / "goals", "灯台夜跑目标", priority="P1",
                       owner="skywalk", body="验收：分解质量接线")
    cfg = tmp_path / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "agents.csv").write_text(
        "name,host,mode,repos\nteleagent-win,win10,manual,beacon\n",
        encoding="utf-8")
    return tmp_path


class _NoPoster:
    def __call__(self, *a, **kw):
        raise AssertionError("本卡测试不应触发 lightmem poster")


# -- 1) 新 prompt 真的被使用 -------------------------------------------------

def _lightharness_client(plan):
    transport = _FakeTransport(plan)
    client = hc_mod.HarnessClient(
        base_url="http://127.0.0.1:60270", token="tok-test",
        model="buddy/hy4flash-free", transport=transport, env={})
    return client, transport


def test_real_decomposer_uses_quality_prompt(tmp_path):
    goals_dir = tmp_path / "goals"
    goals_mod.add_goal(goals_dir, "质量接线目标", priority="P1",
                       owner="skywalk")
    client, transport = _lightharness_client(_good_plan())
    dec.decompose("G-0001", goals_dir, repo=str(ROOT),
                  drafts_dir=tmp_path / "drafts",
                  log_file=tmp_path / "beacon.log", client=client)

    assert len(transport.calls) == 2
    messages = transport.calls[1]["payload"]["messages"]
    system_msg, user_msg = messages[0]["content"], messages[1]["content"]
    # system = 质量版 system prompt；user 含新 prompt 核心约束条款
    assert system_msg == auto_dec.QUALITY_SYSTEM_PROMPT
    combined = system_msg + "\n" + user_msg
    for clause in ("不得机械凑固定张数", "depends_on", "已有文件冲突",
                   "允许前缀", "无环"):
        assert clause in combined
    assert "existing_tests" in user_msg  # 仓内已有测试清单注入上下文
    # prompt 静态门禁全绿
    assert auto_dec.prompt_quality_lint(
        {"system": system_msg, "user": user_msg})["ok"] is True
    # 质量统计落 state/decompose_quality.json
    state = json.loads(
        (tmp_path / "state" / "decompose_quality.json")
        .read_text(encoding="utf-8"))
    assert state["quality"]["ok"] is True
    assert state["quality"]["invalid"] == 0
    assert state["quality"]["misdecompose_rate"] == 0.0


def test_orchestrator_default_harness_path_uses_new_prompt(tmp_path,
                                                           monkeypatch):
    """真夜跑链路（orchestrator + HarnessClient）经接线后发新 prompt。"""
    monkeypatch.chdir(tmp_path)
    root = _setup_root(tmp_path)
    client, transport = _lightharness_client(_good_plan())
    result = orch.run_once(
        {"hive_dir": str(root / "hive"), "auto_decompose": False},
        root=root, harness=client, hive_runner=_IdleHive(),
        poster=_NoPoster(), context_provider=lambda goal: {})
    assert result["errors"] == []
    assert len(result["decompose"]["decomposed"]) == 1
    chat = [c for c in transport.calls if "/chat/completions" in c["url"]]
    assert len(chat) == 1
    user_msg = chat[0]["payload"]["messages"][1]["content"]
    assert "不得机械凑固定张数" in user_msg
    assert "已有文件冲突" in user_msg
    assert "existing_tests" in user_msg


# -- 2) 坏草稿被 validate_paths 拦下 + 自愈回退人审 --------------------------

def test_bad_drafts_blocked_by_validate_paths_and_healed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = _setup_root(tmp_path)
    result = orch.run_once(
        {"hive_dir": str(root / "hive")}, root=root,
        harness=_PlanHarness(_bad_plan()), hive_runner=_IdleHive(),
        poster=_NoPoster(), context_provider=lambda goal: {})

    assert result["errors"] == []
    approve = result["approve"]
    healed = {item["draft_id"]: item["reasons"]
              for item in approve.get("healed", [])}
    assert set(healed) == {"D-0001", "D-0002"}
    assert "existing_test_path_collision" in healed["D-0001"]
    assert "out_of_bounds_path" in healed["D-0002"]
    # 不合格草稿不直接发布：无自动发布、无派活
    assert approve["auto_published"] == []
    assert result["dispatch"]["published"] == []
    # 自愈后草稿 approval 回退 need_approval（人审队列）
    for draft in dec.list_drafts(root / "drafts"):
        assert draft["approval"] == dec.APPROVAL_PENDING
    # 质量统计：误拆率 2/2 = 1.0（与 verify_streak 口径一致）
    stats = approve["misdecompose_stats"]
    assert stats["healed"] == 2 and stats["attempted"] == 2
    assert stats["rate"] == 1.0
    assert approve["misdecompose_rate"] == 1.0

    qstats = json.loads(
        (root / "state" / "quality_stats.json").read_text(encoding="utf-8"))
    assert len(qstats["healed"]) == 2
    assert qstats["misdecompose_stats"]["formula"] == \
        "healed / (auto_published + escalated + healed)"
    assert qstats["misdecompose_rate"] == 1.0

    dquality = json.loads(
        (root / "state" / "decompose_quality.json")
        .read_text(encoding="utf-8"))
    assert dquality["quality"]["ok"] is False
    assert dquality["quality"]["invalid"] == 2
    reasons = {i["id"]: i["reasons"]
               for i in dquality["quality"]["items"]}
    assert "existing_test_path_collision" in reasons["D-0001"]
    assert "out_of_bounds_path" in reasons["D-0002"]

    # 与 verify_streak 读取的 approve 列表口径对齐（run_night.json.runs[].approve）
    spec = importlib.util.spec_from_file_location(
        "verify_streak_mod", ROOT / "scripts" / "verify_streak.py")
    vs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vs)
    counts = vs._approve_counts({"runs": [{"approve": approve}]})
    assert counts == {"auto_published": 0, "escalated": 0, "healed": 2}


# -- 3) 好草稿正常发布 -------------------------------------------------------

def test_good_draft_auto_published_and_state_recorded(tmp_path):
    goals_dir = tmp_path / "goals"
    goals_mod.add_goal(goals_dir, "质量好草稿目标", priority="P1",
                       owner="skywalk")
    drafts_dir = tmp_path / "drafts"
    client, _ = _lightharness_client(_good_plan())
    dec.decompose("G-0001", goals_dir, repo=str(ROOT),
                  drafts_dir=drafts_dir, log_file=tmp_path / "beacon.log",
                  client=client)
    result = auto_dec.process(drafts_dir, rules_path=RULES_PATH,
                              log_file=tmp_path / "beacon.log",
                              repo_root=ROOT)
    assert [i["draft_id"] for i in result["auto_published"]] == ["D-0001"]
    assert result["healed"] == []
    assert result["misdecompose_rate"] == 0.0
    drafts = dec.list_drafts(drafts_dir)
    assert drafts[0]["approval"] == dec.APPROVAL_APPROVED
    qstats = json.loads(
        (tmp_path / "state" / "quality_stats.json").read_text(
            encoding="utf-8"))
    assert qstats["auto_published"] == ["D-0001"]
    assert qstats["healed"] == []
    assert qstats["misdecompose_stats"]["rate"] == 0.0


# -- 4) 反证：旧 prompt 回放必须红 -------------------------------------------

OLD_PROMPT = (
    "你是任务分解器。只输出 JSON 数组，不要 Markdown 代码围栏，不要解释。"
    "请只输出一个以 [ 开头的 JSON 数组（正好 5 项）。每项字段：title、repo、"
    "series、priority、needs、verify、depends_on(空数组 [])、paths、body。"
    "直接输出 JSON 数组。"
)


def _replay_transport(plan):
    state = {"n": 0}

    def transport(*, url, payload, headers, timeout):
        if "/api/sessions" in url:
            return {"id": "replay-1"}
        state["n"] += 1
        return {"choices": [{"message": {
            "content": json.dumps(plan, ensure_ascii=False)}}]}
    return transport


def test_old_prompt_replay_must_be_red():
    old_prompt = {"system": "你是任务分解器。", "user": OLD_PROMPT}
    assert auto_dec.prompt_quality_lint(old_prompt)["ok"] is False
    # 旧 prompt + 历史坏计划（已有测试碰撞）→ 回放必须红
    plan = auto_dec.replay_with_quality_prompt(
        "目标：旧提示词回放", _replay_transport(_bad_plan()),
        rules_path=RULES_PATH, repo_root=ROOT, prompt=old_prompt)
    verdict = auto_dec.evaluate_plan_quality(
        plan, auto_dec.load_rules(RULES_PATH), repo_root=ROOT,
        prompt=old_prompt)
    assert verdict["ok"] is False
    assert verdict["prompt_lint"]["ok"] is False
    assert verdict["misdecompose_rate"] >= 0.05
    assert verdict["invalid"] >= 1
    reasons = [r for item in verdict["items"] for r in item["reasons"]]
    assert "existing_test_path_collision" in reasons

    # 同口径新 prompt + 合规计划 → 绿
    good = auto_dec.replay_with_quality_prompt(
        "目标：新提示词回放", _replay_transport(_good_plan()),
        rules_path=RULES_PATH, repo_root=ROOT)
    verdict2 = auto_dec.evaluate_plan_quality(
        good, auto_dec.load_rules(RULES_PATH), repo_root=ROOT,
        prompt=auto_dec.build_quality_prompt(
            "目标：新提示词回放", {}, auto_dec.load_rules(RULES_PATH),
            repo_root=ROOT))
    assert verdict2["ok"] is True
    assert verdict2["misdecompose_rate"] == 0.0
    assert verdict2["invalid"] == 0


# -- 5) opt-out 向后兼容 -----------------------------------------------------

def test_quality_disabled_restores_legacy_behavior(tmp_path, monkeypatch):
    monkeypatch.setenv("BEACON_DECOMPOSE_QUALITY", "0")
    assert dec.quality_enabled() is False
    goals_dir = tmp_path / "goals"
    goals_mod.add_goal(goals_dir, "旧行为目标", priority="P1",
                       owner="skywalk")
    # 临时把 HarnessClient.decompose 还原为接线前原函数，模拟未安装 hook
    cls = hc_mod.HarnessClient
    hooked = cls.decompose
    if getattr(hooked, "_beacon_quality_hook", False):
        monkeypatch.setattr(cls, "decompose", hooked._beacon_original)
        assert dec.install_quality_decompose_hook() is False
    client, transport = _lightharness_client(_good_plan())
    dec.decompose("G-0001", goals_dir, repo=str(ROOT),
                  drafts_dir=tmp_path / "drafts",
                  log_file=tmp_path / "beacon.log", client=client)
    # 旧行为：旧 prompt（正好 5 项 / depends_on 空数组）仍在用
    user_msg = transport.calls[1]["payload"]["messages"][1]["content"]
    assert "正好 5 项" in user_msg
    assert "不得机械凑固定张数" not in user_msg
    # 未跑质量评估 → 无 decompose_quality.json
    assert not (tmp_path / "state" / "decompose_quality.json").exists()