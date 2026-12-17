# -*- coding: utf-8 -*-
"""灯台 Beacon · lightharness 会话客户端。

封装 lightharness 两个既有接口（不发明新协议）：
- POST /api/sessions        建会话
- POST /v1/chat/completions 发消息（OpenAI 兼容格式）

token 走环境变量 BEACON_HARNESS_TOKEN（不进仓、不进日志）。
全部 HTTP 可注入 base_url/transport，测试 mock 不依赖真服务。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "http://127.0.0.1:8787"


class HarnessError(RuntimeError):
    """lightharness 会话调用失败。"""


class HarnessClient:
    def __init__(self, base_url: str | None = None,
                 token: str | None = None, timeout: float = 30.0):
        self.base_url = (base_url or os.environ.get("BEACON_HARNESS_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.token = token or os.environ.get("BEACON_HARNESS_TOKEN") or ""
        self.timeout = timeout

    # -- 底层 HTTP -------------------------------------------------------

    def _post(self, path: str, payload: dict) -> dict:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8",
                     "Accept": "application/json"})
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise HarnessError(f"{path} HTTP {exc.code}: {exc.read()[:200]!r}") \
                from exc
        except Exception as exc:  # noqa: BLE001
            raise HarnessError(f"{path} 调用失败：{exc}") from exc

    # -- 既有接口 -------------------------------------------------------

    def create_session(self, title: str, **fields) -> dict:
        """POST /api/sessions —— 建会话，返回会话信息（含 id）。"""
        payload = {"title": title, **fields}
        return self._post("/api/sessions", payload)

    def chat(self, session_id: str, messages: list[dict],
             **fields) -> dict:
        """POST /v1/chat/completions —— 发消息，返回 choices[0].message。

        messages 为 OpenAI 兼容格式：[{"role": ..., "content": ...}]。
        """
        payload = {"model": fields.pop("model", "light"),
                   "messages": messages, **fields}
        data = self._post("/v1/chat/completions", payload)
        try:
            return data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise HarnessError(f"响应结构异常：{data!r:.200}") from exc

    # -- 分解专用 ---------------------------------------------------------

    def decompose(self, goal_text: str, context: dict) -> str:
        """一次会话产出分解计划（要求 JSON 数组）。

        system 提示固定（口径在 decomposer 侧），只传目标与仓状态。
        """
        session = self.create_session("beacon-decompose")
        session_id = str(session.get("id") or session.get("session_id")
                         or "")
        if not session_id:
            raise HarnessError(f"建会话失败：{session!r}")
        system = (
            "你是任务分解器。把目标拆成 hive 任务卡草稿，"
            "一张卡 = 一个 agent 一个会话能完成。"
            "只输出 JSON 数组，每项字段：title/repo/series/priority/"
            "needs(数组)/verify(非空字符串)/depends_on(数组)/paths(数组)/"
            "body(字符串)。不要输出别的。"
        )
        user = json.dumps({"goal": goal_text, "context": context},
                          ensure_ascii=False, indent=2)
        message = self.chat(session_id, [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ])
        content = str(message.get("content") or "")
        return content
