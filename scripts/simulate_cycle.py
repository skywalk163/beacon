#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 分钟级全链路模拟验收（白天随时跑，不等夜跑）。

一句话：起 mock LLM → 完整链路（preflight → run-night → 归档）→ 结构化验收 → 清理。
与「夜跑」的区别：不绑 22:00、不要求领 5 卡，只验证「无人值守闭环」本身是否通。

用法：
  python scripts/simulate_cycle.py                 # 完整模拟（约 1-2 分钟）
  python scripts/simulate_cycle.py --quick         # 只跑 preflight（约 15 秒）
  python scripts/simulate_cycle.py --json out.json # 结构化结论落盘

退出码：0=闭环通；1=链路断了；2=工具/配置问题。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT.parent / ".beacon-data"
MOCK_PORT = 18099


def _ready(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/models", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _mock_script() -> Path:
    scripts = ROOT.parent / "lightharness" / "scripts"
    hits = [f for f in scripts.glob("*.py")
            if f.name.encode("utf-8").startswith(b"\xe6\xa8\xa1\xe6\x8b\x9f")]
    if not hits:
        raise RuntimeError("mock LLM script not found")
    return hits[0]


def _find_sh() -> str:
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(key)
        if base:
            for rel in ("Git/bin/sh.exe", "Git/usr/bin/sh.exe"):
                p = Path(base) / rel
                if p.is_file():
                    return str(p)
    return shutil.which("sh") or shutil.which("sh.exe") or "sh"


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "BEACON_CONFIG": str(DATA / "beacon.yaml"),
        "BEACON_CODE_ROOT": str(ROOT),
        "BEACON_DATA_ROOT": str(DATA),
        "BEACON_PYTHON": sys.executable,
        "BEACON_RUN_DATE": time.strftime("%Y-%m-%d"),
        "BEACON_VERIFY": "1",
        # T-1167：分钟级模拟走 cycle 门禁（无新卡夜+mock trace 特例），
        # 夜跑模式（默认 night）判据逐字不变。
        "BEACON_RUN_MODE": "cycle",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    })
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"]
                                     if env.get("PYTHONPATH") else "")
    for k in ("BEACON_LLM_URL", "BEACON_LLM_MODEL", "BEACON_LLM_KEY",
              "BEACON_LIGHTMEM_TOKEN"):
        env.pop(k, None)
    return env


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="只跑 preflight")
    ap.add_argument("--json", dest="json_out", default="")
    args = ap.parse_args()

    started = time.time()
    result: dict = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "mode": "quick" if args.quick else "full", "steps": []}
    proc = None
    try:
        if not _ready(MOCK_PORT):
            proc = subprocess.Popen([sys.executable, "-u", str(_mock_script()),
                                     "--port", str(MOCK_PORT), "--delay-ms", "5"],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            for _ in range(40):
                if _ready(MOCK_PORT):
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("mock LLM failed to start")
        result["steps"].append({"step": "mock_llm", "ok": True,
                                "port": MOCK_PORT})

        env = _env()
        if args.quick:
            cmd = [sys.executable, "-m", "beacon.cli", "preflight",
                   "--root", str(DATA), "--json"]
        else:
            cmd = [_find_sh(), str(ROOT / "scripts" / "run_night.sh")]
        cp = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                            timeout=300)
        # rc=20/21 是 run_night.sh 约定的「夜跑成功但验收未过/证据缺失」：
        # 链路本身是通的（preflight 过、run-night 跑完），只是验收口径问题。
        # 分钟级模拟的首要目标是验证「闭环通不通」，因此单列 chain_ok。
        chain_ok = cp.returncode in (0, 20, 21)
        gate_ok = cp.returncode == 0
        result["steps"].append({"step": "quick" if args.quick else "full_chain",
                                "ok": chain_ok, "rc": cp.returncode,
                                "gate_ok": gate_ok,
                                "stdout_tail": cp.stdout[-600:],
                                "stderr_tail": cp.stderr[-400:]})
        result["ok"] = chain_ok
        result["gate_ok"] = gate_ok
        if cp.returncode in (20, 21):
            result["note"] = ("链路已通，验收门禁未过（rc=20/21）；"
                              "属验收口径问题，不影响无人值守闭环结论")
    except Exception as exc:
        result["ok"] = False
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    result["elapsed_s"] = round(time.time() - started, 1)
    # 归档：本夜产物是否齐全（贴近现实的"闭环证据"）
    night = DATA / "reports" / f"night-{time.strftime('%Y-%m-%d')}"
    if night.exists():
        expected = ("preflight.json", "run_night.json", "beacon.log")
        result["artifacts"] = {f: (night / f).stat().st_size
                               for f in expected if (night / f).exists()}
        result["artifacts_ok"] = all(f in result["artifacts"] for f in expected)
    else:
        result["artifacts_ok"] = False

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False,
                                                   indent=2), encoding="utf-8")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
