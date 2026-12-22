"""Incremental SQLite index builder and staleness checker (Section 3.5)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from codekeel.config import CodeKeelConfig, discover_python_files, load_config
from codekeel.extract.python import FACTS_VERSION, FileFacts, extract_python_file
from codekeel.index.schema import SCHEMA_VERSION, default_db_path, open_index_db
from codekeel.resolve.python import resolve_python_repo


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
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.config_path = Path(config_path) if config_path is not None else None
        self.db_path = Path(db_path).resolve() if db_path is not None else default_db_path(self.repo_root)
        self._extractor = extractor

    def _scan_files(self) -> dict[str, str]:
        rel_paths = discover_python_files(self.repo_root)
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

        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            stored_files = {
                row["path"]: row["sha"]
                for row in conn.execute("SELECT path, sha FROM files").fetchall()
            }
            meta = {
                row["key"]: row["value"]
                for row in conn.execute("SELECT key, value FROM meta").fetchall()
            }
        finally:
            conn.close()

        added = tuple(sorted(p for p in current_hashes if p not in stored_files))
        deleted = tuple(sorted(p for p in stored_files if p not in current_hashes))
        modified = tuple(
            sorted(p for p, sha in current_hashes.items() if p in stored_files and stored_files[p] != sha)
        )
        config_changed = meta.get("config_sha", "") != cfg.config_sha

        return StalenessReport(
            added=added,
            modified=modified,
            deleted=deleted,
            config_changed=config_changed,
            db_missing=False,
        )

    def build(self, *, force: bool = False) -> BuildResult:
        """Incrementally extract changed files, run full-repo resolution, and commit atomically."""
        current_hashes = self._scan_files()
        rel_paths = list(current_hashes)
        cfg = self._load_config(rel_paths)
        parse_fn = self._extractor if self._extractor is not None else extract_python_file

        conn = open_index_db(self.db_path, create=True)
        try:
            cached_facts: dict[str, tuple[str, str]] = {}
            version_row = conn.execute("SELECT value FROM meta WHERE key = 'facts_version'").fetchone()
            # Facts cached by an older extractor are stale even when the file SHA is unchanged.
            force = force or version_row is None or version_row[0] != FACTS_VERSION
            if not force:
                for row in conn.execute("SELECT path, sha, facts_json FROM file_facts").fetchall():
                    cached_facts[row["path"]] = (row["sha"], row["facts_json"])

            facts_by_path: dict[str, FileFacts] = {}
            updated_facts_json: dict[str, tuple[str, str]] = {}
            files_parsed = 0
            files_cached = 0

            for rel_path, sha in current_hashes.items():
                cached = cached_facts.get(rel_path)
                if not force and cached is not None and cached[0] == sha:
                    facts_by_path[rel_path] = FileFacts.from_dict(json.loads(cached[1]))
                    files_cached += 1
                else:
                    facts = parse_fn(self.repo_root / rel_path, rel_path, sha)
                    facts_by_path[rel_path] = facts
                    updated_facts_json[rel_path] = (sha, json.dumps(facts.to_dict(), ensure_ascii=False))
                    files_parsed += 1

            deleted_paths = sorted(p for p in cached_facts if p not in current_hashes)
            resolved = resolve_python_repo(facts_by_path, cfg)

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
                            n.name,
                            n.signature,
                            n.is_public,
                            n.is_planned,
                            n.summary,
                            n.summary_source,
                        )
                        for n in resolved.nodes
                    ],
                )
                conn.executemany(
                    "INSERT INTO edges(src, dst, kind, confidence, path, line, via) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        (e.src, e.dst, e.kind, e.confidence, e.path, e.line, e.via)
                        for e in resolved.edges
                    ],
                )
                conn.executemany(
                    "INSERT INTO unresolved(src, called_name, path, line, reason, candidates) VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (u.src, u.called_name, u.path, u.line, u.reason, u.candidates)
                        for u in resolved.unresolved
                    ],
                )
                conn.executemany(
                    "INSERT INTO notes(node_id, tag, text, line) VALUES (?, ?, ?, ?)",
                    [(nt.node_id, nt.tag, nt.text, nt.line) for nt in resolved.notes],
                )
                conn.executemany(
                    "INSERT INTO files(path, sha, parse_error) VALUES (?, ?, ?)",
                    [(f.path, f.sha, f.parse_error) for f in resolved.files],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    [
                        ("schema_version", SCHEMA_VERSION),
                        ("facts_version", FACTS_VERSION),
                        ("config_sha", cfg.config_sha),
                        ("auto_partitioned", "1" if cfg.auto_partitioned else "0"),
                    ],
                )

            parse_errors = sum(1 for f in resolved.files if f.parse_error is not None)
            return BuildResult(
                files_total=len(current_hashes),
                files_parsed=files_parsed,
                files_cached=files_cached,
                files_deleted=len(deleted_paths),
                parse_errors=parse_errors,
                nodes_count=len(resolved.nodes),
                edges_count=len(resolved.edges),
                unresolved_count=len(resolved.unresolved),
                notes_count=len(resolved.notes),
                auto_partitioned=cfg.auto_partitioned,
                db_path=self.db_path,
            )
        finally:
            conn.close()
