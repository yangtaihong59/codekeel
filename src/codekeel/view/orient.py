"""5-tier strict ordered target resolution and `orient` entrypoint (Section 5.2)."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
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
    render_l1,
    render_l2,
    render_l3,
    render_l4,
)

MAX_CANDIDATES = 8

_PATH_LINE_RE = re.compile(r"^(.+):(\d+)$")

_KIND_LABEL: dict[str, str] = {
    "zone": "L1 大区",
    "subsystem": "L2 子系统",
    "file": "L3 文件",
    "class": "L4 类",
    "function": "L4 函数",
    "method": "L4 方法",
    "http": "L4 接口",
    "object": "L2 对象",
}

_KIND_SORT_RANK: dict[str, int] = {
    "subsystem": 0,
    "file": 1,
    "class": 2,
    "function": 3,
    "method": 4,
    "http": 5,
    "zone": 6,
    "object": 7,
}


@dataclass(frozen=True)
class MatchResult:
    query: str
    tier: int  # 1..5, or 0 if not found
    matches: tuple[NodeRecord, ...]


def _qualname(node: NodeRecord) -> str:
    if "::" in node.id:
        return node.id.split("::", 1)[1]
    return node.name


def _incoming_use_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in conn.execute("SELECT dst, COUNT(*) AS cnt FROM edges GROUP BY dst").fetchall():
        counts[row["dst"]] = int(row["cnt"])
    return counts


def _rank_matches(
    conn: sqlite3.Connection,
    matches: list[NodeRecord],
) -> tuple[NodeRecord, ...]:
    use_counts = _incoming_use_counts(conn)
    dedup: dict[str, NodeRecord] = {}
    for n in matches:
        dedup[n.id] = n
    ordered = sorted(
        dedup.values(),
        key=lambda n: (
            -n.is_public,
            -use_counts.get(n.id, 0),
            _KIND_SORT_RANK.get(n.kind, 9),
            n.id,
        ),
    )
    return tuple(ordered)


def resolve_target(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    query: str,
) -> MatchResult:
    """Resolve `query` using Section 5.2 strict 5-tier ordered matching.

    Stops at the FIRST tier that produces >= 1 match. Never guesses when > 1 match occurs.
    """
    q = query.strip()
    if not q:
        return MatchResult(query=query, tier=0, matches=())

    nodes = load_all_nodes(conn)
    norm_q = normalize_rel_path(q)

    # ------------------------------------------------------------------
    # Tier 1: Exact node ID (`path::QualName`, `zone:...`, `object:...`, `http:...`),
    #         `path:line` (enclosing function/class at line, else file),
    #         or exact normalized file path.
    # ------------------------------------------------------------------
    tier1: list[NodeRecord] = []

    if "::" in q or q.startswith(("zone:", "object:", "http:")):
        if q in nodes:
            tier1.append(nodes[q])
        else:
            # Also try normalizing leading ./ before ::
            if "::" in q:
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
                    and n.kind in ("function", "method", "class")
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
        return MatchResult(query=q, tier=1, matches=_rank_matches(conn, tier1))

    # ------------------------------------------------------------------
    # Tier 2: Exact function/class/method name (or qualname) OR exact subsystem name
    # ------------------------------------------------------------------
    tier2: list[NodeRecord] = []
    for n in nodes.values():
        if n.kind in ("function", "method", "class"):
            if n.name == q or _qualname(n) == q:
                tier2.append(n)
        elif n.kind == "subsystem" and (n.id == q or n.name == q):
            tier2.append(n)

    if tier2:
        return MatchResult(query=q, tier=2, matches=_rank_matches(conn, tier2))

    # ------------------------------------------------------------------
    # Tier 3: Registered `home` concept or `objects` name/alias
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

    if tier3:
        return MatchResult(query=q, tier=3, matches=_rank_matches(conn, tier3))

    # ------------------------------------------------------------------
    # Tier 4: Name prefix (symbols & subsystems)
    # ------------------------------------------------------------------
    tier4: list[NodeRecord] = []
    for n in nodes.values():
        if n.kind in ("function", "method", "class"):
            if n.name.lower().startswith(q_lower) or _qualname(n).lower().startswith(q_lower):
                tier4.append(n)
        elif n.kind == "subsystem" and (
            n.id.lower().startswith(q_lower) or n.name.lower().startswith(q_lower)
        ):
            tier4.append(n)

    if tier4:
        return MatchResult(query=q, tier=4, matches=_rank_matches(conn, tier4))

    # ------------------------------------------------------------------
    # Tier 5: Multi-keyword substring match across symbol name, first-line summary,
    #         and subsystem claim (every whitespace-separated keyword must match;
    #         direct substring for Chinese).
    # ------------------------------------------------------------------
    tokens = [tok.lower() for tok in q.split() if tok]
    tier5: list[NodeRecord] = []
    if tokens:
        for n in nodes.values():
            if n.kind in ("function", "method", "class"):
                haystack = f"{n.name} {_qualname(n)} {n.summary}".lower()
                if all(tok in haystack for tok in tokens):
                    tier5.append(n)
            elif n.kind == "subsystem":
                sub_cfg = config.subsystems.get(n.id)
                claim = sub_cfg.claim if sub_cfg else n.summary
                homes = " ".join(sub_cfg.home) if sub_cfg else ""
                haystack = f"{n.id} {n.name} {claim} {homes}".lower()
                if all(tok in haystack for tok in tokens):
                    tier5.append(n)

    if tier5:
        return MatchResult(query=q, tier=5, matches=_rank_matches(conn, tier5))

    return MatchResult(query=q, tier=0, matches=())


def render_not_found(ctx: IndexContext, query: str) -> QueryResult:
    """Render structured not-found response."""
    lines: list[str] = []
    if ctx.stale_warning:
        lines.append(ctx.stale_warning)
    lines.extend(
        [
            SOURCE_DATA_NOTICE,
            f"未找到匹配目标：{query}",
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
        cand_lines.append(f"  {n.id}   ({kind_label})   {sub_part}{summary}")
        cand_data.append(
            {
                "id": n.id,
                "name": n.name,
                "kind": n.kind,
                "level_label": kind_label,
                "subsystem": sub_id,
                "path": n.path,
                "line_start": n.line_start,
                "summary": summary,
            }
        )

    prefix_lines: list[str] = []
    if ctx.stale_warning:
        prefix_lines.append(ctx.stale_warning)
    prefix_lines.append(SOURCE_DATA_NOTICE)
    prefix_lines.append(
        f"目标「{match_result.query}」存在多个候选（共 {total} 个，匹配层级 T{match_result.tier}），请指定精确目标："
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

    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["candidates"],
        prefix_lines=prefix_lines,
        sections=[
            TruncatableSection(
                key="candidates",
                header="",
                items=cand_lines,
                follow_up=f"{command_hint} <完整ID>",
                priority=1,
                item_unit="个候选",
            )
        ],
        suffix_lines=suffix_lines,
    )

    total_omitted = omitted + fitted.omitted_counts.get("candidates", 0)
    data: dict[str, Any] = {
        "status": "ambiguous",
        "query": match_result.query,
        "matched_tier": match_result.tier,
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
    if node.kind in ("function", "method", "class", "http"):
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
    if len(match_result.matches) > 1:
        return render_candidates(ctx, match_result, command_hint="codekeel orient")

    node = match_result.matches[0]
    result = render_node_card(ctx, node)
    result.data["query"] = query
    result.data["matched_tier"] = match_result.tier
    return result
