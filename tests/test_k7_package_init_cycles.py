"""K7 与包初始化：每个用例都真的导入一次，用解释器的结果证明规则的取舍。"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from codekeel.check.runner import run_check


@dataclass(frozen=True)
class Case:
    files: dict[str, str]
    imports: dict[str, bool]  # 入口模块 -> 单独导入它能否成功
    cycle: tuple[str, ...]  # 应报告的循环成员；空表示不应报告
    says: tuple[str, ...] = ()  # 提示里必须出现的文字


CASES = {
    # 本仓库出过的形态：任何一条 import 语句都没有写到 view/__init__.py，它却会先执行。
    "另一个包的初始化导回来": Case(
        files={
            "app/__init__.py": "from app.runner import run\n",
            "app/runner.py": "from view.cards import card\n\ndef run():\n    return card()\n",
            "view/__init__.py": "from app import run\n",
            "view/cards.py": "def card():\n    return 1\n",
        },
        imports={"app": False, "view": True},
        cycle=("app/__init__.py", "app/runner.py", "view/__init__.py"),
        says=("app/runner.py:1 -> view/__init__.py（导入 view/cards.py 时先执行）",),
    ),
    "多层包的每一层初始化都会执行": Case(
        files={
            "app/__init__.py": "from app.runner import run\n",
            "app/runner.py": "from lib_a.inner.deep import leaf\n\ndef run():\n    return leaf()\n",
            "lib_a/__init__.py": "from app import run\n",
            "lib_a/inner/__init__.py": "",
            "lib_a/inner/deep.py": "def leaf():\n    return 1\n",
        },
        imports={"app": False},
        cycle=("app/__init__.py", "app/runner.py", "lib_a/__init__.py"),
        says=("lib_a/__init__.py（导入 lib_a/inner/deep.py 时先执行）",),
    ),
    "只在直接运行时才执行的导入": Case(
        files={
            "app/__init__.py": "",
            "app/a.py": (
                "from app.b import g\n\ndef f():\n    return g()\n\n"
                "if __name__ == '__main__':\n    from app.c import h\n    h()\n"
            ),
            "app/b.py": "def g():\n    return 1\n",
            "app/c.py": "from app.a import f\n\ndef h():\n    return f()\n",
        },
        imports={"app.a": True, "app.c": True},
        cycle=(),
    ),
    "同包兄弟模块互不回头": Case(
        files={
            "pkg/__init__.py": "from pkg.z import f\n",
            "pkg/z.py": "from pkg.x import y\n\ndef f():\n    return y()\n",
            "pkg/x.py": "def y():\n    return 1\n",
        },
        imports={"pkg": True, "pkg.z": True, "pkg.x": True},
        cycle=(),
    ),
    "子包模块导入上层包的兄弟": Case(
        files={
            "pkg/__init__.py": "from pkg.sub.m import f\n",
            "pkg/sub/__init__.py": "",
            "pkg/sub/m.py": "from pkg.other import y\n\ndef f():\n    return y()\n",
            "pkg/other.py": "def y():\n    return 1\n",
        },
        imports={"pkg": True, "pkg.sub.m": True, "pkg.other": True},
        cycle=(),
    ),
    "初始化导入子模块而子模块不导回": Case(
        files={
            "pkg/__init__.py": "from .x import y\n",
            "pkg/x.py": "def y():\n    return 1\n",
        },
        imports={"pkg": True, "pkg.x": True},
        cycle=(),
    ),
    "从本包取子模块": Case(
        files={
            "pkg/__init__.py": "from .x import y\n",
            "pkg/x.py": "from . import z\n\ndef y():\n    return z.v()\n",
            "pkg/z.py": "def v():\n    return 1\n",
        },
        imports={"pkg": True, "pkg.x": True, "pkg.z": True},
        cycle=(),
    ),
    "从本包取子模块而初始化随后也导入它": Case(
        files={
            "pkg/__init__.py": "from .x import y\nfrom . import z\n",
            "pkg/x.py": "from . import z\n\ndef y():\n    return z.v()\n",
            "pkg/z.py": "def v():\n    return 1\n",
        },
        imports={"pkg": True, "pkg.x": True, "pkg.z": True},
        cycle=(),
    ),
    "从本包取初始化里才定义的常量": Case(
        files={
            "pkg/__init__.py": "from .x import y\n\nLIMIT = 3\n",
            "pkg/x.py": "from . import LIMIT\n\ndef y():\n    return LIMIT\n",
        },
        imports={"pkg": False, "pkg.x": False},
        cycle=("pkg/__init__.py", "pkg/x.py"),
    ),
    # 顺序恰好对时不会失败，但循环仍在：调换初始化里的两行就会失败。
    "常量先定义所以碰巧能导入": Case(
        files={
            "pkg/__init__.py": "LIMIT = 3\n\nfrom .x import y\n",
            "pkg/x.py": "from . import LIMIT\n\ndef y():\n    return LIMIT\n",
        },
        imports={"pkg": True, "pkg.x": True},
        cycle=("pkg/__init__.py", "pkg/x.py"),
    ),
    "从本包取由初始化转导的名称": Case(
        files={
            "pkg/__init__.py": "from .x import y\nfrom .b import helper\n",
            "pkg/x.py": "from . import helper\n\ndef y():\n    return helper()\n",
            "pkg/b.py": "def helper():\n    return 1\n",
        },
        imports={"pkg": False, "pkg.x": False, "pkg.b": False},
        cycle=("pkg/__init__.py", "pkg/x.py"),
    ),
    "函数内与仅类型导入不计": Case(
        files={
            "app/__init__.py": "from app.runner import run\n",
            "app/runner.py": "from view.cards import card\n\ndef run():\n    return card()\n",
            "view/__init__.py": (
                "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from app import run\n\n"
                "def go():\n    from app import run\n    return run()\n"
            ),
            "view/cards.py": "def card():\n    return 1\n",
        },
        imports={"app": True, "view": True},
        cycle=(),
    ),
    # src 是源码根而不是包：`import inner.a` 不会执行 src/__init__.py。
    "源码根目录里的初始化不执行": Case(
        files={
            "src/__init__.py": "from driver.run import go\n",
            "src/inner/__init__.py": "",
            "src/inner/a.py": "def f():\n    return 1\n",
            "driver/__init__.py": "",
            "driver/run.py": "from inner.a import f\n\ndef go():\n    return f()\n",
        },
        imports={"driver.run": True, "src": True},
        cycle=(),
    ),
}


def _imports_ok(repo: Path, module: str) -> bool:
    done = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=repo,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(repo), str(repo / "src")))},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    # 3.13 起不再说 “partially initialized module”，但仍以“cannot import name”报出循环导入
    circular = "partially initialized module" in done.stderr or "cannot import name" in done.stderr
    assert done.returncode == 0 or circular, done.stderr
    return done.returncode == 0


@pytest.mark.parametrize("name", CASES)
def test_k7_matches_what_the_interpreter_does(name: str, tmp_path: Path) -> None:
    case = CASES[name]
    for rel, text in case.files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    assert {module: _imports_ok(tmp_path, module) for module in case.imports} == case.imports
    assert case.cycle or all(case.imports.values()), "导入会失败的例子不能写成“不应报告”"

    result, _ = run_check(tmp_path)
    issues = [i for i in result.data["new_errors"] if i["rule"] == "K7"]
    assert [i["dst"] for i in issues] == ([" -> ".join(case.cycle)] if case.cycle else [])
    for text in case.says:
        assert text in issues[0]["message"]
