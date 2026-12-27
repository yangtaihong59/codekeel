"""按源码位置读取 `rust-analyzer` SCIP 索引并校验过期，为 Rust 解析层提供纯数据答案；不碰语法树也不写库。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlparse

from codekeel.adapters.compiler_index import (
    SCIP_ROLE_DEFINITION,
    decode_packed_varints,
    encode_scip_protobuf,
    iter_pb_fields,
)
from codekeel.config import is_rust_path, normalize_rel_path

# 不给答案的 SCIP SymbolInformation.Kind：关联类型、派生/属性宏、字段、模块、参数、类型参数、局部变量。
_IGNORED_KINDS = frozenset({3, 4, 15, 29, 37, 44, 58, 61})
_REGEN_CMD = "rust-analyzer scip . --config-path ra.json"

_SymInfo = tuple[int, str]  # (SCIP kind, display_name)
_Occ = tuple[list[int], str, int]  # (range, symbol, roles)
_Doc = tuple[str, list[_Occ]]


@dataclass(frozen=True)
class Answer:
    """SCIP 索引在单个源码位置给出的静态答案。"""

    kind: Literal["node", "trait", "external", "unmapped"]
    target: str = ""
    is_macro: bool = False


@dataclass(frozen=True)
class RustScipResult:
    """加载 Rust SCIP 索引后的纯数据结果：位置答案、面向用户的汇总警告与首次挂载哈希。"""

    answers: dict[tuple[str, int, int], Answer]
    warning: str
    file_shas: dict[str, dict[str, str]]


@dataclass(frozen=True)
class _DecodedIndex:
    """单个 SCIP 索引文件里与 `.rs` 相关的解码结果。"""

    project_root: str
    bad_encoding: bool
    docs: list[_Doc]
    sym_info: dict[str, _SymInfo]


@dataclass(frozen=True)
class _MappedDoc:
    """已映射到仓内路径的 `.rs` 文档及其所属索引的符号元数据。"""

    rel: str
    occs: list[_Occ]
    sym_info: dict[str, _SymInfo]


@dataclass(frozen=True)
class _DefMap:
    """全量 SCIP 定义的位置索引，以及单定义、未过期符号到原生节点的映射。"""

    def_locs: dict[str, set[tuple[str, int, int]]]
    repo_pkgs: set[str]
    merged_info: dict[str, _SymInfo]
    sym_to_node: dict[str, str]


def _sym_pkg(sym: str) -> str:
    """取 SCIP 符号串的前四段（scheme manager pkg version），用于区分仓内包与仓外包。"""
    parts = sym.split(" ", 4)
    return " ".join(parts[:4]) if len(parts) >= 4 else sym


def _sym_name(sym: str) -> str:
    """从 SCIP 符号串末尾描述符提取符号本身的名字，供缺少 display_name 的外部符号校对文本。"""
    parts = sym.split(" ", 4)
    desc = parts[4] if len(parts) == 5 else sym
    if desc.endswith(")."):
        desc = re.sub(r"\([^()]*\)\.$", "", desc)
    elif desc.endswith(("#", "!", ".")):
        desc = desc[:-1]
    if desc.endswith("`"):
        start = desc.rfind("`", 0, len(desc) - 1)
        if start >= 0:
            return desc[start + 1 : -1].replace("``", "`")
    m = re.search(r"[^\s/.#:\[\]()]+$", desc)
    return m.group(0) if m else ""


def _is_ignored(sym: str, sym_info: Mapping[str, _SymInfo]) -> bool:
    """局部符号、模块/参数/类型参数/字段以及派生宏不在索引节点模型内，一律不给答案。"""
    if sym.startswith("local ") or sym.endswith(("/", ":", ")", "]")):
        return True
    info = sym_info.get(sym)
    return info is not None and info[0] in _IGNORED_KINDS


def _single_line_text(lines: list[bytes], rng: list[int]) -> tuple[int, int, str] | None:
    """单行范围落在文件字节边界内时返回 `(line0, col0, utf8文本)`，否则返回 None。"""
    if len(rng) == 3:
        l0, c0, c1 = rng
    elif len(rng) == 4 and rng[0] == rng[2]:
        l0, c0, c1 = rng[0], rng[1], rng[3]
    else:
        return None
    if l0 < 0 or l0 >= len(lines) or c0 < 0 or c1 < c0 or c1 > len(lines[l0]):
        return None
    return l0, c0, lines[l0][c0:c1].decode("utf-8", errors="replace")


def _file_lines(repo_root: Path, cache: dict[str, list[bytes]], rel: str) -> list[bytes]:
    """按行缓存 `.rs` 文件字节内容（去 UTF-8 BOM 与 CR），供 UTF-8 列偏移校验复用。"""
    if rel not in cache:
        raw = (repo_root / rel).read_bytes().removeprefix(b"\xef\xbb\xbf")
        cache[rel] = [ln.rstrip(b"\r") for ln in raw.split(b"\n")]
    return cache[rel]


def _read_scip_bytes(path: Path) -> tuple[bytes, str]:
    """读取 `.scip` 或 `.scip.json` 并返回标准 protobuf 字节与 16 位内容摘要。"""
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()[:16]
    if path.suffix.lower() == ".json":
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid SCIP JSON index: {path}")
        return encode_scip_protobuf(data), digest
    # protobuf Metadata 字段的 tag 为 0x0a('\n')，长度恰为 123(0x7b='{') 时 lstrip() 会误判为 JSON。
    if raw.lstrip().startswith(b"{"):
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return raw, digest
        if isinstance(data, dict):
            return encode_scip_protobuf(data), digest
    return raw, digest


def _decode_sym_info(buf: bytes | memoryview) -> tuple[str, int, str]:
    sym, kind, disp = "", 0, ""
    for fnum, wtype, val in iter_pb_fields(buf):
        if fnum == 1 and wtype == 2:
            sym = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 5 and wtype == 0:
            kind = int(val)
        elif fnum == 6 and wtype == 2:
            disp = bytes(val).decode("utf-8", errors="replace")
    return sym, kind, disp


def _decode_rust_doc(val: bytes | memoryview, sym_info: dict[str, _SymInfo]) -> tuple[_Doc | None, bool]:
    """解码单条 SCIP Document；跳过非 `.rs` 文件，并拒收非 UTF-8 位置编码。"""
    rel, pos_enc = "", 0
    raw_occs: list[bytes | memoryview] = []
    raw_syms: list[bytes | memoryview] = []
    for df, dw, dv in iter_pb_fields(val):
        if df == 1 and dw == 2:
            rel = normalize_rel_path(bytes(dv).decode("utf-8", errors="replace"))
        elif df == 2 and dw == 2:
            raw_occs.append(dv)
        elif df == 3 and dw == 2:
            raw_syms.append(dv)
        elif df == 6 and dw == 0:
            pos_enc = int(dv)
    if not rel or not is_rust_path(rel):
        return None, False
    # SCIP PositionEncoding: 0=Unspecified(rust-analyzer 默认 UTF-8), 1=UTF8CodeUnitOffset；其余列号会错位。
    if pos_enc not in (0, 1):
        return None, True
    for sbuf in raw_syms:
        s, k, d = _decode_sym_info(sbuf)
        if s:
            sym_info[s] = (k, d)
    occs: list[_Occ] = []
    for obuf in raw_occs:
        rng: list[int] = []
        sym, roles = "", 0
        for of, ow, ov in iter_pb_fields(obuf):
            if of == 1:
                rng.extend(decode_packed_varints(ov) if ow == 2 else [int(ov)])
            elif of == 2 and ow == 2:
                sym = bytes(ov).decode("utf-8", errors="replace")
            elif of == 3 and ow == 0:
                roles = int(ov)
        if sym:
            occs.append((rng, sym, roles))
    return (rel, occs), False


def _decode_rust_docs(raw_pb: bytes) -> _DecodedIndex:
    """只解码索引里的 `.rs` 文档与符号元数据，并检查列编码是否为 UTF-8。"""
    project_root, bad_enc = "", False
    docs: list[_Doc] = []
    sym_info: dict[str, _SymInfo] = {}
    for fnum, wtype, val in iter_pb_fields(memoryview(raw_pb)):
        if fnum == 1 and wtype == 2:
            for mf, mw, mv in iter_pb_fields(val):
                if mf == 3 and mw == 2:
                    project_root = bytes(mv).decode("utf-8", errors="replace")
        elif fnum == 2 and wtype == 2:
            doc, doc_bad_enc = _decode_rust_doc(val, sym_info)
            bad_enc |= doc_bad_enc
            if doc is not None:
                docs.append(doc)
        elif fnum == 3 and wtype == 2:
            s, k, d = _decode_sym_info(val)
            if s:
                sym_info[s] = (k, d)
    return _DecodedIndex(project_root, bad_enc, docs, sym_info)


def _map_doc_paths(repo_root: Path, project_root: str, docs: list[_Doc], rs_files: set[str]) -> list[_Doc]:
    """按 project_root 把文档相对路径映射到仓内路径（支持子目录索引与异地拷贝同相对路径）。"""
    prefix, strip = "", ""
    if project_root:
        pr = Path(unquote(urlparse(project_root).path)) if project_root.startswith("file://") else Path(project_root)
        try:
            pr_res, repo_res = pr.resolve(), repo_root.resolve()
            if pr_res.is_relative_to(repo_res):
                rel = pr_res.relative_to(repo_res).as_posix()
                prefix = "" if rel == "." else f"{rel}/"
            elif repo_res.is_relative_to(pr_res):
                strip = f"{repo_res.relative_to(pr_res).as_posix()}/"
        except OSError:
            pass
    out: list[_Doc] = []
    for rel, occs in docs:
        if strip:
            if not rel.startswith(strip):
                continue
            target = rel[len(strip) :]
        else:
            target = normalize_rel_path(f"{prefix}{rel}") if prefix else rel
        if target in rs_files:
            out.append((target, occs))
    return out


def _def_is_stale(lines: list[bytes], rng: list[int], sym: str, sym_info: Mapping[str, _SymInfo]) -> bool:
    """任一定义范围越界、文本与符号名不符，或文件级模块范围未精确落在当前文件末尾即判定过期。

    首次挂载仅凭文件级模块范围与定义文本判断：不改行数（及末行字节长度）且各定义位置不变的编辑无法在首次挂载时察觉。
    """
    if sym.startswith("local "):
        return False
    kind, disp = sym_info.get(sym, (0, ""))
    if kind == 4:  # #[proc_macro_derive(Name)] 的 display_name 是派生名而非 fn 名
        return False
    # rust-analyzer 为文件模块记录覆盖全文件的定义范围（多行 [0, 0, l1, c1] 或单行 [0, 0, c1]）。
    if (kind == 29 or sym.endswith("/")) and len(rng) in (3, 4) and rng[0] == 0 and rng[1] == 0:
        end_line, end_col = (rng[2], rng[3]) if len(rng) == 4 else (0, rng[2])
        return (end_line, end_col) != (len(lines) - 1, len(lines[-1]))
    if len(rng) == 4 and rng[0] != rng[2]:
        l0, c0, l1, c1 = rng
        n = len(lines)
        return (
            l0 < 0
            or l1 < l0
            or l0 >= n
            or c0 < 0
            or c0 > len(lines[l0])
            or l1 > n
            or (l1 == n and c1 != 0)
            or (l1 < n and (c1 < 0 or c1 > len(lines[l1])))
        )
    hit = _single_line_text(lines, rng)
    if hit is None:
        return True
    expected = disp or _sym_name(sym)
    return bool(expected) and hit[2] != expected


def _judge_staleness(
    repo_root: Path,
    mapped: list[_Doc],
    sym_info: dict[str, _SymInfo],
    rs_shas: Mapping[str, str],
    prev_shas: Mapping[str, str] | None,
    line_cache: dict[str, list[bytes]],
    covered: set[str],
    stale: set[str],
) -> tuple[list[_MappedDoc], dict[str, str]]:
    """逐文件核对首次挂载哈希与定义范围文本，筛出过期文件并记录首次挂载时的有效哈希。"""
    remembered = dict(prev_shas) if prev_shas is not None else {}
    out_docs: list[_MappedDoc] = []
    for rel, occs in mapped:
        covered.add(rel)
        lines = _file_lines(repo_root, line_cache, rel)
        sha_changed = prev_shas is not None and rel in prev_shas and rs_shas[rel] != prev_shas[rel]
        def_drifted = any(
            _def_is_stale(lines, rng, sym, sym_info)
            for rng, sym, roles in occs
            if roles & SCIP_ROLE_DEFINITION
        )
        if sha_changed or def_drifted:
            stale.add(rel)
        elif prev_shas is None:
            remembered[rel] = rs_shas[rel]
        out_docs.append(_MappedDoc(rel, occs, sym_info))
    return out_docs, remembered


def _map_definitions(
    all_docs: Sequence[_MappedDoc],
    native_defs: Mapping[tuple[str, int, int], str],
    stale: set[str],
) -> _DefMap:
    """收集全部定义（含过期文件，避免误把仓内符号当仓外）并把单定义且未过期的符号映射到原生节点。"""
    def_locs: dict[str, set[tuple[str, int, int]]] = {}
    repo_pkgs: set[str] = set()
    merged_info: dict[str, _SymInfo] = {}
    for info in {id(doc.sym_info): doc.sym_info for doc in all_docs}.values():  # 同一索引的文档共用一份
        merged_info.update(info)
    for doc in all_docs:
        for rng, sym, roles in doc.occs:
            if (roles & SCIP_ROLE_DEFINITION) and not sym.startswith("local ") and len(rng) >= 3:
                def_locs.setdefault(sym, set()).add((doc.rel, rng[0] + 1, rng[1]))
                repo_pkgs.add(_sym_pkg(sym))

    # 多处定义（如嵌套函数与外层共享符号串）或定义落在过期文件里的符号都不映射。
    sym_to_node: dict[str, str] = {}
    for sym, locs in def_locs.items():
        if len(locs) == 1 and not _is_ignored(sym, merged_info):
            loc = next(iter(locs))
            if loc[0] not in stale and (nid := native_defs.get(loc)) is not None:
                sym_to_node[sym] = nid

    # 枚举变体没有独立原生节点，按符号串延展自所属枚举的规律映射到枚举节点。
    for sym, locs in def_locs.items():
        if (
            sym not in sym_to_node
            and len(locs) == 1
            and next(iter(locs))[0] not in stale
            and merged_info.get(sym, (0, ""))[0] in (0, 12)
            and sym.endswith("#")
            and (enum_nid := sym_to_node.get(sym[:-1].rsplit("#", 1)[0] + "#")) is not None
        ):
            sym_to_node[sym] = enum_nid
    return _DefMap(def_locs, repo_pkgs, merged_info, sym_to_node)


def _classify_symbol(sym: str, defs: _DefMap, trait_methods: frozenset[str], stale: set[str]) -> Answer | None:
    """把 SCIP 符号归为四类答案之一，多定义或定义已过期的符号返回 None。"""
    is_macro = defs.merged_info.get(sym, (0, ""))[0] == 25 or sym.endswith("!")
    if (locs := defs.def_locs.get(sym)) is not None:
        if len(locs) != 1 or next(iter(locs))[0] in stale:
            return None
        if (nid := defs.sym_to_node.get(sym)) is None:
            return Answer("unmapped", "", is_macro)
        return Answer("trait" if nid in trait_methods else "node", nid, is_macro)
    if _sym_pkg(sym) in defs.repo_pkgs:
        return Answer("unmapped", "", is_macro)
    return Answer("external", "", is_macro)


def _answer_positions(
    repo_root: Path,
    all_docs: Sequence[_MappedDoc],
    defs: _DefMap,
    trait_methods: frozenset[str],
    stale: set[str],
    line_cache: dict[str, list[bytes]],
) -> dict[tuple[str, int, int], Answer]:
    """为未过期文件里的每处引用生成按 `(路径, 1-based 行, 0-based UTF-8 列)` 索引的答案。"""
    answers: dict[tuple[str, int, int], Answer] = {}
    seen_sym: dict[tuple[str, int, int], str] = {}
    conflicts: set[tuple[str, int, int]] = set()
    for doc in all_docs:
        if doc.rel in stale:
            continue
        lines = _file_lines(repo_root, line_cache, doc.rel)
        for rng, sym, roles in doc.occs:
            if (roles & SCIP_ROLE_DEFINITION) or _is_ignored(sym, doc.sym_info):
                continue
            hit = _single_line_text(lines, rng)
            if hit is None or not hit[2]:
                continue
            # 源码文本必须等于符号自身名字，自动排除别名、Self 与运算符。
            info = doc.sym_info.get(sym)
            expected = info[1] if info is not None else _sym_name(sym)
            if not expected or hit[2] != expected:
                continue
            pos = (doc.rel, hit[0] + 1, hit[1])
            if pos in conflicts:
                continue
            if (prev_sym := seen_sym.get(pos)) is not None:
                if prev_sym != sym:  # 同一位置出现两个不同符号，不给答案
                    conflicts.add(pos)
                    answers.pop(pos, None)
                continue
            seen_sym[pos] = sym
            if (ans := _classify_symbol(sym, defs, trait_methods, stale)) is not None:
                answers[pos] = ans
    return answers


def _format_warning(base_warnings: Sequence[str], used_any: bool, stale: set[str], uncovered: int) -> str:
    """汇总编码拒绝、外仓忽略、文件过期（最多列三个）与未覆盖文件数为一条用户警告。"""
    parts = list(base_warnings)
    if used_any and (stale or uncovered):
        stale_sorted = sorted(stale)
        if stale_sorted:
            shown = ", ".join(stale_sorted[:3]) + (" 等" if len(stale_sorted) > 3 else "")
            extra = f"；另有 {uncovered} 个 .rs 文件未覆盖" if uncovered else ""
            parts.append(
                f"警告：SCIP 索引有 {len(stale_sorted)} 个 .rs 文件过期（{shown}），"
                f"已回退原生分析{extra}；请重新运行 {_REGEN_CMD}"
            )
        else:
            parts.append(
                f"警告：SCIP 索引未覆盖 {uncovered} 个 .rs 文件（已回退原生分析）；如需覆盖请重新运行 {_REGEN_CMD}"
            )
    return "；".join(parts)


def load_rust_scip(
    repo_root: Path,
    scip_paths: Sequence[Path],
    native_defs: Mapping[tuple[str, int, int], str],
    trait_methods: frozenset[str],
    rs_shas: Mapping[str, str],
    stored_shas: Mapping[str, Mapping[str, str]],
) -> RustScipResult:
    """加载并校验 Rust SCIP 索引，返回位置答案、汇总警告和需记住的首次挂载文件哈希。

    首次挂载尚无历史哈希时，靠文件级模块定义范围（需精确落到当前文件末尾）与各定义文本判过期；
    保持行数及末行长度不变且未移动任何定义的编辑，需待后续挂载凭文件哈希才能发现。
    """
    rs_files = set(rs_shas)
    line_cache: dict[str, list[bytes]] = {}
    warnings_out: list[str] = []
    next_shas: dict[str, dict[str, str]] = {}
    all_docs: list[_MappedDoc] = []
    covered: set[str] = set()
    stale: set[str] = set()
    used_any = False

    for fpath in scip_paths:
        raw_pb, digest = _read_scip_bytes(fpath)
        decoded = _decode_rust_docs(raw_pb)
        if decoded.bad_encoding:
            warnings_out.append(
                f"警告：SCIP 索引 '{fpath.name}' 使用非 UTF-8 位置编码，已拒绝；请重新运行 {_REGEN_CMD}"
            )
            continue
        if not decoded.docs:
            continue
        mapped = _map_doc_paths(repo_root, decoded.project_root, decoded.docs, rs_files)
        if not mapped:
            warnings_out.append(f"警告：SCIP 索引 '{fpath.name}' 不属于当前仓库，已忽略")
            continue
        used_any = True
        docs, remembered = _judge_staleness(
            repo_root, mapped, decoded.sym_info, rs_shas, stored_shas.get(digest), line_cache, covered, stale
        )
        all_docs.extend(docs)
        next_shas[digest] = remembered

    defs = _map_definitions(all_docs, native_defs, stale)
    answers = _answer_positions(repo_root, all_docs, defs, trait_methods, stale, line_cache)
    uncovered = len(rs_files - covered) if used_any else 0
    warning = _format_warning(warnings_out, used_any, stale, uncovered)
    return RustScipResult(answers, warning, next_shas)
