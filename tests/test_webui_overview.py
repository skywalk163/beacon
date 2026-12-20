# -*- coding: utf-8 -*-
"""T-1144 灯台控制台 · 总览驾驶舱与前端外壳测试。

硬验收：
- /console 含八视图导航，每个 hash 对应一个视图模块；
- node --check app.js 与 views/overview.js → exit 0；
- 驾驶舱五个区块均有 data-field 数据绑定点，无硬编码假数据；
- 未登录访问 /console 重定向登录；
- 反证：删掉一个导航入口，测试必须红。
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import console_auth as auth  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import webui  # noqa: E402

TOKENS = {"alice": "tok-alice-SUPERSECRET-0001"}
VIEWS = ["overview", "goals", "approvals", "dispatch",
         "cards", "knowledge", "nights", "compliance"]
NODE = shutil.which("node")


def _env():
    return {"BEACON_CONSOLE_TOKENS": json.dumps(TOKENS, ensure_ascii=False)}


def _app(tmp_path):
    return webui.ConsoleApp(
        org_model=copy.deepcopy(org_mod.load_org_config()),
        sessions=auth.SessionStore(),
        log_file=str(tmp_path / "beacon.log"), env=_env(),
        root=tmp_path)


def _sid_for(app, actor_id):
    actor = auth.resolve_actor(actor_id, app.model())
    assert actor is not None
    return app.sessions.create(actor)


def test_console_unauthenticated_redirects(tmp_path):
    app = _app(tmp_path)
    status, headers, _text = app.handle("GET", "/console")
    assert status == 302 and headers.get("Location") == "/login"


def test_console_renders_eight_view_nav(tmp_path):
    app = _app(tmp_path)
    sid = _sid_for(app, "alice")
    status, _headers, page = app.handle(
        "GET", "/console", headers={"Cookie": f"{auth.SESSION_COOKIE}={sid}"})
    assert status == 200
    # 反证：删掉任一导航入口，本循环必红
    for view in VIEWS:
        assert f'href="#{view}"' in page, view
        assert f'data-view="{view}"' in page, view
    assert 'id="identity-bar"' in page
    assert 'id="view-slot"' in page


def test_dashboard_has_five_blocks_with_data_fields(tmp_path):
    app = _app(tmp_path)
    sid = _sid_for(app, "alice")
    _status, _headers, page = app.handle(
        "GET", "/console", headers={"Cookie": f"{auth.SESSION_COOKIE}={sid}"})
    blocks = ["night", "cards", "cost", "compliance", "shadow"]
    for block in blocks:
        assert f'data-block="{block}"' in page, block
    for field in (
            "night.phase", "night.ok", "night.claimed", "night.done",
            "night.failed", "cards.total", "cards.running", "cards.done",
            "cards.failed", "cost.tokens_total", "cost.shadow_entries",
            "cost.over_limit", "compliance.approval_ok",
            "compliance.circuit_open", "shadow.auto_mode", "shadow.phase",
            "shadow.entries"):
        assert f'data-field="{field}"' in page, field


def test_index_bindings_have_no_hardcoded_fake_data(tmp_path):
    app = _app(tmp_path)
    sid = _sid_for(app, "alice")
    _status, _headers, page = app.handle(
        "GET", "/console", headers={"Cookie": f"{auth.SESSION_COOKIE}={sid}"})
    import re
    for match in re.finditer(r'data-field="([^"]+)">([^<]*)</', page):
        field, value = match.group(1), match.group(2).strip()
        assert value in ("-", ""), f"{field} 硬编码了假数据：{value!r}"


def test_static_assets_and_view_module_served(tmp_path):
    app = _app(tmp_path)
    for path, marker in (("/static/app.js", "BeaconConsole"),
                         ("/static/views/overview.js", "BeaconViews.overview"),
                         ("/static/style.css", "dashboard-grid")):
        status, headers, body = app.handle("GET", path)
        assert status == 200, path
        if path.endswith(".js"):
            assert "javascript" in headers.get("Content-Type", ""), path
        else:
            assert "text/css" in headers.get("Content-Type", ""), path
        assert marker in body, path


@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_js_syntax_passes_node_check():
    for rel in ("beacon/webui/app.js", "beacon/webui/views/overview.js"):
        proc = subprocess.run([NODE, "--check", str(ROOT / rel)],
                              capture_output=True, text=True)
        assert proc.returncode == 0, f"{rel}: {proc.stderr}"


@pytest.mark.skipif(NODE is None, reason="node 不可用")
def test_overview_build_bindings_structure():
    script = r"""
global.window = {};
const fs = require('fs');
const vm = require('vm');
const path = process.argv[1];
vm.runInThisContext(fs.readFileSync(path, 'utf8'));
const build = window.BeaconViews.overview.buildBindings;
const sample = {
  night: {phase: 'done', ok: true},
  progress: {claimed: 5, done: 4, failed: 1},
  cards: {total: 9, by_state: {running: 2, done: 6, failed: 1}},
  circuit: {open: false, auto_mode: true},
  compliance: {dimensions: {
    cost: {ledger: {tokens_total: 1234},
           shadow_log: {entries: 7, over_limit_count: 1}},
    approval_chain: {ok: true}
  }}
};
const out = build(sample);
const missing = build({});
process.stdout.write(JSON.stringify({out, missing}, (k, v) =>
  v === undefined ? null : v));
"""
    proc = subprocess.run(
        [NODE, "-e", script, str(ROOT / "beacon/webui/views/overview.js")],
        capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    out = data["out"]
    assert out["night.phase"] == "done"
    assert out["night.ok"] is True
    assert out["night.claimed"] == 5
    assert out["cards.total"] == 9
    assert out["cards.running"] == 2
    assert out["cost.tokens_total"] == 1234
    assert out["compliance.approval_ok"] is True
    assert out["shadow.auto_mode"] is True
    # 缺测必须是 null，不是 0
    for key, value in data["missing"].items():
        assert value is None, key
