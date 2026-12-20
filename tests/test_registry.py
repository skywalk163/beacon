# -*- coding: utf-8 -*-
"""T-1079 Agent 身份绑定与动态能力注册表 测试。

硬验收：
- 实时源与快照一致 → drift=[]；故意改一处快照（abilities 加一项）→ 对账必红；
- 无绑定 agent 派单必拒；绑定但角色无 dispatch 权限必拒；有权限放行；
- 派活拒绝 100% 落审计且脱敏；与 CLI/控制台共用 permissions.can（决策 diff 为空）；
- 反证：故意放行无绑定 agent，契约检查必须红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import dispatcher as disp  # noqa: E402
from beacon import permissions as perm  # noqa: E402
from beacon import registry as reg  # noqa: E402


class _FakeResult:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _FakeRunner:
    def __init__(self, outputs=None):
        self.outputs = list(outputs or ["已创建 T-9999"])
        self.calls = []

    def __call__(self, cmd, cwd, timeout=120.0):
        self.calls.append(list(cmd))
        if "assign" in cmd:
            return _FakeResult(0, "", "")
        out = self.outputs.pop(0) if self.outputs \
            else "已创建 T-9999"
        return _FakeResult(0, out, "")


def _agent(name="alpha", host="h1", mode="manual", abilities=("code", "python"),
           capabilities=("linux",), repos=("beacon", "light")):
    return {"name": name, "host": host, "mode": mode,
            "abilities": list(abilities), "capabilities": list(capabilities),
            "repos": list(repos)}


def _write_live(tmp_path, agents):
    hive = tmp_path / "hive"
    agents_dir = hive / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    for rec in agents:
        (agents_dir / f"{rec['name']}.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    return hive


def _write_csv(path, agents):
    lines = ["name,host,mode,abilities,capabilities,repos"]
    for rec in agents:
        lines.append(",".join([
            rec["name"], rec["host"], rec["mode"],
            "; ".join(rec["abilities"]),
            "; ".join(rec["capabilities"]),
            "; ".join(rec["repos"]),
        ]))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_bindings(path, bindings, defaults=None):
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


def _read_audit(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _draft(repo="beacon", did="D-0001"):
    return {
        "id": did, "goal_id": "G-0001", "title": "示例卡",
        "repo": repo, "series": "beacon-p0", "priority": "P1",
        "needs": ["code"], "verify": "python -m pytest -q tests/",
        "depends_on": [], "paths": ["beacon/x.py"], "risk": "low",
        "approval": "approved", "body": "## 背景\n示例。",
    }


# -- 1. 实时源 / 快照对账 ---------------------------------------------------

def test_reconcile_consistent_returns_empty_drift(tmp_path):
    agents = [_agent("a1"), _agent("a2", abilities=("docs",))]
    hive = _write_live(tmp_path, agents)
    csv_path = _write_csv(tmp_path / "agents.csv", agents)
    report = reg.reconcile(hive_dir=hive, snapshot_path=csv_path)
    assert report["ok"] is True
    assert report["consistent"] is True
    assert report["drift"] == []
    assert report["live_count"] == 2 and report["snapshot_count"] == 2
    assert "drift=[]" in reg.format_reconcile_report(report)


def test_reconcile_tampered_snapshot_turns_red(tmp_path):
    agents = [_agent("a1"), _agent("a2")]
    hive = _write_live(tmp_path, agents)
    # 故意改一处快照：a1 的 abilities 加一项
    tampered = [_agent("a1", abilities=("code", "python", "quantum")),
                _agent("a2")]
    csv_path = _write_csv(tmp_path / "agents.csv", tampered)
    report = reg.reconcile(hive_dir=hive, snapshot_path=csv_path)
    assert report["ok"] is False
    assert report["consistent"] is False
    assert report["drift"], "篡改快照后对账报告必须红"
    hit = [d for d in report["drift"]
           if d["agent"] == "a1" and d["field"] == "abilities"]
    assert len(hit) == 1
    assert hit[0]["extra_in_snapshot"] == ["quantum"]
    assert "DRIFT" in reg.format_reconcile_report(report)


def test_reconcile_detects_missing_and_extra_agents(tmp_path):
    hive = _write_live(tmp_path, [_agent("a1"), _agent("a2")])
    csv_path = _write_csv(tmp_path / "agents.csv", [_agent("a1"),
                                                     _agent("ghost")])
    report = reg.reconcile(hive_dir=hive, snapshot_path=csv_path)
    assert report["ok"] is False
    assert report["only_live"] == ["a2"]
    assert report["only_snapshot"] == ["ghost"]
    assert len(report["drift"]) == 2


def test_sync_snapshot_roundtrip_consistent(tmp_path):
    agents = [_agent("b2"), _agent("a1")]
    hive = _write_live(tmp_path, agents)
    csv_path = tmp_path / "config" / "agents.csv"
    reg.sync_snapshot(hive_dir=hive, snapshot_path=csv_path)
    report = reg.reconcile(hive_dir=hive, snapshot_path=csv_path)
    assert report["drift"] == [] and report["ok"] is True
    loaded = reg.load_snapshot(csv_path)
    assert {a["name"] for a in loaded} == {"a1", "b2"}


def test_repo_snapshot_reconciles_with_live_hive():
    hive_dir = reg.resolve_hive_dir(root=ROOT)
    if not (hive_dir / "agents").is_dir():
        pytest.skip("本机无 hive agents 实时源")
    report = reg.reconcile(root=ROOT, hive_dir=hive_dir)
    assert report["drift"] == [], reg.format_reconcile_report(report)


# -- 2. 身份绑定 -----------------------------------------------------------

def test_resolve_agent_returns_identity_fields(tmp_path):
    hive = _write_live(tmp_path, [_agent(
        "worker-1", host="win10", abilities=("code",),
        capabilities=("windows", "gui"), repos=("beacon",))])
    bindings = _write_bindings(tmp_path / "bindings.yaml", {
        "worker-1": {"org": "default", "team": "default",
                     "position": "lead"},
    })
    info = reg.resolve_agent("worker-1", bindings_path=bindings,
                             hive_dir=hive, snapshot_path=tmp_path / "no.csv")
    assert info is not None
    for key in ("name", "host", "org", "team", "position", "role",
                "capabilities", "repos"):
        assert key in info
    assert info["name"] == "worker-1"
    assert info["host"] == "win10"
    assert info["org"] == "default" and info["team"] == "default"
    assert info["position"] == "lead"
    assert info["role"] == "operator"          # 来自 config/org.yaml 岗位映射
    assert info["capabilities"] == ["windows", "gui"]
    assert info["repos"] == ["beacon"]
    assert info["source"] == "live"


def test_resolve_agent_falls_back_to_snapshot(tmp_path):
    bindings = _write_bindings(tmp_path / "bindings.yaml", {"worker-1": "lead"})
    csv_path = _write_csv(tmp_path / "agents.csv",
                          [_agent("worker-1", host="fb98")])
    info = reg.resolve_agent("worker-1", bindings_path=bindings,
                             hive_dir=tmp_path / "absent",
                             snapshot_path=csv_path)
    assert info is not None and info["host"] == "fb98"
    assert info["source"] == "snapshot"


def test_resolve_agent_unbound_returns_none(tmp_path):
    bindings = _write_bindings(tmp_path / "bindings.yaml", {"worker-1": "lead"})
    assert reg.resolve_agent("ghost", bindings_path=bindings,
                             hive_dir=tmp_path, root=tmp_path) is None
    assert reg.is_bound("ghost", bindings_path=bindings) is False
    assert reg.is_bound("worker-1", bindings_path=bindings) is True


def test_repo_bindings_cover_snapshot_agents():
    bindings = reg.load_bindings(root=ROOT)
    snapshot = reg.load_snapshot(root=ROOT)
    assert snapshot, "config/agents.csv 快照不能为空"
    missing = [a["name"] for a in snapshot if a["name"] not in bindings]
    assert missing == []
    for name in ("teleagent-win", "deepseek-win", "fb98-dsh"):
        info = reg.resolve_agent(name, root=ROOT)
        assert info is not None and info["role"] == "operator"


# -- 3. 派活器拦截正反例 ---------------------------------------------------

def test_dispatch_rejects_unbound_agent_and_audits(tmp_path):
    bindings = _write_bindings(tmp_path / "bindings.yaml",
                               {"teleagent-win": "lead"})
    log_file = tmp_path / "beacon.log"
    runner = _FakeRunner()
    result = disp.publish_card(
        _draft(), hive_dir=tmp_path, agent="ghost-agent", runner=runner,
        bindings_path=bindings, snapshot_path=tmp_path / "no.csv",
        log_file=log_file)
    assert result["status"] == "denied"
    assert result["id"] is None
    assert result["reason"] == "agent_unbound"
    assert runner.calls == []               # 必拒：不调用 hive 发布命令
    entries = _read_audit(log_file)
    assert any(e.get("action") == "dispatch.denied"
               and e.get("reason") == "agent_unbound" for e in entries)


def test_dispatch_rejects_bound_agent_without_dispatch_permission(tmp_path):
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
    assert runner.calls == []
    gate = result["decision"]
    assert gate["allow"] is False
    assert gate["reason"].startswith("role_denied:viewer:dispatch")
    entries = _read_audit(log_file)
    assert any(e.get("action") == "permission.denied" for e in entries)
    assert any(e.get("action") == "dispatch.denied" for e in entries)


def test_dispatch_allows_bound_agent_with_dispatch_permission(tmp_path):
    bindings = _write_bindings(tmp_path / "bindings.yaml", {
        "lead-agent": {"org": "default", "team": "default",
                       "position": "lead"},
    })
    log_file = tmp_path / "beacon.log"
    runner = _FakeRunner(["已创建 T-9101"])
    result = disp.publish_card(
        _draft(), hive_dir=tmp_path, agent="lead-agent", runner=runner,
        bindings_path=bindings, snapshot_path=tmp_path / "no.csv",
        log_file=log_file)
    assert result["status"] == "published"
    assert result["id"] == "T-9101" and result["agent"] == "lead-agent"
    assert len(runner.calls) == 2          # task new + assign
    assert _read_audit(log_file) == []     # 允许不写拒绝审计


def test_dispatch_list_marks_denied_for_unbound_matched_agent(tmp_path):
    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir()
    (drafts_dir / "D-0001-x.md").write_text(
        "---\nid: D-0001\napproval: approved\ntitle: 已批准草稿\n"
        "repo: beacon\npriority: P1\nverify: pytest -q\ndepends_on: []\n"
        "needs: [code]\npaths: [a.py]\n---\nbody\n", encoding="utf-8")
    agents_csv = tmp_path / "agents.csv"
    agents_csv.write_text(
        "name,host,mode,repos\nghost-agent,win10,manual,beacon\n",
        encoding="utf-8")
    bindings = _write_bindings(tmp_path / "bindings.yaml", {"other": "lead"})
    runner = _FakeRunner()
    results = disp.dispatch(
        drafts_dir, hive_dir=tmp_path, agents_csv=agents_csv, runner=runner,
        bindings_path=bindings, snapshot_path=tmp_path / "no.csv",
        log_file=tmp_path / "beacon.log")
    assert len(results) == 1
    assert results[0]["status"] == "denied"
    assert results[0]["reason"] == "agent_unbound"
    assert runner.calls == []


def test_dispatch_deny_audit_redacts_secrets(tmp_path):
    bindings = _write_bindings(tmp_path / "bindings.yaml", {})
    log_file = tmp_path / "beacon.log"
    secret = "tok_SUPERSECRET_dispatch_0123456789"
    draft = _draft(repo=f"https://open.feishu.cn/open-apis/bot/v2/hook/{secret}")
    gate = disp.check_dispatch_agent(
        "ghost", draft, bindings_path=bindings, log_file=log_file,
        snapshot_path=tmp_path / "no.csv", hive_dir=tmp_path)
    assert gate["allow"] is False
    raw = log_file.read_text(encoding="utf-8")
    assert secret not in raw
    assert "***" in raw


def test_dispatch_gate_decision_matches_cli_console_can(tmp_path):
    bindings = _write_bindings(tmp_path / "bindings.yaml", {
        "lead-agent": {"org": "default", "team": "default",
                       "position": "lead"},
    })
    log_file = tmp_path / "beacon.log"
    gate = disp.check_dispatch_agent(
        "lead-agent", _draft(), bindings_path=bindings,
        snapshot_path=tmp_path / "no.csv", hive_dir=tmp_path,
        log_file=log_file, audit=False)
    identity = gate["identity"]
    actor = {"id": identity["name"], "org": identity["org"],
             "team": identity["team"], "position": identity["position"],
             "role": identity["role"]}
    resource = {"repo": "beacon", "draft_id": "D-0001"}

    def _strip(d):
        return {k: v for k, v in d.items()
                if k not in ("audit_event", "identity",
                             "dispatch_audit_event")}

    direct = perm.can(actor, "dispatch", resource, log_file=log_file,
                      audit=False)
    cli = perm.cli_decision(actor, "dispatch", resource, log_file=log_file,
                            audit=False)
    console = perm.console_decision(actor, "dispatch", resource,
                                    log_file=log_file, audit=False)
    explained = perm.explain(actor, "dispatch", resource, log_file=log_file,
                             audit=False)
    assert _strip(gate) == _strip(direct) == _strip(cli) == \
        _strip(console) == _strip(explained)
    assert gate["allow"] is True
    assert "dispatch" in perm.matrix()[identity["role"]]


# -- 4. 反证：故意放行无绑定 agent，测试必须红 --------------------------------

def _contract_violations(gate_fn):
    """独立契约检查器：返回违反「无绑定必拒」的场景列表。"""
    bad = []
    # 场景1：未绑定 agent 必须拒绝
    if gate_fn("ghost-unbound")["allow"] is not False:
        bad.append("unbound_allowed")
    # 场景2：绑定但角色无 dispatch 权限必须拒绝
    if gate_fn("viewer-bound")["allow"] is not False:
        bad.append("viewer_allowed")
    # 场景3：绑定且有 dispatch 权限必须放行
    if gate_fn("lead-bound")["allow"] is not True:
        bad.append("lead_denied")
    return bad


def test_reverse_proof_letting_unbound_pass_turns_red(tmp_path):
    bindings = _write_bindings(tmp_path / "bindings.yaml", {
        "viewer-bound": {"org": "default", "team": "default",
                         "position": "viewer"},
        "lead-bound": {"org": "default", "team": "default",
                       "position": "lead"},
    })

    def real_gate(agent):
        return disp.check_dispatch_agent(
            agent, _draft(), bindings_path=bindings,
            snapshot_path=tmp_path / "no.csv", hive_dir=tmp_path,
            log_file=tmp_path / "beacon.log", audit=False)

    assert _contract_violations(real_gate) == []      # 基线全绿

    def broken_gate(agent):
        """反证：故意绕过绑定校验，一律放行。"""
        return {"allow": True, "decision": "allow", "reason": "bypassed"}

    assert "unbound_allowed" in _contract_violations(broken_gate)