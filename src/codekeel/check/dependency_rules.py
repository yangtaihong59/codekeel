"""依赖类规则 K5–K8：代码里实际出现的连接是否越界。"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator

from codekeel.check.model import DEPENDENCY_KINDS, IMPORT_KINDS, CheckIssue, RuleContext

# 起点 -> 可直接到达的节点
_Adjacency = dict[str, list[str]]


def check_layer_direction(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K5：内层子系统不得依赖外层；组合根负责装配，不受此限。"""
    seen_k5_dir: set[tuple[str, str, str]] = set()
    for e, src_sub_id, dst_sub_id in ctx.cross_subsystem_edges(DEPENDENCY_KINDS):
        src_sub = ctx.config.subsystems.get(src_sub_id)
        dst_sub = ctx.config.subsystems.get(dst_sub_id)
        if src_sub is None or dst_sub is None:
            continue
        # Composition root is exempt from K5 layer-direction check (Section 7)
        if src_sub.role == "组合根":
            continue
        if src_sub.layer is None or dst_sub.layer is None:
            continue
        if src_sub.layer < dst_sub.layer:
            conf = str(e["confidence"])
            is_type_only = e["kind"] in ("import_type", "use_type")
            sev = "warning" if (is_type_only or conf != "确定") else "error"
            k5_src = e["path"] or e["src"]
            k5_dst = dst_sub_id
            dedup = (k5_src, k5_dst, sev)
            if dedup in seen_k5_dir:
                continue
            seen_k5_dir.add(dedup)
            kind_note = "（仅类型导入，降为警告）" if is_type_only else ""
            yield CheckIssue(
                rule="K5",
                code="layer_violation",
                severity=sev,
                src=k5_src,
                dst=k5_dst,
                message=(
                    f"内层 {src_sub_id}(L{src_sub.layer}) 依赖外层 {dst_sub_id}(L{dst_sub.layer})"
                    f" via {e['kind']} -> {e['dst']}{kind_note}"
                ),
                path=str(e["path"]),
                line=int(e["line"]),
                confidence=conf,
            )


def check_forbidden_libraries(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K5：各层不得导入本层禁用的外部库。"""
    # Forbidden external libraries per layer
    forbidden_by_layer: dict[int, set[str]] = {}
    for lnum, lcfg in ctx.config.layers.items():
        pkgs: set[str] = set()
        for grp in lcfg.forbid:
            if grp in ctx.config.library_groups:
                pkgs.update(ctx.config.library_groups[grp])
            else:
                pkgs.add(grp)
        forbidden_by_layer[lnum] = pkgs

    # Track resolved internal import lines so we don't flag repo-internal modules as external libs
    internal_imp_lines: set[tuple[str, int]] = {
        (str(e["path"]), int(e["line"]))
        for e in ctx.edges
        if e["kind"] in IMPORT_KINDS
    }

    seen_k5_lib: set[tuple[str, str, str]] = set()
    for rel_path, (lang, facts) in sorted(ctx.facts_by_path.items()):
        sub_id = ctx.config.path_to_subsystem(rel_path)
        if sub_id is None or sub_id not in ctx.config.subsystems:
            continue
        sub_cfg = ctx.config.subsystems[sub_id]
        forbid_pkgs = forbidden_by_layer.get(sub_cfg.layer, set()) if sub_cfg.layer is not None else set()
        if not forbid_pkgs:
            continue

        for imp in facts.get("imports", ()):
            line_no = int(imp.get("line", 0))
            is_type_only = bool(imp.get("is_type_only", False))
            if lang == "python":
                if int(imp.get("level", 0)) > 0:
                    continue
                mod = str(imp.get("module") or "")
                if not mod:
                    continue
                root_pkg = mod.split(".", 1)[0]
                if (rel_path, line_no) in internal_imp_lines:
                    continue
            else:
                mod = str(imp.get("module") or "")
                if not mod or mod.startswith((".", "/")):
                    continue
                if (rel_path, line_no) in internal_imp_lines:
                    continue
                if mod.startswith("@"):
                    parts = mod.split("/")
                    root_pkg = "/".join(parts[:2]) if len(parts) >= 2 else mod
                else:
                    root_pkg = mod.split("/", 1)[0]

            if root_pkg in forbid_pkgs:
                sev = "warning" if is_type_only else "error"
                dst_label = f"ext:{root_pkg}"
                dkey = (rel_path, dst_label, sev)
                if dkey in seen_k5_lib:
                    continue
                seen_k5_lib.add(dkey)
                note = "（仅类型导入，降为警告）" if is_type_only else ""
                yield CheckIssue(
                    rule="K5",
                    code="layer_violation",
                    severity=sev,
                    src=rel_path,
                    dst=dst_label,
                    message=(
                        f"子系统 {sub_id}(L{sub_cfg.layer}) 禁止导入外部库 '{root_pkg}'{note}"
                    ),
                    path=rel_path,
                    line=line_no,
                    confidence="确定",
                )


def _write_sinks(ctx: RuleContext) -> tuple[set[str], set[str]]:
    """返回（确定会写的节点，经推断/声明才算会写的节点）。"""
    storage_subs = {sid for sid, s in ctx.config.subsystems.items() if s.role == "存储"}
    certain: set[str] = set()
    soft: set[str] = set()

    # 1. Explicit `write` edges in index
    for e in ctx.edges:
        if e["kind"] == "write":
            src = str(e["src"])
            if e["confidence"] == "确定":
                certain.add(src)
            else:
                soft.add(src)

    # 2. Functions/methods inside `存储` subsystems with static AST `write` effect
    for rel_path, (_, facts) in ctx.facts_by_path.items():
        sub_id = ctx.config.path_to_subsystem(rel_path)
        if sub_id not in storage_subs:
            continue
        for sym in facts.get("symbols", ()):
            effs = sym.get("detected_effects", ())
            if "write" in effs:
                nid = f"{rel_path}::{sym['qualname']}"
                if nid in ctx.nodes:
                    certain.add(nid)
    return certain, soft


def _reach_graphs(ctx: RuleContext) -> tuple[_Adjacency, _Adjacency]:
    """返回（只含确定连接的邻接表，含全部可信度的邻接表）。"""
    adj_certain: _Adjacency = {}
    adj_all: _Adjacency = {}
    for e in ctx.edges:
        if e["kind"] not in ("call", "register", "write"):
            continue
        adj_all.setdefault(e["src"], []).append(e["dst"])
        if e["confidence"] == "确定":
            adj_certain.setdefault(e["src"], []).append(e["dst"])
    return adj_certain, adj_all


def _bfs_find_sink(
    start: str,
    adj: _Adjacency,
    sinks: set[str],
) -> tuple[str, list[str]] | None:
    if start in sinks:
        return start, [start]
    visited = {start}
    q: deque[tuple[str, list[str]]] = deque([(start, [start])])
    while q:
        cur, trail = q.popleft()
        for nxt in adj.get(cur, ()):
            if nxt in visited:
                continue
            new_trail = [*trail, nxt]
            if nxt in sinks:
                return nxt, new_trail
            visited.add(nxt)
            q.append((nxt, new_trail))
    return None


def check_write_in_read(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K6：查询子系统不得沿调用连接到达写操作。"""
    query_subs = {sid for sid, s in ctx.config.subsystems.items() if s.role == "查询"}
    if not query_subs:
        return
    certain_write_sinks, soft_write_sinks = _write_sinks(ctx)
    adj_certain, adj_all = _reach_graphs(ctx)

    query_nodes = sorted(
        nid
        for nid, n in ctx.nodes.items()
        if n.kind in ("function", "method", "file")
        and ctx.subsystem_of(nid) in query_subs
    )

    reported_k6_error: set[tuple[str, str]] = set()
    for qn in query_nodes:
        hit = _bfs_find_sink(qn, adj_certain, certain_write_sinks)
        if hit is not None:
            sink, trail = hit
            reported_k6_error.add((qn, sink))
            qnode = ctx.nodes[qn]
            yield CheckIssue(
                rule="K6",
                code="write_in_read",
                severity="error",
                src=qn,
                dst=sink,
                message=f"查询子系统节点 {qn} 沿确定连接可达写操作 {sink}（路径：{' -> '.join(trail[:4])}）",
                path=qnode.path,
                line=qnode.line_start,
                confidence="确定",
            )
            continue
        # Check soft reachability via 推断/声明 edges or declared write sinks -> warning only
        all_sinks = certain_write_sinks | soft_write_sinks
        soft_hit = _bfs_find_sink(qn, adj_all, all_sinks)
        if soft_hit is not None:
            sink, trail = soft_hit
            if (qn, sink) not in reported_k6_error:
                qnode = ctx.nodes[qn]
                yield CheckIssue(
                    rule="K6",
                    code="write_in_read",
                    severity="warning",
                    src=qn,
                    dst=sink,
                    message=(
                        f"查询子系统节点 {qn} 经推断/声明连接可能到达写操作 {sink}"
                        f"（路径：{' -> '.join(trail[:4])}）"
                    ),
                    path=qnode.path,
                    line=qnode.line_start,
                    confidence="推断",
                )


def _tarjan_sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    """Deterministic iterative Tarjan SCC returning sorted components of size >= 2."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    all_nodes = sorted(set(graph.keys()) | {dst for dsts in graph.values() for dst in dsts})
    for start in all_nodes:
        if start in indices:
            continue
        call_stack: list[tuple[str, list[str], int]] = [(start, sorted(graph.get(start, ())), 0)]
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
                    call_stack.append((w, sorted(graph.get(w, ())), 0))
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

    sccs.sort(key=lambda c: tuple(c))
    return sccs


def check_file_cycle(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K7：模块顶层的运行时导入不得成环。"""
    file_graph: dict[str, set[str]] = {}
    for e in ctx.edges:
        if e["kind"] not in ("import", "reexport") or e["confidence"] != "确定":
            continue
        src = str(e["src"])
        dst = str(e["dst"])
        # Strictly module top-level imports (`src` is a file node; excludes function-local imports)
        if src not in ctx.nodes or ctx.nodes[src].kind != "file":
            continue
        if dst not in ctx.nodes:
            continue
        dst_file = ctx.nodes[dst].path
        if not dst_file or dst_file == src or dst_file not in ctx.nodes or ctx.nodes[dst_file].kind != "file":
            continue
        file_graph.setdefault(src, set()).add(dst_file)

    for scc in _tarjan_sccs(file_graph):
        cycle_label = " -> ".join(scc)
        yield CheckIssue(
            rule="K7",
            code="file_cycle",
            severity="error",
            src=scc[0],
            dst=cycle_label,
            message=f"模块顶层运行时导入形成循环（{len(scc)} 个文件）：{cycle_label} -> {scc[0]}",
            path=scc[0],
            line=1,
            confidence="确定",
        )


def _is_private_symbol_name(name: str) -> bool:
    if not name or not name.startswith("_"):
        return False
    return not (name.startswith("__") and name.endswith("__"))


def check_private_import(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K8：不得跨子系统导入以下划线开头的名称（`__dunder__` 除外）。"""
    seen_k8: set[tuple[str, str]] = set()
    for e, src_sub, dst_sub in ctx.cross_subsystem_edges(IMPORT_KINDS):
        dst = e["dst"]
        if "::" in dst:
            sym_name = dst.split("::", 1)[1].rsplit(".", 1)[-1]
            if _is_private_symbol_name(sym_name):
                src_file = e["path"] or e["src"]
                key = (src_file, dst)
                if key not in seen_k8:
                    seen_k8.add(key)
                    sev = "error" if e["confidence"] == "确定" else "warning"
                    yield CheckIssue(
                        rule="K8",
                        code="private_import",
                        severity=sev,
                        src=src_file,
                        dst=dst,
                        message=f"跨子系统（{src_sub} -> {dst_sub}）导入私有符号 {dst}",
                        path=src_file,
                        line=int(e["line"]),
                        confidence=str(e["confidence"]),
                    )

    # Also catch Python `from other_sub.mod import _priv_var` where `_priv_var` fell back to module file edge
    file_imp_target_by_line: dict[tuple[str, int], str] = {
        (str(e["path"]), int(e["line"])): str(e["dst"])
        for e in ctx.edges
        if e["kind"] in IMPORT_KINDS
    }
    for rel_path, (lang, facts) in sorted(ctx.facts_by_path.items()):
        if lang != "python":
            continue
        src_sub = ctx.subsystem_of(rel_path)
        if not src_sub:
            continue
        for imp in facts.get("imports", ()):
            if not imp.get("is_from"):
                continue
            imp_name = str(imp.get("name") or "")
            if not _is_private_symbol_name(imp_name):
                continue
            ln = int(imp.get("line", 0))
            dst = file_imp_target_by_line.get((rel_path, ln))
            if not dst or dst not in ctx.levels:
                continue
            dst_sub = ctx.subsystem_of(dst)
            if not dst_sub or dst_sub == src_sub:
                continue
            dst_id = dst if "::" in dst else f"{dst}::{imp_name}"
            key = (rel_path, dst_id)
            if key not in seen_k8:
                seen_k8.add(key)
                yield CheckIssue(
                    rule="K8",
                    code="private_import",
                    severity="error",
                    src=rel_path,
                    dst=dst_id,
                    message=f"跨子系统（{src_sub} -> {dst_sub}）导入私有名称 {dst_id}",
                    path=rel_path,
                    line=ln,
                    confidence="确定",
                )
