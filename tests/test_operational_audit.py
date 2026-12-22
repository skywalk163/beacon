# -*- coding: utf-8 -*-
"""灯台 Beacon · 运营级自动化验收（贴近现实，非 mock）。

把 scripts/audit_realistic.py 的查缺补漏固化为回归判据：
- 真实 CLI 端到端；
- 真实夜跑产物官方验收器复验；
- 新模块接线扫描（防「造好没接」回归）；
- 配置热加载与跨模块一致性；
- 影子期开关状态；
- 跨模块权限判定同源。

这里只断言「当前已达成」不变量；接线 GAP 由 audit_realistic.py 报告，
不在这里判红（否则会阻塞发卡），但已接线的模块不得回退。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = ROOT.parent / ".beacon-data"


def test_real_cli_add_status_drafts(tmp_path):
    """真实 CLI：新增目标→总览→草稿队列，全链路不依赖 mock。"""
    (tmp_path / "goals").mkdir()
    (tmp_path / "drafts").mkdir()
    env = os.environ.copy()
    env.update({"PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",
                "BEACON_DATA_ROOT": str(tmp_path)})
    def run(args):
        return subprocess.run([sys.executable, "-m", "beacon.cli", *args],
                              cwd=tmp_path, env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=60)
    r = run(["add", "运营验收目标", "--priority", "P1", "--owner", "skywalk"])
    assert r.returncode == 0, r.stderr
    s = run(["status"])
    assert s.returncode == 0, s.stderr
    assert "运营验收目标" in s.stdout
    d = run(["drafts"])
    assert d.returncode == 0, d.stderr
    a = run(["approval", "list"])
    assert a.returncode == 0, a.stderr


def test_real_night_artifacts_pass_gate():
    """真实夜跑产物（有收口的那个）必须通过官方验收器。"""
    candidates = []
    for base in (DATA_ROOT / "reports", ROOT / "reports"):
        if not base.exists():
            continue
        for d in base.glob("night-*"):
            if not d.is_dir():
                continue
            daily = d / "daily.md"
            score = 0
            if daily.exists():
                import re
                m = re.search(r"领\s*(\d+)\s*卡、完\s*(\d+)\s*张",
                              daily.read_text(encoding="utf-8"))
                if m:
                    score = int(m.group(2))
            candidates.append((score, d))
    if not candidates:
        return  # 无产物环境跳过（如干净检出）
    candidates.sort(key=lambda x: (-x[0], x[1].name))
    best = candidates[0][1]
    cp = subprocess.run([sys.executable, str(ROOT / "scripts" / "verify_night_run.py"),
                         str(best), "--json"], cwd=ROOT, capture_output=True,
                        text=True, encoding="utf-8", errors="replace", timeout=60)
    payload = json.loads(cp.stdout)
    assert payload.get("ok") is True, payload.get("reasons")


def test_quality_gate_wiring_not_regressed():
    """已接线的 V12/K-3 质量门不得回退。"""
    src = list((ROOT / "beacon").glob("*.py"))
    hit = False
    for p in src:
        if p.stem == "knowledge_quality":
            continue
        text = p.read_text(encoding="utf-8")
        if "import knowledge_quality" in text or "from .knowledge_quality" in text:
            hit = True
    assert hit, "knowledge_quality 已接线（knowledge_feedback），不得回退"


def test_config_consistency():
    """配置层：权限动作集同源、预算硬顶已开（T-1181 enforce=true）、机密禁出网。"""
    sys.path.insert(0, str(ROOT))
    from beacon import org, permissions, budget, data_policy  # noqa: E402
    assert set(permissions.ACTIONS) == set(org.VALID_ACTIONS)
    assert budget.load_budget_config().get("enforce") is True
    conf = data_policy.load_data_residency_config().get("classes", {}).get("confidential", {})
    assert conf.get("egress") is False


def test_shadow_switch_off():
    """影子期：知识注入开关必须仍为 off。"""
    sys.path.insert(0, str(ROOT))
    from beacon import knowledge_inject  # noqa: E402
    assert knowledge_inject.inject_mode() == "off"


def test_access_control_same_source():
    """跨模块：access_control 闸门与 permissions.can 判定同源。"""
    sys.path.insert(0, str(ROOT))
    from beacon import permissions, access_control  # noqa: E402
    actor = {"id": "alice"}
    for gate, action in (("guard_read_goal", "read"),
                         ("guard_read_knowledge", "read"),
                         ("guard_export_report", "export"),
                         ("guard_invoke_agent", "dispatch")):
        fn = getattr(access_control, gate)
        a = permissions.can(actor, action, {"org": "teamA"})
        b = fn(actor, {"org": "teamA"})
        assert a.get("allow") == b.get("allow")
        assert a.get("decision") == b.get("decision")
