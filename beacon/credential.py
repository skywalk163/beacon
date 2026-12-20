# -*- coding: utf-8 -*-
"""灯台 Beacon · 值守凭据统一读取层（T-1018）。

为什么需要这一层：计划任务 `BeaconNightly` 拉起的是**全新进程**，拿不到人
手工 `Invoke-Expression (setup_env.ps1)` 注入的会话级环境变量。凭据必须从
「会话级」升级为「值守级」——存进操作系统凭据库，任何新进程都能按需读取。

解析优先级（高 → 低）：

1. **进程 env**：手工 / 临时排障用，覆盖一切；
2. **Windows Credential Manager**：DPAPI 加密，凭据名 `beacon/lightmem_token`、
   `beacon/harness_token`（推荐的值守级来源）；
3. **用户级环境变量**（User scope，`HKCU\\Environment`）：兼容旧装机方式，
   只读 User scope，**不读 Machine scope**（机器级变量对所有用户可见，不适合放令牌）。

对外契约：

- ``resolve(name) -> str``：取一个凭据，缺失抛 :class:`CredentialMissing`；
- ``require(names) -> dict``：批量取，任一缺失抛错（错误信息只报名字与来源，不含值）；
- ``mask_report(names=None) -> dict``：只报「是否就绪 / 来源 / 长度」，绝不返回值；
- ``load_into_environ(names=None)``：把解析到的值补进 ``os.environ``，供 preflight /
  harness_client 等既有代码直接使用（已存在的进程 env 不覆盖）。

命令行（供安装脚本与 runbook 调用）::

    python -m beacon.credential --status          # 人读：来源 + 长度（脱敏）
    python -m beacon.credential --status --json   # 机读
    python -m beacon.credential --require         # 缺失即退出码 1

安全约定：本模块任何输出路径都不打印凭据值；长度是唯一可披露的度量。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from . import log as log_mod
from . import org as org_mod
from . import paths as paths_mod
from . import permissions as perm_mod

# T-1080：凭据作用域配置（凭据名 -> 允许岗位/角色）
DEFAULT_SCOPE_FILE = "config/credential_scope.yaml"
BUILTIN_SCOPES: dict[str, dict[str, list[str]]] = {
    "lightmem_token": {
        "roles": ["operator", "reviewer", "finance"],
        "positions": ["lead", "reviewer", "finance"],
    },
    "harness_token": {
        "roles": ["operator"],
        "positions": ["lead"],
    },
}

# 规范化凭据名 → 环境变量名 / Credential Manager 目标名
DEFAULT_SPECS: dict[str, dict[str, str]] = {
    "lightmem_token": {
        "env": "BEACON_LIGHTMEM_TOKEN",
        "target": "beacon/lightmem_token",
        "label": "lightmem 写入令牌",
    },
    "harness_token": {
        "env": "BEACON_HARNESS_TOKEN",
        "target": "beacon/harness_token",
        "label": "lightharness 会话令牌",
    },
}
DEFAULT_NAMES = tuple(DEFAULT_SPECS)

SOURCE_ENV = "env"
SOURCE_CREDENTIAL_MANAGER = "credential_manager"
SOURCE_USER_ENV = "user_env"

# 状态报告里的来源中文名（CLI 人读用）
SOURCE_LABELS = {
    SOURCE_ENV: "进程环境变量",
    SOURCE_CREDENTIAL_MANAGER: "Windows 凭据管理器",
    SOURCE_USER_ENV: "用户级环境变量",
}


class CredentialError(RuntimeError):
    """凭据层错误基类。"""


class CredentialMissing(CredentialError):
    """凭据缺失：消息只含变量名与建议动作，绝不含值。"""

    def __init__(self, missing: list[str], hint: str = ""):
        self.missing = list(missing)
        base = "值守凭据缺失：" + ", ".join(self.missing)
        if hint:
            base += f"（{hint}）"
        super().__init__(base)


class CredentialBackendUnavailable(CredentialError):
    """后端在当前平台不可用（例如非 Windows 上的凭据管理器）。"""


class CredentialDenied(CredentialError):
    """岗位/角色不在凭据作用域内：消息只含凭据名与岗位，绝不含值。"""

    def __init__(self, name: str, role: str = "", position: str = "",
                 reason: str = ""):
        self.name = str(name)
        self.role = str(role or "")
        self.position = str(position or "")
        self.reason = str(reason or "")
        text = (f"凭据访问被拒：{self.name}"
                f"（角色={self.role or '未知'}，岗位={self.position or '未知'}）")
        if self.reason:
            text += f"：{self.reason}"
        super().__init__(text)


@dataclass(frozen=True)
class CredentialSpec:
    key: str
    env: str
    target: str
    label: str = ""

    def as_dict(self) -> dict:
        return {"key": self.key, "env": self.env, "target": self.target,
                "label": self.label}


@dataclass(frozen=True)
class Resolution:
    spec: CredentialSpec
    value: str
    source: str

    @property
    def length(self) -> int:
        return len(self.value)


def spec_for(name: str) -> CredentialSpec:
    """把 ``lightmem_token`` / ``BEACON_LIGHTMEM_TOKEN`` 统一成 CredentialSpec。

    未知名字按 ``BEACON_<NAME>`` + ``beacon/<name>`` 推导，便于后续扩展新凭据
    而不改本模块（例如 ``beacon/alert_token``）。
    """
    raw = str(name or "").strip()
    if not raw:
        raise CredentialError("凭据名不能为空")
    lowered = raw.lower()
    if lowered in DEFAULT_SPECS:
        data = DEFAULT_SPECS[lowered]
        return CredentialSpec(key=lowered, env=data["env"],
                              target=data["target"], label=data["label"])
    env = raw.upper()
    if not env.startswith("BEACON_"):
        env = f"BEACON_{env}"
    key = env[len("BEACON_"):].lower()
    return CredentialSpec(key=key, env=env, target=f"beacon/{key}")


# ---------------------------------------------------------------------------
# 后端：进程 env
# ---------------------------------------------------------------------------

class EnvBackend:
    """进程环境变量后端（最高优先级；手工 / 临时覆盖用）。"""

    name = SOURCE_ENV

    def __init__(self, environ: dict | None = None):
        self._environ = environ if environ is not None else os.environ

    def available(self) -> bool:
        return True

    def get(self, spec: CredentialSpec) -> str:
        return str(self._environ.get(spec.env) or "")


# ---------------------------------------------------------------------------
# 后端：Windows Credential Manager（DPAPI）
# ---------------------------------------------------------------------------

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2


class WindowsCredentialManagerBackend:
    """Windows 凭据管理器后端（``CredReadW`` / ``CredWriteW`` / ``CredDeleteW``）。

    非 Windows 平台 ``available()`` 恒为 False，调用方应跳过而不是报错。
    """

    name = SOURCE_CREDENTIAL_MANAGER

    def __init__(self):
        self._advapi32 = None
        self._error = ""
        if sys.platform != "win32":
            self._error = f"当前平台 {sys.platform} 无 Windows 凭据管理器"
            return
        try:  # pragma: no cover - 仅在 Windows 上执行
            import ctypes
            from ctypes import wintypes

            class _CREDENTIAL(ctypes.Structure):
                _fields_ = [
                    ("Flags", wintypes.DWORD),
                    ("Type", wintypes.DWORD),
                    ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
                    ("Persist", wintypes.DWORD),
                    ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR),
                ]

            advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
            advapi32.CredReadW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))]
            advapi32.CredReadW.restype = wintypes.BOOL
            advapi32.CredWriteW.argtypes = [
                ctypes.POINTER(_CREDENTIAL), wintypes.DWORD]
            advapi32.CredWriteW.restype = wintypes.BOOL
            advapi32.CredDeleteW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
            advapi32.CredDeleteW.restype = wintypes.BOOL
            advapi32.CredFree.argtypes = [ctypes.c_void_p]
            advapi32.CredFree.restype = None
            self._ctypes = ctypes
            self._CREDENTIAL = _CREDENTIAL
            self._advapi32 = advapi32
        except Exception as exc:  # noqa: BLE001 - 平台细节失败按不可用处理
            self._error = f"{type(exc).__name__}: {exc}"

    def available(self) -> bool:
        return self._advapi32 is not None

    @property
    def unavailable_reason(self) -> str:
        return self._error

    def get(self, spec: CredentialSpec) -> str:
        if not self.available():
            return ""
        ctypes = self._ctypes
        ptr = ctypes.POINTER(self._CREDENTIAL)()
        if not self._advapi32.CredReadW(spec.target, CRED_TYPE_GENERIC, 0,
                                        ctypes.byref(ptr)):
            return ""
        try:
            cred = ptr.contents
            size = int(cred.CredentialBlobSize)
            if size <= 0:
                return ""
            raw = ctypes.string_at(cred.CredentialBlob, size)
            return raw.decode("utf-16-le", errors="replace")
        finally:
            self._advapi32.CredFree(ptr)

    def set(self, spec: CredentialSpec, secret: str,
            username: str = "beacon") -> bool:
        """写入（供 install_credentials.ps1 之外的 Python 侧调用；幂等覆盖）。"""
        if not self.available():
            raise CredentialBackendUnavailable(self._error)
        ctypes = self._ctypes
        blob = str(secret).encode("utf-16-le")
        buffer = ctypes.create_string_buffer(blob, len(blob))
        cred = self._CREDENTIAL()
        cred.Type = CRED_TYPE_GENERIC
        cred.TargetName = spec.target
        cred.Comment = "beacon 值守凭据（DPAPI）"
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = ctypes.cast(
            buffer, ctypes.POINTER(ctypes.c_byte))
        cred.Persist = CRED_PERSIST_LOCAL_MACHINE
        cred.UserName = username
        return bool(self._advapi32.CredWriteW(ctypes.byref(cred), 0))

    def delete(self, spec: CredentialSpec) -> bool:
        if not self.available():
            raise CredentialBackendUnavailable(self._error)
        return bool(self._advapi32.CredDeleteW(spec.target,
                                               CRED_TYPE_GENERIC, 0))


# ---------------------------------------------------------------------------
# 后端：用户级环境变量（HKCU\Environment）
# ---------------------------------------------------------------------------

class UserEnvBackend:
    """用户级环境变量后端：直接读注册表 ``HKCU\\Environment``。

    只读 User scope：机器级（Machine scope）变量对所有用户可见，不作为令牌来源。
    """

    name = SOURCE_USER_ENV
    REG_PATH = r"Environment"

    def __init__(self):
        self._winreg = None
        self._error = ""
        if sys.platform != "win32":
            self._error = f"当前平台 {sys.platform} 无 HKCU 注册表"
            return
        try:  # pragma: no cover - 仅在 Windows 上执行
            import winreg  # noqa: F401
            self._winreg = winreg
        except Exception as exc:  # noqa: BLE001
            self._error = f"{type(exc).__name__}: {exc}"

    def available(self) -> bool:
        return self._winreg is not None

    def get(self, spec: CredentialSpec) -> str:
        if not self.available():
            return ""
        winreg = self._winreg
        try:  # pragma: no cover - 仅在 Windows 上执行
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.REG_PATH) as key:
                value, _ = winreg.QueryValueEx(key, spec.env)
                return str(value or "")
        except OSError:
            return ""


def default_backends(environ: dict | None = None) -> list:
    """默认后端链：进程 env → 凭据管理器 → 用户级 env。

    不可用的后端照样返回（``available()`` 为 False），这样 ``mask_report`` 能
    如实报告「该来源在本机不可用」，而不是悄悄消失。
    """
    return [EnvBackend(environ), WindowsCredentialManagerBackend(),
            UserEnvBackend()]


# ---------------------------------------------------------------------------
# T-1080：凭据最小权限作用域（role-scoped）
# ---------------------------------------------------------------------------

def default_scope_path(root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None \
        else Path(__file__).resolve().parent.parent
    return base / DEFAULT_SCOPE_FILE


def _scope_list(value) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [item.strip() for item in str(value).replace(";", ",").split(",")
            if item.strip()]


def validate_scope_config(raw: dict) -> tuple[bool, list[str], dict]:
    """校验凭据作用域配置；返回 (ok, errors, model{credential_key: {roles, positions}})。"""
    errors: list[str] = []
    if not isinstance(raw, dict) or not isinstance(raw.get("scopes"), dict) \
            or not raw.get("scopes"):
        return False, ["缺少 scopes 映射"], {}
    scopes: dict[str, dict[str, list[str]]] = {}
    for name, body in raw["scopes"].items():
        key = spec_for(str(name).strip()).key
        if not isinstance(body, dict):
            errors.append(f"scopes.{key} 必须是映射")
            continue
        roles = _scope_list(body.get("roles"))
        positions = _scope_list(body.get("positions"))
        if not roles and not positions:
            errors.append(f"scopes.{key} 需要 roles 或 positions")
            continue
        scopes[key] = {"roles": roles, "positions": positions}
    return (not errors and bool(scopes)), errors, scopes


def load_credential_scope(path: str | Path | None = None, *,
                          root: str | Path | None = None) -> dict:
    """加载 config/credential_scope.yaml；缺失/损坏回退内置最小作用域。"""
    scope_path = Path(path) if path not in (None, "") \
        else default_scope_path(root)
    try:
        text = scope_path.read_text(encoding="utf-8-sig")
        raw = paths_mod.parse_simple_yaml(text)
    except Exception:  # noqa: BLE001 - 坏配置回退内置
        raw = {}
    ok, _errors, model = validate_scope_config(raw)
    if ok:
        return model
    return {k: {"roles": list(v["roles"]),
                "positions": list(v["positions"])}
            for k, v in BUILTIN_SCOPES.items()}


def _normalize_actor(actor, org_model: dict | None = None) -> dict:
    """与 permissions.can 同一套 actor 归一化（str 成员 id 或 dict）。"""
    model = org_model if isinstance(org_model, dict) \
        else org_mod.load_org_config()
    return perm_mod._norm_actor(actor, model)


def scope_allows(name: str, actor, *, scope: dict | None = None,
                 scope_path: str | Path | None = None,
                 org_model: dict | None = None) -> tuple[bool, str, dict]:
    """判定 actor 是否可解析该凭据：返回 (allow, reason, normalized_actor)。"""
    model = scope if isinstance(scope, dict) \
        else load_credential_scope(scope_path)
    norm = _normalize_actor(actor, org_model)
    key = spec_for(name).key
    entry = model.get(key)
    if not isinstance(entry, dict):
        return False, f"credential_not_in_scope:{key}", norm
    roles = list(entry.get("roles") or [])
    positions = list(entry.get("positions") or [])
    if roles and norm.get("role") not in roles:
        return False, f"role_not_allowed:{norm.get('role')}", norm
    if positions and norm.get("position") not in positions:
        return False, f"position_not_allowed:{norm.get('position')}", norm
    return True, "allowed", norm


def _maybe_actor_positional(actor, backends):
    """兼容 resolve(name, actor) 的第二位置参数写法（actor dict/str）。"""
    if actor is None and backends is not None and not isinstance(
            backends, (list, tuple)):
        return backends, None
    return actor, backends


def _audit_credential(log_file: str | Path, action: str, **fields) -> dict | None:
    """凭据审计统一脱敏落盘（绝不写值）；写盘失败不拖垮调用方。"""
    safe = perm_mod._scrub(fields)
    try:
        return log_mod.audit(log_file, action, **safe)
    except OSError:
        return None


def _audit_deprecated(entry: str, name: str, log_file: str | Path,
                      audit: bool) -> None:
    if not audit:
        return
    spec = spec_for(name)
    _audit_credential(log_file, "credential.deprecated",
                      entry=entry, credential=spec.key,
                      reason="no_actor_v10_compat")


def _audit_denied(name: str, norm: dict, reason: str, log_file: str | Path,
                  audit: bool, entry: str = "") -> None:
    if not audit:
        return
    spec = spec_for(name)
    _audit_credential(log_file, "credential.denied", entry=entry,
                      credential=spec.key, actor=norm, reason=reason)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def lookup(name: str, backends=None, environ: dict | None = None
           ) -> Resolution | None:
    """按优先级解析单个凭据；缺失返回 None（不抛异常）。"""
    spec = spec_for(name)
    for backend in (backends if backends is not None
                    else default_backends(environ)):
        try:
            if not backend.available():
                continue
            value = backend.get(spec)
        except Exception:  # noqa: BLE001 - 单个后端坏了不该拖垮整条链
            continue
        if value:
            return Resolution(spec=spec, value=str(value),
                              source=getattr(backend, "name", "unknown"))
    return None


def resolve(name: str, backends=None, environ: dict | None = None, *,
            actor=None, scope_path: str | Path | None = None,
            org_model: dict | None = None, log_file: str | Path = "beacon.log",
            audit: bool = True) -> str:
    """取一个凭据值；缺失抛 :class:`CredentialMissing`。

    T-1080：传 ``actor`` 时先做 role-scoped 作用域判定，岗位不匹配抛
    :class:`CredentialDenied`（消息只含名字与岗位，不含值）；不传 actor 时
    保持 V10 语义并记录 deprecation 审计。
    """
    actor, backends = _maybe_actor_positional(actor, backends)
    if actor is None:
        _audit_deprecated("resolve", name, log_file, audit)
    else:
        allowed, reason, norm = scope_allows(
            name, actor, scope_path=scope_path, org_model=org_model)
        if not allowed:
            _audit_denied(name, norm, reason, log_file, audit, entry="resolve")
            raise CredentialDenied(spec_for(name).key, norm.get("role", ""),
                                   norm.get("position", ""), reason)
    found = lookup(name, backends=backends, environ=environ)
    if found is None:
        spec = spec_for(name)
        raise CredentialMissing(
            [spec.env],
            "Windows 上运行 scripts/install_credentials.ps1 -Action Install，"
            "或临时注入进程环境变量")
    return found.value


def require(names=None, backends=None, environ: dict | None = None, *,
            actor=None, scope_path: str | Path | None = None,
            org_model: dict | None = None, log_file: str | Path = "beacon.log",
            audit: bool = True) -> dict:
    """批量取凭据，返回 ``{env_name: value}``；任一缺失抛错（一次报全）。

    T-1080：传 ``actor`` 时逐个凭据做作用域判定，任一越权即抛
    :class:`CredentialDenied`（不返回值）；不传 actor 保持 V10 兼容 + 审计。
    """
    actor, backends = _maybe_actor_positional(actor, backends)
    selected = list(names or DEFAULT_NAMES)
    if actor is None:
        _audit_deprecated("require", selected[0] if selected else "",
                          log_file, audit)
    else:
        for name in selected:
            allowed, reason, norm = scope_allows(
                name, actor, scope_path=scope_path, org_model=org_model)
            if not allowed:
                _audit_denied(name, norm, reason, log_file, audit,
                              entry="require")
                raise CredentialDenied(spec_for(name).key,
                                       norm.get("role", ""),
                                       norm.get("position", ""), reason)
    values: dict[str, str] = {}
    missing: list[str] = []
    for name in selected:
        found = lookup(name, backends=backends, environ=environ)
        if found is None:
            missing.append(spec_for(name).env)
        else:
            values[found.spec.env] = found.value
    if missing:
        raise CredentialMissing(
            missing,
            "Windows 上运行 scripts/install_credentials.ps1 -Action Install；"
            "排障可用 -Action Status 查看脱敏来源")
    return values


def mask_report(names=None, backends=None, environ: dict | None = None, *,
                actor=None, scope_path: str | Path | None = None,
                org_model: dict | None = None,
                log_file: str | Path = "beacon.log",
                audit: bool = True) -> dict:
    """脱敏状态报告：``{env: {present, source, length, target, label}}``。

    只报来源与长度；值绝不出现在返回值里（连哈希都不给，避免离线爆破）。
    T-1080：传 actor 时被拒凭据只报 ``allowed=False, present=False, length=0``，
    不泄露是否装配/长度；不传 actor 时返回字段与 V10 逐字段一致。
    """
    actor, backends = _maybe_actor_positional(actor, backends)
    selected = list(names or DEFAULT_NAMES)
    if actor is None:
        _audit_deprecated("mask_report", selected[0] if selected else "",
                          log_file, audit)
    chain = backends if backends is not None else default_backends(environ)
    report: dict[str, dict] = {}
    for name in selected:
        spec = spec_for(name)
        allowed = True
        reason = ""
        norm = None
        if actor is not None:
            allowed, reason, norm = scope_allows(
                name, actor, scope_path=scope_path, org_model=org_model)
            if not allowed:
                _audit_denied(name, norm, reason, log_file, audit,
                              entry="mask_report")
        found = lookup(name, backends=chain, environ=environ) \
            if allowed else None
        item = {
            "present": found is not None,
            "source": found.source if found else "",
            "source_label": SOURCE_LABELS.get(found.source, "") if found else "",
            "length": found.length if found else 0,
            "target": spec.target,
            "label": spec.label,
            "backends": [
                {"name": getattr(b, "name", "unknown"),
                 "available": bool(b.available())}
                for b in chain
            ],
        }
        if actor is not None:
            item["allowed"] = bool(allowed)
            if not allowed:
                item["reason"] = reason
        report[spec.env] = item
    return report


def load_into_environ(names=None, environ=None, backends=None, *,
                      actor=None, scope_path: str | Path | None = None,
                      org_model: dict | None = None,
                      log_file: str | Path = "beacon.log",
                      audit: bool = True) -> list[str]:
    """把解析到的凭据补进进程环境（已存在的不覆盖），返回实际写入的变量名。

    这是「会话 env 不够」问题的收口点：preflight / harness_client / lightmem
    客户端都只认环境变量，启动时调一次本函数，凭据管理器里的值就自动就位。
    T-1080：传 actor 时只加载作用域允许的凭据（岗位不匹配的跳过并审计）。
    """
    target_env = environ if environ is not None else os.environ
    selected = list(names or DEFAULT_NAMES)
    if actor is None:
        _audit_deprecated("load_into_environ",
                          selected[0] if selected else "", log_file, audit)
    loaded: list[str] = []
    for name in selected:
        spec = spec_for(name)
        if actor is not None:
            allowed, reason, norm = scope_allows(
                name, actor, scope_path=scope_path, org_model=org_model)
            if not allowed:
                _audit_denied(name, norm, reason, log_file, audit,
                              entry="load_into_environ")
                continue
        if str(target_env.get(spec.env) or ""):
            continue
        found = lookup(name, backends=backends, environ=target_env)
        if found is not None:
            target_env[spec.env] = found.value
            loaded.append(spec.env)
    return loaded


def format_report(report: dict) -> str:
    """人读的脱敏报告（CLI 默认输出）。"""
    lines = ["灯台值守凭据（脱敏：只报来源与长度）"]
    unavailable: list[str] = []
    for env_name, item in report.items():
        if item.get("allowed") is False:
            lines.append(
                f"  [DENY] {env_name:<26} 当前岗位/角色无权"
                f"（{item.get('reason', '')}）")
        elif item.get("present"):
            lines.append(
                f"  [OK  ] {env_name:<26} 长度 {item.get('length', 0):<4} "
                f"来源 {item.get('source_label') or item.get('source')}")
        else:
            lines.append(
                f"  [MISS] {env_name:<26} 未安装"
                f"（目标名 {item.get('target', '')}）")
        for backend in item.get("backends", []):
            if not backend.get("available") and \
                    backend["name"] not in unavailable:
                unavailable.append(backend["name"])
    if unavailable:
        lines.append("  本机不可用的来源：" + ", ".join(unavailable))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="beacon.credential",
        description="灯台 Beacon · 值守凭据状态（脱敏）/ 校验")
    parser.add_argument("--status", action="store_true",
                        help="打印脱敏状态（默认动作）")
    parser.add_argument("--require", action="store_true",
                        help="全部就绪退出 0，任一缺失退出 1")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--names", default="",
                        help="逗号分隔的凭据名（默认 lightmem_token,harness_token）")
    parser.add_argument("--load", action="store_true",
                        help="把解析到的值补进当前进程环境（不打印值）")
    parser.add_argument("--actor", default="",
                        help="按岗位收窄的 actor：成员 id 或 JSON（id/org/team/position/role）")
    parser.add_argument("--scope", default="",
                        help="凭据作用域配置路径（默认 config/credential_scope.yaml）")
    args = parser.parse_args(argv)

    actor = None
    if args.actor:
        raw_actor = args.actor.strip()
        if raw_actor.startswith("{"):
            actor = json.loads(raw_actor)
        else:
            actor = raw_actor
    scope_path = args.scope or None
    names = [n.strip() for n in args.names.split(",") if n.strip()] or None
    if args.load:
        loaded = load_into_environ(names, actor=actor, scope_path=scope_path)
        report = mask_report(names, actor=actor, scope_path=scope_path)
        if args.json:
            print(json.dumps({"loaded": loaded, "report": report},
                             ensure_ascii=False, indent=2))
        else:
            print(format_report(report))
            print("已补进进程环境：" + (", ".join(loaded) or "无（均已存在）"))
        return 0

    report = mask_report(names, actor=actor, scope_path=scope_path)
    ok = all(item.get("present") and item.get("allowed", True)
             for key, item in report.items() if key != "backends")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    if args.require:
        return 0 if ok else 1
    # --status 只是报告：缺凭据不影响调用方（安装脚本要能列出缺什么）
    return 0


if __name__ == "__main__":
    sys.exit(main())
