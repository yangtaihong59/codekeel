"""5-tier strict ordered target resolution and `orient` entrypoint (Section 5.2)."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from codekeel.adapters.graph_engine import personalized_pagerank
from codekeel.config import CodeKeelConfig, normalize_rel_path
from codekeel.index.rollup import ancestor_at_level, build_parent_map
from codekeel.index.schema import NodeRecord
from codekeel.output import (
    LEVEL_BUDGETS,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
    format_summary,
)
from codekeel.view.cards import (
    IndexContext,
    QueryResult,
    load_all_nodes,
    render_compact_preview,
    render_l1,
    render_l2,
    render_l3,
    render_l4,
    row_to_node,
)
from codekeel.view.impact import is_test_file
from codekeel.view.search import (
    KIND_SORT_RANK,
    SearchHit,
    count_term_nodes,
    normalize_name,
    production_use_counts,
    search_keywords,
)

MAX_CANDIDATES = 8

_PATH_LINE_RE = re.compile(r"^(.+):(\d+)$")

_KIND_LABEL: dict[str, str] = {
    "zone": "L1 大区",
    "subsystem": "L2 子系统",
    "file": "L3 文件",
    "class": "L4 类",
    "type": "L4 契约类型",
    "port": "L4 端口",
    "function": "L4 函数",
    "method": "L4 方法",
    "const": "L4 常量",
    "http": "L4 接口",
    "wsf_type": "L4 WSF 类型",
    "wsf_script": "L4 脚本接口",
    "object": "L2 对象",
}

_NAMED_KINDS: frozenset[str] = frozenset(
    {"function", "method", "class", "type", "port", "const", "wsf_type", "wsf_script"}
)


@dataclass(frozen=True)
class MatchResult:
    query: str
    tier: int  # 1..5, or 0 if not found
    matches: tuple[NodeRecord, ...]
    partial_fallback: bool = False
    # Tier 5 only: node id -> which query words it contains, and where.
    hits: dict[str, SearchHit] = field(default_factory=dict)
    # Tier 1 only: symbols whose name equals the subsystem ID that was hit.
    namesakes: tuple[NodeRecord, ...] = ()


def _qualname(node: NodeRecord) -> str:
    if "::" in node.id:
        return node.id.split("::", 1)[1]
    return node.name


_PPR_EDGE_WEIGHTS: dict[str, float] = {
    "call": 1.0,
    "implement": 0.9,
    "inherit": 0.9,
    "provide": 0.9,
    "consume": 0.9,
    "register": 0.8,
    "use_type": 0.6,
    "import": 0.4,
    "reexport": 0.4,
}


def _compute_local_ppr(
    conn: sqlite3.Connection,
    seed_nodes: list[NodeRecord],
) -> dict[str, float]:
    """Compute Aider-style Personalized PageRank via `rustworkx` over the 1-hop/2-hop neighborhood."""
    if not seed_nodes:
        return {}
    seeds: dict[str, float] = {}
    query_ids: set[str] = set()
    for idx, n in enumerate(seed_nodes[:24]):
        weight = 1.0 / (1.0 + 0.35 * idx)
        seeds[n.id] = max(seeds.get(n.id, 0.0), weight)
        query_ids.add(n.id)
        if n.path and n.path != n.id:
            query_ids.add(n.path)

    if not query_ids:
        return {}
    id_list = sorted(query_ids)[:120]
    placeholders = ",".join("?" for _ in id_list)
    rows = conn.execute(
        f"""
        SELECT src, dst, kind FROM edges
        WHERE (src IN ({placeholders}) OR dst IN ({placeholders}))
          AND kind IN ('call', 'implement', 'inherit', 'provide', 'consume', 'register', 'use_type', 'import', 'reexport')
        LIMIT 2500
        """,
        (*id_list, *id_list),
    ).fetchall()
    if not rows:
        return {}

    weighted_edges: list[tuple[str, str, float]] = []
    for r in rows:
        w = _PPR_EDGE_WEIGHTS.get(str(r["kind"]), 0.4)
        weighted_edges.append((str(r["src"]), str(r["dst"]), w))
    return personalized_pagerank(weighted_edges, seeds, alpha=0.85, reverse_weight_ratio=0.35)


def _rank_matches(
    conn: sqlite3.Connection,
    matches: list[NodeRecord],
    *,
    prefer_non_test: bool = False,
    use_ppr: bool = False,
) -> tuple[NodeRecord, ...]:
    use_counts = production_use_counts(conn, matches)
    dedup: dict[str, NodeRecord] = {}
    for n in matches:
        dedup[n.id] = n
    unique_matches = list(dedup.values())
    ppr_scores = _compute_local_ppr(conn, unique_matches) if (use_ppr and len(unique_matches) > 1) else {}
    ordered = sorted(
        unique_matches,
        key=lambda n: (
            1 if (prefer_non_test and is_test_file(n.path)) else 0,
            -n.is_public,
            -(use_counts.get(n.id, 0) + round(ppr_scores.get(n.id, 0.0) * 10.0, 4)),
            KIND_SORT_RANK.get(n.kind, 9),
            n.id,
        ),
    )
    return tuple(ordered)


def _load_registered_aliases(conn: sqlite3.Connection) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Return (node_id -> [aliases], lower_alias -> [node_ids]) from `notes(tag='registered_name')`."""
    by_node: dict[str, list[str]] = {}
    by_alias: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT node_id, text FROM notes WHERE tag = 'registered_name' ORDER BY line, node_id"
    ).fetchall():
        nid = row["node_id"]
        alias = (row["text"] or "").strip()
        if not alias:
            continue
        by_node.setdefault(nid, []).append(alias)
        by_alias.setdefault(alias.lower(), []).append(nid)
    return by_node, by_alias


def _filter_cpp_ctor_shadowing(matches: list[NodeRecord], query: str) -> list[NodeRecord]:
    """Exclude C++ constructors `Cls::Cls` when `query` uniquely names their enclosing class `Cls`."""
    cls_ids = {n.id for n in matches if n.kind == "class" and n.lang == "cpp" and n.name == query}
    if not cls_ids:
        return matches
    filtered = [
        n
        for n in matches
        if not (n.lang == "cpp" and n.kind == "method" and n.name == query and n.parent in cls_ids)
    ]
    return filtered or matches


def _match_exact_id(conn: sqlite3.Connection, q: str) -> NodeRecord | None:
    """Tier 1: a node ID, a file path, or `path:line` (innermost definition there, else the file)."""

    def by_id(node_id: str) -> NodeRecord | None:
        row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
        return row_to_node(row) if row is not None else None

    node = by_id(q)
    if node is None and "::" in q:
        path, symbol = q.split("::", 1)
        node = by_id(f"{normalize_rel_path(path)}::{symbol}")
    if node is not None:
        return node

    located = _PATH_LINE_RE.match(q)
    file_node = by_id(normalize_rel_path(located.group(1) if located else q))
    if file_node is None or file_node.kind != "file":
        return None
    if located is None:
        return file_node
    line = int(located.group(2))
    enclosing = [
        row_to_node(row)
        for row in conn.execute(
            """
            SELECT * FROM nodes
            WHERE path = ? AND kind IN ('function', 'method', 'class', 'const')
              AND line_start <= ? AND line_end >= ?
            """,
            (file_node.path, line, line),
        )
    ]
    return min(
        enclosing,
        key=lambda n: (n.line_end - n.line_start, -n.level, -n.line_start, n.id),
        default=file_node,
    )


def _match_exact_name(conn: sqlite3.Connection, q: str) -> list[NodeRecord]:
    """Tier 2: nodes named `q`, or whose qualified name is `q` (`Cls.method`, C++ `Cls::method`)."""
    dotted = q.replace("::", ".")
    names = {q, dotted.rsplit(".", 1)[-1]}
    rows = conn.execute(f"SELECT * FROM nodes WHERE name IN ({','.join('?' * len(names))})", sorted(names))
    matches = []
    for node in map(row_to_node, rows):
        if node.kind == "subsystem" and node.name == q:
            matches.append(node)
        elif node.kind in _NAMED_KINDS:
            qualname = _qualname(node)
            if node.name == q or qualname in (q, dotted) or qualname.endswith(f"::{dotted}"):
                matches.append(node)
    return _filter_cpp_ctor_shadowing(matches, q)


def resolve_target(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    query: str,
) -> MatchResult:
    """Resolve `query` using Section 5.2 strict 5-tier ordered matching.

    Stops at the FIRST tier that produces >= 1 match. A caller may treat the result as located
    only when exactly one match came from tiers 1-4.
    """
    q = query.strip()
    if not q:
        return MatchResult(query=query, tier=0, matches=())

    # Tiers 1 and 2 answer most queries, so they read single rows instead of the whole node table.
    exact = _match_exact_id(conn, q)
    if exact is not None:
        # A subsystem ID is a bare word, so it is the only ID that can also be a symbol's name.
        same_name = _match_exact_name(conn, q) if exact.kind == "subsystem" else []
        namesakes = _rank_matches(conn, [n for n in same_name if n.id != exact.id], prefer_non_test=True)
        return MatchResult(query=q, tier=1, matches=(exact,), namesakes=namesakes)

    prefer_non_test = "test" not in q.lower()
    named = _match_exact_name(conn, q)
    if named:
        return MatchResult(
            query=q, tier=2, matches=_rank_matches(conn, named, prefer_non_test=prefer_non_test)
        )

    nodes = load_all_nodes(conn)
    aliases_by_node, nodes_by_alias = _load_registered_aliases(conn)

    # ------------------------------------------------------------------
    # Tier 3: Registered `home` concept, `objects` name/alias, or string-keyed `registered_name`
    # ------------------------------------------------------------------
    q_lower = q.lower()
    tier3: list[NodeRecord] = []
    for sub in config.subsystems.values():
        if any(h.lower() == q_lower for h in sub.home) and sub.id in nodes:
            tier3.append(nodes[sub.id])
    for obj in config.objects.values():
        if obj.name.lower() == q_lower or any(a.lower() == q_lower for a in obj.aliases):
            if obj.owner in nodes:
                tier3.append(nodes[obj.owner])
            elif f"object:{obj.name}" in nodes:
                tier3.append(nodes[f"object:{obj.name}"])

    if not tier3 and q_lower in nodes_by_alias:
        for nid in nodes_by_alias[q_lower]:
            if nid in nodes:
                tier3.append(nodes[nid])

    if tier3:
        return MatchResult(
            query=q,
            tier=3,
            matches=_rank_matches(conn, tier3, prefer_non_test=prefer_non_test),
        )

    # ------------------------------------------------------------------
    # Tier 4: Name prefix (symbols, types, ports, constants & subsystems)
    # ------------------------------------------------------------------
    tier4: list[NodeRecord] = []
    for n in nodes.values():
        if n.kind in _NAMED_KINDS:
            if n.name.lower().startswith(q_lower) or _qualname(n).lower().startswith(q_lower):
                tier4.append(n)
        elif n.kind == "subsystem" and (
            n.id.lower().startswith(q_lower) or n.name.lower().startswith(q_lower)
        ):
            tier4.append(n)

    if len(tier4) == 1:
        # `config_name` is a prefix of `config_names` only, yet it also sits inside
        # `load_config_name`; the lone prefix hit is no proof of which one was meant.
        fragment = normalize_name(q)
        others = [
            n
            for n in nodes.values()
            if n.kind in _NAMED_KINDS
            and n.id != tier4[0].id
            and fragment in normalize_name(n.name)
            and not is_test_file(n.path)
        ]
        return MatchResult(query=q, tier=4, matches=(tier4[0], *_rank_matches(conn, others)))
    if tier4:
        return MatchResult(
            query=q,
            tier=4,
            matches=_rank_matches(conn, tier4, prefer_non_test=prefer_non_test, use_ppr=True),
        )

    # ------------------------------------------------------------------
    # Tier 5: Keyword search blended with Personalized PageRank structural centrality.
    #         Evidence of relevance, never of identity: callers must present even a single hit as a candidate.
    # ------------------------------------------------------------------
    found = search_keywords(conn, config, nodes, q, aliases_by_node)
    ranked_t5 = found.nodes
    if len(ranked_t5) > 1:
        ppr = _compute_local_ppr(conn, list(ranked_t5[:MAX_CANDIDATES * 2]))
        if ppr:
            # Blend lexical rank with Aider-style Personalized PageRank without demoting non-test over test
            max_ppr = max((ppr.get(n.id, 0.0) for n in ranked_t5[:MAX_CANDIDATES * 2]), default=0.0) or 1.0
            top_slice = list(ranked_t5[: MAX_CANDIDATES * 2])
            tail_slice = list(ranked_t5[MAX_CANDIDATES * 2 :])
            lex_pos = {item.id: idx for idx, item in enumerate(top_slice)}
            top_slice.sort(
                key=lambda item: (
                    1 if (prefer_non_test and is_test_file(item.path)) else 0,
                    round(
                        0.72 * (lex_pos[item.id] / max(1, len(top_slice)))
                        - 0.28 * (ppr.get(item.id, 0.0) / max_ppr),
                        6,
                    ),
                    item.id,
                )
            )
            ranked_t5 = (*top_slice, *tail_slice)
    return MatchResult(
        query=q,
        tier=5 if ranked_t5 else 0,
        matches=ranked_t5,
        partial_fallback=found.partial and bool(ranked_t5),
        hits=found.hits,
    )


def _keyword_advice(term_counts: dict[str, int]) -> list[str]:
    """Say which query words exist in the repository, so the next query can be a better one."""
    known = sorted((count, term) for term, count in term_counts.items() if count)[:8]
    unknown = [term for term, count in term_counts.items() if not count][:8]
    lines = []
    if known:
        listed = "、".join(f"{term}（{count} 处）" for count, term in known)
        lines.append(f"这些词在仓内出现过，但不足以确定目标：{listed}")
    if unknown:
        lines.append(f"这些词在仓内没有出现：{'、'.join(unknown)}")
    lines.append("换用代码里的英文函数名、类名、文件名，或备注中的原词再查")
    return lines


def _hit_note(hit: SearchHit) -> str:
    note = "命中 " + "；".join(f"{label} {'、'.join(terms)}" for label, terms in hit.terms.items())
    if hit.contents:
        shown = "、".join(f"'{text}'" for text in hit.contents[:3])
        note += f"（内容含 {shown}）"
    return note


def render_not_found(ctx: IndexContext, query: str) -> QueryResult:
    """Render structured not-found response."""
    term_counts = count_term_nodes(ctx.conn, ctx.config, load_all_nodes(ctx.conn), query)
    lines: list[str] = []
    if ctx.stale_warning:
        lines.append(ctx.stale_warning)
    lines.extend(
        [
            SOURCE_DATA_NOTICE,
            f"未找到匹配目标：{query}",
            *_keyword_advice(term_counts),
            "下一步  codekeel zoom --level 0",
        ]
    )
    text = "\n".join(lines)
    return QueryResult(
        status="not_found",
        level="not_found",
        text=text,
        data={
            "status": "not_found",
            "query": query,
            "matched_tier": 0,
            "candidates": [],
            "term_counts": term_counts,
            "provenance": SOURCE_DATA_NOTICE,
            "stale_count": ctx.stale_count,
            "stale_warning": ctx.stale_warning,
        },
        stale_warning=ctx.stale_warning,
        truncated=False,
    )


def render_candidates(
    ctx: IndexContext,
    match_result: MatchResult,
    *,
    command_hint: str = "codekeel orient",
) -> QueryResult:
    """Render at most 8 disambiguation candidates without ever guessing."""
    parents, levels = build_parent_map(ctx.conn)
    total = len(match_result.matches)
    shown = match_result.matches[:MAX_CANDIDATES]
    uses = production_use_counts(ctx.conn, shown)
    omitted = max(0, total - len(shown))

    cand_lines: list[str] = []
    cand_data: list[dict[str, Any]] = []
    for n in shown:
        sub_id = (
            n.id
            if n.kind == "subsystem"
            else (ancestor_at_level(n.id, 1, parents, levels) if levels.get(n.id, 0) >= 1 else "")
        )
        kind_label = _KIND_LABEL.get(n.kind, n.kind)
        summary = format_summary(n.summary, max_bytes=120)
        sub_part = f"[{sub_id}] " if sub_id and n.kind != "subsystem" else ""
        if n.kind in ("function", "method", "class", "const") and n.line_start > 0:
            loc_part = f" L{n.line_start}-{n.line_end}"
        elif n.kind == "file" and n.line_end > 0:
            loc_part = f" ({n.line_end}行)"
        else:
            loc_part = ""
        if n.kind == "const" and n.signature and summary == "无备注":
            summary = format_summary(n.signature, max_bytes=120)
        hit = match_result.hits.get(n.id)
        notes = [summary]
        if n.kind == "file":
            notes.append(f"被 {uses.get(n.id, 0)} 个生产文件使用")
        elif n.path:
            notes.append(f"使用 {uses.get(n.id, 0)} 处")
        if hit:
            notes.append(_hit_note(hit))
        cand_lines.append(f"  {n.id}{loc_part}   ({kind_label})   {sub_part}{' | '.join(notes)}")
        cand_data.append(
            {
                "id": n.id,
                "name": n.name,
                "kind": n.kind,
                "level_label": kind_label,
                "subsystem": sub_id,
                "path": n.path,
                "line_start": n.line_start,
                "line_end": n.line_end,
                "summary": summary,
                "production_uses": uses.get(n.id, 0),
                "matched_terms": list(hit.matched_terms) if hit else [],
                "content_hits": list(hit.contents) if hit else [],
            }
        )

    prefix_lines: list[str] = []
    if ctx.stale_warning:
        prefix_lines.append(ctx.stale_warning)
    prefix_lines.append(SOURCE_DATA_NOTICE)
    partial_note = "，部分关键词匹配" if match_result.partial_fallback else ""
    if total == 1:
        prefix_lines.append(
            f"目标「{match_result.query}」没有同名定义，只有 1 个候选含有这些关键词"
            f"（匹配层级 T{match_result.tier}{partial_note}），请核对是否为所找目标："
        )
    else:
        prefix_lines.append(
            f"目标「{match_result.query}」存在多个候选（共 {total} 个，匹配层级 T{match_result.tier}{partial_note}），请指定精确目标："
        )

    first_id = shown[0].id if shown else "<id>"
    extra_omit_line = (
        [f"  ...（省略 {omitted} 个候选；请使用完整 ID、路径或更多关键词缩小范围）"]
        if omitted > 0
        else []
    )
    suffix_lines = [
        *extra_omit_line,
        f"下一步  {command_hint} {first_id}",
    ]

    sections: list[TruncatableSection] = [
        TruncatableSection(
            key="candidates",
            header="",
            items=cand_lines,
            follow_up=f"{command_hint} <完整ID>",
            priority=2,
            item_unit="个候选",
        )
    ]

    # Single-turn efficiency: when #1 is a clear primary non-test hit (or all candidates share
    # 1 file), append a compact 3-5 line preview of #1 below the candidates list without
    # guessing or dropping candidates.
    if shown:
        distinct_paths = {n.path for n in shown if n.path}
        show_preview = (
            len(distinct_paths) == 1
            or match_result.partial_fallback
            or match_result.tier == 3
            or (not is_test_file(shown[0].path) and all(is_test_file(n.path) for n in shown[1:]))
        )
        if show_preview and shown[0].kind in ("function", "method", "class", "const", "file"):
            preview_lines = render_compact_preview(ctx, shown[0])
            if preview_lines:
                sections.append(
                    TruncatableSection(
                        key="primary_preview",
                        header=f"主候选速览（{shown[0].id}）",
                        items=preview_lines,
                        follow_up=f"{command_hint} {shown[0].id}",
                        priority=1,
                        item_unit="行",
                    )
                )

    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["candidates"],
        prefix_lines=prefix_lines,
        sections=sections,
        suffix_lines=suffix_lines,
    )

    total_omitted = omitted + fitted.omitted_counts.get("candidates", 0)
    data: dict[str, Any] = {
        "status": "ambiguous",
        "query": match_result.query,
        "matched_tier": match_result.tier,
        "partial_fallback": match_result.partial_fallback,
        "total_matches": total,
        "omitted_count": total_omitted,
        "candidates": cand_data,
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx.stale_count,
        "stale_warning": ctx.stale_warning,
        "truncated": total_omitted > 0,
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ambiguous",
        level="candidates",
        text=fitted.text,
        data=data,
        stale_warning=ctx.stale_warning,
        truncated=total_omitted > 0,
    )


def render_node_card(ctx: IndexContext, node: NodeRecord) -> QueryResult:
    """Dispatch a resolved single node to its natural card level (L4/L3/L2/L1)."""
    if node.kind in ("function", "method", "class", "type", "port", "const", "http", "wsf_type", "wsf_script"):
        return render_l4(ctx, node.id)
    if node.kind == "file":
        return render_l3(ctx, node.id)
    if node.kind == "subsystem":
        return render_l2(ctx, node.id)
    if node.kind == "zone":
        return render_l1(ctx, node.id)
    if node.kind == "object" and node.parent:
        return render_l2(ctx, node.parent)
    return render_l2(ctx, node.id)


def orient_query(ctx: IndexContext, query: str) -> QueryResult:
    """Execute `codekeel orient <query>` against an open IndexContext."""
    match_result = resolve_target(ctx.conn, ctx.config, query)
    if not match_result.matches:
        return render_not_found(ctx, query)
    if len(match_result.matches) > 1 or match_result.tier == 5:
        return render_candidates(ctx, match_result, command_hint="codekeel orient")

    node = match_result.matches[0]
    if match_result.namesakes:
        result = render_l2(ctx, node.id, namesakes=[n.id for n in match_result.namesakes])
    else:
        result = render_node_card(ctx, node)
    ppr_scores = _compute_local_ppr(ctx.conn, [node])
    if ppr_scores:
        ppr_neighbors = [
            {"id": nid, "score": round(score, 4)}
            for nid, score in sorted(ppr_scores.items(), key=lambda x: (-x[1], x[0]))
            if nid != node.id
        ][:8]
        result.data["ppr_related"] = ppr_neighbors
    result.data["query"] = query
    result.data["matched_tier"] = match_result.tier
    return result
