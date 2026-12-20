# -*- coding: utf-8 -*-
"""灯台 Beacon · 配置 tests（优先级 env > yaml > 默认 / 密钥不进日志）。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import config as cfg_mod  # noqa: E402
from beacon import log as log_mod  # noqa: E402
from beacon import llm_client as llm_mod  # noqa: E402


def test_defaults_when_no_file(tmp_path):
    cfg = cfg_mod.load_config(tmp_path / "absent.yaml", env={})
    assert cfg["goals_dir"] == "goals"
    assert cfg["lease_minutes"] == 120
    assert cfg["max_retries"] == 3


def test_yaml_overrides_defaults(tmp_path):
    path = tmp_path / "beacon.yaml"
    path.write_text("goals_dir: goals-custom\nlease_minutes: 60\n",
                    encoding="utf-8")
    cfg = cfg_mod.load_config(path, env={})
    assert cfg["goals_dir"] == "goals-custom"
    assert cfg["lease_minutes"] == 60


def test_env_beats_yaml(tmp_path):
    path = tmp_path / "beacon.yaml"
    path.write_text("goals_dir: from-yaml\n", encoding="utf-8")
    cfg = cfg_mod.load_config(path,
                              env={"BEACON_GOALS_DIR": "from-env"})
    assert cfg["goals_dir"] == "from-env"


def test_env_beats_default(tmp_path):
    cfg = cfg_mod.load_config(tmp_path / "absent.yaml",
                              env={"BEACON_MAX_RETRIES": "7"})
    assert cfg["max_retries"] == 7


def test_secret_only_from_env(tmp_path):
    path = tmp_path / "beacon.yaml"
    path.write_text("webhook_token: should-be-ignored\n", encoding="utf-8")
    cfg = cfg_mod.load_config(path, env={})
    assert "webhook_token" not in cfg
    cfg = cfg_mod.load_config(path,
                              env={"BEACON_WEBHOOK_TOKEN": "s3cret-value"})
    assert cfg["webhook_token"] == "s3cret-value"


def test_audit_log_redacts_secrets(tmp_path):
    log_file = tmp_path / "beacon.log"
    token = "SUPER-SECRET-TOKEN-VALUE-1234567890"
    entry = log_mod.audit(log_file, "webhook.send",
                          url="https://example.com/hook",
                          webhook_token=token,
                          extra={"nested": {"api_key": "k" * 30}})
    assert entry["webhook_token"] == "***"
    text = log_file.read_text(encoding="utf-8")
    assert token not in text
    assert "api_key" in text  # 键名保留便于审计
    assert "SUPER-SECRET" not in text
    # JSON 行合法
    json.loads(text.strip())


# -- T-1038：llm_* -> BEACON_LLM_* 映射（env 优先，仅非密钥字段） ------------

def test_llm_env_map_is_non_secret_only():
    mapping = cfg_mod.llm_env_map()
    assert mapping == {
        "llm_url": "BEACON_LLM_URL",
        "llm_model": "BEACON_LLM_MODEL",
        "llm_key_file": "BEACON_LLM_KEY_FILE",
        "llm_timeout": "BEACON_LLM_TIMEOUT",
    }
    # 密钥值字段绝不出现在映射里
    assert "BEACON_LLM_KEY" not in mapping.values()
    assert "llm_key" not in mapping  # 只有 llm_key_file（路径）


def test_yaml_llm_keys_map_into_env(tmp_path):
    """仅靠配置文件（env 空）→ llm_* 映射进 BEACON_LLM_*，兜底可识别。"""
    path = tmp_path / "beacon.yaml"
    path.write_text(
        "llm_url: http://127.0.0.1:8326/v1\n"
        "llm_model: buddy/hy4flash-free\n"
        "llm_key_file: ~/.dsh/openai-gateway/api-key\n"
        "llm_timeout: 45\n",
        encoding="utf-8")
    env: dict = {}
    cfg = cfg_mod.load_config(path, env=env)
    assert cfg["llm_url"] == "http://127.0.0.1:8326/v1"
    assert cfg["llm_model"] == "buddy/hy4flash-free"
    assert env["BEACON_LLM_URL"] == "http://127.0.0.1:8326/v1"
    assert env["BEACON_LLM_MODEL"] == "buddy/hy4flash-free"
    assert env["BEACON_LLM_KEY_FILE"] == "~/.dsh/openai-gateway/api-key"
    assert env["BEACON_LLM_TIMEOUT"] == "45"
    # 映射未写入密钥值字段
    assert "BEACON_LLM_KEY" not in env


def test_explicit_env_beats_yaml_llm(tmp_path):
    """显式 BEACON_LLM_* env 存在时，配置回退不覆盖。"""
    path = tmp_path / "beacon.yaml"
    path.write_text(
        "llm_url: http://from-yaml:8326/v1\n"
        "llm_model: model-from-yaml\n"
        "llm_timeout: 45\n",
        encoding="utf-8")
    env = {
        "BEACON_LLM_URL": "http://from-env:9999/v1",
        "BEACON_LLM_MODEL": "model-from-env",
        "BEACON_LLM_TIMEOUT": "7",
    }
    cfg_mod.load_config(path, env=env)
    assert env["BEACON_LLM_URL"] == "http://from-env:9999/v1"
    assert env["BEACON_LLM_MODEL"] == "model-from-env"
    assert env["BEACON_LLM_TIMEOUT"] == "7"


def test_missing_llm_model_does_not_enable_fallback(tmp_path):
    """配置缺 llm_model 时，llm_client 的 opt-in 兜底不启用。"""
    path = tmp_path / "beacon.yaml"
    path.write_text("llm_url: http://127.0.0.1:8326/v1\n", encoding="utf-8")
    key_file = tmp_path / "api-key"
    key_file.write_text("test-key-value\n", encoding="utf-8")
    env = {"BEACON_LLM_KEY_FILE": str(key_file)}
    cfg_mod.load_config(path, env=env)
    # 没有 llm_model → llm_client.resolve_config 不启用（opt-in 语义不变）
    resolved = llm_mod.resolve_config(env)
    assert resolved["enabled"] is False


def test_llm_key_file_path_never_logged(tmp_path, capsys):
    """密钥文件路径可映射，但任何密钥值都不写进 stdout/日志。"""
    path = tmp_path / "beacon.yaml"
    path.write_text(
        "llm_model: buddy/hy4flash-free\n"
        "llm_key_file: /secret/dir/api-key\n",
        encoding="utf-8")
    env: dict = {}
    cfg = cfg_mod.load_config(path, env=env)
    out = capsys.readouterr().out
    assert cfg["llm_key_file"] == "/secret/dir/api-key"
    assert env["BEACON_LLM_KEY_FILE"] == "/secret/dir/api-key"
    # 配置加载输出里没有把密钥值/路径以外的东西打印出来
    assert "api-key" not in out  # 静默映射，不打印路径到日志
    assert "BEACON_LLM_KEY" not in out


def test_audit_log_writes_one_line_per_action(tmp_path):
    log_file = tmp_path / "beacon.log"
    log_mod.audit(log_file, "goal.add", goal_id="G-0001")
    log_mod.audit(log_file, "goal.add", goal_id="G-0002")
    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["action"] == "goal.add"
