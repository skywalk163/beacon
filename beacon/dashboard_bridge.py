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
import sys
import time
from datetime import datetime
from pathlib import Path

from . import goals as goals_mod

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
                 timeout: float = 10.0, opener=None):
        self.base_url = str(base_url).rstrip("/")
        self.timeout = float(timeout)
        self._opener = opener or _default_open

    @property
    def stream_url(self) -> str:
        return f"{self.base_url}/api/stream"

    @property
    def summary_url(self) -> str:
        return f"{self.base_url}/api/summary"

    def iter_frames(self, max_frames: int | None = None):
        """连 /api/stream，逐帧 yield 解析后的 JSON 对象。"""
        resp = self._opener(self.stream_url, self.timeout)
        try:
            data_lines: list[str] = []
            count = 0
            for raw in resp:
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
    parser.add_argument("--frames", type=int, default=0,
                        help="打印 N 帧 SSE 后退出（0=打印当前 summary）")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8501)
    args = parser.parse_args(argv)
    state = summary_from_hive(args.hive_dir) if args.hive_dir \
        else build_summary()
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