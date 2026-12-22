# -*- coding: utf-8 -*-
"""灯台 Beacon · V13 A-5 插件加载器（T-1174）。

在 ``beacon/plugin_contract.py``（T-1101 manifest 校验 / 权限核验契约）之上，
把本地 ``plugins/`` 目录里的插件**安全加载**进当前进程：

- ``load_plugin(manifest_path, actor, permissions, plugins_dir)``：
  1) 路径防穿越：manifest / entry 解析后必须仍在 plugins_dir 内（含符号链接）；
  2) ``validate_plugin_manifest``：schema 校验（缺字段 / 无权限声明 / 越权声明 /
     非法 manifest 一律拒并审计）；
  3) ``check_plugin_permissions``：逐动作走注入的 ``permissions.can``（与 V11 同源），
     越权拒 + 审计；
  4) importlib 加载插件模块（入口默认 ``plugin.py``，可被 manifest 的 ``entry`` 覆盖），
     调用可选 ``register(manifest)`` / ``run()`` 产出输出；
     加载失败（导入异常 / 注册异常 / 入口缺失）**不中断进程**：审计 + 返回失败 dict。
- ``list_loaded()``：查看已加载插件清单（JSON 友好，按 name 排序）。

只加载本地插件目录，不联网；权限判定不复制权限表。
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import org as org_mod
from . import paths as paths_mod
from . import permissions as perm_mod
from . import plugin_contract as pc

DEFAULT_PLUGINS_DIR = "plugins"
DEFAULT_ENTRY = "plugin.py"
DEFAULT_LOG_FILE = "beacon.log"
MANIFEST_FILENAMES = ("plugin.yaml", "plugin.yml", "plugin.json")

_LOADED: dict[str, dict] = {}


class PluginError(ValueError):
    """插件加载失败（基类）。"""


class PluginManifestError(PluginError):
    """manifest 不符合 schema。"""

    status_code = 400


class PluginSecurityError(PluginError):
    """路径穿越 / 越出 plugins_dir 的安全拒绝。"""

    status_code = 403


class PluginPermissionError(PluginError):
    """无权限声明 / 越权声明 / 无操作权限：一律 403 拒绝。"""

    status_code = 403

    def __init__(self, message: str, *, decision: dict | None = None):
        super().__init__(message)
        self.decision = decision or {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_plugins_dir(plugins_dir: str | Path | None = None) -> Path:
    if plugins_dir is not None:
        return Path(plugins_dir).expanduser().resolve()
    env_root = str(os.environ.get("BEACON_DATA_ROOT") or "").strip()
    root = Path(env_root).expanduser() if env_root else _repo_root()
    return (root / DEFAULT_PLUGINS_DIR).resolve()


def _resolve_log_file(log_file: str | Path | None = None) -> Path:
    if log_file is not None:
        return Path(log_file)
    env_root = str(os.environ.get("BEACON_DATA_ROOT") or "").strip()
    root = Path(env_root).expanduser() if env_root else _repo_root()
    return root / DEFAULT_LOG_FILE


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _audit(log_file: Path, action: str, audit: bool = True, **fields) -> None:
    if not audit:
        return
    try:
        log_mod_audit(log_file, action, **fields)
    except OSError:
        pass


def log_mod_audit(log_file: Path, action: str, **fields) -> None:
    from . import log as log_mod
    log_mod.audit(log_file, action, **fields)


def _read_manifest(path: Path) -> dict:
    text = path.read_text(encoding="utf-8-sig")
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            data = paths_mod.parse_simple_yaml(text)
    except Exception as exc:  # noqa: BLE001 —— 解析失败按非法 manifest 处理
        raise PluginManifestError(f"manifest 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise PluginManifestError("manifest 必须是字典")
    return data


def _manifest_file(manifest_path, plugins_dir: Path) -> Path:
    """把 manifest_path（文件 / 插件目录 / 相对路径）解析为 plugins_dir 内的文件。"""
    raw = Path(str(manifest_path)).expanduser()
    candidate = raw if raw.is_absolute() else plugins_dir / raw
    if candidate.is_dir():
        for name in MANIFEST_FILENAMES:
            if (candidate / name).is_file():
                candidate = candidate / name
                break
    if not _within(candidate, plugins_dir):
        raise PluginSecurityError(
            f"路径穿越拒绝：{manifest_path} 不在 plugins_dir 内")
    return candidate.resolve()


def _is_permission_reason(exc: Exception) -> bool:
    text = str(exc)
    return ("required_permissions" in text or "权限" in text
            or "越权" in text)


def _entry_path(manifest: dict, manifest_file: Path,
                plugins_dir: Path) -> Path:
    entry_raw = str(manifest.get("entry") or DEFAULT_ENTRY).strip()
    entry = Path(entry_raw)
    if entry.is_absolute() or ".." in entry.parts:
        raise PluginSecurityError(f"路径穿越拒绝：entry={entry_raw!r}")
    module_path = (manifest_file.parent / entry).resolve()
    if not _within(module_path, plugins_dir):
        raise PluginSecurityError(f"路径穿越拒绝：entry={entry_raw!r}")
    if module_path.parent != manifest_file.parent.resolve():
        raise PluginSecurityError(
            f"entry 必须位于插件目录内：entry={entry_raw!r}")
    return module_path


def _module_name(plugin_name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_]", "_", str(plugin_name))
    return f"beacon_plugin_{safe}"


def clear_loaded() -> None:
    """清空已加载注册表（测试隔离 / 显式卸载用）。"""
    for record in list(_LOADED.values()):
        mod_name = record.get("module")
        if mod_name:
            sys.modules.pop(mod_name, None)
    _LOADED.clear()


def list_loaded() -> list[dict]:
    """返回已加载插件清单（JSON 友好，按 name 排序）。"""
    return [dict(_LOADED[name]) for name in sorted(_LOADED)]


def load_plugin(manifest_path, actor, permissions=None,
                plugins_dir: str | Path | None = None, *,
                model: dict | None = None,
                log_file: str | Path | None = None,
                audit: bool = True) -> dict:
    """加载本地插件。

    拒绝路径（抛异常，均先写 ``plugin.load_denied`` 审计）：
    - 路径穿越 / 越出 plugins_dir → ``PluginSecurityError``（403）；
    - 无权限声明 / 越权声明 / actor 无操作权限 → ``PluginPermissionError``（403）；
    - 其它非法 manifest → ``PluginManifestError``（400）。

    加载期失败（入口缺失 / 导入异常 / register 抛错）不中断进程：
    写 ``plugin.load_failed`` 审计并返回 ``{"ok": False, "loaded": False, ...}``。
    """
    permissions = permissions if permissions is not None else perm_mod
    directory = _resolve_plugins_dir(plugins_dir)
    log_path = _resolve_log_file(log_file)
    model = model if isinstance(model, dict) else org_mod.load_org_config()
    actor_id = actor.get("id") if isinstance(actor, dict) else str(actor or "")

    def _denied(reason: str, out: bool = True) -> None:
        _audit(log_path, "plugin.load_denied", audit, actor=actor_id,
               manifest=str(manifest_path), reason=reason)

    # 1) 路径防穿越
    try:
        manifest_file = _manifest_file(manifest_path, directory)
    except PluginSecurityError as exc:
        _denied(f"path_traversal:{exc}")
        raise
    if not manifest_file.is_file():
        _audit(log_path, "plugin.load_failed", audit, actor=actor_id,
               manifest=str(manifest_path), reason="manifest_missing")
        return {"ok": False, "loaded": False,
                "plugin": "", "manifest": str(manifest_path),
                "error": f"manifest 不存在：{manifest_file}"}

    # 2) 读取 + schema 校验
    try:
        raw = _read_manifest(manifest_file)
    except PluginManifestError as exc:
        _denied(f"manifest_invalid:{exc}")
        raise
    try:
        manifest = pc.validate_plugin_manifest(raw)
    except pc.ContractError as exc:
        _denied(f"schema_invalid:{exc}")
        if _is_permission_reason(exc):
            raise PluginPermissionError(
                f"403 插件权限声明被拒绝：{exc}") from exc
        raise PluginManifestError(f"插件 manifest 不合法：{exc}") from exc

    name = str(manifest["name"])
    version = str(manifest["version"])

    # 3) 权限核验（逐动作走注入的 permissions.can）
    try:
        decision = pc.check_plugin_permissions(
            manifest, actor, permissions, model=model, log_file=log_path,
            audit=audit)
    except Exception as exc:  # noqa: BLE001 —— 权限提供者异常按拒绝处理
        _denied(f"permission_error:{str(exc)[:160]}")
        raise PluginPermissionError(
            f"403 插件权限核验失败：{exc}") from exc
    if not decision.get("allow"):
        _denied(f"permission_denied:{decision.get('reason')}")
        raise PluginPermissionError(
            f"403 插件权限不足：{decision.get('reason')}",
            decision=decision)

    # 4) 入口防穿越 + 模块加载（失败不抛、返回失败 dict）
    try:
        module_path = _entry_path(manifest, manifest_file, directory)
    except PluginSecurityError as exc:
        _denied(f"path_traversal:{exc}")
        raise

    if not module_path.is_file():
        _audit(log_path, "plugin.load_failed", audit, actor=actor_id,
               plugin=name, version=version, reason="entry_missing",
               entry=str(module_path))
        return {"ok": False, "loaded": False, "plugin": name,
                "version": version, "entry": str(module_path),
                "error": f"插件入口不存在：{module_path}"}

    module_name = _module_name(name)
    module = None
    load_error = ""
    output = None
    try:
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法为 {module_path} 创建模块 spec")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        register = getattr(module, "register", None)
        if callable(register):
            output = register(dict(manifest))
        else:
            run = getattr(module, "run", None)
            output = run() if callable(run) else {
                "loaded": True, "name": name, "version": version}
        if output is None:
            output = {"loaded": True, "name": name, "version": version}
    except Exception as exc:  # noqa: BLE001 —— 插件加载失败不中断进程
        load_error = f"{type(exc).__name__}: {exc}"
        sys.modules.pop(module_name, None)
        _audit(log_path, "plugin.load_failed", audit, actor=actor_id,
               plugin=name, version=version, reason="exec_error",
               error=load_error[:200], module_path=str(module_path))
        return {"ok": False, "loaded": False, "plugin": name,
                "version": version, "module": module_name,
                "module_path": str(module_path), "error": load_error}

    record = {
        "name": name,
        "version": version,
        "module": module_name,
        "module_path": str(module_path),
        "manifest_path": str(manifest_file),
        "trust_level": manifest["trust_level"],
        "required_permissions": list(manifest["required_permissions"]),
        "inputs": list(manifest.get("inputs") or []),
        "outputs": list(manifest.get("outputs") or []),
        "loaded_at": _now_iso(),
    }
    _LOADED[name] = record
    _audit(log_path, "plugin.loaded", audit, actor=actor_id, plugin=name,
           version=version, module=module_name,
           permissions=list(manifest["required_permissions"]))
    return {
        "ok": True,
        "loaded": True,
        **record,
        "output": output,
    }