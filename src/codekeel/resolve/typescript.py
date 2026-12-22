"""Deterministic TypeScript/TSX module, re-export, tsconfig, and call resolver (Section 8.2)."""

from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from codekeel.config import CodeKeelConfig, normalize_rel_path
from codekeel.extract.notes import ParsedDocstring, diagnose_callable_notes, parse_tsdoc
from codekeel.extract.typescript import TSFileFacts, TSSymbolFact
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

TS_COMMON_METHOD_NAMES: frozenset[str] = frozenset(
    {
        # Array / String / Map / Set / Promise / Object / DOM / Console
        "map", "filter", "reduce", "forEach", "push", "pop", "shift", "unshift",
        "slice", "splice", "concat", "join", "split", "trim", "trimStart", "trimEnd",
        "replace", "replaceAll", "match", "includes", "indexOf", "lastIndexOf",
        "find", "findIndex", "some", "every", "sort", "reverse", "flat", "flatMap",
        "keys", "values", "entries", "get", "set", "has", "delete", "clear", "add",
        "then", "catch", "finally", "toString", "valueOf", "toFixed", "toLowerCase",
        "toUpperCase", "startsWith", "endsWith", "padStart", "padEnd", "charAt",
        "substring", "substr", "log", "warn", "error", "info", "debug", "trace",
        "parse", "stringify", "assign", "freeze", "from", "isArray", "create",
        "now", "min", "max", "abs", "floor", "ceil", "round", "sqrt", "pow",
        "sin", "cos", "tan", "atan2", "hypot", "clamp", "addEventListener",
        "removeEventListener", "dispatchEvent", "querySelector", "querySelectorAll",
        "getElementById", "getBoundingClientRect", "preventDefault", "stopPropagation",
        "focus", "blur", "close", "abort", "json", "text", "blob", "arrayBuffer",
        "clone", "append", "getAll", "test", "exec", "resolve", "reject", "all",
        "race", "allSettled", "bind", "call", "apply", "emit", "on", "off", "once",
        "open", "send", "write", "read", "destroy", "dispose", "reset", "update",
        "render", "setState", "getItem", "setItem", "removeItem",
    }
)

_TS_BUILTIN_GLOBALS: frozenset[str] = frozenset(
    {
        "fetch", "setTimeout", "clearTimeout", "setInterval", "clearInterval",
        "requestAnimationFrame", "cancelAnimationFrame", "queueMicrotask",
        "encodeURIComponent", "decodeURIComponent", "encodeURI", "decodeURI",
        "parseInt", "parseFloat", "isNaN", "isFinite", "Number", "String", "Boolean",
        "Object", "Array", "Map", "Set", "WeakMap", "WeakSet", "Date", "RegExp",
        "Error", "TypeError", "RangeError", "SyntaxError", "Promise", "Symbol",
        "BigInt", "Math", "JSON", "URL", "URLSearchParams", "Headers", "Request",
        "Response", "AbortController", "FormData", "Blob", "File", "FileReader",
        "WebSocket", "EventSource", "BroadcastChannel", "ResizeObserver",
        "IntersectionObserver", "MutationObserver", "PerformanceObserver",
        "Intl", "Reflect", "Proxy", "Uint8Array", "Int32Array", "Float32Array",
        "Float64Array", "ArrayBuffer", "DataView", "TextEncoder", "TextDecoder",
        "structuredClone", "atob", "btoa", "console", "window", "document",
        "navigator", "location", "history", "performance", "crypto", "globalThis",
        "process", "Buffer", "require", "describe", "it", "test", "expect",
        "beforeEach", "afterEach", "beforeAll", "afterAll", "vi", "jest",
    }
)

_TS_EXT_REMAP: dict[str, tuple[str, ...]] = {
    ".js": (".ts", ".tsx", ".d.ts", ".js"),
    ".jsx": (".tsx", ".ts", ".jsx"),
    ".mjs": (".mts", ".d.mts", ".mjs"),
    ".cjs": (".cts", ".d.cts", ".cjs"),
}
_TS_IMPLICIT_EXTS: tuple[str, ...] = (".ts", ".tsx", ".mts", ".cts", ".d.ts")
_TS_INDEX_FILES: tuple[str, ...] = ("index.ts", "index.tsx", "index.mts", "index.cts", "index.d.ts")


@dataclass(frozen=True)
class TSConfigSpec:
    dir_rel: str  # POSIX dir containing tsconfig.json ("" for repo root)
    base_url: str | None  # repo-relative POSIX path
    paths: dict[str, tuple[str, ...]]  # pattern -> target templates (relative to base_url or dir_rel)


@dataclass(frozen=True)
class ResolvedTSRepo:
    nodes: tuple[NodeRecord, ...]
    edges: tuple[EdgeRecord, ...]
    unresolved: tuple[UnresolvedRecord, ...]
    notes: tuple[NoteRecord, ...]
    files: tuple[FileRecord, ...]
    parsed_docs: dict[str, ParsedDocstring]


def _strip_jsonc(raw: str) -> str:
    """Remove // comments, /* */ block comments, and trailing commas while preserving strings."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    escape = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    # Remove trailing commas before `}` or `]`
    return re.sub(r",(\s*[}\]])", r"\1", cleaned)


def _load_single_tsconfig(
    repo_root: Path,
    tsconfig_path: Path,
    visited: set[Path],
) -> tuple[str | None, dict[str, tuple[str, ...]]]:
    """Load `(base_url_rel, paths_map)` resolving `extends` chain recursively."""
    resolved = tsconfig_path.resolve()
    if resolved in visited or not resolved.is_file():
        return None, {}
    visited.add(resolved)

    try:
        raw = resolved.read_text(encoding="utf-8", errors="replace")
        data = json.loads(_strip_jsonc(raw))
    except (OSError, json.JSONDecodeError, ValueError):
        return None, {}
    if not isinstance(data, dict):
        return None, {}

    parent_base: str | None = None
    parent_paths: dict[str, tuple[str, ...]] = {}
    extends_raw = data.get("extends")
    if isinstance(extends_raw, str) and extends_raw.strip():
        ext_rel = extends_raw.strip()
        cand = resolved.parent / ext_rel
        if not cand.is_file() and not ext_rel.endswith(".json"):
            cand = resolved.parent / f"{ext_rel}.json"
        if cand.is_file():
            parent_base, parent_paths = _load_single_tsconfig(repo_root, cand, visited)

    opts = data.get("compilerOptions")
    if not isinstance(opts, dict):
        return parent_base, parent_paths

    base_url = parent_base
    if isinstance(opts.get("baseUrl"), str) and opts["baseUrl"].strip():
        bu_abs = (resolved.parent / opts["baseUrl"].strip()).resolve()
        try:
            base_url = normalize_rel_path(bu_abs.relative_to(repo_root.resolve()).as_posix())
        except ValueError:
            base_url = None

    merged_paths = dict(parent_paths)
    raw_paths = opts.get("paths")
    if isinstance(raw_paths, dict):
        for pat, targets in raw_paths.items():
            if isinstance(pat, str) and isinstance(targets, list):
                merged_paths[pat] = tuple(str(t) for t in targets if isinstance(t, str))

    return base_url, merged_paths


def discover_tsconfigs(repo_root: Path) -> list[TSConfigSpec]:
    """Find all tsconfig.json files in repo_root (ignoring node_modules/dist/build)."""
    root = repo_root.resolve()
    specs: list[TSConfigSpec] = []
    ignored = {"node_modules", ".git", "dist", "build", ".codekeel", "__pycache__", ".venv", "venv"}

    def _walk(cur: Path) -> None:
        for entry in sorted(cur.iterdir(), key=lambda p: p.name):
            if entry.is_dir():
                if entry.name in ignored:
                    continue
                _walk(entry)
            elif entry.is_file() and entry.name == "tsconfig.json":
                base_url, paths = _load_single_tsconfig(root, entry, set())
                rel_dir = normalize_rel_path(entry.parent.relative_to(root).as_posix())
                if rel_dir == ".":
                    rel_dir = ""
                specs.append(TSConfigSpec(dir_rel=rel_dir, base_url=base_url, paths=paths))

    if root.is_dir():
        _walk(root)
    # Longest dir_rel first so nearest ancestor tsconfig wins
    specs.sort(key=lambda s: (-len(s.dir_rel), s.dir_rel))
    return specs


def _find_tsconfig_for_file(rel_path: str, specs: list[TSConfigSpec]) -> TSConfigSpec | None:
    for spec in specs:
        if not spec.dir_rel or rel_path == spec.dir_rel or rel_path.startswith(spec.dir_rel + "/"):
            return spec
    return None


def _try_file_candidates(base_posix: str, known_files: set[str]) -> str | None:
    norm = normalize_rel_path(posixpath.normpath(base_posix))
    if norm.startswith(".."):
        return None
    if norm in known_files:
        return norm
    # Remap .js/.mjs/.cjs/.jsx to TS sources
    for ext, targets in _TS_EXT_REMAP.items():
        if norm.endswith(ext):
            stem = norm[: -len(ext)]
            for t_ext in targets:
                cand = stem + t_ext
                if cand in known_files:
                    return cand
    # Implicit extensions
    for ext in _TS_IMPLICIT_EXTS:
        cand = norm + ext
        if cand in known_files:
            return cand
    # Directory index files
    for idx_name in _TS_INDEX_FILES:
        cand = f"{norm}/{idx_name}" if norm else idx_name
        if cand in known_files:
            return cand
    return None


def resolve_ts_module_specifier(
    importer_path: str,
    specifier: str,
    known_files: set[str],
    tsconfig: TSConfigSpec | None,
) -> str | None:
    """Resolve an import/export specifier to a repo-relative POSIX TS path, or None if external."""
    spec = specifier.strip()
    if not spec:
        return None

    # 1. Relative specifier (`./` or `../`)
    if spec.startswith("."):
        base_dir = PurePosixPath(importer_path).parent.as_posix()
        joined = spec if base_dir in ("", ".") else f"{base_dir}/{spec}"
        return _try_file_candidates(joined, known_files)

    # 2. tsconfig.json `paths` wildcards & exact aliases
    if tsconfig is not None and tsconfig.paths:
        anchor = tsconfig.base_url if tsconfig.base_url is not None else tsconfig.dir_rel
        for pattern, replacements in tsconfig.paths.items():
            matched_rest: str | None = None
            if "*" in pattern:
                prefix, suffix = pattern.split("*", 1)
                if spec.startswith(prefix) and spec.endswith(suffix):
                    end_idx = len(spec) - len(suffix) if suffix else len(spec)
                    matched_rest = spec[len(prefix) : end_idx]
            elif spec == pattern:
                matched_rest = ""
            if matched_rest is None:
                continue
            for repl in replacements:
                target = repl.replace("*", matched_rest) if "*" in repl else repl
                joined = f"{anchor}/{target}" if anchor else target
                found = _try_file_candidates(joined, known_files)
                if found is not None:
                    return found

    # 3. tsconfig.json `baseUrl`
    if tsconfig is not None and tsconfig.base_url is not None:
        joined = f"{tsconfig.base_url}/{spec}" if tsconfig.base_url else spec
        found = _try_file_candidates(joined, known_files)
        if found is not None:
            return found

    return None


@dataclass(frozen=True)
class _TSBinding:
    kind: str  # "symbol" | "module" | "ambiguous"
    target_id: str
    via: str = ""
    is_type_only: bool = False
    candidates: tuple[str, ...] = ()


class _TSRepoResolver:
    def __init__(
        self,
        repo_root: Path,
        facts_by_path: dict[str, TSFileFacts],
        config: CodeKeelConfig,
    ) -> None:
        self.repo_root = repo_root
        self.facts_by_path = dict(sorted(facts_by_path.items()))
        self.known_files = set(self.facts_by_path)
        self.config = config
        self.tsconfigs = discover_tsconfigs(repo_root)

        self.nodes: list[NodeRecord] = []
        self.edges: list[EdgeRecord] = []
        self.unresolved: list[UnresolvedRecord] = []
        self.notes: list[NoteRecord] = []
        self.files: list[FileRecord] = []
        self.parsed_docs: dict[str, ParsedDocstring] = {}

        self.valid_node_ids: set[str] = set()
        self.file_defs: dict[str, dict[str, str]] = {}
        self.file_default_def: dict[str, str] = {}
        self.node_symbol: dict[str, TSSymbolFact] = {}
        self.class_methods: dict[str, dict[str, str]] = {}
        self.class_fields: dict[str, dict[str, str]] = {}
        self.class_bases: dict[str, list[str]] = {}
        self.all_methods_by_name: dict[str, list[str]] = {}
        self.file_bindings: dict[str, dict[str, _TSBinding]] = {}
        self._export_cache: dict[tuple[str, str], tuple[str | None, tuple[str, ...], tuple[str, ...]]] = {}

    def resolve(self) -> ResolvedTSRepo:
        self._build_nodes()
        self._resolve_imports_and_reexports()
        self._resolve_heritage_and_types()
        self._resolve_calls()
        self._resolve_notes_and_diagnostics()
        return ResolvedTSRepo(
            nodes=tuple(self.nodes),
            edges=tuple(self.edges),
            unresolved=tuple(self.unresolved),
            notes=tuple(self.notes),
            files=tuple(self.files),
            parsed_docs=self.parsed_docs,
        )

    def _build_nodes(self) -> None:
        for rel_path, facts in self.facts_by_path.items():
            self.files.append(FileRecord(path=rel_path, sha=facts.sha, parse_error=facts.parse_error))
            sub_id = self.config.path_to_subsystem(rel_path) or "unassigned"
            file_doc = parse_tsdoc(rel_path, facts.module_doc, facts.module_doc_line)
            self.parsed_docs[rel_path] = file_doc
            self.notes.extend(file_doc.notes)

            self.nodes.append(
                NodeRecord(
                    id=rel_path,
                    parent=sub_id,
                    level=2,
                    kind="file",
                    lang="typescript",
                    path=rel_path,
                    line_start=1 if facts.line_count > 0 else 0,
                    line_end=facts.line_count,
                    name=PurePosixPath(rel_path).name,
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary=file_doc.summary,
                    summary_source=file_doc.summary_source,
                )
            )
            self.valid_node_ids.add(rel_path)

            defs: dict[str, str] = {}
            self.file_defs[rel_path] = defs
            seen_ids: set[str] = set()

            for sym in facts.symbols:
                nid = f"{rel_path}::{sym.qualname}"
                if nid in seen_ids:
                    continue
                seen_ids.add(nid)
                parent_id = rel_path if sym.parent_qualname is None else f"{rel_path}::{sym.parent_qualname}"
                level = 3 if sym.parent_qualname is None else 4
                parsed = parse_tsdoc(nid, sym.doc_raw, sym.doc_line)
                self.parsed_docs[nid] = parsed
                self.notes.extend(parsed.notes)

                self.nodes.append(
                    NodeRecord(
                        id=nid,
                        parent=parent_id,
                        level=level,
                        kind=sym.kind,
                        lang="typescript",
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
                self.valid_node_ids.add(nid)
                self.node_symbol[nid] = sym

                if sym.parent_qualname is None:
                    defs[sym.name] = nid
                    if sym.is_default_export:
                        self.file_default_def[rel_path] = nid
                if sym.kind in ("class", "port"):
                    self.class_methods.setdefault(nid, {})
                    self.class_fields[nid] = dict(sym.field_types)
                elif sym.kind == "method" and sym.parent_qualname is not None:
                    cls_id = f"{rel_path}::{sym.parent_qualname}"
                    self.class_methods.setdefault(cls_id, {})[sym.name] = nid
                    self.all_methods_by_name.setdefault(sym.name, []).append(nid)

            for lexp in facts.local_exports:
                if lexp.is_default and lexp.local_name in defs:
                    self.file_default_def[rel_path] = defs[lexp.local_name]

        for mname in self.all_methods_by_name:
            self.all_methods_by_name[mname].sort()

    def _resolve_spec(self, importer_path: str, specifier: str) -> str | None:
        cfg = _find_tsconfig_for_file(importer_path, self.tsconfigs)
        return resolve_ts_module_specifier(importer_path, specifier, self.known_files, cfg)

    def _resolve_export_symbol(
        self,
        file_path: str,
        export_name: str,
        visiting: frozenset[tuple[str, str]] = frozenset(),
    ) -> tuple[str | None, tuple[str, ...], tuple[str, ...]]:
        """Chase an exported symbol name in `file_path` through barrel re-exports & `export *`.

        Returns `(resolved_node_id_or_None, via_chain, ambiguous_candidates)`.
        """
        key = (file_path, export_name)
        if key in self._export_cache:
            return self._export_cache[key]
        if key in visiting or file_path not in self.facts_by_path:
            return None, (), ()
        next_visiting = visiting | {key}
        facts = self.facts_by_path[file_path]

        # 1. Default export
        if export_name == "default" and file_path in self.file_default_def:
            res = (self.file_default_def[file_path], (), ())
            self._export_cache[key] = res
            return res

        # 2. Direct top-level definition in file
        defs = self.file_defs.get(file_path, {})
        if export_name in defs:
            res = (defs[export_name], (), ())
            self._export_cache[key] = res
            return res

        # 3. Local export `export { local as export_name }` (either local def or imported-then-reexported)
        for lexp in facts.local_exports:
            if lexp.export_name != export_name:
                continue
            if lexp.local_name in defs:
                res = (defs[lexp.local_name], (), ())
                self._export_cache[key] = res
                return res
            for imp in facts.imports:
                if not imp.local_name or imp.is_namespace:
                    continue
                if imp.local_name == lexp.local_name:
                    target_file = self._resolve_spec(file_path, imp.module)
                    if target_file is not None:
                        tid, sub_via, amb = self._resolve_export_symbol(target_file, imp.name, next_visiting)
                        if amb:
                            res = (None, (file_path, *sub_via), amb)
                            self._export_cache[key] = res
                            return res
                        if tid is not None:
                            res = (tid, (file_path, *sub_via), ())
                            self._export_cache[key] = res
                            return res

        # 4. Explicit named re-export `export { orig as export_name } from './mod'`
        for reexp in facts.reexports:
            if reexp.is_star or reexp.is_namespace:
                continue
            if reexp.as_name != export_name:
                continue
            target_file = self._resolve_spec(file_path, reexp.module)
            if target_file is None:
                continue
            tid, sub_via, amb = self._resolve_export_symbol(target_file, reexp.name, next_visiting)
            if amb:
                res = (None, (file_path, *sub_via), amb)
                self._export_cache[key] = res
                return res
            if tid is not None:
                res = (tid, (file_path, *sub_via), ())
                self._export_cache[key] = res
                return res

        # 5. Wildcard `export * from './mod'` — check ALL star targets; if >= 2 define export_name, report ambiguous!
        star_hits: list[tuple[str, tuple[str, ...]]] = []
        star_amb: list[str] = []
        for reexp in facts.reexports:
            if not reexp.is_star:
                continue
            target_file = self._resolve_spec(file_path, reexp.module)
            if target_file is None:
                continue
            tid, sub_via, amb = self._resolve_export_symbol(target_file, export_name, next_visiting)
            if amb:
                star_amb.extend(amb)
            elif tid is not None:
                star_hits.append((tid, (file_path, *sub_via)))

        unique_tids = list(dict.fromkeys(t for t, _ in star_hits))
        if len(unique_tids) > 1 or star_amb:
            all_cands = tuple(sorted(set(unique_tids) | set(star_amb)))
            res = (None, (), all_cands)
            self._export_cache[key] = res
            return res
        if len(unique_tids) == 1:
            res = (star_hits[0][0], star_hits[0][1], ())
            self._export_cache[key] = res
            return res

        res = (None, (), ())
        self._export_cache[key] = res
        return res

    def _resolve_imports_and_reexports(self) -> None:
        # 1. Emit `reexport` edges for explicit & star re-exports
        for rel_path, facts in self.facts_by_path.items():
            for reexp in facts.reexports:
                target_file = self._resolve_spec(rel_path, reexp.module)
                if target_file is None:
                    continue
                if reexp.is_star or reexp.is_namespace:
                    self.edges.append(
                        EdgeRecord(
                            src=rel_path,
                            dst=target_file,
                            kind="reexport",
                            confidence=CONFIDENCE_CERTAIN,
                            path=rel_path,
                            line=reexp.line,
                            via="",
                        )
                    )
                    continue
                tid, via_chain, amb = self._resolve_export_symbol(target_file, reexp.name)
                if amb:
                    self.unresolved.append(
                        UnresolvedRecord(
                            src=rel_path,
                            called_name=reexp.name,
                            path=rel_path,
                            line=reexp.line,
                            reason=REASON_CANDIDATE,
                            candidates=json.dumps(list(amb), ensure_ascii=False),
                        )
                    )
                else:
                    self.edges.append(
                        EdgeRecord(
                            src=rel_path,
                            dst=tid or target_file,
                            kind="reexport",
                            confidence=CONFIDENCE_CERTAIN,
                            path=rel_path,
                            line=reexp.line,
                            via=" -> ".join(via_chain),
                        )
                    )

        # 2. Resolve imports and populate per-file bindings
        for rel_path, facts in self.facts_by_path.items():
            bindings: dict[str, _TSBinding] = {}
            self.file_bindings[rel_path] = bindings
            for imp in facts.imports:
                target_file = self._resolve_spec(rel_path, imp.module)
                if target_file is None:
                    continue
                edge_kind = "import_type" if imp.is_type_only else "import"
                if imp.is_namespace or not imp.name:
                    self.edges.append(
                        EdgeRecord(
                            src=rel_path,
                            dst=target_file,
                            kind=edge_kind,
                            confidence=CONFIDENCE_CERTAIN,
                            path=rel_path,
                            line=imp.line,
                            via="",
                        )
                    )
                    if imp.local_name:
                        bindings[imp.local_name] = _TSBinding(
                            kind="module",
                            target_id=target_file,
                            is_type_only=imp.is_type_only,
                        )
                    continue

                tid, via_chain, amb = self._resolve_export_symbol(target_file, imp.name)
                if amb:
                    self.unresolved.append(
                        UnresolvedRecord(
                            src=rel_path,
                            called_name=imp.name,
                            path=rel_path,
                            line=imp.line,
                            reason=REASON_CANDIDATE,
                            candidates=json.dumps(list(amb), ensure_ascii=False),
                        )
                    )
                    if imp.local_name:
                        bindings[imp.local_name] = _TSBinding(
                            kind="ambiguous",
                            target_id="",
                            is_type_only=imp.is_type_only,
                            candidates=amb,
                        )
                    continue

                dst_id = tid or target_file
                via_str = " -> ".join(via_chain)
                self.edges.append(
                    EdgeRecord(
                        src=rel_path,
                        dst=dst_id,
                        kind=edge_kind,
                        confidence=CONFIDENCE_CERTAIN,
                        path=rel_path,
                        line=imp.line,
                        via=via_str,
                    )
                )
                if imp.local_name and tid is not None:
                    bindings[imp.local_name] = _TSBinding(
                        kind="symbol",
                        target_id=tid,
                        via=via_str,
                        is_type_only=imp.is_type_only,
                    )

    def _resolve_type_name(self, rel_path: str, type_name: str) -> tuple[str | None, str]:
        if "." in type_name:
            head, tail = type_name.split(".", 1)
            binding = self.file_bindings.get(rel_path, {}).get(head)
            if binding and binding.kind == "module":
                tid, via_chain, amb = self._resolve_export_symbol(binding.target_id, tail)
                if tid and not amb:
                    return tid, " -> ".join(via_chain)
            return None, ""
        local_id = self.file_defs.get(rel_path, {}).get(type_name)
        if local_id:
            return local_id, ""
        binding = self.file_bindings.get(rel_path, {}).get(type_name)
        if binding and binding.kind == "symbol":
            return binding.target_id, binding.via
        return None, ""

    def _resolve_heritage_and_types(self) -> None:
        for rel_path, facts in self.facts_by_path.items():
            for sym in facts.symbols:
                nid = f"{rel_path}::{sym.qualname}"
                if nid not in self.valid_node_ids:
                    continue
                for base in sym.extends:
                    tid, via = self._resolve_type_name(rel_path, base)
                    if tid and tid != nid:
                        self.class_bases.setdefault(nid, []).append(tid)
                        self.edges.append(
                            EdgeRecord(
                                src=nid,
                                dst=tid,
                                kind="inherit",
                                confidence=CONFIDENCE_CERTAIN,
                                path=rel_path,
                                line=sym.line_start,
                                via=via,
                            )
                        )
                for iface in sym.implements:
                    tid, via = self._resolve_type_name(rel_path, iface)
                    if tid and tid != nid:
                        self.edges.append(
                            EdgeRecord(
                                src=nid,
                                dst=tid,
                                kind="implement",
                                confidence=CONFIDENCE_CERTAIN,
                                path=rel_path,
                                line=sym.line_start,
                                via=via,
                            )
                        )

            seen_types: set[tuple[str, str, int]] = set()
            for tr in facts.type_refs:
                src_id = f"{rel_path}::{tr.scope_qualname}"
                if src_id not in self.valid_node_ids:
                    continue
                tid, via = self._resolve_type_name(rel_path, tr.name)
                if tid is None or tid == src_id:
                    continue
                tkey = (src_id, tid, tr.line)
                if tkey in seen_types:
                    continue
                seen_types.add(tkey)
                self.edges.append(
                    EdgeRecord(
                        src=src_id,
                        dst=tid,
                        kind="use_type",
                        confidence=CONFIDENCE_CERTAIN,
                        path=rel_path,
                        line=tr.line,
                        via=via,
                    )
                )

    def _lookup_method_on_class(self, cls_id: str, method_name: str, seen: set[str] | None = None) -> str | None:
        visited = set() if seen is None else seen
        if cls_id in visited:
            return None
        visited.add(cls_id)
        direct = self.class_methods.get(cls_id, {}).get(method_name)
        if direct:
            return direct
        for base_id in self.class_bases.get(cls_id, ()):
            found = self._lookup_method_on_class(base_id, method_name, visited)
            if found:
                return found
        return None

    def _emit_unresolved_method(self, src_id: str, rel_path: str, callee: str, method: str, line: int) -> None:
        cands = self.all_methods_by_name.get(method, [])
        if not cands:
            return  # External method (does not exist anywhere in repo)
        reason = REASON_COMMON_NAME if method in TS_COMMON_METHOD_NAMES else REASON_CANDIDATE
        self.unresolved.append(
            UnresolvedRecord(
                src=src_id,
                called_name=callee,
                path=rel_path,
                line=line,
                reason=reason,
                candidates=json.dumps(cands[:20], ensure_ascii=False),
            )
        )

    def _resolve_calls(self) -> None:
        for rel_path, facts in self.facts_by_path.items():
            defs = self.file_defs.get(rel_path, {})
            bindings = self.file_bindings.get(rel_path, {})
            sym_by_qual = {s.qualname: s for s in facts.symbols}

            for call in facts.calls:
                src_id = rel_path if call.scope_qualname is None else f"{rel_path}::{call.scope_qualname}"
                if src_id not in self.valid_node_ids:
                    src_id = rel_path
                scope_sym = sym_by_qual.get(call.scope_qualname) if call.scope_qualname else None
                local_names = set(scope_sym.local_names) if scope_sym else set()
                var_types = scope_sym.var_types if scope_sym else {}

                # 1. Dynamic calls -> unresolved (`动态`)
                if call.kind == "dynamic":
                    self.unresolved.append(
                        UnresolvedRecord(
                            src=src_id,
                            called_name=call.callee,
                            path=rel_path,
                            line=call.line,
                            reason=REASON_DYNAMIC,
                            candidates="[]",
                        )
                    )
                    continue

                # 2. Direct function or `new Class()` calls -> `确定` when local or unambiguous import
                if call.kind in ("name", "new"):
                    target_name = call.callee
                    if "." in target_name:
                        head, tail = target_name.split(".", 1)
                        b = bindings.get(head)
                        if b and b.kind == "module":
                            tid, via_chain, amb = self._resolve_export_symbol(b.target_id, tail)
                            if amb:
                                self.unresolved.append(
                                    UnresolvedRecord(
                                        src=src_id,
                                        called_name=target_name,
                                        path=rel_path,
                                        line=call.line,
                                        reason=REASON_CANDIDATE,
                                        candidates=json.dumps(list(amb), ensure_ascii=False),
                                    )
                                )
                            elif tid and tid != src_id:
                                self.edges.append(
                                    EdgeRecord(
                                        src=src_id,
                                        dst=tid,
                                        kind="call",
                                        confidence=CONFIDENCE_CERTAIN,
                                        path=rel_path,
                                        line=call.line,
                                        via=" -> ".join(via_chain),
                                    )
                                )
                        continue

                    if target_name in local_names:
                        # Calling a local variable/callback -> dynamic unless it's not a repo symbol
                        if call.kind == "name":
                            self.unresolved.append(
                                UnresolvedRecord(
                                    src=src_id,
                                    called_name=target_name,
                                    path=rel_path,
                                    line=call.line,
                                    reason=REASON_DYNAMIC,
                                    candidates="[]",
                                )
                            )
                        continue

                    if target_name in defs:
                        tid = defs[target_name]
                        if tid != src_id:
                            self.edges.append(
                                EdgeRecord(
                                    src=src_id,
                                    dst=tid,
                                    kind="call",
                                    confidence=CONFIDENCE_CERTAIN,
                                    path=rel_path,
                                    line=call.line,
                                    via="",
                                )
                            )
                        continue

                    binding = bindings.get(target_name)
                    if binding is not None:
                        if binding.kind == "ambiguous":
                            self.unresolved.append(
                                UnresolvedRecord(
                                    src=src_id,
                                    called_name=target_name,
                                    path=rel_path,
                                    line=call.line,
                                    reason=REASON_CANDIDATE,
                                    candidates=json.dumps(list(binding.candidates), ensure_ascii=False),
                                )
                            )
                        elif binding.kind == "symbol" and not binding.is_type_only:
                            self.edges.append(
                                EdgeRecord(
                                    src=src_id,
                                    dst=binding.target_id,
                                    kind="call",
                                    confidence=CONFIDENCE_CERTAIN,
                                    path=rel_path,
                                    line=call.line,
                                    via=binding.via,
                                )
                            )
                    continue

                # 3. `this.method()` -> `确定` on enclosing class or its base class
                if call.kind == "this_method" and call.method:
                    if scope_sym is not None and scope_sym.parent_qualname:
                        cls_id = f"{rel_path}::{scope_sym.parent_qualname}"
                        target_m = self._lookup_method_on_class(cls_id, call.method)
                        if target_m and target_m != src_id:
                            self.edges.append(
                                EdgeRecord(
                                    src=src_id,
                                    dst=target_m,
                                    kind="call",
                                    confidence=CONFIDENCE_CERTAIN,
                                    path=rel_path,
                                    line=call.line,
                                    via="",
                                )
                            )
                            continue
                    self._emit_unresolved_method(src_id, rel_path, call.callee, call.method, call.line)
                    continue

                # 4. Member call `receiver.method(...)`
                if call.kind == "member" and call.receiver and call.method:
                    recv = call.receiver
                    meth = call.method

                    # 4a. Namespace import `ns.fn()` -> `确定`
                    if "." not in recv and recv not in local_names:
                        b = bindings.get(recv)
                        if b is not None and b.kind == "module":
                            tid, via_chain, amb = self._resolve_export_symbol(b.target_id, meth)
                            if amb:
                                self.unresolved.append(
                                    UnresolvedRecord(
                                        src=src_id,
                                        called_name=call.callee,
                                        path=rel_path,
                                        line=call.line,
                                        reason=REASON_CANDIDATE,
                                        candidates=json.dumps(list(amb), ensure_ascii=False),
                                    )
                                )
                            elif tid:
                                self.edges.append(
                                    EdgeRecord(
                                        src=src_id,
                                        dst=tid,
                                        kind="call",
                                        confidence=CONFIDENCE_CERTAIN,
                                        path=rel_path,
                                        line=call.line,
                                        via=" -> ".join(via_chain),
                                    )
                                )
                            continue
                        # Builtin global like console.log / Math.max / Object.keys
                        if recv in _TS_BUILTIN_GLOBALS:
                            continue

                    # 4b. `this.field.method()` -> `推断` ONLY when field has explicit repo type
                    if recv.startswith("this.") and recv.count(".") == 1:
                        field_name = recv.split(".", 1)[1]
                        if scope_sym is not None and scope_sym.parent_qualname:
                            cls_id = f"{rel_path}::{scope_sym.parent_qualname}"
                            ftype = self.class_fields.get(cls_id, {}).get(field_name)
                            if ftype:
                                target_cls, _ = self._resolve_type_name(rel_path, ftype)
                                if target_cls:
                                    target_m = self._lookup_method_on_class(target_cls, meth)
                                    if target_m:
                                        self.edges.append(
                                            EdgeRecord(
                                                src=src_id,
                                                dst=target_m,
                                                kind="call",
                                                confidence=CONFIDENCE_INFERRED,
                                                path=rel_path,
                                                line=call.line,
                                                via="",
                                            )
                                        )
                                        continue

                    # 4c. Typed param or local `const s: Repo = ...` / `new Repo()` -> `推断`
                    if "." not in recv and recv in var_types:
                        vtype = var_types[recv]
                        target_cls, _ = self._resolve_type_name(rel_path, vtype)
                        if target_cls:
                            target_m = self._lookup_method_on_class(target_cls, meth)
                            if target_m:
                                self.edges.append(
                                    EdgeRecord(
                                        src=src_id,
                                        dst=target_m,
                                        kind="call",
                                        confidence=CONFIDENCE_INFERRED,
                                        path=rel_path,
                                        line=call.line,
                                        via="",
                                    )
                                )
                                continue

                    # 4d. Static class method `MyClass.method()` -> `确定`
                    if "." not in recv and recv not in local_names:
                        cls_id, via = self._resolve_type_name(rel_path, recv)
                        if cls_id and cls_id in self.class_methods:
                            target_m = self._lookup_method_on_class(cls_id, meth)
                            if target_m:
                                self.edges.append(
                                    EdgeRecord(
                                        src=src_id,
                                        dst=target_m,
                                        kind="call",
                                        confidence=CONFIDENCE_CERTAIN,
                                        path=rel_path,
                                        line=call.line,
                                        via=via,
                                    )
                                )
                                continue

                    # 4e. Unknown receiver -> unresolved (`常见名` / `候选`) or external
                    self._emit_unresolved_method(src_id, rel_path, call.callee, meth, call.line)

    def _resolve_notes_and_diagnostics(self) -> None:
        # 1. Effects (`read`/`write` to configured objects) & Dispatches -> `声明` edges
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
                    dst_id = raw_target if raw_target in self.valid_node_ids else None
                    if dst_id is None:
                        cand = f"{file_path}::{raw_target}"
                        if cand in self.valid_node_ids:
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

        # 2. Callable note diagnostics (Section 4.4)
        for nid, sym in self.node_symbol.items():
            if sym.kind not in ("function", "method"):
                continue
            parsed = self.parsed_docs.get(nid)
            if parsed is None:
                continue
            diags = diagnose_callable_notes(
                node_id=nid,
                parsed=parsed,
                actual_params=[p.name for p in sym.params],
                detected_effect_actions=sym.detected_effects,
                line_start=sym.line_start,
            )
            for d in diags:
                self.notes.append(
                    NoteRecord(
                        node_id=d.node_id,
                        tag=f"diag:{d.kind}",
                        text=d.message,
                        line=d.line,
                    )
                )


def resolve_typescript_repo(
    repo_root: Path,
    facts_by_path: dict[str, TSFileFacts],
    config: CodeKeelConfig,
) -> ResolvedTSRepo:
    """Resolve all extracted TypeScript files into nodes, edges, unresolved calls, and notes."""
    return _TSRepoResolver(repo_root, facts_by_path, config).resolve()
