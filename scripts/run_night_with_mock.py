#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""联调夜跑：在同一进程生命周期内起 mock LLM → 跑夜跑链路 → 退出时清理。

默认跑 `scripts/run_night.sh` 完整链路（preflight → run-night → 归档 → verify）；
`--preflight-only` 只跑 beacon preflight 快速自检。
依赖：lightharness/scripts/模拟大模型.py（T-1162/T-1163，已补 /models）。
配置：默认读 BEACON_DATA_ROOT/beacon.yaml（其中 llm_url 指向 127.0.0.1:18099/v1）。
⚠️ 联调脚本：mock 数据仅验证链路与 usage 落账，不作真实成本校准依据。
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

BEACON = Path(__file__).resolve().parent.parent
LH_SCRIPTS = BEACON.parent / "lightharness" / "scripts"
DEFAULT_DATA_ROOT = BEACON.parent / ".beacon-data"
DEFAULT_PORT = 18099


def _env_value(name: str, default: str = "") -> str:
    value = (os.environ.get(name) or "").strip()
    return value or default


def mock_port() -> int:
    raw = _env_value("BEACON_MOCK_PORT")
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return DEFAULT_PORT


def mock_script() -> Path:
    override = _env_value("BEACON_MOCK_SCRIPT")
    if override:
        path = Path(override)
        if path.is_file():
            return path
        raise RuntimeError(f"mock LLM script not found: {path}")
    matches = [f for f in LH_SCRIPTS.glob("*.py")
               if f.name.encode("utf-8").startswith(b"\xe6\xa8\xa1\xe6\x8b\x9f")]
    if not matches:
        raise RuntimeError("mock LLM script not found")
    return matches[0]


def ready(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/models", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def start_mock(port: int) -> subprocess.Popen | None:
    """启动 mock LLM 并等待 ready；已在运行则返回 None（不接管外部进程）。"""
    if ready(port):
        return None
    proc = subprocess.Popen(
        [sys.executable, "-u", str(mock_script()), "--port", str(port),
         "--delay-ms", "5"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(40):
        if ready(port):
            return proc
        if proc.poll() is not None:
            break
        time.sleep(0.25)
    stop_mock(proc, port)
    raise RuntimeError("mock LLM failed to start")


def stop_mock(proc: subprocess.Popen | None, port: int) -> None:
    """无论夜跑成功失败都终止 mock 并确认端口释放。"""
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    deadline = time.time() + 5
    while time.time() < deadline and ready(port):
        time.sleep(0.1)


def find_sh() -> str:
    candidates: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(Path(base) / "Git" / "bin" / "sh.exe")
            candidates.append(Path(base) / "Git" / "usr" / "bin" / "sh.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which("sh") or shutil.which("sh.exe") or ""


def build_env(code_root: Path, data_root: Path, config_path: str,
              python_exe: str) -> dict[str, str]:
    env = os.environ.copy()
    # T-1188：BEACON_RUN_MODE 由 scheduler_setup.ps1 RunNow 注入（默认 cycle）；
    # 显式保留并归一空白后原样透传给 run_night.sh（cycle → 验收器 --mode cycle）。
    run_mode = (env.get("BEACON_RUN_MODE") or "").strip()
    if run_mode:
        env["BEACON_RUN_MODE"] = run_mode
    env["BEACON_CODE_ROOT"] = code_root.as_posix()
    env["BEACON_DATA_ROOT"] = data_root.as_posix()
    if config_path:
        env["BEACON_CONFIG"] = Path(config_path).as_posix()
    env["BEACON_PYTHON"] = python_exe
    env["PYTHONUTF8"] = env.get("PYTHONUTF8") or "1"
    env["PYTHONIOENCODING"] = "utf-8"
    existing = env.get("PYTHONPATH", "")
    # Windows 下 Python 的 PYTHONPATH 必须是原生路径（反斜杠），POSIX as_posix()
    # 路径在 python -m beacon.cli 时不会被识别，导致 ModuleNotFoundError。
    env["PYTHONPATH"] = str(code_root) + (
        os.pathsep + existing if existing else "")
    return env


def run_preflight(env: dict[str, str], python_exe: str, code_root: Path,
                  data_root: Path) -> int:
    cmd = [python_exe, "-m", "beacon.cli", "preflight",
           "--root", str(data_root), "--json"]
    cp = subprocess.run(cmd, cwd=str(code_root), env=env, capture_output=True,
                        text=True, encoding="utf-8", errors="replace", timeout=120)
    if cp.stderr:
        sys.stderr.write(cp.stderr)
    if cp.stdout:
        sys.stdout.write(cp.stdout)
        if not cp.stdout.endswith("\n"):
            sys.stdout.write("\n")
    ok = False
    try:
        ok = bool(json.loads(cp.stdout).get("ok"))
    except Exception:
        pass
    print("preflight ok =", ok, "| rc =", cp.returncode)
    return 0 if (ok and cp.returncode == 0) else 1


def run_chain(env: dict[str, str], code_root: Path) -> int:
    sh = find_sh()
    if not sh:
        print("POSIX sh not found; cannot run scripts/run_night.sh", file=sys.stderr)
        return 127
    run_night_sh = code_root / "scripts" / "run_night.sh"
    if not run_night_sh.is_file():
        print(f"run_night.sh not found: {run_night_sh}", file=sys.stderr)
        return 127
    cp = subprocess.run([sh, run_night_sh.as_posix()], cwd=str(code_root),
                        env=env, capture_output=True, text=True,
                        encoding="utf-8", errors="replace")
    if cp.stdout:
        sys.stdout.write(cp.stdout)
        if not cp.stdout.endswith("\n"):
            sys.stdout.write("\n")
    if cp.stderr:
        sys.stderr.write(cp.stderr)
        if not cp.stderr.endswith("\n"):
            sys.stderr.write("\n")
    return cp.returncode


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="同进程起 mock LLM 后跑完整夜跑链路（或仅 preflight），退出时清理")
    parser.add_argument("--preflight-only", action="store_true",
                        help="只跑 beacon preflight 快速自检，不跑 run_night.sh 完整链路")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    code_root = Path(_env_value("BEACON_CODE_ROOT") or BEACON)
    data_root = Path(_env_value("BEACON_DATA_ROOT") or DEFAULT_DATA_ROOT)
    config_path = _env_value("BEACON_CONFIG") or str(data_root / "beacon.yaml")
    python_exe = _env_value("BEACON_PYTHON") or sys.executable
    port = mock_port()
    env = build_env(code_root, data_root, config_path, python_exe)

    proc: subprocess.Popen | None = None
    try:
        try:
            proc = start_mock(port)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"mock LLM ready on :{port}")
        if args.preflight_only:
            rc = run_preflight(env, python_exe, code_root, data_root)
        else:
            rc = run_chain(env, code_root)
        print(f"night run rc = {rc}")
        return rc
    finally:
        stop_mock(proc, port)


if __name__ == "__main__":
    sys.exit(main())
