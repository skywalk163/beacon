# -*- coding: utf-8 -*-
"""灯台 Beacon · 控制台本地身份认证（V11 · T-1081）。

职责：
- 本地 token 认证：token 映射来自进程 env（``BEACON_CONSOLE_TOKENS`` JSON
  ``{"actor": "token"}`` 或 ``actor=token,...``；或 ``BEACON_CONSOLE_TOKEN`` +
  ``BEACON_CONSOLE_ACTOR``），以及 Credential Manager / 用户级 env（复用
  ``credential.py`` 的后端链 ``lookup("console_token")``）；认证后的凭据访问
  继续走 ``credential.py`` 的 actor 收窄；
- 系统用户认证：OS 用户名匹配 ``config/org.yaml`` 的 members.id（未登记不授权）；
- session → actor 映射：内存会话存储（可注入），``current_actor()`` 从
  session id / Cookie 头解析当前登录 actor；
- 身份视图：``identity_view(actor)`` 返回 actor 的 ``org/team/position/role``
  （来自 ``config/org.yaml``）与角色允许动作清单（``permissions.allowed_actions``）。

安全约定：token 只做常量时间比较，任何审计/错误/输出都不落 token 明文。
"""
from __future__ import annotations

import getpass
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

from . import credential as cred_mod
from . import log as log_mod
from . import org as org_mod
from . import permissions as perm_mod

SESSION_COOKIE = "beacon_session"
DEFAULT_LOG_FILE = "beacon.log"

ENV_TOKENS = "BEACON_CONSOLE_TOKENS"
ENV_TOKEN = "BEACON_CONSOLE_TOKEN"
ENV_ACTOR = "BEACON_CONSOLE_ACTOR"

DEFAULT_SESSION_TTL = 8 * 3600


class ConsoleAuthError(ValueError):
    """控制台认证错误基类。"""


class Unauthorized(ConsoleAuthError):
    """未登录 / 凭据无效（消息不含 token）。"""


def _audit(log_file: str | Path, event: str, **fields) -> dict | None:
    # 参数名用 event；调用方字段 action（请求动作）改名 requested_action，
    # 避免与 log.audit() 的位置参数 action 重名。
    fields = dict(fields)
    if "action" in fields:
        fields["requested_action"] = fields.pop("action")
    safe = perm_mod._scrub(fields)
    try:
        return log_mod.audit(log_file, event, **safe)
    except OSError:
        return None


def default_system_user() -> str:
    try:
        return str(getpass.getuser() or "")
    except Exception:  # noqa: BLE001 - 取系统用户名失败按空处理
        return str(os.environ.get("USER") or os.environ.get("USERNAME") or "")


def _parse_tokens(raw) -> dict[str, str]:
    """解析 actor→token 映射：JSON dict 或 ``actor=token,actor2=token2``。"""
    if isinstance(raw, dict):
        return {str(k).strip(): str(v).strip()
                for k, v in raw.items() if str(k).strip() and str(v).strip()}
    text = str(raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return {}
        return _parse_tokens(data) if isinstance(data, dict) else {}
    out: dict[str, str] = {}
    for part in text.replace(";", ",").split(","):
        if "=" not in part:
            continue
        actor, token = part.split("=", 1)
        actor, token = actor.strip(), token.strip()
        if actor and token:
            out[actor] = token
    return out


def load_local_tokens(env: dict | None = None, environ: dict | None = None,
                      backends=None) -> dict[str, str]:
    """加载本地 token 映射（actor → token），不打印/不落盘 token。

    优先级：BEACON_CONSOLE_TOKENS > BEACON_CONSOLE_TOKEN(+ACTOR) >
    Credential Manager / 用户级 env（reuse credential.lookup("console_token")）。
    """
    environment = env if env is not None else (
        environ if environ is not None else os.environ)
    tokens = _parse_tokens(environment.get(ENV_TOKENS))
    if tokens:
        return tokens
    single = str(environment.get(ENV_TOKEN) or "").strip()
    if single:
        actor = str(environment.get(ENV_ACTOR) or "").strip() \
            or default_system_user()
        return {actor: single}
    found = cred_mod.lookup("console_token", backends=backends,
                            environ=dict(environment))
    if found is not None and found.value:
        actor = str(environment.get(ENV_ACTOR) or "").strip() \
            or default_system_user()
        return {actor: found.value}
    return {}


def find_member(actor_id: str, model: dict | None = None) -> dict | None:
    """按成员 id / name 查找 org.yaml members（大小写不敏感）；未登记返回 None。"""
    m = model if isinstance(model, dict) else org_mod.load_org_config()
    target = str(actor_id or "").strip().lower()
    if not target:
        return None
    for member in m.get("members") or []:
        if not isinstance(member, dict):
            continue
        ids = {str(member.get("id") or "").strip().lower(),
               str(member.get("name") or "").strip().lower()}
        if target in ids and target:
            return dict(member)
    return None


def resolve_actor(actor_id: str, org_model: dict | None = None) -> dict | None:
    """把已认证的 actor id 解析为归一化身份（需在 org.yaml members 已登记）。"""
    model = org_model if isinstance(org_model, dict) \
        else org_mod.load_org_config()
    member = find_member(actor_id, model)
    if member is None:
        return None
    return perm_mod._norm_actor(member, model)


def authenticate_token(token: str, *, tokens: dict | None = None,
                       env: dict | None = None, environ: dict | None = None,
                       backends=None, org_model: dict | None = None,
                       log_file: str | Path = DEFAULT_LOG_FILE,
                       audit: bool = True) -> dict | None:
    """本地 token 认证：成功返回归一化 actor，失败返回 None（写审计，不含 token）。"""
    presented = str(token or "")
    mapping = tokens if isinstance(tokens, dict) else load_local_tokens(
        env=env, environ=environ, backends=backends)
    matched_actor = ""
    if presented:
        for actor_id, expected in mapping.items():
            if hmac.compare_digest(presented, str(expected or "")):
                matched_actor = str(actor_id)
    if not matched_actor:
        if audit:
            _audit(log_file, "console.auth_failed", method="token",
                   reason="invalid_token" if presented else "missing_token",
                   token_length=len(presented))
        return None
    actor = resolve_actor(matched_actor, org_model)
    if actor is None:
        if audit:
            _audit(log_file, "console.auth_failed", method="token",
                   reason="unknown_actor", actor_id=matched_actor)
        return None
    if audit:
        _audit(log_file, "console.login", method="token",
               actor=actor)
    return actor


def system_user_login(username: str | None = None, *,
                      org_model: dict | None = None,
                      log_file: str | Path = DEFAULT_LOG_FILE,
                      audit: bool = True) -> dict | None:
    """系统用户认证：OS 用户名必须匹配 org.yaml 已登记成员（未登记不授权）。"""
    user = str(username or default_system_user()).strip()
    actor = resolve_actor(user, org_model) if user else None
    if actor is None:
        if audit:
            _audit(log_file, "console.auth_failed", method="system_user",
                   reason="unknown_system_user", system_user=user)
        return None
    if audit:
        _audit(log_file, "console.login", method="system_user", actor=actor)
    return actor


class SessionStore:
    """内存 session → actor 映射（带 TTL；线程安全）。"""

    def __init__(self, ttl_seconds: int = DEFAULT_SESSION_TTL):
        self.ttl_seconds = int(ttl_seconds)
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()

    def create(self, actor: dict) -> str:
        sid = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            self._sessions[sid] = {
                "actor": dict(actor or {}),
                "created": now,
                "expires": now + self.ttl_seconds,
            }
        return sid

    def get(self, sid: str | None) -> dict | None:
        if not sid:
            return None
        now = time.time()
        with self._lock:
            record = self._sessions.get(str(sid))
            if not record:
                return None
            if record.get("expires", 0) < now:
                self._sessions.pop(str(sid), None)
                return None
            return dict(record.get("actor") or {})

    def destroy(self, sid: str | None) -> bool:
        if not sid:
            return False
        with self._lock:
            return self._sessions.pop(str(sid), None) is not None

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)


_DEFAULT_SESSIONS = SessionStore()


def create_session(actor: dict, sessions: SessionStore | None = None) -> str:
    return (sessions if sessions is not None else _DEFAULT_SESSIONS).create(actor)


def get_session(sid: str | None,
                sessions: SessionStore | None = None) -> dict | None:
    return (sessions if sessions is not None else _DEFAULT_SESSIONS).get(sid)


def destroy_session(sid: str | None,
                    sessions: SessionStore | None = None) -> bool:
    return (sessions if sessions is not None else _DEFAULT_SESSIONS).destroy(sid)


def parse_cookies(cookie_header: str | None) -> dict[str, str]:
    """极简 Cookie 头解析：``a=1; beacon_session=xxx``。"""
    out: dict[str, str] = {}
    for part in str(cookie_header or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip().strip('"')
    return out


def current_actor(session_id: str | None = None, *,
                  sessions: SessionStore | None = None,
                  headers: dict | None = None,
                  cookie_name: str = SESSION_COOKIE) -> dict | None:
    """从 session id 或 Cookie 头解析当前登录 actor；未登录返回 None。"""
    sid = session_id
    if not sid and isinstance(headers, dict):
        lowered = {str(k).lower(): v for k, v in headers.items()}
        sid = parse_cookies(lowered.get("cookie")).get(cookie_name)
    return get_session(sid, sessions=sessions)


def identity_view(actor: dict, org_model: dict | None = None) -> dict:
    """控制台身份视图：org/team/position/role 与 config/org.yaml 一致 + 可做动作。"""
    model = org_model if isinstance(org_model, dict) \
        else org_mod.load_org_config()
    norm = perm_mod._norm_actor(actor, model)
    orgs = model.get("orgs") or {}
    positions = model.get("positions") or {}
    org_info = orgs.get(norm["org"]) if isinstance(orgs, dict) else None
    pos_info = positions.get(norm["position"]) \
        if isinstance(positions, dict) else None
    allowed = perm_mod.allowed_actions(norm, model)
    return {
        "actor": norm["id"],
        "org": norm["org"],
        "org_name": str((org_info or {}).get("name") or norm["org"]),
        "team": norm["team"],
        "position": norm["position"],
        "position_name": str((pos_info or {}).get("name")
                             or norm["position"]),
        "role": norm["role"],
        "allowed_actions": list(allowed),
        "actions": list(allowed),
    }