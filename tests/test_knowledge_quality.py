# -*- coding: utf-8 -*-
"""T-1089 · V12/K-3 知识质量门测试。

覆盖：
- 四项必填校验（来源/证据/置信度/适用范围）合成低质量样本 100% 被拦；
- 置信度门槛（分类门槛 + 配置覆盖）；
- 冷启动策略：自动抽取 100% 进 review、0 条直入库；人工种子合格 admit；
- 复核队列 knowledge/review_queue.jsonl 数据结构与去重/复核流转；
- 真 night-run 产物入库条目 100% 带源；
- 反证：放过低置信度门槛（或去掉来源校验）测试必须红。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import knowledge as kb  # noqa: E402
from beacon import knowledge_pipeline as kp  # noqa: E402
from beacon import knowledge_quality as kq  # noqa: E402

NOW = "2026-12-19T00:00:00Z"

# 真实 hive results 样本摘录（T-1047 / T-1052 / T-1058，取自 hive 协调仓 results）
REAL_RESULTS = [
    {
        "task": "T-1047", "status": "done", "error": "",
        "verify": [{"cmd": "python -m pytest -q tests/test_night_run.py",
                    "code": 0}],
        "changed_files": ["docs/runbook.md"],
        "summary": (
            "# T-1047 完成汇报 · Z-1 定时器 RunNow 调 run_night.sh 完整链路\n"
            "- 触发方式：Start-ScheduledTask -TaskName BeaconNightly\n"
            "- 任务结果：LastTaskResult=0；产物目录清单齐全；\n"
            "- verify.json：ok=true，claimed=5、done=5、failed=0。"),
    },
    {
        "task": "T-1052", "status": "done", "error": "",
        "verify": [{"cmd": "python -m pytest -q "
                           "tests/test_decompose_quality.py", "code": 0}],
        "changed_files": ["beacon/auto_decompose.py", "docs/quality.md"],
        "summary": (
            "T-1052 完成：O-5 分解质量攻坚。\n"
            "- 真实样本：G-0001 + 2026-12-18 夜跑已发布 D-0001~D-0005。\n"
            "- 迭代：risk_rules.yaml 增加凭据/密钥类高风险词；"
            "auto_decompose.py 增加 validate_paths、build_quality_prompt。\n"
            "- 真实碰撞：改前 5 草稿回放 healed 2/5=40%，改后 0/4=0.0%，"
            "分类正确率 5/5=100%；反证：旧 prompt 回放必须红。"),
    },
    {
        "task": "T-1058", "status": "done", "error": "",
        "verify": [{"cmd": "python -m pytest -q tests/test_streak_live.py",
                    "code": 0}],
        "changed_files": ["tests/test_streak_live.py"],
        "summary": (
            "# T-1058 完成说明\n## 根因\n"
            "tests/test_streak_live.py::_run_cli 未指定编码：Windows GBK 控制台下"
            "按 GBK 解码 UTF-8 中文 JSON → UnicodeDecodeError，3 个 CLI 用例"
            "在 win10 假红；\n## 修改\n- _run_cli 增加 encoding=\"utf-8\"，"
            "显式注入 PYTHONUTF8=1。"),
    },
]


def _valid_entry(**overrides) -> dict:
    base = {
        "id": "K-GATE-001",
        "category": "sop",
        "title": "质量门正例",
        "content": "夜跑前先做 preflight 预检，未通过立即退出。",
        "source": "docs/runbook.md §1.3",
        "evidence": "runbook 原文：预检未通过立即退出。",
        "confidence": 0.9,
        "applicability": "beacon 夜跑启动流程",
        "status": "admitted",
        "origin": "manual_seed",
        "org": "default",
        "team": "default",
    }
    base.update(overrides)
    return base


def test_four_required_checks_block_all_synthetic_low_quality_samples():
    """缺源/缺证据/低置信度/无适用范围 100% 被拦（reject 或 review）。"""
    low_quality = [
        (_valid_entry(id="K-BAD-1", source=""), "missing_source"),
        (_valid_entry(id="K-BAD-2", evidence="   "), "missing_evidence"),
        (_valid_entry(id="K-BAD-3", applicability=""), "missing_applicability"),
        (_valid_entry(id="K-BAD-4", confidence=0.2), "below_threshold"),
        (_valid_entry(id="K-BAD-5", confidence=None), "missing_confidence"),
        (_valid_entry(id="K-BAD-6", confidence=1.9), "bad_confidence"),
        (_valid_entry(id="K-BAD-7", confidence="很高"), "bad_confidence"),
    ]
    blocked = 0
    for entry, expected in low_quality:
        result = kq.quality_gate(entry)
        assert result["decision"] in ("reject", "review"), (entry["id"], result)
        assert result["decision"] == "reject", (entry["id"], result)
        assert any(r.startswith(expected) for r in result["reasons"]), \
            (entry["id"], result["reasons"], expected)
        blocked += 1
    assert blocked == len(low_quality)
    # 正例：四项齐全、置信度达标的人工种子 admit
    good = kq.quality_gate(_valid_entry())
    assert good["decision"] == "admit"
    assert "quality_ok:manual_seed" in good["reasons"]


def test_confidence_threshold_by_category_and_config_override():
    # sop 门槛 0.6 / failure_pattern 门槛 0.7（来自分类法配置）
    sop = _valid_entry(id="K-T-1", category="sop", confidence=0.63)
    fp = _valid_entry(id="K-T-2", category="failure_pattern",
                      confidence=0.63)
    assert kq.quality_gate(sop)["decision"] == "admit"
    res_fp = kq.quality_gate(fp)
    assert res_fp["decision"] == "reject"
    assert any(r.startswith("below_threshold") for r in res_fp["reasons"])

    # 全局门槛配置覆盖：0.8 时 sop 0.63 也被拒
    strict = kq.quality_gate(sop, {"confidence_threshold": 0.8})
    assert strict["decision"] == "reject"
    # 分类门槛配置覆盖：failure_pattern 调到 0.6 时 0.63 可通过
    relaxed_fp = kq.quality_gate(
        fp, {"category_thresholds": {"failure_pattern": 0.6}})
    assert relaxed_fp["decision"] == "admit"


def test_cold_start_auto_extract_100pct_review_zero_auto_admit(tmp_path):
    taxonomy = kb.load_taxonomy(ROOT / "config" / "knowledge_taxonomy.yaml")
    candidates = kb.extract_candidates(REAL_RESULTS, taxonomy, now=NOW)
    assert len(candidates) == len(REAL_RESULTS)

    # 即使置信度 0.95、四项齐全，冷启动期自动抽取仍 100% review
    auto_entries = [c.to_dict() for c in candidates]
    for entry in auto_entries:
        result = kq.quality_gate(entry)
        assert result["decision"] == "review", (entry["id"], result)
        assert "cold_start:auto_extract_to_review" in result["reasons"]

    # 再叠 4 条合成自动抽取样本（质量各不相同）验证 100% review / 0 admit
    synthetic_auto = [
        _valid_entry(id=f"K-AUTO-X-{i}", origin="auto_extract",
                     status="review", confidence=0.95)
        for i in range(4)
    ]
    all_entries = auto_entries + synthetic_auto
    out = kq.process_entries(all_entries, root=tmp_path, now=NOW)
    assert out["counts"]["review"] == len(all_entries)
    assert out["counts"]["admit"] == 0
    assert out["admitted"] == []
    assert set(out["review"]) == {e["id"] for e in all_entries}

    queue_file = tmp_path / "knowledge" / "review_queue.jsonl"
    assert queue_file.exists()
    rows = kq.load_review_queue(queue_file)
    assert len(rows) == len(all_entries)
    assert {r["entry_id"] for r in rows} == {e["id"] for e in all_entries}
    for row in rows:
        assert row["status"] == "pending_review"
        assert row["resolved"] is False
        assert row["decision"] == "review"
        assert "cold_start:auto_extract_to_review" in row["reasons"]
        assert str(row["source"]).strip()
        if row["entry_id"].startswith("K-AUTO-T-"):
            assert row["source"].startswith("hive:results/")
        assert row["queued_at"] == NOW
    # 自动入库率 0
    admit_rate = out["counts"]["admit"] / len(all_entries)
    assert admit_rate == 0.0


def test_real_night_run_admitted_entries_all_have_source(tmp_path):
    """真夜跑产物：入库条目 100% 带源（含种子与复盘后自动入库）。"""
    root = tmp_path / "data"
    results_dir = root / "results"
    results_dir.mkdir(parents=True)
    for sample in REAL_RESULTS:
        (results_dir / f"{sample['task']}.json").write_text(
            json.dumps(sample, ensure_ascii=False), encoding="utf-8")
    seeds = [
        _valid_entry(id="K-SEED-801", source="docs/runbook.md §1.3"),
        _valid_entry(id="K-SEED-802", source="docs/backup.md §2.2",
                     category="failure_pattern", confidence=0.85,
                     applicability="lightmem 备份恢复"),
    ]
    seed_file = root / "knowledge" / "seed" / "seed_entries.jsonl"
    seed_file.parent.mkdir(parents=True, exist_ok=True)
    seed_file.write_text("".join(
        json.dumps(s, ensure_ascii=False) + "\n" for s in seeds),
        encoding="utf-8")

    result = kp.run_pipeline(root, now=NOW)
    assert result["ok"] is True
    entries = kb.load_entries(root / "knowledge" / "knowledge_entries.jsonl")
    admitted = [e for e in entries if e.get("status") == "admitted"]
    assert len(admitted) >= 2
    for entry in admitted:
        assert str(entry.get("source", "")).strip(), entry["id"]

    # 真产物自动抽取候选：冷启动全 review；复核通过（关闭冷启动）后入库仍 100% 带源
    auto = [e for e in entries if e.get("origin") == "auto_extract"]
    assert auto, "真 results 应抽出至少一条候选"
    queue_out = kq.process_entries(auto, root=root, now=NOW)
    assert queue_out["counts"]["admit"] == 0
    assert queue_out["counts"]["review"] == len(auto)
    reviewed = kq.process_entries(auto, {"cold_start": False}, root=root,
                                  now=NOW)
    assert reviewed["counts"]["admit"] == len(auto)
    for entry in auto:
        result_item = kq.quality_gate(
            dict(entry, status="admitted"), {"cold_start": False})
        assert result_item["decision"] == "admit"
        assert entry.get("source", "").startswith("hive:results/")


def test_review_queue_dedupe_and_review_flow(tmp_path):
    first = _valid_entry(id="K-Q-1", origin="auto_extract", status="review",
                         source="hive:results/T-9001.json")
    rec1 = kq.enqueue_review(first, root=tmp_path, reasons=["cold_start"],
                             now=NOW)
    rec2 = kq.enqueue_review(first, root=tmp_path, reasons=["cold_start"],
                             now="2026-12-19T03:00:00Z")
    assert rec1["entry_id"] == rec2["entry_id"]
    rows = kq.load_review_queue(tmp_path / "knowledge" / "review_queue.jsonl")
    assert len(rows) == 1
    assert rows[0]["queued_at"] == NOW

    updated = kq.mark_reviewed("K-Q-1", "admitted", root=tmp_path,
                               reviewer="human", now="2026-12-19T04:00:00Z")
    assert updated["status"] == "reviewed"
    assert updated["resolved"] is True
    assert updated["review_decision"] == "admitted"
    assert updated["reviewed_at"] == "2026-12-19T04:00:00Z"
    rows = kq.load_review_queue(tmp_path / "knowledge" / "review_queue.jsonl")
    assert rows[0]["resolved"] is True
    # 复核完成后可以再次入队（新问题重新待确认）
    rec3 = kq.enqueue_review(first, root=tmp_path, reasons=["re_review"],
                             now="2026-12-19T05:00:00Z")
    assert rec3["status"] == "pending_review"
    assert len(kq.load_review_queue(
        tmp_path / "knowledge" / "review_queue.jsonl")) == 2


def test_counterexample_loosened_confidence_threshold_must_be_red():
    """反证：放过低置信度门槛，低质量样本会入库 → 断言必须红。"""
    low_conf = _valid_entry(id="K-LOW-1", confidence=0.25)
    strict = kq.quality_gate(low_conf)
    assert strict["decision"] == "reject"
    assert strict["below_threshold"] is True

    def assert_low_confidence_blocked(entry, config=None):
        result = kq.quality_gate(entry, config)
        assert result["decision"] in ("reject", "review"), result

    # 严格口径：断言通过
    assert_low_confidence_blocked(low_conf)
    # 反证：把门槛放到 0.1（放过低置信度）时同一断言必须变红
    with pytest.raises(AssertionError):
        assert_low_confidence_blocked(low_conf, {"confidence_threshold": 0.1})


def test_counterexample_bypassing_source_check_must_be_red():
    """反证：若质量门不校验来源，缺源样本会被放行 → 测试必须红。"""
    missing_source = _valid_entry(id="K-NOSRC-1", source="")
    assert kq.quality_gate(missing_source)["decision"] == "reject"

    def broken_gate(entry):
        # 故意跳过 source 校验的坏实现
        data = dict(entry)
        data["source"] = "fabricated"
        return kq.quality_gate(data)

    def assert_missing_source_blocked(entry, gate_fn):
        assert gate_fn(entry)["decision"] in ("reject", "review")

    assert_missing_source_blocked(missing_source, kq.quality_gate)
    with pytest.raises(AssertionError):
        assert_missing_source_blocked(missing_source, broken_gate)