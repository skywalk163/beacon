# -*- coding: utf-8 -*-
"""T-1088 · V12/K-2 知识生命周期管线（五阶段状态机）测试。

覆盖：
- 五阶段（collect/validate/index/reuse/retire）逐段输入输出可验；
- 状态流转 100% 可追溯（含时间戳、全局 trace 与条目内 transitions 一致）；
- 超 TTL 条目 100% 进淘汰且带非空理由；未超 TTL 0 误淘汰；
- 复用事件累计 reuse_count 并写入 reuse 流转；
- 重复跑管线幂等（第二次 changed==0，条目/索引内容逐字节不变）；
- 反证：去掉淘汰理由校验，测试必须红（无理由必抛 + audit_trace 必须报错）。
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

NOW = "2026-12-19T00:00:00Z"

# 真实 hive results 样本摘录（T-1047 SOP / T-1058 故障根因）
REAL_RESULT_T1047 = {
    "task": "T-1047", "status": "done", "error": "",
    "verify": [{"cmd": "python -m pytest -q tests/test_night_run.py",
                "code": 0}],
    "changed_files": ["docs/runbook.md"],
    "summary": (
        "# T-1047 完成汇报 · Z-1 定时器 RunNow 调 run_night.sh 完整链路\n"
        "- 触发方式：Start-ScheduledTask -TaskName BeaconNightly\n"
        "- 任务结果：LastTaskResult=0；产物目录清单齐全；\n"
        "- verify.json：ok=true，claimed=5、done=5、failed=0，5 卡均 strong-pass。"),
}
REAL_RESULT_T1058 = {
    "task": "T-1058", "status": "done", "error": "",
    "verify": [{"cmd": "python -m pytest -q tests/test_streak_live.py",
                "code": 0}],
    "changed_files": ["tests/test_streak_live.py"],
    "summary": (
        "# T-1058 完成说明\n## 根因\n"
        "tests/test_streak_live.py::_run_cli 未指定编码：Windows GBK 控制台下"
        "父进程按 GBK 解码子进程 UTF-8 中文 JSON → UnicodeDecodeError，"
        "3 个 CLI 用例在 win10 假红；macOS/Linux 默认 UTF-8 全绿。\n"
        "## 修改\n- _run_cli 增加 encoding=\"utf-8\"，显式注入 PYTHONUTF8=1。"),
}


def _seed_entry(**overrides) -> dict:
    base = {
        "id": "K-SEED-901",
        "category": "sop",
        "title": "预检 SOP",
        "content": "夜跑开始前先做预检，未通过立即退出。",
        "source": "docs/runbook.md §1.3",
        "evidence": "runbook 原文：预检未通过立即退出。",
        "confidence": 0.9,
        "applicability": "beacon 夜跑启动流程",
        "status": "admitted",
        "origin": "manual_seed",
        "created_at": "2026-12-18T00:00:00Z",
        "ttl_days": 90,
    }
    base.update(overrides)
    return base


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(
        json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8")


def _write_result(root: Path, result: dict) -> None:
    path = root / "results" / f"{result['task']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


def _make_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    seeds = [
        # 新鲜种子：不超 TTL
        _seed_entry(id="K-SEED-901"),
        # 过期种子：2025 年创建、ttl 30 天 → 必淘汰
        _seed_entry(id="K-SEED-902", title="过期知识", source="docs/backup.md §4",
                    created_at="2025-01-01T00:00:00Z", ttl_days=30),
        # 缺 source 的坏种子：validate 必须拒
        _seed_entry(id="K-SEED-903", title="缺来源坏条目"),
    ]
    seeds[2].pop("source")
    _write_jsonl(root / "knowledge" / "seed" / "seed_entries.jsonl", seeds)
    _write_result(root, REAL_RESULT_T1047)
    _write_result(root, REAL_RESULT_T1058)
    return root


def _entries(root: Path) -> dict:
    rows = kb.load_entries(root / "knowledge" / "knowledge_entries.jsonl")
    return {r["id"]: r for r in rows}


def test_five_stages_input_output_and_transitions_traceable(tmp_path):
    root = _make_root(tmp_path)
    result = kp.run_pipeline(root, now=NOW)
    assert result["ok"] is True
    assert list(result["stages"]) == list(kp.STAGES)
    assert result["audit"]["ok"] is True

    # 每阶段输入/输出可验
    c = result["stages"]["collect"]
    assert c["results_input"] == 2
    assert c["seed_input"] == 3
    assert c["new_seed"] == 3 and c["new_auto"] == 2 and c["new_total"] == 5
    v = result["stages"]["validate"]
    assert v["checked"] == 5 and v["rejected"] == 1 and v["review"] == 2
    assert v["valid"] == 4
    idx = result["stages"]["index"]
    assert idx["indexed_total"] == 1 and idx["terms"] > 0 and idx["changed"]
    assert result["stages"]["reuse"]["events_total"] == 0
    t = result["stages"]["retire"]
    assert t["retired"] == 1 and t["kept"] == 3  # 901 indexed + 2 条 review 未淘汰

    entries = _entries(root)
    assert set(entries) == {"K-SEED-901", "K-SEED-902", "K-SEED-903",
                            "K-AUTO-T-1047", "K-AUTO-T-1058"}
    fresh = entries["K-SEED-901"]
    expired = entries["K-SEED-902"]
    bad = entries["K-SEED-903"]
    auto = entries["K-AUTO-T-1058"]

    assert fresh["pipeline_state"] == "indexed"
    assert fresh["status"] == "admitted"
    assert expired["pipeline_state"] == "retired"
    assert expired["status"] == "retired"
    assert "ttl_expired" in expired["retire_reason"]
    assert bad["pipeline_state"] == "rejected"
    assert bad["status"] == "rejected"
    # 冷启动：自动抽取候选只到 validated，状态 review，不进索引
    assert auto["pipeline_state"] == "validated"
    assert auto["status"] == "review"
    index_payload = json.loads(
        (root / "knowledge" / "knowledge_index.json").read_text("utf-8"))
    assert "K-SEED-901" in index_payload["entries"]
    assert "K-AUTO-T-1058" not in index_payload["entries"]

    # 状态流转 100% 可追溯：每条流转带时间戳，且与全局 trace 逐条对齐
    trace_rows = [json.loads(line) for line in (
        root / "knowledge" / "state_transitions.jsonl").read_text("utf-8")
        .splitlines() if line.strip()]
    assert trace_rows, "全局状态流转日志为空"
    assert all(row["at"] for row in trace_rows)
    assert all(row["entry_id"] and row["stage"] for row in trace_rows)
    for entry in entries.values():
        for tr in entry["transitions"]:
            assert tr["at"] and tr["stage"] and "from" in tr and "to" in tr
    # 条目内流转数 == 全局 trace 行数
    total_local = sum(len(e["transitions"]) for e in entries.values())
    assert total_local == len(trace_rows)
    # 新鲜种子走 collect → validate → index 三段
    stages_901 = [t["stage"] for t in fresh["transitions"]]
    assert stages_901 == ["collect", "validate", "index"]
    # 过期种子额外走 retire，且带理由
    retire_tr = [t for t in expired["transitions"] if t["stage"] == "retire"]
    assert len(retire_tr) == 1 and "ttl_expired" in retire_tr[0]["reason"]
    # 每轮管线日志落盘
    log_rows = [json.loads(line) for line in (
        root / "knowledge" / "pipeline_log.jsonl").read_text("utf-8")
        .splitlines() if line.strip()]
    assert len(log_rows) == 1 and log_rows[0]["changed"] == result["changed"]


def test_reuse_stage_counts_and_skips_retired(tmp_path):
    root = _make_root(tmp_path)
    kp.run_pipeline(root, now=NOW)

    kp.record_reuse_event(root, "K-SEED-901", query="夜跑预检",
                          at="2026-12-19T01:00:00Z")
    kp.record_reuse_event(root, "K-SEED-902", query="过期知识",
                          at="2026-12-19T01:00:01Z")
    r2 = kp.run_pipeline(root, now="2026-12-19T01:00:05Z")
    assert r2["stages"]["reuse"]["events_new"] == 1
    assert r2["stages"]["reuse"]["skipped"] == 1
    entries = _entries(root)
    fresh = entries["K-SEED-901"]
    assert fresh["reuse_count"] == 1
    assert fresh["pipeline_state"] == "reused"
    assert fresh["last_used_at"] == "2026-12-19T01:00:00Z"
    reuse_tr = [t for t in fresh["transitions"] if t["stage"] == "reuse"]
    assert len(reuse_tr) == 1
    assert reuse_tr[0]["from"] == "indexed" and reuse_tr[0]["to"] == "reused"
    assert "夜跑预检" in reuse_tr[0]["reason"]
    # 已淘汰条目不累计复用
    assert entries["K-SEED-902"]["reuse_count"] == 0

    kp.record_reuse_event(root, "K-SEED-901", query="再复用一次",
                          at="2026-12-19T01:10:00Z")
    r3 = kp.run_pipeline(root, now="2026-12-19T01:10:05Z")
    assert r3["stages"]["reuse"]["events_new"] == 1
    fresh = _entries(root)["K-SEED-901"]
    assert fresh["reuse_count"] == 2
    assert fresh["pipeline_state"] == "reused"
    reuse_tr = [t for t in fresh["transitions"] if t["stage"] == "reuse"]
    assert [t["from"] for t in reuse_tr] == ["indexed", "reused"]


def test_ttl_retirement_all_expired_have_reason_and_no_false_retire(tmp_path):
    root = tmp_path / "data"
    seeds = [
        _seed_entry(id="K-OLD-1", created_at="2024-01-01T00:00:00Z",
                    ttl_days=30),
        _seed_entry(id="K-OLD-2", created_at="2025-06-01T00:00:00Z",
                    ttl_days=365),
        _seed_entry(id="K-FRESH-1", created_at="2026-12-18T00:00:00Z",
                    ttl_days=90),
        # 边界：正好今天到期 → 超/达到 TTL 视为到期
        _seed_entry(id="K-EDGE-1", created_at="2026-11-19T00:00:00Z",
                    ttl_days=30),
    ]
    _write_jsonl(root / "knowledge" / "seed" / "seed_entries.jsonl", seeds)

    result = kp.run_pipeline(root, now=NOW)
    entries = _entries(root)
    expired_ids = {"K-OLD-1", "K-OLD-2", "K-EDGE-1"}
    for eid in expired_ids:
        assert entries[eid]["pipeline_state"] == "retired", eid
        assert entries[eid]["status"] == "retired"
        assert entries[eid]["retire_reason"].strip()
        assert entries[eid]["retired_at"] == NOW
    assert entries["K-FRESH-1"]["pipeline_state"] == "indexed"
    assert "retire_reason" not in entries["K-FRESH-1"]
    # 所有过期条目 100% 进淘汰且带理由，且都出现在全局 trace 的 retire 行
    trace = [json.loads(l) for l in (
        root / "knowledge" / "state_transitions.jsonl").read_text("utf-8")
        .splitlines() if l.strip()]
    retired_rows = [r for r in trace if r["stage"] == "retire"]
    assert {r["entry_id"] for r in retired_rows} == expired_ids
    assert all(r["reason"].strip() and r["at"] for r in retired_rows)
    assert result["stages"]["retire"]["retired"] == 3
    assert result["stages"]["retire"]["kept"] == 1


def test_pipeline_is_idempotent_second_run_changed_zero(tmp_path):
    root = _make_root(tmp_path)
    first = kp.run_pipeline(root, now=NOW)
    assert first["changed"] > 0
    entries_path = root / "knowledge" / "knowledge_entries.jsonl"
    index_path = root / "knowledge" / "knowledge_index.json"
    entries_before = entries_path.read_text(encoding="utf-8")
    index_before = index_path.read_text(encoding="utf-8")
    trace_before = (root / "knowledge" / "state_transitions.jsonl") \
        .read_text(encoding="utf-8")

    second = kp.run_pipeline(root, now=NOW)
    assert second["changed"] == 0
    assert second["transitions"] == 0
    assert second["stages"]["collect"]["new_total"] == 0
    assert second["stages"]["validate"]["checked"] == 0
    assert second["stages"]["index"]["newly_indexed"] == 0
    assert second["stages"]["index"]["changed"] is False
    assert second["stages"]["reuse"]["updated"] == 0
    assert second["stages"]["retire"]["retired"] == 0
    assert entries_path.read_text(encoding="utf-8") == entries_before
    assert index_path.read_text(encoding="utf-8") == index_before
    assert (root / "knowledge" / "state_transitions.jsonl") \
        .read_text(encoding="utf-8") == trace_before


def test_counterexample_retire_without_reason_must_be_red():
    entry = kb.normalize_entry(_seed_entry(id="K-X-1"), now=NOW)
    entry["pipeline_state"] = "indexed"
    for bad_reason in ("", "   ", None):
        with pytest.raises(kp.PipelineError):
            kp.retire_entry(entry, bad_reason, now=NOW, run_id="r")
        assert entry["pipeline_state"] == "indexed"

    # 正例：有理由才能淘汰，且流转带理由
    trace: list[dict] = []
    kp.retire_entry(entry, "ttl_expired:test", now=NOW, run_id="r",
                    trace_rows=trace)
    assert entry["pipeline_state"] == "retired"
    assert trace[0]["reason"] == "ttl_expired:test"

    # 反证：若绕过理由校验直接写 retired，审计必须报红
    broken = copy.deepcopy(entry)
    broken["transitions"].append({
        "stage": "retire", "from": "indexed", "to": "retired",
        "at": NOW, "reason": "", "run_id": "broken"})
    audit = kp.audit_trace([broken])
    assert audit["ok"] is False
    assert "K-X-1" in audit["missing_reasons"]


def test_counterexample_missing_timestamp_must_be_red():
    entry = kb.normalize_entry(_seed_entry(id="K-X-2"), now=NOW)
    entry["transitions"] = [{"stage": "collect", "from": "", "to": "collected",
                             "at": "", "reason": "", "run_id": "r"}]
    audit = kp.audit_trace([entry])
    assert audit["ok"] is False
    assert "K-X-2" in audit["missing_timestamps"]