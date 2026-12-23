"""系统总览：主旨取自正确的小节，大区从外层排到内层。"""

from __future__ import annotations

from pathlib import Path

from codekeel.service import CodeKeelQueryService

YAML = """\
schema: codekeel.v2
layers:
  0: {name: 基础, forbid: []}
  1: {name: 入口, forbid: []}
subsystems:
  app.cli: {layer: 1, role: 接口, paths: [cli.py]}
  base.model: {layer: 0, role: 领域, paths: [model.py]}
  dev.tests: {layer: 1, role: 工具, paths: [tests]}
"""

STORY = """\
# 示例主旨

> 本文件由人审定。

## 一句话主旨

先看图，再改代码。
"""


def test_overview_reads_thesis_section_and_orders_zones_outside_in(tmp_path: Path) -> None:
    files = {
        "codekeel.yaml": YAML,
        "KEEL_STORY.md": STORY,
        "model.py": "def load():\n    return 1\n",
        "cli.py": "from model import load\n\ndef main():\n    return load()\n",
        "tests/test_cli.py": "from cli import main\n\ndef test_main():\n    assert main()\n",
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    text = CodeKeelQueryService(tmp_path, db_path=tmp_path / "index.db").zoom(level=0).text

    assert "故事    先看图，再改代码。" in text
    zones = [line.split()[0] for line in text.splitlines() if "个子系统，" in line]
    assert zones == ["app", "base", "dev"]
