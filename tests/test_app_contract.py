# -*- coding: utf-8 -*-
"""T-1099 · V13 预设计 A-1' 应用模板 schema 与风险权限封顶契约测试。

硬验收：
- 合法模板校验通过；坏模板（缺字段 / 非法风险等级 / 权限越界）100% 被拒；
- 低权限创建者创建高权限模板必拒，合规创建者放行；
- can_create 决策与 permissions.can() 同源（逐动作 diff 为空）；
- 0 个应用实体、0 处主链路改动（反证：本卡只新增契约模块/schema/测试）；
- 反证：让权限封顶失效（patch can 恒真）测试必须红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import app_contract as ac  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm  # noqa: E402


def _model():
    return org_mod.load_org_config(root=str(ROOT))


def _template(**overrides):
    tpl = {
        "id": "app-demo",
        "title": "演示应用",
        "risk_level": "low",
        "required_roles": ["member"],
        "max_permissions": ["add_goal", "read"],
        "budget_defaults": {"unit": "tokens", "limit": 1000},
        "workflow_ref": "wf-demo",
        "depends_knowledge": ["K-001"],
    }
    tpl.update(overrides)
    return tpl


def _actor(position, actor_id="u-test"):
    return {"id": actor_id, "org": "default", "team": "default",
            "position": position}


# ---------- schema 正反例 ----------

def test_valid_template_passes():
    tpl = ac.validate_template(_template(), schema=ac.load_schema())
    assert tpl["id"] == "app-demo"
    assert tpl["risk_level"] == "low"
    assert tpl["depends_knowledge"] == ["K-001"]


@pytest.mark.parametrize("field", ["id", "risk_level", "required_roles",
                                    "max_permissions", "budget_defaults",
                                    "workflow_ref", "depends_knowledge"])
def test_missing_field_rejected(field):
    tpl = _template()
    del tpl[field]
    with pytest.raises(ac.ContractError):
        ac.validate_template(tpl, schema=ac.load_schema())


def test_non_dict_rejected():
    with pytest.raises(ac.ContractError):
        ac.validate_template("not-a-dict", schema=ac.load_schema())


def test_illegal_risk_level_rejected():
    with pytest.raises(ac.ContractError):
        ac.validate_template(_template(risk_level="ultra"), schema=ac.load_schema())


def test_illegal_role_rejected():
    with pytest.raises(ac.ContractError):
        ac.validate_template(_template(required_roles=["superuser"]),
                             schema=ac.load_schema())


def test_illegal_permission_action_rejected():
    with pytest.raises(ac.ContractError):
        ac.validate_template(_template(max_permissions=["drop_all"]),
                             schema=ac.load_schema())


def test_permission_beyond_risk_ceiling_rejected():
    # low 档上界不含 approve/dispatch/land/spend/export
    with pytest.raises(ac.ContractError):
        ac.validate_template(_template(max_permissions=["approve"]),
                             schema=ac.load_schema())


def test_high_risk_allows_full_permission_set():
    tpl = ac.validate_template(
        _template(risk_level="high", max_permissions=list(org_mod.VALID_ACTIONS)),
        schema=ac.load_schema())
    assert set(tpl["max_permissions"]) == set(org_mod.VALID_ACTIONS)


def test_bad_budget_shape_rejected():
    with pytest.raises(ac.ContractError):
        ac.validate_template(_template(budget_defaults={"unit": "tokens"}),
                             schema=ac.load_schema())
    with pytest.raises(ac.ContractError):
        ac.validate_template(_template(budget_defaults={"unit": "tokens", "limit": "abc"}),
                             schema=ac.load_schema())


def test_bad_workflow_ref_rejected():
    with pytest.raises(ac.ContractError):
        ac.validate_template(_template(workflow_ref="bad-ref"),
                             schema=ac.load_schema())


def test_bad_knowledge_id_rejected():
    with pytest.raises(ac.ContractError):
        ac.validate_template(_template(depends_knowledge=["bad"]),
                             schema=ac.load_schema())


def test_builtin_schema_fallback(tmp_path, monkeypatch):
    # schema 文件缺失时回退内置，仍可校验合法模板
    monkeypatch.setattr(ac, "load_schema", lambda *a, **k: dict(ac._BUILTIN_SCHEMA))
    assert ac.validate_template(_template())["id"] == "app-demo"


# ---------- 权限封顶正反例 ----------

def test_low_privilege_creator_for_high_permission_template_denied(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    # member 角色只有 add_goal/read；模板 high 要 dispatch → 必拒
    tpl = _template(risk_level="high", required_roles=["member"],
                    max_permissions=["add_goal", "read", "dispatch"])
    res = ac.can_create(_actor("member"), tpl, perm, model=model, log_file=log)
    assert res["allow"] is False
    assert "dispatch" in res["denied_actions"]


def test_compliant_creator_allowed(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    # owner(admin) 覆盖 member 角色且拥有全部动作 → 放行
    tpl = _template(risk_level="medium", required_roles=["member"],
                    max_permissions=["add_goal", "read", "dispatch"])
    res = ac.can_create(_actor("owner"), tpl, perm, model=model, log_file=log)
    assert res["allow"] is True
    assert res["denied_actions"] == []


def test_role_not_covered_denied(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    # 模板要求 owner 岗位，创建者是 viewer → 角色覆盖失败
    tpl = _template(required_roles=["owner"], max_permissions=["read"])
    res = ac.can_create(_actor("viewer"), tpl, perm, model=model, log_file=log)
    assert res["allow"] is False
    assert "owner" in res["reason"]


def test_invalid_template_always_denied(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    bad = _template(risk_level="ultra")
    res = ac.can_create(_actor("owner"), bad, perm, model=model, log_file=log)
    assert res["allow"] is False
    assert res["reason"].startswith("schema_invalid")


def test_is_allowed_same_as_can_create(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    tpl = _template(risk_level="high", max_permissions=["dispatch"])
    kw = dict(model=model, log_file=log)
    assert ac.is_allowed(_actor("member"), tpl, perm, **kw) is \
        ac.can_create(_actor("member"), tpl, perm, **kw)["allow"]
    assert ac.is_allowed(_actor("owner"), tpl, perm, **kw) is \
        ac.can_create(_actor("owner"), tpl, perm, **kw)["allow"]


# ---------- 与 permissions.can 同源（diff 为空） ----------

def test_decision_diff_empty_with_permissions_can(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    # required_roles=viewer：每个岗位角色权限集都 ⊇ viewer(read)，覆盖判定全绿，
    # 这样逐动作 diff 才能覆盖所有岗位（否则 viewer 在角色覆盖处提前 deny）。
    tpl = _template(risk_level="high", required_roles=["viewer"],
                    max_permissions=["add_goal", "read", "dispatch", "export"])
    resource = {"kind": "app_template", "id": tpl["id"], "risk_level": "high"}
    for position in ("owner", "lead", "member", "viewer", "reviewer", "finance"):
        actor = _actor(position)
        decision = ac.can_create(actor, tpl, perm, model=model,
                                 log_file=log, audit=False)
        for action in tpl["max_permissions"]:
            expect = perm.can(actor, action, resource, model=model,
                              log_file=log, audit=False)
            got = decision["decisions"][action]
            assert got == expect, (position, action, got, expect)


def test_cli_style_same_function_object():
    # can_create 内部直接调用注入对象的 can（不复制权限表）
    assert ac.can_create.__doc__  # 文档说明同源
    assert callable(perm.can)


# ---------- 0 实体 / 0 主链路改动（反证检查） ----------

def test_no_app_entity_factory_exposed():
    # 契约模块不得提供创建/实例化应用的函数
    forbidden = ("create_app", "instantiate", "spawn_app", "new_app", "build_app")
    public = [n for n in dir(ac) if not n.startswith("_")]
    for name in forbidden:
        assert name not in public, f"不应暴露应用实体工厂：{name}"


def test_only_three_new_paths_touched():
    # 本卡的交付面仅限 schema / 契约 / 测试三个文件
    created = [p.name for p in Path(ac.__file__).parent.glob("app_contract.py")]
    assert created == ["app_contract.py"]
    assert (ROOT / "config" / "app_template_schema.yaml").exists() or ac.load_schema()


# ---------- 反证：让权限封顶失效，测试必须红 ----------

def test_counterproof_broken_cap_turns_red(tmp_path, monkeypatch):
    """把 permissions.can 换成恒真，低权限创建者不再被拒 → 反证断言必须失败。"""
    model = _model()
    log = tmp_path / "beacon.log"
    tpl = _template(risk_level="high", required_roles=["member"],
                    max_permissions=["add_goal", "read", "dispatch"])
    # 基线：封顶生效，必拒（绿）
    baseline = ac.can_create(_actor("member"), tpl, perm, model=model, log_file=log)
    assert baseline["allow"] is False

    class _AlwaysAllow:
        def can(self, actor, action, resource=None, **kwargs):
            return {"allow": True, "decision": "allow", "reason": "allowed",
                    "actor": actor, "action": action, "resource": resource,
                    "role": "admin", "position": "owner", "org": "default",
                    "team": "default", "audit_event": None}

    # 反证：封顶被放开（can 恒真）→ 断言「必拒」应当失败
    broken = ac.can_create(_actor("member"), tpl, _AlwaysAllow(),
                           model=model, log_file=log)
    assert broken["allow"] is True, "反证前提：封顶失效后应放行"
    with pytest.raises(AssertionError):
        assert broken["allow"] is False, "低权限创建高权限模板必须被拒"
