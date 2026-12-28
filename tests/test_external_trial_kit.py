# -*- coding: utf-8 -*-
"""T-1335 · 真人外部试测包测试（只读自检脚本 + 文档齐备 + 无伪造事实）。

覆盖：
- 三份文档齐备（试测手册 / 反馈模板 / 邀请文案）且覆盖关键步骤与安全边界；
- 文档与脚本不含真实 token 形态、不含「已试测通过」类未发生事实；
- external_trial_check.py 对 fake server：健康 200 全通过 / 503 失败给可读原因 / 连接拒绝失败；
- 空白台账模板字段齐全、status=pending_human_trial；
- 默认只读不落盘；--ledger-out 写模板且不覆盖已存在非空文件；
- 脚本不打印凭据、不写配置。
"""
from __future__ import annotations

import json
import re
import socket
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SCRIPTS))

import external_trial_check as etc  # noqa: E402

DOC_TRIAL = ROOT / "docs" / "external-trial" / "试测手册.md"
DOC_FEEDBACK = ROOT / "docs" / "external-trial" / "反馈模板.md"
DOC_INVITE = ROOT / "docs" / "external-trial" / "邀请文案.md"
DOC_LEDGER = ROOT / "docs" / "external-trial" / "试测台账.md"

# 真实 token 形态（命中即失败）：hv_/sk-/ghp_/Bearer 后跟长串、token=<字面值>
TOKEN_PATTERNS = [
    re.compile(r"\bhv_[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{12,}"),
    re.compile(r"\btoken\s*=\s*[A-Za-z0-9._-]{8,}"),
]
FORBIDDEN_CLAIMS = ("已试测通过", "试测已通过", "已通过试测", "测试已通过")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# 文档齐备与边界
# --------------------------------------------------------------------------

@pytest.mark.parametrize("path", [DOC_TRIAL, DOC_FEEDBACK, DOC_INVITE, DOC_LEDGER])
def test_docs_exist_and_nonempty(path: Path) -> None:
    assert path.is_file(), f"缺交付文档：{path}"
    text = _read(path)
    assert len(text.strip()) >= 300, f"文档过短：{path}"


def test_trial_manual_covers_steps_and_boundaries() -> None:
    text = _read(DOC_TRIAL)
    for token in ("目标与非目标", "环境", "凭据", "30–45 分钟",
                  "登录", "总览驾驶舱", "建目标", "看分解", "审批",
                  "夜跑", "影子期", "合规驾驶舱", "我的应用",
                  "预期结果", "观察点", "停止条件", "安全边界",
                  "127.0.0.1", "BEACON_CONSOLE_TOKENS", "不对外网暴露"):
        assert token in text, f"试测手册缺关键内容：{token}"
    # 9 个 hash 视图与真实控制台一致
    for view in ("#overview", "#goals", "#approvals", "#dispatch",
                 "#cards", "#knowledge", "#nights", "#compliance", "#apps"):
        assert view in text, f"试测手册缺真实视图：{view}"
    # 如实声明：试测待真人执行、尚未完成
    assert "试测待真人执行" in text
    assert "尚未" in text


def test_feedback_template_covers_structured_fields() -> None:
    text = _read(DOC_FEEDBACK)
    for token in ("化名", "1–5", "耗时", "卡住", "卡点原话",
                  "信任与安全顾虑", "最想要的功能", "是否愿意继续试用",
                  "是否愿意推荐", "记录", "待填"):
        assert token in text, f"反馈模板缺字段：{token}"
    # 反馈表空白、不预填结论
    assert "试测待真人执行" in text


def test_invite_copy_has_positioning_duration_and_public_links() -> None:
    text = _read(DOC_INVITE)
    for token in ("独立创业者", "超级个体", "30–45 分钟",
                  "https://quye.com", "https://ai.quye.com",
                  "https://github.com/skywalk163/beacon",
                  "https://hiveteam.quye.com"):
        assert token in text, f"邀请文案缺内容：{token}"
    # 不泄露内网信息
    assert "192.168." not in text
    assert "127.0.0.1" not in text


@pytest.mark.parametrize("path", [DOC_TRIAL, DOC_FEEDBACK, DOC_INVITE, DOC_LEDGER,
                                  SCRIPTS / "external_trial_check.py"])
def test_no_real_token_shapes(path: Path) -> None:
    text = _read(path)
    for pat in TOKEN_PATTERNS:
        hit = pat.search(text)
        assert hit is None, f"{path.name} 出现疑似真实 token：{hit.group(0)[:12]}..."


@pytest.mark.parametrize("path", [DOC_TRIAL, DOC_FEEDBACK, DOC_INVITE])
def test_docs_do_not_claim_trial_done(path: Path) -> None:
    text = _read(path)
    for claim in FORBIDDEN_CLAIMS:
        assert claim not in text, f"{path.name} 含未发生事实：{claim}"


# --------------------------------------------------------------------------
# fake server
# --------------------------------------------------------------------------

class _FakeHandler(BaseHTTPRequestHandler):
    mode = "healthy"

    def do_GET(self):  # noqa: N802
        if self.mode == "503":
            self._send(503, "text/plain; charset=utf-8", "service unavailable")
            return
        route = self.path.split("?", 1)[0]
        if route == "/":
            self._send(200, "text/html; charset=utf-8",
                       "<!doctype html><h1>灯台控制台</h1><a href='/login'>登录</a>")
        elif route == "/login":
            self._send(200, "text/html; charset=utf-8",
                       "<!doctype html><form method='post' action='/login'>登录</form>")
        elif route == "/static/index.html":
            self._send(200, "text/html; charset=utf-8",
                       "<!doctype html><nav id='console-nav'>灯台控制台</nav>")
        elif route == "/api/overview":
            self._send(401, "application/json; charset=utf-8",
                       json.dumps({"reason": "未登录"}))
        elif route == "/console":
            self._send(302, "text/html; charset=utf-8", "",
                       extra={"Location": "/login"})
        elif route == "/static/app.js":
            self._send(200, "application/javascript; charset=utf-8", "// app")
        else:
            self._send(404, "text/plain; charset=utf-8", "not found")

    def _send(self, status: int, ctype: str, body: str,
              extra: dict | None = None) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def _serve(mode: str = "healthy"):
    handler = type("Handler", (_FakeHandler,), {"mode": mode})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------
# 脚本行为
# --------------------------------------------------------------------------

def test_check_healthy_fake_server_passes() -> None:
    srv, base = _serve("healthy")
    try:
        res = etc.check_console(base, timeout=3.0)
        assert res["ok"] is True, res
        assert res["read_only"] is True
        assert res["status"] == "reachable"
        assert res["reasons"] == []
        names = [c["name"] for c in res["checks"]]
        assert names == ["reachable", "login_page", "console_shell",
                         "auth_gate_api", "auth_gate_console"]
        assert all(c["ok"] for c in res["checks"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_check_503_fails_with_readable_reason() -> None:
    srv, base = _serve("503")
    try:
        res = etc.check_console(base, timeout=3.0)
        assert res["ok"] is False
        assert res["status"] == "blocked"
        assert res["reasons"], "失败必须给出原因"
        assert any("503" in r or "服务未就绪" in r for r in res["reasons"]), res
        assert any("服务异常" in r or "未就绪" in r for r in res["reasons"])
        # 原因可读、非空、不暴露凭据
        joined = "\n".join(res["reasons"])
        assert "Cookie" not in joined and "token" not in joined.lower()
    finally:
        srv.shutdown()
        srv.server_close()


def test_check_connection_refused_fails_readable() -> None:
    port = _free_port()
    res = etc.check_console(f"http://127.0.0.1:{port}", timeout=1.0)
    assert res["ok"] is False
    assert res["reasons"]
    assert any("不可达" in r or "连接" in r for r in res["reasons"]), res


def test_check_missing_login_page_fails() -> None:
    class _NoLogin(_FakeHandler):
        def do_GET(self):  # noqa: N802
            if self.path.split("?", 1)[0] == "/login":
                self._send(404, "text/plain; charset=utf-8", "missing")
                return
            super().do_GET()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _NoLogin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        res = etc.check_console(base, timeout=3.0)
        assert res["ok"] is False
        assert any("login_page" in r and "404" in r
                   for r in res["reasons"]), res
    finally:
        srv.shutdown()
        srv.server_close()


def test_main_json_exit_codes(capsys) -> None:
    srv, base = _serve("healthy")
    try:
        rc = etc.main(["--base-url", base, "--timeout", "3", "--json"])
        out = capsys.readouterr().out
        assert rc == 0
        data = json.loads(out)
        assert data["ok"] is True
        assert "read_only" in out and "Cookie" not in out
    finally:
        srv.shutdown()
        srv.server_close()

    srv, base = _serve("503")
    try:
        rc = etc.main(["--base-url", base, "--timeout", "3", "--json"])
        out = capsys.readouterr().out
        assert rc == 1
        data = json.loads(out)
        assert data["ok"] is False
        assert data["reasons"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_bad_base_url_exit_code_2(capsys) -> None:
    assert etc.main(["--base-url", "ftp://example.com"]) == 2
    assert etc.main(["--timeout", "0"]) == 2


# --------------------------------------------------------------------------
# 台账模板
# --------------------------------------------------------------------------

def test_ledger_template_fields_complete_and_pending() -> None:
    tpl = etc.ledger_template("http://127.0.0.1:8080")
    assert tpl["schema"] == "beacon.external_trial.v1"
    assert tpl["status"] == "pending_human_trial"
    assert tpl["tester"]["alias"] == ""
    assert tpl["started_at"] == "" and tpl["finished_at"] == ""
    assert tpl["duration_minutes"] is None
    assert tpl["environment"]["base_url"] == "http://127.0.0.1:8080"
    ids = [s["id"] for s in tpl["steps"]]
    assert ids == ["entry", "login", "overview", "goal",
                   "decompose_dispatch", "approve", "night_shadow",
                   "compliance", "apps", "feedback"]
    for step in tpl["steps"]:
        assert step["done"] is None and step["minutes"] is None
        assert step["stuck"] is None and step["stuck_quote"] == ""
    for key in ("usability_1_5", "overview_clarity_1_5", "pipeline_clarity_1_5",
                "compliance_trust_1_5", "apps_willingness_1_5",
                "overall_satisfaction_1_5"):
        assert tpl["scores"][key] is None
    assert tpl["willing_retry"] is None
    assert tpl["willing_recommend_0_10"] is None
    assert tpl["security_concerns"] == []
    assert tpl["wanted_features"] == []
    # 不伪造结论
    dumped = json.dumps(tpl, ensure_ascii=False)
    assert "已试测通过" not in dumped
    assert "passed" not in dumped.lower().replace("pending_human_trial", "")


def test_cli_default_run_is_read_only(tmp_path, monkeypatch, capsys) -> None:
    srv, base = _serve("healthy")
    monkeypatch.chdir(tmp_path)
    try:
        rc = etc.main(["--base-url", base, "--timeout", "3"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "通过" in out
        assert list(tmp_path.iterdir()) == [], "默认不得写任何文件"
    finally:
        srv.shutdown()
        srv.server_close()


def test_ledger_out_writes_template_and_refuses_overwrite(tmp_path, capsys) -> None:
    srv, base = _serve("healthy")
    target = tmp_path / "ledger.json"
    try:
        rc = etc.main(["--base-url", base, "--timeout", "3",
                       "--ledger-out", str(target)])
        assert rc == 0
        assert target.is_file()
        data = json.loads(_read(target))
        assert data["status"] == "pending_human_trial"
        assert [s["id"] for s in data["steps"]][0] == "entry"
        assert data["scores"]["usability_1_5"] is None

        # 模拟真人已填写：再次写模板必须拒绝，不得覆盖
        data["status"] = "filled_by_human"
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        rc2 = etc.main(["--base-url", base, "--timeout", "3",
                        "--ledger-out", str(target)])
        assert rc2 == 2
        assert json.loads(_read(target))["status"] == "filled_by_human"
        err = capsys.readouterr().err
        assert "拒绝覆盖" in err
    finally:
        srv.shutdown()
        srv.server_close()


# --------------------------------------------------------------------------
# 只读/无凭据静态守卫
# --------------------------------------------------------------------------

def test_script_is_get_only_and_never_prints_credentials() -> None:
    src = _read(SCRIPTS / "external_trial_check.py")
    assert 'method="GET"' in src
    assert '"POST"' not in src
    assert "Authorization" not in src
    assert "Set-Cookie" not in src
    # 不读取环境变量里的 token（BEACON_CONSOLE_TOKENS 只在文档中出现）
    assert "BEACON_CONSOLE_TOKENS" not in src
    assert "os.environ" not in src


# --------------------------------------------------------------------------
# T-1349：试测台账（真人未执行时保持 pending_human_trial，不伪造结果）
# --------------------------------------------------------------------------

def test_trial_ledger_keeps_pending_and_records_blocker() -> None:
    text = _read(DOC_LEDGER)
    assert "pending_human_trial" in text
    assert "试测次数" in text
    assert "阻塞原因" in text
    assert "待填" in text
    assert ("未执行" in text) or ("待真人执行" in text)
    # 不得出现任何未发生的通过结论
    for claim in FORBIDDEN_CLAIMS:
        assert claim not in text, f"台账含未发生事实：{claim}"
    # 状态不得被写成已完成
    assert "| 状态码 | `completed`" not in text
    assert "| 状态码 | completed" not in text
    # 自检记录必须明确区分「不是真人试测」
    assert "不是真人试测" in text
    assert "external_trial_check.py" in text


def test_trial_manual_points_to_ledger_and_pending_status() -> None:
    text = _read(DOC_TRIAL)
    assert "试测台账.md" in text
    assert "pending_human_trial" in text
    # 手册仍不得声称真人试测已完成
    for claim in FORBIDDEN_CLAIMS:
        assert claim not in text, f"试测手册含未发生事实：{claim}"