"""Whole-repository deterministic Python symbol, import, type, and call resolver."""

from __future__ import annotations

import builtins
import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from codekeel.config import CodeKeelConfig
from codekeel.extract.notes import (
    ParsedDocstring,
    diagnose_callable_notes,
    parse_docstring,
)
from codekeel.extract.python import (
    CallFact,
    FileFacts,
    ImportFact,
    RegisteredAliasFact,
    SymbolFact,
)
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

_BUILTINS: frozenset[str] = frozenset(dir(builtins))

_BENIGN_EXTERNAL_BASES: frozenset[str] = frozenset(
    {
        "object",
        "Generic",
        "Protocol",
        "ABC",
        "Enum",
        "IntEnum",
        "StrEnum",
        "Flag",
        "IntFlag",
        "NamedTuple",
        "TypedDict",
        "Exception",
        "BaseException",
        "ValueError",
        "TypeError",
        "RuntimeError",
        "KeyError",
        "LookupError",
        "OSError",
    }
)

_BUILTIN_TYPE_NAMES: frozenset[str] = frozenset(
    {
        "int",
        "float",
        "str",
        "bytes",
        "bytearray",
        "bool",
        "list",
        "dict",
        "set",
        "frozenset",
        "tuple",
        "object",
        "type",
        "slice",
        "range",
        "memoryview",
        "complex",
        "None",
        "Any",
        "Path",
        "PurePath",
        "PurePosixPath",
        "PosixPath",
        "Pattern",
        "Match",
        "TextIO",
        "BinaryIO",
        "IO",
    }
)

_BUILTIN_CONTAINER_ABCS: frozenset[str] = frozenset({"Sequence", "Mapping", "Iterable", "Iterator"})

# Standard Python builtin container/string/path/dict/list/set/IO method names (Section 3.4).
BUILTIN_COMMON_METHOD_NAMES: frozenset[str] = frozenset(
    {
        # dict / mapping
        "get",
        "keys",
        "values",
        "items",
        "pop",
        "popitem",
        "setdefault",
        "update",
        "clear",
        "copy",
        "fromkeys",
        # list / sequence / set
        "append",
        "extend",
        "insert",
        "remove",
        "reverse",
        "sort",
        "index",
        "count",
        "add",
        "discard",
        "union",
        "intersection",
        "difference",
        "symmetric_difference",
        "issubset",
        "issuperset",
        "isdisjoint",
        # str / bytes
        "split",
        "rsplit",
        "splitlines",
        "join",
        "strip",
        "lstrip",
        "rstrip",
        "replace",
        "find",
        "rfind",
        "startswith",
        "endswith",
        "lower",
        "upper",
        "title",
        "capitalize",
        "casefold",
        "swapcase",
        "format",
        "format_map",
        "encode",
        "decode",
        "partition",
        "rpartition",
        "removeprefix",
        "removesuffix",
        "isdigit",
        "isalpha",
        "isalnum",
        "isspace",
        "islower",
        "isupper",
        "isnumeric",
        "zfill",
        "center",
        "ljust",
        "rjust",
        "expandtabs",
        "translate",
        "maketrans",
        # file / IO / pathlib
        "read",
        "readline",
        "readlines",
        "write",
        "writelines",
        "flush",
        "close",
        "seek",
        "tell",
        "truncate",
        "fileno",
        "isatty",
        "exists",
        "is_file",
        "is_dir",
        "mkdir",
        "rmdir",
        "unlink",
        "rename",
        "resolve",
        "relative_to",
        "with_name",
        "with_suffix",
        "glob",
        "rglob",
        "iterdir",
        "open",
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "stat",
        "touch",
        "chmod",
        "as_posix",
    }
)


@dataclass(frozen=True)
class ResolvedRepo:
    nodes: tuple[NodeRecord, ...]
    edges: tuple[EdgeRecord, ...]
    unresolved: tuple[UnresolvedRecord, ...]
    notes: tuple[NoteRecord, ...]
    files: tuple[FileRecord, ...]
    parsed_docs: dict[str, ParsedDocstring] = field(default_factory=dict)


@dataclass(frozen=True)
class _Binding:
    kind: str  # "symbol" | "module" | "external"
    target_id: str  # node_id (symbol or file path) or external module name
    via: str = ""
    is_type_only: bool = False


def _join_via(chain: list[str] | tuple[str, ...]) -> str:
    return " -> ".join(chain)


class _PythonRepoResolver:
    def __init__(self, facts_by_path: dict[str, FileFacts], config: CodeKeelConfig) -> None:
        self.facts_by_path = dict(sorted(facts_by_path.items()))
        self.config = config

        # Module name -> file path (both with and without leading src/ or lib/)
        self.module_to_path: dict[str, str] = {}
        # File path -> subsystem id
        self.file_subsystem: dict[str, str] = {}
        # File path -> top-level symbol name -> node_id
        self.file_defs: dict[str, dict[str, str]] = {}
        # File path -> qualname -> SymbolFact
        self.symbol_facts: dict[str, dict[str, SymbolFact]] = {}
        # node_id -> SymbolFact
        self.node_symbol: dict[str, SymbolFact] = {}
        # node_id -> file_path
        self.node_file: dict[str, str] = {}
        # class_id -> {method_name: method_node_id}
        self.class_methods: dict[str, dict[str, str]] = {}
        # class_id -> list of resolved base class_ids (preserving declaration order)
        self.class_bases: dict[str, list[str]] = {}
        # class_id -> whether an unknown/external non-benign base precedes a repo base
        self.class_has_unknown_base_prefix: dict[str, dict[str, bool]] = {}
        # class_id -> resolved MRO (class_id followed by ancestor repo class_ids)
        self.class_mro: dict[str, list[str]] = {}
        # func_id -> resolved return class_id
        self.func_return_class: dict[str, str] = {}
        # class_id -> {attr_name: class_id | None (None marks conflict/ambiguous)}
        self.class_attr_class: dict[str, dict[str, str | None]] = {}
        # class_id -> set of callable-stored attribute names
        self.class_callable_attrs: dict[str, set[str]] = {}
        # Repo-wide callable-stored attribute names
        self.repo_callable_attrs: set[str] = set()
        # Global method & top-level callable indexes for unresolved candidate reporting
        self.all_methods_by_name: dict[str, list[str]] = {}
        self.all_top_callables_by_name: dict[str, list[str]] = {}
        # File path -> top-level scope bindings (all imports & runtime-only imports)
        self.file_bindings_all: dict[str, dict[str, _Binding]] = {}
        self.file_bindings_runtime: dict[str, dict[str, _Binding]] = {}
        # File path -> star-imported repo file paths
        self.file_star_imports: dict[str, list[str]] = {}
        # File path -> module-level dotted import prefixes (`import a.b` -> {"a.b": file_path})
        self.file_dotted_imports_all: dict[str, dict[str, _Binding]] = {}
        self.file_dotted_imports_runtime: dict[str, dict[str, _Binding]] = {}
        # Parsed docstrings cached per node_id
        self.parsed_docs: dict[str, ParsedDocstring] = {}
        # Valid node IDs created for the repo
        self.valid_node_ids: set[str] = set()
        # Object name/alias lookup
        self.object_by_name_or_alias: dict[str, str] = {}
        self.alias_to_object: dict[str, str] = {}

        self.nodes: list[NodeRecord] = []
        self.edges: list[EdgeRecord] = []
        self.unresolved: list[UnresolvedRecord] = []
        self.notes: list[NoteRecord] = []
        self.files: list[FileRecord] = []

    def resolve(self) -> ResolvedRepo:
        self._build_module_map()
        self._build_object_lookup()
        self._build_nodes_and_symbol_tables()
        self._resolve_imports_and_reexports()
        self._resolve_inheritance_and_mro()
        self._resolve_type_refs()
        self._resolve_return_and_attr_types()
        self._resolve_calls_and_registrations()
        self._resolve_const_refs_and_aliases()
        self._resolve_doc_edges_and_object_hints()

        return ResolvedRepo(
            nodes=tuple(self.nodes),
            edges=tuple(self.edges),
            unresolved=tuple(self.unresolved),
            notes=tuple(self.notes),
            files=tuple(self.files),
            parsed_docs=dict(self.parsed_docs),
        )

    def _build_module_map(self) -> None:
        nested_src_roots: set[str] = set()
        nested_lib_roots: set[str] = set()
        has_src = False
        has_lib = False
        for rel_path in self.facts_by_path:
            parts = rel_path.split("/")
            if len(parts) >= 2 and parts[0] == "src":
                has_src = True
            elif len(parts) >= 2 and parts[0] == "lib":
                has_lib = True
            # Detect monorepo / multi-package `<container>/src/...` or `<a/b>/src/...` roots
            for idx in range(1, min(len(parts) - 1, 3)):
                if parts[idx] == "src":
                    nested_src_roots.add("/".join(parts[: idx + 1]))
                elif parts[idx] == "lib":
                    nested_lib_roots.add("/".join(parts[: idx + 1]))

        source_roots: list[str] = []
        if has_src:
            source_roots.append("src")
        source_roots.extend(sorted(nested_src_roots))
        if has_lib:
            source_roots.append("lib")
        source_roots.extend(sorted(nested_lib_roots))
        source_roots.append("")

        for rel_path in self.facts_by_path:
            posix = PurePosixPath(rel_path)
            for root in source_roots:
                if root:
                    prefix = root + "/"
                    if not rel_path.startswith(prefix):
                        continue
                    sub = PurePosixPath(rel_path[len(prefix) :])
                else:
                    sub = posix
                if sub.name == "__init__.py":
                    parts = sub.parent.parts
                else:
                    parts = (*sub.parent.parts, sub.stem)
                if not parts:
                    continue
                mod_name = ".".join(parts)
                # Prefer src/-stripped mapping over repo-root mapping if both match
                if mod_name not in self.module_to_path:
                    self.module_to_path[mod_name] = rel_path

    def _build_object_lookup(self) -> None:
        for obj_name, obj in self.config.objects.items():
            self.object_by_name_or_alias[obj_name] = obj_name
            for alias in obj.aliases:
                self.object_by_name_or_alias[alias] = obj_name
                self.alias_to_object[alias] = obj_name

    def _build_nodes_and_symbol_tables(self) -> None:
        # 1. Assign every file to a subsystem
        need_unassigned = False
        for rel_path in self.facts_by_path:
            sub_id = self.config.path_to_subsystem(rel_path)
            if sub_id is None:
                need_unassigned = True
                sub_id = "unassigned"
            self.file_subsystem[rel_path] = sub_id

        for obj in self.config.objects.values():
            if obj.owner not in self.config.subsystems:
                need_unassigned = True

        # 2. Create L0 zones and L1 subsystems
        zones_seen: set[str] = set()
        for sub in self.config.subsystems.values():
            zones_seen.add(sub.zone)
        if need_unassigned:
            zones_seen.add("unassigned")

        for zone in sorted(zones_seen):
            zid = f"zone:{zone}"
            self.nodes.append(
                NodeRecord(
                    id=zid,
                    parent=None,
                    level=0,
                    kind="zone",
                    lang="",
                    path="",
                    line_start=0,
                    line_end=0,
                    name=zone,
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="自动划分" if self.config.auto_partitioned else "",
                    summary_source="none",
                )
            )
            self.valid_node_ids.add(zid)

        for sub_id in sorted(self.config.subsystems):
            sub = self.config.subsystems[sub_id]
            summary_source = "yaml" if (sub.claim and not self.config.auto_partitioned) else "none"
            self.nodes.append(
                NodeRecord(
                    id=sub.id,
                    parent=f"zone:{sub.zone}",
                    level=1,
                    kind="subsystem",
                    lang="",
                    path=sub.paths[0] if sub.paths else "",
                    line_start=0,
                    line_end=0,
                    name=sub.id,
                    signature=sub.position_label,
                    is_public=1,
                    is_planned=1 if sub.planned else 0,
                    summary=sub.claim,
                    summary_source=summary_source,
                )
            )
            self.valid_node_ids.add(sub.id)

            for psym in sub.planned_symbols:
                psym_id = f"{sub.id}::{psym}"
                self.nodes.append(
                    NodeRecord(
                        id=psym_id,
                        parent=sub.id,
                        level=3,
                        kind="planned_symbol",
                        lang="",
                        path=sub.paths[0] if sub.paths else "",
                        line_start=0,
                        line_end=0,
                        name=psym,
                        signature="",
                        is_public=1,
                        is_planned=1,
                        summary="",
                        summary_source="none",
                    )
                )
                self.valid_node_ids.add(psym_id)

        if need_unassigned:
            self.nodes.append(
                NodeRecord(
                    id="unassigned",
                    parent="zone:unassigned",
                    level=1,
                    kind="subsystem",
                    lang="",
                    path="",
                    line_start=0,
                    line_end=0,
                    name="unassigned",
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="自动划分",
                    summary_source="none",
                )
            )
            self.valid_node_ids.add("unassigned")

        # 3. Create object nodes (level 2 under owner subsystem)
        for obj_name in sorted(self.config.objects):
            obj = self.config.objects[obj_name]
            owner = obj.owner if obj.owner in self.config.subsystems else "unassigned"
            oid = f"object:{obj_name}"
            self.nodes.append(
                NodeRecord(
                    id=oid,
                    parent=owner,
                    level=2,
                    kind="object",
                    lang="",
                    path="",
                    line_start=0,
                    line_end=0,
                    name=obj_name,
                    signature=obj.kind,
                    is_public=1,
                    is_planned=0,
                    summary="",
                    summary_source="none",
                )
            )
            self.valid_node_ids.add(oid)

        # 4. Create file nodes (L2) and symbol nodes (L3 top-level, L4 members/nested)
        for rel_path, facts in self.facts_by_path.items():
            self.files.append(FileRecord(path=rel_path, sha=facts.sha, parse_error=facts.parse_error))
            sub_id = self.file_subsystem[rel_path]
            file_doc = parse_docstring(rel_path, facts.module_doc, facts.module_doc_line)
            self.parsed_docs[rel_path] = file_doc
            self.notes.extend(file_doc.notes)

            self.nodes.append(
                NodeRecord(
                    id=rel_path,
                    parent=sub_id,
                    level=2,
                    kind="file",
                    lang="python",
                    path=rel_path,
                    line_start=1 if facts.line_count > 0 else 0,
                    line_end=facts.line_count,
                    name=Path(rel_path).name,
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary=file_doc.summary,
                    summary_source=file_doc.summary_source,
                )
            )
            self.valid_node_ids.add(rel_path)

            defs: dict[str, str] = {}
            sym_map: dict[str, SymbolFact] = {}
            self.file_defs[rel_path] = defs
            self.symbol_facts[rel_path] = sym_map

            for sym in facts.symbols:
                node_id = f"{rel_path}::{sym.qualname}"
                parent_id = (
                    rel_path
                    if sym.parent_qualname is None
                    else f"{rel_path}::{sym.parent_qualname}"
                )
                level = 3 if sym.parent_qualname is None else 4
                parsed = parse_docstring(node_id, sym.doc_raw, sym.doc_line)
                self.parsed_docs[node_id] = parsed
                self.notes.extend(parsed.notes)

                self.nodes.append(
                    NodeRecord(
                        id=node_id,
                        parent=parent_id,
                        level=level,
                        kind=sym.kind,
                        lang="python",
                        path=rel_path,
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
                self.valid_node_ids.add(node_id)
                sym_map[sym.qualname] = sym
                self.node_symbol[node_id] = sym
                self.node_file[node_id] = rel_path

                if sym.parent_qualname is None:
                    defs[sym.name] = node_id
                    if sym.kind in ("function", "class"):
                        self.all_top_callables_by_name.setdefault(sym.name, []).append(node_id)

                if sym.kind == "class":
                    self.class_methods.setdefault(node_id, {})
                    self.class_callable_attrs[node_id] = set(sym.callable_attrs)
                    self.repo_callable_attrs.update(sym.callable_attrs)
                elif sym.kind == "method" and sym.parent_qualname is not None:
                    cls_id = f"{rel_path}::{sym.parent_qualname}"
                    self.class_methods.setdefault(cls_id, {})[sym.name] = node_id
                    self.all_methods_by_name.setdefault(sym.name, []).append(node_id)

        for name in self.all_methods_by_name:
            self.all_methods_by_name[name].sort()
        for name in self.all_top_callables_by_name:
            self.all_top_callables_by_name[name].sort()

    def _resolve_module_path(self, importer_path: str, module: str, level: int) -> str | None:
        if level > 0:
            base_dir = PurePosixPath(importer_path).parent
            up = level - 1
            parts = list(base_dir.parts)
            if parts == ["."]:
                parts = []
            if up > len(parts):
                return None
            target_parts = parts[: len(parts) - up] if up > 0 else parts
            if module:
                target_parts = [*target_parts, *module.split(".")]
            if not target_parts:
                init_candidate = "__init__.py"
                return init_candidate if init_candidate in self.facts_by_path else None
            rel_base = "/".join(target_parts)
            if f"{rel_base}.py" in self.facts_by_path:
                return f"{rel_base}.py"
            if f"{rel_base}/__init__.py" in self.facts_by_path:
                return f"{rel_base}/__init__.py"
            return None

        if not module:
            return None
        return self.module_to_path.get(module)

    def _resolve_submodule_in_pkg(self, init_file_path: str, child_name: str) -> str | None:
        parent = PurePosixPath(init_file_path).parent
        prefix = "" if str(parent) == "." else f"{parent.as_posix()}/"
        py_path = f"{prefix}{child_name}.py"
        if py_path in self.facts_by_path:
            return py_path
        pkg_path = f"{prefix}{child_name}/__init__.py"
        if pkg_path in self.facts_by_path:
            return pkg_path
        return None

    def _resolve_symbol_in_file(
        self,
        file_path: str,
        name: str,
        visited: frozenset[str] = frozenset(),
    ) -> tuple[str | None, tuple[str, ...]]:
        """Chase a symbol name in `file_path`, following __init__.py and explicit reexports."""
        if file_path in visited:
            return None, ()
        next_visited = visited | {file_path}

        defs = self.file_defs.get(file_path, {})
        if name in defs:
            return defs[name], ()

        facts = self.facts_by_path.get(file_path)
        if facts is None:
            return None, ()

        # Check explicit top-level imports in `file_path` that bind `name`
        for imp in facts.imports:
            if imp.is_local or imp.is_type_only:
                continue
            if imp.is_from and imp.name != "*":
                bound = imp.asname or imp.name
                if bound != name:
                    continue
                if facts.has_all and bound not in facts.all_names and not facts.is_init:
                    continue
                target_mod = self._resolve_module_path(file_path, imp.module, imp.level)
                if target_mod is None:
                    return None, ()
                sub_target, sub_via = self._resolve_symbol_in_file(target_mod, imp.name, next_visited)
                if sub_target is not None:
                    return sub_target, (file_path, *sub_via)
                if self.facts_by_path[target_mod].is_init:
                    submod = self._resolve_submodule_in_pkg(target_mod, imp.name)
                    if submod is not None:
                        return submod, (file_path,)
                return None, ()

        # Check star imports in __init__.py if unambiguous
        if facts.is_init:
            star_matches: list[tuple[str, tuple[str, ...]]] = []
            for imp in facts.imports:
                if imp.is_local or imp.is_type_only or not imp.is_from or imp.name != "*":
                    continue
                target_mod = self._resolve_module_path(file_path, imp.module, imp.level)
                if target_mod is None:
                    continue
                sub_target, sub_via = self._resolve_symbol_in_file(target_mod, name, next_visited)
                if sub_target is not None:
                    star_matches.append((sub_target, (file_path, *sub_via)))
            unique_targets = {m[0]: m for m in star_matches}
            if len(unique_targets) == 1:
                return next(iter(unique_targets.values()))

            submod = self._resolve_submodule_in_pkg(file_path, name)
            if submod is not None:
                return submod, ()

        return None, ()

    def _is_init_reexport(self, facts: FileFacts, imp: ImportFact) -> bool:
        if not facts.is_init or imp.is_local or imp.is_type_only:
            return False
        if imp.name == "*":
            return True
        bound = imp.asname or imp.name.split(".", 1)[0]
        if facts.has_all:
            return bound in facts.all_names
        return not bound.startswith("_")

    def _resolve_import_fact(
        self,
        file_path: str,
        facts: FileFacts,
        imp: ImportFact,
    ) -> tuple[_Binding | None, EdgeRecord | None, str | None, str | None]:
        """Resolve a single ImportFact.

        Returns (binding_or_none, edge_or_none, local_bound_name, dotted_key_or_none).
        """
        src_node = file_path if imp.scope_qualname is None else f"{file_path}::{imp.scope_qualname}"
        is_reexport = self._is_init_reexport(facts, imp)
        edge_kind = "reexport" if is_reexport else ("import_type" if imp.is_type_only else "import")

        if not imp.is_from:
            # `import a.b` or `import a.b as c`
            target_file = self._resolve_module_path(file_path, imp.module, 0)
            bound_name = imp.asname or imp.module.split(".", 1)[0]
            if target_file is not None:
                edge = EdgeRecord(
                    src=src_node,
                    dst=target_file,
                    kind=edge_kind,
                    confidence=CONFIDENCE_CERTAIN,
                    path=file_path,
                    line=imp.line,
                    via="",
                )
                if imp.asname:
                    binding = _Binding("module", target_file, "", imp.is_type_only)
                    return binding, edge, bound_name, None
                # `import a.b`: `a.b` maps to target_file; `a` maps to package `a` if in repo
                pkg_file = self._resolve_module_path(file_path, bound_name, 0)
                top_binding = (
                    _Binding("module", pkg_file, "", imp.is_type_only)
                    if pkg_file is not None
                    else _Binding("module", target_file, "", imp.is_type_only)
                )
                return top_binding, edge, bound_name, imp.module
            # External import
            ext_binding = _Binding("external", imp.module, "", imp.is_type_only)
            return ext_binding, None, bound_name, (None if imp.asname else imp.module)

        # `from ... import ...`
        target_mod = self._resolve_module_path(file_path, imp.module, imp.level)
        if target_mod is None:
            bound_name = imp.asname or imp.name
            if imp.name == "*":
                return None, None, None, None
            ext_binding = _Binding("external", f"{imp.module}.{imp.name}".lstrip("."), "", imp.is_type_only)
            return ext_binding, None, bound_name, None

        if imp.name == "*":
            edge = EdgeRecord(
                src=src_node,
                dst=target_mod,
                kind=edge_kind,
                confidence=CONFIDENCE_CERTAIN,
                path=file_path,
                line=imp.line,
                via="",
            )
            return None, edge, "*", target_mod

        bound_name = imp.asname or imp.name
        target_sym, via_chain = self._resolve_symbol_in_file(target_mod, imp.name)
        if target_sym is not None:
            via_str = _join_via(via_chain)
            kind = "module" if target_sym in self.facts_by_path else "symbol"
            edge = EdgeRecord(
                src=src_node,
                dst=target_sym,
                kind=edge_kind,
                confidence=CONFIDENCE_CERTAIN,
                path=file_path,
                line=imp.line,
                via=via_str,
            )
            return _Binding(kind, target_sym, via_str, imp.is_type_only), edge, bound_name, None

        # Imported name might be a submodule of a package or an attribute/constant in the repo module
        if self.facts_by_path[target_mod].is_init:
            submod = self._resolve_submodule_in_pkg(target_mod, imp.name)
            if submod is not None:
                edge = EdgeRecord(
                    src=src_node,
                    dst=submod,
                    kind=edge_kind,
                    confidence=CONFIDENCE_CERTAIN,
                    path=file_path,
                    line=imp.line,
                    via="",
                )
                return _Binding("module", submod, "", imp.is_type_only), edge, bound_name, None

        # Fallback: symbol is a module-level constant/variable inside target_mod -> connect to file
        edge = EdgeRecord(
            src=src_node,
            dst=target_mod,
            kind=edge_kind,
            confidence=CONFIDENCE_CERTAIN,
            path=file_path,
            line=imp.line,
            via="",
        )
        return _Binding("external", f"{target_mod}::{imp.name}", "", imp.is_type_only), edge, bound_name, None

    def _resolve_imports_and_reexports(self) -> None:
        for rel_path, facts in self.facts_by_path.items():
            bindings_all: dict[str, _Binding] = {}
            bindings_runtime: dict[str, _Binding] = {}
            dotted_all: dict[str, _Binding] = {}
            dotted_runtime: dict[str, _Binding] = {}
            star_mods: list[str] = []

            for imp in facts.imports:
                if imp.is_local:
                    # Local function imports are resolved per-function in call resolution,
                    # but we still emit their import edges here!
                    _, edge, _, _ = self._resolve_import_fact(rel_path, facts, imp)
                    if edge is not None:
                        self.edges.append(edge)
                    continue

                binding, edge, bound_name, extra = self._resolve_import_fact(rel_path, facts, imp)
                if edge is not None:
                    self.edges.append(edge)

                if bound_name == "*" and extra is not None:
                    if not imp.is_type_only:
                        star_mods.append(extra)
                    continue

                if binding is not None and bound_name is not None:
                    bindings_all[bound_name] = binding
                    if not imp.is_type_only:
                        bindings_runtime[bound_name] = binding
                    if extra is not None and extra != bound_name:
                        target_file = self._resolve_module_path(rel_path, extra, 0)
                        d_binding = (
                            _Binding("module", target_file, "", imp.is_type_only)
                            if target_file is not None
                            else _Binding("external", extra, "", imp.is_type_only)
                        )
                        dotted_all[extra] = d_binding
                        if not imp.is_type_only:
                            dotted_runtime[extra] = d_binding

            self.file_bindings_all[rel_path] = bindings_all
            self.file_bindings_runtime[rel_path] = bindings_runtime
            self.file_dotted_imports_all[rel_path] = dotted_all
            self.file_dotted_imports_runtime[rel_path] = dotted_runtime
            self.file_star_imports[rel_path] = star_mods

    def _resolve_expr_to_symbol(
        self,
        file_path: str,
        expr: str,
        *,
        allow_type_only: bool,
        local_bindings: dict[str, _Binding] | None = None,
        local_dotted: dict[str, _Binding] | None = None,
    ) -> tuple[str | None, str]:
        """Resolve a dotted symbol expression (like `Writer` or `ports.AuditSinkPort`) to (node_id, via)."""
        bindings = self.file_bindings_all[file_path] if allow_type_only else self.file_bindings_runtime[file_path]
        dotted = (
            self.file_dotted_imports_all[file_path]
            if allow_type_only
            else self.file_dotted_imports_runtime[file_path]
        )

        # 1. Exact dotted module import prefix match (`a.b.Symbol`)
        if "." in expr:
            mod_part, sym_name = expr.rsplit(".", 1)
            for dmap in (local_dotted, dotted):
                if dmap and mod_part in dmap:
                    b = dmap[mod_part]
                    if b.kind == "module":
                        target, via_chain = self._resolve_symbol_in_file(b.target_id, sym_name)
                        if target is not None:
                            return target, _join_via(via_chain)
                    return None, ""

        parts = expr.split(".")
        head = parts[0]

        if len(parts) == 1:
            if local_bindings and head in local_bindings:
                b = local_bindings[head]
                return (b.target_id, b.via) if b.kind == "symbol" else (None, "")
            if head in self.file_defs.get(file_path, {}):
                return self.file_defs[file_path][head], ""
            if head in bindings:
                b = bindings[head]
                return (b.target_id, b.via) if b.kind == "symbol" else (None, "")
            return None, ""

        # Dotted expression: `head.rest...`
        head_binding: _Binding | None = None
        if local_bindings and head in local_bindings:
            head_binding = local_bindings[head]
        elif head in self.file_defs.get(file_path, {}):
            head_binding = _Binding("symbol", self.file_defs[file_path][head])
        elif head in bindings:
            head_binding = bindings[head]

        if head_binding is None or head_binding.kind == "external":
            return None, ""

        if head_binding.kind == "module":
            cur_file = head_binding.target_id
            via_acc: list[str] = [head_binding.via] if head_binding.via else []
            for idx, attr in enumerate(parts[1:], start=1):
                target, via_chain = self._resolve_symbol_in_file(cur_file, attr)
                if target is None:
                    return None, ""
                via_acc.extend(via_chain)
                if idx == len(parts) - 1:
                    return target, _join_via(via_acc)
                if target in self.facts_by_path:
                    cur_file = target
                else:
                    return None, ""
        elif head_binding.kind == "symbol" and len(parts) == 2:
            cls_id = head_binding.target_id
            method_id = self.class_methods.get(cls_id, {}).get(parts[1])
            if method_id is not None:
                return method_id, head_binding.via

        return None, ""

    def _is_port_or_abstract_class(self, class_id: str) -> bool:
        sym = self.node_symbol.get(class_id)
        if sym is None or sym.kind != "class":
            return False
        if sym.is_abstract_or_protocol:
            return True
        f_path = self.node_file.get(class_id)
        if f_path is not None:
            sub_id = self.file_subsystem.get(f_path)
            if (
                sub_id
                and sub_id in self.config.subsystems
                and self.config.subsystems[sub_id].role == "端口"
            ):
                return True
        return False

    def _resolve_inheritance_and_mro(self) -> None:
        for rel_path, facts in self.facts_by_path.items():
            for sym in facts.symbols:
                if sym.kind != "class":
                    continue
                cls_id = f"{rel_path}::{sym.qualname}"
                resolved_bases: list[str] = []
                unknown_prefix_map: dict[str, bool] = {}
                seen_unknown = False

                for base_expr in sym.bases:
                    base_id, via = self._resolve_expr_to_symbol(rel_path, base_expr, allow_type_only=False)
                    if base_id is not None and base_id in self.node_symbol and self.node_symbol[base_id].kind == "class":
                        resolved_bases.append(base_id)
                        unknown_prefix_map[base_id] = seen_unknown
                        edge_kind = "implement" if self._is_port_or_abstract_class(base_id) else "inherit"
                        self.edges.append(
                            EdgeRecord(
                                src=cls_id,
                                dst=base_id,
                                kind=edge_kind,
                                confidence=CONFIDENCE_CERTAIN,
                                path=rel_path,
                                line=sym.line_start,
                                via=via,
                            )
                        )
                    else:
                        short = base_expr.rsplit(".", 1)[-1]
                        if short not in _BENIGN_EXTERNAL_BASES:
                            seen_unknown = True

                self.class_bases[cls_id] = resolved_bases
                self.class_has_unknown_base_prefix[cls_id] = unknown_prefix_map

        # Compute the C3 linearization (Python's real MRO) over repo classes, with cycle protection.
        # A plain DFS is wrong for diamonds: `class M(File, PyCollector)` must reach
        # PyCollector.collect before the shared base Collector.collect.
        def _dfs_mro(cid: str, visiting: frozenset[str]) -> list[str]:
            order = [cid]
            for base_id in self.class_bases.get(cid, ()):
                if base_id in visiting:
                    continue
                for anc in _dfs_mro(base_id, visiting | {cid}):
                    if anc not in order:
                        order.append(anc)
            return order

        def _compute_mro(cid: str, visiting: frozenset[str]) -> list[str]:
            if cid in self.class_mro:
                return self.class_mro[cid]
            if cid in visiting:
                return [cid]
            bases = [b for b in self.class_bases.get(cid, ()) if b not in visiting and b != cid]
            seqs = [list(_compute_mro(b, visiting | {cid})) for b in bases] + [list(bases)]
            order = [cid]
            while True:
                seqs = [s for s in seqs if s]
                if not seqs:
                    break
                head = next((s[0] for s in seqs if not any(s[0] in t[1:] for t in seqs)), None)
                if head is None:  # inconsistent hierarchy: fall back to DFS order
                    order = _dfs_mro(cid, visiting)
                    break
                order.append(head)
                for s in seqs:
                    if s[0] == head:
                        del s[0]
            self.class_mro[cid] = order
            return order

        for cid in list(self.class_bases):
            _compute_mro(cid, frozenset())

    def _lookup_method_on_class(
        self,
        class_id: str,
        method_name: str,
        *,
        skip_self: bool = False,
    ) -> tuple[str | None, bool]:
        """Look up `method_name` along `class_id`'s repo MRO.

        Returns (method_node_id | None, has_unknown_mixin_before_match).
        """
        mro = self.class_mro.get(class_id, [class_id])
        unknown_map = self.class_has_unknown_base_prefix.get(class_id, {})
        for idx, cid in enumerate(mro):
            if skip_self and idx == 0:
                continue
            method_id = self.class_methods.get(cid, {}).get(method_name)
            if method_id is not None:
                ambiguous = idx > 0 and unknown_map.get(cid, False)
                return method_id, ambiguous
        return None, False

    def _resolve_type_refs(self) -> None:
        for rel_path, facts in self.facts_by_path.items():
            seen: set[tuple[str, str, int]] = set()
            for ref in facts.type_refs:
                src_id = f"{rel_path}::{ref.scope_qualname}"
                if src_id not in self.valid_node_ids:
                    continue
                target_id, via = self._resolve_expr_to_symbol(rel_path, ref.name, allow_type_only=True)
                if target_id is None or target_id == src_id:
                    continue
                if target_id not in self.node_symbol:
                    continue
                key = (src_id, target_id, ref.line)
                if key in seen:
                    continue
                seen.add(key)
                self.edges.append(
                    EdgeRecord(
                        src=src_id,
                        dst=target_id,
                        kind="use_type",
                        confidence=CONFIDENCE_CERTAIN,
                        path=rel_path,
                        line=ref.line,
                        via=via,
                    )
                )

    @staticmethod
    def _merge_class_attr(attr_types: dict[str, str | None], attr_name: str, class_id: str | None) -> None:
        if attr_name not in attr_types:
            attr_types[attr_name] = class_id
        elif attr_types[attr_name] != class_id:
            attr_types[attr_name] = None  # Conflicting assignments -> ambiguous

    def _resolve_return_and_attr_types(self) -> None:
        # 1. Explicit return annotations -> repo classes
        for rel_path, facts in self.facts_by_path.items():
            for sym in facts.symbols:
                if sym.kind not in ("function", "method") or not sym.return_primary_type:
                    continue
                target_id, _ = self._resolve_expr_to_symbol(
                    rel_path, sym.return_primary_type, allow_type_only=True
                )
                if target_id is not None and target_id in self.node_symbol and self.node_symbol[target_id].kind == "class":
                    self.func_return_class[f"{rel_path}::{sym.qualname}"] = target_id

        # 2. Class attributes & __init__ self.attr bindings
        for rel_path, facts in self.facts_by_path.items():
            for sym in facts.symbols:
                if sym.kind != "class":
                    continue
                cls_id = f"{rel_path}::{sym.qualname}"
                attr_types: dict[str, str | None] = {}
                declared: dict[str, set[str | None]] = {}
                callable_set = self.class_callable_attrs.setdefault(cls_id, set())

                for ab in sym.attr_bindings:
                    if ab.kind == "callable":
                        callable_set.add(ab.attr_name)
                        self.repo_callable_attrs.add(ab.attr_name)
                        continue
                    # Flow-insensitive: any assignment of unknown type makes the field unknown (None),
                    # unless the field has an explicit annotation, which is authoritative.
                    attr_cls: str | None = None
                    if ab.kind in ("annotation", "param_annotation"):
                        tid, _ = self._resolve_expr_to_symbol(rel_path, ab.expr, allow_type_only=True)
                        if tid and tid in self.node_symbol and self.node_symbol[tid].kind == "class":
                            attr_cls = tid
                        if ab.kind == "annotation":
                            declared.setdefault(ab.attr_name, set()).add(attr_cls)
                            continue
                    elif ab.kind == "call_result":
                        tid, _ = self._resolve_expr_to_symbol(rel_path, ab.expr, allow_type_only=False)
                        if tid and tid in self.node_symbol:
                            if self.node_symbol[tid].kind == "class":
                                attr_cls = tid
                            else:
                                attr_cls = self.func_return_class.get(tid)
                    elif ab.kind == "name_ref":
                        tid, _ = self._resolve_expr_to_symbol(rel_path, ab.expr, allow_type_only=False)
                        if tid and tid in self.node_symbol and self.node_symbol[tid].kind in ("function", "method"):
                            callable_set.add(ab.attr_name)
                            self.repo_callable_attrs.add(ab.attr_name)
                            continue
                    self._merge_class_attr(attr_types, ab.attr_name, attr_cls)

                for attr_name, classes in declared.items():
                    attr_types[attr_name] = next(iter(classes)) if len(classes) == 1 else None
                self.class_attr_class[cls_id] = attr_types

    def _enter_result_class(self, class_id: str) -> str | None:
        """Type bound by `with C(...) as x`: what C.__enter__/__aenter__ returns (Self -> C), else unknown."""
        for dunder in ("__enter__", "__aenter__"):
            method_id, ambiguous = self._lookup_method_on_class(class_id, dunder)
            if method_id is None:
                continue
            if ambiguous:
                return None
            if method_id in self.func_return_class:
                return self.func_return_class[method_id]
            ret = (self.node_symbol[method_id].return_annotation or "").strip("'\"")
            return class_id if ret.rsplit(".", 1)[-1] == "Self" else None
        return None

    def _lookup_class_attr_type(self, class_id: str, attr_name: str) -> str | None:
        for cid in self.class_mro.get(class_id, [class_id]):
            attrs = self.class_attr_class.get(cid, {})
            if attr_name in attrs:
                return attrs[attr_name]
        return None

    def _is_class_callable_attr(self, class_id: str, attr_name: str) -> bool:
        for cid in self.class_mro.get(class_id, [class_id]):
            if attr_name in self.class_callable_attrs.get(cid, ()):
                return True
        return False

    def _build_local_scope_info(
        self,
        rel_path: str,
        facts: FileFacts,
        scope_qualname: str | None,
    ) -> tuple[
        dict[str, _Binding],
        dict[str, _Binding],
        dict[str, str | None],
        set[str],
        set[str],
        str | None,
    ]:
        """Build local imports, local variable inferred repo classes, callable vars, known external vars, enclosing class."""
        local_bindings: dict[str, _Binding] = {}
        local_dotted: dict[str, _Binding] = {}
        var_class: dict[str, str | None] = {}
        callable_vars: set[str] = set()
        external_vars: set[str] = set()
        enclosing_class_id: str | None = None

        if scope_qualname is None:
            return local_bindings, local_dotted, var_class, callable_vars, external_vars, None

        sym = self.symbol_facts[rel_path].get(scope_qualname)
        if sym is None:
            return local_bindings, local_dotted, var_class, callable_vars, external_vars, None

        # Walk up enclosing scopes to find enclosing class (covers methods and closures inside methods)
        cur_sym: SymbolFact | None = sym
        while cur_sym is not None and cur_sym.parent_qualname is not None:
            parent_sym = self.symbol_facts[rel_path].get(cur_sym.parent_qualname)
            if parent_sym is None:
                break
            if parent_sym.kind == "class":
                enclosing_class_id = f"{rel_path}::{parent_sym.qualname}"
                break
            cur_sym = parent_sym

        # Function-local imports
        for imp in facts.imports:
            if imp.scope_qualname != scope_qualname or imp.is_type_only:
                continue
            binding, _, bound_name, extra = self._resolve_import_fact(rel_path, facts, imp)
            if binding is not None and bound_name is not None and bound_name != "*":
                local_bindings[bound_name] = binding
                if extra is not None and extra != bound_name:
                    target_file = self._resolve_module_path(rel_path, extra, 0)
                    local_dotted[extra] = (
                        _Binding("module", target_file, "", False)
                        if target_file is not None
                        else _Binding("external", extra, "", False)
                    )

        def _set_var_class(vname: str, cid: str | None) -> None:
            if cid is None:
                unknown.add(vname)
            elif vname not in var_class:
                var_class[vname] = cid
            elif var_class[vname] != cid:
                var_class[vname] = None  # Conflicting types -> ambiguous

        # Flow-insensitive typing: an explicit annotation (param or `x: T`) is authoritative; otherwise
        # a local gets a 推断 type only if EVERY visible binding agrees, and any binding of unknown type
        # (unannotated param, loop target, uninferable call...) voids it.
        unknown: set[str] = set()
        declared: dict[str, set[str | None]] = {}
        local_names = {p.name for p in sym.params} | {vb.var_name for vb in sym.var_bindings}
        deferred = []

        # Parameters
        for p in sym.params:
            if p.name in ("self", "cls") and enclosing_class_id is not None:
                continue
            if p.is_callable_type:
                callable_vars.add(p.name)
                unknown.add(p.name)
                continue
            tid = None
            if p.primary_type:
                tid, _ = self._resolve_expr_to_symbol(
                    rel_path, p.primary_type, allow_type_only=True, local_bindings=local_bindings, local_dotted=local_dotted
                )
            is_cls = bool(tid and tid in self.node_symbol and self.node_symbol[tid].kind == "class")
            if p.annotation is not None:
                declared.setdefault(p.name, set()).add(tid if is_cls else None)
            if is_cls:
                continue
            unknown.add(p.name)
            if p.primary_type:
                short = p.primary_type.rsplit(".", 1)[-1]
                if short in _BUILTIN_TYPE_NAMES or self._is_external_expr(rel_path, p.primary_type, local_bindings):
                    external_vars.add(p.name)
            elif p.annotation is not None:
                # Annotated as a container like `list[Writer]` or `dict[str, Any]` -> external/builtin container
                top_tok = p.annotation.split("[", 1)[0].strip().rsplit(".", 1)[-1]
                if top_tok in _BUILTIN_TYPE_NAMES or top_tok in _BUILTIN_CONTAINER_ABCS:
                    external_vars.add(p.name)

        # Local variable bindings, phase 1: bindings that do not depend on another local's type
        for vb in sym.var_bindings:
            head = vb.expr.split(".", 1)[0]
            if vb.kind in ("call_result", "with_call", "alias") and head in local_names and head not in ("self", "cls"):
                deferred.append(vb)
            elif vb.kind == "callable":
                callable_vars.add(vb.var_name)
                unknown.add(vb.var_name)
            elif vb.kind == "builtin":
                external_vars.add(vb.var_name)
                unknown.add(vb.var_name)
            elif vb.kind == "annotation":
                tid = None
                if all(part.isidentifier() for part in vb.expr.split(".")):
                    tid, _ = self._resolve_expr_to_symbol(
                        rel_path, vb.expr, allow_type_only=True, local_bindings=local_bindings, local_dotted=local_dotted
                    )
                is_cls = bool(tid and tid in self.node_symbol and self.node_symbol[tid].kind == "class")
                declared.setdefault(vb.var_name, set()).add(tid if is_cls else None)
                top_tok = vb.expr.split("[", 1)[0].strip().rsplit(".", 1)[-1]
                if not is_cls and (top_tok in _BUILTIN_TYPE_NAMES or top_tok in _BUILTIN_CONTAINER_ABCS):
                    external_vars.add(vb.var_name)
            elif vb.kind in ("call_result", "with_call"):
                inferred = self._infer_call_expr_return_class(
                    rel_path,
                    vb.expr,
                    enclosing_class_id=enclosing_class_id,
                    local_bindings=local_bindings,
                    local_dotted=local_dotted,
                    var_class={},
                )
                if vb.kind == "with_call" and inferred is not None:
                    inferred = self._enter_result_class(inferred)
                _set_var_class(vb.var_name, inferred)
            elif vb.kind == "alias" and vb.expr.startswith("self.") and enclosing_class_id is not None:
                attr = vb.expr[5:]
                cid = None if "." in attr else self._lookup_class_attr_type(enclosing_class_id, attr)
                if cid is None and "." not in attr and self._is_class_callable_attr(enclosing_class_id, attr):
                    callable_vars.add(vb.var_name)
                _set_var_class(vb.var_name, cid)
            elif vb.kind == "alias":
                tid, _ = self._resolve_expr_to_symbol(
                    rel_path, vb.expr, allow_type_only=False, local_bindings=local_bindings, local_dotted=local_dotted
                )
                if tid and tid in self.node_symbol and self.node_symbol[tid].kind in ("function", "method"):
                    callable_vars.add(vb.var_name)
                unknown.add(vb.var_name)
            else:
                unknown.add(vb.var_name)

        # Phase 2: bindings derived from other locals (`w2 = w`, `r = w.build()`), using settled types
        def _void_unknown() -> None:
            for name in unknown:
                if name in var_class:
                    var_class[name] = None
            for name, classes in declared.items():
                if len(classes) == 1 and None not in classes:
                    var_class[name] = next(iter(classes))  # type: ignore[assignment]
                elif name in var_class:
                    var_class[name] = None

        _void_unknown()
        for vb in deferred:
            head, _, rest = vb.expr.partition(".")
            head_cls = var_class.get(head)
            cid = None
            if vb.kind == "alias":
                if head in callable_vars and not rest:
                    callable_vars.add(vb.var_name)
                if head_cls is not None:
                    cid = head_cls if not rest else (None if "." in rest else self._lookup_class_attr_type(head_cls, rest))
            elif head_cls is not None and rest and "." not in rest:
                method_id, ambiguous = self._lookup_method_on_class(head_cls, rest)
                if method_id is not None and not ambiguous:
                    cid = self.func_return_class.get(method_id)
                if vb.kind == "with_call" and cid is not None:
                    cid = self._enter_result_class(cid)
            _set_var_class(vb.var_name, cid)
        _void_unknown()

        return local_bindings, local_dotted, var_class, callable_vars, external_vars, enclosing_class_id

    def _is_external_expr(
        self,
        rel_path: str,
        expr: str,
        local_bindings: dict[str, _Binding],
    ) -> bool:
        head = expr.split(".", 1)[0]
        if head in local_bindings:
            return local_bindings[head].kind == "external"
        b = self.file_bindings_all[rel_path].get(head)
        return b is not None and b.kind == "external"

    def _infer_call_expr_return_class(
        self,
        rel_path: str,
        callee_expr: str,
        *,
        enclosing_class_id: str | None,
        local_bindings: dict[str, _Binding],
        local_dotted: dict[str, _Binding],
        var_class: dict[str, str | None],
    ) -> str | None:
        # 1. `self.make_writer`
        if callee_expr.startswith("self.") and enclosing_class_id is not None:
            rest = callee_expr[5:]
            if "." not in rest:
                method_id, ambiguous = self._lookup_method_on_class(enclosing_class_id, rest)
                if method_id and not ambiguous and method_id in self.func_return_class:
                    return self.func_return_class[method_id]
            else:
                attr, meth = rest.split(".", 1)
                if "." not in meth:
                    attr_cls = self._lookup_class_attr_type(enclosing_class_id, attr)
                    if attr_cls:
                        method_id, ambiguous = self._lookup_method_on_class(attr_cls, meth)
                        if method_id and not ambiguous and method_id in self.func_return_class:
                            return self.func_return_class[method_id]
            return None

        # 2. `var.method`
        if "." in callee_expr:
            head, meth = callee_expr.split(".", 1)
            if "." not in meth and head in var_class and var_class[head] is not None:
                method_id, ambiguous = self._lookup_method_on_class(var_class[head], meth)  # type: ignore[arg-type]
                if method_id and not ambiguous and method_id in self.func_return_class:
                    return self.func_return_class[method_id]

        # 3. Direct function or class constructor (`Writer` or `mod.make_writer`)
        tid, _ = self._resolve_expr_to_symbol(
            rel_path,
            callee_expr,
            allow_type_only=False,
            local_bindings=local_bindings,
            local_dotted=local_dotted,
        )
        if tid and tid in self.node_symbol:
            if self.node_symbol[tid].kind == "class":
                return tid
            if tid in self.func_return_class:
                return self.func_return_class[tid]
        return None

    def _resolve_calls_and_registrations(self) -> None:
        for rel_path, facts in self.facts_by_path.items():
            # Cache local scope info per scope_qualname
            scope_cache: dict[
                str | None,
                tuple[
                    dict[str, _Binding],
                    dict[str, _Binding],
                    dict[str, str | None],
                    set[str],
                    set[str],
                    str | None,
                ],
            ] = {}

            for call in facts.calls:
                sq = call.scope_qualname
                if sq not in scope_cache:
                    scope_cache[sq] = self._build_local_scope_info(rel_path, facts, sq)
                self._resolve_single_call(rel_path, facts, call, scope_cache[sq])

            for reg in facts.registrations:
                sq = reg.scope_qualname
                if sq not in scope_cache:
                    scope_cache[sq] = self._build_local_scope_info(rel_path, facts, sq)
                local_bindings, local_dotted, _, _, _, _ = scope_cache[sq]
                src_id = rel_path if reg.scope_qualname is None else f"{rel_path}::{reg.scope_qualname}"
                # Decorator registration targets a qualname in the same file
                local_target_id = f"{rel_path}::{reg.target_expr}"
                if local_target_id in self.valid_node_ids and (
                    "." in reg.target_expr
                    or not self._is_param_or_local_var(rel_path, reg.scope_qualname, reg.target_expr)
                ):
                    dst_id = local_target_id
                elif "." not in reg.target_expr and self._is_param_or_local_var(
                    rel_path, reg.scope_qualname, reg.target_expr
                ):
                    dst_id = None
                else:
                    dst_id, _ = self._resolve_expr_to_symbol(
                        rel_path,
                        reg.target_expr,
                        allow_type_only=False,
                        local_bindings=local_bindings,
                        local_dotted=local_dotted,
                    )
                if dst_id is not None and dst_id in self.node_symbol:
                    self.edges.append(
                        EdgeRecord(
                            src=src_id,
                            dst=dst_id,
                            kind="register",
                            confidence=CONFIDENCE_CERTAIN,
                            path=rel_path,
                            line=reg.line,
                            via=f"{reg.container}.{reg.method}",
                        )
                    )

    def _resolve_nested_function(
        self,
        rel_path: str,
        scope_qualname: str | None,
        name: str,
    ) -> str | None:
        """Check enclosing function scopes (never class body scope) for nested functions."""
        cur = scope_qualname
        sym_map = self.symbol_facts[rel_path]
        while cur is not None:
            sym = sym_map.get(cur)
            if sym is None:
                break
            if sym.kind != "class":
                candidate = f"{cur}.{name}"
                if candidate in sym_map:
                    return f"{rel_path}::{candidate}"
            cur = sym.parent_qualname
        return None

    def _is_param_or_local_var(
        self,
        rel_path: str,
        scope_qualname: str | None,
        name: str,
    ) -> bool:
        if scope_qualname is None:
            return False
        # Own scope plus enclosing function scopes (closures); class bodies are not enclosing scopes.
        sym_map = self.symbol_facts[rel_path]
        cur: str | None = scope_qualname
        while cur is not None:
            sym = sym_map.get(cur)
            if sym is None or sym.kind == "class":
                return False
            if (
                name in sym.local_names
                or any(p.name == name for p in sym.params)
                or any(vb.var_name == name for vb in sym.var_bindings)
            ):
                return True
            cur = sym.parent_qualname
        return False

    def _emit_unresolved_attr_fallback(
        self,
        src_id: str,
        rel_path: str,
        call: CallFact,
        attr: str,
    ) -> None:
        # 1. Candidate methods/functions in repo (候选 / 常见名), per Section 3.4
        candidates = self.all_methods_by_name.get(attr) or self.all_top_callables_by_name.get(attr) or []
        if candidates:
            reason = REASON_COMMON_NAME if attr in BUILTIN_COMMON_METHOD_NAMES else REASON_CANDIDATE
            self.unresolved.append(
                UnresolvedRecord(
                    src=src_id,
                    called_name=call.target,
                    path=rel_path,
                    line=call.line,
                    reason=reason,
                    candidates=json.dumps(candidates[:20], ensure_ascii=False),
                )
            )
            return

        # 2. No repo method of that name: external, unless it is a callable-stored field -> 动态
        if attr in self.repo_callable_attrs:
            self.unresolved.append(
                UnresolvedRecord(
                    src=src_id,
                    called_name=call.target,
                    path=rel_path,
                    line=call.line,
                    reason=REASON_DYNAMIC,
                    candidates="[]",
                )
            )

    def _emit_method_call(
        self,
        src_id: str,
        rel_path: str,
        call: CallFact,
        class_id: str,
        attr: str,
        confidence: str,
        via: str = "",
    ) -> bool:
        """Emit `call` to `attr` found on `class_id`'s MRO; an unknown external base that precedes
        the defining repo class makes it a 候选 instead. Returns False if no repo method matched."""
        method_id, ambiguous = self._lookup_method_on_class(class_id, attr)
        if method_id is None:
            return False
        if ambiguous:
            self.unresolved.append(
                UnresolvedRecord(
                    src=src_id,
                    called_name=call.target,
                    path=rel_path,
                    line=call.line,
                    reason=REASON_CANDIDATE,
                    candidates=json.dumps([method_id], ensure_ascii=False),
                )
            )
        else:
            self.edges.append(
                EdgeRecord(
                    src=src_id,
                    dst=method_id,
                    kind="call",
                    confidence=confidence,
                    path=rel_path,
                    line=call.line,
                    via=via,
                )
            )
        return True

    def _resolve_single_call(
        self,
        rel_path: str,
        facts: FileFacts,
        call: CallFact,
        scope_info: tuple[
            dict[str, _Binding],
            dict[str, _Binding],
            dict[str, str | None],
            set[str],
            set[str],
            str | None,
        ],
    ) -> None:
        local_bindings, local_dotted, var_class, callable_vars, external_vars, enclosing_class_id = scope_info
        src_id = rel_path if call.scope_qualname is None else f"{rel_path}::{call.scope_qualname}"

        # 1. Dynamic calls: d[k](), getattr(...)(), fn()()
        if call.kind == "dynamic":
            self.unresolved.append(
                UnresolvedRecord(
                    src=src_id,
                    called_name=call.target,
                    path=rel_path,
                    line=call.line,
                    reason=REASON_DYNAMIC,
                    candidates="[]",
                )
            )
            return

        # 2. `super().m(...)`
        if call.kind == "super" and call.attr is not None:
            if enclosing_class_id is not None:
                method_id, ambiguous = self._lookup_method_on_class(
                    enclosing_class_id, call.attr, skip_self=True
                )
                if method_id is not None and not ambiguous:
                    self.edges.append(
                        EdgeRecord(
                            src=src_id,
                            dst=method_id,
                            kind="call",
                            confidence=CONFIDENCE_CERTAIN,
                            path=rel_path,
                            line=call.line,
                            via="super",
                        )
                    )
                    return
            return

        # 3. Unqualified call `f(...)`
        if call.kind == "name":
            name = call.target

            # 3a. Nested function defined in enclosing function scope -> 确定
            nested_id = self._resolve_nested_function(rel_path, call.scope_qualname, name)
            if nested_id is not None:
                self.edges.append(
                    EdgeRecord(
                        src=src_id,
                        dst=nested_id,
                        kind="call",
                        confidence=CONFIDENCE_CERTAIN,
                        path=rel_path,
                        line=call.line,
                        via="",
                    )
                )
                return

            # 3b. Local import in function scope
            if name in local_bindings:
                b = local_bindings[name]
                if b.kind == "symbol":
                    self.edges.append(
                        EdgeRecord(
                            src=src_id,
                            dst=b.target_id,
                            kind="call",
                            confidence=CONFIDENCE_CERTAIN,
                            path=rel_path,
                            line=call.line,
                            via=b.via,
                        )
                    )
                return

            # 3b-bis. `cls(...)` inside a @classmethod -> 确定 call to enclosing class
            if name == "cls" and enclosing_class_id is not None:
                sym = self.symbol_facts[rel_path].get(call.scope_qualname or "")
                if sym is not None and sym.kind == "method" and any(
                    d.rsplit(".", 1)[-1] == "classmethod" for d in sym.decorators
                ):
                    self.edges.append(
                        EdgeRecord(
                            src=src_id,
                            dst=enclosing_class_id,
                            kind="call",
                            confidence=CONFIDENCE_CERTAIN,
                            path=rel_path,
                            line=call.line,
                            via="",
                        )
                    )
                    return

            # 3c. Parameter or local callable variable -> 动态 (never guess)
            if name in callable_vars or self._is_param_or_local_var(rel_path, call.scope_qualname, name):
                self.unresolved.append(
                    UnresolvedRecord(
                        src=src_id,
                        called_name=name,
                        path=rel_path,
                        line=call.line,
                        reason=REASON_DYNAMIC,
                        candidates="[]",
                    )
                )
                return

            # 3d. Module-level definition in same file -> 确定
            if name in self.file_defs.get(rel_path, {}):
                self.edges.append(
                    EdgeRecord(
                        src=src_id,
                        dst=self.file_defs[rel_path][name],
                        kind="call",
                        confidence=CONFIDENCE_CERTAIN,
                        path=rel_path,
                        line=call.line,
                        via="",
                    )
                )
                return

            # 3e. Explicit runtime import at module level -> 确定 (or External if external package)
            if name in self.file_bindings_runtime[rel_path]:
                b = self.file_bindings_runtime[rel_path][name]
                if b.kind == "symbol":
                    self.edges.append(
                        EdgeRecord(
                            src=src_id,
                            dst=b.target_id,
                            kind="call",
                            confidence=CONFIDENCE_CERTAIN,
                            path=rel_path,
                            line=call.line,
                            via=b.via,
                        )
                    )
                return

            # 3f. Star-imported repo modules
            star_mods = self.file_star_imports.get(rel_path, [])
            if star_mods:
                matches: list[tuple[str, tuple[str, ...]]] = []
                for smod in star_mods:
                    tid, via_chain = self._resolve_symbol_in_file(smod, name)
                    if tid is not None:
                        matches.append((tid, via_chain))
                unique = {m[0]: m for m in matches}
                if len(unique) == 1:
                    tid, via_chain = next(iter(unique.values()))
                    self.edges.append(
                        EdgeRecord(
                            src=src_id,
                            dst=tid,
                            kind="call",
                            confidence=CONFIDENCE_INFERRED,
                            path=rel_path,
                            line=call.line,
                            via=_join_via(via_chain),
                        )
                    )
                    return
                if len(unique) > 1:
                    self.unresolved.append(
                        UnresolvedRecord(
                            src=src_id,
                            called_name=name,
                            path=rel_path,
                            line=call.line,
                            reason=REASON_CANDIDATE,
                            candidates=json.dumps(sorted(unique)[:20], ensure_ascii=False),
                        )
                    )
                    return

            # 3g. Builtin or external
            if name in _BUILTINS:
                return
            return

        # 4. Chained call expression `fn().m(...)`
        if call.kind == "call_attr" and call.receiver is not None and call.attr is not None:
            if self._is_external_expr(rel_path, call.receiver, local_bindings) or call.receiver in _BUILTINS:
                return
            ret_cls = self._infer_call_expr_return_class(
                rel_path,
                call.receiver,
                enclosing_class_id=enclosing_class_id,
                local_bindings=local_bindings,
                local_dotted=local_dotted,
                var_class=var_class,
            )
            if ret_cls is not None:
                if self._is_class_callable_attr(ret_cls, call.attr):
                    self.unresolved.append(
                        UnresolvedRecord(
                            src=src_id,
                            called_name=call.target,
                            path=rel_path,
                            line=call.line,
                            reason=REASON_DYNAMIC,
                            candidates="[]",
                        )
                    )
                    return
                if self._emit_method_call(src_id, rel_path, call, ret_cls, call.attr, CONFIDENCE_INFERRED, ""):
                    return
            self._emit_unresolved_attr_fallback(src_id, rel_path, call, call.attr)
            return

        # 5. Attribute call `receiver.attr(...)`
        if call.kind == "attr" and call.attr is not None:
            receiver = call.receiver
            attr = call.attr

            if receiver is None:
                self._emit_unresolved_attr_fallback(src_id, rel_path, call, attr)
                return

            # 5a. `self.m(...)` or `cls.m(...)` inside a class
            if receiver in ("self", "cls") and enclosing_class_id is not None:
                if self._is_class_callable_attr(enclosing_class_id, attr):
                    self.unresolved.append(
                        UnresolvedRecord(
                            src=src_id,
                            called_name=call.target,
                            path=rel_path,
                            line=call.line,
                            reason=REASON_DYNAMIC,
                            candidates="[]",
                        )
                    )
                    return
                method_id, ambiguous = self._lookup_method_on_class(enclosing_class_id, attr)
                if method_id is not None:
                    if not ambiguous:
                        self.edges.append(
                            EdgeRecord(
                                src=src_id,
                                dst=method_id,
                                kind="call",
                                confidence=CONFIDENCE_CERTAIN,
                                path=rel_path,
                                line=call.line,
                                via="",
                            )
                        )
                    else:
                        self.unresolved.append(
                            UnresolvedRecord(
                                src=src_id,
                                called_name=call.target,
                                path=rel_path,
                                line=call.line,
                                reason=REASON_CANDIDATE,
                                candidates=json.dumps([method_id], ensure_ascii=False),
                            )
                        )
                    return
                # Check if attr is a known callable-stored attribute anywhere or external base method
                if attr in self.repo_callable_attrs:
                    self.unresolved.append(
                        UnresolvedRecord(
                            src=src_id,
                            called_name=call.target,
                            path=rel_path,
                            line=call.line,
                            reason=REASON_DYNAMIC,
                            candidates="[]",
                        )
                    )
                    return
                return

            # 5b. `self.<field>.m(...)` (and chained `self.<f1>.<f2>.m(...)`)
            if receiver.startswith("self.") and enclosing_class_id is not None:
                field_parts = receiver.split(".")[1:]
                cur_cls: str | None = enclosing_class_id
                for part in field_parts:
                    if cur_cls is None:
                        break
                    cur_cls = self._lookup_class_attr_type(cur_cls, part)
                if cur_cls is not None:
                    if self._is_class_callable_attr(cur_cls, attr):
                        self.unresolved.append(
                            UnresolvedRecord(
                                src=src_id,
                                called_name=call.target,
                                path=rel_path,
                                line=call.line,
                                reason=REASON_DYNAMIC,
                                candidates="[]",
                            )
                        )
                        return
                    if self._emit_method_call(src_id, rel_path, call, cur_cls, attr, CONFIDENCE_INFERRED, ""):
                        return
                self._emit_unresolved_attr_fallback(src_id, rel_path, call, attr)
                return

            # 5c. Imported dotted module (`import a.b; a.b.func()`) or module alias (`mod.func()`)
            for dmap in (local_dotted, self.file_dotted_imports_runtime[rel_path]):
                if receiver in dmap:
                    b = dmap[receiver]
                    if b.kind == "external":
                        return
                    if b.kind == "module":
                        tid, via_chain = self._resolve_symbol_in_file(b.target_id, attr)
                        if tid is not None and tid in self.node_symbol:
                            self.edges.append(
                                EdgeRecord(
                                    src=src_id,
                                    dst=tid,
                                    kind="call",
                                    confidence=CONFIDENCE_CERTAIN,
                                    path=rel_path,
                                    line=call.line,
                                    via=_join_via(via_chain),
                                )
                            )
                        return

            # 5d. Single-segment receiver `x.m(...)`
            if "." not in receiver:
                # Local variable / param with inferred repo class -> 推断
                if receiver in var_class:
                    cls_id = var_class[receiver]
                    if cls_id is not None:
                        if self._is_class_callable_attr(cls_id, attr):
                            self.unresolved.append(
                                UnresolvedRecord(
                                    src=src_id,
                                    called_name=call.target,
                                    path=rel_path,
                                    line=call.line,
                                    reason=REASON_DYNAMIC,
                                    candidates="[]",
                                )
                            )
                            return
                        if self._emit_method_call(src_id, rel_path, call, cls_id, attr, CONFIDENCE_INFERRED, ""):
                            return
                    self._emit_unresolved_attr_fallback(src_id, rel_path, call, attr)
                    return

                # Known builtin/external local variable -> external
                if receiver in external_vars:
                    return

                # Unannotated param or local var -> do NOT confuse with module imports of same name!
                if self._is_param_or_local_var(rel_path, call.scope_qualname, receiver):
                    self._emit_unresolved_attr_fallback(src_id, rel_path, call, attr)
                    return

                # Same-file class (`MyClass.create()`) -> 确定
                if receiver in self.file_defs.get(rel_path, {}):
                    target_id = self.file_defs[rel_path][receiver]
                    if (
                        target_id in self.node_symbol
                        and self.node_symbol[target_id].kind == "class"
                        and self._emit_method_call(src_id, rel_path, call, target_id, attr, CONFIDENCE_CERTAIN, "")
                    ):
                        return

                # Explicitly imported module or class (local or module-level)
                binding = local_bindings.get(receiver) or self.file_bindings_runtime[rel_path].get(receiver)
                if binding is not None:
                    if binding.kind == "external":
                        return
                    if binding.kind == "module":
                        tid, via_chain = self._resolve_symbol_in_file(binding.target_id, attr)
                        if tid is not None and tid in self.node_symbol:
                            self.edges.append(
                                EdgeRecord(
                                    src=src_id,
                                    dst=tid,
                                    kind="call",
                                    confidence=CONFIDENCE_CERTAIN,
                                    path=rel_path,
                                    line=call.line,
                                    via=_join_via(via_chain),
                                )
                            )
                        return
                    if (
                        binding.kind == "symbol"
                        and binding.target_id in self.node_symbol
                        and self.node_symbol[binding.target_id].kind == "class"
                        and self._emit_method_call(
                            src_id, rel_path, call, binding.target_id, attr, CONFIDENCE_CERTAIN, binding.via
                        )
                    ):
                        return

                # Unknown receiver -> unresolved / external fallback
                self._emit_unresolved_attr_fallback(src_id, rel_path, call, attr)
                return

            # 5e. Multi-segment receiver `a.b.m(...)` (chained module or typed variable attr)
            parts = receiver.split(".")
            head = parts[0]
            if head in var_class and var_class[head] is not None:
                cur_cls = var_class[head]
                for part in parts[1:]:
                    if cur_cls is None:
                        break
                    cur_cls = self._lookup_class_attr_type(cur_cls, part)
                if cur_cls is not None and self._emit_method_call(
                    src_id, rel_path, call, cur_cls, attr, CONFIDENCE_INFERRED, ""
                ):
                    return

            # A local/param named like an imported module shadows it: never resolve through the import.
            if head not in local_bindings and self._is_param_or_local_var(rel_path, call.scope_qualname, head):
                if head not in external_vars:
                    self._emit_unresolved_attr_fallback(src_id, rel_path, call, attr)
                return

            head_binding = local_bindings.get(head) or self.file_bindings_runtime[rel_path].get(head)
            if head_binding is not None:
                if head_binding.kind == "external":
                    return
                if head_binding.kind == "module":
                    tid, via_str = self._resolve_expr_to_symbol(
                        rel_path,
                        f"{receiver}.{attr}",
                        allow_type_only=False,
                        local_bindings=local_bindings,
                        local_dotted=local_dotted,
                    )
                    if tid is not None and tid in self.node_symbol:
                        self.edges.append(
                            EdgeRecord(
                                src=src_id,
                                dst=tid,
                                kind="call",
                                confidence=CONFIDENCE_CERTAIN,
                                path=rel_path,
                                line=call.line,
                                via=via_str,
                            )
                        )
                        return

            self._emit_unresolved_attr_fallback(src_id, rel_path, call, attr)

    def _resolve_dispatch_target(self, file_path: str, raw_target: str) -> str | None:
        if raw_target in self.valid_node_ids:
            return raw_target
        local_id = f"{file_path}::{raw_target}"
        if local_id in self.valid_node_ids:
            return local_id
        matches = self.all_top_callables_by_name.get(raw_target, [])
        if len(matches) == 1:
            return matches[0]
        return None

    def _resolve_const_refs_and_aliases(self) -> None:
        # 1. Emit `read` edges from functions/modules to module-level `kind == "const"` nodes.
        seen_reads: set[tuple[str, str, int]] = set()
        for rel_path, facts in self.facts_by_path.items():
            for ref in facts.name_refs:
                src_id = rel_path if ref.scope_qualname is None else f"{rel_path}::{ref.scope_qualname}"
                if src_id not in self.valid_node_ids:
                    continue
                head = ref.expr.split(".", 1)[0]
                if ref.scope_qualname is not None and self._is_param_or_local_var(
                    rel_path, ref.scope_qualname, head
                ):
                    continue
                tid, via_str = self._resolve_expr_to_symbol(
                    rel_path,
                    ref.expr,
                    allow_type_only=False,
                    local_bindings=None,
                    local_dotted=None,
                )
                if tid is None or tid == src_id:
                    continue
                sym = self.node_symbol.get(tid)
                if sym is None or sym.kind != "const":
                    continue
                key = (src_id, tid, ref.line)
                if key in seen_reads:
                    continue
                seen_reads.add(key)
                self.edges.append(
                    EdgeRecord(
                        src=src_id,
                        dst=tid,
                        kind="read",
                        confidence=CONFIDENCE_CERTAIN,
                        path=rel_path,
                        line=ref.line,
                        via=via_str,
                    )
                )

        # 2. Materialize string-keyed registration aliases into `notes(tag='registered_name')`, and strings
        # merely held by a constant into `notes(tag='content')`. A registration whose target is not a
        # repo callable or class is dropped: blaming the enclosing scope would misdirect a lookup.
        seen_aliases: set[tuple[str, str, str]] = set()
        for rel_path, facts in self.facts_by_path.items():
            for alias_fact in facts.registered_aliases:
                if alias_fact.kind == "content":
                    tag, target_id = "content", f"{rel_path}::{alias_fact.scope_qualname}"
                    if target_id not in self.valid_node_ids:
                        continue
                else:
                    tag, target_id = "registered_name", self._resolve_registered_target(rel_path, facts, alias_fact)
                    if target_id is None:
                        continue
                akey = (tag, target_id, alias_fact.alias)
                if akey in seen_aliases:
                    continue
                seen_aliases.add(akey)
                self.notes.append(NoteRecord(node_id=target_id, tag=tag, text=alias_fact.alias, line=alias_fact.line))

    def _resolve_registered_target(
        self, rel_path: str, facts: FileFacts, alias_fact: RegisteredAliasFact
    ) -> str | None:
        """Repo function, method or class that a registered string stands for, or None when unproven."""
        expr = alias_fact.target_expr or ""
        scope = alias_fact.scope_qualname
        if alias_fact.kind == "decorator":
            target_id: str | None = f"{rel_path}::{expr}"
        else:
            local_bindings, local_dotted, _, _, _, class_id = self._build_local_scope_info(rel_path, facts, scope)
            head, _, rest = expr.partition(".")
            if head == "self" and class_id is not None:
                target_id = self._lookup_method_on_class(class_id, rest)[0]
            elif f"{rel_path}::{scope}.{expr}" in self.node_symbol:
                target_id = f"{rel_path}::{scope}.{expr}"
            elif head not in local_bindings and self._is_param_or_local_var(rel_path, scope, head):
                return None
            else:
                target_id = self._resolve_expr_to_symbol(
                    rel_path,
                    expr,
                    allow_type_only=False,
                    local_bindings=local_bindings,
                    local_dotted=local_dotted,
                )[0]
        sym = self.node_symbol.get(target_id or "")
        if sym is None or sym.kind not in ("function", "method", "class"):
            return None
        # `{"state": self.state}` stores a property's value, not the property.
        if any(d.rsplit(".", 1)[-1] in ("property", "cached_property") for d in sym.decorators):
            return None
        return target_id if target_id in self.valid_node_ids else None

    def _resolve_doc_edges_and_object_hints(self) -> None:
        # 1. Docstring Effects & Dispatches
        for node_id, parsed in self.parsed_docs.items():
            file_path = self.node_file.get(node_id, node_id if node_id in self.facts_by_path else "")

            for eff in parsed.effects:
                if eff.action in ("read", "write"):
                    obj_name = self.object_by_name_or_alias.get(eff.target)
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
                    else:
                        self.notes.append(
                            NoteRecord(
                                node_id=node_id,
                                tag="diag:unknown_effect_object",
                                text=f"Effects 引用的对象 '{eff.target}' 未在 codekeel.yaml objects 中登记",
                                line=eff.line,
                            )
                        )

            for disp in parsed.dispatches:
                for raw_target in disp.targets:
                    dst_id = self._resolve_dispatch_target(file_path, raw_target)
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

        # 2. Direct code references to configured object aliases (e.g. sqlite3.connect("state.sqlite3"))
        alias_write_nodes: set[str] = set()
        if self.alias_to_object:
            for rel_path, facts in self.facts_by_path.items():
                seen: set[tuple[str, str, str, int]] = set()
                for hint in facts.object_hints:
                    matched_alias: str | None = None
                    matched_obj: str | None = None
                    if hint.literal in self.alias_to_object:
                        matched_alias = hint.literal
                        matched_obj = self.alias_to_object[hint.literal]
                    else:
                        for alias, obj_name in self.alias_to_object.items():
                            if hint.literal.endswith("/" + alias) or hint.literal.endswith("\\" + alias):
                                matched_alias = alias
                                matched_obj = obj_name
                                break
                    if matched_obj is None or matched_alias is None:
                        continue
                    src_id = rel_path if hint.scope_qualname is None else f"{rel_path}::{hint.scope_qualname}"
                    dst_id = f"object:{matched_obj}"
                    key = (src_id, dst_id, hint.action, hint.line)
                    if key in seen:
                        continue
                    seen.add(key)
                    if hint.action == "write":
                        alias_write_nodes.add(src_id)
                    self.edges.append(
                        EdgeRecord(
                            src=src_id,
                            dst=dst_id,
                            kind=hint.action,
                            confidence=CONFIDENCE_INFERRED,
                            path=rel_path,
                            line=hint.line,
                            via=matched_alias,
                        )
                    )

        # 3. Note staleness & consistency diagnostics (Section 4.4)
        for node_id, sym in self.node_symbol.items():
            if sym.kind not in ("function", "method"):
                continue
            parsed = self.parsed_docs.get(node_id)
            if parsed is None:
                continue
            actual_params = [
                p.name
                for p in sym.params
                if not (sym.kind == "method" and p.name in ("self", "cls"))
            ]
            detected = set(sym.detected_effects)
            if node_id in alias_write_nodes:
                detected.add("write")
            for diag in diagnose_callable_notes(
                node_id,
                parsed,
                actual_params=actual_params,
                detected_effect_actions=sorted(detected),
                line_start=sym.line_start,
            ):
                self.notes.append(
                    NoteRecord(
                        node_id=node_id,
                        tag=f"diag:{diag.kind}",
                        text=diag.message,
                        line=diag.line,
                    )
                )


def resolve_python_repo(
    facts_by_path: dict[str, FileFacts],
    config: CodeKeelConfig,
) -> ResolvedRepo:
    """Resolve all Python files in a repository into nodes, edges, unresolved calls, notes, and files."""
    return _PythonRepoResolver(facts_by_path, config).resolve()
