# -*- coding: utf-8 -*-
"""灯台 Beacon · 审计日志 beacon.log。

每次自动动作一行（JSON 行格式）：时间、动作、关键参数。
敏感字段（token/secret/password 等）一律不落盘：
值替换为 ***，键名保留，便于审计「哪个动作用了凭据」。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

# 敏感键匹配（键名含这些词即视为敏感）
_SENSITIVE_RE = re.compile(r"(token|secret|password|passwd|credential|key)",
                           re.IGNORECASE)


def _redact(value) -> object:
    """递归脱敏：dict/list 逐层处理，敏感键的值替换为 ***. """
    if isinstance(value, dict):
        return {k: ("***" if _SENSITIVE_RE.search(str(k)) else _redact(v))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    if isinstance(value, str) and _SENSITIVE_RE.search(value):
        # 兜底：值本身疑似密钥（长随机串）也脱敏
        if len(value) >= 24 and re.search(r"[A-Za-z0-9_\-]{24,}", value):
            return "***"
    return value


def audit(log_file: str | Path, action: str, **fields) -> dict:
    """写一行审计日志，返回脱敏后的字段（供调用方打印）。"""
    entry = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "action": action,
    }
    entry.update(_redact(fields))
    log_file = Path(log_file)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry
