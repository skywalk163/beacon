# -*- coding: utf-8 -*-
"""灯台 Beacon · lightharness 会话客户端。

封装 lightharness 两个既有接口（不发明新协议）：
- POST /api/sessions        建会话
- POST /v1/chat/completions 发消息（OpenAI 兼容格式）

T-0966 直连约定：
- 鉴权头默认 ``X-Auth-Token``（真 lightharness 只认它）；``Bearer`` 保留为
  可选兼容开关（参数 ``auth_scheme="bearer"`` 或环境变量
  ``BEACON_HARNESS_AUTH=bearer``）。
- base_url 不再内置 8787；必须显式传入 / ``BEACON_HARNESS_URL`` / 配置项
  ``harness_url``，缺失时明确报错并提示 preflight。
- ``chat()`` 把 ``session_id`` 放进 ``/v1/chat/completions`` payload。
- ``model`` 走参数 / ``BEACON_HARNESS_MODEL`` / 配置项 ``harness_model``，
  不硬编码不可用值；未配置时明确报错（可用模型从 lightharness 模型清单获取）。
- 超时走 ``BEACON_HARNESS_TIMEOUT`` / 配置项 ``harness_timeout``，默认 30s。
- ``decompose()`` 用纯文本直白提示，返回前用 ``strip_code_fence()`` 兜底剥离
  Markdown 代码围栏；解析失败抛结构化 ``DecomposeParseError``。

token 走环境变量 BEACON_HARNESS_TOKEN（不进仓、不进日志）。
全部 HTTP 可注入 opener/transport，测试 mock 不依赖真服务。
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request

from . import reqtrace
from . import llm_client as llm_mod

DEFAULT_TIMEOUT = 30.0
AUTH_HEADER_X = "X-Auth-Token"
AUTH_SCHEME_X = "x-auth-token"
AUTH_SCHEME_BEARER = "bearer"

# 允许显式注入的配置键（config/beacon.yaml）
_CFG_URL_KEYS = ("harness_url",)
_CFG_MODEL_KEYS = ("harness_model", "model")
_CFG_TIMEOUT_KEYS = ("harness_timeout", "timeout")

_FENCE_RE = re.compile(r"```[ \t]*(?:json|JSON)?[ \t]*\r?\n?(.*?)```", re.DOTALL)


class HarnessError(RuntimeError):
    """lightharness 会话调用失败（结构化：code/detail/raw 可机读）。"""

    def __init__(self, message: str, *, code: str = "harness_error",
                 detail: str | None = None, raw: str | None = None):
        super().__init__(message)
        self.code = code
        self.detail = detail
        self.raw = raw

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "message": str(self),
            "detail": self.detail,
            "raw": (self.raw or "")[:1000],
        }


class DecomposeParseError(HarnessError):
    """分解计划解析失败（结构化错误，不静默吞）。"""

    def __init__(self, message: str, *, code: str = "decompose_parse_error",
                 detail: str | None = None, raw: str | None = None):
        super().__init__(message, code=code, detail=detail, raw=raw)


def strip_code_fence(text: str) -> str:
    """剥离模型输出外层 Markdown 代码围栏（```json ... ```）。

    无围栏时原样 strip 返回；有围栏时取第一个围栏内的内容。
    """
    s = (text or "").strip()
    if not s:
        return ""
    m = _FENCE_RE.search(s)
    if m:
        return m.group(1).strip()
    # 只有开头围栏、结尾缺失（模型截断）时也尽量剥掉首行标记
    if s.startswith("```"):
        lines = s.splitlines()
        if len(lines) > 1:
            return "\n".join(lines[1:]).strip()
    return s


def extract_json_array(text: str) -> str:
    """从任意文本中抠出第一个平衡的 JSON 数组字面量。

    模型偶发在数组前后加前言/解释（"以下是分解计划：…"）导致整体
    不是合法 JSON；此处从第一个 '[' 起做括号配平（跳过字符串字面量
    里的括号与转义），截出数组子串。找不到平衡数组返回原文本。
    """
    s = str(text or "")
    start = s.find("[")
    if start < 0:
        return s
    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(s)):
        ch = s[idx]
        if escape:
            escape = False
            continue
        if ch == "\\":
            if in_string:
                escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return s[start:idx + 1]
    return s


def _load_config_safe(env: dict) -> dict:
    """读取 beacon 配置（缺失/损坏时静默返回空 dict，不阻塞 env 路径）。"""
    try:
        from . import config as config_mod
        return config_mod.load_config(env=env) or {}
    except Exception:  # noqa: BLE001 —— 配置缺失不是错误，env/参数仍可工作
        return {}


def _first_non_empty(*values) -> str:
    for value in values:
        if value is None:
            continue
        s = str(value).strip()
        if s:
            return s
    return ""


class HarnessClient:
    def __init__(self, base_url: str | None = None,
                 token: str | None = None, timeout: float | None = None,
                 model: str | None = None, auth_scheme: str | None = None,
                 opener=None, transport=None,
                 env: dict | None = None):
        env = dict(os.environ) if env is None else env
        self._env = dict(env)
        config = _load_config_safe(env)

        url = _first_non_empty(
            base_url, env.get("BEACON_HARNESS_URL"),
            *(config.get(k) for k in _CFG_URL_KEYS))
        if not url:
            raise HarnessError(
                "lightharness URL 未配置：请设置环境变量 BEACON_HARNESS_URL"
                "（或配置 harness_url / 显式传入 base_url）。"
                "不再使用 8787 默认值；beacon preflight 会提示 lightharness URL 缺失。",
                code="url_missing")
        self.base_url = url.rstrip("/")

        self.token = (token if token is not None
                      else (env.get("BEACON_HARNESS_TOKEN") or ""))

        if timeout is None:
            raw_t = _first_non_empty(env.get("BEACON_HARNESS_TIMEOUT"),
                                     *(config.get(k) for k in _CFG_TIMEOUT_KEYS))
            if raw_t:
                try:
                    timeout = float(raw_t)
                except ValueError as exc:
                    raise HarnessError(
                        f"BEACON_HARNESS_TIMEOUT 非法：{raw_t!r}",
                        code="timeout_invalid") from exc
            else:
                timeout = DEFAULT_TIMEOUT
        self.timeout = float(timeout)

        # 不硬编码不可用模型；留空则在 chat() 时明确报错
        self.model = _first_non_empty(
            model, env.get("BEACON_HARNESS_MODEL"),
            *(config.get(k) for k in _CFG_MODEL_KEYS))

        scheme = _first_non_empty(auth_scheme, env.get("BEACON_HARNESS_AUTH"),
                                  "x-auth-token").lower()
        if scheme in (AUTH_SCHEME_X, "x-auth", "xauth", "token"):
            self.auth_scheme = AUTH_SCHEME_X
        elif scheme in (AUTH_SCHEME_BEARER, "authorization"):
            self.auth_scheme = AUTH_SCHEME_BEARER
        else:
            raise HarnessError(
                f"未知鉴权方案：{scheme!r}（可选 x-auth-token / bearer）",
                code="auth_scheme_invalid")

        self._opener = opener
        self._transport = transport

    # -- 底层 HTTP -------------------------------------------------------

    def _auth_headers(self) -> dict:
        if not self.token:
            return {}
        if self.auth_scheme == AUTH_SCHEME_BEARER:
            return {"Authorization": f"Bearer {self.token}"}
        return {AUTH_HEADER_X: self.token}

    def _post(self, path: str, payload: dict) -> dict:
        url = f"{self.base_url}{path}"
        headers = {"Content-Type": "application/json; charset=utf-8",
                   "Accept": "application/json"}
        headers.update(self._auth_headers())

        if self._transport is not None:
            try:
                result = self._transport(
                    url=url, payload=payload, headers=headers,
                    timeout=self.timeout)
                if isinstance(result, (bytes, bytearray)):
                    result = result.decode("utf-8")
                if isinstance(result, str):
                    result = json.loads(result)
                if not isinstance(result, dict):
                    raise HarnessError(
                        f"{path} 响应结构异常：{result!r:.200}",
                        code="bad_response")
                reqtrace.record("lightharness", url, headers, payload,
                                result)
                return result
            except HarnessError:
                raise
            except urllib.error.HTTPError as exc:
                body = exc.read() if hasattr(exc, "read") else b""
                raise HarnessError(
                    f"{path} HTTP {exc.code}: {body[:200]!r}",
                    code="http_error", detail=str(exc.code)) from exc
            except Exception as exc:  # noqa: BLE001
                raise HarnessError(f"{path} 调用失败：{exc}",
                                   code="transport_error") from exc

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers=headers)
        try:
            if self._opener is not None:
                opener = self._opener
            else:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            reqtrace.record("lightharness", url, headers, payload, data)
            return data
        except urllib.error.HTTPError as exc:
            raise HarnessError(
                f"{path} HTTP {exc.code}: {exc.read()[:200]!r}",
                code="http_error", detail=str(exc.code)) from exc
        except HarnessError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HarnessError(f"{path} 调用失败：{exc}",
                               code="request_error") from exc

    # -- 既有接口 -------------------------------------------------------

    def create_session(self, title: str, **fields) -> dict:
        """POST /api/sessions —— 建会话，返回会话信息（含 id）。"""
        payload = {"title": title, **fields}
        return self._post("/api/sessions", payload)

    def chat(self, session_id: str, messages: list[dict],
             **fields) -> dict:
        """POST /v1/chat/completions —— 发消息，返回 choices[0].message。

        messages 为 OpenAI 兼容格式：[{"role": ..., "content": ...}]。
        session_id 必填并写入 payload，避免真服务落到「当前会话」串上下文。
        """
        if not session_id:
            raise HarnessError("session_id 不能为空", code="session_id_missing")
        model = _first_non_empty(fields.pop("model", None), self.model)
        if not model:
            raise HarnessError(
                "模型未配置：请设置环境变量 BEACON_HARNESS_MODEL（或配置 "
                "harness_model / 传入 model）。可用模型从 lightharness 模型清单获取。",
                code="model_missing")
        payload = {"model": model, "session_id": str(session_id),
                   "messages": messages, **fields}
        data = self._post("/v1/chat/completions", payload)
        try:
            return data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise HarnessError(f"响应结构异常：{data!r:.200}",
                               code="bad_response") from exc

    # -- 分解专用 ---------------------------------------------------------

    def decompose(self, goal_text: str, context: dict) -> str:
        """一次会话产出分解计划（JSON 数组文本）。

        首选走 harness 真直连（原生契约请求照发、reqtrace 照记）：
        - 纯文本直白指令（不强求 Markdown 围栏）；
        - ``preset="minimal"`` + ``权限预设="全拒绝"`` 压工具面
          （真服务实测：默认 preset 会把请求当带工具的自主 agent 跑，
          模型在调 bash 打转直到超时）。

        harness 失败/超时/解析失败时，若 BEACON_LLM_* 已配置，自动兜底
        直连同一个 OpenAI 兼容模型网关（见 beacon/llm_client.py 说明——
        非 60282/18444 协议翻译网关）再试一次；兜底未配置则原样抛错。
        """
        # 真服务实测：system 约束一多，部分模型会转成散文/Markdown；
        # 保持 system 极简，把字段契约放进 user 且明确要求纯 JSON 数组。
        system = ("你是任务分解器。只输出 JSON 数组，不要 Markdown 代码围栏，"
                  "不要解释，不要调用工具。")
        ctx_text = json.dumps(context or {}, ensure_ascii=False)
        user = (
            f"目标：\n{goal_text}\n\n"
            "请只输出一个以 [ 开头的 JSON 数组（正好 5 项）。每项字段："
            "title(中文简短)、repo(\"beacon\")、series(\"beacon-night\")、"
            "priority(\"P2\")、needs(数组，只能从 code/docs/verify/python/pytest 选)、"
            "verify(字符串，固定 python -m pytest -q tests/test_<英文小写>.py)、"
            "depends_on(空数组 [])、paths(数组，只列 tests/test_<同名>.py 与"
            "可选 docs/<名>.md)、body(字符串，说明改动与断言)。"
            "每项必须新增独立 tests/test_<英文小写>.py，不修改现有代码，"
            "verify 的命令与 paths 中测试文件一致。"
            + (f"\n仓库上下文：{ctx_text}" if context else "")
            + "\n直接输出 JSON 数组。"
        )
        try:
            plan = self._parse_plan(self._decompose_via_harness(system, user))
        except (HarnessError, DecomposeParseError) as exc:
            config = llm_mod.resolve_config(self._env)
            if not config.get("enabled"):
                raise
            print(f"[decompose] harness 分解失败（{getattr(exc, 'code', '')}），"
                  "直连模型网关兜底", file=sys.stderr)
            content = llm_mod.chat(system, user, env=self._env)
            plan = self._parse_plan(content)
        return json.dumps(plan, ensure_ascii=False)

    @staticmethod
    def _parse_plan(content: str) -> list:
        """把模型输出解析成分解计划（容错：围栏/前言/数组提取）。"""
        cleaned = strip_code_fence(content)
        if not cleaned:
            raise DecomposeParseError(
                "分解计划为空（模型未返回内容）",
                code="decompose_empty", raw=content)
        try:
            plan = json.loads(cleaned)
        except json.JSONDecodeError:
            # 模型偶发在数组前后带前言/解释：抠出第一个平衡 JSON 数组再试
            candidate = extract_json_array(cleaned)
            if candidate != cleaned:
                try:
                    plan = json.loads(candidate)
                except json.JSONDecodeError as exc:
                    print(f"[decompose] 数组提取后仍非法：{exc}；"
                          f"原文头部：{cleaned[:200]!r}", file=sys.stderr)
                    raise DecomposeParseError(
                        f"分解计划不是合法 JSON：{exc}",
                        code="decompose_invalid_json",
                        detail=str(exc), raw=content) from exc
            else:
                print(f"[decompose] 分解计划不是 JSON；"
                      f"原文头部：{cleaned[:200]!r}", file=sys.stderr)
                raise DecomposeParseError(
                    "分解计划不是合法 JSON 且未找到数组字面量",
                    code="decompose_invalid_json",
                    detail=cleaned[:200], raw=content)
        if not isinstance(plan, list):
            raise DecomposeParseError(
                f"分解计划必须是 JSON 数组，实际为 {type(plan).__name__}",
                code="decompose_not_array",
                detail=type(plan).__name__, raw=content)
        return plan

    def _decompose_via_harness(self, system: str, user: str) -> str:
        """经真 lightharness 会话拿分解计划（原生契约，trace 照记）。"""
        session = self.create_session(
            "beacon-decompose", **{"模式": "minimal", "权限预设": "全拒绝"})
        session_id = str(session.get("id") or session.get("session_id")
                         or "")
        if not session_id:
            raise HarnessError(f"建会话失败：{session!r}",
                               code="session_create_failed", raw=repr(session))
        message = self.chat(session_id, [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ], preset="minimal", **{"权限预设": "全拒绝"})
        return str(message.get("content") or "")