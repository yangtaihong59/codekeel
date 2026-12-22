"""Unified `codekeel check` runner: K1-K8, baseline ratchet, lockfile, --since, depth stats & split comparison."""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from codekeel.check.baseline import (
    BASELINABLE_RULES,
    LockDiff,
    compute_public_lock_entries,
    default_baseline_path,
    default_lock_path,
    diff_lockfile,
    load_baseline,
    ratchet_baseline,
    write_baseline,
    write_lockfile,
)
from codekeel.check.depth import (
    SplitComparison,
    SubsystemDepthFacts,
    compare_split_metrics,
    compute_subsystem_depth,
)
from codekeel.check.rules import CheckIssue, evaluate_rules, validate_yaml_k1
from codekeel.config import ConfigError, is_typescript_path, load_config
from codekeel.extract.typescript import HAS_TREE_SITTER, extract_typescript_source
from codekeel.index.builder import IndexBuilder
from codekeel.index.schema import open_index_db
from codekeel.output import (
    OUTPUT_LIMIT,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
)
from codekeel.view.cards import QueryError, QueryResult, open_fresh_index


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
    facts = extract_typescript_source(source, rel_path, sha="since")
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


def _compute_since_stale_notes(repo_root: Path, since_rev: str) -> list[StaleNotePrompt]:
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
        if not (is_py or is_ts):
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
            old_map = _extract_ts_bodies_and_docs(old_src, rel)
            cur_map = _extract_ts_bodies_and_docs(cur_src, rel)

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


def _compute_split_comparison(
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


def run_check(
    repo_root: str | Path,
    *,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    readonly_index: bool = False,
    since: str | None = None,
    write_baseline_flag: bool = False,
    update_lock_flag: bool = False,
    stats: bool = False,
    compare_split: str | None = None,
    subsystem: str | None = None,
) -> tuple[QueryResult, int]:
    """Run CodeKeel M5 checks and return `(QueryResult, exit_code)` (`0` pass, `1` new error)."""
    root = Path(repo_root).resolve()
    cfg_file = Path(config_path) if config_path is not None else (root / "codekeel.yaml")
    if not cfg_file.is_absolute():
        cfg_file = root / cfg_file

    # 1. K1 direct YAML validation before loading config (so K1 reports structured violations, not crash)
    if cfg_file.is_file():
        k1_issues = validate_yaml_k1(cfg_file)
        if k1_issues:
            return _format_k1_failure(k1_issues), 1

    try:
        ctx_mgr = open_fresh_index(
            root,
            config_path=config_path,
            db_path=db_path,
            readonly_index=readonly_index,
        )
    except ConfigError as exc:
        k1 = CheckIssue(
            rule="K1",
            code="schema_invalid",
            severity="error",
            src=cfg_file.name,
            dst="config",
            message=str(exc),
            path=cfg_file.name,
        )
        return _format_k1_failure([k1]), 1

    with ctx_mgr as ctx:
        all_issues = evaluate_rules(ctx.conn, ctx.config, root)

        # Baseline handling (K5..K8 only, by (rule, src, dst) triple — zero line numbers)
        bl_path = default_baseline_path(root)
        current_baselinable = {
            iss.triple()
            for iss in all_issues
            if iss.severity == "error" and iss.rule in BASELINABLE_RULES
        }

        baseline_written = 0
        baseline_pruned = 0
        if write_baseline_flag:
            baseline_written, baseline_pruned = write_baseline(bl_path, current_baselinable)
            active_baseline = current_baselinable
        elif not readonly_index and bl_path.is_file():
            active_baseline, baseline_pruned = ratchet_baseline(bl_path, current_baselinable)
        else:
            active_baseline = load_baseline(bl_path)

        annotated_issues: list[CheckIssue] = []
        for iss in all_issues:
            is_bl = (
                iss.severity == "error"
                and iss.rule in BASELINABLE_RULES
                and iss.triple() in active_baseline
            )
            annotated_issues.append(replace(iss, baselined=is_bl))

        new_errors = [i for i in annotated_issues if i.severity == "error" and not i.baselined]
        baselined_errors = [i for i in annotated_issues if i.severity == "error" and i.baselined]
        warnings_list = [i for i in annotated_issues if i.severity == "warning"]
        infos_list = [i for i in annotated_issues if i.severity == "info"]

        # `.codekeel/lock.json`
        lock_path = default_lock_path(root)
        lock_entries = compute_public_lock_entries(ctx.conn)
        lock_written = 0
        if update_lock_flag:
            lock_written = write_lockfile(lock_path, lock_entries)
        lock_diff: LockDiff = diff_lockfile(lock_path, lock_entries)

        # `--since <git_rev>` body-changed-note-unchanged + Section 4.4 note diagnostics
        stale_notes: list[StaleNotePrompt] = []
        note_diags: list[dict[str, Any]] = []
        if since:
            stale_notes = _compute_since_stale_notes(root, since)
            for row in ctx.conn.execute(
                "SELECT node_id, tag, text, line FROM notes WHERE tag IN ('diag:args_mismatch', 'diag:missing_effects') ORDER BY node_id, line"
            ).fetchall():
                note_diags.append(
                    {
                        "node_id": str(row["node_id"]),
                        "kind": str(row["tag"]).removeprefix("diag:"),
                        "line": int(row["line"]),
                        "message": str(row["text"]),
                    }
                )

        # Optional `--stats` (Section 8.3) and `--compare-split <rev>` (Section 8.4)
        depth_stats: list[SubsystemDepthFacts] = []
        if stats:
            sub_ids = [subsystem] if subsystem and subsystem in ctx.config.subsystems else sorted(ctx.config.subsystems)
            depth_stats = [compute_subsystem_depth(ctx.conn, root, sid) for sid in sub_ids]

        split_cmp: SplitComparison | None = None
        if compare_split:
            split_cmp = _compute_split_comparison(
                root,
                compare_split,
                subsystem,
                ctx.conn,
                sorted(ctx.config.subsystems),
            )

        exit_code = 1 if new_errors else 0
        return (
            _render_check_output(
                ctx_stale_warning=ctx.stale_warning,
                ctx_stale_count=ctx.stale_count,
                new_errors=new_errors,
                baselined_errors=baselined_errors,
                warnings_list=warnings_list,
                infos_list=infos_list,
                baseline_written=baseline_written,
                baseline_pruned=baseline_pruned,
                lock_written=lock_written,
                lock_diff=lock_diff,
                since=since,
                stale_notes=stale_notes,
                note_diags=note_diags,
                depth_stats=depth_stats,
                split_cmp=split_cmp,
                exit_code=exit_code,
            ),
            exit_code,
        )


def _format_k1_failure(k1_issues: list[CheckIssue]) -> QueryResult:
    err_lines = [f"  [{i.rule} {i.code}] {i.src} -> {i.dst}  {i.message}" for i in k1_issues]
    fitted = fit_to_budget(
        budget=OUTPUT_LIMIT - 2048,
        prefix_lines=[SOURCE_DATA_NOTICE, f"CodeKeel 检查失败：{len(k1_issues)} 个新增错误（K1 配置无效）"],
        sections=[
            TruncatableSection(
                key="errors",
                header=f"新增错误 {len(k1_issues)}",
                items=err_lines,
                follow_up="修复 codekeel.yaml 后重新运行 codekeel check",
                priority=4,
                item_unit="个错误",
            )
        ],
        suffix_lines=["下一步  修复 codekeel.yaml 中的 K1 错误"],
    )
    data = {
        "status": "fail",
        "exit_code": 1,
        "summary": {
            "new_errors": len(k1_issues),
            "baselined_errors": 0,
            "warnings": 0,
            "infos": 0,
        },
        "new_errors": [i.to_dict() for i in k1_issues],
        "baselined_errors": [],
        "warnings": [],
        "infos": [],
        "provenance": SOURCE_DATA_NOTICE,
    }
    return QueryResult(status="fail", level="check", text=fitted.text, data=data, truncated=fitted.truncated)


def _render_check_output(
    *,
    ctx_stale_warning: str | None,
    ctx_stale_count: int,
    new_errors: list[CheckIssue],
    baselined_errors: list[CheckIssue],
    warnings_list: list[CheckIssue],
    infos_list: list[CheckIssue],
    baseline_written: int,
    baseline_pruned: int,
    lock_written: int,
    lock_diff: LockDiff,
    since: str | None,
    stale_notes: list[StaleNotePrompt],
    note_diags: list[dict[str, Any]],
    depth_stats: list[SubsystemDepthFacts],
    split_cmp: SplitComparison | None,
    exit_code: int,
) -> QueryResult:
    status_label = "通过" if exit_code == 0 else "失败"
    prefix_lines: list[str] = []
    if ctx_stale_warning:
        prefix_lines.append(ctx_stale_warning)
    prefix_lines.extend(
        [
            SOURCE_DATA_NOTICE,
            (
                f"CodeKeel 检查{status_label}："
                f"新增错误 {len(new_errors)} | 基线存量 {len(baselined_errors)} | "
                f"警告 {len(warnings_list)} | 提示 {len(infos_list)}"
            ),
        ]
    )
    if baseline_written > 0:
        prefix_lines.append(f"基线    已写入 {baseline_written} 条 K5-K8 存量记录（清理已修复 {baseline_pruned} 条）")
    elif baseline_pruned > 0:
        prefix_lines.append(f"基线    已自动移除 {baseline_pruned} 条已修复的存量问题（只降不升）")
    if lock_written > 0:
        prefix_lines.append(f"接口锁  已更新 .codekeel/lock.json（共 {lock_written} 个公开符号，每符号一行）")

    sections: list[TruncatableSection] = []
    if new_errors:
        sections.append(
            TruncatableSection(
                key="new_errors",
                header=f"新增错误 {len(new_errors)}",
                items=[
                    f"  [{i.rule} {i.code}] {i.src} -> {i.dst}  {i.message}"
                    for i in new_errors
                ],
                follow_up="codekeel check --json",
                priority=5,
                item_unit="个错误",
            )
        )
    if warnings_list:
        sections.append(
            TruncatableSection(
                key="warnings",
                header=f"警告 {len(warnings_list)}",
                items=[
                    f"  [{i.rule} {i.code}] {i.src} -> {i.dst}  {i.message}"
                    for i in warnings_list
                ],
                follow_up="codekeel check --json",
                priority=3,
                max_items=20,
                item_unit="条警告",
            )
        )
    if infos_list:
        sections.append(
            TruncatableSection(
                key="infos",
                header=f"提示 {len(infos_list)}",
                items=[
                    f"  [{i.rule} {i.code}] {i.src} -> {i.dst}  {i.message}"
                    for i in infos_list
                ],
                follow_up="codekeel check --json",
                priority=2,
                max_items=15,
                item_unit="条提示",
            )
        )
    if lock_diff.lock_exists and lock_diff.has_changes:
        lock_items = [
            *(f"  [变更] {old.id}: {old.signature} -> {new.signature}" for old, new in lock_diff.changed),
            *(f"  [移除] {e.id}: {e.signature}" for e in lock_diff.removed),
            *(f"  [新增] {e.id}: {e.signature}" for e in lock_diff.added),
        ]
        sections.append(
            TruncatableSection(
                key="lock_diff",
                header=f"公开接口指纹变更（.codekeel/lock.json） {len(lock_items)}",
                items=lock_items,
                follow_up="确认无误后运行 codekeel check --update-lock",
                priority=3,
                max_items=20,
                item_unit="处变更",
            )
        )
    if since is not None:
        since_items = [
            f"  [备注待核对] {p.node_id} ({p.path}:{p.line})  {p.reason}"
            for p in stale_notes
        ] + [
            f"  [{d['kind']}] {d['node_id']}:{d['line']}  {d['message']}"
            for d in note_diags
        ]
        sections.append(
            TruncatableSection(
                key="since_notes",
                header=f"备注核对（--since {since}） {len(since_items)}",
                items=since_items,
                follow_up="codekeel notes --todo",
                priority=4,
                empty_line="  无函数体已改而备注未更新的符号",
                max_items=25,
                item_unit="条提醒",
            )
        )
    if depth_stats:
        stat_items = [
            (
                f"  {d.subsystem_id}   接口负担: {d.public_symbol_count} 公开符号 / {d.required_param_total} 必填参数"
                f" | 透传率: {d.passthrough_count}/{d.public_function_count} ({d.passthrough_rate * 100:.1f}%)"
                f" | 使用面: {d.external_consumer_count} 个外部子系统"
            )
            for d in depth_stats
        ]
        sections.append(
            TruncatableSection(
                key="depth_stats",
                header=f"模块深度事实（第 8.3 节，仅展示不设阈值） {len(depth_stats)}",
                items=stat_items,
                follow_up="codekeel check --stats --json",
                priority=3,
                item_unit="个子系统",
            )
        )
    if split_cmp is not None:
        cmp_items = [
            f"  接口负担    {split_cmp.before_public_symbols} 符号 / {split_cmp.before_required_params} 必填参 -> {split_cmp.after_public_symbols} 符号 / {split_cmp.after_required_params} 必填参",
            f"  透传率      {split_cmp.before_passthrough_rate * 100:.1f}% -> {split_cmp.after_passthrough_rate * 100:.1f}%",
            f"  跨文件连接  {split_cmp.before_cross_file_edges} -> {split_cmp.after_cross_file_edges}",
            f"  结论        {split_cmp.advice}",
        ]
        sections.append(
            TruncatableSection(
                key="split_comparison",
                header=f"拆分前后对比（{split_cmp.scope}，第 8.4 节）",
                items=cmp_items,
                follow_up="codekeel check --stats",
                priority=4,
                item_unit="项",
            )
        )

    suffix_lines = [
        "下一步  修复新增错误后重新运行 codekeel check" if exit_code else "下一步  所有规则检查通过"
    ]
    fitted = fit_to_budget(
        budget=OUTPUT_LIMIT - 2048,
        prefix_lines=prefix_lines,
        sections=sections,
        suffix_lines=suffix_lines,
    )

    data: dict[str, Any] = {
        "status": "ok" if exit_code == 0 else "fail",
        "exit_code": exit_code,
        "summary": {
            "new_errors": len(new_errors),
            "baselined_errors": len(baselined_errors),
            "warnings": len(warnings_list),
            "infos": len(infos_list),
            "baseline_written": baseline_written,
            "baseline_pruned": baseline_pruned,
            "lock_written": lock_written,
        },
        "new_errors": [i.to_dict() for i in new_errors],
        "baselined_errors": [i.to_dict() for i in baselined_errors],
        "warnings": [i.to_dict() for i in warnings_list],
        "infos": [i.to_dict() for i in infos_list],
        "lock_diff": lock_diff.to_dict(),
        "since": since,
        "stale_notes": [p.to_dict() for p in stale_notes],
        "note_diagnostics": note_diags,
        "depth_stats": [d.to_dict() for d in depth_stats],
        "split_comparison": split_cmp.to_dict() if split_cmp is not None else None,
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx_stale_count,
        "stale_warning": ctx_stale_warning,
        "truncated": fitted.truncated,
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ok" if exit_code == 0 else "fail",
        level="check",
        text=fitted.text,
        data=data,
        stale_warning=ctx_stale_warning,
        truncated=fitted.truncated,
    )


__all__ = [
    "CheckIssue",
    "SplitComparison",
    "StaleNotePrompt",
    "SubsystemDepthFacts",
    "compute_subsystem_depth",
    "evaluate_rules",
    "run_check",
    "validate_yaml_k1",
]
