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
import os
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

# T-1040：LLM 模型网关兜底（合法）。8326 是 OpenAI 兼容模型网关，
# 不是 60282/18444 那类协议翻译兼容网关——绝不加进 GATEWAY_PORTS。
LLM_GATEWAY_SERVICE = "llm_gateway"
LLM_GATEWAY_URL_ENV = "BEACON_LLM_URL"
LLM_GATEWAY_DEFAULT_PORT = 8326

# T-1167：分钟级模拟 cycle 模式下，若配置 llm_url 指向本地 mock（18099），
# 允许缺 service_requests.jsonl（mock 联调无真实网关可验）。
# 标准夜跑（night，默认）或真网关配置仍要求 trace，不满足必判红。
MOCK_LLM_PORT = 18099
RUN_MODES = ("night", "cycle")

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


def _is_legal_llm_gateway_url(url: str, llm_url: str = "") -> bool:
    """T-1040：判定一条 llm_gateway trace 的 URL 是否为合法模型网关兜底。

    合法 = URL base 为 BEACON_LLM_URL（缺省 8326）且路径以 /v1/chat/completions
    结尾；同时不得命中协议翻译兼容网关端口（60282/18444）——8326 是模型网关，
    不在 GATEWAY_PORTS 里。
    """
    if not url or "/v1/chat/completions" not in str(url):
        return False
    if _url_port(url) in GATEWAY_PORTS:
        return False
    base = str(llm_url or "").rstrip("/")
    expected = base or f"http://127.0.0.1:{LLM_GATEWAY_DEFAULT_PORT}/v1"
    return str(url).rstrip("/").startswith(expected.rstrip("/"))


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
    # T-1040：llm_gateway 必须优先识别——它也是 /v1/chat/completions，
    # 若落到下面的 URL 分支会被误判成 lightharness（再用 x-auth-token 口径
    # 检查 Bearer 头，导致合法模型网关兜底假红）。
    if LLM_GATEWAY_SERVICE in service:
        return LLM_GATEWAY_SERVICE
    if "harness" in service:
        return "lightharness"
    if "lightmem" in service or "memory" in service:
        return "lightmem"
    url = str(entry.get("url") or "")
    # URL 兜底：仅当命中 llm 网关默认/指定端口才归 llm_gateway。
    if _url_port(url) == LLM_GATEWAY_DEFAULT_PORT \
            and "/v1/chat/completions" in url:
        return LLM_GATEWAY_SERVICE
    if "/v1/chat/completions" in url or "/api/sessions" in url:
        return "lightharness"
    if "/memories" in url:
        return "lightmem"
    return service


def _check_request_trace(root: Path, *, llm_url: str = "",
                         harness_fallback_ok: bool = False) -> dict:
    """核查请求 trace。

    T-1040：新增 llm_gateway 合法判定。harness 原生请求证据缺失时，若
    ``harness_fallback_ok``（harness 探针 degraded + 合法 llm_gateway 兜底请求）
    为真，则不判红——网关兜底夜跑本就没有 lightharness 直连请求。
    """
    reasons: list[str] = []
    entries, source, present = _load_request_trace(root)
    if not present:
        return {
            "present": False, "source": "", "entries": 0,
            "harness_requests": 0, "lightmem_requests": 0,
            "llm_gateway_requests": 0, "llm_gateway_legal": 0,
            "reasons": ["nogateway:request_trace_missing"],
        }
    harness_n = 0
    lightmem_n = 0
    llm_gateway_n = 0
    llm_gateway_legal = 0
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
        header_names = _header_names(entry)
        payload_keys = _keys_of(entry, "payload_keys")
        if payload_keys is None:
            payload_keys = _keys_of(entry, "payload") or set()
        response_keys = _keys_of(entry, "response_keys")
        if response_keys is None:
            response_keys = _keys_of(entry, "response") or set()

        if service == LLM_GATEWAY_SERVICE:
            llm_gateway_n += 1
            # 合法模型网关：URL 必须是 BEACON_LLM_URL(默认 8326)/v1/chat/completions；
            # 合法条目不计 gateway_url（它是合法兜底，不是违规兼容网关）。
            if _is_legal_llm_gateway_url(url, llm_url):
                llm_gateway_legal += 1
            else:
                reasons.append(
                    f"nogateway:llm_gateway_url_illegal:#{idx}:{url}")
            # 模型网关用 Authorization Bearer（合法），payload 带 model/messages；
            # 不套 harness 的 x-auth-token / session_id 口径。显式翻译痕迹仍禁。
        else:
            # 非 llm_gateway 的条目才走原「协议翻译兼容网关」禁令。
            if _is_gateway_url(url):
                reasons.append(
                    f"nogateway:gateway_url_detected:{service or 'unknown'}:{url}")
            if service == "lightharness":
                harness_n += 1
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

    # T-1040：harness 请求缺失时，若 harness 探针 degraded 且有合法 llm_gateway
    # 兜底请求，则放行（网关兜底夜跑没有 lightharness 直连请求）。
    if harness_n == 0 and not (harness_fallback_ok and llm_gateway_legal > 0):
        reasons.append("nogateway:no_harness_request_evidence")
    if lightmem_n == 0:
        reasons.append("nogateway:no_lightmem_request_evidence")
    return {
        "present": True,
        "source": source,
        "entries": len(entries),
        "harness_requests": harness_n,
        "lightmem_requests": lightmem_n,
        "llm_gateway_requests": llm_gateway_n,
        "llm_gateway_legal": llm_gateway_legal,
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


def _read_llm_gateway_fallback(root: Path) -> dict:
    """T-1040：从 preflight.json 读兜底态——harness 是否 degraded 走 llm_gateway、
    llm_gateway 探针是否可达、模型名（只用于报告，密钥值绝不入报告）。

    返回 ``{harness_degraded, llm_model, llm_url, llm_reachable, probe_present}``。
    """
    out = {"harness_degraded": False, "llm_model": "", "llm_url": "",
           "llm_reachable": False, "probe_present": False}
    preflight = _load_json(root / "preflight.json")
    probes = (preflight or {}).get("probes") if isinstance(preflight, dict) \
        else []
    if not isinstance(probes, list):
        return out
    for probe in probes:
        if not isinstance(probe, dict):
            continue
        name = str(probe.get("name") or "")
        if name == "lightharness":
            out["harness_degraded"] = bool(
                probe.get("degraded") and
                str(probe.get("fallback") or "") == LLM_GATEWAY_SERVICE)
        elif name == LLM_GATEWAY_SERVICE:
            out["probe_present"] = True
            out["llm_reachable"] = bool(probe.get("ok"))
            out["llm_model"] = str(probe.get("model") or "")
            target = str(probe.get("target") or "").rstrip("/")
            # T-1047 真触发发现：preflight 探针 target 是 {llm_url}/models，
            # 而 trace 请求是 {llm_url}/chat/completions；合法判定比较 base，
            # 这里必须去掉探针追加的 /models，否则永远 llm_gateway_url_illegal。
            if target.endswith("/models"):
                target = target[:-len("/models")]
            out["llm_url"] = target
    return out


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


def _yaml_llm_url(path: Path) -> str:
    """从 beacon.yaml 简单读取顶层 llm_url（不做完整 YAML 解析）。"""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        if key.strip() == "llm_url":
            return value.strip().strip("\"'")
    return ""


def _is_mock_llm_url(url: str) -> bool:
    return _url_port(str(url or "").strip()) == MOCK_LLM_PORT


def _mock_gateway_url(root: Path | None = None) -> str:
    """查找指向 mock（18099）的 llm_url：BEACON_CONFIG > <root>/config > 仓库 config > env。"""
    candidates: list[Path] = []
    cfg_env = str(os.environ.get("BEACON_CONFIG") or "").strip()
    if cfg_env:
        candidates.append(Path(cfg_env))
    if root is not None:
        candidates.append(Path(root) / "config" / "beacon.yaml")
    candidates.append(SCRIPT_DIR.parent / "config" / "beacon.yaml")
    for path in candidates:
        url = _yaml_llm_url(path)
        if _is_mock_llm_url(url):
            return url
    env_url = str(os.environ.get(LLM_GATEWAY_URL_ENV) or "").strip()
    if _is_mock_llm_url(env_url):
        return env_url
    return ""


def verify_nogateway(night_dir: str | Path, *,
                     min_claimed: int = p0_mod.MIN_CLAIMED,
                     min_done: int = p0_mod.MIN_DONE,
                     mode: str = "night") -> dict:
    """P0 门禁 + 零网关判定，返回结构化验收结论。"""
    if mode not in RUN_MODES:
        raise ValueError(f"未知验收模式：{mode}")
    root = Path(night_dir)
    p0 = p0_mod.verify_night_run(
        root, min_claimed=min_claimed, min_done=min_done, mode=mode)

    ng_reasons: list[str] = []
    preflight_check = _check_preflight_targets(root)
    ng_reasons.extend(preflight_check["reasons"])

    # T-1040：读兜底态；llm_url 优先用 preflight 探针里的 target（等效 BEACON_LLM_URL）。
    fb = _read_llm_gateway_fallback(root)
    llm_url = fb["llm_url"] or str(os.environ.get(LLM_GATEWAY_URL_ENV) or "").strip()
    harness_fallback_ok = bool(fb["harness_degraded"])

    trace_check = _check_request_trace(
        root, llm_url=llm_url, harness_fallback_ok=harness_fallback_ok)
    mock_trace_skipped = False
    mock_url = ""
    if mode == "cycle" and not trace_check["present"]:
        mock_url = _mock_gateway_url(root)
        if mock_url:
            mock_trace_skipped = True
            trace_check["reasons"] = [
                r for r in (trace_check.get("reasons") or [])
                if r != "nogateway:request_trace_missing"]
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
        "mode": mode,
        "mock_trace_skipped": mock_trace_skipped,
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
                "llm_gateway_requests": trace_check["llm_gateway_requests"],
                "llm_gateway_legal": trace_check["llm_gateway_legal"],
                "mock_skipped": mock_trace_skipped,
                "mock_llm_url": mock_url,
            },
            # T-1040：网关兜底段——model / 可达 / 请求条数（密钥值绝不入报告）
            "fallback": {
                "llm_gateway": {
                    "model": fb["llm_model"],
                    "reachable": fb["llm_reachable"],
                    "requests": trace_check["llm_gateway_requests"],
                    "legal_requests": trace_check["llm_gateway_legal"],
                    "harness_degraded": fb["harness_degraded"],
                    "active": bool(
                        fb["harness_degraded"] and
                        trace_check["llm_gateway_legal"] > 0),
                },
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
    if result.get("mock_trace_skipped"):
        lines.append("  模拟模式：llm_url 指向本地 mock（18099），"
                     "无真实网关可验，跳过 service_requests 判据")
    # T-1040：llm_gateway 兜底段（model / 可达 / 请求条数）
    lg = ((ng.get("fallback") or {}).get("llm_gateway") or {})
    if lg.get("requests") or lg.get("harness_degraded"):
        lines.append(
            f"  网关兜底：model={lg.get('model', '') or '?'}，"
            f"可达={'是' if lg.get('reachable') else '否'}，"
            f"请求={lg.get('requests', 0)} 条（合法 {lg.get('legal_requests', 0)}），"
            f"harness 降级={'是' if lg.get('harness_degraded') else '否'}")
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
    parser.add_argument(
        "--mode", choices=RUN_MODES, default="night",
        help="验收模式：night=标准夜跑（默认）；cycle=分钟级模拟（mock 网关无 trace 可跳过）")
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
        root, min_claimed=args.min_claimed, min_done=args.min_done,
        mode=args.mode)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_result(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())