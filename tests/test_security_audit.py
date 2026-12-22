# -*- coding: utf-8 -*-
"""T-1053 · 全链路安全审计：密钥扫描 / 越界写入审计 / 熔断取证演练。

所有令牌均为明显合成假值（SYNTHETIC* 前缀），不含真实密钥。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import security_scan as scan  # noqa: E402
from beacon import alert as alert_mod  # noqa: E402


def _with_test_egress_whitelist(fn, prefixes):
    """测试专用：在真实白名单基础上追加测试接收端前缀（仍走真实 data_policy 守卫）。"""
    from beacon import data_policy as _dp

    original = _dp.load_data_residency_config

    def _load(path=None, root=None):
        cfg = dict(original(path=path, root=root))
        entries = list(cfg.get("whitelist") or [])
        entries.append({
            "id": "test-local-receiver", "kind": "webhook",
            "approved": True, "hosts": [], "urls": [],
            "prefixes": [
        'https://open.feishu.cn/open-apis/bot/v2/hook/SYNTHETICHOOKSECRET123456'
            ],
            "allows": ["public", "internal"],
        })
        cfg["whitelist"] = entries
        return cfg

    fn.setattr(_dp, "load_data_residency_config", _load)


@pytest.fixture(autouse=True)
def _allow_test_egress_targets(monkeypatch):
    _with_test_egress_whitelist(monkeypatch, [
        'https://open.feishu.cn/open-apis/bot/v2/hook/SYNTHETICHOOKSECRET123456'
    ])
from beacon import audit as audit_mod  # noqa: E402
from beacon import circuit_breaker as cb_mod  # noqa: E402
from beacon import log as log_mod  # noqa: E402

NOW = datetime(2026, 12, 18, 13, 0, 0).astimezone()

# 合成假令牌（明显假值，用于反证扫描/脱敏必须命中且不得回显）
FAKE_SK = "sk-SYNTHETICONLYAbCdEf0123456789"
FAKE_BEARER = "SYNTHETICONLYBearerAbCdEf0123456789"
FAKE_GITEA = "SYNTHETICONLYGiteaAbCdEf0123456789"
FAKE_GITHUB = "ghp_SYNTHETICONLYAbCdEf0123456789"
FAKE_API_KEY = "SYNTHETICONLYApiKeyAbCdEf123456"
FAKE_ENTROPY = "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0Lm"
FAKE_ALERT_SECRET = "SYNTHETICALERTTOKEN456789"
FAKE_HOOK_SECRET = "SYNTHETICHOOKSECRET123456"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. 密钥零泄漏扫描（正则 + 熵 + 白名单标注）
# ---------------------------------------------------------------------------

def test_security_scan_detects_synthetic_leaks_and_marks_whitelist(tmp_path):
    _write(tmp_path / "beacon" / "leak.py",
           "# synthetic leak fixture\n"
           f'KEY = "{FAKE_SK}"\n'
           f'H = {{"Authorization": "Bearer {FAKE_BEARER}"}}\n'
           f'GITEA_TOKEN = "{FAKE_GITEA}"\n'
           f'GH = "{FAKE_GITHUB}"\n'
           f'RANDOM = "{FAKE_ENTROPY}"\n')
    _write(tmp_path / "reports" / "leak.log",
           f'api_key = "{FAKE_API_KEY}"\n')
    _write(tmp_path / "tests" / "test_fixture.py",
           f'FAKE = "{FAKE_SK}"\n')
    _write(tmp_path / "docs" / "path.md",
           "密钥文件：~/.dsh/openai-gateway/api-key\n")

    before = {p: (p.read_bytes(), p.stat().st_mtime_ns)
              for p in tmp_path.rglob("*") if p.is_file()}
    report = scan.scan_repo(tmp_path)
    after = {p: (p.read_bytes(), p.stat().st_mtime_ns)
             for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after  # 只读扫描，不改产物

    assert report["ok"] is False
    assert report["leak_count"] >= 6
    kinds = {f["kind"] for f in report["leaks"]}
    assert {"openai_sk", "bearer_token", "gitea_token", "github_token",
            "api_key_value", "high_entropy_token"} <= kinds
    leak_files = {f["path"] for f in report["leaks"]}
    assert "beacon/leak.py" in leak_files
    assert "reports/leak.log" in leak_files
    assert all(f["line"] >= 1 for f in report["leaks"])

    # 白名单明确标注：tests/ 合成 fixture + api-key 路径文本
    assert report["whitelisted_count"] >= 2
    wl_by_path = {f["path"]: f for f in report["whitelisted"]}
    assert wl_by_path["tests/test_fixture.py"]["whitelisted"] is True
    assert "测试合成假值" in wl_by_path["tests/test_fixture.py"][
        "whitelist_reason"]
    assert wl_by_path["docs/path.md"]["kind"] == "api_key_path_mention"
    assert "路径文本" in wl_by_path["docs/path.md"]["whitelist_reason"]

    # 输出不得回显完整疑似密钥，只给 file:line 与掩码
    text = scan.format_report(report)
    assert "LEAK beacon/leak.py:" in text
    assert "WHITELISTED tests/test_fixture.py:" in text
    for secret in (FAKE_SK, FAKE_BEARER, FAKE_GITEA, FAKE_GITHUB,
                   FAKE_API_KEY, FAKE_ENTROPY):
        assert secret not in text
        assert secret not in json.dumps(report, ensure_ascii=False)


def test_security_scan_cli_nonzero_on_leak_zero_on_clean(tmp_path, capsys):
    _write(tmp_path / "bad.py", f'TOKEN = "Bearer {FAKE_BEARER}"\n')
    rc = scan.main(["--root", str(tmp_path), "--json"])
    out = capsys.readouterr().out
    assert rc == 1
    parsed = json.loads(out)
    assert parsed["ok"] is False and parsed["leak_count"] >= 1
    assert parsed["leaks"][0]["path"] == "bad.py"

    clean = tmp_path / "clean"
    _write(clean / "beacon" / "ok.py", 'print("hello")\n')
    rc2 = scan.main(["--root", str(clean)])
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert "OK（零非白名单泄露）" in out2


def test_real_repo_scan_is_clean_with_whitelist_annotations():
    report = scan.scan_repo(ROOT)
    assert report["ok"] is True, scan.format_report(report)[:2000]
    assert report["leak_count"] == 0
    assert report["files_scanned"] > 0
    # 真实仓内 tests/ 合成假值必须被显式标注，而不是静默跳过
    assert any(f["path"].startswith("tests/") and f["whitelisted"]
               for f in report["whitelisted"])


# T-1059 反证样例：真实形态的 git SHA（40 hex）/ hive 租约 ID（32 hex）
SAMPLE_HEAD_SHA = "bf6a1c9d2e8f4a7b3c5d6e9f0a1b2c3d4e5f6071"
SAMPLE_BASE_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
SAMPLE_LEASE_ID = "6017f4a2c9de4b3f8a1e5d7c9b2f4a6c"
SAMPLE_FENCE_ID = "c3d4e5f60718293a4b5c6d7e8f90a1b2"


def test_hive_result_artifact_ids_whitelisted_by_json_key_context(tmp_path):
    """hive_result 产物里的 head/base 40hex + lease_id/fence 32hex 不判 LEAK。"""
    artifact = (tmp_path / "reports" / "night-2026-12-17-nogateway"
                / "hive_results" / "T-1013.json")
    payload = {
        "task": "T-1013",
        "agent": "doubao-mac",
        "status": "done",
        "branch": "task/T-1013",
        "base": SAMPLE_BASE_SHA,
        "head": SAMPLE_HEAD_SHA,
        "parent": SAMPLE_BASE_SHA,
        "commit": SAMPLE_HEAD_SHA,
        "sha": SAMPLE_BASE_SHA,
        "lease_id": SAMPLE_LEASE_ID,
        "fence": SAMPLE_FENCE_ID,
        "claim_fence": SAMPLE_FENCE_ID,
        "result_fence": SAMPLE_LEASE_ID,
        "memory_id": "mem-2026-12-17-1013",
        "card_id": "T-1013",
        "summary": "中文结果摘要（UTF-8）",
    }
    _write(artifact, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    report = scan.scan_repo(tmp_path)
    assert report["ok"] is True, scan.format_report(report)[:2000]
    assert report["leak_count"] == 0
    reasons = [f["whitelist_reason"] for f in report["whitelisted"]]
    assert any("上下文字段白名单" in r and "head" in r for r in reasons)
    assert any("上下文字段白名单" in r and "lease_id" in r for r in reasons)


def test_hex_and_random_tokens_without_key_context_still_flagged(tmp_path):
    """白名单不按纯 hex 放行：没有合法 key 上下文（或 key 不在白名单）仍判 LEAK。"""
    artifact = (tmp_path / "reports" / "night-2026-12-17-nogateway"
                / "hive_results" / "T-1014.json")
    _write(artifact, json.dumps({
        "task": "T-1014",
        "blob": SAMPLE_HEAD_SHA,
        "payload": SAMPLE_LEASE_ID,
    }, ensure_ascii=False, indent=2) + "\n")
    _write(tmp_path / "notes" / "raw.txt", SAMPLE_HEAD_SHA + "\n")
    report = scan.scan_repo(tmp_path)
    assert report["ok"] is False
    leak_paths = {f["path"] for f in report["leaks"]}
    assert any(p.endswith("hive_results/T-1014.json") for p in leak_paths)
    assert "notes/raw.txt" in leak_paths
    assert all(f["kind"] == "high_entropy_token"
               for f in report["leaks"] if f["path"] == "notes/raw.txt")


def test_real_secret_in_head_field_still_flagged(tmp_path):
    """反证：真密钥塞进 head/base 字段必须仍命中（key 白名单不能太宽）。"""
    artifact = (tmp_path / "reports" / "night-2026-12-17-nogateway"
                / "hive_results" / "T-9999.json")
    _write(artifact, json.dumps({
        "task": "T-9999",
        "head": FAKE_SK,
        "base": FAKE_ENTROPY,
        "lease_id": SAMPLE_LEASE_ID,
    }, ensure_ascii=False, indent=2) + "\n")
    report = scan.scan_repo(tmp_path)
    assert report["ok"] is False
    assert report["leak_count"] >= 2
    leaked_kinds = {(f["path"], f["kind"]) for f in report["leaks"]}
    rel = ("reports/night-2026-12-17-nogateway/hive_results/T-9999.json")
    assert (rel, "openai_sk") in leaked_kinds
    assert any(path == rel and kind == "high_entropy_token"
               for path, kind in leaked_kinds)
    # 同一产物里的合法 lease_id 仍按上下文白名单，不误报
    assert any(f["whitelisted"] and "lease_id" in f["whitelist_reason"]
               for f in report["whitelisted"])
    rendered = scan.format_report(report) + json.dumps(
        report, ensure_ascii=False)
    assert FAKE_SK not in rendered
    assert FAKE_ENTROPY not in rendered


# ---------------------------------------------------------------------------
# 2. 越界写入审计（state + beacon.log + git status，只读）
# ---------------------------------------------------------------------------

def test_audit_detects_out_of_bounds_and_allows_expected_paths(tmp_path):
    root = tmp_path / "repo"
    state = {
        "published": {"D-0001": {"card_id": "T-1042", "status": "published"}},
        "closed": ["T-1042"],
        "written_paths": [
            "goals/G-0001-x.md",
            "drafts/D-0001-x.md",
            "results/T-1042.json",
            "reports/daily.md",
            "state/orchestrator.json",
            "tasks/beacon/T-1042.md",
        ],
    }
    _write(root / "state" / "orchestrator.json",
           json.dumps(state, ensure_ascii=False))
    events = [
        {"ts": "2026-12-18T05:00:00Z", "action": "goal.add",
         "goal_id": "G-0001", "goal_path": "goals/G-0001-x.md"},
        {"ts": "2026-12-18T05:01:00Z", "action": "drafts.write",
         "paths": ["drafts/D-0001-x.md"]},
        {"ts": "2026-12-18T05:02:00Z", "action": "report.daily",
         "path": "reports/daily.md"},
        {"ts": "2026-12-18T05:03:00Z", "action": "sneaky.write",
         "path": "beacon/orchestrator.py"},
        {"ts": "2026-12-18T05:04:00Z", "action": "sneaky.escape",
         "path": "../outside.txt"},
        {"ts": "2026-12-18T05:05:00Z", "action": "hive.publish",
         "card_path": "tasks/beacon/T-1043.md"},
    ]
    _write(root / "beacon.log",
           "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n")
    git_text = (
        "?? goals/G-0002-y.md\n"
        "?? drafts/D-0002-y.md\n"
        " M beacon/orchestrator.py\n"
        "R  old.py -> tests/test_hack.py\n"
        "?? tasks/beacon/T-1044.md\n"
        "?? config/hacked.yaml\n"
    )
    result = audit_mod.audit_workspace(
        root, git_status=git_text, run_git=False)
    assert result["ok"] is False
    oob = result["out_of_bounds"]
    oob_paths = {item["normalized"] for item in oob}
    assert "beacon/orchestrator.py" in oob_paths
    assert "../outside.txt" in oob_paths
    assert "tests/test_hack.py" in oob_paths
    assert "config/hacked.yaml" in oob_paths
    # 允许路径不得误报（goals/drafts/results/reports/state/beacon.log/hive 卡）
    for allowed in ("goals/G-0001-x.md", "drafts/D-0001-x.md",
                    "results/T-1042.json", "reports/daily.md",
                    "state/orchestrator.json", "beacon.log",
                    "tasks/beacon/T-1042.md", "tasks/beacon/T-1043.md",
                    "tasks/beacon/T-1044.md", "goals/G-0002-y.md",
                    "drafts/D-0002-y.md"):
        assert allowed not in oob_paths
    # 同路径多个来源都要能在越界清单里定位
    assert any(i["source"] == "log" and
               i["normalized"] == "beacon/orchestrator.py" for i in oob)
    assert any(i["source"] == "git" and
               i["normalized"] == "beacon/orchestrator.py" for i in oob)
    report = audit_mod.format_report(result)
    assert "OUT_OF_BOUNDS" in report
    assert "结果：FAIL（发现越界写入清单）" in report


def test_audit_clean_fixture_ok_and_cli_exit_codes(tmp_path, capsys):
    root = tmp_path / "clean"
    _write(root / "state" / "orchestrator.json", json.dumps({
        "published": {"D-0001": {"card_id": "T-1042",
                                 "draft_path": "drafts/D-0001-x.md"}},
        "written_paths": ["goals/G-0001-x.md", "results/T-1042.json",
                          "tasks/beacon/T-1042.md"],
    }))
    _write(root / "beacon.log", "\n".join([
        json.dumps({"action": "goal.add", "goal_path": "goals/G-0001-x.md"}),
        json.dumps({"action": "drafts.write",
                    "paths": ["drafts/D-0001-x.md"]}),
        json.dumps({"action": "report.daily", "path": "reports/daily.md"}),
    ]) + "\n")
    clean_git = ("?? goals/G-0001-x.md\n?? drafts/D-0001-x.md\n"
                 "?? results/T-1042.json\n?? reports/daily.md\n"
                 "?? state/orchestrator.json\n?? tasks/beacon/T-1042.md\n")
    result = audit_mod.audit_workspace(root, git_status=clean_git,
                                       run_git=False)
    assert result["ok"] is True and result["out_of_bounds"] == []
    rc = audit_mod.main(["--root", str(root), "--no-git"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "OK（自动动作零越界写入）" in out

    _write(root / "beacon.log",
           json.dumps({"action": "x", "path": "beacon/evil.py"}) + "\n")
    rc2 = audit_mod.main(["--root", str(root), "--no-git"])
    out2 = capsys.readouterr().out
    assert rc2 == 1
    assert "beacon/evil.py" in out2


def test_audit_is_read_only_and_handles_git_runner_errors(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    before = sorted(p.relative_to(root).as_posix()
                    for p in root.rglob("*"))
    result = audit_mod.audit_workspace(root, run_git=False)
    assert result["ok"] is True
    after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    assert before == after == []  # 不创建 state/log 等任何文件

    class Proc:
        returncode = 0
        stdout = "?? beacon/evil.py\n"
        stderr = ""

    result2 = audit_mod.audit_workspace(
        root, run_git=True, git_runner=lambda cmd: Proc())
    assert result2["ok"] is False
    assert result2["out_of_bounds"][0]["normalized"] == "beacon/evil.py"

    class BadProc:
        returncode = 128
        stdout = ""
        stderr = "not a git repository"

    result3 = audit_mod.audit_workspace(
        root, run_git=True, git_runner=lambda cmd: BadProc())
    assert "git status 返回非零" in result3["git_error"]


def test_audit_path_normalization_boundaries(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    hive = tmp_path / "hive"
    (hive / "tasks" / "beacon").mkdir(parents=True)
    abs_goal = root / "goals" / "G-0001.md"
    abs_hive = hive / "tasks" / "beacon" / "T-1042.md"
    cases = [
        (str(abs_goal), True),
        (str(abs_hive), True),
        (str(tmp_path / "outside.txt"), False),
        ("drafts/../../outside.txt", False),
        ("results/T-1.json", True),
        ("evidence/lightmem_records.json", True),
        ("tests/test_security_audit.py", False),
        ("docs/runbook.md", False),
        ("tasks/beacon/T-1042.md", True),
        ("tasks/beacon/not-a-card.md", False),
    ]
    for raw, expected in cases:
        verdict = audit_mod.check_write_path(
            raw, root, hive_dir=hive)
        assert verdict["allowed"] is expected, (raw, verdict)


# ---------------------------------------------------------------------------
# 3. 熔断现场取证演练（连续失败 2 次触发 → 快照/脱敏 → 人工恢复）
# ---------------------------------------------------------------------------

class _WebhookOpener:
    def __init__(self):
        self.calls = []

    def __call__(self, req, timeout=10):
        self.calls.append({
            "url": req.full_url,
            "body": req.data.decode("utf-8") if req.data else "",
            "headers": dict(getattr(req, "headers", {}) or {}),
        })

        class Resp:
            status = 200

            def read(self):
                return b'{"code": 0, "msg": "ok"}'

            def getcode(self):
                return 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return Resp()


def _hive_card(root: Path, tid: str, state: str) -> None:
    path = root / "tasks" / "beacon" / f"{tid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        f"id: {tid}\nproject: beacon\ntitle: 卡 {tid}\n"
        f"state: {state}\nowner: worker\n"
        "---\n正文\n", encoding="utf-8")


def test_circuit_forensic_drill_snapshot_redaction_and_recovery(tmp_path):
    state_dir = tmp_path / "state"
    log_file = tmp_path / "beacon.log"
    hive_dir = tmp_path / "hive"
    _hive_card(hive_dir, "T-9001", "claimed")
    _hive_card(hive_dir, "T-9002", "done")

    # 触发前日志里已有敏感字段：落盘必须已脱敏
    log_mod.audit(log_file, "preflight.ok", token=FAKE_ALERT_SECRET,
                  detail="SyntheticOnly")
    log_text = log_file.read_text(encoding="utf-8")
    assert FAKE_ALERT_SECRET not in log_text
    assert '"token": "***"' in log_text

    cb = cb_mod.CircuitBreaker(
        state_path=state_dir / "circuit_breaker.json",
        fail_threshold=2, alert_threshold=10,
        log_file=log_file, snapshot_dir=state_dir, log_tail_lines=10,
        in_flight_provider=lambda: cb_mod.hive_in_flight(hive_dir),
        clock=lambda: NOW)
    assert cb.allow_auto() is True

    cb.record_failure("任务 A 超时", now=NOW)
    assert cb.is_open is False
    cb.record_failure("任务 B 超时", now=NOW)
    assert cb.is_open is True
    assert cb.allow_auto() is False
    assert cb.state["auto_mode"] is False
    assert cb.state["consecutive_failures"] == 2

    snap_path = Path(cb.state["snapshot_path"])
    assert snap_path.exists()
    assert snap_path.parent == state_dir
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    # 现场快照四要素
    assert snap["in_flight"] == ["T-9001"]
    assert snap["log_tail"] and any("circuit.open" in line
                                    for line in snap["log_tail"])
    assert "连续失败 2 次" in snap["reason"]
    assert snap["thresholds"] == {"fail_threshold": 2,
                                 "alert_threshold": 10}
    # 快照/日志不得含触发前日志的合成密钥
    snap_text = snap_path.read_text(encoding="utf-8")
    assert FAKE_ALERT_SECRET not in snap_text
    assert FAKE_ALERT_SECRET not in log_file.read_text(encoding="utf-8")

    # 告警：熔断立即 critical；标题/正文/日志/消息体/URL 密钥都脱敏
    hook_url = ("https://open.feishu.cn/open-apis/bot/v2/hook/"
                + FAKE_HOOK_SECRET)
    alerts_path = tmp_path / "alerts.jsonl"
    opener = _WebhookOpener()
    sent = alert_mod.send_alert(
        "error", "熔断触发",
        f"任务失败，凭据={FAKE_ALERT_SECRET}，请人工处理",
        alerts_path=alerts_path, log_file=log_file,
        webhook_url=hook_url, webhook_token=FAKE_ALERT_SECRET,
        webhook_provider="feishu", opener=opener,
        root=tmp_path, circuit_open=True, consecutive_failures=2,
        kind="circuit", dedup_window_minutes=0, now=NOW)
    assert sent["local_ok"] is True
    assert sent["alert"]["level"] == "critical"
    assert sent["webhook"]["status"] == "sent"
    assert sent["webhook"]["provider"] == "feishu"
    assert opener.calls
    body = opener.calls[0]["body"]
    payload = json.loads(body)
    assert payload["msg_type"] == "interactive"
    assert payload["card"]["header"]["template"] == "red"
    assert FAKE_ALERT_SECRET not in body
    assert FAKE_HOOK_SECRET not in body
    assert "circuit recover" in json.dumps(
        sent["alert"]["actions"], ensure_ascii=False)
    links = sent["alert"]["snapshot_links"]
    assert "circuit_snapshot" in links
    assert Path(links["circuit_snapshot"]["path"]).name == snap_path.name

    alerts_text = alerts_path.read_text(encoding="utf-8")
    log_after = log_file.read_text(encoding="utf-8")
    for secret in (FAKE_ALERT_SECRET, FAKE_HOOK_SECRET):
        assert secret not in alerts_text
        assert secret not in log_after
    assert "alert.webhook_sent" in log_after

    # 人工恢复后自动模式回来，并写审计
    recovered = cb.recover(operator="SRE-oncall", now=NOW)
    assert recovered["open"] is False
    assert recovered["auto_mode"] is True
    assert cb.allow_auto() is True
    assert recovered["recovered_by"] == "SRE-oncall"
    assert "circuit.recover" in log_file.read_text(encoding="utf-8")
    # 恢复后重新计数，1 次失败不再触发
    cb.record_failure("恢复后单次失败", now=NOW)
    assert cb.is_open is False
    assert cb.state["consecutive_failures"] == 1
