"""`codekeel notes --todo` prioritized docstring backlog & note diagnostics (Section 4.3-4.4)."""

from __future__ import annotations

from typing import Any

from codekeel.index.rollup import ancestor_at_level, build_parent_map
from codekeel.output import (
    LEVEL_BUDGETS,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
    sanitize_source_text,
    truncate_utf8,
)
from codekeel.view.cards import IndexContext, QueryResult, load_all_nodes
from codekeel.view.impact import is_test_file

_CROSS_USE_KINDS: frozenset[str] = frozenset(
    {"call", "import", "inherit", "implement", "use_type", "register", "consume"}
)


def notes_todo_query(
    ctx: IndexContext,
    *,
    subsystem: str | None = None,
    limit: int = 20,
) -> QueryResult:
    """List public symbols used by >= 1 other subsystem that lack a first-line summary.

    Sorted descending by external subsystem caller count, then total external call sites.
    Strictly NEVER fabricates or auto-generates summaries (Section 4.3).
    """
    conn = ctx.conn
    nodes = load_all_nodes(conn)
    parents, levels = build_parent_map(conn)

    # Collect public callable/class/type/port symbols lacking a summary
    candidates: dict[str, tuple[Any, str]] = {}
    for n in nodes.values():
        if n.is_public != 1 or n.summary_source != "none":
            continue
        if n.kind not in ("function", "method", "class", "type", "port"):
            continue
        if is_test_file(n.path):
            continue
        sub_id = ancestor_at_level(n.id, 1, parents, levels) if levels.get(n.id, 0) >= 1 else "unassigned"
        if subsystem and sub_id != subsystem:
            continue
        candidates[n.id] = (n, sub_id)

    ext_subsystems: dict[str, set[str]] = {nid: set() for nid in candidates}
    ext_sites: dict[str, set[tuple[str, str, int]]] = {nid: set() for nid in candidates}

    # Map methods under a candidate class so external calls to Class.method count toward Class too
    class_for_method: dict[str, str] = {}
    for n in nodes.values():
        if n.kind == "method" and n.parent in candidates:
            class_for_method[n.id] = n.parent

    for row in conn.execute("SELECT src, dst, kind, path, line FROM edges").fetchall():
        if row["kind"] not in _CROSS_USE_KINDS:
            continue
        dst = row["dst"]
        targets: list[str] = []
        if dst in candidates:
            targets.append(dst)
        if dst in class_for_method and class_for_method[dst] not in targets:
            targets.append(class_for_method[dst])
        if not targets:
            continue

        src = row["src"]
        src_sub = ancestor_at_level(src, 1, parents, levels) if src in levels else "unassigned"
        site = (src, row["path"] or "", int(row["line"]))
        for tid in targets:
            _, dst_sub = candidates[tid]
            if src_sub != dst_sub:
                ext_subsystems[tid].add(src_sub)
                ext_sites[tid].add(site)

    ranked_ids = sorted(
        (nid for nid in candidates if len(ext_subsystems[nid]) >= 1),
        key=lambda nid: (-len(ext_subsystems[nid]), -len(ext_sites[nid]), nid),
    )
    total_todo = len(ranked_ids)
    effective_limit = max(1, min(int(limit), 200))
    shown_ids = ranked_ids[:effective_limit]

    todo_items: list[dict[str, Any]] = []
    todo_lines: list[str] = []
    for nid in shown_ids:
        node, sub_id = candidates[nid]
        subs = sorted(ext_subsystems[nid])
        sites_cnt = len(ext_sites[nid])
        sig = truncate_utf8(sanitize_source_text(node.signature or node.name), 80)
        todo_items.append(
            {
                "id": node.id,
                "name": node.name,
                "kind": node.kind,
                "lang": node.lang,
                "subsystem": sub_id,
                "path": node.path,
                "line_start": node.line_start,
                "line_end": node.line_end,
                "signature": sig,
                "external_subsystem_count": len(subs),
                "external_subsystems": subs,
                "external_call_sites": sites_cnt,
            }
        )
        todo_lines.append(
            f"  {node.id}   L{node.line_start}-{node.line_end}   [{sub_id}]   "
            f"跨 {len(subs)} 个子系统 / {sites_cnt} 处调用"
        )

    # Surface note diagnostics (`diag:args_mismatch`, `diag:missing_effects`, `diag:unverified_effects`, `diag:invalid_effect`)
    diag_rows = conn.execute(
        "SELECT node_id, tag, text, line FROM notes WHERE tag LIKE 'diag:%' ORDER BY tag, node_id, line"
    ).fetchall()
    diagnostics: list[dict[str, Any]] = []
    diag_lines: list[str] = []
    for r in diag_rows:
        nid = r["node_id"]
        if subsystem:
            sub_id = ancestor_at_level(nid, 1, parents, levels) if levels.get(nid, 0) >= 1 else "unassigned"
            if sub_id != subsystem:
                continue
        dkind = r["tag"].removeprefix("diag:")
        msg = sanitize_source_text(r["text"])
        diagnostics.append({"node_id": nid, "kind": dkind, "line": int(r["line"]), "message": msg})
        diag_lines.append(f"  [{dkind}] {nid}:{int(r['line'])}  {msg}")

    scope_str = f"（子系统 {subsystem}）" if subsystem else ""
    prefix_lines: list[str] = []
    if ctx.stale_warning:
        prefix_lines.append(ctx.stale_warning)
    prefix_lines.extend(
        [
            SOURCE_DATA_NOTICE,
            f"待补备注清单{scope_str}（共 {total_todo} 个跨子系统公开符号无首行备注，工具不自动生成备注）",
        ]
    )

    sections: list[TruncatableSection] = [
        TruncatableSection(
            key="todo",
            header=f"优先补充 {len(todo_lines)}/{total_todo}",
            items=todo_lines,
            follow_up="codekeel notes --todo --limit 50",
            priority=2,
            empty_line="  无（所有跨子系统公开符号已有首行备注）",
            item_unit="个符号",
        )
    ]
    if diag_lines:
        sections.append(
            TruncatableSection(
                key="diagnostics",
                header=f"备注核对提示 {len(diag_lines)}",
                items=diag_lines,
                follow_up="codekeel notes --todo --json",
                priority=1,
                max_items=15,
                item_unit="条提示",
            )
        )

    suffix_lines = [
        f"下一步  codekeel orient {shown_ids[0]}" if shown_ids else "下一步  codekeel zoom --level 0"
    ]
    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["L2"],
        prefix_lines=prefix_lines,
        sections=sections,
        suffix_lines=suffix_lines,
    )

    data: dict[str, Any] = {
        "status": "ok",
        "level": "notes_todo",
        "subsystem": subsystem,
        "total_todo": total_todo,
        "shown_count": len(todo_items),
        "items": todo_items,
        "diagnostics": diagnostics,
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx.stale_count,
        "stale_warning": ctx.stale_warning,
        "truncated": fitted.truncated or total_todo > len(todo_items),
        "omitted": fitted.omitted_counts,
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ok",
        level="notes_todo",
        text=fitted.text,
        data=data,
        stale_warning=ctx.stale_warning,
        truncated=bool(data["truncated"]),
    )
