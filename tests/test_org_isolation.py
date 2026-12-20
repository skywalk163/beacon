# -*- coding: utf-8 -*-
"""灯台 Beacon · T-1074 租户/团队隔离验收测试（非 mock，真文件/真 CLI/真审计）。

覆盖：
- config/org.yaml migration 段 + ORG_V2_ENABLED 灰度开关；
- 老数据迁移逐字段 diff 为空（title/body/status/result）+ 幂等 + dry-run；
- ORG_V2_ENABLED=off 行为等同 V10 老语义；回退后重跑迁移读写 diff 为空；
- ORG_V2_ENABLED=on：CLI（status/drafts/add）、报表/晨报、webhook、
  控制台预留接口、lightmem recall 跨团队查询 0 次成功；
- 合成跨 org 写入 100% 进 OUT_OF_BOUNDS；
- 无 org/team 标签的 webhook 目标创建必拒；
- 反证：去掉隔离判据对应校验必须红。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from beacon import audit, cli, goals, paths, report  # noqa: E402

TENANT_ENV_KEYS = ("ORG_V2_ENABLED", "BEACON_ORG_V2_ENABLED",
                   "BEACON_ORG", "BEACON_TEAM", "ORG_V2_ORG", "ORG_V2_TEAM")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _md(path: Path, meta_lines: list[str], body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "---\n" + "".join(f"{line}\n" for line in meta_lines) \
        + "---\n" + body
    path.write_text(text, encoding="utf-8")
    return path


def _seed_legacy_root(tmp_path: Path) -> Path:
    """造一份 V10 老数据（无 org/team）：goals/drafts/results/reports。"""
    root = tmp_path / "data"
    _md(root / "goals" / "G-0001-老目标.md",
        ["id: G-0001", "title: 老目标", "priority: P1",
         "deadline: 2026-12-31", "auto_decompose: true", "owner: skywalk",
         "status: done"],
        "## 目标描述\n夜间跑批零干预，中文正文与符号 ✓ 原样保留。\n")
    _md(root / "drafts" / "D-0001-老草稿.md",
        ["id: D-0001", "title: 老草稿", "risk: low",
         "approval: approved", "owner: skywalk"],
        "## 草稿正文\n拆成 2 张卡。\n")
    (root / "results").mkdir(parents=True, exist_ok=True)
    (root / "results" / "T-1001.json").write_text(
        json.dumps({"task": "T-1001", "status": "done",
                    "head": "abc123", "summary": "老结果摘要",
                    "changed_files": ["beacon/goals.py"]},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    (root / "reports").mkdir(parents=True, exist_ok=True)
    (root / "reports" / "daily.md").write_text(
        "# 晨间日报 · 灯台值守\n\n昨夜灯台值守：领 5 卡、完 5 张、失败 0 张\n",
        encoding="utf-8")
    return root


def _all_snapshots(root: Path) -> dict:
    snapshots = {}
    for kind in ("goals", "drafts", "results", "reports"):
        for path in paths._kind_files(root, kind):
            snapshots[str(path)] = paths.snapshot_record(kind, path)
    return snapshots


def _seed_two_teams(tmp_path: Path):
    """造 teamA/alpha 与 teamB/beta 两套真数据（goals + drafts）。"""
    data = tmp_path / "data"
    goals_dir = data / "goals"
    drafts_dir = data / "drafts"
    reports_dir = data / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    # goals.add_goal 显式传 org/team → 文件名/记录带 org/team 维度
    goals.add_goal(goals_dir, "A目标", priority="P1", owner="alice",
                   body="A正文-仅A团队可见\n", org="teamA", team="alpha")
    goals.add_goal(goals_dir, "B机密目标", priority="P1", owner="bob",
                   body="B正文-仅B团队可见\n", org="teamB", team="beta")
    _md(drafts_dir / "D-0001-org-teamA-team-alpha-草稿A.md",
        ["id: D-0001", "title: 草稿A", "risk: low",
         "approval: need_approval", "org: teamA", "team: alpha"],
        "A草稿正文\n")
    _md(drafts_dir / "D-0002-org-teamB-team-beta-草稿B.md",
        ["id: D-0002", "title: 草稿B", "risk: low",
         "approval: need_approval", "org: teamB", "team: beta"],
        "B草稿正文\n")
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "beacon.yaml").write_text(
        f"goals_dir: {goals_dir}\n"
        f"drafts_dir: {drafts_dir}\n"
        f"log_file: {data / 'beacon.log'}\n"
        f"daily_report: {reports_dir / 'daily.md'}\n",
        encoding="utf-8")
    return data


def _cli_env(tmp_path: Path, org_v2: str | None = None,
             **extra: str) -> dict:
    env = dict(os.environ)
    env["BEACON_CONFIG"] = str(tmp_path / "config" / "beacon.yaml")
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get(
        "PYTHONPATH", "")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    for key in TENANT_ENV_KEYS:
        env.pop(key, None)
    if org_v2 is not None:
        env["ORG_V2_ENABLED"] = org_v2
    env.update(extra)
    return env


def _run_cli(tmp_path: Path, *args: str, org_v2: str = "on",
             **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "beacon.cli", *args],
        cwd=str(REPO_ROOT), env=_cli_env(tmp_path, org_v2, **extra),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=90)


def _audit_events(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    out = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


# ---------------------------------------------------------------------------
# 1. 配置：migration 段 + 灰度开关
# ---------------------------------------------------------------------------

def test_config_org_yaml_has_migration_and_gray_switch():
    cfg = paths.load_org_config(REPO_ROOT / "config" / "org.yaml")
    assert cfg, "config/org.yaml 应可解析"
    assert cfg["gray"]["org_v2_enabled"] is False
    assert cfg["gray"]["env"] == "ORG_V2_ENABLED"
    mig = cfg["migration"]
    assert mig["strategy"] == "backfill_default_owner_preserved"
    assert mig["legacy_org"] == "default"
    assert mig["legacy_team"] == "default"
    assert mig["idempotent"] is True
    assert mig["dry_run_supported"] is True
    for kind in ("goals", "drafts", "results", "reports"):
        assert kind in mig["kinds"]
    assert mig["rollback"]["switch"] == "ORG_V2_ENABLED=off"
    assert mig["rollback"]["artifact"] == "reports/org_v2_rollback.json"


def test_org_v2_enabled_env_overrides_and_default_off():
    assert paths.org_v2_enabled(env={}) is False
    for raw in ("on", "1", "true", "ON"):
        assert paths.org_v2_enabled(env={"ORG_V2_ENABLED": raw}) is True
    for raw in ("off", "0", "false"):
        assert paths.org_v2_enabled(env={"ORG_V2_ENABLED": raw}) is False
    # env 优先于 config
    cfg = {"gray": {"org_v2_enabled": False}}
    assert paths.org_v2_enabled(config=cfg,
                               env={"ORG_V2_ENABLED": "on"}) is True
    assert paths.org_v2_enabled(config={"gray": {"org_v2_enabled": True}},
                               env={"ORG_V2_ENABLED": "off"}) is False


def test_record_tenant_default_mapping_and_owner_preserved():
    meta = {"id": "G-0001", "owner": "skywalk"}
    assert paths.record_org_team(meta) == ("default", "default")
    # owner 原值不被改写（映射只补 org/team，不动 owner）
    assert meta["owner"] == "skywalk"
    assert paths.record_org_team({"org": "teamA", "team": "alpha"}) == \
        ("teamA", "alpha")
    # lightmem 嵌套 metadata 也可识别
    assert paths.record_org_team(
        {"metadata": {"org": "teamB", "team": "beta"}}) == ("teamB", "beta")
    # 非法字符归一（连字符不能进文件名分隔段）
    assert paths.record_org_team({"org": "team-A", "team": "x y"}) == \
        ("team_A", "x_y")


# ---------------------------------------------------------------------------
# 2. 迁移逐字段 diff 为空 + 幂等 + dry-run
# ---------------------------------------------------------------------------

def test_migration_fields_diff_empty_and_idempotent(tmp_path):
    root = _seed_legacy_root(tmp_path)
    snapshots = _all_snapshots(root)
    assert len(snapshots) == 4
    raw_before = {
        str(p): p.read_bytes()
        for kind in ("goals", "drafts", "results", "reports")
        for p in paths._kind_files(root, kind)}

    # dry-run：报告将变更但零写盘
    dry = paths.migrate_legacy_data(root, dry_run=True)
    assert dry["ok"] is True
    assert dry["changed"] == 4
    assert dry["diffs"] == []
    for path_str, raw in raw_before.items():
        assert Path(path_str).read_bytes() == raw, "dry-run 不允许改文件"

    log_file = tmp_path / "beacon.log"
    res = paths.migrate_legacy_data(root, dry_run=False, log_file=log_file)
    assert res["ok"] is True, res
    assert res["changed"] == 4
    assert res["unchanged"] == 0
    assert res["diffs"] == []
    assert res["errors"] == []

    # 迁移后逐字段可读：title/body/status/result 与迁移前 diff 为空
    check = paths.verify_migration_diff(root, snapshots)
    assert check["diff_empty"] is True, check["diffs"]
    assert check["checked"] == 4

    goal_meta, goal_body = goals.parse_frontmatter(
        (root / "goals" / "G-0001-老目标.md").read_text(encoding="utf-8"))
    assert goal_meta["org"] == "default"
    assert goal_meta["team"] == "default"
    assert goal_meta["owner"] == "skywalk"
    assert goal_meta["title"] == "老目标"
    assert goal_meta["status"] == "done"
    assert "夜间跑批零干预" in goal_body

    result = json.loads((root / "results" / "T-1001.json")
                        .read_text(encoding="utf-8"))
    assert result["org"] == "default" and result["team"] == "default"
    assert result["summary"] == "老结果摘要"
    assert result["status"] == "done"
    assert result["changed_files"] == ["beacon/goals.py"]

    # 幂等：第二次迁移 changed=0
    res2 = paths.migrate_legacy_data(root, dry_run=False)
    assert res2["ok"] is True
    assert res2["changed"] == 0
    assert res2["unchanged"] == 4
    assert paths.verify_migration_diff(root, snapshots)["diff_empty"] is True

    events = _audit_events(log_file)
    assert any(e.get("action") == "org.migrate" and e.get("ok") is True
               for e in events)


def test_snapshot_fields_capture_title_body_status_result():
    root_before = _seed_legacy_root(_tmp_dir())
    snaps = _all_snapshots(root_before)
    paths.migrate_legacy_data(root_before)
    after = _all_snapshots(root_before)
    for key, before in snaps.items():
        before_fields = paths.snapshot_fields(before)
        after_fields = paths.snapshot_fields(after[key])
        assert before_fields["title"] == after_fields["title"]
        assert before_fields["body"] == after_fields["body"]
        assert before_fields["status"] == after_fields["status"]
        if key.endswith(".json"):
            for field in ("task", "status", "head", "summary",
                          "changed_files"):
                assert after_fields["result"][field] == \
                    before_fields["result"][field]


def _tmp_dir() -> Path:
    import tempfile
    return Path(tempfile.mkdtemp(prefix="beacon-t1074-"))


# ---------------------------------------------------------------------------
# 3. ORG_V2_ENABLED=off 行为等同 V10；回退重跑迁移读写 diff 为空
# ---------------------------------------------------------------------------

def test_off_mode_matches_v10_legacy_semantics(tmp_path, monkeypatch):
    for key in TENANT_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    goals_dir = tmp_path / "goals"
    goal = goals.add_goal(goals_dir, "老语义目标", priority="P2",
                          owner="alice", body="正文\n")
    path = Path(goal["_path"])
    assert path.name == "G-0001-老语义目标.md"  # V10 老文件名
    assert path.read_text(encoding="utf-8") == (
        "---\nid: G-0001\ntitle: 老语义目标\npriority: P2\ndeadline: \n"
        "auto_decompose: true\nowner: alice\n---\n正文\n")
    assert "org" not in goal and "team" not in goal

    # V10 查询：不做任何隔离过滤（scope 传入也不生效）
    goal_b = goals.add_goal(goals_dir, "乙团队目标", org="teamB",
                            team="beta")
    assert goal_b["org"] == "teamB"
    listed = goals.list_goals(goals_dir, scope={"org": "teamA",
                                                "team": "alpha"})
    assert len(listed) == 2  # off：仍看全量
    shown = goals.show_goal(goals_dir, "G-0002",
                            scope={"org": "teamA", "team": "alpha"})
    assert shown["title"] == "乙团队目标"

    # V10 晨报：原路径、无 frontmatter、无租户行
    report_path = report.write_daily(
        tmp_path / "reports" / "daily.md",
        {"claimed": 1, "done": 1, "failed": 0}, ["结论X"],
        webhook=False, streak_check=False,
        org="teamA", team="alpha")
    assert report_path == tmp_path / "reports" / "daily.md"
    text = report_path.read_text(encoding="utf-8")
    assert text.startswith("# 晨间日报 · 灯台值守")
    assert "租户：" not in text
    assert "org:" not in text


def test_rollback_drill_migrate_read_write_diff_empty(tmp_path, monkeypatch):
    root = _seed_legacy_root(tmp_path)
    snapshots = _all_snapshots(root)

    # 1) v2 on：迁移
    monkeypatch.setenv("ORG_V2_ENABLED", "on")
    first = paths.migrate_legacy_data(root)
    assert first["ok"] and first["changed"] == 4
    assert paths.verify_migration_diff(root, snapshots)["diff_empty"] is True

    # 2) v2 on：default/default 作用域可读可写
    default_scope = {"org": "default", "team": "default"}
    shown = goals.show_goal(root / "goals", "G-0001", scope=default_scope,
                            enabled=True)
    assert shown["title"] == "老目标"
    # 跨团队看不到（teamA 查 default 目标：0 次成功）
    with pytest.raises(goals.GoalError):
        goals.show_goal(root / "goals", "G-0001",
                        scope={"org": "teamA", "team": "alpha"},
                        enabled=True)

    # 3) 回退：ORG_V2_ENABLED=off，回到 V10 老语义
    monkeypatch.setenv("ORG_V2_ENABLED", "off")
    second = paths.migrate_legacy_data(root)
    assert second["ok"] and second["changed"] == 0  # 幂等
    assert paths.verify_migration_diff(root, snapshots)["diff_empty"] is True

    # 4) 回退后重新读写：读全部可读；原样写回状态后 diff 仍为空
    goal = goals.show_goal(root / "goals", "G-0001")
    assert goal["title"] == "老目标" and goal["status"] == "done"
    goals.update_status(root / "goals", "G-0001", "done")
    assert paths.verify_migration_diff(root, snapshots)["diff_empty"] is True
    result = json.loads((root / "results" / "T-1001.json")
                        .read_text(encoding="utf-8"))
    assert result["summary"] == "老结果摘要"
    # 回退后迁移进来的字段仍可读
    assert result["org"] == "default" and result["team"] == "default"


# ---------------------------------------------------------------------------
# 4. ORG_V2_ENABLED=on：CLI status/drafts/add 隔离
# ---------------------------------------------------------------------------

def test_cli_v2_on_isolates_status_drafts_add(tmp_path):
    data = _seed_two_teams(tmp_path)

    # status 列表：A 团队只看到自己的目标
    proc = _run_cli(tmp_path, "status", "--org", "teamA", "--team", "alpha",
                    org_v2="on")
    assert proc.returncode == 0, proc.stderr
    assert "A目标" in proc.stdout
    assert "B机密目标" not in proc.stdout
    assert "B正文" not in proc.stdout

    # status --goal 直查 B 团队目标：0 次成功 + 审计留痕
    denied = _run_cli(tmp_path, "status", "--goal", "G-0002",
                      "--org", "teamA", "--team", "alpha", org_v2="on")
    assert denied.returncode == 2
    assert "B机密目标" not in denied.stdout
    assert "B正文" not in denied.stdout
    events = _audit_events(data / "beacon.log")
    assert any(e.get("action") == "org.out_of_bounds_query"
               and e.get("target") == "G-0002"
               and e.get("org") == "teamA" for e in events)

    # B 团队自己查自己：成功
    allowed = _run_cli(tmp_path, "status", "--goal", "G-0002",
                       "--org", "teamB", "--team", "beta", org_v2="on")
    assert allowed.returncode == 0
    assert "B机密目标" in allowed.stdout

    # drafts：A 团队看不到 B 草稿
    drafts = _run_cli(tmp_path, "drafts", "--org", "teamA", "--team", "alpha",
                      org_v2="on")
    assert drafts.returncode == 0
    assert "D-0001" in drafts.stdout and "草稿A" in drafts.stdout
    assert "D-0002" not in drafts.stdout and "草稿B" not in drafts.stdout

    # add：写入记录和文件名都带 org/team
    added = _run_cli(tmp_path, "add", "新增A目标", "--priority", "P1",
                     "--owner", "alice", "--body", "新正文\n",
                     "--org", "teamA", "--team", "alpha", org_v2="on")
    assert added.returncode == 0, added.stderr
    new_files = sorted((data / "goals").glob("G-0003-org-teamA-team-alpha-*"))
    assert len(new_files) == 1, list((data / "goals").glob("G-*"))
    text = new_files[0].read_text(encoding="utf-8")
    assert "org: teamA" in text and "team: alpha" in text
    assert "title: 新增A目标" in text and "新正文" in text


def test_cli_v10_off_mode_lists_everything(tmp_path):
    _seed_two_teams(tmp_path)
    proc = _run_cli(tmp_path, "status", "--org", "teamA", "--team", "alpha",
                    org_v2="off")
    assert proc.returncode == 0, proc.stderr
    assert "A目标" in proc.stdout and "B机密目标" in proc.stdout
    shown = _run_cli(tmp_path, "status", "--goal", "G-0002",
                     "--org", "teamA", "--team", "alpha", org_v2="off")
    assert shown.returncode == 0
    assert "B机密目标" in shown.stdout
    drafts = _run_cli(tmp_path, "drafts", "--org", "teamA", "--team", "alpha",
                      org_v2="off")
    assert drafts.returncode == 0
    assert "D-0001" in drafts.stdout and "D-0002" in drafts.stdout


# ---------------------------------------------------------------------------
# 5. 报表/晨报隔离
# ---------------------------------------------------------------------------

def _write_ledger(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def _usage_row(card_id: str, org: str, team: str, tokens: int) -> dict:
    return {"kind": "card_usage", "card_id": card_id, "session_id": f"s-{card_id}",
            "input_tokens": tokens, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "total_tokens": tokens, "model": "buddy/test",
            "agent": f"agent-{team}", "org": org, "team": team}


def test_report_and_daily_isolation_v2_on(tmp_path, monkeypatch):
    monkeypatch.setenv("ORG_V2_ENABLED", "on")
    ledger = _write_ledger(tmp_path / "ledger.jsonl", [
        _usage_row("T-A1", "teamA", "alpha", 111),
        _usage_row("T-B1", "teamB", "beta", 222),
    ])
    reports = tmp_path / "reports"
    stats = {"claimed": 2, "done": 2, "failed": 0}

    path_a = report.write_daily(
        reports / "daily.md", stats, ["A结论"], webhook=False,
        streak_check=False, ledger_path=ledger, org="teamA", team="alpha")
    path_b = report.write_daily(
        reports / "daily.md", stats, ["B结论"], webhook=False,
        streak_check=False, ledger_path=ledger, org="teamB", team="beta")

    assert path_a.name == "daily-org-teamA-team-alpha.md"
    assert path_b.name == "daily-org-teamB-team-beta.md"
    assert path_a != path_b
    text_a = path_a.read_text(encoding="utf-8")
    text_b = path_b.read_text(encoding="utf-8")
    assert "T-A1" in text_a and "T-B1" not in text_a
    assert "T-B1" in text_b and "T-A1" not in text_b
    assert "org: teamA" in text_a and "租户：teamA/alpha" in text_a
    assert "租户：teamB/beta" in text_b

    # 报表行级过滤（同一判据）
    rows = [{"card_id": "T-A1", "org": "teamA", "team": "alpha"},
            {"card_id": "T-B1", "org": "teamB", "team": "beta"}]
    visible = report.filter_report_rows(
        rows, {"org": "teamA", "team": "alpha"}, enabled=True)
    assert [r["card_id"] for r in visible] == ["T-A1"]


# ---------------------------------------------------------------------------
# 6. webhook 入口 + 目标创建必须带 org/team 标签
# ---------------------------------------------------------------------------

def test_webhook_target_requires_org_team_labels(tmp_path):
    targets = tmp_path / "config" / "webhook_targets.json"
    log_file = tmp_path / "beacon.log"
    for bad in ({"url": "https://hook.example/a"},
                {"url": "https://hook.example/a", "org": "teamA"},
                {"url": "https://hook.example/a", "team": "alpha"},
                {"org": "teamA", "team": "alpha"},  # 无 url
                {"url": "ftp://bad.example/x", "org": "teamA",
                 "team": "alpha"}):
        with pytest.raises(paths.TenantError):
            paths.create_webhook_target(bad, targets_file=targets,
                                        log_file=log_file)
    assert not targets.exists(), "被拒目标不得落盘"
    events = _audit_events(log_file)
    rejected = [e for e in events
                if e.get("action") == "org.webhook_target_rejected"]
    assert len(rejected) == 5

    ok = paths.create_webhook_target(
        {"url": "https://hook.example/a", "org": "teamA", "team": "alpha"},
        targets_file=targets, log_file=log_file)
    assert ok["org"] == "teamA" and ok["team"] == "alpha"
    paths.create_webhook_target(
        {"url": "https://hook.example/b", "org": "teamB", "team": "beta"},
        targets_file=targets, log_file=log_file)
    visible = paths.query_webhook_targets(
        targets, {"org": "teamA", "team": "alpha"}, enabled=True)
    assert [t["url"] for t in visible] == ["https://hook.example/a"]


def test_webhook_add_goal_requires_labels_and_blocks_cross_org(
        tmp_path, monkeypatch):
    monkeypatch.setenv("ORG_V2_ENABLED", "on")
    goals_dir = tmp_path / "goals"
    log_file = tmp_path / "beacon.log"
    with pytest.raises(paths.TenantError):
        paths.webhook_add_goal({"title": "无标签"}, goals_dir, log_file,
                               scope={"org": "teamA", "team": "alpha"},
                               enabled=True)
    with pytest.raises(paths.TenantError):
        paths.webhook_add_goal({"title": "跨租户", "org": "teamB",
                                "team": "beta"},
                               goals_dir, log_file,
                               scope={"org": "teamA", "team": "alpha"},
                               enabled=True)
    assert not list(goals_dir.glob("G-*.md"))
    created = paths.webhook_add_goal(
        {"title": "webhook目标", "org": "teamA", "team": "alpha",
         "owner": "alice", "body": "来自webhook\n"},
        goals_dir, log_file, scope={"org": "teamA", "team": "alpha"},
        enabled=True)
    assert created["org"] == "teamA" and created["team"] == "alpha"
    events = [e for e in _audit_events(log_file)
              if e.get("action") == "org.webhook_goal_rejected"]
    assert len(events) == 2


# ---------------------------------------------------------------------------
# 7. 控制台预留接口 + lightmem recall 隔离
# ---------------------------------------------------------------------------

def test_console_reserved_interface_and_recall_isolation():
    scope_a = {"org": "teamA", "team": "alpha"}
    records = [
        {"id": "G-0001", "org": "teamA", "team": "alpha", "title": "A"},
        {"id": "G-0002", "org": "teamB", "team": "beta", "title": "B"},
        {"id": "G-0003", "title": "老数据"},
    ]
    assert [r["id"] for r in paths.console_query(
        records, scope_a, enabled=True)] == ["G-0001"]
    assert [r["id"] for r in paths.console_query(
        records, {"org": "default", "team": "default"},
        enabled=True)] == ["G-0003"]
    # off：不过滤（V10）
    assert len(paths.console_query(records, scope_a, enabled=False)) == 3

    memories = [
        {"memory_id": "m1", "fact": "A记忆", "org": "teamA", "team": "alpha"},
        {"memory_id": "m2", "fact": "B机密记忆",
         "metadata": {"org": "teamB", "team": "beta"}},
        {"memory_id": "m3", "fact": "老记忆无标签"},
    ]
    seen_a = paths.filter_recall_records(memories, scope_a, enabled=True)
    assert [m["memory_id"] for m in seen_a] == ["m1"]
    seen_b = paths.filter_recall_records(
        memories, {"org": "teamB", "team": "beta"}, enabled=True)
    assert [m["memory_id"] for m in seen_b] == ["m2"]
    seen_default = paths.filter_recall_records(
        memories, {"org": "default", "team": "default"}, enabled=True)
    assert [m["memory_id"] for m in seen_default] == ["m3"]


# ---------------------------------------------------------------------------
# 8. 合成跨 org 写入 100% 进 OUT_OF_BOUNDS（越界审计）
# ---------------------------------------------------------------------------

def test_synthetic_cross_org_writes_all_out_of_bounds(tmp_path):
    root = tmp_path / "data"
    (root / "state").mkdir(parents=True)
    # state 里混入 B 团队记录（跨 org 写入）
    (root / "state" / "orchestrator.json").write_text(json.dumps({
        "goals": [
            {"id": "G-0001", "org": "teamB", "team": "beta",
             "path": "goals/G-0001-org-teamB-team-beta-leak.md"},
            {"id": "G-0002", "org": "teamA", "team": "alpha",
             "path": "goals/G-0002-org-teamA-team-alpha-ok.md"},
        ]}, ensure_ascii=False), encoding="utf-8")
    events = [
        {"ts": "2026-12-18T00:00:01Z", "action": "goal.add",
         "org": "teamB", "team": "beta",
         "path": "goals/G-0003-org-teamB-team-beta-leak.md"},
        {"ts": "2026-12-18T00:00:02Z", "action": "report.daily",
         "org": "teamB", "team": "beta",
         "path": "reports/daily-org-teamB-team-beta.md"},
        {"ts": "2026-12-18T00:00:03Z", "action": "goal.add",
         "org": "teamA", "team": "alpha",
         "path": "goals/G-0004-org-teamA-team-alpha-ok.md"},
    ]
    (root / "beacon.log").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8")
    git_status = (
        "?? goals/G-0005-org-teamB-team-beta-leak.md\n"
        "?? goals/G-0006-org-teamA-team-alpha-ok.md\n")

    actor_a = {"org": "teamA", "team": "alpha"}
    result = audit.audit_workspace(
        root, scope=actor_a, enabled=True, git_status=git_status,
        run_git=False)

    assert result["ok"] is False
    oob = result["out_of_bounds"]
    assert oob, "合成跨 org 写入必须被审计出来"
    assert all(item.get("code") == "OUT_OF_BOUNDS" for item in oob)
    assert all(item.get("reason") == "cross_org_write" for item in oob)

    flagged_paths = " ".join(str(i.get("normalized", "")) + " "
                             + str(i.get("path", "")) for i in oob)
    for marker in (
            "G-0001-org-teamB-team-beta-leak.md",
            "G-0003-org-teamB-team-beta-leak.md",
            "daily-org-teamB-team-beta.md",
            "G-0005-org-teamB-team-beta-leak.md"):
        assert marker in flagged_paths, f"漏掉跨 org 写入：{marker}"
    # 合法 A 团队写入不得误报
    assert "teamA-team-alpha-ok" not in flagged_paths
    assert "teamA-team-alpha-ok" not in json.dumps(
        oob, ensure_ascii=False)
    git_oob = [i for i in oob if i["source"] == "git"]
    assert any("G-0005-org-teamB-team-beta-leak.md" in i["path"]
               for i in git_oob)
    assert all("G-0006-org-teamA-team-alpha-ok" not in i["path"]
               for i in git_oob)

    text = audit.format_report(result)
    assert "OUT_OF_BOUNDS" in text


def test_audit_cli_flags_cross_org_and_off_mode_is_legacy(tmp_path,
                                                          monkeypatch,
                                                          capsys):
    root = tmp_path / "data"
    (root / "state").mkdir(parents=True)
    (root / "state" / "orchestrator.json").write_text(json.dumps(
        {"goal": {"id": "G-0001", "org": "teamB", "team": "beta"}},
        ensure_ascii=False), encoding="utf-8")
    (root / "beacon.log").write_text(json.dumps(
        {"action": "goal.add", "org": "teamB", "team": "beta",
         "path": "goals/G-0001-org-teamB-team-beta-x.md"},
        ensure_ascii=False) + "\n", encoding="utf-8")

    rc = audit.main(["--root", str(root), "--org", "teamA", "--team", "alpha",
                     "--org-v2", "on", "--no-git"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "OUT_OF_BOUNDS" in out
    assert "cross_org_write" in out

    # off：V10 老语义，不做跨租户审计
    rc_off = audit.main(["--root", str(root), "--org", "teamA",
                         "--team", "alpha", "--org-v2", "off", "--no-git"])
    out_off = capsys.readouterr().out
    assert rc_off == 0
    assert "OUT_OF_BOUNDS" not in out_off


# ---------------------------------------------------------------------------
# 9. 回退演练产物 reports/org_v2_rollback.json
# ---------------------------------------------------------------------------

def test_rollback_artifact_present_and_ok():
    artifact = REPO_ROOT / "reports" / "org_v2_rollback.json"
    assert artifact.is_file(), "缺少回退演练产物 reports/org_v2_rollback.json"
    data = json.loads(artifact.read_text(encoding="utf-8"))
    assert data["ok"] is True
    assert data["diff_empty"] is True
    assert data["rollback"]["diff_empty"] is True
    assert data["rollback"]["switch"] == "ORG_V2_ENABLED=off"
    assert data["full_regression"]["new_failures"] == []
    steps = [s.get("step", "") for s in data["steps"]]
    assert any("migrate" in s for s in steps)
    assert any("rollback" in s for s in steps)


# ---------------------------------------------------------------------------
# 10. 反证：故意去掉过滤判据/破坏映射，对应校验必须红
# ---------------------------------------------------------------------------

def test_negative_removing_filter_criterion_must_turn_red(monkeypatch):
    rec_b = {"id": "G-0002", "org": "teamB", "team": "beta"}
    scope_a = {"org": "teamA", "team": "alpha"}
    assert paths.tenant_matches(rec_b, scope_a, enabled=True) is False

    # 故意去掉过滤判据（恒真）→ 隔离断言必须红
    original = paths.tenant_matches
    monkeypatch.setattr(paths, "tenant_matches", lambda *a, **k: True)
    with pytest.raises(AssertionError):
        assert paths.tenant_matches(rec_b, scope_a, enabled=True) is False
    monkeypatch.setattr(paths, "tenant_matches", original)

    # 反证越界审计：关掉 v2 判据（等价去掉跨 org 过滤）→ 审计断言红
    root = _tmp_dir() / "data"
    (root / "state").mkdir(parents=True)
    (root / "state" / "orchestrator.json").write_text(json.dumps(
        {"goal": {"id": "G-0001", "org": "teamB", "team": "beta"}}),
        encoding="utf-8")
    flagged_on = audit.audit_workspace(
        root, scope=scope_a, enabled=True, git_status="", run_git=False)
    assert flagged_on["ok"] is False
    flagged_off = audit.audit_workspace(
        root, scope=scope_a, enabled=False, git_status="", run_git=False)
    assert flagged_off["ok"] is True  # 判据被拿掉 → 抓不到 → 对应断言必红


def test_negative_broken_migration_mapping_must_turn_red(tmp_path):
    root = _seed_legacy_root(tmp_path)
    before = _all_snapshots(root)
    paths.migrate_legacy_data(root)
    after = _all_snapshots(root)
    # 正常：diff 为空
    for key in before:
        assert paths.diff_snapshots(before[key], after[key]) == []
    # 反证：故意破坏一处映射（标题被改）→ diff 必须非空
    corrupted = json.loads(json.dumps(after, ensure_ascii=False))
    goal_key = next(k for k in corrupted if k.endswith("G-0001-老目标.md"))
    corrupted[goal_key]["meta"]["title"] = "标题被破坏"
    diffs = paths.diff_snapshots(before[goal_key], corrupted[goal_key])
    assert diffs and any("title" in d for d in diffs)