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
    RegistrationFact,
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


@dataclass
class _LocalScope:
    """What names mean inside one function (or module) body, shared by every call made there."""

    rel_path: str
    qualname: str | None
    local_bindings: dict[str, _Binding] = field(default_factory=dict)
    local_dotted: dict[str, _Binding] = field(default_factory=dict)
    var_class: dict[str, str | None] = field(default_factory=dict)  # None: conflicting or unknown types
    callable_vars: set[str] = field(default_factory=set)
    external_vars: set[str] = field(default_factory=set)
    enclosing_class_id: str | None = None  # whose bases `super()` searches
    instance_class: dict[str, str] = field(default_factory=dict)  # `self`/`cls` -> class it stands for

    @property
    def src_id(self) -> str:
        return self.rel_path if self.qualname is None else f"{self.rel_path}::{self.qualname}"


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
        # File path -> top-level definitions whose name a later import binds again
        self.reimported_defs: dict[str, dict[str, str]] = {}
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
        self.classes_with_unknown_base: set[str] = set()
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
        self._find_reimported_definitions()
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
        need_unassigned = self._assign_files_to_subsystems()
        self._add_zone_and_subsystem_nodes(need_unassigned)
        self._add_object_nodes()
        for rel_path, facts in self.facts_by_path.items():
            self._add_file_node(rel_path, facts)
            for sym in facts.symbols:
                self._add_symbol_node(rel_path, sym)

        for node_ids in (*self.all_methods_by_name.values(), *self.all_top_callables_by_name.values()):
            node_ids.sort()

    def _add_node(self, node: NodeRecord) -> None:
        self.nodes.append(node)
        self.valid_node_ids.add(node.id)

    def _assign_files_to_subsystems(self) -> bool:
        """Fill `file_subsystem`; True if some file or object has no configured subsystem."""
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
        return need_unassigned

    def _add_zone_and_subsystem_nodes(self, need_unassigned: bool) -> None:
        zones_seen: set[str] = set()
        for sub in self.config.subsystems.values():
            zones_seen.add(sub.zone)
        if need_unassigned:
            zones_seen.add("unassigned")

        for zone in sorted(zones_seen):
            zid = f"zone:{zone}"
            self._add_node(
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

        for sub_id in sorted(self.config.subsystems):
            sub = self.config.subsystems[sub_id]
            summary_source = "yaml" if (sub.claim and not self.config.auto_partitioned) else "none"
            self._add_node(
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

            for psym in sub.planned_symbols:
                psym_id = f"{sub.id}::{psym}"
                self._add_node(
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

        if need_unassigned:
            self._add_node(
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

    def _add_object_nodes(self) -> None:
        for obj_name in sorted(self.config.objects):
            obj = self.config.objects[obj_name]
            owner = obj.owner if obj.owner in self.config.subsystems else "unassigned"
            oid = f"object:{obj_name}"
            self._add_node(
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

    def _add_file_node(self, rel_path: str, facts: FileFacts) -> None:
        self.files.append(FileRecord(path=rel_path, sha=facts.sha, parse_error=facts.parse_error))
        sub_id = self.file_subsystem[rel_path]
        file_doc = parse_docstring(rel_path, facts.module_doc, facts.module_doc_line)
        self.parsed_docs[rel_path] = file_doc
        self.notes.extend(file_doc.notes)

        self._add_node(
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

        self.file_defs[rel_path] = {}
        self.symbol_facts[rel_path] = {}

    def _add_symbol_node(self, rel_path: str, sym: SymbolFact) -> None:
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

        self._add_node(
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
        self.symbol_facts[rel_path][sym.qualname] = sym
        self.node_symbol[node_id] = sym
        self.node_file[node_id] = rel_path

        if sym.parent_qualname is None:
            self.file_defs[rel_path][sym.name] = node_id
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

    def _find_reimported_definitions(self) -> None:
        """`def f` followed by `from m import f`: the later line wins, unless its import is conditional.

        Calls in the file therefore list both. Other files see the import when it leads into the
        repository, and the definition otherwise (`try: from _speedups import f`).
        """
        for rel_path, facts in self.facts_by_path.items():
            defs = self.file_defs[rel_path]
            reimported = self.reimported_defs[rel_path] = {}
            for imp in facts.imports:
                name = imp.asname or imp.name
                if imp.is_local or imp.is_type_only or not imp.is_from or name not in defs:
                    continue
                if imp.line > self.symbol_facts[rel_path][name].line_start:
                    reimported[name] = defs[name]
                    if self._resolve_module_path(rel_path, imp.module, imp.level) is not None:
                        del defs[name]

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
            # 没有 __init__.py 的目录也是包：它没有自己的文件，但能从中导入子模块
            full_name = f"{imp.module}.{imp.name}".lstrip(".")
            submodule = self._resolve_module_path(file_path, full_name, imp.level)
            if submodule is None:
                return _Binding("external", full_name, "", imp.is_type_only), None, bound_name, None
            edge = EdgeRecord(
                src=src_node,
                dst=submodule,
                kind=edge_kind,
                confidence=CONFIDENCE_CERTAIN,
                path=file_path,
                line=imp.line,
                via="",
            )
            return _Binding("module", submodule, "", imp.is_type_only), edge, bound_name, None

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

                if seen_unknown:
                    self.classes_with_unknown_base.add(cls_id)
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

    def _build_local_scope(
        self,
        rel_path: str,
        facts: FileFacts,
        scope_qualname: str | None,
        _cache: dict[str | None, _LocalScope] | None = None,
    ) -> _LocalScope:
        """Local imports, inferred classes of locals, callable and known-external locals, enclosing class."""
        if _cache is not None and scope_qualname in _cache:
            return _cache[scope_qualname]
        scope = _LocalScope(rel_path, scope_qualname)
        if _cache is not None:
            _cache[scope_qualname] = scope
        sym = self.symbol_facts[rel_path].get(scope_qualname) if scope_qualname is not None else None
        if sym is None:
            return scope
        local_bindings = scope.local_bindings
        local_dotted = scope.local_dotted
        var_class = scope.var_class
        callable_vars = scope.callable_vars
        external_vars = scope.external_vars
        enclosing_class_id: str | None = None

        # Walk up enclosing scopes to find enclosing class (covers methods and closures inside methods)
        # and the nearest lexical enclosing function/method for closure variable inheritance.
        cur_sym: SymbolFact | None = sym
        enclosing_fn_qual: str | None = None
        while cur_sym is not None and cur_sym.parent_qualname is not None:
            parent_sym = self.symbol_facts[rel_path].get(cur_sym.parent_qualname)
            if parent_sym is None:
                break
            if parent_sym.kind == "class":
                if enclosing_class_id is None:
                    enclosing_class_id = f"{rel_path}::{parent_sym.qualname}"
            elif enclosing_fn_qual is None and parent_sym.kind in ("function", "method"):
                enclosing_fn_qual = parent_sym.qualname
            cur_sym = parent_sym
        for name in ("self", "cls"):
            class_id = self._instance_class(rel_path, scope_qualname, name)
            if class_id is not None:
                scope.instance_class[name] = class_id
        self_class_id = scope.instance_class.get("self")

        # Function-local imports (collected first so we know which names are shadowed locally)
        own_local_imports: set[str] = set()
        for imp in facts.imports:
            if imp.scope_qualname != scope_qualname or imp.is_type_only:
                continue
            binding, _, bound_name, extra = self._resolve_import_fact(rel_path, facts, imp)
            if binding is not None and bound_name is not None and bound_name != "*":
                local_bindings[bound_name] = binding
                own_local_imports.add(bound_name)
                if extra is not None and extra != bound_name:
                    target_file = self._resolve_module_path(rel_path, extra, 0)
                    local_dotted[extra] = (
                        _Binding("module", target_file, "", False)
                        if target_file is not None
                        else _Binding("external", extra, "", False)
                    )

        # Lexical closure inheritance (outer-to-inner): inherit enclosing function/method bindings
        # only when not shadowed by this scope's own parameters, assignments, or local imports.
        local_names = {p.name for p in sym.params} | {vb.var_name for vb in sym.var_bindings}
        shadowed_names = local_names | set(sym.local_names) | own_local_imports | set(scope.instance_class)
        inherited_vars: set[str] = set()
        if enclosing_fn_qual is not None and enclosing_fn_qual != scope_qualname:
            outer_scope = self._build_local_scope(rel_path, facts, enclosing_fn_qual, _cache=_cache)
            for k, b in outer_scope.local_bindings.items():
                if k not in shadowed_names and k not in local_bindings:
                    local_bindings[k] = b
            for k, b in outer_scope.local_dotted.items():
                if k.split(".", 1)[0] not in shadowed_names and k not in local_dotted:
                    local_dotted[k] = b
            for k, cid in outer_scope.var_class.items():
                if k not in shadowed_names:
                    var_class[k] = cid
                    inherited_vars.add(k)
            for k in outer_scope.callable_vars:
                if k not in shadowed_names:
                    callable_vars.add(k)
                    inherited_vars.add(k)
            for k in outer_scope.external_vars:
                if k not in shadowed_names:
                    external_vars.add(k)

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
        deferred = []

        # Parameters
        for p in sym.params:
            if p.name in scope.instance_class:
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
        deferrable_heads = local_names | inherited_vars
        for vb in sym.var_bindings:
            head = vb.expr.split(".", 1)[0]
            if vb.kind in ("call_result", "with_call", "alias") and head in deferrable_heads and head not in scope.instance_class:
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
                    self_class_id=self_class_id,
                    local_bindings=local_bindings,
                    local_dotted=local_dotted,
                    var_class={},
                )
                if vb.kind == "with_call" and inferred is not None:
                    inferred = self._enter_result_class(inferred)
                _set_var_class(vb.var_name, inferred)
            elif vb.kind == "alias" and vb.expr.startswith("self.") and self_class_id is not None:
                attr = vb.expr[5:]
                cid = None if "." in attr else self._lookup_class_attr_type(self_class_id, attr)
                if cid is None and "." not in attr and self._is_class_callable_attr(self_class_id, attr):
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

        scope.enclosing_class_id = enclosing_class_id
        return scope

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
        self_class_id: str | None,
        local_bindings: dict[str, _Binding],
        local_dotted: dict[str, _Binding],
        var_class: dict[str, str | None],
    ) -> str | None:
        # 1. `self.make_writer`
        if callee_expr.startswith("self.") and self_class_id is not None:
            rest = callee_expr[5:]
            if "." not in rest:
                method_id, ambiguous = self._lookup_method_on_class(self_class_id, rest)
                if method_id and not ambiguous and method_id in self.func_return_class:
                    return self.func_return_class[method_id]
            else:
                attr, meth = rest.split(".", 1)
                if "." not in meth:
                    attr_cls = self._lookup_class_attr_type(self_class_id, attr)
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
            scopes: dict[str | None, _LocalScope] = {}

            for call in facts.calls:
                sq = call.scope_qualname
                if sq not in scopes:
                    scopes[sq] = self._build_local_scope(rel_path, facts, sq, _cache=scopes)
                self._resolve_single_call(scopes[sq], call)

            for reg in facts.registrations:
                sq = reg.scope_qualname
                if sq not in scopes:
                    scopes[sq] = self._build_local_scope(rel_path, facts, sq, _cache=scopes)
                self._resolve_registration(scopes[sq], reg)

    def _resolve_registration(self, scope: _LocalScope, reg: RegistrationFact) -> None:
        rel_path = scope.rel_path
        # Decorator registration targets a qualname in the same file
        local_target_id = f"{rel_path}::{reg.target_expr}"
        shadowed = "." not in reg.target_expr and self._is_param_or_local_var(
            rel_path, scope.qualname, reg.target_expr
        )
        dst_id: str | None = None
        if local_target_id in self.valid_node_ids and not shadowed:
            dst_id = local_target_id
        elif not shadowed:
            dst_id, _ = self._resolve_expr_to_symbol(
                rel_path,
                reg.target_expr,
                allow_type_only=False,
                local_bindings=scope.local_bindings,
                local_dotted=scope.local_dotted,
            )
        if dst_id is not None and dst_id in self.node_symbol:
            self.edges.append(
                EdgeRecord(
                    src=scope.src_id,
                    dst=dst_id,
                    kind="register",
                    confidence=CONFIDENCE_CERTAIN,
                    path=rel_path,
                    line=reg.line,
                    via=f"{reg.container}.{reg.method}",
                )
            )

    def _resolve_nested_function(
        self, rel_path: str, scope_qualname: str | None, name: str
    ) -> tuple[str | None, bool]:
        """Nested function visible under `name`, and whether its scope also binds the name otherwise.

        The nearest scope binding the name decides; class bodies are not enclosing scopes.
        """
        sym_map = self.symbol_facts[rel_path]
        sym = sym_map.get(scope_qualname or "")
        while sym is not None:
            if sym.kind != "class":
                rebound = self._binds_name(sym, name)
                if f"{sym.qualname}.{name}" in sym_map:
                    return f"{rel_path}::{sym.qualname}.{name}", rebound
                if rebound:
                    break
            sym = sym_map.get(sym.parent_qualname or "")
        return None, False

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
            if self._binds_name(sym, name):
                return True
            cur = sym.parent_qualname
        return False

    @staticmethod
    def _binds_name(sym: SymbolFact, name: str) -> bool:
        """True if `name` is a parameter or an assigned local of `sym` itself."""
        return (
            name in sym.local_names
            or any(p.name == name for p in sym.params)
            or any(vb.var_name == name for vb in sym.var_bindings)
        )

    def _instance_class(self, rel_path: str, scope_qualname: str | None, name: str) -> str | None:
        """Class that `self` or `cls` stands for in a scope: the first parameter of the method binding it.

        A nested function or static method with its own `self` parameter may receive any object.
        """
        sym_map = self.symbol_facts[rel_path]
        sym = sym_map.get(scope_qualname or "")
        while sym is not None and (sym.kind == "class" or not self._binds_name(sym, name)):
            sym = sym_map.get(sym.parent_qualname or "")
        if sym is None or sym.kind != "method" or not sym.params or sym.params[0].name != name:
            return None
        is_static = any(d.rsplit(".", 1)[-1] == "staticmethod" for d in sym.decorators)
        return None if is_static or name in sym.local_names else f"{rel_path}::{sym.parent_qualname}"

    def _emit_call(self, scope: _LocalScope, call: CallFact, dst: str, confidence: str, via: str = "") -> None:
        self.edges.append(
            EdgeRecord(
                src=scope.src_id,
                dst=dst,
                kind="call",
                confidence=confidence,
                path=scope.rel_path,
                line=call.line,
                via=via,
            )
        )

    def _emit_unresolved(
        self, scope: _LocalScope, call: CallFact, reason: str, candidates: list[str] | tuple[str, ...] = ()
    ) -> None:
        self.unresolved.append(
            UnresolvedRecord(
                src=scope.src_id,
                called_name=call.target,
                path=scope.rel_path,
                line=call.line,
                reason=reason,
                candidates=json.dumps(candidates[:20], ensure_ascii=False),
            )
        )

    def _emit_unresolved_attr_fallback(self, scope: _LocalScope, call: CallFact) -> bool:
        """Report a call on an unknown receiver; False if its attribute name looks external."""
        attr = call.attr
        # 1. Candidate methods/functions in repo (候选 / 常见名), per Section 3.4
        candidates = self.all_methods_by_name.get(attr) or self.all_top_callables_by_name.get(attr)
        if candidates:
            reason = REASON_COMMON_NAME if attr in BUILTIN_COMMON_METHOD_NAMES else REASON_CANDIDATE
            self._emit_unresolved(scope, call, reason, candidates)
            return True
        # 2. No repo method of that name: external, unless it is a callable-stored field -> 动态
        if attr in self.repo_callable_attrs:
            self._emit_unresolved(scope, call, REASON_DYNAMIC)
            return True
        return False

    def _emit_method_call(
        self, scope: _LocalScope, call: CallFact, class_id: str, confidence: str, via: str = ""
    ) -> bool:
        """Emit `call` to its attr found on `class_id`'s MRO; an unknown external base that precedes
        the defining repo class makes it a 候选 instead. Returns False if no repo method matched."""
        method_id, ambiguous = self._lookup_method_on_class(class_id, call.attr)
        if method_id is None:
            return False
        if ambiguous:
            self._emit_unresolved(scope, call, REASON_CANDIDATE, [method_id])
        else:
            self._emit_call(scope, call, method_id, confidence, via)
        return True

    def _emit_module_member_call(self, scope: _LocalScope, call: CallFact, module_path: str) -> None:
        """`mod.f(...)` with `mod` a repo module; a member the module does not define is left out."""
        tid, via_chain = self._resolve_symbol_in_file(module_path, call.attr)
        if tid is not None and tid in self.node_symbol:
            self._emit_call(scope, call, tid, CONFIDENCE_CERTAIN, _join_via(via_chain))

    def _resolve_single_call(self, scope: _LocalScope, call: CallFact) -> None:
        """Route one call to the resolver for its syntactic form; each form emits at most one record."""
        if call.kind == "dynamic":  # d[k](), getattr(...)(), fn()()
            self._emit_unresolved(scope, call, REASON_DYNAMIC)
        elif call.kind == "name":
            self._resolve_name_call(scope, call)
        elif call.attr is None:
            return
        elif call.kind == "super":
            self._resolve_super_call(scope, call)
        elif call.kind == "call_attr" and call.receiver is not None:
            self._resolve_chained_call(scope, call)
        elif call.kind == "attr":
            self._resolve_attr_call(scope, call)

    def _resolve_super_call(self, scope: _LocalScope, call: CallFact) -> None:
        """`super().m(...)`"""
        if scope.enclosing_class_id is None:
            return
        method_id, ambiguous = self._lookup_method_on_class(scope.enclosing_class_id, call.attr, skip_self=True)
        if method_id is None:  # defined by an external base
            return
        if ambiguous:
            self._emit_unresolved(scope, call, REASON_CANDIDATE, [method_id])
        else:
            self._emit_call(scope, call, method_id, CONFIDENCE_CERTAIN, "super")

    def _resolve_name_call(self, scope: _LocalScope, call: CallFact) -> None:
        """`f(...)`: innermost meaning of the name wins, from nested functions out to star imports."""
        rel_path = scope.rel_path
        name = call.target

        nested_id, rebound = self._resolve_nested_function(rel_path, scope.qualname, name)
        if name in scope.local_bindings:
            rebound = nested_id == f"{scope.src_id}.{name}"  # defined and imported in the same function
            if not rebound:
                self._emit_imported_name_call(scope, call, scope.local_bindings[name])
                return
        if nested_id is not None:
            if rebound:
                self._emit_unresolved(scope, call, REASON_CANDIDATE, [nested_id])
            else:
                self._emit_call(scope, call, nested_id, CONFIDENCE_CERTAIN)
            return

        if name == "cls" and "cls" in scope.instance_class and self._is_classmethod(scope):
            self._emit_call(scope, call, scope.instance_class["cls"], CONFIDENCE_CERTAIN)
            return

        # Parameter or local callable variable: never guess
        if name in scope.callable_vars or self._is_param_or_local_var(rel_path, scope.qualname, name):
            self._emit_unresolved(scope, call, REASON_DYNAMIC)
            return

        if name in self.reimported_defs[rel_path]:
            imported = self.file_bindings_runtime[rel_path].get(name)
            candidates = {self.reimported_defs[rel_path][name]}
            if imported is not None and imported.kind == "symbol":
                candidates.add(imported.target_id)
            self._emit_unresolved(scope, call, REASON_CANDIDATE, sorted(candidates))
            return

        if name in self.file_defs[rel_path]:
            self._emit_call(scope, call, self.file_defs[rel_path][name], CONFIDENCE_CERTAIN)
            return

        if name in self.file_bindings_runtime[rel_path]:
            self._emit_imported_name_call(scope, call, self.file_bindings_runtime[rel_path][name])
            return

        self._resolve_star_imported_call(scope, call)

    def _emit_imported_name_call(self, scope: _LocalScope, call: CallFact, binding: _Binding) -> None:
        # Calling an external name, or a module object, is not a call into the repo.
        if binding.kind == "symbol":
            self._emit_call(scope, call, binding.target_id, CONFIDENCE_CERTAIN, binding.via)

    def _is_classmethod(self, scope: _LocalScope) -> bool:
        sym = self.symbol_facts[scope.rel_path].get(scope.qualname or "")
        return (
            sym is not None
            and sym.kind == "method"
            and any(d.rsplit(".", 1)[-1] == "classmethod" for d in sym.decorators)
        )

    def _resolve_star_imported_call(self, scope: _LocalScope, call: CallFact) -> None:
        """A name no scope explains: look in `from repo_mod import *` sources, else builtin/external."""
        matches: dict[str, tuple[str, ...]] = {}
        for star_module in self.file_star_imports.get(scope.rel_path, []):
            tid, via_chain = self._resolve_symbol_in_file(star_module, call.target)
            if tid is not None:
                matches[tid] = via_chain
        if len(matches) == 1:
            tid, via_chain = next(iter(matches.items()))
            self._emit_call(scope, call, tid, CONFIDENCE_INFERRED, _join_via(via_chain))
        elif matches:
            self._emit_unresolved(scope, call, REASON_CANDIDATE, sorted(matches))

    def _resolve_chained_call(self, scope: _LocalScope, call: CallFact) -> None:
        """`fn().m(...)`: the receiver is whatever class `fn` returns."""
        if (
            self._is_external_expr(scope.rel_path, call.receiver, scope.local_bindings)
            or call.receiver in _BUILTINS
        ):
            return
        returned_class = self._infer_call_expr_return_class(
            scope.rel_path,
            call.receiver,
            self_class_id=scope.instance_class.get("self"),
            local_bindings=scope.local_bindings,
            local_dotted=scope.local_dotted,
            var_class=scope.var_class,
        )
        self._resolve_typed_receiver(scope, call, returned_class)

    def _resolve_attr_call(self, scope: _LocalScope, call: CallFact) -> None:
        """`receiver.attr(...)`, by the form of the receiver."""
        receiver = call.receiver
        if receiver is None:
            self._emit_unresolved_attr_fallback(scope, call)
            return
        head, *fields = receiver.split(".")
        if head in scope.instance_class:
            class_id = scope.instance_class[head]
            if not fields:
                self._resolve_self_call(scope, call, class_id)
                return
            if head == "self":
                self._resolve_typed_receiver(scope, call, self._follow_attr_types(class_id, fields))
                return

        # `import a.b; a.b.func()` or a module alias `mod.func()`
        hidden = head not in scope.local_bindings and self._is_param_or_local_var(
            scope.rel_path, scope.qualname, head
        )
        for dotted_imports in (scope.local_dotted, self.file_dotted_imports_runtime[scope.rel_path]):
            if receiver in dotted_imports and not hidden:
                binding = dotted_imports[receiver]
                if binding.kind == "module":
                    self._emit_module_member_call(scope, call, binding.target_id)
                return

        if "." in receiver:
            self._resolve_dotted_receiver_call(scope, call, receiver)
        else:
            self._resolve_simple_receiver_call(scope, call, receiver)

    def _resolve_self_call(self, scope: _LocalScope, call: CallFact, class_id: str) -> None:
        """`self.m(...)` or `cls.m(...)` inside a class"""
        if self._is_class_callable_attr(class_id, call.attr):
            self._emit_unresolved(scope, call, REASON_DYNAMIC)
        elif self._emit_method_call(scope, call, class_id, CONFIDENCE_CERTAIN):
            return
        elif not self._may_inherit_externally(class_id):
            # A mixin calling a method of the class it is mixed into, or a callable stored in a field.
            if not self._emit_unresolved_attr_fallback(scope, call):
                self._emit_unresolved(scope, call, REASON_DYNAMIC)
        elif call.attr in self.repo_callable_attrs:
            self._emit_unresolved(scope, call, REASON_DYNAMIC)

    def _may_inherit_externally(self, class_id: str) -> bool:
        return any(cid in self.classes_with_unknown_base for cid in self.class_mro.get(class_id, [class_id]))

    def _follow_attr_types(self, class_id: str, attrs: list[str]) -> str | None:
        cur: str | None = class_id
        for attr in attrs:
            if cur is None:
                return None
            cur = self._lookup_class_attr_type(cur, attr)
        return cur

    def _resolve_typed_receiver(self, scope: _LocalScope, call: CallFact, class_id: str | None) -> None:
        """A receiver whose class was inferred (`class_id`), or could not be (None)."""
        if class_id is not None:
            if self._is_class_callable_attr(class_id, call.attr):
                self._emit_unresolved(scope, call, REASON_DYNAMIC)
                return
            if self._emit_method_call(scope, call, class_id, CONFIDENCE_INFERRED):
                return
        self._emit_unresolved_attr_fallback(scope, call)

    def _resolve_simple_receiver_call(self, scope: _LocalScope, call: CallFact, receiver: str) -> None:
        """`x.m(...)`: x is a typed local, an untyped local, a class of this file, or an import."""
        rel_path = scope.rel_path
        if receiver in scope.var_class:
            self._resolve_typed_receiver(scope, call, scope.var_class[receiver])
            return
        if receiver in scope.external_vars:
            return
        # An untyped param or local must not be confused with a module import of the same name.
        if self._is_param_or_local_var(rel_path, scope.qualname, receiver):
            self._emit_unresolved_attr_fallback(scope, call)
            return

        # `MyClass.create()` on a class of this file
        if self._emit_class_member_call(scope, call, self.file_defs[rel_path].get(receiver)):
            return

        binding = scope.local_bindings.get(receiver) or self.file_bindings_runtime[rel_path].get(receiver)
        if binding is not None:
            if binding.kind == "external":
                return
            if binding.kind == "module":
                self._emit_module_member_call(scope, call, binding.target_id)
                return
            if self._emit_class_member_call(scope, call, binding.target_id, binding.via):
                return
        self._emit_unresolved_attr_fallback(scope, call)

    def _emit_class_member_call(
        self, scope: _LocalScope, call: CallFact, target_id: str | None, via: str = ""
    ) -> bool:
        """`C.m(...)` with `target_id` the symbol C names; False unless it is a repo class having m."""
        sym = self.node_symbol.get(target_id)
        return (
            sym is not None
            and sym.kind == "class"
            and self._emit_method_call(scope, call, target_id, CONFIDENCE_CERTAIN, via)
        )

    def _resolve_dotted_receiver_call(self, scope: _LocalScope, call: CallFact, receiver: str) -> None:
        """`a.b.m(...)`: attribute chain of a typed local, or a path through an imported module."""
        rel_path = scope.rel_path
        head, *attrs = receiver.split(".")
        head_class = scope.var_class.get(head)
        if head_class is not None:
            receiver_class = self._follow_attr_types(head_class, attrs)
            if receiver_class is not None and self._emit_method_call(
                scope, call, receiver_class, CONFIDENCE_INFERRED
            ):
                return

        # A local/param named like an imported module shadows it: never resolve through the import.
        if head not in scope.local_bindings and self._is_param_or_local_var(rel_path, scope.qualname, head):
            if head not in scope.external_vars:
                self._emit_unresolved_attr_fallback(scope, call)
            return

        binding = scope.local_bindings.get(head) or self.file_bindings_runtime[rel_path].get(head)
        if binding is not None and binding.kind == "external":
            return
        if binding is not None and binding.kind == "module":
            tid, via = self._resolve_expr_to_symbol(
                rel_path,
                f"{receiver}.{call.attr}",
                allow_type_only=False,
                local_bindings=scope.local_bindings,
                local_dotted=scope.local_dotted,
            )
            if tid is not None and tid in self.node_symbol:
                self._emit_call(scope, call, tid, CONFIDENCE_CERTAIN, via)
                return
        self._emit_unresolved_attr_fallback(scope, call)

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
            local = self._build_local_scope(rel_path, facts, scope)
            head, _, rest = expr.partition(".")
            if head in local.instance_class:
                target_id = self._lookup_method_on_class(local.instance_class[head], rest)[0]
            elif f"{rel_path}::{scope}.{expr}" in self.node_symbol:
                target_id = f"{rel_path}::{scope}.{expr}"
            elif head not in local.local_bindings and self._is_param_or_local_var(rel_path, scope, head):
                return None
            else:
                target_id = self._resolve_expr_to_symbol(
                    rel_path,
                    expr,
                    allow_type_only=False,
                    local_bindings=local.local_bindings,
                    local_dotted=local.local_dotted,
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
