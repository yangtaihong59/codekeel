"""SQLite schema and frozen record models for .codekeel/cache/index.db."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = "codekeel.index.v2"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    parent TEXT,
    level INTEGER,
    kind TEXT,
    lang TEXT,
    path TEXT,
    line_start INTEGER,
    line_end INTEGER,
    name TEXT,
    signature TEXT,
    is_public INTEGER,
    is_planned INTEGER,
    summary TEXT,
    summary_source TEXT
);

CREATE TABLE IF NOT EXISTS edges (
    src TEXT,
    dst TEXT,
    kind TEXT,
    confidence TEXT,
    path TEXT,
    line INTEGER,
    via TEXT
);

CREATE TABLE IF NOT EXISTS unresolved (
    src TEXT,
    called_name TEXT,
    path TEXT,
    line INTEGER,
    reason TEXT,
    candidates TEXT
);

CREATE TABLE IF NOT EXISTS notes (
    node_id TEXT,
    tag TEXT,
    text TEXT,
    line INTEGER
);

CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    sha TEXT,
    parse_error TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS file_facts (
    path TEXT PRIMARY KEY,
    sha TEXT,
    facts_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_nodes_parent ON nodes(parent);
CREATE INDEX IF NOT EXISTS idx_nodes_level ON nodes(level);
CREATE INDEX IF NOT EXISTS idx_nodes_path ON nodes(path);
CREATE INDEX IF NOT EXISTS idx_nodes_name ON nodes(name);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS idx_unresolved_src ON unresolved(src);
CREATE INDEX IF NOT EXISTS idx_unresolved_name ON unresolved(called_name);
"""


@dataclass(frozen=True)
class NodeRecord:
    id: str
    parent: str | None
    level: int
    kind: str
    lang: str
    path: str
    line_start: int
    line_end: int
    name: str
    signature: str
    is_public: int
    is_planned: int
    summary: str
    summary_source: str


def row_to_node(row: sqlite3.Row) -> NodeRecord:
    return NodeRecord(
        id=row["id"],
        parent=row["parent"],
        level=int(row["level"]),
        kind=row["kind"],
        lang=row["lang"],
        path=row["path"],
        line_start=int(row["line_start"]),
        line_end=int(row["line_end"]),
        name=row["name"],
        signature=row["signature"],
        is_public=int(row["is_public"]),
        is_planned=int(row["is_planned"]),
        summary=row["summary"],
        summary_source=row["summary_source"],
    )


@dataclass(frozen=True)
class EdgeRecord:
    src: str
    dst: str
    kind: str
    confidence: str
    path: str
    line: int
    via: str = ""


@dataclass(frozen=True)
class UnresolvedRecord:
    src: str
    called_name: str
    path: str
    line: int
    reason: str
    candidates: str = "[]"

    def candidate_list(self) -> list[str]:
        return list(json.loads(self.candidates))


@dataclass(frozen=True)
class NoteRecord:
    node_id: str
    tag: str
    text: str
    line: int


@dataclass(frozen=True)
class FileRecord:
    path: str
    sha: str
    parse_error: str | None = None


# A build holds the write lock from its file scan to its commit, so whoever waits for it waits for a
# whole build; SQLite's default of 5 seconds is shorter than one build of a large repository.
# The lock disappears with the process holding it, so a crashed build never makes anyone wait.
LOCK_TIMEOUT_S = 300.0


def default_db_path(repo_root: str | Path) -> Path:
    """Return the default cache path .codekeel/cache/index.db under repo_root."""
    return Path(repo_root).resolve() / ".codekeel" / "cache" / "index.db"


def init_schema(conn: sqlite3.Connection) -> None:
    """Initialize all index tables and query indexes idempotently."""
    conn.executescript(SCHEMA_SQL)


def open_index_db(db_path: str | Path, *, create: bool = True) -> sqlite3.Connection:
    """Open the SQLite index database, creating parent directories and schema if requested."""
    path = Path(db_path)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=LOCK_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    if create:
        init_schema(conn)
    return conn
