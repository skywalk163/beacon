# -*- coding: utf-8 -*-
"""T-1027 · 值守配置落位 LLM 网关 + 定时器 env 注入测试。

不依赖 Windows/pwsh：用合成配置/环境覆盖模型解析优先级（env > yaml）、
示例 yaml 契约、scheduler_setup.ps1 静态契约与脱敏（密钥内容不落日志/任务 XML）。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from beacon import config as cfg_mod
from beacon import credential as cred_mod
from beacon import llm_client

REPO = Path(__file__).resolve().parent.parent
EXAMPLE_YAML = REPO / "config" / "beacon.example.yaml"
SCHEDULER_PS1 = REPO / "scripts" / "scheduler_setup.ps1"
RUNBOOK = REPO / "docs" / "runbook.md"


def _parse_simple_yaml(text: str) -> dict:
    """与 beacon/config.py _parse_yaml 同口径的极简解析（测试用）。"""
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def _resolve_llm_settings(yaml_cfg: dict, env: dict, param: str = "") -> dict:
    """镜像 scheduler_setup.ps1 的解析：进程 env > -LlmModel > yaml。"""
    def pick(env_key: str, yaml_key: str, default: str = "") -> str:
        value = str(env.get(env_key) or "").strip()
        if value:
            return value
        if default:
            value = str(param or "").strip()
            if value:
                return value
        return str(yaml_cfg.get(yaml_key) or "").strip()

    mapped_env = {}
    model = pick("BEACON_LLM_MODEL", "llm_model", default="PARAM")
    if model:
        mapped_env["BEACON_LLM_MODEL"] = model
    url = str(env.get("BEACON_LLM_URL") or "").strip() or \
        str(yaml_cfg.get("llm_url") or "").strip()
    if url:
        mapped_env["BEACON_LLM_URL"] = url
    key_file = str(env.get("BEACON_LLM_KEY_FILE") or "").strip() or \
        str(yaml_cfg.get("llm_key_file") or "").strip()
    if key_file:
        mapped_env["BEACON_LLM_KEY_FILE"] = key_file
    return mapped_env


# -- 示例 yaml 契约 --------------------------------------------------------

def test_example_yaml_has_llm_gateway_section_without_secret_value():
    text = EXAMPLE_YAML.read_text(encoding="utf-8")
    parsed = _parse_simple_yaml(text)
    assert parsed["llm_url"] == "http://127.0.0.1:8326/v1"
    assert parsed["llm_model"] == "buddy/hy4flash-free"
    assert parsed["llm_key_file"] == "~/.dsh/openai-gateway/api-key"
    # 只写密钥文件路径，绝不写密钥值（无 llm_api_key 之类赋值、无 sk- 形态值）
    assert not re.search(r"^\s*(llm_api_key|llm_key|BEACON_LLM_KEY)\s*[:=]",
                         text, re.M)
    assert not re.search(r"sk-[A-Za-z0-9]{8,}", text)
    assert "LLM 网关兜底" in text


def test_load_config_reads_llm_keys_from_yaml(tmp_path):
    cfg_file = tmp_path / "beacon.yaml"
    cfg_file.write_text(
        "llm_url: http://127.0.0.1:8326/v1\n"
        "llm_model: buddy/hy4flash-free\n"
        "llm_key_file: ~/.dsh/openai-gateway/api-key\n",
        encoding="utf-8")
    cfg = cfg_mod.load_config(cfg_file, env={})
    assert cfg["llm_url"] == "http://127.0.0.1:8326/v1"
    assert cfg["llm_model"] == "buddy/hy4flash-free"
    assert cfg["llm_key_file"] == "~/.dsh/openai-gateway/api-key"


# -- 模型解析优先级：env > yaml，未配置不启用 ------------------------------

def test_llm_model_resolution_env_overrides_yaml(tmp_path):
    key_file = tmp_path / "api-key"
    key_file.write_text("test-key-value\n", encoding="utf-8")
    yaml_cfg = {
        "llm_url": "http://127.0.0.1:8326/v1",
        "llm_model": "buddy/hy4flash-free",
        "llm_key_file": str(key_file),
    }
    # 仅 yaml：映射后启用兜底，模型来自 yaml
    mapped = _resolve_llm_settings(yaml_cfg, env={})
    assert mapped["BEACON_LLM_MODEL"] == "buddy/hy4flash-free"
    resolved = llm_client.resolve_config(mapped)
    assert resolved["enabled"] is True
    assert resolved["model"] == "buddy/hy4flash-free"
    assert resolved["url"] == "http://127.0.0.1:8326/v1"

    # env 优先：覆盖 yaml 的 model / url
    env = {
        "BEACON_LLM_MODEL": "env/model",
        "BEACON_LLM_URL": "http://127.0.0.1:9999/v1",
    }
    mapped_env = _resolve_llm_settings(yaml_cfg, env=env)
    assert mapped_env["BEACON_LLM_MODEL"] == "env/model"
    assert mapped_env["BEACON_LLM_URL"] == "http://127.0.0.1:9999/v1"
    resolved_env = llm_client.resolve_config(mapped_env)
    assert resolved_env["enabled"] is True
    assert resolved_env["model"] == "env/model"
    assert resolved_env["url"] == "http://127.0.0.1:9999/v1"


def test_llm_model_missing_in_env_and_yaml_keeps_fallback_disabled(tmp_path):
    key_file = tmp_path / "api-key"
    key_file.write_text("test-key-value\n", encoding="utf-8")
    yaml_cfg = {"llm_url": "http://127.0.0.1:8326/v1",
                "llm_model": "", "llm_key_file": str(key_file)}
    mapped = _resolve_llm_settings(yaml_cfg, env={})
    assert "BEACON_LLM_MODEL" not in mapped
    assert llm_client.resolve_config(mapped)["enabled"] is False


def test_llm_model_param_used_when_env_empty(tmp_path):
    key_file = tmp_path / "api-key"
    key_file.write_text("test-key-value\n", encoding="utf-8")
    yaml_cfg = {"llm_url": "http://127.0.0.1:8326/v1",
                "llm_model": "yaml/model", "llm_key_file": str(key_file)}
    mapped = _resolve_llm_settings(yaml_cfg, env={}, param="param/model")
    assert mapped["BEACON_LLM_MODEL"] == "param/model"
    # env 仍然优先于参数
    mapped2 = _resolve_llm_settings(
        yaml_cfg, env={"BEACON_LLM_MODEL": "env/model"}, param="param/model")
    assert mapped2["BEACON_LLM_MODEL"] == "env/model"


# -- scheduler_setup.ps1 静态契约 ----------------------------------------

@pytest.fixture(scope="module")
def ps1_text():
    return SCHEDULER_PS1.read_text(encoding="utf-8-sig")


def test_scheduler_script_has_llm_model_param_and_helpers(ps1_text):
    assert "[string]$LlmModel" in ps1_text
    assert "function Resolve-BeaconLlmModel" in ps1_text
    assert "function Get-BeaconLlmKeyState" in ps1_text
    assert "function Get-BeaconConfigValue" in ps1_text
    assert "Get-BeaconConfigValue 'llm_model'" in ps1_text


def test_scheduler_script_register_injects_model_into_task_args(ps1_text):
    # -LlmModel 追加进任务启动参数（模型名非密钥可写；密钥不进任务 XML）
    assert "-LlmModel" in ps1_text
    assert " -LlmModel \"{0}\"" in ps1_text
    assert "$argStr += (' -LlmModel" in ps1_text
    assert "$resolvedModel = Resolve-BeaconLlmModel" in ps1_text
    assert "API_KEY" not in ps1_text.upper().replace("API-KEY", "")


def test_scheduler_script_status_shows_effective_model(ps1_text):
    assert "LLM 网关兜底：模型=" in ps1_text
    assert "来源=" in ps1_text
    assert "进程环境 BEACON_LLM_MODEL" in ps1_text
    assert "配置 yaml llm_model" in ps1_text
    assert "未配置（兜底未启用）" in ps1_text


def test_scheduler_script_runnow_maps_yaml_to_env_before_run_night(ps1_text):
    assert "$env:BEACON_LLM_MODEL = $resolvedModel" in ps1_text
    assert "$env:BEACON_LLM_URL = $cfgLlmUrl" in ps1_text
    assert "$env:BEACON_LLM_KEY_FILE = $cfgKeyFile" in ps1_text
    # 注入发生在 run-night 之前
    idx_inject = ps1_text.index("$env:BEACON_LLM_MODEL = $resolvedModel")
    idx_runnight = ps1_text.index("& $PythonPath -m beacon.cli run-night")
    assert idx_inject < idx_runnight


def test_scheduler_script_env_precedence_order(ps1_text):
    body = ps1_text.split("function Resolve-BeaconLlmModel", 1)[1]
    body = body.split("function Get-BeaconLlmKeyState", 1)[0]
    i_env = body.index("$env:BEACON_LLM_MODEL")
    i_param = body.index("$LlmModel")
    i_yaml = body.index("Get-BeaconConfigValue 'llm_model'")
    assert i_env < i_param < i_yaml


def test_scheduler_script_redacts_key_content(ps1_text):
    # 密钥只检查是否可读（Test-Path），不 Get-Content、不回显值
    assert "密钥文件可读" in ps1_text
    assert "密钥文件缺失" in ps1_text
    assert "环境变量已配置" in ps1_text
    get_content_lines = [ln for ln in ps1_text.splitlines()
                         if "Get-Content" in ln]
    assert get_content_lines
    assert all("ConfigPath" in ln for ln in get_content_lines)
    # 日志/Status 行只引用状态词，不打印密钥变量值
    log_lines = [ln for ln in ps1_text.splitlines()
                 if "LLM 网关兜底" in ln and "Write-Output" not in ln]
    assert all("$env:BEACON_LLM_KEY" not in ln for ln in log_lines)
    assert re.search(r"if \(\$env:BEACON_LLM_KEY\) \{ return '环境变量已配置' \}",
                     ps1_text)


# -- runbook 章节 -----------------------------------------------------------

def test_runbook_has_llm_gateway_watch_section():
    text = RUNBOOK.read_text(encoding="utf-8")
    assert "## 6.4 LLM 网关兜底值守配置（T-1027）" in text
    assert "llm_url: http://127.0.0.1:8326/v1" in text
    assert "llm_model: buddy/hy4flash-free" in text
    assert "llm_key_file: ~/.dsh/openai-gateway/api-key" in text
    assert "scheduler_setup.ps1 -Action Status" in text
    assert "### 6.4.3 验证记录" in text


# -- T-1039：RunNow 凭据要求裁剪（网关兜底零 harness token 放行 / fail-closed） --

class _EnvBackend:
    """按环境变量名存值的假后端（复刻 credential.EnvBackend）。"""

    name = "env"

    def __init__(self, values: dict):
        self.values = dict(values)

    def available(self) -> bool:
        return True

    def get(self, spec):
        return self.values.get(spec.env, "")


def _credential_require_names(yaml_cfg: dict, env: dict, param: str = "") -> list[str]:
    """镜像 scheduler_setup.ps1 T-1039 的 Get-BeaconCredentialRequireArgs 决策。

    有 llm_model（网关兜底可用）→ 只要求 lightmem_token；
    无 llm_model → 要求 lightmem_token + harness_token（fail-closed）。
    """
    mapped = _resolve_llm_settings(yaml_cfg, env, param)
    model = str(mapped.get("BEACON_LLM_MODEL") or "").strip()
    if model:
        return ["lightmem_token"]
    return ["lightmem_token", "harness_token"]


_GW_MODEL = {"llm_model": "buddy/hy4flash-free"}


def test_gateway_fallback_allows_zero_harness_token():
    """网关兜底模式（有 llm_model，无 harness_token）→ 只 require lightmem，放行。"""
    env = {}  # 零 harness token，也没有 llm_model env；模型来自 yaml
    names = _credential_require_names(_GW_MODEL, env)
    assert names == ["lightmem_token"]
    # 真实 credential.require 只用 lightmem → 通过（不放宽 lightmem 要求）
    backend = _EnvBackend({"BEACON_LIGHTMEM_TOKEN": "lm-token"})
    values = cred_mod.require(names, backends=[backend], environ={})
    assert values["BEACON_LIGHTMEM_TOKEN"] == "lm-token"


def test_no_fallback_without_harness_token_still_blocked():
    """无兜底（无 llm_model）+ 无 harness_token → 双凭据 require，缺 harness 拦下。"""
    names = _credential_require_names({}, {})  # 无模型 → 直连模式
    assert names == ["lightmem_token", "harness_token"]
    backend = _EnvBackend({"BEACON_LIGHTMEM_TOKEN": "lm-token"})  # harness 缺失
    with pytest.raises(cred_mod.CredentialMissing) as exc:
        cred_mod.require(names, backends=[backend], environ={})
    assert "BEACON_HARNESS_TOKEN" in str(exc.value)


def test_lightmem_missing_blocked_even_with_fallback():
    """网关兜底模式也不能放行 lightmem 缺失（收口强步骤不降级）。"""
    names = _credential_require_names(_GW_MODEL, {})
    assert names == ["lightmem_token"]
    backend = _EnvBackend({})  # lightmem 也缺
    with pytest.raises(cred_mod.CredentialMissing) as exc:
        cred_mod.require(names, backends=[backend], environ={})
    assert "BEACON_LIGHTMEM_TOKEN" in str(exc.value)


def test_direct_mode_with_harness_present_passes():
    """直连模式（无 llm_model）但 harness token 已配置 → 双凭据通过。"""
    names = _credential_require_names({}, {})
    assert names == ["lightmem_token", "harness_token"]
    backend = _EnvBackend({
        "BEACON_LIGHTMEM_TOKEN": "lm-token",
        "BEACON_HARNESS_TOKEN": "hs-token",
    })
    values = cred_mod.require(names, backends=[backend], environ={})
    assert set(values) == {"BEACON_LIGHTMEM_TOKEN", "BEACON_HARNESS_TOKEN"}


def test_gateway_fallback_require_args_static_contract(ps1_text):
    """ps1 静态契约：兜底分支只 --names lightmem_token，直连分支默认双凭据。"""
    body = SCHEDULER_PS1.read_text(encoding="utf-8-sig")
    assert "function Test-BeaconGatewayFallback" in body
    assert "function Get-BeaconCredentialRequireArgs" in body
    assert "'--require', '--names', 'lightmem_token'" in body
    assert "return @('--require')" in body
    # RunNow 实际使用动态参数，而不是写死双凭据
    assert "$credRequireArgs = Get-BeaconCredentialRequireArgs" in body
    assert "-m beacon.credential @credRequireArgs" in body
    assert "-m beacon.credential --require *>> $LogPath" not in body


def test_gateway_fallback_predicate_uses_only_model_name():
    """兜底判定只看模型名（Resolve-BeaconLlmModel），不读取密钥内容。"""
    body = SCHEDULER_PS1.read_text(encoding="utf-8-sig")
    fn = body.split("function Test-BeaconGatewayFallback", 1)[1]
    fn = fn.split("function Get-BeaconCredentialRequireArgs", 1)[0]
    assert "Resolve-BeaconLlmModel" in fn
    assert "BEACON_LLM_KEY" not in fn  # 不碰密钥值


def test_credential_failure_alert_is_redacted(ps1_text):
    """告警消息固定模板，不含任何 token 值/环境变量值。"""
    alert_lines = [ln for ln in ps1_text.splitlines()
                   if "credential.require 失败" in ln or "值守凭据缺失" in ln]
    assert alert_lines
    assert all("$env:BEACON_LIGHTMEM_TOKEN" not in ln
               and "$env:BEACON_HARNESS_TOKEN" not in ln for ln in alert_lines)
    assert "install_credentials.ps1 -Action Status" in ps1_text