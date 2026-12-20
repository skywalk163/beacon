# -*- coding: utf-8 -*-
"""T-1087 · V12/K-1 知识产品模型与分类法（5 类）测试。

覆盖：
- 分类法 YAML 加载与 5 类定义齐全、schema 校验；空/坏配置回退默认不崩；
- 种子:自动配比默认 1:1 且可配置；
- 知识条目模型 CRUD（add/get/update/delete/find + JSONL 往返）；
- 从真 results 样本抽取候选 ≥3 类，候选 100% 带来源与置信度；
- 反证：破坏任一类定义（删类别/删关键词/删门槛），校验测试必须红。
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

TAXONOMY_PATH = ROOT / "config" / "knowledge_taxonomy.yaml"

# 真实 hive results 样本（取自 hive 协调仓 results/T-*.json 的 task/status/verify/
# changed_files/summary；summary 为原文摘录，非合成内容）
REAL_RESULTS = [
    {
        "task": "T-1047",
        "status": "done",
        "error": "",
        "verify": [{"cmd": "python -m pytest -q tests/test_night_run.py",
                    "code": 0}],
        "changed_files": ["docs/runbook.md", "tests/test_night_run.py"],
        "summary": (
            "# T-1047 完成汇报 · Z-1 定时器 RunNow 调 run_night.sh 完整链路\n"
            "- 触发方式：`Start-ScheduledTask -TaskName BeaconNightly`\n"
            "- 触发时间：`2026-12-18 11:48:48`（LastRunTime）\n"
            "- 任务结果：`LastTaskResult=0`\n"
            "- 产物目录清单：preflight.json、run_night.json、daily.md、"
            "hive_cards.json、hive_results/T-1013..T-1017.json、"
            "lightmem_records.json、verify.json、verify_nogateway.json。\n"
            "- verify.json：ok=true，claimed=5、done=5、failed=0，"
            "5 卡均 strong-pass，checks 全 true。"),
    },
    {
        "task": "T-1052",
        "status": "done",
        "error": "",
        "verify": [{"cmd": "python -m pytest -q tests/test_decompose_quality.py",
                    "code": 0}],
        "changed_files": ["beacon/auto_decompose.py",
                          "config/risk_rules.yaml",
                          "docs/quality.md"],
        "summary": (
            "T-1052 完成：O-5 分解质量攻坚。\n"
            "- 真实样本：G-0001 真实目标文本 + 2026-12-18 夜跑已发布 "
            "D-0001~D-0005，未伪造历史草稿。\n"
            "- 迭代：config/risk_rules.yaml 增加凭据/密钥类高风险词与 "
            "allowed_path_prefixes；auto_decompose.py 增加 validate_paths、"
            "build_quality_prompt、replay_with_quality_prompt。\n"
            "- 真实碰撞：D-0001 tests/test_preflight.py、D-0004 "
            "tests/test_approval.py 已存在；改前 5 草稿回放 healed 2/5=40%，"
            "旧 prompt lint 红；改后修正计划 0/4=0.0%，分类正确率 5/5=100%。\n"
            "- 反证：旧 prompt 回放必须红，空 verify/依赖环/13 路径粒度过大"
            "全部判非法。"),
    },
    {
        "task": "T-1053",
        "status": "done",
        "error": "",
        "verify": [{"cmd": "python -m pytest -q tests/test_security_audit.py",
                    "code": 0}],
        "changed_files": ["scripts/security_scan.py", "beacon/audit.py",
                          "docs/security.md"],
        "summary": (
            "T-1053 完成：O-6 全链路安全审计。\n"
            "- 新增 scripts/security_scan.py：正则 + 高熵令牌检测，命中非白名单泄漏"
            "退出码 1；tests/ 合成假值 fixture 显式标注 WHITELISTED 原因；"
            "输出掩码不回显完整密钥。\n"
            "- 新增 beacon/audit.py：只读汇总 orchestrator_state.json + "
            "beacon.log + git status，按自动写入白名单输出越界清单。\n"
            "- 新增 docs/security.md：五条治理逐条自证表；真结果：安全扫描"
            "疑似泄露 0、白名单命中均带原因、audit 干净工作区 0 越界。\n"
            "- 反证：合成泄漏样本命中、越界多源检测、熔断演练脱敏。"),
    },
    {
        "task": "T-1058",
        "status": "done",
        "error": "",
        "verify": [{"cmd": "python -m pytest -q tests/test_streak_live.py",
                    "code": 0}],
        "changed_files": ["tests/test_streak_live.py"],
        "summary": (
            "# T-1058 完成说明\n## 根因\n"
            "- tests/test_streak_live.py::_run_cli 用 subprocess.run(text=True) "
            "未指定编码：Windows GBK(CP936) 控制台下父进程按 GBK 严格解码子进程 "
            "UTF-8 中文 JSON → UnicodeDecodeError，3 个 CLI 用例在 win10 假红；"
            "macOS/Linux 默认 UTF-8 全绿。\n"
            "## 修改\n- _run_cli 增加 encoding=\"utf-8\", errors=\"replace\"，"
            "并注入 PYTHONUTF8=1 + PYTHONIOENCODING=utf-8。\n"
            "- 新增回归：模拟 GBK 控制台解码与真产物白名单。\n"
            "## 反证（去掉 encoding 参数必红）"),
    },
    {
        "task": "T-1059",
        "status": "done",
        "error": "",
        "verify": [{"cmd": "python -m pytest -q tests/test_security_audit.py",
                    "code": 0}],
        "changed_files": ["scripts/security_scan.py",
                          "tests/test_security_audit.py", "docs/security.md"],
        "summary": (
            "# T-1059 完成说明\n## 根因\n"
            "scripts/security_scan.py 高熵规则对所有 ≥24 位高熵 token 判 LEAK，"
            "未识别 hive result JSON 里的合法标识符字段：head(40位 git SHA) / "
            "lease_id(32位租约 ID) 等，导致 Windows 真值机产物误报 4 条 LEAK。\n"
            "## 修改\n- 新增 _context_whitelist_reason：JSON key 上下文 + 值形态"
            "双条件白名单；命中仍明示不静默忽略。\n"
            "- 新增 3 个用例：合成产物 0 LEAK、无 key 上下文仍 LEAK、"
            "把 sk- 假密钥塞进 head 字段仍报错。"),
    },
    {
        "task": "T-1080",
        "status": "done",
        "error": "",
        "verify": [{"cmd": "python -m pytest -q tests/test_credential_scope.py",
                    "code": 0}],
        "changed_files": ["config/credential_scope.yaml",
                          "beacon/credential.py",
                          "tests/test_credential_scope.py"],
        "summary": (
            "# T-1080 V11/P1-5 最小权限凭据改造（role-scoped）\n"
            "## 交付\n- config/credential_scope.yaml（新增）：凭据作用域配置"
            "（default_policy: deny）。lightmem_token 允许 roles=[operator, "
            "reviewer, finance] / positions=[lead, reviewer, finance]；"
            "viewer 不列入任何凭据（全部不可解析）；未列出凭据默认拒绝。\n"
            "- beacon/credential.py：新增 CredentialDenied；作用域加载与"
            "scope_allows 判定；拒绝 100% 写 credential.denied 脱敏审计；"
            "无 actor 旧调用保持 V10 语义并写 deprecated 审计。\n"
            "- 测试 34 passed；反证（故意放开 viewer→lightmem_token 必红）。"),
    },
]


def _sample_entry(**overrides) -> dict:
    base = {
        "id": "K-TEST-001",
        "category": "sop",
        "title": "示例 SOP 条目",
        "content": "照步骤执行：先预检再执行夜跑。",
        "source": "docs/runbook.md §1.3",
        "evidence": "runbook 原文：预检未通过立即退出。",
        "confidence": 0.9,
        "applicability": "beacon 夜跑启动流程",
        "status": "admitted",
        "origin": "manual_seed",
    }
    base.update(overrides)
    return base


def test_taxonomy_file_loads_five_categories_and_parses():
    taxonomy = kb.load_taxonomy(TAXONOMY_PATH)
    assert taxonomy.get("_source") == "file"
    cats = taxonomy["categories"]
    assert set(cats) == set(kb.CATEGORY_KEYS)
    assert len(cats) == 5
    for key in kb.CATEGORY_KEYS:
        cfg = cats[key]
        assert cfg["label"]
        assert cfg["description"]
        assert isinstance(cfg["keywords"], list) and cfg["keywords"]
        assert 0.0 <= float(cfg["confidence_threshold"]) <= 1.0
        assert set(cfg["required_fields"]) >= {"source", "evidence",
                                              "confidence",
                                              "applicability"}
    assert kb.validate_taxonomy(taxonomy) == []
    # 种子:自动配比默认 1:1
    assert kb.get_ratio(taxonomy) == {"seed": 1, "auto": 1}


def test_ratio_is_configurable():
    taxonomy = copy.deepcopy(kb.default_taxonomy())
    taxonomy["ratios"] = {"seed": 2, "auto": 1}
    assert kb.get_ratio(taxonomy) == {"seed": 2, "auto": 1}
    taxonomy["ratios"] = {"seed": 3, "auto": 2}
    assert kb.get_ratio(taxonomy) == {"seed": 3, "auto": 2}


def test_bad_or_empty_config_falls_back_to_default_without_crash(tmp_path):
    # 缺失文件
    missing = kb.load_taxonomy(tmp_path / "nope.yaml")
    assert missing["_source"] == "default"
    assert kb.validate_taxonomy(missing) == []
    assert set(missing["categories"]) == set(kb.CATEGORY_KEYS)

    # 空文件
    empty = tmp_path / "empty.yaml"
    empty.write_text("   \n", encoding="utf-8")
    got = kb.load_taxonomy(empty)
    assert got["_source"] == "default"

    # 坏配置：缺少类别 / 关键词为空 / 门槛非法
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "ratios:\n  seed: 1\n  auto: 1\ncategories:\n"
        "  sop:\n    label: SOP\n    description: x\n"
        "    keywords: []\n    confidence_threshold: 5\n",
        encoding="utf-8")
    got = kb.load_taxonomy(bad)
    assert got["_source"] == "default"
    assert got["_fallback_reason"]
    assert kb.validate_taxonomy(got) == []

    # 非 YAML 垃圾内容也不崩
    junk = tmp_path / "junk.yaml"
    junk.write_bytes(b"\xff\xfe\x00garbage[[[")
    got = kb.load_taxonomy(junk)
    assert got["_source"] == "default"


def test_validate_entry_schema_positive_and_negative():
    taxonomy = kb.load_taxonomy(TAXONOMY_PATH)
    good = _sample_entry()
    assert kb.validate_entry(good, taxonomy) == []
    # 缺四项必填/置信度越界/未知类别全部报错
    for field in ("source", "evidence", "confidence", "applicability"):
        broken = dict(good)
        broken.pop(field)
        assert f"missing:{field}" in kb.validate_entry(broken, taxonomy)
    assert "confidence_out_of_range" in kb.validate_entry(
        dict(good, confidence=1.2), taxonomy)
    assert "bad_confidence_type" in kb.validate_entry(
        dict(good, confidence="高"), taxonomy)
    errors = kb.validate_entry(dict(good, category="传说"), taxonomy)
    assert any(e.startswith("unknown_category:") for e in errors)


def test_entry_model_crud_and_jsonl_roundtrip(tmp_path):
    taxonomy = kb.load_taxonomy(TAXONOMY_PATH)
    path = tmp_path / "knowledge" / "entries.jsonl"
    store = kb.KnowledgeStore(path=path, taxonomy=taxonomy)
    added = store.add(_sample_entry(), now="2026-12-19T00:00:00Z")
    assert added["id"] == "K-TEST-001"
    assert added["created_at"] == "2026-12-19T00:00:00Z"
    assert added["reuse_count"] == 0

    # 重复 id 必须拒
    with pytest.raises(kb.KnowledgeError):
        store.add(_sample_entry())

    store.add(_sample_entry(
        id="K-TEST-002", category="failure_pattern",
        title="预检红灯模式", confidence=0.8,
        origin="auto_extract", status="review"))
    assert len(store.entries) == 2

    # find：类别/关键词/状态/最小置信度
    assert len(store.find(category="sop")) == 1
    assert len(store.find(query="预检")) == 2
    assert len(store.find(status="review")) == 1
    assert len(store.find(min_confidence=0.85)) == 1

    # update：改正文/置信度并写 updated_at；非法值必须拒
    updated = store.update("K-TEST-001", content="新正文：先预检再夜跑。",
                           confidence=0.95, now="2026-12-19T01:00:00Z")
    assert updated["content"].startswith("新正文")
    assert updated["updated_at"] == "2026-12-19T01:00:00Z"
    with pytest.raises(kb.KnowledgeError):
        store.update("K-TEST-001", confidence=9.9)

    # save → load 往返逐字段一致
    assert store.save() == 2
    reloaded = kb.KnowledgeStore.load(path, taxonomy=taxonomy)
    assert reloaded.get("K-TEST-001")["content"] == "新正文：先预检再夜跑。"
    assert reloaded.get("K-TEST-002")["status"] == "review"

    # delete
    assert store.delete("K-TEST-002") is True
    assert store.delete("K-TEST-002") is False
    assert len(store.entries) == 1
    with pytest.raises(KeyError):
        store.get("K-TEST-002")


def test_extract_candidates_from_real_results_covers_at_least_three_categories():
    taxonomy = kb.load_taxonomy(TAXONOMY_PATH)
    candidates = kb.extract_candidates(REAL_RESULTS, taxonomy,
                                       now="2026-12-19T00:00:00Z")
    assert len(candidates) >= 3, len(candidates)
    categories = {c.category for c in candidates}
    assert len(categories) >= 3, categories
    assert {"sop", "retrospective", "failure_pattern"} <= categories, categories
    for cand in candidates:
        data = cand.to_dict()
        assert kb.validate_entry(data, taxonomy) == [], data["id"]
        # 候选 100% 带来源与置信度
        assert data["source"].startswith("hive:results/T-")
        assert data["source"].endswith(".json")
        assert 0.0 <= float(data["confidence"]) <= 1.0
        assert data["evidence"].strip()
        assert data["applicability"].strip()
        assert data["origin"] == "auto_extract"
        # 冷启动：自动抽取候选一律 review，不直接入库
        assert data["status"] == "review"
    # 每个真实样本都有对应候选且来源保留真实 task id
    sources = {c.source for c in candidates}
    assert "hive:results/T-1058.json" in sources
    assert all(s.startswith("hive:results/") for s in sources)


def test_extract_candidates_skips_no_signal_and_accepts_directory(tmp_path):
    taxonomy = kb.load_taxonomy(TAXONOMY_PATH)
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    # 有信号的样本与无关键词样本
    (results_dir / "T-9001.json").write_text(json.dumps(
        REAL_RESULTS[3], ensure_ascii=False), encoding="utf-8")
    (results_dir / "T-9002.json").write_text(json.dumps(
        {"task": "T-9002", "status": "done", "summary": "无关键词的普通汇报"},
        ensure_ascii=False), encoding="utf-8")
    candidates = kb.extract_candidates(results_dir, taxonomy)
    assert [c.id for c in candidates] == ["K-AUTO-T-1058"]
    # 空目录 → 空列表不崩
    assert kb.extract_candidates(tmp_path / "missing", taxonomy) == []


def test_counterexample_breaking_one_category_definition_must_be_red():
    taxonomy = kb.load_taxonomy(TAXONOMY_PATH)
    assert kb.validate_taxonomy(taxonomy) == []

    # 破坏 1：删掉一类定义
    broken = copy.deepcopy(taxonomy)
    del broken["categories"]["sop"]
    errors = kb.validate_taxonomy(broken)
    assert "missing_category:sop" in errors

    # 破坏 2：关键词清空
    broken = copy.deepcopy(taxonomy)
    broken["categories"]["retrospective"]["keywords"] = []
    assert "bad_category_keywords:retrospective" in kb.validate_taxonomy(broken)

    # 破坏 3：置信度门槛越界
    broken = copy.deepcopy(taxonomy)
    broken["categories"]["failure_pattern"]["confidence_threshold"] = 2.5
    assert "bad_category_threshold:failure_pattern" in \
        kb.validate_taxonomy(broken)

    # 破坏 4：配比非法
    broken = copy.deepcopy(taxonomy)
    broken["ratios"]["seed"] = 0
    assert "bad_ratio:seed" in kb.validate_taxonomy(broken)