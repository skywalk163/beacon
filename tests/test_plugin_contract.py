# -*- coding: utf-8 -*-
"""T-1101 · V13 预设计 A-4' 插件 SDK 契约测试。

覆盖卡面验收点：
- 合法 manifest 过 schema；
- 缺字段 / 非法版本 / 无权限声明 / 越权声明 全部拒绝；
- 契约不加载执行：模块无 load/execute 插件函数；
- 权限核验走 permissions.can 同源（无声明 / 越权声明必拒，审计由 can 写）。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from beacon import org as org_mod          # noqa: E402
from beacon import permissions as perms    # noqa: E402
from beacon import plugin_contract as pc   # noqa: E402


# --------------------------------------------------------------------------
# 测试夹具：用真实 permissions.can 作为注入的权限提供者
# --------------------------------------------------------------------------

class _RealPermissions:
    """薄封装，暴露与 check_plugin_permissions 匹配的 can() 签名。"""

    def __init__(self, model: dict, log_file):
        self.model = model
        self.log_file = log_file

    def can(self, actor, action, resource=None, *, model=None,
            log_file=None, audit=True, **kwargs):
        return perms.can(actor, action, resource,
                         model=model or self.model,
                         log_file=log_file or self.log_file,
                         audit=audit)


@pytest.fixture
def model():
    return org_mod.load_org_config()


@pytest.fixture
def log_file(tmp_path):
    return tmp_path / "beacon.log"


@pytest.fixture
def provider(model, log_file):
    return _RealPermissions(model, log_file)


@pytest.fixture
def manifest():
    return copy.deepcopy(pc.EXAMPLE_MANIFEST)


# --------------------------------------------------------------------------
# 1. schema 正反例
# --------------------------------------------------------------------------

def test_valid_manifest_passes(manifest):
    result = pc.validate_plugin_manifest(manifest)
    assert result["name"] == manifest["name"]
    assert result["version"] == "1.0.0"
    assert result["trust_level"] == "community"


def test_missing_required_field_rejected(manifest):
    for field in ("version", "inputs", "outputs", "required_permissions",
                  "budget_hint", "trust_level"):
        bad = copy.deepcopy(manifest)
        del bad[field]
        with pytest.raises(pc.ContractError):
            pc.validate_plugin_manifest(bad)


def test_illegal_version_rejected(manifest):
    for bad_version in ("v1", "1.0", "1.0.0.0", "abc", ""):
        bad = copy.deepcopy(manifest)
        bad["version"] = bad_version
        with pytest.raises(pc.ContractError):
            pc.validate_plugin_manifest(bad)


def test_no_permission_declaration_rejected(manifest):
    bad = copy.deepcopy(manifest)
    bad["required_permissions"] = []
    with pytest.raises(pc.ContractError):
        pc.validate_plugin_manifest(bad)
    bad["required_permissions"] = ""
    with pytest.raises(pc.ContractError):
        pc.validate_plugin_manifest(bad)


def test_over_privileged_declaration_rejected(manifest):
    # community 上界不含 spend/approve，越权声明必须拒绝
    for action in ("spend", "approve", "land"):
        bad = copy.deepcopy(manifest)
        bad["required_permissions"] = ["read", action]
        with pytest.raises(pc.ContractError):
            pc.validate_plugin_manifest(bad)


def test_illegal_permission_action_rejected(manifest):
    bad = copy.deepcopy(manifest)
    bad["required_permissions"] = ["read", "superuser"]
    with pytest.raises(pc.ContractError):
        pc.validate_plugin_manifest(bad)


def test_bad_budget_hint_rejected(manifest):
    bad = copy.deepcopy(manifest)
    bad["budget_hint"] = "1000"
    with pytest.raises(pc.ContractError):
        pc.validate_plugin_manifest(bad)
    bad = copy.deepcopy(manifest)
    bad["budget_hint"] = {"unit": "tokens"}
    with pytest.raises(pc.ContractError):
        pc.validate_plugin_manifest(bad)


def test_bad_io_names_rejected(manifest):
    bad = copy.deepcopy(manifest)
    bad["inputs"] = ["bad-name"]
    with pytest.raises(pc.ContractError):
        pc.validate_plugin_manifest(bad)


# --------------------------------------------------------------------------
# 2. 契约不加载执行
# --------------------------------------------------------------------------

def test_no_load_or_execute_function():
    forbidden = [n for n in dir(pc)
                 if n.startswith("load_") and n != "load_schema"
                 or n in ("execute", "run", "exec_plugin", "run_plugin")]
    assert forbidden == [], forbidden
    assert callable(pc.load_schema)
    assert callable(pc.validate_plugin_manifest)
    assert callable(pc.check_plugin_permissions)


# --------------------------------------------------------------------------
# 3. 权限核验：permissions.can 同源
# --------------------------------------------------------------------------

def test_check_permissions_allow(manifest, provider, model, log_file):
    # member 角色具备 add_goal/read，声明 read+add_goal 应允许
    result = pc.check_plugin_permissions(manifest, {"id": "u1", "position": "member"},
                                         provider, model=model, log_file=log_file)
    assert result["allow"] is True
    assert result["decision"] == "allow"
    assert result["denied_actions"] == []
    assert pc.is_allowed({"id": "u1", "position": "member"}, manifest,
                         provider, model=model, log_file=log_file) is True


def test_check_permissions_deny_when_actor_lacks_action(manifest, provider, model, log_file):
    # 把声明升级为 trusted 等级才允许的 spend，但 actor 是 member
    bad = copy.deepcopy(manifest)
    bad["trust_level"] = "trusted"
    bad["required_permissions"] = ["read", "spend"]
    result = pc.check_plugin_permissions(bad, {"id": "u1", "position": "member"},
                                         provider, model=model, log_file=log_file)
    assert result["allow"] is False
    assert result["denied_actions"] == ["spend"]
    denied = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
    assert "permission.denied" in denied  # 审计由 can() 写


def test_check_permissions_deny_no_declaration(manifest, provider, model, log_file):
    bad = copy.deepcopy(manifest)
    bad["required_permissions"] = []
    result = pc.check_plugin_permissions(bad, {"id": "u1", "position": "member"},
                                         provider, model=model, log_file=log_file)
    assert result["allow"] is False
    assert result["reason"].startswith("schema_invalid:")


def test_check_permissions_over_privilege_declaration(manifest, provider, model, log_file):
    bad = copy.deepcopy(manifest)
    bad["required_permissions"] = ["read", "approve"]  # community 越权
    result = pc.check_plugin_permissions(bad, {"id": "u1", "position": "member"},
                                         provider, model=model, log_file=log_file)
    assert result["allow"] is False
    assert result["reason"].startswith("schema_invalid:")


def test_decision_json_serializable(manifest, provider, model, log_file):
    result = pc.check_plugin_permissions(manifest, {"id": "u1", "position": "member"},
                                         provider, model=model, log_file=log_file)
    json.dumps(result)  # 不抛异常
