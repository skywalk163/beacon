# -*- coding: utf-8 -*-
"""T-1166 · scheduler 接入联调自包含脚本（mock 网关自动起 mock、退出必清理）。

覆盖：
1. scheduler_setup.ps1 RunNow：llm_url 含 18099 时调 run_night_with_mock.py，
   真网关仍走原 run_night.sh（反证：不得无条件替换）；
2. run_night_with_mock.py 默认跑 run_night.sh 完整链路并传一致 env；
3. 失败 runner 场景 finally 仍 terminate mock（端口释放；反证必红）；
4. --preflight-only 快检可用。
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCHEDULER_PS1 = ROOT / "scripts" / "scheduler_setup.ps1"
RUN_WITH_MOCK = ROOT / "scripts" / "run_night_with_mock.py"

FAKE_MOCK = r'''
import http.server
import socketserver
import sys

port = int(sys.argv[sys.argv.index("--port") + 1])


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"data": [{"id": "fake-model"}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


socketserver.TCPServer.allow_reuse_address = True
with socketserver.TCPServer(("127.0.0.1", port), Handler) as server:
    server.serve_forever()
'''

FAKE_RUN_NIGHT_SH = r'''#!/bin/sh
echo "[fake] run_night.sh invoked"
if [ -n "${FAKE_RUN_ENV_LOG:-}" ]; then
  {
    echo "CODE_ROOT=$BEACON_CODE_ROOT"
    echo "DATA_ROOT=$BEACON_DATA_ROOT"
    echo "CONFIG=$BEACON_CONFIG"
    echo "PYTHON=$BEACON_PYTHON"
    echo "RUN_DATE=$BEACON_RUN_DATE"
    echo "VERIFY=$BEACON_VERIFY"
  } > "$FAKE_RUN_ENV_LOG"
fi
exit "${FAKE_RUN_RC:-0}"
'''

FAKE_PY_SH = r'''#!/bin/sh
echo '{"ok": true, "probes": []}'
exit "${FAKE_PREFLIGHT_RC:-0}"
'''

FAKE_PY_CMD = (
    "@echo off\r\n"
    "echo {\"ok\": true, \"probes\": []}\r\n"
    "exit /b %FAKE_PREFLIGHT_RC%\r\n"
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _mock_ready(port: int) -> bool:
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/models", timeout=0.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def _write_fake_python(tmp_path: Path) -> Path:
    if sys.platform == "win32":
        path = tmp_path / "fake_python.cmd"
        path.write_text(FAKE_PY_CMD, encoding="ascii")
        return path
    path = tmp_path / "fake_python.sh"
    path.write_bytes(FAKE_PY_SH.replace("\r\n", "\n").encode("utf-8"))
    path.chmod(0o755)
    return path


def _prepare(tmp_path: Path, run_rc: int = 0):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    run_sh = repo / "scripts" / "run_night.sh"
    run_sh.write_bytes(FAKE_RUN_NIGHT_SH.replace("\r\n", "\n").encode("utf-8"))

    data = tmp_path / "data"
    (data / "goals").mkdir(parents=True)
    cfg = data / "beacon.yaml"
    cfg.write_text("llm_url: http://127.0.0.1:18099/v1\n", encoding="utf-8")

    mock = tmp_path / "fake_mock.py"
    mock.write_text(FAKE_MOCK, encoding="utf-8")

    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("BEACON_")}
    port = _free_port()
    env_log = tmp_path / "run_env.log"
    env.update({
        "BEACON_CODE_ROOT": repo.as_posix(),
        "BEACON_DATA_ROOT": data.as_posix(),
        "BEACON_CONFIG": cfg.as_posix(),
        "BEACON_PYTHON": sys.executable,
        "BEACON_MOCK_SCRIPT": mock.as_posix(),
        "BEACON_MOCK_PORT": str(port),
        "BEACON_RUN_DATE": "2026-12-22",
        "BEACON_VERIFY": "1",
        "FAKE_RUN_RC": str(run_rc),
        "FAKE_RUN_ENV_LOG": env_log.as_posix(),
    })
    return env, port, env_log


def _run_mock_script(env: dict, *args: str) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(RUN_WITH_MOCK), *args]
    return subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=90)


# ---------------------------------------------------------------------------
# 1) scheduler_setup.ps1 静态/解析判据
# ---------------------------------------------------------------------------

def _ps1_text() -> str:
    return SCHEDULER_PS1.read_text(encoding="utf-8-sig")


def _runnow_block() -> str:
    text = _ps1_text()
    start = text.index("'RunNow' {")
    end = text.index("'Register' {", start)
    return text[start:end]


def test_scheduler_runnow_mock_gateway_branch_static():
    block = _runnow_block()
    assert "Get-BeaconConfigValue 'llm_url'" in block
    assert "18099" in block
    assert "run_night_with_mock.py" in block
    # mock 分支传与真网关一致的 env/参数并落日志
    for key in ("BEACON_CODE_ROOT", "BEACON_DATA_ROOT", "BEACON_CONFIG",
                "BEACON_PYTHON", "BEACON_RUN_DATE", "BEACON_VERIFY"):
        assert key in block, key
    assert "& $PythonPath $runNightWithMockScript *>> $LogPath" in block


def test_scheduler_real_gateway_still_uses_run_night_sh_not_replaced():
    block = _runnow_block()
    # 真网关路径原样保留
    assert "& $shRun (ConvertTo-BeaconShPath $runNightScript) *>> $LogPath" in block
    # mock 调用必须被 llm_url 含 18099 的门控包住，且存在 else/elseif 真网关分支
    gate_idx = block.index("-match '18099'")
    mock_idx = block.index("& $PythonPath $runNightWithMockScript")
    assert gate_idx < mock_idx
    assert "if ($isMockGateway" in block
    assert "elseif ($shRun" in block
    sh_idx = block.index("& $shRun (ConvertTo-BeaconShPath $runNightScript)")
    assert mock_idx < sh_idx
    # 配置检测不是无条件直接调用 mock 脚本
    lines = [ln.strip() for ln in block.splitlines()]
    mock_lines = [ln for ln in lines if "& $PythonPath $runNightWithMockScript" in ln]
    assert len(mock_lines) == 1


def test_scheduler_ps1_parses_if_powershell_available():
    ps = shutil.which("pwsh") or shutil.which("powershell") or shutil.which("powershell.exe")
    if not ps:
        pytest.skip("需要 PowerShell 才能做 AST 解析")
    script = (
        "$tokens=$null; $errors=$null; "
        f"$null=[System.Management.Automation.Language.Parser]::ParseFile('{SCHEDULER_PS1}', "
        "[ref]$tokens,[ref]$errors); "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 } "
        "Write-Output 'PARSE_OK'"
    )
    proc = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PARSE_OK" in proc.stdout


# ---------------------------------------------------------------------------
# 2) run_night_with_mock.py 行为判据（完整链路 / 清理 / fast preflight）
# ---------------------------------------------------------------------------

def test_full_chain_invokes_run_night_sh_with_env_and_cleans_mock(tmp_path):
    env, port, env_log = _prepare(tmp_path, run_rc=0)
    proc = _run_mock_script(env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "mock LLM ready" in proc.stdout
    assert "run_night.sh invoked" in proc.stdout
    assert env_log.exists()
    text = env_log.read_text(encoding="utf-8", errors="replace")
    assert "CODE_ROOT=" in text and "repo" in text
    assert "DATA_ROOT=" in text and "data" in text
    assert "CONFIG=" in text and "beacon.yaml" in text
    assert "PYTHON=" in text
    assert "RUN_DATE=2026-12-22" in text
    assert "VERIFY=1" in text
    # 退出后端口必须释放（mock 被清理）
    assert not _mock_ready(port)


def test_failing_runner_still_terminates_mock_via_finally(tmp_path):
    """反证：if finally 清理被去掉，本测试端口仍被 mock 占用而必红。"""
    env, port, _env_log = _prepare(tmp_path, run_rc=42)
    proc = _run_mock_script(env)
    assert proc.returncode == 42, proc.stdout + proc.stderr
    assert "mock LLM ready" in proc.stdout
    assert "night run rc = 42" in proc.stdout
    assert not _mock_ready(port)


def test_preflight_only_quick_check(tmp_path):
    env, port, env_log = _prepare(tmp_path, run_rc=0)
    fake_py = _write_fake_python(tmp_path)
    env["BEACON_PYTHON"] = fake_py.as_posix()
    env["FAKE_PREFLIGHT_RC"] = "0"
    proc = _run_mock_script(env, "--preflight-only")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "preflight ok = True" in proc.stdout
    assert "run_night.sh invoked" not in proc.stdout
    assert not env_log.exists()
    assert not _mock_ready(port)
