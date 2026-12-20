# -*- coding: utf-8 -*-
"""灯台 Beacon · 配置加载。

优先级：环境变量（BEACON_ 前缀）> config/beacon.yaml > 内置默认值。
密钥类字段（webhook token 等）只从环境变量读，不进仓内配置文件，
也不进日志（log.py 落盘前过滤敏感字段）。

T-1038：值守配置里的 ``llm_*`` 需要真正启用网关兜底——``load_config()``
会把 yaml 的 ``llm_*`` 映射进 ``BEACON_LLM_*`` 环境变量（仅当对应 env 未
显式设置时），让 ``preflight`` / ``llm_client.resolve_config()`` 的 opt-in
探针识别到兜底已配置。只写 URL / 模型名 / 密钥文件路径 / 超时，绝不写密钥值。
"""
from __future__ import annotations

import os
from pathlib import Path

ENV_PREFIX = "BEACON_"

# 内置默认值（标量配置；密钥一律走环境变量）
DEFAULTS: dict = {
    "goals_dir": "goals",
    "drafts_dir": "drafts",
    "log_file": "beacon.log",
    "log_level": "INFO",
    "daily_report": "reports/daily.md",
    "ledger_path": "",
    "risk_rules": "config/risk_rules.yaml",
    "agents_csv": "config/agents.csv",
    "hive_dir": "",
    "lease_minutes": 120,
    "max_retries": 3,
    "circuit_fail_threshold": 3,
    "circuit_alert_threshold": 10,
    "watch_interval_seconds": 60,
    # T-1038：LLM 网关兜底配置（非密钥；只放 URL/模型名/密钥文件路径/超时）
    "llm_url": "",
    "llm_model": "",
    "llm_key_file": "",
    "llm_timeout": "",
}

# T-1038：llm_* 配置键 -> BEACON_LLM_* 环境变量映射。
# 注意只映射非密钥字段；真正的密钥值（BEACON_LLM_KEY）绝不由此注入。
LLM_ENV_MAP: dict[str, str] = {
    "llm_url": "BEACON_LLM_URL",
    "llm_model": "BEACON_LLM_MODEL",
    "llm_key_file": "BEACON_LLM_KEY_FILE",
    "llm_timeout": "BEACON_LLM_TIMEOUT",
}

# 需要布尔化的键（yaml/默认值字符串转 bool）
_BOOL_KEYS = {"auto_decompose", "sync"}

# 密钥类键：只允许环境变量提供，yaml 里出现即告警并忽略
SECRET_KEYS = ("webhook_token", "daily_report_token", "cluster_token")


class ConfigError(ValueError):
    """配置文件损坏或密钥落盘。"""


def _parse_scalar(key: str, value):
    """标量弱类型化：布尔键、整数键、其余字符串。"""
    if key in _BOOL_KEYS:
        if isinstance(value, str):
            return value.strip().lower() in ("true", "yes", "on", "1")
        return bool(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return value


def _parse_yaml(text: str) -> dict:
    """极简 YAML 解析器：只支持顶层标量键值（灯台配置够用）。

    支持：key: value、key: "quoted"、# 注释。不支持嵌套/列表。
    """
    meta: dict = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1]
        meta[key] = value
    return meta


def _from_env(env: dict | None = None) -> dict:
    """环境变量覆盖：BEACON_<KEY> -> key。"""
    env = env if env is not None else dict(os.environ)
    overrides: dict = {}
    for key in DEFAULTS:
        raw = env.get(ENV_PREFIX + key.upper(), "")
        if raw == "":
            continue
        overrides[key] = _parse_scalar(key, raw)
    # 密钥类：环境变量是唯一合法来源
    for secret in SECRET_KEYS:
        raw = env.get(ENV_PREFIX + secret.upper(), "")
        if raw:
            overrides[secret] = raw
    return overrides


def _llm_env_injections(config: dict, env: dict) -> dict:
    """算出要把哪些 llm_* 配置值映射进 BEACON_LLM_* 环境变量。

    只在对应 env 未显式设置（空/不存在）时注入——env 优先，不覆盖显式 env。
    只写非密钥字段（URL / 模型名 / 密钥文件路径 / 超时），返回值也不含密钥值。
    """
    injections: dict[str, str] = {}
    for key, env_name in LLM_ENV_MAP.items():
        value = config.get(key)
        if value is None or str(value).strip() == "":
            continue
        if str(env.get(env_name) or "").strip():
            continue  # 显式 env 优先，配置回退不覆盖
        injections[env_name] = str(value).strip()
    return injections


def load_config(path: str | Path | None = None,
                env: dict | None = None) -> dict:
    """加载配置：默认 -> yaml -> 环境变量（后者覆盖前者）。

    yaml 中出现密钥键会告警并忽略（密钥不进仓）。

    T-1038：合并完成后把 yaml 的 ``llm_*`` 映射进 ``BEACON_LLM_*`` env
    （env 优先、不覆盖显式 env）。生产调用（``env is None``）写入真实
    ``os.environ``，让 ``preflight`` / ``llm_client.resolve_config()`` 的
    opt-in 探针「仅靠配置文件」即可识别网关兜底；测试传入 dict 时只写该
    dict，不污染全局环境。
    """
    env_is_real = env is None
    env = env if env is not None else dict(os.environ)
    config: dict = dict(DEFAULTS)
    if path is None:
        # 默认查找顺序：显式 BEACON_CONFIG > ./config/beacon.yaml
        path = env.get("BEACON_CONFIG") or "config/beacon.yaml"
    path = Path(path)
    if path.exists():
        try:
            meta = _parse_yaml(path.read_text(encoding="utf-8-sig"))
        except OSError as exc:
            raise ConfigError(f"配置文件读取失败：{exc}") from exc
        for key, value in meta.items():
            if key in SECRET_KEYS:
                print(f"[beacon] 告警：配置文件出现密钥键 {key}，已忽略"
                      f"（密钥只走环境变量 {ENV_PREFIX}{key.upper()}）")
                continue
            config[key] = _parse_scalar(key, value)
    config.update(_from_env(env))
    # T-1038：yaml -> BEACON_LLM_* 映射（env 优先）。生产写 os.environ，
    # 测试写传入的 dict；两者都只写非密钥字段，密钥值绝不落盘/日志。
    injections = _llm_env_injections(config, env)
    for env_name, value in injections.items():
        env[env_name] = value
    if env_is_real:
        os.environ.update(injections)
    return config


def llm_env_map() -> dict[str, str]:
    """返回 llm_* -> BEACON_LLM_* 映射（供测试/自检核对，不含值）。"""
    return dict(LLM_ENV_MAP)


def secret_keys() -> tuple[str, ...]:
    """返回密钥键名（用于日志过滤展示，不含值）。"""
    return SECRET_KEYS
