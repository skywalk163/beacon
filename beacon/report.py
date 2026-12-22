# -*- coding: utf-8 -*-
"""灯台 Beacon · 晨间日报（文件 + webhook 双通道 + 纯文本摘要 + 成本列）。

「昨夜灯台值守：领 X 卡、完 Y 张、失败 Z 张」+ 结论摘要 + 下次建议 +
待审计数 + 成本列（账本可选）。webhook 通道的密钥只走环境变量
BEACON_REPORT_WEBHOOK / BEACON_REPORT_WEBHOOK_TOKEN（不进仓、不进日志）；
webhook 发送失败不抛异常、不中断夜跑，只记审计日志 error（脱敏）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from . import data_policy as data_policy_mod
from . import log as log_mod
from . import paths as paths_mod


def _headline(stats: dict) -> str:
    return (f"昨夜灯台值守：领 {stats.get('claimed', 0)} 卡、"
            f"完 {stats.get('done', 0)} 张、失败 {stats.get('failed', 0)} 张")


def _streak_label(streak_status: dict | None) -> str:
    """「连续值守：X/N 夜」行（数据来自数据根 streak_status.json）。"""
    if not isinstance(streak_status, dict):
        return ""
    if streak_status.get("error"):
        return ""
    streak = int(streak_status.get("streak", 0) or 0)
    target = int(streak_status.get("target_nights",
                                   streak_status.get("required_nights", 0))
                 or 0)
    if target <= 0:
        return ""
    return f"连续值守：{streak}/{target} 夜"


def render_daily(stats: dict, conclusions: list[str],
                 suggestions: list[str] | None = None,
                 pending_approval: int | None = None,
                 cost_rows: list[dict] | None = None,
                 prices: dict | None = None,
                 streak_status: dict | None = None,
                 tenant: dict | None = None) -> str:
    """渲染晨间日报正文（Markdown）。

    stats: {claimed, done, failed} + 任意扩展键。
    pending_approval: 待审草稿数（>0 时正文注明「N 张待审」）。
    cost_rows: 成本列数据（可选；提供时追加「## 成本列」与合计）。
    streak_status: 连续值守状态（可选；来自 streak_status.json，顶部加
    「连续值守：X/N 夜」一行）。
    """
    suggestions = suggestions or []
    lines = [
        "# 晨间日报 · 灯台值守",
        "",
        _headline(stats),
        "",
    ]
    streak_line = _streak_label(streak_status)
    if streak_line:
        lines.append(streak_line)
        lines.append("")
    if isinstance(tenant, dict) and tenant.get("org"):
        lines.append(f"租户：{tenant.get('org')}/{tenant.get('team', '')}")
        lines.append("")
    if pending_approval is not None and int(pending_approval) > 0:
        lines.append(f"待审计：{int(pending_approval)} 张待审")
        lines.append("")
    if conclusions:
        lines.append("## 结论摘要")
        lines.extend(f"- {c}" for c in conclusions)
        lines.append("")
    if suggestions:
        lines.append("## 下次建议")
        lines.extend(f"- {s}" for s in suggestions)
        lines.append("")
    if cost_rows is not None:
        from . import cost_report as cost_mod
        lines.append(cost_mod.render_cost_section(cost_rows,
                                                  prices=prices))
    return "\n".join(lines)


def render_digest(stats: dict, conclusions: list[str],
                  suggestions: list[str] | None = None,
                  pending_approval: int | None = None,
                  cost_rows: list[dict] | None = None,
                  prices: dict | None = None,
                  streak_status: dict | None = None,
                  tenant: dict | None = None) -> str:
    """晨报纯文本摘要（无 Markdown 标记，适合 IM / 短信 / 推送）。"""
    suggestions = suggestions or []
    parts = [_headline(stats)]
    streak_line = _streak_label(streak_status)
    if streak_line:
        parts.append(streak_line)
    if isinstance(tenant, dict) and tenant.get("org"):
        parts.append(f"租户：{tenant.get('org')}/{tenant.get('team', '')}")
    if conclusions:
        parts.append("结论：" + "；".join(str(c) for c in conclusions))
    if suggestions:
        parts.append("建议：" + "；".join(str(s) for s in suggestions))
    if pending_approval is not None and int(pending_approval) > 0:
        parts.append(f"待审计：{int(pending_approval)} 张待审")
    if cost_rows is not None:
        total_cost = sum(float(r.get("cost", 0) or 0) for r in cost_rows)
        total_tok = sum(int(r.get("total_tokens", 0) or 0)
                        for r in cost_rows)
        parts.append(
            f"成本：合计 {total_tok} tok / {total_cost:.4f} 元")
    return "\n".join(parts)


def _ledger_tenant_map(ledger_path: str | Path) -> dict:
    """T-1074：从账本 card_id 读 org/team 归属（给晨报成本列做租户过滤）。"""
    try:
        from . import ledger as ledger_mod
        entries = ledger_mod.read_entries(ledger_path)
    except Exception:  # noqa: BLE001
        return {}
    mapping: dict = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("card_id") or "")
        if not cid:
            continue
        if entry.get("org") or entry.get("team"):
            mapping[cid] = {
                "org": entry.get("org") or paths_mod.DEFAULT_ORG,
                "team": entry.get("team") or paths_mod.DEFAULT_TEAM,
            }
    return mapping


def _cost_rows(ledger_path: str | Path | None,
               prices: dict | None) -> list[dict] | None:
    if not ledger_path:
        return None
    try:
        from . import cost_report as cost_mod
        rows = cost_mod.card_cost_rows(ledger_path, prices=prices)
        tenants = _ledger_tenant_map(ledger_path)
        for row in rows:
            tenant = tenants.get(str(row.get("card_id") or ""))
            if tenant:
                row.update(tenant)
        return rows
    except Exception as exc:  # noqa: BLE001
        # 成本列读账本失败不应拖垮晨报
        log_mod.audit("beacon.log", "report.cost_failed",
                      error=str(exc), ledger=str(ledger_path))
        return None


def filter_report_rows(rows, scope: dict | None = None,
                       enabled: bool | None = None) -> list:
    """报表/晨报行级租户过滤（与 CLI/webhook 共用 paths 隔离判据）。"""
    return paths_mod.query_records_for_scope(rows, scope, enabled=enabled)


def _reports_context(report_path: Path) -> tuple[Path, Path]:
    """从晨报路径推出 (reports 根, 数据根)：<data>/reports/daily.md。"""
    reports_root = report_path.parent
    if reports_root.name == "reports":
        data_root = reports_root.parent
    else:
        data_root = reports_root
    return reports_root, data_root


def _load_streak_file(data_root: Path, reports_root: Path) -> dict | None:
    for path in (data_root / "streak_status.json",
                 reports_root / "streak_status.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and not data.get("error"):
            return data
    return None


def refresh_streak_status(report_path: str | Path,
                          target_nights: int | None = None) -> dict | None:
    """每日夜跑收尾的轻检查：实时跑 scripts/check_streak.py 写 streak_status.json。

    不阻塞夜跑：任何异常只记审计告警并返回 None（调用方回退读旧 status 文件）。
    """
    report_path = Path(report_path)
    reports_root, data_root = _reports_context(report_path)
    try:
        import importlib.util
        script = (Path(__file__).resolve().parent.parent
                  / "scripts" / "check_streak.py")
        if not script.is_file():
            raise FileNotFoundError(str(script))
        spec = importlib.util.spec_from_file_location(
            "beacon_check_streak", str(script))
        if spec is None or spec.loader is None:
            raise RuntimeError("无法加载 check_streak.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        status = module.run_check(
            reports_root, data_root=data_root,
            target_nights=target_nights, alert_on_gap=False)
        if isinstance(status, dict) and not status.get("error"):
            return status
        if isinstance(status, dict) and status.get("error"):
            log_mod.audit("beacon.log", "report.streak_check_failed",
                          level="warning", error=str(status["error"])[:200])
    except Exception as exc:  # noqa: BLE001 —— 轻检查失败不阻断晨报/夜跑
        try:
            log_mod.audit("beacon.log", "report.streak_check_failed",
                          level="warning", error=str(exc)[:200])
        except OSError:
            pass
    return _load_streak_file(data_root, reports_root)


def _safe_url(url: str) -> str:
    """审计用 URL：去掉 query（可能有 token），只留 scheme/host/path。"""
    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except ValueError:
        return ""



_DEFAULT_EGRESS_ACTOR = {
    "id": "beacon-egress", "org": "default", "team": "default",
    "position": "owner"}


def _resolve_egress_actor(actor=None):
    """外发守卫主体：显式参数 > BEACON_EGRESS_ACTOR（JSON/成员 id）> 系统 owner。"""
    if isinstance(actor, dict) and actor:
        return dict(actor)
    if isinstance(actor, str) and actor.strip():
        return actor.strip()
    raw = str(os.environ.get("BEACON_EGRESS_ACTOR") or "").strip()
    if raw:
        if raw.startswith("{"):
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    return loaded
            except ValueError:
                pass
        return raw
    return dict(_DEFAULT_EGRESS_ACTOR)


def _resolve_data_class(explicit=None, env_key: str = "",
                        payload=None) -> str:
    """数据分级：显式参数 > 路径专属 env > 全局 env > 载荷标记 > internal。"""
    for candidate in (explicit, os.environ.get(env_key) if env_key else None,
                      os.environ.get("BEACON_EGRESS_DATA_CLASS")):
        if candidate not in (None, ""):
            return str(candidate)
    if isinstance(payload, dict):
        candidates = [payload.get("data_class")]
        stats = payload.get("stats")
        if isinstance(stats, dict):
            candidates.append(stats.get("data_class"))
        for marker in candidates:
            if marker not in (None, ""):
                return str(marker)
    return "internal"


def _sanitize(text: str, token: str = "") -> str:
    if token:
        text = text.replace(token, "***")
    return text[:500]


def write_daily(report_path: str | Path, stats: dict,
                conclusions: list[str],
                suggestions: list[str] | None = None,
                *, pending_approval: int | None = None,
                ledger_path: str | Path | None = None,
                prices: dict | None = None,
                webhook: bool = True,
                webhook_url: str | None = None,
                webhook_token: str | None = None,
                opener=None,
                streak_check: bool = True,
                streak_target_nights: int | None = None,
                org: str | None = None,
                team: str | None = None,
                scope: dict | None = None,
                data_class: str | None = None,
                actor=None,
                egress_config: dict | None = None) -> Path:
    """晨报落盘并尝试 webhook 双通道投递，返回日报文件路径。

    - 文件通道：始终落盘（reports/daily.md 等），含待审计数、连续值守行与成本列。
    - 连续值守（T-1062）：写晨报前自动追加一次 `check_streak` 轻检查刷新数据根
      `streak_status.json`（失败只告警不阻断），晨报顶部渲染「连续值守：X/N 夜」。
    - webhook 通道：可选；未配置时静默跳过；发送失败不抛异常，
      只记审计日志 report.webhook_failed（脱敏），夜跑继续。
    """
    report_path = Path(report_path)
    enabled = paths_mod.org_v2_enabled()
    tenant_scope: dict | None = None
    if enabled:
        tenant_scope = scope or paths_mod.resolve_scope(org, team)
        # T-1074：晨报/报表隔离——文件名带 org/team，成本行只留当前租户
        report_path = paths_mod.scoped_report_path(
            report_path, tenant_scope["org"], tenant_scope["team"])
    report_path.parent.mkdir(parents=True, exist_ok=True)
    cost_rows = _cost_rows(ledger_path, prices)
    if enabled and cost_rows is not None:
        cost_rows = paths_mod.query_records_for_scope(
            cost_rows, tenant_scope, enabled=True)
    streak_status = None
    if streak_check:
        try:
            streak_status = refresh_streak_status(
                report_path, target_nights=streak_target_nights)
        except Exception as exc:  # noqa: BLE001 —— 轻检查失败只告警，不回滚晨报/夜跑
            try:
                log_mod.audit("beacon.log", "report.streak_check_failed",
                              level="warning", error=str(exc)[:200])
            except OSError:
                pass
            streak_status = None
        if streak_status is None:
            reports_root, data_root = _reports_context(report_path)
            streak_status = _load_streak_file(data_root, reports_root)
    text = render_daily(stats, conclusions, suggestions,
                        pending_approval=pending_approval,
                        cost_rows=cost_rows, prices=prices,
                        streak_status=streak_status,
                        tenant=tenant_scope)
    if enabled and tenant_scope:
        # 记录维度：晨报记录本身带 org/team frontmatter（只在 v2 开启时）
        text = (f"---\norg: {tenant_scope['org']}\n"
                f"team: {tenant_scope['team']}\n---\n") + text
    report_path.write_text(text, encoding="utf-8")
    audit_fields = {
        "path": str(report_path),
        "claimed": stats.get("claimed", 0),
        "done": stats.get("done", 0),
        "failed": stats.get('failed', 0),
        "streak": (streak_status or {}).get("streak"),
        "streak_target": (streak_status or {}).get("target_nights"),
        "pending_approval": (int(pending_approval)
                             if pending_approval is not None else None),
    }
    if enabled and tenant_scope:
        audit_fields["org"] = tenant_scope["org"]
        audit_fields["team"] = tenant_scope["team"]
    log_mod.audit("beacon.log", "report.daily", **audit_fields)
    if webhook:
        digest = render_digest(stats, conclusions, suggestions,
                               pending_approval=pending_approval,
                               cost_rows=cost_rows, prices=prices,
                               streak_status=streak_status,
                               tenant=tenant_scope)
        send_webhook(stats, conclusions, url=webhook_url,
                     token=webhook_token, suggestions=suggestions,
                     digest=digest, opener=opener,
                     log_file="beacon.log", data_class=data_class,
                     actor=actor, egress_config=egress_config)
    return report_path


def send_webhook(stats: dict, conclusions: list[str],
                 url: str | None = None,
                 token: str | None = None,
                 suggestions: list[str] | None = None,
                 digest: str | None = None,
                 opener=None,
                 log_file: str | Path = "beacon.log",
                 data_class: str | None = None,
                 actor=None,
                 egress_config: dict | None = None) -> dict | None:
    """webhook 通道（可选；密钥走环境变量，未配置时静默跳过返回 None）。

    发送失败不抛异常：返回 {"status": "failed", ...} 并记审计 error。
    """
    url = url if url is not None else os.environ.get("BEACON_REPORT_WEBHOOK", "")
    token = token if token is not None else \
        os.environ.get("BEACON_REPORT_WEBHOOK_TOKEN", "")
    if not url:
        return None
    payload = {"stats": stats, "conclusions": conclusions,
               "suggestions": suggestions or [],
               "digest": digest or render_digest(
                   stats, conclusions, suggestions or []),
               "type": "beacon-daily-report"}
    resolved_class = _resolve_data_class(
        data_class, "BEACON_REPORT_DATA_CLASS", payload)
    resolved_actor = _resolve_egress_actor(actor)
    try:
        policy = data_policy_mod.guard_report_export(
            url, resolved_class, resolved_actor, config=egress_config,
            log_file=log_file)
    except Exception as exc:  # noqa: BLE001 - 守卫失败不中断夜跑，失败闭合拒发
        error = _sanitize(f"{type(exc).__name__}: {exc}", token or "")
        try:
            log_mod.audit(log_file, "report.egress_guard_failed", level="error",
                          url=_safe_url(url), error=error)
        except OSError:
            pass
        return {"status": "blocked", "blocked": True, "allow": False,
                "decision": "deny", "reason": "guard_failed",
                "url": _safe_url(url), "data_class": resolved_class,
                "guard_error": error}
    if not isinstance(policy, dict) or not policy.get("allow"):
        reason = (policy or {}).get("reason", "guard_denied") if isinstance(
            policy, dict) else "guard_denied"
        try:
            log_mod.audit(log_file, "report.webhook_blocked", level="warning",
                          url=_safe_url(url), reason=reason,
                          data_class=(policy or {}).get(
                              "data_class", resolved_class)
                          if isinstance(policy, dict) else resolved_class,
                          mode="data_policy")
        except OSError:
            pass
        return {"status": "blocked", "blocked": True, "allow": False,
                "decision": "deny", "reason": reason,
                "url": _safe_url(url), "data_class": resolved_class,
                "policy": policy if isinstance(policy, dict) else {}}
    import urllib.request
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8") if resp.read else ""
            try:
                result = json.loads(raw) if raw else {"status": "sent"}
            except (ValueError, TypeError):
                result = {"status": "sent"}
            result.setdefault("status", "sent")
        log_mod.audit(log_file, "report.webhook_sent",
                      url=_safe_url(url), status=result.get("status"))
        return result
    except Exception as exc:  # noqa: BLE001 - 发送失败绝不中断夜跑
        code = getattr(exc, "code", None)
        error = _sanitize(f"{type(exc).__name__}: {exc}", token or "")
        log_mod.audit(log_file, "report.webhook_failed", level="error",
                      url=_safe_url(url), status=code, error=error)
        return {"status": "failed", "error": error, "code": code}


def build_stats(closed: list[dict], failures: list[dict] | None = None
                ) -> dict:
    """从收口清单与看门狗失败清单产日报 stats。"""
    failures = failures or []
    return {
        "claimed": len(closed) + len(failures),
        "done": len(closed),
        "failed": len(failures),
    }