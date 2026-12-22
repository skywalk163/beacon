# -*- coding: utf-8 -*-
"""T-1171 · V13 A-2 应用模板市场（发布审批/订阅/实例化）测试。

硬验收：
- 未审批模板订阅必拒（0 成功）；越权订阅必拒；
- 订阅后应用权限/预算与模板默认值逐项一致（diff 为空）；
- 跨 org 模板 0 泄漏；发布/订阅/评分 100% 审计；
- 反证：放行未审批模板，测试必须红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import app_market as am  # noqa: E402
from beacon import apps  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm  # noqa: E402


def _model():
    return org_mod.load_org_config(root=str(ROOT))


def _actor(position, actor_id="u-owner", org="default", team="default"):
    return {"id": actor_id, "org": org, "team": team, "position": position}


def _audit_actions(log_file: Path) -> list[str]:
    if not log_file.exists():
        return []
    return [json.loads(line).get("action")
            for line in log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _setup_app(tmp_path, template_ref="tpl-finance-reconcile",
               name="财务对账应用"):
    apps_dir = tmp_path / "apps"
    log = tmp_path / "beacon.log"
    owner = _actor("owner", "u-owner")
    app = apps.create_app(owner, {"name": name, "template_ref": template_ref},
                          perm, apps_dir=apps_dir, model=_model(),
                          log_file=log)
    return owner, app, apps_dir, log


def _publish_and_approve(tmp_path, template_ref="tpl-finance-reconcile",
                         name="财务对账应用"):
    owner, app, apps_dir, log = _setup_app(tmp_path, template_ref, name)
    market_dir = apps_dir / "market"
    record = am.publish_template(owner, app["id"], market_dir,
                                 apps_dir=apps_dir, permissions=perm,
                                 model=_model(), log_file=log)
    approved = am.approve_template(_actor("reviewer", "u-reviewer"),
                                   record["id"], market_dir, apps_dir=apps_dir,
                                   permissions=perm, model=_model(),
                                   log_file=log)
    return owner, app, record, approved, apps_dir, market_dir, log


# ---------- 发布审批 ----------

def test_publish_creates_pending_template_inheriting_app(tmp_path):
    owner, app, apps_dir, log = _setup_app(tmp_path)
    market_dir = apps_dir / "market"
    record = am.publish_template(owner, app["id"], market_dir,
                                 apps_dir=apps_dir, permissions=perm,
                                 model=_model(), log_file=log)
    assert record["id"] == f"mkt-{app['id']}"
    assert record["status"] == "pending"
    assert record["risk_level"] == app["risk_level"]
    assert record["max_permissions"] == app["permissions"]
    assert record["budget_defaults"] == app["budget_defaults"]
    assert record["workflow_ref"] == app["workflow_ref"]
    assert record["org"] == app["org"] and record["team"] == app["team"]
    assert (market_dir / f"{record['id']}.json").exists()
    # 显式 UTF-8 落盘
    raw = (market_dir / f"{record['id']}.json").read_text(encoding="utf-8")
    assert "财务对账应用" in raw
    assert "market.publish" in _audit_actions(log)


def test_publish_requires_approve_permission(tmp_path):
    owner, app, apps_dir, log = _setup_app(tmp_path)
    market_dir = apps_dir / "market"
    # lead(operator) 没有 approve 权限，即便同团队可见应用也必拒
    with pytest.raises(apps.AppPermissionError) as ei:
        am.publish_template(_actor("lead", "u-lead"), app["id"], market_dir,
                            apps_dir=apps_dir, permissions=perm,
                            model=_model(), log_file=log)
    assert ei.value.status_code == 403
    assert not list(market_dir.glob("*.json")) if market_dir.exists() else True
    assert "market.publish_denied" in _audit_actions(log)


def test_publish_cross_org_app_denied(tmp_path):
    owner, app, apps_dir, log = _setup_app(tmp_path)
    market_dir = apps_dir / "market"
    outsider = _actor("owner", "u-outsider", org="teamB", team="beta")
    with pytest.raises(apps.AppPermissionError):
        am.publish_template(outsider, app["id"], market_dir, apps_dir=apps_dir,
                            permissions=perm, model=_model(), log_file=log)
    assert "market.publish_denied" in _audit_actions(log)


def test_approve_requires_approve_permission(tmp_path):
    owner, app, apps_dir, log = _setup_app(tmp_path)
    market_dir = apps_dir / "market"
    record = am.publish_template(owner, app["id"], market_dir,
                                 apps_dir=apps_dir, permissions=perm,
                                 model=_model(), log_file=log)
    with pytest.raises(apps.AppPermissionError) as ei:
        am.approve_template(_actor("lead", "u-lead"), record["id"], market_dir,
                            apps_dir=apps_dir, permissions=perm,
                            model=_model(), log_file=log)
    assert ei.value.status_code == 403
    assert "market.approve_denied" in _audit_actions(log)
    # 仍是 pending
    listed = am.list_templates(owner, None, market_dir, model=_model())
    assert listed[0]["status"] == "pending"


def test_reject_template_cannot_be_subscribed(tmp_path):
    owner, app, apps_dir, log = _setup_app(tmp_path)
    market_dir = apps_dir / "market"
    record = am.publish_template(owner, app["id"], market_dir,
                                 apps_dir=apps_dir, permissions=perm,
                                 model=_model(), log_file=log)
    am.reject_template(_actor("reviewer", "u-reviewer"), record["id"],
                       market_dir, apps_dir=apps_dir, permissions=perm,
                       model=_model(), log_file=log)
    with pytest.raises(apps.AppPermissionError):
        am.subscribe_template(owner, record["id"], "default", perm,
                              market_dir=market_dir, apps_dir=apps_dir,
                              model=_model(), log_file=log)


# ---------- 未审批 / 越权订阅必拒 ----------

def test_unapproved_template_subscribe_rejected_zero_success(tmp_path):
    owner, app, apps_dir, log = _setup_app(tmp_path)
    market_dir = apps_dir / "market"
    record = am.publish_template(owner, app["id"], market_dir,
                                 apps_dir=apps_dir, permissions=perm,
                                 model=_model(), log_file=log)
    before = sorted(p.name for p in apps_dir.glob("A-*.json"))
    with pytest.raises(apps.AppPermissionError) as ei:
        am.subscribe_template(owner, record["id"], "default", perm,
                              market_dir=market_dir, apps_dir=apps_dir,
                              model=_model(), log_file=log)
    assert ei.value.status_code == 403
    assert "未审批" in str(ei.value)
    after = sorted(p.name for p in apps_dir.glob("A-*.json"))
    assert after == before  # 0 成功、0 新应用
    actions = _audit_actions(log)
    assert "market.subscribe_denied" in actions


def test_subscribe_over_privileged_actor_denied(tmp_path):
    owner, app, record, approved, apps_dir, market_dir, log = \
        _publish_and_approve(tmp_path)
    # member 缺少 dispatch → 权限封顶必拒
    before = sorted(p.name for p in apps_dir.glob("A-*.json"))
    with pytest.raises(apps.AppPermissionError) as ei:
        am.subscribe_template(_actor("member", "u-member"), record["id"],
                              "default", perm, market_dir=market_dir,
                              apps_dir=apps_dir, model=_model(), log_file=log)
    assert ei.value.status_code == 403
    assert "dispatch" in str(ei.value)
    assert sorted(p.name for p in apps_dir.glob("A-*.json")) == before
    assert "market.subscribe_denied" in _audit_actions(log)


def test_subscribe_success_app_matches_template_defaults(tmp_path):
    owner, app, record, approved, apps_dir, market_dir, log = \
        _publish_and_approve(tmp_path)
    sub = am.subscribe_template(owner, record["id"], "default", perm,
                                market_dir=market_dir, apps_dir=apps_dir,
                                model=_model(), log_file=log)
    assert sub["id"] != app["id"]
    assert sub["template_ref"] == record["id"]
    assert sub["permissions"] == approved["max_permissions"]
    assert sub["budget_defaults"] == approved["budget_defaults"]
    assert sub["risk_level"] == approved["risk_level"]
    assert sub["workflow_ref"] == approved["workflow_ref"]
    # 与模板逐项 diff 为空
    assert apps.template_field_diff(sub, approved) == {}
    # 落盘可读
    stored = apps.show_app(sub["id"], owner, apps_dir, model=_model())
    assert stored == sub
    assert "market.subscribe" in _audit_actions(log)


def test_subscribe_cross_org_denied(tmp_path):
    owner, app, record, approved, apps_dir, market_dir, log = \
        _publish_and_approve(tmp_path)
    outsider = _actor("owner", "u-outsider", org="teamB", team="beta")
    with pytest.raises(apps.AppPermissionError) as ei:
        am.subscribe_template(outsider, record["id"], "beta", perm,
                              market_dir=market_dir, apps_dir=apps_dir,
                              model=_model(), log_file=log)
    assert ei.value.status_code == 403
    assert "market.subscribe_denied" in _audit_actions(log)


def test_subscribe_cross_team_only_admin(tmp_path):
    owner, app, record, approved, apps_dir, market_dir, log = \
        _publish_and_approve(tmp_path, template_ref="tpl-doc-organize",
                             name="文档整理应用")
    # 普通 member 跨团队订阅必拒
    member_actor = _actor("member", "u-member")
    with pytest.raises(apps.AppPermissionError) as ei:
        am.subscribe_template(member_actor, record["id"], "teamA", perm,
                              market_dir=market_dir, apps_dir=apps_dir,
                              model=_model(), log_file=log)
    assert "跨团队" in str(ei.value)
    # owner(admin) 可把模板实例化到同 org 的 teamA
    sub = am.subscribe_template(owner, record["id"], "teamA", perm,
                                market_dir=market_dir, apps_dir=apps_dir,
                                model=_model(), log_file=log)
    assert sub["team"] == "teamA"
    assert sub["org"] == "default"


# ---------- 评分 ----------

def test_rate_template_aggregates_and_audits(tmp_path):
    owner, app, record, approved, apps_dir, market_dir, log = \
        _publish_and_approve(tmp_path)
    r1 = am.rate_template(owner, record["id"], 5, market_dir=market_dir,
                          model=_model(), log_file=log)
    assert r1["count"] == 1 and r1["average"] == 5.0
    r2 = am.rate_template(_actor("lead", "u-lead"), record["id"], 3,
                          market_dir=market_dir, model=_model(), log_file=log)
    assert r2["count"] == 2 and r2["average"] == 4.0
    # 落盘保留评分
    listed = am.list_templates(owner, None, market_dir, model=_model())
    assert len(listed[0]["ratings"]) == 2
    assert _audit_actions(log).count("market.rate") == 2


@pytest.mark.parametrize("bad", [0, 6, "5.5", "abc", None, True])
def test_rate_invalid_score_rejected(tmp_path, bad):
    owner, app, record, approved, apps_dir, market_dir, log = \
        _publish_and_approve(tmp_path)
    with pytest.raises(apps.AppError):
        am.rate_template(owner, record["id"], bad, market_dir=market_dir,
                         model=_model(), log_file=log)


def test_rate_cross_org_denied(tmp_path):
    owner, app, record, approved, apps_dir, market_dir, log = \
        _publish_and_approve(tmp_path)
    outsider = _actor("owner", "u-outsider", org="teamB", team="beta")
    with pytest.raises(apps.AppPermissionError):
        am.rate_template(outsider, record["id"], 1, market_dir=market_dir,
                         model=_model(), log_file=log)
    assert "market.rate_denied" in _audit_actions(log)


# ---------- 跨 org 0 泄漏 ----------

def test_list_templates_cross_org_zero_leak(tmp_path):
    owner, app, record, approved, apps_dir, market_dir, log = \
        _publish_and_approve(tmp_path)
    # 同 org 同团队可见
    assert len(am.list_templates(owner, None, market_dir, model=_model())) == 1
    # 跨 org 0 泄漏
    outsider = _actor("owner", "u-outsider", org="teamB", team="beta")
    assert am.list_templates(outsider, None, market_dir,
                             model=_model()) == []
    assert am.list_templates(None, {"org": "teamB", "team": "beta"},
                             market_dir) == []
    # 同 org 其他团队普通成员不可见；admin 可跨团队
    other_team = _actor("member", "u-other", org="default", team="teamA")
    assert am.list_templates(other_team, None, market_dir,
                             model=_model()) == []
    admin_other = _actor("owner", "u-admin2", org="default", team="teamA")
    assert len(am.list_templates(admin_other, None, market_dir,
                                 model=_model())) == 1


def test_list_templates_status_filter(tmp_path):
    owner, app, apps_dir, log = _setup_app(tmp_path)
    market_dir = apps_dir / "market"
    record = am.publish_template(owner, app["id"], market_dir,
                                 apps_dir=apps_dir, permissions=perm,
                                 model=_model(), log_file=log)
    assert [r["id"] for r in am.list_templates(owner, None, market_dir,
                                               model=_model(),
                                               status="pending")] == [record["id"]]
    assert am.list_templates(owner, None, market_dir, model=_model(),
                             status="approved") == []


# ---------- 反证：放行未审批模板，测试必须红 ----------

def test_counterproof_allow_unapproved_subscribe_turns_red(tmp_path, monkeypatch):
    owner, app, apps_dir, log = _setup_app(tmp_path)
    market_dir = apps_dir / "market"
    record = am.publish_template(owner, app["id"], market_dir,
                                 apps_dir=apps_dir, permissions=perm,
                                 model=_model(), log_file=log)

    def _unapproved_subscribe_rejected() -> bool:
        try:
            am.subscribe_template(owner, record["id"], "default", perm,
                                  market_dir=market_dir, apps_dir=apps_dir,
                                  model=_model(), log_file=log)
        except apps.AppPermissionError:
            return True
        return False

    # 基线：未审批模板订阅必拒（绿）
    assert _unapproved_subscribe_rejected() is True

    # 反证：把「读取模板」换成已审批（等于拆掉未审批闸门）→ 断言应变红
    real_load = am._load_template

    def _bypass_load(directory, template_id):
        rec, path = real_load(directory, template_id)
        rec = dict(rec)
        rec["status"] = "approved"
        return rec, path

    monkeypatch.setattr(am, "_load_template", _bypass_load)
    with pytest.raises(AssertionError):
        assert _unapproved_subscribe_rejected() is True