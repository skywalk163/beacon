# -*- coding: utf-8 -*-
"""T-1174 · V13 A-5 插件加载器（manifest 校验+权限核验后加载）测试。

硬验收：
- 合法 manifest + 有权限 actor → 插件 100% 加载成功且有输出；
- 无权限声明 / 越权声明 / 路径穿越 100% 拒（审计）；
- 加载失败 0 次中断进程（审计 + 返回失败）；
- 反证：去掉权限核验，测试必须红。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import plugin_contract as pc  # noqa: E402
from beacon import plugin_loader as pl  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_loaded():
    pl.clear_loaded()
    yield
    pl.clear_loaded()


def _actor(position="member", actor_id="u-test"):
    return {"id": actor_id, "org": "default", "team": "default",
            "position": position}


def _audit_actions(log_file: Path) -> list[str]:
    if not log_file.exists():
        return []
    return [json.loads(line).get("action")
            for line in log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _dump_manifest(manifest: dict, path: Path) -> None:
    lines: list[str] = []
    for key, value in manifest.items():
        if isinstance(value, list):
            lines.append(f"{key}: [{', '.join(map(str, value))}]")
        elif isinstance(value, dict):
            lines.append(f"{key}:")
            for kk, vv in value.items():
                lines.append(f"  {kk}: {vv}")
        elif isinstance(value, bool):
            lines.append(f"{key}: {'true' if value else 'false'}")
        else:
            lines.append(f"{key}: {value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


_DEFAULT_CODE = (
    "def register(manifest):\n"
    "    return {{'name': manifest['name'], 'version': manifest['version'],\n"
    "            'status': 'registered'}}\n"
    "\n"
    "def run():\n"
    "    return {{'status': 'ok', 'name': '{name}'}}\n"
)


def _make_plugin(plugins_dir: Path, name="demo_plugin", *, overrides=None,
                 drop=(), code=None, subdir=None,
                 manifest_filename="plugin.yaml", with_entry=True):
    manifest = copy.deepcopy(pc.EXAMPLE_MANIFEST)
    manifest["name"] = name
    manifest.update(overrides or {})
    for key in drop:
        manifest.pop(key, None)
    plugin_dir = plugins_dir / (subdir if subdir is not None else name)
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest_file = plugin_dir / manifest_filename
    if manifest_filename.endswith(".json"):
        manifest_file.write_text(json.dumps(manifest, ensure_ascii=False),
                                 encoding="utf-8")
    else:
        _dump_manifest(manifest, manifest_file)
    if with_entry:
        entry = str(manifest.get("entry") or "plugin.py")
        entry_path = plugin_dir / entry
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        entry_path.write_text(
            code if code is not None else _DEFAULT_CODE.format(name=name),
            encoding="utf-8")
    return manifest_file


# ---------- 合法插件加载成功且有输出 ----------

def test_valid_plugin_loads_successfully_with_output(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    manifest_file = _make_plugin(plugins_dir)
    result = pl.load_plugin(manifest_file, _actor("member"), plugins_dir=plugins_dir,
                            log_file=log)
    assert result["ok"] is True and result["loaded"] is True
    assert result["name"] == "demo_plugin"
    assert result["version"] == "1.0.0"
    assert result["output"] == {"name": "demo_plugin", "version": "1.0.0",
                                "status": "registered"}
    # 模块确实被 importlib 加载进进程
    assert result["module"] in sys.modules
    assert Path(result["module_path"]).exists()
    loaded = pl.list_loaded()
    assert [r["name"] for r in loaded] == ["demo_plugin"]
    assert loaded[0]["module"] == result["module"]
    assert "plugin.loaded" in _audit_actions(log)


def test_relative_manifest_path_and_json_manifest(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    _make_plugin(plugins_dir, name="json_plugin", subdir="json_plugin",
                 manifest_filename="plugin.json")
    result = pl.load_plugin("json_plugin/plugin.json", _actor("member"),
                            plugins_dir=plugins_dir, log_file=log)
    assert result["ok"] is True
    assert result["name"] == "json_plugin"


def test_partner_plugin_owner_allowed_member_denied(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    manifest_file = _make_plugin(
        plugins_dir, name="partner_plugin",
        overrides={"trust_level": "partner",
                   "required_permissions": ["read", "add_goal",
                                            "publish_draft", "dispatch",
                                            "export"]})
    owner = _actor("owner", "u-owner")
    result = pl.load_plugin(manifest_file, owner, plugins_dir=plugins_dir,
                            log_file=log)
    assert result["ok"] is True

    pl.clear_loaded()
    with pytest.raises(pl.PluginPermissionError) as ei:
        pl.load_plugin(manifest_file, _actor("member"), plugins_dir=plugins_dir,
                       log_file=log)
    assert ei.value.status_code == 403
    assert pl.list_loaded() == []


# ---------- 无声明 / 越权声明 / 非法 manifest 必拒 ----------

def test_actor_without_permission_denied_403_with_audit(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    manifest_file = _make_plugin(plugins_dir)  # 需要 read + add_goal
    with pytest.raises(pl.PluginPermissionError) as ei:
        pl.load_plugin(manifest_file, _actor("viewer"), plugins_dir=plugins_dir,
                       log_file=log)
    assert ei.value.status_code == 403
    assert "add_goal" in str(ei.value)
    assert pl.list_loaded() == []
    assert "beacon_plugin_demo_plugin" not in sys.modules
    actions = _audit_actions(log)
    assert "plugin.load_denied" in actions
    assert "permission.denied" in actions


def test_no_permission_declaration_rejected(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    for name, kw in (("no_perm_key", {"drop": ("required_permissions",)}),
                     ("empty_perm", {"overrides": {"required_permissions": []}})):
        manifest_file = _make_plugin(plugins_dir, name=name, **kw)
        with pytest.raises(pl.PluginPermissionError) as ei:
            pl.load_plugin(manifest_file, _actor("owner"),
                           plugins_dir=plugins_dir, log_file=log)
        assert ei.value.status_code == 403
        assert pl.list_loaded() == []
    assert _audit_actions(log).count("plugin.load_denied") >= 2


def test_over_privileged_declaration_rejected(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    # community 信任上界不含 dispatch → 越权声明必拒（即使 actor 是 owner）
    manifest_file = _make_plugin(
        plugins_dir, name="over_plugin",
        overrides={"trust_level": "community",
                   "required_permissions": ["read", "add_goal", "dispatch"]})
    with pytest.raises(pl.PluginPermissionError) as ei:
        pl.load_plugin(manifest_file, _actor("owner"), plugins_dir=plugins_dir,
                       log_file=log)
    assert ei.value.status_code == 403
    assert "越权" in str(ei.value)
    assert pl.list_loaded() == []
    assert "plugin.load_denied" in _audit_actions(log)


def test_invalid_manifest_rejected(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    bad_cases = [
        ("bad_version", {"overrides": {"version": "1.0"}}),
        ("missing_budget", {"drop": ("budget_hint",)}),
        ("bad_name", {"overrides": {"name": "非法 名字"}}),
    ]
    for name, kw in bad_cases:
        manifest_file = _make_plugin(plugins_dir, name=name, **kw)
        with pytest.raises((pl.PluginManifestError, pl.PluginPermissionError)):
            pl.load_plugin(manifest_file, _actor("owner"),
                           plugins_dir=plugins_dir, log_file=log)
        assert pl.list_loaded() == []
    assert _audit_actions(log).count("plugin.load_denied") >= 3


# ---------- 路径穿越必拒 ----------

def test_path_traversal_outside_plugins_dir_rejected(tmp_path):
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    log = tmp_path / "beacon.log"
    outside = _make_plugin(tmp_path / "evil", name="evil_plugin",
                           subdir="plug")
    # 绝对路径越界
    with pytest.raises(pl.PluginSecurityError) as ei:
        pl.load_plugin(outside, _actor("owner"), plugins_dir=plugins_dir,
                       log_file=log)
    assert ei.value.status_code == 403
    assert "路径穿越" in str(ei.value)
    # 相对路径 ".." 越界
    with pytest.raises(pl.PluginSecurityError):
        pl.load_plugin("../evil/plug/plugin.yaml", _actor("owner"),
                       plugins_dir=plugins_dir, log_file=log)
    assert pl.list_loaded() == []
    assert "plugin.load_denied" in _audit_actions(log)


def test_entry_path_traversal_rejected(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    escape = tmp_path / "escape.py"
    escape.write_text("def register(m):\n    return {'escaped': True}\n",
                      encoding="utf-8")
    _make_plugin(plugins_dir, name="entry_evil",
                 overrides={"entry": "../escape.py"}, with_entry=False)
    with pytest.raises(pl.PluginSecurityError) as ei:
        pl.load_plugin("entry_evil/plugin.yaml", _actor("owner"),
                       plugins_dir=plugins_dir, log_file=log)
    assert ei.value.status_code == 403
    assert "路径穿越" in str(ei.value)
    assert pl.list_loaded() == []


def test_symlink_escape_rejected(tmp_path):
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    log = tmp_path / "beacon.log"
    outside = _make_plugin(tmp_path / "outside", name="link_plugin",
                           subdir="plug")
    link = plugins_dir / "link_plugin"
    try:
        link.symlink_to(outside.parent, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不支持符号链接")
    with pytest.raises(pl.PluginSecurityError):
        pl.load_plugin("link_plugin/plugin.yaml", _actor("owner"),
                       plugins_dir=plugins_dir, log_file=log)
    assert pl.list_loaded() == []


# ---------- 加载失败不中断进程 ----------

def test_load_failures_do_not_crash_process(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    # 1) 语法错误 2) 导入期抛异常 3) register 抛异常 4) 无入口文件
    _make_plugin(plugins_dir, name="syntax_bad", code="def broken(:\n")
    _make_plugin(plugins_dir, name="import_bad",
                 code="raise RuntimeError('boom at import')\n")
    _make_plugin(plugins_dir, name="register_bad",
                 code="def register(m):\n    raise ValueError('bad register')\n")
    _make_plugin(plugins_dir, name="no_entry", with_entry=False)

    results = []
    for name in ("syntax_bad", "import_bad", "register_bad", "no_entry"):
        res = pl.load_plugin(f"{name}/plugin.yaml", _actor("member"),
                             plugins_dir=plugins_dir, log_file=log)
        results.append(res)
        assert res["ok"] is False and res["loaded"] is False
        assert res.get("error")
    assert len(results) == 4
    assert [r["name"] for r in pl.list_loaded() if r["name"]] == []
    assert "no_entry" not in sys.modules
    assert _audit_actions(log).count("plugin.load_failed") == 4

    # 进程仍可用：随后合法插件照常加载成功
    _make_plugin(plugins_dir, name="good_after_bad")
    good = pl.load_plugin("good_after_bad/plugin.yaml", _actor("member"),
                          plugins_dir=plugins_dir, log_file=log)
    assert good["ok"] is True
    assert [r["name"] for r in pl.list_loaded()] == ["good_after_bad"]


def test_missing_manifest_returns_failure_dict(tmp_path):
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    log = tmp_path / "beacon.log"
    res = pl.load_plugin("ghost/plugin.yaml", _actor("owner"),
                         plugins_dir=plugins_dir, log_file=log)
    assert res["ok"] is False and res["loaded"] is False
    assert "plugin.load_failed" in _audit_actions(log)


# ---------- list_loaded / 重载 ----------

def test_list_loaded_sorted_clear_and_reload(tmp_path):
    plugins_dir = tmp_path / "plugins"
    log = tmp_path / "beacon.log"
    for name in ("zeta_plugin", "alpha_plugin"):
        _make_plugin(plugins_dir, name=name)
        assert pl.load_plugin(f"{name}/plugin.yaml", _actor("member"),
                              plugins_dir=plugins_dir, log_file=log)["ok"]
    assert [r["name"] for r in pl.list_loaded()] == ["alpha_plugin",
                                                     "zeta_plugin"]
    # 重载同名插件不产生重复记录
    reloaded = pl.load_plugin("alpha_plugin/plugin.yaml", _actor("member"),
                              plugins_dir=plugins_dir, log_file=log)
    assert reloaded["ok"] is True
    assert [r["name"] for r in pl.list_loaded()] == ["alpha_plugin",
                                                     "zeta_plugin"]
    pl.clear_loaded()
    assert pl.list_loaded() == []


# ---------- 反证：去掉权限核验，测试必须红 ----------

def test_counterproof_remove_permission_check_turns_red(tmp_path, monkeypatch):
    def _viewer_load_rejected(base: Path) -> bool:
        pl.clear_loaded()
        plugins_dir = base / "plugins"
        log = base / "beacon.log"
        _make_plugin(plugins_dir, name="demo_plugin")
        try:
            pl.load_plugin("demo_plugin/plugin.yaml", _actor("viewer"),
                           plugins_dir=plugins_dir, log_file=log)
        except pl.PluginPermissionError:
            return True
        return False

    # 基线：权限核验存在，viewer 越权加载必拒（绿）
    assert _viewer_load_rejected(tmp_path / "ok") is True

    # 反证：把权限核验换成恒允许（等于拆掉权限核验）→ 越权加载被放行，断言必红
    monkeypatch.setattr(
        pl.pc, "check_plugin_permissions",
        lambda *a, **k: {"allow": True, "decision": "allow", "reason": "bypassed",
                         "denied_actions": [], "decisions": {}})
    with pytest.raises(AssertionError):
        assert _viewer_load_rejected(tmp_path / "bad") is True