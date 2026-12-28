"""SCIP 二进制索引的数据结构与流式解码器（复用 `compiler_index` 的 protobuf 读函数）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from codekeel.adapters.compiler_index import decode_packed_varints, iter_pb_fields
from codekeel.config import normalize_rel_path

ROLE_DEFINITION, ROLE_IMPORT, ROLE_TEST = 0x1, 0x2, 0x20
_FENCE_RE = re.compile(r"^```[^\n]*\n(.*?)\n```$", re.DOTALL)


@dataclass(frozen=True, slots=True)
class ScipSymbolInfo:
    kind: int = 0
    display_name: str = ""
    signature: str = ""
    doc: str = ""
    impls: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ScipOccurrence:
    range: tuple[int, ...]
    enclosing_range: tuple[int, ...]
    symbol: str
    roles: int


@dataclass(slots=True)
class ScipDocument:
    path: str
    position_encoding: int
    occurrences: list[ScipOccurrence] = field(default_factory=list)


@dataclass(slots=True)
class ScipIndex:
    documents: dict[str, ScipDocument]
    symbols: dict[str, ScipSymbolInfo]


def is_non_def_symbol(sym: str) -> bool:
    return (sym.startswith("local ") or (sym.endswith(")") and not sym.endswith(")."))
            or (sym.endswith("]") and "/impl#[" not in sym))


def _s(buf: bytes | memoryview) -> str:
    return bytes(buf).decode("utf-8", "replace")


def _merge_sym(symbols: dict[str, ScipSymbolInfo], buf: bytes | memoryview) -> None:
    f, docs, impls = {}, [], []
    for fn, _, val in iter_pb_fields(buf):
        if fn == 3:
            docs.append(_s(val))
        elif fn == 4:
            rel = {rf: rv for rf, _, rv in iter_pb_fields(val)}
            if rel.get(3) and (rs := rel.get(1)):
                impls.append(_s(rs))
        else:
            f[fn] = val
    if not (sym := _s(f.get(1, b""))):
        return
    sig = next((_s(v) for sf, _, v in iter_pb_fields(f[7]) if sf == 5), "") if 7 in f else ""
    if not sig and docs and (m := _FENCE_RE.match(docs[0].strip())):
        sig, docs = " ".join(m.group(1).split()), docs[1:]
    info = ScipSymbolInfo(int(f.get(5, 0)), _s(f.get(6, b"")), sig.strip(),
                          "\n".join(x.strip() for x in docs if x.strip()), tuple(impls))
    prev = symbols.get(sym)
    if prev is None or (not prev.kind and info.kind) or (not prev.signature and info.signature):
        symbols[sym] = info


def parse_scip_index(raw: bytes) -> ScipIndex:
    """流式解码二进制 SCIP 索引；同名 Document 合并以支持多 crate 共享文件。"""
    docs, symbols = {}, {}
    for fn, _, val in iter_pb_fields(memoryview(raw)):
        if fn == 2:
            df, occs = {}, []
            for k, _, dv in iter_pb_fields(val):
                if k == 3:
                    _merge_sym(symbols, dv)
                elif k == 2:
                    rng, encl, of = [], [], {}
                    for f, w, v in iter_pb_fields(dv):
                        if f in (1, 7):
                            (rng if f == 1 else encl).extend(decode_packed_varints(v) if w == 2 else [int(v)])
                        else:
                            of[f] = v
                    if (sym := _s(of.get(2, b""))) and len(rng) >= 3:
                        occs.append(ScipOccurrence(tuple(rng), tuple(encl), sym, int(of.get(3, 0))))
                else:
                    df[k] = dv
            if rel := normalize_rel_path(_s(df.get(1, b""))):
                doc = docs.setdefault(rel, ScipDocument(rel, int(df.get(6, 0))))
                doc.occurrences.extend(occs)
        elif fn == 3:
            _merge_sym(symbols, val)
    return ScipIndex(docs, symbols)
