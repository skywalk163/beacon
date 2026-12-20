# -*- coding: utf-8 -*-
"""T-1097 · V14/S-2 岗位权限隔离下沉（四类资源闸门）测试。

硬验收：
- 四类资源 × 各岗位逐格决策与 permissions.can() 逐项一致（diff 为空）；
- 跨岗读取/导出/调用 0 成功，100% 落 permission.denied 审计；
- 审计日志 0 值泄漏；
- 反证：放开一格跨岗访问，测试必须红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import access_control as ac  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm_mod  # noqa: E402

POSITIONS = ("owner", "lead", "reviewer", "member", "viewer", "finance")
GATES = ("read_goal", "read_knowledge", "export_report", "invoke_agent")


def _model() -> dict:
    org_mod.clear_cache()
    return org_mod.load_org_config()


def _actor(position: str, *, org: str = "teamA", team: str = "alpha",
           aid: str | None = None) -> dict:
    return {"id": aid or f"u-{position}", "org": org, "team": team,
            "position": position}


def _resource(kind: str, *, org: str = "teamA", team: str = "alpha") -> dict:
    return {"kind": kind, "id": f"{kind}-1", "org": org, "team": team}


def _log_entries(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------- 逐格决策与 permissions.can() 逐项一致（diff 为空） ----------

@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("gate", GATES)
def test_gate_decision_diff_empty_with_can(tmp_path, position, gate):
    model = _model()
    actor = _actor(position)
    resource = _resource(gate)
    log_file = tmp_path / "beacon.log"

    got = ac.guard(gate, actor, resource, model=model, log_file=log_file,
                   audit=False)
    expect = perm_mod.can(actor, ac.GATE_ACTIONS[gate], resource,
                          model=model, log_file=log_file, audit=False)
    assert got == expect
    # 与 CLI / 控制台同源（同一函数对象，决策逐字段一致）
    assert ac.cli_decision(actor, ac.GATE_ACTIONS[gate], resource,
                           model=model, log_file=log_file, audit=False) == expect
    assert ac.console_decision(actor, ac.GATE_ACTIONS[gate], resource,
                               model=model, log_file=log_file,
                               audit=False) == expect


def test_matrix_matches_role_permissions(tmp_path):
    model = _model()
    matrix = perm_mod.matrix(model)
    log_file = tmp_path / "beacon.log"
    for pos in POSITIONS:
        actor = _actor(pos)
        role = ac.normalize_actor(actor, model)["role"]
        for gate in GATES:
            action = ac.GATE_ACTIONS[gate]
            res = ac.guard(gate, actor, _resource(gate), model=model,
                           log_file=log_file, audit=False)
            assert res["role"] == role
            assert res["allow"] is (action in matrix[role])


# ---------- 四类 × 岗位正反例 ----------

EXPECTED = {
    # position: {gate: allow}
    "owner":    {"read_goal": True,  "read_knowledge": True,
                 "export_report": True,  "invoke_agent": True},
    "lead":     {"read_goal": True,  "read_knowledge": True,
                 "export_report": False, "invoke_agent": True},
    "reviewer": {"read_goal": True,  "read_knowledge": True,
                 "export_report": True,  "invoke_agent": False},
    "member":   {"read_goal": True,  "read_knowledge": True,
                 "export_report": False, "invoke_agent": False},
    "viewer":   {"read_goal": True,  "read_knowledge": True,
                 "export_report": False, "invoke_agent": False},
    "finance":  {"read_goal": True,  "read_knowledge": True,
                 "export_report": True,  "invoke_agent": False},
}


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("gate", GATES)
def test_position_positive_and_negative(tmp_path, position, gate):
    model = _model()
    res = ac.guard(gate, _actor(position), _resource(gate), model=model,
                   log_file=tmp_path / "beacon.log")
    want = EXPECTED[position][gate]
    assert res["allow"] is want
    assert res["decision"] == ("allow" if want else "deny")


# ---------- 跨岗/跨租户 0 成功，100% 落审计 ----------

DENY_CASES = [
    ("lead", "export_report", "teamA", "alpha"),
    ("reviewer", "invoke_agent", "teamA", "alpha"),
    ("member", "export_report", "teamA", "alpha"),
    ("member", "invoke_agent", "teamA", "alpha"),
    ("viewer", "export_report", "teamA", "alpha"),
    ("viewer", "invoke_agent", "teamA", "alpha"),
    ("finance", "invoke_agent", "teamA", "alpha"),
    # 同 org 跨 team（非 admin 拒）
    ("member", "read_goal", "teamA", "beta"),
    ("member", "read_knowledge", "teamA", "beta"),
    ("viewer", "read_goal", "teamA", "beta"),
    # 跨 org 恒拒
    ("owner", "read_goal", "teamB", "beta"),
    ("owner", "export_report", "teamB", "beta"),
    ("lead", "read_knowledge", "teamB", "beta"),
]


def test_cross_post_zero_success_and_full_audit(tmp_path):
    model = _model()
    log_file = tmp_path / "beacon.log"
    allowed = denied = 0
    for position, gate, org, team in DENY_CASES:
        actor = _actor(position)  # 固定 teamA/alpha 主体
        resource = _resource(gate, org=org, team=team)
        if org != "teamA":
            # 资源属于别的 org；主体仍 teamA/alpha
            resource = _resource(gate, org=org, team=team)
        res = ac.guard(gate, actor, resource, model=model, log_file=log_file)
        if res["allow"]:
            allowed += 1
        else:
            denied += 1
            assert res["decision"] == "deny"
    assert allowed == 0
    assert denied == len(DENY_CASES)

    entries = _log_entries(log_file)
    denied_entries = [e for e in entries
                      if e.get("action") == "permission.denied"]
    assert len(denied_entries) == denied
    for e in denied_entries:
        assert "reason" in e and "requested_action" in e
        assert e["actor"].get("org") == "teamA"

    # 允许路径不写审计
    allowed_log = tmp_path / "allowed.log"
    ok = ac.guard("read_goal", _actor("owner"), _resource("read_goal"),
                  model=model, log_file=allowed_log)
    assert ok["allow"] is True
    assert _log_entries(allowed_log) == []


def test_audit_zero_value_leak(tmp_path):
    model = _model()
    log_file = tmp_path / "beacon.log"
    secret_token = "tok-LEAKCANARY-9f8e7d6c5b4a"
    secret_query = "querysecret-778899abc"
    long_secret = "abc123XYZ789longrandomtokenvalue000"
    resource = {
        "kind": "report",
        "id": "R-1",
        "org": "teamA",
        "team": "alpha",
        "token": secret_token,
        "nested": {"api_key": "sk-abcdef1234567890abcdef",
                   "password": "hunter2"},
        "url": f"https://hook.example/x?token={secret_query}&ok=1",
        "note": f"cred {long_secret}",
    }
    # viewer 无 export 权限 → 拒绝并审计
    res = ac.guard("export_report", _actor("viewer"), resource, model=model,
                   log_file=log_file)
    assert res["allow"] is False
    raw = log_file.read_text(encoding="utf-8")
    for plain in (secret_token, "sk-abcdef1234567890abcdef", "hunter2",
                  secret_query, long_secret):
        assert plain not in raw
    # 决策 dict 中也不泄漏明文
    rendered = json.dumps(res, ensure_ascii=False)
    for plain in (secret_token, secret_query, long_secret, "hunter2"):
        assert plain not in rendered
    entries = _log_entries(log_file)
    assert entries and entries[-1]["action"] == "permission.denied"
    assert entries[-1]["resource"]["token"] == "***"


# ---------- 主体归一化同源 ----------

def test_actor_normalization_same_as_v11_model():
    model = _model()
    for pos in POSITIONS:
        actor = _actor(pos, org="teamB", team="beta")
        a = ac.normalize_actor(actor, model)
        b = perm_mod._norm_actor(actor, model)
        assert a == b
        res = ac.guard("read_goal", actor, _resource("read_goal"),
                       model=model, audit=False)
        assert res["actor"] == b
        assert res["org"] == "teamB" and res["team"] == "beta"


# ---------- 反证：放开一格跨岗访问，测试必须红 ----------

def test_counterproof_open_one_cell_turns_red(tmp_path, monkeypatch):
    model = _model()
    log_file = tmp_path / "beacon.log"

    def _assert_closed():
        res = ac.guard("export_report", _actor("member"),
                       _resource("export_report"), model=model,
                       log_file=log_file)
        assert res["allow"] is False, "member 跨岗导出必须被拒"

    # 基线：跨岗导出关闭（绿）
    _assert_closed()

    # 反证：patch 掉权限判定，放开 member 的 export 一格
    real_can = perm_mod.can

    def _open_one_cell(actor, action, resource=None, **kwargs):
        out = real_can(actor, action, resource, **kwargs)
        norm = ac.normalize_actor(actor, model)
        if action == "export" and norm["position"] == "member":
            out = dict(out)
            out["allow"] = True
            out["decision"] = "allow"
            out["reason"] = "forced_open_counterproof"
        return out

    monkeypatch.setattr(perm_mod, "can", _open_one_cell)
    with pytest.raises(AssertionError):
        _assert_closed()