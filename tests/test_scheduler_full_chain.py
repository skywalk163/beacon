# -*- coding: utf-8 -*-
"""T-1047 · 定时器 RunNow 调 run_night.sh 完整链路（归档 + 双 verify）。

全部使用 mock 子进程/合成脚本，不连真服务，不冒充 Windows 真触发证据：
1. scheduler_setup.ps1 RunNow 必须走 scripts/run_night.sh（非裸 CLI），
   并注入 BEACON_CODE_ROOT / BEACON_DATA_ROOT / BEACON_CONFIG / BEACON_PYTHON
   / BEACON_RUN_DATE / BEACON_VERIFY；
2. run_night.sh 产物齐全（preflight/run_night/daily/hive_cards/lightmem_records/
   service_requests/verify/verify_nogateway 等）；
3. 退出码语义：0=夜跑+验收通过；20=夜跑成功但验收未通过；21=验收不可得；
   其余=夜跑失败原码；RunNow 失败时走 beacon.alert 告警。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCHEDULER_PS1 = ROOT / "scripts" / "scheduler_setup.ps1"
RUN_NIGHT_SH = ROOT / "scripts" / "run_night.sh"
DATE = "2026-12-18"


# ---------------------------------------------------------------------------
# 1) scheduler_setup.ps1 静态契约（跨平台）
# ---------------------------------------------------------------------------

def _runnow_block() -> str:
    text = SCHEDULER_PS1.read_text(encoding="utf-8-sig")
    start = text.index("'RunNow' {")
    end = text.index("'Register' {", start)
    return text[start:end]


def test_runnow_calls_run_night_sh_not_raw_cli():
    block = _runnow_block()
    assert "run_night.sh" in block
    assert "Resolve-BeaconShell" in block
    assert "& $shRun" in block
    # 注入 BEACON_* 路径/解释器/日期/验收开关
    for key in ("BEACON_CODE_ROOT", "BEACON_DATA_ROOT", "BEACON_CONFIG",
                "BEACON_PYTHON", "BEACON_RUN_DATE", "BEACON_VERIFY"):
        assert key in block, key
    # 裸 CLI 只能作为无 sh 时的回退，且出现在 run_night.sh 分支之后
    assert block.index("run_night.sh") < block.index(
        "& $PythonPath -m beacon.cli run-night")
    assert "回退裸 CLI" in block


def test_runnow_distinguishes_verify_exit_codes_and_alerts():
    block = _runnow_block()
    assert "$code -eq 20" in block
    assert "$code -eq 21" in block
    assert "验收未通过" in block
    assert "验收不可得" in block
    assert "-m beacon.alert --level error" in block
    assert "exit $code" in block


def test_scheduler_helpers_exist():
    text = SCHEDULER_PS1.read_text(encoding="utf-8-sig")
    assert "function Resolve-BeaconDataRoot" in text
    assert "function Resolve-BeaconShell" in text
    assert "function ConvertTo-BeaconShPath" in text
    assert "[string]$DataRoot" in text
    assert "[string]$ShPath" in text
    # 真触发发现的环境缺项：UTF-8 子进程 + lightmem tenant/user 非交互兜底
    assert "BEACON_LIGHTMEM_TENANT" in text
    assert "BEACON_LIGHTMEM_USER" in text
    assert "PYTHONUTF8" in text
    sh_text = RUN_NIGHT_SH.read_text(encoding="utf-8")
    assert "BEACON_LIGHTMEM_TENANT" in sh_text
    assert "BEACON_LIGHTMEM_USER" in sh_text
    assert "PYTHONUTF8" in sh_text


def test_llm_gateway_preflight_models_target_normalized(tmp_path):
    """T-1047 真触发回归：preflight 探针 target 带 /models，合法判定用 base。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "verify_nogateway_t1047", ROOT / "scripts" / "verify_nogateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    preflight = {
        "probes": [
            {"name": "lightharness", "ok": True, "degraded": True,
             "fallback": "llm_gateway"},
            {"name": "llm_gateway", "ok": True, "model": "m",
             "target": "http://127.0.0.1:8326/v1/models"},
        ]
    }
    (tmp_path / "preflight.json").write_text(
        json.dumps(preflight), encoding="utf-8")
    fb = mod._read_llm_gateway_fallback(tmp_path)
    assert fb["harness_degraded"] is True
    assert fb["llm_url"] == "http://127.0.0.1:8326/v1"
    assert mod._is_legal_llm_gateway_url(
        "http://127.0.0.1:8326/v1/chat/completions", fb["llm_url"]) is True


# ---------------------------------------------------------------------------
# 2) run_night.sh 完整链路（mock python / 合成脚本，不连真服务）
# ---------------------------------------------------------------------------

FAKE_PY_SH = r"""#!/bin/sh
# T-1047 测试用 fake python：按参数路由并产出/验收证据
case "$*" in
  *"beacon.credential"*)
    echo '{"ok": true}'
    exit 0
    ;;
  *"beacon.cli preflight"*)
    echo '{"ok": true, "probes": []}'
    exit "${FAKE_PREFLIGHT_RC:-0}"
    ;;
  *"beacon.cli run-night"*)
    mkdir -p "$BEACON_DATA_ROOT/evidence" "$BEACON_DATA_ROOT/reports" \
      "$BEACON_DATA_ROOT/state"
    echo '{"ok": true, "gateway_used": [], "stats": {"claimed": 5, "done": 5, "failed": 0}}'
    echo '{"cards": [{"id": "T-1", "state": "done"}]}' \
      > "$BEACON_DATA_ROOT/evidence/hive_cards.json"
    echo '{"memories": [{"card_id": "T-1", "memory_id": "m-1", "visibility": "tenant", "fact": "x"}]}' \
      > "$BEACON_DATA_ROOT/evidence/lightmem_records.json"
    echo '{"service": "llm_gateway", "url": "http://127.0.0.1:8326/v1/chat/completions"}' \
      > "$BEACON_DATA_ROOT/evidence/service_requests.jsonl"
    echo '# 晨报' > "$BEACON_DATA_ROOT/reports/daily.md"
    echo '{"ts": "2026-12-18T00:00:00Z", "action": "closer.close", "card_id": "T-1"}' \
      > "$BEACON_DATA_ROOT/beacon.log"
    echo '{"published": {}, "closed": ["T-1"]}' \
      > "$BEACON_DATA_ROOT/state/orchestrator.json"
    if [ "${FAKE_SKIP_CARDS:-0}" = "1" ]; then
      rm -f "$BEACON_DATA_ROOT/evidence/hive_cards.json"
    fi
    if [ "${FAKE_SKIP_TRACE:-0}" = "1" ]; then
      rm -f "$BEACON_DATA_ROOT/evidence/service_requests.jsonl"
    fi
    exit "${FAKE_RUN_RC:-0}"
    ;;
  *"verify_night_run.py"*)
    echo '{"ok": true}'
    exit "${FAKE_VERIFY_RC:-0}"
    ;;
  *"verify_nogateway.py"*)
    echo '{"ok": true}'
    exit "${FAKE_NOGATEWAY_RC:-0}"
    ;;
  *)
    echo "unexpected fake-python args: $*" >&2
    exit 99
    ;;
esac
"""


def _write_fake_python(tmp_path: Path) -> Path:
    path = tmp_path / "fake_python.sh"
    path.write_bytes(FAKE_PY_SH.replace("\r\n", "\n").encode("utf-8"))
    path.chmod(0o755)
    return path


def _sh_exe() -> str:
    for cand in ("C:/Program Files/Git/bin/sh.exe",
                 "C:/Program Files/Git/usr/bin/sh.exe"):
        if Path(cand).exists():
            return cand
    found = shutil.which("sh")
    if found:
        return found
    return ""


def _run_chain(tmp_path: Path, **extra_env) -> tuple[subprocess.CompletedProcess, Path]:
    sh = _sh_exe()
    if not sh:
        pytest.skip("需要 POSIX sh")
    data = tmp_path / "data"
    fake_py = _write_fake_python(tmp_path)
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("BEACON_")}
    env.update({
        "BEACON_CODE_ROOT": ROOT.as_posix(),
        "BEACON_DATA_ROOT": data.as_posix(),
        "BEACON_PYTHON": fake_py.as_posix(),
        "BEACON_RUN_DATE": DATE,
        "BEACON_VERIFY": "1",
        "PYTHONPATH": ROOT.as_posix(),
    })
    env.update({k: str(v) for k, v in extra_env.items()})
    proc = subprocess.run(
        [sh, RUN_NIGHT_SH.as_posix()],
        cwd=str(tmp_path), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120)
    return proc, data / "reports" / f"night-{DATE}"


def test_full_chain_success_artifacts_complete(tmp_path):
    proc, report_dir = _run_chain(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "完成" in proc.stdout
    required = {
        "preflight.json", "run_night.json", "run_night.log",
        "service_requests.jsonl", "hive_cards.json", "lightmem_records.json",
        "daily.md", "verify.json", "verify_nogateway.json",
        "credentials.json", "beacon.log", "orchestrator_state.json",
    }
    present = {p.name for p in report_dir.iterdir()}
    assert required <= present, sorted(required - present)
    assert json.loads((report_dir / "verify.json").read_text(encoding="utf-8"))["ok"] is True
    assert json.loads((report_dir / "verify_nogateway.json").read_text(encoding="utf-8"))["ok"] is True


def test_run_night_failure_returns_original_code(tmp_path):
    proc, report_dir = _run_chain(tmp_path, FAKE_RUN_RC=42)
    assert proc.returncode == 42
    assert "夜跑失败" in proc.stderr
    # 夜跑失败与「验收问题」区分：不返回 20/21
    assert proc.returncode not in (20, 21)
    assert report_dir.exists()


def test_verify_night_run_failure_returns_20(tmp_path):
    proc, report_dir = _run_chain(tmp_path, FAKE_VERIFY_RC=1)
    assert proc.returncode == 20
    assert "验收未通过" in proc.stderr
    assert (report_dir / "verify.json").exists()


def test_verify_nogateway_failure_returns_20(tmp_path):
    proc, report_dir = _run_chain(tmp_path, FAKE_NOGATEWAY_RC=1)
    assert proc.returncode == 20
    assert "验收未通过" in proc.stderr
    assert (report_dir / "verify_nogateway.json").exists()


def test_verify_unavailable_returns_21(tmp_path):
    proc, report_dir = _run_chain(tmp_path, FAKE_SKIP_CARDS="1")
    assert proc.returncode == 21
    assert "验收不可得" in proc.stderr
    assert not (report_dir / "verify.json").exists()
    assert "hive_cards.json" in proc.stderr


def test_verify_disabled_exits_zero_without_evidence(tmp_path):
    proc, _report_dir = _run_chain(
        tmp_path, BEACON_VERIFY="0", FAKE_SKIP_CARDS="1", FAKE_SKIP_TRACE="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "跳过验收" in proc.stdout


# ---------------------------------------------------------------------------
# 3) scheduler_setup.ps1 RunNow 真执行（Windows + 假 sh/假 python，不连真服务）
# ---------------------------------------------------------------------------

FAKE_CMD = """@echo off
chcp 65001 >nul
echo %*>>"%FAKE_LOG%"
exit /b %FAKE_RC%
"""

FAKE_SH_CMD = """@echo off
chcp 65001 >nul
echo ARGS=%* >>"%FAKE_SH_LOG%"
echo CODE_ROOT=%BEACON_CODE_ROOT% >>"%FAKE_SH_LOG%"
echo DATA_ROOT=%BEACON_DATA_ROOT% >>"%FAKE_SH_LOG%"
echo CONFIG=%BEACON_CONFIG% >>"%FAKE_SH_LOG%"
echo PYTHON=%BEACON_PYTHON% >>"%FAKE_SH_LOG%"
echo RUN_DATE=%BEACON_RUN_DATE% >>"%FAKE_SH_LOG%"
echo VERIFY=%BEACON_VERIFY% >>"%FAKE_SH_LOG%"
exit /b %FAKE_SH_RC%
"""


def _powershell_exe() -> str:
    if sys.platform != "win32":
        return ""
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if not exe:
        cand = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / \
            "WindowsPowerShell" / "v1.0" / "powershell.exe"
        exe = str(cand) if cand.exists() else ""
    return exe or ""


def _run_ps_runnow(tmp_path: Path, sh_rc: int = 0) -> tuple[subprocess.CompletedProcess, Path, Path, Path]:
    ps = _powershell_exe()
    if not ps:
        pytest.skip("需要 Windows PowerShell（scheduler_setup.ps1）")
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(RUN_NIGHT_SH, scripts / "run_night.sh")
    data = tmp_path / "data"
    (data / "goals").mkdir(parents=True)
    cfg = data / "beacon.yaml"
    cfg.write_text(
        f"goals_dir: {data / 'goals'}\n"
        "llm_url: http://127.0.0.1:9999/v1\n"
        "llm_model: fake/model\n"
        "llm_key_file: C:/nonexistent/key\n",
        encoding="utf-8")
    fake_py = tmp_path / "fake_python.cmd"
    fake_py.write_text(FAKE_CMD, encoding="ascii")
    fake_sh = tmp_path / "fake_sh.cmd"
    fake_sh.write_text(FAKE_SH_CMD, encoding="ascii")
    py_log = tmp_path / "py.log"
    sh_log = tmp_path / "sh.log"
    log_path = tmp_path / "scheduler.log"
    env = dict(os.environ)
    env.update({
        "FAKE_LOG": str(py_log),
        "FAKE_RC": "0",
        "FAKE_SH_LOG": str(sh_log),
        "FAKE_SH_RC": str(sh_rc),
    })
    # 清空会话 BEACON_*，模拟计划任务新进程；LLM 配置从 yaml 解析
    for key in list(env):
        if key.upper().startswith("BEACON_"):
            env.pop(key, None)
    cmd = [
        ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(SCHEDULER_PS1),
        "-Action", "RunNow",
        "-RepoRoot", str(repo),
        "-ConfigPath", str(cfg),
        "-PythonPath", str(fake_py),
        "-LogPath", str(log_path),
        "-ShPath", str(fake_sh),
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)
    return proc, sh_log, py_log, log_path


def test_runnow_invokes_run_night_sh_with_env(tmp_path):
    proc, sh_log, py_log, log_path = _run_ps_runnow(tmp_path, sh_rc=0)
    assert proc.returncode == 0, proc.stdout + proc.stderr + (
        log_path.read_text(encoding="utf-8", errors="replace")
        if log_path.exists() else "")
    sh_text = sh_log.read_text(encoding="utf-8", errors="replace")
    assert "run_night.sh" in sh_text
    assert "VERIFY=1" in sh_text
    assert "CODE_ROOT=" in sh_text and "repo" in sh_text
    assert "DATA_ROOT=" in sh_text and "data" in sh_text
    assert "CONFIG=" in sh_text and "beacon.yaml" in sh_text
    assert "PYTHON=" in sh_text and "fake_python.cmd" in sh_text
    assert f"RUN_DATE=" in sh_text
    # 假 python 只用于 credential status/require；绝不能出现裸 CLI run-night
    py_text = py_log.read_text(encoding="utf-8", errors="replace")
    assert "beacon.credential" in py_text
    assert "beacon.cli run-night" not in py_text
    assert "beacon.alert" not in py_text


def test_runnow_verify_failure_exit_20_raises_alert(tmp_path):
    proc, _sh_log, py_log, log_path = _run_ps_runnow(tmp_path, sh_rc=20)
    assert proc.returncode == 20
    py_text = py_log.read_text(encoding="utf-8", errors="replace")
    assert "beacon.alert" in py_text
    assert "验收未通过" in py_text
    # 告警通道消息不含 token 值
    assert "BEACON_LIGHTMEM_TOKEN" not in py_text


def test_runnow_night_failure_exit_42_raises_alert(tmp_path):
    proc, _sh_log, py_log, log_path = _run_ps_runnow(tmp_path, sh_rc=42)
    assert proc.returncode == 42
    py_text = py_log.read_text(encoding="utf-8", errors="replace")
    assert "beacon.alert" in py_text
    assert "run-night 失败" in py_text