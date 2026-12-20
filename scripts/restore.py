#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · P2-2 恢复演练：从指定快照恢复到只读派生节点（不覆盖现网）。

流程：
1. 校验快照名 `<ds>@<snap>`；派生目标不能等于源数据集，且必须不存在
   （存在即拒绝，绝不覆盖现网）。
2. `zfs clone -o readonly=on <snapshot> <target>` 建只读派生数据集。
3. `zfs get -H -o value readonly <target>` 必须为 on。
4. 记忆条数一致性校验（默认读派生库 SQLite 的 memories 表 COUNT(*)，
   也可注入 counter）；与备份台账/期望值比对。
5. 返回 `rollback_cmd`（`zfs destroy -r <target>`）；恢复演练记录可落 JSONL 台账。

外部命令与计数全部可注入（runner / counter），测试不依赖真 ZFS / 真库。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_LEDGER = "reports/restore_drills.jsonl"


class RestoreError(ValueError):
    """恢复演练失败（快照非法 / 目标已存在 / clone 失败 / 只读未生效）。"""


def default_runner(cmd: list[str], timeout: float = 300.0
                   ) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8",
                          errors="replace")


def parse_snapshot(snapshot: str) -> tuple[str, str]:
    """解析 `<ds>@<snap>`；非法抛 RestoreError。"""
    if not snapshot or "@" not in snapshot:
        raise RestoreError(f"快照名非法：{snapshot!r}（应为 ds@snap）")
    dataset, _, snap = snapshot.partition("@")
    if not dataset or not snap:
        raise RestoreError(f"快照名非法：{snapshot!r}（应为 ds@snap）")
    return dataset, snap


def sqlite_memory_counter(db_path: str | Path):
    """默认计数器：只读打开派生库，统计 memories 表条数。"""
    def _count(_target: str) -> int:
        path = Path(db_path)
        if not path.exists():
            raise RestoreError(f"派生库不存在：{path}")
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM memories").fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise RestoreError(f"记忆条数查询失败：{exc}") from exc
        return int(row[0]) if row else 0
    return _count


def _run(runner, cmd: list[str], timeout: float, steps: list[dict]) -> tuple[int, str, str]:
    try:
        completed = runner(cmd, timeout=timeout)
        rc = int(completed.returncode)
        out = completed.stdout or ""
        err = completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        rc = 124
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err = f"timeout after {timeout}s"
    except OSError as exc:
        rc = 127
        out = ""
        err = str(exc)
    steps.append({"cmd": cmd, "returncode": rc, "stderr": err[-300:]})
    return rc, out, err


def restore(snapshot: str, target: str, expected_count: int | None = None,
            execute: bool = False, db_path: str | Path = "",
            runner=None, counter=None, timeout: float = 300.0) -> dict:
    """把指定快照恢复到只读派生数据集，校验记忆条数。

    execute=False 只返回计划（不执行任何命令）。返回：
    {ok, matched, executed, snapshot, target, read_only, expected_count,
     actual_count, steps, rollback_cmd}
    """
    runner = runner or default_runner
    source_ds, snap_name = parse_snapshot(snapshot)
    target = str(target or "").strip()
    if not target:
        raise RestoreError("必须指定派生目标数据集")
    if target.rstrip("/") == source_ds.rstrip("/"):
        raise RestoreError(
            f"拒绝把快照恢复到源数据集自身（{source_ds}）：会覆盖现网")
    if target == snapshot or target.startswith(source_ds + "@"):
        raise RestoreError("派生目标不能是快照名")

    list_cmd = ["zfs", "list", "-H", "-o", "name", target]
    clone_cmd = ["zfs", "clone", "-o", "readonly=on", snapshot, target]
    prop_cmd = ["zfs", "get", "-H", "-o", "value", "readonly", target]
    rollback_cmd = ["zfs", "destroy", "-r", target]

    if not execute:
        return {
            "ok": True, "matched": None, "executed": False,
            "snapshot": snapshot, "snap_name": snap_name,
            "source_dataset": source_ds, "target": target,
            "read_only": True,
            "expected_count": expected_count, "actual_count": None,
            "steps": [],
            "planned_commands": [list_cmd, clone_cmd, prop_cmd],
            "rollback_cmd": rollback_cmd,
            "rollback_hint": " ".join(rollback_cmd),
        }

    steps: list[dict] = []
    # 1) 目标必须不存在（拒绝覆盖已有数据集/现网）
    rc, _, _ = _run(runner, list_cmd, timeout, steps)
    if rc == 0:
        raise RestoreError(f"目标数据集已存在，拒绝覆盖：{target}")

    # 2) 只读派生 clone
    rc, _, err = _run(runner, clone_cmd, timeout, steps)
    if rc != 0:
        raise RestoreError(f"zfs clone 失败：{(err or '').strip()[-200:]}")

    # 3) 校验只读属性
    rc, out, err = _run(runner, prop_cmd, timeout, steps)
    readonly_value = (out or "").strip()
    if rc != 0 or readonly_value != "on":
        raise RestoreError(
            f"只读属性未生效（readonly={readonly_value!r}）；"
            f"请先回滚：{' '.join(rollback_cmd)}")

    # 4) 记忆条数一致性校验
    if counter is None:
        if not db_path:
            raise RestoreError(
                "需要 counter 或 db_path 才能校验记忆条数；"
                f"回滚：{' '.join(rollback_cmd)}")
        counter = sqlite_memory_counter(db_path)
    if expected_count is None:
        raise RestoreError(
            "需要 expected_count 才能做一致性校验；"
            f"回滚：{' '.join(rollback_cmd)}")
    try:
        actual_count = int(counter(target))
    except RestoreError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RestoreError(f"记忆条数统计失败：{exc}") from exc
    expected_count = int(expected_count)
    matched = actual_count == expected_count
    return {
        "ok": matched, "matched": matched, "executed": True,
        "snapshot": snapshot, "snap_name": snap_name,
        "source_dataset": source_ds, "target": target,
        "read_only": True,
        "expected_count": expected_count, "actual_count": actual_count,
        "steps": steps,
        "rollback_cmd": rollback_cmd,
        "rollback_hint": " ".join(rollback_cmd),
    }


def rollback(target: str, execute: bool = True, runner=None,
             timeout: float = 300.0) -> dict:
    """回滚：销毁只读派生数据集（不触碰源数据集/现网）。"""
    runner = runner or default_runner
    target = str(target or "").strip()
    if not target:
        raise RestoreError("rollback 需要派生目标数据集名")
    cmd = ["zfs", "destroy", "-r", target]
    if not execute:
        return {"ok": True, "executed": False, "target": target, "cmd": cmd}
    steps: list[dict] = []
    rc, _, err = _run(runner, cmd, timeout, steps)
    if rc != 0:
        raise RestoreError(f"rollback 失败：{(err or '').strip()[-200:]}")
    return {"ok": True, "executed": True, "target": target, "cmd": cmd,
            "returncode": rc, "steps": steps}


# ---------------------------------------------------------------------------
# 恢复演练台账
# ---------------------------------------------------------------------------

def build_drill_record(result: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now().astimezone()
    return {
        "kind": "restore_drill",
        "ts": now.isoformat(timespec="seconds"),
        "snapshot": result.get("snapshot", ""),
        "target": result.get("target", ""),
        "read_only": bool(result.get("read_only")),
        "expected_count": result.get("expected_count"),
        "actual_count": result.get("actual_count"),
        "matched": result.get("matched"),
        "ok": bool(result.get("ok")),
        "rollback_cmd": result.get("rollback_hint",
                                   " ".join(result.get("rollback_cmd", []))),
    }


def record_drill(ledger_path: str | Path, result: dict,
                 now: datetime | None = None) -> dict:
    entry = build_drill_record(result, now=now)
    ledger_path = Path(ledger_path)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_drills(ledger_path: str | Path) -> list[dict]:
    ledger_path = Path(ledger_path)
    if not ledger_path.exists():
        return []
    return [json.loads(line) for line in
            ledger_path.read_text(encoding="utf-8-sig").splitlines()
            if line.strip()]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="灯台 lightmem 恢复演练（只读派生节点）")
    p.add_argument("--snapshot", required=True, help="ds@snap 快照全名")
    p.add_argument("--target", required=True, help="只读派生数据集")
    p.add_argument("--expected-count", type=int, default=None,
                   help="期望记忆条数（与备份台账 memory_count 比对）")
    p.add_argument("--db", default="", help="派生库 SQLite 路径（默认计数器）")
    p.add_argument("--execute", action="store_true",
                   help="真执行（默认只打印计划）")
    p.add_argument("--rollback", action="store_true",
                   help="改为销毁派生数据集（回滚）")
    p.add_argument("--ledger", default=DEFAULT_LEDGER)
    p.add_argument("--timeout", type=float, default=300.0)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.rollback:
            out = rollback(args.target, execute=args.execute)
            print(json.dumps(out, ensure_ascii=False))
            return 0
        result = restore(args.snapshot, args.target,
                         expected_count=args.expected_count,
                         execute=args.execute, db_path=args.db,
                         timeout=args.timeout)
        if args.execute:
            result = dict(result)
            record_drill(args.ledger, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    except RestoreError as exc:
        print(f"[restore] 失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())