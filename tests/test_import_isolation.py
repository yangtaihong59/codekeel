"""每个模块都能单独导入：互相导入造成的循环只在特定导入顺序下出错，整套测试一起跑时看不出来。"""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"


def _module_names() -> list[str]:
    names = []
    for path in sorted((SRC / "codekeel").rglob("*.py")):
        parts = path.relative_to(SRC).with_suffix("").parts
        if parts[-1] == "__main__":
            continue
        names.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return names


def _import_alone(name: str) -> tuple[str, str]:
    code = f"import sys; sys.path.insert(0, {str(SRC)!r}); import {name}"
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False
    )
    return name, done.stderr.strip().splitlines()[-1] if done.returncode else ""


def test_every_module_imports_in_a_fresh_interpreter() -> None:
    names = _module_names()
    assert "codekeel.check" in names and "codekeel.view.cards" in names
    with ThreadPoolExecutor(max_workers=8) as pool:
        failures = {name: err for name, err in pool.map(_import_alone, names) if err}
    assert failures == {}
