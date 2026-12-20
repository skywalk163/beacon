# -*- coding: utf-8 -*-
"""灯台 Beacon · 收口器。

landed 后：close 卡片 → 读 results/<task>.json 汇总 → 结论沉淀 lightmem
（POST /memories，visibility=tenant，permission.owner=目标 owner）→ 更新目标状态。

外部副作用全部可注入（runner / poster），测试不依赖真 hive / lightmem。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from . import goals as goals_mod
from . import log as log_mod
from . import reqtrace

LIGHTMEM_DEFAULT = "http://192.168.0.88:18443"

# T-1112：卡结果/知识引用记录里可声明的知识条目引用字段
KNOWLEDGE_REF_KEYS = ("knowledge_refs", "knowledge_entry_ids",
                      "knowledge_references", "knowledge_ids")

# lightmem 真机 Memory schema 所需环境变量（T-0967：缺失明确报错，不静默用空值）
LIGHTMEM_TENANT_ENV = "BEACON_LIGHTMEM_TENANT"
LIGHTMEM_USER_ENV = "BEACON_LIGHTMEM_USER"
LIGHTMEM_TOKEN_ENV = "BEACON_LIGHTMEM_TOKEN"


class CloserError(ValueError):
    """收口失败（可带结构化 code / http_status）。"""

    def __init__(self, message: str, *, code: str = "closer_error",
                 http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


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
    headers = {"Content-Type": "application/json; charset=utf-8",
               "Accept": "application/json"}
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers, method="POST")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
        headers = dict(headers)
        headers["Authorization"] = "Bearer ***"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
        data = json.loads(raw.decode("utf-8")) if raw else {}
    # 零网关证据：只记真实请求的字段名，不记 token 值与业务内容
    reqtrace.record("lightmem", url, headers, payload, data)
    return data


def _http_status(exc: BaseException) -> int | None:
    """从异常里尽量提取 HTTP 状态码（urllib HTTPError.code / 通用属性）。"""
    for attr in ("code", "status", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    return None


def persist_memory(content: str, goal: dict, endpoint: str = LIGHTMEM_DEFAULT,
                   token: str = "", poster=_default_poster,
                   env: dict | None = None,
                   tenant_id: str | None = None,
                   user_id: str | None = None) -> dict:
    """结论沉淀 lightmem（真机 schema）：fact / tenant_id / user_id / memory_id。

    tenant_id / user_id / token 走环境变量 BEACON_LIGHTMEM_TENANT /
    BEACON_LIGHTMEM_USER / BEACON_LIGHTMEM_TOKEN（参数可显式覆盖）；
    任一缺失明确抛 CloserError(code="missing_env")，不静默用空值。

    响应统一归一化写入 ``memory_id`` 字段（主读 memory_id，兼容旧 id）。
    422 显式抛 CloserError(code="http_422", http_status=422)。
    """
    env = os.environ if env is None else env
    tenant = str(tenant_id or env.get(LIGHTMEM_TENANT_ENV) or "").strip()
    user = str(user_id or env.get(LIGHTMEM_USER_ENV) or "").strip()
    tok = str(token or env.get(LIGHTMEM_TOKEN_ENV) or "").strip()
    missing = [name for name, value in (
        (LIGHTMEM_TENANT_ENV, tenant),
        (LIGHTMEM_USER_ENV, user),
        (LIGHTMEM_TOKEN_ENV, tok),
    ) if not value]
    if missing:
        raise CloserError(
            f"lightmem 缺少必需环境变量：{', '.join(missing)}（不静默用空值）",
            code="missing_env")

    owner = str(goal.get("owner", "") or "").strip() or user
    payload = {
        "tenant_id": tenant,
        "user_id": user,
        "memory_kind": "fact",
        "fact": content,
        "visibility": "tenant",
        "permission": {"owner": owner},
        "tags": ["beacon", str(goal.get("id", ""))],
    }
    try:
        resp = poster(f"{endpoint.rstrip('/')}/memories", payload,
                      token=tok)
    except urllib.error.HTTPError as exc:
        body = exc.read() if hasattr(exc, "read") else b""
        code = "http_422" if exc.code == 422 else "http_error"
        raise CloserError(
            f"lightmem 沉淀失败：HTTP {exc.code} {body[:200]!r}",
            code=code, http_status=exc.code) from exc
    except Exception as exc:  # noqa: BLE001
        status = _http_status(exc)
        if status == 422:
            raise CloserError(
                f"lightmem schema 被拒（HTTP 422）：{exc}",
                code="http_422", http_status=422) from exc
        raise CloserError(f"lightmem 沉淀失败：{exc}",
                          code="poster_error") from exc

    if not isinstance(resp, dict):
        raise CloserError(f"lightmem 响应结构异常：{resp!r:.200}",
                          code="bad_response")
    memory_id = str(resp.get("memory_id") or resp.get("id") or "")
    out = dict(resp)
    out["memory_id"] = memory_id
    return out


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
# T-1112：知识反馈接线（收口 adopted / 失败 rejected）
# ---------------------------------------------------------------------------

def _ids_from_refs(value) -> list[str]:
    """从显式引用字段取值：字符串 / id 列表 / [{id|entry_id}] 混排。"""
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                eid = item.get("id") or item.get("entry_id")
                if eid:
                    out.append(str(eid))
    return [str(item).strip() for item in out if str(item).strip()]


def _shadow_records(root, shadow_path=None) -> list[dict]:
    """读知识引用影子日志（缺失/损坏一律返回空表，不阻塞收口）。"""
    try:
        from . import knowledge_inject as kinj
        path = kinj.shadow_log_path(root, shadow_path)
        if not Path(path).is_file():
            return []
        return kinj.read_shadow_log(path)
    except Exception:  # noqa: BLE001 —— 读取失败按无引用处理
        return []


def _shadow_matches(record: dict, card_id: str, goal_id: str,
                    goal_title: str) -> bool:
    """影子记录 ↔ 本卡对齐：显式卡号/目标号优先，其次目标文本前缀。"""
    if card_id and card_id in (str(record.get("card_id") or ""),
                               str(record.get("task_id") or "")):
        return True
    if goal_id and str(record.get("goal_id") or "") == goal_id:
        return True
    query = str(record.get("query") or "")
    if goal_title and query.startswith(f"目标：{goal_title}"):
        return True
    return False


def referenced_knowledge_ids(result: dict | None = None, *, card_id: str = "",
                             goal: dict | None = None, root=None,
                             shadow_path=None) -> list[str]:
    """提取本卡引用的知识条目 id：卡结果显式引用 + 影子日志候选（去重保序）。"""
    result = result if isinstance(result, dict) else {}
    goal = goal if isinstance(goal, dict) else {}
    goal_id = str(goal.get("id") or result.get("goal_id") or "")
    goal_title = str(goal.get("title") or "")

    ids: list[str] = []
    for key in KNOWLEDGE_REF_KEYS:
        ids += _ids_from_refs(result.get(key))
    for record in _shadow_records(root, shadow_path):
        if not isinstance(record, dict):
            continue
        if not _shadow_matches(record, card_id, goal_id, goal_title):
            continue
        candidates = record.get("candidates")
        if isinstance(candidates, list):
            ids += [str(c.get("id") or "") for c in candidates
                    if isinstance(c, dict) and c.get("id")]

    seen: set[str] = set()
    ordered: list[str] = []
    for entry_id in ids:
        if entry_id and entry_id not in seen:
            seen.add(entry_id)
            ordered.append(entry_id)
    return ordered


def feedback_for_card(card_id: str, status: str, *, root=None,
                      result: dict | None = None, goal: dict | None = None,
                      shadow_path=None, entries_path=None, queue_path=None,
                      endpoint: str | None = None, token: str = "",
                      poster=None, env: dict | None = None,
                      tenant_id: str | None = None,
                      user_id: str | None = None,
                      log_file: str | Path = "beacon.log",
                      audit: bool = True) -> dict:
    """对本卡引用的知识条目写反馈（best-effort：失败只审计，不抛断收口）。

    无引用 → 直接返回 ``skipped=True``（零副作用）。
    """
    ids = referenced_knowledge_ids(result, card_id=card_id, goal=goal,
                                   root=root, shadow_path=shadow_path)
    applied: list[str] = []
    failed: list[dict] = []
    if ids:
        try:
            from . import knowledge_feedback as kfb
        except Exception as exc:  # noqa: BLE001 —— 模块不可用不阻塞收口
            return {"card_id": card_id, "status": status, "entry_ids": ids,
                    "applied": [], "failed": [{"error": str(exc)[:200]}],
                    "skipped": False}
        for entry_id in ids:
            kwargs: dict = {"root": root}
            if entries_path is not None:
                kwargs["entries_path"] = entries_path
            if queue_path is not None:
                kwargs["queue_path"] = queue_path
            if endpoint is not None:
                kwargs["endpoint"] = endpoint
            if token:
                kwargs["token"] = token
            if poster is not None:
                kwargs["poster"] = poster
            if env is not None:
                kwargs["env"] = env
            if tenant_id is not None:
                kwargs["tenant_id"] = tenant_id
            if user_id is not None:
                kwargs["user_id"] = user_id
            try:
                kfb.apply_feedback(entry_id, status, **kwargs)
                applied.append(entry_id)
            except Exception as exc:  # noqa: BLE001 —— 单条失败不中断
                failed.append({"entry_id": entry_id, "error": str(exc)[:200]})
                if audit:
                    try:
                        log_mod.audit(log_file, "knowledge.feedback_failed",
                                      card_id=card_id, entry_id=entry_id,
                                      status=status, error=str(exc)[:200])
                    except OSError:
                        pass
    if ids and audit:
        try:
            log_mod.audit(log_file, "knowledge.feedback", card_id=card_id,
                          status=status, applied=applied,
                          failed=len(failed))
        except OSError:
            pass
    return {"card_id": card_id, "status": status, "entry_ids": ids,
            "applied": applied, "failed": failed, "skipped": not ids}


# ---------------------------------------------------------------------------
# 收口全链路
# ---------------------------------------------------------------------------

def collect_close(results_dir: str | Path, goals_dir: str | Path,
                   hive_dir: str | Path = "", cards: list[str] | None = None,
                   endpoint: str = LIGHTMEM_DEFAULT, token: str = "",
                   poster=_default_poster, runner=_default_runner,
                   log_file: str | Path = "beacon.log",
                   env: dict | None = None,
                   knowledge_root: str | Path | None = None) -> list[dict]:
    """收口一批 landed 卡：close → 读结果 → lightmem 沉淀 → 更新目标状态。

    cards 缺省 = results/ 全部 landed 卡。返回每卡收口结果。
    T-1112：lightmem 沉淀后对本卡引用的知识条目写 adopted 反馈（无引用零副作用，
    反馈失败不中断收口）。knowledge_root 缺省取 results 的上级数据根。
    """
    cards = cards if cards is not None else list_landed(results_dir)
    root = Path(knowledge_root) if knowledge_root is not None \
        else Path(results_dir).resolve().parent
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
            endpoint=endpoint, token=token, poster=poster, env=env)
        # 3) 更新目标状态
        if goal and goal_id:
            try:
                goals_mod.update_status(Path(goals_dir), goal_id,
                                        "done")
            except goals_mod.GoalError:
                pass  # 目标已收口/状态流转问题不阻塞收口清单
        memory_id = str((memory or {}).get("memory_id")
                        or (memory or {}).get("id") or "")
        # 沉淀证据落盘（T-0970 验收器口径）：evidence/lightmem_records.json，
        # {"memories": [...]} 追加合并；缺这条证据验收器会判 memory_missing。
        evidence_path = Path(results_dir).resolve().parent / "evidence" / \
            "lightmem_records.json"
        try:
            existing: list = []
            if evidence_path.is_file():
                try:
                    data = json.loads(evidence_path.read_text(
                        encoding="utf-8"))
                    existing = data.get("memories", data) \
                        if isinstance(data, dict) else data
                except (OSError, ValueError):
                    existing = []
            if memory_id and not any(
                    str(r.get("memory_id") or r.get("id") or "") == memory_id
                    for r in existing if isinstance(r, dict)):
                existing.append({
                    "card_id": card_id, "memory_id": memory_id,
                    "visibility": "tenant",
                    "tenant_id": str((memory or {}).get("tenant_id", "")),
                    "user_id": str((memory or {}).get("user_id", "")),
                    "memory_kind": "fact",
                    "fact": f"[beacon 收口] {card_id}",
                    "tags": ["beacon"],
                })
            evidence_path.parent.mkdir(parents=True, exist_ok=True)
            evidence_path.write_text(
                json.dumps({"memories": existing}, ensure_ascii=False,
                           indent=2),
                encoding="utf-8")
        except OSError:
            pass  # 证据落盘失败不阻塞收口
        # 4) 知识反馈（T-1112）：收口成功 → 本卡引用的知识条目 adopted；
        #    无引用零副作用，反馈失败 best-effort 不中断收口。
        feedback = feedback_for_card(
            card_id, "adopted", root=root, result=result, goal=goal,
            endpoint=endpoint, token=token, poster=poster, env=env,
            log_file=log_file)
        log_mod.audit(log_file, "closer.close", card_id=card_id,
                      goal_id=goal_id, memory_id=memory_id)
        closed.append({
            "card_id": card_id, "goal_id": goal_id,
            "memory_id": memory_id,
            "closed": True,
            "feedback": feedback,
        })
    return closed
