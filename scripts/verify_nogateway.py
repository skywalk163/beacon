#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 去网关真夜跑验收器（W-5）。

在 P0 硬门禁（``verify_night_run.py``）基础上升级「零网关」判定：

1. 证据中 lightharness 请求 URL 为真实端口（非 60282 类协议翻译网关）；
2. 证据中 lightmem 请求 URL 端口为 :18443（非 18444 翻译网关）；
3. 请求头 / 字段为原生契约：
   - lightharness: ``X-Auth-Token``（无 ``Authorization: Bearer`` 翻译痕迹），
     chat payload 带 ``session_id``；
   - lightmem: payload 带 ``fact`` / ``tenant_id`` / ``user_id`` /
     ``memory_kind`` / ``visibility`` / ``permission`` / ``tags``，无旧
     ``content`` 字段；响应 ``memory_id``；
4. 产物目录记录 ``gateway_used: []``（非空即判红）。

除上述新增判据外，P0 判据全部复用 ``verify_night_run.verify_night_run()``，
任何一项 P0 不过本验收器也不通过。零网关证据为“必须存在”的证据：
`service_requests.jsonl` 每行一条脱敏请求记录（不写 token 值）：
    {"service": "lightharness",
     "url": "http://127.0.0.1:60270/v1/chat/completions",
     "header_names": ["Content-Type", "X-Auth-Token"],
     "payload_keys": ["model", "session_id", "messages"],
     "response_keys": ["choices"]}
    {"service": "lightmem",
     "url": "http://192.168.0.88:18443/memories",
     "header_names": ["Content-Type", "Authorization"],
     "payload_keys": ["tenant_id", "user_id", "memory_kind", "fact",
                      "visibility", "permission", "tags"],
     "response_keys": ["memory_id"]}
仓库根 / 产物目录的 `gateway.json`、`meta.json`、`run_night.json` 等任意
顶层 JSON 含 ``gateway_used: []`` 即可。

用法：
  python scripts/verify_nogateway.py reports/night-2026-12-17-nogateway [--json]
退出码：0 = 通过（P0 + 零网关）；1 = 未通过；2 = 目录不存在。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import verify_night_run as p0_mod  # noqa: E402

# 已知的协议翻译兼容网关端口（T-0960 用过 60282 / 18444）
GATEWAY_PORTS = {60282, 18444}
LIGHTMEM_NATIVE_PORT = 18443
GATEWAY_URL_MARKERS = ("gateway", "compat", "translate", "proxy")

HARNESS_NATIVE_HEADERS = {"x-auth-token"}
LIGHTMEM_NATIVE_PAYLOAD_KEYS = {
    "tenant_id", "user_id", "memory_kind", "fact", "visibility",
    "permission", "tags",
}
LIGHTMEM_FORBIDDEN_KEYS = {"content"}
TRANSLATION_TRACE_KEYS = {
    "gateway", "translated", "translation", "compat_gateway",
    "source_gateway", "schema_translated",
}

TRACE_FILES = ("service_requests.jsonl", "requests.jsonl", "request_trace.jsonl")
GATEWAY_USED_FILES = (
    "gateway.json", "meta.json", "nogateway.json", "run_night.json",
    "preflight.json", "night_meta.json",
)
PORT_SCAN_FILES = (
    "preflight.json", "run_night.json", "gateway.json", "meta.json",
    "nogateway.json", *TRACE_FILES,
)
_PORT_RE = re.compile(r"(?::|port\D{0,6})(60282|18444)\b")


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _url_port(url: str) -> int | None:
    try:
        return urlsplit(str(url)).port
    except ValueError:
        return None


def _is_gateway_url(url: str) -> bool:
    if not url:
        return True
    low = str(url).lower()
    if any(marker in low for marker in GATEWAY_URL_MARKERS):
        return True
    return _url_port(url) in GATEWAY_PORTS


def _find_key_recursive(obj, key: str):
    """递归查找第一个 key（返回 (found, value)）。"""
    if isinstance(obj, dict):
        if key in obj:
            return True, obj[key]
        for value in obj.values():
            found, result = _find_key_recursive(value, key)
            if found:
                return found, result
    elif isinstance(obj, list):
        for item in obj:
            found, result = _find_key_recursive(item, key)
            if found:
                return found, result
    return False, None


def _load_request_trace(root: Path) -> tuple[list[dict], str, bool]:
    """读取脱敏请求 trace（jsonl 或多文件 gateway.json requests）。"""
    entries: list[dict] = []
    source = ""
    present = False
    for name in TRACE_FILES:
        path = root / name
        if not path.exists():
            continue
        present = True
        source = source or name
        for lineno, raw in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(),
                1):
            line = raw.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                entries.append({"_invalid_line": lineno})
                continue
            if isinstance(item, dict):
                entries.append(item)
            else:
                entries.append({"_invalid_line": lineno})
    if not present:
        gw = _load_json(root / "gateway.json")
        if isinstance(gw, dict) and isinstance(gw.get("requests"), list):
            present = True
            source = "gateway.json#requests"
            entries = [e for e in gw["requests"] if isinstance(e, dict)]
    return entries, source, present


def _header_names(entry: dict) -> set[str]:
    raw = entry.get("header_names")
    if isinstance(raw, list):
        return {str(h).strip().lower() for h in raw if str(h).strip()}
    headers = entry.get("headers")
    if isinstance(headers, dict):
        return {str(k).strip().lower() for k in headers}
    return set()


def _keys_of(entry: dict, key: str) -> set[str] | None:
    raw = entry.get(key)
    if isinstance(raw, list):
        return {str(k).strip() for k in raw if str(k).strip()}
    if isinstance(raw, dict):
        return {str(k).strip() for k in raw}
    return None


def _service_of(entry: dict) -> str:
    service = str(entry.get("service") or entry.get("kind") or "").lower()
    if "harness" in service:
        return "lightharness"
    if "lightmem" in service or "memory" in service:
        return "lightmem"
    url = str(entry.get("url") or "")
    if "/v1/chat/completions" in url or "/api/sessions" in url:
        return "lightharness"
    if "/memories" in url:
        return "lightmem"
    return service


def _check_request_trace(root: Path) -> dict:
    reasons: list[str] = []
    entries, source, present = _load_request_trace(root)
    if not present:
        return {
            "present": False, "source": "", "entries": 0,
            "harness_requests": 0, "lightmem_requests": 0,
            "reasons": ["nogateway:request_trace_missing"],
        }
    harness_n = 0
    lightmem_n = 0
    for idx, entry in enumerate(entries):
        if "_invalid_line" in entry:
            reasons.append(
                f"nogateway:request_trace_invalid_json:line{entry['_invalid_line']}")
            continue
        service = _service_of(entry)
        url = str(entry.get("url") or "")
        if not url:
            reasons.append(f"nogateway:request_url_missing:#{idx}")
            continue
        if _is_gateway_url(url):
            reasons.append(
                f"nogateway:gateway_url_detected:{service or 'unknown'}:{url}")
            # 不 continue：仍继续核查 headers/字段，便于一次性暴露全部缺口
        header_names = _header_names(entry)
        payload_keys = _keys_of(entry, "payload_keys")
        if payload_keys is None:
            payload_keys = _keys_of(entry, "payload") or set()
        response_keys = _keys_of(entry, "response_keys")
        if response_keys is None:
            response_keys = _keys_of(entry, "response") or set()

        if service == "lightharness":
            harness_n += 1
            # 原生鉴权头 X-Auth-Token；出现 Authorization 视为 Bearer 翻译痕迹
            if not header_names:
                reasons.append(f"nogateway:harness_headers_missing:#{idx}")
            else:
                if "x-auth-token" not in header_names:
                    reasons.append(
                        f"nogateway:harness_x_auth_token_missing:#{idx}")
                if "authorization" in header_names:
                    reasons.append(
                        f"nogateway:harness_bearer_header_trace:#{idx}")
            if "/v1/chat/completions" in url and "session_id" not in payload_keys:
                reasons.append(
                    f"nogateway:harness_session_id_missing:#{idx}")
        elif service == "lightmem":
            lightmem_n += 1
            port = _url_port(url)
            if port != LIGHTMEM_NATIVE_PORT:
                reasons.append(
                    f"nogateway:lightmem_port_not_{LIGHTMEM_NATIVE_PORT}:"
                    f"{port or 'missing'}")
            missing = LIGHTMEM_NATIVE_PAYLOAD_KEYS - payload_keys
            if missing:
                reasons.append(
                    "nogateway:lightmem_legacy_schema:"
                    + ",".join(sorted(missing)))
            legacy = LIGHTMEM_FORBIDDEN_KEYS & payload_keys
            if legacy:
                reasons.append(
                    "nogateway:lightmem_translation_trace:"
                    + ",".join(sorted(legacy)))
            if response_keys and "memory_id" not in response_keys:
                reasons.append(
                    f"nogateway:lightmem_response_memory_id_missing:#{idx}")
        else:
            reasons.append(f"nogateway:unknown_service:#{idx}:{service}")
        # 任何请求条目里显式带翻译/网关标记都算翻译痕迹
        for key in TRANSLATION_TRACE_KEYS:
            if entry.get(key):
                reasons.append(f"nogateway:translation_trace:{key}:#{idx}")

    if harness_n == 0:
        reasons.append("nogateway:no_harness_request_evidence")
    if lightmem_n == 0:
        reasons.append("nogateway:no_lightmem_request_evidence")
    return {
        "present": True,
        "source": source,
        "entries": len(entries),
        "harness_requests": harness_n,
        "lightmem_requests": lightmem_n,
        "reasons": reasons,
    }


def _check_preflight_targets(root: Path) -> dict:
    reasons: list[str] = []
    info: dict = {"harness_url": "", "lightmem_url": ""}
    preflight = _load_json(root / "preflight.json")
    probes = (preflight or {}).get("probes") if isinstance(preflight, dict) \
        else []
    by_name = {}
    if isinstance(probes, list):
        for probe in probes:
            if isinstance(probe, dict) and probe.get("name"):
                by_name[str(probe["name"])] = probe
    for name in ("lightharness", "lightmem"):
        probe = by_name.get(name)
        target = str((probe or {}).get("target") or "").strip()
        info["harness_url" if name == "lightharness" else "lightmem_url"] = target
        if not target:
            reasons.append(f"nogateway:probe_target_missing:{name}")
            continue
        port = _url_port(target)
        if _is_gateway_url(target):
            reasons.append(
                f"nogateway:gateway_probe_target:{name}:{target}")
            continue
        if name == "lightmem" and port != LIGHTMEM_NATIVE_PORT:
            reasons.append(
                f"nogateway:lightmem_probe_port_not_{LIGHTMEM_NATIVE_PORT}:"
                f"{port or 'missing'}")
        if name == "lightharness" and port in (None, 0):
            reasons.append("nogateway:harness_probe_port_missing")
    return {"info": info, "reasons": reasons}


def _check_gateway_used(root: Path) -> dict:
    for name in GATEWAY_USED_FILES:
        data = _load_json(root / name)
        if data is None:
            continue
        found, value = _find_key_recursive(data, "gateway_used")
        if not found:
            continue
        if not isinstance(value, list):
            return {"present": True, "source": name, "value": value,
                    "reasons": ["nogateway:gateway_used_not_list"]}
        if value:
            return {"present": True, "source": name, "value": value,
                    "reasons": ["nogateway:gateway_used_nonempty"]}
        return {"present": True, "source": name, "value": [],
                "reasons": []}
    return {"present": False, "source": "", "value": None,
            "reasons": ["nogateway:gateway_used_field_missing"]}


def _check_lightmem_records_native(root: Path) -> list[str]:
    reasons: list[str] = []
    raw = _load_json(root / "lightmem_records.json")
    records = p0_mod._as_items(raw, "memories") if raw is not None else []
    for record in records:
        if not isinstance(record, dict):
            continue
        cid = p0_mod._record_card_id(record) or "unknown"
        if not str(record.get("fact") or "").strip():
            reasons.append(f"nogateway:lightmem_record_missing_fact:{cid}")
        if not str(record.get("memory_id") or "").strip():
            reasons.append(
                f"nogateway:lightmem_record_memory_id_missing:{cid}")
        for key in TRANSLATION_TRACE_KEYS:
            if record.get(key):
                reasons.append(
                    f"nogateway:lightmem_translation_trace:{cid}:{key}")
    return reasons


def _scan_gateway_ports(root: Path) -> list[str]:
    reasons: list[str] = []
    for name in PORT_SCAN_FILES:
        path = root / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in _PORT_RE.finditer(text):
            reasons.append(
                f"nogateway:gateway_port_reference:{match.group(1)}:{name}")
    return reasons


def verify_nogateway(night_dir: str | Path, *,
                     min_claimed: int = p0_mod.MIN_CLAIMED,
                     min_done: int = p0_mod.MIN_DONE) -> dict:
    """P0 门禁 + 零网关判定，返回结构化验收结论。"""
    root = Path(night_dir)
    p0 = p0_mod.verify_night_run(
        root, min_claimed=min_claimed, min_done=min_done)

    ng_reasons: list[str] = []
    preflight_check = _check_preflight_targets(root)
    ng_reasons.extend(preflight_check["reasons"])

    trace_check = _check_request_trace(root)
    ng_reasons.extend(trace_check["reasons"])

    gateway_used = _check_gateway_used(root)
    ng_reasons.extend(gateway_used["reasons"])

    ng_reasons.extend(_check_lightmem_records_native(root))
    ng_reasons.extend(_scan_gateway_ports(root))

    # 去重保序
    seen: set[str] = set()
    ng_reasons = [r for r in ng_reasons
                  if not (r in seen or seen.add(r))]

    ng_ok = not ng_reasons
    reasons = [f"p0:{r}" for r in (p0.get("reasons") or [])] + ng_reasons
    ok = bool(p0.get("ok")) and ng_ok
    checks = dict(p0.get("checks") or {})
    checks["nogateway_ok"] = ng_ok
    return {
        "ok": ok,
        "night_dir": str(root),
        "min_claimed": min_claimed,
        "min_done": min_done,
        "claimed": p0.get("claimed", 0),
        "done": p0.get("done", 0),
        "failed": p0.get("failed", 0),
        "failures": p0.get("failures", []),
        "cards": p0.get("cards", []),
        "daily": p0.get("daily", {}),
        "zero_human": p0.get("zero_human", {}),
        "gateway_used": gateway_used.get("value")
        if isinstance(gateway_used.get("value"), list) else [],
        "nogateway": {
            "ok": ng_ok,
            "gateway_ports": sorted(GATEWAY_PORTS),
            "lightmem_native_port": LIGHTMEM_NATIVE_PORT,
            "harness_url": preflight_check["info"]["harness_url"],
            "lightmem_url": preflight_check["info"]["lightmem_url"],
            "gateway_used_present": gateway_used.get("present"),
            "gateway_used_source": gateway_used.get("source"),
            "request_trace": {
                "present": trace_check["present"],
                "source": trace_check["source"],
                "entries": trace_check["entries"],
                "harness_requests": trace_check["harness_requests"],
                "lightmem_requests": trace_check["lightmem_requests"],
            },
            "checks": {
                "preflight_targets_ok": not preflight_check["reasons"],
                "request_trace_ok": not trace_check["reasons"],
                "gateway_used_ok": not gateway_used["reasons"],
                "native_schema_ok": not any(
                    "legacy_schema" in r or "translation_trace" in r or
                    "missing_fact" in r or "memory_id_missing" in r
                    for r in ng_reasons),
            },
            "reasons": ng_reasons,
        },
        "checks": checks,
        "reasons": reasons,
    }


def format_result(result: dict) -> str:
    ng = result.get("nogateway") or {}
    lines = [
        f"去网关夜跑验收：{'通过' if result.get('ok') else '未通过'}",
        f"  目录：{result.get('night_dir', '')}",
        f"  领 {result.get('claimed', 0)} 卡、完 {result.get('done', 0)} 张、"
        f"失败 {result.get('failed', 0)} 张",
        f"  零网关：{'是' if ng.get('ok') else '否'}"
        f"（gateway_used={result.get('gateway_used')}，"
        f"lightharness={ng.get('harness_url', '') or '?'}，"
        f"lightmem={ng.get('lightmem_url', '') or '?'}）",
    ]
    daily = result.get("daily") or {}
    if daily.get("matched"):
        lines.append(
            f"  日报：领 {daily.get('claimed')} 卡、完 {daily.get('done')} 张、"
            f"失败 {daily.get('failed')} 张")
    zh = result.get("zero_human") or {}
    lines.append(f"  零人工：{'是' if zh.get('ok') else '否'}")
    reason_list = result.get("reasons") or []
    if reason_list:
        lines.append("  未通过原因：")
        for reason in reason_list:
            lines.append(f"    - {reason}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="灯台 Beacon · 去网关真夜跑验收（P0 + 零网关判据）")
    parser.add_argument("night_dir", nargs="?",
                        help="夜跑产物目录，例如 reports/night-2026-12-17-nogateway")
    parser.add_argument("--dir", dest="night_dir_opt", default="",
                        help="夜跑产物目录（--dir 写法，与位置参数等价）")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    parser.add_argument("--min-claimed", type=int, default=p0_mod.MIN_CLAIMED)
    parser.add_argument("--min-done", type=int, default=p0_mod.MIN_DONE)
    args = parser.parse_args(argv)
    night_dir_raw = args.night_dir_opt or args.night_dir
    if not night_dir_raw:
        parser.error("缺少夜跑产物目录（位置参数或 --dir）")
    root = Path(night_dir_raw)
    if not root.exists() or not root.is_dir():
        if args.json:
            print(json.dumps({
                "ok": False, "night_dir": str(root),
                "reasons": ["night_dir_missing"],
            }, ensure_ascii=False, indent=2))
        else:
            print(f"夜跑产物目录不存在：{root}", file=sys.stderr)
        return 2
    result = verify_nogateway(
        root, min_claimed=args.min_claimed, min_done=args.min_done)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_result(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())