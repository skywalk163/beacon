# -*- coding: utf-8 -*-
"""T-1336 · 分解防重复门禁测试。

覆盖：
1. 复现 G-0001 场景：先发布一批成功 → 清草稿/清编排状态后重跑分解+派活 → 0 新卡、台账记 dedupe；
2. 同夜重跑幂等（不再分解、不再发卡）；
3. 不同目标（不同 paths）/ 同目标不同 paths 正常发卡；跨批同题需显式 force；
4. hive 存量活跃卡（同 repo+paths+title 且非 closed/done）→ 告警式拦截；closed/done 不拦；
5. 反证：关掉门禁或清台账则重复发（判据真能红）；
6. 台账/审计证据：dispatch.deduped 审计、台账 deduped 列表、published 条目字段；
7. 文档口径：docs/runbook.md 补节（重复卡成因 / 去重口径 / closed 作废统计口径）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import dispatcher as disp  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402
from beacon import orchestrator as orch  # noqa: E402


class _Completed:
    def __init__(self, rc, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _FakeHive:
    """最小 hive runner：task new / assign / list / close。"""

    def __init__(self, next_id=9700):
        self.next_id = next_id
        self.cards: list[dict] = []
        self.calls: list[list] = []

    def __call__(self, cmd, cwd, timeout=120.0):
        cmd = list(cmd)
        self.calls.append(cmd)
        if "new" in cmd:
            self.next_id += 1
            card_id = f"T-{self.next_id}"
            title = ""
            if "--title" in cmd:
                title = cmd[cmd.index("--title") + 1]
            self.cards.append({"id": card_id, "state": "ready",
                               "title": title})
            return _Completed(0, f"已创建 {card_id}", "")
        if "assign" in cmd:
            return _Completed(0, "", "")
        if "list" in cmd:
            return _Completed(0, json.dumps(self.cards, ensure_ascii=False), "")
        if "close" in cmd:
            return _Completed(0, "已关闭", "")
        return _Completed(0, "", "")

    def new_count(self) -> int:
        return sum(1 for c in self.calls if "new" in c)


class _FakeRunner:
    """publish_card 用假 runner（只认 new / assign）。"""

    def __init__(self, next_id=9400):
        self.next_id = next_id
        self.calls: list[list] = []

    def __call__(self, cmd, cwd, timeout=120.0):
        cmd = list(cmd)
        self.calls.append(cmd)
        if "new" in cmd:
            self.next_id += 1
            return _Completed(0, f"已创建 T-{self.next_id}", "")
        return _Completed(0, "", "")

    def new_count(self) -> int:
        return sum(1 for c in self.calls if "new" in c)


class _FakeHarness:
    def __init__(self, plan):
        self.plan = plan
        self.calls = 0

    def decompose(self, goal_text, context):
        self.calls += 1
        return json.dumps(self.plan, ensure_ascii=False)


class _NoopPoster:
    def __call__(self, url, payload, token="", timeout=10.0):
        return {"id": "mem-test"}


def _plan_two_docs():
    return [
        {"title": "文档卡片一",
         "verify": "python -m pytest -q tests/test_goals.py",
         "depends_on": [], "needs": ["code"],
         "paths": ["docs/dedupe-a.md"], "body": "文档/示例"},
        {"title": "文档卡片二",
         "verify": "python -m pytest -q tests/test_goals.py",
         "depends_on": [], "needs": ["code"],
         "paths": ["docs/dedupe-b.md"], "body": "文档/示例"},
    ]


def _draft(tid="D-0001", *, goal_id="G-0001", title="文档卡片一",
           repo="beacon", paths=None, draft_id=None):
    return {
        "id": draft_id or tid, "goal_id": goal_id, "title": title,
        "repo": repo, "series": "beacon-night", "priority": "P1",
        "needs": ["code"],
        "verify": "python -m pytest -q tests/test_goals.py",
        "depends_on": [], "paths": list(paths if paths is not None
                                        else ["docs/dedupe-a.md"]),
        "risk": "low", "approval": "approved", "body": "## 背景\n示例。",
    }


def _setup_root(root: Path):
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "agents.csv").write_text(
        "name,host,mode,repos\n"
        "teleagent-win,win10,manual,beacon;light\n", encoding="utf-8")
    goals_mod.add_goal(root / "goals", "灯台夜跑目标", priority="P1",
                       owner="skywalk", body="验收：夜间 ≥5 张卡")
    for d in ("drafts", "results", "reports", "state"):
        (root / d).mkdir(parents=True, exist_ok=True)


def _read_audit(root: Path) -> str:
    log = root / "beacon.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


# --------------------------------------------------------------------------
# G-0001 场景：发布一批成功 → 重跑分解/派活 → 0 新卡 + 台账记 dedupe
# --------------------------------------------------------------------------

def test_g0001_republish_after_redecompose_is_deduped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_root(root)
    ledger_path = root / "state" / "publish_ledger.json"
    hive = _FakeHive()

    first = orch.run_once(
        {"hive_dir": str(root / "fake-hive")}, root=root,
        harness=_FakeHarness(_plan_two_docs()), hive_runner=hive,
        poster=_NoopPoster(), context_provider=lambda goal: {})
    assert first["errors"] == []
    assert len(first["dispatch"]["published"]) == 2
    assert first["dispatch"]["deduped"] == []
    assert hive.new_count() == 2
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert len(ledger["entries"]) == 2
    assert ledger["deduped"] == []
    assert sorted(e["card_id"] for e in ledger["entries"].values()) == [
        "T-9701", "T-9702"]
    for entry in ledger["entries"].values():
        assert entry["goal_id"] == "G-0001"
        assert entry["repo"] == "beacon"
        assert entry["status"] == "published"

    # 模拟同一目标重新分解成新一批草稿（草稿被清理 + 编排状态丢失/新批次）
    drafts_dir = root / "drafts"
    for p in drafts_dir.glob("*.md"):
        p.unlink()
    state_file = root / "state" / "orchestrator.json"
    if state_file.exists():
        state_file.unlink()

    second = orch.run_once(
        {"hive_dir": str(root / "fake-hive")}, root=root,
        harness=_FakeHarness(_plan_two_docs()), hive_runner=hive,
        poster=_NoopPoster(), context_provider=lambda goal: {})
    assert second["errors"] == []
    # 草稿确实重新分解/自动批准了，但发卡前被门禁拦下：0 新卡
    assert len(second["decompose"]["decomposed"]) == 1
    assert len(second["approve"]["auto_published"]) == 2
    assert second["dispatch"]["published"] == []
    assert len(second["dispatch"]["deduped"]) == 2
    assert len(second["dispatch"]["skipped_duplicate"]) == 2
    assert all(item["event"] == "skipped_duplicate"
               for item in second["dispatch"]["deduped"])
    assert all(item["reason"] == "same_goal_title_paths"
               for item in second["dispatch"]["deduped"])
    assert hive.new_count() == 2, "重跑不得产生新卡"
    # 台账记 dedupe（持久证据）
    ledger2 = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert len(ledger2["entries"]) == 2
    assert len(ledger2["deduped"]) == 2
    assert all(item["event"] == "skipped_duplicate"
               and item["kind"] == "same_goal_title_paths"
               for item in ledger2["deduped"])
    assert {item["evidence"]["card_id"]
            for item in ledger2["deduped"]} == {"T-9701", "T-9702"}
    # 审计也有记录
    audit = _read_audit(root)
    assert audit.count("dispatch.deduped") >= 2

    # 同夜再重跑（草稿已存在）：不重复分解、不重复批准、不重复发卡（幂等）
    third = orch.run_once(
        {"hive_dir": str(root / "fake-hive")}, root=root,
        harness=_FakeHarness(_plan_two_docs()), hive_runner=hive,
        poster=_NoopPoster(), context_provider=lambda goal: {})
    assert third["decompose"]["decomposed"] == []
    assert any(s.get("reason") == "drafts_exist"
               for s in third["decompose"]["skipped"])
    assert third["dispatch"]["published"] == []
    assert hive.new_count() == 2


# --------------------------------------------------------------------------
# 合法新卡不误伤 / 跨批同题需 force
# --------------------------------------------------------------------------

def test_same_goal_new_paths_and_new_goal_publish_normally(tmp_path):
    ledger = tmp_path / "state" / "publish_ledger.json"
    runner = _FakeRunner()
    r1 = disp.publish_card(_draft(draft_id="D-0001"), hive_dir=tmp_path,
                           agent=None, runner=runner, ledger_path=ledger)
    assert r1["status"] == "published"

    # 同目标 + 同标题但 paths 不同 → 合法新卡，正常发
    r2 = disp.publish_card(
        _draft(draft_id="D-0002", paths=["docs/dedupe-z.md"]),
        hive_dir=tmp_path, agent=None, runner=runner, ledger_path=ledger)
    assert r2["status"] == "published"
    assert runner.new_count() == 2

    # 新目标 + 不同标题/不同 paths → 合法新卡，正常发
    r3 = disp.publish_card(
        _draft(draft_id="D-0003", goal_id="G-0002", title="另一个新目标卡",
               paths=["docs/dedupe-new.md"]),
        hive_dir=tmp_path, agent=None, runner=runner, ledger_path=ledger)
    assert r3["status"] == "published"
    assert runner.new_count() == 3

    # 台账里 3 条 published，无 deduped
    data = disp.load_publish_ledger(ledger)
    assert len(data["entries"]) == 3
    assert data["deduped"] == []


def test_cross_batch_same_title_repo_paths_requires_force(tmp_path):
    ledger = tmp_path / "state" / "publish_ledger.json"
    runner = _FakeRunner()
    first = disp.publish_card(_draft(draft_id="D-0001"), hive_dir=tmp_path,
                              agent=None, runner=runner, ledger_path=ledger)
    assert first["status"] == "published"

    # 不同目标但同 repo + paths + title → 跨批同题，默认拦下
    cross = _draft(draft_id="D-0002", goal_id="G-0002")
    audit_log = tmp_path / "beacon.log"
    blocked = disp.publish_card(cross, hive_dir=tmp_path, agent=None,
                                runner=runner, ledger_path=ledger,
                                log_file=str(audit_log))
    assert blocked["status"] == "deduped"
    assert blocked["reason"] == "cross_batch_title_paths"
    assert blocked["evidence"]["card_id"] == first["id"]
    assert runner.new_count() == 1

    # 显式 force=True 才允许发
    forced = disp.publish_card(cross, hive_dir=tmp_path, agent=None,
                               runner=runner, ledger_path=ledger, force=True,
                               log_file=str(audit_log))
    assert forced["status"] == "published"
    assert runner.new_count() == 2
    entry = [e for e in disp.load_publish_ledger(ledger)["entries"].values()
             if e["goal_id"] == "G-0002"]
    assert entry and entry[0]["forced"] is True
    audit_text = audit_log.read_text(encoding="utf-8")
    assert "dispatch.dedupe_forced" in audit_text
    assert "dispatch.deduped" in audit_text


def test_orchestrator_force_config_allows_republish(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_root(root)
    hive = _FakeHive()
    first = orch.run_once(
        {"hive_dir": str(root / "fake-hive")}, root=root,
        harness=_FakeHarness(_plan_two_docs()), hive_runner=hive,
        poster=_NoopPoster(), context_provider=lambda goal: {})
    assert len(first["dispatch"]["published"]) == 2
    for p in (root / "drafts").glob("*.md"):
        p.unlink()
    if (root / "state" / "orchestrator.json").exists():
        (root / "state" / "orchestrator.json").unlink()
    forced = orch.run_once(
        {"hive_dir": str(root / "fake-hive"), "publish_dedupe_force": True},
        root=root, harness=_FakeHarness(_plan_two_docs()),
        hive_runner=hive, poster=_NoopPoster(),
        context_provider=lambda goal: {})
    assert len(forced["dispatch"]["published"]) == 2
    assert forced["dispatch"]["deduped"] == []
    assert hive.new_count() == 4


# --------------------------------------------------------------------------
# hive 存量活跃卡扫描（跨批：无台账也能拦）
# --------------------------------------------------------------------------

def _write_task_card(root: Path, rel: str, *, tid: str, title: str,
                     repo: str, state: str, paths: list[str]) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        f"id: {tid}\n"
        f"title: {title}\n"
        f"repo: {repo}\n"
        "base: main\n"
        f"state: {state}\n"
        "project: beacon\n"
        "paths:\n"
        + "".join(f"  - {p}\n" for p in paths)
        + "verify:\n  - python -m pytest -q tests/test_goals.py\n"
        "---\n## 背景\n卡片\n",
        encoding="utf-8")
    return path


def test_scan_hive_tasks_and_existing_active_card_blocks(tmp_path):
    hive = tmp_path / "hive"
    _write_task_card(hive, "tasks/beacon/T-9001.md", tid="T-9001",
                     title="文档卡片一", repo="beacon", state="ready",
                     paths=["docs/dedupe-a.md"])
    # closed / done 卡不算活跃；archive/ 跳过
    _write_task_card(hive, "tasks/beacon/T-9002.md", tid="T-9002",
                     title="文档卡片二", repo="beacon", state="closed",
                     paths=["docs/dedupe-b.md"])
    _write_task_card(hive, "tasks/archive/2026-12/T-9003.md", tid="T-9003",
                     title="文档卡片一", repo="beacon", state="ready",
                     paths=["docs/dedupe-a.md"])

    cards = disp.scan_hive_tasks(hive)
    assert sorted(c["id"] for c in cards) == ["T-9001", "T-9002"]
    open_card = next(c for c in cards if c["id"] == "T-9001")
    assert open_card["paths"] == ["docs/dedupe-a.md"]
    assert open_card["title"] == "文档卡片一"
    assert open_card["repo"] == "beacon"

    # 命中活跃存量卡 → 拦截（即使台账为空）
    dup = disp.detect_duplicate(_draft(draft_id="D-0101"), ledger=None,
                                existing_cards=cards)
    assert dup["duplicate"] is True
    assert dup["kind"] == "existing_active_card"
    assert dup["evidence"]["card_id"] == "T-9001"

    # closed 卡同题不拦、不同 paths 不拦
    assert disp.detect_duplicate(
        _draft(draft_id="D-0102", title="文档卡片二",
               paths=["docs/dedupe-b.md"]),
        ledger=None, existing_cards=cards)["duplicate"] is False
    assert disp.detect_duplicate(
        _draft(draft_id="D-0103", paths=["docs/brand-new.md"]),
        ledger=None, existing_cards=cards)["duplicate"] is False

    # dispatch 入口整链：同题草稿 status=deduped，不调 hive new
    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir()
    (drafts_dir / "D-0101-x.md").write_text(
        "---\nid: D-0101\ngoal_id: G-0001\ntitle: 文档卡片一\n"
        "repo: beacon\npriority: P1\nverify: python -m pytest -q tests/test_goals.py\n"
        "needs: [code]\npaths: [docs/dedupe-a.md]\napproval: approved\n---\nbody\n",
        encoding="utf-8")
    runner = _FakeRunner()
    results = disp.dispatch(drafts_dir, hive_dir=hive,
                            agents_csv=tmp_path / "absent.csv",
                            runner=runner, ledger_path=None)
    assert len(results) == 1
    assert results[0]["status"] == "deduped"
    assert results[0]["reason"] == "existing_active_card"
    assert results[0]["evidence"]["card_id"] == "T-9001"
    assert runner.new_count() == 0


# --------------------------------------------------------------------------
# 反证：关掉门禁 / 清台账 → 重复发（证明判据真能红）
# --------------------------------------------------------------------------

def test_counterproof_disable_dedupe_or_clear_ledger_republishes(tmp_path):
    ledger = tmp_path / "state" / "publish_ledger.json"
    runner = _FakeRunner()
    first = disp.publish_card(_draft(draft_id="D-0001"), hive_dir=tmp_path,
                              agent=None, runner=runner, ledger_path=ledger)
    assert first["status"] == "published"
    dup_draft = _draft(draft_id="D-0001")  # 同 goal+标题+paths 再来一遍

    # 门禁开启 + 台账在：必须拦（0 新卡）
    blocked = disp.publish_card(dup_draft, hive_dir=tmp_path, agent=None,
                                runner=runner, ledger_path=ledger)
    assert blocked["status"] == "deduped"
    assert runner.new_count() == 1

    # 反证 1：关掉门禁（dedupe=False）→ 重复发成功
    off = disp.publish_card(dup_draft, hive_dir=tmp_path, agent=None,
                            runner=runner, ledger_path=ledger, dedupe=False)
    assert off["status"] == "published"
    assert runner.new_count() == 2

    # 反证 2：清台账（且无存量活跃卡）→ 重复发成功
    ledger.unlink()
    cleared = disp.publish_card(dup_draft, hive_dir=tmp_path, agent=None,
                                runner=runner, ledger_path=ledger)
    assert cleared["status"] == "published"
    assert runner.new_count() == 3


def test_orchestrator_publish_dedupe_off_republishes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    _setup_root(root)
    hive = _FakeHive()
    assert len(orch.run_once(
        {"hive_dir": str(root / "fake-hive")}, root=root,
        harness=_FakeHarness(_plan_two_docs()), hive_runner=hive,
        poster=_NoopPoster(), context_provider=lambda goal: {}
    )["dispatch"]["published"]) == 2
    for p in (root / "drafts").glob("*.md"):
        p.unlink()
    if (root / "state" / "orchestrator.json").exists():
        (root / "state" / "orchestrator.json").unlink()
    # 关掉门禁（反证）→ 同样重跑会重复发卡
    again = orch.run_once(
        {"hive_dir": str(root / "fake-hive"), "publish_dedupe": False},
        root=root, harness=_FakeHarness(_plan_two_docs()), hive_runner=hive,
        poster=_NoopPoster(), context_provider=lambda goal: {})
    assert len(again["dispatch"]["published"]) == 2
    assert hive.new_count() == 4


# --------------------------------------------------------------------------
# 指纹稳定性与文档口径
# --------------------------------------------------------------------------

def test_fingerprint_stable_across_order_slashes_and_draft_ids():
    a = _draft(draft_id="D-0001", paths=["docs/a.md", "docs/b.md"])
    b = _draft(draft_id="D-9999", paths=["docs\\b.md\\", "docs/a.md"])
    assert disp.draft_fingerprint(a) == disp.draft_fingerprint(b)
    assert disp.goal_fingerprint_key(a) == disp.goal_fingerprint_key(b)
    assert disp.cross_batch_key(a) == disp.cross_batch_key(b)
    c = _draft(draft_id="D-0001", paths=["docs/a.md"])
    assert disp.goal_fingerprint_key(a) != disp.goal_fingerprint_key(c)


def test_runbook_documents_dedupe_policy():
    text = (ROOT / "docs" / "runbook.md").read_text(encoding="utf-8")
    for token in ("分解防重复门禁", "T-1336", "publish_ledger.json",
                  "publish_dedupe", "force", "closed 作废",
                  "不参与成功/失败统计", "dispatch.deduped"):
        assert token in text, f"runbook 缺内容：{token}"