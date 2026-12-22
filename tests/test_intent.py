# -*- coding: utf-8 -*-
"""T-1172 · V13 A-3 自然语言目标入口（意图→草稿，不消耗真 token）测试。

硬验收：
- 「帮我每天巡检三个仓的 CI」→ goal 草稿，字段与 `beacon add` CLI 逐字段一致（diff 为空）；
- 「建个财务对账应用」→ app 草稿，suggested_template 命中内置模板；
- LLM 不可用时规则兜底 100% 生效（0 异常）；
- 反证：解析结果字段与 CLI 不一致时测试必须红。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import apps  # noqa: E402
from beacon import goals  # noqa: E402
from beacon import intent  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm  # noqa: E402


def _model():
    return org_mod.load_org_config(root=str(ROOT))


def _run_cli_add(tmp_path: Path, draft: dict, cli_priority: str | None = None):
    goals_dir = tmp_path / "goals"
    goals_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update({"PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",
                "BEACON_DATA_ROOT": str(tmp_path)})
    cmd = [sys.executable, "-m", "beacon.cli", "add", draft["title"],
           "--priority", cli_priority or draft["priority"],
           "--deadline", draft["deadline"],
           "--owner", draft["owner"], "--body", draft["body"]]
    cp = subprocess.run(cmd, cwd=str(tmp_path), env=env, capture_output=True,
                        text=True, encoding="utf-8", errors="replace",
                        timeout=60)
    assert cp.returncode == 0, cp.stderr
    files = sorted(goals_dir.glob("G-*.md"))
    assert files, "CLI 未生成目标文件"
    meta, body = goals.parse_frontmatter(files[-1].read_text(encoding="utf-8"))
    return meta, body


def _draft_matches_cli(tmp_path: Path, draft: dict,
                       cli_priority: str | None = None) -> bool:
    meta, body = _run_cli_add(tmp_path, draft, cli_priority)
    return intent.goal_cli_diff(draft, meta, body) == {}


# ---------- 规则解析典型意图 ----------

def test_rule_parse_goal_ci_intent():
    text = "帮我每天巡检三个仓的 CI"
    it = intent.parse_intent(text)
    assert it["kind"] == "goal"
    assert it["source"] == "rule"
    assert "巡检三个仓的 CI" in it["title"]
    assert it["priority"] == "P2"
    assert "python" in it["needs"] and "pytest" in it["needs"]
    assert it["body"] == text
    assert it["suggested_template"] == ""


def test_rule_parse_app_intent_finance_template_hit(tmp_path):
    it = intent.parse_intent("建个财务对账应用")
    assert it["kind"] == "app"
    assert it["source"] == "rule"
    assert it["suggested_template"] == "tpl-finance-reconcile"
    assert intent.suggested_template_exists(it) is True
    draft = intent.to_app_draft(it)
    assert draft["template_ref"] == "tpl-finance-reconcile"
    assert "财务对账" in draft["name"]

    # 草稿可直接喂给 apps.create_app 实例化
    app = apps.create_app({"id": "u1", "org": "default", "team": "default",
                           "position": "owner"},
                          draft, perm, apps_dir=tmp_path / "apps",
                          model=_model(), log_file=tmp_path / "beacon.log")
    assert app["template_ref"] == "tpl-finance-reconcile"
    assert apps.template_field_diff(app, apps.get_template("tpl-finance-reconcile")) == {}


@pytest.mark.parametrize("text,expected", [
    ("建个研发巡检应用", "tpl-dev-inspect"),
    ("新建一个文档整理应用", "tpl-doc-organize"),
    ("做个财务对账应用", "tpl-finance-reconcile"),
])
def test_app_suggested_template_hits_builtin(text, expected):
    it = intent.parse_intent(text)
    assert it["kind"] == "app"
    assert it["suggested_template"] == expected
    assert intent.suggested_template_exists(it) is True


def test_workflow_kind_detected():
    it = intent.parse_intent("做一个发布流程编排工作流")
    assert it["kind"] == "workflow"
    assert it["source"] == "rule"


def test_priority_detection():
    assert intent.parse_intent("紧急修一下 CI")["priority"] == "P0"
    assert intent.parse_intent("尽快完成巡检")["priority"] == "P1"
    assert intent.parse_intent("有空整理文档")["priority"] == "P3"
    assert intent.parse_intent("每天巡检 CI")["priority"] == "P2"


def test_empty_text_rejected():
    with pytest.raises(intent.IntentError):
        intent.parse_intent("   ")


# ---------- 目标草稿与 beacon add CLI 逐字段一致 ----------

def test_goal_draft_fields_match_cli_add(tmp_path):
    it = intent.parse_intent("帮我每天巡检三个仓的 CI")
    draft = intent.to_goal_draft(it)
    assert set(draft) == set(intent.GOAL_DRAFT_FIELDS)
    assert draft["title"] and draft["priority"] == "P2"
    assert draft["deadline"] == "" and draft["owner"] == ""
    assert draft["auto_decompose"] is True
    meta, body = _run_cli_add(tmp_path, draft)
    diff = intent.goal_cli_diff(draft, meta, body)
    assert diff == {}, diff


def test_goal_draft_fields_match_cli_add_priority_and_owner(tmp_path):
    it = intent.parse_intent("尽快处理发布 P1")
    draft = intent.to_goal_draft(it)
    draft["owner"] = "alice"
    meta, body = _run_cli_add(tmp_path, draft)
    assert intent.goal_cli_diff(draft, meta, body) == {}


# ---------- LLM 注入 / mock / 降级 ----------

class _FakeLLM:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def chat(self, system, user):
        self.calls.append((system, user))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_llm_client_parses_json_and_marks_source_llm():
    reply = json.dumps({"kind": "goal", "title": "每周巡检发布分支",
                        "priority": "P1", "needs": ["python"],
                        "body": "每周巡检一次发布分支", "suggested_template": ""},
                       ensure_ascii=False)
    llm = _FakeLLM(reply)
    it = intent.parse_intent("随便说点什么", llm_client=llm)
    assert it["source"] == "llm"
    assert it["kind"] == "goal"
    assert it["title"] == "每周巡检发布分支"
    assert it["priority"] == "P1"
    assert it["needs"] == ["python"]
    assert llm.calls and llm.calls[0][1] == "随便说点什么"


def test_llm_reply_with_code_fence_and_dict():
    llm = _FakeLLM("```json\n{\"kind\": \"app\", \"title\": \"对账应用\"}\n```")
    it = intent.parse_intent("建个对账工具", llm_client=llm)
    assert it["source"] == "llm"
    assert it["suggested_template"] == "tpl-finance-reconcile"  # 空时按文本补模板
    dict_llm = _FakeLLM({"kind": "workflow", "title": "发布流程"})
    it2 = intent.parse_intent("做个发布流程", llm_client=dict_llm)
    assert it2["source"] == "llm" and it2["kind"] == "workflow"


def test_mock_llm_client_does_not_touch_network():
    it = intent.parse_intent("建个财务对账应用", llm_client="mock")
    assert it["source"] == "llm"
    assert it["kind"] == "app"
    assert it["suggested_template"] == "tpl-finance-reconcile"


@pytest.mark.parametrize("reply", [
    RuntimeError("网关挂了"),
    "not-json-at-all",
    json.dumps({"kind": "unknown", "title": "x"}),
    json.dumps({"kind": "goal", "title": ""}),
    "",
])
def test_llm_failure_or_bad_reply_falls_back_to_rule(reply):
    text = "帮我每天巡检三个仓的 CI"
    it = intent.parse_intent(text, llm_client=_FakeLLM(reply))
    assert it["source"] == "rule"
    assert it["kind"] == "goal"
    assert it["title"] == intent.parse_intent(text)["title"]


def test_callable_llm_client_supported():
    def fake(system, user):
        raise TimeoutError("timeout")
    it = intent.parse_intent("建个文档整理应用", llm_client=fake)
    assert it["source"] == "rule"
    assert it["kind"] == "app"


def test_default_parse_intent_never_uses_real_llm(monkeypatch):
    # 默认路径不调用 llm_client.chat；即使真实网关被 patch 成炸裂也不受影响
    from beacon import llm_client as llm_mod

    def _boom(*a, **k):
        raise AssertionError("默认意图解析不应调用真实 LLM 网关")
    monkeypatch.setattr(llm_mod, "chat", _boom)
    it = intent.parse_intent("帮我每天巡检三个仓的 CI")
    assert it["source"] == "rule"


def test_source_always_present_for_all_inputs():
    samples = ["帮我每天巡检三个仓的 CI", "建个财务对账应用",
               "做一个工作流", "随便一句话"]
    for s in samples:
        assert intent.parse_intent(s)["source"] in ("llm", "rule")
        assert intent.parse_intent(s, llm_client=_FakeLLM("oops"))["source"] in ("llm", "rule")


# ---------- 反证：草稿字段与 CLI 不一致，测试必须红 ----------

def test_counterproof_cli_field_mismatch_turns_red(tmp_path):
    it = intent.parse_intent("紧急处理发布 P0")
    draft = intent.to_goal_draft(it)
    assert draft["priority"] == "P0"

    # 基线：CLI 用草稿同字段创建 → 逐字段一致
    assert _draft_matches_cli(tmp_path / "ok", draft) is True

    # 反证：CLI 用 P2 创建而草稿写 P0 → diff 非空，「一致」断言必须变红
    with pytest.raises(AssertionError):
        assert _draft_matches_cli(tmp_path / "bad", draft,
                                  cli_priority="P2") is True
    meta, body = _run_cli_add(tmp_path / "diff", draft, cli_priority="P2")
    diff = intent.goal_cli_diff(draft, meta, body)
    assert "priority" in diff