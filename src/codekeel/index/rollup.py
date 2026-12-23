"""Five-level edge rollup, drill-down, and edge conservation verifier (Section 2.1-2.2)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from codekeel.index.schema import NodeRecord, row_to_node

CONFIDENCE_KEYS: tuple[str, str, str] = ("确定", "推断", "声明")


@dataclass(frozen=True)
class RolledEdge:
    src: str
    dst: str
    width: int
    raw_count: int
    by_kind: dict[str, int]
    by_confidence: dict[str, int]


@dataclass(frozen=True)
class RollupResult:
    level: int
    cross_edges: tuple[RolledEdge, ...]
    intra_counts: dict[str, int]
    total_cross_raw: int
    total_intra_raw: int
    total_edges: int


@dataclass(frozen=True)
class DrillDownEdge:
    src: str
    dst: str
    kind: str
    confidence: str
    path: str
    line: int
    via: str


def build_parent_map(conn: sqlite3.Connection) -> tuple[dict[str, str | None], dict[str, int]]:
    """Return (parent_by_id, level_by_id) maps from the nodes table."""
    parents: dict[str, str | None] = {}
    levels: dict[str, int] = {}
    for row in conn.execute("SELECT id, parent, level FROM nodes").fetchall():
        node_id = row[0]
        parents[node_id] = row[1]
        levels[node_id] = int(row[2])
    return parents, levels


def ancestor_at_level(
    node_id: str,
    level: int,
    parents: dict[str, str | None],
    levels: dict[str, int],
) -> str:
    """Project `node_id` up to its ancestor at `level` (or itself if already at/above `level`)."""
    if node_id not in levels:
        raise KeyError(f"Node not found in index: {node_id!r}")
    cur = node_id
    while levels[cur] > level:
        parent = parents.get(cur)
        if parent is None:
            break
        cur = parent
    return cur


class NodeLookup:
    """Reads single nodes and their ancestors on demand, for answers that touch few of many nodes."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._nodes: dict[str, NodeRecord | None] = {}

    def get(self, node_id: str) -> NodeRecord | None:
        if node_id not in self._nodes:
            row = self.conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
            self._nodes[node_id] = row_to_node(row) if row is not None else None
        return self._nodes[node_id]

    def ancestor(self, node_id: str, level: int) -> str:
        """Like `ancestor_at_level`; `node_id` must exist."""
        node = self.get(node_id)
        if node is None:
            raise KeyError(f"Node not found in index: {node_id!r}")
        while node.level > level and node.parent and (parent := self.get(node.parent)) is not None:
            node = parent
        return node.id

    def descendants(self, node_id: str) -> set[str]:
        """`node_id` itself and everything below it."""
        rows = self.conn.execute(
            """
            WITH RECURSIVE below(id) AS (
                VALUES (?) UNION SELECT n.id FROM nodes n JOIN below b ON n.parent = b.id
            )
            SELECT id FROM below
            """,
            (node_id,),
        )
        return {row[0] for row in rows}


def _is_descendant_or_self(
    node_id: str,
    ancestor_id: str,
    parents: dict[str, str | None],
) -> bool:
    cur: str | None = node_id
    while cur is not None:
        if cur == ancestor_id:
            return True
        cur = parents.get(cur)
    return False


def _aggregate_edges(
    rows: list[tuple[str, str, str, str]],
    level: int,
    parents: dict[str, str | None],
    levels: dict[str, int],
) -> RollupResult:
    pairs: dict[tuple[str, str], set[tuple[str, str]]] = {}
    raw_counts: dict[tuple[str, str], int] = {}
    by_kind: dict[tuple[str, str], dict[str, int]] = {}
    by_conf: dict[tuple[str, str], dict[str, int]] = {}
    intra_counts: dict[str, int] = {}

    for src, dst, kind, confidence in rows:
        a = ancestor_at_level(src, level, parents, levels)
        b = ancestor_at_level(dst, level, parents, levels)
        if a == b:
            intra_counts[a] = intra_counts.get(a, 0) + 1
            continue

        key = (a, b)
        if key not in pairs:
            pairs[key] = set()
            raw_counts[key] = 0
            by_kind[key] = {}
            by_conf[key] = {k: 0 for k in CONFIDENCE_KEYS}

        pairs[key].add((src, dst))
        raw_counts[key] += 1
        by_kind[key][kind] = by_kind[key].get(kind, 0) + 1
        by_conf[key][confidence] = by_conf[key].get(confidence, 0) + 1

    rolled = [
        RolledEdge(
            src=src_a,
            dst=dst_b,
            width=len(pairs[(src_a, dst_b)]),
            raw_count=raw_counts[(src_a, dst_b)],
            by_kind=dict(sorted(by_kind[(src_a, dst_b)].items())),
            by_confidence=dict(by_conf[(src_a, dst_b)]),
        )
        for src_a, dst_b in pairs
    ]
    rolled.sort(key=lambda e: (-e.width, -e.raw_count, e.src, e.dst))

    total_cross = sum(e.raw_count for e in rolled)
    total_intra = sum(intra_counts.values())
    return RollupResult(
        level=level,
        cross_edges=tuple(rolled),
        intra_counts=dict(sorted(intra_counts.items())),
        total_cross_raw=total_cross,
        total_intra_raw=total_intra,
        total_edges=len(rows),
    )


def rollup_edges(
    conn: sqlite3.Connection,
    level: int,
    *,
    scope_node: str | None = None,
    internal_only: bool = False,
) -> RollupResult:
    """Aggregate all bottom-level edges to `level` in {0, 1, 2, 3, 4}."""
    if level not in (0, 1, 2, 3, 4):
        raise ValueError(f"level must be in 0..4, got {level!r}")

    parents, levels = build_parent_map(conn)
    all_rows = [
        (r[0], r[1], r[2], r[3])
        for r in conn.execute("SELECT src, dst, kind, confidence FROM edges").fetchall()
    ]

    if scope_node is not None:
        if scope_node not in levels:
            raise KeyError(f"Scope node not found in index: {scope_node!r}")
        filtered: list[tuple[str, str, str, str]] = []
        for src, dst, kind, conf in all_rows:
            src_in = _is_descendant_or_self(src, scope_node, parents)
            dst_in = _is_descendant_or_self(dst, scope_node, parents)
            if internal_only:
                if src_in and dst_in:
                    filtered.append((src, dst, kind, conf))
            elif src_in or dst_in:
                filtered.append((src, dst, kind, conf))
        all_rows = filtered

    return _aggregate_edges(all_rows, level, parents, levels)


def drill_down_raw(
    conn: sqlite3.Connection,
    src_ancestor: str,
    dst_ancestor: str,
    from_level: int,
) -> tuple[DrillDownEdge, ...]:
    """Return every underlying bottom-level edge contributing to `src_ancestor -> dst_ancestor` at `from_level`."""
    if from_level not in (0, 1, 2, 3, 4):
        raise ValueError(f"from_level must be in 0..4, got {from_level!r}")

    parents, levels = build_parent_map(conn)
    matched: list[DrillDownEdge] = []
    for row in conn.execute(
        "SELECT src, dst, kind, confidence, path, line, via FROM edges"
    ).fetchall():
        src, dst, kind, conf, path, line, via = row
        if (
            ancestor_at_level(src, from_level, parents, levels) == src_ancestor
            and ancestor_at_level(dst, from_level, parents, levels) == dst_ancestor
        ):
            matched.append(
                DrillDownEdge(
                    src=src,
                    dst=dst,
                    kind=kind,
                    confidence=conf,
                    path=path,
                    line=int(line),
                    via=via,
                )
            )
    matched.sort(key=lambda e: (e.path, e.line, e.src, e.dst, e.kind))
    return tuple(matched)


def drill_down_between(
    conn: sqlite3.Connection,
    src_ancestor: str,
    dst_ancestor: str,
) -> tuple[DrillDownEdge, ...]:
    """列出两个节点之间的全部底层连接；两端可以处在不同层级。"""
    parents, _ = build_parent_map(conn)
    matched = [
        DrillDownEdge(src=src, dst=dst, kind=kind, confidence=conf, path=path, line=int(line), via=via)
        for src, dst, kind, conf, path, line, via in conn.execute(
            "SELECT src, dst, kind, confidence, path, line, via FROM edges"
        )
        if _is_descendant_or_self(src, src_ancestor, parents)
        and _is_descendant_or_self(dst, dst_ancestor, parents)
    ]
    return tuple(sorted(matched, key=lambda e: (e.path, e.line, e.src, e.dst, e.kind)))


def drill_down(
    conn: sqlite3.Connection,
    src_ancestor: str,
    dst_ancestor: str,
    from_level: int,
    to_level: int | None = None,
) -> tuple[RolledEdge, ...] | tuple[DrillDownEdge, ...]:
    """Expand a rolled-up connection `src_ancestor -> dst_ancestor` from `from_level` down to `to_level`.

    When `to_level >= 4` (or `from_level == 3` with default `to_level`), returns exact `DrillDownEdge`s
    with file:line coordinates; otherwise returns `RolledEdge`s aggregated at `to_level`.
    """
    target_level = from_level + 1 if to_level is None else to_level
    if target_level <= from_level or target_level > 4:
        raise ValueError(
            f"to_level must satisfy from_level < to_level <= 4 (got from_level={from_level}, to_level={target_level})"
        )

    raw_edges = drill_down_raw(conn, src_ancestor, dst_ancestor, from_level)
    if target_level >= 4:
        return raw_edges

    parents, levels = build_parent_map(conn)
    rows = [(e.src, e.dst, e.kind, e.confidence) for e in raw_edges]
    return _aggregate_edges(rows, target_level, parents, levels).cross_edges


def verify_edge_conservation(conn: sqlite3.Connection) -> dict[int, tuple[int, int, int]]:
    """Assert Section 2.1 edge conservation across L0, L1, L2, L3.

    Verifies every edge endpoint exists in `nodes` and that for each level L in {0, 1, 2, 3},
    `sum(cross_node raw_count) + sum(intra_node raw_count) == total_bottom_edges`.

    Returns `{level: (total_cross_raw, total_intra_raw, total_edges)}`.
    """
    parents, levels = build_parent_map(conn)
    rows = [
        (r[0], r[1], r[2], r[3])
        for r in conn.execute("SELECT src, dst, kind, confidence FROM edges").fetchall()
    ]
    total = len(rows)

    for src, dst, _, _ in rows:
        if src not in levels:
            raise AssertionError(f"Orphaned edge src not in nodes: {src!r}")
        if dst not in levels:
            raise AssertionError(f"Orphaned edge dst not in nodes: {dst!r}")

    summary: dict[int, tuple[int, int, int]] = {}
    for level in (0, 1, 2, 3):
        result = _aggregate_edges(rows, level, parents, levels)
        if result.total_cross_raw + result.total_intra_raw != total:
            raise AssertionError(
                f"Edge conservation violated at L{level}: "
                f"cross({result.total_cross_raw}) + intra({result.total_intra_raw}) != total({total})"
            )
        summary[level] = (result.total_cross_raw, result.total_intra_raw, total)
    return summary
