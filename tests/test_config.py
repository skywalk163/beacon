# -*- coding: utf-8 -*-
"""灯台 Beacon · 配置 tests（优先级 env > yaml > 默认 / 密钥不进日志）。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import config as cfg_mod  # noqa: E402
from beacon import log as log_mod  # noqa: E402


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


def test_audit_log_writes_one_line_per_action(tmp_path):
    log_file = tmp_path / "beacon.log"
    log_mod.audit(log_file, "goal.add", goal_id="G-0001")
    log_mod.audit(log_file, "goal.add", goal_id="G-0002")
    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["action"] == "goal.add"
