# -*- coding: utf-8 -*-
"""灯台 Beacon · Web 控制台（V11 · T-1081）。

- 登录态：本地 token（env / Credential Manager）或系统用户，session 落 Cookie；
- 身份页 ``/identity``：显示「我是谁、我能做什么」——org/team/position/role
  来自 ``config/org.yaml``，允许动作来自 ``permissions.allowed_actions``
  （与 ``permissions.matrix`` / ``can`` 同源）；
- 所有受保护资源访问前调用 ``permissions.can(actor, action, resource)``
  （本模块 ``authorize`` 直接引用 ``permissions.console_decision``，与 CLI
  同一函数对象，决策 diff 为空）；未登录访问受保护资源返回 401 并 100% 落审计；
- 只做身份与权限展示，不做「全员自造」页面（V13 范畴）。

仅依赖标准库（http.server / html / urllib），显式 UTF-8。
"""
from __future__ import annotations

import html
import json
import mimetypes
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import console_auth as auth_mod
from . import org as org_mod
from . import permissions as perm_mod

# 与 CLI 同源：直接引用 permissions 的同一函数对象（diff 为空）
authorize = perm_mod.console_decision

DEFAULT_LOG_FILE = auth_mod.DEFAULT_LOG_FILE
SESSION_COOKIE = auth_mod.SESSION_COOKIE

# 前端静态资源目录：beacon/webui/（与 webui.py 同级，不含 __init__.py）
STATIC_DIR = Path(__file__).resolve().parent / "webui"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}

_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>灯台控制台 · 登录</title></head>
<body>
<h1>灯台控制台登录</h1>
<p>{message}</p>
<form method="post" action="/login">
  <label>本地 Token：<input type="password" name="token" autocomplete="off"></label>
  <button type="submit">Token 登录</button>
</form>
<form method="post" action="/login">
  <label>系统用户：<input type="text" name="username"></label>
  <button type="submit">系统用户登录</button>
</form>
</body></html>"""


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""))


def render_login_html(message: str = "") -> str:
    return _LOGIN_HTML.format(message=_esc(message))


def render_identity_html(view: dict, decision: dict | None = None) -> str:
    """身份页：显示我是谁（org/team/position/role）与我能做什么（动作清单）。"""
    rows = [
        ("actor（是谁）", view.get("actor", "")),
        ("org（组织）", f"{view.get('org', '')} / {view.get('org_name', '')}"),
        ("team（团队）", view.get("team", "")),
        ("position（岗位）",
         f"{view.get('position', '')} / {view.get('position_name', '')}"),
        ("role（角色）", view.get("role", "")),
    ]
    row_html = "".join(
        f"<tr><th>{_esc(k)}</th><td data-field=\"{_esc(k.split('（')[0])}\">"
        f"{_esc(v)}</td></tr>" for k, v in rows)
    actions = "".join(
        f"<li data-action=\"{_esc(a)}\">{_esc(a)}</li>"
        for a in view.get("allowed_actions", []))
    return (
        "<!doctype html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<title>灯台控制台 · 我是谁</title></head>\n<body>\n"
        "<h1>我是谁、我能做什么</h1>\n"
        f"<table id=\"identity\">{row_html}</table>\n"
        f"<h2>允许的动作</h2>\n<ul id=\"allowed-actions\">{actions}</ul>\n"
        "<form method=\"post\" action=\"/logout\">"
        "<button type=\"submit\">退出登录</button></form>\n"
        "</body></html>"
    )


def _form_or_json(body_text: str, content_type: str) -> dict:
    """解析 POST 表单或 JSON 请求体（返回扁平 dict，值为字符串）。"""
    text = str(body_text or "")
    if not text:
        return {}
    if "json" in str(content_type or "").lower() or text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return {}
        return {str(k): str(v) for k, v in data.items()} \
            if isinstance(data, dict) else {}
    parsed = urllib.parse.parse_qs(text, keep_blank_values=True)
    return {k: (v[-1] if v else "") for k, v in parsed.items()}


class ConsoleApp:
    """可测试的控制台应用（handle 返回 (status, headers, body)）。"""

    def __init__(self, *, org_model: dict | None = None,
                 org_model_path=None, sessions=None,
                 log_file: str = DEFAULT_LOG_FILE,
                 env: dict | None = None, environ: dict | None = None,
                 backends=None, root=None, hive_dir=None,
                 static_dir=None, dispatch_runner=None):
        self.org_model = org_model
        self.org_model_path = org_model_path
        self.sessions = sessions if sessions is not None \
            else auth_mod.SessionStore()
        self.log_file = log_file
        self.env = env
        self.environ = environ
        self.backends = backends
        # 控制台数据根目录（goals/drafts/reports/knowledge 所在仓根）
        self.root = Path(root) if root is not None \
            else Path(__file__).resolve().parent.parent
        self.hive_dir = Path(hive_dir) if hive_dir is not None else None
        self.static_dir = Path(static_dir) if static_dir is not None \
            else STATIC_DIR
        # 派活发布的可注入 runner（测试用；None 时用 dispatcher 默认实现）
        self.dispatch_runner = dispatch_runner

    def model(self) -> dict:
        if isinstance(self.org_model, dict):
            return self.org_model
        if self.org_model_path is not None:
            return org_mod.load_org_config(path=self.org_model_path,
                                           force=True)
        return org_mod.load_org_config()

    # -- 权限判定（单一决策点：permissions.can）---------------------------

    def decide(self, actor, action, resource):
        """所有受保护资源访问统一走本函数 → permissions.can（与 CLI 同源）。"""
        return authorize(actor, action, resource, log_file=self.log_file,
                         model=self.model())

    def require_access(self, actor, action, resource):
        """返回 (status, decision)：未登录 401；越权 403；允许 200。"""
        if not actor:
            event = auth_mod._audit(
                self.log_file, "console.unauthorized", action=str(action),
                resource=resource, reason="unauthenticated")
            return 401, {
                "allow": False, "decision": "deny",
                "reason": "unauthenticated", "actor": None,
                "role": "", "position": "", "org": "", "team": "",
                "action": str(action), "resource": resource,
                "audit_event": event,
            }
        decision = self.decide(actor, action, resource)
        if not decision.get("allow"):
            auth_mod._audit(
                self.log_file, "console.denied", action=str(action),
                actor=decision.get("actor"), resource=resource,
                reason=decision.get("reason", ""))
            return 403, decision
        return 200, decision

    # -- HTTP -------------------------------------------------------------

    def resolve_static(self, rel_path: str):
        """把 /static/<rel> 解析为真实文件；路径穿越/绝对路径/非文件一律 None。

        防穿越三重保险：URL 解码后拒绝 ``..`` 段与空段、拒绝绝对路径、
        解析后必须仍位于静态目录内（``Path.resolve`` 后再 ``relative_to``）。
        """
        raw = urllib.parse.unquote(str(rel_path or ""))
        if not raw or "\x00" in raw or raw.startswith(("/", "\\")):
            return None
        normalized = raw.replace("\\", "/")
        parts = [p for p in normalized.split("/") if p != ""]
        if not parts or any(p in (".", "..") for p in parts):
            return None
        base = self.static_dir.resolve()
        candidate = (base / Path(*parts)).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def serve_static(self, rel_path: str):
        path = self.resolve_static(rel_path)
        if path is None:
            return self._html(404, "<!doctype html><meta charset=\"utf-8\">"
                                   "<h1>404</h1>")
        ctype = CONTENT_TYPES.get(path.suffix.lower()) \
            or mimetypes.guess_type(path.name)[0] \
            or "application/octet-stream"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return self._html(404, "<!doctype html><meta charset=\"utf-8\">"
                                   "<h1>404</h1>")
        return self._html(200, text, content_type=ctype)

    def _actor(self, headers: dict) -> dict | None:
        return auth_mod.current_actor(headers=headers,
                                      sessions=self.sessions)

    @staticmethod
    def _json(status: int, payload: dict, headers: dict | None = None):
        out_headers = {"Content-Type": "application/json; charset=utf-8"}
        if headers:
            out_headers.update(headers)
        return status, out_headers, json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _html(status: int, text: str, headers: dict | None = None,
              content_type: str = "text/html; charset=utf-8"):
        out_headers = {"Content-Type": content_type}
        if headers:
            out_headers.update(headers)
        return status, out_headers, text

    def handle(self, method: str, path: str, headers: dict | None = None,
               body=b""):
        method = str(method or "GET").upper()
        parsed = urllib.parse.urlsplit(str(path or "/"))
        route = parsed.path or "/"
        query = {k: v[-1] for k, v in
                 urllib.parse.parse_qs(parsed.query,
                                       keep_blank_values=False).items()}
        hdrs = {str(k).lower(): v for k, v in (headers or {}).items()}
        if isinstance(body, bytes):
            body_text = body.decode("utf-8", errors="replace")
        else:
            body_text = str(body or "")

        if route == "/":
            actor = self._actor(hdrs)
            if actor:
                return self._html(200, (
                    "<!doctype html><meta charset=\"utf-8\">"
                    "<h1>灯台控制台</h1>"
                    "<p><a href=\"/console\">进入控制台</a></p>"
                    "<p><a href=\"/identity\">进入身份页</a></p>"))
            return self._html(200, (
                "<!doctype html><meta charset=\"utf-8\">"
                "<h1>灯台控制台</h1><p><a href=\"/login\">登录</a></p>"))

        if route == "/login":
            if method == "GET":
                return self._html(200, render_login_html())
            data = _form_or_json(body_text,
                                 hdrs.get("content-type", ""))
            token = str(data.get("token") or "").strip()
            username = str(data.get("username") or "").strip()
            if token:
                actor = auth_mod.authenticate_token(
                    token, env=self.env, environ=self.environ,
                    backends=self.backends, org_model=self.model(),
                    log_file=self.log_file)
            else:
                actor = auth_mod.system_user_login(
                    username or None, org_model=self.model(),
                    log_file=self.log_file)
            if actor is None:
                return self._html(
                    401, render_login_html("认证失败：token 或系统用户无效"))
            sid = self.sessions.create(actor)
            cookie = (f"{SESSION_COOKIE}={sid}; Path=/; HttpOnly; "
                      "SameSite=Lax")
            return self._html(
                303, "", headers={"Location": "/identity",
                                  "Set-Cookie": cookie})

        if route == "/logout":
            sid = auth_mod.parse_cookies(hdrs.get("cookie")).get(
                SESSION_COOKIE)
            self.sessions.destroy(sid)
            return self._html(
                303, "", headers={
                    "Location": "/login",
                    "Set-Cookie": (f"{SESSION_COOKIE}=; Path=/; Max-Age=0; "
                                   "HttpOnly; SameSite=Lax")})

        if route in ("/identity", "/api/identity"):
            actor = self._actor(hdrs)
            resource = {"kind": "identity"}
            if actor:
                resource.update({"org": actor.get("org", ""),
                                 "team": actor.get("team", "")})
            status, decision = self.require_access(actor, "read", resource)
            if route == "/api/identity":
                if status != 200:
                    return self._json(status, decision)
                view = auth_mod.identity_view(actor, self.model())
                return self._json(200, {"identity": view,
                                        "decision": decision})
            if status != 200:
                return self._html(status, (
                    f"<!doctype html><meta charset=\"utf-8\">"
                    f"<h1>{status}</h1><p>{_esc(decision.get('reason'))}</p>"
                    "<p><a href=\"/login\">登录</a></p>"))
            view = auth_mod.identity_view(actor, self.model())
            return self._html(200, render_identity_html(view, decision))

        if route == "/protected":
            actor = self._actor(hdrs)
            action = str(query.get("action") or "read")
            resource = {k: v for k, v in query.items() if k != "action"}
            status, decision = self.require_access(actor, action, resource)
            return self._json(status, decision)

        # 控制台 JSON API / SSE：统一交给 webui_api 分发（身份接口已在上方处理）
        if route.startswith("/api/"):
            actor = self._actor(hdrs)
            data = _form_or_json(body_text, hdrs.get("content-type", ""))
            from . import webui_api
            result = webui_api.build_api(self, method, route, query, data,
                                         actor)
            if result is not None:
                return result

        # 控制台外壳：未登录 302 到 /login；登录后按 read 权限放行
        if route in ("/console", "/console/"):
            actor = self._actor(hdrs)
            if not actor:
                return self._html(302, "", headers={"Location": "/login"})
            resource = {"kind": "console"}
            resource.update({"org": actor.get("org", ""),
                             "team": actor.get("team", "")})
            status, decision = self.require_access(actor, "read", resource)
            if status != 200:
                return self._html(403, (
                    "<!doctype html><meta charset=\"utf-8\">"
                    "<h1>403</h1><p>无权访问控制台</p>"
                    "<p><a href=\"/login\">登录</a></p>"))
            return self.serve_static("index.html")

        # 静态资源：仅 GET，且只从 beacon/webui/ 读取（防穿越）
        if route == "/static" or route.startswith("/static/"):
            if method not in ("GET", "HEAD"):
                return self._html(405, "<!doctype html><meta charset=\"utf-8\">"
                                       "<h1>405</h1>")
            rel = route[len("/static"):].lstrip("/")
            return self.serve_static(rel)

        return self._html(404, "<!doctype html><meta charset=\"utf-8\">"
                               "<h1>404</h1>")


class _Handler(BaseHTTPRequestHandler):
    app: ConsoleApp = None  # type: ignore[assignment]

    def _serve(self, method: str):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        status, headers, text = self.app.handle(
            method, self.path, headers=dict(self.headers.items()), body=body)
        payload = text.encode("utf-8")
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(payload)

    def do_GET(self):  # noqa: N802
        self._serve("GET")

    def do_POST(self):  # noqa: N802
        self._serve("POST")

    def log_message(self, fmt, *args):  # noqa: A003 - 保持静默
        return


def run_server(app: ConsoleApp | None = None, host: str = "127.0.0.1",
               port: int = 8080) -> HTTPServer:
    """启动控制台 HTTP 服务（stdlib http.server）。"""
    application = app if app is not None else ConsoleApp()

    class _BoundHandler(_Handler):
        pass

    _BoundHandler.app = application
    server = HTTPServer((host, int(port)), _BoundHandler)
    server.serve_forever()
    return server


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="beacon.webui",
                                     description="灯台 Beacon · Web 控制台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    run_server(ConsoleApp(), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())