"""Incremental SQLite index builder and staleness checker (Section 3.5 & Section 8.2)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import warnings
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from codekeel.adapters.compiler_index import (
    discover_compiler_index_files,
    merge_compiler_indexes,
)
from codekeel.adapters.rust_scip import RustScipResult, load_rust_scip
from codekeel.config import (
    CodeKeelConfig,
    discover_source_files,
    is_cpp_path,
    is_rust_path,
    is_typescript_path,
    load_config,
)
from codekeel.extract.cpp import (
    CPP_FACTS_VERSION,
    HAS_TREE_SITTER_CPP,
    CppFileFacts,
    extract_cpp_file,
)
from codekeel.extract.http import resolve_http_interfaces
from codekeel.extract.python import FACTS_VERSION, FileFacts, extract_python_file
from codekeel.extract.rust import (
    HAS_TREE_SITTER_RUST,
    RUST_FACTS_VERSION,
    RustFileFacts,
    extract_rust_file,
)
from codekeel.extract.typescript import (
    HAS_TREE_SITTER,
    TS_FACTS_VERSION,
    TSFileFacts,
    extract_typescript_file,
)
from codekeel.extract.wsf_bridge import resolve_wsf_bridge
from codekeel.index.schema import (
    LOCK_TIMEOUT_S,
    SCHEMA_VERSION,
    EdgeRecord,
    FileRecord,
    NodeRecord,
    NoteRecord,
    UnresolvedRecord,
    default_db_path,
    open_index_db,
)
from codekeel.resolve.cpp import resolve_cpp_repo
from codekeel.resolve.python import resolve_python_repo
from codekeel.resolve.rust import find_manifests, resolve_rust_repo
from codekeel.resolve.typescript import resolve_typescript_repo

COMBINED_FACTS_VERSION = (
    f"py{FACTS_VERSION}:ts{TS_FACTS_VERSION}:cpp{CPP_FACTS_VERSION}:rs{RUST_FACTS_VERSION}"
)


def _facts_version(
    cfg: CodeKeelConfig,
    *,
    compiler_files: Sequence[tuple[str, Path]] = (),
    repo_root: Path,
    source_files: Iterable[str],
) -> str:
    # Configured HTTP clients, mounted compiler indexes and Cargo manifests affect the
    # extracted/merged graph, so changing any of them invalidates cached index state cleanly.
    parts = [COMBINED_FACTS_VERSION]
    if cfg.http_clients:
        parts.append(f"http={','.join(sorted(set(cfg.http_clients)))}")
    if compiler_files:
        digests = [f"{kind}:{p.name}:{_sha256_file(p)[:12]}" for kind, p in compiler_files]
        parts.append("comp=" + ",".join(digests))
    rust_files = [p for p in source_files if is_rust_path(p)]
    if manifests := find_manifests(repo_root, rust_files):
        digest = hashlib.sha256()
        for folder, path in manifests:
            content = path.read_bytes() if os.access(path, os.R_OK) else b""
            digest.update(f"{folder}\0{len(content)}\0".encode(errors="surrogateescape") + content)
        parts.append(f"cargo={digest.hexdigest()[:12]}")
    return ":".join(parts)


def _collect_rust_defs(
    rust_facts_by_path: dict[str, RustFileFacts],
) -> tuple[dict[tuple[str, int, int], str], frozenset[str]]:
    """收集原生 Rust 定义名位置到节点 ID 的唯一映射（同位冲突的丢弃），以及全部 trait 方法 ID。"""
    native_defs: dict[tuple[str, int, int], str] = {}
    dup_defs: set[tuple[str, int, int]] = set()
    trait_methods: set[str] = set()
    for rel, facts in rust_facts_by_path.items():
        for s in facts.symbols:
            nid = f"{rel}::{s.qualname}"
            if s.owner_kind == "trait" and s.kind == "method":
                trait_methods.add(nid)
            if s.at[0] > 0:
                key = (rel, s.at[0], s.at[1])
                if key in native_defs:
                    dup_defs.add(key)
                else:
                    native_defs[key] = nid
    for key in dup_defs:
        native_defs.pop(key, None)
    return native_defs, frozenset(trait_methods)


@dataclass(frozen=True)
class StalenessReport:
    added: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    config_changed: bool
    db_missing: bool

    @property
    def stale_count(self) -> int:
        return len(self.added) + len(self.modified) + len(self.deleted)

    @property
    def is_stale(self) -> bool:
        return self.db_missing or self.config_changed or self.stale_count > 0


@dataclass(frozen=True)
class BuildResult:
    files_total: int
    files_parsed: int
    files_cached: int
    files_deleted: int
    parse_errors: int
    nodes_count: int
    edges_count: int
    unresolved_count: int
    notes_count: int
    auto_partitioned: bool
    db_path: Path


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _safe_utf8(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", errors="replace").decode("utf-8")


class IndexBuilder:
    """Builds and incrementally updates .codekeel/cache/index.db for a repository.

    Pass `db_path` to keep the index outside the repository (read-only checkouts, site-packages,
    or a host such as the Marglot plugin); the builder then only reads files under `repo_root`.
    """

    def __init__(
        self,
        repo_root: str | Path,
        config_path: str | Path | None = None,
        db_path: str | Path | None = None,
        *,
        extractor: Callable[[Path, str, str], FileFacts] | None = None,
        ts_extractor: Callable[[Path, str, str], TSFileFacts] | None = None,
        cpp_extractor: Callable[[Path, str, str], CppFileFacts] | None = None,
        rust_extractor: Callable[[Path, str, str], RustFileFacts] | None = None,
        scip_paths: Sequence[str | Path] = (),
        clangd_paths: Sequence[str | Path] = (),
        compile_commands: str | Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.config_path = Path(config_path) if config_path is not None else None
        self.db_path = Path(db_path).resolve() if db_path is not None else default_db_path(self.repo_root)
        self._extractor = extractor
        self._ts_extractor = ts_extractor
        self._cpp_extractor = cpp_extractor
        self._rust_extractor = rust_extractor
        self._scip_paths = tuple(scip_paths)
        self._clangd_paths = tuple(clangd_paths)
        self._compile_commands = compile_commands

    def _scan_files(self) -> dict[str, str]:
        rel_paths = discover_source_files(self.repo_root, include_typescript=True, include_cpp=True)
        return {rel: _sha256_file(self.repo_root / rel) for rel in rel_paths}

    def _load_config(self, rel_paths: list[str]) -> CodeKeelConfig:
        return load_config(self.repo_root, self.config_path, discovered_files=rel_paths)

    def check_staleness(self) -> StalenessReport:
        """Check for added, modified, or deleted files without modifying index.db."""
        current_hashes = self._scan_files()
        cfg = self._load_config(list(current_hashes))

        if not self.db_path.exists():
            return StalenessReport(
                added=tuple(sorted(current_hashes)),
                modified=(),
                deleted=(),
                config_changed=True,
                db_missing=True,
            )

        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=LOCK_TIMEOUT_S)
        try:
            return self._compare_with_index(conn, current_hashes, cfg)
        finally:
            conn.close()

    def _compare_with_index(
        self, conn: sqlite3.Connection, current_hashes: dict[str, str], cfg: CodeKeelConfig
    ) -> StalenessReport:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        # The file and its tables exist a moment before the first build commits anything into them.
        db_missing = not {"files", "meta"} <= tables
        stored_files = {} if db_missing else dict(conn.execute("SELECT path, sha FROM files").fetchall())
        meta = {} if db_missing else dict(conn.execute("SELECT key, value FROM meta").fetchall())

        added = tuple(sorted(p for p in current_hashes if p not in stored_files))
        deleted = tuple(sorted(p for p in stored_files if p not in current_hashes))
        # An index written by another extractor version answers with that version's rules for every file.
        compiler_files = discover_compiler_index_files(
            self.repo_root,
            cfg,
            scip_paths=self._scip_paths,
            clangd_paths=self._clangd_paths,
            compile_commands=self._compile_commands,
        )
        outdated = meta.get("facts_version") != _facts_version(
            cfg, compiler_files=compiler_files, repo_root=self.repo_root, source_files=current_hashes
        )
        modified = tuple(
            sorted(
                p
                for p, sha in current_hashes.items()
                if p in stored_files and (outdated or stored_files[p] != sha)
            )
        )
        config_changed = meta.get("config_sha", "") != cfg.config_sha

        return StalenessReport(
            added=added,
            modified=modified,
            deleted=deleted,
            config_changed=config_changed,
            db_missing=db_missing,
        )

    def build(self, *, force: bool = False) -> BuildResult:
        """Incrementally extract changed Python/TS files, resolve cross-language graph, and commit.

        Builds of one index run one after another: the write lock is taken before the files are
        scanned, so a build never overwrites the result of a later scan, and a build that had to
        wait starts from what the previous one stored.
        """
        conn = open_index_db(self.db_path, create=True)
        try:
            version_before = conn.execute("PRAGMA data_version").fetchone()[0]
            conn.execute("BEGIN IMMEDIATE")
            rebuilt_meanwhile = conn.execute("PRAGMA data_version").fetchone()[0] != version_before
            current_hashes = self._scan_files()
            cfg = self._load_config(list(current_hashes))
            if (
                rebuilt_meanwhile
                and not force
                and not self._compare_with_index(conn, current_hashes, cfg).is_stale
            ):
                return self._stored_result(conn, len(current_hashes), cfg)
            return self._rebuild(conn, current_hashes, cfg, force=force)
        finally:
            conn.close()

    def _stored_result(self, conn: sqlite3.Connection, files_total: int, cfg: CodeKeelConfig) -> BuildResult:
        def count(source: str) -> int:
            return conn.execute(f"SELECT COUNT(*) FROM {source}").fetchone()[0]

        return BuildResult(
            files_total=files_total,
            files_parsed=0,
            files_cached=files_total,
            files_deleted=0,
            parse_errors=count("files WHERE parse_error IS NOT NULL"),
            nodes_count=count("nodes"),
            edges_count=count("edges"),
            unresolved_count=count("unresolved"),
            notes_count=count("notes"),
            auto_partitioned=cfg.auto_partitioned,
            db_path=self.db_path,
        )

    def _rebuild(
        self, conn: sqlite3.Connection, current_hashes: dict[str, str], cfg: CodeKeelConfig, *, force: bool
    ) -> BuildResult:
        """Extract changed files, resolve the whole repository and replace the stored graph.

        Dispatches: py_parse_fn -> src/codekeel/extract/python.py::extract_python_file
        Dispatches: ts_parse_fn -> src/codekeel/extract/typescript.py::extract_typescript_file
        Dispatches: cpp_parse_fn -> src/codekeel/extract/cpp.py::extract_cpp_file
        Dispatches: rust_parse_fn -> src/codekeel/extract/rust.py::extract_rust_file
        """
        py_parse_fn = self._extractor or partial(
            extract_python_file, http_clients=frozenset(cfg.http_clients)
        )
        ts_parse_fn = self._ts_extractor if self._ts_extractor is not None else extract_typescript_file
        cpp_parse_fn = self._cpp_extractor if self._cpp_extractor is not None else extract_cpp_file
        rust_parse_fn = self._rust_extractor if self._rust_extractor is not None else extract_rust_file

        has_ts_files = any(is_typescript_path(p) for p in current_hashes)
        if has_ts_files and not HAS_TREE_SITTER and self._ts_extractor is None:
            msg = (
                "CodeKeel warning: TypeScript files detected, but optional dependency "
                "'tree-sitter' / 'tree-sitter-typescript' is not installed "
                "(install with `pip install 'codekeel[ts]'`). TypeScript files will be recorded "
                "with parse_error rather than silently skipped."
            )
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            sys.stderr.write(msg + "\n")

        has_cpp_files = any(is_cpp_path(p) for p in current_hashes)
        if has_cpp_files and not HAS_TREE_SITTER_CPP and self._cpp_extractor is None:
            msg = (
                "CodeKeel warning: C/C++ files detected, but optional dependency "
                "'tree-sitter' / 'tree-sitter-cpp' is not installed "
                "(install with `pip install 'codekeel[cpp]'`). C/C++ files will be recorded "
                "with parse_error rather than silently skipped."
            )
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            sys.stderr.write(msg + "\n")

        has_rust_files = any(is_rust_path(p) for p in current_hashes)
        if has_rust_files and not HAS_TREE_SITTER_RUST and self._rust_extractor is None:
            msg = (
                "CodeKeel warning: Rust files detected, but optional dependency "
                "'tree-sitter' / 'tree-sitter-rust' is not installed "
                "(install with `pip install 'codekeel[rust]'`). Rust files will be recorded "
                "with parse_error rather than silently skipped."
            )
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            sys.stderr.write(msg + "\n")

        cached_facts: dict[str, tuple[str, str]] = {}
        compiler_files = discover_compiler_index_files(
            self.repo_root,
            cfg,
            scip_paths=self._scip_paths,
            clangd_paths=self._clangd_paths,
            compile_commands=self._compile_commands,
        )
        facts_version = _facts_version(
            cfg, compiler_files=compiler_files, repo_root=self.repo_root, source_files=current_hashes
        )
        version_row = conn.execute("SELECT value FROM meta WHERE key = 'facts_version'").fetchone()
        # Facts cached by an older extractor are stale even when the file SHA is unchanged.
        force = force or version_row is None or version_row[0] != facts_version
        if not force:
            for row in conn.execute("SELECT path, sha, facts_json FROM file_facts").fetchall():
                cached_facts[row["path"]] = (row["sha"], row["facts_json"])

        py_facts_by_path: dict[str, FileFacts] = {}
        ts_facts_by_path: dict[str, TSFileFacts] = {}
        cpp_facts_by_path: dict[str, CppFileFacts] = {}
        rust_facts_by_path: dict[str, RustFileFacts] = {}
        updated_facts_json: dict[str, tuple[str, str]] = {}
        files_parsed = 0
        files_cached = 0

        for rel_path, sha in current_hashes.items():
            is_ts = is_typescript_path(rel_path)
            is_cpp = is_cpp_path(rel_path)
            is_rust = is_rust_path(rel_path)
            cached = cached_facts.get(rel_path)
            if not force and cached is not None and cached[0] == sha:
                raw_obj = json.loads(cached[1])
                payload = raw_obj.get("facts", raw_obj) if isinstance(raw_obj, dict) else raw_obj
                if is_ts:
                    ts_facts_by_path[rel_path] = TSFileFacts.from_dict(payload)
                elif is_cpp:
                    cpp_facts_by_path[rel_path] = CppFileFacts.from_dict(payload)
                elif is_rust:
                    rust_facts_by_path[rel_path] = RustFileFacts.from_dict(payload)
                else:
                    py_facts_by_path[rel_path] = FileFacts.from_dict(payload)
                files_cached += 1
            else:
                if is_ts:
                    tf = ts_parse_fn(self.repo_root / rel_path, rel_path, sha)
                    ts_facts_by_path[rel_path] = tf
                    updated_facts_json[rel_path] = (
                        sha,
                        json.dumps({"lang": "typescript", "facts": tf.to_dict()}, ensure_ascii=True),
                    )
                elif is_cpp:
                    cf = cpp_parse_fn(self.repo_root / rel_path, rel_path, sha)
                    cpp_facts_by_path[rel_path] = cf
                    updated_facts_json[rel_path] = (
                        sha,
                        json.dumps({"lang": "cpp", "facts": cf.to_dict()}, ensure_ascii=True),
                    )
                elif is_rust:
                    rf = rust_parse_fn(self.repo_root / rel_path, rel_path, sha)
                    rust_facts_by_path[rel_path] = rf
                    updated_facts_json[rel_path] = (
                        sha,
                        json.dumps({"lang": "rust", "facts": rf}, ensure_ascii=True, default=vars),
                    )
                else:
                    pf = py_parse_fn(self.repo_root / rel_path, rel_path, sha)
                    py_facts_by_path[rel_path] = pf
                    updated_facts_json[rel_path] = (
                        sha,
                        # `default=vars` writes the same bytes as dataclasses.asdict() without its deep copy,
                        # which took about a second of a first build over 800 files.
                        json.dumps({"lang": "python", "facts": pf}, ensure_ascii=True, default=vars),
                    )
                files_parsed += 1

        deleted_paths = sorted(p for p in cached_facts if p not in current_hashes)

        # 1. Resolve Python (also emits L0 zones, L1 subsystems, L2 objects for the whole config)
        py_resolved = resolve_python_repo(py_facts_by_path, cfg)

        # 2. Resolve TypeScript if present
        merged_nodes_by_id: dict[str, NodeRecord] = {n.id: n for n in py_resolved.nodes}
        merged_edges: list[EdgeRecord] = list(py_resolved.edges)
        merged_unresolved: list[UnresolvedRecord] = list(py_resolved.unresolved)
        merged_notes: list[NoteRecord] = list(py_resolved.notes)
        merged_files: list[FileRecord] = list(py_resolved.files)
        all_parsed_docs = dict(py_resolved.parsed_docs)

        ts_nodes_by_id: dict[str, NodeRecord] = {}
        if ts_facts_by_path:
            ts_resolved = resolve_typescript_repo(self.repo_root, ts_facts_by_path, cfg)
            for n in ts_resolved.nodes:
                if n.id not in merged_nodes_by_id:
                    merged_nodes_by_id[n.id] = n
                ts_nodes_by_id[n.id] = n
            merged_edges.extend(ts_resolved.edges)
            merged_unresolved.extend(ts_resolved.unresolved)
            merged_notes.extend(ts_resolved.notes)
            merged_files.extend(ts_resolved.files)
            all_parsed_docs.update(ts_resolved.parsed_docs)

        # 2b. Resolve C/C++ if present
        cpp_nodes_by_id: dict[str, NodeRecord] = {}
        cpp_scope_to_node_id: dict[tuple[str, str], str] = {}
        cpp_class_by_qual: dict[str, tuple[str, ...]] = {}
        cpp_class_by_short: dict[str, tuple[str, ...]] = {}
        if cpp_facts_by_path:
            cpp_resolved = resolve_cpp_repo(self.repo_root, cpp_facts_by_path, cfg)
            for n in cpp_resolved.nodes:
                if n.id not in merged_nodes_by_id:
                    merged_nodes_by_id[n.id] = n
                cpp_nodes_by_id[n.id] = n
            merged_edges.extend(cpp_resolved.edges)
            merged_unresolved.extend(cpp_resolved.unresolved)
            merged_notes.extend(cpp_resolved.notes)
            merged_files.extend(cpp_resolved.files)
            all_parsed_docs.update(cpp_resolved.parsed_docs)
            cpp_scope_to_node_id = cpp_resolved.scope_to_node_id
            cpp_class_by_qual = cpp_resolved.class_by_qual
            cpp_class_by_short = cpp_resolved.class_by_short

        # 2b'. Resolve Rust if present (load SCIP position answers before resolving)
        # 模块树和解析结果才知道、检查规则要用的两样
        rust_test_files: tuple[str, ...] = ()
        rust_external_refs: tuple[tuple[str, int, str, bool, bool], ...] = ()
        rust_scip = RustScipResult({}, "", {})
        if rust_facts_by_path:
            scip_files = [p for kind, p in compiler_files if kind == "scip"]
            if scip_files:
                stored_row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'scip_rust_file_shas'"
                ).fetchone()
                stored_shas = json.loads(stored_row[0]) if stored_row and stored_row[0] else {}
                native_defs, trait_methods = _collect_rust_defs(rust_facts_by_path)
                rs_shas = {rel: current_hashes[rel] for rel in rust_facts_by_path}
                rust_scip = load_rust_scip(
                    self.repo_root, scip_files, native_defs, trait_methods, rs_shas, stored_shas
                )
            rust_resolved = resolve_rust_repo(
                self.repo_root, rust_facts_by_path, cfg, scip_answers=rust_scip.answers
            )
            for n in rust_resolved.nodes:
                if n.id not in merged_nodes_by_id:
                    merged_nodes_by_id[n.id] = n
            merged_edges.extend(rust_resolved.edges)
            merged_unresolved.extend(rust_resolved.unresolved)
            merged_notes.extend(rust_resolved.notes)
            merged_files.extend(rust_resolved.files)
            all_parsed_docs.update(rust_resolved.parsed_docs)
            rust_test_files = rust_resolved.test_files
            rust_external_refs = rust_resolved.external_refs

        # 2c. Merge compiler-grade SCIP / clangd symbol & reference indexes (`confidence='确定'`)
        compiler_merge = merge_compiler_indexes(
            self.repo_root,
            cfg,
            merged_nodes_by_id,
            merged_edges,
            scip_paths=self._scip_paths,
            clangd_paths=self._clangd_paths,
            compile_commands=self._compile_commands,
        )
        for n in compiler_merge.nodes_added:
            if n.id not in merged_nodes_by_id:
                merged_nodes_by_id[n.id] = n
        merged_edges.extend(compiler_merge.edges_added)

        # 3. Resolve Cross-Language HTTP interface nodes & provide/consume links
        py_nodes_by_id = {n.id: n for n in py_resolved.nodes}
        http_resolved = resolve_http_interfaces(
            self.repo_root,
            cfg,
            {rel: py_facts_by_path[rel].http for rel in sorted(py_facts_by_path) if py_facts_by_path[rel].http},
            py_nodes_by_id,
            py_resolved.edges,
            ts_facts_by_path,
            ts_nodes_by_id,
            all_parsed_docs,
        )
        for n in http_resolved.nodes:
            if n.id not in merged_nodes_by_id:
                merged_nodes_by_id[n.id] = n
        merged_edges.extend(http_resolved.edges)
        merged_unresolved.extend(http_resolved.unresolved)
        merged_notes.extend(http_resolved.notes)

        # 4. Resolve AFSIM WSF Type (`wsf_type:`) & UtScript (`wsf_script:`) cross-framework bridges
        wsf_resolved = resolve_wsf_bridge(
            self.repo_root,
            cfg,
            sorted(py_facts_by_path),
            py_nodes_by_id,
            cpp_facts_by_path,
            cpp_nodes_by_id,
            cpp_scope_to_node_id,
            cpp_class_by_qual,
            cpp_class_by_short,
        )
        for n in wsf_resolved.nodes:
            if n.id not in merged_nodes_by_id:
                merged_nodes_by_id[n.id] = n
        merged_edges.extend(wsf_resolved.edges)
        merged_unresolved.extend(wsf_resolved.unresolved)
        merged_notes.extend(wsf_resolved.notes)

        final_nodes = list(merged_nodes_by_id.values())
        merged_files.sort(key=lambda f: f.path)

        with conn:
            if deleted_paths:
                conn.executemany(
                    "DELETE FROM file_facts WHERE path = ?",
                    [(p,) for p in deleted_paths],
                )
            if force:
                conn.execute("DELETE FROM file_facts")
            if updated_facts_json:
                conn.executemany(
                    "INSERT OR REPLACE INTO file_facts(path, sha, facts_json) VALUES (?, ?, ?)",
                    [(p, sha, payload) for p, (sha, payload) in updated_facts_json.items()],
                )

            conn.execute("DELETE FROM nodes")
            conn.execute("DELETE FROM edges")
            conn.execute("DELETE FROM unresolved")
            conn.execute("DELETE FROM notes")
            conn.execute("DELETE FROM files")

            conn.executemany(
                """
                INSERT INTO nodes(
                    id, parent, level, kind, lang, path,
                    line_start, line_end, name, signature,
                    is_public, is_planned, summary, summary_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        n.id,
                        n.parent,
                        n.level,
                        n.kind,
                        n.lang,
                        n.path,
                        n.line_start,
                        n.line_end,
                        _safe_utf8(n.name),
                        _safe_utf8(n.signature),
                        n.is_public,
                        n.is_planned,
                        _safe_utf8(n.summary),
                        n.summary_source,
                    )
                    for n in final_nodes
                ],
            )
            conn.executemany(
                "INSERT INTO edges(src, dst, kind, confidence, path, line, via) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (e.src, e.dst, e.kind, e.confidence, e.path, e.line, _safe_utf8(e.via))
                    for e in merged_edges
                ],
            )
            conn.executemany(
                "INSERT INTO unresolved(src, called_name, path, line, reason, candidates) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (u.src, _safe_utf8(u.called_name), u.path, u.line, u.reason, _safe_utf8(u.candidates))
                    for u in merged_unresolved
                ],
            )
            conn.executemany(
                "INSERT INTO notes(node_id, tag, text, line) VALUES (?, ?, ?, ?)",
                [(nt.node_id, nt.tag, _safe_utf8(nt.text), nt.line) for nt in merged_notes],
            )
            conn.executemany(
                "INSERT INTO files(path, sha, parse_error) VALUES (?, ?, ?)",
                [(f.path, f.sha, _safe_utf8(f.parse_error)) for f in merged_files],
            )
            conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                [
                    ("schema_version", SCHEMA_VERSION),
                    ("facts_version", facts_version),
                    ("config_sha", cfg.config_sha),
                    ("auto_partitioned", "1" if cfg.auto_partitioned else "0"),
                    ("compiler_sources", json.dumps(list(compiler_merge.sources_used), ensure_ascii=False)),
                    ("rust_test_files", json.dumps(rust_test_files, ensure_ascii=False)),
                    ("rust_external_refs", json.dumps(rust_external_refs, ensure_ascii=False)),
                    ("scip_rust_warning", rust_scip.warning),
                    ("scip_rust_file_shas", json.dumps(rust_scip.file_shas, ensure_ascii=False)),
                ],
            )

        parse_errors = sum(1 for f in merged_files if f.parse_error is not None)
        return BuildResult(
            files_total=len(current_hashes),
            files_parsed=files_parsed,
            files_cached=files_cached,
            files_deleted=len(deleted_paths),
            parse_errors=parse_errors,
            nodes_count=len(final_nodes),
            edges_count=len(merged_edges),
            unresolved_count=len(merged_unresolved),
            notes_count=len(merged_notes),
            auto_partitioned=cfg.auto_partitioned,
            db_path=self.db_path,
        )
