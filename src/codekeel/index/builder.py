"""Incremental SQLite index builder and staleness checker (Section 3.5 & Section 8.2)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from codekeel.adapters.compiler_index import (
    discover_compiler_index_files,
    merge_compiler_indexes,
)
from codekeel.config import (
    IGNORED_DIRS,
    CodeKeelConfig,
    discover_source_files,
    is_cpp_path,
    is_typescript_path,
    load_config,
)
from codekeel.extract.cpp import (
    CPP_FACTS_VERSION,
    HAS_TREE_SITTER_CPP,
    CppFileFacts,
    extract_cpp_file,
)
from codekeel.extract.http import (
    HttpFacts,
    extract_http_facts_from_file,
    resolve_http_interfaces,
)
from codekeel.extract.python import FACTS_VERSION, FileFacts, extract_python_file
from codekeel.extract.typescript import (
    HAS_TREE_SITTER,
    TS_FACTS_VERSION,
    TSFileFacts,
    extract_typescript_file,
)
from codekeel.extract.wsf_bridge import (
    extract_cpp_wsf_facts,
    resolve_wsf_bridge,
)
from codekeel.index.schema import (
    LOCK_TIMEOUT_S,
    SCHEMA_VERSION,
    EdgeRecord,
    FileRecord,
    NodeRecord,
    NoteRecord,
    UnresolvedRecord,
    open_index_db,
)
from codekeel.index.shared_cache import (
    CacheStats,
    SharedFactCache,
    make_fact_cache_key,
    make_snapshot_cache_key,
    resolve_tool_cache_dir,
    resolve_worktree_index_db_path,
)
from codekeel.program.graph import program_to_graph
from codekeel.program.registry import BUILTIN, prepare_tools
from codekeel.program.runner import ToolRun
from codekeel.resolve.cpp import resolve_cpp_repo
from codekeel.resolve.python import resolve_python_repo
from codekeel.resolve.typescript import resolve_typescript_repo

COMBINED_FACTS_VERSION = f"py{FACTS_VERSION}:ts{TS_FACTS_VERSION}:cpp{CPP_FACTS_VERSION}"


def _facts_version(
    cfg: CodeKeelConfig,
    *,
    compiler_files: Sequence[tuple[str, Path]] = (),
    tool_runs: Sequence[ToolRun] = (),
) -> str:
    # Configured HTTP clients and mounted compiler indexes affect the extracted/merged graph,
    # so changing either invalidates cached index state cleanly.
    parts = [COMBINED_FACTS_VERSION]
    if cfg.http_clients:
        parts.append(f"http={','.join(sorted(set(cfg.http_clients)))}")
    if compiler_files:
        digests = [f"{kind}:{p.name}:{_sha256_file(p)[:12]}" for kind, p in compiler_files]
        parts.append("comp=" + ",".join(digests))
    parts += [f"{run.lang}={run.tool}:{run.key}" for run in tool_runs]
    return ":".join(parts)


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
    cache_stats: CacheStats | None = None


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


_OPENAPI_CANDIDATES: tuple[str, ...] = (
    "openapi.json",
    "openapi.yaml",
    "openapi.yml",
    "docs/openapi.json",
    "docs/openapi.yaml",
    "docs/openapi.yml",
)


def _collect_extra_resolution_hashes(repo_root: Path, cfg: CodeKeelConfig) -> dict[str, str]:
    """Hash non-source files that affect repo-level resolution (tsconfig.json & OpenAPI specs)."""
    extras: dict[str, str] = {}
    root = repo_root.resolve()

    def _walk_tsconfig(cur: Path) -> None:
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_dir():
                if entry.name in IGNORED_DIRS or entry.name.endswith(".egg-info") or (entry / "pyvenv.cfg").is_file():
                    continue
                _walk_tsconfig(entry)
            elif entry.is_file() and (
                entry.name == "tsconfig.json" or entry.name.startswith("tsconfig.") and entry.name.endswith(".json")
            ):
                try:
                    rel = entry.relative_to(root).as_posix()
                    extras[f"tsconfig:{rel}"] = _sha256_file(entry)
                except OSError:
                    continue

    _walk_tsconfig(root)

    spec_path: Path | None = None
    if cfg.openapi:
        cand = root / cfg.openapi
        if cand.is_file():
            spec_path = cand
    else:
        for rel in _OPENAPI_CANDIDATES:
            cand = root / rel
            if cand.is_file():
                spec_path = cand
                break
    if spec_path is not None:
        try:
            rel_spec = spec_path.resolve().relative_to(root).as_posix()
            extras[f"openapi:{rel_spec}"] = _sha256_file(spec_path)
        except (OSError, ValueError):
            pass

    return extras


def _lang_extractor_version(lang: str, cfg: CodeKeelConfig) -> str:
    if lang == "typescript":
        return f"ts{TS_FACTS_VERSION}"
    if lang == "cpp":
        return f"cpp{CPP_FACTS_VERSION}"
    if cfg.http_clients:
        return f"py{FACTS_VERSION}:http={','.join(sorted(set(cfg.http_clients)))}"
    return f"py{FACTS_VERSION}"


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
        scip_paths: Sequence[str | Path] = (),
        clangd_paths: Sequence[str | Path] = (),
        compile_commands: str | Path | None = None,
        no_cache: bool = False,
        shared_cache: SharedFactCache | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.config_path = Path(config_path) if config_path is not None else None
        self._explicit_db_path = Path(db_path).resolve() if db_path is not None else None
        self.db_path = resolve_worktree_index_db_path(self.repo_root, explicit_db_path=db_path)
        self._extractor = extractor
        self._ts_extractor = ts_extractor
        self._cpp_extractor = cpp_extractor
        self._scip_paths = tuple(scip_paths)
        self._clangd_paths = tuple(clangd_paths)
        self._compile_commands = compile_commands
        self._tool_runs: list[ToolRun] = []
        self._no_cache = bool(no_cache)
        self._shared_cache = shared_cache

    def _scan_files(self, cache: SharedFactCache | None = None) -> dict[str, str]:
        cfg = load_config(self.repo_root, self.config_path, discovered_files=[])
        tool_cache_dir = resolve_tool_cache_dir(
            self.repo_root,
            no_cache=self._no_cache,
            explicit_db_path=self._explicit_db_path,
            shared_cache=cache if cache is not None else self._shared_cache,
            fallback_dir=self.db_path.parent,
        )
        self._tool_runs = prepare_tools(self.repo_root, cfg, tool_cache_dir)
        by_tool = {lg for lg, ch in cfg.tools.items() if ch.use != BUILTIN}
        raw = discover_source_files(
            self.repo_root, include_typescript="typescript" not in by_tool, include_cpp="cpp" not in by_tool
        )
        rel_paths = {p for p in raw if "python" not in by_tool or not p.endswith(".py")}
        rel_paths.update(p for run in self._tool_runs for p in run.files)
        return {rel: _sha256_file(self.repo_root / rel) for rel in sorted(rel_paths)}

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
            cfg, compiler_files=compiler_files, tool_runs=self._tool_runs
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
        """Incrementally extract changed Python/TS/C++ files, resolve cross-language graph, and commit.

        Builds of one index run one after another: the write lock is taken before the files are
        scanned, so a build never overwrites the result of a later scan, and a build that had to
        wait starts from what the previous one stored.
        """
        effective_force = bool(force or self._no_cache)
        owns_cache = self._shared_cache is None
        cache = self._shared_cache or SharedFactCache(
            self.repo_root,
            no_cache=self._no_cache,
            explicit_db_path=self._explicit_db_path,
        )
        conn = open_index_db(self.db_path, create=True)
        try:
            version_before = conn.execute("PRAGMA data_version").fetchone()[0]
            conn.execute("BEGIN IMMEDIATE")
            rebuilt_meanwhile = conn.execute("PRAGMA data_version").fetchone()[0] != version_before
            current_hashes = self._scan_files(cache)
            cfg = self._load_config(list(current_hashes))
            if (
                rebuilt_meanwhile
                and not effective_force
                and not self._compare_with_index(conn, current_hashes, cfg).is_stale
            ):
                stats = CacheStats(
                    mode=cache.mode,
                    cache_dir=str(cache.cache_dir) if cache.cache_dir is not None else None,
                    files_total=len(current_hashes),
                    hits=len(current_hashes),
                    misses=0,
                    local_hits=len(current_hashes),
                    shared_hits=0,
                    snapshot_hit=False,
                )
                cache.record_run_stats(stats)
                return self._stored_result(conn, len(current_hashes), cfg, cache_stats=stats)
            result, snapshot_meta = self._rebuild_with_cache(
                conn, current_hashes, cfg, force=effective_force, cache=cache
            )
        finally:
            conn.close()

        # Persist atomic snapshot AFTER the index connection commits and releases its write lock.
        if (
            snapshot_meta is not None
            and cache.enabled
            and not self._no_cache
            and self._has_default_extractors()
        ):
            snap_key, files_cnt, facts_ver, cfg_sha = snapshot_meta
            cache.put_snapshot(
                snap_key,
                self.db_path,
                files_count=files_cnt,
                facts_version=facts_ver,
                config_sha=cfg_sha,
            )

        if result.cache_stats is not None:
            cache.record_run_stats(result.cache_stats)

        if owns_cache:
            cache.close()
        return result

    def build_into_memory(self, *, force: bool = False) -> tuple[sqlite3.Connection, CodeKeelConfig, BuildResult]:
        """Build an index purely in an in-memory SQLite connection (read-only filesystem fallback)."""
        effective_force = bool(force or self._no_cache)
        owns_cache = self._shared_cache is None
        cache = self._shared_cache or SharedFactCache(
            self.repo_root,
            no_cache=self._no_cache,
            explicit_db_path=self._explicit_db_path,
        )
        conn = open_index_db(":memory:", create=True)
        try:
            current_hashes = self._scan_files(cache)
            cfg = self._load_config(list(current_hashes))
            result, _ = self._rebuild_with_cache(
                conn, current_hashes, cfg, force=effective_force, cache=cache
            )
            if result.cache_stats is not None:
                cache.record_run_stats(result.cache_stats)
            return conn, cfg, result
        except Exception:
            conn.close()
            raise
        finally:
            if owns_cache:
                cache.close()

    def _has_default_extractors(self) -> bool:
        return self._extractor is None and self._ts_extractor is None and self._cpp_extractor is None

    def _extract_program_py_http_facts(
        self,
        rel_paths: Sequence[str],
        current_hashes: Mapping[str, str],
        cfg: CodeKeelConfig,
        cache: SharedFactCache,
        *,
        force: bool,
    ) -> dict[str, HttpFacts]:
        """Extract cached lightweight Python HTTP route/client facts for external-tool Python files."""
        ext_ver = f"pyhttp{FACTS_VERSION}:http={','.join(sorted(set(cfg.http_clients)))}"
        use_shared = not force and cache.enabled and self._has_default_extractors()
        keys_by_path = {
            rel: make_fact_cache_key(
                content_sha=current_hashes.get(rel, ""),
                rel_path=rel,
                lang="python_http",
                extractor_version=ext_ver,
            )
            for rel in rel_paths
        }
        cached_raw = cache.get_facts_batch(list(keys_by_path.values())) if use_shared else {}
        http_clients = frozenset(cfg.http_clients)
        out: dict[str, HttpFacts] = {}
        to_store: list[tuple[str, str, str, str, str, str]] = []
        for rel in rel_paths:
            skey = keys_by_path[rel]
            raw = cached_raw.get(skey)
            if raw is not None:
                try:
                    obj = json.loads(raw)
                    payload = obj.get("http") if isinstance(obj, dict) else None
                    if isinstance(payload, dict):
                        out[rel] = HttpFacts.from_dict(payload)
                    continue
                except (TypeError, KeyError, ValueError, json.JSONDecodeError):
                    pass
            hf = extract_http_facts_from_file(self.repo_root / rel, http_clients)
            if hf is not None:
                out[rel] = hf
            if cache.enabled and self._has_default_extractors():
                serialized = json.dumps({"http": hf}, ensure_ascii=True, default=vars)
                to_store.append((skey, current_hashes.get(rel, ""), rel, "python_http", ext_ver, serialized))
        if to_store:
            cache.put_facts_batch(to_store)
        return out

    def _extract_program_cpp_wsf_facts(
        self,
        rel_paths: Sequence[str],
        current_hashes: Mapping[str, str],
        cache: SharedFactCache,
        *,
        force: bool,
    ) -> dict[str, CppFileFacts]:
        """Extract cached lightweight AFSIM WSF/UtScript bridge facts for external-tool C/C++ files."""
        ext_ver = f"cppwsf{CPP_FACTS_VERSION}"
        use_shared = not force and cache.enabled and self._has_default_extractors()
        keys_by_path = {
            rel: make_fact_cache_key(
                content_sha=current_hashes.get(rel, ""),
                rel_path=rel,
                lang="cpp_wsf",
                extractor_version=ext_ver,
            )
            for rel in rel_paths
        }
        cached_raw = cache.get_facts_batch(list(keys_by_path.values())) if use_shared else {}
        out: dict[str, CppFileFacts] = {}
        to_store: list[tuple[str, str, str, str, str, str]] = []
        for rel in rel_paths:
            skey = keys_by_path[rel]
            raw = cached_raw.get(skey)
            if raw is not None:
                try:
                    obj = json.loads(raw)
                    payload = obj.get("wsf") if isinstance(obj, dict) else None
                    if isinstance(payload, dict):
                        out[rel] = CppFileFacts.from_dict(payload)
                    continue
                except (TypeError, KeyError, ValueError, json.JSONDecodeError):
                    pass
            sha = current_hashes.get(rel, "")
            cf = extract_cpp_wsf_facts(self.repo_root / rel, rel, sha)
            if cf is not None:
                out[rel] = cf
            if cache.enabled and self._has_default_extractors():
                serialized = json.dumps({"wsf": cf.to_dict() if cf is not None else None}, ensure_ascii=True)
                to_store.append((skey, sha, rel, "cpp_wsf", ext_ver, serialized))
        if to_store:
            cache.put_facts_batch(to_store)
        return out

    def _stored_result(
        self,
        conn: sqlite3.Connection,
        files_total: int,
        cfg: CodeKeelConfig,
        *,
        files_cached: int | None = None,
        cache_stats: CacheStats | None = None,
    ) -> BuildResult:
        def count(source: str) -> int:
            return conn.execute(f"SELECT COUNT(*) FROM {source}").fetchone()[0]

        cached = files_total if files_cached is None else files_cached
        return BuildResult(
            files_total=files_total,
            files_parsed=0,
            files_cached=cached,
            files_deleted=0,
            parse_errors=count("files WHERE parse_error IS NOT NULL"),
            nodes_count=count("nodes"),
            edges_count=count("edges"),
            unresolved_count=count("unresolved"),
            notes_count=count("notes"),
            auto_partitioned=cfg.auto_partitioned,
            db_path=self.db_path,
            cache_stats=cache_stats,
        )

    def _rebuild(
        self, conn: sqlite3.Connection, current_hashes: dict[str, str], cfg: CodeKeelConfig, *, force: bool
    ) -> BuildResult:
        cache = SharedFactCache(self.repo_root, no_cache=True)
        result, _ = self._rebuild_with_cache(conn, current_hashes, cfg, force=force, cache=cache)
        return result

    def _rebuild_with_cache(
        self,
        conn: sqlite3.Connection,
        current_hashes: dict[str, str],
        cfg: CodeKeelConfig,
        *,
        force: bool,
        cache: SharedFactCache,
    ) -> tuple[BuildResult, tuple[str, int, str, str] | None]:
        """Extract changed files, resolve the whole repository and replace the stored graph.

        Dispatches: py_parse_fn -> src/codekeel/extract/python.py::extract_python_file
        Dispatches: ts_parse_fn -> src/codekeel/extract/typescript.py::extract_typescript_file
        Dispatches: cpp_parse_fn -> src/codekeel/extract/cpp.py::extract_cpp_file
        """
        py_parse_fn = self._extractor or partial(
            extract_python_file, http_clients=frozenset(cfg.http_clients)
        )
        ts_parse_fn = self._ts_extractor if self._ts_extractor is not None else extract_typescript_file
        cpp_parse_fn = self._cpp_extractor if self._cpp_extractor is not None else extract_cpp_file

        program_files = {rel for run in self._tool_runs for rel in run.files}

        has_ts_files = any(is_typescript_path(p) for p in current_hashes if p not in program_files)
        if has_ts_files and not HAS_TREE_SITTER and self._ts_extractor is None:
            msg = (
                "CodeKeel warning: TypeScript files detected, but optional dependency "
                "'tree-sitter' / 'tree-sitter-typescript' is not installed "
                "(install with `pip install 'codekeel[ts]'`). TypeScript files will be recorded "
                "with parse_error rather than silently skipped."
            )
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            sys.stderr.write(msg + "\n")

        has_cpp_files = any(is_cpp_path(p) for p in current_hashes if p not in program_files)
        if has_cpp_files and not HAS_TREE_SITTER_CPP and self._cpp_extractor is None:
            msg = (
                "CodeKeel warning: C/C++ files detected, but optional dependency "
                "'tree-sitter' / 'tree-sitter-cpp' is not installed "
                "(install with `pip install 'codekeel[cpp]'`). C/C++ files will be recorded "
                "with parse_error rather than silently skipped."
            )
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            sys.stderr.write(msg + "\n")

        compiler_files = discover_compiler_index_files(
            self.repo_root,
            cfg,
            scip_paths=self._scip_paths,
            clangd_paths=self._clangd_paths,
            compile_commands=self._compile_commands,
        )
        facts_version = _facts_version(cfg, compiler_files=compiler_files, tool_runs=self._tool_runs)
        version_row = conn.execute("SELECT value FROM meta WHERE key = 'facts_version'").fetchone()
        # An existing index stamped with an older extractor version must re-extract cleanly;
        # a brand-new index (`version_row is None`, e.g. in a fresh worktree) can still hit shared cache.
        existing_version_mismatch = version_row is not None and version_row[0] != facts_version
        if existing_version_mismatch:
            force = True

        extra_hashes = _collect_extra_resolution_hashes(self.repo_root, cfg) if cache.enabled else {}
        snapshot_key = (
            make_snapshot_cache_key(
                current_hashes,
                config_sha=cfg.config_sha or "auto",
                config_schema=cfg.schema,
                facts_version=facts_version,
                extra_hashes=extra_hashes,
            )
            if cache.enabled and self._has_default_extractors()
            else ""
        )

        # Fast path: content-addressed full snapshot hit across worktrees.
        if not force and snapshot_key and cache.enabled and self._has_default_extractors():
            snap_path = cache.get_snapshot_path(snapshot_key)
            if snap_path is not None:
                with conn:
                    restored = SharedFactCache.restore_snapshot_into(snap_path, conn)
                if restored:
                    stats = CacheStats(
                        mode=cache.mode,
                        cache_dir=str(cache.cache_dir) if cache.cache_dir is not None else None,
                        files_total=len(current_hashes),
                        hits=len(current_hashes),
                        misses=0,
                        local_hits=0,
                        shared_hits=len(current_hashes),
                        snapshot_hit=True,
                    )
                    return self._stored_result(conn, len(current_hashes), cfg, cache_stats=stats), None

        cached_facts: dict[str, tuple[str, str]] = {}
        local_version_stale = version_row is None or existing_version_mismatch
        if not force and not local_version_stale:
            for row in conn.execute("SELECT path, sha, facts_json FROM file_facts").fetchall():
                cached_facts[row["path"]] = (row["sha"], row["facts_json"])

        # Pre-compute shared fact cache keys for files not satisfied by the local worktree DB.
        shared_keys_by_path: dict[str, tuple[str, str, str]] = {}
        if not force and cache.enabled and self._has_default_extractors():
            for rel_path, sha in current_hashes.items():
                if rel_path in program_files:
                    continue
                local_hit = cached_facts.get(rel_path)
                if local_hit is not None and local_hit[0] == sha:
                    continue
                lang = "typescript" if is_typescript_path(rel_path) else ("cpp" if is_cpp_path(rel_path) else "python")
                ext_ver = _lang_extractor_version(lang, cfg)
                skey = make_fact_cache_key(
                    content_sha=sha,
                    rel_path=rel_path,
                    lang=lang,
                    extractor_version=ext_ver,
                )
                shared_keys_by_path[rel_path] = (skey, lang, ext_ver)

        shared_payloads = (
            cache.get_facts_batch([item[0] for item in shared_keys_by_path.values()])
            if shared_keys_by_path
            else {}
        )

        py_facts_by_path: dict[str, FileFacts] = {}
        ts_facts_by_path: dict[str, TSFileFacts] = {}
        cpp_facts_by_path: dict[str, CppFileFacts] = {}
        updated_facts_json: dict[str, tuple[str, str]] = {}
        shared_to_store: list[tuple[str, str, str, str, str, str]] = []
        files_parsed = 0
        local_hits = 0
        shared_hits = 0

        for rel_path, sha in current_hashes.items():
            if rel_path in program_files:
                continue
            is_ts = is_typescript_path(rel_path)
            is_cpp = is_cpp_path(rel_path)
            lang = "typescript" if is_ts else ("cpp" if is_cpp else "python")
            cached = cached_facts.get(rel_path)
            if not force and cached is not None and cached[0] == sha:
                raw_obj = json.loads(cached[1])
                payload = raw_obj.get("facts", raw_obj) if isinstance(raw_obj, dict) else raw_obj
                if is_ts:
                    ts_facts_by_path[rel_path] = TSFileFacts.from_dict(payload)
                elif is_cpp:
                    cpp_facts_by_path[rel_path] = CppFileFacts.from_dict(payload)
                else:
                    py_facts_by_path[rel_path] = FileFacts.from_dict(payload)
                local_hits += 1
                continue

            shared_info = shared_keys_by_path.get(rel_path)
            shared_raw = shared_payloads.get(shared_info[0]) if shared_info is not None else None
            if not force and shared_raw is not None:
                try:
                    raw_obj = json.loads(shared_raw)
                    payload = raw_obj.get("facts", raw_obj) if isinstance(raw_obj, dict) else raw_obj
                    if is_ts:
                        ts_facts_by_path[rel_path] = TSFileFacts.from_dict(payload)
                    elif is_cpp:
                        cpp_facts_by_path[rel_path] = CppFileFacts.from_dict(payload)
                    else:
                        py_facts_by_path[rel_path] = FileFacts.from_dict(payload)
                    updated_facts_json[rel_path] = (sha, shared_raw)
                    shared_hits += 1
                    continue
                except (TypeError, KeyError, ValueError, json.JSONDecodeError):
                    pass

            if is_ts:
                tf = ts_parse_fn(self.repo_root / rel_path, rel_path, sha)
                ts_facts_by_path[rel_path] = tf
                serialized = json.dumps({"lang": "typescript", "facts": tf.to_dict()}, ensure_ascii=True)
            elif is_cpp:
                cf = cpp_parse_fn(self.repo_root / rel_path, rel_path, sha)
                cpp_facts_by_path[rel_path] = cf
                serialized = json.dumps({"lang": "cpp", "facts": cf.to_dict()}, ensure_ascii=True)
            else:
                pf = py_parse_fn(self.repo_root / rel_path, rel_path, sha)
                py_facts_by_path[rel_path] = pf
                # `default=vars` writes the same bytes as dataclasses.asdict() without its deep copy,
                # which took about a second of a first build over 800 files.
                serialized = json.dumps({"lang": "python", "facts": pf}, ensure_ascii=True, default=vars)
            updated_facts_json[rel_path] = (sha, serialized)
            if cache.enabled and self._has_default_extractors():
                ext_ver = _lang_extractor_version(lang, cfg)
                skey = make_fact_cache_key(
                    content_sha=sha,
                    rel_path=rel_path,
                    lang=lang,
                    extractor_version=ext_ver,
                )
                shared_to_store.append((skey, sha, rel_path, lang, ext_ver, serialized))
            files_parsed += 1

        files_cached = local_hits + shared_hits
        if shared_to_store:
            cache.put_facts_batch(shared_to_store)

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

        prog_nodes_by_id: dict[str, NodeRecord] = {}
        for run in self._tool_runs:
            pg = program_to_graph(
                run.program(), lang=run.lang, tool=run.tool,
                repo_root=self.repo_root, config=cfg, file_hashes=current_hashes,
            )
            for n in pg.nodes:
                merged_nodes_by_id.setdefault(n.id, n)
                prog_nodes_by_id[n.id] = n
            merged_edges += pg.edges
            merged_unresolved += pg.unresolved
            merged_notes += pg.notes
            merged_files += pg.files
            all_parsed_docs |= pg.parsed_docs
            updated_facts_json |= pg.file_facts_json
            files_parsed += len(pg.files)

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
        http_nodes_by_id = {**py_nodes_by_id, **prog_nodes_by_id} if prog_nodes_by_id else py_nodes_by_id
        py_http_by_path: dict[str, HttpFacts] = {
            rel: py_facts_by_path[rel].http
            for rel in sorted(py_facts_by_path)
            if py_facts_by_path[rel].http is not None
        }
        prog_py_paths = sorted(p for p in program_files if p.endswith(".py") and p not in py_facts_by_path)
        if prog_py_paths:
            py_http_by_path.update(
                self._extract_program_py_http_facts(prog_py_paths, current_hashes, cfg, cache, force=force)
            )
        http_py_edges = (
            tuple(
                e
                for e in merged_edges
                if e.kind == "import" and e.src in http_nodes_by_id and http_nodes_by_id[e.src].kind == "file"
            )
            if prog_nodes_by_id
            else py_resolved.edges
        )
        http_resolved = resolve_http_interfaces(
            self.repo_root,
            cfg,
            py_http_by_path,
            http_nodes_by_id,
            http_py_edges,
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
        wsf_py_paths = sorted(set(py_facts_by_path) | set(prog_py_paths))
        wsf_py_nodes = {
            **py_nodes_by_id,
            **{nid: n for nid, n in prog_nodes_by_id.items() if n.lang == "python"},
        }
        wsf_cpp_facts = dict(cpp_facts_by_path)
        wsf_cpp_nodes = dict(cpp_nodes_by_id)
        prog_cpp_paths = sorted(p for p in program_files if is_cpp_path(p) and p not in cpp_facts_by_path)
        if prog_cpp_paths and cfg.wsf_bridge is not False:
            wsf_cpp_facts.update(
                self._extract_program_cpp_wsf_facts(prog_cpp_paths, current_hashes, cache, force=force)
            )
            wsf_cpp_nodes.update({nid: n for nid, n in prog_nodes_by_id.items() if n.lang in ("cpp", "c")})
        wsf_resolved = resolve_wsf_bridge(
            self.repo_root,
            cfg,
            wsf_py_paths,
            wsf_py_nodes,
            wsf_cpp_facts,
            wsf_cpp_nodes,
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
        # 失败的工具会改掉自己的键，下次查询必定重试，不必等用户改文件。
        facts_version = _facts_version(cfg, compiler_files=compiler_files, tool_runs=self._tool_runs)
        # 多语言后缀重叠（如 c 与 cpp 共用 .h）时按路径去重，优先保留已覆盖成功的记录。
        dedup_files: dict[str, FileRecord] = {}
        for rec in merged_files:
            prev = dedup_files.get(rec.path)
            if prev is None or (prev.parse_error is not None and rec.parse_error is None):
                dedup_files[rec.path] = rec
        merged_files = sorted(dedup_files.values(), key=lambda f: f.path)

        with conn:
            if deleted_paths:
                conn.executemany(
                    "DELETE FROM file_facts WHERE path = ?",
                    [(p,) for p in deleted_paths],
                )
            if force or local_version_stale:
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
                ],
            )

        parse_errors = sum(1 for f in merged_files if f.parse_error is not None)
        stats = CacheStats(
            mode=cache.mode,
            cache_dir=str(cache.cache_dir) if cache.cache_dir is not None else None,
            files_total=len(current_hashes),
            hits=files_cached,
            misses=files_parsed,
            local_hits=local_hits,
            shared_hits=shared_hits,
            snapshot_hit=False,
        )
        result = BuildResult(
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
            cache_stats=stats,
        )
        # 工具失败的结果不进共享快照，否则工具修好以后别的工作树还会取到它。
        storable = snapshot_key and not any(run.failed for run in self._tool_runs)
        snapshot_meta = (snapshot_key, len(current_hashes), facts_version, cfg.config_sha) if storable else None
        return result, snapshot_meta
