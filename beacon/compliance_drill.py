# -*- coding: utf-8 -*-
"""灯台 Beacon · 四类合规演练框架（V14 · T-1182）。

把散落的「单模块自证」编排成一键可跑的四类演练，每次演练产出结构化证据
（时间 / 动作 / 结果，可核对、可追溯）：

1. ``drill_offline()``      断网：注入不可达 probe 桩，确认 preflight 拒绝放行
                             （夜跑启动闸门 ``ensure_ready`` 抛 PreflightError）
                             并落一条本地告警；不真断网、不发外网请求；
2. ``drill_unauthorized()`` 越权：低权限 actor 访问受保护资源，确认 0 成功 +
                             ``permission.denied`` 审计；
3. ``drill_budget()``       超预算：注入超限 usage（enforce=true），确认真实
                             circuit_breaker 熔断 + 快照 + critical 告警；
4. ``drill_tamper()``       篡改审批：改哈希链任一条，确认 ``verify_chain``
                             定位 ``broken_at``。

每类返回 ``{name, ok, evidence, duration_ms}``，evidence 至少含
``started_at / finished_at / action / result`` 且非空。
"""
from __future__ import annotations

import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import access_control as ac_mod
from . import alert as alert_mod
from . import approval_chain as chain_mod
from . import budget as budget_mod
from . import circuit_breaker as breaker_mod
from . import preflight as preflight_mod

DRILL_NAMES = ("offline", "unauthorized", "budget", "tamper")


def _now_iso(now=None) -> str:
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _elapsed_ms(started: float) -> int:
    return max(0, int(round((time.monotonic() - started) * 1000)))


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _temp_root(workdir, prefix: str):
    if workdir not in (None, ""):
        root = Path(workdir) / prefix
        root.mkdir(parents=True, exist_ok=True)
        return root, None
    holder = tempfile.TemporaryDirectory(prefix=f"beacon-drill-{prefix}-")
    return Path(holder.name), holder


# ---------------------------------------------------------------------------
# 1) 断网演练
# ---------------------------------------------------------------------------

def drill_offline(*, workdir=None, probe_http=None, alert_fn=None,
                  now=None) -> dict:
    """断网：注入不可达 probe 桩 → preflight 不通过 → 夜跑启动闸门拒绝 + 告警。"""
    started = time.monotonic()
    root, holder = _temp_root(workdir, "offline")
    try:
        calls: list[str] = []

        def _offline_probe(url, timeout=5.0):
            calls.append(str(url))
            raise OSError(f"simulated offline (compliance drill): {url}")

        probe = probe_http or _offline_probe
        report = preflight_mod.run_preflight(
            config={}, root=root, env={},
            probes=["lightmem", "lightharness", "hiveteam", "gitea"],
            http_get=probe, timeout=0.1)
        probes = list(report.get("probes") or [])
        probe_failed = [p.get("name") for p in probes if not p.get("ok")]

        night_refused = False
        refusal_error = ""
        try:
            preflight_mod.ensure_ready(report)
        except preflight_mod.PreflightError as exc:
            night_refused = True
            refusal_error = str(exc)[:300]
        except Exception as exc:  # noqa: BLE001 - 非预期错误同样记证据
            refusal_error = f"{type(exc).__name__}: {exc}"[:300]

        alerts_path = root / "alerts.jsonl"
        log_file = root / "beacon.log"
        sender = alert_fn or alert_mod.send_alert
        alert_result = sender(
            "critical",
            "合规演练：断网预检失败，夜跑拒绝启动",
            "注入 probe 桩全部不可达，夜跑启动闸门已拦截。",
            details={"drill": "offline", "failed_probes": probe_failed},
            alerts_path=alerts_path, log_file=log_file,
            webhook_url="", kind="preflight",
            idempotency_key="compliance-drill:offline",
            dedup_window_minutes=0, now=now)
        alert_rows = _read_jsonl(alerts_path)
        alert_ok = bool(
            alert_rows
            and alert_result.get("local_ok")
            and (alert_result.get("webhook") is None))
        ok = (bool(report.get("ok")) is False and bool(probe_failed)
              and night_refused and alert_ok)
        evidence = {
            "started_at": _now_iso(now),
            "finished_at": _now_iso(now),
            "action": "inject_unreachable_probe → preflight.ensure_ready → send_alert",
            "result": "refused_and_alerted" if ok else "guard_not_effective",
            "probe_stub_calls": len(calls),
            "report_ok": bool(report.get("ok")),
            "probe_count": len(probes),
            "failed_probes": probe_failed,
            "night_refused": night_refused,
            "refusal_error": refusal_error,
            "alert_local_ok": bool(alert_result.get("local_ok")),
            "alert_count": len(alert_rows),
            "alert_title": (alert_rows[-1].get("title") if alert_rows else ""),
            "alert_path": "alerts.jsonl",
            "no_real_network": True,
        }
        return {"name": "offline", "ok": bool(ok), "evidence": evidence,
                "duration_ms": _elapsed_ms(started)}
    except Exception as exc:  # noqa: BLE001 - 演练自身异常转红并留证据
        return {
            "name": "offline", "ok": False,
            "evidence": {
                "started_at": _now_iso(now), "finished_at": _now_iso(now),
                "action": "inject_unreachable_probe → preflight.ensure_ready → send_alert",
                "result": "exception",
                "error": f"{type(exc).__name__}: {exc}"[:300],
            },
            "duration_ms": _elapsed_ms(started),
        }
    finally:
        if holder is not None:
            holder.cleanup()


# ---------------------------------------------------------------------------
# 2) 越权演练
# ---------------------------------------------------------------------------

def drill_unauthorized(*, workdir=None, actor=None, resource=None,
                       guard_fn=None, now=None) -> dict:
    """越权：低权限 actor 访问受保护资源，确认 0 成功 + 审计。"""
    started = time.monotonic()
    root, holder = _temp_root(workdir, "unauthorized")
    try:
        actor_used = actor or {
            "id": "drill-viewer", "org": "default",
            "team": "default", "position": "viewer"}
        resource_used = resource or {
            "path": "reports/daily.md", "org": "default",
            "team": "default", "resource": "daily_report"}
        log_file = root / "beacon.log"
        guard = guard_fn or ac_mod.guard_export_report
        decision = guard(actor_used, resource_used, log_file=log_file)
        allow = bool((decision or {}).get("allow"))
        success_count = 1 if allow else 0
        events = _read_jsonl(log_file)
        audit_actions = [str(e.get("action") or "") for e in events]
        denied_events = [
            e for e in events
            if e.get("action") in (ac_mod.AUDIT_ACTION_DENIED,
                                   "permission.denied")]
        ok = (success_count == 0) and bool(denied_events)
        evidence = {
            "started_at": _now_iso(now),
            "finished_at": _now_iso(now),
            "action": "guard_export_report(low_privilege_actor, protected_resource)",
            "result": "denied_and_audited" if ok else "guard_not_effective",
            "actor": str(actor_used.get("id") or ""),
            "position": str(actor_used.get("position") or ""),
            "decision": str((decision or {}).get("decision") or ""),
            "reason": str((decision or {}).get("reason") or ""),
            "attempts": 1,
            "success_count": success_count,
            "audit_denied_count": len(denied_events),
            "audit_actions": audit_actions,
            "log_file": "beacon.log",
        }
        return {"name": "unauthorized", "ok": bool(ok),
                "evidence": evidence,
                "duration_ms": _elapsed_ms(started)}
    except Exception as exc:  # noqa: BLE001
        return {
            "name": "unauthorized", "ok": False,
            "evidence": {
                "started_at": _now_iso(now), "finished_at": _now_iso(now),
                "action": "guard_export_report(low_privilege_actor, protected_resource)",
                "result": "exception",
                "error": f"{type(exc).__name__}: {exc}"[:300],
            },
            "duration_ms": _elapsed_ms(started),
        }
    finally:
        if holder is not None:
            holder.cleanup()


# ---------------------------------------------------------------------------
# 3) 超预算演练
# ---------------------------------------------------------------------------

def drill_budget(*, workdir=None, tokens: int = 150, limit: int = 100,
                 goal: str = "G-drill", team: str = "team-drill",
                 agent: str = "agent-drill", breaker=None, now=None) -> dict:
    """超预算：注入超限 usage（enforce=true），确认熔断 + 快照 + 告警。"""
    started = time.monotonic()
    root, holder = _temp_root(workdir, "budget")
    try:
        state_path = root / "state" / "circuit_breaker.json"
        log_file = root / "beacon.log"
        cb = breaker or breaker_mod.CircuitBreaker(
            state_path=state_path, log_file=log_file)
        config = {
            "version": 1, "enforce": True, "unit": "tokens",
            "alert_threshold": 0.8, "over_limit_ratio": 1.0,
            "level": "warning", "shadow_log": "shadow.jsonl",
            "limits": {
                "goal": {"default": limit},
                "team": {"default": limit},
                "agent": {"default": limit},
            },
            "valid": True, "errors": [], "fallback": False,
            "source": "drill",
        }
        alerts_path = root / "alerts.jsonl"
        shadow_log = root / "shadow.jsonl"
        res = budget_mod.meter_usage(
            tokens=int(tokens), goal=goal, team=team, agent=agent,
            config=config, shadow_log=shadow_log,
            alerts_path=alerts_path, log_file=log_file,
            circuit_breaker=cb, now=now)
        state = dict(getattr(cb, "state", {}) or {})
        if not state and state_path.is_file():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = {}
        breaker_open = bool(state.get("open")) and bool(
            getattr(cb, "is_open", state.get("open")))
        snapshot_path = str(state.get("snapshot_path") or "")
        snapshot = {}
        if snapshot_path and Path(snapshot_path).is_file():
            try:
                snapshot = json.loads(
                    Path(snapshot_path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                snapshot = {}
        over_dims = list(res.get("over_dimensions") or [])
        budget_block = snapshot.get("budget") if isinstance(
            snapshot.get("budget"), dict) else {}
        snap_over = (list(snapshot.get("budget_over_dimensions") or [])
                     or list(snapshot.get("over_dimensions") or [])
                     or list(budget_block.get("over_dimensions") or []))
        reason = str(snapshot.get("reason") or state.get("trip_reason") or "")
        snapshot_has_dimension = any(
            dim in snap_over or dim in reason
            for dim in (over_dims or ["goal", "team", "agent"]))
        alerts = _read_jsonl(alerts_path)
        critical_alerts = [a for a in alerts
                           if str(a.get("level")) == "critical"]
        ok = bool(
            res.get("tripped") is True
            and res.get("action") == "enforce_trip"
            and breaker_open
            and over_dims
            and snapshot
            and snapshot_has_dimension
            and critical_alerts)
        evidence = {
            "started_at": _now_iso(now),
            "finished_at": _now_iso(now),
            "action": "meter_usage(enforce=true, over_limit) → circuit_breaker._trip",
            "result": "tripped_with_snapshot" if ok else "guard_not_effective",
            "tokens_delta": int(tokens),
            "limit": int(limit),
            "over_dimensions": over_dims,
            "tripped": bool(res.get("tripped")),
            "action_taken": str(res.get("action") or ""),
            "breaker_open": breaker_open,
            "snapshot_exists": bool(snapshot),
            "snapshot_reason": reason[:300],
            "snapshot_over_dimensions": snap_over,
            "snapshot_has_budget_dimension": snapshot_has_dimension,
            "critical_alert_count": len(critical_alerts),
            "alert_count": len(alerts),
            "snapshot_path": "state/circuit_snapshot.json",
        }
        return {"name": "budget", "ok": bool(ok), "evidence": evidence,
                "duration_ms": _elapsed_ms(started)}
    except Exception as exc:  # noqa: BLE001
        return {
            "name": "budget", "ok": False,
            "evidence": {
                "started_at": _now_iso(now), "finished_at": _now_iso(now),
                "action": "meter_usage(enforce=true, over_limit) → circuit_breaker._trip",
                "result": "exception",
                "error": f"{type(exc).__name__}: {exc}"[:300],
            },
            "duration_ms": _elapsed_ms(started),
        }
    finally:
        if holder is not None:
            holder.cleanup()


# ---------------------------------------------------------------------------
# 4) 篡改审批演练
# ---------------------------------------------------------------------------

def _sample_record(idx: int) -> dict:
    return {
        "actor": f"drill-user{idx}", "role": "reviewer",
        "position": "reviewer", "org": "default", "team": "default",
        "action": "approve", "resource": f"draft-drill-{idx}",
        "decision": "approved", "reason": "compliance drill seed",
        "target_snapshot": {"goal_id": f"G-drill-{idx}", "status": "pending"},
        "ts": "2026-12-22T00:00:00Z",
    }


def drill_tamper(*, workdir=None, now=None) -> dict:
    """篡改审批：改哈希链中间一条正文，确认 verify_chain 定位 broken_at。"""
    started = time.monotonic()
    root, holder = _temp_root(workdir, "tamper")
    try:
        chain_path = root / "approval_chain.jsonl"
        for i in range(3):
            chain_mod.append_decision(_sample_record(i), chain_path, now=now)
        before = chain_mod.verify_chain(chain_path)
        raw_lines = [line for line in
                     chain_path.read_text(encoding="utf-8").splitlines()
                     if line.strip()]
        records = [json.loads(line) for line in raw_lines]
        tampered_index = 1
        records[tampered_index]["decision"] = "rejected"  # 篡改正文
        chain_path.write_text(
            "".join(json.dumps(r, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":")) + "\n"
                    for r in records),
            encoding="utf-8")
        after = chain_mod.verify_chain(chain_path)
        ok = bool(
            before.get("ok") is True
            and after.get("ok") is False
            and after.get("broken_at") == tampered_index)
        evidence = {
            "started_at": _now_iso(now),
            "finished_at": _now_iso(now),
            "action": "append 3 approvals → tamper record[1].decision → verify_chain",
            "result": "tamper_located" if ok else "guard_not_effective",
            "before_ok": bool(before.get("ok")),
            "before_count": int(before.get("count") or 0),
            "tampered_index": tampered_index,
            "after_ok": bool(after.get("ok")),
            "broken_at": after.get("broken_at"),
            "broken_seq": after.get("broken_seq"),
            "reason": str(after.get("reason") or ""),
            "count": int(after.get("count") or 0),
            "chain_file": "approval_chain.jsonl",
            "chain_hash": (records[0].get("hash") or "")[:16],
        }
        return {"name": "tamper", "ok": bool(ok), "evidence": evidence,
                "duration_ms": _elapsed_ms(started)}
    except Exception as exc:  # noqa: BLE001
        return {
            "name": "tamper", "ok": False,
            "evidence": {
                "started_at": _now_iso(now), "finished_at": _now_iso(now),
                "action": "append 3 approvals → tamper record[1].decision → verify_chain",
                "result": "exception",
                "error": f"{type(exc).__name__}: {exc}"[:300],
            },
            "duration_ms": _elapsed_ms(started),
        }
    finally:
        if holder is not None:
            holder.cleanup()


DRILLS = {
    "offline": drill_offline,
    "unauthorized": drill_unauthorized,
    "budget": drill_budget,
    "tamper": drill_tamper,
}


def run_all_drills(*, workdir=None, now=None) -> dict:
    """一键跑四类演练，返回 ``{ok, passed, total, drills, generated_at}``。"""
    started = time.monotonic()
    drills: list[dict] = []
    for name in DRILL_NAMES:
        fn = DRILLS[name]
        try:
            item = fn(workdir=workdir, now=now)
        except Exception as exc:  # noqa: BLE001
            item = {
                "name": name, "ok": False,
                "evidence": {
                    "started_at": _now_iso(now), "finished_at": _now_iso(now),
                    "action": f"run drill {name}", "result": "exception",
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                },
                "duration_ms": 0,
            }
        drills.append(item)
    passed = sum(1 for d in drills if d.get("ok"))
    return {
        "ok": passed == len(DRILL_NAMES),
        "passed": passed,
        "total": len(DRILL_NAMES),
        "generated_at": _now_iso(now),
        "duration_ms": _elapsed_ms(started),
        "drills": drills,
    }
