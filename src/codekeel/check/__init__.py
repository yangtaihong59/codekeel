"""`codekeel check`：规则 K1–K8、待建检查、基线与接口锁；入口是 `check.runner.run_check`。

这里不在模块顶层导入任何子模块：`codekeel.view` 的查询服务会调用 `check.runner`，`check.runner` 又要用
`view.cards`，在包初始化里直接导入 `runner` 会让这两个包互相等待。
通过惰性 `__getattr__` 暴露 `run_check`，保持外部调用方 `from codekeel.check import run_check`
的向后兼容，同时保持零顶层导入循环（K7 干净）。
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = ["run_check"]


def __getattr__(name: str) -> Any:
    if name == "run_check":
        return import_module("codekeel.check.runner").run_check
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
