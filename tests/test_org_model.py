# -*- coding: utf-8 -*-
"""灯台 Beacon · T-1075 组织/岗位/角色模型验收测试。

覆盖：
- config/org.yaml 合法 schema 校验（org 必填、team 可选、position 可扁平、role/权限）；
- 空配置 / 坏配置回退默认组织且不崩；
- 旧 owner → 默认 org/position 映射后逐字段可读写、diff 为空；
- 热加载：文件改动后再次加载立即生效，无需重启进程；
- 反证：故意破坏一处映射/配置，对应校验必须红。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from beacon import goals, org, paths  # noqa: E402

REPO_ORG_YAML = REPO_ROOT / "config" / "org.yaml"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _md(path: Path, meta_lines: list[str], body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + "".join(f"{x}\n" for x in meta_lines)
                    + "---\n" + body, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. 合法配置 schema 校验
# ---------------------------------------------------------------------------

def test_repo_config_valid_schema():
    model = org.load_org_config(REPO_ORG_YAML)
    assert model["valid"] is True
    assert model["fallback"] is False
    assert model["errors"] == []

    # org 必填 + team 可选（orgs 下每个 org 都有 name/teams 归一结构）
    assert set(model["orgs"]) >= {"default", "teamA", "teamB"}
    assert "default" in model["orgs"]["default"]["teams"]
    assert "alpha" in model["orgs"]["teamA"]["teams"]
    assert "beta" in model["orgs"]["teamB"]["teams"]

    # position 可扁平：member/reviewer 等扁平岗位 flat=True；owner 非扁平
    assert model["positions"]["member"]["flat"] is True
    assert model["positions"]["owner"]["flat"] is False
    assert org.is_flat_position("member", model) is True
    assert org.is_flat_position("owner", model) is False

    # role / 8 类动作权限矩阵：每个角色只含合法动作，admin 含全部 8 类
    assert set(model["roles"]) >= {"admin", "operator", "reviewer",
                                   "member", "viewer", "finance"}
    all_perms = set()
    for role, body in model["roles"].items():
        perms = body["permissions"]
        assert perms, f"roles.{role} 权限不应为空"
        assert set(perms) <= set(org.VALID_ACTIONS), perms
        all_perms |= set(perms)
    assert set(org.VALID_ACTIONS) == {
        "add_goal", "publish_draft", "approve", "dispatch",
        "land", "spend", "export", "read"}
    assert set(model["roles"]["admin"]["permissions"]) == \
        set(org.VALID_ACTIONS)
    assert all_perms == set(org.VALID_ACTIONS)
    assert org.role_permissions("member", model) == ["add_goal", "read"]

    # 成员：team/position 可省略，缺省走 defaults
    assert org.find_member("alice", model)["org"] == "teamA"
    assert org.find_member("alice", model)["team"] == "alpha"
    assert org.find_member("ghost", model) is None

    # defaults 与 T-1074 的 gray/migration 段保留
    assert model["defaults"] == {"org": "default", "team": "default",
                                 "position": "member", "role": "member"}
    assert model["gray"]["org_v2_enabled"] is False
    assert model["migration"]["strategy"] == \
        "backfill_default_owner_preserved"
    assert model["migration"]["idempotent"] is True
    assert model["migration"]["rollback"]["switch"] == "ORG_V2_ENABLED=off"


def test_minimal_config_with_only_org_is_valid(tmp_path):
    """最小配置：org 必填，team/position/role 可全省（position 扁平兜底）。"""
    path = _write(tmp_path, "minimal.yaml",
                  "orgs:\n  acme:\n    name: Acme\n")
    model = org.load_org_config(path)
    assert model["valid"] is True, model["errors"]
    assert model["errors"] == []
    assert "acme" in model["orgs"]
    assert model["orgs"]["acme"]["teams"] == []  # team 可选（无团队也可用）
    assert model["defaults"]["org"] == "acme"
    assert model["defaults"]["position"] == "member"
    assert model["positions"]["member"]["flat"] is True
    assert model["roles"]["member"]["permissions"] == ["add_goal", "read"]
    # 未登记 owner 映射到该默认组织 + 扁平岗位
    mapped = org.map_legacy_owner("nobody", model)
    assert mapped["org"] == "acme"
    assert mapped["position"] == "member"
    assert mapped["role"] == "member"
    assert mapped["mapped"] is False


def test_config_optional_team_and_flat_position_member(tmp_path):
    path = _write(tmp_path, "optional.yaml", """version: 1
orgs:
  acme:
    name: Acme
    teams:
      - dev
      - ops
positions:
  member:
    name: 扁平成员
    role: member
    flat: true
  lead:
    name: 组长
    role: operator
    flat: false
roles:
  member:
    permissions: [add_goal, read]
  operator:
    permissions: [add_goal, publish_draft, dispatch, read]
defaults:
  org: acme
  team: dev
  position: member
  role: member
members:
  - id: carol
    org: acme
  - id: dave
    org: acme
    team: ops
    position: lead
""")
    model = org.load_org_config(path)
    assert model["valid"] is True, model["errors"]
    carol = org.find_member("carol", model)
    assert carol == {"id": "carol", "org": "acme", "team": "",
                     "position": "member", "role": "member"}  # team 可省略
    dave = org.find_member("dave", model)
    assert dave["team"] == "ops" and dave["position"] == "lead"
    assert dave["role"] == "operator"
    assert org.position_info("member", model)["flat"] is True
    assert org.position_info("lead", model)["flat"] is False


@pytest.mark.parametrize("text,label", [
    ("", "empty_file"),
    ("# only comments\n", "comments_only"),
    ("orgs: {}\n", "orgs_empty"),
    ("orgs: 123\n", "orgs_not_map"),
    ("orgs:\n  default: 123\n", "org_body_not_map"),
    ("orgs:\n  default:\n    teams: [dev, dev]\n", "duplicate_team"),
    ("orgs:\n  default:\n    teams: [dev]\ndefaults:\n  org: ghost\n",
     "defaults_org_missing"),
    ("orgs:\n  default:\n    teams: [dev]\ndefaults:\n  team: ghost\n",
     "defaults_team_missing"),
    ("orgs:\n  default:\n    teams: [dev]\ndefaults:\n  position: ghost\n",
     "defaults_position_missing"),
    ("orgs:\n  default:\n    teams: [dev]\nroles:\n  weird:\n"
     "    permissions: [fly]\n", "unknown_permission_action"),
    ("orgs:\n  default:\n    teams: [dev]\npositions:\n  member:\n"
     "    role: ghost\n", "position_role_missing"),
    ("orgs:\n  default:\n    teams: [dev]\nmembers:\n  - id: bob\n"
     "    org: nope\n", "member_org_missing"),
    ("orgs:\n  default:\n    teams: [dev]\nmembers:\n  - id: bob\n"
     "    org: default\n    team: nope\n", "member_team_missing"),
    ("orgs:\n  default:\n    teams: [dev]\nmembers:\n  - id: bob\n"
     "    org: default\n    position: ghost\n", "member_position_missing"),
    ("orgs:\n  default:\n    teams: [dev]\nmembers:\n  - id: bob\n"
     "    org: default\n  - id: bob\n    org: default\n",
     "duplicate_member"),
])
def test_bad_configs_fallback_default_org_no_crash(tmp_path, text, label):
    path = _write(tmp_path, f"{label}.yaml", text)
    # validate 层面：坏配置 ok=False 且带错误
    raw = paths.parse_simple_yaml(text)
    ok, errors, _ = org.validate_org_config(raw)
    assert ok is False, f"{label} 应校验失败"
    assert errors, f"{label} 应有错误信息"
    # load 层面：回退默认组织且不崩
    model = org.load_org_config(path)
    assert model["valid"] is False
    assert model["fallback"] is True
    assert model["errors"]
    assert "default" in model["orgs"]
    assert model["defaults"]["org"] == "default"
    assert model["defaults"]["position"] == "member"
    assert model["positions"]["member"]["flat"] is True
    assert "default" in model["roles"] or "member" in model["roles"]
    # 回退模型仍可做 owner 映射
    mapped = org.map_legacy_owner("someone", model)
    assert mapped["org"] == "default"
    assert mapped["position"] == "member"


def test_missing_config_file_fallback_default_org(tmp_path):
    model = org.load_org_config(tmp_path / "does-not-exist.yaml")
    assert model["valid"] is False
    assert model["fallback"] is True
    assert model["errors"]
    assert model["defaults"]["org"] == "default"


# ---------------------------------------------------------------------------
# 2. 热加载：不重启进程，文件一改新配置即生效
# ---------------------------------------------------------------------------

def test_hot_reload_new_config_takes_effect_without_restart(tmp_path):
    path = _write(tmp_path, "hot.yaml", """version: 1
orgs:
  default:
    name: 组织V1
    teams:
      - default
roles:
  member:
    permissions: [read]
positions:
  member:
    name: 成员V1
    role: member
    flat: true
defaults:
  org: default
  team: default
  position: member
  role: member
""")
    first = org.load_org_config(path)
    assert first["valid"] is True, first["errors"]
    assert first["orgs"]["default"]["name"] == "组织V1"
    assert org.role_permissions("member", first) == ["read"]
    assert org.find_member("erin", first) is None
    # 命中缓存时配置未变（返回同内容的副本）
    again = org.load_org_config(path)
    assert again["orgs"]["default"]["name"] == "组织V1"

    # 原地改配置（同一路径）：加团队/成员、扩权限、改岗位名
    path.write_text("""version: 1
orgs:
  default:
    name: 组织V2
    teams:
      - default
      - newteam
roles:
  member:
    permissions: [add_goal, read]
positions:
  member:
    name: 成员V2
    role: member
    flat: true
defaults:
  org: default
  team: default
  position: member
  role: member
members:
  - id: erin
    org: default
    team: newteam
    position: member
""", encoding="utf-8")
    # 确保文件签名变化（部分文件系统 mtime 精度粗，显式 +2s 更稳）
    st = path.stat()
    os.utime(path, (st.st_atime, st.st_mtime + 2))

    # 不重启、不手动清缓存，再次加载即生效
    second = org.load_org_config(path)
    assert second["valid"] is True, second["errors"]
    assert second["orgs"]["default"]["name"] == "组织V2"
    assert "newteam" in second["orgs"]["default"]["teams"]
    assert second["positions"]["member"]["name"] == "成员V2"
    assert org.role_permissions("member", second) == ["add_goal", "read"]
    erin = org.find_member("erin", second)
    assert erin is not None and erin["team"] == "newteam"
    assert org.map_legacy_owner("erin", second)["team"] == "newteam"

    # 显式 force 重载也一致
    third = org.reload_org_config(path)
    assert third["orgs"]["default"]["name"] == "组织V2"


# ---------------------------------------------------------------------------
# 3. 旧 owner → 默认组织/岗位映射 + 逐字段可读写 diff 为空
# ---------------------------------------------------------------------------

def test_map_legacy_owner_default_and_registered_member():
    model = org.load_org_config(REPO_ORG_YAML)
    # 未登记老 owner → 默认组织 + 默认扁平岗位（owner 原值保留）
    mapped = org.map_legacy_owner("老员工", model)
    assert mapped == {
        "owner": "老员工", "org": "default", "team": "default",
        "position": "member", "role": "member", "mapped": False,
    }
    # 空 owner 也回退默认组织/岗位，不崩
    empty = org.map_legacy_owner("", model)
    assert empty["org"] == "default" and empty["position"] == "member"
    assert empty["owner"] == ""
    # 已登记成员按其配置映射
    alice = org.map_legacy_owner("alice", model)
    assert alice["org"] == "teamA" and alice["team"] == "alpha"
    assert alice["position"] == "member" and alice["role"] == "member"
    assert alice["mapped"] is True

    # map_legacy_record：已有字段优先，不动原字段
    rec = {"id": "G-0001", "owner": "老员工", "title": "旧目标",
           "status": "done", "body": "正文"}
    mapped_rec = org.map_legacy_record(rec, model)
    assert mapped_rec["org"] == "default"
    assert mapped_rec["position"] == "member"
    assert mapped_rec["title"] == "旧目标" and mapped_rec["body"] == "正文"
    assert rec == {"id": "G-0001", "owner": "老员工", "title": "旧目标",
                   "status": "done", "body": "正文"}  # 原 dict 不被改
    existing = {"owner": "老员工", "org": "teamA", "team": "alpha",
                "position": "lead", "role": "operator"}
    kept = org.map_legacy_record(existing, model)
    assert kept["org"] == "teamA" and kept["position"] == "lead"


def test_legacy_owner_mapping_preserves_fields_diff_empty(tmp_path):
    root = tmp_path / "data"
    goal_path = _md(root / "goals" / "G-0001-老目标.md",
                    ["id: G-0001", "title: 老目标", "priority: P1",
                     "deadline: 2026-12-31", "auto_decompose: true",
                     "owner: 老员工", "status: done"],
                    "## 目标描述\n旧 owner 映射不改正文。\n")
    draft_path = _md(root / "drafts" / "D-0001-老草稿.md",
                     ["id: D-0001", "title: 老草稿", "risk: low",
                      "approval: approved", "owner: alice"],
                     "## 草稿正文\n拆成 2 张卡。\n")
    result_path = root / "results" / "T-1001.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(
        {"task": "T-1001", "status": "done", "summary": "老结果摘要"},
        ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    snapshots = {str(p): paths.snapshot_record("md", p)
                 for p in (goal_path, draft_path)}
    before_fields = {k: paths.snapshot_fields(v)
                     for k, v in snapshots.items()}

    model = org.load_org_config(REPO_ORG_YAML)
    log_file = tmp_path / "beacon.log"
    # dry-run：只报告不写盘
    raw_before = {p: Path(p).read_bytes() for p in events_paths(root)}
    dry = org.apply_legacy_owner_mapping(
        root, model=model, dry_run=True, log_file=log_file)
    assert dry["ok"] is True
    assert dry["changed"] == 2
    assert dry["diffs"] == []
    for p, raw in raw_before.items():
        assert Path(p).read_bytes() == raw, "dry-run 不得写盘"

    res = org.apply_legacy_owner_mapping(root, model=model,
                                         log_file=log_file)
    assert res["ok"] is True, res
    assert res["changed"] == 2 and res["unchanged"] == 0
    assert res["diffs"] == []

    # 逐字段可读写：title/body/status 等与映射前 diff 为空
    for key, before in snapshots.items():
        after = paths.snapshot_record("md", key)
        assert paths.diff_snapshots(
            before, after, ignore_keys=("org", "team", "position", "role")) \
            == []
        after_fields = paths.snapshot_fields(after)
        assert after_fields["title"] == before_fields[key]["title"]
        assert after_fields["body"] == before_fields[key]["body"]
        assert after_fields["status"] == before_fields[key]["status"]

    goal_meta, goal_body = goals.parse_frontmatter(
        goal_path.read_text(encoding="utf-8"))
    assert goal_meta["owner"] == "老员工"            # owner 原值保留
    assert goal_meta["org"] == "default"            # 默认组织
    assert goal_meta["team"] == "default"
    assert goal_meta["position"] == "member"        # 默认扁平岗位
    assert goal_meta["role"] == "member"
    assert goal_meta["title"] == "老目标"
    assert goal_meta["status"] == "done"
    assert "旧 owner 映射不改正文" in goal_body

    draft_meta, _ = goals.parse_frontmatter(
        draft_path.read_text(encoding="utf-8"))
    assert draft_meta["owner"] == "alice"
    assert draft_meta["org"] == "teamA" and draft_meta["team"] == "alpha"

    # 逐字段可读写：用 org.update_record_fields 同值写回（行级保留其余字段/正文）
    post_mapping = {str(p): paths.snapshot_record("md", p)
                    for p in (goal_path, draft_path)}
    org.update_record_fields(goal_path, {"status": "done",
                                         "priority": "P1"})
    org.update_record_fields(draft_path, {"approval": "approved"})
    for key, before in post_mapping.items():
        after = paths.snapshot_record("md", key)
        assert paths.diff_snapshots(before, after) == []  # 写回 diff 为空
    reread_meta, reread_body = goals.parse_frontmatter(
        goal_path.read_text(encoding="utf-8"))
    assert reread_meta["org"] == "default"
    assert reread_meta["position"] == "member"
    assert reread_meta["owner"] == "老员工"
    assert "旧 owner 映射不改正文" in reread_body

    # 幂等：第二次映射 changed=0
    again = org.apply_legacy_owner_mapping(root, model=model)
    assert again["ok"] is True and again["changed"] == 0
    assert again["unchanged"] == 2
    assert result_path.exists()
    events = [json.loads(line) for line in
              log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(e.get("action") == "org.owner_mapping"
               and e.get("changed") == 2 for e in events)


def events_paths(root: Path) -> list[Path]:
    return sorted(p for sub in ("goals", "drafts")
                  for p in (root / sub).glob("*.md") if p.is_file())


# ---------------------------------------------------------------------------
# 4. 反证：故意破坏一处映射/配置，对应校验必须红
# ---------------------------------------------------------------------------

def test_negative_broken_mapping_must_turn_red(monkeypatch):
    model = org.load_org_config(REPO_ORG_YAML)
    good = org.map_legacy_owner("老员工", model)
    assert good["org"] == "default" and good["position"] == "member"

    # 反证：故意破坏一处映射（把默认组织映射成 teamB）→ 断言必须红
    original = org.map_legacy_owner
    monkeypatch.setattr(
        org, "map_legacy_owner",
        lambda owner, m=None: {**original(owner, m), "org": "teamB"})
    with pytest.raises(AssertionError):
        assert org.map_legacy_owner("老员工", model)["org"] == "default"
    monkeypatch.setattr(org, "map_legacy_owner", original)


def test_negative_corrupted_config_must_fail_schema_check():
    raw = paths.parse_simple_yaml("""version: 1
orgs:
  default:
    name: 默认组织
    teams: [default]
defaults:
  org: default
  team: default
  position: member
  role: member
""")
    ok, errors, model = org.validate_org_config(raw)
    assert ok is True and errors == []
    # 反证：故意把默认岗位改到不存在的岗位 → 校验必红
    raw["defaults"]["position"] = "ghost_position"
    ok2, errors2, _ = org.validate_org_config(raw)
    assert ok2 is False
    assert any("position" in e for e in errors2)
    # 再反证：破坏成员 org 引用 → 校验必红
    raw["defaults"]["position"] = "member"
    raw["members"] = [{"id": "x", "org": "ghost_org"}]
    ok3, errors3, _ = org.validate_org_config(raw)
    assert ok3 is False
    assert any("members" in e for e in errors3)