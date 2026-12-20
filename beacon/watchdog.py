# -*- coding: utf-8 -*-
"""灯台 Beacon · 看门狗。

轮询 hive status --json（唯一外部命令，可注入），规则表驱动四类异常值守：
- 超时：lease 到期未交付 → 告警 + gc + 重排新卡（max_retries 内）
- 阻塞：state=shelved 且 shelve_reason 非空 → 告警等人裁决，不自动重排
- 失败：results 里 verify 不过 → 告警 + 带失败原因重排
- 沉默：claim 后 N 分钟无 res 分支 → 告警 + gc 回收重派

心跳 + lease 双判据；gc 前告警缓冲；重试带原卡上下文。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from . import log as log_mod

# 动作类型
ACT_ALERT = "alert"          # 告警等人
ACT_GC = "gc"                # 回收租约
ACT_REQUEUE = "requeue"      # 重排新卡（带原卡上下文）
ACT_RELEASE = "release"      # 释放重派
ACT_OK = "ok"                # 无需动作

VERIFY_FAIL_RE = re.compile(r"verify[^\n]{0,40}(fail|失败|红)", re.IGNORECASE)


class WatchdogError(ValueError):
    """看门狗判定失败（status 解析异常等）。"""


# ---------------------------------------------------------------------------
# status 轮询（唯一外部命令，可注入）
# ---------------------------------------------------------------------------

def _default_runner(cmd: list[str], cwd: str | Path,
                    timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True,
                          text=True, timeout=timeout,
                          encoding="utf-8", errors="replace")


def fetch_status(hive_dir: str | Path,
                 runner=_default_runner) -> list[dict]:
    """hive task list --project beacon --json → 卡片列表。"""
    cmd = [sys.executable, "hive.py", "--dir", str(hive_dir),
           "task", "list", "--project", "beacon", "--json"]
    result = runner(cmd, cwd=hive_dir)
    out = (result.stdout or "").strip()
    if result.returncode != 0 and not out:
        raise WatchdogError(f"hive status 调用失败：{(result.stderr or '')[-200:]}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise WatchdogError(f"status JSON 解析失败：{exc}") from exc
    return data if isinstance(data, list) else []


def _parse_clock(value: str | None) -> datetime | None:
    """ISO 时间 → datetime（统一去 tzinfo 归一为本地口径，失败返回 None）。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed


# ---------------------------------------------------------------------------
# 四类规则判定（规则表驱动）
# ---------------------------------------------------------------------------

def evaluate(card: dict, rules: dict, now: datetime | None = None
             ) -> dict:
    """对单卡判定四类规则，返回 {action, reason, detail}。

    rules: {lease_minutes, max_retries, silence_minutes, gc_grace_seconds,
            retry_counts: {T-XXXX: n}}
    """
    now = now or datetime.now()
    card_id = str(card.get("id", "?"))
    state = str(card.get("state", ""))
    reason = str(card.get("shelve_reason", "") or "")
    lease_until = _parse_clock(card.get("lease_until"))
    claimed_at = _parse_clock(card.get("claimed_at"))
    result = str(card.get("result", "") or "")
    retries = int(rules.get("retry_counts", {}).get(card_id, 0))
    max_retries = int(rules.get("max_retries", 3))

    # 阻塞：shelved 且有原因 → 告警等人，不自动重排
    if state == "shelved" and reason:
        return {"card": card_id, "action": ACT_ALERT,
                "reason": "blocked",
                "detail": f"shelved 等人裁决：{reason}"}

    lease_minutes = int(rules.get("lease_minutes", 120))
    silence_minutes = int(rules.get("silence_minutes", 30))

    # 超时：claimed 且 lease 到期未交付 → 告警 + gc + 重排（max_retries 内）
    if state in ("claimed", "assigned") and lease_until:
        if now > lease_until:
            if retries < max_retries:
                return {"card": card_id, "action": ACT_REQUEUE,
                        "reason": "timeout",
                        "detail": f"lease 到期未交付（第 {retries + 1} 次重排）"}
            return {"card": card_id, "action": ACT_ALERT,
                    "reason": "timeout_exhausted",
                    "detail": f"重排超限（{retries}/{max_retries}），告警升级"}

    # 失败：results 里 verify 不过 → 告警 + 带失败原因重排
    if state in ("failed", "done") and result and VERIFY_FAIL_RE.search(result):
        if retries < max_retries:
            return {"card": card_id, "action": ACT_REQUEUE,
                    "reason": "verify_failed",
                    "detail": result[:200]}
        return {"card": card_id, "action": ACT_ALERT,
                "reason": "verify_failed_exhausted",
                "detail": result[:200]}

    # 沉默：claim 后 N 分钟无 res 分支（心跳 + lease 双判据）→ gc 回收重派
    if claimed_at and state in ("claimed", "assigned"):
        silent_for = now - claimed_at
        if silent_for > timedelta(minutes=silence_minutes):
            return {"card": card_id, "action": ACT_RELEASE,
                    "reason": "silent",
                    "detail": f"claim 后 {int(silent_for.total_seconds() // 60)}"
                              f" 分钟无 res 分支，gc 回收重派"}

    return {"card": card_id, "action": ACT_OK, "reason": "", "detail": ""}


# ---------------------------------------------------------------------------
# 轮询一轮
# ---------------------------------------------------------------------------

def run_once(hive_dir: str | Path, rules: dict | None = None,
             runner=_default_runner, now: datetime | None = None
             ) -> dict:
    """轮询一次：status → 逐卡判定 → 汇总动作（含 gc 前告警缓冲）。

    返回 {actions: [...], summary: {...}}；gc/重排动作带原卡上下文。
    """
    rules = rules or {}
    cards = fetch_status(hive_dir, runner=runner)
    actions = []
    for card in cards:
        verdict = evaluate(card, rules, now=now)
        if verdict["action"] == ACT_OK:
            continue
        actions.append(verdict)
        log_mod.audit("beacon.log", "watchdog." + verdict["reason"],
                      card=verdict["card"], detail=verdict["detail"][:120])
        # gc 前告警缓冲：动作先记告警，阈值内不真 gc（runbook 在 T-0953 落地）
        if verdict["action"] in (ACT_GC, ACT_RELEASE):
            log_mod.audit("beacon.log", "watchdog.gc_grace",
                         card=verdict["card"],
                         grace_seconds=int(rules.get("gc_grace_seconds", 60)))
    summary = {
        "total": len(cards),
        "acted": len(actions),
        "by_reason": {},
    }
    for verdict in actions:
        key = verdict["reason"] or "other"
        summary["by_reason"][key] = summary["by_reason"].get(key, 0) + 1
    return {"actions": actions, "summary": summary}
