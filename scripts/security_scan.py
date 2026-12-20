#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 密钥零泄漏扫描（T-1053）。

只读扫描仓库全部文本产物（代码 / reports / state / trace / 日志 / 文档），
用「正则规则 + 高熵令牌检测」找疑似密钥泄漏：
- 命中非白名单文件 → 打印 ``path:line`` 并返回非零退出码 1；
- 白名单文件（测试合成假值 fixture、扫描器自身、任务卡说明）与
  「api-key 路径文本」明确标注为 WHITELISTED 及原因，不触发失败；
- 输出永不回显完整疑似密钥（仅保留前缀与长度），避免二次泄漏。

用法：
    python scripts/security_scan.py --root . [--json]
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

# 扫描时跳过的目录/文件（非产物）
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache",
             ".ruff_cache", "node_modules", ".venv", "venv"}
SKIP_FILES = {".DS_Store"}
MAX_BYTES = 2 * 1024 * 1024

# 白名单：文件/目录 → 原因（明确标注，不静默忽略）
DEFAULT_WHITELIST = (
    {"path": "scripts/security_scan.py",
     "reason": "安全扫描器自身：仅规则正则与检测关键词（非凭据）"},
    {"path": "tests/", "prefix": True,
     "reason": "测试合成假值 fixture（OWASP 风格假令牌，非真实凭据）"},
    {"path": ".hive/", "prefix": True,
     "reason": "任务卡说明文本（仅提及规则名，无密钥值）"},
)

# 正则规则：kind, pattern, group(掩码用分组或0), always_whitelist_reason
PATTERN_RULES = (
    ("openai_sk",
     re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"), 0, ""),
    ("bearer_token",
     re.compile(r"\bBearer\s+([A-Za-z0-9._~+/=-]{12,})"), 1, ""),
    ("api_key_value",
     re.compile(r"(?i)\b(?:api[-_]?key|apikey)\b\s*[:=]\s*[\"']?"
                r"([A-Za-z0-9_\-]{12,})"), 1, ""),
    ("gitea_token",
     re.compile(r"(?i)\b(?:gitea[-_]?token|gitea_token)\b\s*[:=]\s*"
                r"[\"']?([A-Za-z0-9_\-]{16,})"), 1, ""),
    ("github_token",
     re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), 0, ""),
    ("gitlab_token",
     re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"), 0, ""),
    ("slack_token",
     re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), 0, ""),
    ("private_key_block",
     re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), 0, ""),
    ("generic_secret_assign",
     re.compile(r"(?i)\b(?:secret|password|passwd|credential|token)\b"
                r"\s*[:=]\s*[\"']?([A-Za-z0-9_\-+/=]{16,})"), 1, ""),
    # 明确标注的路径文本：不是密钥值，命中后仅作 WHITELISTED 展示
    ("api_key_path_mention",
     re.compile(r"(?i)(?:(?:~|/)[^\s\"'，。；;]*?api-key\b|"
                r"\bllm_key_file\b\s*[:=]\s*[^\s\"']*api-key\b)"), 0,
     "api-key 路径文本（只含路径/文件名，非密钥值）"),
)

# 上下文字段白名单（T-1059）：高熵值出现在 JSON 的特定 key 值里，且值形态
# 与该 key 的合法标识符形态**同时匹配**时，才判定为非密钥标识符。
# 关键：必须「key 上下文 + hex/标识符形态」双条件命中——真密钥塞进 head
# 字段（如 sk-xxx，非 40 位 hex）仍会被正则/高熵规则命中，不会借字段名绕过。
GIT_SHA_KEYS = ("head", "base", "parent", "commit", "sha")
LEASE_ID_KEYS = ("lease_id", "fence", "claim_fence", "result_fence")
SYSTEM_ID_KEYS = ("memory_id", "task", "card_id", "agent")
_KEY_SHAPE_RULES = (
    (GIT_SHA_KEYS, re.compile(r"^[0-9a-fA-F]{40}$"),
     "git SHA（40 位 hex）"),
    (LEASE_ID_KEYS, re.compile(r"^[0-9a-fA-F]{32}$"),
     "hive 租约 ID（32 位 hex）"),
    (SYSTEM_ID_KEYS,
     re.compile(r"^(?:T-\d+|mem-[A-Za-z0-9_.-]+|[a-z0-9][a-z0-9_.-]{0,63})$"),
     "系统标识符"),
)
# 只认 JSON 风格相邻键值："head": "..." / 'lease_id': '...'
_JSON_KV_RE = re.compile(
    r"""["'](?P<key>[A-Za-z_][A-Za-z0-9_]*)["']\s*:\s*["'](?P<val>[^"']+)["']""")

# 占位符/假值（即便在非白名单文件里也不当成真实泄漏；仍会显示）
PLACEHOLDER_HINTS = (
    "your_", "your-", "example", "placeholder", "changeme", "change-me",
    "fake", "dummy", "sample", "xxxxxx", "******", "<token>", "<secret>",
    "not_a_real", "test-only", "redacted", "***",
)
ENTROPY_MIN_LENGTH = 24
ENTROPY_THRESHOLD = 4.3
ENTROPY_HEX_THRESHOLD = 3.7
_TOKEN_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z0-9+/=_-]{24,}(?![A-Za-z0-9])")


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    total = len(text)
    return -sum((n / total) * math.log2(n / total) for n in counts.values())


def _is_hex(text: str) -> bool:
    return bool(text) and all(c in "0123456789abcdefABCDEF" for c in text)


def _looks_like_placeholder(value: str) -> bool:
    low = value.lower()
    if any(hint in low for hint in PLACEHOLDER_HINTS):
        return True
    # 重复字符占位（如 aaaaaaaaaaaaaaaa）
    return len(set(low)) <= 2


def _mask(value: str) -> str:
    """绝不回显完整疑似密钥：前缀 + 长度。"""
    s = str(value or "")
    if len(s) <= 4:
        return "***" + f"(len={len(s)})"
    return s[:3] + "***" + f"(len={len(s)})"


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _context_whitelist_reason(line: str, token: str) -> str:
    """JSON key 上下文 + 形态双判定；命中返回白名单原因，否则空串。"""
    for match in _JSON_KV_RE.finditer(line):
        if match.group("val") != token:
            continue
        key = match.group("key")
        for keys, shape, label in _KEY_SHAPE_RULES:
            if key in keys and shape.fullmatch(token):
                return f"上下文字段白名单：{key} 为 {label}，非密钥"
    return ""


def _match_whitelist(rel_path: str, whitelist) -> str:
    for rule in whitelist:
        target = str(rule.get("path", ""))
        if not target:
            continue
        if rule.get("prefix"):
            if rel_path == target.rstrip("/") or rel_path.startswith(target):
                return str(rule.get("reason", "白名单"))
        elif rel_path == target:
            return str(rule.get("reason", "白名单"))
    return ""


def _iter_files(root: Path):
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            rel_parts = path.relative_to(root).parts
        except ValueError:
            continue
        if any(part in SKIP_DIRS for part in rel_parts[:-1]):
            continue
        if path.name in SKIP_FILES:
            continue
        yield path


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:2048]:
        return None
    return raw.decode("utf-8", errors="replace")


def scan_text(text: str, rel_path: str = "<mem>", whitelist=None) -> list[dict]:
    """扫描一段文本，返回命中列表（含 whitelisted 标注）。"""
    rules = DEFAULT_WHITELIST if whitelist is None else whitelist
    file_reason = _match_whitelist(rel_path, rules)
    findings: list[dict] = []
    seen: set[tuple[int, str, str]] = set()

    def _add(line_no: int, kind: str, value: str, *,
             always_reason: str = "") -> None:
        key = (line_no, kind, value[:80])
        if key in seen:
            return
        seen.add(key)
        if _looks_like_placeholder(value):
            return
        reason = always_reason or file_reason
        findings.append({
            "path": rel_path,
            "line": line_no,
            "kind": kind,
            "redacted": _mask(value),
            "whitelisted": bool(reason),
            "whitelist_reason": reason,
        })

    for line_no, line in enumerate(text.splitlines(), start=1):
        matched_spans: list[tuple[int, int]] = []
        for kind, pattern, group, always_reason in PATTERN_RULES:
            for match in pattern.finditer(line):
                value = match.group(group) if group else match.group(0)
                if not value:
                    continue
                matched_spans.append(match.span())
                _add(line_no, kind, value, always_reason=always_reason)
        # 高熵令牌检测：补正则覆盖不到的泛化随机串
        for match in _TOKEN_CANDIDATE_RE.finditer(line):
            start, end = match.span()
            if any(not (end <= s or start >= e) for s, e in matched_spans):
                continue
            token = match.group(0)
            if _looks_like_placeholder(token):
                continue
            # 路径/URL/配置赋值不是令牌（/ = \ . 直接跳过）
            if any(ch in token for ch in "/=\\.`"):
                continue
            # 全大写环境变量名（如 BEACON_LLM_MODEL）不是令牌
            if re.fullmatch(r"[A-Z][A-Z0-9_]{15,}", token):
                continue
            has_digit = any(c.isdigit() for c in token)
            has_alpha = any(c.isalpha() for c in token)
            has_lower = any(c.islower() for c in token)
            has_upper = any(c.isupper() for c in token)
            if not (has_digit and has_alpha):
                continue
            is_hex = _is_hex(token)
            # 随机密钥一般有大小写混合；纯 hex 令牌（gitea/commit 风格）例外
            if not is_hex and not (has_lower and has_upper):
                continue
            classes = sum([has_lower, has_upper, has_digit])
            entropy = _shannon_entropy(token)
            threshold = ENTROPY_HEX_THRESHOLD if is_hex else ENTROPY_THRESHOLD
            if entropy >= threshold and classes >= 2:
                ctx_reason = _context_whitelist_reason(line, token)
                _add(line_no, "high_entropy_token", token,
                     always_reason=ctx_reason)
    return findings


def scan_file(path: str | Path, root: str | Path | None = None,
              whitelist=None) -> list[dict]:
    p = Path(path)
    root_path = Path(root) if root else p.parent
    text = _read_text(p)
    if text is None:
        return []
    return scan_text(text, _rel(p, root_path), whitelist=whitelist)


def scan_repo(root: str | Path, whitelist=None, paths=None) -> dict:
    """只读扫描仓库/给定路径，返回结构化报告。"""
    root_path = Path(root).resolve()
    rules = DEFAULT_WHITELIST if whitelist is None else whitelist
    if paths:
        files = []
        for raw in paths:
            p = Path(raw)
            p = p if p.is_absolute() else root_path / p
            if p.is_dir():
                files.extend(x for x in _iter_files(p))
            elif p.is_file():
                files.append(p)
    else:
        files = list(_iter_files(root_path))
    findings: list[dict] = []
    scanned = 0
    for path in files:
        text = _read_text(path)
        if text is None:
            continue
        scanned += 1
        findings.extend(scan_text(text, _rel(path, root_path),
                                  whitelist=rules))
    leaks = [f for f in findings if not f["whitelisted"]]
    whitelisted = [f for f in findings if f["whitelisted"]]
    return {
        "root": str(root_path),
        "files_scanned": scanned,
        "findings": findings,
        "leaks": leaks,
        "whitelisted": whitelisted,
        "leak_count": len(leaks),
        "whitelisted_count": len(whitelisted),
        "ok": len(leaks) == 0,
    }


def format_report(report: dict) -> str:
    lines = [
        f"扫描目录：{report.get('root', '')}",
        f"扫描文件 {report.get('files_scanned', 0)} 个；"
        f"疑似泄露 {report.get('leak_count', 0)} 条；"
        f"白名单命中 {report.get('whitelisted_count', 0)} 条",
    ]
    for item in report.get("leaks", []):
        lines.append(
            f"LEAK {item['path']}:{item['line']} [{item['kind']}] "
            f"{item['redacted']}")
    for item in report.get("whitelisted", []):
        lines.append(
            f"WHITELISTED {item['path']}:{item['line']} [{item['kind']}] "
            f"{item['redacted']} -- {item.get('whitelist_reason', '')}")
    if report.get("ok"):
        lines.append("结果：OK（零非白名单泄露）")
    else:
        lines.append("结果：FAIL（发现非白名单疑似密钥泄露）")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Beacon 密钥零泄漏扫描（只读）")
    parser.add_argument(
        "--root", default=str(Path(__file__).resolve().parent.parent),
        help="待扫描仓库根目录（默认 beacon 仓根）")
    parser.add_argument("--paths", nargs="*", default=None,
                        help="只扫描指定文件/目录（默认全仓）")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    args = parser.parse_args(argv)
    report = scan_repo(args.root, paths=args.paths)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
