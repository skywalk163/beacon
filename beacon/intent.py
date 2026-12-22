# -*- coding: utf-8 -*-
"""灯台 Beacon · V13 A-3 自然语言目标入口（T-1172）。

把业务人员的大白话转成标准目标 / 应用草稿（确认后入队或创建）：

- ``parse_intent(text, llm_client=None)`` → 结构化意图：
  ``kind``（goal|app|workflow）、``title``、``priority``、``needs``、``body``、
  ``suggested_template``、``deadline``、``owner``，以及来源标注 ``source``
  （``llm`` / ``rule``，100% 必带）。
- ``to_goal_draft(intent)`` → 与 ``beacon add`` CLI 创建的目标字段逐字段一致
  （title/priority/deadline/auto_decompose/owner/body）；``goal_cli_diff`` 可用于
  逐字段比对（空 dict = diff 为空）。
- ``to_app_draft(intent)`` → 可直接喂给 ``beacon.apps.create_app`` 的应用规格。

不消耗真实 token：默认走规则兜底（``source=rule``）；传入注入的 LLM / mock
（``llm_client`` 可为可调用对象、带 ``chat`` 方法的对象，或字符串 ``"mock"``
使用内置 ``MockIntentLLM``）时走 LLM 解析（``source=llm``），任何异常/坏 JSON
一律降级回规则兜底，绝不抛异常、不访问外网。
"""
from __future__ import annotations

import json
import re

from . import apps as apps_mod

INTENT_KINDS = ("goal", "app", "workflow")
DEFAULT_PRIORITY = "P2"
GOAL_DRAFT_FIELDS = ("title", "priority", "deadline", "auto_decompose",
                     "owner", "body")
DEFAULT_APP_TEMPLATE = "tpl-doc-organize"

# 应用关键词 → 内置模板（与 config/app_templates 三个模板 id 对应）
_TEMPLATE_HINTS = (
    (("财务", "对账", "账目", "报销", "发票", "结算"), "tpl-finance-reconcile"),
    (("巡检", "研发", "代码", "CI", "ci", "构建", "仓库", "仓"), "tpl-dev-inspect"),
    (("文档", "资料", "整理", "归档", "知识"), "tpl-doc-organize"),
)

SYSTEM_PROMPT = (
    "你是灯台 Beacon 的意图解析器。把用户的一句话解析为 JSON，字段："
    "kind(goal|app|workflow)、title、priority(P0|P1|P2|P3)、needs(字符串数组)、"
    "body、suggested_template(内置模板 id 或空串)。只输出一个 JSON 对象，不要解释。"
)


class IntentError(ValueError):
    """意图解析失败（如空文本）。"""


def _clean_title(text: str) -> str:
    title = str(text or "").strip()
    for prefix in ("帮我", "请帮我", "请", "我想", "我要", "麻烦"):
        if title.startswith(prefix):
            title = title[len(prefix):].strip()
    return title or str(text or "").strip()


def _strip_build_prefix(title: str) -> str:
    pat = re.compile(r"^(建个|建一个|创建|新建|做一个|做个|搞个|生成|开发一个|开发)")
    return pat.sub("", title).strip() or title


def _detect_kind(text: str) -> str:
    low = text.lower()
    if ("工作流" in text or "workflow" in low or "流程编排" in text
            or "编排" in text and "应用" not in text and "app" not in low):
        return "workflow"
    if "应用" in text or re.search(r"\bapp\b", low) \
            or re.search(r"(建|创建|新建|做|开发).*(系统|工具|应用)", text):
        return "app"
    return "goal"


def _detect_priority(text: str) -> str:
    if "P0" in text or "紧急" in text or "立刻" in text:
        return "P0"
    if "P1" in text or "重要" in text or "尽快" in text or "马上" in text:
        return "P1"
    if "P3" in text or "不急" in text or "有空" in text:
        return "P3"
    return DEFAULT_PRIORITY


def _detect_needs(text: str) -> list[str]:
    low = text.lower()
    needs: list[str] = []
    if any(k in low for k in ("ci", "测试", "巡检", "pytest", "代码")):
        needs.extend(["python", "pytest"])
    if any(k in text for k in ("页面", "前端", "界面", "控制台", "web")):
        needs.append("node")
    return list(dict.fromkeys(needs))


def _detect_template(text: str) -> str:
    for words, template_ref in _TEMPLATE_HINTS:
        if any(w in text for w in words):
            return template_ref
    return DEFAULT_APP_TEMPLATE


def _rule_parse(text: str) -> dict:
    raw = str(text or "").strip()
    if not raw:
        raise IntentError("意图文本不能为空")
    kind = _detect_kind(raw)
    title = _clean_title(raw)
    if kind == "app":
        title = _strip_build_prefix(title)
    suggested_template = _detect_template(raw) if kind == "app" else ""
    return {
        "kind": kind,
        "title": title,
        "priority": _detect_priority(raw),
        "needs": _detect_needs(raw),
        "body": raw,
        "suggested_template": suggested_template,
        "deadline": "",
        "owner": "",
        "source": "rule",
    }


class MockIntentLLM:
    """T-1162 同款「模拟大模型」：确定性 JSON 回复，不联网、不消耗 token。"""

    def __init__(self, response: str | None = None):
        self._response = response

    def __call__(self, system: str, user: str) -> str:
        if self._response is not None:
            return self._response
        parsed = _rule_parse(user)
        return json.dumps(parsed, ensure_ascii=False)

    chat = __call__


def _call_llm(llm_client, text: str) -> str:
    if llm_client == "mock":
        return MockIntentLLM()(SYSTEM_PROMPT, text)
    if hasattr(llm_client, "chat"):
        return llm_client.chat(SYSTEM_PROMPT, text)
    if hasattr(llm_client, "complete"):
        return llm_client.complete(SYSTEM_PROMPT + "\n" + text)
    if callable(llm_client):
        return llm_client(SYSTEM_PROMPT, text)
    raise IntentError(f"不支持的 llm_client：{type(llm_client).__name__}")


def _parse_llm_reply(reply) -> dict:
    if isinstance(reply, dict):
        data = reply
    else:
        text = str(reply or "").strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end >= start:
            text = text[start:end + 1]
        data = json.loads(text)
    if not isinstance(data, dict):
        raise IntentError("LLM 返回的不是 JSON 对象")
    kind = str(data.get("kind") or "").strip().lower()
    if kind not in INTENT_KINDS:
        raise IntentError(f"LLM 返回非法 kind：{data.get('kind')!r}")
    title = str(data.get("title") or "").strip()
    if not title:
        raise IntentError("LLM 返回缺 title")
    priority = str(data.get("priority") or DEFAULT_PRIORITY).strip().upper()
    if priority not in ("P0", "P1", "P2", "P3"):
        priority = DEFAULT_PRIORITY
    needs = data.get("needs")
    if not isinstance(needs, list):
        needs = []
    return {
        "kind": kind,
        "title": title,
        "priority": priority,
        "needs": [str(n) for n in needs],
        "body": str(data.get("body") or ""),
        "suggested_template": str(data.get("suggested_template") or ""),
        "deadline": str(data.get("deadline") or ""),
        "owner": str(data.get("owner") or ""),
        "source": "llm",
    }


def parse_intent(text: str, llm_client=None) -> dict:
    """解析自然语言为结构化意图；结果 100% 带 source（llm/rule）。

    - llm_client 为 None：直接用规则兜底（不联网、不消耗 token）；
    - 传入 llm_client / "mock"：走 LLM 解析（source=llm）；
    - LLM 抛错 / 超时 / 返回坏 JSON / 缺字段：自动降级规则兜底（source=rule）。
    """
    raw = str(text or "").strip()
    if not raw:
        raise IntentError("意图文本不能为空")
    if llm_client is not None:
        try:
            reply = _call_llm(llm_client, raw)
            intent = _parse_llm_reply(reply)
            if intent["kind"] == "app" and not intent["suggested_template"]:
                intent["suggested_template"] = _detect_template(raw)
            if not intent["body"]:
                intent["body"] = raw
            intent["source"] = "llm"
            return intent
        except Exception:  # noqa: BLE001 - 任何 LLM 失败一律降级规则兜底
            pass
    return _rule_parse(raw)


def to_goal_draft(intent: dict) -> dict:
    """把意图转成标准目标草稿：字段与 ``beacon add`` CLI 创建逐字段一致。"""
    intent = intent if isinstance(intent, dict) else {}
    return {
        "title": str(intent.get("title") or "").strip(),
        "priority": str(intent.get("priority") or DEFAULT_PRIORITY),
        "deadline": str(intent.get("deadline") or ""),
        "auto_decompose": bool(intent.get("auto_decompose", True)),
        "owner": str(intent.get("owner") or ""),
        "body": str(intent.get("body") or ""),
    }


def to_app_draft(intent: dict) -> dict:
    """把意图转成 ``beacon.apps.create_app`` 可消费的应用规格。"""
    intent = intent if isinstance(intent, dict) else {}
    template_ref = str(intent.get("suggested_template") or "").strip()
    if not template_ref:
        template_ref = _detect_template(str(intent.get("title") or ""))
    return {
        "name": str(intent.get("title") or "").strip(),
        "template_ref": template_ref,
    }


def goal_cli_diff(goal_draft: dict, created_goal: dict,
                  created_body: str = "") -> dict:
    """比对目标草稿与 ``beacon add`` 实际创建结果；空 dict = 逐字段一致。"""
    draft = to_goal_draft(goal_draft)
    created = created_goal if isinstance(created_goal, dict) else {}
    diff: dict = {}
    for key in ("title", "priority", "deadline", "auto_decompose", "owner"):
        got = created.get(key)
        if key == "auto_decompose":
            got = bool(got)
        if got != draft[key]:
            diff[key] = {"draft": draft[key], "cli": got}
    if str(created_body or "") != draft["body"]:
        diff["body"] = {"draft": draft["body"], "cli": created_body}
    return diff


def suggested_template_exists(intent: dict) -> bool:
    """app 意图的 suggested_template 是否命中内置模板（供测试/控制台校验）。"""
    template_ref = str((intent or {}).get("suggested_template") or "")
    if not template_ref:
        return False
    try:
        apps_mod.get_template(template_ref)
        return True
    except apps_mod.AppError:
        return False