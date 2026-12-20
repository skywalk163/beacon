# -*- coding: utf-8 -*-
"""T-1018 · 值守凭据统一读取层（beacon/credential.py）测试。

全部用可注入的假后端，不依赖 Windows：真机凭据管理器/注册表后端在
Windows 上才会 available()，测试用 FakeBackend 精确复刻三级优先级。
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import credential as cred  # noqa: E402

SECRET_LIGHTMEM = "lm-s3cret-token-0001"
SECRET_HARNESS = "hs-s3cret-token-0002"


class FakeBackend:
    """按环境变量名存值的假后端（可声明不可用）。"""

    def __init__(self, name: str, values: dict | None = None,
                 available: bool = True):
        self.name = name
        self.values = dict(values or {})
        self._available = available
        self.reads: list[str] = []

    def available(self) -> bool:
        return self._available

    def get(self, spec):
        self.reads.append(spec.env)
        return self.values.get(spec.env, "")


def _chain(env=None, credman=None, userenv=None, userenv_available=True):
    return [
        FakeBackend(cred.SOURCE_ENV, env or {}),
        FakeBackend(cred.SOURCE_CREDENTIAL_MANAGER, credman or {},
                    available=credman is not None),
        FakeBackend(cred.SOURCE_USER_ENV, userenv or {},
                    available=userenv_available),
    ]


def test_priority_env_beats_credential_manager_and_user_env():
    backends = _chain(
        env={"BEACON_LIGHTMEM_TOKEN": "from-env"},
        credman={"BEACON_LIGHTMEM_TOKEN": "from-credman"},
        userenv={"BEACON_LIGHTMEM_TOKEN": "from-user-env"})
    found = cred.lookup("lightmem_token", backends=backends)
    assert found is not None
    assert found.value == "from-env"
    assert found.source == cred.SOURCE_ENV


def test_priority_credential_manager_beats_user_env():
    backends = _chain(
        credman={"BEACON_LIGHTMEM_TOKEN": "from-credman"},
        userenv={"BEACON_LIGHTMEM_TOKEN": "from-user-env"})
    found = cred.lookup("lightmem_token", backends=backends)
    assert found is not None
    assert found.value == "from-credman"
    assert found.source == cred.SOURCE_CREDENTIAL_MANAGER


def test_fallback_to_user_env_when_higher_backends_empty():
    backends = _chain(userenv={"BEACON_HARNESS_TOKEN": "from-user-env"})
    found = cred.lookup("harness_token", backends=backends)
    assert found is not None
    assert found.value == "from-user-env"
    assert found.source == cred.SOURCE_USER_ENV


def test_unavailable_backend_is_skipped_without_error():
    backends = [
        FakeBackend(cred.SOURCE_ENV, {}, available=False),
        FakeBackend(cred.SOURCE_CREDENTIAL_MANAGER, {}, available=False),
        FakeBackend(cred.SOURCE_USER_ENV,
                    {"BEACON_HARNESS_TOKEN": "only-source"}),
    ]
    found = cred.lookup("harness_token", backends=backends)
    assert found is not None and found.value == "only-source"


def test_resolve_missing_raises_with_names_but_no_values():
    backends = _chain()
    with pytest.raises(cred.CredentialMissing) as exc:
        cred.resolve("lightmem_token", backends=backends)
    message = str(exc.value)
    assert "BEACON_LIGHTMEM_TOKEN" in message
    assert "install_credentials.ps1" in message
    assert "s3cret" not in message


def test_require_reports_all_missing_at_once():
    backends = _chain(env={"BEACON_HARNESS_TOKEN": SECRET_HARNESS})
    with pytest.raises(cred.CredentialMissing) as exc:
        cred.require(backends=backends)
    assert exc.value.missing == ["BEACON_LIGHTMEM_TOKEN"]
    values = cred.require(backends=_chain(
        env={"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM,
             "BEACON_HARNESS_TOKEN": SECRET_HARNESS}))
    assert values == {"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM,
                      "BEACON_HARNESS_TOKEN": SECRET_HARNESS}


def test_mask_report_has_source_and_length_but_never_values():
    backends = _chain(
        credman={"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM},
        userenv={"BEACON_HARNESS_TOKEN": SECRET_HARNESS})
    report = cred.mask_report(backends=backends)
    assert report["BEACON_LIGHTMEM_TOKEN"]["present"] is True
    assert report["BEACON_LIGHTMEM_TOKEN"]["source"] == \
        cred.SOURCE_CREDENTIAL_MANAGER
    assert report["BEACON_LIGHTMEM_TOKEN"]["length"] == len(SECRET_LIGHTMEM)
    assert report["BEACON_HARNESS_TOKEN"]["source"] == cred.SOURCE_USER_ENV
    dumped = json.dumps(report, ensure_ascii=False)
    assert SECRET_LIGHTMEM not in dumped
    assert SECRET_HARNESS not in dumped
    # 后端可用性也如实报告
    names = {b["name"] for b in report["BEACON_LIGHTMEM_TOKEN"]["backends"]}
    assert cred.SOURCE_CREDENTIAL_MANAGER in names


def test_mask_report_marks_missing_with_target_name():
    report = cred.mask_report(backends=_chain())
    item = report["BEACON_HARNESS_TOKEN"]
    assert item["present"] is False and item["length"] == 0
    assert item["target"] == "beacon/harness_token"


def test_rotation_reads_new_value_after_backend_change():
    credman = FakeBackend(cred.SOURCE_CREDENTIAL_MANAGER,
                          {"BEACON_LIGHTMEM_TOKEN": "old-token"})
    backends = [FakeBackend(cred.SOURCE_ENV, {}), credman]
    assert cred.resolve("lightmem_token", backends=backends) == "old-token"
    credman.values["BEACON_LIGHTMEM_TOKEN"] = "rotated-token"
    assert cred.resolve("lightmem_token", backends=backends) == "rotated-token"


def test_load_into_environ_fills_missing_and_keeps_existing():
    environ = {"BEACON_HARNESS_TOKEN": "manual-override"}
    backends = _chain(
        credman={"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM,
                 "BEACON_HARNESS_TOKEN": SECRET_HARNESS})
    loaded = cred.load_into_environ(environ=environ, backends=backends)
    assert loaded == ["BEACON_LIGHTMEM_TOKEN"]
    assert environ["BEACON_LIGHTMEM_TOKEN"] == SECRET_LIGHTMEM
    assert environ["BEACON_HARNESS_TOKEN"] == "manual-override"


def test_spec_for_accepts_key_and_env_aliases():
    assert cred.spec_for("lightmem_token").env == "BEACON_LIGHTMEM_TOKEN"
    assert cred.spec_for("BEACON_LIGHTMEM_TOKEN").target == \
        "beacon/lightmem_token"
    custom = cred.spec_for("alert_token")
    assert custom.env == "BEACON_ALERT_TOKEN"
    assert custom.target == "beacon/alert_token"


def test_default_backends_report_platform_availability():
    chain = cred.default_backends(environ={})
    names = [b.name for b in chain]
    assert names[0] == cred.SOURCE_ENV
    if sys.platform == "win32":
        assert chain[1].available() is True
        assert chain[2].available() is True
    else:
        assert chain[1].available() is False
        assert chain[2].available() is False


def test_cli_status_json_is_masked(monkeypatch, capsys):
    monkeypatch.setattr(
        cred, "default_backends",
        lambda environ=None: _chain(
            credman={"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM},
            userenv={"BEACON_HARNESS_TOKEN": SECRET_HARNESS}))
    rc = cred.main(["--status", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["BEACON_LIGHTMEM_TOKEN"]["present"] is True
    assert SECRET_LIGHTMEM not in out and SECRET_HARNESS not in out


def test_cli_require_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(cred, "default_backends",
                        lambda environ=None: _chain())
    assert cred.main(["--require", "--json"]) == 1
    monkeypatch.setattr(
        cred, "default_backends",
        lambda environ=None: _chain(
            env={"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM,
                 "BEACON_HARNESS_TOKEN": SECRET_HARNESS}))
    assert cred.main(["--require", "--json"]) == 0


def test_cli_status_human_output_is_masked(monkeypatch, capsys):
    monkeypatch.setattr(
        cred, "default_backends",
        lambda environ=None: _chain(
            credman={"BEACON_LIGHTMEM_TOKEN": SECRET_LIGHTMEM}))
    assert cred.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "长度" in out and "[MISS]" in out
    assert SECRET_LIGHTMEM not in out


def test_install_script_never_writes_plaintext_files():
    script = Path(__file__).resolve().parent.parent / "scripts" / \
        "install_credentials.ps1"
    text = script.read_text(encoding="utf-8-sig")
    assert "CredWrite" in text and "Read-Host" in text and "-AsSecureString" in text
    # 不允许把 token 落到文件/仓/任务参数
    for forbidden in ("Set-Content", "Out-File", "Add-Content", "Export-Clixml"):
        assert forbidden not in text
    assert "beacon/lightmem_token" in text and "beacon/harness_token" in text


@pytest.mark.skipif(not (shutil.which("powershell") or shutil.which("pwsh")),
                    reason="PowerShell 不可用（Windows 值守机执行）")
def test_install_script_status_runs_and_masks(tmp_path):
    import os
    import subprocess
    ps = shutil.which("powershell") or shutil.which("pwsh")
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("BEACON_")}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    proc = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(Path(__file__).resolve().parent.parent / "scripts"
             / "install_credentials.ps1"),
         "-Action", "Status", "-RepoRoot",
         str(Path(__file__).resolve().parent.parent)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert "灯台值守凭据" in proc.stdout
    assert "BEACON_LIGHTMEM_TOKEN" in proc.stdout
