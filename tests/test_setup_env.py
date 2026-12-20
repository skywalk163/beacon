# -*- coding: utf-8 -*-
"""T-0978 · scripts/setup_env.ps1 凭据读取与脱敏输出 tests（真跑 PowerShell）。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "setup_env.ps1"
PS = shutil.which("powershell") or shutil.which("pwsh")


def _clean_env(**extra):
    env = {}
    for k, v in os.environ.items():
        if k.upper() in {
            "BEACON_LIGHTMEM_TOKEN", "BEACON_HARNESS_TOKEN",
            "BEACON_LIGHTMEM_TENANT", "BEACON_LIGHTMEM_USER",
            "BEACON_DSH_CONFIG", "BEACON_HARNESS_URL", "BEACON_HARNESS_MODEL",
        }:
            continue
        env[k] = v
    env.update(extra)
    return env


def _run(args, cwd, env):
    return subprocess.run(
        [PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(SCRIPT), *args],
        cwd=str(cwd), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120)


@pytest.fixture()
def fake_sources(tmp_path):
    dsh = tmp_path / "cordis.patch.yml"
    dsh.write_text(
        "plugins:\n"
        "  - id: mcp-lightmem\n"
        "    name: lightmem\n"
        "    headers:\n"
        "      Authorization: 'Bearer dsh-secret-token-123'\n",
        encoding="utf-8")
    henv = tmp_path / "harness.env"
    henv.write_text("OTHER=1\nHARNESS_TOKEN=harness-secret-456\n",
                    encoding="utf-8")
    return dsh, henv


def _parse_ps1(stdout: str) -> dict:
    out = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^\$env:([A-Z0-9_]+)\s*=\s*'(.*)'$", line)
        assert m, f"unexpected stdout line: {line!r}"
        out[m.group(1)] = m.group(2).replace("''", "'")
    return out


def test_ps1_outputs_assignments_and_masks_status(tmp_path, fake_sources):
    if not PS:
        pytest.skip("PowerShell 不可用")
    dsh, henv = fake_sources
    r = _run(["-RepoRoot", str(tmp_path), "-DshConfigPath", str(dsh),
              "-HarnessEnvPaths", str(henv)], tmp_path, _clean_env())
    assert r.returncode == 0, r.stderr
    vals = _parse_ps1(r.stdout)
    assert vals == {
        "BEACON_LIGHTMEM_TOKEN": "dsh-secret-token-123",
        "BEACON_HARNESS_TOKEN": "harness-secret-456",
    }
    # 状态只写 stderr：含长度与来源，不含 token 值
    assert "长度 20" in r.stderr
    assert "长度 18" in r.stderr
    assert "dsh-config" in r.stderr
    assert "harness-env" in r.stderr
    assert "dsh-secret-token-123" not in r.stderr
    assert "harness-secret-456" not in r.stderr


def test_sh_format_exports(tmp_path, fake_sources):
    if not PS:
        pytest.skip("PowerShell 不可用")
    dsh, henv = fake_sources
    r = _run(["-RepoRoot", str(tmp_path), "-DshConfigPath", str(dsh),
              "-HarnessEnvPaths", str(henv), "-Format", "sh"],
             tmp_path, _clean_env())
    assert r.returncode == 0, r.stderr
    assert "export BEACON_LIGHTMEM_TOKEN='dsh-secret-token-123'" in r.stdout
    assert "export BEACON_HARNESS_TOKEN='harness-secret-456'" in r.stdout


def test_missing_tokens_exit_nonzero(tmp_path):
    if not PS:
        pytest.skip("PowerShell 不可用")
    r = _run(["-RepoRoot", str(tmp_path),
              "-DshConfigPath", str(tmp_path / "none.yml"),
              "-HarnessEnvPaths", str(tmp_path / "none.env")],
             tmp_path, _clean_env())
    assert r.returncode != 0
    assert r.stdout.strip() == ""
    assert "BEACON_LIGHTMEM_TOKEN: 缺失" in r.stderr
    assert "BEACON_HARNESS_TOKEN: 缺失" in r.stderr


def test_env_token_overrides_sources(tmp_path, fake_sources):
    if not PS:
        pytest.skip("PowerShell 不可用")
    dsh, henv = fake_sources
    env = _clean_env(BEACON_LIGHTMEM_TOKEN="env-token-789",
                     BEACON_HARNESS_TOKEN="env-harness-000")
    r = _run(["-RepoRoot", str(tmp_path), "-DshConfigPath", str(dsh),
              "-HarnessEnvPaths", str(henv)], tmp_path, env)
    assert r.returncode == 0, r.stderr
    vals = _parse_ps1(r.stdout)
    assert vals["BEACON_LIGHTMEM_TOKEN"] == "env-token-789"
    assert vals["BEACON_HARNESS_TOKEN"] == "env-harness-000"
    assert "来源 env" in r.stderr
    assert "env-token-789" not in r.stderr


def test_check_mode_no_stdout(tmp_path, fake_sources):
    if not PS:
        pytest.skip("PowerShell 不可用")
    dsh, henv = fake_sources
    r = _run(["-RepoRoot", str(tmp_path), "-DshConfigPath", str(dsh),
              "-HarnessEnvPaths", str(henv), "-Check"],
             tmp_path, _clean_env())
    assert r.returncode == 0
    assert r.stdout.strip() == ""
    assert "已配置" in r.stderr