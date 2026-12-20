# -*- coding: utf-8 -*-
"""T-1060 · W-1 夜跑自动落账接线 tests（llm_client usage → orchestrator → ledger → 晨报成本列）。

覆盖：
- llm_client.chat(return_usage=True) 暴露 usage（顶层 usage / choices[0].message.usage 两种形态）；
- 默认 return_usage=False 仍返回 str（向后兼容），旁路 capture_usage 仍可捕获；
- orchestrator 分解阶段捕获 usage → ledger.record_gateway_usage 落 card_usage（card_id/会话/model/ts）；
- ledger 路径缺省指向数据根 ledger.jsonl，BEACON_LEDGER_PATH 可覆盖；
- 晨报成本列真非空（有 usage）与无账本标「—」；
- 落账失败不阻断分解（仅审计告警，不进 errors）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import goals as goals_mod  # noqa: E402
from beacon import ledger  # noqa: E402
from beacon import llm_client  # noqa: E402
from beacon import orchestrator as orch  # noqa: E402

PLAN = [
    {"title": "补文档一", "verify": "python -m pytest -q tests/test_goals.py",
     "depends_on": [], "needs": ["code"], "paths": ["docs/a.md"],
     "body": "文档卡"},
    {"title": "补测试二", "verify": "python -m pytest -q tests/test_config.py",
     "depends_on": [], "needs": ["code"], "paths": ["tests/test_config.py"],
     "body": "测试卡"},
]

ENV = {"BEACON_LLM_KEY": "k-test", "BEACON_LLM_MODEL": "deepseek-chat"}


def _transport(*, prompt=1200, completion=300, model="deepseek-chat",
               message_usage=False, include_usage=True):
    """注入 8326 OpenAI 兼容网关形态响应（choices + usage）。"""
    def transport(url, payload, headers, timeout):
        assert "Authorization" in headers
        message = {"role": "assistant",
                   "content": json.dumps(PLAN, ensure_ascii=False)}
        usage = {"prompt_tokens": prompt,
                 "completion_tokens": completion,
                 "total_tokens": prompt + completion}
        data = {"id": "chatcmpl-t1060", "model": model,
                "choices": [{"index": 0, "message": message}]}
        if include_usage:
            if message_usage:
                message["usage"] = usage
            else:
                data["usage"] = usage
        return data
    return transport


class _Completed:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _IdleHive:
    """只空跑看门狗 task list 的 runner（本卡聚焦分解落账，不发卡）。"""

    def __init__(self):
        self.calls = []

    def __call__(self, cmd, cwd=None, timeout=120.0):
        self.calls.append(list(cmd))
        return _Completed(0, "[]", "")


class _GatewayHarness:
    """模拟 harness_client.decompose 的网关兜底：内部调 llm_client.chat。"""

    def __init__(self, transport=None):
        self.transport = transport or _transport()
        self.calls = 0

    def decompose(self, goal_text, context):
        self.calls += 1
        # 与 harness_client 的兜底调用同形：不显式传 return_usage
        return llm_client.chat("你是任务分解器。", goal_text, env=ENV,
                               transport=self.transport)


class _NoUsageHarness:
    def decompose(self, goal_text, context):
        return json.dumps(PLAN, ensure_ascii=False)


def _setup_root(tmp_path: Path) -> Path:
    root = tmp_path
    goals_mod.add_goal(root / "goals", "灯台夜跑目标", priority="P1",
                       owner="skywalk", body="验收：自动落账")
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "agents.csv").write_text(
        "name,host,mode,repos\nteleagent-win,win10,manual,beacon\n",
        encoding="utf-8")
    return root


def _config(root: Path) -> dict:
    # auto_decompose=False：本卡只验证分解→落账→晨报，不触发自动发布/派活
    return {"hive_dir": str(root / "hive"), "auto_decompose": False}


# -- llm_client usage 暴露 ---------------------------------------------------

def test_chat_return_usage_top_level():
    out = llm_client.chat("s", "u", env=ENV, transport=_transport(),
                          return_usage=True)
    assert isinstance(out, dict)
    assert json.loads(out["content"]) == PLAN
    usage = out["usage"]
    assert usage["prompt_tokens"] == 1200
    assert usage["completion_tokens"] == 300
    assert usage["total_tokens"] == 1500
    assert usage["model"] == "deepseek-chat"


def test_chat_return_usage_message_level():
    out = llm_client.chat("s", "u", env=ENV,
                          transport=_transport(prompt=80, completion=20,
                                               model="buddy/hy4flash-free",
                                               message_usage=True),
                          return_usage=True)
    assert out["usage"]["prompt_tokens"] == 80
    assert out["usage"]["completion_tokens"] == 20
    assert out["usage"]["model"] == "buddy/hy4flash-free"


def test_chat_default_returns_str_backward_compatible():
    out = llm_client.chat("s", "u", env=ENV, transport=_transport())
    assert isinstance(out, str)
    assert json.loads(out) == PLAN


def test_chat_missing_usage_returns_empty_usage():
    out = llm_client.chat("s", "u", env=ENV,
                          transport=_transport(include_usage=False),
                          return_usage=True)
    assert out["usage"] == {}
    assert json.loads(out["content"]) == PLAN


def test_capture_usage_collects_without_return_usage():
    with llm_client.capture_usage() as records:
        out = llm_client.chat("s", "u", env=ENV, transport=_transport())
    assert isinstance(out, str)
    assert len(records) == 1
    assert records[0]["usage"]["total_tokens"] == 1500
    assert records[0]["model"] == "deepseek-chat"


# -- orchestrator：分解 usage 自动落账 + 晨报成本列 --------------------------

def test_orchestrator_lands_decompose_usage_and_cost_column(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = _setup_root(tmp_path)
    result = orch.run_once(
        _config(root), root=root, harness=_GatewayHarness(),
        hive_runner=_IdleHive(), poster=lambda *a, **kw: {"id": "mem-x"},
        context_provider=lambda goal: {})

    assert result["errors"] == []
    decomposed = result["decompose"]["decomposed"]
    assert len(decomposed) == 1
    goal_id = decomposed[0]["goal_id"]
    assert decomposed[0]["usage_entries"] == 1

    # 缺省账本路径指向数据根 ledger.jsonl
    ledger_file = root / "ledger.jsonl"
    assert ledger_file.exists()
    entries = ledger.read_entries(ledger_file)
    usage_rows = [e for e in entries if e.get("kind") == "card_usage"]
    assert len(usage_rows) == 1
    row = usage_rows[0]
    assert row["card_id"] == goal_id
    assert row["session_id"] == f"decompose:{goal_id}"
    assert row["model"] == "deepseek-chat"
    assert row["agent"] == "beacon"
    assert row["source"] == "llm_gateway"
    assert row["input_tokens"] == 1200
    assert row["output_tokens"] == 300
    assert row["total_tokens"] == 1500
    assert row.get("ts")
    assert row.get("goal_id") == goal_id

    # 晨报成本列真非空：含 1500 token 与按单价算出的费用
    daily = (root / "reports" / "daily.md").read_text(encoding="utf-8")
    assert "## 成本列" in daily
    assert "1500" in daily
    assert goal_id in daily
    assert "0.0048" in daily  # 1200*2/1e6 + 300*8/1e6


def test_orchestrator_ledger_path_override_by_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = _setup_root(tmp_path)
    custom = tmp_path / "custom" / "my-ledger.jsonl"
    monkeypatch.setenv("BEACON_LEDGER_PATH", str(custom))
    result = orch.run_once(
        _config(root), root=root, harness=_GatewayHarness(),
        hive_runner=_IdleHive(), poster=lambda *a, **kw: {"id": "mem-x"},
        context_provider=lambda goal: {})
    assert result["errors"] == []
    assert custom.exists()
    assert not (root / "ledger.jsonl").exists()
    assert any(e.get("kind") == "card_usage"
               for e in ledger.read_entries(custom))


def test_orchestrator_ledger_failure_does_not_block_decompose(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = _setup_root(tmp_path)

    def _boom(*a, **kw):
        raise OSError("disk full (simulated)")

    monkeypatch.setattr(ledger, "record_gateway_usage", _boom)
    result = orch.run_once(
        _config(root), root=root, harness=_GatewayHarness(),
        hive_runner=_IdleHive(), poster=lambda *a, **kw: {"id": "mem-x"},
        context_provider=lambda goal: {})

    # 分解照常完成、草稿落盘，落账失败不计入 errors（不熔断）
    assert result["errors"] == []
    assert len(result["decompose"]["decomposed"]) == 1
    drafts = list((root / "drafts").glob("D-*.md"))
    assert len(drafts) == 2
    # 写审计告警（脱敏：不含任何密钥值）
    log_text = (root / "beacon.log").read_text(encoding="utf-8")
    assert "orchestrator.ledger_failed" in log_text
    assert "k-test" not in log_text
    # 晨报照常产出（无账本时成本列标「—」）
    daily = (root / "reports" / "daily.md").read_text(encoding="utf-8")
    assert "## 成本列" in daily
    assert "—" in daily


def test_orchestrator_no_ledger_marks_dash_in_cost_column(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = _setup_root(tmp_path)
    result = orch.run_once(
        _config(root), root=root, harness=_NoUsageHarness(),
        hive_runner=_IdleHive(), poster=lambda *a, **kw: {"id": "mem-x"},
        context_provider=lambda goal: {})
    assert result["errors"] == []
    assert not (root / "ledger.jsonl").exists()
    daily = (root / "reports" / "daily.md").read_text(encoding="utf-8")
    assert "## 成本列" in daily
    assert "—" in daily