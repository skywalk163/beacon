#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灯台 Beacon · P2-1 lightmem 异地备份（封装 zfs_backup.sh）。

职责：
1. 封装 lightmem/scripts/zfs_backup.sh 的 snapshot / prune / send / all；
   远程目标（host:pool/ds）走 SSH 免密（BatchMode=yes + ConnectTimeout），
   连不上直接失败；任何失败/超时都返回非零退出码，便于告警。
2. 备份台账（JSONL）：记忆条数 + 快照名 + 落盘时间戳；同一快照成功记录去重。

记忆条数默认走 lightmem REST：POST /api/v1/gdpr/export（tenant+user 作用域
返回 exported），也可用 --memory-count 显式指定或注入 counter。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_SRC = "tank/lims"
DEFAULT_LIGHTMEM_URL = "http://192.168.0.88:18443"
ACTIONS = ("snapshot", "prune", "send", "all")
SNAP_TYPES = ("hourly", "daily", "weekly")
SNAP_RE = re.compile(r"([\w./-]+@(?:hourly|daily|weekly)-\d{14})")


class BackupError(ValueError):
    """备份参数/前置检查/清单采集失败。"""


# ---------------------------------------------------------------------------
# 外部命令（可注入 runner 便于测试）
# ---------------------------------------------------------------------------

def default_runner(cmd: list[str], timeout: float = 1800.0
                   ) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def default_script_path() -> Path:
    env = os.environ.get("BEACON_ZFS_BACKUP_SCRIPT", "")
    if env:
        return Path(env)
    lm_dir = os.environ.get("BEACON_LIGHTMEM_DIR", "")
    if lm_dir:
        return Path(lm_dir) / "scripts" / "zfs_backup.sh"
    return Path(__file__).resolve().parents[2] / "lightmem" / "scripts" / \
        "zfs_backup.sh"


def build_command(action: str, script: str | Path,
                  src: str = DEFAULT_SRC, snap_type: str = "hourly",
                  keep: int | None = None, dest: str = "",
                  recursive: bool = True, dry_run: bool = False) -> list[str]:
    """拼 zfs_backup.sh 命令行（纯函数，不执行）。"""
    if action not in ACTIONS:
        raise BackupError(f"未知动作 {action!r}，可选：{'/'.join(ACTIONS)}")
    if snap_type not in SNAP_TYPES:
        raise BackupError(f"未知快照类型 {snap_type!r}，可选："
                          f"{'/'.join(SNAP_TYPES)}")
    if action in ("send", "all") and not dest:
        raise BackupError(f"{action} 需要目标 -d DEST（host:pool/ds 或 pool/ds）")
    script = Path(script)
    if not script.exists():
        raise BackupError(f"zfs_backup.sh 不存在：{script}")
    cmd = ["sh", str(script), action, "-p", src, "-t", snap_type]
    if recursive:
        cmd.append("-r")
    if keep is not None:
        cmd += ["-k", str(keep)]
    if dest:
        cmd += ["-d", dest]
    if dry_run:
        cmd.append("-n")
    return cmd


def check_ssh(host: str, runner=None, timeout: float = 15.0) -> dict:
    """SSH 免密连通性预检；失败抛 BackupError（非零退出上游）。"""
    runner = runner or default_runner
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           host, "true"]
    try:
        completed = runner(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise BackupError(f"SSH 预检超时：{host}（{timeout}s）") from exc
    if completed.returncode != 0:
        err = (completed.stderr or completed.stdout or "").strip()
        raise BackupError(f"SSH 免密预检失败：{host}：{err[-200:]}")
    return {"host": host, "ok": True, "cmd": cmd}


def _extract_snapshots(stdout: str) -> list[str]:
    seen: list[str] = []
    for match in SNAP_RE.findall(stdout or ""):
        if match not in seen:
            seen.append(match)
    return seen


def run_backup(action: str, script: str | Path | None = None,
               src: str = DEFAULT_SRC, dest: str = "",
               snap_type: str = "hourly", keep: int | None = None,
               recursive: bool = True, dry_run: bool = False,
               timeout: float = 1800.0, runner=None,
               ssh_check: bool = True) -> dict:
    """执行一次 zfs_backup.sh；失败/超时不抛异常，返回 ok=False 供上层告警。"""
    runner = runner or default_runner
    script = Path(script) if script else default_script_path()
    cmd = build_command(action, script, src=src, snap_type=snap_type,
                        keep=keep, dest=dest, recursive=recursive,
                        dry_run=dry_run)
    host = ""
    if dest and ":" in dest:
        host = dest.split(":", 1)[0]
        if ssh_check and not dry_run:
            check_ssh(host, runner=runner)
    started = datetime.now()
    try:
        completed = runner(cmd, timeout=timeout)
        rc = int(completed.returncode)
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        rc = 124
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = f"timeout after {timeout}s"
        timed_out = True
    except OSError as exc:
        rc = 127
        stdout = ""
        stderr = str(exc)
        timed_out = False
    duration = round((datetime.now() - started).total_seconds(), 3)
    return {
        "action": action,
        "cmd": cmd,
        "dest": dest,
        "src": src,
        "ok": rc == 0,
        "returncode": rc,
        "timed_out": timed_out,
        "stdout": stdout,
        "stderr": stderr,
        "snapshots": _extract_snapshots(stdout),
        "duration_s": duration,
        "host": host,
    }


# ---------------------------------------------------------------------------
# 记忆条数（lightmem REST：POST /api/v1/gdpr/export）
# ---------------------------------------------------------------------------

def _default_poster(url: str, payload: dict, token: str = "",
                    timeout: float = 10.0) -> dict:
    import urllib.request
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


def fetch_memory_count(endpoint: str = DEFAULT_LIGHTMEM_URL,
                       tenant_id: str | None = None,
                       user_id: str | None = None, token: str = "",
                       poster=None, timeout: float = 10.0) -> int:
    """查 lightmem 记忆条数（exported 或 memories 长度）；失败抛 BackupError。"""
    poster = poster or _default_poster
    tenant_id = tenant_id or os.environ.get("BEACON_LIGHTMEM_TENANT",
                                            "default")
    user_id = user_id or os.environ.get("BEACON_LIGHTMEM_USER", "skywalk")
    token = token or os.environ.get("BEACON_LIGHTMEM_TOKEN", "")
    url = f"{endpoint.rstrip('/')}/api/v1/gdpr/export"
    payload = {"tenant_id": tenant_id, "user_id": user_id}
    try:
        data = poster(url, payload, token=token, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise BackupError(f"记忆条数获取失败：{exc}") from exc
    if not isinstance(data, dict):
        raise BackupError("记忆条数响应非对象")
    if isinstance(data.get("exported"), int):
        return int(data["exported"])
    if isinstance(data.get("memories"), list):
        return len(data["memories"])
    raise BackupError("记忆条数响应缺 exported/memories")


# ---------------------------------------------------------------------------
# 备份台账（JSONL：记忆条数 + 快照名 + 落盘时间戳；同快照去重）
# ---------------------------------------------------------------------------

def build_manifest_entry(result: dict, memory_count: int | None = None,
                         now: datetime | None = None) -> dict:
    """由一次备份结果生成台账条目。"""
    now = now or datetime.now().astimezone()
    snapshots = list(result.get("snapshots") or [])
    return {
        "kind": "backup_manifest",
        "ts": now.isoformat(timespec="seconds"),
        "action": result.get("action", ""),
        "ok": bool(result.get("ok")),
        "snapshot": snapshots[-1] if snapshots else "",
        "snapshots": snapshots,
        "memory_count": memory_count,
        "dest": result.get("dest", ""),
        "src": result.get("src", ""),
        "returncode": int(result.get("returncode", 0) or 0),
        "timed_out": bool(result.get("timed_out")),
        "duration_s": result.get("duration_s", 0),
    }


def read_manifest(ledger_path: str | Path) -> list[dict]:
    ledger_path = Path(ledger_path)
    if not ledger_path.exists():
        return []
    entries = []
    for line in ledger_path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip():
            entries.append(json.loads(line))
    return entries


def _dedupe_key(entry: dict) -> tuple | None:
    """同动作 + 同快照 + 同结果 → 去重；无快照的失败不参与去重。"""
    snapshot = str(entry.get("snapshot", "") or "")
    if not snapshot:
        return None
    return (str(entry.get("action", "")), snapshot, bool(entry.get("ok")))


def record_manifest(ledger_path: str | Path, entry: dict) -> dict:
    """写备份台账（JSONL），同一快照成功记录去重。返回 {deduped, entry, ...}。"""
    ledger_path = Path(ledger_path)
    existing = read_manifest(ledger_path)
    key = _dedupe_key(entry)
    if key is not None:
        for old in existing:
            if _dedupe_key(old) == key:
                return {"deduped": True, "entry": old,
                        "ledger": str(ledger_path)}
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return {"deduped": False, "entry": entry, "ledger": str(ledger_path)}


def backup_and_record(action: str, ledger_path: str | Path,
                      script: str | Path | None = None,
                      src: str = DEFAULT_SRC, dest: str = "",
                      snap_type: str = "hourly", keep: int | None = None,
                      recursive: bool = True, dry_run: bool = False,
                      timeout: float = 1800.0, runner=None,
                      ssh_check: bool = True,
                      memory_count: int | None = None,
                      memory_counter=None,
                      now: datetime | None = None) -> dict:
    """备份 + 采集记忆条数 + 写台账（成功/失败都记；失败由调用方非零退出）。"""
    result = run_backup(action, script=script, src=src, dest=dest,
                        snap_type=snap_type, keep=keep, recursive=recursive,
                        dry_run=dry_run, timeout=timeout, runner=runner,
                        ssh_check=ssh_check)
    count = memory_count
    if result["ok"] and count is None:
        counter = memory_counter or fetch_memory_count
        count = counter()
    entry = build_manifest_entry(result, memory_count=count, now=now)
    recorded = record_manifest(ledger_path, entry)
    return {"result": result, "entry": entry, **recorded}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="灯台 lightmem 异地备份（zfs_backup.sh 封装）")
    p.add_argument("action", choices=ACTIONS)
    p.add_argument("--script", default="", help="zfs_backup.sh 路径")
    p.add_argument("--src", default=DEFAULT_SRC)
    p.add_argument("--dest", default="", help="host:pool/ds 或 pool/ds")
    p.add_argument("--type", dest="snap_type", default="hourly",
                   choices=SNAP_TYPES)
    p.add_argument("--keep", type=int, default=None)
    p.add_argument("--no-recursive", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--timeout", type=float, default=1800.0)
    p.add_argument("--ledger", default="reports/backup_ledger.jsonl")
    p.add_argument("--lightmem-url", default=DEFAULT_LIGHTMEM_URL)
    p.add_argument("--tenant", default="")
    p.add_argument("--user", default="")
    p.add_argument("--memory-count", type=int, default=None)
    p.add_argument("--no-ssh-check", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.memory_count is not None:
            counter = lambda: int(args.memory_count)  # noqa: E731
        else:
            counter = lambda: fetch_memory_count(  # noqa: E731
                endpoint=args.lightmem_url,
                tenant_id=args.tenant or None,
                user_id=args.user or None)
        outcome = backup_and_record(
            args.action, args.ledger,
            script=args.script or None, src=args.src, dest=args.dest,
            snap_type=args.snap_type, keep=args.keep,
            recursive=not args.no_recursive, dry_run=args.dry_run,
            timeout=args.timeout, ssh_check=not args.no_ssh_check,
            memory_count=args.memory_count, memory_counter=counter)
    except BackupError as exc:
        print(f"[backup] 失败：{exc}", file=sys.stderr)
        return 2
    result = outcome["result"]
    entry = outcome["entry"]
    print(json.dumps(entry, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())