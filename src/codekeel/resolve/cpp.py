"""Deterministic C/C++ header/implementation unifier, include resolver, and call resolver."""

from __future__ import annotations

import json
import posixpath
from collections import deque
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from codekeel.config import CodeKeelConfig, normalize_rel_path
from codekeel.extract.cpp import CppFileFacts, CppSymbolFact
from codekeel.extract.notes import ParsedDocstring, parse_cppdoc
from codekeel.index.schema import (
    EdgeRecord,
    FileRecord,
    NodeRecord,
    NoteRecord,
    UnresolvedRecord,
)

CONFIDENCE_CERTAIN = "确定"
CONFIDENCE_INFERRED = "推断"
CONFIDENCE_DECLARED = "声明"

REASON_DYNAMIC = "动态"
REASON_COMMON_NAME = "常见名"
REASON_CANDIDATE = "候选"

CPP_COMMON_METHOD_NAMES: frozenset[str] = frozenset(
    {
        "size", "empty", "length", "push_back", "emplace_back", "pop_back",
        "push_front", "emplace_front", "pop_front", "push", "pop", "top",
        "front", "back", "at", "begin", "end", "cbegin", "cend", "rbegin", "rend",
        "find", "count", "contains", "insert", "emplace", "erase", "clear",
        "resize", "reserve", "capacity", "shrink_to_fit", "swap", "assign",
        "data", "c_str", "substr", "append", "compare", "replace",
        "get", "reset", "release", "lock", "expired", "use_count",
        "first", "second", "has_value", "value", "value_or",
        "open", "close", "is_open", "good", "fail", "eof", "read", "write",
        "str", "flush", "seekg", "seekp", "tellg", "tellp", "getline",
        "what", "join", "detach", "notify_one", "notify_all", "wait",
    }
)

_CPP_BUILTIN_FUNCS: frozenset[str] = frozenset(
    {
        "sizeof", "alignof", "decltype", "typeid", "static_assert",
        "static_cast", "dynamic_cast", "reinterpret_cast", "const_cast",
        "assert", "abort", "exit", "atexit", "malloc", "calloc", "realloc", "free",
        "memcpy", "memmove", "memset", "memcmp", "strlen", "strcmp", "strncmp",
        "strcpy", "strncpy", "strcat", "sprintf", "snprintf", "printf", "fprintf",
        "scanf", "sscanf", "puts", "fputs", "fopen", "fclose", "fread", "fwrite",
        "abs", "fabs", "labs", "llabs", "sin", "cos", "tan", "asin", "acos",
        "atan", "atan2", "sinh", "cosh", "tanh", "exp", "log", "log10", "log2",
        "pow", "sqrt", "cbrt", "hypot", "ceil", "floor", "round", "trunc", "fmod",
        "isnan", "isinf", "isfinite", "min", "max", "clamp", "swap", "move",
        "forward", "make_unique", "make_shared", "make_pair", "make_tuple",
        "tie", "ref", "cref", "bind", "begin", "end", "distance", "advance",
        "sort", "stable_sort", "find", "find_if", "count", "count_if", "copy",
        "copy_if", "fill", "transform", "remove", "remove_if", "unique",
        "lower_bound", "upper_bound", "binary_search", "accumulate",
        "to_string", "stoi", "stol", "stoul", "stod", "stof", "atoi", "atof",
        "toupper", "tolower", "isdigit", "isalpha", "isalnum", "isspace",
        "EXPECT_EQ", "EXPECT_NE", "EXPECT_LT", "EXPECT_LE", "EXPECT_GT", "EXPECT_GE",
        "EXPECT_TRUE", "EXPECT_FALSE", "EXPECT_NEAR", "EXPECT_DOUBLE_EQ", "EXPECT_FLOAT_EQ",
        "EXPECT_STREQ", "EXPECT_THROW", "EXPECT_NO_THROW",
        "ASSERT_EQ", "ASSERT_NE", "ASSERT_LT", "ASSERT_LE", "ASSERT_GT", "ASSERT_GE",
        "ASSERT_TRUE", "ASSERT_FALSE", "ASSERT_NEAR", "ASSERT_THROW", "ASSERT_NO_THROW",
        "TEST", "TEST_F", "TEST_P", "TYPED_TEST", "Q_UNUSED", "Q_ASSERT",
        "tr", "connect", "disconnect", "emit",
    }
)


@dataclass(frozen=True)
class _MethodEntry:
    node_id: str
    param_count: int
    is_virtual: bool
    return_type: str | None


@dataclass(frozen=True)
class _FuncEntry:
    node_id: str
    file_path: str
    namespace: str
    param_count: int
    return_type: str | None


@dataclass(frozen=True)
class ResolvedCppRepo:
    nodes: tuple[NodeRecord, ...]
    edges: tuple[EdgeRecord, ...]
    unresolved: tuple[UnresolvedRecord, ...]
    notes: tuple[NoteRecord, ...]
    files: tuple[FileRecord, ...]
    parsed_docs: dict[str, ParsedDocstring]
    scope_to_node_id: dict[tuple[str, str], str]
    class_by_qual: dict[str, tuple[str, ...]]
    class_by_short: dict[str, tuple[str, ...]]


class _CppRepoResolver:
    def __init__(
        self,
        repo_root: Path,
        facts_by_path: dict[str, CppFileFacts],
        config: CodeKeelConfig,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.facts_by_path = facts_by_path
        self.config = config
        self.known_files: set[str] = set(facts_by_path)

        self.nodes: list[NodeRecord] = []
        self.node_by_id: dict[str, NodeRecord] = {}
        self.edges: list[EdgeRecord] = []
        self.unresolved: list[UnresolvedRecord] = []
        self.notes: list[NoteRecord] = []
        self.files: list[FileRecord] = []
        self.parsed_docs: dict[str, ParsedDocstring] = {}

        # Include resolution tables
        self.file_subsystem: dict[str, str] = {}
        self.by_basename: dict[str, list[str]] = {}
        self.by_inc_rel: dict[str, list[str]] = {}
        self.file_includes: dict[str, set[str]] = {}
        self._trans_includes_cache: dict[str, frozenset[str]] = {}
        self._visible_fwd_decls_cache: dict[str, frozenset[str]] = {}

        # Symbol indices
        self.class_by_qual: dict[str, list[str]] = {}
        self.class_by_short: dict[str, list[str]] = {}
        self.class_file: dict[str, str] = {}
        self.class_qual: dict[str, str] = {}
        self.class_ns: dict[str, str] = {}
        self.class_fields: dict[str, dict[str, str]] = {}
        self.class_bases_raw: dict[str, tuple[str, ...]] = {}
        self.class_bases: dict[str, list[str]] = {}
        self.base_chains: dict[str, tuple[str, ...]] = {}
        self.derived_classes: dict[str, set[str]] = {}
        self._overrider_cache: dict[tuple[str, str], tuple[str, ...]] = {}

        # Methods and free functions
        self.class_methods: dict[str, dict[str, list[_MethodEntry]]] = {}
        self.file_free_funcs: dict[str, dict[str, list[_FuncEntry]]] = {}
        self.ns_free_funcs: dict[str, list[_FuncEntry]] = {}
        self.all_method_nodes_by_name: dict[str, list[str]] = {}

        # Mapping from (rel_path, extracted_sym.qualname) -> canonical node_id + metadata
        self.scope_to_node_id: dict[tuple[str, str], str] = {}
        self.scope_to_enclosing_cls: dict[tuple[str, str], str | None] = {}
        self.scope_to_sym: dict[tuple[str, str], CppSymbolFact] = {}

    def resolve(self) -> ResolvedCppRepo:
        self._build_include_tables()
        self._emit_file_nodes_and_includes()
        self._emit_classes_and_types()
        self._resolve_inheritance()
        self._unify_and_emit_callables()
        self._resolve_type_refs()
        self._resolve_calls()
        self._resolve_note_edges()

        return ResolvedCppRepo(
            nodes=tuple(self.nodes),
            edges=tuple(self.edges),
            unresolved=tuple(self.unresolved),
            notes=tuple(self.notes),
            files=tuple(self.files),
            parsed_docs=self.parsed_docs,
            scope_to_node_id=self.scope_to_node_id,
            class_by_qual={k: tuple(v) for k, v in self.class_by_qual.items()},
            class_by_short={k: tuple(v) for k, v in self.class_by_short.items()},
        )

    def _add_node(self, node: NodeRecord) -> None:
        if node.id not in self.node_by_id:
            self.node_by_id[node.id] = node
            self.nodes.append(node)

    def _build_include_tables(self) -> None:
        for rel in sorted(self.known_files):
            sub = self.config.path_to_subsystem(rel) or "unassigned"
            self.file_subsystem[rel] = sub
            p = PurePosixPath(rel)
            self.by_basename.setdefault(p.name, []).append(rel)

            parts = p.parts
            # Register paths relative to `/source/` or `/include/` directories
            for idx, part in enumerate(parts[:-1]):
                if part in ("source", "include"):
                    suffix = "/".join(parts[idx + 1 :])
                    self.by_inc_rel.setdefault(suffix, []).append(rel)
            # Also register 2-segment suffix `dir/file.hpp`
            if len(parts) >= 2:
                two = f"{parts[-2]}/{parts[-1]}"
                lst = self.by_inc_rel.setdefault(two, [])
                if rel not in lst:
                    lst.append(rel)

    def _disambiguate_file(self, importer: str, candidates: list[str]) -> str | None:
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        imp_dir = PurePosixPath(importer).parent.as_posix()
        same_dir = [c for c in candidates if PurePosixPath(c).parent.as_posix() == imp_dir]
        if len(same_dir) == 1:
            return same_dir[0]
        imp_sub = self.file_subsystem.get(importer, "")
        same_sub = [c for c in candidates if self.file_subsystem.get(c, "") == imp_sub]
        if len(same_sub) == 1:
            return same_sub[0]
        imp_top = importer.split("/", 1)[0]
        same_top = [c for c in candidates if c.split("/", 1)[0] == imp_top]
        if len(same_top) == 1:
            return same_top[0]
        return None

    def _resolve_include(self, importer: str, target: str) -> str | None:
        inc = target.replace("\\", "/").strip()
        if not inc:
            return None
        # 1. Relative to importer's directory
        imp_dir = PurePosixPath(importer).parent.as_posix()
        joined = inc if imp_dir in ("", ".") else f"{imp_dir}/{inc}"
        norm = normalize_rel_path(posixpath.normpath(joined))
        if not norm.startswith("..") and norm in self.known_files:
            return norm
        # 2. Exact repo-relative match
        norm_inc = normalize_rel_path(inc)
        if norm_inc in self.known_files:
            return norm_inc
        # 3. Relative to `source/` or `include/` root
        if norm_inc in self.by_inc_rel:
            found = self._disambiguate_file(importer, self.by_inc_rel[norm_inc])
            if found is not None:
                return found
        # 4. Basename match (AFSIM adds module `source/` dirs to CMake include paths)
        if "/" not in norm_inc and norm_inc in self.by_basename:
            return self._disambiguate_file(importer, self.by_basename[norm_inc])
        return None

    def _emit_file_nodes_and_includes(self) -> None:
        need_unassigned = False
        for rel in sorted(self.known_files):
            facts = self.facts_by_path[rel]
            sub = self.file_subsystem[rel]
            if sub == "unassigned":
                need_unassigned = True
            self.files.append(FileRecord(path=rel, sha=facts.sha, parse_error=facts.parse_error))
            self._add_node(
                NodeRecord(
                    id=rel,
                    parent=sub,
                    level=2,
                    kind="file",
                    lang="cpp",
                    path=rel,
                    line_start=1,
                    line_end=max(1, facts.line_count),
                    name=PurePosixPath(rel).name,
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="",
                    summary_source="none",
                )
            )
            inc_set: set[str] = set()
            seen_inc: set[tuple[str, int]] = set()
            for inc in facts.includes:
                dst = self._resolve_include(rel, inc.target)
                if dst is not None and dst != rel:
                    inc_set.add(dst)
                    key = (dst, inc.line)
                    if key not in seen_inc:
                        seen_inc.add(key)
                        self.edges.append(
                            EdgeRecord(
                                src=rel,
                                dst=dst,
                                kind="import",
                                confidence=CONFIDENCE_CERTAIN,
                                path=rel,
                                line=inc.line,
                                via="",
                            )
                        )
            self.file_includes[rel] = inc_set

        if need_unassigned:
            self._add_node(
                NodeRecord(
                    id="zone:unassigned",
                    parent=None,
                    level=0,
                    kind="zone",
                    lang="config",
                    path="",
                    line_start=0,
                    line_end=0,
                    name="unassigned",
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="未在 codekeel.yaml 中分配子系统的文件",
                    summary_source="none",
                )
            )
            self._add_node(
                NodeRecord(
                    id="unassigned",
                    parent="zone:unassigned",
                    level=1,
                    kind="subsystem",
                    lang="config",
                    path="",
                    line_start=0,
                    line_end=0,
                    name="unassigned",
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="未在 codekeel.yaml 中分配子系统的文件",
                    summary_source="none",
                )
            )

    def _emit_classes_and_types(self) -> None:
        for rel in sorted(self.known_files):
            facts = self.facts_by_path[rel]
            for sym in facts.symbols:
                if sym.kind not in ("class", "type"):
                    continue
                nid = f"{rel}::{sym.qualname}"
                parsed = parse_cppdoc(nid, sym.doc_raw, sym.doc_line or sym.line_start)
                self.parsed_docs[nid] = parsed
                self.notes.extend(parsed.notes)
                self._add_node(
                    NodeRecord(
                        id=nid,
                        parent=rel,
                        level=3,
                        kind=sym.kind,
                        lang="cpp",
                        path=rel,
                        line_start=sym.line_start,
                        line_end=sym.line_end,
                        name=sym.name,
                        signature=sym.signature,
                        is_public=sym.is_public,
                        is_planned=0,
                        summary=parsed.summary,
                        summary_source=parsed.summary_source,
                    )
                )
                self.scope_to_node_id[(rel, sym.qualname)] = nid
                self.scope_to_sym[(rel, sym.qualname)] = sym
                if sym.kind == "class":
                    self.class_by_qual.setdefault(sym.qualname, []).append(nid)
                    self.class_by_short.setdefault(sym.name, []).append(nid)
                    self.class_file[nid] = rel
                    self.class_qual[nid] = sym.qualname
                    self.class_ns[nid] = sym.namespace
                    self.class_fields[nid] = dict(sym.field_types)
                    self.class_bases_raw[nid] = sym.bases
                else:
                    # Also index type aliases/enums for use_type resolution
                    self.class_by_qual.setdefault(sym.qualname, []).append(nid)
                    self.class_by_short.setdefault(sym.name, []).append(nid)
                    self.class_file[nid] = rel
                    self.class_qual[nid] = sym.qualname
                    self.class_ns[nid] = sym.namespace

    def _transitive_includes(self, rel_path: str) -> frozenset[str]:
        """Return transitive `#include` closure of `rel_path` (cached, cycle-safe)."""
        cached = self._trans_includes_cache.get(rel_path)
        if cached is not None:
            return cached
        visited: set[str] = set()
        q: deque[str] = deque(self.file_includes.get(rel_path, ()))
        while q:
            cur = q.popleft()
            if cur in visited:
                continue
            visited.add(cur)
            sub_cached = self._trans_includes_cache.get(cur)
            if sub_cached is not None:
                visited.update(sub_cached)
                continue
            for nxt in self.file_includes.get(cur, ()):
                if nxt not in visited:
                    q.append(nxt)
        res = frozenset(visited)
        self._trans_includes_cache[rel_path] = res
        return res

    def _visible_forward_decls(self, rel_path: str) -> frozenset[str]:
        """Return forward-declared class names visible in `rel_path` or its transitive includes."""
        cached = self._visible_fwd_decls_cache.get(rel_path)
        if cached is not None:
            return cached
        fwds: set[str] = set(self.facts_by_path[rel_path].forward_decls)
        for inc in self._transitive_includes(rel_path):
            f = self.facts_by_path.get(inc)
            if f is not None and f.forward_decls:
                fwds.update(f.forward_decls)
        res = frozenset(fwds)
        self._visible_fwd_decls_cache[rel_path] = res
        return res

    def _resolve_class_name(
        self,
        from_file: str,
        raw_name: str,
        active_ns: str = "",
    ) -> str | None:
        """Resolve a C++ class/type name strictly within C++ visibility rules.

        For unqualified bare names (`Data`, `Configuration`), strictly scopes lookup to:
        1. `from_file` and its `#include` closure (checking enclosing namespace prefixes first),
        2. Namespace-scoped forward declarations visible in `from_file` or its `#include` closure.
        Never falls back to repo-wide short-name or unrelated global-namespace matches when an
        unqualified name is not in the file's `#include` closure or matching namespace forward decl.
        """
        name = raw_name.strip().lstrip(":")
        if not name:
            return None

        direct_incs = self.file_includes.get(from_file, set())
        trans_incs = self._transitive_includes(from_file)

        def _pick_in_closure(cands: list[str]) -> str | None:
            if not cands:
                return None
            same_file = [c for c in cands if self.class_file.get(c) == from_file]
            if len(same_file) == 1:
                return same_file[0]
            if direct_incs:
                in_direct = [c for c in cands if self.class_file.get(c) in direct_incs]
                if len(in_direct) == 1:
                    return in_direct[0]
            if trans_incs:
                in_trans = [c for c in cands if self.class_file.get(c) in trans_incs]
                if len(in_trans) == 1:
                    return in_trans[0]
                if len(in_trans) > 1:
                    sub = self.file_subsystem.get(from_file, "")
                    same_sub_t = [
                        c for c in in_trans if self.file_subsystem.get(self.class_file.get(c, ""), "") == sub
                    ]
                    if len(same_sub_t) == 1:
                        return same_sub_t[0]
                    hdrs_t = [
                        c for c in (same_sub_t or in_trans) if self.facts_by_path[self.class_file[c]].is_header
                    ]
                    if len(hdrs_t) == 1:
                        return hdrs_t[0]
            return None

        # Build enclosing namespace lookup sequence (innermost -> outermost -> global)
        qualified_probes: list[str] = []
        if active_ns and "::" not in name:
            parts = active_ns.split("::")
            for k in range(len(parts), 0, -1):
                qualified_probes.append("::".join(parts[:k]) + "::" + name)
        qualified_probes.append(name)

        # 1. Search strictly inside `from_file` + `#include` closure first (namespace-scoped)
        for qname in qualified_probes:
            cands = self.class_by_qual.get(qname)
            if cands:
                hit = _pick_in_closure(cands)
                if hit is not None:
                    return hit

        if "::" not in name and name in self.class_by_short:
            # Allow short-name match ONLY inside the `#include` closure (e.g. `using namespace` in header)
            hit = _pick_in_closure(self.class_by_short[name])
            if hit is not None:
                return hit

        # 2. Explicitly forward-declared in `from_file` or its `#include` closure:
        #    match the innermost namespace prefix that actually has a forward declaration,
        #    preventing `namespace wkf::bm { struct Configuration; }` from matching `::Configuration`.
        fwds = self._visible_forward_decls(from_file)
        for qname in qualified_probes:
            if qname not in fwds:
                continue
            cands = self.class_by_qual.get(qname, [])
            if len(cands) == 1:
                return cands[0]
            if len(cands) > 1:
                hdrs_f = [c for c in cands if self.facts_by_path[self.class_file[c]].is_header]
                if len(hdrs_f) == 1:
                    return hdrs_f[0]
            # Forward declaration was explicitly scoped to `qname` (e.g. `wkf::bm::Configuration`)
            # and no definition with that qualified name exists — stop instead of falling back to global!
            return None

        # 3. Explicit namespace-qualified name (e.g. `ut::OrbitalState`, `wsf::cyber::Attack`):
        #    allow unique repo match even if an intermediate include was via external/generated header.
        if "::" in name:
            cands = self.class_by_qual.get(name, [])
            if len(cands) == 1:
                return cands[0]

        return None

    def _resolve_inheritance(self) -> None:
        for cls_id, raw_bases in self.class_bases_raw.items():
            cls_file = self.class_file[cls_id]
            cls_ns = self.class_ns.get(cls_id, "")
            cls_node = self.node_by_id[cls_id]
            resolved_bases: list[str] = []
            for rb in raw_bases:
                base_id = self._resolve_class_name(cls_file, rb, cls_ns)
                if base_id is not None and base_id != cls_id and base_id not in resolved_bases:
                    resolved_bases.append(base_id)
                    self.edges.append(
                        EdgeRecord(
                            src=cls_id,
                            dst=base_id,
                            kind="inherit",
                            confidence=CONFIDENCE_CERTAIN,
                            path=cls_file,
                            line=cls_node.line_start,
                            via="",
                        )
                    )
            self.class_bases[cls_id] = resolved_bases

        # Build transitive base_chains and derived_classes
        for cls_id in self.class_bases_raw:
            chain: list[str] = []
            seen: set[str] = {cls_id}
            q: deque[str] = deque(self.class_bases.get(cls_id, ()))
            while q:
                b = q.popleft()
                if b in seen:
                    continue
                seen.add(b)
                chain.append(b)
                self.derived_classes.setdefault(b, set()).add(cls_id)
                for nb in self.class_bases.get(b, ()):
                    if nb not in seen:
                        q.append(nb)
            self.base_chains[cls_id] = tuple(chain)

    def _unify_and_emit_callables(self) -> None:
        """Unify `.hpp` declarations with `.cpp` implementations so each method/function has one canonical node."""
        # Collect header method declarations keyed by (cls_id, method_name)
        hdr_method_decls: dict[tuple[str, str], list[tuple[str, CppSymbolFact]]] = {}
        inline_or_local_methods: list[tuple[str, str, CppSymbolFact]] = []  # (rel_path, cls_id, sym)
        out_of_line_methods: list[tuple[str, CppSymbolFact]] = []  # (rel_path, sym)

        hdr_func_decls: dict[tuple[str, str], list[tuple[str, CppSymbolFact]]] = {}  # (ns, name) -> [(rel, sym)]
        func_defs: list[tuple[str, CppSymbolFact]] = []

        for rel in sorted(self.known_files):
            facts = self.facts_by_path[rel]
            for sym in facts.symbols:
                if sym.kind == "method":
                    if sym.parent_qualname and (rel, sym.parent_qualname) in self.scope_to_node_id:
                        cls_id = self.scope_to_node_id[(rel, sym.parent_qualname)]
                        if sym.is_definition:
                            inline_or_local_methods.append((rel, cls_id, sym))
                        else:
                            hdr_method_decls.setdefault((cls_id, sym.name), []).append((rel, sym))
                    elif sym.is_definition and sym.owner_class:
                        out_of_line_methods.append((rel, sym))
                elif sym.kind == "function":
                    if sym.is_definition:
                        func_defs.append((rel, sym))
                    else:
                        hdr_func_decls.setdefault((sym.namespace, sym.name), []).append((rel, sym))

        consumed_hdr_methods: set[tuple[str, str]] = set()  # (hdr_path, sym.qualname)
        consumed_hdr_funcs: set[tuple[str, str]] = set()
        used_method_ids: dict[str, int] = {}

        def _alloc_node_id(base_id: str) -> str:
            cnt = used_method_ids.get(base_id, 0)
            used_method_ids[base_id] = cnt + 1
            return base_id if cnt == 0 else f"{base_id}#{cnt + 1}"

        # 1. Emit out-of-line method definitions anchored on `.cpp`, inheriting header visibility/virtual/docs
        for cpp_path, sym in out_of_line_methods:
            assert sym.owner_class is not None
            cls_id = self._resolve_class_name(cpp_path, sym.owner_class, sym.namespace)
            matched_decl: tuple[str, CppSymbolFact] | None = None
            if cls_id is not None:
                decl_list = hdr_method_decls.get((cls_id, sym.name), [])
                avail = [(hp, ds) for hp, ds in decl_list if (hp, ds.qualname) not in consumed_hdr_methods]
                if len(avail) == 1:
                    matched_decl = avail[0]
                elif len(avail) > 1:
                    # Match by exact parameter count first
                    same_arity = [item for item in avail if len(item[1].params) == len(sym.params)]
                    if same_arity:
                        matched_decl = same_arity[0]
                    else:
                        matched_decl = avail[0]
                if matched_decl is not None:
                    consumed_hdr_methods.add((matched_decl[0], matched_decl[1].qualname))

            is_pub = sym.is_public
            is_virt = sym.is_virtual
            doc_raw = sym.doc_raw
            doc_line = sym.doc_line or sym.line_start
            ret_type = sym.return_type
            sig = sym.signature
            if matched_decl is not None:
                _, ds = matched_decl
                is_pub = ds.is_public
                is_virt = is_virt or ds.is_virtual
                if not doc_raw and ds.doc_raw:
                    doc_raw = ds.doc_raw
                    doc_line = ds.doc_line or ds.line_start
                if not ret_type and ds.return_type:
                    ret_type = ds.return_type

            cls_qual = self.class_qual[cls_id] if cls_id is not None else sym.owner_class
            base_nid = f"{cpp_path}::{cls_qual}.{sym.name}"
            nid = _alloc_node_id(base_nid)
            parent_id = cls_id if cls_id is not None else cpp_path
            level = 4 if cls_id is not None else 3

            parsed = parse_cppdoc(nid, doc_raw, doc_line)
            self.parsed_docs[nid] = parsed
            self.notes.extend(parsed.notes)
            self._add_node(
                NodeRecord(
                    id=nid,
                    parent=parent_id,
                    level=level,
                    kind="method",
                    lang="cpp",
                    path=cpp_path,
                    line_start=sym.line_start,
                    line_end=sym.line_end,
                    name=sym.name,
                    signature=sig,
                    is_public=is_pub,
                    is_planned=0,
                    summary=parsed.summary,
                    summary_source=parsed.summary_source,
                )
            )
            self.scope_to_node_id[(cpp_path, sym.qualname)] = nid
            self.scope_to_enclosing_cls[(cpp_path, sym.qualname)] = cls_id
            self.scope_to_sym[(cpp_path, sym.qualname)] = sym
            if matched_decl is not None:
                # Also map the header decl qualname -> canonical `.cpp` node
                self.scope_to_node_id[(matched_decl[0], matched_decl[1].qualname)] = nid
            if cls_id is not None:
                entry = _MethodEntry(nid, len(sym.params), is_virt, ret_type)
                self.class_methods.setdefault(cls_id, {}).setdefault(sym.name, []).append(entry)
                self.all_method_nodes_by_name.setdefault(sym.name, []).append(nid)

        # 2. Emit inline / in-class method definitions (in `.hpp` or `.cpp` local classes)
        for rel, cls_id, sym in inline_or_local_methods:
            cls_qual = self.class_qual[cls_id]
            nid = _alloc_node_id(f"{rel}::{cls_qual}.{sym.name}")
            parsed = parse_cppdoc(nid, sym.doc_raw, sym.doc_line or sym.line_start)
            self.parsed_docs[nid] = parsed
            self.notes.extend(parsed.notes)
            self._add_node(
                NodeRecord(
                    id=nid,
                    parent=cls_id,
                    level=4,
                    kind="method",
                    lang="cpp",
                    path=rel,
                    line_start=sym.line_start,
                    line_end=sym.line_end,
                    name=sym.name,
                    signature=sym.signature,
                    is_public=sym.is_public,
                    is_planned=0,
                    summary=parsed.summary,
                    summary_source=parsed.summary_source,
                )
            )
            self.scope_to_node_id[(rel, sym.qualname)] = nid
            self.scope_to_enclosing_cls[(rel, sym.qualname)] = cls_id
            self.scope_to_sym[(rel, sym.qualname)] = sym
            entry = _MethodEntry(nid, len(sym.params), sym.is_virtual, sym.return_type)
            self.class_methods.setdefault(cls_id, {}).setdefault(sym.name, []).append(entry)
            self.all_method_nodes_by_name.setdefault(sym.name, []).append(nid)

        # 3. Emit remaining unconsumed header method declarations (pure virtual `= 0` or external impl)
        for (cls_id, _mname), decl_list in hdr_method_decls.items():
            cls_qual = self.class_qual[cls_id]
            for hp, sym in decl_list:
                if (hp, sym.qualname) in consumed_hdr_methods:
                    continue
                nid = _alloc_node_id(f"{hp}::{cls_qual}.{sym.name}")
                parsed = parse_cppdoc(nid, sym.doc_raw, sym.doc_line or sym.line_start)
                self.parsed_docs[nid] = parsed
                self.notes.extend(parsed.notes)
                self._add_node(
                    NodeRecord(
                        id=nid,
                        parent=cls_id,
                        level=4,
                        kind="method",
                        lang="cpp",
                        path=hp,
                        line_start=sym.line_start,
                        line_end=sym.line_end,
                        name=sym.name,
                        signature=sym.signature,
                        is_public=sym.is_public,
                        is_planned=0,
                        summary=parsed.summary,
                        summary_source=parsed.summary_source,
                    )
                )
                self.scope_to_node_id[(hp, sym.qualname)] = nid
                self.scope_to_enclosing_cls[(hp, sym.qualname)] = cls_id
                self.scope_to_sym[(hp, sym.qualname)] = sym
                entry = _MethodEntry(nid, len(sym.params), sym.is_virtual, sym.return_type)
                self.class_methods.setdefault(cls_id, {}).setdefault(sym.name, []).append(entry)
                self.all_method_nodes_by_name.setdefault(sym.name, []).append(nid)

        # 4. Emit free function definitions (unifying with `.hpp` declarations)
        for rel, sym in func_defs:
            matched_fdecl: tuple[str, CppSymbolFact] | None = None
            if not sym.is_static and not sym.in_anon_ns:
                cands = hdr_func_decls.get((sym.namespace, sym.name), [])
                incs = self.file_includes.get(rel, set())
                avail = [
                    (hp, ds)
                    for hp, ds in cands
                    if (hp, ds.qualname) not in consumed_hdr_funcs
                    and (hp in incs or self.file_subsystem.get(hp) == self.file_subsystem.get(rel))
                ]
                if avail:
                    same_arity = [item for item in avail if len(item[1].params) == len(sym.params)]
                    matched_fdecl = same_arity[0] if same_arity else avail[0]
                    consumed_hdr_funcs.add((matched_fdecl[0], matched_fdecl[1].qualname))

            is_pub = sym.is_public
            doc_raw = sym.doc_raw
            doc_line = sym.doc_line or sym.line_start
            if matched_fdecl is not None:
                _, ds = matched_fdecl
                is_pub = 1 if ds.is_public else is_pub
                if not doc_raw and ds.doc_raw:
                    doc_raw = ds.doc_raw
                    doc_line = ds.doc_line or ds.line_start

            nid = _alloc_node_id(f"{rel}::{sym.qualname}")
            parsed = parse_cppdoc(nid, doc_raw, doc_line)
            self.parsed_docs[nid] = parsed
            self.notes.extend(parsed.notes)
            self._add_node(
                NodeRecord(
                    id=nid,
                    parent=rel,
                    level=3,
                    kind="function",
                    lang="cpp",
                    path=rel,
                    line_start=sym.line_start,
                    line_end=sym.line_end,
                    name=sym.name,
                    signature=sym.signature,
                    is_public=is_pub,
                    is_planned=0,
                    summary=parsed.summary,
                    summary_source=parsed.summary_source,
                )
            )
            self.scope_to_node_id[(rel, sym.qualname)] = nid
            self.scope_to_enclosing_cls[(rel, sym.qualname)] = None
            self.scope_to_sym[(rel, sym.qualname)] = sym
            fentry = _FuncEntry(nid, rel, sym.namespace, len(sym.params), sym.return_type)
            self.file_free_funcs.setdefault(rel, {}).setdefault(sym.name, []).append(fentry)
            if not sym.is_static and not sym.in_anon_ns:
                fq = f"{sym.namespace}::{sym.name}" if sym.namespace else sym.name
                self.ns_free_funcs.setdefault(fq, []).append(fentry)
            if matched_fdecl is not None:
                hp, ds = matched_fdecl
                self.scope_to_node_id[(hp, ds.qualname)] = nid
                # Also index under header file so callers including the header find the `.cpp` definition!
                self.file_free_funcs.setdefault(hp, {}).setdefault(sym.name, []).append(fentry)

        # 5. Emit unconsumed free function header declarations
        for decl_list in hdr_func_decls.values():
            for hp, sym in decl_list:
                if (hp, sym.qualname) in consumed_hdr_funcs:
                    continue
                nid = _alloc_node_id(f"{hp}::{sym.qualname}")
                parsed = parse_cppdoc(nid, sym.doc_raw, sym.doc_line or sym.line_start)
                self.parsed_docs[nid] = parsed
                self.notes.extend(parsed.notes)
                self._add_node(
                    NodeRecord(
                        id=nid,
                        parent=hp,
                        level=3,
                        kind="function",
                        lang="cpp",
                        path=hp,
                        line_start=sym.line_start,
                        line_end=sym.line_end,
                        name=sym.name,
                        signature=sym.signature,
                        is_public=sym.is_public,
                        is_planned=0,
                        summary=parsed.summary,
                        summary_source=parsed.summary_source,
                    )
                )
                self.scope_to_node_id[(hp, sym.qualname)] = nid
                self.scope_to_enclosing_cls[(hp, sym.qualname)] = None
                self.scope_to_sym[(hp, sym.qualname)] = sym
                fentry = _FuncEntry(nid, hp, sym.namespace, len(sym.params), sym.return_type)
                self.file_free_funcs.setdefault(hp, {}).setdefault(sym.name, []).append(fentry)
                if not sym.is_static and not sym.in_anon_ns:
                    fq = f"{sym.namespace}::{sym.name}" if sym.namespace else sym.name
                    self.ns_free_funcs.setdefault(fq, []).append(fentry)

    def _lookup_method_on_class(
        self,
        cls_id: str,
        method_name: str,
        arg_count: int = -1,
    ) -> _MethodEntry | None:
        """Look up `method_name` on `cls_id` or its single unambiguous base chain."""
        # Check class itself first
        own = self.class_methods.get(cls_id, {}).get(method_name)
        if own:
            return self._pick_method_overload(own, arg_count)
        # Walk base chain (stop at first ancestor level that defines method_name)
        for base_id in self.base_chains.get(cls_id, ()):
            bm = self.class_methods.get(base_id, {}).get(method_name)
            if bm:
                return self._pick_method_overload(bm, arg_count)
        return None

    def _pick_method_overload(self, entries: list[_MethodEntry], arg_count: int) -> _MethodEntry:
        if len(entries) == 1 or arg_count < 0:
            return entries[0]
        exact = [e for e in entries if e.param_count == arg_count]
        return exact[0] if exact else entries[0]

    def _pick_func_overload(self, entries: list[_FuncEntry], arg_count: int) -> _FuncEntry | None:
        if len(entries) == 1:
            return entries[0]
        if arg_count >= 0:
            exact = [e for e in entries if e.param_count == arg_count]
            if len(exact) == 1:
                return exact[0]
        # Multiple overloads in the same file -> pick first if all in same file
        files = {e.file_path for e in entries}
        if len(files) == 1:
            return entries[0]
        return None

    def _overriders_for(self, cls_id: str, method_name: str) -> tuple[str, ...]:
        """Return overriding subclass method node IDs for virtual dispatch on `cls_id::method_name`."""
        key = (cls_id, method_name)
        cached = self._overrider_cache.get(key)
        if cached is not None:
            return cached

        derived = self.derived_classes.get(cls_id)
        if not derived:
            self._overrider_cache[key] = ()
            return ()

        base_entry = self._lookup_method_on_class(cls_id, method_name)
        base_is_virt = base_entry.is_virtual if base_entry is not None else False
        overriders: list[str] = []
        for sub_id in sorted(derived):
            sub_entries = self.class_methods.get(sub_id, {}).get(method_name)
            if not sub_entries:
                continue
            for se in sub_entries:
                if base_is_virt or se.is_virtual:
                    overriders.append(se.node_id)
                    break

        res = tuple(overriders)
        self._overrider_cache[key] = res
        return res

    def _lookup_field_type(self, cls_id: str, field_name: str) -> str | None:
        ft = self.class_fields.get(cls_id, {}).get(field_name)
        if ft:
            return ft
        for base_id in self.base_chains.get(cls_id, ()):
            ft = self.class_fields.get(base_id, {}).get(field_name)
            if ft:
                return ft
        return None

    def _resolve_type_refs(self) -> None:
        for rel in sorted(self.known_files):
            facts = self.facts_by_path[rel]
            seen: set[tuple[str, str]] = set()
            for ref in facts.type_refs:
                src_id = self.scope_to_node_id.get((rel, ref.scope_qualname))
                if src_id is None:
                    continue
                sym = self.scope_to_sym.get((rel, ref.scope_qualname))
                ns = sym.namespace if sym is not None else ""
                dst_id = self._resolve_class_name(rel, ref.name, ns)
                if dst_id is None or dst_id == src_id:
                    continue
                pair = (src_id, dst_id)
                if pair in seen:
                    continue
                seen.add(pair)
                self.edges.append(
                    EdgeRecord(
                        src=src_id,
                        dst=dst_id,
                        kind="use_type",
                        confidence=CONFIDENCE_CERTAIN,
                        path=rel,
                        line=ref.line,
                        via="",
                    )
                )

    def _resolve_init_call_return_type(
        self,
        rel_path: str,
        init_call: str,
        enclosing_cls_id: str | None,
        active_ns: str,
    ) -> str | None:
        """Resolve return type of a simple call like `GetPlatform()` or `WsfFactory::Create()` for `auto`."""
        if "::" in init_call:
            qual, meth = init_call.rsplit("::", 1)
            cls_id = self._resolve_class_name(rel_path, qual, active_ns)
            if cls_id is not None:
                entry = self._lookup_method_on_class(cls_id, meth)
                if entry is not None:
                    return entry.return_type
            fentries = self.ns_free_funcs.get(init_call)
            if fentries and len(fentries) == 1:
                return fentries[0].return_type
            return None

        if enclosing_cls_id is not None:
            entry = self._lookup_method_on_class(enclosing_cls_id, init_call)
            if entry is not None:
                return entry.return_type

        local_f = self.file_free_funcs.get(rel_path, {}).get(init_call)
        if local_f and len(local_f) == 1:
            return local_f[0].return_type
        for inc in self.file_includes.get(rel_path, ()):
            inc_f = self.file_free_funcs.get(inc, {}).get(init_call)
            if inc_f and len(inc_f) == 1:
                return inc_f[0].return_type
        return None

    def _emit_unresolved_method(
        self,
        src_id: str,
        rel_path: str,
        callee: str,
        method: str,
        line: int,
    ) -> None:
        if method in CPP_COMMON_METHOD_NAMES:
            self.unresolved.append(
                UnresolvedRecord(
                    src=src_id,
                    called_name=callee,
                    path=rel_path,
                    line=line,
                    reason=REASON_COMMON_NAME,
                    candidates="[]",
                )
            )
            return
        cands = self.all_method_nodes_by_name.get(method)
        if cands:
            self.unresolved.append(
                UnresolvedRecord(
                    src=src_id,
                    called_name=callee,
                    path=rel_path,
                    line=line,
                    reason=REASON_CANDIDATE,
                    candidates=json.dumps(cands[:8], ensure_ascii=False),
                )
            )

    def _resolve_calls(self) -> None:
        for rel in sorted(self.known_files):
            facts = self.facts_by_path[rel]
            incs = self.file_includes.get(rel, set())
            for call in facts.calls:
                if not call.scope_qualname:
                    continue
                src_id = self.scope_to_node_id.get((rel, call.scope_qualname))
                if src_id is None:
                    continue
                scope_sym = self.scope_to_sym.get((rel, call.scope_qualname))
                enclosing_cls = self.scope_to_enclosing_cls.get((rel, call.scope_qualname))
                active_ns = scope_sym.namespace if scope_sym is not None else ""
                var_types = scope_sym.var_types if scope_sym is not None else {}
                var_init_calls = scope_sym.var_init_calls if scope_sym is not None else {}

                # 1. Dynamic function-pointer / callback call
                if call.kind == "dynamic":
                    self.unresolved.append(
                        UnresolvedRecord(
                            src=src_id,
                            called_name=call.callee,
                            path=rel,
                            line=call.line,
                            reason=REASON_DYNAMIC,
                            candidates="[]",
                        )
                    )
                    continue

                # 2. Qualified call: `BaseClass::Method(...)` or `ns::func(...)` -> static dispatch (`确定`)
                if call.kind == "qualified" and call.qualifier and call.method:
                    qual = call.qualifier.lstrip(":")
                    meth = call.method
                    if qual == "std" or qual.startswith("std::"):
                        continue
                    # 2a. Explicit class scope `ClassName::Method` (non-virtual static dispatch in C++)
                    cls_id = self._resolve_class_name(rel, qual, active_ns)
                    if cls_id is not None:
                        entry = self._lookup_method_on_class(cls_id, meth, call.arg_count)
                        if entry is not None and entry.node_id != src_id:
                            self.edges.append(
                                EdgeRecord(
                                    src=src_id,
                                    dst=entry.node_id,
                                    kind="call",
                                    confidence=CONFIDENCE_CERTAIN,
                                    path=rel,
                                    line=call.line,
                                    via="",
                                )
                            )
                            continue
                    # 2b. Namespace-qualified free function `ns::func(...)`
                    fq_cands: list[str] = [f"{qual}::{meth}"]
                    if active_ns and not qual.startswith(active_ns + "::"):
                        fq_cands.insert(0, f"{active_ns}::{qual}::{meth}")
                    resolved_fn = False
                    for fq in fq_cands:
                        fentries = self.ns_free_funcs.get(fq)
                        if fentries:
                            picked = self._pick_func_overload(fentries, call.arg_count)
                            if picked is not None and picked.node_id != src_id:
                                self.edges.append(
                                    EdgeRecord(
                                        src=src_id,
                                        dst=picked.node_id,
                                        kind="call",
                                        confidence=CONFIDENCE_CERTAIN,
                                        path=rel,
                                        line=call.line,
                                        via="",
                                    )
                                )
                                resolved_fn = True
                                break
                    if resolved_fn:
                        continue
                    continue

                # 3. `this->Method(...)`
                if call.kind == "this_method" and call.method:
                    if enclosing_cls is not None:
                        entry = self._lookup_method_on_class(enclosing_cls, call.method, call.arg_count)
                        if entry is not None:
                            overriders = self._overriders_for(enclosing_cls, call.method)
                            if overriders:
                                cands = [entry.node_id, *overriders[:11]]
                                self.unresolved.append(
                                    UnresolvedRecord(
                                        src=src_id,
                                        called_name=call.callee,
                                        path=rel,
                                        line=call.line,
                                        reason=REASON_CANDIDATE,
                                        candidates=json.dumps(cands, ensure_ascii=False),
                                    )
                                )
                            elif entry.node_id != src_id:
                                self.edges.append(
                                    EdgeRecord(
                                        src=src_id,
                                        dst=entry.node_id,
                                        kind="call",
                                        confidence=CONFIDENCE_CERTAIN,
                                        path=rel,
                                        line=call.line,
                                        via="",
                                    )
                                )
                            continue
                    self._emit_unresolved_method(src_id, rel, call.callee, call.method, call.line)
                    continue

                # 4. Member call: `obj.Method(...)` / `ptr->Method(...)` / `this->mField->Method(...)`
                if call.kind == "member" and call.method:
                    meth = call.method
                    recv = call.receiver
                    raw_type: str | None = None
                    if recv:
                        if recv.startswith("this->") and enclosing_cls is not None:
                            raw_type = self._lookup_field_type(enclosing_cls, recv[6:])
                        elif recv in var_types:
                            raw_type = var_types[recv]
                        elif recv in var_init_calls:
                            raw_type = self._resolve_init_call_return_type(
                                rel, var_init_calls[recv], enclosing_cls, active_ns
                            )
                        elif enclosing_cls is not None:
                            raw_type = self._lookup_field_type(enclosing_cls, recv)

                    if raw_type:
                        target_cls = self._resolve_class_name(rel, raw_type, active_ns)
                        if target_cls is not None:
                            entry = self._lookup_method_on_class(target_cls, meth, call.arg_count)
                            if entry is not None:
                                overriders = self._overriders_for(target_cls, meth)
                                if overriders:
                                    cands = [entry.node_id, *overriders[:11]]
                                    self.unresolved.append(
                                        UnresolvedRecord(
                                            src=src_id,
                                            called_name=call.callee,
                                            path=rel,
                                            line=call.line,
                                            reason=REASON_CANDIDATE,
                                            candidates=json.dumps(cands, ensure_ascii=False),
                                        )
                                    )
                                elif entry.node_id != src_id:
                                    self.edges.append(
                                        EdgeRecord(
                                            src=src_id,
                                            dst=entry.node_id,
                                            kind="call",
                                            confidence=CONFIDENCE_INFERRED,
                                            path=rel,
                                            line=call.line,
                                            via=f"{recv}:{raw_type}",
                                        )
                                    )
                                continue

                    self._emit_unresolved_method(src_id, rel, call.callee, meth, call.line)
                    continue

                # 5. Chained call: `GetPlatform()->GetMover(...)` -> infer receiver type from return type
                if call.kind == "chained_member" and call.receiver_call and call.method:
                    ret_type = self._resolve_init_call_return_type(
                        rel, call.receiver_call, enclosing_cls, active_ns
                    )
                    if ret_type:
                        target_cls = self._resolve_class_name(rel, ret_type, active_ns)
                        if target_cls is not None:
                            entry = self._lookup_method_on_class(target_cls, call.method, call.arg_count)
                            if entry is not None:
                                overriders = self._overriders_for(target_cls, call.method)
                                if overriders:
                                    cands = [entry.node_id, *overriders[:11]]
                                    self.unresolved.append(
                                        UnresolvedRecord(
                                            src=src_id,
                                            called_name=call.callee,
                                            path=rel,
                                            line=call.line,
                                            reason=REASON_CANDIDATE,
                                            candidates=json.dumps(cands, ensure_ascii=False),
                                        )
                                    )
                                elif entry.node_id != src_id:
                                    self.edges.append(
                                        EdgeRecord(
                                            src=src_id,
                                            dst=entry.node_id,
                                            kind="call",
                                            confidence=CONFIDENCE_INFERRED,
                                            path=rel,
                                            line=call.line,
                                            via=f"{call.receiver_call}()->{ret_type}",
                                        )
                                    )
                                continue
                    self._emit_unresolved_method(src_id, rel, call.callee, call.method, call.line)
                    continue

                # 6. Unqualified call `Foo(...)`
                if call.kind == "name":
                    name = call.callee
                    if name in _CPP_BUILTIN_FUNCS or name.startswith(("EXPECT_", "ASSERT_", "UT_", "WSF_")):
                        continue

                    # 6a. Implicit `this->Foo(...)` inside a class method
                    if enclosing_cls is not None:
                        entry = self._lookup_method_on_class(enclosing_cls, name, call.arg_count)
                        if entry is not None:
                            overriders = self._overriders_for(enclosing_cls, name)
                            if overriders:
                                cands = [entry.node_id, *overriders[:11]]
                                self.unresolved.append(
                                    UnresolvedRecord(
                                        src=src_id,
                                        called_name=name,
                                        path=rel,
                                        line=call.line,
                                        reason=REASON_CANDIDATE,
                                        candidates=json.dumps(cands, ensure_ascii=False),
                                    )
                                )
                            elif entry.node_id != src_id:
                                self.edges.append(
                                    EdgeRecord(
                                        src=src_id,
                                        dst=entry.node_id,
                                        kind="call",
                                        confidence=CONFIDENCE_CERTAIN,
                                        path=rel,
                                        line=call.line,
                                        via="",
                                    )
                                )
                            continue

                    # 6b. Same-file free function
                    local_fs = self.file_free_funcs.get(rel, {}).get(name)
                    if local_fs:
                        picked = self._pick_func_overload(local_fs, call.arg_count)
                        if picked is not None and picked.node_id != src_id:
                            self.edges.append(
                                EdgeRecord(
                                    src=src_id,
                                    dst=picked.node_id,
                                    kind="call",
                                    confidence=CONFIDENCE_CERTAIN,
                                    path=rel,
                                    line=call.line,
                                    via="",
                                )
                            )
                            continue

                    # 6c. Free function in directly included headers
                    inc_hits: list[_FuncEntry] = []
                    for inc in incs:
                        hits = self.file_free_funcs.get(inc, {}).get(name)
                        if hits:
                            inc_hits.extend(hits)
                    if inc_hits:
                        picked = self._pick_func_overload(inc_hits, call.arg_count)
                        if picked is not None and picked.node_id != src_id:
                            self.edges.append(
                                EdgeRecord(
                                    src=src_id,
                                    dst=picked.node_id,
                                    kind="call",
                                    confidence=CONFIDENCE_CERTAIN,
                                    path=rel,
                                    line=call.line,
                                    via="",
                                )
                            )
                            continue

                    # 6d. Enclosing namespace free function
                    if active_ns:
                        ns_hits = self.ns_free_funcs.get(f"{active_ns}::{name}")
                        if ns_hits:
                            picked = self._pick_func_overload(ns_hits, call.arg_count)
                            if picked is not None and picked.node_id != src_id:
                                self.edges.append(
                                    EdgeRecord(
                                        src=src_id,
                                        dst=picked.node_id,
                                        kind="call",
                                        confidence=CONFIDENCE_CERTAIN,
                                        path=rel,
                                        line=call.line,
                                        via="",
                                    )
                                )
                                continue

                    # 6e. Function-pointer / lambda local parameter call
                    if name in var_types or name in var_init_calls:
                        self.unresolved.append(
                            UnresolvedRecord(
                                src=src_id,
                                called_name=name,
                                path=rel,
                                line=call.line,
                                reason=REASON_DYNAMIC,
                                candidates="[]",
                            )
                        )
                        continue

    def _resolve_note_edges(self) -> None:
        """Emit declared Effects/Dispatches edges from C++ 4-tag notes."""
        obj_by_name_or_alias: dict[str, str] = {}
        for obj_name, obj in self.config.objects.items():
            obj_by_name_or_alias[obj_name] = obj_name
            for alias in obj.aliases:
                obj_by_name_or_alias[alias] = obj_name

        for node_id, parsed in self.parsed_docs.items():
            file_path = node_id.split("::", 1)[0] if "::" in node_id else node_id
            for eff in parsed.effects:
                if eff.action in ("read", "write"):
                    obj_name = obj_by_name_or_alias.get(eff.target)
                    if obj_name is not None:
                        self.edges.append(
                            EdgeRecord(
                                src=node_id,
                                dst=f"object:{obj_name}",
                                kind=eff.action,
                                confidence=CONFIDENCE_DECLARED,
                                path=file_path,
                                line=eff.line,
                                via="Effects",
                            )
                        )
            for disp in parsed.dispatches:
                for raw_target in disp.targets:
                    dst_id = raw_target if raw_target in self.node_by_id else None
                    if dst_id is None:
                        cand = f"{file_path}::{raw_target}"
                        if cand in self.node_by_id:
                            dst_id = cand
                    if dst_id is not None:
                        self.edges.append(
                            EdgeRecord(
                                src=node_id,
                                dst=dst_id,
                                kind="call",
                                confidence=CONFIDENCE_DECLARED,
                                path=file_path,
                                line=disp.line,
                                via=disp.source,
                            )
                        )


def resolve_cpp_repo(
    repo_root: Path,
    facts_by_path: dict[str, CppFileFacts],
    config: CodeKeelConfig,
) -> ResolvedCppRepo:
    """Resolve all extracted C/C++ files into unified nodes, edges, unresolved calls, and notes."""
    return _CppRepoResolver(repo_root, facts_by_path, config).resolve()
