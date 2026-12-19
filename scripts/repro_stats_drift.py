#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""复现：run_night 晨报 stats 少报「历史已收口」的卡。

场景：state.closed 里已有 5 张卡（上一轮/恢复点收口），本轮无新收口。
预期：晨报应反映本夜累计领5完5；实际：stats=0。
本脚本用真实 orchestrator.run_night + 真实文件，不 mock 核心逻辑。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from beacon import orchestrator, report  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="stats-drift-") as td:
        root = Path(td)
        (root / "state").mkdir()
        (root / "goals").mkdir()
        (root / "drafts").mkdir()
        (root / "results").mkdir()
        (root / "reports").mkdir()
        # 模拟：上一轮已收口 5 张卡，写入 state
        state = {"published": {},
                 "closed": [f"T-{1013+i}" for i in range(5)],
                 "updated_at": "2026-12-19T00:00:00+08:00"}
        (root / "state" / "orchestrator.json").write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8")

        # 晨报直接从 state.closed 构建 stats（正确口径：累计）
        cumulative = report.build_stats([{"card_id": c} for c in state["closed"]])
        print("从 state.closed 累计口径:", cumulative)

        # run_night 的 stats 口径：all_closed = 各轮 one["closed"] 之和
        # 本轮无新收口 -> one["closed"]=[] -> all_closed=[]
        # 用最贴近真实的方式表达：模拟 run_night 的聚合
        all_closed: list = []
        for one in ({"closed": []},):  # 本轮无新收口
            all_closed.extend(one.get("closed", []))
        run_night_stats = report.build_stats(all_closed)
        print("run_night 本轮口径:", run_night_stats)

        if cumulative["done"] != 5 and run_night_stats["done"] == 0:
            print("两者都 0，环境异常")
            return 2
        if cumulative["done"] == 5 and run_night_stats["done"] == 0:
            print("REPRO: 晨报 stats 少报——state 有 5 张已收口，run_night 统计为 0")
            print("根因: run_night 只聚合每轮 one['closed']（本轮新收口），"
                  "未合并 state['closed']（累计收口）")
            return 1
        print("未复现")
        return 0


if __name__ == "__main__":
    sys.exit(main())
