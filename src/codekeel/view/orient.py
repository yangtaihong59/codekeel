"""5-tier strict ordered target resolution and `orient` entrypoint (Section 5.2)."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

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
    "object": "L2 对象",
}

_NAMED_KINDS: frozenset[str] = frozenset({"function", "method", "class", "type", "port", "const"})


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


def _rank_matches(
    conn: sqlite3.Connection,
    nodes: dict[str, NodeRecord],
    matches: list[NodeRecord],
    *,
    prefer_non_test: bool = False,
) -> tuple[NodeRecord, ...]:
    use_counts = production_use_counts(conn, nodes)
    dedup: dict[str, NodeRecord] = {}
    for n in matches:
        dedup[n.id] = n
    ordered = sorted(
        dedup.values(),
        key=lambda n: (
            1 if (prefer_non_test and is_test_file(n.path)) else 0,
            -n.is_public,
            -use_counts.get(n.id, 0),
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

    nodes = load_all_nodes(conn)
    aliases_by_node, nodes_by_alias = _load_registered_aliases(conn)
    norm_q = normalize_rel_path(q)

    # ------------------------------------------------------------------
    # Tier 1: Exact node ID (`path::QualName`, subsystem, `zone:...`, `object:...`, `http:...`),
    #         `path:line` (enclosing function/class at line, else file),
    #         or exact normalized file path.
    # ------------------------------------------------------------------
    tier1: list[NodeRecord] = []

    if q in nodes:
        tier1.append(nodes[q])
    elif "::" in q:
        # Also try normalizing leading ./ before ::
        left, right = q.split("::", 1)
        norm_id = f"{normalize_rel_path(left)}::{right}"
        if norm_id in nodes:
            tier1.append(nodes[norm_id])

    if not tier1:
        pl_match = _PATH_LINE_RE.match(q)
        if pl_match:
            raw_path, raw_line = pl_match.group(1), pl_match.group(2)
            cand_path = normalize_rel_path(raw_path)
            line_no = int(raw_line)
            if cand_path in nodes and nodes[cand_path].kind == "file":
                enclosing = [
                    n
                    for n in nodes.values()
                    if n.path == cand_path
                    and n.kind in ("function", "method", "class", "const")
                    and n.line_start <= line_no <= n.line_end
                ]
                if enclosing:
                    best = min(
                        enclosing,
                        key=lambda n: (n.line_end - n.line_start, -n.level, -n.line_start, n.id),
                    )
                    tier1.append(best)
                else:
                    tier1.append(nodes[cand_path])

    if not tier1 and norm_q in nodes and nodes[norm_q].kind == "file":
        tier1.append(nodes[norm_q])

    if tier1:
        # A subsystem ID is a bare word, so it is the only ID that can also be a symbol's name.
        namesakes: tuple[NodeRecord, ...] = ()
        if tier1[0].kind == "subsystem":
            same_name = [n for n in nodes.values() if n.kind in _NAMED_KINDS and n.name == q]
            namesakes = _rank_matches(conn, nodes, same_name, prefer_non_test=True)
        return MatchResult(
            query=q, tier=1, matches=_rank_matches(conn, nodes, tier1), namesakes=namesakes
        )

    # ------------------------------------------------------------------
    # Tier 2: Exact symbol/type/port/const name (or qualname) OR exact subsystem name
    # ------------------------------------------------------------------
    tier2: list[NodeRecord] = []
    for n in nodes.values():
        if n.kind in _NAMED_KINDS:
            if n.name == q or _qualname(n) == q:
                tier2.append(n)
        elif n.kind == "subsystem" and n.name == q:
            tier2.append(n)

    if tier2:
        return MatchResult(query=q, tier=2, matches=_rank_matches(conn, nodes, tier2, prefer_non_test="test" not in q.lower()))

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
            matches=_rank_matches(conn, nodes, tier3, prefer_non_test="test" not in q_lower),
        )

    # ------------------------------------------------------------------
    # Tier 4: Name prefix (symbols, types, ports, constants & subsystems)
    # ------------------------------------------------------------------
    tier4: list[NodeRecord] = []
    for n in nodes.values():
        if n.kind in ("function", "method", "class", "type", "port", "const"):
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
            if n.kind in ("function", "method", "class", "type", "port", "const")
            and n.id != tier4[0].id
            and fragment in normalize_name(n.name)
            and not is_test_file(n.path)
        ]
        return MatchResult(query=q, tier=4, matches=(tier4[0], *_rank_matches(conn, nodes, others)))
    if tier4:
        return MatchResult(query=q, tier=4, matches=_rank_matches(conn, nodes, tier4, prefer_non_test="test" not in q_lower))

    # ------------------------------------------------------------------
    # Tier 5: Keyword search. Evidence of relevance, never of identity: callers must present
    #         even a single hit as a candidate.
    # ------------------------------------------------------------------
    found = search_keywords(conn, config, nodes, q, aliases_by_node)
    return MatchResult(
        query=q,
        tier=5 if found.nodes else 0,
        matches=found.nodes,
        partial_fallback=found.partial and bool(found.nodes),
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
    uses = production_use_counts(ctx.conn, load_all_nodes(ctx.conn))
    total = len(match_result.matches)
    shown = match_result.matches[:MAX_CANDIDATES]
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
    if node.kind in ("function", "method", "class", "type", "port", "const", "http"):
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
    result.data["query"] = query
    result.data["matched_tier"] = match_result.tier
    return result
