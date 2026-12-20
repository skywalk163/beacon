# -*- coding: utf-8 -*-
"""T-1098 · V14/S-5 合规驾驶舱数据聚合层测试。

硬验收：
- 六维全部来自真实产物（配置/日志/账本/链/告警/熔断状态），逐字段可核对（diff 为空）；
- 缺测字段为 null 不当 0；
- 快照带 actor scope 且跨 org 数据被过滤（0 泄漏）；
- 反证：mock 掉任一维数据源，聚合测试必须红。
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import alert as alert_mod  # noqa: E402
from beacon import approval_chain as chain_mod  # noqa: E402
from beacon import budget as budget_mod  # noqa: E402
from beacon import circuit_breaker as cb_mod  # noqa: E402
from beacon import compliance as comp  # noqa: E402
from beacon import ledger as ledger_mod  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm_mod  # noqa: E402

NOW = datetime(2026, 12, 19, 2, 0, tzinfo=timezone.utc)
ALICE = {"id": "alice", "org": "teamA", "team": "alpha",
         "position": "member", "role": "member"}
BOB = {"id": "bob", "org": "teamB", "team": "beta",
       "position": "member", "role": "member"}


def _seed_real_root(tmp_path: Path) -> dict:
    """在临时根目录合成真实产物（全部经真实模块写入）。"""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for name in ("org.yaml", "data_residency.yaml", "budget.yaml"):
        shutil.copyfile(ROOT / "config" / name, cfg_dir / name)

    # 1) 成本：预算影子日志（真实 meter_usage 写入）
    shadow_path = tmp_path / "reports" / "budget_shadow.jsonl"
    shadow_path.parent.mkdir(parents=True, exist_ok=True)
    budget_mod.meter_usage(
        tokens=120000, goal="G-1", team="alpha", agent="beacon",
        config_path=cfg_dir / "budget.yaml", shadow_log=shadow_path,
        alerts_path=tmp_path / "alerts.jsonl",
        log_file=tmp_path / "beacon.log",
        now=datetime(2026, 12, 19, 1, 0, tzinfo=timezone.utc))
    # 跨 org 影子条目
    with shadow_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "ts": "2026-12-19T01:05:00Z", "kind": "budget_meter",
            "goal": "G-X", "team": "beta", "agent": "other-agent",
            "org": "teamB", "tokens_delta": 999999,
            "over_limit": True, "warning_dimensions": [],
        }, ensure_ascii=False) + "\n")

    # 2) 成本：账本（真实 record_usage + 跨 org 条目）
    ledger_path = tmp_path / "ledger.jsonl"
    ledger_mod.record_usage(
        ledger_path, "T-1", {"input_tokens": 1000, "output_tokens": 500},
        agent="doubao-mac", team="alpha", goal_id="G-1",
        ts="2026-12-19T01:00:00+08:00")
    ledger_mod.append_entry(ledger_path, {
        "kind": "card_usage", "card_id": "T-X",
        "input_tokens": 7777, "output_tokens": 0,
        "agent": "other", "team": "beta", "org": "teamB",
        "ts": "2026-12-19T01:05:00+08:00",
    })

    # 3) 审批链（真实 approval_chain.append_decision）
    chain_path = tmp_path / "reports" / "approval_chain.jsonl"
    chain_mod.append_decision({
        "actor": "alice", "role": "member", "position": "member",
        "org": "teamA", "team": "alpha", "action": "approve",
        "resource": "draft-1", "decision": "approved", "reason": "ok",
        "target_snapshot": {"draft": "draft-1"}, "ts": "2026-12-19T01:00:00Z",
    }, chain_path)
    chain_mod.append_decision({
        "actor": "alice", "role": "member", "position": "member",
        "org": "teamA", "team": "alpha", "action": "approve",
        "resource": "draft-2", "decision": "rejected", "reason": "no",
        "target_snapshot": {"draft": "draft-2"}, "ts": "2026-12-19T01:01:00Z",
    }, chain_path)
    chain_mod.append_decision({
        "actor": "mallory", "role": "member", "position": "member",
        "org": "teamB", "team": "beta", "action": "approve",
        "resource": "CROSS-ORG-SECRET-RESOURCE", "decision": "approved",
        "reason": "cross", "target_snapshot": {},
        "ts": "2026-12-19T01:02:00Z",
    }, chain_path)

    # 4) 告警（真实 send_alert）
    alerts_path = tmp_path / "alerts.jsonl"
    r1 = alert_mod.send_alert(
        "warning", "T-1 warn", "in-scope alert",
        details={"org": "teamA", "team": "alpha", "goal": "G-1"},
        alerts_path=alerts_path, log_file=tmp_path / "beacon.log",
        idempotency_key="k1", dedup_window_minutes=0,
        now=datetime(2026, 12, 19, 1, 10, tzinfo=timezone.utc))
    alert_mod.send_alert(
        "error", "T-X err", "cross alert CROSS-ORG-SECRET-ALERT",
        details={"org": "teamB", "team": "beta",
                 "note": "CROSS-ORG-SECRET-ALERT"},
        alerts_path=alerts_path, log_file=tmp_path / "beacon.log",
        idempotency_key="k2", dedup_window_minutes=0,
        now=datetime(2026, 12, 19, 1, 11, tzinfo=timezone.utc))

    # 5) 熔断状态（真实 CircuitBreaker）
    breaker = cb_mod.CircuitBreaker(
        state_path=tmp_path / "state" / "circuit_breaker.json",
        log_file=tmp_path / "beacon.log")
    breaker.record_failure("boom-1",
                           now=datetime(2026, 12, 19, 1, 20,
                                        tzinfo=timezone.utc))
    breaker.record_failure("boom-2",
                           now=datetime(2026, 12, 19, 1, 21,
                                        tzinfo=timezone.utc))

    model = org_mod.load_org_config(path=cfg_dir / "org.yaml", force=True)
    return {"model": model, "first_alert_ts": r1["alert"]["ts"]}


# ---------- 六维聚合，逐字段可核对（diff 为空） ----------

def test_collect_six_dimensions_exact(tmp_path):
    seeded = _seed_real_root(tmp_path)
    model = seeded["model"]
    snapshot = comp.collect_compliance(tmp_path, ALICE, now=NOW)

    assert snapshot["generated_at"] == "2026-12-19T02:00:00Z"
    assert snapshot["actor"] == ALICE
    assert snapshot["scope"] == {"org": "teamA", "team": "alpha"}
    dims = snapshot["dimensions"]
    assert set(dims) == {"data_residency", "permission_matrix", "cost",
                         "approval_chain", "alerts", "circuit_breaker"}

    # 1) 数据边界：真实 config 摘要
    expected_dr = {
        "available": True, "valid": True, "version": 1,
        "classes": {
            "public": {"level": 0, "egress": True},
            "internal": {"level": 1, "egress": True},
            "confidential": {"level": 2, "egress": False},
        },
        "whitelist_count": 3,
        "whitelist": [
            {"id": "gateway-8326", "kind": "internal_gateway",
             "approved": True, "allows": ["public", "internal"]},
            {"id": "webhook-feishu-approved", "kind": "webhook",
             "approved": True, "allows": ["public", "internal"]},
            {"id": "webhook-wecom-approved", "kind": "webhook",
             "approved": True, "allows": ["public", "internal"]},
        ],
        "source": "config/data_residency.yaml",
    }
    assert dims["data_residency"] == expected_dr

    # 2) 权限矩阵：与 permissions.matrix() 同源
    expected_pm = {
        "available": True, "valid": True,
        "matrix": perm_mod.matrix(model),
        "source": "config/org.yaml",
    }
    assert dims["permission_matrix"] == expected_pm

    # 3) 成本水位：影子日志 + 账本（仅 alice scope：teamA/alpha）
    expected_cost = {
        "available": True,
        "shadow_log": {"available": True, "entries": 1,
                       "tokens_total": 120000, "over_limit_count": 0,
                       "warning_count": 0},
        "ledger": {"available": True, "corrupted": False, "entries": 1,
                   "usage_entries": 1, "tokens_total": 1500},
        "budget_config": {"available": True, "valid": True,
                          "enforce": False, "alert_threshold": 0.8},
    }
    assert dims["cost"] == expected_cost

    # 4) 审批链：verify_chain 摘要 + scope 过滤计数
    expected_chain = {
        "available": True, "ok": True, "broken_at": None, "reason": "",
        "count": 3, "scoped_count": 2,
        "source": "reports/approval_chain.jsonl",
    }
    assert dims["approval_chain"] == expected_chain

    # 5) 告警：scope 内计数与分级
    expected_alerts = {
        "available": True, "count": 1, "by_level": {"warning": 1},
        "latest_ts": seeded["first_alert_ts"],
        "source": "alerts.jsonl",
    }
    assert dims["alerts"] == expected_alerts

    # 6) 熔断：state/circuit_breaker.json 状态
    expected_cb = {
        "available": True, "corrupted": False, "open": False,
        "auto_mode": True, "consecutive_failures": 2, "failures_total": 2,
        "alerts": 0, "tripped_at": None, "trip_reason": None,
        "recovered_at": None, "recovered_by": None,
        "source": "state/circuit_breaker.json",
    }
    assert dims["circuit_breaker"] == expected_cb

    # 快照落盘且与返回一致
    out = tmp_path / "reports" / "compliance_snapshot.json"
    assert out.is_file()
    disk = json.loads(out.read_text(encoding="utf-8"))
    assert disk == snapshot


def test_broken_chain_reflected_in_snapshot(tmp_path):
    _seed_real_root(tmp_path)
    chain_path = tmp_path / "reports" / "approval_chain.jsonl"
    lines = chain_path.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    rec["decision"] = "tampered"
    lines[0] = json.dumps(rec, ensure_ascii=False)
    chain_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    snapshot = comp.collect_compliance(tmp_path, ALICE, now=NOW)
    chain = snapshot["dimensions"]["approval_chain"]
    assert chain["ok"] is False
    assert chain["broken_at"] == 0
    assert chain["reason"] == "hash_mismatch"


# ---------- 缺测字段为 null 不当 0 ----------

def test_missing_sources_yield_null_not_zero(tmp_path):
    snapshot = comp.collect_compliance(tmp_path, ALICE, now=NOW)
    dims = snapshot["dimensions"]

    assert dims["data_residency"]["available"] is False
    assert dims["data_residency"]["classes"] is None
    assert dims["data_residency"]["whitelist_count"] is None

    assert dims["permission_matrix"]["available"] is False
    assert dims["permission_matrix"]["matrix"] is None

    cost = dims["cost"]
    assert cost["available"] is False
    assert cost["shadow_log"]["entries"] is None
    assert cost["shadow_log"]["tokens_total"] is None
    assert cost["ledger"]["entries"] is None
    assert cost["ledger"]["tokens_total"] is None
    assert cost["budget_config"]["enforce"] is None

    chain = dims["approval_chain"]
    assert chain["available"] is False
    assert chain["ok"] is None and chain["count"] is None
    assert chain["scoped_count"] is None

    alerts = dims["alerts"]
    assert alerts["available"] is False
    assert alerts["count"] is None and alerts["by_level"] is None

    cb = dims["circuit_breaker"]
    assert cb["available"] is False
    assert cb["open"] is None and cb["consecutive_failures"] is None

    # 全快照中无「缺失当 0」的值
    for dim in dims.values():
        for key, value in dim.items():
            if key.endswith("count") or key in ("entries", "usage_entries",
                                                 "tokens_total",
                                                 "consecutive_failures"):
                assert value is None or value == 0
    # 明确检查缺测时不为 0
    assert cost["shadow_log"]["entries"] is not 0
    assert alerts["count"] is not 0
    assert chain["count"] is not 0


def test_existing_but_empty_alert_file_is_zero(tmp_path):
    (tmp_path / "alerts.jsonl").write_text("", encoding="utf-8")
    snap = comp.collect_compliance(tmp_path, ALICE, now=NOW)
    alerts = snap["dimensions"]["alerts"]
    assert alerts["available"] is True
    assert alerts["count"] == 0
    assert alerts["by_level"] == {}


# ---------- scope 过滤 + 0 泄漏 ----------

def test_scope_filtering_zero_cross_org_leak(tmp_path):
    _seed_real_root(tmp_path)
    alice_snap = comp.collect_compliance(tmp_path, ALICE, now=NOW)
    alice_text = (tmp_path / "reports" / "compliance_snapshot.json").read_text(
        encoding="utf-8")

    # alice 只看得到 teamA/alpha，跨 org 标识全部被过滤
    for marker in ("CROSS-ORG-SECRET", "mallory", "other-agent", "T-X"):
        assert marker not in alice_text
    assert alice_snap["dimensions"]["cost"]["shadow_log"]["entries"] == 1
    assert alice_snap["dimensions"]["cost"]["ledger"]["entries"] == 1
    assert alice_snap["dimensions"]["approval_chain"]["scoped_count"] == 2
    assert alice_snap["dimensions"]["alerts"]["count"] == 1

    # bob（teamB/beta）只看到自己的跨 org 数据，看不到 alice 的
    bob_snap = comp.collect_compliance(tmp_path, BOB, now=NOW)
    bob_text = (tmp_path / "reports" / "compliance_snapshot.json").read_text(
        encoding="utf-8")
    for marker in ("doubao-mac", "draft-1", "G-1", "CROSS-ORG-SECRET"):
        assert marker not in bob_text
    assert bob_snap["actor"]["org"] == "teamB"
    assert bob_snap["scope"] == {"org": "teamB", "team": "beta"}
    assert bob_snap["dimensions"]["cost"]["shadow_log"]["entries"] == 1
    assert bob_snap["dimensions"]["cost"]["shadow_log"]["tokens_total"] == 999999
    assert bob_snap["dimensions"]["cost"]["ledger"]["tokens_total"] == 7777
    assert bob_snap["dimensions"]["approval_chain"]["scoped_count"] == 1
    assert bob_snap["dimensions"]["alerts"]["count"] == 1
    assert bob_snap["dimensions"]["alerts"]["by_level"] == {"error": 1}


# ---------- 反证：mock 掉任一维数据源，聚合测试必须红 ----------

READERS = [
    ("data_residency", "_dim_data_residency"),
    ("permission_matrix", "_dim_permission_matrix"),
    ("cost", "_dim_cost"),
    ("approval_chain", "_dim_approval_chain"),
    ("alerts", "_dim_alerts"),
    ("circuit_breaker", "_dim_circuit_breaker"),
]


@pytest.mark.parametrize("dim,reader_name", READERS)
def test_counterproof_mock_any_dim_turns_red(tmp_path, dim, reader_name):
    _seed_real_root(tmp_path)
    expected = comp.collect_compliance(tmp_path, ALICE, now=NOW)

    mp = pytest.MonkeyPatch()
    try:
        if reader_name == "_dim_data_residency":
            fake = lambda _root: {"available": False, "classes": None}
            mp.setattr(comp, reader_name, fake)
        elif reader_name == "_dim_permission_matrix":
            fake = lambda _root, _model: {"available": False, "matrix": None}
            mp.setattr(comp, reader_name, fake)
        elif reader_name == "_dim_cost":
            fake = lambda _root, *_a, **_k: {
                "available": False, "shadow_log": {"entries": None},
                "ledger": {"entries": None},
                "budget_config": {"enforce": None}}
            mp.setattr(comp, reader_name, fake)
        elif reader_name == "_dim_approval_chain":
            fake = lambda _root, *_a, **_k: {
                "available": False, "ok": None, "count": None,
                "scoped_count": None}
            mp.setattr(comp, reader_name, fake)
        elif reader_name == "_dim_alerts":
            fake = lambda _root, *_a, **_k: {
                "available": False, "count": None, "by_level": None}
            mp.setattr(comp, reader_name, fake)
        else:
            fake = lambda _root: {"available": False, "open": None}
            mp.setattr(comp, reader_name, fake)

        got = comp.collect_compliance(tmp_path, ALICE, now=NOW)
    finally:
        mp.undo()

    # mock 后聚合值必然偏离真实产物聚合值 → 逐字段核对用例必红
    assert got["dimensions"][dim] != expected["dimensions"][dim]
    assert expected["dimensions"][dim]["available"] is True