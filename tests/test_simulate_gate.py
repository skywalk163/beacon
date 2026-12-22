# -*- coding: utf-8 -*-
"""T-1167 · 分钟级模拟验收门禁（cycle 模式）判据测试。

覆盖：
- cycle 无新卡夜（stats 全 0 + stop_reason=goals_done）晨报零数字与 stats 一致 → 通过；
- 标准夜跑（默认 night）判据不变：晨报 0 卡仍判 daily_gate_unmet（反证必红）；
- cycle 放宽仅限「stats 全 0 且 goals_done」，stats 非 0 或晨报对不上仍红；
- cycle + mock 网关（llm_url 含 18099）无 service_requests.jsonl → 零网关验收通过；
- cycle + 真网关无 trace / 夜间模式无 trace → 仍判红（mock 特例不泛化）；
- run_night.sh 只在 BEACON_RUN_MODE=cycle 时透传 --mode cycle。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, filename: str):
    path = ROOT / "scripts" / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


verify_mod = _load("verify_night_run_t1167", "verify_night_run.py")
ng_mod = _load("verify_nogateway_t1167", "verify_nogateway.py")


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _write_audit(path: Path, entries: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8")


def make_cycle_fixture(
    tmp_path: Path, *,
    stats_claimed: int = 0,
    stats_done: int = 0,
    stats_failed: int = 0,
    stop_reason: str = "goals_done",
    daily_claimed: int = 0,
    daily_done: int = 0,
    daily_failed: int = 0,
    cards: int = 5,
) -> Path:
    """构造无新卡夜/分钟级模拟产物目录（历史 5 张证据仍在，stats 为本次夜跑）。"""
    root = tmp_path / "night-2026-12-22"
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
            {"name": "llm_gateway", "ok": True,
             "target": "http://127.0.0.1:18099/v1/models"},
        ]})

    card_items = []
    audit = []
    memories = []
    for idx in range(1, cards + 1):
        cid = f"T-{9000 + idx}"
        card_items.append({
            "id": cid, "title": f"历史归档卡 {idx}", "series": "beacon-night",
            "repo": "beacon", "state": "done", "owner": "teleagent-win",
        })
        audit.append({"ts": f"2026-12-17T02:0{idx}:00Z",
                      "action": "dispatch.publish", "draft_id": f"D-{idx:04d}",
                      "card_id": cid, "agent": None})
        audit.append({"ts": f"2026-12-17T03:0{idx}:00Z",
                      "action": "closer.close", "card_id": cid,
                      "goal_id": "G-0001", "memory_id": f"mem-{idx}"})
        _write_json(root / "hive_results" / f"{cid}.json", {
            "task": cid, "agent": "teleagent-win", "status": "done",
            "verify_strength": "strong-pass",
            "verify_entries": [{
                "cmd": "python -m pytest -q tests/test_night_doc.py",
                "code": 0, "strength": "strong",
            }],
        })
        memories.append({
            "card_id": cid, "memory_id": f"mem-{idx}",
            "visibility": "tenant", "tenant_id": "beacon",
            "user_id": "skywalk", "memory_kind": "fact",
            "fact": f"[beacon 收口] {cid}：完成",
            "tags": ["beacon", cid],
        })

    _write_audit(root / "beacon.log", audit)
    _write_json(root / "hive_cards.json", {"cards": card_items})
    _write_json(root / "lightmem_records.json", {"memories": memories})

    (root / "daily.md").write_text(
        "# 晨间日报 · 灯台值守\n\n"
        f"昨夜灯台值守：领 {daily_claimed} 卡、完 {daily_done} 张、"
        f"失败 {daily_failed} 张\n\n## 结论摘要\n- 无新卡夜\n",
        encoding="utf-8")

    _write_json(root / "run_night.json", {
        "ok": True, "dry_run": False, "stop_reason": stop_reason,
        "iterations": 1,
        "runs": [{
            "dry_run": False,
            "approve": {"auto_published": [], "human_review": []},
            "dispatch": {"published": []},
            "closer": {"closed": []},
        }],
        "published": [], "closed": [],
        "stats": {"claimed": stats_claimed, "done": stats_done,
                  "failed": stats_failed},
        "preflight": {"ok": True},
        "gateway_used": [],
    })
    return root


def _write_config(tmp_path: Path, llm_url: str) -> Path:
    cfg = tmp_path / "beacon.yaml"
    cfg.write_text(f"llm_url: {llm_url}\n", encoding="utf-8")
    return cfg


# ---------------------------------------------------------------------------
# verify_night_run：cycle 晨报门禁
# ---------------------------------------------------------------------------

def test_cycle_no_new_cards_passes_daily_gate(tmp_path):
    root = make_cycle_fixture(tmp_path)
    res = verify_mod.verify_night_run(root, mode="cycle")
    assert res["ok"] is True, res["reasons"]
    assert res["mode"] == "cycle"
    assert res["cycle_no_card"] is True
    assert res["daily"]["cycle_no_card"] is True
    assert res["checks"]["daily_ok"] is True
    # 其它证据判据仍生效
    assert res["checks"]["preflight_ok"] is True
    assert res["checks"]["results_ok"] is True
    assert res["checks"]["memories_ok"] is True
    assert res["checks"]["zero_human_ok"] is True


def test_night_mode_default_still_requires_five(tmp_path):
    """反证：默认 night 模式判据逐字不变，无新卡夜晨报 0 卡仍判红。"""
    root = make_cycle_fixture(tmp_path)
    for kwargs in ({}, {"mode": "night"}):
        res = verify_mod.verify_night_run(root, **kwargs)
        assert res["ok"] is False
        assert res["mode"] == "night"
        assert res["cycle_no_card"] is False
        assert any(r.startswith("daily_gate_unmet:")
                   for r in res["reasons"]), res["reasons"]
    # --min-claimed 5 显式传入仍生效
    res = verify_mod.verify_night_run(root, min_claimed=5, min_done=5)
    assert res["ok"] is False
    assert "daily_gate_unmet:claimed=0,done=0" in res["reasons"]


def test_cycle_relax_only_for_zero_stats_goals_done(tmp_path):
    """cycle 放宽仅限 stats 全 0 且 goals_done：stats 非 0 / 非 goals_done 仍按老门禁。"""
    root = make_cycle_fixture(
        tmp_path,
        stats_claimed=3, stats_done=3, stats_failed=0,
        stop_reason="max_iterations",
        daily_claimed=3, daily_done=3, daily_failed=0,
    )
    res = verify_mod.verify_night_run(root, mode="cycle")
    assert res["ok"] is False
    assert res["cycle_no_card"] is False
    assert "daily_gate_unmet:claimed=3,done=3" in res["reasons"]

    root2 = make_cycle_fixture(tmp_path / "b")
    res2 = verify_mod.verify_night_run(root2, mode="cycle")
    assert res2["ok"] is True
    data = json.loads((root2 / "run_night.json").read_text(encoding="utf-8"))
    data["stop_reason"] = "idle"
    _write_json(root2 / "run_night.json", data)
    res3 = verify_mod.verify_night_run(root2, mode="cycle")
    assert res3["ok"] is False
    assert any(r.startswith("daily_gate_unmet:") for r in res3["reasons"])


def test_cycle_daily_must_match_zero_stats(tmp_path):
    root = make_cycle_fixture(
        tmp_path, daily_claimed=1, daily_done=1, daily_failed=0)
    res = verify_mod.verify_night_run(root, mode="cycle")
    assert res["ok"] is False
    assert any(r.startswith("daily_stats_mismatch:")
               for r in res["reasons"]), res["reasons"]


def test_verify_night_run_cli_mode_flag(tmp_path):
    root = make_cycle_fixture(tmp_path)
    cp = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_night_run.py"),
         str(root), "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert cp.returncode == 1
    assert json.loads(cp.stdout)["ok"] is False

    cp2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_night_run.py"),
         str(root), "--json", "--mode", "cycle"],
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert cp2.returncode == 0, cp2.stdout + cp2.stderr
    assert json.loads(cp2.stdout)["ok"] is True


# ---------------------------------------------------------------------------
# verify_nogateway：cycle + mock 网关无 trace 特例
# ---------------------------------------------------------------------------

def test_cycle_mock_gateway_without_trace_passes(tmp_path, monkeypatch):
    root = make_cycle_fixture(tmp_path)
    cfg = _write_config(tmp_path, "http://127.0.0.1:18099/v1")
    monkeypatch.setenv("BEACON_CONFIG", str(cfg))
    monkeypatch.delenv("BEACON_LLM_URL", raising=False)

    res = ng_mod.verify_nogateway(root, mode="cycle")
    assert res["ok"] is True, res["reasons"]
    assert res["mock_trace_skipped"] is True
    assert res["nogateway"]["request_trace"]["present"] is False
    assert res["nogateway"]["request_trace"]["mock_skipped"] is True
    assert res["nogateway"]["checks"]["request_trace_ok"] is True

    # 同一目录在默认 night 模式下仍红（mock 特例不泛化）
    res_night = ng_mod.verify_nogateway(root)
    assert res_night["ok"] is False
    assert res_night["mock_trace_skipped"] is False
    assert "nogateway:request_trace_missing" in res_night["reasons"]


def test_cycle_real_gateway_without_trace_still_red(tmp_path, monkeypatch):
    """反证：cycle 模式但 llm_url 指向真网关（8326），无 trace 必红。"""
    root = make_cycle_fixture(tmp_path)
    cfg = _write_config(tmp_path, "http://127.0.0.1:8326/v1")
    monkeypatch.setenv("BEACON_CONFIG", str(cfg))
    monkeypatch.delenv("BEACON_LLM_URL", raising=False)

    res = ng_mod.verify_nogateway(root, mode="cycle")
    assert res["ok"] is False
    assert res["mock_trace_skipped"] is False
    assert "nogateway:request_trace_missing" in res["reasons"]


def test_nogateway_cli_mode_flag(tmp_path, monkeypatch):
    root = make_cycle_fixture(tmp_path)
    cfg = _write_config(tmp_path, "http://127.0.0.1:18099/v1")
    env = dict(**{k: v for k, v in __import__("os").environ.items()
                  if k not in ("BEACON_LLM_URL",)})
    env["BEACON_CONFIG"] = str(cfg)
    cp = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_nogateway.py"),
         str(root), "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    assert cp.returncode == 1
    assert json.loads(cp.stdout)["ok"] is False

    cp2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_nogateway.py"),
         str(root), "--json", "--mode", "cycle"],
        capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    assert cp2.returncode == 0, cp2.stdout + cp2.stderr
    assert json.loads(cp2.stdout)["ok"] is True


# ---------------------------------------------------------------------------
# run_night.sh：仅 BEACON_RUN_MODE=cycle 透传 --mode cycle
# ---------------------------------------------------------------------------

def test_run_night_sh_mode_passthrough_contract():
    script = ROOT / "scripts" / "run_night.sh"
    text = script.read_text(encoding="utf-8")
    assert 'RUN_MODE=${BEACON_RUN_MODE:-night}' in text
    assert 'if [ "$RUN_MODE" = "cycle" ]; then' in text
    assert 'MODE_ARGS="--mode cycle"' in text
    lines = text.splitlines()
    verify_lines = [ln for ln in lines if "verify_night_run.py" in ln
                    and '"$PY"' in ln]
    ng_lines = [ln for ln in lines if "verify_nogateway.py" in ln
                and '"$PY"' in ln]
    assert verify_lines and all("$MODE_ARGS" in ln for ln in verify_lines)
    assert ng_lines and all("$MODE_ARGS" in ln for ln in ng_lines)
    # cycle 模式无 trace 也要跑 verify_nogateway（由验收器判定是否 mock 特例）
    assert '[ -f "$REPORT_DIR/service_requests.jsonl" ] || [ "$RUN_MODE" = "cycle" ]' in text

    # Windows 无裸 sh：用与 simulate_cycle 相同的 sh.exe 发现逻辑；
    # 找不到则跳过语法检查（上面的静态文本判据已覆盖核心契约）。
    import os
    import shutil
    sh = None
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(key)
        if base:
            candidate = Path(base) / "Git" / "bin" / "sh.exe"
            if candidate.is_file():
                sh = str(candidate)
                break
    sh = sh or shutil.which("sh") or shutil.which("sh.exe")
    if sh:
        cp = subprocess.run([sh, "-n", str(script)], capture_output=True,
                            text=True, timeout=30)
        assert cp.returncode == 0, cp.stderr