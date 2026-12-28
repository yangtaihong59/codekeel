"""`codekeel check` 的执行顺序：建索引、跑规则、对照基线与接口锁、组成报告。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from codekeel.adapters.external_gates import run_external_gates
from codekeel.adapters.graph_engine import SplitSuggestion
from codekeel.check.advice import compute_split_suggestion
from codekeel.check.baseline import (
    BASELINABLE_RULES,
    LockDiff,
    compute_public_lock_entries,
    default_baseline_path,
    default_lock_path,
    diff_lockfile,
    load_baseline,
    write_baseline,
    write_lockfile,
)
from codekeel.check.history import (
    StaleNotePrompt,
    compute_since_stale_notes,
    compute_split_comparison,
)
from codekeel.check.model import CheckIssue, RuleGap
from codekeel.check.render import CheckReport, render_check_report, render_k1_failure
from codekeel.check.rules import (
    GAPS_AFTER_K1_FAILURE,
    evaluate_rules,
    find_rule_gaps,
    validate_yaml_k1,
)
from codekeel.config import ConfigError
from codekeel.index.depth import (
    SplitComparison,
    SubsystemDepthFacts,
    compute_subsystem_depth,
)
from codekeel.view.cards import QueryResult, open_fresh_index


def run_check(
    repo_root: str | Path,
    *,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    readonly_index: bool = False,
    no_cache: bool = False,
    since: str | None = None,
    write_baseline_flag: bool = False,
    update_lock_flag: bool = False,
    stats: bool = False,
    compare_split: str | None = None,
    suggest_split: str | None = None,
    with_external_gates: bool = False,
    scip_paths: Sequence[str | Path] = (),
    clangd_paths: Sequence[str | Path] = (),
    compile_commands: str | Path | None = None,
    subsystem: str | None = None,
    include_cache_stats: bool = False,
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
            return render_k1_failure(k1_issues, GAPS_AFTER_K1_FAILURE), 1

    try:
        ctx_mgr = open_fresh_index(
            root,
            config_path=config_path,
            db_path=db_path,
            readonly_index=readonly_index,
            no_cache=no_cache,
            scip_paths=scip_paths,
            clangd_paths=clangd_paths,
            compile_commands=compile_commands,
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
        return render_k1_failure([k1], GAPS_AFTER_K1_FAILURE), 1

    with ctx_mgr as ctx:
        all_issues = evaluate_rules(ctx.conn, ctx.config, root)
        file_paths = [str(row["path"]) for row in ctx.conn.execute("SELECT path FROM files")]
        tool_langs = {
            r["path"]: r["lang"]
            for r in ctx.conn.execute(
                "SELECT path, json_extract(facts_json, '$.lang') AS lang FROM file_facts"
                " WHERE json_extract(facts_json, '$.facts.from_program')"
            )
        }
        rule_gaps = find_rule_gaps(ctx.config, file_paths, tool_langs=tool_langs)

        external_gates_run: list[str] = []
        if with_external_gates:
            ext_res = run_external_gates(root, ctx.config)
            all_issues.extend(
                CheckIssue(
                    rule=f.rule,
                    code=f.code,
                    severity=f.severity,
                    src=f.src,
                    dst=f.dst,
                    message=f.message,
                    path=f.path,
                    line=f.line,
                    confidence=f.confidence,
                )
                for f in ext_res.issues
            )
            rule_gaps.extend(RuleGap(rule=g.rule, status=g.status, reason=g.reason) for g in ext_res.gaps)
            external_gates_run = list(ext_res.gates_run)

        # Baseline handling (K5..K8 only, by (rule, src, dst) triple — zero line numbers)
        bl_path = default_baseline_path(root)
        current_baselinable = {
            iss.triple()
            for iss in all_issues
            if iss.severity == "error" and iss.rule in BASELINABLE_RULES
        }

        # 没有运行的规则查不出问题，不等于问题已修复：它的条目既不算已修复，也不移除
        not_run = {gap.rule for gap in rule_gaps if gap.status == "inactive"}
        active_baseline = load_baseline(bl_path)
        baseline_written = 0
        baseline_pruned = 0
        if write_baseline_flag and not ctx.tool_failures:
            active_baseline = current_baselinable | {t for t in active_baseline if t[0] in not_run}
            baseline_written, baseline_pruned = write_baseline(bl_path, active_baseline)
        baseline_fixed = (
            0
            if ctx.tool_failures
            else sum(t[0] not in not_run for t in active_baseline - current_baselinable)
        )

        issues = [
            replace(
                iss,
                baselined=iss.severity == "error"
                and iss.rule in BASELINABLE_RULES
                and iss.triple() in active_baseline,
            )
            for iss in all_issues
        ]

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
            stale_notes = compute_since_stale_notes(root, since)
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
            split_cmp = compute_split_comparison(
                root,
                compare_split,
                subsystem,
                ctx.conn,
                sorted(ctx.config.subsystems),
            )

        split_suggestion: SplitSuggestion | None = None
        if suggest_split:
            split_suggestion = compute_split_suggestion(ctx.conn, ctx.config, root, suggest_split)

        report = CheckReport(
            issues=issues,
            rule_gaps=rule_gaps,
            baseline_written=baseline_written,
            baseline_pruned=baseline_pruned,
            baseline_fixed=baseline_fixed,
            lock_written=lock_written,
            lock_diff=lock_diff,
            since=since,
            stale_notes=stale_notes,
            note_diags=note_diags,
            depth_stats=depth_stats,
            split_cmp=split_cmp,
            split_suggestion=split_suggestion,
            external_gates_run=tuple(external_gates_run),
            tool_errors=ctx.tool_failures,
            stale_warning=ctx.stale_warning,
            stale_count=ctx.stale_count,
        )
        rendered = render_check_report(report)
        if include_cache_stats and ctx.cache_stats is not None:
            rendered.data["cache_stats"] = ctx.cache_stats.to_dict()
        return rendered, report.exit_code
