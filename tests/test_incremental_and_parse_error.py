"""Tests for incremental extraction caching, staleness detection, deletion, and syntax errors."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from codekeel.extract.python import FileFacts, extract_python_file
from codekeel.index.builder import IndexBuilder


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_incremental_build_skips_unchanged_files_and_handles_deletion(tmp_path: Path) -> None:
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/a.py", "def helper_a() -> int:\n    return 1\n")
    _write(tmp_path, "pkg/b.py", "from pkg.a import helper_a\n\ndef run_b() -> int:\n    return helper_a()\n")
    _write(tmp_path, "pkg/c.py", "def helper_c() -> int:\n    return 2\n")

    parsed_paths: list[str] = []

    def spy_extract(abs_path: Path, rel_path: str, sha: str) -> FileFacts:
        parsed_paths.append(rel_path)
        return extract_python_file(abs_path, rel_path, sha)

    builder = IndexBuilder(tmp_path, extractor=spy_extract)

    # Initial build: staleness reports db_missing without creating db
    stale0 = builder.check_staleness()
    assert stale0.db_missing is True
    assert stale0.is_stale is True
    assert not builder.db_path.exists()

    res1 = builder.build()
    assert res1.files_total == 4
    assert res1.files_parsed == 4
    assert res1.files_cached == 0
    assert sorted(parsed_paths) == ["pkg/__init__.py", "pkg/a.py", "pkg/b.py", "pkg/c.py"]
    assert builder.check_staleness().is_stale is False

    # Modify ONLY pkg/b.py -> unchanged 3 files MUST NOT be re-parsed!
    parsed_paths.clear()
    _write(
        tmp_path,
        "pkg/b.py",
        "from pkg.c import helper_c\n\ndef run_b() -> int:\n    return helper_c()\n",
    )

    stale1 = builder.check_staleness()
    assert stale1.is_stale is True
    assert stale1.modified == ("pkg/b.py",)
    assert stale1.added == ()
    assert stale1.deleted == ()

    res2 = builder.build()
    assert res2.files_parsed == 1
    assert res2.files_cached == 3
    assert parsed_paths == ["pkg/b.py"]

    # Cross-file resolution updated: run_b now calls helper_c, no longer helper_a
    conn = sqlite3.connect(str(res2.db_path))
    try:
        dsts = [
            r[0]
            for r in conn.execute(
                "SELECT dst FROM edges WHERE src = 'pkg/b.py::run_b' AND kind = 'call'"
            ).fetchall()
        ]
        assert dsts == ["pkg/c.py::helper_c"]
    finally:
        conn.close()

    # Delete pkg/a.py -> stale nodes/edges purged cleanly without re-parsing remaining 3 files
    parsed_paths.clear()
    (tmp_path / "pkg/a.py").unlink()
    stale2 = builder.check_staleness()
    assert stale2.deleted == ("pkg/a.py",)

    res3 = builder.build()
    assert res3.files_total == 3
    assert res3.files_parsed == 0
    assert res3.files_cached == 3
    assert res3.files_deleted == 1
    assert parsed_paths == []

    conn = sqlite3.connect(str(res3.db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM nodes WHERE path = 'pkg/a.py'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM files WHERE path = 'pkg/a.py'").fetchone()[0] == 0
    finally:
        conn.close()


def test_parse_error_recorded_without_crashing(tmp_path: Path) -> None:
    _write(tmp_path, "pkg/good.py", "def ok() -> int:\n    return 42\n")
    _write(tmp_path, "pkg/broken.py", "def broken(:\n    pass\n")
    bad_utf8 = tmp_path / "pkg/bad_encoding.py"
    bad_utf8.write_bytes(b"\xff\xfe\x00invalid utf-8")

    res = IndexBuilder(tmp_path).build()
    assert res.files_total == 3
    assert res.parse_errors == 2

    conn = sqlite3.connect(str(res.db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = {r["path"]: r["parse_error"] for r in conn.execute("SELECT path, parse_error FROM files")}
        assert rows["pkg/good.py"] is None
        assert rows["pkg/broken.py"] is not None
        assert "SyntaxError" in rows["pkg/broken.py"]
        assert rows["pkg/bad_encoding.py"] is not None
        assert "UnicodeDecodeError" in rows["pkg/bad_encoding.py"]
        # Good file is still indexed
        ok_node = conn.execute("SELECT id FROM nodes WHERE id = 'pkg/good.py::ok'").fetchone()
        assert ok_node is not None
    finally:
        conn.close()
