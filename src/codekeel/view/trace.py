"""Cycle-safe call-chain tracer (`codekeel trace <node> [--in|--out] [--depth 1..3]`)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from typing import Any

from codekeel.index.rollup import NodeLookup, ancestor_at_level, build_parent_map
from codekeel.index.schema import NodeRecord
from codekeel.output import (
    LEVEL_BUDGETS,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
)
from codekeel.view import coverage
from codekeel.view.cards import IndexContext, QueryResult, load_all_nodes
from codekeel.view.impact import (
    find_unresolved_calls,
    format_unresolved_site,
    full_blind_spot_command,
    is_test_file,
    possible_callee_scope,
)
from codekeel.view.orient import render_candidates, render_not_found, resolve_target

TRACE_EDGE_KINDS: tuple[str, ...] = ("call", "implement", "register", "provide", "consume")
_CONF_RANK: dict[str, int] = {"确定": 0, "推断": 1, "声明": 2}


@dataclass(frozen=True)
class TraceHop:
    direction: str  # "in" | "out"
    depth: int
    src: str
    dst: str
    neighbor: str
    neighbor_name: str
    neighbor_subsystem: str
    kind: str
    confidence: str
    path: str
    line: int
    via: str
    is_cycle: bool
    already_expanded: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction,
            "depth": self.depth,
            "src": self.src,
            "dst": self.dst,
            "neighbor": self.neighbor,
            "neighbor_name": self.neighbor_name,
            "neighbor_subsystem": self.neighbor_subsystem,
            "kind": self.kind,
            "confidence": self.confidence,
            "path": self.path,
            "line": self.line,
            "via": self.via,
            "is_cycle": self.is_cycle,
            "already_expanded": self.already_expanded,
        }


def _short_name(node_id: str) -> str:
    return node_id.split("::", 1)[1] if "::" in node_id else node_id


def _traverse_direction(
    *,
    root_id: str,
    direction: str,
    max_depth: int,
    edges_by_key: dict[str, list[sqlite3.Row]],
    parents: dict[str, str | None],
    levels: dict[str, int],
) -> tuple[list[TraceHop], set[str], set[str]]:
    """Depth-bounded, cycle-safe DFS traversal returning ordered hops, visited and expanded node IDs."""
    hops: list[TraceHop] = []
    traversed: set[str] = {root_id}
    expanded: set[str] = set()

    def _subsystem_of(node_id: str) -> str:
        return ancestor_at_level(node_id, 1, parents, levels) if levels.get(node_id, 0) >= 1 else ""

    def _dfs(cur_id: str, depth: int, path_stack: set[str]) -> None:
        if depth > max_depth:
            return
        raw_edges = edges_by_key.get(cur_id, [])
        cur_sub = _subsystem_of(cur_id)
        # Same order as the callers on the L4 card: production code, then other subsystems, then certainty.
        # Callees keep certainty first: their edges all sit in the caller's own file.
        sorted_edges = sorted(
            raw_edges,
            key=lambda r: (
                direction == "in" and is_test_file(r["path"]),
                direction == "in" and _subsystem_of(r["src"]) == cur_sub,
                _CONF_RANK.get(r["confidence"], 9),
                r["path"],
                int(r["line"]),
                r["src"] if direction == "in" else r["dst"],
                r["kind"],
            ),
        )
        for edge in sorted_edges:
            neighbor = edge["src"] if direction == "in" else edge["dst"]
            is_cycle = neighbor in path_stack
            already_exp = (not is_cycle) and (neighbor in expanded)
            n_sub = _subsystem_of(neighbor)
            hops.append(
                TraceHop(
                    direction=direction,
                    depth=depth,
                    src=edge["src"],
                    dst=edge["dst"],
                    neighbor=neighbor,
                    neighbor_name=_short_name(neighbor),
                    neighbor_subsystem=n_sub,
                    kind=edge["kind"],
                    confidence=edge["confidence"],
                    path=edge["path"],
                    line=int(edge["line"]),
                    via=edge["via"] or "",
                    is_cycle=is_cycle,
                    already_expanded=already_exp,
                )
            )
            traversed.add(neighbor)
            if not is_cycle and not already_exp and depth < max_depth:
                expanded.add(neighbor)
                path_stack.add(neighbor)
                _dfs(neighbor, depth + 1, path_stack)
                path_stack.remove(neighbor)

    expanded.add(root_id)
    _dfs(root_id, 1, {root_id})
    return hops, traversed, expanded


def _collect_blind_spots(
    conn: sqlite3.Connection,
    nodes: dict[str, NodeRecord],
    expanded_in: set[str],
    traversed_out: set[str],
    all_traversed: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Collect unresolved calls and parse errors associated with traversed nodes.

    Incoming blind spots are those of the nodes whose callers were looked up (`expanded_in`);
    the outermost callers were only reached, so calls that may target them are not part of the answer.
    """
    target_ids: set[str] = set()
    target_names: set[str] = set()
    in_langs: set[str] | None = set()
    lookup = NodeLookup(conn)
    for node_id in expanded_in & nodes.keys():
        ids, names = possible_callee_scope(lookup, nodes[node_id])
        target_ids |= ids
        target_names |= names
        nl = coverage.target_languages(conn, nodes[node_id])
        in_langs = None if (in_langs is None or nl is None) else (in_langs | nl)
    unresolved_list = find_unresolved_calls(
        conn, target_ids, target_names, from_ids=traversed_out, langs=in_langs if expanded_in else None
    )

    traversed_paths = sorted({nodes[nid].path for nid in all_traversed if nid in nodes and nodes[nid].path})
    parse_errors: list[dict[str, str]] = []
    if traversed_paths:
        placeholders = ",".join("?" for _ in traversed_paths)
        for r in conn.execute(
            f"SELECT path, parse_error FROM files WHERE parse_error IS NOT NULL AND path IN ({placeholders}) ORDER BY path",
            traversed_paths,
        ).fetchall():
            parse_errors.append({"path": r["path"], "error": r["parse_error"]})
    if expanded_in:
        by_path = {pe["path"]: pe for pe in parse_errors}
        for node_id in expanded_in & nodes.keys():
            for u in coverage.relevant_unanalyzed_files(conn, nodes[node_id], is_test=is_test_file):
                by_path.setdefault(u["path"], u)
        parse_errors = sorted(by_path.values(), key=lambda pe: (is_test_file(pe["path"]), pe["path"]))

    return unresolved_list, parse_errors


def _format_hop_line(hop: TraceHop) -> str:
    indent = "  " * hop.depth
    arrow = "<-" if hop.direction == "in" else "->"
    via_str = f" [via {hop.via}]" if hop.via else ""
    flags: list[str] = []
    if hop.is_cycle:
        flags.append("环")
    elif hop.already_expanded:
        flags.append("已展开")
    flag_str = f" [{', '.join(flags)}]" if flags else ""
    loc = f"{hop.path}:{hop.line}" if hop.path else "-"
    sub_str = f" [{hop.neighbor_subsystem}]" if hop.neighbor_subsystem else ""
    return (
        f"{indent}[d{hop.depth}] {arrow} {hop.neighbor_name}{sub_str}   "
        f"{loc}   ({hop.kind}, {hop.confidence}){via_str}{flag_str}"
    )


def trace_query(
    ctx: IndexContext,
    node_query: str,
    *,
    direction: str = "both",
    depth: int = 2,
) -> QueryResult:
    """Execute `codekeel trace <node> [--in|--out] [--depth 1..3]`."""
    clamped_depth = max(1, min(3, int(depth)))
    if direction not in ("both", "in", "out"):
        direction = "both"

    match_result = resolve_target(ctx.conn, ctx.config, node_query)
    if not match_result.matches:
        return render_not_found(ctx, node_query)
    if match_result.namesakes:
        # Call chains exist only between symbols, so here the bare word means the symbol.
        match_result = replace(match_result, matches=match_result.namesakes)
    if len(match_result.matches) > 1 or match_result.tier == 5:
        return render_candidates(ctx, match_result, command_hint="codekeel trace")

    target = match_result.matches[0]
    nodes = load_all_nodes(ctx.conn)
    parents, levels = build_parent_map(ctx.conn)

    by_tool = coverage.by_tool(ctx.conn, target.path)
    query_kinds = (*TRACE_EDGE_KINDS, "use_type", "read") if by_tool else TRACE_EDGE_KINDS
    placeholders = ",".join("?" for _ in query_kinds)
    rows = ctx.conn.execute(
        f"SELECT src, dst, kind, confidence, path, line, via FROM edges WHERE kind IN ({placeholders})",
        query_kinds,
    ).fetchall()

    in_edges: dict[str, list[sqlite3.Row]] = {}
    out_edges: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        kind, dst_node = r["kind"], nodes.get(r["dst"])
        if kind in TRACE_EDGE_KINDS or (dst_node and dst_node.kind in ("function", "method", "const")):
            in_edges.setdefault(r["dst"], []).append(r)
            if kind in TRACE_EDGE_KINDS or (kind != "read" and dst_node and dst_node.kind != "const"):
                out_edges.setdefault(r["src"], []).append(r)

    in_hops: list[TraceHop] = []
    out_hops: list[TraceHop] = []
    traversed_in: set[str] = set()
    expanded_in: set[str] = set()
    traversed_out: set[str] = set()

    if direction in ("both", "in"):
        in_hops, traversed_in, expanded_in = _traverse_direction(
            root_id=target.id,
            direction="in",
            max_depth=clamped_depth,
            edges_by_key=in_edges,
            parents=parents,
            levels=levels,
        )
    if direction in ("both", "out"):
        out_hops, traversed_out, _ = _traverse_direction(
            root_id=target.id,
            direction="out",
            max_depth=clamped_depth,
            edges_by_key=out_edges,
            parents=parents,
            levels=levels,
        )

    all_traversed = {target.id} | traversed_in | traversed_out
    unresolved_list, parse_errors = _collect_blind_spots(
        ctx.conn,
        nodes,
        expanded_in,
        traversed_out,
        all_traversed,
    )

    dir_label = {"both": "双向", "in": "入向(--in)", "out": "出向(--out)"}[direction]
    prefix_lines: list[str] = []
    if ctx.stale_warning:
        prefix_lines.append(ctx.stale_warning)
    prefix_lines.extend(
        [
            SOURCE_DATA_NOTICE,
            f"调用链追踪  {target.id}   [{dir_label}，深度 {clamped_depth}]",
        ]
    )

    empty_line = "  无"
    in_empty_line = empty_line
    if target.kind == "subsystem":
        empty_line = f"  子系统本身没有调用链；它的连接见 codekeel orient {target.id}"
        in_empty_line = empty_line
    elif by_tool and (parse_errors or unresolved_list):
        in_empty_line = "  已分析文件中无入向调用（见下方盲区，不能排除调用）"

    sections: list[TruncatableSection] = []
    if direction in ("both", "in"):
        sections.append(
            TruncatableSection(
                key="in",
                header=f"入向调用链 ({len(in_hops)} 条)",
                items=[_format_hop_line(h) for h in in_hops],
                follow_up=f"codekeel trace {target.id} --in --depth 1",
                priority=3,
                empty_line=in_empty_line,
                item_unit="条入向边",
            )
        )
    if direction in ("both", "out"):
        sections.append(
            TruncatableSection(
                key="out",
                header=f"出向调用链 ({len(out_hops)} 条)",
                items=[_format_hop_line(h) for h in out_hops],
                follow_up=f"codekeel trace {target.id} --out --depth 1",
                priority=2,
                empty_line=empty_line,
                item_unit="条出向边",
            )
        )

    blind_lines, pe_header = coverage.format_trace_errors(parse_errors)
    for u in unresolved_list:
        blind_lines.append(f"  {format_unresolved_site(u)}  ({u['reason']})")
    if blind_lines:
        sections.append(
            TruncatableSection(
                key="blind_spots",
                header=f"盲区（无法判定 {len(unresolved_list)}，{pe_header} {len(parse_errors)}）",
                items=blind_lines,
                follow_up=full_blind_spot_command(target.id, direction, clamped_depth),
                priority=1,
                item_unit="处盲区",
            )
        )

    suffix_lines = [f"下一步  codekeel orient {target.id}"]
    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["trace"],
        prefix_lines=prefix_lines,
        sections=sections,
        suffix_lines=suffix_lines,
    )

    data: dict[str, Any] = {
        "level": "trace",
        "target_id": target.id,
        "direction": direction,
        "depth": clamped_depth,
        "in_hops": [h.to_dict() for h in in_hops],
        "out_hops": [h.to_dict() for h in out_hops],
        "blind_spots": {
            "unresolved_count": len(unresolved_list),
            "unresolved": unresolved_list,
            "parse_errors": parse_errors,
        },
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx.stale_count,
        "stale_warning": ctx.stale_warning,
        "truncated": fitted.truncated,
        "omitted": fitted.omitted_counts,
        "follow_ups": list(fitted.follow_ups),
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ok",
        level="trace",
        text=fitted.text,
        data=data,
        stale_warning=ctx.stale_warning,
        truncated=fitted.truncated,
    )
