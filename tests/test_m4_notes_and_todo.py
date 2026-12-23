"""M4 tests: 4-tag Python/TSDoc notes, staleness diagnostics, and `notes --todo`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from codekeel.extract.notes import diagnose_callable_notes, parse_docstring, parse_tsdoc
from codekeel.index.builder import IndexBuilder
from codekeel.index.schema import open_index_db
from codekeel.mcp_server import CodeKeelMCPServer
from codekeel.service import CodeKeelQueryService


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_python_and_tsdoc_four_tags_preserve_other_tags() -> None:
    py_doc = '''\
Commit a batch into the primary state database.

Args:
    batch_id: Unique batch identifier.
    ghost_param: Removed parameter that triggers args_mismatch.

Returns:
    Number of committed rows.

Why:
    Batch writes must stay atomic across runs.

Invariant:
    Never writes without a validated schema version.

Effects:
    write primary-state-db
    http POST /api/audit/events
    bogus_action something

Dispatches:
    plugin_registry -> emit_audit
'''
    parsed_py = parse_docstring("pkg/store.py::commit_batch", py_doc, doc_start_line=10)
    assert parsed_py.summary == "Commit a batch into the primary state database."
    assert parsed_py.summary_source == "docstring"
    assert parsed_py.documented_params == ("batch_id", "ghost_param")
    tags = {n.tag: n.text for n in parsed_py.notes if n.tag in ("Why", "Invariant")}
    assert "atomic" in tags["Why"]
    assert "validated schema version" in tags["Invariant"]
    assert [(e.action, e.target) for e in parsed_py.effects] == [
        ("write", "primary-state-db"),
        ("http", "POST /api/audit/events"),
    ]
    assert len(parsed_py.invalid_effects) == 1
    assert parsed_py.invalid_effects[0][1] == "bogus_action something"
    assert len(parsed_py.dispatches) == 1
    assert parsed_py.dispatches[0].targets == ("emit_audit",)

    py_diags = diagnose_callable_notes(
        "pkg/store.py::commit_batch",
        parsed_py,
        actual_params=["batch_id"],
        detected_effect_actions=["write"],
        line_start=9,
    )
    diag_kinds = [d.kind for d in py_diags]
    assert "args_mismatch" in diag_kinds
    assert "invalid_effect" in diag_kinds
    assert "unverified_effects" in diag_kinds  # http was declared but not statically detected
    assert "missing_effects" not in diag_kinds

    ts_doc = """\
/**
 * Fetch a run snapshot from the API server.
 *
 * @param {string} runId - Run identifier
 * @param oldFlag - Stale param name
 * @returns Promise of run view
 * @deprecated Use v2 endpoint after migration
 * @why Normalizes transport errors before updating UI store.
 * @invariant Never mutates the active selection on HTTP 500.
 * @effects http GET /api/runs/{}
 * @dispatches router -> renderRun
 */
"""
    parsed_ts = parse_tsdoc("web/client.ts::fetchRun", ts_doc, doc_start_line=20)
    assert parsed_ts.summary == "Fetch a run snapshot from the API server."
    assert parsed_ts.summary_source == "docstring"
    assert parsed_ts.documented_params == ("runId", "oldFlag")
    ts_tags = {n.tag: n.text for n in parsed_ts.notes}
    assert "Normalizes transport errors" in ts_tags["Why"]
    assert "Never mutates" in ts_tags["Invariant"]
    assert [(e.action, e.target) for e in parsed_ts.effects] == [("http", "GET /api/runs/{}")]
    assert parsed_ts.dispatches[0].targets == ("renderRun",)

    ts_diags = diagnose_callable_notes(
        "web/client.ts::fetchRun",
        parsed_ts,
        actual_params=["runId"],
        detected_effect_actions=[],
        line_start=32,
    )
    assert any(d.kind == "args_mismatch" and "oldFlag" in d.message for d in ts_diags)
    assert any(d.kind == "unverified_effects" for d in ts_diags)


def test_python_and_ts_staleness_diagnostics_and_notes_todo_ranking(tmp_path: Path) -> None:
    repo = tmp_path / "notes_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
thesis: Core writes go through storage.
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
  2: {name: ui, forbid: []}
objects:
  main-db:
    kind: store
    owner: core.storage
    aliases: [main.sqlite3]
subsystems:
  core.storage:
    layer: 0
    role: 存储
    paths: [src/core/storage]
    claim: Storage subsystem.
  app.worker:
    layer: 1
    role: 用例
    paths: [src/app/worker]
    claim: Worker subsystem.
  app.api:
    layer: 1
    role: 接口
    paths: [src/app/api]
    claim: API subsystem.
  ui.web:
    layer: 2
    role: 接口
    paths: [web/src]
    claim: Frontend UI.
""",
    )
    _write(repo, "src/core/__init__.py", "")
    _write(repo, "src/core/storage/__init__.py", "")
    _write(
        repo,
        "src/core/storage/repo.py",
        '''\
import subprocess
from pathlib import Path


def save_record(rec_id: str, payload: str) -> None:
    Path("out.txt").write_text(payload, encoding="utf-8")


def run_job(cmd: list[str]) -> None:
    """Run external process.

    Args:
        cmd: Command tokens.
        stale_arg: No longer exists.

    Effects:
        write unregistered-store
    """
    subprocess.run(cmd, check=False)


def load_record(rec_id: str) -> str:
    msg = "Failed to create or update cache entry"
    return f"{rec_id}:{msg}"


def documented_helper(x: int) -> int:
    """Already has a summary."""
    return x + 1


def _private_undoc() -> int:
    return 0


def internal_only_undoc() -> int:
    return 1


def caller_within_same_subsystem() -> int:
    return internal_only_undoc()
''',
    )
    _write(repo, "src/app/__init__.py", "")
    _write(repo, "src/app/worker/__init__.py", "")
    _write(
        repo,
        "src/app/worker/tasks.py",
        """\
from core.storage.repo import documented_helper, load_record, save_record


def execute_task() -> str:
    save_record("1", "a")
    documented_helper(1)
    return load_record("1")
""",
    )
    _write(repo, "src/app/api/__init__.py", "")
    _write(
        repo,
        "src/app/api/routes.py",
        """\
from core.storage.repo import save_record


def handle_save() -> None:
    save_record("2", "b")
    save_record("3", "c")
""",
    )
    # TypeScript file with missing @effects on POST fetch + undocumented cross-file symbol
    _write(
        repo,
        "web/src/client.ts",
        """\
export async function submitBatch(batchId: string): Promise<void> {
  await fetch("/api/batches", { method: "POST", body: batchId });
}
""",
    )

    builder = IndexBuilder(repo)
    res = builder.build()
    assert res.parse_errors == 0

    conn = open_index_db(builder.db_path, create=False)
    try:
        diags = conn.execute(
            "SELECT node_id, tag, text FROM notes WHERE tag LIKE 'diag:%'"
        ).fetchall()
        diag_pairs = {(r["node_id"], r["tag"]) for r in diags}
        assert ("src/core/storage/repo.py::save_record", "diag:missing_effects") in diag_pairs
        assert ("src/core/storage/repo.py::load_record", "diag:missing_effects") not in diag_pairs
        assert ("src/core/storage/repo.py::run_job", "diag:args_mismatch") in diag_pairs
        assert ("src/core/storage/repo.py::run_job", "diag:unknown_effect_object") in diag_pairs
        assert ("web/src/client.ts::submitBatch", "diag:missing_effects") in diag_pairs
    finally:
        conn.close()

    # Check notes --todo ranking via Service, CLI, and MCP
    svc = CodeKeelQueryService(repo)
    todo_res = svc.notes_todo()
    items = todo_res.data["items"]
    ids = [it["id"] for it in items]

    # save_record has 2 external subsystems (app.worker + app.api), load_record has 1 (app.worker)
    assert ids == [
        "src/core/storage/repo.py::save_record",
        "src/core/storage/repo.py::load_record",
    ]
    assert items[0]["external_subsystem_count"] == 2
    assert items[0]["external_call_sites"] > items[1]["external_call_sites"]
    assert items[1]["external_subsystem_count"] == 1
    assert items[1]["external_call_sites"] >= 1
    # Must NOT include already-documented, private, or same-subsystem-only symbols
    assert "src/core/storage/repo.py::documented_helper" not in ids
    assert "src/core/storage/repo.py::_private_undoc" not in ids
    assert "src/core/storage/repo.py::internal_only_undoc" not in ids
    # Diagnostics are surfaced
    assert len(todo_res.data["diagnostics"]) >= 4
    # Text explicitly reminds that summaries are not auto-generated
    assert "待补备注清单" in todo_res.text
    assert "save_record" in todo_res.text

    # Subsystem filter works
    filtered = svc.notes_todo(subsystem="app.worker")
    assert filtered.data["items"] == []

    # CLI --json parity
    src_root = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-m", "codekeel.cli", "notes", "--todo", "--json", "--repo", str(repo)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_data = json.loads(proc.stdout)
    assert cli_data == todo_res.data

    # MCP codekeel_notes_todo parity
    mcp = CodeKeelMCPServer(repo_root=repo)
    resp = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "codekeel_notes_todo", "arguments": {"limit": 10}},
        }
    )
    assert resp is not None
    assert resp["result"]["isError"] is False
    assert resp["result"]["structuredContent"]["items"] == todo_res.data["items"]
