# -*- coding: utf-8 -*-
"""T-1111 · compliance 接入 CLI 合规视图测试。

硬验收：
- `beacon compliance --json` 输出六维且 JSON 可解析；
- 人类可读输出含六维标题；缺测显示 null 不当 0；
- 跨 org 数据 0 泄漏；
- 反证：mock 掉任一维数据源，CLI 输出必须偏离真值。
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import cli as cli_mod  # noqa: E402
from beacon import compliance as comp  # noqa: E402
from beacon import ledger as ledger_mod  # noqa: E402

DIM_KEYS = {"data_residency", "permission_matrix", "cost",
            "approval_chain", "alerts", "circuit_breaker"}
DIM_TITLES = ("数据边界", "权限矩阵", "成本水位", "审批链", "告警", "熔断")


def _seed_cross_org_cost(root: Path) -> None:
    """真实模块写入：本 scope（teamA/alpha）1 条 + 跨 org（teamB/beta）1 条。"""
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for name in ("org.yaml", "budget.yaml", "data_residency.yaml"):
        shutil.copyfile(ROOT / "config" / name, cfg_dir / name)
    ledger_path = root / "ledger.jsonl"
    ledger_mod.record_usage(
        ledger_path, "T-1", {"input_tokens": 1000, "output_tokens": 500},
        agent="doubao-mac", team="alpha", goal_id="G-1",
        ts="2026-12-19T01:00:00+08:00")
    ledger_mod.append_entry(ledger_path, {
        "kind": "card_usage", "card_id": "T-X",
        "input_tokens": 7777, "output_tokens": 0,
        "agent": "other", "team": "beta", "org": "teamB",
        "note": "CROSS-ORG-SECRET-LEDGER",
        "ts": "2026-12-19T01:05:00+08:00",
    })


def _run_cli(tmp_path: Path, *extra) -> tuple[int, str]:
    """跑 CLI 并返回 (rc, stdout 文本)。"""
    import io
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        rc = cli_mod.main(["compliance", "--root", str(tmp_path), *extra])
    finally:
        sys.stdout = old
    return rc, buf.getvalue()


def _run_cli_json(tmp_path: Path, *extra) -> dict:
    rc, text = _run_cli(tmp_path, "--json", *extra)
    assert rc == 0
    return json.loads(text)


def test_json_outputs_six_dimensions_and_parseable(tmp_path):
    snapshot = _run_cli_json(tmp_path)
    assert snapshot["scope"]["org"] == "default"
    assert set(snapshot["dimensions"]) == DIM_KEYS
    # 快照复用 T-1098 能力落盘，且与 CLI 输出一致
    out = tmp_path / comp.DEFAULT_SNAPSHOT_REL
    assert out.is_file()
    assert json.loads(out.read_text(encoding="utf-8")) == snapshot


def test_human_output_has_six_titles_and_null(tmp_path):
    rc, text = _run_cli(tmp_path)
    assert rc == 0
    for title in DIM_TITLES:
        assert f"== {title} ==" in text
    # 空根目录：六维全部缺测，显示 null 而不是 0
    assert "影子日志：条目 null" in text
    assert "条数：null" in text
    assert "记录：null" in text
    assert "条目 0" not in text
    assert "快照：" in text


def test_actor_from_env(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "config" / "org.yaml", cfg_dir / "org.yaml")
    monkeypatch.setenv(comp.COMPLIANCE_ACTOR_ENV, "alice")
    snapshot = _run_cli_json(tmp_path)
    assert snapshot["actor"]["id"] == "alice"
    assert snapshot["scope"] == {"org": "teamA", "team": "alpha"}


def test_cross_org_data_filtered(tmp_path):
    _seed_cross_org_cost(tmp_path)
    alice = _run_cli_json(tmp_path, "--actor", "alice")
    raw = json.dumps(alice, ensure_ascii=False)
    assert "CROSS-ORG-SECRET-LEDGER" not in raw
    cost = alice["dimensions"]["cost"]
    assert cost["ledger"]["entries"] == 1
    assert cost["ledger"]["tokens_total"] == 1500
    # 对照：换 bob 只看 teamB 那条（说明过滤按 actor scope 生效）
    bob = _run_cli_json(tmp_path, "--actor", "bob")
    assert bob["dimensions"]["cost"]["ledger"]["entries"] == 1
    assert bob["dimensions"]["cost"]["ledger"]["tokens_total"] == 7777


def test_counterproof_mocking_one_source_changes_output(tmp_path, monkeypatch):
    _seed_cross_org_cost(tmp_path)
    truth = _run_cli_json(tmp_path, "--actor", "alice")
    assert truth["dimensions"]["cost"]["ledger"]["tokens_total"] == 1500

    # 反证：mock 掉账本数据源，CLI 输出必须偏离真值
    monkeypatch.setattr(ledger_mod, "read_entries", lambda path: [])
    mocked = _run_cli_json(tmp_path, "--actor", "alice")
    assert mocked["dimensions"]["cost"]["ledger"]["tokens_total"] == 0
    assert mocked["dimensions"]["cost"]["ledger"]["tokens_total"] != \
        truth["dimensions"]["cost"]["ledger"]["tokens_total"]
