# -*- coding: utf-8 -*-
"""T-1173 · V13 A-4 工作流编排接入主链路（workflow.yaml 驱动）测试。

硬验收：
- 传入 workflow.yaml 时各阶段开关 100% 生效（关闭的阶段 0 次执行）；
- 越权阶段开关必拒（403 + 审计）；
- 未传 workflow 时 orchestrator 行为与基线逐字节一致（diff 为空）；
- 反证：忽略阶段开关，测试必须红。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from beacon import auto_decompose as auto_dec_mod  # noqa: E402
from beacon import closer as closer_mod  # noqa: E402
from beacon import dispatcher as disp_mod  # noqa: E402
from beacon import goals as goals_mod  # noqa: E402
from beacon import orchestrator as orch  # noqa: E402
from beacon import org as org_mod  # noqa: E402
from beacon import permissions as perm  # noqa: E402
from beacon import report as report_mod  # noqa: E402
from beacon import workflow_contract as wc  # noqa: E402
from beacon import workflow_runner as wf_runner  # noqa: E402

ALL_STAGES = ("goal", "decompose", "approve", "dispatch", "watchdog",
              "close", "report")


@pytest.fixture(autouse=True)
def _lightmem_env(monkeypatch):
    monkeypatch.setenv("BEACON_LIGHTMEM_TENANT", "tenant-test")
    monkeypatch.setenv("BEACON_LIGHTMEM_USER", "user-test")
    monkeypatch.setenv("BEACON_LIGHTMEM_TOKEN", "tok-test-secret")


def _model():
    return org_mod.load_org_config(root=str(ROOT))


def _audit_actions(log_file: Path) -> list[str]:
    if not log_file.exists():
        return []
    return [json.loads(line).get("action")
            for line in log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _workflow(*, disabled=(), params=None, wf_id="wf-test"):
    """按 config/workflow_schema.yaml 默认值构造合法 workflow（approve 默认 auto）。"""
    schema = wc.load_schema()
    stages = {}
    for name in schema["stage_order"]:
        node = schema["stages"][name]
        stages[name] = {
            "enabled": name not in disabled,
            "required_permission": node["required_permission"],
            "params": dict(node["params"]),
        }
    stages["approve"]["params"]["mode"] = "auto"
    for stage, overrides in (params or {}).items():
        stages[stage]["params"].update(overrides)
    return {"id": wf_id, "title": "测试流", "stages": stages}


def _dump_workflow_yaml(wf: dict, path: Path) -> Path:
    lines = [f"id: {wf.get('id', '')}", f"title: {wf.get('title', '')}",
             "stages:"]
    for name, node in wf["stages"].items():
        lines.append(f"  {name}:")
        lines.append(f"    enabled: {'true' if node['enabled'] else 'false'}")
        lines.append(f"    required_permission: {node['required_permission']}")
        lines.append("    params:")
        for key, value in node["params"].items():
            lines.append(f"      {key}: {value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _actor(position, actor_id="u-test", org="default", team="default"):
    return {"id": actor_id, "org": org, "team": team, "position": position}


# ---------- workflow_runner：加载 / 开关 / 参数 / 授权 ----------

def test_load_workflow_yaml_and_normalize_idempotent(tmp_path):
    wf = _workflow(wf_id="wf-demo")
    path = _dump_workflow_yaml(wf, tmp_path / "workflow.yaml")
    loaded = wf_runner.load_workflow(path)
    assert loaded["id"] == "wf-demo"
    assert list(loaded["stages"]) == list(ALL_STAGES)
    # normalize 幂等（二次 normalize diff 为空）
    again = wf_runner.normalize(loaded)
    assert again == loaded
    assert wf_runner.normalize(again) == loaded


def test_load_workflow_from_app_record_variants(tmp_path):
    wf = _workflow(wf_id="wf-app")
    # 1) 内联 dict
    loaded = wf_runner.load_workflow({"workflow": wf})
    assert loaded["id"] == "wf-app"
    # 2) workflow_path
    path = _dump_workflow_yaml(wf, tmp_path / "flow.yaml")
    loaded2 = wf_runner.load_workflow({"workflow_path": str(path)})
    assert loaded2["id"] == "wf-app"
    # 3) workflow_ref → search_dir/<ref>.yaml
    _dump_workflow_yaml(wf, tmp_path / "wf-app.yaml")
    loaded3 = wf_runner.load_workflow({"workflow_ref": "wf-app"},
                                      search_dir=tmp_path)
    assert loaded3["id"] == "wf-app"


def test_load_workflow_errors(tmp_path):
    with pytest.raises(wf_runner.WorkflowError):
        wf_runner.load_workflow(tmp_path / "nope.yaml")
    with pytest.raises(wf_runner.WorkflowError):
        wf_runner.load_workflow({"workflow_ref": "wf-not-exist"},
                                search_dir=tmp_path)
    with pytest.raises(wf_runner.WorkflowError):
        wf_runner.load_workflow({"stages": {"goal": {}}})


def test_stage_enabled_and_params_for_seven_stages():
    wf = _workflow(disabled=("approve", "report"),
                   params={"dispatch": {"max_concurrency": 2},
                           "watchdog": {"mode": "block"}})
    for stage in ALL_STAGES:
        assert wf_runner.stage_enabled(wf, stage) is (stage not in ("approve", "report"))
    assert wf_runner.stage_params(wf, "dispatch")["max_concurrency"] == 2
    assert wf_runner.stage_params(wf, "watchdog")["mode"] == "block"
    assert wf_runner.active_stages(wf) == [
        s for s in ALL_STAGES if s not in ("approve", "report")]
    with pytest.raises(wf_runner.WorkflowError):
        wf_runner.stage_enabled(wf, "nope")


def test_authorize_workflow_owner_allowed(tmp_path):
    wf = _workflow()
    log = tmp_path / "beacon.log"
    decision = wf_runner.authorize_workflow(_actor("owner"), wf, perm,
                                            model=_model(), log_file=log)
    assert decision["allow"] is True
    assert decision["denied_stages"] == []
    assert "workflow.authorize" in _audit_actions(log)


def test_authorize_workflow_privilege_denied_403_with_audit(tmp_path):
    wf = _workflow()  # approve(approve)/close(land)/report(export) 对 lead 越权
    log = tmp_path / "beacon.log"
    with pytest.raises(wf_runner.WorkflowPermissionError) as ei:
        wf_runner.authorize_workflow(_actor("lead"), wf, perm,
                                     model=_model(), log_file=log)
    assert ei.value.status_code == 403
    assert ei.value.decision["allow"] is False
    denied = ei.value.decision["denied_stages"]
    assert "approve" in denied and "close" in denied and "report" in denied
    actions = _audit_actions(log)
    assert "workflow.authorize_denied" in actions
    assert "permission.denied" in actions

    # 关闭越权阶段后，lead 的 switch 校验通过（越权阶段开关被禁用即不校验）
    wf_off = _workflow(disabled=("approve", "close", "report"))
    ok = wf_runner.authorize_workflow(_actor("lead"), wf_off, perm,
                                      model=_model(), log_file=log)
    assert ok["allow"] is True


# ---------- 编排器测试夹具 ----------

class _Completed:
    def __init__(self, rc, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class _FakeHarness:
    def __init__(self, plan):
        self.plan = plan
        self.calls = []

    def decompose(self, goal_text, context):
        self.calls.append(goal_text)
        return json.dumps(self.plan, ensure_ascii=False)


class _FakeHive:
    def __init__(self, root, next_id=9600):
        self.root = Path(root)
        self.next_id = next_id
        self.cards = {}
        self.calls = []

    def __call__(self, cmd, cwd, timeout=120.0):
        cmd = list(cmd)
        self.calls.append(cmd)
        if "new" in cmd:
            self.next_id += 1
            cid = f"T-{self.next_id}"
            title = (cmd[cmd.index("--title") + 1] if "--title" in cmd else "")
            self.cards[cid] = {"id": cid, "state": "ready",
                               "title": title, "goal_id": "G-0001"}
            return _Completed(0, f"已创建 {cid}", "")
        if "assign" in cmd:
            cid = cmd[cmd.index("assign") + 1] if "assign" in cmd else ""
            if cid in self.cards:
                self.cards[cid]["state"] = "assigned"
            return _Completed(0, "", "")
        if "list" in cmd:
            return _Completed(0, json.dumps(list(self.cards.values()),
                                            ensure_ascii=False), "")
        if "close" in cmd:
            cid = cmd[cmd.index("close") + 1] if "close" in cmd else ""
            if cid in self.cards:
                self.cards[cid]["state"] = "done"
            return _Completed(0, f"已关闭 {cid}", "")
        return _Completed(0, "", "")


class _FakePoster:
    def __init__(self):
        self.calls = []

    def __call__(self, url, payload, token="", timeout=10.0):
        self.calls.append(payload)
        return {"id": f"mem-{len(self.calls):03d}"}


def _plan_docs(n=2):
    return [
        {"title": f"文档卡片{i + 1}",
         "verify": "python -m pytest -q tests/test_goals.py",
         "depends_on": [] if i == 0 else [f"文档卡片{i}"],
         "needs": ["code"], "paths": [f"docs/a{i}.md"],
         "body": "文档/示例"}
        for i in range(n)
    ]


def _setup_root(root: Path, *, goals=1):
    for i in range(goals):
        goals_mod.add_goal(root / "goals", f"工作流目标{i + 1}", priority="P1",
                           owner="skywalk", body="验收")
    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "agents.csv").write_text(
        "name,host,mode,repos\nteleagent-win,win10,manual,beacon;light\n",
        encoding="utf-8")


def _run(root: Path, workflow=None, *, plan=None, goals=1):
    _setup_root(root, goals=goals)
    harness = _FakeHarness(plan if plan is not None else _plan_docs(2))
    hive = _FakeHive(root)
    poster = _FakePoster()
    result = orch.run_once(
        {"hive_dir": str(root / "fake-hive")}, root=root,
        harness=harness, hive_runner=hive, poster=poster,
        context_provider=lambda goal: {}, workflow=workflow)
    return result, harness, hive, poster


def _spy(monkeypatch, module, attr):
    calls = {"n": 0}
    orig = getattr(module, attr)

    def wrapper(*args, **kwargs):
        calls["n"] += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(module, attr, wrapper)
    return calls


# ---------- 七阶段开关 100% 生效（关闭阶段 0 次执行） ----------

@pytest.mark.parametrize("stage,spy_key,skip_check", [
    ("goal", "harness", lambda r: r["goals"] == 0),
    ("decompose", "harness",
     lambda r: r["decompose"].get("disabled") is True
     and r["decompose"]["decomposed"] == []),
    ("approve", "auto_dec",
     lambda r: r["approve"].get("skipped") is True
     and r["approve"].get("reason") == "workflow_stage_disabled"),
    ("dispatch", "dispatch_load",
     lambda r: r["dispatch"].get("skipped") is True
     and r["dispatch"]["published"] == []),
    ("watchdog", "watchdog",
     lambda r: r["watchdog"].get("skipped") is True),
    ("close", "closer_list", lambda r: r["closer"].get("skipped") is True
     and r["closer"]["closed"] == []),
    ("report", "report_write",
     lambda r: r["report"].get("skipped") is True
     and r["report"]["written"] is False),
])
def test_disabled_stage_executes_zero_times(tmp_path, monkeypatch, stage,
                                            spy_key, skip_check):
    spies = {
        "harness": _spy(monkeypatch, orch, "_decompose_goal"),
        "auto_dec": _spy(monkeypatch, auto_dec_mod, "process"),
        "dispatch_load": _spy(monkeypatch, disp_mod, "load_approved_drafts"),
        "watchdog": _spy(monkeypatch, orch, "_watchdog_stage"),
        "closer_list": _spy(monkeypatch, closer_mod, "list_landed"),
        "report_write": _spy(monkeypatch, report_mod, "write_daily"),
    }
    root = tmp_path / stage
    # approve 阶段单独观测时同时关闭 decompose：decomposer 的质量门禁内部也会
    # 复用 auto_decompose.process（属分解阶段），避免把 decompose 的内部调用误计入
    disabled = (stage, "decompose") if stage == "approve" else (stage,)
    wf = _workflow(disabled=disabled)
    result, _, _, _ = _run(root, workflow=wf)
    assert result["errors"] == []
    assert spies[spy_key]["n"] == 0, f"关闭阶段 {stage} 仍被执行"
    assert skip_check(result)
    # 报告阶段关闭时不应落盘日报
    if stage == "report":
        assert not (root / "reports" / "daily.md").exists()


def test_all_stages_enabled_executes_every_stage(tmp_path, monkeypatch):
    spies = {
        "harness": _spy(monkeypatch, orch, "_decompose_goal"),
        "auto_dec": _spy(monkeypatch, auto_dec_mod, "process"),
        "dispatch_load": _spy(monkeypatch, disp_mod, "load_approved_drafts"),
        "watchdog": _spy(monkeypatch, orch, "_watchdog_stage"),
        "closer_list": _spy(monkeypatch, closer_mod, "list_landed"),
        "report_write": _spy(monkeypatch, report_mod, "write_daily"),
    }
    root = tmp_path / "all-on"
    wf = _workflow()
    result, _, _, _ = _run(root, workflow=wf)
    assert result["errors"] == []
    assert all(spy["n"] > 0 for spy in spies.values()), spies
    assert result["workflow"]["stages"] == {s: True for s in ALL_STAGES}


# ---------- 阶段参数生效 ----------

def test_approve_human_mode_skips_auto_approve(tmp_path):
    root = tmp_path / "human"
    wf = _workflow(params={"approve": {"mode": "human"}})
    result, _, hive, _ = _run(root, workflow=wf)
    assert result["approve"]["skipped"] is True
    assert result["approve"]["reason"] == "workflow_approve_mode_human"
    assert result["dispatch"]["published"] == []
    assert not any("new" in cmd for cmd in hive.calls)


def test_decompose_max_paths_caps_plan(tmp_path):
    root = tmp_path / "max_paths"
    wf = _workflow(params={"decompose": {"max_paths": 1}})
    result, _, _, _ = _run(root, workflow=wf, plan=_plan_docs(3))
    assert result["decompose"]["decomposed"][0]["count"] == 1


def test_dispatch_max_concurrency_and_serial(tmp_path):
    root_cap = tmp_path / "cap"
    wf_cap = _workflow(params={"dispatch": {"max_concurrency": 1}})
    cap_result, _, _, _ = _run(root_cap, workflow=wf_cap, plan=_plan_docs(3))
    assert len(cap_result["dispatch"]["published"]) == 1

    root_serial = tmp_path / "serial"
    wf_serial = _workflow(params={"dispatch": {"strategy": "serial"}})
    serial_result, _, _, _ = _run(root_serial, workflow=wf_serial,
                                  plan=_plan_docs(3))
    assert len(serial_result["dispatch"]["published"]) == 1

    root_all = tmp_path / "all"
    all_result, _, _, _ = _run(root_all, workflow=_workflow(),
                               plan=_plan_docs(3))
    assert len(all_result["dispatch"]["published"]) == 3


def test_watchdog_ignore_mode_skips_stage(tmp_path):
    root = tmp_path / "wd_ignore"
    wf = _workflow(params={"watchdog": {"mode": "ignore"}})
    result, _, _, _ = _run(root, workflow=wf)
    assert result["watchdog"]["skipped"] is True
    assert result["watchdog"]["reason"] == "workflow_watchdog_mode_ignore"


def test_goal_max_caps_active_goals(tmp_path):
    root = tmp_path / "goal_max"
    wf = _workflow(params={"goal": {"max": 1}})
    result, _, _, _ = _run(root, workflow=wf, goals=2)
    assert result["goals"] == 1


def test_report_json_mode_writes_json(tmp_path):
    root = tmp_path / "report_json"
    wf = _workflow(params={"report": {"mode": "json"}})
    result, _, _, _ = _run(root, workflow=wf)
    assert result["report"]["written"] is True
    assert result["report"]["mode"] == "json"
    data = json.loads(Path(result["report"]["path"]).read_text(encoding="utf-8"))
    assert "stats" in data and "conclusions" in data


# ---------- 未传 workflow：与 V10 基线逐字节一致 ----------

def _normalize_result(result: dict, root: Path) -> dict:
    data = copy.deepcopy(result)
    data.pop("workflow", None)
    if isinstance(data.get("closer"), dict):
        data["closer"].pop("strategy", None)
    text = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    # Windows 路径经 json.dumps 后反斜杠被转义（C:\\...），直接 replace(str(root))
    # 匹配不到；用 json.dumps 取转义后的字符串再替换。POSIX 格式也一并归一化。
    escaped = json.dumps(str(root), ensure_ascii=False)[1:-1]
    text = text.replace(escaped, "<ROOT>")
    text = text.replace(str(root), "<ROOT>")
    text = text.replace(root.as_posix(), "<ROOT>")
    return json.loads(text)


def test_no_workflow_result_matches_v10_baseline(tmp_path):
    root_v10 = tmp_path / "v10"
    res_v10, _, _, _ = _run(root_v10, workflow=None)

    root_wf = tmp_path / "wf_default"
    res_wf, _, _, _ = _run(root_wf, workflow=_workflow())

    assert "workflow" not in res_v10
    assert "workflow" in res_wf
    assert _normalize_result(res_v10, root_v10) == \
        _normalize_result(res_wf, root_wf)


def test_no_workflow_signature_backward_compatible(tmp_path):
    # 不传 workflow 关键字时签名与旧调用完全兼容
    root = tmp_path / "no_wf"
    _setup_root(root)
    result = orch.run_once(
        {"hive_dir": str(root / "fake-hive")}, root=root,
        harness=_FakeHarness(_plan_docs(1)),
        hive_runner=_FakeHive(root), poster=_FakePoster(),
        context_provider=lambda goal: {})
    assert "workflow" not in result
    assert result["errors"] == []


# ---------- 反证：忽略阶段开关，测试必须红 ----------

def test_counterproof_ignore_stage_switch_turns_red(tmp_path, monkeypatch):
    def _decompose_called_when_disabled(base: Path) -> int:
        result, harness, _, _ = _run(base, workflow=_workflow(
            disabled=("decompose",)))
        assert result["decompose"].get("disabled") is True
        return len(harness.calls)

    # 基线：decompose 关闭 → 0 次执行（断言绿）
    assert _decompose_called_when_disabled(tmp_path / "ok") == 0

    # 反证：把 stage_enabled 换成恒 True（等于忽略开关）→ 关闭阶段被执行，断言必红
    monkeypatch.setattr(wf_runner, "stage_enabled",
                        lambda workflow, stage, **kw: True)
    with pytest.raises(AssertionError):
        assert _decompose_called_when_disabled(tmp_path / "bad") == 0