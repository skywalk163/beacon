# -*- coding: utf-8 -*-
"""灯台 Beacon · 人工审批哈希链（V14 · T-1096）。

给人工审批记录加不可篡改留痕：
- ``append_decision(record, chain_path)``：清洗敏感字段后，为记录补 ``seq``、
  ``prev_hash`` 与 ``hash = sha256(canonical_json(record) + prev_hash)``，
  追加写入 JSONL 链文件（UTF-8，跨 Windows/POSIX）；
- ``verify_chain(chain_path)``：逐条校验序号连续性、前序哈希链接与记录哈希，
  返回 ``{"ok", "broken_at", "reason", "count"}``；任一记录被改正文 / 被删 /
  改 seq / 改 prev_hash 都能定位到 ``broken_at``。

本模块仅新增，不改动 approval.py 主链路（接入另卡）。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

GENESIS_PREV_HASH = "0" * 64

# 敏感键名 → 统一脱敏为 ***（与 beacon/log.py 口径一致并覆盖常见变体）
_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|credential|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|authorization|cookie)",
    re.IGNORECASE,
)
# 字符串内嵌的 key=value 凭据（如 URL query / 命令行片段）
_INLINE_SECRET_RE = re.compile(
    r"(?i)((?:token|secret|password|passwd|api[_-]?key|access[_-]?key|key)=)"
    r"([^&\s\"']+)",
)
# 常见长随机串（≥24 位字母数字混合）兜底
_LONG_SECRET_RE = re.compile(r"[A-Za-z0-9_\-]{24,}")


def _now_iso(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _scrub_string(value: str) -> str:
    value = _INLINE_SECRET_RE.sub(lambda m: m.group(1) + "***", value)

    def _mask(match: re.Match) -> str:
        token = match.group(0)
        has_digit = any(ch.isdigit() for ch in token)
        has_alpha = any(ch.isalpha() for ch in token)
        if has_digit and has_alpha:
            return "***"
        return token

    return _LONG_SECRET_RE.sub(_mask, value)


def sanitize(value, key: str = ""):
    """递归脱敏：敏感键值一律替换为 ***，嵌套 dict/list 逐层处理。"""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _SENSITIVE_KEY_RE.search(str(k)):
                out[str(k)] = "***"
            else:
                out[str(k)] = sanitize(v, str(k))
        return out
    if isinstance(value, (list, tuple)):
        return [sanitize(v) for v in value]
    if isinstance(value, str):
        return _scrub_string(value)
    return value


def canonical_json(record: dict) -> str:
    """稳定规范化 JSON：键排序、紧凑分隔符、显式 UTF-8 语义。"""
    return json.dumps(record, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def compute_hash(record_without_hash: dict, prev_hash: str) -> str:
    """hash = sha256(canonical_json(record) + prev_hash)。"""
    payload = canonical_json(record_without_hash) + str(prev_hash)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_chain(chain_path: str | Path) -> tuple[list[dict | None], list[str]]:
    """读取链文件；损坏行以 None 占位并记录原因，不抛异常。"""
    path = Path(chain_path)
    if not path.exists():
        return [], []
    records: list[dict | None] = []
    errors: list[str] = []
    text = path.read_text(encoding="utf-8")
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            records.append(None)
            errors.append(f"line {line_no}: invalid json")
            continue
        if not isinstance(obj, dict):
            records.append(None)
            errors.append(f"line {line_no}: not an object")
            continue
        records.append(obj)
    return records, errors


def _last_seq_and_hash(chain_path: str | Path) -> tuple[int, str]:
    """取链尾 seq/hash；空链或坏链返回起点，坏链由 verify_chain 定位。"""
    records, errors = _read_chain(chain_path)
    if not records or errors or records[-1] is None:
        return -1, GENESIS_PREV_HASH
    last = records[-1]
    try:
        seq = int(last.get("seq"))
        h = str(last.get("hash") or "")
    except (TypeError, ValueError):
        return -1, GENESIS_PREV_HASH
    if not h:
        return -1, GENESIS_PREV_HASH
    return seq, h


def append_decision(record: dict, chain_path: str | Path,
                    *, now: datetime | None = None) -> dict:
    """追加一条审批记录到哈希链并返回落盘后的完整记录（含 seq/prev_hash/hash）。

    - 必含字段：actor/role/position/org/team/action/resource/decision/reason/
      target_snapshot/ts（缺省补空串/空对象，ts 缺省取当前 UTC 时间）；
    - 敏感字段（token/secret/password 等）先脱敏再入链；
    - 调用方传入的 seq/prev_hash/hash 会被忽略并由链状态重算，避免伪造链接。
    """
    if not isinstance(record, dict):
        raise TypeError("record must be a dict")
    clean = sanitize(copy.deepcopy(record))
    for key in ("seq", "prev_hash", "hash"):
        clean.pop(key, None)

    base = {
        "actor": "",
        "role": "",
        "position": "",
        "org": "",
        "team": "",
        "action": "",
        "resource": "",
        "decision": "",
        "reason": "",
        "target_snapshot": {},
        "ts": "",
    }
    for k, default in base.items():
        if k not in clean or clean[k] is None:
            clean[k] = copy.deepcopy(default)
    if not clean.get("ts"):
        clean["ts"] = _now_iso(now)

    path = Path(chain_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    last_seq, prev_hash = _last_seq_and_hash(path)
    entry = dict(clean)
    entry["seq"] = last_seq + 1
    entry["prev_hash"] = prev_hash
    body = {k: v for k, v in entry.items() if k != "hash"}
    entry["hash"] = compute_hash(body, prev_hash)

    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":")) + "\n")
    return entry


def _fail(broken_at, reason: str, count: int, broken_seq=None) -> dict:
    return {"ok": False, "broken_at": broken_at, "broken_seq": broken_seq,
            "reason": reason, "count": count}


def verify_chain(chain_path: str | Path) -> dict:
    """逐条校验审批哈希链。

    返回 ``{"ok": bool, "broken_at": int|None, "broken_seq": int|None,
    "reason": str, "count": int}``：
    - 正常链（含空链/文件不存在）：``ok=True``，``broken_at=None``；
    - 坏 JSON / 缺字段 / seq 不连续 / prev_hash 断链 / 记录哈希不符：
      ``ok=False``，``broken_at`` 为第一条损坏记录在链中的下标（0 起），
      ``broken_seq`` 为其 seq 字段值（缺失时为 None），``reason`` 给出原因。
    """
    records, errors = _read_chain(chain_path)
    if not records:
        return {"ok": True, "broken_at": None, "broken_seq": None,
                "reason": "empty" if not errors else errors[0], "count": 0}

    expected_seq = 0
    expected_prev = GENESIS_PREV_HASH
    for idx, rec in enumerate(records):
        if rec is None:
            reason = next((e for e in errors if e.startswith(f"line {idx + 1}:")),
                          f"line {idx + 1}: invalid record")
            return _fail(idx, f"malformed_record:{reason}", len(records))
        seq = rec.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            return _fail(idx, f"bad_seq:{seq!r}", len(records), seq)
        if seq != expected_seq:
            return _fail(idx, f"seq_mismatch:expected={expected_seq},got={seq}",
                         len(records), seq)
        prev_hash = rec.get("prev_hash")
        if not isinstance(prev_hash, str):
            return _fail(idx, "missing_prev_hash", len(records), seq)
        if prev_hash != expected_prev:
            return _fail(idx, "prev_hash_mismatch", len(records), seq)
        stored_hash = rec.get("hash")
        if not isinstance(stored_hash, str) or not stored_hash:
            return _fail(idx, "missing_hash", len(records), seq)
        body = {k: v for k, v in rec.items() if k != "hash"}
        recomputed = compute_hash(body, prev_hash)
        if stored_hash != recomputed:
            return _fail(idx, "hash_mismatch", len(records), seq)
        expected_prev = stored_hash
        expected_seq += 1

    return {"ok": True, "broken_at": None, "broken_seq": None,
            "reason": "", "count": len(records)}
