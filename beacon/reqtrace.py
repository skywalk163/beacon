# -*- coding: utf-8 -*-
"""灯台 Beacon · 请求脱敏 trace（T-0970 零网关证据生产者）。

零网关验收（scripts/verify_nogateway.py）要求产物目录里有
``service_requests.jsonl``：每行一条脱敏请求记录，只写 URL、header 名、
payload/response 字段名，**不写 token 值与任何业务内容**。

本模块是该证据的唯一生产者：
- ``record()`` 追加一行 JSON（jsonl）；
- 产物路径走环境变量 ``BEACON_TRACE_PATH``（run_night.sh 指到
  数据根 evidence/ 下，随产物归档）；未设置时静默关闭（测试/日常不受影响）；
- 写失败不阻塞业务请求（best-effort，告警到 stderr，缺证据由验收器如实判红）。

调用点（只记真实发出的请求，不记 mock）：
- beacon/harness_client.py ``_post``（service=lightharness）
- beacon/closer.py ``_default_poster``（service=lightmem）
"""
from __future__ import annotations

import json
import os
import sys

TRACE_ENV = "BEACON_TRACE_PATH"


def trace_path(env: dict | None = None) -> str:
    """当前 trace 落盘路径；未设置返回空串（= trace 关闭）。"""
    source = os.environ if env is None else env
    return str(source.get(TRACE_ENV) or "").strip()


def _key_names(obj) -> list[str]:
    """只取字段名列表（dict 顶层键 / 期待 list-of-names 原样）。"""
    if isinstance(obj, dict):
        return sorted(str(k) for k in obj.keys())
    return []


def build_entry(service: str, url: str, headers, payload,
                response) -> dict:
    """构造一条脱敏记录：只有名字，没有值。"""
    raw_names = headers.keys() if isinstance(headers, dict) else headers
    header_names = sorted(
        str(h) for h in (raw_names or []) if str(h).strip())
    entry = {
        "service": str(service),
        "url": str(url),
        "header_names": header_names,
        "payload_keys": _key_names(payload),
        "response_keys": _key_names(response),
    }
    return entry


def record(service: str, url: str, headers, payload, response, *,
           env: dict | None = None, path: str | None = None) -> dict | None:
    """追加一条脱敏请求记录。返回写入的 entry；关闭/失败返回 None。

    - path 显式传入时优先（测试用）；否则读 env 的 ``BEACON_TRACE_PATH``；
    - 未启用（路径为空）→ 返回 None，不产生任何文件；
    - 任何 IO 异常只告警到 stderr，绝不向上抛（trace 不阻塞业务请求）。
    """
    target = str(path if path is not None else trace_path(env)).strip()
    if not target:
        return None
    try:
        entry = build_entry(service, url, headers, payload, response)
        line = json.dumps(entry, ensure_ascii=False)
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return entry
    except Exception as exc:  # noqa: BLE001 —— 证据失败不阻塞业务
        print(f"[reqtrace] 写 trace 失败（忽略）：{exc}", file=sys.stderr)
        return None


def read_entries(path) -> list[dict]:
    """读回 trace 文件（测试/自检用；坏行跳过）。"""
    entries: list[dict] = []
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return entries
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries
