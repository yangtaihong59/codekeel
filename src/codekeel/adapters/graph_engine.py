"""Mount Slot A: `rustworkx` high-performance graph kernel for architectural analysis.

Powers five core graph capabilities:
1. Strongly Connected Components (`rustworkx.strongly_connected_components`)
2. Minimum Feedback Arc Set (`minimum_feedback_arc_set`) — exact branch-and-bound for SCCs <= 12
   nodes via `rustworkx.digraph_find_cycle`, Eades-Lin-Smyth greedy + minimal pruning for larger SCCs.
3. Lengauer-Tarjan Dominator Tree & Encapsulation Bypass Analysis (`rustworkx.immediate_dominators`).
4. Personalized PageRank (`rustworkx.pagerank` with `personalization`) for `orient`.
5. Min-Cut / Connected-Component Auto-Split Advisor (`rustworkx.stoer_wagner_min_cut` &
   `rustworkx.connected_components`) plus `LCOM4` cohesion island extraction.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import rustworkx as rx

VIRTUAL_ROOT = "__codekeel_virtual_entry_root__"
EXACT_MFAS_MAX_NODES = 12
EXACT_MFAS_MAX_EDGES = 64


# ---------------------------------------------------------------------------
# 1. Strongly Connected Components
# ---------------------------------------------------------------------------


def strongly_connected_components(graph: Mapping[str, Iterable[str]]) -> list[list[str]]:
    """Return sorted strongly connected components of size >= 2 using `rustworkx`."""
    all_nodes = sorted(set(graph.keys()) | {dst for dsts in graph.values() for dst in dsts})
    if not all_nodes:
        return []
    digraph: rx.PyDiGraph[str, None] = rx.PyDiGraph()
    idx_of = {node: digraph.add_node(node) for node in all_nodes}
    for src, dsts in graph.items():
        u = idx_of[src]
        for dst in sorted(set(dsts)):
            if dst != src:
                digraph.add_edge(u, idx_of[dst], None)
    sccs = [
        sorted(digraph[i] for i in comp)
        for comp in rx.strongly_connected_components(digraph)
        if len(comp) >= 2
    ]
    sccs.sort(key=tuple)
    return sccs


# ---------------------------------------------------------------------------
# 2. Minimum Feedback Arc Set (MFAS)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeedbackArc:
    src: str
    dst: str
    weight: int


@dataclass(frozen=True)
class FeedbackArcSetResult:
    """Minimum set of edges whose removal turns the directed subgraph into a DAG."""

    edges: tuple[FeedbackArc, ...]
    total_weight: int
    is_exact: bool
    breaks_all_cycles: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "edges": [{"src": e.src, "dst": e.dst, "weight": e.weight} for e in self.edges],
            "total_weight": self.total_weight,
            "edge_count": len(self.edges),
            "is_exact": self.is_exact,
            "breaks_all_cycles": self.breaks_all_cycles,
        }


def _eades_lin_smyth_ordering(
    nodes: list[str],
    weighted_edges: dict[tuple[str, str], int],
) -> list[str]:
    """Weighted Eades-Lin-Smyth (1993) linear arrangement heuristic for feedback arc set."""
    remaining = set(nodes)
    out_w: dict[str, dict[str, int]] = {n: {} for n in nodes}
    in_w: dict[str, dict[str, int]] = {n: {} for n in nodes}
    for (u, v), w in weighted_edges.items():
        if u != v and u in remaining and v in remaining:
            out_w[u][v] = w
            in_w[v][u] = w

    left: list[str] = []
    right: list[str] = []

    def _remove(u: str) -> None:
        remaining.remove(u)
        for v in list(out_w[u]):
            in_w[v].pop(u, None)
        for v in list(in_w[u]):
            out_w[v].pop(u, None)
        out_w[u].clear()
        in_w[u].clear()

    while remaining:
        # Peel sinks first (put on right)
        sinks = sorted(u for u in remaining if not out_w[u])
        if sinks:
            for u in sinks:
                right.append(u)
                _remove(u)
            continue
        # Peel sources (put on left)
        sources = sorted(u for u in remaining if not in_w[u])
        if sources:
            for u in sources:
                left.append(u)
                _remove(u)
            continue
        # Pick node maximizing (out_weight - in_weight), deterministic tie-break
        best = max(
            sorted(remaining),
            key=lambda u: (sum(out_w[u].values()) - sum(in_w[u].values()), -sum(in_w[u].values())),
        )
        left.append(best)
        _remove(best)

    return [*left, *reversed(right)]


def _prune_feedback_set(
    nodes: list[str],
    weighted_edges: dict[tuple[str, str], int],
    removed: set[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    """Greedily restore any removed edge (heaviest first) if the graph stays acyclic."""
    digraph: rx.PyDiGraph[str, int] = rx.PyDiGraph()
    idx_of = {n: digraph.add_node(n) for n in nodes}
    for (u, v), w in sorted(weighted_edges.items()):
        if (u, v) not in removed:
            digraph.add_edge(idx_of[u], idx_of[v], w)

    kept_removed = set(removed)
    for edge in sorted(removed, key=lambda e: (-weighted_edges[e], e)):
        u, v = edge
        eid = digraph.add_edge(idx_of[u], idx_of[v], weighted_edges[edge])
        if rx.is_directed_acyclic_graph(digraph):
            kept_removed.remove(edge)
        else:
            digraph.remove_edge_from_index(eid)
    return tuple(sorted(kept_removed))


def _shortest_cycle_edges(digraph: rx.PyDiGraph[str, int]) -> list[tuple[int, int]]:
    """Find a short directed cycle in `digraph` (BFS from cycle vertices) to minimize branching."""
    seed_cycle = list(rx.digraph_find_cycle(digraph))
    if not seed_cycle:
        return []
    best: list[tuple[int, int]] = seed_cycle
    if len(best) <= 2:
        return best

    # Search shortest cycle through vertices of seed_cycle
    cycle_verts = sorted({u for u, _ in seed_cycle})
    for start in cycle_verts:
        parent: dict[int, int] = {}
        queue: deque[tuple[int, int]] = deque([(start, 0)])
        while queue:
            cur, dist = queue.popleft()
            if dist + 1 >= len(best):
                break
            for nxt in sorted(digraph.successor_indices(cur)):
                if nxt == start:
                    # Reconstruct cycle edges
                    path = [cur]
                    while path[-1] != start:
                        path.append(parent[path[-1]])
                    path.reverse()
                    edges = [(path[i], path[i + 1]) for i in range(len(path) - 1)]
                    edges.append((path[-1], start))
                    if len(edges) < len(best):
                        best = edges
                    queue.clear()
                    break
                if nxt not in parent and nxt != start:
                    parent[nxt] = cur
                    queue.append((nxt, dist + 1))
        if len(best) <= 2:
            break
    return best


def minimum_feedback_arc_set(
    weighted_edges: Mapping[tuple[str, str], int],
    nodes: Sequence[str] | None = None,
) -> FeedbackArcSetResult:
    """Compute a Minimum Feedback Arc Set whose removal turns the graph into a DAG.

    Uses exact branch-and-bound with `rustworkx.digraph_find_cycle` when |V| <= 12 and |E| <= 64,
    and falls back to Eades-Lin-Smyth weighted ordering + minimal pruning for larger graphs.
    """
    clean_edges = {
        (u, v): max(1, int(w))
        for (u, v), w in weighted_edges.items()
        if u != v
    }
    node_set = set(nodes) if nodes is not None else set()
    for u, v in clean_edges:
        node_set.add(u)
        node_set.add(v)
    sorted_nodes = sorted(node_set)

    digraph: rx.PyDiGraph[str, int] = rx.PyDiGraph()
    idx_of = {n: digraph.add_node(n) for n in sorted_nodes}
    for (u, v), w in sorted(clean_edges.items()):
        digraph.add_edge(idx_of[u], idx_of[v], w)

    if not sorted_nodes or rx.is_directed_acyclic_graph(digraph):
        return FeedbackArcSetResult(edges=(), total_weight=0, is_exact=True, breaks_all_cycles=True)

    # Heuristic upper bound (Eades-Lin-Smyth + pruning)
    order = _eades_lin_smyth_ordering(sorted_nodes, clean_edges)
    pos = {n: i for i, n in enumerate(order)}
    heur_removed = {(u, v) for (u, v) in clean_edges if pos[u] > pos[v]}
    pruned_heur = _prune_feedback_set(sorted_nodes, clean_edges, heur_removed)
    best_edges: tuple[tuple[str, str], ...] = pruned_heur
    best_weight = sum(clean_edges[e] for e in best_edges)
    best_count = len(best_edges)

    # Fast exact check for single-edge cut (very common in real architectures, O(|E|*(|V|+|E|)))
    single_cuts: list[tuple[int, tuple[str, str]]] = []
    for (u, v), w in sorted(clean_edges.items(), key=lambda item: (item[1], item[0])):
        if w > best_weight:
            break
        u_idx, v_idx = idx_of[u], idx_of[v]
        digraph.remove_edge(u_idx, v_idx)
        is_dag = rx.is_directed_acyclic_graph(digraph)
        digraph.add_edge(u_idx, v_idx, w)
        if is_dag:
            single_cuts.append((w, (u, v)))
    if single_cuts:
        single_cuts.sort(key=lambda item: (item[0], item[1]))
        w0, e0 = single_cuts[0]
        if (w0, 1, (e0,)) < (best_weight, best_count, best_edges):
            best_weight = w0
            best_count = 1
            best_edges = (e0,)

    is_exact = False
    if len(sorted_nodes) <= EXACT_MFAS_MAX_NODES and len(clean_edges) <= EXACT_MFAS_MAX_EDGES:
        # If best_weight == min edge weight and 1 edge already breaks all cycles, it is provably optimal!
        min_edge_w = min(clean_edges.values())
        if best_count == 1 and best_weight == min_edge_w:
            is_exact = True
        else:
            node_budget = 25_000
            steps = 0
            exhausted = False

            def _bnb(cur_removed: list[tuple[str, str]], cur_w: int) -> None:
                nonlocal best_edges, best_weight, best_count, steps, exhausted
                steps += 1
                if steps > node_budget:
                    exhausted = True
                    return
                if cur_w > best_weight or (cur_w == best_weight and len(cur_removed) >= best_count):
                    return
                cyc = _shortest_cycle_edges(digraph)
                if not cyc:
                    cand = tuple(sorted(cur_removed))
                    if (cur_w, len(cand), cand) < (best_weight, best_count, best_edges):
                        best_weight = cur_w
                        best_count = len(cand)
                        best_edges = cand
                    return

                # Branch on cycle edges lightest first to tighten upper bound immediately
                cyc_named = sorted(
                    ((digraph[u], digraph[v], u, v, clean_edges[(digraph[u], digraph[v])]) for u, v in cyc),
                    key=lambda item: (item[4], item[0], item[1]),
                )
                for src_name, dst_name, u_idx, v_idx, w in cyc_named:
                    next_w = cur_w + w
                    if next_w > best_weight or (next_w == best_weight and len(cur_removed) + 1 >= best_count):
                        continue
                    digraph.remove_edge(u_idx, v_idx)
                    cur_removed.append((src_name, dst_name))
                    _bnb(cur_removed, next_w)
                    cur_removed.pop()
                    digraph.add_edge(u_idx, v_idx, w)
                    if exhausted:
                        return

            _bnb([], 0)
            is_exact = not exhausted

    # Final verification that removing `best_edges` yields a true DAG
    verify: rx.PyDiGraph[str, int] = rx.PyDiGraph()
    v_idx_of = {n: verify.add_node(n) for n in sorted_nodes}
    cut_set = set(best_edges)
    for (u, v), w in clean_edges.items():
        if (u, v) not in cut_set:
            verify.add_edge(v_idx_of[u], v_idx_of[v], w)
    breaks_all = rx.is_directed_acyclic_graph(verify)

    arcs = tuple(
        FeedbackArc(src=u, dst=v, weight=clean_edges[(u, v)])
        for u, v in sorted(best_edges, key=lambda e: (clean_edges[e], e))
    )
    return FeedbackArcSetResult(
        edges=arcs,
        total_weight=sum(a.weight for a in arcs),
        is_exact=is_exact,
        breaks_all_cycles=breaks_all,
    )


# ---------------------------------------------------------------------------
# 3. Lengauer-Tarjan Dominator Tree & Encapsulation Bypass Analysis
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EncapsulationBypass:
    gateway: str
    internal_target: str
    bypass_callers: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gateway": self.gateway,
            "internal_target": self.internal_target,
            "bypass_callers": list(self.bypass_callers),
        }


@dataclass(frozen=True)
class DominatorAnalysis:
    """Lengauer-Tarjan dominator tree & encapsulation findings."""

    entry_nodes: tuple[str, ...]
    immediate_dominators: dict[str, str]  # node -> immediate dominator (excludes VIRTUAL_ROOT)
    dominated_subgraphs: dict[str, tuple[str, ...]]  # gateway -> strictly dominated nodes
    bypasses: tuple[EncapsulationBypass, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_nodes": list(self.entry_nodes),
            "immediate_dominators": dict(self.immediate_dominators),
            "dominated_subgraphs": {k: list(v) for k, v in self.dominated_subgraphs.items()},
            "bypasses": [b.to_dict() for b in self.bypasses],
        }


def _compute_idom_map(
    nodes: Sequence[str],
    edges: Sequence[tuple[str, str]],
    entry_nodes: Sequence[str],
) -> dict[str, str]:
    """Run Lengauer-Tarjan `rustworkx.immediate_dominators` from a virtual super-root."""
    unique_nodes = sorted(set(nodes))
    if not unique_nodes or not entry_nodes:
        return {}
    digraph: rx.PyDiGraph[str, None] = rx.PyDiGraph()
    root_idx = digraph.add_node(VIRTUAL_ROOT)
    idx_of = {n: digraph.add_node(n) for n in unique_nodes}
    seen_entries: set[str] = set()
    for ent in sorted(set(entry_nodes)):
        if ent in idx_of and ent not in seen_entries:
            seen_entries.add(ent)
            digraph.add_edge(root_idx, idx_of[ent], None)
    seen_edges: set[tuple[str, str]] = set()
    for u, v in edges:
        if u != v and u in idx_of and v in idx_of and (u, v) not in seen_edges:
            seen_edges.add((u, v))
            digraph.add_edge(idx_of[u], idx_of[v], None)

    raw_idom = rx.immediate_dominators(digraph, root_idx)
    out: dict[str, str] = {}
    for node_idx, dom_idx in raw_idom.items():
        if node_idx == root_idx:
            continue
        node_name = digraph[node_idx]
        dom_name = digraph[dom_idx]
        if dom_name != VIRTUAL_ROOT:
            out[node_name] = dom_name
    return out


def _dominated_subgraphs_from_idom(idom: Mapping[str, str]) -> dict[str, tuple[str, ...]]:
    """Compute transitive dominated set for each gateway that dominates >= 1 node."""
    children: dict[str, list[str]] = {}
    for node, dom in idom.items():
        children.setdefault(dom, []).append(node)
    result: dict[str, tuple[str, ...]] = {}
    for gw in sorted(children):
        desc: list[str] = []
        stack = list(children[gw])
        seen: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            desc.append(cur)
            stack.extend(children.get(cur, ()))
        if desc:
            result[gw] = tuple(sorted(desc))
    return result


def analyze_dominators(
    nodes: Sequence[str],
    internal_edges: Sequence[tuple[str, str]],
    external_callers_by_target: Mapping[str, Sequence[str]] | None = None,
    *,
    entry_nodes: Sequence[str] | None = None,
) -> DominatorAnalysis:
    """Compute Lengauer-Tarjan dominators & detect encapsulation bypasses.

    A bypass occurs when an internal node `H` (called by another internal node) has a small set
    of direct external callers, and removing `VIRTUAL_ROOT -> H` causes a gateway node `G`
    (with strictly more external callers or acting as the enclosing entry) to strictly dominate `H`.
    """
    unique_nodes = sorted(set(nodes))
    node_set = set(unique_nodes)
    clean_edges = [(u, v) for u, v in internal_edges if u != v and u in node_set and v in node_set]
    ext_map: dict[str, tuple[str, ...]] = {
        k: tuple(sorted(set(v)))
        for k, v in (external_callers_by_target or {}).items()
        if k in node_set and v
    }

    if entry_nodes is not None:
        entries = tuple(sorted({e for e in entry_nodes if e in node_set}))
    elif ext_map:
        entries = tuple(sorted(ext_map))
    else:
        in_deg: dict[str, int] = {n: 0 for n in unique_nodes}
        for _, v in clean_edges:
            in_deg[v] += 1
        entries = tuple(n for n in unique_nodes if in_deg[n] == 0)

    idom = _compute_idom_map(unique_nodes, clean_edges, entries)
    subgraphs = _dominated_subgraphs_from_idom(idom)

    # Encapsulation bypass check: only when multiple entries exist and internal edges exist
    bypasses: list[EncapsulationBypass] = []
    if len(entries) >= 2 and clean_edges and ext_map:
        internal_in: dict[str, set[str]] = {}
        for u, v in clean_edges:
            internal_in.setdefault(v, set()).add(u)
        for target in sorted(ext_map):
            if target not in internal_in:
                continue  # True entry-only file (nothing internal delegates to it)
            target_ext_count = len(ext_map[target])
            # Temporarily remove `target` as a direct entry and see if a gateway now dominates it
            alt_entries = [e for e in entries if e != target]
            if not alt_entries:
                continue
            alt_idom = _compute_idom_map(unique_nodes, clean_edges, alt_entries)
            gw = alt_idom.get(target)
            if gw is None:
                continue
            # Walk up to the top-level gateway entry dominating `target`
            top_gw = gw
            seen_walk = {target, top_gw}
            while top_gw in alt_idom and alt_idom[top_gw] not in seen_walk:
                top_gw = alt_idom[top_gw]
                seen_walk.add(top_gw)
            # Only flag when the gateway is a genuine higher-traffic facade (or at least equal entry)
            gw_ext_count = len(ext_map.get(top_gw, ()))
            if gw_ext_count >= max(1, target_ext_count) and target_ext_count <= 3:
                bypasses.append(
                    EncapsulationBypass(
                        gateway=top_gw,
                        internal_target=target,
                        bypass_callers=ext_map[target],
                    )
                )

    return DominatorAnalysis(
        entry_nodes=entries,
        immediate_dominators=idom,
        dominated_subgraphs=subgraphs,
        bypasses=tuple(bypasses),
    )


# ---------------------------------------------------------------------------
# 4. Personalized PageRank (Aider-style graph ranking for `orient`)
# ---------------------------------------------------------------------------


def personalized_pagerank(
    weighted_edges: Sequence[tuple[str, str, float]],
    seeds: Mapping[str, float],
    *,
    alpha: float = 0.85,
    reverse_weight_ratio: float = 0.35,
) -> dict[str, float]:
    """Compute Personalized PageRank seeded at `seeds` using `rustworkx.pagerank`.

    Adds damped reverse edges (`reverse_weight_ratio`) so both callers and callees of seed
    matches receive high-signal structural relevance scores.
    """
    valid_seeds = {k: float(v) for k, v in seeds.items() if float(v) > 0.0}
    if not valid_seeds:
        return {}

    node_set = set(valid_seeds)
    edge_acc: dict[tuple[str, str], float] = {}
    for u, v, w in weighted_edges:
        if u == v or w <= 0:
            continue
        node_set.add(u)
        node_set.add(v)
        edge_acc[(u, v)] = edge_acc.get((u, v), 0.0) + float(w)
        if reverse_weight_ratio > 0:
            rev = float(w) * reverse_weight_ratio
            edge_acc[(v, u)] = edge_acc.get((v, u), 0.0) + rev

    sorted_nodes = sorted(node_set)
    digraph: rx.PyDiGraph[str, float] = rx.PyDiGraph()
    idx_of = {n: digraph.add_node(n) for n in sorted_nodes}
    for (u, v), w in edge_acc.items():
        digraph.add_edge(idx_of[u], idx_of[v], w)

    seed_sum = sum(valid_seeds.values())
    pers = {idx_of[n]: w / seed_sum for n, w in valid_seeds.items()}

    raw_pr = rx.pagerank(
        digraph,
        alpha=alpha,
        weight_fn=lambda w: float(w),
        personalization=pers,
        max_iter=100,
        tol=1e-6,
    )
    return {digraph[idx]: float(score) for idx, score in raw_pr.items()}


# ---------------------------------------------------------------------------
# 5. Emerge LCOM4 Cohesion Islands & Stoer-Wagner Min-Cut Auto-Split Advisor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SplitSymbolInfo:
    id: str
    name: str
    kind: str
    line_start: int
    line_end: int
    is_public: bool = True


@dataclass(frozen=True)
class SplitPartition:
    index: int
    suggested_label: str
    symbols: tuple[str, ...]
    symbol_names: tuple[str, ...]
    line_min: int
    line_max: int
    internal_edges: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "suggested_label": self.suggested_label,
            "symbol_count": len(self.symbols),
            "symbols": list(self.symbols),
            "symbol_names": list(self.symbol_names),
            "line_range": [self.line_min, self.line_max],
            "internal_edges": self.internal_edges,
        }


@dataclass(frozen=True)
class SplitSuggestion:
    target: str
    symbol_count: int
    lcom4: int
    cross_cut_edges: int
    cross_cut_weight: float
    method: str  # "connected_components" | "stoer_wagner_min_cut"
    partitions: tuple[SplitPartition, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "symbol_count": self.symbol_count,
            "lcom4": self.lcom4,
            "cross_cut_edges": self.cross_cut_edges,
            "cross_cut_weight": round(self.cross_cut_weight, 2),
            "method": self.method,
            "partitions": [p.to_dict() for p in self.partitions],
        }


def compute_lcom4_islands(
    callables: Sequence[str],
    internal_links: Sequence[tuple[str, str]],
) -> list[list[str]]:
    """Compute Emerge-style LCOM4 connected responsibility islands via `rustworkx.connected_components`.

    `callables` are the method/function IDs being evaluated; `internal_links` may connect two
    callables directly or connect a callable to a shared field/constant/helper token.
    Returns connected islands containing >= 1 callable, sorted largest first.
    """
    callable_set = set(callables)
    if not callable_set:
        return []
    all_nodes = set(callable_set)
    for u, v in internal_links:
        if u != v:
            all_nodes.add(u)
            all_nodes.add(v)

    ug: rx.PyGraph[str, float] = rx.PyGraph()
    idx_of = {n: ug.add_node(n) for n in sorted(all_nodes)}
    seen: set[tuple[str, str]] = set()
    for u, v in internal_links:
        if u == v:
            continue
        pair = (u, v) if u < v else (v, u)
        if pair not in seen:
            seen.add(pair)
            ug.add_edge(idx_of[u], idx_of[v], 1.0)

    islands: list[list[str]] = []
    for comp in rx.connected_components(ug):
        members = sorted(ug[idx] for idx in comp if ug[idx] in callable_set)
        if members:
            islands.append(members)
    islands.sort(key=lambda grp: (-len(grp), grp[0]))
    return islands


def _bisect_component_min_cut(
    members: list[str],
    edge_weights: dict[tuple[str, str], float],
) -> tuple[list[str], list[str]] | None:
    """Bisect a connected component using `rustworkx.stoer_wagner_min_cut`.

    To avoid trivial 1-node leaf cuts when a large component has dangling helpers, degree-1 leaves
    are contracted into their unique neighbor before running Stoer-Wagner, then expanded back.
    If the core is still small or produces an overly lopsided cut (< 2 nodes), falls back to
    graph-distance balanced bisection along the min-cut boundary.
    """
    if len(members) < 4:
        return None
    member_set = set(members)
    # Build contracted clusters: cluster_id -> list of original symbols
    clusters: dict[str, list[str]] = {m: [m] for m in sorted(members)}
    adj: dict[str, dict[str, float]] = {m: {} for m in sorted(members)}
    for (u, v), w in edge_weights.items():
        if u in member_set and v in member_set and u != v:
            adj[u][v] = adj[u].get(v, 0.0) + w
            adj[v][u] = adj[v].get(u, 0.0) + w

    # Peel degree-1 leaves into their unique neighbor so Stoer-Wagner finds true module seams
    changed = True
    while changed and len(clusters) > 3:
        changed = False
        leaves = [c for c in sorted(clusters) if len(adj[c]) == 1 and len(clusters[c]) == 1]
        for leaf in leaves:
            if len(clusters) <= 3 or leaf not in clusters or len(adj[leaf]) != 1:
                continue
            nbr = next(iter(adj[leaf]))
            if len(clusters[nbr]) >= len(members) // 2:
                continue
            clusters[nbr].extend(clusters.pop(leaf))
            adj[nbr].pop(leaf, None)
            adj.pop(leaf, None)
            changed = True

    if len(clusters) < 2:
        # Star graph or single contracted hub: split evenly by declaration order
        ordered = sorted(members)
        mid = len(ordered) // 2
        return ordered[:mid], ordered[mid:]

    ug: rx.PyGraph[str, float] = rx.PyGraph()
    c_keys = sorted(clusters)
    idx_of = {c: ug.add_node(c) for c in c_keys}
    for i, u in enumerate(c_keys):
        for v in c_keys[i + 1 :]:
            w = adj[u].get(v, 0.0)
            if w > 0:
                ug.add_edge(idx_of[u], idx_of[v], w)

    cut_result = rx.stoer_wagner_min_cut(ug, weight_fn=lambda w: float(w))
    if cut_result is None:
        return None
    _, part_indices = cut_result
    side_a_keys = {ug[i] for i in part_indices}
    side_a = sorted(sym for k in side_a_keys for sym in clusters[k])
    side_b = sorted(sym for k in clusters if k not in side_a_keys for sym in clusters[k])

    # Avoid degenerate 1-node split when graph has >= 6 symbols: peel the singleton and retry
    if min(len(side_a), len(side_b)) == 1 and len(members) >= 6:
        # Balanced BFS split from farthest diameter endpoints on the undirected graph
        start = min(members)

        def _farthest(src: str) -> tuple[str, dict[str, int]]:
            dist: dict[str, int] = {src: 0}
            q: deque[str] = deque([src])
            far = src
            while q:
                cur = q.popleft()
                far = cur
                for (u, v) in edge_weights:
                    nxt = v if u == cur else (u if v == cur else None)
                    if nxt in member_set and nxt not in dist:
                        dist[nxt] = dist[cur] + 1
                        q.append(nxt)
            return far, dist

        end_a, _ = _farthest(start)
        end_b, dist_a = _farthest(end_a)
        _, dist_b = _farthest(end_b)
        side_a = sorted(m for m in members if dist_a.get(m, 999) <= dist_b.get(m, 999))
        side_b = sorted(m for m in members if m not in set(side_a))
        if not side_a or not side_b:
            ordered = sorted(members)
            mid = len(ordered) // 2
            side_a, side_b = ordered[:mid], ordered[mid:]

    return side_a, side_b


def _label_partition(infos: Sequence[SplitSymbolInfo], index: int) -> str:
    """Derive a concise human-readable label for a proposed split partition."""
    # Prefer public classes/functions with longest shared prefix or representative name
    public = [s for s in infos if s.is_public] or list(infos)
    classes = [s for s in public if s.kind in ("class", "port", "type")]
    rep = classes[0] if classes else public[0]
    return f"part_{index}_{rep.name}"


def suggest_module_split(
    target_label: str,
    symbols: Sequence[SplitSymbolInfo],
    intra_edges: Sequence[tuple[str, str, float]],
    *,
    max_parts: int = 3,
) -> SplitSuggestion | None:
    """Propose 2..max_parts cohesive file splits minimizing cross-cut edges via `rustworkx`.

    Uses `connected_components` when the symbol graph already fractures into independent islands
    (0 cross-cut edges), and `stoer_wagner_min_cut` to bisect large cohesive monoliths.
    """
    if len(symbols) < 4:
        return None
    sym_by_id = {s.id: s for s in symbols}
    sym_ids = sorted(sym_by_id)
    sym_set = set(sym_ids)

    edge_weights: dict[tuple[str, str], float] = {}
    for u, v, w in intra_edges:
        if u == v or u not in sym_set or v not in sym_set or w <= 0:
            continue
        pair = (u, v) if u < v else (v, u)
        edge_weights[pair] = edge_weights.get(pair, 0.0) + float(w)

    ug: rx.PyGraph[str, float] = rx.PyGraph()
    idx_of = {sid: ug.add_node(sid) for sid in sym_ids}
    for (u, v), w in edge_weights.items():
        ug.add_edge(idx_of[u], idx_of[v], w)

    components = [
        sorted(ug[i] for i in comp)
        for comp in rx.connected_components(ug)
    ]
    components.sort(key=lambda c: (-len(c), c[0]))
    non_trivial = [c for c in components if len(c) >= 2]
    lcom4 = len(components)

    target_parts = max(2, min(max_parts, 3))
    groups: list[list[str]]
    method: str

    if len(non_trivial) >= 2:
        # Group disconnected islands into <= target_parts balanced buckets (0 cross-cut edges!)
        method = "connected_components"
        buckets: list[list[str]] = [[] for _ in range(min(target_parts, len(components)))]
        for comp in components:
            smallest = min(range(len(buckets)), key=lambda i: (len(buckets[i]), i))
            buckets[smallest].extend(comp)
        groups = [sorted(b) for b in buckets if b]
    else:
        # Single dominant connected component: bisect via Stoer-Wagner min-cut
        method = "stoer_wagner_min_cut"
        groups = [list(c) for c in components]
        # Merge singletons into smallest group if we only have 1 large component + loose helpers
        if len(groups) > 1:
            main_comp = groups[0]
            rest = sorted(s for g in groups[1:] for s in g)
            bisected = _bisect_component_min_cut(main_comp, edge_weights)
            if bisected is not None:
                a, b = bisected
                groups = [a, b, rest] if len(rest) >= 2 and target_parts >= 3 else [a, sorted([*b, *rest])]
            else:
                groups = [main_comp, rest]
        else:
            bisected = _bisect_component_min_cut(groups[0], edge_weights)
            if bisected is None:
                return None
            groups = [bisected[0], bisected[1]]
            # Optional 3rd split if largest side is still very large (>= 12 symbols)
            if target_parts >= 3:
                largest_idx = max(range(len(groups)), key=lambda i: len(groups[i]))
                if len(groups[largest_idx]) >= 12:
                    sub_bisect = _bisect_component_min_cut(groups[largest_idx], edge_weights)
                    if sub_bisect is not None and min(len(sub_bisect[0]), len(sub_bisect[1])) >= 3:
                        groups.pop(largest_idx)
                        groups.extend(sub_bisect)

    groups = [sorted(g, key=lambda sid: (sym_by_id[sid].line_start, sid)) for g in groups if g]
    if len(groups) < 2:
        return None
    groups.sort(key=lambda g: (min(sym_by_id[s].line_start for s in g), g[0]))

    part_of: dict[str, int] = {}
    for idx, grp in enumerate(groups):
        for sid in grp:
            part_of[sid] = idx

    cross_edges = 0
    cross_weight = 0.0
    internal_counts = [0] * len(groups)
    for (u, v), w in edge_weights.items():
        pu, pv = part_of[u], part_of[v]
        if pu == pv:
            internal_counts[pu] += 1
        else:
            cross_edges += 1
            cross_weight += w

    partitions: list[SplitPartition] = []
    for idx, grp in enumerate(groups, start=1):
        infos = [sym_by_id[sid] for sid in grp]
        partitions.append(
            SplitPartition(
                index=idx,
                suggested_label=_label_partition(infos, idx),
                symbols=tuple(grp),
                symbol_names=tuple(s.name for s in infos),
                line_min=min(s.line_start for s in infos),
                line_max=max(s.line_end for s in infos),
                internal_edges=internal_counts[idx - 1],
            )
        )

    return SplitSuggestion(
        target=target_label,
        symbol_count=len(symbols),
        lcom4=lcom4,
        cross_cut_edges=cross_edges,
        cross_cut_weight=cross_weight,
        method=method,
        partitions=tuple(partitions),
    )
