"""SCIP 语言差异基类：通用语言走默认方法，Rust/Python 特例通过子类覆写。"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from codekeel.program.scip_index import ROLE_IMPORT

_DESC_RE = re.compile(
    r"\(([^)]*)\)|\[([^\]]*)\]|(?:`((?:``|[^`])*)`|([^/#.!:(\[]+))(\(\+\d+\)\.|(?:\(\)\.)|[/#.!:])?"
)


def split_descriptors(desc: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for m in _DESC_RE.finditer(desc):
        g1, g2, g3, g4, g5 = m.groups()
        if g1 is not None or g2 is not None:
            out.append((g1, "()") if g1 is not None else (g2, "[]"))
        else:
            out.append((g3.replace("``", "`") if g3 is not None else (g4 or ""),
                        "()." if (g5 or "").startswith("(") else (g5 or "")))
    return out


class Language:
    """SCIP 翻译默认规则；通过 `scip` 命令接入的语言直接复用此类。"""

    lang, default_col_encoding = "unknown", "utf-8"
    module_suffixes: tuple[str, ...] = ("/",)
    port_suffixes: tuple[str, ...] = ()
    joiner = "."  # 外部名字各段之间的写法
    path_sep = re.compile(rb"\s*(?:::|\.)\s*")  # 模块名与路径里下一个名字之间的部分
    missing_is_blind = False  # 符号属于本仓的包、索引里却没有定义时，记为“答不上来”而不是外部库

    def __init__(self, lang: str = "") -> None:
        self.lang = lang or self.lang

    def split_owner_name(self, sym: str, disp: str, root_mod: str) -> tuple[str, str]:
        desc = sym.split(" ", 4)[-1]
        parts = split_descriptors(desc.removeprefix(root_mod.split(" ", 4)[-1]) if root_mod else desc)
        return ".".join(p for p, _ in parts[:-1] if p), disp or (parts[-1][0] if parts else "")

    def infer_kind(self, sym: str, sig: str, impls: tuple[str, ...]) -> str | None:
        if not (parts := split_descriptors(sym.split(" ", 4)[-1])):
            return None
        suf, in_type = parts[-1][1], len(parts) >= 2 and parts[-2][1] == "#"
        if suf == "().":
            return "method" if in_type else "function"
        return {"#": "class", "!": "function"}.get(suf, "const" if suf == "." and not in_type else None)

    def is_public(self, name: str, sig: str, header: list[str]) -> bool:
        return not name.startswith("_")

    def is_test(self, path: str, *args: Any, **kw: Any) -> bool:
        return any(p in ("test", "tests") for p in PurePosixPath(path).parts[:-1])

    def format_external(self, sym: str) -> str:
        p = sym.split(" ", 4)
        pkg, desc = (p[2], p[4]) if len(p) == 5 else ("", sym)
        parts = [n for n, _ in split_descriptors(desc) if n]
        pre = [pkg] if pkg and pkg != "." and parts[:1] != [pkg] else []
        return ".".join([*pre, *parts]) or sym

    def resolve_alias(self, sym: str, path: str, defs: Any, mods: Any) -> tuple[str, str] | None:
        if "#" in sym and sym.endswith(".") and (p := sym.rsplit("#", 1)[0] + "#") in defs:
            return p, "use"
        return None

    def classify_role(self, fctx: Any, occ: Any, c0: int, c1: int, tkind: str) -> Any:
        line = fctx.lines[occ.range[0]] if occ.range[0] < len(fctx.lines) else b""
        if line.lstrip().startswith((b"//", b"/*", b"*")):
            return None
        if occ.roles & ROLE_IMPORT:
            return "import"
        return "call" if line[c1:].lstrip().startswith(b"(") else "use"

    def scan_file(self, lines: list[bytes]) -> Any:
        return None

    def find_test_files(self, docs: Any, fctx_map: Any) -> set[str]:
        """在别的文件里被声明为“只在测试时编译”的文件。"""
        return set()

    def test_statements(self, scan: Any) -> list[tuple[int, int]]:
        """标明“只在测试时编译”的语句或代码块的起止行，如 `#[cfg(test)] use …;`。"""
        return []

    def prepare_file(self, doc: Any, fctx: Any, resolve: Any) -> None:
        pass

    def adjust_file_defs(self, doc: Any, fctx: Any, defs: Any, start: int) -> None:
        pass

    def collect_file_blind(self, fctx: Any, doc: Any, res: Any) -> list[Any]:
        return []
