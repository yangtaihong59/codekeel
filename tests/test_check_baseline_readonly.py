"""基线只在明确要求写入时才改动；平时的检查只读，只提示哪些条目可以移除。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codekeel.check.runner import run_check

LAYERED = """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core.mod: {layer: 0, role: 领域, paths: [src/core]}
  app.mod: {layer: 1, role: 用例, paths: [src/app]}
"""
NO_LAYERS = LAYERED.replace("{layer: 0, role: 领域", "{layer: null, role: 领域").replace(
    "{layer: 1, role: 用例", "{layer: null, role: 用例"
)
CLEAN = "def run():\n    return 0\n"
USES_P = "from core.a import _p\n"
USES_Q = "from core.a import _q\n"


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """基线里有一条 K8：src/app/u.py 导入 core 的 `_p`。"""
    _write(tmp_path, "codekeel.yaml", LAYERED)
    _write(tmp_path, "src/core/a.py", "def _p():\n    return 1\n\ndef _q():\n    return 2\n")
    _write(tmp_path, "src/app/u.py", USES_P)
    _, code = run_check(tmp_path, write_baseline_flag=True)
    assert code == 0
    return tmp_path


def _baseline(repo: Path) -> Path:
    return repo / ".codekeel" / "baseline.json"


def _entries(repo: Path) -> set[tuple[str, str]]:
    raw = json.loads(_baseline(repo).read_text(encoding="utf-8"))
    return {(e["rule"], e["dst"].split("::")[-1]) for e in raw["entries"]}


@pytest.mark.parametrize("flags", [{}, {"update_lock_flag": True}], ids=["plain", "update_lock"])
def test_check_without_write_baseline_never_touches_the_file(repo: Path, flags: dict[str, bool]) -> None:
    before = _baseline(repo).read_bytes()
    _write(repo, "src/app/u.py", CLEAN)

    res, code = run_check(repo, **flags)
    assert code == 0
    assert _baseline(repo).read_bytes() == before
    assert res.data["summary"]["baseline_fixed"] == 1
    assert "基线中有 1 条已修复，可运行 --write-baseline 移除" in res.text


def test_problem_that_disappears_for_a_moment_stays_baselined(repo: Path) -> None:
    _write(repo, "src/app/u.py", CLEAN)
    run_check(repo)
    _write(repo, "src/app/u.py", USES_P)

    res, code = run_check(repo)
    assert code == 0
    assert len(res.data["baselined_errors"]) == 1
    assert res.data["summary"]["baseline_fixed"] == 0
    assert "已修复" not in res.text


def test_write_baseline_removes_fixed_entries_and_their_return_fails(repo: Path) -> None:
    _write(repo, "src/app/u.py", CLEAN)
    res, _ = run_check(repo, write_baseline_flag=True)
    assert _entries(repo) == set()
    assert res.data["summary"]["baseline_pruned"] == 1
    assert res.data["summary"]["baseline_fixed"] == 0
    assert "移除已修复 1 条" in res.text

    _write(repo, "src/app/u.py", USES_P)
    _, code = run_check(repo)
    assert code == 1


def test_prompt_warns_that_writing_would_also_accept_new_errors(repo: Path) -> None:
    _write(repo, "src/app/u.py", USES_Q)
    res, code = run_check(repo)
    assert code == 1
    assert "基线中有 1 条已修复，可运行 --write-baseline 移除" in res.text
    assert "也会把 1 条新增错误记入基线" in res.text


def test_entries_of_a_rule_that_did_not_run_are_neither_fixed_nor_removed(tmp_path: Path) -> None:
    _write(tmp_path, "codekeel.yaml", LAYERED)
    _write(tmp_path, "src/core/a.py", "from app.u import _run\n")
    _write(tmp_path, "src/app/u.py", "def _run():\n    return 0\n")
    run_check(tmp_path, write_baseline_flag=True)
    assert {rule for rule, _ in _entries(tmp_path)} == {"K5", "K8"}

    # 层号改成未指定后 K5 没有运行：查不到不等于修好了。
    _write(tmp_path, "codekeel.yaml", NO_LAYERS)
    res, code = run_check(tmp_path)
    assert code == 0
    assert res.data["summary"]["baseline_fixed"] == 0

    res, _ = run_check(tmp_path, write_baseline_flag=True)
    assert res.data["summary"]["baseline_pruned"] == 0
    assert {rule for rule, _ in _entries(tmp_path)} == {"K5", "K8"}

    _write(tmp_path, "codekeel.yaml", LAYERED)
    _, code = run_check(tmp_path)
    assert code == 0
