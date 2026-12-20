# -*- coding: utf-8 -*-
"""灯台 Beacon · P3-2 熔断（连续失败 / 告警阈值触发，人工恢复）。

规则（默认与 config 一致：连续 3 次任务失败 / 10 条告警，均可配置）：
- `record_failure` 连续失败 +1；`record_success` 清零连续失败；
- `record_alert` 累计告警 +1；
- 任一阈值触发 → 熔断：`auto_mode=False`（停自动模式），状态落盘（重启仍熔断），
  并保存现场快照（beacon.log 尾部 + 在途卡片清单 + 触发原因/时间/阈值），写审计日志；
- 熔断后 `allow_auto()` 为 False；必须人工 `recover(operator)` 才恢复自动模式。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from . import goals as goals_mod
from . import log as log_mod

DEFAULT_FAIL_THRESHOLD = 3
DEFAULT_ALERT_THRESHOLD = 10
DEFAULT_LOG_TAIL_LINES = 50
IN_FLIGHT_STATES = ("assigned", "claimed", "in_progress", "doing", "running")


def hive_in_flight(hive_dir: str | Path) -> list[str]:
    """从 hive 协调仓读在途卡片 id（assigned/claimed/in_progress）。"""
    hive_dir = Path(hive_dir)
    if not hive_dir.exists():
        return []
    cards: list[str] = []
    for path in sorted(hive_dir.glob("tasks/*/T-*.md")):
        try:
            meta, _ = goals_mod.parse_frontmatter(
                path.read_text(encoding="utf-8"))
        except OSError:
            continue
        state = str(meta.get("state", "")).strip().lower()
        if state in IN_FLIGHT_STATES:
            cards.append(str(meta.get("id", path.stem)))
    return cards


def _tail_lines(path: str | Path, n: int) -> list[str]:
    path = Path(path)
    if not path.exists() or n <= 0:
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return lines[-n:]


class CircuitBreaker:
    """文件持久化的熔断器（状态跨进程/重启保留）。"""

    def __init__(self, state_path: str | Path | None = None,
                 fail_threshold: int = DEFAULT_FAIL_THRESHOLD,
                 alert_threshold: int = DEFAULT_ALERT_THRESHOLD,
                 log_file: str | Path = "beacon.log",
                 snapshot_dir: str | Path | None = None,
                 log_tail_lines: int = DEFAULT_LOG_TAIL_LINES,
                 in_flight_provider=None, clock=None):
        self.state_path = Path(state_path or "state/circuit_breaker.json")
        self.fail_threshold = int(fail_threshold)
        self.alert_threshold = int(alert_threshold)
        self.log_file = Path(log_file)
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir \
            else self.state_path.parent
        self.log_tail_lines = int(log_tail_lines)
        self.in_flight_provider = in_flight_provider
        self.clock = clock or (lambda: datetime.now().astimezone())
        self._state = self._load_state()

    # -- 持久化 ---------------------------------------------------------

    def _default_state(self) -> dict:
        return {
            "open": False,
            "auto_mode": True,
            "consecutive_failures": 0,
            "failures_total": 0,
            "alerts": 0,
            "tripped_at": None,
            "trip_reason": None,
            "snapshot_path": None,
            "recovered_at": None,
            "recovered_by": None,
            "thresholds": {
                "fail_threshold": self.fail_threshold,
                "alert_threshold": self.alert_threshold,
            },
        }

    def _load_state(self) -> dict:
        state = self._default_state()
        if self.state_path.exists():
            try:
                loaded = json.loads(
                    self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        state["thresholds"] = {
            "fail_threshold": self.fail_threshold,
            "alert_threshold": self.alert_threshold,
        }
        return state

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2),
            encoding="utf-8")

    # -- 只读状态 -------------------------------------------------------

    @property
    def state(self) -> dict:
        return dict(self._state)

    @property
    def is_open(self) -> bool:
        return bool(self._state.get("open"))

    def allow_auto(self) -> bool:
        """是否允许自动模式（熔断打开期间为 False）。"""
        return (not self.is_open) and bool(self._state.get("auto_mode", True))

    def _now_iso(self, now=None) -> str:
        moment = now or self.clock()
        if isinstance(moment, datetime):
            if moment.tzinfo is None:
                moment = moment.astimezone()
            return moment.isoformat(timespec="seconds")
        return str(moment)

    # -- 记录事件 -------------------------------------------------------

    def record_success(self, now=None) -> dict:
        self._state["consecutive_failures"] = 0
        self._state["last_success_at"] = self._now_iso(now)
        self._save()
        return self.state

    def record_failure(self, reason: str = "", now=None,
                       in_flight: list[str] | None = None) -> dict:
        if self.is_open:
            return self.state
        self._state["consecutive_failures"] = int(
            self._state.get("consecutive_failures", 0)) + 1
        self._state["failures_total"] = int(
            self._state.get("failures_total", 0)) + 1
        self._state["last_failure_at"] = self._now_iso(now)
        self._state["last_failure_reason"] = str(reason)
        if self._state["consecutive_failures"] >= self.fail_threshold:
            self._trip(
                f"连续失败 {self._state['consecutive_failures']} 次"
                + (f"：{reason}" if reason else ""),
                now=now, in_flight=in_flight)
        else:
            self._save()
        return self.state

    def record_alert(self, message: str = "", now=None,
                     in_flight: list[str] | None = None) -> dict:
        if self.is_open:
            return self.state
        self._state["alerts"] = int(self._state.get("alerts", 0)) + 1
        self._state["last_alert"] = str(message)
        self._state["last_alert_at"] = self._now_iso(now)
        if self._state["alerts"] >= self.alert_threshold:
            self._trip(
                f"告警 {self._state['alerts']} 条"
                + (f"：{message}" if message else ""),
                now=now, in_flight=in_flight)
        else:
            self._save()
        return self.state

    # -- 熔断 / 快照 / 恢复 ---------------------------------------------

    def _resolve_in_flight(self, in_flight: list[str] | None) -> list[str]:
        if in_flight is not None:
            return [str(x) for x in in_flight]
        if self.in_flight_provider is not None:
            try:
                return [str(x) for x in (self.in_flight_provider() or [])]
            except Exception:  # noqa: BLE001
                return []
        return []

    def _trip(self, reason: str, now=None,
              in_flight: list[str] | None = None) -> dict:
        ts = self._now_iso(now)
        cards = self._resolve_in_flight(in_flight)
        log_mod.audit(
            self.log_file, "circuit.open", reason=reason,
            tripped_at=ts,
            consecutive_failures=self._state.get("consecutive_failures", 0),
            alerts=self._state.get("alerts", 0),
            in_flight=cards)
        snapshot_path = self._write_snapshot(ts, reason, cards)
        self._state.update({
            "open": True,
            "auto_mode": False,
            "tripped_at": ts,
            "trip_reason": reason,
            "snapshot_path": str(snapshot_path),
            "in_flight": cards,
        })
        self._save()
        return self.state

    def _write_snapshot(self, ts: str, reason: str,
                        in_flight: list[str]) -> Path:
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        safe_ts = ts.replace(":", "").replace("-", "").replace("+", "_")
        path = self.snapshot_dir / f"circuit_snapshot_{safe_ts}.json"
        payload = {
            "tripped_at": ts,
            "reason": reason,
            "thresholds": {
                "fail_threshold": self.fail_threshold,
                "alert_threshold": self.alert_threshold,
            },
            "consecutive_failures": self._state.get(
                "consecutive_failures", 0),
            "failures_total": self._state.get("failures_total", 0),
            "alerts": self._state.get("alerts", 0),
            "in_flight": in_flight,
            "log_file": str(self.log_file),
            "log_tail": _tail_lines(self.log_file,
                                    self.log_tail_lines),
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        return path

    def recover(self, operator: str = "", now=None) -> dict:
        """人工恢复：关闭熔断、重置计数、重新允许自动模式（写审计）。"""
        ts = self._now_iso(now)
        self._state.update({
            "open": False,
            "auto_mode": True,
            "consecutive_failures": 0,
            "alerts": 0,
            "recovered_at": ts,
            "recovered_by": str(operator),
        })
        self._save()
        log_mod.audit(self.log_file, "circuit.recover",
                      operator=str(operator), recovered_at=ts)
        return self.state

    @classmethod
    def from_config(cls, cfg: dict, **kwargs) -> "CircuitBreaker":
        """从 beacon 配置取阈值（circuit_fail_threshold / circuit_alert_threshold）。"""
        kwargs.setdefault("fail_threshold",
                          int(cfg.get("circuit_fail_threshold",
                                      DEFAULT_FAIL_THRESHOLD)))
        kwargs.setdefault("alert_threshold",
                          int(cfg.get("circuit_alert_threshold",
                                      DEFAULT_ALERT_THRESHOLD)))
        return cls(**kwargs)

def main(argv: list[str] | None = None) -> int:
    """熔断器 CLI：status / recover / snapshot（T-1020 恢复命令入口）。

    用法：
      python -m beacon.circuit_breaker status  [--state PATH] [--json]
      python -m beacon.circuit_breaker recover --operator skywalk
      python -m beacon.circuit_breaker snapshot [--state PATH]
    """
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="beacon.circuit", description="灯台 Beacon · 熔断现场与人工恢复")
    parser.add_argument("action", nargs="?", default="status",
                        choices=("status", "recover", "snapshot"))
    parser.add_argument("--state", default="state/circuit_breaker.json")
    parser.add_argument("--log-file", default="beacon.log")
    parser.add_argument("--operator", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    breaker = CircuitBreaker(state_path=args.state, log_file=args.log_file)
    if args.action == "recover":
        if not str(args.operator or "").strip():
            print("错误：recover 需要 --operator <人>", file=sys.stderr)
            return 2
        state = breaker.recover(operator=args.operator)
        print(f"已恢复自动模式（operator={args.operator}，"
              f"recovered_at={state.get('recovered_at')}）")
        return 0
    if args.action == "snapshot":
        path = breaker.state.get("snapshot_path")
        if not path:
            print("当前没有熔断现场快照（未触发过熔断）")
            return 1
        print(str(path))
        return 0
    state = breaker.state
    if args.json:
        import json
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(f"熔断：{'打开' if breaker.is_open else '关闭'}；"
              f"自动模式：{'允许' if breaker.allow_auto() else '停止'}")
        print(f"  连续失败 {state.get('consecutive_failures', 0)} / "
              f"累计失败 {state.get('failures_total', 0)} / "
              f"告警 {state.get('alerts', 0)}")
        if breaker.is_open:
            print(f"  触发时间：{state.get('tripped_at')}")
            print(f"  触发原因：{state.get('trip_reason')}")
            print(f"  现场快照：{state.get('snapshot_path')}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
