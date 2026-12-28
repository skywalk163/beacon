# -*- coding: utf-8 -*-
"""T-1333 · 影子期到期评估（只读）测试。

覆盖：到期 / 未到期 / 数据不足 / mock 不计 / 反证 / 只读 / 无密钥形态。
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "shadow_review.py"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import shadow_review as sr  # noqa: E402

BUDGET_YAML = """version: 1
enforce: {enforce}
unit: tokens
alert_threshold: 0.8
over_limit_ratio: 1.0
level: warning
shadow_log: reports/budget_shadow.jsonl
limits:
  goal:
    default: 200000
  team:
    default: 500000
  agent:
    default: 300000
"""

REAL_GATEWAY = "llm_url: http://127.0.0.1:8326/v1\nllm_model: real-model\n"
MOCK_GATEWAY = "llm_url: http://127.0.0.1:18099/v1\nllm_model: mock-chat\n"


def _make_root(tmp_path: Path, *, enforce: bool = False,
               gateway: str = REAL_GATEWAY) -> Path:
    root = tmp_path / "data"
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "reports").mkdir(parents=True, exist_ok=True)
    (root / "config" / "budget.yaml").write_text(
        BUDGET_YAML.format(enforce="true" if enforce else "false"),
        encoding="utf-8")
    (root / "beacon.yaml").write_text(gateway, encoding="utf-8")
    return root


def _ts(base: datetime, hours: float) -> str:
    return (base + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_budget(root: Path, rows: list[dict]) -> None:
    path = root / "reports" / "budget_shadow.jsonl"
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8")


def _write_knowledge(root: Path, rows: list[dict]) -> None:
    path = root / "reports" / "knowledge_inject_shadow.jsonl"
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8")


def _budget_row(ts: str, *, over: bool = False, **extra) -> dict:
    row = {"ts": ts, "kind": "budget_meter", "goal": "g", "team": "t",
           "agent": "a", "tokens_delta": 100, "over_limit": over,
           "action": "shadow_alert" if over else "ok",
           "warning_dimensions": [], "tripped": False}
    row.update(extra)
    return row


def _knowledge_row(ts: str, *, night: str, rate=0.01, candidates=True,
                   mode: str = "off", applied: bool = False, **extra) -> dict:
    row = {"ts": ts, "night": night, "mode": mode, "applied": applied,
           "query": "目标", "candidate_count": 2 if candidates else 0,
           "candidates": ([{"id": "K-SEED-001", "title": "t"},
                           {"id": "K-SEED-002", "title": "t2"}]
                          if candidates else []),
           "misdecompose_rate": rate}
    row.update(extra)
    return row


def _full_ready_logs(root: Path, *, hours: float = 336.0,
                     nights: int = 15, rate=0.01) -> datetime:
    """写入达到门槛的真实预算 + 知识日志；返回基准时间。"""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    _write_budget(root, [
        _budget_row(_ts(base, 0), over=False),
        _budget_row(_ts(base, hours), over=True),
    ])
    rows = []
    for day in range(nights):
        night = (base + timedelta(days=day)).strftime("%Y-%m-%d")
        rows.append(_knowledge_row(_ts(base, day * 24), night=night,
                                  rate=rate, candidates=True))
    # 保证日志首尾跨度覆盖 hours（默认 15 夜=336h）；夜标签按真实 ts 日期
    end_night = (base + timedelta(hours=hours)).strftime("%Y-%m-%d")
    rows.append(_knowledge_row(_ts(base, hours), night=end_night,
                              rate=rate, candidates=True))
    _write_knowledge(root, rows)
    return base


def _evaluate(root: Path, *, as_of: str = "2026-02-01T00:00:00Z",
              env: dict | None = None) -> dict:
    return sr.evaluate(root=root, as_of=as_of, env={} if env is None else env)


# ---------------------------------------------------------------------------
# 到期 / 未到期 / 数据不足 / mock 不计 / 反证
# ---------------------------------------------------------------------------

def test_到期且门槛满足_可进入放行评审(tmp_path):
    root = _make_root(tmp_path, enforce=False, gateway=REAL_GATEWAY)
    _full_ready_logs(root, hours=336.0, nights=15, rate=0.01)
    rep = _evaluate(root, as_of="2026-01-20T00:00:00Z")
    b, k = rep["budget_shadow"], rep["knowledge_inject"]
    assert rep["switches"]["budget"]["enforce"] is False
    assert rep["switches"]["knowledge_inject"]["mode"] == "off"
    assert b["expired"] is True and b["hours_accumulated"] >= 336.0
    assert b["remaining_hours"] == 0.0
    assert k["expired"] is True
    assert k["streak_nights"] >= k["min_nights"] == 14
    assert k["misdecompose_rate"] < 0.05
    assert k["misdecompose"]["sample_count"] > 0
    assert rep["conditions"]["expired"] is True
    assert rep["conditions"]["gateway_restored"] is True
    assert rep["conditions"]["missing"] == []
    assert rep["recommendation"]["code"] == "ready_for_release_review"
    assert rep["recommendation"]["human_approval_required"] is True
    assert rep["auto_switch_change"] is False and rep["read_only"] is True


def test_未到期_继续观察(tmp_path):
    root = _make_root(tmp_path, enforce=False, gateway=REAL_GATEWAY)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    _write_budget(root, [
        _budget_row(_ts(base, 0)),
        _budget_row(_ts(base, 100)),
    ])
    rows = []
    for day in range(3):
        night = (base + timedelta(days=day)).strftime("%Y-%m-%d")
        rows.append(_knowledge_row(_ts(base, day * 24), night=night, rate=0.0))
    _write_knowledge(root, rows)
    rep = _evaluate(root, as_of="2026-01-10T00:00:00Z")
    b, k = rep["budget_shadow"], rep["knowledge_inject"]
    assert b["hours_accumulated"] == 100.0
    assert b["expired"] is False
    assert abs(b["remaining_hours"] - 236.0) < 0.01
    assert k["hours_accumulated"] == 48.0
    assert k["remaining_hours"] == 288.0
    assert k["expired"] is False
    assert rep["conditions"]["expired"] is False
    assert rep["recommendation"]["code"] == "continue_observe"
    assert "未满 336h" in rep["recommendation"]["label"]


def test_数据不足_日志缺失需复跑(tmp_path):
    root = _make_root(tmp_path, enforce=False, gateway=REAL_GATEWAY)
    # 两个影子日志都不存在（reports 空）
    rep = _evaluate(root)
    assert rep["budget_shadow"]["exists"] is False
    assert rep["knowledge_inject"]["exists"] is False
    assert rep["conditions"]["expired"] is False
    assert rep["conditions"]["data_sufficient"] is False
    assert "budget_shadow_log_missing_or_empty" in rep["conditions"]["missing"]
    assert "knowledge_shadow_log_missing_or_empty" in rep["conditions"]["missing"]
    assert rep["recommendation"]["code"] == "insufficient_data_rerun"


def test_数据不足_无候选引用(tmp_path):
    root = _make_root(tmp_path, enforce=False, gateway=REAL_GATEWAY)
    _write_budget(root, [_budget_row("2026-01-01T00:00:00Z"),
                         _budget_row("2026-01-15T00:00:00Z")])
    _write_knowledge(root, [
        _knowledge_row("2026-01-01T00:00:00Z", night="2026-01-01",
                       candidates=False, rate=None),
    ])
    rep = _evaluate(root)
    assert rep["knowledge_inject"]["candidate_refs"] == 0
    assert "knowledge_no_candidate_refs" in rep["conditions"]["missing"]
    assert rep["recommendation"]["code"] == "insufficient_data_rerun"


def test_mock数据不计入影子时长也不可放行(tmp_path):
    root = _make_root(tmp_path, enforce=False, gateway=MOCK_GATEWAY)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    # 即便时间跨度 400h，mock 标记行一律不计
    _write_budget(root, [
        _budget_row(_ts(base, 0), model="mock-chat"),
        _budget_row(_ts(base, 400), model="mock-chat"),
    ])
    _write_knowledge(root, [
        _knowledge_row(_ts(base, 0), night="2026-01-01", model="mock-chat"),
        _knowledge_row(_ts(base, 400), night="2026-01-18", model="mock-chat"),
    ])
    rep = _evaluate(root, as_of="2026-03-01T00:00:00Z")
    b, k = rep["budget_shadow"], rep["knowledge_inject"]
    assert b["entries_total"] == 2 and b["mock_entries"] == 2
    assert b["real_entries"] == 0 and b["mock_only"] is True
    assert b["hours_accumulated"] == 0.0 and b["expired"] is False
    assert k["records_total"] == 2 and k["mock_records"] == 2
    assert k["real_records"] == 0 and k["mock_only"] is True
    assert k["hours_accumulated"] == 0.0 and k["expired"] is False
    assert rep["gateway"]["mock"] is True
    assert rep["gateway"]["restored"] is False
    assert "gateway_mock_not_calibratable" in rep["conditions"]["missing"]
    assert rep["recommendation"]["code"] == "insufficient_data_rerun"


def test_反证_误拆率达到5pct不可放行(tmp_path):
    root = _make_root(tmp_path, enforce=False, gateway=REAL_GATEWAY)
    _full_ready_logs(root, hours=336.0, nights=15, rate=0.05)  # 严格<5%，等于也红
    rep = _evaluate(root, as_of="2026-01-20T00:00:00Z")
    k = rep["knowledge_inject"]
    assert k["expired"] is True
    assert k["misdecompose_rate"] == 0.05
    assert k["misdecompose"]["ok"] is False
    assert k["misdecompose"]["over_threshold_count"] > 0
    assert rep["conditions"]["expired"] is True
    assert rep["recommendation"]["code"] != "ready_for_release_review"
    assert rep["recommendation"]["code"] == "insufficient_data_rerun"


def test_反证_连续夜数不足14不可放行(tmp_path):
    root = _make_root(tmp_path, enforce=False, gateway=REAL_GATEWAY)
    _full_ready_logs(root, hours=336.0, nights=13, rate=0.01)
    rep = _evaluate(root, as_of="2026-01-20T00:00:00Z")
    k = rep["knowledge_inject"]
    assert k["expired"] is True
    assert k["streak_nights"] < 14
    assert k["nights_criterion_ok"] is False
    assert rep["recommendation"]["code"] == "insufficient_data_rerun"


def test_反证_到期但缺误拆样本不可放行(tmp_path):
    root = _make_root(tmp_path, enforce=False, gateway=REAL_GATEWAY)
    _full_ready_logs(root, hours=336.0, nights=15, rate=None)
    rep = _evaluate(root, as_of="2026-01-20T00:00:00Z")
    k = rep["knowledge_inject"]
    assert k["expired"] is True
    assert k["misdecompose"]["sample_count"] == 0
    assert k["misdecompose"]["ok"] is None
    assert rep["recommendation"]["code"] == "insufficient_data_rerun"


def test_预算已enforce时只评估知识注入且如实反映当前开关(tmp_path):
    root = _make_root(tmp_path, enforce=True, gateway=MOCK_GATEWAY)
    rep = _evaluate(root)
    assert rep["switches"]["budget"]["enforce"] is True
    assert rep["switches"]["budget"]["mode"] == "enforce"
    assert rep["required_shadow_switches"] == ["knowledge_inject"]
    assert rep["recommendation"]["code"] == "insufficient_data_rerun"


# ---------------------------------------------------------------------------
# 只读保证 / 无密钥形态 / CLI
# ---------------------------------------------------------------------------

def _snapshot(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            stat = p.stat()
            out[str(p.relative_to(root))] = (
                stat.st_size, stat.st_mtime_ns, p.read_bytes())
    return out


def test_脚本全程只读_不改配置不改env不落盘(tmp_path):
    root = _make_root(tmp_path, enforce=False, gateway=REAL_GATEWAY)
    _full_ready_logs(root, hours=336.0, nights=15, rate=0.01)
    before = _snapshot(root)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("BEACON_", "KNOWLEDGE_INJECT"))}
    env.update({"PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
                "KNOWLEDGE_INJECT_ENABLED": "off"})
    cp = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root),
                         "--as-of", "2026-01-20T00:00:00Z", "--json"],
                        cwd=str(ROOT), env=env, capture_output=True,
                        text=True, encoding="utf-8", timeout=60)
    assert cp.returncode == 0, cp.stderr
    payload = json.loads(cp.stdout)
    assert payload["read_only"] is True
    assert payload["auto_switch_change"] is False
    after = _snapshot(root)
    assert after == before, "只读脚本不得修改/新增/删除任何文件"
    # 源码静态约束：不写文件、不改环境、不自动改开关
    src = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {
                    "write_text", "write_bytes", "mkdir", "unlink", "rename",
                    "touch", "open", "putenv", "unsetenv"}, (
                    f"禁止写/改环境操作: {node.func.attr}")
            if isinstance(node.func, ast.Name):
                assert node.func.id not in {"open", "exec", "eval"}
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Attribute):
                    assert target.value.attr != "environ"


def test_文本输出与JSON均不含密钥形态(tmp_path):
    secret = "sk-THIS_IS_A_SECRET_123456"
    root = _make_root(
        tmp_path, enforce=False,
        gateway=("llm_url: http://alice:" + secret +
                 "@127.0.0.1:8326/v1?api_key=" + secret +
                 "\nllm_model: real-model\n"))
    _full_ready_logs(root, hours=336.0, nights=15, rate=0.01)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("BEACON_", "KNOWLEDGE_INJECT"))}
    env.update({"PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    outputs = []
    for mode in (["--json"], []):
        cp = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root),
                             "--as-of", "2026-01-20T00:00:00Z", *mode],
                            cwd=str(ROOT), env=env, capture_output=True,
                            text=True, encoding="utf-8", timeout=60)
        assert cp.returncode == 0, cp.stderr
        outputs.append(cp.stdout)
    for out in outputs:
        assert secret not in out
        assert "sk-THIS" not in out
        assert "Bear" + "er" not in out
        assert "api_key=" not in out
        assert "alice" not in out


def test_CLI非法as_of返回2(tmp_path):
    root = _make_root(tmp_path)
    cp = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root),
                         "--as-of", "not-a-date"],
                        cwd=str(ROOT), capture_output=True, text=True,
                        encoding="utf-8", timeout=60,
                        env={**os.environ, "PYTHONUTF8": "1",
                             "PYTHONDONTWRITEBYTECODE": "1"})
    assert cp.returncode == 2
    assert "as-of" in cp.stderr


# ---------------------------------------------------------------------------
# T-1349：示例配置不得当作真实网关恢复 / 复跑记录如实
# ---------------------------------------------------------------------------

def test_无真实beacon_yaml时示例配置不算网关恢复(tmp_path):
    """数据根与仓库均无 beacon.yaml 时，回退 beacon.example.yaml 不得报 restored=true。"""
    root = tmp_path / "data_no_gateway"
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "reports").mkdir(parents=True, exist_ok=True)
    (root / "config" / "budget.yaml").write_text(
        BUDGET_YAML.format(enforce="false"), encoding="utf-8")
    # 不写 beacon.yaml / config/beacon.yaml，强制回退到 config/beacon.example.yaml
    rep = _evaluate(root)
    gw = rep["gateway"]
    assert gw["source_is_example"] is True
    assert gw["restored"] is False
    assert "gateway_config_is_example" in gw["reasons"]
    assert "gateway_config_missing_or_example" in rep["conditions"]["missing"]
    assert "gateway_not_restored" in rep["conditions"]["missing"]
    assert rep["recommendation"]["code"] == "insufficient_data_rerun"
    assert rep["read_only"] is True and rep["auto_switch_change"] is False


def test_复跑记录保留历史数字并如实记录no_go():
    doc = (ROOT / "docs" / "shadow-review-20261226.md").read_text(encoding="utf-8")
    # 历史快照数字不得被改写
    for token in ("85.09", "250.91", "4/14", "333", "999", "mock-chat"):
        assert token in doc
    # 2026-12-28 T-1349 复跑记录：如实 no-go，未改开关/阈值
    assert "2026-12-28" in doc and "T-1349" in doc
    assert "insufficient_data_rerun" in doc
    assert "no-go" in doc
    assert "未改任何开关" in doc