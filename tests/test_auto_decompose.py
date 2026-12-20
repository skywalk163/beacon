# -*- coding: utf-8 -*-
"""灯台 Beacon · P3-1 自动分解 tests（低风险直发 / 人审拦截 / 误拆自愈）。"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import auto_decompose as ad  # noqa: E402
from beacon import decomposer as dec  # noqa: E402
from beacon import dispatcher as disp  # noqa: E402
from beacon import goals  # noqa: E402

RULES = {
    "high": ["编译器核心", "main 分支", "删数据", "外发"],
    "low": ["docs", "文档", "测试", "tests"],
    "confidence_threshold": 0.8,
    "low_confidence": 0.9,
    "high_confidence": 0.95,
    "max_paths_per_draft": 12,
    "max_body_chars": 6000,
    "max_verify_commands": 3,
}


def _make_draft(drafts_dir, draft_id, body="", **fields):
    meta = {
        "id": draft_id, "goal_id": "G-0001", "title": f"草稿 {draft_id}",
        "repo": "beacon", "series": "", "priority": "P2",
        "needs": ["code"], "verify": "python -m pytest -q",
        "depends_on": [], "paths": ["docs/a.md"],
        "risk": "low", "confidence": "0.9", "approval": "auto_publish",
    }
    meta.update(fields)
    if meta.get("confidence") is None:
        meta.pop("confidence", None)
    path = Path(drafts_dir) / f"{draft_id}-草稿.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ad.dump_draft(meta, body), encoding="utf-8")
    return path


def _audit_actions(log_file):
    path = Path(log_file)
    if not path.exists():
        return []
    return [json.loads(line).get("action")
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


# -- 自动发布 -----------------------------------------------------------

def test_low_risk_auto_published_skip_human(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", body="正文保留\n",
                confidence="0.95", approval="auto_publish")
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert [x["draft_id"] for x in result["auto_published"]] == ["D-0001"]
    assert result["escalated"] == []
    assert result["healed"] == []
    draft = dec.load_draft(drafts, "D-0001")
    assert draft["approval"] == dec.APPROVAL_APPROVED
    assert float(draft["confidence"]) == 0.95
    # 写回不丢正文
    text = (drafts / "D-0001-草稿.md").read_text(encoding="utf-8")
    assert "正文保留" in text
    assert "auto_decompose.auto_publish" in _audit_actions(log)
    assert result["misdecompose_rate"] == 0.0


def test_auto_published_draft_enters_dispatcher(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", confidence="0.9")
    ad.process(drafts, rules=RULES, log_file=log)
    approved = disp.load_approved_drafts(drafts)
    assert [d["id"] for d in approved] == ["D-0001"]


def test_confidence_threshold_escalates_to_human(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", confidence="0.5")
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert result["auto_published"] == []
    assert result["escalated"][0]["draft_id"] == "D-0001"
    assert result["escalated"][0]["reason"] == "low_confidence"
    draft = dec.load_draft(drafts, "D-0001")
    assert draft["approval"] == dec.APPROVAL_PENDING
    assert any(h["draft_id"] == "D-0001" and h["reason"] == "low_confidence"
               for h in result["human_review"])
    assert "auto_decompose.escalate" in _audit_actions(log)


def test_threshold_from_rules_is_configurable(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", confidence="0.9")
    rules = {**RULES, "confidence_threshold": 0.95}
    result = ad.process(drafts, rules=rules, log_file=log)
    assert result["auto_published"] == []
    assert result["escalated"][0]["confidence"] == 0.9


# -- 人审拦截 -----------------------------------------------------------

def test_high_risk_never_auto_published(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", risk="high", confidence="0.99",
                approval="need_approval")
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert result["auto_published"] == []
    assert result["escalated"] == []
    assert result["human_review"][0]["reason"] == "high_risk"
    draft = dec.load_draft(drafts, "D-0001")
    assert draft["approval"] == dec.APPROVAL_PENDING


def test_high_risk_with_auto_publish_flag_is_blocked(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", risk="high", confidence="0.99",
                approval="auto_publish")
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert result["auto_published"] == []
    assert result["human_review"][0]["reason"] == "high_risk"
    assert dec.load_draft(drafts, "D-0001")["approval"] == \
        dec.APPROVAL_PENDING


def test_already_approved_valid_draft_untouched(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", approval="approved", confidence="0.9")
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert result["auto_published"] == []
    assert result["healed"] == []
    assert dec.load_draft(drafts, "D-0001")["approval"] == "approved"


# -- 误拆自愈 -----------------------------------------------------------

def test_self_heal_empty_verify(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", verify="")
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert result["auto_published"] == []
    assert result["healed"][0]["reasons"] == ["empty_verify"]
    assert dec.load_draft(drafts, "D-0001")["approval"] == \
        dec.APPROVAL_PENDING
    assert "auto_decompose.self_heal" in _audit_actions(log)


def test_self_heal_dependency_cycle(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", depends_on=["D-0002"])
    _make_draft(drafts, "D-0002", depends_on=["D-0001"])
    result = ad.process(drafts, rules=RULES, log_file=log)
    healed = {h["draft_id"]: h["reasons"] for h in result["healed"]}
    assert "dependency_cycle" in healed["D-0001"]
    assert "dependency_cycle" in healed["D-0002"]
    assert result["auto_published"] == []
    for did in ("D-0001", "D-0002"):
        assert dec.load_draft(drafts, did)["approval"] == \
            dec.APPROVAL_PENDING


def test_self_heal_self_dependency(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", depends_on=["D-0001"])
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert "dependency_cycle" in result["healed"][0]["reasons"]


def test_self_heal_unknown_dependency(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", depends_on=["D-9999"])
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert "unknown_dependency" in result["healed"][0]["reasons"]


def test_self_heal_too_large_paths_body_verify(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001",
                paths=[f"docs/{i}.md" for i in range(13)])
    _make_draft(drafts, "D-0002", body="x" * 6001)
    _make_draft(drafts, "D-0003",
                verify="pytest -q a; pytest -q b; pytest -q c; pytest -q d")
    result = ad.process(drafts, rules=RULES, log_file=log)
    healed = {h["draft_id"]: h["reasons"] for h in result["healed"]}
    assert "too_large_paths" in healed["D-0001"]
    assert "too_large_body" in healed["D-0002"]
    assert "too_large_verify" in healed["D-0003"]


def test_watchdog_self_heal_reverts_published_draft(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    # 已自动发布（approved）后被查出依赖环 → 看门狗回退人审并告警
    _make_draft(drafts, "D-0001", approval="approved",
                depends_on=["D-0002"])
    _make_draft(drafts, "D-0002", approval="approved",
                depends_on=["D-0001"])
    result = ad.watchdog_self_heal(drafts, rules=RULES, log_file=log)
    assert result["alerts"] == 2
    assert dec.load_draft(drafts, "D-0001")["approval"] == \
        dec.APPROVAL_PENDING
    assert "auto_decompose.self_heal" in _audit_actions(log)


def test_self_heal_skips_already_human_queued(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", approval="need_approval", verify="")
    result = ad.self_heal(drafts, rules=RULES, log_file=log)
    assert result["healed"] == []
    assert _audit_actions(log) == []


def test_self_heal_valid_draft_untouched(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", approval="approved")
    result = ad.self_heal(drafts, rules=RULES, log_file=log)
    assert result["healed"] == []


# -- 误拆率统计口径 ------------------------------------------------------

def test_misdecompose_rate_formula(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", confidence="0.95")     # 自动发布
    _make_draft(drafts, "D-0002", verify="")             # 误拆回退
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert len(result["auto_published"]) == 1
    assert len(result["healed"]) == 1
    assert result["attempted"] == 2
    assert result["misdecompose_rate"] == 0.5
    stats = result["misdecompose_stats"]
    assert stats["healed"] == 1
    assert stats["attempted"] == 2
    assert stats["rate"] == 0.5
    assert stats["target"] == 0.05
    assert "healed /" in stats["formula"]


def test_misdecompose_rate_zero_when_no_attempts(tmp_path):
    drafts = tmp_path / "drafts"
    drafts.mkdir()
    result = ad.process(drafts, rules=RULES, log_file=tmp_path / "b.log")
    assert result["attempted"] == 0
    assert result["misdecompose_rate"] == 0.0


# -- dry-run ------------------------------------------------------------

def test_dry_run_does_not_modify_files_or_log(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", confidence="0.95")
    _make_draft(drafts, "D-0002", verify="")
    result = ad.process(drafts, rules=RULES, log_file=log, apply=False)
    assert result["applied"] is False
    assert len(result["auto_published"]) == 1
    assert len(result["healed"]) == 1
    assert dec.load_draft(drafts, "D-0001")["approval"] == "auto_publish"
    assert dec.load_draft(drafts, "D-0002")["approval"] == "auto_publish"
    assert not log.exists()


# -- 配置升级 / decomposer 置信度 ----------------------------------------

def test_risk_rules_config_has_p3_fields():
    rules = ad.load_rules(ROOT / "config" / "risk_rules.yaml")
    assert rules["confidence_threshold"] == 0.8
    assert rules["low_confidence"] == 0.9
    assert rules["high_confidence"] == 0.95
    assert rules["max_paths_per_draft"] == 12
    assert rules["max_body_chars"] == 6000
    assert rules["max_verify_commands"] == 3
    # 原有风险关键词表保持兼容
    assert "编译器核心" in rules["high"]
    assert "docs" in rules["low"]


def test_missing_confidence_defaults_by_risk_level(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", confidence=None)  # low 默认 0.9
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert result["auto_published"][0]["confidence"] == 0.9
    assert dec.load_draft(drafts, "D-0001")["approval"] == "approved"


def test_default_low_confidence_below_threshold_escalates(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", confidence=None)
    rules = {**RULES, "low_confidence": 0.5}
    result = ad.process(drafts, rules=rules, log_file=log)
    assert result["auto_published"] == []
    assert result["escalated"][0]["confidence"] == 0.5
    assert dec.load_draft(drafts, "D-0001")["approval"] == "need_approval"


def test_explicit_confidence_clamped_to_unit_interval(tmp_path):
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", confidence="5.0")
    result = ad.process(drafts, rules=RULES, log_file=log)
    assert result["auto_published"][0]["confidence"] == 1.0


def test_default_rules_load_and_apply(tmp_path):
    """直接用仓内 config/risk_rules.yaml 跑一轮（含 confidence 阈值）。"""
    drafts = tmp_path / "drafts"
    log = tmp_path / "beacon.log"
    _make_draft(drafts, "D-0001", confidence=None)
    rules = ad.load_rules(ROOT / "config" / "risk_rules.yaml")
    result = ad.process(drafts, rules=rules, log_file=log)
    assert [x["draft_id"] for x in result["auto_published"]] == ["D-0001"]


# -- CLI ----------------------------------------------------------------

def test_cli_dry_run(tmp_path, capsys):
    drafts = tmp_path / "drafts"
    _make_draft(drafts, "D-0001", confidence="0.9")
    rc = ad.main(["--drafts", str(drafts), "--log-file",
                  str(tmp_path / "b.log"), "--dry-run"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["applied"] is False
    assert out["auto_published"][0]["draft_id"] == "D-0001"