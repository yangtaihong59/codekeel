"""Several agents query one repository at once, so index updates must not race each other."""

from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from codekeel.extract.python import FileFacts, extract_python_file
from codekeel.index.builder import BuildResult, IndexBuilder


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg/__init__.py").write_text("", encoding="utf-8")
    (root / "pkg/a.py").write_text("def first() -> int:\n    return 1\n", encoding="utf-8")
    (root / "pkg/b.py").write_text(
        "from pkg.a import first\n\n\ndef second() -> int:\n    return first()\n", encoding="utf-8"
    )
    return root


@pytest.mark.parametrize("index", ["missing", "stale"])
def test_four_processes_query_an_outdated_index(repo: Path, index: str) -> None:
    if index == "stale":
        IndexBuilder(repo).build()
    with (repo / "pkg/b.py").open("a", encoding="utf-8") as fh:
        fh.write("\n\ndef added_later() -> int:\n    return second()\n")

    command = [sys.executable, "-m", "codekeel.cli", "orient", "--repo", str(repo), "added_later"]
    procs = [
        subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)
    ]
    outputs = [(*proc.communicate(timeout=60), proc.returncode) for proc in procs]

    assert [(err, code) for _, err, code in outputs] == [("", 0)] * 4
    assert len({out for out, _, _ in outputs}) == 1
    assert "pkg/b.py::added_later" in outputs[0][0]
    assert "警告" not in outputs[0][0]


def _build_while_another_build_runs(
    repo: Path, during: Callable[[], None]
) -> tuple[BuildResult, BuildResult]:
    """Start a build, pause it inside extraction, run `during`, then let a second build compete."""
    extracting, resume = threading.Event(), threading.Event()

    def paused_extractor(abs_path: Path, rel_path: str, sha: str) -> FileFacts:
        extracting.set()
        assert resume.wait(30)
        return extract_python_file(abs_path, rel_path, sha)

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(IndexBuilder(repo, extractor=paused_extractor).build)
        try:
            assert extracting.wait(30)
            during()
            second = pool.submit(IndexBuilder(repo).build)
            # The second build must be waiting for the first one, not extracting the same files.
            with pytest.raises(TimeoutError):
                second.result(timeout=0.5)
        finally:
            resume.set()
        return first.result(timeout=30), second.result(timeout=30)


def test_waiting_build_reuses_the_index_just_written(repo: Path) -> None:
    def check() -> None:
        assert IndexBuilder(repo).check_staleness().is_stale

    first, second = _build_while_another_build_runs(repo, check)
    assert (first.files_parsed, first.files_cached) == (3, 0)
    assert (second.files_parsed, second.files_cached) == (0, 3)
    assert (second.nodes_count, second.edges_count) == (first.nodes_count, first.edges_count)
    assert not IndexBuilder(repo).check_staleness().is_stale


def test_waiting_build_still_indexes_files_changed_meanwhile(repo: Path) -> None:
    def add_file() -> None:
        (repo / "pkg/c.py").write_text("def third() -> int:\n    return 3\n", encoding="utf-8")

    first, second = _build_while_another_build_runs(repo, add_file)
    assert first.files_total == 3
    assert (second.files_total, second.files_parsed) == (4, 1)
    assert not IndexBuilder(repo).check_staleness().is_stale


def test_index_file_without_tables_counts_as_missing(repo: Path) -> None:
    # SQLite creates the file before the first build has committed anything into it.
    builder = IndexBuilder(repo)
    builder.db_path.parent.mkdir(parents=True)
    builder.db_path.touch()
    report = builder.check_staleness()
    assert report.db_missing
    assert report.added == ("pkg/__init__.py", "pkg/a.py", "pkg/b.py")
    assert builder.build().files_parsed == 3
    assert not builder.check_staleness().is_stale
