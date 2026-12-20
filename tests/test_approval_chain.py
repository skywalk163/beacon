# -*- coding: utf-8 -*-
"""T-1096 · V14/S-4 人工审批哈希链（不可篡改留痕）测试。

硬验收：
- 正常链 verify_chain → ok=True；
- 改正文 / 删中间一条 / 改 seq / 改 prev_hash 四场景 100% 定位 broken_at 且 ok=False；
- 链记录 100% 脱敏（token/secret 不落明文）；
- 空链 / 坏链回退；
- 反证：去掉 prev_hash 链校验的弱实现会漏检删记录/换序，测试必须红。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import approval_chain as ac  # noqa: E402


def _rec(n: int, **over) -> dict:
    base = {
        "actor": f"user{n}",
        "role": "reviewer",
        "position": "reviewer",
        "org": "teamA",
        "team": "alpha",
        "action": "approve",
        "resource": f"draft-{n}",
        "decision": "approved" if n % 2 == 0 else "rejected",
        "reason": f"reason-{n}",
        "target_snapshot": {"goal_id": f"G-{n}", "status": "pending"},
        "ts": f"2026-12-19T00:0{n}:00Z",
    }
    base.update(over)
    return base


def _build_chain(tmp_path: Path, n: int = 3) -> Path:
    chain = tmp_path / "approval_chain.jsonl"
    for i in range(n):
        ac.append_decision(_rec(i), chain)
    return chain


def _read_lines(chain: Path) -> list[dict]:
    return [json.loads(line) for line in
            chain.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_lines(chain: Path, records: list[dict]) -> None:
    chain.write_text(
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")) + "\n" for r in records),
        encoding="utf-8")


# ---------- 正常链生成与顺序 ----------

def test_append_and_verify_ok(tmp_path):
    chain = _build_chain(tmp_path, 3)
    res = ac.verify_chain(chain)
    assert res["ok"] is True
    assert res["broken_at"] is None
    assert res["count"] == 3

    rows = _read_lines(chain)
    assert [r["seq"] for r in rows] == [0, 1, 2]
    assert rows[0]["prev_hash"] == ac.GENESIS_PREV_HASH
    assert rows[1]["prev_hash"] == rows[0]["hash"]
    assert rows[2]["prev_hash"] == rows[1]["hash"]

    # 记录字段齐全
    for field in ("actor", "role", "position", "org", "team", "action",
                  "resource", "decision", "reason", "target_snapshot", "ts"):
        assert field in rows[0]

    # 哈希公式逐条可复算：sha256(canonical_json(record) + prev_hash)
    for r in rows:
        body = {k: v for k, v in r.items() if k != "hash"}
        expected = hashlib.sha256(
            (ac.canonical_json(body) + r["prev_hash"]).encode("utf-8")
        ).hexdigest()
        assert r["hash"] == expected


def test_append_ignores_forged_link_fields(tmp_path):
    chain = tmp_path / "chain.jsonl"
    first = ac.append_decision(_rec(0), chain)
    forged = _rec(1, seq=99, prev_hash="f" * 64, hash="0" * 64)
    second = ac.append_decision(forged, chain)
    assert first["seq"] == 0
    assert second["seq"] == 1
    assert second["prev_hash"] == first["hash"]
    assert second["hash"] != "0" * 64
    assert ac.verify_chain(chain)["ok"] is True


# ---------- 四类篡改反证 ----------

def test_tamper_body_detected(tmp_path):
    chain = _build_chain(tmp_path, 3)
    rows = _read_lines(chain)
    rows[1]["decision"] = "approved"  # 原为 rejected
    _write_lines(chain, rows)
    res = ac.verify_chain(chain)
    assert res["ok"] is False
    assert res["broken_at"] == 1
    assert res["reason"] == "hash_mismatch"


def test_tamper_delete_middle_detected(tmp_path):
    chain = _build_chain(tmp_path, 3)
    rows = _read_lines(chain)
    del rows[1]
    _write_lines(chain, rows)
    res = ac.verify_chain(chain)
    assert res["ok"] is False
    assert res["broken_at"] == 1
    assert res["broken_seq"] == 2
    assert res["reason"].startswith("seq_mismatch")


def test_tamper_seq_detected(tmp_path):
    chain = _build_chain(tmp_path, 3)
    rows = _read_lines(chain)
    rows[1]["seq"] = 5
    _write_lines(chain, rows)
    res = ac.verify_chain(chain)
    assert res["ok"] is False
    assert res["broken_at"] == 1
    assert res["reason"].startswith("seq_mismatch")


def test_tamper_prev_hash_detected(tmp_path):
    chain = _build_chain(tmp_path, 3)
    rows = _read_lines(chain)
    rows[1]["prev_hash"] = "a" * 64
    _write_lines(chain, rows)
    res = ac.verify_chain(chain)
    assert res["ok"] is False
    assert res["broken_at"] == 1
    assert res["reason"] == "prev_hash_mismatch"


def test_tamper_delete_first_detected(tmp_path):
    chain = _build_chain(tmp_path, 3)
    rows = _read_lines(chain)
    del rows[0]
    _write_lines(chain, rows)
    res = ac.verify_chain(chain)
    assert res["ok"] is False
    assert res["broken_at"] == 0


# ---------- 脱敏 ----------

def test_sensitive_fields_sanitized_before_chain(tmp_path):
    chain = tmp_path / "chain.jsonl"
    secret_token = "tok-super-secret-value-1234567890"
    secret_pw = "hunter2"
    record = _rec(0, target_snapshot={
        "goal": "G-1",
        "token": secret_token,
        "nested": {"api_key": "sk-abcdef1234567890abcdef",
                   "password": secret_pw,
                   "note": "https://x.test/cb?token=inline-secret-abc&ok=1"},
        "items": [{"secret": "s3cr3t-list-val-xyz", "name": "a"}],
        "authorization": "Bearer abcdef1234567890secret",
    })
    entry = ac.append_decision(record, chain)
    raw = chain.read_text(encoding="utf-8")

    # 明文不落链
    for plain in (secret_token, secret_pw, "sk-abcdef1234567890abcdef",
                  "inline-secret-abc", "s3cr3t-list-val-xyz"):
        assert plain not in raw
        assert plain not in json.dumps(entry, ensure_ascii=False)
    # 非敏感字段保留
    assert entry["target_snapshot"]["goal"] == "G-1"
    assert entry["target_snapshot"]["items"][0]["name"] == "a"
    assert entry["target_snapshot"]["token"] == "***"
    assert entry["target_snapshot"]["nested"]["api_key"] == "***"
    assert entry["target_snapshot"]["nested"]["password"] == "***"
    # 脱敏后的记录仍可验链
    assert ac.verify_chain(chain)["ok"] is True


def test_long_random_string_masked(tmp_path):
    chain = tmp_path / "chain.jsonl"
    leaked = "abc123XYZ789longrandomtokenvalue000"
    entry = ac.append_decision(_rec(0, reason=f"cred {leaked}"), chain)
    assert leaked not in chain.read_text(encoding="utf-8")
    assert leaked not in entry["reason"]
    assert ac.verify_chain(chain)["ok"] is True


# ---------- 空链 / 坏链回退 ----------

def test_empty_or_missing_chain_ok(tmp_path):
    missing = tmp_path / "not_exist.jsonl"
    res = ac.verify_chain(missing)
    assert res["ok"] is True
    assert res["broken_at"] is None
    assert res["count"] == 0

    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert ac.verify_chain(empty)["ok"] is True


def test_corrupt_json_line_reports_broken_at(tmp_path):
    chain = _build_chain(tmp_path, 3)
    lines = chain.read_text(encoding="utf-8").splitlines()
    lines[1] = "{this is not json"
    chain.write_text("\n".join(lines) + "\n", encoding="utf-8")
    res = ac.verify_chain(chain)
    assert res["ok"] is False
    assert res["broken_at"] == 1
    assert res["reason"].startswith("malformed_record")


def test_bad_record_fields_report_broken_at(tmp_path):
    chain = _build_chain(tmp_path, 2)
    rows = _read_lines(chain)
    del rows[1]["hash"]
    _write_lines(chain, rows)
    res = ac.verify_chain(chain)
    assert res["ok"] is False
    assert res["broken_at"] == 1
    assert res["reason"] == "missing_hash"

    rows = _read_lines(chain)
    rows[0]["prev_hash"] = None
    _write_lines(chain, rows)
    res = ac.verify_chain(chain)
    assert res["ok"] is False
    assert res["broken_at"] == 0


# ---------- 反证：去掉 prev_hash 链校验必须漏检（测试红） ----------

def _weak_verify_without_prev_link(chain_path: Path) -> bool:
    """反证用弱校验：只逐条重算自身 hash，不校验 prev_hash 链式链接。"""
    for raw in chain_path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        rec = json.loads(raw)
        prev = rec.get("prev_hash", "")
        body = {k: v for k, v in rec.items() if k != "hash"}
        if ac.compute_hash(body, prev) != rec.get("hash"):
            return False
    return True


def test_counterproof_without_prev_hash_check_misses_tamper(tmp_path):
    """删中间一条后：弱校验（无链接校验）漏检 → 证明正式 verify_chain 的
    prev_hash 链校验是必需判据；若正式实现去掉该判据，上面篡改用例会红。"""
    chain = _build_chain(tmp_path, 3)
    real = ac.verify_chain(chain)
    assert real["ok"] is True

    rows = _read_lines(chain)
    del rows[1]  # 删除中间记录
    _write_lines(chain, rows)

    # 正式实现必须检出
    assert ac.verify_chain(chain)["ok"] is False
    # 弱校验漏检（ok 仍为 True）——去掉 prev_hash 链校验的反证
    assert _weak_verify_without_prev_link(chain) is True