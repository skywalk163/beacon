# -*- coding: utf-8 -*-
"""T-1159 灯台收口：README / 控制台文档索引 + 测试残留目标清理判据。

- README 的能力一览 / 快速开始 / 文档索引 / 目录结构都能找到 Web 控制台入口；
- docs/console.md 有与 live_console_smoke.py 实际输出一致的冒烟自检说明；
- goals/ 下除 G-0001 示例目标外，不再残留 G-0002+ 的未跟踪测试目标。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_readme_mentions_console_entry_points() -> None:
    readme = _read("README.md")
    for token in ("beacon.webui", "/console", "docs/console.md",
                  "live_console_smoke.py"):
        assert token in readme, token
    # 快速开始里必须给出可直接照抄的启动命令
    assert "python -m beacon.webui --host 127.0.0.1 --port 8080" in readme
    assert "http://127.0.0.1:8080/console" in readme
    # 能力一览写清八视图与安全边界
    for view in ("总览", "目标", "审批", "派活", "卡片", "知识", "夜跑", "合规"):
        assert view in readme, view
    assert "BEACON_CONSOLE_TOKENS" in readme
    assert "127.0.0.1" in readme


def test_console_doc_has_smoke_section_matching_script() -> None:
    doc = _read("docs/console.md")
    assert "python scripts/live_console_smoke.py" in doc
    assert "冒烟完成" in doc
    assert "401" in doc
    assert "303" in doc
    assert "200 OK" in doc


def test_goals_dir_has_only_example_goal() -> None:
    """文件系统实际：goals/ 下只有 G-0001*，没有 G-0002+ 测试残留。"""
    goals_dir = ROOT / "goals"
    leftovers = [p.name for p in goals_dir.glob("G-*.md")
                 if not p.name.startswith("G-0001")]
    assert leftovers == [], f"goals/ 残留测试目标：{leftovers}"


def test_git_tracked_goals_only_example() -> None:
    """git ls-files goals：仓库内仅跟踪 G-0001 示例目标。"""
    cp = subprocess.run(["git", "ls-files", "goals"], cwd=ROOT,
                        capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=30)
    assert cp.returncode == 0, cp.stderr
    tracked = [line for line in cp.stdout.splitlines() if line.strip()]
    bad = [line for line in tracked
           if re.search(r"G-(?!0001)\d{4}", line)]
    assert bad == [], f"goals/ 跟踪了测试残留：{bad}"
    assert tracked, "G-0001 示例目标应保留在版本库中"


def test_goal_generators_write_to_temp_dirs() -> None:
    """生成「真实CLI冒烟目标」的判据写到临时目录，不污染仓库 goals/。"""
    audit = _read("scripts/audit_realistic.py")
    assert "TemporaryDirectory" in audit
    assert 'BEACON_DATA_ROOT' in audit
    assert "audit_real_cli(Path(td))" in audit  # 真实 CLI 冒烟在临时目录内执行


def test_live_console_smoke_uses_temp_root() -> None:
    """控制台冒烟脚本在 TemporaryDirectory 里造数据，不写仓库。"""
    script = _read("scripts/live_console_smoke.py")
    assert "TemporaryDirectory" in script
    assert "console-smoke-" in script
