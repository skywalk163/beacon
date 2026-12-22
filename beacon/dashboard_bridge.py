# -*- coding: utf-8 -*-
"""灯台 Beacon · P3-2 看板桥接：复用 hiveteam 看板 SSE 推实时状态。

原则：**不改 hiveteam 看板代码，只喂数据**。
- 协议完全复用 hiveteam 看板 `/api/stream`：
  `retry: 3000` 头 + `data: {"summary": {...}}` + 心跳 `data: {"heartbeat": 1}`，
  现有看板前端可直接消费；
- `HiveTeamSSEClient`：直连 hiveteam `/api/stream` 与 `/api/summary` 拉取/解析；
- `DashboardBridge`：把灯台实时状态（卡片 / agent / 熔断）合并进 summary 的
  `beacon` 字段，按同一 SSE 协议对外推流；也可把 hiveteam 原始帧透传并合并
  beacon 数据（heartbeat 原样透传）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import data_policy as data_policy_mod
from . import goals as goals_mod
from . import log as log_mod

RETRY_MS = 3000
HEARTBEAT = {"heartbeat": 1}


# ---------------------------------------------------------------------------
# SSE 协议（与 hiveteam 看板一致）
# ---------------------------------------------------------------------------

def format_retry(retry_ms: int = RETRY_MS) -> str:
    return f"retry: {int(retry_ms)}\n\n"


def format_sse_data(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def format_heartbeat() -> str:
    return format_sse_data(dict(HEARTBEAT))


def _decode_line(raw) -> str:
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", errors="replace").rstrip("\r\n")
    return str(raw).rstrip("\r\n")


def parse_sse_lines(lines) -> list[dict]:
    """解析 SSE 文本行 → JSON 帧列表（忽略 retry/注释/非法 JSON）。"""
    frames: list[dict] = []
    data_lines: list[str] = []

    def flush():
        if not data_lines:
            return
        raw = "\n".join(data_lines)
        data_lines.clear()
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return
        if isinstance(obj, dict):
            frames.append(obj)

    for raw in lines:
        text = raw.decode("utf-8", errors="replace") \
            if isinstance(raw, (bytes, bytearray)) else str(raw)
        for line in text.split("\n"):
            line = line.rstrip("\r")
            if line == "":
                flush()
                continue
            if line.startswith(":"):
                continue
            if line.startswith("retry:"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
    flush()
    return frames


def frame_kind(frame: dict) -> str:
    """识别 SSE 帧类型：summary / heartbeat / other。"""
    if not isinstance(frame, dict):
        return "other"
    summary = frame.get("summary")
    if isinstance(summary, dict):
        return "summary"
    if "heartbeat" in frame or str(frame.get("type") or "").lower() == "heartbeat":
        return "heartbeat"
    return "other"


def extract_summary_fields(summary: dict | None) -> dict:
    """从 hiveteam summary 里解析本卡关心的字段（counts/cards/agents/series/meta）。"""
    data = summary if isinstance(summary, dict) else {}
    counts = data.get("counts")
    cards = data.get("cards")
    agents = data.get("agents")
    series = data.get("series")
    meta = data.get("meta")
    return {
        "keys": sorted(str(k) for k in data.keys()),
        "counts": counts if isinstance(counts, dict) else {},
        "cards": cards if isinstance(cards, list) else [],
        "agents": agents if isinstance(agents, list) else [],
        "series": series if isinstance(series, list) else [],
        "meta": meta if isinstance(meta, dict) else {},
    }


# ---------------------------------------------------------------------------
# 直连 hiveteam 看板（/api/stream、/api/summary）
# ---------------------------------------------------------------------------

def _default_open(url: str, timeout: float = 10.0):
    import urllib.request
    req = urllib.request.Request(
        url, headers={"Accept": "text/event-stream, application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


class HiveTeamSSEClient:
    """hiveteam 看板只读客户端（直连，不改看板）。"""

    def __init__(self, base_url: str = "http://127.0.0.1:8500",
                 timeout: float = 10.0, opener=None,
                 max_retries: int = 2, retry_backoff: float = 0.2):
        self.base_url = str(base_url).rstrip("/")
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff = max(0.0, float(retry_backoff))
        self._opener = opener or _default_open

    @property
    def stream_url(self) -> str:
        return f"{self.base_url}/api/stream"

    @property
    def summary_url(self) -> str:
        return f"{self.base_url}/api/summary"

    def iter_frames(self, max_frames: int | None = None,
                    deadline: float | None = None):
        """连 /api/stream，逐帧 yield 解析后的 JSON 对象。

        deadline 是 time.monotonic() 的绝对时刻；到点后不再等待下一帧。
        """
        resp = self._opener(self.stream_url, self.timeout)
        try:
            data_lines: list[str] = []
            count = 0
            for raw in resp:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                line = _decode_line(raw)
                if line == "":
                    if data_lines:
                        payload = "\n".join(data_lines)
                        data_lines = []
                        try:
                            obj = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(obj, dict):
                            count += 1
                            yield obj
                            if max_frames is not None and count >= max_frames:
                                break
                    continue
                if line.startswith(":") or line.startswith("retry:"):
                    continue
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()

    def fetch_summary(self) -> dict:
        """GET /api/summary；兼容 {"summary": {...}} 包装或无包装对象。"""
        resp = self._opener(self.summary_url, self.timeout)
        try:
            if isinstance(resp, dict):
                data = resp
            elif isinstance(resp, (bytes, bytearray, str)):
                text = resp.decode("utf-8") if isinstance(
                    resp, (bytes, bytearray)) else resp
                data = json.loads(text)
            else:
                raw = resp.read()
                data = json.loads(raw.decode("utf-8") if isinstance(
                    raw, (bytes, bytearray)) else raw)
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()
        if isinstance(data, dict) and isinstance(data.get("summary"), dict):
            return data["summary"]
        if isinstance(data, dict):
            return data
        raise ValueError("hiveteam /api/summary 返回非对象")


    def collect_frames(self, *, timeout: float | None = None,
                       max_frames: int | None = None,
                       require_summary: int = 1,
                       require_heartbeat: int = 1,
                       max_retries: int | None = None,
                       retry_backoff: float | None = None,
                       clock=time.monotonic, sleep_fn=time.sleep) -> dict:
        """有界收集 SSE 帧：超时 + 断线重连次数/退避都可控。

        返回 {ok, frames, summary, heartbeat, summary_fields, reconnects,
              attempts, elapsed_s, errors}；失败不抛异常。
        """
        timeout_s = self.timeout if timeout is None else float(timeout)
        timeout_s = max(0.0, timeout_s)
        start = clock()
        deadline = start + timeout_s
        retries = self.max_retries if max_retries is None else max(0, int(max_retries))
        max_attempts = retries + 1
        backoff = self.retry_backoff if retry_backoff is None else max(0.0, float(retry_backoff))

        frames: list[dict] = []
        summary: dict | None = None
        heartbeat: dict | None = None
        summary_fields: dict = extract_summary_fields(None)
        summary_count = 0
        heartbeat_count = 0
        errors: list[str] = []
        reconnects = 0
        attempts_used = 0

        for attempt in range(1, max_attempts + 1):
            attempts_used = attempt
            if attempt > 1:
                reconnects += 1
                remaining = max(0.0, deadline - clock())
                wait = min(backoff * (2 ** (attempt - 2)), remaining)
                if wait > 0:
                    sleep_fn(wait)
            if clock() >= deadline:
                break
            gen = self.iter_frames(max_frames=None, deadline=deadline)
            try:
                for frame in gen:
                    frames.append(frame)
                    kind = frame_kind(frame)
                    if kind == "summary":
                        summary_count += 1
                        if summary is None:
                            summary = frame["summary"]
                            summary_fields = extract_summary_fields(summary)
                    elif kind == "heartbeat":
                        heartbeat_count += 1
                        if heartbeat is None:
                            heartbeat = frame
                    if max_frames is not None and len(frames) >= int(max_frames):
                        break
                    if (max_frames is None
                            and summary_count >= int(require_summary)
                            and heartbeat_count >= int(require_heartbeat)):
                        break
                    if clock() >= deadline:
                        break
            except Exception as exc:  # noqa: BLE001 - 网络超时/断线由调用方看 ok
                errors.append(_redact_text(f"{type(exc).__name__}: {exc}"))
            finally:
                close = getattr(gen, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            satisfied = (summary_count >= int(require_summary)
                         and heartbeat_count >= int(require_heartbeat))
            if max_frames is not None and len(frames) >= int(max_frames):
                break
            if satisfied and max_frames is None:
                break
            if clock() >= deadline:
                break

        ok = (summary_count >= int(require_summary)
              and heartbeat_count >= int(require_heartbeat))
        return {
            "ok": ok,
            "frames": frames,
            "summary": summary,
            "heartbeat": heartbeat,
            "summary_fields": summary_fields,
            "frame_count": len(frames),
            "summary_count": summary_count,
            "heartbeat_count": heartbeat_count,
            "reconnects": reconnects,
            "attempts": attempts_used,
            "elapsed_s": round(max(0.0, clock() - start), 3),
            "errors": errors,
            "stream_url": _safe_url(self.stream_url),
        }


# ---------------------------------------------------------------------------
# 灯台摘要 / 合并
# ---------------------------------------------------------------------------

def build_summary(cards: list | None = None, agents: list | None = None,
                  events: list | None = None, circuit: dict | None = None,
                  now: datetime | None = None) -> dict:
    """构造灯台 summary（卡片数/按状态计数/agent/熔断）。"""
    cards = list(cards or [])
    by_state: dict[str, int] = {}
    for card in cards:
        if isinstance(card, dict):
            state = str(card.get("state", "unknown") or "unknown")
        else:
            state = "unknown"
        by_state[state] = by_state.get(state, 0) + 1
    moment = now or datetime.now().astimezone()
    ts = moment.isoformat(timespec="seconds")
    return {
        "generated_at": ts,
        "updated_at": ts,
        "source": "beacon",
        "counts": {"total": len(cards), "by_state": by_state},
        "cards": cards,
        "agents": list(agents or []),
        "events": list(events or []),
        "circuit": dict(circuit or {"open": False}),
    }


def summary_from_hive(hive_dir: str | Path, circuit: dict | None = None,
                      events: list | None = None,
                      now: datetime | None = None) -> dict:
    """从 hive 协调仓任务卡生成灯台 summary。"""
    hive_dir = Path(hive_dir)
    cards: list[dict] = []
    agents: set[str] = set()
    if hive_dir.exists():
        for path in sorted(hive_dir.glob("tasks/*/T-*.md")):
            try:
                meta, _ = goals_mod.parse_frontmatter(
                    path.read_text(encoding="utf-8"))
            except OSError:
                continue
            card = {
                "id": str(meta.get("id", path.stem)),
                "title": str(meta.get("title", "")),
                "state": str(meta.get("state", "")),
                "owner": str(meta.get("owner", "")),
            }
            if card["owner"]:
                agents.add(card["owner"])
            cards.append(card)
    return build_summary(cards=cards, agents=sorted(agents),
                         events=events, circuit=circuit, now=now)


def merge_summary(base_summary: dict | None, beacon_summary: dict) -> dict:
    """把灯台数据合并进 hiveteam summary 的 beacon 字段（不改原字段）。"""
    merged = dict(base_summary or {})
    merged["beacon"] = beacon_summary
    ts = beacon_summary.get("updated_at") or beacon_summary.get(
        "generated_at")
    if ts:
        merged["updated_at"] = ts
        merged.setdefault("generated_at", ts)
    return merged


# ---------------------------------------------------------------------------
# 公开面脱敏 / 灯台状态读取 / 看板可见文件落盘（T-1051）
# ---------------------------------------------------------------------------

_SENSITIVE_KEYS = ("token", "secret", "password", "passwd", "authorization",
                   "cookie", "credential", "api_key", "apikey")


def _redact_text(text) -> str:
    s = str(text or "")
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1***", s)
    s = re.sub(r"(?i)((?:token|secret|password|passwd|key)=)[^&\s]+",
               r"\1***", s)
    s = re.sub(r"(?i)(://[^/\s:]+:[^@\s]+@)", "://***@", s)
    for key, value in os.environ.items():
        upper = key.upper()
        val = str(value or "")
        if len(val) >= 6 and any(part in upper for part in
                                 ("TOKEN", "SECRET", "PASSWORD", "PASSWD")):
            s = s.replace(val, "***")
    s = re.sub(r"(?:[A-Za-z]:\\[^\s\"']+|/(?:Users|home|private|var|tmp)/[^\s\"']+)",
               "<path>", s)
    return s[:500]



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
        marker = payload.get("data_class")
        if marker not in (None, ""):
            return str(marker)
    return "internal"


def _safe_url(url: str) -> str:
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return ""
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _redact_obj(value):
    """公开面数据兜底脱敏：敏感键丢弃，字符串擦除 token/URL 密钥/绝对路径。"""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            lower = str(key).lower()
            if any(part in lower for part in _SENSITIVE_KEYS):
                continue
            out[str(key)] = _redact_obj(item)
        return out
    if isinstance(value, list):
        return [_redact_obj(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_obj(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _read_json_file(path: Path, default=None):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default
    return data if isinstance(data, dict) else default


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _day_label(now: datetime | None = None) -> str:
    moment = now or datetime.now().astimezone()
    return moment.strftime("%Y-%m-%d")


def _night_dir(root: Path, day: str) -> Path | None:
    reports = root / "reports"
    if not reports.exists():
        return None
    matches = sorted(p for p in reports.glob(f"night-{day}*") if p.is_dir())
    return matches[-1] if matches else None


def read_orchestrator_state(root: str | Path,
                           now: datetime | None = None) -> dict:
    """读 orchestrator_state.json（兼容 state/orchestrator.json 与夜跑归档副本）。"""
    root_path = Path(root)
    candidates = [root_path / "state" / "orchestrator.json",
                  root_path / "state" / "orchestrator_state.json"]
    night = _night_dir(root_path, _day_label(now))
    if night is not None:
        candidates.append(night / "orchestrator_state.json")
    for path in candidates:
        data = _read_json_file(path)
        if data is not None:
            try:
                shown = str(path.relative_to(root_path)).replace(os.sep, "/")
            except ValueError:
                shown = path.name
            return {"state": data, "path": shown}
    return {"state": {}, "path": ""}


def read_circuit_state(root: str | Path) -> dict:
    root_path = Path(root)
    path = root_path / "state" / "circuit_breaker.json"
    data = _read_json_file(path) or {}
    is_open = bool(data.get("open", False))
    return {
        "open": is_open,
        "auto_mode": bool(data.get("auto_mode", not is_open)),
        "consecutive_failures": _as_int(data.get("consecutive_failures")),
        "failures_total": _as_int(data.get("failures_total")),
        "alerts": _as_int(data.get("alerts")),
        "tripped_at": _redact_text(data.get("tripped_at") or "")[:64],
        "trip_reason": _redact_text(data.get("trip_reason") or "")[:160],
        "recovered_at": _redact_text(data.get("recovered_at") or "")[:64],
        "thresholds": data.get("thresholds")
        if isinstance(data.get("thresholds"), dict) else {},
    }


def read_night_progress(root: str | Path,
                        now: datetime | None = None) -> dict:
    """今日夜跑进度：reports/night-<today>* 有 run_night.json → done/failed，否则 running。"""
    root_path = Path(root)
    day = _day_label(now)
    night = _night_dir(root_path, day)
    if night is None:
        return {
            "date": day,
            "phase": "idle",
            "exists": False,
            "dir": "",
            "ok": None,
            "stop_reason": "",
            "iterations": None,
            "stats": {"claimed": 0, "done": 0, "failed": 0},
            "verify_ok": None,
            "preflight_ok": None,
        }
    run = _read_json_file(night / "run_night.json")
    verify = (_read_json_file(night / "verify_nogateway.json")
              or _read_json_file(night / "verify.json"))
    preflight = _read_json_file(night / "preflight.json")
    ok = None
    stats = {"claimed": 0, "done": 0, "failed": 0}
    stop_reason = ""
    iterations = None
    if run is not None:
        raw_ok = run.get("ok")
        if isinstance(raw_ok, bool):
            ok = raw_ok
        phase = "failed" if raw_ok is False else "done"
        raw_stats = run.get("stats") if isinstance(run.get("stats"), dict) else {}
        stats = {
            "claimed": _as_int(raw_stats.get("claimed")),
            "done": _as_int(raw_stats.get("done")),
            "failed": _as_int(raw_stats.get("failed")),
        }
        stop_reason = _redact_text(run.get("stop_reason") or "")[:80]
        if isinstance(run.get("iterations"), int):
            iterations = run.get("iterations")
    else:
        phase = "running"
    verify_ok = None
    if isinstance(verify, dict) and isinstance(verify.get("ok"), bool):
        verify_ok = verify.get("ok")
    preflight_ok = None
    if isinstance(preflight, dict) and isinstance(preflight.get("ok"), bool):
        preflight_ok = preflight.get("ok")
    return {
        "date": day,
        "phase": phase,
        "exists": True,
        "dir": night.name,
        "ok": ok,
        "stop_reason": stop_reason,
        "iterations": iterations,
        "stats": stats,
        "verify_ok": verify_ok,
        "preflight_ok": preflight_ok,
    }


def beacon_state_from_files(root: str | Path, hive_dir: str | Path | None = None,
                            now: datetime | None = None,
                            events: list | None = None) -> dict:
    """从 orchestrator_state.json + circuit_breaker.json + 今日夜跑产物组装 beacon 状态。"""
    root_path = Path(root)
    moment = now or datetime.now().astimezone()
    orch_info = read_orchestrator_state(root_path, now=moment)
    orch = orch_info.get("state") or {}
    published = orch.get("published") if isinstance(orch.get("published"), dict) else {}
    closed_raw = orch.get("closed") if isinstance(orch.get("closed"), list) else []
    closed_ids: list[str] = []
    for item in closed_raw:
        if isinstance(item, str) and item:
            closed_ids.append(item)
        elif isinstance(item, dict):
            cid = item.get("card_id") or item.get("id")
            if cid:
                closed_ids.append(str(cid))
    closed_set = set(closed_ids)

    in_flight: list[dict] = []
    seen: set[str] = set()
    for draft_id, info in published.items():
        if isinstance(info, dict):
            card_id = str(info.get("card_id") or "")
            if not card_id or card_id in closed_set or card_id in seen:
                continue
            seen.add(card_id)
            in_flight.append({
                "id": card_id,
                "draft_id": str(draft_id),
                "state": _redact_text(info.get("status") or "published")[:32],
                "source": "orchestrator",
            })
        elif isinstance(info, str) and info and info not in closed_set \
                and info not in seen:
            seen.add(info)
            in_flight.append({"id": info, "state": "published",
                              "source": "orchestrator"})

    if hive_dir:
        try:
            hive_summary = summary_from_hive(hive_dir, now=moment)
        except Exception:
            hive_summary = {}
        for card in hive_summary.get("cards") or []:
            if not isinstance(card, dict):
                continue
            cid = str(card.get("id") or "")
            state = str(card.get("state") or "").lower()
            if not cid or cid in seen:
                continue
            if state in ("assigned", "claimed", "in_progress", "doing",
                         "running"):
                seen.add(cid)
                in_flight.append({"id": cid, "state": state,
                                  "source": "hive"})

    night = read_night_progress(root_path, now=moment)
    circuit = read_circuit_state(root_path)
    ts = moment.isoformat(timespec="seconds")
    state = {
        "source": "beacon",
        "generated_at": ts,
        "updated_at": ts,
        "phase": night["phase"],
        "night": night,
        "progress": {
            "phase": night["phase"],
            "claimed": night["stats"]["claimed"],
            "done": night["stats"]["done"],
            "failed": night["stats"]["failed"],
            "iterations": night.get("iterations"),
        },
        "circuit": circuit,
        "orchestrator": {
            "updated_at": _redact_text(orch.get("updated_at") or "")[:64],
            "published": len(published),
            "closed": len(closed_set),
            "in_flight_count": len(in_flight),
            "source_file": orch_info.get("path") or "",
        },
        "in_flight": in_flight,
        "events": list(events or []),
    }
    return _redact_obj(state)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def render_summary_sse(summary: dict, retry_ms: int = RETRY_MS) -> str:
    return format_retry(retry_ms) + format_sse_data({"summary": summary})


def _post_json(url: str, payload: bytes, headers: dict,
               opener=None, timeout: float = 10.0) -> dict:
    if opener is not None:
        req = urllib.request.Request(url, data=payload, headers=headers,
                                     method="POST")
        with opener(req, timeout) as resp:
            status = getattr(resp, "status", None) or getattr(
                resp, "getcode", lambda: None)()
            raw = resp.read() if callable(getattr(resp, "read", None)) else b""
            return {"http_status": status, "body": raw.decode("utf-8", "replace")[:500]}
    req = urllib.request.Request(url, data=payload, headers=headers,
                                 method="POST")
    proxy_free = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with proxy_free.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", None) or resp.getcode()
        raw = resp.read()
        return {"http_status": status,
                "body": raw.decode("utf-8", "replace")[:500]}


def publish_beacon_state(root: str | Path, state: dict | None = None, *,
                         base_summary: dict | None = None,
                         reports_dir: str | Path | None = None,
                         push_url: str | None = None,
                         push_token: str | None = None,
                         opener=None,
                         log_file: str | Path | None = None,
                         now: datetime | None = None,
                         hive_dir: str | Path | None = None,
                         retry_ms: int = RETRY_MS,
                         data_class: str | None = None,
                         actor=None,
                         egress_config: dict | None = None) -> dict:
    """把灯台状态发布到看板可见处。

    默认（hiveteam 看板没有 summary 写端点）：落到 reports/beacon_live.json +
    reports/beacon_live.sse（SSE 帧文件，前端 GET 即可消费）；若显式配置
    BEACON_DASHBOARD_PUSH_URL/push_url 则额外 POST JSON，失败仍回落文件。
    """
    root_path = Path(root)
    moment = now or datetime.now().astimezone()
    if state is None:
        state = beacon_state_from_files(root_path, hive_dir=hive_dir, now=moment)
    safe_state = _redact_obj(dict(state or {}))
    merged = merge_summary(_redact_obj(base_summary or {}), safe_state)
    out_dir = Path(reports_dir) if reports_dir else root_path / "reports"
    json_path = out_dir / "beacon_live.json"
    sse_path = out_dir / "beacon_live.sse"
    updated = str(safe_state.get("updated_at") or safe_state.get("generated_at")
                  or moment.isoformat(timespec="seconds"))
    snapshot = {
        "generated_at": updated,
        "source": "beacon-bridge",
        "summary": merged,
        "beacon": safe_state,
    }
    _atomic_write(json_path, json.dumps(snapshot, ensure_ascii=False,
                                        indent=2) + "\n")
    _atomic_write(sse_path, render_summary_sse(merged, retry_ms=retry_ms))

    http_result = None
    mode = "file"
    audit_log = Path(log_file) if log_file else root_path / "beacon.log"
    target = str(push_url if push_url is not None else
                 os.environ.get("BEACON_DASHBOARD_PUSH_URL", "") or "").strip()
    if target:
        resolved_class = _resolve_data_class(
            data_class, "BEACON_DASHBOARD_DATA_CLASS", safe_state)
        resolved_actor = _resolve_egress_actor(actor)
        policy = None
        guard_error = ""
        try:
            policy = data_policy_mod.guard_dashboard_push(
                target, resolved_class, resolved_actor, config=egress_config,
                log_file=audit_log)
        except Exception as exc:  # noqa: BLE001 - 守卫失败不抛、失败闭合拒发
            guard_error = _redact_text(f"{type(exc).__name__}: {exc}")
            try:
                log_mod.audit(audit_log, "dashboard.egress_guard_failed",
                              level="error", url=_safe_url(target),
                              error=guard_error)
            except OSError:
                pass
        allowed = (isinstance(policy, dict) and bool(policy.get("allow"))
                   and not guard_error)
        if not allowed:
            reason = ("guard_failed" if guard_error else
                      ((policy or {}).get("reason", "guard_denied")
                       if isinstance(policy, dict) else "guard_denied"))
            try:
                log_mod.audit(
                    audit_log, "dashboard.push_blocked", level="warning",
                    url=_safe_url(target), reason=reason,
                    data_class=(policy or {}).get(
                        "data_class", resolved_class)
                    if isinstance(policy, dict) else resolved_class,
                    mode="data_policy", file_fallback=True)
            except OSError:
                pass
            http_result = {
                "status": "blocked", "blocked": True, "allow": False,
                "decision": "deny", "reason": reason,
                "url": _safe_url(target), "data_class": resolved_class,
                "policy": policy if isinstance(policy, dict) else {},
            }
            if guard_error:
                http_result["guard_error"] = guard_error
            mode = "file_fallback"
        else:
            token = str(push_token if push_token is not None else
                        os.environ.get("BEACON_DASHBOARD_PUSH_TOKEN", "") or "")
            body = json.dumps({"summary": merged, "beacon": safe_state},
                              ensure_ascii=False).encode("utf-8")
            if token:
                body = body.replace(token.encode("utf-8"), b"***")
            headers = {"Content-Type": "application/json; charset=utf-8"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            try:
                posted = _post_json(target, body, headers, opener=opener)
                status_code = posted.get("http_status")
                if status_code is not None and int(status_code) >= 400:
                    raise RuntimeError(f"HTTP {status_code}")
                http_result = {"status": "sent", "http_status": status_code,
                               "url": _safe_url(target)}
                mode = "http"
            except Exception as exc:  # noqa: BLE001 - 推流失败仍保留文件通道
                err_code = getattr(exc, "code", None)
                http_result = {
                    "status": "failed",
                    "error": _redact_text(f"{type(exc).__name__}: {exc}"),
                    "code": err_code,
                    "http_status": err_code,
                    "url": _safe_url(target),
                }
                mode = "file_fallback"
    result = {
        "ok": True,
        "mode": mode,
        "phase": str(safe_state.get("phase") or ""),
        "files": {"json": str(json_path), "sse": str(sse_path)},
        "http": http_result,
        "summary": merged,
    }
    if log_file:
        try:
            log_mod.audit(
                log_file, "dashboard.publish", mode=mode,
                phase=result["phase"],
                url=_safe_url(target) if target else "",
                http_status=(http_result or {}).get("http_status"),
                json_file=json_path.name, sse_file=sse_path.name)
        except OSError:
            pass
    return result


class LiveDashboardBridge:
    """T-1051 端到端：订阅 hiveteam 真 SSE + 读灯台文件状态 + 发布到看板可见处。"""

    def __init__(self, root: str | Path, *, hiveteam_url: str = "",
                 client=None, bridge: DashboardBridge | None = None,
                 reports_dir: str | Path | None = None,
                 push_url: str | None = None, push_token: str | None = None,
                 retry_ms: int = RETRY_MS, now_fn=None,
                 hive_dir: str | Path | None = None,
                 max_retries: int = 2, retry_backoff: float = 0.2,
                 history_path: str | Path | None = None,
                 log_file: str | Path | None = None):
        self.root = Path(root)
        self.client = client or (HiveTeamSSEClient(hiveteam_url)
                                 if hiveteam_url else None)
        self.now_fn = now_fn or (lambda: datetime.now().astimezone())
        if bridge is None:
            state = beacon_state_from_files(self.root, hive_dir=hive_dir,
                                            now=self.now_fn())
            bridge = DashboardBridge(client=self.client, retry_ms=retry_ms,
                                     state=state,
                                     clock=self.now_fn)
        self.bridge = bridge
        self.reports_dir = Path(reports_dir) if reports_dir else self.root / "reports"
        self.push_url = push_url
        self.push_token = push_token
        self.hive_dir = hive_dir
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff = max(0.0, float(retry_backoff))
        self.log_file = Path(log_file) if log_file else self.root / "beacon.log"
        self.history_path = (Path(history_path) if history_path
                             else self.reports_dir / "beacon_live_history.jsonl")
        self.phases: list[str] = []
        self.transitions: list[dict] = []
        self.records: list[dict] = []
        self._last_phase: str | None = None
        self.live_collect: dict | None = None

    def collect_hiveteam(self, *, timeout: float = 10.0,
                         max_frames: int | None = None,
                         require_summary: int = 1,
                         require_heartbeat: int = 1) -> dict:
        """订阅真 /api/stream 收 summary+heartbeat；把 summary 作为合并基底。"""
        if self.client is None:
            return {"ok": False, "frames": [], "summary": None,
                    "heartbeat": None, "errors": ["no_client"],
                    "frame_count": 0, "reconnects": 0, "attempts": 0,
                    "summary_fields": extract_summary_fields(None)}
        result = self.client.collect_frames(
            timeout=timeout, max_frames=max_frames,
            require_summary=require_summary,
            require_heartbeat=require_heartbeat,
            max_retries=self.max_retries,
            retry_backoff=self.retry_backoff)
        summary = result.get("summary")
        if isinstance(summary, dict):
            self.bridge.ingest_hiveteam(summary)
        self.live_collect = result
        return result

    def refresh(self) -> dict:
        """读一次灯台状态 → 更新桥 → 落看板可见文件/可选 POST → 记录变化。"""
        moment = self.now_fn()
        state = beacon_state_from_files(self.root, hive_dir=self.hive_dir,
                                        now=moment)
        self.bridge.publish(state)
        base = getattr(self.bridge, "_hiveteam_summary", {}) or {}
        published = publish_beacon_state(
            self.root, state, base_summary=base,
            reports_dir=self.reports_dir, push_url=self.push_url,
            push_token=self.push_token, log_file=self.log_file, now=moment)
        phase = str(state.get("phase") or "")
        if phase != self._last_phase:
            self.transitions.append({
                "from": self._last_phase, "to": phase,
                "ts": moment.isoformat(timespec="seconds")})
            self._last_phase = phase
        self.phases.append(phase)
        record = {
            "ts": moment.isoformat(timespec="seconds"),
            "phase": phase,
            "published": {k: v for k, v in published.items() if k != "summary"},
            "summary": published["summary"],
            "state": state,
        }
        self.records.append(record)
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with self.history_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": record["ts"],
                    "phase": phase,
                    "summary": published["summary"],
                }, ensure_ascii=False) + "\n")
        except OSError:
            pass
        return record

    def watch(self, ticks: int = 1, interval: float = 0.0,
              sleep_fn=time.sleep) -> dict:
        """连跑 N 次刷新；夜跑期间 phases 会记录 running→done 变化。"""
        records = []
        n = max(1, int(ticks))
        for i in range(n):
            records.append(self.refresh())
            if i + 1 < n and interval > 0:
                sleep_fn(float(interval))
        return {
            "ok": True,
            "phases": list(self.phases),
            "transitions": list(self.transitions),
            "records": records,
            "bridge_version": self.bridge.version,
        }


# ---------------------------------------------------------------------------
# 看板桥：同一 SSE 协议推灯台状态 / 透传合并 hiveteam 流
# ---------------------------------------------------------------------------

class DashboardBridge:
    """灯台状态 → hiveteam 同款 SSE 帧（不改看板前端）。"""

    def __init__(self, hiveteam_url: str = "", client=None,
                 retry_ms: int = RETRY_MS,
                 state: dict | None = None, clock=None):
        self.retry_ms = int(retry_ms)
        self.client = client or (HiveTeamSSEClient(hiveteam_url)
                                 if hiveteam_url else None)
        self.clock = clock or (lambda: datetime.now().astimezone())
        self._beacon = dict(state) if state is not None else build_summary(
            now=self.clock())
        self._hiveteam_summary: dict = {}
        self._version = 0

    @property
    def version(self) -> int:
        return self._version

    def publish(self, state: dict) -> dict:
        """喂入最新灯台状态（版本 +1，下一次推流会推 summary）。"""
        self._beacon = dict(state)
        self._beacon.setdefault("updated_at",
                                self.clock().isoformat(timespec="seconds"))
        self._version += 1
        return self.snapshot()

    def update(self, **fields) -> dict:
        state = dict(self._beacon)
        state.update(fields)
        state.setdefault("updated_at",
                         self.clock().isoformat(timespec="seconds"))
        return self.publish(state)

    def ingest_hiveteam(self, summary: dict) -> dict:
        """喂入 hiveteam 看板 summary（作为合并基底）。"""
        self._hiveteam_summary = dict(summary or {})
        self._version += 1
        return self.snapshot()

    def snapshot(self) -> dict:
        return merge_summary(self._hiveteam_summary, self._beacon)

    def summary_frame(self) -> dict:
        return {"summary": self.snapshot()}

    def pull_hiveteam(self) -> dict:
        if self.client is None:
            return {}
        summary = self.client.fetch_summary()
        self.ingest_hiveteam(summary)
        return summary

    def iter_frames(self, max_frames: int | None = None, on_tick=None):
        """产出 SSE 文本帧：retry 头 + 变化的 summary + 无变化心跳。

        on_tick(bridge, index) 在每次判定前回调（可在这里 publish 新状态）。
        """
        yield format_retry(self.retry_ms)
        emitted = 0
        last_version = -1
        while max_frames is None or emitted < max_frames:
            if on_tick is not None:
                on_tick(self, emitted)
            if self._version != last_version:
                yield format_sse_data({"summary": self.snapshot()})
                last_version = self._version
            else:
                yield format_heartbeat()
            emitted += 1

    def relay_frames(self, max_frames: int | None = None):
        """透传 hiveteam 帧：summary 合并 beacon 字段，heartbeat 原样转发。"""
        yield format_retry(self.retry_ms)
        if self.client is None:
            yield format_sse_data({"summary": self.snapshot()})
            return
        for frame in self.client.iter_frames(max_frames=max_frames):
            if "summary" in frame and isinstance(frame["summary"], dict):
                merged = merge_summary(frame["summary"], self._beacon)
                yield format_sse_data({"summary": merged})
            else:
                yield format_sse_data(frame)

    # -- 可选 HTTP 服务（供 hiveteam 同款前端/反代直接消费）--------------

    def serve_http(self, host: str = "127.0.0.1", port: int = 8501,
                   heartbeat_interval: float = 15.0):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401
                return

            def do_GET(self):  # noqa: N802
                if self.path.split("?")[0] not in ("/", "/api/stream"):
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type",
                                 "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                try:
                    self.wfile.write(
                        format_retry(bridge.retry_ms).encode("utf-8"))
                    self.wfile.flush()
                    last_version = -1
                    while True:
                        if bridge.version != last_version:
                            chunk = format_sse_data(
                                {"summary": bridge.snapshot()})
                            last_version = bridge.version
                        else:
                            chunk = format_heartbeat()
                        self.wfile.write(chunk.encode("utf-8"))
                        self.wfile.flush()
                        time.sleep(heartbeat_interval)
                except (BrokenPipeError, ConnectionResetError):
                    return

        server = ThreadingHTTPServer((host, port), Handler)
        try:
            server.serve_forever()
        finally:
            server.server_close()
        return server


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="灯台 Beacon · hiveteam 看板 SSE 桥接")
    parser.add_argument("--hiveteam-url", default="")
    parser.add_argument("--hive-dir", default="")
    parser.add_argument("--root", default="",
                        help="灯台数据根（含 state/ reports/），用于读状态/落盘")
    parser.add_argument("--frames", type=int, default=0,
                        help="打印 N 帧 SSE 后退出（0=打印当前 summary）")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8501)
    parser.add_argument("--live", action="store_true",
                        help="真订阅 hiveteam SSE 一次 + 发布灯台状态到看板可见文件")
    parser.add_argument("--watch", type=int, default=0,
                        help="连续刷新灯台状态 N 次（夜跑期间看 running→done）")
    parser.add_argument("--interval", type=float, default=0.0)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--reports-dir", default="")
    parser.add_argument("--push-url", default="")
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--retry-backoff", type=float, default=0.2)
    args = parser.parse_args(argv)

    if args.live or args.watch > 0:
        root = args.root or "."
        live = LiveDashboardBridge(
            root, hiveteam_url=args.hiveteam_url,
            reports_dir=args.reports_dir or None,
            push_url=args.push_url or None,
            hive_dir=args.hive_dir or None,
            max_retries=args.max_retries,
            retry_backoff=args.retry_backoff,
            log_file=Path(root) / "beacon.log")
        collect_info = None
        if args.hiveteam_url:
            collect_info = live.collect_hiveteam(
                timeout=args.timeout,
                max_frames=args.frames if args.frames > 0 else None)
        if args.watch > 0:
            summary = live.watch(ticks=args.watch, interval=args.interval)
        else:
            summary = {"ok": True, "records": [live.refresh()],
                       "phases": list(live.phases),
                       "transitions": list(live.transitions)}
        out = {
            "live": True,
            "collect": None if collect_info is None else {
                "ok": collect_info.get("ok"),
                "frame_count": collect_info.get("frame_count"),
                "summary_count": collect_info.get("summary_count"),
                "heartbeat_count": collect_info.get("heartbeat_count"),
                "summary_fields": collect_info.get("summary_fields"),
                "reconnects": collect_info.get("reconnects"),
                "attempts": collect_info.get("attempts"),
                "elapsed_s": collect_info.get("elapsed_s"),
                "errors": collect_info.get("errors"),
                "stream_url": collect_info.get("stream_url"),
            },
            "phases": summary.get("phases"),
            "transitions": summary.get("transitions"),
            "publishes": [
                {"ts": r["ts"], "phase": r["phase"],
                 "published": r["published"]}
                for r in summary.get("records", [])
            ],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    state = (beacon_state_from_files(args.root, hive_dir=args.hive_dir or None)
             if args.root else
             (summary_from_hive(args.hive_dir) if args.hive_dir
              else build_summary()))
    bridge = DashboardBridge(args.hiveteam_url, state=state)
    if args.serve:
        bridge.serve_http(args.host, args.port)
        return 0
    if args.frames > 0:
        for chunk in bridge.iter_frames(max_frames=args.frames):
            sys.stdout.write(chunk)
        return 0
    print(json.dumps(bridge.snapshot(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())