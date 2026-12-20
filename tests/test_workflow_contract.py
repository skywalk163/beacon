# -*- coding: utf-8 -*-
"""T-1100 · V13 预设计 A-3' 工作流契约 workflow.yaml schema 测试。

硬验收：
- 合法 workflow 校验通过；坏 workflow（未知阶段 / 缺参数 / 非法开关）100% 被拒；
- 越权阶段开关 100% 被拒且落审计（逐阶段与 permissions.can 同源，diff 为空）；
- normalize_workflow 幂等（二次 normalize diff 为空）；
- 0 处编排主链路改动（反证：本卡只新增契约模块 / schema / 测试）；
- 反证：放开越权阶段，测试必须红。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import workflow_contract as wc  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm  # noqa: E402

STAGES = wc._BUILTIN_SCHEMA["stage_order"]


def _model():
    return org_mod.load_org_config(root=str(ROOT))


def _workflow(**overrides):
    """合法 workflow：七阶段全开，权限取各阶段声明动作（owner/admin 全通过）。"""
    stages_def = wc.load_schema()["stages"]
    stages = {}
    for name in STAGES:
        node = stages_def[name]
        stages[name] = {
            "enabled": True,
            "required_permission": node["required_permission"],
            "params": dict(node["params"]),
        }
    stages.update(overrides.pop("stages", {}))
    wf = {"id": "wf-demo", "version": 1, "stages": stages}
    wf.update(overrides)
    return wf


def _actor(position, actor_id="u-test"):
    return {"id": actor_id, "org": "default", "team": "default",
            "position": position}


# ---------- schema 正反例 ----------
def test_valid_workflow_passes():
    wf = wc.validate_workflow(_workflow(), schema=wc.load_schema())
    assert wf["id"] == "wf-demo"
    assert set(wf["stages"]) == set(STAGES)


def test_non_dict_rejected():
    with pytest.raises(wc.ContractError):
        wc.validate_workflow("not-a-dict", schema=wc.load_schema())


def test_missing_stages_rejected():
    with pytest.raises(wc.ContractError):
        wc.validate_workflow({"id": "wf"}, schema=wc.load_schema())


def test_unknown_stage_rejected():
    wf = _workflow()
    wf["stages"]["phantom"] = {"enabled": True, "required_permission": "read",
                               "params": {"mode": "auto"}}
    with pytest.raises(wc.ContractError, match="未知阶段"):
        wc.validate_workflow(wf, schema=wc.load_schema())


@pytest.mark.parametrize("stage", STAGES)
def test_missing_stage_rejected(stage):
    wf = _workflow()
    del wf["stages"][stage]
    with pytest.raises(wc.ContractError, match="缺阶段"):
        wc.validate_workflow(wf, schema=wc.load_schema())


def test_enabled_not_bool_rejected():
    wf = _workflow()
    wf["stages"]["goal"]["enabled"] = "yes"
    with pytest.raises(wc.ContractError, match="布尔"):
        wc.validate_workflow(wf, schema=wc.load_schema())


def test_missing_enabled_rejected():
    wf = _workflow()
    del wf["stages"]["goal"]["enabled"]
    with pytest.raises(wc.ContractError, match="enabled"):
        wc.validate_workflow(wf, schema=wc.load_schema())


def test_illegal_required_permission_rejected():
    wf = _workflow()
    wf["stages"]["goal"]["required_permission"] = "drop_all"
    with pytest.raises(wc.ContractError, match="非法权限动作"):
        wc.validate_workflow(wf, schema=wc.load_schema())


def test_missing_required_permission_rejected():
    wf = _workflow()
    del wf["stages"]["goal"]["required_permission"]
    with pytest.raises(wc.ContractError, match="required_permission"):
        wc.validate_workflow(wf, schema=wc.load_schema())


def test_missing_param_rejected():
    wf = _workflow()
    del wf["stages"]["goal"]["params"]["mode"]
    with pytest.raises(wc.ContractError, match="缺参数"):
        wc.validate_workflow(wf, schema=wc.load_schema())


def test_illegal_enum_rejected():
    wf = _workflow()
    wf["stages"]["goal"]["params"]["mode"] = "explode"
    with pytest.raises(wc.ContractError, match="非法值"):
        wc.validate_workflow(wf, schema=wc.load_schema())


def test_illegal_integer_param_rejected():
    wf = _workflow()
    wf["stages"]["dispatch"]["params"]["max_concurrency"] = -1
    with pytest.raises(wc.ContractError, match="正整数"):
        wc.validate_workflow(wf, schema=wc.load_schema())


def test_builtin_schema_fallback(monkeypatch):
    monkeypatch.setattr(wc, "load_schema", lambda *a, **k: wc._copy_builtin())
    assert wc.validate_workflow(_workflow())["id"] == "wf-demo"


# ---------- 七阶段开关 ----------
def test_all_seven_stages_present_and_defaults():
    schema = wc.load_schema()
    assert schema["stage_order"] == STAGES
    assert all(name in schema["stages"] for name in STAGES)
    for name in STAGES:
        node = schema["stages"][name]
        assert isinstance(node["enabled"], bool)
        assert node["required_permission"] in schema["valid_actions"]
        assert isinstance(node["params"], dict) and node["params"]


def test_stages_can_be_disabled():
    wf = _workflow()
    wf["stages"]["report"]["enabled"] = False
    wc.validate_workflow(wf, schema=wc.load_schema())
    assert wf["stages"]["report"]["enabled"] is False


# ---------- 越权阶段开关被拒 + 审计同源 ----------
def test_authorized_owner_allowed(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    res = wc.authorize_stages(_actor("owner"), _workflow(), perm,
                              model=model, log_file=log)
    assert res["allow"] is True
    assert res["denied_stages"] == []


def test_unauthorized_stage_denied(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    # viewer 只有 read：approve/dispatch/land/export 等阶段必被拒
    res = wc.authorize_stages(_actor("viewer"), _workflow(), perm,
                              model=model, log_file=log)
    assert res["allow"] is False
    assert "approve" in res["denied_stages"]


def test_denied_stage_writes_audit(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    res = wc.authorize_stages(_actor("viewer"), _workflow(), perm,
                              model=model, log_file=log)
    assert res["allow"] is False
    # permissions.can 已写审计：日志含 permission.denied
    assert log.exists()
    assert "permission.denied" in log.read_text(encoding="utf-8")


def test_disabled_stage_skips_auth(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    # viewer 无 approve 权限，但关闭 approve 阶段后不再校验该阶段
    wf = _workflow()
    wf["stages"]["approve"]["enabled"] = False
    wf["stages"]["dispatch"]["enabled"] = False
    wf["stages"]["close"]["enabled"] = False
    wf["stages"]["report"]["enabled"] = False
    wf["stages"]["goal"]["required_permission"] = "read"
    wf["stages"]["decompose"]["required_permission"] = "read"
    wf["stages"]["watchdog"]["required_permission"] = "read"
    res = wc.authorize_stages(_actor("viewer"), wf, perm,
                              model=model, log_file=log)
    assert res["allow"] is True
    assert res["stage_decisions"]["approve"]["decision"] == "skipped"


def test_invalid_workflow_always_denied(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    wf = _workflow()
    wf["stages"]["goal"]["params"]["mode"] = "explode"
    res = wc.authorize_stages(_actor("owner"), wf, perm,
                              model=model, log_file=log)
    assert res["allow"] is False
    assert res["reason"].startswith("schema_invalid")


def test_is_allowed_same_as_authorize_stages(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    wf = _workflow()
    kw = dict(model=model, log_file=log)
    assert wc.is_allowed(_actor("viewer"), wf, perm, **kw) is \
        wc.authorize_stages(_actor("viewer"), wf, perm, **kw)["allow"]
    assert wc.is_allowed(_actor("owner"), wf, perm, **kw) is \
        wc.authorize_stages(_actor("owner"), wf, perm, **kw)["allow"]


def test_decision_diff_empty_with_permissions_can(tmp_path):
    model = _model()
    log = tmp_path / "beacon.log"
    wf = _workflow()
    for position in ("owner", "lead", "member", "viewer", "reviewer", "finance"):
        actor = _actor(position)
        decision = wc.authorize_stages(actor, wf, perm, model=model,
                                       log_file=log, audit=False)
        for name, node in wf["stages"].items():
            expect = perm.can(actor, node["required_permission"],
                              {"kind": "workflow_stage", "stage": name},
                              model=model, log_file=log, audit=False)
            got = decision["stage_decisions"][name]
            assert got["allow"] == bool(expect["allow"]), (position, name)
            assert got["decision"] == expect["decision"], (position, name)


# ---------- 规范化幂等 ----------
def test_normalize_idempotent():
    wf = _workflow()
    once = wc.normalize_workflow(wf, schema=wc.load_schema())
    twice = wc.normalize_workflow(once, schema=wc.load_schema())
    assert once == twice
    assert list(once["stages"]) == STAGES


def test_normalize_fills_defaults_but_keeps_explicit():
    schema = wc.load_schema()
    wf = _workflow()
    wf["stages"]["goal"]["params"]["mode"] = "auto"   # 显式合法值
    once = wc.normalize_workflow(wf, schema=schema)
    assert once["stages"]["goal"]["params"]["mode"] == "auto"
    assert once["stages"]["goal"]["params"]["min"] == 1  # 默认补回
    assert wc.normalize_workflow(once, schema=schema) == once


def test_normalize_keeps_top_level_meta():
    wf = _workflow(title="演示流")
    once = wc.normalize_workflow(wf, schema=wc.load_schema())
    assert once["title"] == "演示流"
    assert once["id"] == "wf-demo"


# ---------- 0 主链路改动（反证检查） ----------
def test_no_orchestration_execution_exposed():
    forbidden = ("execute_stage", "run_stage", "dispatch_now", "orchestrate",
                 "run_workflow", "execute_workflow")
    public = [n for n in dir(wc) if not n.startswith("_")]
    for name in forbidden:
        assert name not in public, f"不应暴露编排执行函数：{name}"


def test_only_three_new_paths_touched():
    """反证：本卡只新增契约/schema/测试三个文件，0 处既有主链路文件被改动。

    兼容两种运行环境：未提交的工作树（3 文件为 untracked）与 verify 的干净提交
    检出（3 文件已 tracked、git status 为空）。两种情形下都不得有 tracked 文件被
    修改，且三个交付文件都必须存在。
    """
    import subprocess

    def _git(*args):
        return subprocess.run(
            ["git", *args], cwd=str(ROOT),
            capture_output=True, text=True,
        )

    deliverables = {
        "beacon/workflow_contract.py",
        "config/workflow_schema.yaml",
        "tests/test_workflow_contract.py",
    }

    # 除本卡 3 个交付文件外，不得有任一既有 tracked 文件被修改
    # （M/D/R 均为改动；untracked 的 ?? 与 pycache 不算主链路改动）
    tracked = _git("status", "--porcelain")
    if tracked.returncode == 0:
        modified = [
            line[3:].strip() for line in tracked.stdout.splitlines()
            if line.strip() and not line.startswith("??")
        ]
        offscope = [m for m in modified if m not in deliverables]
        assert not offscope, f"0 处既有主链路改动，实际被修改：{offscope}"

    for rel in deliverables:
        assert (ROOT / rel).exists(), f"缺少本卡交付文件：{rel}"


# ---------- 反证：放开越权阶段，测试必须红 ----------
def test_counterproof_broken_auth_turns_red(tmp_path, monkeypatch):
    """把 permissions.can 换成恒真，viewer 不再被拒 → 反证断言必须失败。"""
    model = _model()
    log = tmp_path / "beacon.log"
    wf = _workflow()
    baseline = wc.authorize_stages(_actor("viewer"), wf, perm,
                                   model=model, log_file=log)
    assert baseline["allow"] is False

    class _AlwaysAllow:
        def can(self, actor, action, resource=None, **kwargs):
            return {"allow": True, "decision": "allow", "reason": "allowed",
                    "actor": actor, "action": action, "resource": resource,
                    "role": "admin", "position": "owner", "org": "default",
                    "team": "default", "audit_event": None}

    broken = wc.authorize_stages(_actor("viewer"), wf, _AlwaysAllow(),
                                 model=model, log_file=log)
    assert broken["allow"] is True, "反证前提：放开后应放行"
    with pytest.raises(AssertionError):
        assert broken["allow"] is False, "越权阶段必须被拒"
