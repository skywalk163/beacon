# -*- coding: utf-8 -*-
"""灯台 Beacon · 真服务连通性预检（只读，不写任何业务状态）。

五类探针（顺序固定，结构化报告）：
1. hive        本地 CLI `hive.py status --json`
2. lightmem    GET  {lightmem_url}/health
3. lightharness GET {harness_url}/health
4. hiveteam    GET  {hiveteam_url}/api/status
5. gitea       GET  {gitea_url}/api/v1/version

令牌只从环境变量读取（BEACON_LIGHTMEM_TOKEN / BEACON_HARNESS_TOKEN），
报告只记录 present / missing，绝不包含令牌值；令牌缺失或服务不可达都会
明确报错并让报告 ok=False，夜跑据此拒绝带病启动。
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

DEFAULT_LIGHTMEM_URL = "http://192.168.0.88:18443"
DEFAULT_HARNESS_URL = "http://127.0.0.1:60270"
DEFAULT_HIVETEAM_URL = "http://192.168.0.88:8787"
DEFAULT_GITEA_URL = "http://192.168.1.5:3000"

LIGHTMEM_TOKEN_ENV = "BEACON_LIGHTMEM_TOKEN"
HARNESS_TOKEN_ENV = "BEACON_HARNESS_TOKEN"

PROBE_NAMES = ("hive", "lightmem", "lightharness", "hiveteam", "gitea")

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
    """逐个探针检查五类真服务，返回结构化可达性报告。

    只读：不发任何写请求、不改任务卡、不写记忆、不建会话。
    """
    hive_runner = hive_runner or _default_hive_runner
    http_get = http_get or _default_http_get
    config = dict(config or {})
    env = env if env is not None else os.environ
    root_path = Path(root) if root else Path(__file__).resolve().parent.parent
    selected = list(probes) if probes else list(PROBE_NAMES)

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
        else:
            results.append({
                "name": str(name), "ok": False, "reachable": False,
                "target": "", "status": None, "token": TOKEN_NOT_REQUIRED,
                "token_env": "", "error": f"unknown_probe: {name}",
                "detail": "未知探针", "duration_ms": 0,
            })

    failed = [item["name"] for item in results if not item["ok"]]
    missing_tokens = [item["token_env"] for item in results
                      if item.get("token") == TOKEN_MISSING
                      and item.get("token_env")]
    return {
        "ok": not failed,
        "checked_at": _now_iso(),
        "probes": results,
        "failed": failed,
        "missing_tokens": missing_tokens,
    }


def ensure_ready(report: dict | None) -> dict:
    """预检报告未通过时抛 PreflightError（夜跑启动前调用）。"""
    if not isinstance(report, dict) or not report.get("ok"):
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
    lines = [f"灯台 preflight：{head}（{passed}/{len(probes)}）"]
    for item in probes:
        mark = "OK  " if item.get("ok") else "FAIL"
        line = (f"  [{mark}] {item.get('name', '?'):<12} "
                f"{item.get('target', '')}  {item.get('detail', '')}")
        token = item.get("token")
        if token == TOKEN_PRESENT:
            line += "  token=已配置"
        elif token == TOKEN_MISSING:
            line += f"  token=缺失({item.get('token_env', '')})"
        if item.get("error") and not item.get("ok"):
            line += f"  错误：{item['error']}"
        lines.append(line)
    if report.get("missing_tokens"):
        lines.append("  缺失令牌环境变量：" + ", ".join(report["missing_tokens"]))
    return "\n".join(lines)