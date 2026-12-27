"""与某个 git 版本比较：`--since` 的备注核对与 `--compare-split` 的拆分前后对比。"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codekeel.config import is_rust_path, is_typescript_path, load_config
from codekeel.extract.rust import HAS_TREE_SITTER_RUST, extract_rust_source
from codekeel.extract.typescript import HAS_TREE_SITTER, extract_typescript_source
from codekeel.index.builder import IndexBuilder
from codekeel.index.depth import (
    SplitComparison,
    compare_split_metrics,
    compute_subsystem_depth,
)
from codekeel.index.schema import open_index_db
from codekeel.view.cards import QueryError


@dataclass(frozen=True)
class StaleNotePrompt:
    node_id: str
    path: str
    line: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "path": self.path,
            "line": self.line,
            "reason": self.reason,
        }


def _extract_py_bodies_and_docs(source: str, rel_path: str) -> dict[str, tuple[str, str, int]]:
    """Return `{node_id: (normalized_body_ast, doc_raw, line_start)}` for Python functions/methods."""
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return {}
    out: dict[str, tuple[str, str, int]] = {}

    def _walk(stmts: list[ast.stmt], scope: str | None) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                qual = f"{scope}.{stmt.name}" if scope else stmt.name
                _walk(stmt.body, qual)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{scope}.{stmt.name}" if scope else stmt.name
                nid = f"{rel_path}::{qual}"
                body = list(stmt.body)
                doc_raw = ""
                if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)
                ):
                    doc_raw = body[0].value.value.strip()
                    body = body[1:]
                body_mod = ast.Module(body=body, type_ignores=[])
                body_dump = ast.dump(body_mod, include_attributes=False)
                out[nid] = (body_dump, doc_raw, stmt.lineno)
                _walk(stmt.body, qual)

    _walk(tree.body, None)
    return out


def _extract_ts_bodies_and_docs(source: str, rel_path: str) -> dict[str, tuple[str, str, int]]:
    """Return `{node_id: (normalized_body_text, doc_raw, line_start)}` for TS functions/methods."""
    if not HAS_TREE_SITTER:
        return {}
    return _bodies_by_lines(source, rel_path, extract_typescript_source(source, rel_path, sha="since"))


def _extract_rust_bodies_and_docs(source: str, rel_path: str) -> dict[str, tuple[str, str, int]]:
    """Return `{node_id: (normalized_body_text, doc_raw, line_start)}` for Rust functions/methods."""
    if not HAS_TREE_SITTER_RUST:
        return {}
    return _bodies_by_lines(source, rel_path, extract_rust_source(source, rel_path, sha="since"))


def _bodies_by_lines(source: str, rel_path: str, facts: Any) -> dict[str, tuple[str, str, int]]:
    """按符号的行范围切出函数文本（TS 与 Rust 共用）。"""
    lines = source.splitlines()
    out: dict[str, tuple[str, str, int]] = {}
    for sym in facts.symbols:
        if sym.kind not in ("function", "method"):
            continue
        nid = f"{rel_path}::{sym.qualname}"
        snippet = "\n".join(lines[max(0, sym.line_start - 1) : sym.line_end])
        # Strip comments & collapse whitespace for body comparison
        no_comments = re.sub(r"/\*.*?\*/", "", snippet, flags=re.DOTALL)
        no_comments = re.sub(r"//.*", "", no_comments)
        norm_body = " ".join(no_comments.split())
        doc_raw = (sym.doc_raw or "").strip()
        out[nid] = (norm_body, doc_raw, sym.line_start)
    return out


def compute_since_stale_notes(repo_root: Path, since_rev: str) -> list[StaleNotePrompt]:
    """Compare working tree files against `since_rev` and flag body-changed-note-unchanged functions."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--name-only", since_rev],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise QueryError(f"git diff --name-only {since_rev} 失败：{proc.stderr.strip()}")

    changed_files = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    prompts: list[StaleNotePrompt] = []

    for rel in sorted(changed_files):
        is_py = rel.endswith(".py")
        is_ts = is_typescript_path(rel)
        if not (is_py or is_ts or is_rust_path(rel)):
            continue
        cur_path = repo_root / rel
        if not cur_path.is_file():
            continue
        show_proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{since_rev}:{rel}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if show_proc.returncode != 0:
            # Newly added file since `since_rev`
            continue
        old_src = show_proc.stdout
        try:
            cur_src = cur_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        if is_py:
            old_map = _extract_py_bodies_and_docs(old_src, rel)
            cur_map = _extract_py_bodies_and_docs(cur_src, rel)
        else:
            extract = _extract_ts_bodies_and_docs if is_ts else _extract_rust_bodies_and_docs
            old_map = extract(old_src, rel)
            cur_map = extract(cur_src, rel)

        for nid in sorted(old_map.keys() & cur_map.keys()):
            old_body, old_doc, _ = old_map[nid]
            cur_body, cur_doc, cur_line = cur_map[nid]
            if old_body != cur_body and old_doc and old_doc == cur_doc:
                prompts.append(
                    StaleNotePrompt(
                        node_id=nid,
                        path=rel,
                        line=cur_line,
                        reason=f"自 {since_rev} 以来函数体已变更但备注未更新，请核对备注是否仍然准确",
                    )
                )

    return prompts


def compute_split_comparison(
    repo_root: Path,
    compare_rev: str,
    subsystem: str | None,
    after_conn: Any,
    after_subsystems: list[str],
) -> SplitComparison:
    """Checkout `compare_rev` into a temp directory via `git archive`, index it, and compare depth facts."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="codekeel_split_cmp_"))
    try:
        before_repo = tmp_dir / "before"
        before_repo.mkdir(parents=True, exist_ok=True)
        arch = subprocess.run(
            ["git", "-C", str(repo_root), "archive", compare_rev],
            capture_output=True,
            check=False,
        )
        if arch.returncode != 0:
            raise QueryError(
                f"git archive {compare_rev} 失败：{arch.stderr.decode('utf-8', errors='replace').strip()}"
            )
        untar = subprocess.run(
            ["tar", "-x", "-C", str(before_repo)],
            input=arch.stdout,
            capture_output=True,
            check=False,
        )
        if untar.returncode != 0:
            raise QueryError(
                f"解包 {compare_rev} 快照失败：{untar.stderr.decode('utf-8', errors='replace').strip()}"
            )

        before_db = tmp_dir / "before.db"
        IndexBuilder(before_repo, db_path=before_db).build(force=True)
        before_cfg = load_config(before_repo)
        before_conn = open_index_db(before_db, create=False)
        try:
            target_before_subs = (
                [subsystem] if subsystem and subsystem in before_cfg.subsystems else sorted(before_cfg.subsystems)
            )
            before_facts = [
                compute_subsystem_depth(before_conn, before_repo, sid)
                for sid in target_before_subs
            ]
        finally:
            before_conn.close()

        target_after_subs = (
            [subsystem] if subsystem and subsystem in after_subsystems else sorted(after_subsystems)
        )
        after_facts = [
            compute_subsystem_depth(after_conn, repo_root, sid)
            for sid in target_after_subs
        ]
        scope_label = subsystem or "repo"
        return compare_split_metrics(scope_label, before_facts, after_facts)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
