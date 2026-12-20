# -*- coding: utf-8 -*-
"""灯台 Beacon · 真服务连通性预检 tests。

覆盖：五类探针、token 缺失/不可达明确报错、脱敏、只读零写副作用。
全部用注入探针（hive_runner / http_get），不连真服务。
"""
import json
import sys
import urllib.error
from pathlib import Path
from urllib.error import URLError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from beacon import preflight  # noqa: E402


class _Completed:
    def __init__(self, rc, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _HiveRunner:
    def __init__(self, rc=0, out=None, err="", exc=None):
        self.rc = rc
        self.out = json.dumps([{"id": "T-0959", "state": "ready"}],
                              ensure_ascii=False) if out is None else out
        self.err = err
        self.exc = exc
        self.calls = []

    def __call__(self, cmd, cwd, timeout=60.0):
        self.calls.append({"cmd": list(cmd), "cwd": str(cwd),
                           "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        return _Completed(self.rc, self.out, self.err)


class _Http:
    """按 URL 子串分发响应；未命中走默认健康响应。"""

    def __init__(self, responses=None, raises=None):
        self.responses = dict(responses or {})
        self.raises = dict(raises or {})
        self.urls = []

    def __call__(self, url, timeout=5.0, headers=None):
        self.urls.append(url)
        for key, exc in self.raises.items():
            if key in url:
                raise exc
        for key, value in self.responses.items():
            if key in url:
                return value
        if url.endswith("/health"):
            return 200, json.dumps({"status": "ok"})
        if url.endswith("/api/status"):
            return 200, json.dumps({"tasks": []})
        if url.endswith("/api/v1/version"):
            return 200, json.dumps({"version": "1.24.2"})
        return 200, "{}"


def _env(**extra):
    env = {
        preflight.LIGHTMEM_TOKEN_ENV: "lm-secret-value-1234567890",
        preflight.HARNESS_TOKEN_ENV: "hh-secret-value-0987654321",
    }
    env.update(extra)
    return env


@pytest.fixture()
def hive_dir(tmp_path):
    d = tmp_path / "hive"
    d.mkdir()
    (d / "hive.py").write_text("# fake hive cli\n", encoding="utf-8")
    return d


# -- 五类探针全绿 ---------------------------------------------------------

def test_run_preflight_all_ok(hive_dir, tmp_path):
    runner = _HiveRunner()
    http = _Http()
    report = preflight.run_preflight(
        {"hive_dir": str(hive_dir)}, root=tmp_path, env=_env(),
        hive_runner=runner, http_get=http)

    assert report["ok"] is True
    assert report["failed"] == []
    assert report["missing_tokens"] == []
    names = [p["name"] for p in report["probes"]]
    assert names == ["hive", "lightmem", "lightharness", "hiveteam", "gitea"]
    assert all(p["ok"] for p in report["probes"])

    # hive 探针走 status --json
    assert len(runner.calls) == 1
    cmd = runner.calls[0]["cmd"]
    assert "status" in cmd and "--json" in cmd
    assert str(hive_dir / "hive.py") in cmd

    # 四个 HTTP 探针命中正确端点
    urls = "\n".join(http.urls)
    assert "192.168.0.88:18443/health" in urls
    assert "127.0.0.1:60270/health" in urls
    assert "192.168.0.88:8787/api/status" in urls
    assert "192.168.1.5:3000/api/v1/version" in urls

    by_name = {p["name"]: p for p in report["probes"]}
    assert by_name["lightmem"]["token"] == "present"
    assert by_name["lightharness"]["token"] == "present"
    assert by_name["hive"]["token"] == "not_required"
    assert by_name["hiveteam"]["token"] == "not_required"
    assert by_name["gitea"]["token"] == "not_required"


def test_report_and_text_never_leak_token_values(hive_dir, tmp_path):
    env = _env()
    report = preflight.run_preflight(
        {"hive_dir": str(hive_dir)}, root=tmp_path, env=env,
        hive_runner=_HiveRunner(), http_get=_Http())
    dumped = json.dumps(report, ensure_ascii=False)
    text = preflight.format_report(report)
    for secret in (env[preflight.LIGHTMEM_TOKEN_ENV],
                   env[preflight.HARNESS_TOKEN_ENV]):
        assert secret not in dumped
        assert secret not in text
    assert "token=已配置" in text


def test_format_report_lists_all_probes(hive_dir, tmp_path):
    report = preflight.run_preflight(
        {"hive_dir": str(hive_dir)}, root=tmp_path, env=_env(),
        hive_runner=_HiveRunner(), http_get=_Http())
    text = preflight.format_report(report)
    assert "灯台 preflight：通过（5/5）" in text
    for name in ("hive", "lightmem", "lightharness", "hiveteam", "gitea"):
        assert name in text


# -- 不可达 / 失败明确报错 -------------------------------------------------

def test_hive_unreachable_reports_explicit_error(tmp_path):
    runner = _HiveRunner(rc=1, out="", err="hive 协调仓不可用")
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=_env(),
        hive_runner=runner, http_get=_Http())
    assert report["ok"] is False
    assert report["failed"] == ["hive"]
    probe = report["probes"][0]
    assert probe["name"] == "hive" and probe["ok"] is False
    assert "exit_1" in probe["error"]
    assert "hive 协调仓不可用" in probe["detail"]


def test_hive_runner_exception_is_unreachable(tmp_path):
    runner = _HiveRunner(exc=OSError("spawn failed"))
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=_env(),
        hive_runner=runner, http_get=_Http())
    assert report["ok"] is False
    assert report["failed"] == ["hive"]
    assert "unreachable" in report["probes"][0]["error"]


def test_hive_invalid_json_fails(tmp_path):
    runner = _HiveRunner(out="not json")
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=_env(),
        hive_runner=runner, http_get=_Http())
    assert report["ok"] is False
    assert "invalid_json" in report["probes"][0]["error"]


@pytest.mark.parametrize("probe_name,url_key", [
    ("lightmem", "18443"),
    ("lightharness", "60270"),
    ("hiveteam", "8787"),
    ("gitea", "3000"),
])
def test_http_probe_unreachable(probe_name, url_key, tmp_path):
    http = _Http(raises={url_key: URLError("connection refused")})
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=_env(),
        probes=[probe_name], http_get=http)
    assert report["ok"] is False
    assert report["failed"] == [probe_name]
    probe = report["probes"][0]
    assert probe["ok"] is False and probe["reachable"] is False
    assert "unreachable" in probe["error"]
    assert "connection refused" in probe["detail"]


@pytest.mark.parametrize("probe_name,url_key", [
    ("lightmem", "18443"),
    ("lightharness", "60270"),
    ("hiveteam", "8787"),
    ("gitea", "3000"),
])
def test_http_probe_non_2xx(probe_name, url_key, tmp_path):
    http = _Http(responses={url_key: (500, "boom")})
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=_env(),
        probes=[probe_name], http_get=http)
    assert report["ok"] is False
    probe = report["probes"][0]
    assert "http_500" in probe["error"]
    assert probe["reachable"] is False


def test_http_probe_invalid_json(tmp_path):
    http = _Http(responses={"18443": (200, "<html>not json</html>")})
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=_env(),
        probes=["lightmem"], http_get=http)
    assert report["ok"] is False
    assert "invalid_json" in report["probes"][0]["error"]


def test_http_error_code_attached(tmp_path):
    err = urllib.error.HTTPError("http://x/health", 503, "busy", {}, None)
    http = _Http(raises={"18443": err})
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=_env(),
        probes=["lightmem"], http_get=http)
    assert report["failed"] == ["lightmem"]
    assert "http_503" in report["probes"][0]["error"]


# -- token 缺失明确报错 ----------------------------------------------------

def test_missing_harness_token_fails_explicitly(tmp_path):
    env = {preflight.LIGHTMEM_TOKEN_ENV: "lm-secret-value-1234567890"}
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=env,
        hive_runner=_HiveRunner(), http_get=_Http())
    assert report["ok"] is False
    assert report["failed"] == ["lightharness"]
    assert report["missing_tokens"] == [preflight.HARNESS_TOKEN_ENV]
    probe = next(p for p in report["probes"] if p["name"] == "lightharness")
    # 服务本身可达，但 token 缺失仍判失败并明确报错
    assert probe["reachable"] is True
    assert probe["ok"] is False
    assert probe["token"] == "missing"
    assert "token_missing" in probe["error"]
    assert preflight.HARNESS_TOKEN_ENV in probe["error"]


def test_missing_both_tokens_lists_both(tmp_path):
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env={},
        hive_runner=_HiveRunner(), http_get=_Http())
    assert report["ok"] is False
    assert set(report["failed"]) == {"lightmem", "lightharness"}
    assert set(report["missing_tokens"]) == {
        preflight.LIGHTMEM_TOKEN_ENV, preflight.HARNESS_TOKEN_ENV}


def test_ensure_ready_raises_with_failed_probe_names(tmp_path):
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env={},
        hive_runner=_HiveRunner(), http_get=_Http())
    with pytest.raises(preflight.PreflightError) as info:
        preflight.ensure_ready(report)
    message = str(info.value)
    assert "lightmem" in message and "lightharness" in message
    assert preflight.LIGHTMEM_TOKEN_ENV in message


def test_ensure_ready_passes_ok_report():
    report = {"ok": True, "probes": [], "failed": [],
              "missing_tokens": []}
    assert preflight.ensure_ready(report) is report


# -- 只读、无写副作用 -------------------------------------------------------

def test_preflight_has_no_write_side_effects(hive_dir, tmp_path):
    root = tmp_path / "beacon-root"
    root.mkdir()
    (root / "goals").mkdir()
    (root / "goals" / "G-0001-x.md").write_text(
        "---\nid: G-0001\ntitle: x\n---\nbody\n", encoding="utf-8")
    before = {str(p.relative_to(root)): p.read_bytes()
              for p in root.rglob("*") if p.is_file()}
    report = preflight.run_preflight(
        {"hive_dir": str(hive_dir)}, root=root, env=_env(),
        hive_runner=_HiveRunner(), http_get=_Http())
    assert report["ok"] is True
    after = {str(p.relative_to(root)): p.read_bytes()
             for p in root.rglob("*") if p.is_file()}
    assert after == before


# -- 配置与探针选择 --------------------------------------------------------

def test_probe_subset_and_unknown_probe(tmp_path):
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=_env(),
        probes=["gitea", "nope"], http_get=_Http())
    assert [p["name"] for p in report["probes"]] == ["gitea", "nope"]
    assert report["ok"] is False
    assert report["failed"] == ["nope"]
    assert "unknown_probe" in report["probes"][1]["error"]


def test_resolve_hive_dir_prefers_config_then_env(tmp_path):
    cfg_hive = tmp_path / "cfg-hive"
    cfg_hive.mkdir()
    assert preflight.resolve_hive_dir({"hive_dir": str(cfg_hive)},
                                      root=tmp_path, env={}) == cfg_hive
    env_hive = tmp_path / "env-hive"
    env_hive.mkdir()
    assert preflight.resolve_hive_dir(
        {}, root=tmp_path, env={"BEACON_HIVE_DIR": str(env_hive)}) == env_hive


def test_resolve_hive_dir_finds_sibling(tmp_path):
    sibling = tmp_path / "hive"
    sibling.mkdir()
    (sibling / "hive.py").write_text("# fake\n", encoding="utf-8")
    root = tmp_path / "beacon"
    root.mkdir()
    assert preflight.resolve_hive_dir({}, root=root, env={}) == sibling

# -- T-1026：LLM 网关兜底模式 -------------------------------------------------

def _gateway_env(**extra):
    env = _env(BEACON_LLM_KEY="gw-secret-key-abcdef123456",
               BEACON_LLM_MODEL="buddy/hy4flash-free",
               BEACON_LLM_URL="http://127.0.0.1:8326/v1")
    env.update(extra)
    return env


class _RecordingHttp(_Http):
    """记录每次请求的 headers，便于断言 Bearer 与脱敏。"""

    def __init__(self, responses=None, raises=None):
        super().__init__(responses=responses, raises=raises)
        self.requests = []

    def __call__(self, url, timeout=5.0, headers=None):
        self.requests.append({"url": url, "headers": dict(headers or {})})
        return super().__call__(url, timeout=timeout, headers=headers)


def _gateway_models_response(models=("buddy/hy4flash-free", "other/model")):
    return 200, json.dumps({"object": "list", "data": [
        {"id": m, "object": "model"} for m in models]})


def test_harness_red_gateway_green_degrades_overall_ok(hive_dir, tmp_path):
    env = _gateway_env()
    env.pop(preflight.HARNESS_TOKEN_ENV, None)  # 无 harness token
    http = _RecordingHttp(responses={
        "8326": _gateway_models_response(),
        # harness 端口不可达
    }, raises={"60270": URLError("connection refused")})
    report = preflight.run_preflight(
        {"hive_dir": str(hive_dir)}, root=tmp_path, env=env,
        hive_runner=_HiveRunner(), http_get=http)

    assert report["ok"] is True
    assert report["failed"] == []
    assert report["missing_tokens"] == []
    assert report["degraded"] is True
    assert report["degraded_probes"] == ["lightharness"]
    assert report["fallback"] == "llm_gateway"

    names = [p["name"] for p in report["probes"]]
    assert names == ["hive", "lightmem", "lightharness", "hiveteam",
                     "gitea", "llm_gateway"]
    assert report["checks"] == report["probes"]
    by_name = {p["name"]: p for p in report["probes"]}
    harness = by_name["lightharness"]
    assert harness["ok"] is True
    assert harness["degraded"] is True
    assert harness["fallback"] == "llm_gateway"
    assert "harness 不可达，分解走 LLM 网关兜底" in harness["detail"]
    assert harness["token"] == "not_required"
    gw = by_name["llm_gateway"]
    assert gw["ok"] is True and gw["reachable"] is True
    assert gw["model"] == "buddy/hy4flash-free"
    assert gw["model_found"] is True

    text = preflight.format_report(report)
    assert "通过（6/6，降级 1：lightharness）" in text
    assert "[DEG ]" in text
    assert "fallback=llm_gateway" in text

    # ensure_ready 放行 degraded 模式
    assert preflight.ensure_ready(report) is report

    # /models 带 Bearer，且密钥值/Authorization 不进报告
    gw_reqs = [r for r in http.requests if "8326" in r["url"]]
    assert len(gw_reqs) == 1 and gw_reqs[0]["url"].endswith("/v1/models")
    assert gw_reqs[0]["headers"].get("Authorization") == \
        "Bearer gw-secret-key-abcdef123456"
    dumped = json.dumps(report, ensure_ascii=False)
    for secret in ("gw-secret-key-abcdef123456", "Bearer "):
        assert secret not in dumped
        assert secret not in text


def test_harness_red_gateway_unconfigured_still_red(tmp_path):
    # 未配置 BEACON_LLM_MODEL：不启用 llm_gateway，harness 红仍整体红
    env = {preflight.LIGHTMEM_TOKEN_ENV: "lm-secret-value-1234567890"}
    http = _Http(raises={"60270": URLError("connection refused")})
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=env,
        hive_runner=_HiveRunner(), http_get=http)
    assert report["ok"] is False
    assert "lightharness" in report["failed"]
    assert report["missing_tokens"] == [preflight.HARNESS_TOKEN_ENV]
    assert report["degraded"] is False
    assert [p["name"] for p in report["probes"]] == list(
        preflight.PROBE_NAMES)
    with pytest.raises(preflight.PreflightError):
        preflight.ensure_ready(report)


def test_harness_red_gateway_unreachable_still_red(tmp_path):
    env = _gateway_env()
    env.pop(preflight.HARNESS_TOKEN_ENV, None)
    http = _Http(raises={
        "60270": URLError("connection refused"),
        "8326": URLError("gateway refused"),
    })
    report = preflight.run_preflight(
        {"hive_dir": str(tmp_path)}, root=tmp_path, env=env,
        hive_runner=_HiveRunner(), http_get=http)
    assert report["ok"] is False
    assert set(report["failed"]) == {"lightharness", "llm_gateway"}
    assert report["degraded"] is False
    gw = next(p for p in report["probes"] if p["name"] == "llm_gateway")
    assert gw["ok"] is False and gw["reachable"] is False
    harness = next(p for p in report["probes"] if p["name"] == "lightharness")
    assert harness["ok"] is False and harness["degraded"] is False
    with pytest.raises(preflight.PreflightError):
        preflight.ensure_ready(report)


def test_harness_green_unchanged_even_with_gateway(hive_dir, tmp_path):
    env = _gateway_env()
    http = _Http(responses={"8326": _gateway_models_response()})
    report = preflight.run_preflight(
        {"hive_dir": str(hive_dir)}, root=tmp_path, env=env,
        hive_runner=_HiveRunner(), http_get=http)
    assert report["ok"] is True
    assert report["degraded"] is False
    assert report["degraded_probes"] == []
    assert report["fallback"] is None
    harness = next(p for p in report["probes"] if p["name"] == "lightharness")
    assert harness["ok"] is True
    assert harness["degraded"] is False
    assert harness["fallback"] is None
    assert harness["token"] == "present"
    gw = next(p for p in report["probes"] if p["name"] == "llm_gateway")
    assert gw["ok"] is True
    text = preflight.format_report(report)
    assert "通过（6/6）" in text
    assert "降级" not in text


def test_llm_gateway_probe_reachable_and_model_not_listed(tmp_path):
    env = _gateway_env()
    http = _RecordingHttp(responses={
        "8326": _gateway_models_response(models=("only/other-model",))})
    probe = preflight.probe_llm_gateway({}, env=env, http_get=http)
    assert probe["name"] == "llm_gateway"
    assert probe["ok"] is True
    assert probe["reachable"] is True
    assert probe["models_count"] == 1
    assert probe["model_found"] is False
    assert "不在列表" in probe["detail"]
    assert "gw-secret-key-abcdef123456" not in json.dumps(
        probe, ensure_ascii=False)


def test_llm_gateway_probe_unreachable(tmp_path):
    env = _gateway_env()
    http = _Http(raises={"8326": URLError("connection refused")})
    probe = preflight.probe_llm_gateway({}, env=env, http_get=http)
    assert probe["ok"] is False
    assert probe["reachable"] is False
    assert "unreachable" in probe["error"]
    assert "gw-secret-key-abcdef123456" not in json.dumps(
        probe, ensure_ascii=False)


def test_llm_gateway_probe_missing_key_reports_without_secret(tmp_path):
    env = {
        "BEACON_LLM_MODEL": "buddy/hy4flash-free",
        "BEACON_LLM_KEY_FILE": str(tmp_path / "does-not-exist.key"),
    }
    probe = preflight.probe_llm_gateway({}, env=env, http_get=_Http())
    assert probe["ok"] is False
    assert probe["token"] == "missing"
    assert "token_missing" in probe["error"]
    assert probe["model_found"] is None
