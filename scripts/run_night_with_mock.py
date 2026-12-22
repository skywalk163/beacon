#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""联调夜跑：在同一进程生命周期内起 mock LLM → 跑 beacon preflight → 退出时清理。

用法：python scripts/run_night_with_mock.py
依赖：lightharness/scripts/模拟大模型.py（T-1162/T-1163，已补 /models）。
配置：读 .beacon-data/beacon.yaml（其中 llm_url 指向 127.0.0.1:18099/v1）。
⚠️ 联调脚本：mock 数据仅验证链路与 usage 落账，不作真实成本校准依据。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BEACON = Path(__file__).resolve().parent.parent
LH_SCRIPTS = BEACON.parent / "lightharness" / "scripts"
DATA_ROOT = BEACON.parent / ".beacon-data"
PY = sys.executable
PORT = 18099


def mock_script() -> Path:
    matches = [f for f in LH_SCRIPTS.glob("*.py")
               if f.name.encode("utf-8").startswith(b"\xe6\xa8\xa1\xe6\x8b\x9f")]
    if not matches:
        raise SystemExit("mock LLM script not found")
    return matches[0]


def ready() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/models", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def main() -> int:
    proc = None
    if not ready():
        proc = subprocess.Popen([PY, "-u", str(mock_script()), "--port", str(PORT),
                                 "--delay-ms", "5"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            if ready():
                break
            time.sleep(0.25)
        else:
            print("mock LLM failed to start")
            if proc:
                proc.terminate()
            return 1
    print(f"mock LLM ready on :{PORT}")

    env = os.environ.copy()
    env["BEACON_CONFIG"] = str(DATA_ROOT / "beacon.yaml")
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [PY, "-m", "beacon.cli", "preflight", "--root", str(DATA_ROOT), "--json"]
    cp = subprocess.run(cmd, cwd=BEACON, env=env, capture_output=True,
                        text=True, encoding="utf-8", errors="replace", timeout=120)
    print(cp.stdout[:2000])
    ok = False
    try:
        import json
        ok = bool(json.loads(cp.stdout).get("ok"))
    except Exception:
        pass
    print("preflight ok =", ok, "| rc =", cp.returncode)

    if proc:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
