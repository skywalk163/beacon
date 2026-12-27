#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · 外部试测只读自检（T-1335）。

用途
----
在真人外部试测开始前，检查本机控制台是否可用、关键公开入口是否存在，并生成一份
「试测台账 JSON 模板」（空白，待真人填写）。

约束（硬边界）
--------------
- **只读**：仅发 HTTP GET；不登录、不提交表单、不调用写接口；
- **不打印凭据**：脚本不接受也不读取 token/密码参数，输出里不含 Cookie/认证头；
- **不写配置**：除显式传入 ``--ledger-out`` 写出空白台账模板外，不写任何文件；
- **不伪造反馈**：台账模板 status 固定为 ``pending_human_trial``，不包含任何已试测结论。

用法
----
    python scripts/external_trial_check.py --base-url http://127.0.0.1:8080 --json
    python scripts/external_trial_check.py --ledger-out D:\\tmp\\external-trial-ledger.json

退出码：0 全部检查通过；1 有检查失败（含不可达/超时/503）；2 参数或写台账错误。
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_BASE_URL = "http://127.0.0.1:8080"

# 试测步骤（与 docs/external-trial/试测手册.md 第三节一一对应）
TRIAL_STEPS = (
    ("entry", "入场确认"),
    ("login", "登录"),
    ("overview", "总览驾驶舱"),
    ("goal", "建目标"),
    ("decompose_dispatch", "看分解/派活"),
    ("approve", "审批"),
    ("night_shadow", "夜跑/影子期"),
    ("compliance", "合规驾驶舱"),
    ("apps", "我的应用"),
    ("feedback", "退出与反馈"),
)

_SCHEMA = "beacon.external_trial.v1"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def ledger_template(base_url: str = DEFAULT_BASE_URL,
                    now: str | None = None) -> dict:
    """返回空白试测台账模板（只含字段，不含任何试测结论）。"""
    return {
        "schema": _SCHEMA,
        "status": "pending_human_trial",
        "note": ("空白模板：由 scripts/external_trial_check.py 生成；"
                 "试测结果必须由真人填写，agent 不代填。"),
        "generated_at": now or _now_iso(),
        "trial_id": "",
        "tester": {
            "alias": "",
            "role": "",
            "contact_optional": "",
            "team_size": "",
        },
        "started_at": "",
        "finished_at": "",
        "duration_minutes": None,
        "environment": {
            "base_url": base_url,
            "os": "",
            "browser": "",
            "isolated_data_root": None,
        },
        "steps": [
            {
                "id": sid,
                "name": name,
                "done": None,
                "minutes": None,
                "stuck": None,
                "stuck_quote": "",
                "notes": "",
            }
            for sid, name in TRIAL_STEPS
        ],
        "scores": {
            "usability_1_5": None,
            "overview_clarity_1_5": None,
            "pipeline_clarity_1_5": None,
            "compliance_trust_1_5": None,
            "apps_willingness_1_5": None,
            "overall_satisfaction_1_5": None,
        },
        "security_concerns": [],
        "security_concerns_other": "",
        "wanted_features": [],
        "willing_retry": None,
        "willing_recommend_0_10": None,
        "overall_notes": "",
        "guide": {
            "interventions": "",
            "stop_condition_hit": None,
            "stop_reason": "",
            "cleanup_confirmed": None,
        },
        "conclusion": "",
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不自动跟随重定向，便于检查未登录访问 /console 的 302/303。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def _get(url: str, timeout: float) -> dict:
    """单次只读 GET；返回 {status, location, body, error}，不抛异常。"""
    req = urllib.request.Request(url, method="GET",
                                 headers={"Accept": "text/html,application/json"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(65536)
            return {
                "status": int(resp.status),
                "location": str(resp.headers.get("Location") or ""),
                "body": raw.decode("utf-8", errors="replace"),
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(65536)
        except Exception:  # pragma: no cover - 防御
            raw = b""
        return {
            "status": int(exc.code),
            "location": str(exc.headers.get("Location") or "") if exc.headers else "",
            "body": raw.decode("utf-8", errors="replace"),
            "error": "",
        }
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        return {"status": 0, "location": "", "body": "",
                "error": "连接失败：%s" % (reason,)}
    except (socket.timeout, TimeoutError):
        return {"status": 0, "location": "", "body": "",
                "error": "请求超时（%ss）" % timeout}
    except OSError as exc:
        return {"status": 0, "location": "", "body": "",
                "error": "网络错误：%s" % (exc,)}


def _human_reason(status: int, keyword: str = "") -> str:
    if status == 0:
        return "控制台不可达（连接被拒绝或超时）"
    if status == 503:
        return "服务未就绪（HTTP 503）"
    if status == 401:
        return "未授权（HTTP 401）"
    if status == 403:
        return "无权限（HTTP 403）"
    if status == 404:
        return "页面不存在（HTTP 404）"
    if status >= 500:
        return "服务异常（HTTP %d）" % status
    return "%s（HTTP %d）" % (keyword or "状态不符合预期", status)


def _normalize_base(base_url: str) -> str:
    base = str(base_url or "").strip()
    if not base:
        base = DEFAULT_BASE_URL
    if "://" not in base:
        base = "http://" + base
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("--base-url 不是合法的 http(s) 地址：%r" % base_url)
    return base.rstrip("/")


def check_console(base_url: str = DEFAULT_BASE_URL, timeout: float = 5.0) -> dict:
    """对控制台做只读健康检查；返回结构化结果（不写任何文件）。"""
    base = _normalize_base(base_url)
    checks: list[dict] = []

    def add(name: str, path: str, ok: bool, detail: str, status: int = 0):
        checks.append({"name": name, "path": path, "ok": bool(ok),
                       "status": int(status), "detail": detail})

    # 1) 入口可达
    root = _get(base + "/", timeout)
    if root["status"] == 0:
        add("reachable", "/", False,
            _human_reason(0) + "：%s（请确认已在值守机启动 python -m beacon.webui "
            "--host 127.0.0.1 --port 8080）" % root["error"], 0)
    else:
        ok = root["status"] == 200 and bool(root["body"])
        add("reachable", "/", ok,
            "控制台入口可访问" if ok else _human_reason(root["status"], "入口不可用"),
            root["status"])

    # 2) 登录页存在
    login = _get(base + "/login", timeout)
    ok2 = (login["status"] == 200
           and ("<form" in login["body"].lower() or "登录" in login["body"]))
    detail2 = ("登录页可访问" if ok2 else
               _human_reason(login["status"], "登录页缺失或不是登录表单"))
    add("login_page", "/login", ok2, detail2, login["status"])

    # 3) 控制台静态壳存在（index.html 是九视图入口）
    shell = _get(base + "/static/index.html", timeout)
    ok3 = (shell["status"] == 200
           and ("灯台控制台" in shell["body"] or "console-nav" in shell["body"]))
    detail3 = ("控制台静态壳可访问" if ok3 else
               _human_reason(shell["status"], "控制台静态壳缺失"))
    add("console_shell", "/static/index.html", ok3, detail3, shell["status"])

    # 4) 未登录访问 API 必须被拒（401/403），证明鉴权生效且服务正常
    api = _get(base + "/api/overview", timeout)
    ok4 = api["status"] in (401, 403)
    detail4 = ("未登录访问 /api/overview 被拒（鉴权生效）" if ok4 else
               _human_reason(api["status"], "未登录访问 /api/overview 未被拒绝"))
    add("auth_gate_api", "/api/overview", ok4, detail4, api["status"])

    # 5) 未登录访问 /console 应 302/303 跳 /login（或已登录时 200）
    console = _get(base + "/console", timeout)
    ok5 = (console["status"] in (200, 302, 303)
           and (console["status"] == 200 or "/login" in console["location"]))
    detail5 = ("未登录访问 /console 跳转登录页" if ok5 else
               _human_reason(console["status"], "未登录访问 /console 未跳转 /login"))
    add("auth_gate_console", "/console", ok5, detail5, console["status"])

    reasons = [("%s %s：%s" % (c["name"], c["path"], c["detail"]))
               for c in checks if not c["ok"]]
    all_ok = all(c["ok"] for c in checks)
    return {
        "ok": all_ok,
        "read_only": True,
        "base_url": base,
        "checked_at": _now_iso(),
        "checks": checks,
        "reasons": reasons,
        "status": "reachable" if all_ok else "blocked",
        "next_step": ("可以邀请真人试测：按 docs/external-trial/试测手册.md 执行"
                      if all_ok else
                      "先修复上述问题并重新运行本自检，通过后再邀请真人试测"),
    }


def _write_ledger(path: Path, template: dict) -> None:
    """写空白台账模板；已存在非空文件时拒绝覆盖，避免覆盖真人反馈。"""
    if path.exists() and path.stat().st_size > 0:
        raise FileExistsError(
            "台账目标已存在且非空，拒绝覆盖（避免覆盖真人反馈）：%s" % path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(template, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def _print_text(result: dict) -> None:
    print("灯台 Beacon · 外部试测只读自检")
    print("  控制台：%s" % result["base_url"])
    print("  结论：%s" % ("通过（ok=true）" if result["ok"] else "未通过（ok=false）"))
    for item in result["checks"]:
        print("  [%s] %-18s %s" % ("OK" if item["ok"] else "FAIL",
                                   item["name"], item["detail"]))
    if result["reasons"]:
        print("  原因：")
        for reason in result["reasons"]:
            print("    - %s" % reason)
    print("  下一步：%s" % result["next_step"])
    print("  说明：只读检查，未登录、未打印凭据、未写配置。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="灯台 Beacon · 外部试测只读自检（T-1335）")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL,
                        help="控制台地址（默认 %s）" % DEFAULT_BASE_URL)
    parser.add_argument("--timeout", type=float, default=5.0,
                        help="单次请求超时秒数（默认 5）")
    parser.add_argument("--json", action="store_true",
                        help="输出结构化 JSON")
    parser.add_argument("--ledger-out", default="",
                        help="写出空白试测台账 JSON 模板到该路径（默认不写文件）")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        print("--timeout 必须大于 0", file=sys.stderr)
        return 2
    try:
        base = _normalize_base(args.base_url)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    result = check_console(base, timeout=args.timeout)
    template = ledger_template(base)
    result["ledger_template"] = template

    if args.ledger_out:
        out_path = Path(args.ledger_out).expanduser()
        try:
            _write_ledger(out_path, template)
        except (FileExistsError, OSError) as exc:
            print("写台账模板失败：%s" % exc, file=sys.stderr)
            return 2
        result["ledger_out"] = str(out_path)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_text(result)
        if result.get("ledger_out"):
            print("  台账模板已写出：%s（status=pending_human_trial）"
                  % result["ledger_out"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())