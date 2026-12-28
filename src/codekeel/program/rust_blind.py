"""为 rust-analyzer 未覆盖的源码区域补充 `Blind` 盲区记录，避免仓内符号被误判为无调用者。"""

from __future__ import annotations

import re
from pathlib import Path

from codekeel.program.program import Blind, Program

_REASON = "rust-analyzer 未覆盖此区域"
_MASK_RE = re.compile(
    rb"//[^\n]*|/\*[\s\S]*?\*/|(?<![A-Za-z0-9_])[bc]?r(#*)\"[\s\S]*?\"\1"
    rb"|\"(?:\\[\s\S]|[^\"\\])*\"|'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]+\}|.)|[^'\\\n])'"
    rb"|#!?\[(?:[^\[\]\"]|\"(?:\\[\s\S]|[^\"\\])*\")*\]"
)
_CALL_RE = re.compile(rb"(?<![A-Za-z0-9_$])([A-Za-z_][A-Za-z0-9_]*)\s*!?\s*(?:::<[^;{}()]*>)?\s*\(")
_DEF_KW = frozenset(b"fn struct enum trait type union mod macro_rules!".split())


def _silent_lines(n: int, fdefs: list[tuple[int, int, bool]], rlines: set[int]) -> list[int]:
    """有引用的非宏定义视为已分析区，返回其余沉默行的 0-based 下标。"""
    live = bytearray(n)
    for mac_pass in (False, True):
        for s0, s1, is_mac in fdefs:
            if is_mac == mac_pass and (is_mac or any(ln in rlines for ln in range(s0, s1 + 1))):
                a, b = max(0, s0 - 1), min(n, s1)
                live[a:b] = (b"\x00" if is_mac else b"\x01") * max(0, b - a)
    return [i for i, v in enumerate(live) if not v]


def add_blind_spots(program: Program, repo_root: Path) -> None:
    """在索引沉默区域收集名字后紧跟 `(` 且仅由本仓定义（未作外部名出现）的调用。"""
    repo = {d.name.encode() for d in program.definitions if d.kind in ("function", "method")}
    ext = {r.external.rsplit("::", 1)[-1].rstrip("!").encode() for r in program.references if r.external}
    used = {r.target for r in program.references}
    # 外部库也有的名字多半是噪声；但本仓同名定义若一处使用都没查到，就必须报出来
    idle = {d.name.encode() for d in program.definitions if d.key not in used}
    if not (wanted := (repo - ext) | (repo & idle)):
        return
    defs_by_file: dict[str, list[tuple[int, int, bool]]] = {}
    for d in program.definitions:
        if d.kind != "port":  # trait 跨度涵盖默认方法，跳过以免掩盖其内失活 cfg 方法
            is_mac = d.key.endswith("!") or d.signature.lstrip().startswith("macro_rules!")
            defs_by_file.setdefault(d.path, []).append((d.span[0], d.span[2], is_mac))
    ref_cols: dict[str, dict[int, set[int]]] = {}
    for r in program.references:
        ref_cols.setdefault(r.path, {}).setdefault(r.line, set()).add(r.col)
    seen = {(b.path, b.line, b.name) for b in program.blind}
    for rel in program.files:
        if (rel in program.uncovered or not (fp := repo_root / rel).is_file()
                or b"(" not in (raw := fp.read_bytes())):
            continue
        raw_lines, fcols = raw.split(b"\n"), ref_cols.get(rel, {})
        silent = _silent_lines(len(raw_lines), defs_by_file.get(rel, []), set(fcols))
        if not silent or not any(b"(" in raw_lines[i] for i in silent):
            continue
        masked = _MASK_RE.sub(lambda m: re.sub(rb"[^\n]", b" ", m.group(0)), raw).split(b"\n")
        for idx in silent:
            for m in (_CALL_RE.finditer(line) if b"(" in (line := masked[idx]) else ()):
                if (name := m.group(1)) not in wanted or m.start(1) in fcols.get(idx + 1, ()):
                    continue
                pre = line[: m.start()].rstrip()
                if (not pre or pre.rsplit(None, 1)[-1] not in _DEF_KW) and (
                    bkey := (rel, idx + 1, name.decode("ascii"))
                ) not in seen:
                    seen.add(bkey)
                    program.blind.append(Blind(rel, idx + 1, bkey[2], _REASON))
