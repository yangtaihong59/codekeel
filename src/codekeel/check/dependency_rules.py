"""依赖类规则 K5–K8：代码里实际出现的连接是否越界。"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from codekeel.check.model import DEPENDENCY_KINDS, IMPORT_KINDS, CheckIssue, RuleContext
from codekeel.view.impact import is_test_file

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


def strongly_connected(graph: dict[str, set[str]]) -> list[list[str]]:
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


@dataclass(frozen=True)
class _Load:
    """一条导入语句让解释器执行的一个文件。"""

    line: int
    imported: str = ""  # 语句真正要的模块；非空表示本文件只是它外层包的初始化


def _dotted_parts(path: str) -> tuple[str, ...]:
    parts = PurePosixPath(path).with_suffix("").parts
    return parts[:-1] if parts[-1] == "__init__" else parts


def _python_loads(
    ctx: RuleContext, edge: dict[str, Any], written: list[dict[str, Any]]
) -> tuple[str, list[str]]:
    """返回 `(语句直接要的模块文件, 导入它之前要先执行的各层 __init__.py)`；`written` 是该行的导入。"""
    importer = str(edge["src"])
    target = ctx.nodes[edge["dst"]].path

    # 连接的终点是名称最终定义处；语句先执行的却是转导链上的第一个文件。
    # 例外是 `from pkg import 子模块`：包里还没有这个属性时，解释器会直接去加载子模块。
    first = str(edge["via"]).split(" -> ", 1)[0] or target
    is_submodule = edge["dst"] == target and any(
        _dotted_parts(target) == (*_dotted_parts(first), f["name"]) for f in written
    )
    module = target if is_submodule else first
    parts = _dotted_parts(module)

    # 绝对导入只初始化语句里写到的那几层；源码根目录（如 src/）即使有 __init__.py 也不会执行。
    root_depth = 0
    for f in written:
        dotted = tuple(str(f["module"] or "").split("."))
        if f["level"] == 0:
            spelled = next((d for d in (dotted, (*dotted, f["name"])) if parts[-len(d) :] == d), None)
            if spelled:
                root_depth = len(parts) - len(spelled)
                break

    # 导入方自己所在的各层包此时已经开始初始化，解释器不会再执行一遍，因此不算新的依赖。
    own_packages = PurePosixPath(importer).parents
    inits = []
    for depth in range(root_depth + 1, len(parts)):
        package = PurePosixPath(*parts[:depth])
        init = str(package / "__init__.py")
        if package not in own_packages and init in ctx.nodes:
            inits.append(init)
    return module, inits


def _runtime_file_graph(ctx: RuleContext) -> dict[str, dict[str, _Load]]:
    """`{文件: {导入它时会执行的文件: 由哪条语句引起}}`，只计模块顶层、被导入时也执行的导入。"""
    graph: dict[str, dict[str, _Load]] = {}
    for e in ctx.edges:
        if e["kind"] not in ("import", "reexport") or e["confidence"] != "确定":
            continue
        src = str(e["src"])
        # 函数内导入的 src 是符号而不是文件，在这里被排除。
        if src not in ctx.nodes or ctx.nodes[src].kind != "file" or e["dst"] not in ctx.nodes:
            continue
        inits: list[str] = []
        module = ctx.nodes[e["dst"]].path
        if ctx.facts_by_path[src][0] == "python":
            written = [f for f in ctx.facts_by_path[src][1].get("imports", ()) if f["line"] == e["line"]]
            if written and all(f["is_script_only"] for f in written):
                continue
            module, inits = _python_loads(ctx, e, written)
        loads = {module: _Load(int(e["line"]))}
        loads.update((init, _Load(int(e["line"]), module)) for init in inits)
        for dst, load in loads.items():
            if dst == src or dst not in ctx.nodes or ctx.nodes[dst].kind != "file":
                continue
            known = graph.setdefault(src, {}).get(dst)
            # 同一依赖既有直接写明的语句又有连带执行的，提示里引用写明的那条更好找。
            if known is None or (known.imported and not load.imported):
                graph[src][dst] = load
    return graph


def _shortest_cycle(graph: dict[str, dict[str, _Load]], start: str) -> list[str]:
    """从 `start` 出发回到 `start` 的最短路径（末尾不重复 `start`）；`start` 必须在某个循环里。"""
    came_from: dict[str, str] = {}
    queue = deque([start])
    while queue:
        cur = queue.popleft()
        for nxt in sorted(graph.get(cur, ())):
            if nxt == start:
                path = [cur]
                while path[-1] != start:
                    path.append(came_from[path[-1]])
                return path[::-1]
            if nxt not in came_from:
                came_from[nxt] = cur
                queue.append(nxt)
    raise ValueError(f"{start} 不在任何循环里")


def check_file_cycle(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K7：模块顶层的运行时导入（含连带执行的包初始化）不得成环。"""
    graph = _runtime_file_graph(ctx)
    for scc in strongly_connected({src: set(loads) for src, loads in graph.items()}):
        path = _shortest_cycle(graph, scc[0])
        hops = []
        for src, dst in zip(path, [*path[1:], path[0]], strict=True):
            load = graph[src][dst]
            why = f"（导入 {load.imported} 时先执行）" if load.imported else ""
            hops.append(f"{src}:{load.line} -> {dst}{why}")
        scope = f"{len(scc)} 个文件"
        if len(path) < len(scc):
            scope += f"互相可达，其中一条经过 {len(path)} 个文件"
        yield CheckIssue(
            rule="K7",
            code="file_cycle",
            severity="error",
            src=scc[0],
            dst=" -> ".join(scc),  # 基线按 (src, dst) 认同一个循环，用排好序的成员才不随路径变化
            message=f"模块顶层运行时导入存在循环（{scope}；是否报错取决于先导入谁）：{'；'.join(hops)}",
            path=path[0],
            line=graph[path[0]][[*path, path[0]][1]].line,
            confidence="确定",
        )


def _is_private_symbol_name(name: str) -> bool:
    if not name or not name.startswith("_"):
        return False
    return not (name.startswith("__") and name.endswith("__"))


def _private_import_hint(ctx: RuleContext, src_file: str, src_sub: str) -> str:
    """测试和工具脚本常要直接碰内部实现，不算破坏生产代码的边界；返回降级说明，空串表示不降。"""
    if is_test_file(src_file):
        return "（测试文件，降为提示）"
    spec = ctx.config.subsystems.get(src_sub)  # 不属于任何子系统的文件没有角色，不降级
    if spec is not None and spec.role == "工具":
        return "（工具子系统，降为提示）"
    return ""


def _private_name_target(edges: list[dict[str, Any]], name: str) -> str:
    """一条 import 语句连出 `edges`，返回其中私有名称 `name` 对应的节点；已有同名符号连接时返回空串。

    模块级变量和改名转出的符号没有自己的连接，只能指到语句所写的那个模块，不能借用同一语句里其他名称的目标。
    """
    if any("::" in e["dst"] and e["dst"].rsplit("::", 1)[1] == name for e in edges):
        return ""
    origins = set()
    for e in edges:
        # 经包转出的符号，`via` 的第一段才是语句所写的模块。
        origin = PurePosixPath(e["via"].split(" -> ")[0] or e["dst"].split("::", 1)[0])
        if name in (origin.stem, origin.parent.name if origin.stem == "__init__" else ""):
            return f"{origin}::{name}"
        origins.add(origin)
    # `from pkg import a, _x` 会同时连到子模块 a 和 pkg 本身；包的 __init__.py 总比子模块层级浅。
    return f"{min(origins, key=lambda o: (o.stem != '__init__', len(o.parts)))}::{name}" if origins else ""


def check_private_import(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K8：不得跨子系统导入以下划线开头的名称（`__dunder__` 除外）；测试与工具导入时只作提示。"""
    names_at: dict[tuple[str, int], set[str]] = {}
    for rel_path, (_, facts) in ctx.facts_by_path.items():
        for imp in facts.get("imports", ()):
            names_at.setdefault((rel_path, int(imp.get("line", 0))), set()).add(str(imp.get("name") or ""))

    seen_k8: set[tuple[str, str]] = set()
    for e, src_sub, dst_sub in ctx.cross_subsystem_edges(IMPORT_KINDS):
        dst = e["dst"]
        if "::" in dst:
            sym_name = dst.split("::", 1)[1].rsplit(".", 1)[-1]
            if _is_private_symbol_name(sym_name):
                src_file = e["path"] or e["src"]
                if e["via"] and sym_name not in names_at.get((src_file, int(e["line"])), {sym_name}):
                    continue  # 对方模块改用公开名称转出，导入方没有碰私有名称
                key = (src_file, dst)
                if key not in seen_k8:
                    seen_k8.add(key)
                    hint = _private_import_hint(ctx, src_file, src_sub)
                    sev = "error" if e["confidence"] == "确定" else "warning"
                    yield CheckIssue(
                        rule="K8",
                        code="private_import",
                        severity="info" if hint else sev,
                        src=src_file,
                        dst=dst,
                        message=f"跨子系统（{src_sub} -> {dst_sub}）导入私有符号 {dst}{hint}",
                        path=src_file,
                        line=int(e["line"]),
                        confidence=str(e["confidence"]),
                    )

    # Also catch Python `from other_sub.mod import _priv_var` where `_priv_var` fell back to module file edge
    edges_at: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for e in ctx.edges:
        if e["kind"] in IMPORT_KINDS:
            edges_at.setdefault((str(e["path"]), int(e["line"])), []).append(e)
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
            dst_id = _private_name_target(edges_at.get((rel_path, ln), []), imp_name)
            dst_sub = ctx.subsystem_of(dst_id.split("::", 1)[0])
            if not dst_sub or dst_sub == src_sub:
                continue
            key = (rel_path, dst_id)
            if key not in seen_k8:
                seen_k8.add(key)
                hint = _private_import_hint(ctx, rel_path, src_sub)
                yield CheckIssue(
                    rule="K8",
                    code="private_import",
                    severity="info" if hint else "error",
                    src=rel_path,
                    dst=dst_id,
                    message=f"跨子系统（{src_sub} -> {dst_sub}）导入私有名称 {dst_id}{hint}",
                    path=rel_path,
                    line=ln,
                    confidence="确定",
                )
