"""把工具无关的 `Program` 事实连成龙骨索引表需要的节点、连接、盲区与备注记录。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from codekeel.config import CodeKeelConfig
from codekeel.extract.notes import (
    ParsedDocstring,
    parse_cppdoc,
    parse_docstring,
    parse_tsdoc,
)
from codekeel.index.schema import (
    EdgeRecord,
    FileRecord,
    NodeRecord,
    NoteRecord,
    UnresolvedRecord,
)
from codekeel.program.program import Blind, Definition, Program, Reference, Span

CONFIDENCE_CERTAIN = "确定"
CONFIDENCE_DECLARED = "声明"
_CPP_HEADER_EXTS = (".h", ".hh", ".hpp", ".hxx", ".h++")
_DOC_PARSERS = {"python": parse_docstring, "typescript": parse_tsdoc, "javascript": parse_tsdoc}


@dataclass(frozen=True)
class ProgramGraph:
    """一份 `Program` 转换后的结果，供 `IndexBuilder` 与其它语言合并。"""

    nodes: tuple[NodeRecord, ...]
    edges: tuple[EdgeRecord, ...]
    unresolved: tuple[UnresolvedRecord, ...]
    notes: tuple[NoteRecord, ...]
    files: tuple[FileRecord, ...]
    parsed_docs: dict[str, ParsedDocstring]
    file_facts_json: dict[str, tuple[str, str]]  # rel_path -> (sha, facts_json)


def _line_bounds(span: Span) -> tuple[int, int]:
    """把半开行列区间转换成 1 起的闭区间行号。"""
    s_ln, _, e_ln, e_col = span
    return s_ln, max(s_ln, e_ln - 1 if (e_col == 0 and e_ln > s_ln) else e_ln)


def _innermost_key(span: Span, level: int, nid: str) -> tuple[int, int, int, int, int, int, str]:
    """区间越窄、起点越晚、层级越深越靠前，确保选出最内层定义。"""
    return (span[2] - span[0], -span[0], -span[1], span[2], span[3], -level, nid)


def _sweep_files(
    placed_by_file: dict[str, list[tuple[str, Span, int]]],
    queries_by_file: dict[str, list[tuple[Any, int]]],
    *,
    by_line: bool = False,
) -> dict[int, str]:
    """逐文件扫描有序区间与查询点，为每个查询点选出最内层定义，无覆盖则归属文件。"""
    out: dict[int, str] = {}
    for rel, queries in queries_by_file.items():
        if by_line:
            items = [
                (sl, el + 1, (el - sl, -sl, -s[1], el, -lvl, nid), nid)
                for nid, s, lvl in placed_by_file.get(rel, ())
                for sl, el in (_line_bounds(s),)
            ]
        else:
            items = [
                (s[:2], s[2:], _innermost_key(s, lvl, nid), nid)
                for nid, s, lvl in placed_by_file.get(rel, ())
            ]
        items.sort(key=lambda it: it[0])
        active: list[tuple[Any, tuple[Any, ...], str]] = []
        idx, total = 0, len(items)
        for pt, qid in sorted(queries):
            while idx < total and items[idx][0] <= pt:
                _, end, rank, nid = items[idx]
                idx += 1
                if pt < end:
                    active.append((end, rank, nid))
            active = [a for a in active if pt < a[0]]
            out[qid] = min(active, key=lambda a: a[1])[2] if active else rel
    return out


def _build_file_nodes(
    program: Program, lang: str, repo_root: Path,
    config: CodeKeelConfig, file_hashes: Mapping[str, str] | None,
) -> tuple[dict[str, NodeRecord], list[FileRecord]]:
    all_files = sorted(set(program.files) | set(program.uncovered) | {d.path for d in program.definitions})
    node_by_id: dict[str, NodeRecord] = {}
    files: list[FileRecord] = []
    need_unassigned = False

    for rel in all_files:
        if (sub_id := config.path_to_subsystem(rel)) is None:
            sub_id, need_unassigned = "unassigned", True
        abs_path = repo_root / rel
        sha = file_hashes.get(rel) if file_hashes is not None else None
        line_count = 0
        if abs_path.is_file():
            raw = abs_path.read_bytes()
            sha = hashlib.sha256(raw).hexdigest() if sha is None else sha
            line_count = len(raw.splitlines())
        reason = program.uncovered.get(rel)
        err = None if reason is None else (f"未覆盖：{r}" if (r := reason.strip()) else "未覆盖")
        files.append(FileRecord(rel, sha or "", err))
        node_by_id[rel] = NodeRecord(
            rel, sub_id, 2, "file", lang, rel, 1 if line_count > 0 else 0, line_count,
            PurePosixPath(rel).name, "", 1, 0, "", "none",
        )

    if need_unassigned:
        desc = "未在 codekeel.yaml 中分配子系统的文件"
        for nid, parent, lvl, kind in (
            ("zone:unassigned", None, 0, "zone"),
            ("unassigned", "zone:unassigned", 1, "subsystem"),
        ):
            node_by_id[nid] = NodeRecord(
                nid, parent, lvl, kind, "config", "", 0, 0, "unassigned", "", 1, 0, desc, "none"
            )
    return node_by_id, files


def _assign_and_parent(
    definitions: list[Definition], lang: str
) -> tuple[list[tuple[str, str, int, Definition]], dict[str, str]]:
    """生成与工具无关的节点编号；C++ 命名空间/嵌套类用 `::` 且类外方法挂到头文件类下。"""
    is_cpp = lang == "cpp"
    grouped: dict[str, list[Definition]] = {}
    for d in definitions:
        sep = "::" if is_cpp and d.kind != "method" else "."
        qual = f"{d.owner}{sep}{d.name}" if d.owner else d.name
        grouped.setdefault(f"{d.path}::{qual}", []).append(d)

    key_to_nid: dict[str, str] = {}
    by_base_id: dict[str, list[tuple[str, Definition]]] = {}
    cpp_classes: dict[str, list[tuple[str, Definition]]] = {}
    for base_id in sorted(grouped):
        # 同名定义按源码位置和静态属性排序，后缀不随工具输出顺序变化。
        items = sorted(
            grouped[base_id],
            key=lambda d: (d.span, d.kind, d.signature, d.is_public, d.is_test, d.key),
        )
        qual = base_id.split("::", 1)[1]
        bucket: list[tuple[str, Definition]] = []
        for idx, d in enumerate(items):
            nid = base_id if idx == 0 else f"{base_id}#{idx + 1}"
            if d.key and d.key not in key_to_nid:
                key_to_nid[d.key] = nid
            bucket.append((nid, d))
            if is_cpp and d.kind in ("class", "port"):
                cpp_classes.setdefault(qual, []).append((nid, d))
        by_base_id[base_id] = bucket

    result: list[tuple[str, str, int, Definition]] = []
    for bucket in by_base_id.values():
        for nid, d in bucket:
            parent_id, level = d.path, 3
            if d.owner:
                cands = [c for c in by_base_id.get(f"{d.path}::{d.owner}", ()) if c[0] != nid]
                if not cands and is_cpp and d.kind == "method":
                    matches = [c for c in cpp_classes.get(d.owner, ()) if c[0] != nid]
                    hdrs = [c for c in matches if c[1].path.lower().endswith(_CPP_HEADER_EXTS)]
                    chosen = matches if len(matches) == 1 else (hdrs if len(hdrs) == 1 else [])
                    if chosen:
                        parent_id, level = chosen[0][0], 4
                elif len(cands) == 1:
                    parent_id, level = cands[0][0], 4
                elif cands:
                    pos = d.span[:2]
                    enc = [c for c in cands if c[1].span[:2] <= pos < c[1].span[2:]]
                    best = min(enc or cands, key=lambda c: _innermost_key(c[1].span, 3, c[0]))
                    parent_id, level = best[0], 4
            result.append((nid, parent_id, level, d))
    return result, key_to_nid


def _build_edges(
    references: list[Reference], file_set: set[str], key_to_nid: dict[str, str],
    placed_by_file: dict[str, list[tuple[str, Span, int]]], tool: str, config: CodeKeelConfig,
) -> tuple[list[EdgeRecord], dict[str, list[tuple[int, str, str]]]]:
    externals_by_file: dict[str, list[tuple[int, str, str]]] = {}
    resolved: list[tuple[int, Reference, str, str | None]] = []
    pos_queries: dict[str, list[tuple[tuple[int, int], int]]] = {}

    for idx, ref in enumerate(references):
        if not ref.target:
            if ext := ref.external.strip():
                externals_by_file.setdefault(ref.path, []).append((ref.line, ext, ref.role))
            continue
        dst = key_to_nid.get(ref.target) or (ref.target if ref.target in file_set else None)
        if dst is None:
            continue
        src = key_to_nid.get(ref.source) if ref.source else None
        # 上层可以给下层的类型实现自己的接口：依赖属于写下这行的文件，不属于那个类型。
        if src and config.path_to_subsystem(src.split("::", 1)[0]) != config.path_to_subsystem(ref.path):
            src = None
        if src is None:
            pos_queries.setdefault(ref.path, []).append(((ref.line, ref.col), idx))
        resolved.append((idx, ref, dst, src))

    src_by_idx = _sweep_files(placed_by_file, pos_queries)
    edges: list[EdgeRecord] = []
    seen: set[tuple[str, str, str, str, int]] = set()
    for idx, ref, dst, src in resolved:
        src_id = src if src is not None else src_by_idx[idx]
        kind = "use_type" if ref.role == "use" else ref.role  # 当参数传的函数也是使用，不是调用
        if src_id == dst and ref.role != "call":
            continue
        dedup = (src_id, dst, kind, ref.path, ref.line)
        if dedup not in seen:
            seen.add(dedup)
            edges.append(EdgeRecord(src_id, dst, kind, CONFIDENCE_CERTAIN, ref.path, ref.line, tool))
    return edges, externals_by_file


def _build_unresolved(
    blinds: list[Blind], placed_by_file: dict[str, list[tuple[str, Span, int]]]
) -> list[UnresolvedRecord]:
    line_queries: dict[str, list[tuple[int, int]]] = {}
    for idx, b in enumerate(blinds):
        line_queries.setdefault(b.path, []).append((b.line, idx))
    src_by_idx = _sweep_files(placed_by_file, line_queries, by_line=True)

    unresolved: list[UnresolvedRecord] = []
    seen: set[tuple[str, str, str, int, str]] = set()
    for idx, b in enumerate(blinds):
        src = src_by_idx[idx]
        bkey = (src, b.name, b.path, b.line, b.reason)
        if bkey not in seen:
            seen.add(bkey)
            unresolved.append(UnresolvedRecord(src, b.name, b.path, b.line, b.reason, "[]"))
    return unresolved


def _resolve_note_edges(
    parsed_docs: dict[str, ParsedDocstring], node_by_id: dict[str, NodeRecord],
    config: CodeKeelConfig, edges: list[EdgeRecord], notes: list[NoteRecord],
) -> None:
    obj_lookup = {tok: name for name, obj in config.objects.items() for tok in (name, *obj.aliases)}
    for nid, parsed in parsed_docs.items():
        fpath = nid.split("::", 1)[0]
        for eff in parsed.effects:
            if eff.action not in ("read", "write"):
                continue
            if (obj_name := obj_lookup.get(eff.target)) is not None:
                edges.append(EdgeRecord(
                    nid, f"object:{obj_name}", eff.action, CONFIDENCE_DECLARED, fpath, eff.line, "Effects"
                ))
            else:
                msg = f"Effects 引用的对象 '{eff.target}' 未在 codekeel.yaml objects 中登记"
                notes.append(NoteRecord(nid, "diag:unknown_effect_object", msg, eff.line))
        for disp in parsed.dispatches:
            for raw_target in disp.targets:
                dst_id = raw_target if raw_target in node_by_id else f"{fpath}::{raw_target}"
                if dst_id in node_by_id:
                    edges.append(EdgeRecord(
                        nid, dst_id, "call", CONFIDENCE_DECLARED, fpath, disp.line, disp.source
                    ))


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for raw_s, raw_e in sorted(spans):
        s, e = (raw_s, raw_e) if raw_s <= raw_e else (raw_e, raw_s)
        if merged and s <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def program_to_graph(
    program: Program, *, lang: str, repo_root: Path, config: CodeKeelConfig,
    tool: str = "", file_hashes: Mapping[str, str] | None = None,
) -> ProgramGraph:
    """把一份 `Program` 转为龙骨图记录；不做名字查找、作用域推断或类型猜测。"""
    tool_name = tool or program.tool or lang
    node_by_id, files = _build_file_nodes(program, lang, repo_root, config, file_hashes)
    notes: list[NoteRecord] = []
    parsed_docs: dict[str, ParsedDocstring] = {}
    placed_by_file: dict[str, list[tuple[str, Span, int]]] = {}
    test_spans_by_file: dict[str, list[tuple[int, int]]] = {}
    doc_parser = _DOC_PARSERS.get(lang, parse_cppdoc)

    parented, key_to_nid = _assign_and_parent(program.definitions, lang)
    for nid, parent_id, level, d in parented:
        line_start, line_end = _line_bounds(d.span)
        summary, summary_source = "", "none"
        if d.doc:
            parsed = doc_parser(nid, d.doc, line_start)
            parsed_docs[nid] = parsed
            notes.extend(parsed.notes)
            for inv_line, inv_raw in parsed.invalid_effects:
                msg = f"Effects 格式无效：{inv_raw}（需为 <read|write|file|process|http> <目标>）"
                notes.append(NoteRecord(nid, "diag:invalid_effect", msg, inv_line))
            summary, summary_source = parsed.summary, parsed.summary_source
        node_by_id[nid] = NodeRecord(
            nid, parent_id, level, d.kind, lang, d.path, line_start, line_end,
            d.name, d.signature, 1 if d.is_public else 0, 0, summary, summary_source,
        )
        placed_by_file.setdefault(d.path, []).append((nid, d.span, level))
        if d.is_test:
            test_spans_by_file.setdefault(d.path, []).append((line_start, line_end))

    file_set = {f.path for f in files}
    edges, ext_by_file = _build_edges(
        program.references, file_set, key_to_nid, placed_by_file, tool_name, config
    )
    unresolved = _build_unresolved(program.blind, placed_by_file)
    _resolve_note_edges(parsed_docs, node_by_id, config, edges, notes)

    file_facts_json: dict[str, tuple[str, str]] = {}
    for f in files:
        tests = _merge_spans([*test_spans_by_file.get(f.path, ()), *program.test_regions.get(f.path, ())])
        exts = [
            {"name": n, "line": ln, "role": r} for ln, n, r in sorted(set(ext_by_file.get(f.path, ())))
        ]
        facts = {"from_program": True, "tool": tool_name, "test_spans": tests, "externals": exts}
        file_facts_json[f.path] = (f.sha, json.dumps({"lang": lang, "facts": facts}, ensure_ascii=True))

    return ProgramGraph(
        tuple(node_by_id.values()), tuple(edges), tuple(unresolved), tuple(notes),
        tuple(files), parsed_docs, file_facts_json,
    )
