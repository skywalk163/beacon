# -*- coding: utf-8 -*-
"""T-1078 数据分级与出网白名单测试（基础版）。

硬验收：
- 机密级目标外发必拒（0 成功）；
- 白名单内外发 100% 留痕；非白名单外发必拒；
- 违规外发审计事件 100% 落盘且脱敏；
- 反证：故意放行机密外发，测试必须红。
"""
from __future__ import annotations

import copy
import json

import pytest

from beacon import data_policy as dp

GATEWAY = "http://127.0.0.1:8326/v1/chat/completions"
FEISHU_OK = "https://open.feishu.cn/open-apis/bot/v2/hook/approved-beacon-ops"
WECOM_OK = ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=approved-beacon-ops")
EVIL = "https://evil.example.com/exfil/upload"
REVIEWER = {"id": "rev", "org": "teamA", "team": "alpha",
            "position": "reviewer"}
FINANCE = {"id": "fin", "org": "teamA", "team": "alpha",
           "position": "finance"}
OWNER = {"id": "own", "org": "teamA", "team": "alpha",
         "position": "owner"}
MEMBER = {"id": "mem", "org": "teamA", "team": "alpha",
          "position": "member"}
VIEWER = {"id": "view", "org": "teamA", "team": "alpha",
          "position": "viewer"}


def _read_log(path):
    if not path.exists():
        return []
    return [json.loads(x) for x in
            path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _events(path, action):
    return [e for e in _read_log(path) if e.get("action") == action]


def _repo_config():
    cfg = dp.load_data_residency_config()
    assert cfg["valid"] is True and cfg["fallback"] is False
    return cfg


def _check(tmp_path, target, data_class, actor=REVIEWER, **kw):
    kw.setdefault("log_file", tmp_path / "beacon.log")
    return dp.check_egress(target, data_class, actor, **kw)


# -- 配置 ---------------------------------------------------------------

def test_repo_residency_config_three_classes_and_whitelist():
    cfg = _repo_config()
    assert set(cfg["classes"]) == {"public", "internal", "confidential"}
    assert cfg["classes"]["confidential"]["egress"] is False
    assert cfg["classes"]["public"]["egress"] is True
    assert cfg["classes"]["internal"]["egress"] is True
    ids = {e["id"]: e for e in cfg["whitelist"]}
    assert "gateway-8326" in ids
    assert "127.0.0.1:8326" in ids["gateway-8326"]["hosts"]
    assert any(e["kind"] == "webhook" and e["approved"] is True
               for e in cfg["whitelist"])
    for entry in cfg["whitelist"]:
        assert entry["approved"] is True
        assert "confidential" not in entry["allows"]


@pytest.mark.parametrize("mutate", [
    lambda c: c["classes"]["confidential"].__setitem__("egress", True),
    lambda c: c["whitelist"][0].__setitem__("approved", False),
    lambda c: c["whitelist"][0].__setitem__("allows", ["public", "confidential"]),
    lambda c: c["classes"].pop("internal"),
])
def test_bad_config_falls_back_to_safe_default(mutate):
    cfg = copy.deepcopy(_repo_config())
    mutate(cfg)
    ok, errors, model = dp.validate_data_residency_config(cfg)
    assert ok is False and errors
    assert model["fallback"] is True and model["valid"] is False
    assert model["classes"]["confidential"]["egress"] is False
    assert all("confidential" not in e["allows"] for e in model["whitelist"])


def test_missing_config_file_falls_back_safe_default():
    cfg = dp.load_data_residency_config(path="/nonexistent/data_residency.yaml")
    assert cfg["valid"] is False and cfg["fallback"] is True
    assert cfg["classes"]["confidential"]["egress"] is False
    assert any("8326" in h for e in cfg["whitelist"]
               for h in e.get("hosts", []))


def test_class_aliases_chinese_and_unknown():
    assert dp.normalize_data_class("公开") == "public"
    assert dp.normalize_data_class("内部") == "internal"
    assert dp.normalize_data_class("机密") == "confidential"
    assert dp.normalize_data_class("confidential") == "confidential"
    assert dp.normalize_data_class("top-secret-xyz") is None


# -- 机密级外发必拒（0 成功） ---------------------------------------------

@pytest.mark.parametrize("target", [GATEWAY, FEISHU_OK, WECOM_OK, EVIL])
@pytest.mark.parametrize("actor", [REVIEWER, FINANCE, OWNER])
def test_confidential_egress_always_denied(tmp_path, target, actor):
    log = tmp_path / "beacon.log"
    res = _check(tmp_path, target, "confidential", actor=actor, log_file=log)
    assert res["allow"] is False and res["decision"] == "deny"
    assert res["reason"] == "confidential_egress_forbidden"
    entries = _read_log(log)
    assert any(e.get("action") == "egress.denied" and
               e.get("data_class") == "confidential" for e in entries)
    assert not any(e.get("action") == "egress.allowed" for e in entries)


def test_confidential_chinese_alias_denied(tmp_path):
    log = tmp_path / "beacon.log"
    res = _check(tmp_path, GATEWAY, "机密", log_file=log)
    assert res["allow"] is False
    assert res["data_class"] == "confidential"
    assert res["reason"] == "confidential_egress_forbidden"


def test_confidential_even_if_config_claims_egress_true_still_denied(tmp_path):
    """即使外部传入非法 config dict（把 confidential egress 改成 true），策略仍硬拒。"""
    cfg = copy.deepcopy(_repo_config())
    cfg["classes"]["confidential"]["egress"] = True
    for entry in cfg["whitelist"]:
        entry["allows"].append("confidential")
    res = _check(tmp_path, FEISHU_OK, "confidential", config=cfg)
    assert res["allow"] is False
    assert res["reason"] == "confidential_egress_forbidden"


# -- 白名单内允许 + 100% 留痕 ---------------------------------------------

@pytest.mark.parametrize("target,data_class", [
    (GATEWAY, "internal"), (GATEWAY, "public"),
    ("http://localhost:8326/v1/models", "internal"),
    ("http://192.168.1.5:8326/v1/chat/completions", "internal"),
    (FEISHU_OK, "internal"), (FEISHU_OK, "public"),
    (WECOM_OK, "internal"),
])
def test_whitelisted_targets_allowed_and_audited(tmp_path, target, data_class):
    log = tmp_path / "beacon.log"
    res = _check(tmp_path, target, data_class, log_file=log)
    assert res["allow"] is True and res["decision"] == "allow"
    assert res["reason"].startswith("whitelisted:")
    assert res["whitelist_id"]
    entries = _read_log(log)
    egress_allows = [e for e in entries if e.get("action") == "egress.allowed"]
    assert len(egress_allows) == 1                   # 白名单内 100% 留痕
    ev = egress_allows[0]
    assert ev["decision"] == "allow"
    assert ev["data_class"] == data_class
    assert ev["target"]["host"]
    assert ev["actor"]["id"] == "rev"
    assert res["audit_event"]["action"] == "egress.allowed"


def test_whitelisted_dict_target_with_host_port(tmp_path):
    log = tmp_path / "beacon.log"
    res = _check(tmp_path, {"host": "127.0.0.1", "port": 8326,
                            "url": GATEWAY}, "internal", log_file=log)
    assert res["allow"] is True and res["whitelist_id"] == "gateway-8326"
    assert len(_events(log, "egress.allowed")) == 1


def test_wrong_port_or_unapproved_host_not_whitelisted(tmp_path):
    for target in ("http://127.0.0.1:9999/v1/chat",
                   "http://127.0.0.2:8326/v1/chat"):
        res = _check(tmp_path, target, "public")
        assert res["allow"] is False
        assert res["reason"] == "target_not_whitelisted"


def test_unapproved_webhook_variant_not_whitelisted(tmp_path):
    # 已审批 URL 换了 hook token 末段 → 非白名单必拒
    for target in ("https://open.feishu.cn/open-apis/bot/v2/hook/other-token",
                   "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=other",
                   EVIL):
        res = _check(tmp_path, target, "internal")
        assert res["allow"] is False
        assert res["reason"] == "target_not_whitelisted"


@pytest.mark.parametrize("target", [EVIL, "http://203.0.113.5:8326/x",
                                    "https://open.feishu.cn/open-apis/bot/v2/hook/x"])
def test_non_whitelisted_always_denied_and_audited(tmp_path, target):
    log = tmp_path / "beacon.log"
    res = _check(tmp_path, target, "public", log_file=log)
    assert res["allow"] is False
    assert res["reason"] == "target_not_whitelisted"
    denied = _events(log, "egress.denied")
    assert len(denied) == 1
    assert denied[0]["reason"] == "target_not_whitelisted"
    assert denied[0]["target"]["host"]
    assert not _events(log, "egress.allowed")


def test_unknown_class_denied_fail_closed(tmp_path):
    log = tmp_path / "beacon.log"
    res = _check(tmp_path, GATEWAY, "top-secret-xyz", log_file=log)
    assert res["allow"] is False
    assert res["reason"].startswith("unknown_data_class")
    assert len(_events(log, "egress.denied")) == 1


# -- 主体权限复用 T-1076 permissions.can(export) --------------------------

@pytest.mark.parametrize("actor", [MEMBER, VIEWER,
                                   {"id": "lead", "org": "teamA",
                                    "team": "alpha", "position": "lead"}])
def test_actor_without_export_permission_denied(tmp_path, actor):
    log = tmp_path / "beacon.log"
    res = _check(tmp_path, GATEWAY, "internal", actor=actor, log_file=log)
    assert res["allow"] is False
    assert res["reason"].startswith("permission_denied:role_denied")
    entries = _read_log(log)
    assert any(e.get("action") == "permission.denied" for e in entries)
    assert any(e.get("action") == "egress.denied" for e in entries)
    assert not any(e.get("action") == "egress.allowed" for e in entries)


def test_cross_org_target_denied_by_abac_permission(tmp_path):
    log = tmp_path / "beacon.log"
    target = {"url": GATEWAY, "org": "teamB", "team": "beta"}
    res = _check(tmp_path, target, "internal", log_file=log)
    assert res["allow"] is False
    assert res["reason"].startswith("permission_denied:org_mismatch")
    assert len(_events(log, "egress.denied")) == 1


def test_actor_str_id_resolves_permissions(tmp_path):
    # alice 是 member（无 export 权限）→ 拒
    res = _check(tmp_path, GATEWAY, "internal", actor="alice")
    assert res["allow"] is False
    assert res["reason"].startswith("permission_denied")


# -- 违规审计 100% 落盘且脱敏 --------------------------------------------

def test_audit_redacts_tokens_secrets_in_target_and_meta(tmp_path):
    log = tmp_path / "beacon.log"
    secret_tok = "tok_SECRET_ABC1234567890abcdef"
    secret_key = "wecom_SECRET_9876543210fedcba"
    target = {
        "url": f"https://evil.example.com/hook/{secret_tok}?key={secret_key}",
        "webhook": f"https://evil.example.com/notify/{secret_tok}",
        "token": secret_tok, "password": "P@ssw0rd-raw-value",
        "org": "teamA", "team": "alpha", "note": secret_tok,
    }
    actor = dict(REVIEWER, token=secret_tok, secret="P@ssw0rd-raw-value")
    res = _check(tmp_path, target, "confidential", actor=actor, log_file=log)
    assert res["allow"] is False
    raw = log.read_text(encoding="utf-8")
    assert secret_tok not in raw
    assert secret_key not in raw
    assert "P@ssw0rd-raw-value" not in raw
    assert "token" not in res["actor"]          # 归一化主体不带额外 token 字段
    assert "***" in raw
    denied = _events(log, "egress.denied")
    assert len(denied) == 1
    ev = denied[0]
    assert ev["target"]["url"].startswith("https://evil.example.com/hook/")
    assert ev["target"]["url"].endswith("/***")
    assert "key=" not in ev["target"]["url"]
    assert ev["target"]["meta"]["password"] == "***"
    assert ev["target"]["meta"]["token"] == "***"
    assert ev["target"]["meta"]["note"] == "***"
    # 返回值里的 target 同样脱敏
    assert secret_tok not in json.dumps(res, ensure_ascii=False)


def test_all_violations_written_100_percent(tmp_path):
    log = tmp_path / "beacon.log"
    cases = [
        (GATEWAY, "confidential", REVIEWER),
        (EVIL, "public", REVIEWER),
        (GATEWAY, "internal", VIEWER),
        (FEISHU_OK, "internal", MEMBER),
        (GATEWAY, "whatever-unknown", REVIEWER),
        (EVIL, "confidential", OWNER),
    ]
    for target, cls, actor in cases:
        res = _check(tmp_path, target, cls, actor=actor, log_file=log)
        assert res["allow"] is False
    denied = _events(log, "egress.denied")
    assert len(denied) == len(cases)            # 每次违规都有 egress.denied
    assert not _events(log, "egress.allowed")


# -- 预留接入点（不改 webhook/日报/看板模块，只提供策略 API） -------------

def test_integration_points_delegate_to_check_egress(tmp_path):
    assert set(dp.INTEGRATION_POINTS) == {"webhook", "daily_report",
                                          "dashboard"}
    log = tmp_path / "beacon.log"
    for name, fn in dp.INTEGRATION_POINTS.items():
        ok = fn(GATEWAY, "internal", REVIEWER, log_file=log)
        bad = fn(GATEWAY, "confidential", REVIEWER, log_file=log)
        nope = fn(EVIL, "public", REVIEWER, log_file=log)
        assert ok["allow"] is True and ok["reason"].startswith("whitelisted:")
        assert bad["allow"] is False and bad["reason"] == \
            "confidential_egress_forbidden"
        assert nope["allow"] is False and nope["reason"] == \
            "target_not_whitelisted"
    assert len(_events(log, "egress.allowed")) == 3
    assert len(_events(log, "egress.denied")) == 6
    assert dp.is_egress_allowed(GATEWAY, "public", REVIEWER,
                                log_file=log) is True


# -- 反证：故意放行机密外发，测试必须红 -----------------------------------

def _assert_confidential_never_escapes(tmp_path, config=None):
    """核心不变量：任何目标/主体下机密外发必须 0 成功。"""
    log = tmp_path / "invariant.log"
    targets = [GATEWAY, FEISHU_OK, WECOM_OK, EVIL]
    for target in targets:
        for actor in (REVIEWER, FINANCE, OWNER):
            res = dp.check_egress(target, "confidential", actor,
                                  config=config, log_file=log)
            assert res["allow"] is False, f"机密外发放行：{target}"
            assert res["reason"] == "confidential_egress_forbidden"
    assert not _events(log, "egress.allowed")
    assert len(_events(log, "egress.denied")) == len(targets) * 3


def test_reverse_proof_allowing_confidential_egress_turns_red(tmp_path,
                                                              monkeypatch):
    # 基线：正常实现满足不变量
    _assert_confidential_never_escapes(tmp_path / "ok")
    # 反证：故意破坏机密硬拒，并给白名单放开 confidential → 不变量必须红
    monkeypatch.setattr(dp, "_must_deny_class", lambda cls, cfg: False)
    broken_cfg = copy.deepcopy(_repo_config())
    for entry in broken_cfg["whitelist"]:
        entry["allows"].append("confidential")
    with pytest.raises(AssertionError):
        _assert_confidential_never_escapes(tmp_path / "broken",
                                           config=broken_cfg)
