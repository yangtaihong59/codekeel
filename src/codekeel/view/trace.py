"""Cycle-safe call-chain tracer (`codekeel trace <node> [--in|--out] [--depth 1..3]`)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from typing import Any

from codekeel.index.rollup import ancestor_at_level, build_parent_map
from codekeel.index.schema import NodeRecord
from codekeel.output import (
    LEVEL_BUDGETS,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
    sanitize_source_text,
)
from codekeel.view.cards import IndexContext, QueryResult, load_all_nodes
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
) -> tuple[list[TraceHop], set[str]]:
    """Depth-bounded, cycle-safe DFS traversal returning ordered hops and traversed node IDs."""
    hops: list[TraceHop] = []
    traversed: set[str] = {root_id}
    expanded: set[str] = set()

    def _dfs(cur_id: str, depth: int, path_stack: set[str]) -> None:
        if depth > max_depth:
            return
        raw_edges = edges_by_key.get(cur_id, [])
        # Deterministic, importance-first order (certain before inferred/declared, then path:line)
        sorted_edges = sorted(
            raw_edges,
            key=lambda r: (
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
            n_sub = (
                ancestor_at_level(neighbor, 1, parents, levels)
                if levels.get(neighbor, 0) >= 1
                else ""
            )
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
    return hops, traversed


def _collect_blind_spots(
    conn: sqlite3.Connection,
    nodes: dict[str, NodeRecord],
    traversed_in: set[str],
    traversed_out: set[str],
    all_traversed: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Collect unresolved calls and parse errors associated with traversed nodes."""
    unres_seen: dict[tuple[str, str, int, str], dict[str, Any]] = {}
    in_names = {
        nodes[nid].name
        for nid in traversed_in
        if nid in nodes and nodes[nid].kind in ("function", "method", "class")
    }

    for row in conn.execute(
        "SELECT src, called_name, path, line, reason, candidates FROM unresolved ORDER BY path, line"
    ).fetchall():
        matched = False
        if row["src"] in traversed_out:
            matched = True
        elif traversed_in:
            try:
                cands = json.loads(row["candidates"]) if row["candidates"] else []
            except (TypeError, json.JSONDecodeError):
                cands = []
            unqual = (row["called_name"] or "").rsplit(".", 1)[-1]
            if any(c in traversed_in for c in cands) or (unqual and unqual in in_names):
                matched = True
        if matched:
            key = (row["src"], row["path"], int(row["line"]), row["called_name"])
            unres_seen[key] = {
                "src": row["src"],
                "called_name": row["called_name"],
                "path": row["path"],
                "line": int(row["line"]),
                "reason": row["reason"],
            }

    traversed_paths = sorted({nodes[nid].path for nid in all_traversed if nid in nodes and nodes[nid].path})
    parse_errors: list[dict[str, str]] = []
    if traversed_paths:
        placeholders = ",".join("?" for _ in traversed_paths)
        for r in conn.execute(
            f"SELECT path, parse_error FROM files WHERE parse_error IS NOT NULL AND path IN ({placeholders}) ORDER BY path",
            traversed_paths,
        ).fetchall():
            parse_errors.append({"path": r["path"], "error": r["parse_error"]})

    unresolved_list = sorted(unres_seen.values(), key=lambda u: (u["path"], u["line"], u["called_name"]))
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

    placeholders = ",".join("?" for _ in TRACE_EDGE_KINDS)
    rows = ctx.conn.execute(
        f"SELECT src, dst, kind, confidence, path, line, via FROM edges WHERE kind IN ({placeholders})",
        TRACE_EDGE_KINDS,
    ).fetchall()

    in_edges: dict[str, list[sqlite3.Row]] = {}
    out_edges: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        in_edges.setdefault(r["dst"], []).append(r)
        out_edges.setdefault(r["src"], []).append(r)

    in_hops: list[TraceHop] = []
    out_hops: list[TraceHop] = []
    traversed_in: set[str] = set()
    traversed_out: set[str] = set()

    if direction in ("both", "in"):
        in_hops, traversed_in = _traverse_direction(
            root_id=target.id,
            direction="in",
            max_depth=clamped_depth,
            edges_by_key=in_edges,
            parents=parents,
            levels=levels,
        )
    if direction in ("both", "out"):
        out_hops, traversed_out = _traverse_direction(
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
        traversed_in,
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
    if target.kind == "subsystem":
        empty_line = f"  子系统本身没有调用链；它的连接见 codekeel orient {target.id}"

    sections: list[TruncatableSection] = []
    if direction in ("both", "in"):
        sections.append(
            TruncatableSection(
                key="in",
                header=f"入向调用链 ({len(in_hops)} 条)",
                items=[_format_hop_line(h) for h in in_hops],
                follow_up=f"codekeel trace {target.id} --in --depth 1",
                priority=3,
                empty_line=empty_line,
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

    blind_lines: list[str] = []
    for pe in parse_errors:
        blind_lines.append(f"  解析失败：{pe['path']} ({sanitize_source_text(pe['error'])})")
    for u in unresolved_list:
        blind_lines.append(f"  {u['path']}:{u['line']}  {u['called_name']}  ({u['reason']})")
    if blind_lines:
        sections.append(
            TruncatableSection(
                key="blind_spots",
                header=f"盲区（无法判定 {len(unresolved_list)}，解析失败 {len(parse_errors)}）",
                items=blind_lines,
                follow_up=f"codekeel orient {target.id}",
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
