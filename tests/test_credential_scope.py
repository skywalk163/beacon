# -*- coding: utf-8 -*-
"""T-1080 最小权限凭据改造（role-scoped）测试。

硬验收：
- 岗位切换后多余凭据解析必失败（deny），允许岗位解析成功；
- 所有输出路径（resolve/require/mask_report/load_into_environ/CLI --status）
  0 次值泄漏，长度是唯一可披露度量；
- 旧调用（无 actor）行为与 V10 逐字段一致，记录 deprecation 审计；
- 反证：故意让 viewer 解析到 lightmem_token，测试必须红。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import credential as cred  # noqa: E402
from beacon import org as org_mod  # noqa: E402

SECRET_LIGHTMEM = "lm-s3cret-scope-token-1111"
SECRET_HARNESS = "hs-s3cret-scope-token-2222"


class FakeBackend:
    def __init__(self, name, values=None, available=True):
        self.name = name
        self.values = dict(values or {})
        self._available = available

    def available(self):
        return self._available

    def get(self, spec):
        return self.values.get(spec.env, "")


def _backends():
    return [
        FakeBackend(cred.SOURCE_ENV, {}),
        FakeBackend(cred.SOURCE_CREDENTIAL_MANAGER,
                    {"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM,
                     "BEACON_HARNESS_TOKEN": SECRET_HARNESS}),
        FakeBackend(cred.SOURCE_USER_ENV, {}, available=False),
    ]


def _actor(position, role_extra=""):
    d = {"id": f"u-{position}", "org": "teamA", "team": "alpha",
         "position": position}
    if role_extra:
        d["role"] = role_extra
    return d


def _read_audit(path):
    if not Path(path).exists():
        return []
    return [json.loads(line) for line in
            Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


# -- 1. 作用域配置 ---------------------------------------------------------

def test_scope_config_file_parses_expected_roles():
    scope = cred.load_credential_scope()
    assert set(scope["lightmem_token"]["roles"]) >= {
        "operator", "reviewer", "finance"}
    assert scope["harness_token"]["roles"] == ["operator"]
    assert "viewer" not in scope["lightmem_token"]["roles"]
    assert "viewer" not in scope["harness_token"]["roles"]


def test_scope_config_invalid_falls_back_builtin(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\nscopes: {}\n", encoding="utf-8")
    scope = cred.load_credential_scope(bad)
    assert "viewer" not in scope["lightmem_token"]["roles"]


# -- 2. 岗位解析正反例 -----------------------------------------------------

def test_operator_resolves_both_credentials(tmp_path):
    log_file = tmp_path / "beacon.log"
    b = _backends()
    assert cred.resolve("lightmem_token", backends=b, actor=_actor("lead"),
                        log_file=log_file) == SECRET_LIGHTMEM
    assert cred.resolve("harness_token", backends=b, actor=_actor("lead"),
                        log_file=log_file) == SECRET_HARNESS


@pytest.mark.parametrize("position,allowed_lightmem,allowed_harness", [
    ("lead", True, True),
    ("reviewer", True, False),
    ("finance", True, False),
    ("viewer", False, False),
    ("member", False, False),
    ("owner", False, False),        # admin 不在作用域（最小权限）
])
def test_position_scope_matrix(tmp_path, position, allowed_lightmem,
                               allowed_harness):
    log_file = tmp_path / "beacon.log"
    b = _backends()
    for name, secret, allowed in (
            ("lightmem_token", SECRET_LIGHTMEM, allowed_lightmem),
            ("harness_token", SECRET_HARNESS, allowed_harness)):
        if allowed:
            assert cred.resolve(name, backends=b, actor=_actor(position),
                                log_file=log_file) == secret
        else:
            with pytest.raises(cred.CredentialDenied) as exc:
                cred.resolve(name, backends=b, actor=_actor(position),
                             log_file=log_file)
            msg = str(exc.value)
            assert name in msg and position in msg
            assert secret not in msg
    entries = _read_audit(log_file)
    denied_count = (0 if allowed_lightmem else 1) + \
        (0 if allowed_harness else 1)
    assert sum(1 for e in entries if e.get("action") == "credential.denied") \
        == denied_count


def test_position_switch_narrows_credentials(tmp_path):
    log_file = tmp_path / "beacon.log"
    b = _backends()
    # operator(lead) 可解析 harness_token；切到 reviewer 后同一凭据必失败
    assert cred.resolve("harness_token", backends=b, actor=_actor("lead"),
                        log_file=log_file) == SECRET_HARNESS
    with pytest.raises(cred.CredentialDenied):
        cred.resolve("harness_token", backends=b, actor=_actor("reviewer"),
                     log_file=log_file)


def test_member_id_actor_resolves_from_org_config(tmp_path):
    log_file = tmp_path / "beacon.log"
    # alice 在 org.yaml 中为 member 角色 → 全部凭据不可解析
    with pytest.raises(cred.CredentialDenied) as exc:
        cred.resolve("lightmem_token", backends=_backends(), actor="alice",
                     log_file=log_file)
    assert "member" in str(exc.value)


def test_require_with_actor_rejects_any_out_of_scope(tmp_path):
    log_file = tmp_path / "beacon.log"
    b = _backends()
    values = cred.require(["lightmem_token", "harness_token"], backends=b,
                          actor=_actor("lead"), log_file=log_file)
    assert values == {"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM,
                      "BEACON_HARNESS_TOKEN": SECRET_HARNESS}
    with pytest.raises(cred.CredentialDenied) as exc:
        cred.require(["lightmem_token", "harness_token"], backends=b,
                     actor=_actor("reviewer"), log_file=log_file)
    assert SECRET_HARNESS not in str(exc.value)
    assert SECRET_LIGHTMEM not in str(exc.value)
    # 仅 lightmem_token 时 reviewer 允许
    values = cred.require(["lightmem_token"], backends=b,
                          actor=_actor("reviewer"), log_file=log_file)
    assert values == {"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM}


# -- 3. 脱敏：0 次值泄漏 ---------------------------------------------------

def test_mask_report_with_actor_masks_denied_and_never_leaks(tmp_path):
    log_file = tmp_path / "beacon.log"
    b = _backends()
    allowed = cred.mask_report(backends=b, actor=_actor("lead"),
                               log_file=log_file)
    assert allowed["BEACON_LIGHTMEM_TOKEN"]["present"] is True
    assert allowed["BEACON_LIGHTMEM_TOKEN"]["length"] == len(SECRET_LIGHTMEM)
    assert allowed["BEACON_LIGHTMEM_TOKEN"]["allowed"] is True
    denied = cred.mask_report(backends=b, actor=_actor("viewer"),
                              log_file=log_file)
    for key in ("BEACON_LIGHTMEM_TOKEN", "BEACON_HARNESS_TOKEN"):
        item = denied[key]
        assert item["allowed"] is False
        assert item["present"] is False and item["length"] == 0
        assert item["source"] == ""
        assert "reason" in item
    dumped = json.dumps({"allowed": allowed, "denied": denied},
                        ensure_ascii=False)
    assert SECRET_LIGHTMEM not in dumped and SECRET_HARNESS not in dumped
    raw_log = log_file.read_text(encoding="utf-8")
    assert SECRET_LIGHTMEM not in raw_log and SECRET_HARNESS not in raw_log


def test_load_into_environ_narrows_by_actor(tmp_path):
    log_file = tmp_path / "beacon.log"
    env = {}
    loaded = cred.load_into_environ(environ=env, backends=_backends(),
                                    actor=_actor("lead"), log_file=log_file)
    assert loaded == ["BEACON_LIGHTMEM_TOKEN", "BEACON_HARNESS_TOKEN"]
    assert env["BEACON_HARNESS_TOKEN"] == SECRET_HARNESS

    env2 = {}
    loaded2 = cred.load_into_environ(environ=env2, backends=_backends(),
                                     actor=_actor("reviewer"),
                                     log_file=log_file)
    assert loaded2 == ["BEACON_LIGHTMEM_TOKEN"]
    assert "BEACON_HARNESS_TOKEN" not in env2

    env3 = {}
    assert cred.load_into_environ(environ=env3, backends=_backends(),
                                  actor=_actor("viewer"),
                                  log_file=log_file) == []
    assert env3 == {}
    assert any(e.get("action") == "credential.denied"
               for e in _read_audit(log_file))


def test_cli_status_with_actor_is_masked_and_zero_leak(tmp_path, monkeypatch,
                                                       capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cred, "default_backends",
                        lambda environ=None: _backends())
    actor = json.dumps(_actor("lead"))
    rc = cred.main(["--status", "--json", "--actor", actor])
    assert rc == 0
    out = capsys.readouterr().out
    assert SECRET_LIGHTMEM not in out and SECRET_HARNESS not in out
    data = json.loads(out)
    assert data["BEACON_LIGHTMEM_TOKEN"]["present"] is True

    # viewer：全部 DENY，--require 退出码 1，输出仍无值
    rc = cred.main(["--require", "--json", "--actor",
                    json.dumps(_actor("viewer"))])
    assert rc == 1
    out = capsys.readouterr().out
    assert SECRET_LIGHTMEM not in out and SECRET_HARNESS not in out
    data = json.loads(out)
    assert data["BEACON_HARNESS_TOKEN"]["allowed"] is False

    rc = cred.main(["--require", "--json", "--actor", actor])
    assert rc == 0
    capsys.readouterr()


def test_cli_status_human_denied_never_leaks(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cred, "default_backends",
                        lambda environ=None: _backends())
    rc = cred.main(["--status", "--actor", json.dumps(_actor("viewer"))])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[DENY]" in out
    assert SECRET_LIGHTMEM not in out and SECRET_HARNESS not in out


# -- 4. 旧调用（无 actor）V10 兼容 + deprecation 审计 ----------------------

def test_legacy_calls_without_actor_keep_v10_fields(tmp_path):
    log_file = tmp_path / "beacon.log"
    b = _backends()
    assert cred.resolve("lightmem_token", backends=b,
                        log_file=log_file) == SECRET_LIGHTMEM
    assert cred.require(backends=b, log_file=log_file) == {
        "BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM,
        "BEACON_HARNESS_TOKEN": SECRET_HARNESS,
    }
    report = cred.mask_report(backends=b, log_file=log_file)
    for item in report.values():
        assert set(item.keys()) == {"present", "source", "source_label",
                                    "length", "target", "label", "backends"}
    env = {}
    loaded = cred.load_into_environ(environ=env, backends=b,
                                    log_file=log_file)
    assert loaded == ["BEACON_LIGHTMEM_TOKEN", "BEACON_HARNESS_TOKEN"]
    # deprecation 审计落盘且不含任何值
    entries = _read_audit(log_file)
    dep = [e for e in entries if e.get("action") == "credential.deprecated"]
    assert len(dep) >= 4
    raw = log_file.read_text(encoding="utf-8")
    assert SECRET_LIGHTMEM not in raw and SECRET_HARNESS not in raw


# -- 5. 反证：故意让 viewer 解析到 lightmem_token，测试必须红 -----------------

def _scope_violations(scope_model):
    """独立检查器：viewer 不允许解析任何凭据；viewer 命中即违规。"""
    bad = []
    b = _backends()
    for name in ("lightmem_token", "harness_token"):
        allowed, _reason, _norm = cred.scope_allows(
            name, _actor("viewer"), scope=scope_model)
        if allowed:
            bad.append(name)
    return bad


def test_reverse_proof_viewer_scope_violation_turns_red(tmp_path):
    scope = cred.load_credential_scope()
    assert _scope_violations(scope) == []          # 基线全绿
    opened = copy.deepcopy(scope)
    opened["lightmem_token"]["roles"].append("viewer")
    opened["lightmem_token"]["positions"].append("viewer")
    assert _scope_violations(opened) == ["lightmem_token"]