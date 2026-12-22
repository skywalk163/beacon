# -*- coding: utf-8 -*-
"""T-1188 · scheduler RunNow 注入 BEACON_RUN_MODE=cycle（消除无新卡夜 rc=20 误报）。

覆盖：
1. scheduler_setup.ps1 静态判据：-RunMode 参数；RunNow 解析优先级
   （-RunMode > env BEACON_RUN_MODE > 默认 cycle）；mock / run_night.sh 两分支
   均设置 $env:BEACON_RUN_MODE 并在日志打印 run_mode；非法值回落 night；
2. run_night_with_mock.py 原样保留 BEACON_RUN_MODE 透传给 run_night.sh；
3. Windows 真实执行 RunNow（临时数据根 + mock 网关 + 无新卡夜）：
   - 默认 cycle → 退出码 0，verify.json ok=true（不再 rc=20），无告警；
   - 显式 -RunMode night → 同一场景仍 rc=20（反证：night 判据未被放宽）；
4. 真网关分支仍走原 run_night.sh 路径（不引入 mock），同样注入 BEACON_RUN_MODE，
   且 -RunMode/env 覆盖优先级正确；非法取值回落 night 并留日志。

说明：Windows 端到端用例真实启动 scheduler_setup.ps1 → run_night_with_mock.py
（起/停本地 mock HTTP）→ run_night.sh → 真实 verify_night_run.py /
verify_nogateway.py；仅 `python -m beacon.cli/-m beacon.credential/-m beacon.alert`
用临时代码仓内的轻量合成实现替代（不连真服务、不碰真实 hive/lightmem）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCHEDULER_PS1 = ROOT / "scripts" / "scheduler_setup.ps1"
RUN_WITH_MOCK = ROOT / "scripts" / "run_night_with_mock.py"


# ---------------------------------------------------------------------------
# 1) 静态判据
# ---------------------------------------------------------------------------

def _ps1_text() -> str:
    return SCHEDULER_PS1.read_text(encoding="utf-8-sig")


def _runnow_block() -> str:
    text = _ps1_text()
    start = text.index("'RunNow' {")
    end = text.index("'Register' {", start)
    return text[start:end]


def test_ps1_has_runmode_param_and_default_cycle_resolution():
    text = _ps1_text()
    assert "[string]$RunMode" in text
    block = _runnow_block()
    # 优先级：-RunMode 参数 > 进程 env > 默认 cycle
    assert ("$resolvedRunMode = if ($RunMode) { $RunMode } "
            "elseif ($env:BEACON_RUN_MODE) { $env:BEACON_RUN_MODE } "
            "else { 'cycle' }") in block
    # 取值校验：仅允许 cycle|night，非法值回落 night
    assert "-notin @('cycle', 'night')" in block
    assert "$resolvedRunMode = 'night'" in block
    assert "非法取值" in block


def test_ps1_both_runnow_branches_inject_run_mode_and_log():
    block = _runnow_block()
    mock_start = block.index("if ($isMockGateway)")
    sh_start = block.index("} elseif ($shRun", mock_start)
    else_start = block.index("} else {", sh_start)
    mock_branch = block[mock_start:sh_start]
    sh_branch = block[sh_start:else_start]

    for branch in (mock_branch, sh_branch):
        assign = "$env:BEACON_RUN_MODE = $resolvedRunMode"
        assert assign in branch
        assert "run_mode={4}" in branch
        assert "$resolvedRunMode" in branch

    # 注入发生在实际调用之前
    mock_assign = mock_branch.index("$env:BEACON_RUN_MODE = $resolvedRunMode")
    mock_call = mock_branch.index("& $PythonPath $runNightWithMockScript")
    assert mock_assign < mock_call
    sh_assign = sh_branch.index("$env:BEACON_RUN_MODE = $resolvedRunMode")
    sh_call = sh_branch.index("& $shRun (ConvertTo-BeaconShPath $runNightScript)")
    assert sh_assign < sh_call


def test_run_night_with_mock_explicitly_preserves_run_mode(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "run_night_with_mock_t1188", RUN_WITH_MOCK)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    monkeypatch.setenv("BEACON_RUN_MODE", " cycle ")
    env = mod.build_env(tmp_path, tmp_path, "", "python")
    assert env["BEACON_RUN_MODE"] == "cycle"

    monkeypatch.delenv("BEACON_RUN_MODE", raising=False)
    env2 = mod.build_env(tmp_path, tmp_path, "", "python")
    assert "BEACON_RUN_MODE" not in env2
    # 源码显式保留并转发（防后续重构过滤 BEACON_* 丢模式）
    text = RUN_WITH_MOCK.read_text(encoding="utf-8")
    assert 'env.get("BEACON_RUN_MODE")' in text
    assert 'env["BEACON_RUN_MODE"] = run_mode' in text


# ---------------------------------------------------------------------------
# 2) Windows 真执行公共夹具
# ---------------------------------------------------------------------------

def _powershell_exe() -> str:
    if sys.platform != "win32":
        return ""
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if not exe:
        cand = (Path(os.environ.get("SystemRoot", r"C:\Windows"))
                / "System32" / "WindowsPowerShell" / "v1.0"
                / "powershell.exe")
        exe = str(cand) if cand.exists() else ""
    return exe or ""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


FAKE_MOCK_SERVER = r'''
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

FAKE_CREDENTIAL = r'''# -*- coding: utf-8 -*-
print('{"ok": true}')
'''

FAKE_ALERT = r'''# -*- coding: utf-8 -*-
import json
import os
import sys

log = os.environ.get("FAKE_ALERT_LOG", "")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
'''


FAKE_BEACON_CLI = r'''# -*- coding: utf-8 -*-
"""T-1188 测试用合成 beacon.cli：无新卡夜（stats 全 0 + goals_done）。

只产出 verify_night_run / verify_nogateway 所需证据，不连真服务。
"""
import json
import os
import sys
from pathlib import Path


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _log_mode(tag):
    log = os.environ.get("FAKE_MODE_LOG", "")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("%s BEACON_RUN_MODE=%s\n" % (
                tag, os.environ.get("BEACON_RUN_MODE", "")))


def _preflight():
    print(json.dumps({
        "ok": True, "gateway_used": [], "probes": [
            {"name": "hive", "ok": True, "target": "hive.py status --json"},
            {"name": "lightmem", "ok": True,
             "target": "http://192.168.0.88:18443/health"},
            {"name": "lightharness", "ok": True,
             "target": "http://127.0.0.1:60270/health"},
            {"name": "hiveteam", "ok": True,
             "target": "http://192.168.0.88:8787/api/status"},
            {"name": "gitea", "ok": True,
             "target": "http://192.168.1.5:3000/api/v1/version"},
            {"name": "llm_gateway", "ok": True,
             "target": "http://127.0.0.1:18099/v1/models"},
        ]}, ensure_ascii=False))


def _run_night(root):
    cards = []
    audit = []
    memories = []
    for idx in range(1, 6):
        cid = "T-%d" % (9000 + idx)
        cards.append({
            "id": cid, "title": "历史归档卡 %d" % idx,
            "series": "beacon-night", "repo": "beacon",
            "state": "done", "owner": "teleagent-win",
        })
        audit.append({
            "ts": "2026-12-17T02:0%d:00Z" % idx,
            "action": "dispatch.publish", "draft_id": "D-%04d" % idx,
            "card_id": cid, "agent": None,
        })
        audit.append({
            "ts": "2026-12-17T03:0%d:00Z" % idx,
            "action": "closer.close", "card_id": cid,
            "goal_id": "G-0001", "memory_id": "mem-%d" % idx,
        })
        _write_json(root / "evidence" / "hive_results" / (cid + ".json"), {
            "task": cid, "agent": "teleagent-win", "status": "done",
            "verify_strength": "strong-pass",
            "verify_entries": [{
                "cmd": "python -m pytest -q tests/test_night_doc.py",
                "code": 0, "strength": "strong",
            }],
        })
        memories.append({
            "card_id": cid, "memory_id": "mem-%d" % idx,
            "visibility": "tenant", "tenant_id": "beacon",
            "user_id": "skywalk", "memory_kind": "fact",
            "fact": "[beacon 收口] %s：完成" % cid,
            "tags": ["beacon", cid],
        })
    _write_json(root / "evidence" / "hive_cards.json", {"cards": cards})
    _write_json(root / "evidence" / "lightmem_records.json",
                {"memories": memories})
    (root / "beacon.log").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in audit),
        encoding="utf-8")
    _write_json(root / "state" / "orchestrator.json",
                {"published": {}, "closed": ["T-9001"]})
    (root / "reports").mkdir(parents=True, exist_ok=True)
    (root / "reports" / "daily.md").write_text(
        "# 晨间日报 · 灯台值守\n\n"
        "昨夜灯台值守：领 0 卡、完 0 张、失败 0 张\n\n"
        "## 结论摘要\n- 无新卡夜\n",
        encoding="utf-8")
    print(json.dumps({
        "ok": True, "dry_run": False, "stop_reason": "goals_done",
        "iterations": 1,
        "runs": [{
            "dry_run": False,
            "approve": {"auto_published": [], "human_review": []},
            "dispatch": {"published": []},
            "closer": {"closed": []},
        }],
        "published": [], "closed": [],
        "stats": {"claimed": 0, "done": 0, "failed": 0},
        "preflight": {"ok": True},
        "gateway_used": [],
    }, ensure_ascii=False))


def main():
    args = sys.argv[1:]
    if "--root" in args:
        root = Path(args[args.index("--root") + 1])
    else:
        root = Path(".")
    if "preflight" in args:
        _log_mode("preflight")
        _preflight()
        return 0
    if "run-night" in args:
        _log_mode("run-night")
        _run_night(root)
        return 0
    print("unexpected beacon.cli args: %r" % args, file=sys.stderr)
    return 99


if __name__ == "__main__":
    sys.exit(main())
'''


def _install_fake_beacon(repo: Path) -> None:
    pkg = repo / "beacon"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "credential.py").write_text(FAKE_CREDENTIAL, encoding="utf-8")
    (pkg / "alert.py").write_text(FAKE_ALERT, encoding="utf-8")
    (pkg / "cli.py").write_text(FAKE_BEACON_CLI, encoding="utf-8")


def _prepare_full_chain_repo(tmp_path: Path, llm_url: str):
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    for name in ("run_night.sh", "run_night_with_mock.py",
                 "verify_night_run.py", "verify_nogateway.py"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    _install_fake_beacon(repo)

    data = tmp_path / "data"
    (data / "goals").mkdir(parents=True)
    cfg = data / "beacon.yaml"
    cfg.write_text(
        f"goals_dir: {data / 'goals'}\n"
        f"llm_url: {llm_url}\n"
        "llm_model: fake/model\n"
        "llm_key_file: C:/nonexistent/key\n",
        encoding="utf-8")

    mock_script = tmp_path / "fake_mock.py"
    mock_script.write_text(FAKE_MOCK_SERVER, encoding="utf-8")

    alert_log = tmp_path / "alert.jsonl"
    mode_log = tmp_path / "mode.log"
    log_path = tmp_path / "scheduler.log"
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("BEACON_")}
    env.update({
        "BEACON_MOCK_SCRIPT": str(mock_script),
        "BEACON_MOCK_PORT": str(_free_port()),
        "FAKE_ALERT_LOG": str(alert_log),
        "FAKE_MODE_LOG": str(mode_log),
        "PYTHONUTF8": "1",
    })
    return repo, data, cfg, env, log_path, alert_log, mode_log


def _run_ps_runnow(tmp_path: Path, llm_url: str = "http://127.0.0.1:18099/v1",
                   extra_args: list[str] | None = None,
                   extra_env: dict | None = None):
    ps = _powershell_exe()
    if not ps:
        pytest.skip("需要 Windows PowerShell（scheduler_setup.ps1）")
    (repo, data, cfg, env, log_path,
     alert_log, mode_log) = _prepare_full_chain_repo(tmp_path, llm_url)
    if extra_env:
        env.update(extra_env)
    cmd = [
        ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(SCHEDULER_PS1),
        "-Action", "RunNow",
        "-RepoRoot", str(repo),
        "-ConfigPath", str(cfg),
        "-PythonPath", sys.executable,
        "-LogPath", str(log_path),
    ]
    if extra_args:
        cmd.extend(extra_args)
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=180)
    return {
        "proc": proc, "data": data, "log": log_path,
        "alert_log": alert_log, "mode_log": mode_log,
    }


def _night_report(data: Path) -> Path:
    reports = sorted((data / "reports").glob("night-*"))
    assert reports, f"no night report under {data / 'reports'}"
    return reports[-1]


# ---------------------------------------------------------------------------
# 3) 端到端：默认 cycle 消除无新卡夜 rc=20；显式 night 仍 rc=20
# ---------------------------------------------------------------------------

def test_runnow_default_cycle_no_new_card_exits_zero_and_verify_ok(tmp_path):
    """默认 RunNow：无新卡夜不再误报 rc=20；verify ok=true 且无 error 告警。"""
    ctx = _run_ps_runnow(tmp_path)
    proc = ctx["proc"]
    log_text = (ctx["log"].read_text(encoding="utf-8", errors="replace")
                if ctx["log"].exists() else "")
    assert proc.returncode == 0, proc.stdout + proc.stderr + log_text
    assert "run_mode=cycle" in log_text
    assert "beacon run-night 退出 code=0" in log_text

    report = _night_report(ctx["data"])
    verify = json.loads((report / "verify.json").read_text(encoding="utf-8"))
    assert verify["ok"] is True, verify.get("reasons")
    assert verify["mode"] == "cycle"
    assert verify["cycle_no_card"] is True
    ng = json.loads((report / "verify_nogateway.json").read_text(
        encoding="utf-8"))
    assert ng["ok"] is True, ng.get("reasons")
    assert ng["mode"] == "cycle"
    assert ng["mock_trace_skipped"] is True
    # 不再产生 error 级告警
    assert not ctx["alert_log"].exists(), (
        ctx["alert_log"].read_text(encoding="utf-8", errors="replace")
        if ctx["alert_log"].exists() else "")
    # 模式已透传到 night 链路（fake cli 收到 BEACON_RUN_MODE=cycle）
    mode_text = ctx["mode_log"].read_text(encoding="utf-8", errors="replace")
    assert "preflight BEACON_RUN_MODE=cycle" in mode_text
    assert "run-night BEACON_RUN_MODE=cycle" in mode_text


def test_runnow_explicit_night_same_no_new_card_scene_still_rc20(tmp_path):
    """反证：显式 -RunMode night 时同一无新卡场景仍 rc=20（night 判据未放宽）。"""
    ctx = _run_ps_runnow(tmp_path, extra_args=["-RunMode", "night"])
    proc = ctx["proc"]
    log_text = (ctx["log"].read_text(encoding="utf-8", errors="replace")
                if ctx["log"].exists() else "")
    assert proc.returncode == 20, proc.stdout + proc.stderr + log_text
    assert "run_mode=night" in log_text
    assert "beacon run-night 退出 code=20" in log_text

    report = _night_report(ctx["data"])
    verify = json.loads((report / "verify.json").read_text(encoding="utf-8"))
    assert verify["ok"] is False
    assert verify["mode"] == "night"
    assert any(r.startswith("daily_gate_unmet:")
               for r in verify.get("reasons") or []), verify.get("reasons")
    mode_text = ctx["mode_log"].read_text(encoding="utf-8", errors="replace")
    assert "run-night BEACON_RUN_MODE=night" in mode_text
    # 非 0 退出仍按原语义发 error 告警
    assert ctx["alert_log"].exists()
    alert_text = ctx["alert_log"].read_text(encoding="utf-8", errors="replace")
    assert "验收未通过" in alert_text


# ---------------------------------------------------------------------------
# 4) 真网关分支（fake sh）：仍走 run_night.sh，不引入 mock；注入与覆盖正确
# ---------------------------------------------------------------------------

FAKE_SH_CMD = """@echo off
chcp 65001 >nul
echo ARGS=%* >>"%FAKE_SH_LOG%"
echo CODE_ROOT=%BEACON_CODE_ROOT% >>"%FAKE_SH_LOG%"
echo DATA_ROOT=%BEACON_DATA_ROOT% >>"%FAKE_SH_LOG%"
echo CONFIG=%BEACON_CONFIG% >>"%FAKE_SH_LOG%"
echo PYTHON=%BEACON_PYTHON% >>"%FAKE_SH_LOG%"
echo RUN_DATE=%BEACON_RUN_DATE% >>"%FAKE_SH_LOG%"
echo VERIFY=%BEACON_VERIFY% >>"%FAKE_SH_LOG%"
echo RUN_MODE=%BEACON_RUN_MODE% >>"%FAKE_SH_LOG%"
exit /b %FAKE_SH_RC%
"""

FAKE_PY_CMD = """@echo off
chcp 65001 >nul
echo %*>>"%FAKE_PY_LOG%"
exit /b 0
"""


def _run_real_gateway_branch(tmp_path: Path, extra_args=None,
                             extra_env=None):
    ps = _powershell_exe()
    if not ps:
        pytest.skip("需要 Windows PowerShell（scheduler_setup.ps1）")
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts" / "run_night.sh",
                    repo / "scripts" / "run_night.sh")
    data = tmp_path / "data"
    (data / "goals").mkdir(parents=True)
    cfg = data / "beacon.yaml"
    cfg.write_text(
        f"goals_dir: {data / 'goals'}\n"
        "llm_url: http://127.0.0.1:8326/v1\n"
        "llm_model: fake/model\n"
        "llm_key_file: C:/nonexistent/key\n",
        encoding="utf-8")
    fake_py = tmp_path / "fake_python.cmd"
    fake_py.write_text(FAKE_PY_CMD, encoding="ascii")
    fake_sh = tmp_path / "fake_sh.cmd"
    fake_sh.write_text(FAKE_SH_CMD, encoding="ascii")
    py_log = tmp_path / "py.log"
    sh_log = tmp_path / "sh.log"
    log_path = tmp_path / "scheduler.log"
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("BEACON_")}
    env.update({
        "FAKE_PY_LOG": str(py_log),
        "FAKE_SH_LOG": str(sh_log),
        "FAKE_SH_RC": "0",
    })
    if extra_env:
        env.update(extra_env)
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
    if extra_args:
        cmd.extend(extra_args)
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)
    return proc, sh_log, py_log, log_path


def test_real_gateway_branch_still_run_night_sh_and_injects_runmode(tmp_path):
    proc, sh_log, py_log, log_path = _run_real_gateway_branch(tmp_path)
    log_text = (log_path.read_text(encoding="utf-8", errors="replace")
                if log_path.exists() else "")
    assert proc.returncode == 0, proc.stdout + proc.stderr + log_text
    sh_text = sh_log.read_text(encoding="utf-8", errors="replace")
    assert "run_night.sh" in sh_text
    assert "RUN_MODE=cycle" in sh_text
    assert "run_mode=cycle" in log_text
    # 真网关分支不得引入 mock
    assert "run_night_with_mock.py" not in log_text
    assert "run_night_with_mock.py" not in sh_text


def test_real_gateway_branch_runmode_override_precedence(tmp_path):
    # env BEACON_RUN_MODE=night → night
    proc, sh_log, _py_log, _log = _run_real_gateway_branch(
        tmp_path / "env_night", extra_env={"BEACON_RUN_MODE": "night"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RUN_MODE=night" in sh_log.read_text(encoding="utf-8",
                                                errors="replace")

    # -RunMode 参数优先于 env
    proc2, sh_log2, _py_log2, _log2 = _run_real_gateway_branch(
        tmp_path / "param_cycle",
        extra_args=["-RunMode", "cycle"],
        extra_env={"BEACON_RUN_MODE": "night"},
    )
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    assert "RUN_MODE=cycle" in sh_log2.read_text(encoding="utf-8",
                                                 errors="replace")


def test_real_gateway_branch_invalid_runmode_falls_back_to_night(tmp_path):
    proc, sh_log, _py_log, log_path = _run_real_gateway_branch(
        tmp_path, extra_args=["-RunMode", "bogus"])
    log_text = (log_path.read_text(encoding="utf-8", errors="replace")
                if log_path.exists() else "")
    assert proc.returncode == 0, proc.stdout + proc.stderr + log_text
    assert "RUN_MODE=night" in sh_log.read_text(encoding="utf-8",
                                                errors="replace")
    assert "非法取值" in log_text