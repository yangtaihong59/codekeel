"""Tests for Stage 2: native baseline diff & 4-way attribution (new/window_shift/inherited/resolved)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import codekeel.check.git_log as git_log_mod
from codekeel.cli import main as cli_main
from codekeel.index.shared_cache import CACHE_ENV_VAR
from codekeel.service import CodeKeelQueryService

YAML_BASE = """schema: codekeel.v2
thesis: Native baseline diff test repo
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
  2: {name: delivery, forbid: []}
subsystems:
  core:
    layer: 0
    role: 领域
    paths: [src/core]
    claim: Core domain
  app.chat:
    layer: 1
    role: 用例
    paths: [src/app/chat]
    claim: Chat usecase
  app.other:
    layer: 1
    role: 用例
    paths: [src/app/other]
    claim: Unrelated feature
  delivery.http:
    layer: 2
    role: 接口
    paths: [src/delivery/http]
    claim: HTTP wire
"""


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    _write(repo, "codekeel.yaml", YAML_BASE)
    _write(repo, "src/core/model.py", "def core_fn() -> int:\n    return 1\n")
    _write(repo, "src/app/chat/stream.py", "def stream_fn() -> int:\n    return 1\n")
    _write(repo, "src/app/other/feature.py", "def feat() -> int:\n    return 1\n")
    _write(repo, "src/delivery/http/wire.py", "def wire_fn() -> int:\n    return 1\n")
    _commit(repo, "init")
    return repo


def test_four_way_check_attribution_and_fail_on_new_without_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    repo = _init_repo(tmp_path)

    # Introduce 2 K5 layer violations on base `dev`:
    # 1) src/core/bad_inherited.py -> imports delivery.http (remains in head -> inherited)
    # 2) src/core/bad_resolved.py  -> imports app.other (fixed in head -> resolved)
    _write(
        repo,
        "src/core/bad_inherited.py",
        "from src.delivery.http.wire import wire_fn\ndef leak1() -> int:\n    return wire_fn()\n",
    )
    _write(
        repo,
        "src/core/bad_resolved.py",
        "from src.app.other.feature import feat\ndef leak2() -> int:\n    return feat()\n",
    )
    base_sha = _commit(repo, "base with 2 inherited/resolvable violations")

    # Branch off base: resolve bad_resolved.py, keep bad_inherited.py, add clean change.
    _git(repo, "checkout", "-b", "feat/clean")
    _write(repo, "src/core/bad_resolved.py", "def leak2() -> int:\n    return 2\n")
    _write(repo, "src/app/other/feature.py", "def feat() -> int:\n    return 42\n")
    _commit(repo, "fix bad_resolved and update feature")

    wt_before = _git(repo, "worktree", "list")
    svc = CodeKeelQueryService(repo)
    res_ok, rc_ok = svc.diff(base=base_sha, fail_on="new")
    wt_after = _git(repo, "worktree", "list")

    assert wt_before == wt_after, "Native diff must never create a Git worktree"
    assert rc_ok == 0
    assert res_ok.data["summary"]["check"]["new"] == 0
    assert res_ok.data["summary"]["check"]["inherited"] == 1
    assert res_ok.data["summary"]["check"]["resolved"] == 1
    assert res_ok.data["check"]["inherited"][0]["src"] == "src/core/bad_inherited.py"
    assert res_ok.data["check"]["resolved"][0]["src"] == "src/core/bad_resolved.py"

    # Now add a dirty uncommitted K5 violation in working tree -> classified as `new`, exit code 1!
    _write(
        repo,
        "src/core/model.py",
        "from src.app.other.feature import feat\ndef core_fn() -> int:\n    return feat()\n",
    )
    res_fail, rc_fail = svc.diff(base=base_sha, fail_on="new")
    assert rc_fail == 1
    assert res_fail.data["summary"]["check"]["new"] == 1
    assert res_fail.data["check"]["new"][0]["src"] == "src/core/model.py"
    assert res_fail.data["check"]["new"][0]["category"] == "new"


def test_rolling_window_a3_shift_attributed_to_window_shift_not_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    # Shrink rolling window from 500 to 12 commits to deterministically test tail drop-off!
    orig_read = git_log_mod.read_change_history

    def _small_window(repo_root: Path, files: set[str], commits: int = 12, *, rev: str = "HEAD"):
        return orig_read(repo_root, files, commits=12, rev=rev)

    monkeypatch.setattr("codekeel.check.advice.read_change_history", _small_window)

    repo = _init_repo(tmp_path)

    # 7 solo edits to chat/stream.py (oldest in window)
    for i in range(7):
        _write(repo, "src/app/chat/stream.py", f"def stream_fn() -> int:\n    return {i + 10}\n")
        _commit(repo, f"chat solo {i}")

    # 5 co-changes of chat/stream.py + delivery/http/wire.py
    # Window(12) at dev: 7 solo + 5 co-changes -> chat=12, wire=5, together=5 -> share=5/12=41.7% (<50%, NO A3!)
    for i in range(5):
        _write(repo, "src/app/chat/stream.py", f"def stream_fn() -> int:\n    return {i + 100}\n")
        _write(repo, "src/delivery/http/wire.py", f"def wire_fn() -> int:\n    return {i + 100}\n")
        _commit(repo, f"chat+wire pair {i}")

    dev_sha = _git(repo, "rev-parse", "HEAD")

    # Now make 2 commits touching ONLY unrelated `src/app/other/feature.py`!
    # The 2 oldest solo chat commits drop out of the 12-commit window ->
    # chat changes drop 12 -> 10, together stays 5 -> share = 5/10 = 50.0% -> A3 suddenly triggers!
    _git(repo, "checkout", "-b", "feat/unrelated")
    _write(repo, "src/app/other/feature.py", "def feat() -> int:\n    return 201\n")
    _commit(repo, "unrelated step 1")
    _write(repo, "src/app/other/feature.py", "def feat() -> int:\n    return 202\n")
    parent_sha = _commit(repo, "unrelated step 2")
    _write(repo, "src/app/other/feature.py", "def feat() -> int:\n    return 203\n")
    head_sha = _commit(repo, "unrelated step 3")

    # 1. Diff head vs dev -> chat+wire A3 MUST be classified as `window_shift`, NOT `new`, exit 0!
    svc = CodeKeelQueryService(repo)
    res_vs_dev, rc_vs_dev = svc.diff(base=dev_sha, head=head_sha, fail_on="new")
    assert rc_vs_dev == 0
    assert res_vs_dev.data["summary"]["advice"]["new"] == 0
    assert res_vs_dev.data["summary"]["advice"]["window_shift"] == 1

    shift_item = res_vs_dev.data["advice"]["window_shift"][0]
    assert shift_item["rule"] == "A3"
    assert shift_item["about"] == ["app.chat", "delivery.http"]
    assert shift_item["category"] == "window_shift"
    ev = shift_item["window_evidence"]
    assert ev["kind"] == "rolling_commit_window_shift"
    assert ev["touched_by_change"] is False
    assert ev["commits_entered_count"] == 3
    assert ev["commits_dropped_count"] == 3
    assert len(ev["pair_deltas"]) == 1
    assert ev["pair_deltas"][0]["base"]["threshold_met"] is False
    assert ev["pair_deltas"][0]["head"]["threshold_met"] is True

    # 2. Diff head vs parent -> 0 new advice (already in parent window -> inherited)!
    res_vs_parent, rc_vs_parent = svc.diff(base=parent_sha, head=head_sha, fail_on="new")
    assert rc_vs_parent == 0
    assert res_vs_parent.data["summary"]["advice"]["new"] == 0
    assert res_vs_parent.data["summary"]["advice"]["window_shift"] == 0
    assert res_vs_parent.data["summary"]["advice"]["inherited"] == 1


def test_real_new_a3_from_touched_files_blocks_with_fail_on_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    repo = _init_repo(tmp_path)

    # 3 co-changes at base (+ init commit = 4 total co-changes, below threshold 5 -> no A3)
    for i in range(3):
        _write(repo, "src/app/chat/stream.py", f"def stream_fn() -> int:\n    return {i + 10}\n")
        _write(repo, "src/delivery/http/wire.py", f"def wire_fn() -> int:\n    return {i + 10}\n")
        _commit(repo, f"cochange {i}")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # 5th co-change directly touching BOTH files on feature branch -> real `new` A3!
    _write(repo, "src/app/chat/stream.py", "def stream_fn() -> int:\n    return 999\n")
    _write(repo, "src/delivery/http/wire.py", "def wire_fn() -> int:\n    return 999\n")
    _commit(repo, "cochange 5th pushes over threshold")

    # CLI `codekeel advise --base <base> --fail-on new --json` -> exit 1, categorized as `new`!
    rc_adv = cli_main(["advise", "--repo", str(repo), "--base", base_sha, "--fail-on", "new", "--json"])
    assert rc_adv == 1
    adv_payload = json.loads(capsys.readouterr().out)
    assert adv_payload["summary"]["advice"]["new"] == 1
    assert adv_payload["advice"]["new"][0]["rule"] == "A3"
    assert adv_payload["advice"]["new"][0]["about"] == ["app.chat", "delivery.http"]

    # CLI `codekeel check --base <base> --fail-on new --json` -> check has 0 violations -> exit 0!
    rc_chk = cli_main(["check", "--repo", str(repo), "--base", base_sha, "--fail-on", "new", "--json"])
    assert rc_chk == 0
    chk_payload = json.loads(capsys.readouterr().out)
    assert chk_payload["summary"]["check"]["new"] == 0
