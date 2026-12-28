"""接入一个分析工具要实现的全部内容。龙骨自带的适配器与第三方插件用的是同一个接口。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from codekeel.program.program import Program


class ToolError(Exception):
    """工具不能用或运行失败。消息直接给用户看，要写明缺什么、怎么解决。"""


@dataclass(frozen=True, slots=True)
class Request:
    """一次分析的输入。"""

    repo_root: Path  # 只读，不得在里面留下任何文件
    files: tuple[str, ...]  # 该语言的源文件，已按龙骨的忽略规则筛过
    work_dir: Path  # 适配器可以写的唯一目录
    options: Mapping[str, Any]  # `codekeel.yaml` 里 `tools.<语言>` 下除 `use` 之外的设置


class Adapter(Protocol):
    """一个工具对一种语言的适配器。"""

    name: str  # 写在 `tools.<语言>` 里的名字，如 `rust-analyzer`
    lang: str
    extensions: tuple[str, ...]  # 该语言的源文件后缀，如 `(".rs",)`

    def version(self, request: Request) -> str:
        """返回工具版本，写进报告和缓存键；工具没装时抛 `ToolError`。"""
        ...

    def inputs(self, request: Request) -> Iterable[str]:
        """除源文件以外，内容变了就要重新分析的仓内文件，如 `Cargo.toml`、`compile_commands.json`。"""
        ...

    def analyze(self, request: Request) -> Program:
        """运行工具并翻译结果。不得执行被分析项目的代码；说不准的写进 `blind` 或 `uncovered`。"""
        ...
