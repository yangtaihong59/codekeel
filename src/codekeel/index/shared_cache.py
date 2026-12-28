"""Content-addressed cross-worktree shared incremental analysis cache.

Stores extracted per-file facts and resolved index snapshots keyed strictly by
actual file content SHA-256, repo-relative path, language, and extractor/schema
versions (never by mtime), under `<git-common-dir>/codekeel-cache` by default
or `CODEKEEL_CACHE_DIR` when explicitly overridden.

Falls back cleanly to single-worktree or in-memory SQLite on non-Git directories
or read-only filesystems without raising errors. Uses SQLite WAL + busy_timeout
and atomic temp-file replacement for safe concurrent multi-process access.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from codekeel.index.schema import SCHEMA_VERSION, default_db_path

CACHE_SCHEMA_VERSION = "codekeel.shared_cache.v1"
CACHE_ENV_VAR = "CODEKEEL_CACHE_DIR"
SHARED_DB_FILENAME = "shared_facts.db"
SNAPSHOTS_DIRNAME = "snapshots"
TOOLS_DIRNAME = "tools"
WORKTREES_DIRNAME = "worktrees"
MAX_SNAPSHOTS = 8
MAX_TOOL_CACHE_ENTRIES_PER_LANG = 12
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024  # Skip full-DB snapshot copy for giant (>64 MiB) indexes; per-file fact cache still applies.
CACHE_BUSY_TIMEOUT_MS = 60_000
_WRITE_RETRIES = 6

_INDEX_TABLES: tuple[str, ...] = (
    "nodes",
    "edges",
    "unresolved",
    "notes",
    "files",
    "meta",
    "file_facts",
)

_SHARED_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS fact_entries (
    cache_key TEXT PRIMARY KEY,
    content_sha TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    lang TEXT NOT NULL,
    extractor_version TEXT NOT NULL,
    facts_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshot_entries (
    snapshot_key TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    files_count INTEGER NOT NULL,
    schema_version TEXT NOT NULL,
    facts_version TEXT NOT NULL,
    config_sha TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cache_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fact_entries_updated ON fact_entries(updated_at);
CREATE INDEX IF NOT EXISTS idx_snapshot_entries_updated ON snapshot_entries(updated_at);
"""


@dataclass(frozen=True)
class SharedCacheLocation:
    """Resolved shared cache location and mode for a repository root."""

    cache_dir: Path | None
    db_path: Path | None
    mode: str  # "env" | "git_common_dir" | "local_fallback" | "memory_fallback" | "disabled"
    git_common_dir: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "cache_dir": str(self.cache_dir) if self.cache_dir is not None else None,
            "db_path": str(self.db_path) if self.db_path is not None else None,
            "git_common_dir": str(self.git_common_dir) if self.git_common_dir is not None else None,
        }


@dataclass(frozen=True)
class CacheStats:
    """Per-build cache statistics (hits, misses, shared hits, snapshot hit, directory)."""

    mode: str
    cache_dir: str | None
    files_total: int
    hits: int
    misses: int
    local_hits: int
    shared_hits: int
    snapshot_hit: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "cache_dir": self.cache_dir,
            "files_total": self.files_total,
            "hits": self.hits,
            "misses": self.misses,
            "local_hits": self.local_hits,
            "shared_hits": self.shared_hits,
            "snapshot_hit": self.snapshot_hit,
        }


def find_git_common_dir(
    repo_root: str | Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve the shared Git common dir purely from filesystem metadata (no subprocess).

    Matches `git rev-parse --git-common-dir` for normal repositories, linked worktrees
    (`.git` file pointing to `gitdir:` with a `commondir` file), and subdirectories.
    """
    environ = os.environ if env is None else env
    env_common = (environ.get("GIT_COMMON_DIR") or "").strip()
    if env_common:
        cand = Path(env_common).expanduser()
        if not cand.is_absolute():
            cand = Path(repo_root).resolve() / cand
        if cand.is_dir():
            return cand.resolve()

    start = Path(repo_root).resolve()
    if start.is_file():
        start = start.parent

    for current in (start, *start.parents):
        dot_git = current / ".git"
        if dot_git.is_dir():
            common_file = dot_git / "commondir"
            if common_file.is_file():
                try:
                    raw_common = common_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    return dot_git.resolve()
                if raw_common:
                    target = Path(raw_common)
                    if not target.is_absolute():
                        target = dot_git / target
                    if target.is_dir():
                        return target.resolve()
            return dot_git.resolve()

        if dot_git.is_file():
            try:
                first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            except (OSError, IndexError):
                return None
            if not first_line.lower().startswith("gitdir:"):
                return None
            raw_gitdir = first_line.split(":", 1)[1].strip()
            if not raw_gitdir:
                return None
            gitdir = Path(raw_gitdir)
            if not gitdir.is_absolute():
                gitdir = current / gitdir
            gitdir = gitdir.resolve()
            if not gitdir.is_dir():
                return None
            common_file = gitdir / "commondir"
            if common_file.is_file():
                try:
                    raw_common = common_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    return gitdir
                if raw_common:
                    target = Path(raw_common)
                    if not target.is_absolute():
                        target = gitdir / target
                    if target.is_dir():
                        return target.resolve()
            return gitdir

    return None


def resolve_shared_cache_location(
    repo_root: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    no_cache: bool = False,
    explicit_db_path: str | Path | None = None,
) -> SharedCacheLocation:
    """Determine the shared cache directory.

    Priority:
      1. `--no-cache` -> disabled
      2. `CODEKEEL_CACHE_DIR` -> env override
      3. External `--db-path` outside `repo_root` -> sibling `shared/` beside `--db-path` (zero writes to repo)
      4. Git repository -> `<git-common-dir>/codekeel-cache` (shared across all worktrees)
      5. Non-Git directory -> `<repo_root>/.codekeel/cache/shared`
    """
    root = Path(repo_root).resolve()
    environ = os.environ if env is None else env
    git_common = find_git_common_dir(root, env=environ)

    if no_cache:
        return SharedCacheLocation(
            cache_dir=None,
            db_path=None,
            mode="disabled",
            git_common_dir=git_common,
        )

    override = (environ.get(CACHE_ENV_VAR) or "").strip()
    if override:
        cdir = Path(override).expanduser().resolve()
        return SharedCacheLocation(
            cache_dir=cdir,
            db_path=cdir / SHARED_DB_FILENAME,
            mode="env",
            git_common_dir=git_common,
        )

    if explicit_db_path is not None:
        ext_db = Path(explicit_db_path).resolve()
        if root not in ext_db.parents and ext_db != root:
            cdir = ext_db.parent / "shared"
            return SharedCacheLocation(
                cache_dir=cdir,
                db_path=cdir / SHARED_DB_FILENAME,
                mode="external_db_sibling",
                git_common_dir=git_common,
            )

    if git_common is not None:
        cdir = git_common / "codekeel-cache"
        return SharedCacheLocation(
            cache_dir=cdir,
            db_path=cdir / SHARED_DB_FILENAME,
            mode="git_common_dir",
            git_common_dir=git_common,
        )

    local_dir = root / ".codekeel" / "cache" / "shared"
    return SharedCacheLocation(
        cache_dir=local_dir,
        db_path=local_dir / SHARED_DB_FILENAME,
        mode="local_fallback",
        git_common_dir=None,
    )


def resolve_worktree_index_db_path(
    repo_root: str | Path,
    *,
    explicit_db_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the SQLite index.db path for a worktree.

    When `CODEKEEL_CACHE_DIR` is set and no explicit `db_path` is provided, places
    the worktree's index DB under `<CODEKEEL_CACHE_DIR>/worktrees/<hash>/index.db`
    so scanning a read-only worktree never writes inside the repository.
    """
    if explicit_db_path is not None:
        return Path(explicit_db_path).resolve()
    root = Path(repo_root).resolve()
    environ = os.environ if env is None else env
    override = (environ.get(CACHE_ENV_VAR) or "").strip()
    if override:
        cdir = Path(override).expanduser().resolve()
        wt_hash = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:16]
        return cdir / WORKTREES_DIRNAME / wt_hash / "index.db"
    return default_db_path(root)


def resolve_tool_cache_dir(
    repo_root: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    no_cache: bool = False,
    explicit_db_path: str | Path | None = None,
    shared_cache: SharedFactCache | None = None,
    fallback_dir: Path | None = None,
) -> Path | None:
    """Resolve the cross-worktree shared cache root for external tool `Program` caches.

    Returns None when `--no-cache` is enabled so external tools bypass persistent disk caches.
    """
    if no_cache:
        return None
    if shared_cache is not None:
        if not shared_cache.enabled:
            return None
        if shared_cache.cache_dir is not None:
            return shared_cache.cache_dir
        return fallback_dir
    loc = resolve_shared_cache_location(
        repo_root,
        env=env,
        no_cache=no_cache,
        explicit_db_path=explicit_db_path,
    )
    return loc.cache_dir if loc.cache_dir is not None else fallback_dir


def make_fact_cache_key(
    *,
    content_sha: str,
    rel_path: str,
    lang: str,
    extractor_version: str,
) -> str:
    """Compute a deterministic content-addressed cache key for one file's extracted facts."""
    payload = f"{CACHE_SCHEMA_VERSION}|{SCHEMA_VERSION}|{extractor_version}|{lang}|{rel_path}|{content_sha}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def make_snapshot_cache_key(
    file_hashes: Mapping[str, str],
    *,
    config_sha: str,
    config_schema: str,
    facts_version: str,
    extra_hashes: Mapping[str, str] | None = None,
) -> str:
    """Compute a deterministic content-addressed snapshot key covering all build inputs."""
    hasher = hashlib.sha256()
    hasher.update(f"{CACHE_SCHEMA_VERSION}|{SCHEMA_VERSION}|{config_schema}|{config_sha}|{facts_version}\n".encode())
    for rel_path in sorted(file_hashes):
        hasher.update(f"F:{rel_path}={file_hashes[rel_path]}\n".encode())
    if extra_hashes:
        for rel_path in sorted(extra_hashes):
            hasher.update(f"E:{rel_path}={extra_hashes[rel_path]}\n".encode())
    return hasher.hexdigest()


def _configure_wal_connection(conn: sqlite3.Connection, *, is_memory: bool = False) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {CACHE_BUSY_TIMEOUT_MS}")
    if not is_memory:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.Error:
            pass
    conn.executescript(_SHARED_SCHEMA_SQL)


def _with_busy_retry(fn: Any) -> Any:
    last_exc: Exception | None = None
    for attempt in range(_WRITE_RETRIES):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt + 1 < _WRITE_RETRIES:
                last_exc = exc
                time.sleep(0.02 * (attempt + 1) + random.uniform(0.0, 0.02))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return None


class SharedFactCache:
    """Multi-worktree content-addressed SQLite cache (WAL + busy_timeout + graceful fallback)."""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        env: Mapping[str, str] | None = None,
        no_cache: bool = False,
        explicit_db_path: str | Path | None = None,
        location: SharedCacheLocation | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self._env = os.environ if env is None else env
        self._explicit_db_path = Path(explicit_db_path).resolve() if explicit_db_path is not None else None
        self.location = (
            location
            if location is not None
            else resolve_shared_cache_location(
                self.repo_root,
                env=self._env,
                no_cache=no_cache,
                explicit_db_path=self._explicit_db_path,
            )
        )
        self._conn: sqlite3.Connection | None = None
        self._is_memory = False
        self._disabled = self.location.mode == "disabled"

    @property
    def enabled(self) -> bool:
        return not self._disabled

    @property
    def mode(self) -> str:
        return self.location.mode

    @property
    def cache_dir(self) -> Path | None:
        return self.location.cache_dir

    @property
    def snapshots_dir(self) -> Path | None:
        return self.location.cache_dir / SNAPSHOTS_DIRNAME if self.location.cache_dir is not None else None

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _try_open_disk(self, db_path: Path) -> sqlite3.Connection | None:
        conn: sqlite3.Connection | None = None
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), timeout=CACHE_BUSY_TIMEOUT_MS / 1000.0)
            _configure_wal_connection(conn, is_memory=False)
            # Probe writability on read-only filesystems without leaving junk behind.
            _with_busy_retry(
                lambda: conn.execute(
                    "INSERT OR REPLACE INTO cache_meta(key, value) VALUES ('schema_version', ?)",
                    (CACHE_SCHEMA_VERSION,),
                )
            )
            conn.commit()
            return conn
        except (OSError, PermissionError, sqlite3.Error):
            if conn is not None:
                with suppress(sqlite3.Error):
                    conn.close()
            return None

    def _ensure_conn(self) -> sqlite3.Connection | None:
        if self._disabled:
            return None
        if self._conn is not None:
            return self._conn

        candidates: list[tuple[Path, str]] = []
        if self.location.db_path is not None:
            candidates.append((self.location.db_path, self.location.mode))
        # Only fall back inside repo_root when the caller did not isolate writes via an external db_path.
        allow_repo_fallback = self._explicit_db_path is None or (
            self.repo_root in self._explicit_db_path.parents
        )
        if allow_repo_fallback:
            local_fallback = self.repo_root / ".codekeel" / "cache" / "shared" / SHARED_DB_FILENAME
            if not candidates or candidates[0][0] != local_fallback:
                candidates.append((local_fallback, "local_fallback"))

        for cand_path, cand_mode in candidates:
            conn = self._try_open_disk(cand_path)
            if conn is not None:
                self._conn = conn
                self._is_memory = False
                self.location = SharedCacheLocation(
                    cache_dir=cand_path.parent,
                    db_path=cand_path,
                    mode=cand_mode,
                    git_common_dir=self.location.git_common_dir,
                )
                return conn

        # Unwritable / read-only filesystem: fall back transparently to in-memory SQLite.
        conn = sqlite3.connect(":memory:")
        _configure_wal_connection(conn, is_memory=True)
        self._conn = conn
        self._is_memory = True
        self.location = SharedCacheLocation(
            cache_dir=None,
            db_path=None,
            mode="memory_fallback",
            git_common_dir=self.location.git_common_dir,
        )
        return conn

    def get_facts_batch(self, keys: Sequence[str]) -> dict[str, str]:
        """Fetch cached `facts_json` payloads by content-addressed cache keys."""
        if not keys or self._disabled:
            return {}
        conn = self._ensure_conn()
        if conn is None:
            return {}
        found: dict[str, str] = {}
        unique_keys = list(dict.fromkeys(keys))
        try:
            for idx in range(0, len(unique_keys), 400):
                chunk = unique_keys[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT cache_key, facts_json FROM fact_entries WHERE cache_key IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    found[str(row["cache_key"])] = str(row["facts_json"])
        except sqlite3.Error:
            return {}
        return found

    def put_facts_batch(
        self,
        entries: Sequence[tuple[str, str, str, str, str, str]],
    ) -> None:
        """Upsert `(cache_key, content_sha, rel_path, lang, extractor_version, facts_json)` rows."""
        if not entries or self._disabled:
            return
        conn = self._ensure_conn()
        if conn is None:
            return
        now = time.time()
        rows = [(k, sha, rel, lang, ver, payload, now) for k, sha, rel, lang, ver, payload in entries]

        def _write() -> None:
            with conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO fact_entries(
                        cache_key, content_sha, rel_path, lang, extractor_version, facts_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )

        try:
            _with_busy_retry(_write)
        except sqlite3.Error:
            pass

    def get_snapshot_path(self, snapshot_key: str) -> Path | None:
        """Return an existing validated snapshot DB path for `snapshot_key`, or None."""
        if self._disabled or not snapshot_key:
            return None
        conn = self._ensure_conn()
        if conn is None or self._is_memory or self.snapshots_dir is None:
            return None
        try:
            row = conn.execute(
                "SELECT filename FROM snapshot_entries WHERE snapshot_key = ?",
                (snapshot_key,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        snap_path = self.snapshots_dir / str(row["filename"])
        if not snap_path.is_file() or snap_path.stat().st_size == 0:
            return None
        try:
            _with_busy_retry(
                lambda: conn.execute(
                    "UPDATE snapshot_entries SET updated_at = ? WHERE snapshot_key = ?",
                    (time.time(), snapshot_key),
                )
            )
            conn.commit()
        except sqlite3.Error:
            pass
        return snap_path

    def put_snapshot(
        self,
        snapshot_key: str,
        source_db_path: Path,
        *,
        files_count: int,
        facts_version: str,
        config_sha: str,
    ) -> Path | None:
        """Atomically persist a self-contained SQLite index snapshot under `snapshots/`."""
        if self._disabled or not snapshot_key or not source_db_path.is_file():
            return None
        try:
            if source_db_path.stat().st_size > MAX_SNAPSHOT_BYTES:
                return None
        except OSError:
            return None
        conn = self._ensure_conn()
        if conn is None or self._is_memory or self.snapshots_dir is None:
            return None

        snap_dir = self.snapshots_dir
        try:
            snap_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None

        filename = f"{snapshot_key}.db"
        final_path = snap_dir / filename
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".snap-", suffix=".db.tmp", dir=str(snap_dir))
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)

        src_conn: sqlite3.Connection | None = None
        dst_conn: sqlite3.Connection | None = None
        try:
            src_conn = sqlite3.connect(f"file:{source_db_path}?mode=ro", uri=True, timeout=CACHE_BUSY_TIMEOUT_MS / 1000.0)
            dst_conn = sqlite3.connect(str(tmp_path), timeout=CACHE_BUSY_TIMEOUT_MS / 1000.0)
            src_conn.backup(dst_conn)
            dst_conn.commit()
            dst_conn.close()
            dst_conn = None
            src_conn.close()
            src_conn = None
            os.replace(str(tmp_path), str(final_path))
        except (OSError, sqlite3.Error):
            if dst_conn is not None:
                try:
                    dst_conn.close()
                except sqlite3.Error:
                    pass
            if src_conn is not None:
                try:
                    src_conn.close()
                except sqlite3.Error:
                    pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            return None

        now = time.time()

        def _record() -> None:
            with conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO snapshot_entries(
                        snapshot_key, filename, files_count, schema_version, facts_version, config_sha, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (snapshot_key, filename, files_count, SCHEMA_VERSION, facts_version, config_sha, now),
                )

        try:
            _with_busy_retry(_record)
            self._prune_old_snapshots(conn, snap_dir)
        except sqlite3.Error:
            pass
        return final_path

    def _prune_old_snapshots(self, conn: sqlite3.Connection, snap_dir: Path) -> None:
        rows = conn.execute(
            "SELECT snapshot_key, filename FROM snapshot_entries ORDER BY updated_at DESC"
        ).fetchall()
        if len(rows) <= MAX_SNAPSHOTS:
            return
        victims = rows[MAX_SNAPSHOTS:]
        try:
            with conn:
                conn.executemany(
                    "DELETE FROM snapshot_entries WHERE snapshot_key = ?",
                    [(str(r["snapshot_key"]),) for r in victims],
                )
        except sqlite3.Error:
            return
        for r in victims:
            try:
                (snap_dir / str(r["filename"])).unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def restore_snapshot_into(snapshot_path: Path, dst_conn: sqlite3.Connection) -> bool:
        """Copy all 7 index tables from `snapshot_path` into `dst_conn` inside its active transaction."""
        if not snapshot_path.is_file():
            return False
        attached = False
        try:
            src_conn = sqlite3.connect(
                f"file:{snapshot_path}?mode=ro",
                uri=True,
                timeout=CACHE_BUSY_TIMEOUT_MS / 1000.0,
            )
            try:
                tables = {
                    str(r[0])
                    for r in src_conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
                }
                if not set(_INDEX_TABLES) <= tables:
                    return False

                for table in _INDEX_TABLES:
                    dst_conn.execute(f"DELETE FROM {table}")
                    rows = src_conn.execute(f"SELECT * FROM {table}").fetchall()
                    if not rows:
                        continue
                    cols = len(rows[0])
                    placeholders = ",".join("?" for _ in range(cols))
                    dst_conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
                attached = True
                return True
            finally:
                src_conn.close()
        except (OSError, sqlite3.Error):
            return attached

    def record_run_stats(self, stats: CacheStats) -> None:
        """Persist latest build cache statistics for `codekeel cache status`."""
        if self._disabled:
            return
        conn = self._ensure_conn()
        if conn is None:
            return
        payload = json.dumps(
            {**stats.to_dict(), "repo_root": str(self.repo_root), "timestamp": time.time()},
            ensure_ascii=False,
        )

        def _write() -> None:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO cache_meta(key, value) VALUES ('last_run_stats', ?)",
                    (payload,),
                )

        try:
            _with_busy_retry(_write)
        except sqlite3.Error:
            pass

    def get_status(self) -> dict[str, Any]:
        """Return cache location, entry counts, disk usage, and latest run statistics (read-only)."""
        loc = self.location
        status: dict[str, Any] = {
            "mode": loc.mode,
            "cache_dir": str(loc.cache_dir) if loc.cache_dir is not None else None,
            "db_path": str(loc.db_path) if loc.db_path is not None else None,
            "git_common_dir": str(loc.git_common_dir) if loc.git_common_dir is not None else None,
            "schema_version": CACHE_SCHEMA_VERSION,
            "index_schema_version": SCHEMA_VERSION,
            "exists": False,
            "fact_entries": 0,
            "snapshot_entries": 0,
            "program_entries": 0,
            "total_bytes": 0,
            "last_run": None,
        }
        has_db = loc.db_path is not None and loc.db_path.is_file()
        tools_dir = loc.cache_dir / TOOLS_DIRNAME if loc.cache_dir is not None else None
        has_tools = tools_dir is not None and tools_dir.is_dir()
        if not has_db and not has_tools:
            return status

        status["exists"] = True
        total_bytes = 0
        program_entries = 0
        if loc.cache_dir is not None and loc.cache_dir.is_dir():
            for child in loc.cache_dir.rglob("*"):
                if child.is_file():
                    try:
                        total_bytes += child.stat().st_size
                    except OSError:
                        pass
            if has_tools and tools_dir is not None:
                for child in tools_dir.rglob("*.json"):
                    if child.is_file() and child.name != "versions.json":
                        program_entries += 1
        status["total_bytes"] = total_bytes
        status["program_entries"] = program_entries

        if has_db and loc.db_path is not None:
            try:
                conn = sqlite3.connect(f"file:{loc.db_path}?mode=ro", uri=True, timeout=5.0)
                conn.row_factory = sqlite3.Row
                try:
                    status["fact_entries"] = int(conn.execute("SELECT COUNT(*) FROM fact_entries").fetchone()[0])
                    status["snapshot_entries"] = int(
                        conn.execute("SELECT COUNT(*) FROM snapshot_entries").fetchone()[0]
                    )
                    row = conn.execute("SELECT value FROM cache_meta WHERE key = 'last_run_stats'").fetchone()
                    if row is not None:
                        status["last_run"] = json.loads(str(row["value"]))
                finally:
                    conn.close()
            except (OSError, sqlite3.Error, json.JSONDecodeError):
                pass
        return status

    def clean(self) -> dict[str, Any]:
        """Clear cached fact entries, snapshot DB files, external tool Program caches, and worktree caches safely."""
        before = self.get_status()
        loc = self.location
        removed_files = 0
        removed_program_files = 0
        freed_bytes = 0

        self.close()

        if loc.cache_dir is not None and loc.cache_dir.is_dir():
            snap_dir = loc.cache_dir / SNAPSHOTS_DIRNAME
            if snap_dir.is_dir():
                for item in list(snap_dir.iterdir()):
                    if item.is_file():
                        try:
                            freed_bytes += item.stat().st_size
                            item.unlink()
                            removed_files += 1
                        except OSError:
                            pass

            tools_dir = loc.cache_dir / TOOLS_DIRNAME
            if tools_dir.is_dir():
                for item in list(tools_dir.rglob("*.json")):
                    if item.is_file():
                        try:
                            freed_bytes += item.stat().st_size
                            is_prog = item.name != "versions.json"
                            item.unlink()
                            if is_prog:
                                removed_program_files += 1
                        except OSError:
                            pass

            if loc.db_path is not None and loc.db_path.is_file():
                try:
                    conn = sqlite3.connect(str(loc.db_path), timeout=CACHE_BUSY_TIMEOUT_MS / 1000.0)
                    _configure_wal_connection(conn, is_memory=False)
                    with conn:
                        conn.execute("DELETE FROM fact_entries")
                        conn.execute("DELETE FROM snapshot_entries")
                        conn.execute("DELETE FROM cache_meta WHERE key = 'last_run_stats'")
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    conn.execute("VACUUM")
                    conn.close()
                except sqlite3.Error:
                    pass

        after = self.get_status()
        freed_bytes = max(freed_bytes, max(0, int(before["total_bytes"]) - int(after["total_bytes"])))
        return {
            "ok": True,
            "mode": loc.mode,
            "cache_dir": str(loc.cache_dir) if loc.cache_dir is not None else None,
            "removed_fact_entries": int(before["fact_entries"]),
            "removed_snapshot_entries": int(before["snapshot_entries"]),
            "removed_snapshot_files": removed_files,
            "removed_program_files": removed_program_files,
            "freed_bytes": freed_bytes,
        }
