"""连接导图的数据：当前范围的节点、连接，以及范围外的直接邻居。

布局与配色由前端决定；这里只给可以核对的事实。
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from codekeel.config import CodeKeelConfig
from codekeel.index.rollup import ancestor_at_level, build_parent_map, rollup_edges
from codekeel.repos import RepoRegistry, _issue_counts_by_node
from codekeel.view import QueryError
from codekeel.view.cards import load_all_nodes
from codekeel.view.impact import is_test_file

# 子系统不超过此数时，入口直接展示子系统；再多就先看大区。
MAX_SUBSYSTEMS_AT_ENTRY = 40


@dataclass
class _EdgeSum:
    width: int = 0
    raw_count: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)
    by_confidence: dict[str, int] = field(default_factory=dict)

    def add(self, edge: Any) -> None:
        self.width += edge.width
        self.raw_count += edge.raw_count
        for total, part in ((self.by_kind, edge.by_kind), (self.by_confidence, edge.by_confidence)):
            for key, count in part.items():
                total[key] = total.get(key, 0) + count


def _support_nodes(nodes: dict[str, Any], config: CodeKeelConfig) -> set[str]:
    """测试与工具节点：角色声明为“工具”，或其下文件全部是测试文件。"""
    files_under: dict[str, list[str]] = {}
    for node in nodes.values():
        if node.level != 2:
            continue
        cur: str | None = node.id
        while cur is not None and cur in nodes:
            files_under.setdefault(cur, []).append(node.path)
            cur = nodes[cur].parent

    support = {nid for nid, paths in files_under.items() if all(is_test_file(p) for p in paths)}
    support |= {sid for sid, sub in config.subsystems.items() if sub.role == "工具"}
    zones: dict[str, list[str]] = {}
    for node in nodes.values():
        if node.level == 1 and node.parent:
            zones.setdefault(node.parent, []).append(node.id)
    support |= {zone for zone, subs in zones.items() if all(s in support for s in subs)}
    return support


def _zone_layer(zone_id: str, nodes: dict[str, Any], config: CodeKeelConfig) -> int | None:
    """大区内子系统层号一致时返回该层号；不一致就不替它选一个。"""
    layers = {
        config.subsystems[n.id].layer
        for n in nodes.values()
        if n.level == 1 and n.parent == zone_id and n.id in config.subsystems
    }
    return layers.pop() if len(layers) == 1 else None


def _resolve_scope(nodes: dict[str, Any], scope: str | None, level: int) -> str | None:
    if scope:
        for candidate in (scope, f"zone:{scope}"):
            if candidate in nodes:
                return candidate
        raise QueryError(f"未找到导图作用域节点：{scope}")
    if level >= 2:
        # 没有指定范围时取第一个，绝不一次画出全仓文件或函数
        pool = sorted(n.id for n in nodes.values() if n.level == level - 1)
        return pool[0] if pool else None
    return None


def _entry_level(nodes: dict[str, Any], support: set[str]) -> int:
    subsystems = [n for n in nodes.values() if n.level == 1 and n.id not in support]
    return 1 if 0 < len(subsystems) <= MAX_SUBSYSTEMS_AT_ENTRY else 0


def _neighbor_grouper(
    scope: str,
    level: int,
    parents: dict[str, str | None],
    levels: dict[str, int],
) -> Callable[[str], str]:
    """范围外的节点归并到子系统；看单个文件时，同一子系统内的邻居保留到文件。"""
    home = ancestor_at_level(scope, 1, parents, levels) if levels.get(scope, 0) >= 1 else None

    def group(node_id: str) -> str:
        subsystem = ancestor_at_level(node_id, 1, parents, levels)
        if level == 3 and subsystem == home:
            return ancestor_at_level(node_id, 2, parents, levels)
        return subsystem

    return group


def _collect_edges(
    conn: sqlite3.Connection,
    level: int,
    scope: str | None,
    focused: set[str],
) -> dict[tuple[str, str], _EdgeSum]:
    parents, levels = build_parent_map(conn)
    rolled = rollup_edges(conn, level=level, scope_node=scope)
    group = _neighbor_grouper(scope, level, parents, levels) if scope else (lambda node_id: node_id)
    sums: dict[tuple[str, str], _EdgeSum] = {}
    for edge in rolled.cross_edges:
        src = edge.src if edge.src in focused else group(edge.src)
        dst = edge.dst if edge.dst in focused else group(edge.dst)
        if src == dst or (src not in focused and dst not in focused) or scope in (src, dst):
            continue
        sums.setdefault((src, dst), _EdgeSum()).add(edge)
    return sums


def _breadcrumbs(nodes: dict[str, Any], scope: str | None) -> list[dict[str, Any]]:
    chain: list[dict[str, Any]] = []
    cur = scope
    while cur is not None and cur in nodes:
        chain.append({"id": cur, "level": nodes[cur].level, "label": nodes[cur].name})
        cur = nodes[cur].parent
    return [{"id": None, "level": 0, "label": "系统"}, *reversed(chain)]


def api_graph(
    registry: RepoRegistry,
    repo_name: str | None,
    *,
    level: int | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    """返回当前范围的节点与连接；`level` 省略时按子系统数量选择入口层级。

    Invariant:
        范围内的节点按 `level` 展示，范围外的只归并成邻居，连接数不丢失。
    """
    if level is not None and level not in (0, 1, 2, 3):
        raise QueryError(f"导图层级 level 必须为 0..3，收到：{level}")

    entry = registry.resolve_repo(repo_name)
    with registry.open_ctx(entry) as ctx:
        nodes = load_all_nodes(ctx.conn)
        config = ctx.config
        support = _support_nodes(nodes, config)
        if level is None:
            level = _entry_level(nodes, support)
        scope = _resolve_scope(nodes, scope, level)
        parents, levels = build_parent_map(ctx.conn)
        _, issue_counts = _issue_counts_by_node(ctx.conn, config, entry.root)

        child_counts = Counter(n.parent for n in nodes.values() if n.parent)
        focused = sorted(
            (n for n in nodes.values() if n.level == level and (scope is None or n.parent == scope)),
            key=lambda n: (n.line_start, n.name, n.id),
        )
        focused_ids = {n.id for n in focused}
        sums = _collect_edges(ctx.conn, level, scope, focused_ids)
        neighbors = sorted({nid for pair in sums for nid in pair} - focused_ids)

        def fmt(node: Any, external: bool) -> dict[str, Any]:
            subsystem = config.subsystems.get(
                ancestor_at_level(node.id, 1, parents, levels) if node.level >= 1 else ""
            )
            layer = _zone_layer(node.id, nodes, config) if node.level == 0 else None
            return {
                "id": node.id,
                "parent": node.parent,
                "level": node.level,
                "kind": node.kind,
                "lang": node.lang,
                "name": node.name,
                "path": node.path,
                "line_start": node.line_start,
                "line_end": node.line_end,
                "is_planned": bool(node.is_planned),
                "is_external": external,
                "is_support": node.id in support or is_test_file(node.path),
                "role": subsystem.role if subsystem else "",
                "layer": subsystem.layer if subsystem else layer,
                "summary": "" if node.level < 2 and config.auto_partitioned else node.summary or "",
                "child_count": child_counts.get(node.id, 0),
                "issue_count": issue_counts.get(node.id, 0),
                "can_drill": node.level < 3,
            }

        return {
            "ok": True,
            "repo": entry.name,
            "level": level,
            "scope": scope,
            "breadcrumbs": _breadcrumbs(nodes, scope),
            "layers": [
                {"layer": num, "name": cfg.name} for num, cfg in sorted(config.layers.items(), reverse=True)
            ],
            "nodes": [fmt(n, False) for n in focused]
            + [fmt(nodes[nid], True) for nid in neighbors if nid in nodes],
            "edges": [
                {
                    "src": src,
                    "dst": dst,
                    "width": total.width,
                    "raw_count": total.raw_count,
                    "by_kind": total.by_kind,
                    "by_confidence": total.by_confidence,
                }
                for (src, dst), total in sorted(sums.items())
            ],
        }
