# -*- coding: utf-8 -*-
"""T-1086 · V12/K-0 种子知识人工录入（冷启动 ≥20 条）。

覆盖：
- 种子条目 schema 校验（必填字段/类型/置信度区间/唯一 id）；
- 数量 ≥20、类别覆盖 ≥3 类、来源与适用范围 100% 完整且可回查；
- 冷启动策略断言：自动抽取条目 100% 进复核队列、自动入库率 0；
- 反证：删掉一条来源字段（或证据/适用范围/置信度）schema 测试必须红。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = ROOT / "knowledge" / "seed" / "seed_entries.jsonl"
README_PATH = ROOT / "knowledge" / "seed" / "README.md"

REQUIRED_FIELDS = ("id", "category", "title", "content", "source",
                   "evidence", "confidence", "applicability",
                   "status", "origin")
CATEGORIES = ("sop", "retrospective", "failure_pattern", "best_practice",
              "decision_record")
VALID_STATUSES = ("candidate", "review", "admitted", "rejected", "retired")
VALID_ORIGINS = ("manual_seed", "auto_extract")

# 冷启动策略契约（与 knowledge/seed/README.md 一致）
COLD_START_POLICY = {
    "auto_extract_review_rate": 1.0,   # 自动抽取进复核队列率 100%
    "auto_extract_auto_admit_rate": 0.0,  # 自动入库率 0
}


def load_seed_entries(path: Path = SEED_PATH) -> list[dict]:
    entries: list[dict] = []
    text = path.read_text(encoding="utf-8")
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:  # pragma: no cover - 报错信息带行号
            raise AssertionError(f"第 {lineno} 行不是合法 JSON：{exc}") from exc
        assert isinstance(entry, dict), f"第 {lineno} 行不是 JSON 对象"
        entries.append(entry)
    return entries


def validate_seed_entry(entry: dict, seen_ids: set | None = None) -> list[str]:
    """校验单条种子条目；返回错误码列表，空列表 = 合法。"""
    errors: list[str] = []
    if not isinstance(entry, dict):
        return ["not_object"]
    for field in REQUIRED_FIELDS:
        value = entry.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            errors.append(f"missing:{field}")
    if entry.get("category") not in CATEGORIES:
        errors.append(f"bad_category:{entry.get('category')!r}")
    if "confidence" in entry:
        conf = entry.get("confidence")
        if isinstance(conf, bool) or not isinstance(conf, (int, float)):
            errors.append("bad_confidence_type")
        elif not (0.0 <= float(conf) <= 1.0):
            errors.append("confidence_out_of_range")
    if entry.get("status") not in VALID_STATUSES:
        errors.append(f"bad_status:{entry.get('status')!r}")
    if entry.get("origin") not in VALID_ORIGINS:
        errors.append(f"bad_origin:{entry.get('origin')!r}")
    entry_id = str(entry.get("id") or "").strip()
    if entry_id and not entry_id.startswith("K-SEED-"):
        errors.append("bad_id_prefix")
    if seen_ids is not None and entry_id:
        if entry_id in seen_ids:
            errors.append(f"duplicate_id:{entry_id}")
    return errors


def cold_start_route(entry: dict) -> str:
    """冷启动路由契约：自动抽取一律 review；人工种子校验通过才 admit。"""
    if entry.get("origin") == "auto_extract":
        return "review"
    return "admit" if not validate_seed_entry(entry) else "reject"


def test_seed_count_at_least_20_and_unique_ids():
    entries = load_seed_entries()
    assert len(entries) >= 20, f"种子条目不足 20 条：{len(entries)}"
    ids = [e.get("id") for e in entries]
    assert len(ids) == len(set(ids)), "种子条目 id 重复"
    seen: set = set()
    for entry in entries:
        errors = validate_seed_entry(entry, seen_ids=seen)
        assert errors == [], (entry.get("id"), errors)
        seen.add(entry["id"])


def test_category_coverage_at_least_3():
    entries = load_seed_entries()
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry["category"]] = counts.get(entry["category"], 0) + 1
    assert len(counts) >= 3, counts
    # 五类产品模型全部有种子样本
    assert set(counts) == set(CATEGORIES), counts
    assert all(n >= 1 for n in counts.values())


def test_every_entry_has_source_evidence_applicability_and_valid_confidence():
    entries = load_seed_entries()
    for entry in entries:
        assert str(entry.get("source", "")).strip(), entry.get("id")
        assert str(entry.get("evidence", "")).strip(), entry.get("id")
        assert str(entry.get("applicability", "")).strip(), entry.get("id")
        conf = entry.get("confidence")
        assert isinstance(conf, (int, float)) and not isinstance(conf, bool)
        assert 0.0 <= float(conf) <= 1.0
        assert entry.get("origin") == "manual_seed"
        assert entry.get("status") == "admitted"


def test_sources_are_traceable_to_real_repo_files():
    """来源必须可回查到仓内真实文件（不编造来源）。"""
    entries = load_seed_entries()
    for entry in entries:
        source = str(entry["source"])
        ref = source.split("；")[0].strip()
        path_token = ref.split()[0].split("§")[0].strip()
        if path_token.endswith("::"):
            path_token = path_token[:-2]
        if path_token.endswith(".py") or path_token.endswith(".md") \
                or path_token.endswith(".yaml"):
            assert (ROOT / path_token).exists(), (entry["id"], path_token)
        elif path_token.startswith("beacon/") and "::" in source:
            module = path_token.split("::")[0]
            assert (ROOT / module).exists(), (entry["id"], module)


@pytest.mark.parametrize("field", ["source", "evidence", "applicability",
                                   "confidence", "content"])
def test_counterexample_removing_required_field_must_be_red(field):
    """反证：删掉任一条来源/必填字段，schema 校验必须红。"""
    entries = load_seed_entries()
    broken = copy.deepcopy(entries[0])
    broken.pop(field)
    errors = validate_seed_entry(broken)
    assert f"missing:{field}" in errors, (field, errors)
    # 真实种子库本身全部合法（正例）
    assert validate_seed_entry(entries[0]) == []


def test_counterexample_bad_confidence_and_bad_category_must_be_red():
    base = copy.deepcopy(load_seed_entries()[0])
    out_of_range = dict(base, confidence=1.5)
    assert "confidence_out_of_range" in validate_seed_entry(out_of_range)
    negative = dict(base, confidence=-0.1)
    assert "confidence_out_of_range" in validate_seed_entry(negative)
    bad_cat = dict(base, category="传说")
    assert any(e.startswith("bad_category:") for e in validate_seed_entry(bad_cat))
    dup = validate_seed_entry(base, seen_ids={base["id"]})
    assert f"duplicate_id:{base['id']}" in dup


def test_cold_start_policy_auto_extract_100pct_review_zero_auto_admit():
    """冷启动策略：自动抽取条目 100% 进复核队列、0 条自动入库。"""
    entries = load_seed_entries()
    # 种子库中不允许出现自动抽取条目绕过复核直接入库
    assert all(e["origin"] == "manual_seed" for e in entries)
    assert all(cold_start_route(e) == "admit" for e in entries)

    # 合成 6 条自动抽取候选（字段合法，但冷启动期仍必须全部 review）
    auto_candidates = []
    for idx in range(6):
        sample = copy.deepcopy(entries[idx])
        sample["id"] = f"K-AUTO-{idx:03d}"
        sample["origin"] = "auto_extract"
        sample["status"] = "candidate"
        auto_candidates.append(sample)

    routes = [cold_start_route(c) for c in auto_candidates]
    review_rate = routes.count("review") / len(routes)
    auto_admit_rate = sum(1 for r in routes if r == "admit") / len(routes)
    assert review_rate == COLD_START_POLICY["auto_extract_review_rate"] == 1.0
    assert auto_admit_rate == COLD_START_POLICY["auto_extract_auto_admit_rate"] == 0.0
    # 非法自动抽取条目也不得入库（reject 或 review，绝不 admit）
    broken_auto = dict(auto_candidates[0], source="")
    assert cold_start_route(broken_auto) in ("review", "reject")


def test_readme_documents_fields_categories_and_cold_start_policy():
    text = README_PATH.read_text(encoding="utf-8")
    for field in REQUIRED_FIELDS:
        assert field in text, f"README 缺少字段定义：{field}"
    for cat in CATEGORIES:
        assert cat in text, f"README 缺少类别定义：{cat}"
    assert "100%" in text and "0" in text
    assert "复核队列" in text and "自动入库" in text