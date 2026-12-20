# -*- coding: utf-8 -*-
"""灯台 Beacon · 真服务连通性预检（只读，不写任何业务状态）。

五类基础探针（顺序固定，结构化报告）：
1. hive        本地 CLI `hive.py status --json`
2. lightmem    GET  {lightmem_url}/health
3. lightharness GET {harness_url}/health
4. hiveteam    GET  {hiveteam_url}/api/status
5. gitea       GET  {gitea_url}/api/v1/version

可选第 6 类探针（仅在显式配置 BEACON_LLM_MODEL 时启用）：
6. llm_gateway GET  {llm_url}/models（Bearer 认证，脱敏）

T-1026 网关兜底模式：当 lightharness 探针失败（URL 不可达或
BEACON_HARNESS_TOKEN 缺失）但 LLM 网关兜底配置完整且网关可达时，
lightharness 探针标记为 ok=True / degraded=True / fallback="llm_gateway"，
不再计入 failed，也不再要求 BEACON_HARNESS_TOKEN；报告整体 ok=True，
ensure_ready 放行。harness 本身健康时不降级、保持原样。

令牌/网关密钥只从环境变量或密钥文件读取，报告只记录 present / missing，
绝不包含令牌或密钥值；令牌缺失或服务不可达都会明确报错并让报告
ok=False，夜跑据此拒绝带病启动。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:  # pragma: no cover - 包内导入
    from . import llm_client
except ImportError:  # pragma: no cover - 脚本直跑兜底
    import llm_client  # type: ignore

DEFAULT_LIGHTMEM_URL = "http://192.168.0.88:18443"
DEFAULT_HARNESS_URL = "http://127.0.0.1:60270"
DEFAULT_HIVETEAM_URL = "http://192.168.0.88:8787"
DEFAULT_GITEA_URL = "http://192.168.1.5:3000"

LIGHTMEM_TOKEN_ENV = "BEACON_LIGHTMEM_TOKEN"
HARNESS_TOKEN_ENV = "BEACON_HARNESS_TOKEN"

PROBE_NAMES = ("hive", "lightmem", "lightharness", "hiveteam", "gitea")
GATEWAY_PROBE_NAME = "llm_gateway"
FALLBACK_LLM_GATEWAY = "llm_gateway"
LLM_MODEL_ENV = "BEACON_LLM_MODEL"

TOKEN_NOT_REQUIRED = "not_required"
TOKEN_PRESENT = "present"
TOKEN_MISSING = "missing"


class PreflightError(RuntimeError):
    """真服务预检未通过：夜跑禁止带病启动。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _elapsed_ms(started: float) -> int:
    return max(0, int(round((time.monotonic() - started) * 1000)))


# ---------------------------------------------------------------------------
# 默认外部依赖（全部可注入）
# ---------------------------------------------------------------------------

def _default_hive_runner(cmd: list[str], cwd: str | Path,
                         timeout: float = 60.0):
    return subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
        timeout=timeout, encoding="utf-8", errors="replace")


def _default_http_get(url: str, timeout: float = 5.0,
                      headers: dict | None = None):
    """GET 一个 URL，返回 (status_code, body_text)。"""
    req = urllib.request.Request(
        url, headers=headers or {"Accept": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
        text = raw.decode("utf-8", errors="replace") \
            if isinstance(raw, (bytes, bytearray)) else str(raw)
        return int(getattr(resp, "status", 200) or 200), text


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------

def resolve_hive_dir(config: dict | None = None,
                     root: str | Path | None = None,
                     env: dict | None = None) -> Path:
    """定位 hive CLI 所在目录：config.hive_dir > BEACON_HIVE_DIR/HIVE_DIR > 邻近 hive/。"""
    config = config or {}
    env = env if env is not None else os.environ
    raw = str(config.get("hive_dir") or "").strip()
    if not raw:
        raw = str(env.get("BEACON_HIVE_DIR")
                  or env.get("HIVE_DIR") or "").strip()
    root_path = Path(root) if root else Path(__file__).resolve().parent.parent
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (root_path / p)
    for base in (root_path, *list(root_path.parents)[:4], Path.cwd()):
        cand = base / "hive"
        if (cand / "hive.py").exists():
            return cand
    return Path("")


def _resolve_url(config: dict, key: str, env: dict, env_keys: tuple[str, ...],
                 default: str) -> str:
    value = str(config.get(key) or "").strip()
    if value:
        return value.rstrip("/")
    for env_key in env_keys:
        value = str(env.get(env_key) or "").strip()
        if value:
            return value.rstrip("/")
    return default.rstrip("/")


# ---------------------------------------------------------------------------
# 探针实现
# ---------------------------------------------------------------------------

def probe_hive(hive_dir: str | Path = "",
               runner=None,
               timeout: float = 60.0) -> dict:
    """探针 1：hive.py status --json（只读，结构化解析输出）。"""
    started = time.monotonic()
    runner = runner or _default_hive_runner
    hive_dir = Path(hive_dir) if str(hive_dir or "").strip() else Path("")
    script = (hive_dir / "hive.py") if str(hive_dir) else Path("hive.py")
    cmd = [sys.executable, str(script), "status", "--json"]
    cwd = str(hive_dir) if str(hive_dir) else "."
    target = f"{script} status --json"
    errors: list[str] = []
    status = None
    reachable = False
    detail = ""
    try:
        result = runner(cmd, cwd, timeout=timeout)
        status = int(getattr(result, "returncode", 1))
        out = str(getattr(result, "stdout", "") or "").strip()
        err = str(getattr(result, "stderr", "") or "").strip()
        if status != 0:
            errors.append(f"exit_{status}")
            detail = (err or out or "hive status 返回非零")[-200:]
        else:
            reachable = True
            try:
                data = json.loads(out)
            except json.JSONDecodeError as exc:
                errors.append("invalid_json")
                detail = f"status 输出不是合法 JSON：{exc}"
            else:
                if isinstance(data, list):
                    count = len(data)
                elif isinstance(data, dict) and isinstance(
                        data.get("tasks"), list):
                    count = len(data["tasks"])
                else:
                    count = 0
                detail = f"{count} 张卡"
    except Exception as exc:  # noqa: BLE001
        errors.append(f"unreachable: {exc}")
        detail = f"hive CLI 调用失败：{exc}"
    return {
        "name": "hive",
        "ok": not errors,
        "reachable": reachable,
        "target": target,
        "status": status,
        "token": TOKEN_NOT_REQUIRED,
        "token_env": "",
        "error": "; ".join(errors),
        "detail": detail,
        "duration_ms": _elapsed_ms(started),
    }


def probe_http(name: str, url: str, *,
               token_env: str = "",
               env: dict | None = None,
               http_get=None,
               timeout: float = 5.0,
               require_json: bool = True) -> dict:
    """探针 2~5 通用实现：GET 健康/状态端点 + 令牌存在性检查。"""
    started = time.monotonic()
    http_get = http_get or _default_http_get
    env = env if env is not None else os.environ
    errors: list[str] = []
    token_state = TOKEN_NOT_REQUIRED
    if token_env:
        if str(env.get(token_env) or "").strip():
            token_state = TOKEN_PRESENT
        else:
            token_state = TOKEN_MISSING
            errors.append(f"token_missing: 环境变量 {token_env} 未设置")
    status = None
    reachable = False
    detail = ""
    try:
        response = http_get(url, timeout=timeout)
        if isinstance(response, tuple) and len(response) >= 2:
            status = int(response[0])
            text = response[1]
        elif isinstance(response, dict):
            status = 200
            text = json.dumps(response, ensure_ascii=False)
        else:
            status = int(getattr(response, "status", 200) or 200)
            raw = response.read() if hasattr(response, "read") else response
            text = raw.decode("utf-8", errors="replace") \
                if isinstance(raw, (bytes, bytearray)) else str(raw)
        if isinstance(text, (bytes, bytearray)):
            text = text.decode("utf-8", errors="replace")
        text = str(text or "")
        reachable = 200 <= status < 300
        if not reachable:
            errors.append(f"http_{status}")
            detail = f"HTTP {status}"
        else:
            if require_json:
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError as exc:
                    errors.append("invalid_json")
                    detail = f"HTTP {status} 响应不是合法 JSON：{exc}"
                else:
                    extra = ""
                    if isinstance(payload, dict) and payload.get("status"):
                        extra = f" status={payload.get('status')}"
                    elif isinstance(payload, dict) and payload.get("version"):
                        extra = f" version={payload.get('version')}"
                    detail = f"HTTP {status}{extra}"
            else:
                detail = f"HTTP {status}"
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", None)
        if code:
            status = int(code)
            errors.append(f"http_{status}")
            detail = f"HTTP {status}: {exc}"
        else:
            errors.append(f"unreachable: {exc}")
            detail = f"不可达：{exc}"
    return {
        "name": name,
        "ok": not errors,
        "reachable": reachable,
        "target": url,
        "status": status,
        "token": token_state,
        "token_env": token_env,
        "error": "; ".join(errors),
        "detail": detail,
        "duration_ms": _elapsed_ms(started),
    }


# ---------------------------------------------------------------------------
# LLM 网关兜底探针（T-1026）
# ---------------------------------------------------------------------------

def _gateway_model_configured(env: dict | None) -> bool:
    """llm_gateway 探针是否启用：只看 BEACON_LLM_MODEL 是否显式设置。"""
    source = os.environ if env is None else env
    return bool(str(source.get(LLM_MODEL_ENV) or "").strip())


def _extract_model_ids(payload) -> list[str]:
    """从 /models 响应里提取模型 id 列表（兼容 OpenAI 与简化格式）。"""
    items = None
    if isinstance(payload, dict):
        for key in ("data", "models", "items"):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
    elif isinstance(payload, list):
        items = payload
    if not isinstance(items, list):
        return []
    ids: list[str] = []
    for item in items:
        if isinstance(item, str):
            ids.append(item)
        elif isinstance(item, dict):
            value = item.get("id") or item.get("name") or item.get("model")
            if value:
                ids.append(str(value))
    return ids


def probe_llm_gateway(config: dict | None = None, *,
                      env: dict | None = None,
                      http_get=None,
                      timeout: float = 5.0) -> dict:
    """探针 6：GET {llm_url}/models（Bearer 认证，报告脱敏）。

    只报告可达性、模型数量与配置模型是否在列表；Authorization / 密钥值
    绝不进报告、detail 或 error。
    """
    started = time.monotonic()
    http_get = http_get or _default_http_get
    env = env if env is not None else os.environ
    llm_cfg = llm_client.resolve_config(env)
    model = str(llm_cfg.get("model") or "").strip()
    url = str(llm_cfg.get("url") or "").rstrip("/") + "/models"
    errors: list[str] = []
    status = None
    reachable = False
    detail = ""
    model_found = None
    models_count = 0
    token_state = TOKEN_PRESENT if llm_cfg.get("key") else TOKEN_MISSING
    if not llm_cfg.get("enabled"):
        if not llm_cfg.get("key"):
            errors.append("token_missing: LLM 网关密钥不可读或未设置")
            detail = "LLM 网关密钥缺失（BEACON_LLM_KEY 或密钥文件）"
            token_env = llm_client._KEY_FILE_ENV
        else:
            errors.append(f"model_missing: 环境变量 {LLM_MODEL_ENV} 未设置")
            detail = f"未设置 {LLM_MODEL_ENV}"
            token_env = LLM_MODEL_ENV
    else:
        token_env = llm_client._KEY_FILE_ENV
        headers = {
            "Accept": "application/json",
            "Authorization": "Bearer " + str(llm_cfg.get("key") or ""),
        }
        try:
            try:
                response = http_get(url, timeout=timeout, headers=headers)
            except TypeError:
                # 兼容只接受 (url, timeout) 的注入桩（退化为不带 header）。
                response = http_get(url, timeout=timeout)
            if isinstance(response, tuple) and len(response) >= 2:
                status = int(response[0])
                text = response[1]
            elif isinstance(response, dict):
                status = 200
                text = json.dumps(response, ensure_ascii=False)
            else:
                status = int(getattr(response, "status", 200) or 200)
                raw = response.read() if hasattr(response, "read") else response
                text = raw.decode("utf-8", errors="replace") \
                    if isinstance(raw, (bytes, bytearray)) else str(raw)
            if isinstance(text, (bytes, bytearray)):
                text = text.decode("utf-8", errors="replace")
            text = str(text or "")
            reachable = 200 <= status < 300
            if not reachable:
                errors.append(f"http_{status}")
                detail = f"HTTP {status}"
            else:
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError as exc:
                    errors.append("invalid_json")
                    detail = f"HTTP {status} 响应不是合法 JSON：{exc}"
                else:
                    ids = _extract_model_ids(payload)
                    models_count = len(ids)
                    if ids:
                        model_found = model in ids
                    if model_found is False:
                        detail = (f"HTTP {status} models={models_count}；"
                                  f"模型 {model} 不在列表")
                    elif model_found is True:
                        detail = (f"HTTP {status} models={models_count}；"
                                  f"模型 {model} 可用")
                    else:
                        detail = f"HTTP {status} models={models_count}"
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", None)
            if code:
                status = int(code)
                errors.append(f"http_{status}")
                detail = f"HTTP {status}: {exc}"
            else:
                errors.append(f"unreachable: {exc}")
                detail = f"不可达：{exc}"
    return {
        "name": GATEWAY_PROBE_NAME,
        "ok": not errors,
        "reachable": reachable,
        "target": url,
        "status": status,
        "token": token_state if errors or llm_cfg.get("enabled") else TOKEN_MISSING,
        "token_env": token_env,
        "model": model,
        "model_found": model_found,
        "models_count": models_count,
        "auth": "bearer",
        "degraded": False,
        "fallback": None,
        "error": "; ".join(errors),
        "detail": detail,
        "duration_ms": _elapsed_ms(started),
    }


# ---------------------------------------------------------------------------
# 全量预检
# ---------------------------------------------------------------------------

def run_preflight(config: dict | None = None, *,
                  root: str | Path | None = None,
                  env: dict | None = None,
                  hive_runner=None,
                  http_get=None,
                  timeout: float = 5.0,
                  hive_timeout: float = 60.0,
                  probes: list[str] | tuple[str, ...] | None = None
                  ) -> dict:
    """逐个探针检查真服务，返回结构化可达性报告。

    - 默认 5 类基础探针；若显式配置了 BEACON_LLM_MODEL，自动追加第 6 类
      探针 llm_gateway。
    - T-1026 兜底：lightharness 探针失败且 LLM 网关配置 enabled + 网关
      可达时，lightharness 降级为 ok=True / degraded=True /
      fallback="llm_gateway"，整体不再因 harness 判红。
    - 只读：不发任何写请求、不改任务卡、不写记忆、不建会话。
    """
    hive_runner = hive_runner or _default_hive_runner
    http_get = http_get or _default_http_get
    config = dict(config or {})
    env = env if env is not None else os.environ
    root_path = Path(root) if root else Path(__file__).resolve().parent.parent
    explicit_probes = probes is not None
    gateway_enabled = _gateway_model_configured(env)
    selected = list(probes) if explicit_probes else list(PROBE_NAMES)
    if not explicit_probes and gateway_enabled:
        selected.append(GATEWAY_PROBE_NAME)
    elif explicit_probes and gateway_enabled \
            and GATEWAY_PROBE_NAME not in selected \
            and "lightharness" in selected:
        # 子集跑 harness 时也要能判断兜底（探针结果不追加进报告）。
        pass

    # LLM 网关探针在需要时只跑一次（也用于 lightharness 兜底判定）。
    gateway_probe = None
    if gateway_enabled:
        gateway_probe = probe_llm_gateway(
            config, env=env, http_get=http_get, timeout=timeout)

    hive_dir = resolve_hive_dir(config, root=root_path, env=env)
    lightmem_url = _resolve_url(
        config, "lightmem_url", env,
        ("BEACON_LIGHTMEM_URL", "LIGHTMEM_BASE_URL"), DEFAULT_LIGHTMEM_URL)
    harness_url = _resolve_url(
        config, "harness_url", env,
        ("BEACON_HARNESS_URL",), DEFAULT_HARNESS_URL)
    hiveteam_url = _resolve_url(
        config, "hiveteam_url", env,
        ("BEACON_HIVETEAM_URL",), DEFAULT_HIVETEAM_URL)
    gitea_url = _resolve_url(
        config, "gitea_url", env,
        ("BEACON_GITEA_URL",), DEFAULT_GITEA_URL)

    results: list[dict] = []
    for name in selected:
        if name == "hive":
            results.append(probe_hive(hive_dir, runner=hive_runner,
                                      timeout=hive_timeout))
        elif name == "lightmem":
            results.append(probe_http(
                "lightmem", f"{lightmem_url}/health",
                token_env=LIGHTMEM_TOKEN_ENV, env=env,
                http_get=http_get, timeout=timeout))
        elif name == "lightharness":
            results.append(probe_http(
                "lightharness", f"{harness_url}/health",
                token_env=HARNESS_TOKEN_ENV, env=env,
                http_get=http_get, timeout=timeout))
        elif name == "hiveteam":
            results.append(probe_http(
                "hiveteam", f"{hiveteam_url}/api/status",
                env=env, http_get=http_get, timeout=timeout))
        elif name == "gitea":
            results.append(probe_http(
                "gitea", f"{gitea_url}/api/v1/version",
                env=env, http_get=http_get, timeout=timeout))
        elif name == GATEWAY_PROBE_NAME:
            if gateway_probe is not None:
                results.append(gateway_probe)
            else:
                results.append(probe_llm_gateway(
                    config, env=env, http_get=http_get, timeout=timeout))
        else:
            results.append({
                "name": str(name), "ok": False, "reachable": False,
                "target": "", "status": None, "token": TOKEN_NOT_REQUIRED,
                "token_env": "", "error": f"unknown_probe: {name}",
                "detail": "未知探针", "duration_ms": 0,
            })

    # T-1026 兜底判定：harness 失败 + 网关配置 enabled + 网关可达 → 降级放行。
    llm_cfg = llm_client.resolve_config(env)
    fallback_used = False
    for item in results:
        item.setdefault("degraded", False)
        item.setdefault("fallback", None)
        if (item.get("name") == "lightharness" and not item.get("ok")
                and llm_cfg.get("enabled")
                and gateway_probe is not None and gateway_probe.get("ok")):
            item["error_before_fallback"] = item.get("error", "")
            item["detail_before_fallback"] = item.get("detail", "")
            item["ok"] = True
            item["degraded"] = True
            item["fallback"] = FALLBACK_LLM_GATEWAY
            item["fallback_probe"] = GATEWAY_PROBE_NAME
            if item.get("token") == TOKEN_MISSING:
                item["harness_token_env"] = item.get("token_env", "")
                item["token"] = TOKEN_NOT_REQUIRED
                item["token_env"] = ""
            item["error"] = ""
            item["detail"] = "harness 不可达，分解走 LLM 网关兜底"
            fallback_used = True

    failed = [item["name"] for item in results if not item["ok"]]
    degraded_probes = [item["name"] for item in results
                       if item.get("ok") and item.get("degraded")]
    missing_tokens = [item["token_env"] for item in results
                      if item.get("token") == TOKEN_MISSING
                      and item.get("token_env") and not item.get("degraded")]
    return {
        "ok": not failed,
        "checked_at": _now_iso(),
        "probes": results,
        "checks": results,
        "failed": failed,
        "missing_tokens": missing_tokens,
        "degraded": bool(degraded_probes),
        "degraded_probes": degraded_probes,
        "fallback": FALLBACK_LLM_GATEWAY if fallback_used else None,
    }

def ensure_ready(report: dict | None) -> dict:
    """预检报告未通过时抛 PreflightError（夜跑启动前调用）。

    degraded 兜底模式（harness 不可达但 LLM 网关兜底可用）整体 ok=True，
    直接放行；这里也对显式 degraded 且无失败项的报告放行。
    """
    ok = isinstance(report, dict) and (
        report.get("ok")
        or (report.get("degraded")
            and not report.get("failed")
            and not report.get("missing_tokens")))
    if not ok:
        failed = list((report or {}).get("failed") or [])
        missing = list((report or {}).get("missing_tokens") or [])
        reasons = []
        if failed:
            reasons.append("探针未通过：" + ", ".join(str(x) for x in failed))
        if missing:
            reasons.append("令牌缺失：" + ", ".join(str(x) for x in missing))
        raise PreflightError(
            "真服务预检未通过，拒绝启动：" + ("；".join(reasons) or "未知原因"))
    return report


def format_report(report: dict) -> str:
    """把结构化预检报告渲染成人类可读文本（脱敏，不含令牌值）。"""
    probes = list(report.get("probes") or [])
    passed = sum(1 for item in probes if item.get("ok"))
    head = "通过" if report.get("ok") else "未通过"
    degraded = [item.get("name", "?") for item in probes
                if item.get("ok") and item.get("degraded")]
    suffix = ""
    if degraded:
        suffix = f"，降级 {len(degraded)}：{', '.join(degraded)}"
    lines = [f"灯台 preflight：{head}（{passed}/{len(probes)}{suffix}）"]
    for item in probes:
        mark = "DEG " if item.get("degraded") else (
            "OK  " if item.get("ok") else "FAIL")
        line = (f"  [{mark}] {item.get('name', '?'):<12} "
                f"{item.get('target', '')}  {item.get('detail', '')}")
        token = item.get("token")
        if token == TOKEN_PRESENT:
            line += "  token=已配置"
        elif token == TOKEN_MISSING:
            line += f"  token=缺失({item.get('token_env', '')})"
        if item.get("degraded"):
            line += f"  degraded fallback={item.get('fallback')}"
        if item.get("error") and not item.get("ok"):
            line += f"  错误：{item['error']}"
        lines.append(line)
    if report.get("missing_tokens"):
        lines.append("  缺失令牌环境变量：" + ", ".join(report["missing_tokens"]))
    return "\n".join(lines)
