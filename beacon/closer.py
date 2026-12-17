# -*- coding: utf-8 -*-
"""灯台 Beacon · 收口器。

landed 后：close 卡片 → 读 results/<task>.json 汇总 → 结论沉淀 lightmem
（POST /memories，visibility=tenant，permission.owner=目标 owner）→ 更新目标状态。

外部副作用全部可注入（runner / poster），测试不依赖真 hive / lightmem。
"""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from pathlib import Path

from . import goals as goals_mod
from . import log as log_mod

LIGHTMEM_DEFAULT = "http://192.168.0.88:18443"


class CloserError(ValueError):
    """收口失败。"""


# ---------------------------------------------------------------------------
# 结果读取
# ---------------------------------------------------------------------------

def read_result(results_dir: str | Path, card_id: str) -> dict:
    """读 results/<task>.json；不存在返回空 dict（不算错误，可能是公共池卡）。"""
    path = Path(results_dir) / f"{card_id}.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CloserError(f"结果文件损坏：{path}（{exc}）") from exc


def list_landed(results_dir: str | Path) -> list[str]:
    """列出 results/ 下已交付的卡号（文件名去后缀）。"""
    results_dir = Path(results_dir)
    if not results_dir.exists():
        return []
    return sorted(p.stem for p in results_dir.glob("*.json"))


# ---------------------------------------------------------------------------
# lightmem 沉淀（POST /memories，可注入 poster）
# ---------------------------------------------------------------------------

def _default_poster(url: str, payload: dict, token: str = "",
                    timeout: float = 10.0) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Accept": "application/json"}, method="POST")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}


def persist_memory(content: str, goal: dict, endpoint: str = LIGHTMEM_DEFAULT,
                   token: str = "", poster=_default_poster) -> dict:
    """结论沉淀 lightmem：visibility=tenant，permission.owner=目标 owner。

    失败抛 CloserError（沉淀是收口硬步骤，不静默吞）。
    """
    payload = {
        "content": content,
        "visibility": "tenant",
        "permission": {"owner": str(goal.get("owner", "")) or "skywalk"},
        "tags": ["beacon", str(goal.get("id", ""))],
    }
    try:
        return poster(f"{endpoint.rstrip('/')}/memories", payload,
                       token=token)
    except Exception as exc:  # noqa: BLE001
        raise CloserError(f"lightmem 沉淀失败：{exc}") from exc


# ---------------------------------------------------------------------------
# hive close（外部命令，可注入 runner）
# ---------------------------------------------------------------------------

def _default_runner(cmd: list[str], cwd: str | Path,
                    timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                         timeout=timeout, encoding="utf-8", errors="replace")


def close_card(card_id: str, hive_dir: str | Path,
               runner=_default_runner) -> bool:
    """hive close <card>（幂等：已关闭不算错）。"""
    cmd = [sys.executable, "hive.py", "--dir", str(hive_dir),
           "close", card_id]
    result = runner(cmd, cwd=hive_dir)
    out = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0 and "已经" not in out and "already" not in out:
        raise CloserError(f"hive close {card_id} 失败：{out[-200:]}")
    return True


# ---------------------------------------------------------------------------
# 收口全链路
# ---------------------------------------------------------------------------

def collect_close(results_dir: str | Path, goals_dir: str | Path,
                   hive_dir: str | Path = "", cards: list[str] | None = None,
                   endpoint: str = LIGHTMEM_DEFAULT, token: str = "",
                   poster=_default_poster, runner=_default_runner,
                   log_file: str | Path = "beacon.log") -> list[dict]:
    """收口一批 landed 卡：close → 读结果 → lightmem 沉淀 → 更新目标状态。

    cards 缺省 = results/ 全部 landed 卡。返回每卡收口结果。
    """
    cards = cards if cards is not None else list_landed(results_dir)
    closed: list[dict] = []
    for card_id in cards:
        result = read_result(results_dir, card_id)
        goal_id = str((result or {}).get("goal_id", ""))
        goal = {}
        if goal_id:
            try:
                goal = goals_mod.show_goal(Path(goals_dir), goal_id)
            except goals_mod.GoalError:
                goal = {"id": goal_id, "owner": ""}
        # 1) close 卡片
        if hive_dir:
            close_card(card_id, hive_dir, runner=runner)
        # 2) 结论沉淀 lightmem
        summary_text = ((result or {}).get("summary")
                       or json.dumps(result, ensure_ascii=False)[:300])
        memory = persist_memory(
            f"[beacon 收口] {card_id}：{summary_text}",
            goal if goal else {"id": goal_id, "owner": ""},
            endpoint=endpoint, token=token, poster=poster)
        # 3) 更新目标状态
        if goal and goal_id:
            try:
                goals_mod.update_status(Path(goals_dir), goal_id,
                                        "done")
            except goals_mod.GoalError:
                pass  # 目标已收口/状态流转问题不阻塞收口清单
        log_mod.audit(log_file, "closer.close", card_id=card_id,
                      goal_id=goal_id,
                      memory_id=str((memory or {}).get("id", "")))
        closed.append({
            "card_id": card_id, "goal_id": goal_id,
            "memory_id": str((memory or {}).get("id", "")),
            "closed": True,
        })
    return closed
