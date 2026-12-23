"""M5 tests: Baseline ratchet (.codekeel/baseline.json), 1-line-per-symbol lockfile, --since, CLI & MCP."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from codekeel.check.runner import run_check
from codekeel.mcp_server import CodeKeelMCPServer


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _git(repo: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"


def test_baseline_ratchet_line_shift_resilience_and_no_k1_k4_baselining(tmp_path: Path) -> None:
    repo = tmp_path / "bl_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core.mod:
    layer: 0
    role: 领域
    paths: [src/core]
  app.mod:
    layer: 1
    role: 用例
    paths: [src/app]
""",
    )
    _write(repo, "src/core/__init__.py", "")
    _write(repo, "src/core/a.py", "def _priv() -> int:\n    return 1\n\ndef _priv2() -> int:\n    return 2\n")
    _write(repo, "src/app/__init__.py", "")
    _write(repo, "src/app/u.py", "from core.a import _priv\ndef run() -> int:\n    return _priv()\n")

    # 1. Without baseline: fails with exit code 1
    res0, code0 = run_check(repo)
    assert code0 == 1
    assert len(res0.data["new_errors"]) == 1

    # 2. Write baseline -> passes with exit code 0, stores strictly (rule, src, dst) without line numbers
    _, code1 = run_check(repo, write_baseline_flag=True)
    assert code1 == 0
    bl_file = repo / ".codekeel" / "baseline.json"
    assert bl_file.is_file()
    bl_raw = json.loads(bl_file.read_text(encoding="utf-8"))
    assert len(bl_raw["entries"]) == 1
    assert set(bl_raw["entries"][0].keys()) == {"rule", "src", "dst"}

    # 3. Line-shift resilience: insert 20 blank lines before the private import -> STILL baselined!
    _write(
        repo,
        "src/app/u.py",
        "\n" * 20 + "from core.a import _priv\ndef run() -> int:\n    return _priv()\n",
    )
    res2, code2 = run_check(repo)
    assert code2 == 0
    assert len(res2.data["baselined_errors"]) == 1
    assert res2.data["new_errors"] == []

    # 4. New violation fails even with baseline present
    _write(
        repo,
        "src/app/u.py",
        "\n" * 20 + "from core.a import _priv, _priv2\ndef run() -> int:\n    return _priv() + _priv2()\n",
    )
    res3, code3 = run_check(repo)
    assert code3 == 1
    assert len(res3.data["new_errors"]) == 1
    assert "_priv2" in res3.data["new_errors"][0]["dst"]

    # 5. Fix both -> baseline automatically prunes resolved entry (`只降不升`)!
    _write(repo, "src/app/u.py", "def run() -> int:\n    return 0\n")
    res4, code4 = run_check(repo)
    assert code4 == 0
    assert res4.data["summary"]["baseline_pruned"] == 1
    assert json.loads(bl_file.read_text(encoding="utf-8"))["entries"] == []

    # 6. Re-introducing the previously fixed `_priv` import now FAILS!
    _write(repo, "src/app/u.py", "from core.a import _priv\ndef run() -> int:\n    return _priv()\n")
    _, code5 = run_check(repo)
    assert code5 == 1

    # 7. K1..K4 structural errors can NEVER be baselined even with --write-baseline
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core.mod:
    layer: 0
    role: 领域
    paths: [src/core]
  app.mod:
    layer: 1
    role: 用例
    paths: [src/app]
  ghost.mod:
    layer: 1
    role: 用例
    paths: [src/ghost_missing]
""",
    )
    res6, code6 = run_check(repo, write_baseline_flag=True)
    assert code6 == 1
    assert any(e["rule"] == "K2" for e in res6.data["new_errors"])


def test_public_lockfile_one_symbol_per_line_and_signature_diff(tmp_path: Path) -> None:
    repo = tmp_path / "lock_repo"
    _write(
        repo,
        "src/api.py",
        "def alpha(x: int) -> int:\n    return x\n\ndef beta(y: str) -> str:\n    return y\n",
    )

    res1, code1 = run_check(repo, update_lock_flag=True)
    assert code1 == 0
    lock_file = repo / ".codekeel" / "lock.json"
    assert lock_file.is_file()
    raw_lines = lock_file.read_text(encoding="utf-8").splitlines()
    # Valid JSON sorted by ID with strictly 1 public symbol per line (`[` + N entries + `]`)
    parsed = json.loads("\n".join(raw_lines))
    assert len(parsed) == 2
    assert len(raw_lines) == 2 + 2
    assert [e["id"] for e in parsed] == ["src/api.py::alpha", "src/api.py::beta"]
    assert res1.data["lock_diff"]["changed"] == []

    # Mutate `alpha` signature, remove `beta`, add `gamma`
    _write(
        repo,
        "src/api.py",
        "def alpha(x: int, z: bool = False) -> int:\n    return x\n\ndef gamma() -> None:\n    pass\n",
    )
    res2, code2 = run_check(repo)
    assert code2 == 0
    diff = res2.data["lock_diff"]
    assert [c["new"]["id"] for c in diff["changed"]] == ["src/api.py::alpha"]
    assert [r["id"] for r in diff["removed"]] == ["src/api.py::beta"]
    assert [a["id"] for a in diff["added"]] == ["src/api.py::gamma"]


def test_check_since_detects_body_changed_note_unchanged_and_cli_mcp_parity(tmp_path: Path) -> None:
    repo = tmp_path / "since_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "audit@example.com")
    _git(repo, "config", "user.name", "Audit")

    _write(
        repo,
        "src/calc.py",
        '''\
def stale_fn(x: int) -> int:
    """Return doubled value."""
    return x * 2


def updated_fn(x: int) -> int:
    """Return doubled value."""
    return x * 2


def untouched_fn(x: int) -> int:
    """Return x plus one."""
    return x + 1
''',
    )
    _write(
        repo,
        "web/client.ts",
        """\
/**
 * Multiply input by two.
 */
export function tsStale(x: number): number {
  return x * 2;
}
""",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    # Modify bodies: stale_fn & tsStale keep identical notes; updated_fn updates its note; untouched_fn adds only comment
    _write(
        repo,
        "src/calc.py",
        '''\
def stale_fn(x: int) -> int:
    """Return doubled value."""
    return x * 3


def updated_fn(x: int) -> int:
    """Return tripled value."""
    return x * 3


def untouched_fn(x: int) -> int:
    """Return x plus one."""
    # harmless comment only
    return x + 1
''',
    )
    _write(
        repo,
        "web/client.ts",
        """\
/**
 * Multiply input by two.
 */
export function tsStale(x: number): number {
  return x * 10;
}
""",
    )

    res, code = run_check(repo, since="HEAD")
    assert code == 0
    stale_ids = [s["node_id"] for s in res.data["stale_notes"]]
    assert "src/calc.py::stale_fn" in stale_ids
    assert "web/client.ts::tsStale" in stale_ids
    assert "src/calc.py::updated_fn" not in stale_ids
    assert "src/calc.py::untouched_fn" not in stale_ids

    # CLI exit code & JSON parity
    src_root = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-m", "codekeel.cli", "check", "--since", "HEAD", "--json", "--repo", str(repo)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_data = json.loads(proc.stdout)
    assert [s["node_id"] for s in cli_data["stale_notes"]] == stale_ids

    # MCP `codekeel_check` parity
    mcp = CodeKeelMCPServer(repo_root=repo)
    resp = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "codekeel_check", "arguments": {"since": "HEAD"}},
        }
    )
    assert resp is not None
    assert resp["result"]["isError"] is False
    assert [s["node_id"] for s in resp["result"]["structuredContent"]["stale_notes"]] == stale_ids
