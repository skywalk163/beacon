#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-1182 · 四类合规演练一键 CLI（断网 / 越权 / 超预算 / 篡改审批）。

用法：
  python scripts/run_compliance_drill.py            # 人读摘要 + JSON
  python scripts/run_compliance_drill.py --json     # 纯 JSON（可解析）
  python scripts/run_compliance_drill.py --out x.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from beacon import compliance_drill as drill_mod  # noqa: E402


def _reconfigure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass


def render_summary(result: dict) -> str:
    lines = [
        f"灯台合规演练：{'全部通过' if result.get('ok') else '存在未通过'}"
        f"（{result.get('passed', 0)}/{result.get('total', 0)}）"
        f" · {result.get('generated_at', '')}",
    ]
    for item in result.get("drills") or []:
        mark = "PASS" if item.get("ok") else "FAIL"
        ev = item.get("evidence") or {}
        lines.append(
            f"  [{mark}] {item.get('name', '?'):<12} "
            f"{item.get('duration_ms', 0)}ms  "
            f"result={ev.get('result', '')}"
            + (f"  error={ev.get('error')}" if ev.get("error") else ""))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(
        description="灯台四类合规演练（断网/越权/超预算/篡改审批）")
    parser.add_argument("--json", action="store_true",
                        help="只输出 JSON（可解析）")
    parser.add_argument("--out", default=None, help="额外把 JSON 写入文件")
    args = parser.parse_args(argv)

    result = drill_mod.run_all_drills()
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload + "\n", encoding="utf-8")
    if args.json:
        print(payload)
    else:
        print(render_summary(result))
        print("")
        print("--- JSON ---")
        print(payload)
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
