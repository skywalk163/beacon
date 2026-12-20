# -*- coding: utf-8 -*-
"""T-0970 · 去网关夜跑验收器（scripts/verify_nogateway.py）判据测试。

全部使用合成 fixture（临时目录），不连接真 hive / lightmem / lightharness。
包含反证用例：任一网关/翻译痕迹注入后必须判红。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def _load_module(name: str, filename: str):
    path = Path(__file__).resolve().parent.parent / "scripts" / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


verify_ng = _load_module("verify_nogateway", "verify_nogateway.py")


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _write_audit(path: Path, entries: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8")


def _write_trace(root: Path, entries: list[dict]) -> None:
    (root / "service_requests.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8")


def native_trace() -> list[dict]:
    return [
        {
            "service": "lightharness",
            "url": "http://127.0.0.1:60270/v1/chat/completions",
            "header_names": ["Content-Type", "Accept", "X-Auth-Token"],
            "payload_keys": ["model", "session_id", "messages"],
            "response_keys": ["choices"],
        },
        {
            "service": "lightmem",
            "url": "http://192.168.0.88:18443/memories",
            "header_names": ["Content-Type", "Authorization"],
            "payload_keys": ["tenant_id", "user_id", "memory_kind", "fact",
                             "visibility", "permission", "tags"],
            "response_keys": ["memory_id", "visibility"],
        },
    ]


def make_fixture(tmp_path: Path, *, claimed: int = 5, done: int = 5,
                 strong: bool = True) -> Path:
    """构造完整去网关夜跑产物目录（默认应通过）。"""
    root = tmp_path / "night-2026-12-17-nogateway"
    root.mkdir(parents=True, exist_ok=True)
    _write_json(root / "preflight.json", {
        "ok": True, "gateway_used": [], "probes": [
            {"name": "hive", "ok": True, "target": "hive.py status --json"},
            {"name": "lightmem", "ok": True,
             "target": "http://192.168.0.88:18443/health"},
            {"name": "lightharness", "ok": True,
             "target": "http://127.0.0.1:60270/health"},
            {"name": "hiveteam", "ok": True,
             "target": "http://192.168.0.88:8787/api/status"},
            {"name": "gitea", "ok": True,
             "target": "http://192.168.1.5:3000/api/v1/version"},
        ]})

    cards = []
    audit = []
    for idx in range(1, claimed + 1):
        cid = f"T-{9000 + idx}"
        did = f"D-{idx:04d}"
        cards.append({
            "id": cid, "title": f"夜跑文档 {idx}", "series": "beacon-night",
            "repo": "beacon", "state": "done", "owner": "teleagent-win",
        })
        audit.append({"ts": f"2026-12-17T02:0{idx}:00Z",
                      "action": "dispatch.publish", "draft_id": did,
                      "card_id": cid, "agent": None})
        audit.append({"ts": f"2026-12-17T02:1{idx}:00Z",
                      "action": "auto_decompose.auto_publish",
                      "draft_id": did, "confidence": 0.9,
                      "threshold": 0.8})
        if idx <= done:
            result = {
                "task": cid, "agent": "teleagent-win", "status": "done",
                "verify_strength": "strong-pass" if strong else "weak-pass",
                "verify_entries": [{
                    "cmd": "python -m pytest -q tests/test_night_doc.py",
                    "code": 0, "strength": "strong" if strong else "weak",
                }],
            }
            _write_json(root / "hive_results" / f"{cid}.json", result)
            audit.append({"ts": f"2026-12-17T03:0{idx}:00Z",
                          "action": "closer.close", "card_id": cid,
                          "goal_id": "G-0001", "memory_id": f"mem-{idx}"})

    _write_audit(root / "beacon.log", audit)
    _write_json(root / "hive_cards.json", {"cards": cards})
    memories = []
    for idx in range(1, done + 1):
        cid = f"T-{9000 + idx}"
        memories.append({
            "card_id": cid, "memory_id": f"mem-{idx}",
            "visibility": "tenant", "tenant_id": "beacon",
            "user_id": "skywalk", "memory_kind": "fact",
            "fact": f"[beacon 收口] {cid}：完成",
            "tags": ["beacon", cid],
        })
    _write_json(root / "lightmem_records.json", {"memories": memories})

    (root / "daily.md").write_text(
        "# 晨间日报 · 灯台值守\n\n"
        f"昨夜灯台值守：领 {claimed} 卡、完 {done} 张、失败 0 张\n\n"
        "## 结论摘要\n- 收口完成\n", encoding="utf-8")

    runs = [{
        "dry_run": False,
        "approve": {"auto_published": [
            {"draft_id": f"D-{i:04d}", "confidence": 0.9}
            for i in range(1, claimed + 1)], "human_review": []},
        "dispatch": {"published": [{"id": f"T-{9000 + i}", "status": "published"}
                                  for i in range(1, claimed + 1)]},
        "closer": {"closed": [{"card_id": f"T-{9000 + i}",
                               "memory_id": f"mem-{i}"}
                              for i in range(1, claimed + 1)]},
    }]
    _write_json(root / "run_night.json", {
        "ok": True, "dry_run": False, "stop_reason": "goals_done",
        "iterations": 2, "runs": runs, "gateway_used": [],
        "stats": {"claimed": claimed, "done": done, "failed": 0},
        "preflight": {"ok": True},
    })
    _write_json(root / "gateway.json", {"gateway_used": []})
    _write_trace(root, native_trace())
    return root


# -- 通过基线 ----------------------------------------------------------

def test_pass_fixture_meets_nogateway_gate(tmp_path):
    root = make_fixture(tmp_path)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is True, res["reasons"]
    assert res["claimed"] == 5 and res["done"] == 5
    assert res["gateway_used"] == []
    assert res["nogateway"]["ok"] is True
    assert res["nogateway"]["gateway_used_present"] is True
    assert res["nogateway"]["request_trace"]["harness_requests"] == 1
    assert res["nogateway"]["request_trace"]["lightmem_requests"] == 1
    assert res["checks"]["nogateway_ok"] is True


# -- 反证：注入网关痕迹必须红 -----------------------------------------

def test_counterproof_preflight_harness_gateway_port_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    pf = json.loads((root / "preflight.json").read_text(encoding="utf-8"))
    for probe in pf["probes"]:
        if probe["name"] == "lightharness":
            probe["target"] = "http://127.0.0.1:60282/health"
    _write_json(root / "preflight.json", pf)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert res["nogateway"]["ok"] is False
    assert any("60282" in r or "gateway_probe_target" in r
               for r in res["reasons"])


def test_counterproof_preflight_lightmem_gateway_port_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    pf = json.loads((root / "preflight.json").read_text(encoding="utf-8"))
    for probe in pf["probes"]:
        if probe["name"] == "lightmem":
            probe["target"] = "http://192.168.0.88:18444/health"
    _write_json(root / "preflight.json", pf)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert any("18444" in r or "gateway_probe_target" in r
               for r in res["reasons"])


def test_counterproof_trace_harness_gateway_url_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    trace = native_trace()
    trace[0]["url"] = "http://127.0.0.1:60282/v1/chat/completions"
    _write_trace(root, trace)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert any("gateway_url_detected" in r or "60282" in r
               for r in res["reasons"])


def test_counterproof_trace_bearer_header_trace_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    trace = native_trace()
    trace[0]["header_names"] = ["Content-Type", "Authorization"]
    _write_trace(root, trace)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert any("harness_x_auth_token_missing" in r or
               "harness_bearer_header_trace" in r for r in res["reasons"])


def test_counterproof_trace_missing_session_id_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    trace = native_trace()
    trace[0]["payload_keys"] = ["model", "messages"]
    _write_trace(root, trace)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert any("harness_session_id_missing" in r for r in res["reasons"])


def test_counterproof_lightmem_legacy_content_field_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    trace = native_trace()
    trace[1]["url"] = "http://192.168.0.88:18444/memories"
    trace[1]["payload_keys"] = ["content", "visibility", "permission", "tags"]
    _write_trace(root, trace)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    reasons = " ".join(res["reasons"])
    assert "lightmem_legacy_schema" in reasons
    assert "lightmem_translation_trace" in reasons
    assert "18444" in reasons


def test_counterproof_gateway_used_nonempty_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    _write_json(root / "gateway.json", {
        "gateway_used": [{"service": "lightharness", "port": 60282}]})
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert "nogateway:gateway_used_nonempty" in res["reasons"]
    assert res["gateway_used"]


def test_counterproof_gateway_used_missing_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    (root / "gateway.json").unlink()
    for name in ("run_night.json", "preflight.json"):
        data = json.loads((root / name).read_text(encoding="utf-8"))
        data.pop("gateway_used", None)
        _write_json(root / name, data)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert "nogateway:gateway_used_field_missing" in res["reasons"]


def test_counterproof_request_trace_missing_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    (root / "service_requests.jsonl").unlink()
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert "nogateway:request_trace_missing" in res["reasons"]


def test_counterproof_lightmem_record_missing_fact_must_fail(tmp_path):
    root = make_fixture(tmp_path)
    records = json.loads(
        (root / "lightmem_records.json").read_text(encoding="utf-8"))
    records["memories"][0].pop("fact")
    records["memories"][0]["content"] = "[beacon 收口] old content"
    _write_json(root / "lightmem_records.json", records)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert any("lightmem_record_missing_fact" in r for r in res["reasons"])


def test_counterproof_p0_failure_propagates(tmp_path):
    root = make_fixture(tmp_path, strong=False)
    res = verify_ng.verify_nogateway(root)
    assert res["ok"] is False
    assert any(r.startswith("p0:") for r in res["reasons"])


# -- CLI 退出码 ---------------------------------------------------------

def test_cli_exit_codes(tmp_path, capsys):
    root = make_fixture(tmp_path)
    assert verify_ng.main([str(root), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert verify_ng.main(["--dir", str(root), "--json"]) == 0
    out_dir = json.loads(capsys.readouterr().out)
    assert out_dir["ok"] is True

    _write_json(root / "gateway.json", {"gateway_used": ["x"]})
    assert verify_ng.main([str(root), "--json"]) == 1
    assert verify_ng.main([str(tmp_path / "missing"), "--json"]) == 2