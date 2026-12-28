"""Tests for Stage 1: multi-worktree shared incremental analysis cache."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from codekeel.cli import main as cli_main
from codekeel.index.builder import IndexBuilder
from codekeel.index.shared_cache import (
    CACHE_ENV_VAR,
    SharedFactCache,
    find_git_common_dir,
    make_fact_cache_key,
    resolve_shared_cache_location,
)
from codekeel.service import CodeKeelQueryService


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _init_git_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    main_repo = tmp_path / "main_repo"
    main_repo.mkdir()
    _git(main_repo, "init", "-b", "main")
    _git(main_repo, "config", "user.email", "test@example.com")
    _git(main_repo, "config", "user.name", "Test User")

    _write(
        main_repo,
        "codekeel.yaml",
        """schema: codekeel.v2
thesis: Shared cache test repo
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core:
    layer: 0
    role: 领域
    paths: [src/core]
    claim: Core domain
  app:
    layer: 1
    role: 用例
    paths: [src/app]
    claim: App usecase
""",
    )
    _write(main_repo, "src/core/__init__.py", "")
    _write(main_repo, "src/core/calc.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    _write(
        main_repo,
        "src/app/__init__.py",
        "",
    )
    _write(
        main_repo,
        "src/app/runner.py",
        "from src.core.calc import add\n\ndef run() -> int:\n    return add(1, 2)\n",
    )
    _git(main_repo, "add", ".")
    _git(main_repo, "commit", "-m", "initial commit")

    wt2 = tmp_path / "wt2"
    _git(main_repo, "worktree", "add", "-b", "feature-wt2", str(wt2))
    return main_repo, wt2


def test_git_common_dir_matches_git_rev_parse_across_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(CACHE_ENV_VAR, raising=False)
    main_repo, wt2 = _init_git_repo_with_worktree(tmp_path)

    expected_common = Path(_git(wt2, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    assert find_git_common_dir(main_repo) == expected_common
    assert find_git_common_dir(wt2) == expected_common
    assert find_git_common_dir(wt2 / "src" / "app") == expected_common

    loc_main = resolve_shared_cache_location(main_repo)
    loc_wt2 = resolve_shared_cache_location(wt2)
    assert loc_main.mode == "git_common_dir"
    assert loc_wt2.mode == "git_common_dir"
    assert loc_main.cache_dir == expected_common / "codekeel-cache"
    assert loc_wt2.cache_dir == loc_main.cache_dir

    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    assert find_git_common_dir(non_git) is None
    loc_plain = resolve_shared_cache_location(non_git)
    assert loc_plain.mode == "local_fallback"
    assert loc_plain.cache_dir == non_git.resolve() / ".codekeel" / "cache" / "shared"


def test_cross_worktree_snapshot_and_per_file_fact_cache_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(CACHE_ENV_VAR, raising=False)
    main_repo, wt2 = _init_git_repo_with_worktree(tmp_path)

    # Cold build in main_repo: parses all 4 files and populates git-common-dir shared cache.
    res1 = IndexBuilder(main_repo).build()
    assert res1.files_total == 4
    assert res1.files_parsed == 4
    assert res1.cache_stats is not None
    assert res1.cache_stats.mode == "git_common_dir"
    assert res1.cache_stats.misses == 4
    assert res1.cache_stats.shared_hits == 0
    assert res1.cache_stats.snapshot_hit is False

    # Warm build in wt2 (identical tree): hits whole snapshot directly with 0 parses!
    res2 = IndexBuilder(wt2).build()
    assert res2.files_total == 4
    assert res2.files_parsed == 0
    assert res2.files_cached == 4
    assert res2.cache_stats is not None
    assert res2.cache_stats.snapshot_hit is True
    assert res2.cache_stats.shared_hits == 4
    assert res2.cache_stats.misses == 0

    # New third worktree with 1 modified file: hits shared per-file fact cache for 3/4 files!
    wt3 = tmp_path / "wt3"
    _git(main_repo, "worktree", "add", "-b", "feature-wt3", str(wt3))
    _write(
        wt3,
        "src/app/runner.py",
        "from src.core.calc import add\n\ndef run() -> int:\n    return add(10, 20)\n",
    )
    res3 = IndexBuilder(wt3).build()
    assert res3.files_total == 4
    assert res3.files_parsed == 1
    assert res3.files_cached == 3
    assert res3.cache_stats is not None
    assert res3.cache_stats.snapshot_hit is False
    assert res3.cache_stats.shared_hits == 3
    assert res3.cache_stats.local_hits == 0
    assert res3.cache_stats.misses == 1


def test_dirty_file_isolation_ignores_identical_mtime_across_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(CACHE_ENV_VAR, raising=False)
    main_repo, wt2 = _init_git_repo_with_worktree(tmp_path)

    # Warm shared cache from clean main_repo (0 check errors).
    res_clean, code_clean = CodeKeelQueryService(main_repo).check()
    assert code_clean == 0

    # Introduce a K5 layer violation in wt2/src/core/calc.py (L0 importing L1),
    # and deliberately force wt2's mtime to match main_repo's exact mtime!
    main_calc = main_repo / "src/core/calc.py"
    wt2_calc = _write(
        wt2,
        "src/core/calc.py",
        "from src.app.runner import run\n\ndef add(a: int, b: int) -> int:\n    return run() + a + b\n",
    )
    st = main_calc.stat()
    os.utime(wt2_calc, (st.st_atime, st.st_mtime))

    res_dirty, code_dirty = CodeKeelQueryService(wt2).check()
    assert code_dirty == 1
    assert any(err["rule"] == "K5" for err in res_dirty.data["new_errors"])

    # Clean main_repo must remain completely unaffected by wt2's dirty violation!
    res_clean_after, code_clean_after = CodeKeelQueryService(main_repo).check()
    assert code_clean_after == 0
    assert res_clean_after.data["new_errors"] == []


def test_env_override_zero_repo_writes_and_readonly_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main_repo, wt2 = _init_git_repo_with_worktree(tmp_path)
    ext_cache = tmp_path / "custom_shared_cache"
    monkeypatch.setenv(CACHE_ENV_VAR, str(ext_cache))

    # Running check with CODEKEEL_CACHE_DIR writes ZERO files inside main_repo or wt2.
    res1, code1 = CodeKeelQueryService(main_repo).check(include_cache_stats=True)
    res2, code2 = CodeKeelQueryService(wt2).check(include_cache_stats=True)
    assert code1 == 0
    assert code2 == 0
    assert not (main_repo / ".codekeel").exists()
    assert not (wt2 / ".codekeel").exists()
    assert not (main_repo / ".git" / "codekeel-cache").exists()
    assert res1.data["cache_stats"]["mode"] == "env"
    assert res1.data["cache_stats"]["cache_dir"] == str(ext_cache.resolve())
    assert res2.data["cache_stats"]["snapshot_hit"] is True

    # Simulate an unwritable cache path (a regular file where a directory is expected) -> graceful fallback!
    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("blocker", encoding="utf-8")
    monkeypatch.setenv(CACHE_ENV_VAR, str(blocker_file / "nested"))

    # Use explicit_db_path outside repo so it falls all the way back to memory_fallback without raising!
    with SharedFactCache(main_repo, explicit_db_path=tmp_path / "ext" / "index.db") as fallback_cache:
        fallback_cache.put_facts_batch(
            [
                (
                    make_fact_cache_key(
                        content_sha="abc", rel_path="a.py", lang="python", extractor_version="v1"
                    ),
                    "abc",
                    "a.py",
                    "python",
                    "v1",
                    "{}",
                )
            ]
        )
        assert fallback_cache.mode == "memory_fallback"
        got = fallback_cache.get_facts_batch(
            [
                make_fact_cache_key(
                    content_sha="abc", rel_path="a.py", lang="python", extractor_version="v1"
                )
            ]
        )
        assert len(got) == 1


def test_concurrent_multiprocess_reads_and_writes_are_wal_safe(tmp_path: Path) -> None:
    main_repo, wt2 = _init_git_repo_with_worktree(tmp_path)
    wt3 = tmp_path / "wt3"
    _git(main_repo, "worktree", "add", "-b", "feature-wt3", str(wt3))
    _write(wt3, "src/core/extra.py", "def extra() -> int:\n    return 99\n")

    shared_dir = tmp_path / "concurrent_cache"
    env = {**os.environ, CACHE_ENV_VAR: str(shared_dir)}

    def _run_worker(target_repo: Path) -> tuple[int, str, str]:
        proc = subprocess.run(
            [sys.executable, "-m", "codekeel.cli", "check", "--repo", str(target_repo), "--json"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    targets = [main_repo, wt2, wt3, main_repo, wt2, wt3]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_run_worker, targets))

    for rc, out, err in results:
        assert rc == 0, f"stderr={err}\nstdout={out}"
        parsed = json.loads(out)
        assert parsed["status"] == "ok"


def test_cli_cache_status_clean_and_no_cache_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    main_repo, wt2 = _init_git_repo_with_worktree(tmp_path)
    shared_dir = tmp_path / "cli_cache"
    monkeypatch.setenv(CACHE_ENV_VAR, str(shared_dir))

    # 1. Cold check + JSON output
    assert cli_main(["check", "--repo", str(main_repo), "--json"]) == 0
    cached_check_json = capsys.readouterr().out

    # 2. Warm check on wt2 + JSON output
    assert cli_main(["check", "--repo", str(wt2), "--json"]) == 0
    warm_check_json = capsys.readouterr().out

    # 3. --no-cache check on wt2 -> must be 100% identical to cached output!
    assert cli_main(["check", "--repo", str(wt2), "--no-cache", "--json"]) == 0
    nocache_check_json = capsys.readouterr().out
    assert cached_check_json == warm_check_json == nocache_check_json

    # 4. Advise parity: cached vs --no-cache
    assert cli_main(["advise", "--repo", str(wt2), "--json"]) == 0
    cached_advise_json = capsys.readouterr().out
    assert cli_main(["advise", "--repo", str(wt2), "--no-cache", "--json"]) == 0
    nocache_advise_json = capsys.readouterr().out
    assert cached_advise_json == nocache_advise_json

    # 5. cache status reports populated entries and last_run stats
    assert cli_main(["cache", "status", "--repo", str(wt2), "--json"]) == 0
    status_data = json.loads(capsys.readouterr().out)
    assert status_data["mode"] == "env"
    assert status_data["fact_entries"] >= 4
    assert status_data["snapshot_entries"] >= 1
    assert isinstance(status_data["last_run"], dict)

    # 6. --cache-stats includes cache_stats in JSON when explicitly requested
    assert cli_main(["check", "--repo", str(wt2), "--cache-stats", "--json"]) == 0
    with_stats = json.loads(capsys.readouterr().out)
    assert "cache_stats" in with_stats
    assert with_stats["cache_stats"]["hits"] == 4

    # 7. cache clean removes entries and snapshots
    assert cli_main(["cache", "clean", "--repo", str(wt2), "--json"]) == 0
    clean_data = json.loads(capsys.readouterr().out)
    assert clean_data["ok"] is True
    assert clean_data["removed_fact_entries"] >= 4
    assert clean_data["removed_snapshot_entries"] >= 1

    assert cli_main(["cache", "status", "--repo", str(wt2), "--json"]) == 0
    after_clean = json.loads(capsys.readouterr().out)
    assert after_clean["fact_entries"] == 0
    assert after_clean["snapshot_entries"] == 0
