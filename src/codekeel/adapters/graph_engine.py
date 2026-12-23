"""Mount Slot A: `rustworkx` high-performance graph kernel for architectural analysis.

Powers five core graph capabilities (using `rustworkx` whenever installed, with an automatic
pure-Python stdlib fallback so read-only host environments without `rustworkx` keep working):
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

try:
    import rustworkx as rx

    HAS_RUSTWORKX = True
except ImportError:  # pragma: no cover - exercised explicitly via HAS_RUSTWORKX=False fallback tests
    rx = None  # type: ignore[assignment]
    HAS_RUSTWORKX = False

VIRTUAL_ROOT = "__codekeel_virtual_entry_root__"
EXACT_MFAS_MAX_NODES = 12
EXACT_MFAS_MAX_EDGES = 64


# ---------------------------------------------------------------------------
# Pure-Python Stdlib Graph Fallbacks (used ONLY when `rustworkx` is absent)
# ---------------------------------------------------------------------------


def _py_strongly_connected_components(
    all_nodes: list[str],
    graph: Mapping[str, Iterable[str]],
) -> list[list[str]]:
    """Deterministic iterative Tarjan SCC returning sorted components of size >= 2."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    adj = {n: sorted({d for d in graph.get(n, ()) if d != n}) for n in all_nodes}
    for start in all_nodes:
        if start in indices:
            continue
        call_stack: list[tuple[str, list[str], int]] = [(start, adj[start], 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)
        while call_stack:
            v, nbrs, idx = call_stack[-1]
            if idx < len(nbrs):
                call_stack[-1] = (v, nbrs, idx + 1)
                w = nbrs[idx]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, adj[w], 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) >= 2:
                        sccs.append(sorted(comp))
    sccs.sort(key=tuple)
    return sccs


def _py_is_dag(nodes: list[str], adj: dict[str, set[str]]) -> bool:
    in_deg = {n: 0 for n in nodes}
    for u in nodes:
        for v in adj.get(u, ()):
            in_deg[v] = in_deg.get(v, 0) + 1
    q = deque(n for n in nodes if in_deg[n] == 0)
    visited = 0
    while q:
        u = q.popleft()
        visited += 1
        for v in adj.get(u, ()):
            in_deg[v] -= 1
            if in_deg[v] == 0:
                q.append(v)
    return visited == len(nodes)


def _py_shortest_cycle_edges(nodes: list[str], adj: dict[str, set[str]]) -> list[tuple[str, str]]:
    """Find a shortest directed cycle in `adj` (empty list if DAG)."""
    best: list[tuple[str, str]] = []
    for start in nodes:
        if not adj.get(start):
            continue
        parent: dict[str, str] = {}
        q: deque[tuple[str, int]] = deque([(start, 0)])
        while q:
            cur, dist = q.popleft()
            if best and dist + 1 >= len(best):
                break
            for nxt in sorted(adj.get(cur, ())):
                if nxt == start:
                    path = [cur]
                    while path[-1] != start:
                        path.append(parent[path[-1]])
                    path.reverse()
                    edges = [(path[i], path[i + 1]) for i in range(len(path) - 1)]
                    edges.append((path[-1], start))
                    if not best or len(edges) < len(best):
                        best = edges
                    q.clear()
                    break
                if nxt not in parent and nxt != start:
                    parent[nxt] = cur
                    q.append((nxt, dist + 1))
        if len(best) == 2:
            break
    return best


def _py_immediate_dominators(
    root: str,
    adj: dict[str, list[str]],
) -> dict[str, str]:
    """Cooper-Harvey-Kennedy iterative dominator algorithm (exact match to Lengauer-Tarjan)."""
    # Compute reverse postorder from `root`
    visited: set[str] = set()
    postorder: list[str] = []
    stack: list[tuple[str, int]] = [(root, 0)]
    visited.add(root)
    while stack:
        u, idx = stack[-1]
        nbrs = adj.get(u, [])
        if idx < len(nbrs):
            stack[-1] = (u, idx + 1)
            v = nbrs[idx]
            if v not in visited:
                visited.add(v)
                stack.append((v, 0))
        else:
            stack.pop()
            postorder.append(u)

    rpo = list(reversed(postorder))
    rpo_num = {n: i for i, n in enumerate(rpo)}
    preds: dict[str, list[str]] = {n: [] for n in rpo}
    for u in rpo:
        for v in adj.get(u, ()):
            if v in rpo_num:
                preds[v].append(u)

    idom: dict[str, str] = {root: root}

    def _intersect(b1: str, b2: str) -> str:
        f1, f2 = b1, b2
        while f1 != f2:
            while rpo_num[f1] > rpo_num[f2]:
                f1 = idom[f1]
            while rpo_num[f2] > rpo_num[f1]:
                f2 = idom[f2]
        return f1

    changed = True
    while changed:
        changed = False
        for b in rpo[1:]:
            processed = [p for p in preds[b] if p in idom]
            if not processed:
                continue
            new_idom = processed[0]
            for p in processed[1:]:
                new_idom = _intersect(p, new_idom)
            if idom.get(b) != new_idom:
                idom[b] = new_idom
                changed = True
    return idom


def _py_personalized_pagerank(
    sorted_nodes: list[str],
    edge_acc: dict[tuple[str, str], float],
    valid_seeds: dict[str, float],
    alpha: float,
) -> dict[str, float]:
    n = len(sorted_nodes)
    seed_sum = sum(valid_seeds.values())
    pers = {node: valid_seeds.get(node, 0.0) / seed_sum for node in sorted_nodes}
    out_edges: dict[str, list[tuple[str, float]]] = {u: [] for u in sorted_nodes}
    out_sum: dict[str, float] = {u: 0.0 for u in sorted_nodes}
    for (u, v), w in edge_acc.items():
        out_edges[u].append((v, w))
        out_sum[u] += w

    rank = dict(pers)
    for _ in range(100):
        next_rank = {u: (1.0 - alpha) * pers[u] for u in sorted_nodes}
        dangling = sum(rank[u] for u in sorted_nodes if out_sum[u] == 0.0)
        if dangling > 0.0:
            for u in sorted_nodes:
                next_rank[u] += alpha * dangling * pers[u]
        for u in sorted_nodes:
            tot = out_sum[u]
            if tot > 0.0:
                contrib = alpha * rank[u] / tot
                for v, w in out_edges[u]:
                    next_rank[v] += contrib * w
        diff = sum(abs(next_rank[u] - rank[u]) for u in sorted_nodes)
        rank = next_rank
        if diff < 1e-6 * n:
            break
    return rank


def _py_connected_components(
    nodes: Sequence[str],
    edges: Iterable[tuple[str, str]],
) -> list[list[str]]:
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    for u, v in edges:
        if u in adj and v in adj and u != v:
            adj[u].append(v)
            adj[v].append(u)
    visited: set[str] = set()
    comps: list[list[str]] = []
    for start in sorted(adj):
        if start in visited:
            continue
        comp: list[str] = []
        q = deque([start])
        visited.add(start)
        while q:
            cur = q.popleft()
            comp.append(cur)
            for nxt in adj[cur]:
                if nxt not in visited:
                    visited.add(nxt)
                    q.append(nxt)
        comps.append(sorted(comp))
    return comps


def _py_stoer_wagner_min_cut(
    c_keys: list[str],
    adj_in: dict[str, dict[str, float]],
) -> tuple[float, set[str]] | None:
    """Pure-Python Stoer-Wagner global minimum cut on an undirected weighted graph."""
    if len(c_keys) < 2:
        return None
    active = set(c_keys)
    merged: dict[str, set[str]] = {k: {k} for k in c_keys}
    adj: dict[str, dict[str, float]] = {
        k: {nbr: w for nbr, w in adj_in.get(k, {}).items() if nbr in active and w > 0}
        for k in c_keys
    }
    best_cut = float("inf")
    best_part: set[str] | None = None

    while len(active) > 1:
        start = min(active)
        added = [start]
        in_set = {start}
        weights: dict[str, float] = {v: adj[start].get(v, 0.0) for v in active if v != start}
        while len(added) < len(active):
            nxt = max(sorted(weights), key=lambda v: weights[v])
            added.append(nxt)
            in_set.add(nxt)
            weights.pop(nxt)
            for nbr, w in adj[nxt].items():
                if nbr in active and nbr not in in_set:
                    weights[nbr] = weights.get(nbr, 0.0) + w
        t = added[-1]
        s = added[-2]
        cut_of_phase = sum(adj[t].values())
        if cut_of_phase < best_cut:
            best_cut = cut_of_phase
            best_part = set(merged[t])
        # Merge t into s
        merged[s] |= merged.pop(t)
        for nbr, w in list(adj[t].items()):
            if nbr == s:
                continue
            adj[s][nbr] = adj[s].get(nbr, 0.0) + w
            adj[nbr][s] = adj[nbr].get(s, 0.0) + w
            adj[nbr].pop(t, None)
        adj[s].pop(t, None)
        adj.pop(t, None)
        active.remove(t)

    if best_part is None:
        return None
    return best_cut, best_part


# ---------------------------------------------------------------------------
# 1. Strongly Connected Components
# ---------------------------------------------------------------------------


def strongly_connected_components(graph: Mapping[str, Iterable[str]]) -> list[list[str]]:
    """Return sorted strongly connected components of size >= 2 using `rustworkx` (or stdlib fallback)."""
    all_nodes = sorted(set(graph.keys()) | {dst for dsts in graph.values() for dst in dsts})
    if not all_nodes:
        return []
    if not HAS_RUSTWORKX:
        return _py_strongly_connected_components(all_nodes, graph)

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
        sinks = sorted(u for u in remaining if not out_w[u])
        if sinks:
            for u in sinks:
                right.append(u)
                _remove(u)
            continue
        sources = sorted(u for u in remaining if not in_w[u])
        if sources:
            for u in sources:
                left.append(u)
                _remove(u)
            continue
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
    if not HAS_RUSTWORKX:
        adj: dict[str, set[str]] = {n: set() for n in nodes}
        for u, v in sorted(weighted_edges):
            if (u, v) not in removed:
                adj[u].add(v)
        kept = set(removed)
        for edge in sorted(removed, key=lambda e: (-weighted_edges[e], e)):
            u, v = edge
            adj[u].add(v)
            if _py_is_dag(nodes, adj):
                kept.remove(edge)
            else:
                adj[u].remove(v)
        return tuple(sorted(kept))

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


def _mfas_python(
    sorted_nodes: list[str],
    clean_edges: dict[tuple[str, str], int],
) -> FeedbackArcSetResult:
    adj: dict[str, set[str]] = {n: set() for n in sorted_nodes}
    for u, v in clean_edges:
        adj[u].add(v)
    if not sorted_nodes or _py_is_dag(sorted_nodes, adj):
        return FeedbackArcSetResult(edges=(), total_weight=0, is_exact=True, breaks_all_cycles=True)

    order = _eades_lin_smyth_ordering(sorted_nodes, clean_edges)
    pos = {n: i for i, n in enumerate(order)}
    heur_removed = {(u, v) for (u, v) in clean_edges if pos[u] > pos[v]}
    best_edges = _prune_feedback_set(sorted_nodes, clean_edges, heur_removed)
    best_weight = sum(clean_edges[e] for e in best_edges)
    best_count = len(best_edges)

    single_cuts: list[tuple[int, tuple[str, str]]] = []
    for (u, v), w in sorted(clean_edges.items(), key=lambda item: (item[1], item[0])):
        if w > best_weight:
            break
        adj[u].remove(v)
        ok = _py_is_dag(sorted_nodes, adj)
        adj[u].add(v)
        if ok:
            single_cuts.append((w, (u, v)))
    if single_cuts:
        single_cuts.sort(key=lambda item: (item[0], item[1]))
        w0, e0 = single_cuts[0]
        best_weight, best_count, best_edges = min(
            (best_weight, best_count, best_edges),
            (w0, 1, (e0,)),
        )

    is_exact = False
    if len(sorted_nodes) <= EXACT_MFAS_MAX_NODES and len(clean_edges) <= EXACT_MFAS_MAX_EDGES:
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
                cyc = _py_shortest_cycle_edges(sorted_nodes, adj)
                if not cyc:
                    cand = tuple(sorted(cur_removed))
                    best_weight, best_count, best_edges = min(
                        (best_weight, best_count, best_edges),
                        (cur_w, len(cand), cand),
                    )
                    return
                for u, v in sorted(cyc, key=lambda e: (clean_edges[e], e)):
                    next_w = cur_w + clean_edges[(u, v)]
                    if next_w > best_weight or (next_w == best_weight and len(cur_removed) + 1 >= best_count):
                        continue
                    adj[u].remove(v)
                    cur_removed.append((u, v))
                    _bnb(cur_removed, next_w)
                    cur_removed.pop()
                    adj[u].add(v)
                    if exhausted:
                        return

            _bnb([], 0)
            is_exact = not exhausted

    cut_set = set(best_edges)
    verify_adj: dict[str, set[str]] = {n: set() for n in sorted_nodes}
    for u, v in clean_edges:
        if (u, v) not in cut_set:
            verify_adj[u].add(v)
    arcs = tuple(
        FeedbackArc(src=u, dst=v, weight=clean_edges[(u, v)])
        for u, v in sorted(best_edges, key=lambda e: (clean_edges[e], e))
    )
    return FeedbackArcSetResult(
        edges=arcs,
        total_weight=sum(a.weight for a in arcs),
        is_exact=is_exact,
        breaks_all_cycles=_py_is_dag(sorted_nodes, verify_adj),
    )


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

    if not HAS_RUSTWORKX:
        return _mfas_python(sorted_nodes, clean_edges)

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
    """Run Lengauer-Tarjan `rustworkx.immediate_dominators` (or stdlib fallback) from a virtual super-root."""
    unique_nodes = sorted(set(nodes))
    if not unique_nodes or not entry_nodes:
        return {}
    node_set = set(unique_nodes)
    valid_entries = sorted({e for e in entry_nodes if e in node_set})
    if not valid_entries:
        return {}

    if not HAS_RUSTWORKX:
        adj: dict[str, list[str]] = {VIRTUAL_ROOT: list(valid_entries), **{n: [] for n in unique_nodes}}
        seen_e: set[tuple[str, str]] = set()
        for u, v in edges:
            if u != v and u in node_set and v in node_set and (u, v) not in seen_e:
                seen_e.add((u, v))
                adj[u].append(v)
        raw = _py_immediate_dominators(VIRTUAL_ROOT, adj)
        return {k: v for k, v in raw.items() if k != VIRTUAL_ROOT and v != VIRTUAL_ROOT}

    digraph: rx.PyDiGraph[str, None] = rx.PyDiGraph()
    root_idx = digraph.add_node(VIRTUAL_ROOT)
    idx_of = {n: digraph.add_node(n) for n in unique_nodes}
    for ent in valid_entries:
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
    """Compute Lengauer-Tarjan dominators & detect encapsulation bypasses."""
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

    bypasses: list[EncapsulationBypass] = []
    if len(entries) >= 2 and clean_edges and ext_map:
        internal_in: dict[str, set[str]] = {}
        for u, v in clean_edges:
            internal_in.setdefault(v, set()).add(u)
        for target in sorted(ext_map):
            if target not in internal_in:
                continue
            target_ext_count = len(ext_map[target])
            alt_entries = [e for e in entries if e != target]
            if not alt_entries:
                continue
            alt_idom = _compute_idom_map(unique_nodes, clean_edges, alt_entries)
            gw = alt_idom.get(target)
            if gw is None:
                continue
            top_gw = gw
            seen_walk = {target, top_gw}
            while top_gw in alt_idom and alt_idom[top_gw] not in seen_walk:
                top_gw = alt_idom[top_gw]
                seen_walk.add(top_gw)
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
    """Compute Personalized PageRank seeded at `seeds` using `rustworkx.pagerank` (or stdlib fallback)."""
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
    if not HAS_RUSTWORKX:
        return _py_personalized_pagerank(sorted_nodes, edge_acc, valid_seeds, alpha)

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
    """Compute Emerge-style LCOM4 connected responsibility islands via `rustworkx` (or stdlib fallback)."""
    callable_set = set(callables)
    if not callable_set:
        return []
    all_nodes = set(callable_set)
    for u, v in internal_links:
        if u != v:
            all_nodes.add(u)
            all_nodes.add(v)

    if not HAS_RUSTWORKX:
        raw_comps = _py_connected_components(sorted(all_nodes), internal_links)
        islands = [sorted(n for n in comp if n in callable_set) for comp in raw_comps]
        islands = [grp for grp in islands if grp]
        islands.sort(key=lambda grp: (-len(grp), grp[0]))
        return islands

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

    islands = []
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
    """Bisect a connected component using `rustworkx.stoer_wagner_min_cut` (or stdlib fallback)."""
    if len(members) < 4:
        return None
    member_set = set(members)
    clusters: dict[str, list[str]] = {m: [m] for m in sorted(members)}
    adj: dict[str, dict[str, float]] = {m: {} for m in sorted(members)}
    for (u, v), w in edge_weights.items():
        if u in member_set and v in member_set and u != v:
            adj[u][v] = adj[u].get(v, 0.0) + w
            adj[v][u] = adj[v].get(u, 0.0) + w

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
        ordered = sorted(members)
        mid = len(ordered) // 2
        return ordered[:mid], ordered[mid:]

    c_keys = sorted(clusters)
    if not HAS_RUSTWORKX:
        py_res = _py_stoer_wagner_min_cut(c_keys, adj)
        if py_res is None:
            return None
        _, side_a_keys = py_res
    else:
        ug: rx.PyGraph[str, float] = rx.PyGraph()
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

    if min(len(side_a), len(side_b)) == 1 and len(members) >= 6:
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
    """Propose 2..max_parts cohesive file splits minimizing cross-cut edges via `rustworkx` (or fallback)."""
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

    if not HAS_RUSTWORKX:
        components = _py_connected_components(sym_ids, edge_weights.keys())
    else:
        ug: rx.PyGraph[str, float] = rx.PyGraph()
        idx_of = {sid: ug.add_node(sid) for sid in sym_ids}
        for (u, v), w in edge_weights.items():
            ug.add_edge(idx_of[u], idx_of[v], w)
        components = [sorted(ug[i] for i in comp) for comp in rx.connected_components(ug)]

    components.sort(key=lambda c: (-len(c), c[0]))
    non_trivial = [c for c in components if len(c) >= 2]
    lcom4 = len(components)

    target_parts = max(2, min(max_parts, 3))
    groups: list[list[str]]
    method: str

    if len(non_trivial) >= 2:
        method = "connected_components"
        buckets: list[list[str]] = [[] for _ in range(min(target_parts, len(components)))]
        for comp in components:
            smallest = min(range(len(buckets)), key=lambda i: (len(buckets[i]), i))
            buckets[smallest].extend(comp)
        groups = [sorted(b) for b in buckets if b]
    else:
        method = "stoer_wagner_min_cut"
        groups = [list(c) for c in components]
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
