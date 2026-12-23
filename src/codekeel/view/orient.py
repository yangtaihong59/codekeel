"""5-tier strict ordered target resolution and `orient` entrypoint (Section 5.2)."""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass
from pathlib import PurePosixPath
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

MAX_CANDIDATES = 8

_PATH_LINE_RE = re.compile(r"^(.+):(\d+)$")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TERM_SPLIT_RE = re.compile(r"[\s/\\:;,()\[\]{}'\"`<>|+=*!?]+")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "the", "of", "in", "for", "to", "with", "and", "or", "is", "are",
        "was", "were", "be", "been", "from", "by", "on", "as", "at", "that", "this",
        "it", "its", "when", "not", "no", "all", "any", "only", "into", "if", "else",
        "then", "than", "also", "must", "should", "can", "will", "has", "have", "had",
        "do", "does", "did", "but", "so", "per", "via", "new", "old", "same", "other",
        "both", "each", "every", "some", "still", "more", "most", "such", "use", "used",
    }
)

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

_KIND_SORT_RANK: dict[str, int] = {
    "subsystem": 0,
    "file": 1,
    "class": 2,
    "port": 2,
    "type": 2,
    "function": 3,
    "const": 3,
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
    partial_fallback: bool = False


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
    *,
    prefer_non_test: bool = False,
) -> tuple[NodeRecord, ...]:
    use_counts = _incoming_use_counts(conn)
    dedup: dict[str, NodeRecord] = {}
    for n in matches:
        dedup[n.id] = n
    ordered = sorted(
        dedup.values(),
        key=lambda n: (
            1 if (prefer_non_test and is_test_file(n.path)) else 0,
            -n.is_public,
            -use_counts.get(n.id, 0),
            _KIND_SORT_RANK.get(n.kind, 9),
            n.id,
        ),
    )
    return tuple(ordered)


def _singularize(tok: str) -> str:
    """Light ASCII plural stemmer (e.g. packs -> pack, entries -> entry, routes -> route)."""
    if not tok.isascii() or len(tok) < 5:
        return tok
    if tok.endswith("ies") and len(tok) >= 5:
        return tok[:-3] + "y"
    if tok.endswith(("sses", "shes", "ches", "xes", "zes")) and len(tok) >= 6:
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def _extract_query_concepts(query: str) -> list[tuple[str, ...]]:
    """Extract normalized concept groups from `query` for fallback keyword search.

    Each concept is a tuple of equivalent surface forms (e.g. `("packs", "pack")`).
    Hyphenated/underscored identifiers also emit their constituent non-stopword pieces.
    """
    raw_chunks = [c for c in _TERM_SPLIT_RE.split(query.strip()) if c]
    seen: set[str] = set()
    concepts: list[tuple[str, ...]] = []

    def _add(term: str) -> None:
        t = term.lower().strip("-_.")
        if not t or t in _STOPWORDS:
            return
        if t.isascii() and len(t) <= 1:
            return
        stem = _singularize(t)
        key = stem
        if key in seen:
            return
        seen.add(key)
        forms = tuple(dict.fromkeys((t, stem)))
        concepts.append(forms)

    for chunk in raw_chunks:
        low = chunk.lower().strip("-_.")
        if not low:
            continue
        if "-" in low or "_" in low or _CAMEL_BOUNDARY_RE.search(chunk):
            # Split compound identifier into parts; also keep full snake_case if useful
            parts = re.split(r"[-_.]+", _CAMEL_BOUNDARY_RE.sub(" ", chunk))
            sub_parts = [p.strip().lower() for part in parts for p in part.split() if p.strip()]
            meaningful = [p for p in sub_parts if p not in _STOPWORDS and (not p.isascii() or len(p) > 1)]
            if len(meaningful) >= 2:
                for p in meaningful:
                    _add(p)
            else:
                _add(low)
        else:
            _add(low)

    return concepts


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


def _file_child_symbol_names(
    nodes: dict[str, NodeRecord],
    aliases_by_node: dict[str, list[str]],
) -> dict[str, str]:
    by_file: dict[str, list[str]] = {}
    for n in nodes.values():
        if n.kind in ("function", "class", "method", "const", "type", "port") and n.path:
            by_file.setdefault(n.path, []).append(n.name)
            if n.id in aliases_by_node:
                by_file[n.path].extend(aliases_by_node[n.id])
    return {p: " ".join(names) for p, names in by_file.items()}


def _node_search_fields(
    n: NodeRecord,
    config: CodeKeelConfig,
    file_syms: dict[str, str],
    aliases_by_node: dict[str, list[str]],
) -> tuple[str, str, str]:
    """Return `(primary_name_text, path_text, detail_text)` all lowercased for search."""
    alias_txt = " ".join(aliases_by_node.get(n.id, ()))
    if n.kind in ("function", "method", "class", "const", "type", "port", "http"):
        primary = f"{n.name} {_qualname(n)} {alias_txt}".lower()
        path_txt = n.path.lower()
        detail = f"{n.signature} {n.summary}".lower()
        return primary, path_txt, detail
    if n.kind == "file":
        stem = PurePosixPath(n.path).stem.lower()
        primary = f"{stem} {PurePosixPath(n.path).name.lower()} {alias_txt.lower()}"
        path_txt = n.path.lower()
        detail = f"{n.summary} {file_syms.get(n.path, '')}".lower()
        return primary, path_txt, detail
    if n.kind == "subsystem":
        sub_cfg = config.subsystems.get(n.id)
        claim = sub_cfg.claim if sub_cfg else n.summary
        homes = " ".join(sub_cfg.home) if sub_cfg else ""
        primary = f"{n.id} {n.name} {homes}".lower()
        path_txt = " ".join(sub_cfg.paths).lower() if sub_cfg else ""
        detail = claim.lower()
        return primary, path_txt, detail
    return "", "", ""


def _partial_keyword_fallback(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    nodes: dict[str, NodeRecord],
    query: str,
    file_syms: dict[str, str],
    aliases_by_node: dict[str, list[str]],
) -> tuple[NodeRecord, ...]:
    """IDF-weighted partial-keyword fallback when strict Tier-5 AND yields 0 matches.

    Requires >= 2 distinct query concepts to match every returned candidate so single-word
    noise or 2-word queries with one non-existent term still return `not_found`.
    """
    concepts = _extract_query_concepts(query)
    if len(concepts) < 2:
        return ()

    query_mentions_test = any(
        any("test" in form for form in forms) for forms in concepts
    )
    searchable = [
        n
        for n in nodes.values()
        if n.kind in ("file", "subsystem", "class", "type", "port", "function", "method", "const", "http")
    ]
    if not searchable:
        return ()

    fields_by_id: dict[str, tuple[str, str, str]] = {}
    doc_freq = [0] * len(concepts)
    for n in searchable:
        primary, path_txt, detail = _node_search_fields(n, config, file_syms, aliases_by_node)
        fields_by_id[n.id] = (primary, path_txt, detail)
        combined = f"{primary} {path_txt} {detail}"
        for idx, forms in enumerate(concepts):
            if any(f in combined for f in forms):
                doc_freq[idx] += 1

    total_docs = len(searchable) + 1
    idf = [
        math.log(total_docs / (1 + df)) + 0.5 if df > 0 else 0.0
        for df in doc_freq
    ]

    min_hits = max(2, math.ceil(len(concepts) * 0.35))
    # Cap min_hits at 3 for very long natural-language prompts so relevant files still surface.
    min_hits = min(min_hits, 3, len(concepts))

    use_counts = _incoming_use_counts(conn)
    scored: list[tuple[float, int, int, int, int, str, NodeRecord]] = []
    for n in searchable:
        primary, path_txt, detail = fields_by_id[n.id]
        hits = 0
        score = 0.0
        primary_hits = 0
        for idx, forms in enumerate(concepts):
            if idf[idx] <= 0.0:
                continue
            in_primary = any(f in primary for f in forms)
            in_path = any(f in path_txt for f in forms)
            in_detail = any(f in detail for f in forms)
            if in_primary or in_path or in_detail:
                hits += 1
                w = idf[idx]
                if in_primary:
                    score += 3.0 * w
                    primary_hits += 1
                elif in_path:
                    score += 2.0 * w
                else:
                    score += 1.2 * w
        if hits < min_hits:
            continue
        is_test = is_test_file(n.path)
        if is_test and not query_mentions_test:
            score *= 0.45
        if n.kind == "file":
            score *= 1.05  # mild boost for file-level entrypoints in broad topic queries
        scored.append(
            (
                -score,
                -hits,
                -primary_hits,
                1 if (is_test and not query_mentions_test) else 0,
                -use_counts.get(n.id, 0),
                n.id,
                n,
            )
        )

    if not scored:
        return ()

    scored.sort()
    # Keep diversity: at most 2 entries per file path so top-8 spans distinct candidate files.
    per_path: dict[str, int] = {}
    selected: list[NodeRecord] = []
    overflow: list[NodeRecord] = []
    for item in scored:
        node = item[-1]
        key = node.path or node.id
        cnt = per_path.get(key, 0)
        if cnt < 2:
            per_path[key] = cnt + 1
            selected.append(node)
        else:
            overflow.append(node)
    selected.extend(overflow)
    return tuple(selected)


def _row_to_node(row: sqlite3.Row) -> NodeRecord:
    return NodeRecord(
        id=row["id"],
        parent=row["parent"],
        level=int(row["level"]),
        kind=row["kind"],
        lang=row["lang"],
        path=row["path"],
        line_start=int(row["line_start"]),
        line_end=int(row["line_end"]),
        name=row["name"],
        signature=row["signature"],
        is_public=int(row["is_public"]),
        is_planned=int(row["is_planned"]),
        summary=row["summary"],
        summary_source=row["summary_source"],
    )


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


def _fast_resolve_tier1_tier2(
    conn: sqlite3.Connection,
    q: str,
    norm_q: str,
) -> MatchResult | None:
    """Fast SQLite-indexed Tier 1 & Tier 2 resolution (avoids full-table scan on large repos)."""
    # Tier 1a: Exact node ID
    tier1: list[NodeRecord] = []
    if "::" in q or q.startswith(("zone:", "object:", "http:", "wsf_type:", "wsf_script:")):
        row = conn.execute("SELECT * FROM nodes WHERE id = ?", (q,)).fetchone()
        if row is not None:
            tier1.append(_row_to_node(row))
        elif "::" in q:
            left, right = q.split("::", 1)
            norm_id = f"{normalize_rel_path(left)}::{right}"
            row2 = conn.execute("SELECT * FROM nodes WHERE id = ?", (norm_id,)).fetchone()
            if row2 is not None:
                tier1.append(_row_to_node(row2))

    # Tier 1b: `path:line`
    if not tier1:
        pl_match = _PATH_LINE_RE.match(q)
        if pl_match:
            cand_path = normalize_rel_path(pl_match.group(1))
            line_no = int(pl_match.group(2))
            frow = conn.execute(
                "SELECT * FROM nodes WHERE id = ? AND kind = 'file'", (cand_path,)
            ).fetchone()
            if frow is not None:
                enc_rows = conn.execute(
                    """
                    SELECT * FROM nodes
                    WHERE path = ? AND kind IN ('function', 'method', 'class', 'const')
                      AND line_start <= ? AND line_end >= ?
                    """,
                    (cand_path, line_no, line_no),
                ).fetchall()
                if enc_rows:
                    enclosing = [_row_to_node(r) for r in enc_rows]
                    best = min(
                        enclosing,
                        key=lambda n: (n.line_end - n.line_start, -n.level, -n.line_start, n.id),
                    )
                    tier1.append(best)
                else:
                    tier1.append(_row_to_node(frow))

    # Tier 1c: Exact normalized file path
    if not tier1:
        frow = conn.execute(
            "SELECT * FROM nodes WHERE id = ? AND kind = 'file'", (norm_q,)
        ).fetchone()
        if frow is not None:
            tier1.append(_row_to_node(frow))

    if tier1:
        return MatchResult(query=q, tier=1, matches=_rank_matches(conn, tier1))

    # Tier 2: Exact symbol/type/port/const/bridge name or qualname OR exact subsystem name
    tier2: list[NodeRecord] = []
    seen_ids: set[str] = set()
    q_cpp_dot = q.replace("::", ".") if "::" in q else None

    for row in conn.execute("SELECT * FROM nodes WHERE name = ?", (q,)).fetchall():
        n = _row_to_node(row)
        if n.kind in ("function", "method", "class", "type", "port", "const", "wsf_type", "wsf_script", "subsystem"):
            tier2.append(n)
            seen_ids.add(n.id)

    if not tier2:
        sub_row = conn.execute(
            "SELECT * FROM nodes WHERE id = ? AND kind = 'subsystem'", (q,)
        ).fetchone()
        if sub_row is not None:
            n = _row_to_node(sub_row)
            tier2.append(n)
            seen_ids.add(n.id)

    # Qualname lookup (`Cls.method` or C++ `Cls::method`) via indexed `name` on trailing segment
    if "." in q or "::" in q:
        tail = (q_cpp_dot or q).rsplit(".", 1)[-1]
        for row in conn.execute("SELECT * FROM nodes WHERE name = ?", (tail,)).fetchall():
            n = _row_to_node(row)
            if n.id in seen_ids:
                continue
            if n.kind not in ("function", "method", "class", "type", "port", "const", "wsf_type", "wsf_script"):
                continue
            qn = _qualname(n)
            if (
                qn == q
                or (q_cpp_dot is not None and (qn == q_cpp_dot or qn.endswith(f"::{q_cpp_dot}")))
            ):
                tier2.append(n)
                seen_ids.add(n.id)

    if tier2:
        tier2 = _filter_cpp_ctor_shadowing(tier2, q)
        return MatchResult(
            query=q,
            tier=2,
            matches=_rank_matches(conn, tier2, prefer_non_test="test" not in q.lower()),
        )
    return None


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

    norm_q = normalize_rel_path(q)
    fast = _fast_resolve_tier1_tier2(conn, q, norm_q)
    if fast is not None:
        return fast

    nodes = load_all_nodes(conn)
    aliases_by_node, nodes_by_alias = _load_registered_aliases(conn)

    # ------------------------------------------------------------------
    # Tier 1: Exact node ID (`path::QualName`, `zone:...`, `object:...`, `http:...`),
    #         `path:line` (enclosing function/class at line, else file),
    #         or exact normalized file path.
    # ------------------------------------------------------------------
    tier1: list[NodeRecord] = []

    if "::" in q or q.startswith(("zone:", "object:", "http:", "wsf_type:", "wsf_script:")):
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
        return MatchResult(query=q, tier=1, matches=_rank_matches(conn, tier1))

    # ------------------------------------------------------------------
    # Tier 2: Exact symbol/type/port/const/bridge name (or qualname) OR exact subsystem name
    # ------------------------------------------------------------------
    tier2: list[NodeRecord] = []
    q_cpp_dot = q.replace("::", ".") if "::" in q else None
    for n in nodes.values():
        if n.kind in ("function", "method", "class", "type", "port", "const", "wsf_type", "wsf_script"):
            qn = _qualname(n)
            if (
                n.name == q
                or qn == q
                or (q_cpp_dot is not None and (qn == q_cpp_dot or qn.endswith(f"::{q_cpp_dot}")))
            ):
                tier2.append(n)
        elif n.kind == "subsystem" and (n.id == q or n.name == q):
            tier2.append(n)

    if tier2:
        return MatchResult(query=q, tier=2, matches=_rank_matches(conn, tier2, prefer_non_test="test" not in q.lower()))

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
            matches=_rank_matches(conn, tier3, prefer_non_test="test" not in q_lower),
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

    if tier4:
        return MatchResult(query=q, tier=4, matches=_rank_matches(conn, tier4, prefer_non_test="test" not in q_lower))

    # ------------------------------------------------------------------
    # Tier 5a: Strict multi-keyword AND across symbol name/path/signature/summary/aliases,
    #          file path/summary/symbol names, and subsystem id/claim/home
    #          (every whitespace-separated keyword must match; direct substring for Chinese).
    # ------------------------------------------------------------------
    tokens = [tok.lower() for tok in q.split() if tok]
    file_syms = _file_child_symbol_names(nodes, aliases_by_node)
    prefer_non_test = "test" not in q_lower
    tier5: list[NodeRecord] = []
    if tokens:
        for n in nodes.values():
            if n.kind in (
                "function",
                "method",
                "class",
                "type",
                "port",
                "const",
                "http",
                "wsf_type",
                "wsf_script",
                "file",
                "subsystem",
            ):
                primary, path_txt, detail = _node_search_fields(n, config, file_syms, aliases_by_node)
                haystack = f"{primary} {path_txt} {detail}"
                if all(tok in haystack or _singularize(tok) in haystack for tok in tokens):
                    tier5.append(n)

    if tier5:
        return MatchResult(
            query=q,
            tier=5,
            matches=_rank_matches(conn, tier5, prefer_non_test=prefer_non_test),
        )

    # ------------------------------------------------------------------
    # Tier 5b: Ranked partial-keyword fallback for multi-term natural queries (>= 2
    #          distinct concepts matched). Always returns candidates (never guesses).
    # ------------------------------------------------------------------
    partial = _partial_keyword_fallback(conn, config, nodes, q, file_syms, aliases_by_node)
    if partial:
        return MatchResult(query=q, tier=5, matches=partial, partial_fallback=True)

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
        if n.kind in ("function", "method", "class", "const") and n.line_start > 0:
            loc_part = f" L{n.line_start}-{n.line_end}"
        elif n.kind == "file" and n.line_end > 0:
            loc_part = f" ({n.line_end}行)"
        else:
            loc_part = ""
        if n.kind == "const" and n.signature and summary == "无备注":
            summary = format_summary(n.signature, max_bytes=120)
        cand_lines.append(f"  {n.id}{loc_part}   ({kind_label})   {sub_part}{summary}")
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
            }
        )

    prefix_lines: list[str] = []
    if ctx.stale_warning:
        prefix_lines.append(ctx.stale_warning)
    prefix_lines.append(SOURCE_DATA_NOTICE)
    partial_note = "，部分关键词匹配" if match_result.partial_fallback else ""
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
    if len(match_result.matches) > 1 or match_result.partial_fallback:
        return render_candidates(ctx, match_result, command_hint="codekeel orient")

    node = match_result.matches[0]
    result = render_node_card(ctx, node)
    result.data["query"] = query
    result.data["matched_tier"] = match_result.tier
    return result
