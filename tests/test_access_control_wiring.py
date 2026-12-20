# -*- coding: utf-8 -*-
"""T-1110 · access_control 接入派活与收口主链路测试。

硬验收：
- 派单/收口主链路 100% 经过 access_control 闸门（反证：绕过闸门必红）；
- 越权 agent 派单 0 成功、越权目标收口 0 成功，100% 落审计；
- 与 permissions.can 决策逐字段一致（diff 为空）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import access_control as ac  # noqa: E402
from beacon import dispatcher as disp  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402
from beacon import orchestrator as orch  # noqa: E402
from beacon import permissions as perm_mod  # noqa: E402


class _FakeResult:
    def __init__(self, rc, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _FakeRunner:
    """假 hive runner：task new/assign 记录调用，list 返回空卡片。"""

    def __init__(self, outputs=None, cards=None):
        self.outputs = list(outputs or ["已创建 T-9100"])
        self.cards = list(cards or [])
        self.calls = []

    def __call__(self, cmd, cwd, timeout=120.0):
        cmd = list(cmd)
        self.calls.append(cmd)
        if "assign" in cmd:
            return _FakeResult(0, "", "")
        if "list" in cmd:
            return _FakeResult(0, json.dumps(self.cards, ensure_ascii=False), "")
        if "close" in cmd:
            return _FakeResult(0, "已关闭", "")
        out = self.outputs.pop(0) if self.outputs else "已创建 T-9100"
        return _FakeResult(0, out, "")


class _FakePoster:
    def __init__(self):
        self.calls = []

    def __call__(self, url, payload, token="", timeout=10.0):
        self.calls.append({"url": url, "payload": dict(payload)})
        return {"memory_id": f"mem-{len(self.calls):03d}"}


def _write_bindings(path: Path, bindings: dict, defaults=None) -> Path:
    defaults = defaults or {"org": "default", "team": "default",
                            "position": "lead"}
    lines = ["version: 1", "defaults:"]
    for k, v in defaults.items():
        lines.append(f"  {k}: {v}")
    lines.append("bindings:")
    for name, body in bindings.items():
        if isinstance(body, str):
            lines += [f"  {name}: {body}"]
            continue
        lines.append(f"  {name}:")
        for k, v in body.items():
            lines.append(f"    {k}: {v}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _draft(repo="beacon", did="D-0001") -> dict:
    return {
        "id": did, "goal_id": "G-0001", "title": "示例卡",
        "repo": repo, "series": "beacon-p0", "priority": "P1",
        "needs": ["code"], "verify": "python -m pytest -q tests/",
        "depends_on": [], "paths": ["beacon/x.py"], "risk": "low",
        "approval": "approved", "body": "## 背景\n示例。",
    }


def _read_audit(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _strip(decision: dict) -> dict:
    return {k: v for k, v in decision.items()
            if k not in ("audit_event", "identity", "dispatch_audit_event")}


@pytest.fixture(autouse=True)
def _lightmem_env(monkeypatch):
    monkeypatch.setenv("BEACON_LIGHTMEM_TENANT", "tenant-test")
    monkeypatch.setenv("BEACON_LIGHTMEM_USER", "user-test")
    monkeypatch.setenv("BEACON_LIGHTMEM_TOKEN", "tok-test-secret")


# ---------------------------------------------------------------------------
# 派活主链路：guard_invoke_agent
# ---------------------------------------------------------------------------

def test_publish_card_goes_through_invoke_agent_gate(tmp_path, monkeypatch):
    bindings = _write_bindings(tmp_path / "bindings.yaml", {
        "lead-agent": {"org": "default", "team": "default",
                       "position": "lead"},
    })
    seen = []
    real_guard = ac.guard_invoke_agent

    def _spy(actor, resource=None, **kwargs):
        seen.append({"actor": actor, "resource": resource})
        return real_guard(actor, resource, **kwargs)

    monkeypatch.setattr(ac, "guard_invoke_agent", _spy)
    runner = _FakeRunner(["已创建 T-9101"])
    result = disp.publish_card(
        _draft(), hive_dir=tmp_path, agent="lead-agent", runner=runner,
        bindings_path=bindings, snapshot_path=tmp_path / "no.csv",
        log_file=tmp_path / "beacon.log")
    assert result["status"] == "published"
    assert len(seen) == 1
    assert seen[0]["actor"]["id"] == "lead-agent"
    assert seen[0]["resource"]["repo"] == "beacon"
    assert len(runner.calls) == 2          # task new + assign


def test_publish_card_denied_by_gate_never_publishes(tmp_path):
    bindings = _write_bindings(tmp_path / "bindings.yaml", {
        "viewer-agent": {"org": "default", "team": "default",
                         "position": "viewer"},
    })
    log_file = tmp_path / "beacon.log"
    runner = _FakeRunner()
    result = disp.publish_card(
        _draft(), hive_dir=tmp_path, agent="viewer-agent", runner=runner,
        bindings_path=bindings, snapshot_path=tmp_path / "no.csv",
        log_file=log_file)
    assert result["status"] == "denied"
    assert "role_denied" in result["reason"]
    assert runner.calls == []              # 未发布、未 assign

    actions = [e["action"] for e in _read_audit(log_file)]
    assert actions.count("permission.denied") == 1
    assert actions.count("dispatch.denied") == 1


def test_counterproof_bypassing_gate_turns_red(tmp_path, monkeypatch):
    """反证：闸门若被绕过（直接放行），lead 派单会成功 → 本测试必红。"""
    bindings = _write_bindings(tmp_path / "bindings.yaml", {
        "lead-agent": {"org": "default", "team": "default",
                       "position": "lead"},
    })

    def _always_deny(actor, resource=None, **kwargs):
        return {"allow": False, "decision": "deny",
                "reason": "forced_deny_counterproof", "actor": actor,
                "action": "dispatch", "resource": resource or {},
                "audit_event": None}

    monkeypatch.setattr(ac, "guard_invoke_agent", _always_deny)
    runner = _FakeRunner()
    result = disp.publish_card(
        _draft(), hive_dir=tmp_path, agent="lead-agent", runner=runner,
        bindings_path=bindings, snapshot_path=tmp_path / "no.csv",
        log_file=tmp_path / "beacon.log", audit=False)
    assert result["status"] == "denied"
    assert result["reason"] == "forced_deny_counterproof"
    assert runner.calls == []


def test_dispatch_decision_matches_permissions_can(tmp_path):
    bindings = _write_bindings(tmp_path / "bindings.yaml", {
        "lead-agent": {"org": "default", "team": "default",
                       "position": "lead"},
    })
    log_file = tmp_path / "beacon.log"
    gate = disp.check_dispatch_agent(
        "lead-agent", _draft(), bindings_path=bindings,
        snapshot_path=tmp_path / "no.csv", hive_dir=tmp_path,
        log_file=log_file, audit=False)
    actor = {"id": "lead-agent", "org": "default", "team": "default",
             "position": "lead", "role": "operator"}
    direct = perm_mod.can(actor, "dispatch", {"repo": "beacon",
                                              "draft_id": "D-0001"},
                          log_file=log_file, audit=False)
    assert _strip(gate) == _strip(direct)


# ---------------------------------------------------------------------------
# 收口主链路：guard_read_goal
# ---------------------------------------------------------------------------

def _setup_goal(tmp_path: Path, **kwargs) -> dict:
    params = dict(priority="P1", owner="skywalk", body="验收口径")
    params.update(kwargs)
    return goals_mod.add_goal(tmp_path / "goals", "接线目标", **params)


def _result_file(tmp_path: Path, card_id: str, goal_id="G-0001") -> None:
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / f"{card_id}.json").write_text(json.dumps({
        "goal_id": goal_id, "agent": "teleagent-win",
        "summary": "完成", "verify": "verify 0",
    }, ensure_ascii=False), encoding="utf-8")


def _run_once(tmp_path: Path, poster=None, runner=None):
    return orch.run_once(
        {"hive_dir": str(tmp_path / "hive")}, root=tmp_path,
        harness=None, hive_runner=runner or _FakeRunner(),
        poster=poster or _FakePoster(),
        context_provider=lambda goal: {})


def test_close_goes_through_read_goal_gate(tmp_path, monkeypatch):
    _setup_goal(tmp_path)
    _result_file(tmp_path, "T-9201")
    seen = []
    real_guard = ac.guard_read_goal

    def _spy(actor, resource=None, **kwargs):
        seen.append({"actor": actor, "resource": resource})
        return real_guard(actor, resource, **kwargs)

    monkeypatch.setattr(ac, "guard_read_goal", _spy)
    poster = _FakePoster()
    result = _run_once(tmp_path, poster=poster)
    assert result["closer"]["denied"] == []
    assert [c["card_id"] for c in result["closer"]["closed"]] == ["T-9201"]
    assert len(poster.calls) == 1
    assert seen[0]["actor"] == "skywalk"          # actor 取目标 owner
    assert seen[0]["resource"] == {"kind": "goal", "id": "G-0001"}


def test_close_gate_uses_system_actor_without_owner(tmp_path, monkeypatch):
    _setup_goal(tmp_path, owner="")
    _result_file(tmp_path, "T-9202")
    seen = []
    real_guard = ac.guard_read_goal

    def _spy(actor, resource=None, **kwargs):
        seen.append(actor)
        return real_guard(actor, resource, **kwargs)

    monkeypatch.setattr(ac, "guard_read_goal", _spy)
    result = _run_once(tmp_path)
    assert [c["card_id"] for c in result["closer"]["closed"]] == ["T-9202"]
    assert seen[0] == orch.SYSTEM_ACTOR


def test_cross_org_goal_close_zero_success_and_audit(tmp_path):
    # 目标属 teamB/beta，owner alice 是 teamA/alpha 成员 → 跨租户读目标必拒
    _setup_goal(tmp_path, owner="alice", org="teamB", team="beta")
    _result_file(tmp_path, "T-9203")
    runner = _FakeRunner()
    poster = _FakePoster()
    result = _run_once(tmp_path, poster=poster, runner=runner)
    assert result["closer"]["closed"] == []
    assert poster.calls == []
    assert [d["card_id"] for d in result["closer"]["denied"]] == ["T-9203"]
    assert result["closer"]["denied"][0]["reason"].startswith("org_mismatch")
    assert not [c for c in runner.calls if "close" in c]

    log_file = tmp_path / "beacon.log"
    actions = [e["action"] for e in _read_audit(log_file)]
    assert "permission.denied" in actions
    assert "closer.denied" in actions


def test_counterproof_removing_close_gate_turns_red(tmp_path, monkeypatch):
    """反证：闸门若被绕过（收口不问读目标权限），本卡会被收口 → 测试必红。"""

    def _always_deny(actor, resource=None, **kwargs):
        return {"allow": False, "decision": "deny",
                "reason": "forced_deny_counterproof", "actor": actor,
                "action": "read", "resource": resource or {},
                "audit_event": None}

    monkeypatch.setattr(ac, "guard_read_goal", _always_deny)
    _setup_goal(tmp_path)                     # 正常同租户目标
    _result_file(tmp_path, "T-9204")
    poster = _FakePoster()
    result = _run_once(tmp_path, poster=poster)
    assert result["closer"]["closed"] == []
    assert [d["card_id"] for d in result["closer"]["denied"]] == ["T-9204"]
    assert result["closer"]["denied"][0]["reason"] == "forced_deny_counterproof"
    assert poster.calls == []

