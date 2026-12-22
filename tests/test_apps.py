# -*- coding: utf-8 -*-
"""T-1170 · V13 A-1 应用实体（创建/CRUD，权限封顶）测试。

硬验收：
- 创建者角色不足时创建必拒（403 + 审计）；合规创建者放行；
- 应用字段与模板 schema 逐项一致（diff 为空）；跨 org 查询 0 泄漏；
- 每个应用带风险等级与预算默认值（非空）；
- 反证：绕过 can_create，越权创建断言必须红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import app_contract as ac  # noqa: E402
from beacon import apps  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm  # noqa: E402


def _model():
    return org_mod.load_org_config(root=str(ROOT))


def _actor(position, actor_id="u-test", org="default", team="default"):
    return {"id": actor_id, "org": org, "team": team,
            "position": position}


def _spec(template_ref="tpl-finance-reconcile", **overrides):
    spec = {"name": "我的对账应用", "template_ref": template_ref}
    spec.update(overrides)
    return spec


def _audit_actions(log_file: Path) -> list[str]:
    if not log_file.exists():
        return []
    return [json.loads(line).get("action")
            for line in log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()]


# ---------- 内置模板 ----------

def test_builtin_templates_three_and_valid():
    templates = apps.load_templates()
    assert len(templates) == 3
    titles = {t["title"] for t in templates}
    assert {"财务对账", "研发巡检", "文档整理"} <= titles
    for tpl in templates:
        assert tpl["risk_level"]
        assert tpl["budget_defaults"]["unit"]
        assert int(tpl["budget_defaults"]["limit"]) > 0
        assert tpl["required_roles"]
        assert tpl["max_permissions"]
        # 再走一遍契约校验不报错
        ac.validate_template(tpl)


def test_get_template_by_id_and_unknown():
    tpl = apps.get_template("tpl-doc-organize")
    assert tpl["title"] == "文档整理"
    with pytest.raises(apps.AppError):
        apps.get_template("tpl-not-exist")


# ---------- 创建 / 权限封顶正反例 ----------

def test_compliant_creator_creates_app(tmp_path):
    apps_dir = tmp_path / "apps"
    log = tmp_path / "beacon.log"
    app = apps.create_app(_actor("owner"), _spec(), perm,
                          apps_dir=apps_dir, model=_model(), log_file=log)
    assert app["id"] == "A-0001"
    assert app["status"] == "active"
    assert app["org"] == "default" and app["team"] == "default"
    assert app["risk_level"] and app["budget_defaults"]
    assert app["budget_defaults"]["unit"] and int(app["budget_defaults"]["limit"]) > 0
    assert (apps_dir / "A-0001.json").exists()
    # 显式 UTF-8 落盘（中文可读）
    raw = (apps_dir / "A-0001.json").read_text(encoding="utf-8")
    assert "我的对账应用" in raw
    assert "app.create" in _audit_actions(log)


def test_low_privilege_creator_denied_403_with_audit(tmp_path):
    apps_dir = tmp_path / "apps"
    log = tmp_path / "beacon.log"
    # member 只有 add_goal/read，财务对账模板要求 dispatch → 必拒
    with pytest.raises(apps.AppPermissionError) as ei:
        apps.create_app(_actor("member"), _spec(), perm, apps_dir=apps_dir,
                        model=_model(), log_file=log)
    assert ei.value.status_code == 403
    assert ei.value.decision.get("allow") is False
    assert list(apps_dir.glob("A-*.json")) == []
    actions = _audit_actions(log)
    assert "app.create_denied" in actions
    assert "permission.denied" in actions


def test_viewer_creating_doc_app_denied(tmp_path):
    # viewer 只有 read，连模板要求的 member 角色都覆盖不了 → 必拒
    with pytest.raises(apps.AppPermissionError):
        apps.create_app(_actor("viewer"), _spec("tpl-doc-organize"), perm,
                        apps_dir=tmp_path / "apps", model=_model(),
                        log_file=tmp_path / "beacon.log")


def test_member_can_create_doc_app(tmp_path):
    app = apps.create_app(_actor("member"), _spec("tpl-doc-organize"), perm,
                          apps_dir=tmp_path / "apps", model=_model(),
                          log_file=tmp_path / "beacon.log")
    assert app["template_ref"] == "tpl-doc-organize"
    assert app["risk_level"] == "low"


def test_cross_org_spec_denied(tmp_path):
    log = tmp_path / "beacon.log"
    with pytest.raises(apps.AppPermissionError) as ei:
        apps.create_app(_actor("owner", org="teamA", team="alpha"),
                        _spec(org="default"), perm,
                        apps_dir=tmp_path / "apps", model=_model(),
                        log_file=log)
    assert ei.value.status_code == 403
    assert "app.create_denied" in _audit_actions(log)


def test_missing_name_or_template_rejected(tmp_path):
    with pytest.raises(apps.AppError):
        apps.create_app(_actor("owner"), {"name": "", "template_ref": "tpl-doc-organize"},
                        perm, apps_dir=tmp_path / "apps", model=_model(),
                        log_file=tmp_path / "beacon.log")
    with pytest.raises(apps.AppError):
        apps.create_app(_actor("owner"), {"name": "x"}, perm,
                        apps_dir=tmp_path / "apps", model=_model(),
                        log_file=tmp_path / "beacon.log")
    with pytest.raises(apps.AppError):
        apps.create_app(_actor("owner"), _spec("tpl-nope"), perm,
                        apps_dir=tmp_path / "apps", model=_model(),
                        log_file=tmp_path / "beacon.log")


# ---------- 模板实例化字段逐项一致（diff 为空） ----------

@pytest.mark.parametrize("template_ref", ["tpl-finance-reconcile",
                                          "tpl-dev-inspect",
                                          "tpl-doc-organize"])
def test_app_fields_match_template_diff_empty(tmp_path, template_ref):
    app = apps.create_app(_actor("owner"), _spec(template_ref), perm,
                          apps_dir=tmp_path / "apps", model=_model(),
                          log_file=tmp_path / "beacon.log")
    tpl = apps.get_template(template_ref)
    assert apps.template_field_diff(app, tpl) == {}
    assert app["template_ref"] == tpl["id"]
    assert app["risk_level"] == tpl["risk_level"]
    assert app["permissions"] == tpl["max_permissions"]
    assert app["budget_defaults"] == tpl["budget_defaults"]
    assert app["workflow_ref"] == tpl["workflow_ref"]


def test_app_record_has_all_entity_fields(tmp_path):
    app = apps.create_app(_actor("owner"), _spec(), perm,
                          apps_dir=tmp_path / "apps", model=_model(),
                          log_file=tmp_path / "beacon.log")
    for field in apps.APP_FIELDS:
        assert field in app, field
    assert set(app) == set(apps.APP_FIELDS)


# ---------- CRUD ----------

def test_list_show_update_archive(tmp_path):
    apps_dir = tmp_path / "apps"
    log = tmp_path / "beacon.log"
    owner = _actor("owner", actor_id="alice")
    a1 = apps.create_app(owner, _spec("tpl-doc-organize", name="应用一"), perm,
                         apps_dir=apps_dir, model=_model(), log_file=log)
    a2 = apps.create_app(owner, _spec("tpl-dev-inspect", name="应用二"), perm,
                         apps_dir=apps_dir, model=_model(), log_file=log)
    assert a1["id"] == "A-0001" and a2["id"] == "A-0002"

    listed = apps.list_apps(owner, None, apps_dir, model=_model())
    assert [a["id"] for a in listed] == ["A-0001", "A-0002"]

    shown = apps.show_app("A-0001", owner, apps_dir, model=_model())
    assert shown["name"] == "应用一"

    updated = apps.update_app(owner, "A-0001", {"name": "改名应用"},
                              apps_dir=apps_dir, model=_model(), log_file=log)
    assert updated["name"] == "改名应用"
    assert apps.show_app("A-0001", owner, apps_dir, model=_model())["name"] == "改名应用"

    archived = apps.archive_app(owner, "A-0002", apps_dir=apps_dir,
                                model=_model(), log_file=log)
    assert archived["status"] == "archived"
    active = apps.list_apps(owner, None, apps_dir, status="active", model=_model())
    assert [a["id"] for a in active] == ["A-0001"]
    assert "app.update" in _audit_actions(log)
    assert "app.archive" in _audit_actions(log)


def test_update_immutable_field_rejected(tmp_path):
    apps_dir = tmp_path / "apps"
    owner = _actor("owner", actor_id="alice")
    apps.create_app(owner, _spec(), perm, apps_dir=apps_dir,
                    model=_model(), log_file=tmp_path / "beacon.log")
    with pytest.raises(apps.AppError):
        apps.update_app(owner, "A-0001", {"permissions": ["land"]},
                        apps_dir=apps_dir, model=_model(),
                        log_file=tmp_path / "beacon.log")
    with pytest.raises(apps.AppError):
        apps.update_app(owner, "A-0001", {"risk_level": "high"},
                        apps_dir=apps_dir, model=_model(),
                        log_file=tmp_path / "beacon.log")


def test_non_owner_non_admin_update_denied(tmp_path):
    apps_dir = tmp_path / "apps"
    log = tmp_path / "beacon.log"
    apps.create_app(_actor("owner", actor_id="alice"), _spec(), perm,
                    apps_dir=apps_dir, model=_model(), log_file=log)
    # 同 org 普通成员不是 owner 也不是 admin → 403 + 审计
    with pytest.raises(apps.AppPermissionError) as ei:
        apps.update_app(_actor("member", actor_id="bob"), "A-0001",
                        {"name": "越权改名"}, apps_dir=apps_dir,
                        model=_model(), log_file=log)
    assert ei.value.status_code == 403
    assert "app.update_denied" in _audit_actions(log)


def test_show_or_list_missing_or_invalid(tmp_path):
    with pytest.raises(apps.AppError):
        apps.show_app("A-9999", apps_dir=tmp_path / "apps", model=_model())
    with pytest.raises(apps.AppError):
        apps.show_app("bad-id", apps_dir=tmp_path / "apps", model=_model())
    assert apps.list_apps(None, None, tmp_path / "nope") == []


# ---------- 跨租户 0 泄漏 ----------

def test_cross_org_list_show_zero_leak(tmp_path):
    apps_dir = tmp_path / "apps"
    log = tmp_path / "beacon.log"
    alice = _actor("owner", actor_id="alice", org="default", team="default")
    apps.create_app(alice, _spec("tpl-finance-reconcile", name="默认组织应用"),
                    perm, apps_dir=apps_dir, model=_model(), log_file=log)

    bob = _actor("owner", actor_id="bob", org="teamB", team="beta")
    apps.create_app(bob, _spec("tpl-finance-reconcile", name="B 组织应用"),
                    perm, apps_dir=apps_dir, model=_model(), log_file=log)

    # 默认 org 只能看到自己的 1 个；teamB 只能看到自己的 1 个
    default_list = apps.list_apps(alice, None, apps_dir, model=_model())
    assert [a["name"] for a in default_list] == ["默认组织应用"]
    team_b_list = apps.list_apps(bob, None, apps_dir, model=_model())
    assert [a["name"] for a in team_b_list] == ["B 组织应用"]

    # 跨 org 直查必拒（0 泄漏）
    with pytest.raises(apps.AppPermissionError):
        apps.show_app("A-0001", bob, apps_dir, model=_model())
    with pytest.raises(apps.AppPermissionError):
        apps.archive_app(bob, "A-0001", apps_dir=apps_dir,
                         model=_model(), log_file=log)


def test_team_filter_same_org(tmp_path):
    apps_dir = tmp_path / "apps"
    log = tmp_path / "beacon.log"
    owner_team_a = _actor("owner", actor_id="alice", org="teamA", team="alpha")
    apps.create_app(owner_team_a, _spec("tpl-doc-organize", name="alpha 应用"),
                    perm, apps_dir=apps_dir, model=_model(), log_file=log)
    # 同 org 另一团队普通成员看不到 alpha 团队的应用
    other_team_member = _actor("member", actor_id="carol",
                               org="teamA", team="default")
    assert apps.list_apps(other_team_member, None, apps_dir,
                          model=_model()) == []
    # admin 同 org 可跨团队
    admin_other_team = _actor("owner", actor_id="dave",
                              org="teamA", team="default")
    assert len(apps.list_apps(admin_other_team, None, apps_dir,
                              model=_model())) == 1
    # 显式 scope 过滤
    assert len(apps.list_apps(None, {"org": "teamA", "team": "alpha"},
                              apps_dir)) == 1
    assert apps.list_apps(None, {"org": "teamB", "team": "beta"}, apps_dir) == []


# ---------- 反证：绕过 can_create，测试必须红 ----------

def test_counterproof_bypass_can_create_turns_red(tmp_path, monkeypatch):
    apps_dir = tmp_path / "apps"
    log = tmp_path / "beacon.log"

    def _create_should_be_denied() -> bool:
        try:
            apps.create_app(_actor("member"), _spec("tpl-finance-reconcile"),
                            perm, apps_dir=apps_dir, model=_model(),
                            log_file=log)
        except apps.AppPermissionError:
            return True
        return False

    # 基线：权限封顶生效，越权创建必拒
    assert _create_should_be_denied() is True

    # 反证：把 can_create 换成恒允许（绕过权限封顶）→「必拒」断言应当变红
    monkeypatch.setattr(
        apps.app_contract_mod, "can_create",
        lambda *a, **k: {"allow": True, "decision": "allow",
                         "reason": "bypassed", "denied_actions": []})
    with pytest.raises(AssertionError):
        assert _create_should_be_denied() is True