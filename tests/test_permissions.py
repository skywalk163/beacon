# -*- coding: utf-8 -*-
"""T-1076 权限矩阵 can(actor, action, resource) 逐格正反例测试。

硬验收：
- 8 类动作 × 6 个岗位逐格 100% 符合预期（允许=真允许，拒绝=真拒绝）；
- 越权调用 100% 落审计，日志无 token/secret 明文；
- CLI / 控制台共用同一 can() 结果；
- 反证：故意放开一格越权，矩阵检查必红。
"""
from __future__ import annotations

import copy
import inspect
import json

import pytest

from beacon import org
from beacon import permissions as perm

ACTIONS = ("add_goal", "publish_draft", "approve", "dispatch",
           "land", "spend", "export", "read")

# 独立于实现的期望矩阵（岗位 -> 允许动作集合）：岗位经 org.yaml positions 映射角色
EXPECTED_BY_POSITION = {
    "owner": set(ACTIONS),                                   # admin
    "lead": {"add_goal", "publish_draft", "dispatch", "read"},  # operator
    "reviewer": {"approve", "export", "read"},                # reviewer
    "member": {"add_goal", "read"},                           # member
    "viewer": {"read"},                                       # viewer
    "finance": {"spend", "export", "read"},                   # finance
}


def _actor(position, **extra):
    d = {"id": f"u-{position}", "org": "teamA", "team": "alpha",
         "position": position}
    d.update(extra)
    return d


def _read_audit(log_file):
    if not log_file.exists():
        return []
    return [json.loads(line) for line in
            log_file.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_actions_exactly_eight_and_match_org_model():
    assert perm.ACTIONS == ACTIONS
    assert tuple(org.VALID_ACTIONS) == ACTIONS
    assert len(set(ACTIONS)) == 8


@pytest.mark.parametrize("position", sorted(EXPECTED_BY_POSITION))
@pytest.mark.parametrize("action", ACTIONS)
def test_matrix_every_cell_positive_and_negative(position, action, tmp_path):
    log_file = tmp_path / "beacon.log"
    actor = _actor(position)
    resource = {"org": "teamA", "team": "alpha"}
    res = perm.can(actor, action, resource, log_file=log_file)
    expected_allow = action in EXPECTED_BY_POSITION[position]
    assert res["allow"] is expected_allow, (position, action, res["reason"])
    assert res["decision"] == ("allow" if expected_allow else "deny")
    entries = _read_audit(log_file)
    if expected_allow:
        assert entries == []                      # 允许不写越权审计
        assert res["audit_event"] is None
    else:
        # 拒绝必须 100% 落审计
        assert len(entries) == 1
        assert entries[0]["action"] == "permission.denied"
        assert entries[0]["actor"]["position"] == position
        assert entries[0]["action"] != "allow"
        assert res["audit_event"]["action"] == "permission.denied"


def test_matrix_helper_matches_role_config():
    m = perm.matrix()
    assert m["admin"] == list(ACTIONS)
    assert set(m["operator"]) == {"add_goal", "publish_draft", "dispatch", "read"}
    assert set(m["reviewer"]) == {"approve", "export", "read"}
    assert set(m["member"]) == {"add_goal", "read"}
    assert m["viewer"] == ["read"]
    assert set(m["finance"]) == {"spend", "export", "read"}


def test_role_denies_for_all_actions_with_audit(tmp_path):
    log_file = tmp_path / "beacon.log"
    for i, act in enumerate(ACTIONS):
        res = perm.can({"id": "ghost", "org": "teamA", "team": "alpha",
                        "role": "no_such_role"}, act,
                       {"org": "teamA", "team": "alpha"}, log_file=log_file)
        assert res["allow"] is False
        assert res["reason"].startswith("role_denied:no_such_role:")
    entries = _read_audit(log_file)
    assert len(entries) == len(ACTIONS)          # 每次越权都落审计


def test_unknown_action_denied_and_audited(tmp_path):
    log_file = tmp_path / "beacon.log"
    res = perm.can(_actor("owner"), "delete_everything",
                   {"org": "teamA", "team": "alpha"}, log_file=log_file)
    assert res["allow"] is False
    assert res["reason"].startswith("unknown_action")
    entries = _read_audit(log_file)
    assert len(entries) == 1 and entries[0]["action"] == "permission.denied"


def test_member_id_actor_resolves_from_org_config(tmp_path):
    log_file = tmp_path / "beacon.log"
    # alice → teamA/alpha/member：本团队 add_goal 允许
    ok = perm.can("alice", "add_goal", {"org": "teamA", "team": "alpha"},
                  log_file=log_file)
    assert ok["allow"] is True
    assert ok["actor"]["org"] == "teamA" and ok["actor"]["team"] == "alpha"
    assert ok["role"] == "member"
    # 跨团队同组织：member 无跨团队权限 → 拒 + 审计
    denied = perm.can("alice", "read", {"org": "teamA", "team": "beta"},
                      log_file=log_file)
    assert denied["allow"] is False
    assert denied["reason"].startswith("team_mismatch")
    assert len(_read_audit(log_file)) == 1


def test_abac_cross_org_always_denied_even_owner(tmp_path):
    log_file = tmp_path / "beacon.log"
    for position in EXPECTED_BY_POSITION:
        res = perm.can(_actor(position), "read",
                       {"org": "teamB", "team": "beta"}, log_file=log_file)
        assert res["allow"] is False
        assert res["reason"].startswith("org_mismatch")
    assert len(_read_audit(log_file)) == len(EXPECTED_BY_POSITION)


def test_abac_cross_team_only_admin_role(tmp_path):
    log_file = tmp_path / "beacon.log"
    # owner/admin 同组织内可跨团队
    owner = perm.can(_actor("owner"), "approve",
                     {"org": "teamA", "team": "other-team"},
                     log_file=log_file)
    assert owner["allow"] is True
    # 其他岗位跨团队一律拒并落审计
    for position in ("lead", "reviewer", "member", "viewer", "finance"):
        res = perm.can(_actor(position), "read",
                       {"org": "teamA", "team": "other-team"},
                       log_file=log_file)
        assert res["allow"] is False
        assert res["reason"].startswith("team_mismatch")
    assert len(_read_audit(log_file)) == 5


def test_abac_resource_without_tenant_only_rbac():
    res = perm.can(_actor("member"), "read", None, audit=False)
    assert res["allow"] is True
    res2 = perm.can(_actor("member"), "spend", "reports/daily.md", audit=False)
    assert res2["allow"] is False
    assert res2["reason"].startswith("role_denied")


def test_deny_audit_never_leaks_token_or_secret(tmp_path):
    log_file = tmp_path / "beacon.log"
    secret_token = "tok_SUPERSECRET_9f8e7d6c5b4a3210"
    secret_key = "whsec_ABCDEF0123456789abcdef0123456789"
    res = perm.can(
        _actor("viewer", token=secret_token),
        "export",
        {"org": "teamA", "team": "alpha",
         "webhook": f"https://open.feishu.cn/open-apis/bot/v2/hook/{secret_token}",
         "target": f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={secret_key}",
         "password": "P@ssw0rd-very-secret", "note": secret_token},
        log_file=log_file)
    assert res["allow"] is False
    raw = log_file.read_text(encoding="utf-8")
    assert secret_token not in raw
    assert secret_key not in raw
    assert "P@ssw0rd-very-secret" not in raw
    assert "token" not in raw.lower()        # actor 归一化不保留额外 token 字段
    entries = _read_audit(log_file)
    assert len(entries) == 1
    ev = entries[0]
    assert "token" not in ev["actor"]
    assert ev["resource"]["note"] == "***"
    assert ev["resource"]["password"] == "***"
    assert ev["resource"]["webhook"].endswith("/***")
    assert secret_key not in ev["resource"]["target"]
    assert "key=" not in ev["resource"]["target"]


def test_cli_and_console_share_same_can_decision(tmp_path):
    log_file = tmp_path / "beacon.log"
    assert perm.cli_decision is perm.can
    assert perm.console_decision is perm.can
    actor = _actor("viewer")
    resource = {"org": "teamA", "team": "alpha"}
    a = perm.can(actor, "spend", resource, log_file=log_file)
    b = perm.cli_decision(actor, "spend", resource, log_file=log_file)
    c = perm.console_decision(actor, "spend", resource, log_file=log_file)
    # 决策字段完全一致（audit_event 的 ts 可能不同秒，去掉 ts 比较）
    strip = lambda d: {k: v for k, v in d.items() if k != "audit_event"}
    assert strip(a) == strip(b) == strip(c)
    assert perm.is_allowed(actor, "spend", resource, log_file=log_file) is False
    assert perm.explain(actor, "spend", resource, log_file=log_file)["decision"] == "deny"
    assert "audit" in inspect.signature(perm.can).parameters


def test_is_allowed_matches_can_allow():
    assert perm.is_allowed(_actor("owner"), "land",
                           {"org": "teamA", "team": "alpha"},
                           audit=False) is True
    assert perm.is_allowed(_actor("viewer"), "land",
                           {"org": "teamA", "team": "alpha"},
                           audit=False) is False


def _matrix_violations(model, tmp_path):
    """独立检查器：按 EXPECTED_BY_POSITION 逐格跑 can，返回不符格列表。"""
    bad = []
    model = copy.deepcopy(model)
    for position, allowed in EXPECTED_BY_POSITION.items():
        for action in ACTIONS:
            res = perm.can(_actor(position), action,
                           {"org": "teamA", "team": "alpha"},
                           model=model, log_file=tmp_path / "beacon.log")
            if bool(res["allow"]) != (action in allowed):
                bad.append((position, action, res["allow"]))
    return bad


def test_reverse_proof_opening_one_cell_turns_matrix_red(tmp_path):
    model = org.load_org_config()
    assert _matrix_violations(model, tmp_path) == []      # 基线全绿
    # 故意放开一格越权：给 viewer 加上 land 权限
    opened = copy.deepcopy(model)
    opened["roles"]["viewer"]["permissions"].append("land")
    bad = _matrix_violations(opened, tmp_path)
    assert bad == [("viewer", "land", True)]


def test_reverse_proof_removing_allowed_cell_also_red(tmp_path):
    model = org.load_org_config()
    closed = copy.deepcopy(model)
    closed["roles"]["finance"]["permissions"].remove("spend")
    bad = _matrix_violations(closed, tmp_path)
    assert bad == [("finance", "spend", False)]
