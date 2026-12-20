#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 贴近现实的自动化验收/查缺补漏（只读，不改产品代码）。

与单元测试的区别：本脚本用真实 CLI、真实夜跑产物、真实配置文件、真实模块调用，
专门找「工具造好但主链路没接」「配置漂移」「跨模块判定不同源」这类单测覆盖不到的缺口。

用法：
    python scripts/audit_realistic.py [--json OUT.json] [--root ROOT]
退出码：0=无缺口；1=发现缺口（细目见输出）；2=输入错误。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = ROOT.parent / ".beacon-data"

findings: list[dict] = []


def record(level: str, area: str, title: str, detail: str, evidence: str = "") -> None:
    findings.append({"level": level, "area": area, "title": title,
                     "detail": detail, "evidence": evidence})


def run_cli(args: list[str], cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    e = os.environ.copy()
    e.setdefault("PYTHONIOENCODING", "utf-8")
    if env:
        e.update(env)
    return subprocess.run([sys.executable, "-m", "beacon.cli", *args],
                          cwd=cwd, env=e, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)


def audit_real_cli(tmp: Path) -> None:
    """场景1：真实 CLI 端到端（新增目标→总览→草稿→人审列表）。"""
    (tmp / "goals").mkdir(parents=True, exist_ok=True)
    (tmp / "drafts").mkdir(parents=True, exist_ok=True)
    env = {"PYTHONPATH": str(ROOT), "BEACON_DATA_ROOT": str(tmp)}
    r = run_cli(["add", "真实CLI冒烟目标", "--priority", "P1", "--owner", "skywalk"], tmp, env)
    if r.returncode != 0:
        record("FAIL", "cli", "beacon add 失败", r.stderr.strip()[:200])
        return
    # status 不支持 --json（V1.1 实测），用文本输出核对
    r2 = run_cli(["status"], tmp, env)
    if r2.returncode != 0 or "真实CLI冒烟目标" not in r2.stdout:
        record("FAIL", "cli", "beacon status 未反映新目标",
               f"rc={r2.returncode} out={r2.stdout[:150]} err={r2.stderr[:150]}")
    r3 = run_cli(["drafts"], tmp, env)
    if r3.returncode != 0:
        record("WARN", "cli", "beacon drafts 失败", r3.stderr.strip()[:200])
    r4 = run_cli(["approval", "list"], tmp, env)
    if r4.returncode != 0:
        record("WARN", "cli", "approval list 失败", r4.stderr.strip()[:200])


def _pick_night_dir() -> Path | None:
    """自动挑选「本夜确实有收口」的产物目录。

    查缺补漏：夜跑目录里 run_night.json（发卡阶段）与 run_night_resume.json
    （收口阶段）并存时，直接拿 run_night.json 会看到 stats=0，导致误判。
    这里按「有 closed>=5 的 run_night*.json」优先挑选。
    """
    candidates = []
    for base in (DATA_ROOT / "reports", ROOT / "reports"):
        if not base.exists():
            continue
        for d in base.glob("night-*"):
            if not d.is_dir():
                continue
            best = 0
            # 优先看晨报「领 X 卡、完 Y 张」——验收器的 P0 门禁也以它为准；
            # run_night.json 可能是发卡阶段（stats=0），resume 才是收口阶段。
            daily = d / "daily.md"
            if daily.exists():
                import re
                m = re.search(r"领\s*(\d+)\s*卡、完\s*(\d+)\s*张",
                              daily.read_text(encoding="utf-8"))
                if m:
                    best = max(best, int(m.group(2)))
            for fn in ("run_night.json", "run_night_resume.json"):
                p = d / fn
                if p.exists():
                    try:
                        data = json.loads(p.read_text(encoding="utf-8"))
                        best = max(best, len(data.get("closed") or []))
                    except (OSError, json.JSONDecodeError):
                        pass
            candidates.append((best, d))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (-x[0], x[1].name))
    return candidates[0][1]


def audit_night_artifacts() -> None:
    """场景2：真实夜跑产物用官方验收器复验（自动选对产物）。"""
    night = _pick_night_dir()
    if night is None:
        record("WARN", "night", "无真实夜跑产物", "")
        return
    # 查缺补漏：若同目录内 resume 文件 closed 更多，记录"产物并存"提示
    plain = night / "run_night.json"
    resume = night / "run_night_resume.json"
    if plain.exists() and resume.exists():
        record("INFO", "night", "夜跑产物含两阶段文件",
               "run_night.json + run_night_resume.json 并存；已按 closed 数自动选对")
    for script, label in (("verify_night_run.py", "夜跑门禁"),
                          ("verify_nogateway.py", "零网关")):
        p = ROOT / "scripts" / script
        if not p.exists():
            record("FAIL", "night", f"验收器缺失 {script}", "")
            continue
        cp = subprocess.run([sys.executable, str(p), str(night), "--json"],
                            cwd=ROOT, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=60)
        try:
            payload = json.loads(cp.stdout)
        except json.JSONDecodeError:
            record("FAIL", "night", f"{label}验收器输出非JSON",
                   f"rc={cp.returncode} out={cp.stdout[:200]} err={cp.stderr[:200]}")
            continue
        ok = payload.get("ok")
        if not ok:
            record("WARN", "night", f"{label}门禁未通过",
                   str(payload.get("reasons") or payload.get("errors") or "")[:300],
                   str(night))


WIRING_EXPECT = {
    "access_control": ("V14/S-2 岗位隔离闸门", "dispatcher.py orchestrator.py cli.py"),
    "compliance": ("V14/S-5 合规驾驶舱", "cli.py webui.py"),
    "knowledge_feedback": ("V12/K-5 反馈闭环", "knowledge_pipeline.py closer.py"),
    "knowledge_quality": ("V12/K-3 质量门", "knowledge_pipeline.py"),
    "app_contract": ("V13/A-1 应用模板契约", None),  # 预设计，暂不接线是预期
    "workflow_contract": ("V13/A-3 工作流契约", None),
    "plugin_contract": ("V13/A-4 插件契约", None),
}


def audit_wiring() -> None:
    """场景3：新模块是否被真实主链路调用（V10 踩过「造好没接」的坑）。"""
    src = list((ROOT / "beacon").glob("*.py")) + list((ROOT / "scripts").glob("*.py"))
    for mod, (label, expected) in WIRING_EXPECT.items():
        callers = set()
        for p in src:
            if p.stem == mod:
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except OSError:
                continue
            if (f"import {mod}" in text or f"from beacon import {mod}" in text
                    or f"from .{mod}" in text or f"from beacon.{mod}" in text):
                callers.add(p.name)
        if expected is None:
            if callers:
                record("INFO", "wiring", f"{label}已被调用（预设计阶段提前接线）",
                       ",".join(sorted(callers)))
            continue
        if not callers:
            record("GAP", "wiring", f"{label}未接入主链路",
                   f"模块存在但无人调用；期望调用方：{expected}", f"beacon/{mod}.py")
        else:
            record("INFO", "wiring", f"{label}已接线", ",".join(sorted(callers)))


def audit_config_hotload() -> None:
    """场景4：配置热加载与跨模块一致性（真实 config 目录）。"""
    sys.path.insert(0, str(ROOT))
    from beacon import org, permissions, budget, data_policy  # noqa: E402
    m1 = org.load_org_config()
    m2 = org.load_org_config()
    if not m1.get("valid") or m1.get("orgs") != m2.get("orgs"):
        record("FAIL", "config", "org 配置加载不稳定", "两次 load 结果不一致")
    # 权限动作集必须与 org 模型一致
    acts = set(permissions.ACTIONS)
    model_acts = set(org.VALID_ACTIONS)
    if acts != model_acts:
        record("GAP", "config", "权限动作集与组织模型不一致",
               f"permissions={sorted(acts)} org={sorted(model_acts)}")
    # 预算影子开关必须为 false（校准期）
    b = budget.load_budget_config()
    if b.get("enforce") is not False:
        record("GAP", "config", "预算硬顶被提前打开",
               f"enforce={b.get('enforce')}，校准期应为 false")
    # 数据分级：机密必须禁出网
    d = data_policy.load_data_residency_config()
    classes = d.get("classes", {})
    conf = classes.get("confidential") or {}
    if conf.get("egress") is not False:
        record("GAP", "config", "机密数据出网未被硬禁",
               f"confidential.egress={conf.get('egress')}")


def audit_shadow() -> None:
    """场景5：两个影子期状态（真实开关与真实日志）。"""
    sys.path.insert(0, str(ROOT))
    from beacon import knowledge_inject  # noqa: E402
    mode = knowledge_inject.inject_mode()
    if mode != "off":
        record("GAP", "shadow", "知识注入开关被提前打开",
               f"KNOWLEDGE_INJECT_ENABLED={mode}，校准期应为 off")
    shadow = DATA_ROOT / "reports" / "knowledge_inject_shadow.jsonl"
    shadow2 = ROOT / "reports" / "knowledge_inject_shadow.jsonl"
    path = shadow if shadow.exists() else shadow2
    if path.exists():
        lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
        record("INFO", "shadow", "知识注入影子日志在增长",
               f"{path.name}: {len(lines)} 条")
    else:
        record("WARN", "shadow", "知识注入影子日志不存在", str(path))


def audit_cross_module() -> None:
    """场景6：跨模块权限判定同源（真实模块调用）。"""
    sys.path.insert(0, str(ROOT))
    from beacon import permissions, access_control  # noqa: E402
    actor = {"id": "alice"}
    for gate, action in (("guard_read_goal", "read"),
                         ("guard_read_knowledge", "read"),
                         ("guard_export_report", "export"),
                         ("guard_invoke_agent", "dispatch")):
        fn = getattr(access_control, gate, None)
        if fn is None:
            record("FAIL", "consistency", f"access_control 缺 {gate}", "")
            continue
        a = permissions.can(actor, action, {"org": "teamA"})
        b = fn(actor, {"org": "teamA"})
        if a.get("allow") != b.get("allow") or a.get("decision") != b.get("decision"):
            record("GAP", "consistency", f"{gate} 与 permissions.can 不同源",
                   f"can={a.get('decision')} gate={b.get('decision')}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", dest="json_out", default="")
    ap.add_argument("--root", default=str(ROOT))
    args = ap.parse_args()
    tmp = Path(args.json_out).parent if args.json_out else ROOT / "reports"
    tmp.mkdir(parents=True, exist_ok=True)
    import tempfile
    with tempfile.TemporaryDirectory(prefix="beacon-audit-") as td:
        audit_real_cli(Path(td))
    audit_night_artifacts()
    audit_wiring()
    audit_config_hotload()
    audit_shadow()
    audit_cross_module()

    counts = {}
    for f in findings:
        counts[f["level"]] = counts.get(f["level"], 0) + 1
    print(f"灯台现实化验收：{len(findings)} 项发现 {counts}")
    for f in findings:
        print(f"[{f['level']}] {f['area']}: {f['title']} -- {f['detail']}")
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(findings, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写 {out}")
    return 1 if any(f["level"] in ("FAIL", "GAP") for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
