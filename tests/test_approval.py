# -*- coding: utf-8 -*-
"""T-0981 · 人审队列闭环 tests（list/show/approve/reject/--all + 派活跳过 + 日报待审）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import approval  # noqa: E402
from beacon import cli  # noqa: E402
from beacon import decomposer as dec  # noqa: E402
from beacon import dispatcher as disp  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402
from beacon import orchestrator as orch  # noqa: E402


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("BEACON_LIGHTMEM_TENANT", "tenant-test")
    monkeypatch.setenv("BEACON_LIGHTMEM_USER", "user-test")
    monkeypatch.setenv("BEACON_LIGHTMEM_TOKEN", "tok-test-secret")
    monkeypatch.delenv("BEACON_REPORT_WEBHOOK", raising=False)


def _draft(drafts_dir: Path, draft_id: str, *, approval_state: str,
           risk: str = "high", title: str = "编译器核心改造",
           body: str = "正文内容保持原样\n第二行\n") -> Path:
    drafts_dir.mkdir(parents=True, exist_ok=True)
    text = f"""---
id: {draft_id}
goal_id: G-0001
title: {title}
repo: beacon
series: beacon-night
priority: P1
needs: [docs]
verify: python -m pytest -q tests/test_goals.py
depends_on: []
paths: [docs/a.md]
risk: {risk}
approval: {approval_state}
confidence: 0.95
---

{body}"""
    path = drafts_dir / f"{draft_id}-草稿.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_list_pending_only_need_approval(tmp_path):
    d = tmp_path / "drafts"
    _draft(d, "D-0001", approval_state="need_approval")
    _draft(d, "D-0002", approval_state="approved", title="已批准")
    _draft(d, "D-0003", approval_state="rejected", title="已驳回")
    _draft(d, "D-0004", approval_state="auto_publish", risk="low",
           title="自动通道")
    pending = approval.list_pending(d)
    assert [p["id"] for p in pending] == ["D-0001"]
    assert approval.count_pending(d) == 1
    assert approval.pending_note(d) == "1 张待审"
    assert approval.pending_note(tmp_path / "none") == ""


def test_show_draft_returns_full_text(tmp_path):
    d = tmp_path / "drafts"
    _draft(d, "D-0001", approval_state="need_approval", body="正文 ABC\n")
    text = approval.show_draft(d, "D-0001")
    assert "approval: need_approval" in text
    assert "正文 ABC" in text


def test_approve_writes_reviewer_time_and_enters_dispatcher(tmp_path):
    d = tmp_path / "drafts"
    path = _draft(d, "D-0001", approval_state="need_approval")
    result = approval.approve(d, "D-0001", reviewer="alice",
                              log_file=tmp_path / "beacon.log")
    assert result["approval"] == "approved"
    assert result["reviewed_by"] == "alice"
    assert result["reviewed_at"].endswith("Z")
    text = path.read_text(encoding="utf-8")
    assert "正文内容保持原样" in text
    assert "confidence: 0.95" in text  # 未知字段不丢
    assert "reviewed_by: alice" in text
    approved = disp.load_approved_drafts(d)
    assert [a["id"] for a in approved] == ["D-0001"]
    log_text = (tmp_path / "beacon.log").read_text(encoding="utf-8")
    assert "draft.approve" in log_text


def test_reject_marks_rejected_and_never_dispatches(tmp_path):
    d = tmp_path / "drafts"
    _draft(d, "D-0001", approval_state="need_approval")
    result = approval.reject(d, "D-0001", reviewer="bob",
                             log_file=tmp_path / "beacon.log")
    assert result["approval"] == "rejected"
    assert result["reviewed_by"] == "bob"
    assert disp.load_approved_drafts(d) == []
    # 已终态不重复审批
    with pytest.raises(approval.ApprovalError):
        approval.approve(d, "D-0001", reviewer="alice")
    with pytest.raises(approval.ApprovalError):
        approval.approve(d, "D-9999", reviewer="alice")


def test_approve_all_batch(tmp_path):
    d = tmp_path / "drafts"
    _draft(d, "D-0001", approval_state="need_approval")
    _draft(d, "D-0002", approval_state="need_approval")
    _draft(d, "D-0003", approval_state="rejected", title="已驳回")
    done = approval.approve_all(d, reviewer="batch-bot",
                                log_file=tmp_path / "beacon.log")
    assert [x["id"] for x in done] == ["D-0001", "D-0002"]
    assert approval.count_pending(d) == 0
    assert len(disp.load_approved_drafts(d)) == 2


def test_cli_approval_list_show_approve_reject(tmp_path, monkeypatch,
                                                capsys):
    d = tmp_path / "drafts"
    _draft(d, "D-0001", approval_state="need_approval", title="待审一")
    _draft(d, "D-0002", approval_state="need_approval", title="待审二")
    monkeypatch.setenv("BEACON_CONFIG", str(tmp_path / "missing.yaml"))
    monkeypatch.setenv("BEACON_DRAFTS_DIR", str(d))
    monkeypatch.setenv("BEACON_LOG_FILE", str(tmp_path / "beacon.log"))

    assert cli.main(["approval", "list"]) == 0
    out = capsys.readouterr().out
    assert "2 张待审" in out and "D-0001" in out

    assert cli.main(["approval", "show", "D-0001"]) == 0
    out = capsys.readouterr().out
    assert "approval: need_approval" in out and "正文内容保持原样" in out

    assert cli.main(["approval", "approve", "D-0001", "--by", "carol"]) == 0
    out = capsys.readouterr().out
    assert "approved" in out and "carol" in out
    assert dec.load_draft(d, "D-0001")["approval"] == "approved"

    assert cli.main(["approval", "reject", "D-0002", "--by", "dave"]) == 0
    out = capsys.readouterr().out
    assert "rejected" in out
    assert dec.load_draft(d, "D-0002")["approval"] == "rejected"


# -- 编排器：未决草稿跳过 + 日报注明 N 张待审 -------------------------------

class _Completed:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class _Harness:
    def __init__(self, plan):
        self.plan = plan

    def decompose(self, goal_text, context):
        return json.dumps(self.plan, ensure_ascii=False)


class _Hive:
    def __init__(self, root):
        self.root = Path(root)
        self.next_id = 9700
        self.cards = {}

    def __call__(self, cmd, cwd, timeout=120.0):
        cmd = list(cmd)
        if "new" in cmd:
            self.next_id += 1
            cid = f"T-{self.next_id}"
            self.cards[cid] = {"id": cid, "state": "ready",
                               "title": cmd[cmd.index("--title") + 1]
                               if "--title" in cmd else ""}
            return _Completed(0, f"已创建 {cid}")
        if "assign" in cmd:
            cid = cmd[cmd.index("assign") + 1]
            self.cards[cid]["state"] = "assigned"
            return _Completed(0, "")
        if "list" in cmd:
            return _Completed(0, json.dumps(list(self.cards.values())))
        if "close" in cmd:
            cid = cmd[cmd.index("close") + 1]
            self.cards[cid]["state"] = "done"
            return _Completed(0, f"已关闭 {cid}")
        return _Completed(0, "")


def test_orchestrator_skips_pending_and_daily_notes_pending(tmp_path,
                                                             monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path
    goals_mod.add_goal(root / "goals", "夜跑目标", priority="P1",
                       owner="skywalk", body="验收")
    cfg = root / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "agents.csv").write_text(
        "name,host,mode,repos\nteleagent-win,win10,manual,beacon\n",
        encoding="utf-8")
    plan = [
        {"title": "文档更新", "verify": "python -m pytest -q tests/test_goals.py",
         "depends_on": [], "needs": ["docs"], "paths": ["docs/a.md"],
         "body": "docs 低风险"},
        {"title": "编译器核心重构", "verify": "python -m pytest -q tests/test_config.py",
         "depends_on": [], "needs": ["code"], "paths": ["src/core.py"],
         "body": "高风险需要人审"},
    ]
    result = orch.run_once(
        {"hive_dir": str(root / "hive")}, root=root,
        harness=_Harness(plan), hive_runner=_Hive(root),
        poster=lambda url, payload, token="", timeout=10.0: {"id": "mem-1"},
        context_provider=lambda goal: {"git_log": "", "open_cards": ""},
        preflight={"ok": True, "probes": []})
    assert result["errors"] == []
    # 只派发了低风险 auto_publish 的那张，高风险 need_approval 被跳过
    assert len(result["dispatch"]["published"]) == 1
    assert result["dispatch"]["pending_approval"] == 1
    assert all("编译器" not in p.get("title", "")
               for p in result["dispatch"]["published"])
    report_text = Path(result["report"]["path"]).read_text(encoding="utf-8")
    assert "1 张待审" in report_text
    drafts = root / "drafts"
    pending = approval.list_pending(drafts)
    assert len(pending) == 1 and pending[0]["title"] == "编译器核心重构"
    # 人审批准后复核：进入 load_approved_drafts
    approval.approve(drafts, pending[0]["id"], reviewer="alice")
    assert any(d["id"] == pending[0]["id"]
               for d in disp.load_approved_drafts(drafts))