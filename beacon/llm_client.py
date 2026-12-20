# -*- coding: utf-8 -*-
"""灯台 Beacon · 直连模型网关客户端（T-0970 分解兜底）。

背景（T-0970 夜跑实测）：lightharness 的 /v1/chat/completions 必走 agent
循环（persona + 工具面），免费 flash 模型会先侦察仓库再作答，且 harness 的
bash 工具在本机每条命令超时，模型反复重试直到客户端超时。分解只需要
纯文本 JSON，因此 decompose 首选仍走 harness 真直连（原生契约请求照发、
reqtrace 照记），失败时经本模块直连 **同一个 OpenAI 兼容模型网关**（即
lightharness 自身 .env 指向的 8326 网关）兜底拿 JSON——不做任何协议翻译，
不是 60282/18444 那类兼容网关。

配置（环境变量优先，均有缺省；密钥绝不落日志 / trace / 仓库）：
  BEACON_LLM_URL        网关 base URL（默认 http://127.0.0.1:8326/v1）
  BEACON_LLM_KEY_FILE   密钥文件路径（默认 ~/.dsh/openai-gateway/api-key）
  BEACON_LLM_KEY        密钥（优先于密钥文件；CI/测试用）
  BEACON_LLM_MODEL      模型名（缺省回落 BEACON_HARNESS_MODEL）
  BEACON_LLM_TIMEOUT    超时秒（默认 60）
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path

from . import reqtrace

DEFAULT_URL = "http://127.0.0.1:8326/v1"
DEFAULT_KEY_FILE = Path.home() / ".dsh" / "openai-gateway" / "api-key"
DEFAULT_TIMEOUT = 60.0

_URL_ENV = "BEACON_LLM_URL"
_KEY_FILE_ENV = "BEACON_LLM_KEY_FILE"
_KEY_ENV = "BEACON_LLM_KEY"
_MODEL_ENV = "BEACON_LLM_MODEL"
_HARNESS_MODEL_ENV = "BEACON_HARNESS_MODEL"
_TIMEOUT_ENV = "BEACON_LLM_TIMEOUT"


class LLMError(RuntimeError):
    """直连网关调用失败（结构化：code/detail）。"""

    def __init__(self, message: str, *, code: str = "llm_error",
                 detail: str | None = None):
        super().__init__(message)
        self.code = code
        self.detail = detail


def _read_key_file(path: str | Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


def resolve_config(env: dict | None = None) -> dict:
    """解析直连配置；未配置（URL 空/密钥空）返回 key `enabled=False`。"""
    source = os.environ if env is None else env

    def get(name: str) -> str:
        return str(source.get(name) or "").strip()

    url = get(_URL_ENV) or DEFAULT_URL
    key = get(_KEY_ENV) or (
        _read_key_file(get(_KEY_FILE_ENV) or DEFAULT_KEY_FILE))
    # 显式 opt-in：必须设置 BEACON_LLM_MODEL 才启用兜底，
    # 不悄悄回落 BEACON_HARNESS_MODEL（避免测试/其他环境意外激活）。
    model = get(_MODEL_ENV)
    timeout = DEFAULT_TIMEOUT
    if get(_TIMEOUT_ENV):
        try:
            timeout = float(get(_TIMEOUT_ENV))
        except ValueError:
            pass
    enabled = bool(url and key and model)
    return {"enabled": enabled, "url": url, "key": key,
            "model": model, "timeout": timeout}


# T-1060：usage 捕获（thread-local 栈）。
# orchestrator 在分解阶段进入 capture_usage()，即便调用方（如 harness_client）
# 仍按旧的 chat(...) 不带 return_usage 调用，usage 也会被收集到当前作用域的
# 列表里，供编排器落账；不影响 chat 的默认返回类型（仍为 str）。
_CAPTURE_LOCAL = threading.local()


@contextlib.contextmanager
def capture_usage():
    """捕获当前线程内 chat() 返回的 usage 记录（只读旁路，不改返回值）。

    用法::

        with llm_client.capture_usage() as usage_records:
            content = llm_client.chat(system, user, ...)
    """
    stack = getattr(_CAPTURE_LOCAL, "stack", None)
    if stack is None:
        stack = []
        _CAPTURE_LOCAL.stack = stack
    bucket: list[dict] = []
    stack.append(bucket)
    try:
        yield bucket
    finally:
        try:
            stack.remove(bucket)
        except ValueError:
            pass


def _publish_usage(record: dict) -> None:
    stack = getattr(_CAPTURE_LOCAL, "stack", None) or []
    for bucket in stack:
        bucket.append(record)


def extract_usage(data: dict) -> dict:
    """从网关响应里取 usage，兼容 8326 网关两种形态。

    优先 ``choices[0].message.usage``，其次顶层 ``usage``；结果里附带
    model（响应顶层 model），供账本按模型计价。缺失时返回 {}（不编造）。
    """
    if not isinstance(data, dict):
        return {}
    usage: dict = {}
    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        message = choices[0].get("message") or {}
        if isinstance(message, dict) and isinstance(message.get("usage"), dict) \
                and message.get("usage"):
            usage = dict(message["usage"])
    if not usage and isinstance(data.get("usage"), dict) and data.get("usage"):
        usage = dict(data["usage"])
    if usage:
        model = str(data.get("model") or "")
        if model and not usage.get("model"):
            usage["model"] = model
    return usage


def chat(system: str, user: str, *,
         env: dict | None = None,
         opener=None,
         transport=None,
         return_usage: bool = False):
    """一发一收纯文本对话（OpenAI 兼容 /chat/completions）。

    默认返回 assistant content（str）；``return_usage=True`` 时返回
    ``{"content": ..., "usage": {...}}``（usage 取 choices[0].message.usage
    或顶层 usage，兼容 8326 网关形态；缺 usage 时为 {}）。
    失败抛 LLMError（结构化，不静默）。
    transport 可注入（测试不连真网关）：transport(url, payload, headers,
    timeout) -> dict。
    """
    config = resolve_config(env)
    if not config["enabled"]:
        raise LLMError(
            "直连模型网关未配置：需要 BEACON_LLM_KEY（或密钥文件 "
            f"{_KEY_FILE_ENV} 指向的文件存在且非空）与 BEACON_LLM_MODEL。",
            code="llm_not_configured")
    url = config["url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json; charset=utf-8",
               "Authorization": "Bearer " + config["key"]}
    payload = {"model": config["model"],
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": user}]}

    # T-1040：与 harness_client 同口径写 reqtrace（service=llm_gateway）。
    # reqtrace.record 只记 URL / header 名 / payload 字段名 / response 字段名，
    # 密钥值绝不落盘（headers 的 Authorization 值、payload 正文都不写）。
    traced = False

    def _trace(response):
        nonlocal traced
        if traced:
            return
        reqtrace.record("llm_gateway", url, headers, payload, response,
                        env=env)
        traced = True

    try:
        if transport is not None:
            data = transport(url, payload, headers, config["timeout"])
            if not isinstance(data, dict):
                raise LLMError(f"网关响应结构异常：{data!r:.200}",
                               code="bad_response")
        else:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers, method="POST")
            open_ = opener or urllib.request.build_opener(
                urllib.request.ProxyHandler({}))
            with open_.open(req, timeout=config["timeout"]) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise LLMError(f"网关响应结构异常：{data!r:.200}",
                               code="bad_response")
        _trace(data)  # 成功：记真实响应字段名
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"网关响应缺 choices：{str(data)[:200]}",
                           code="bad_response")
        message = (choices[0] or {}).get("message") or {}
        content = str(message.get("content") or "")
        if not content.strip():
            raise LLMError("模型返回空内容", code="empty_content")
        usage = extract_usage(data)
        # 旁路捕获：供 orchestrator 落账（无 usage 时不推空记录）
        if usage:
            _publish_usage({
                "usage": dict(usage),
                "model": str(usage.get("model") or config.get("model") or ""),
            })
        if return_usage:
            return {"content": content, "usage": usage}
        return content
    except LLMError as exc:
        _trace({"error": exc.code})  # 失败：只记错误字段名，不含值
        raise
    except urllib.error.HTTPError as exc:
        _trace({"error": "http_error"})
        body = exc.read()[:200] if hasattr(exc, "read") else b""
        raise LLMError(f"网关 HTTP {exc.code}：{body!r}",
                       code="http_error", detail=str(exc.code)) from exc
    except Exception as exc:  # noqa: BLE001
        _trace({"error": "request_error"})
        raise LLMError(f"网关调用失败：{exc}",
                       code="request_error") from exc
