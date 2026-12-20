# -*- coding: utf-8 -*-
"""灯台 Beacon · P0 全链路 e2e（本地 mock，不依赖真服务）。

链路：goals → 分解 → 派活 → 看门狗 → 收口 → 日报。
验收口径：跑一夜 ≥5 张卡零人工干预（分解除外）。

mock 注入点：
- FakeHarness：分解会话（返回 canned 计划 JSON）
- FakeHive：派活/看门狗/收口三阶段共用的卡片状态机
- FakePoster：lightmem 沉淀
"""
from __future__ import annotations

import json
from pathlib import Path

from . import closer as closer_mod
from . import decomposer as dec_mod
from . import dispatcher as disp_mod
from . import goals as goals_mod
from . import report as report_mod
from . import watchdog as wd_mod


class FakeHarness:
    """分解会话 mock：返回 canned 计划。"""

    def __init__(self, plan: list[dict]):
        self.plan = plan

    def decompose(self, goal_text: str, context: dict) -> str:
        return json.dumps(self.plan, ensure_ascii=False)


class FakeHive:
    """hive mock：卡片状态机（task new → claimed → done + results）。"""

    def __init__(self):
        self.cards: dict[str, dict] = {}
        self.results: dict[str, dict] = {}
        self.next_id = 9500

    # dispatcher runner 协议：__call__(cmd, cwd, timeout) -> Completed
    def __call__(self, cmd, cwd, timeout=120.0):
        cmd = list(cmd)
        out = ""
        if "new" in cmd:
            self.next_id += 1
            card_id = f"T-{self.next_id}"
            title = _flag_value(cmd, "--title")
            goal_id = _flag_value(cmd, "--goal-id")
            self.cards[card_id] = {"id": card_id, "state": "ready",
                                   "title": title, "goal_id": goal_id}
            out = f"已创建 {card_id}"
        elif "assign" in cmd:
            card_id = _positional_after(cmd, "assign")
            self.cards[card_id]["state"] = "assigned"
        elif "list" in cmd:
            out = json.dumps(list(self.cards.values()), ensure_ascii=False)
        return _Completed(0, out, "")

    def claim_all(self, agent: str = "teleagent-win"):
        """模拟夜间各卡被 agent 认领。"""
        for card in self.cards.values():
            if card["state"] in ("ready", "assigned"):
                card["state"] = "claimed"
                card["owner"] = agent

    def finish_all(self, results_dir: Path, goal_id: str,
                  agent: str = "teleagent-win", verify: str = "verify 0"):
        """模拟夜间执行完成：全部 done + results/<task>.json。"""
        results_dir.mkdir(parents=True, exist_ok=True)
        for card in self.cards.values():
            card["state"] = "done"
            result = {"goal_id": goal_id, "agent": agent,
                      "summary": f"{card['title']} 完成", "verify": verify}
            self.results[card["id"]] = result
            (results_dir / f"{card['id']}.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2),
                encoding="utf-8")

    def status_list(self) -> list[dict]:
        """看门狗轮询口径的 status JSON。"""
        return list(self.cards.values())


class _Completed:
    def __init__(self, rc, out, err):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def _flag_value(cmd: list[str], flag: str) -> str:
    if flag in cmd:
        i = cmd.index(flag)
        if i + 1 < len(cmd):
            return cmd[i + 1]
    return ""


def _positional_after(cmd: list[str], sub: str) -> str:
    if sub in cmd:
        i = cmd.index(sub)
        if i + 1 < len(cmd):
            return cmd[i + 1]
    return ""


def fake_poster(capture: list[dict]):
    """lightmem mock：记录 payload，返回 memory_id。"""

    def poster(url: str, payload: dict, token: str = "",
               timeout: float = 10.0) -> dict:
        capture.append(dict(payload))
        return {"id": f"mem-{len(capture):04d}"}

    return poster


# ---------------------------------------------------------------------------
# e2e 主链路
# ---------------------------------------------------------------------------

def run_p0_e2e(root: Path, plan: list[dict],
               goal_title: str = "示例目标",
               rules_path: str | Path | None = None) -> dict:
    """跑一「夜」全链路（秒级模拟），返回时间线与日报。"""
    goals_dir = root / "goals"
    drafts_dir = root / "drafts"
    results_dir = root / "results"
    for d in (goals_dir, drafts_dir, results_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 1) 收目标（人工入口，唯一人工动作：goal 已由调用方/此处新增）
    goal = goals_mod.add_goal(goals_dir, goal_title, priority="P1",
                              owner="skywalk",
                              body="验收：夜间 ≥5 张卡零人工干预")
    # 2) 分解（P0 人审版：产草稿 → 全部人工 approve 属「分解除外」口径）
    fake_harness = FakeHarness(plan)
    drafts = dec_mod.decompose(goal["id"], goals_dir, repo="beacon",
                               drafts_dir=drafts_dir,
                               rules_path=rules_path,
                               log_file=root / "beacon.log",
                               client=fake_harness)
    for draft in drafts:  # 人审动作（口径：分解除外）
        if draft["approval"] != dec_mod.APPROVAL_APPROVED:
            dec_mod.set_approval(drafts_dir, draft["id"],
                                 dec_mod.APPROVAL_APPROVED,
                                 log_file=root / "beacon.log")
    # 3) 派活（零人工：匹配 + 拓扑 + 发布）
    fake_hive = FakeHive()
    published = disp_mod.dispatch(drafts_dir, hive_dir=".",
                                  agents_csv=root / "agents.csv",
                                  runner=fake_hive)
    # 4) 看门狗值守（零人工：轮询判定，夜间全 ok）
    verdicts = wd_mod.run_once(hive_dir=".",
                                rules={"lease_minutes": 120,
                                       "max_retries": 3,
                                       "silence_minutes": 30},
                                runner=_StatusRunner(fake_hive))
    # 5) 夜间执行：claim → done → results（模拟零人工完成）
    fake_hive.claim_all()
    fake_hive.finish_all(results_dir, goal["id"])
    # 6) 收口（零人工：close + lightmem + 目标状态）
    # T-0967 起 persist_memory 强制要求 lightmem 环境变量（缺失明确报错）；
    # e2e 全链路用 fake poster，环境变量仅注入测试值供前置校验通过。
    mem_capture: list[dict] = []
    closed = closer_mod.collect_close(
        results_dir, goals_dir, hive_dir="",
        poster=fake_poster(mem_capture),
        log_file=root / "beacon.log",
        env={"BEACON_LIGHTMEM_TENANT": "beacon",
             "BEACON_LIGHTMEM_USER": "skywalk",
             "BEACON_LIGHTMEM_TOKEN": "e2e-fake-token"})
    # 7) 晨报（零人工：文件输出）
    stats = report_mod.build_stats(closed)
    report_path = report_mod.write_daily(
        root / "reports" / "daily.md", stats,
        conclusions=[f"{c['card_id']} 已收口（memory {c['memory_id']}）"
                     for c in closed],
        suggestions=["继续观察看门狗四类异常命中率",
                     "晨报成本列待 P1（T-0948/T-0949）"])
    return {
        "goal": goals_mod.show_goal(goals_dir, goal["id"]),  # 收口后的最新状态
        "drafts": drafts,
        "published": published,
        "watchdog_actions": verdicts["actions"],
        "closed": closed,
        "memories": mem_capture,
        "stats": stats,
        "report_path": report_path,
        "report_text": report_path.read_text(encoding="utf-8"),
    }


class _StatusRunner:
    """把看门狗 runner 请求转成 FakeHive 状态 JSON。"""

    def __init__(self, fake_hive: FakeHive):
        self.fake_hive = fake_hive

    def __call__(self, cmd, cwd, timeout=60.0):
        return _Completed(0, json.dumps(self.fake_hive.status_list(),
                                        ensure_ascii=False), "")
