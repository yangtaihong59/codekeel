"""Five-level zoom card renderers (L0-L4) and index freshness context (Sections 2, 3.5, 5.1-5.5)."""

from __future__ import annotations

import sqlite3
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codekeel.adapters.graph_engine import analyze_dominators
from codekeel.config import CodeKeelConfig, format_position, load_config
from codekeel.index.builder import IndexBuilder
from codekeel.index.depth import compute_subsystem_depth
from codekeel.index.rollup import (
    NodeLookup,
    RolledEdge,
    ancestor_at_level,
    build_parent_map,
    rollup_edges,
)
from codekeel.index.schema import LOCK_TIMEOUT_S, NodeRecord, row_to_node
from codekeel.index.shared_cache import (
    CacheStats,
    SharedFactCache,
    resolve_shared_cache_location,
)
from codekeel.output import (
    LEVEL_BUDGETS,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
    format_author_note,
    format_summary,
    sanitize_source_text,
    truncate_utf8,
)
from codekeel.view import coverage
from codekeel.view.impact import (
    ImpactReport,
    compute_impact,
    format_unresolved_site,
    full_blind_spot_command,
    is_test_file,
)

_CONF_RANK: dict[str, int] = {"确定": 0, "推断": 1, "声明": 2}
_CALLER_KIND_RANK: dict[str, int] = {
    "call": 0,
    "implement": 1,
    "inherit": 2,
    "register": 3,
    "consume": 4,
    "use_type": 5,
}
_IMPORT_EDGE_KINDS = frozenset({"import", "import_type", "reexport"})
_TYPE_CALLER_KINDS = frozenset({"call", "implement", "inherit", "register", "use_type"})
_FN_CALLER_KINDS = frozenset({"call", "register"})
_DEFAULT_CALLER_KINDS = {
    "class": _TYPE_CALLER_KINDS, "type": _TYPE_CALLER_KINDS, "port": _TYPE_CALLER_KINDS,
    "const": frozenset({"read"}), "function": _FN_CALLER_KINDS, "method": _FN_CALLER_KINDS,
}
_FLOW_EDGE_KINDS: frozenset[str] = frozenset(
    {"call", "register", "provide", "consume", "implement"}
)


class QueryError(RuntimeError):
    """Raised on invalid query arguments, missing index, or configuration errors (exit code 2)."""


@dataclass(frozen=True)
class QueryResult:
    """Unified query output shared identically between CLI and MCP."""

    status: str  # "ok" | "ambiguous" | "not_found"
    level: str   # "L0" | "L1" | "L2" | "L3" | "L4" | "trace" | "candidates" | "not_found"
    text: str
    data: dict[str, Any]
    stale_warning: str | None = None
    truncated: bool = False


@dataclass
class IndexContext:
    """Read-only database handle + loaded config + staleness metadata for one query."""

    repo_root: Path
    conn: sqlite3.Connection
    config: CodeKeelConfig
    stale_count: int
    stale_warning: str | None
    db_path: Path
    tool_failures: tuple[dict[str, Any], ...] = ()
    cache_stats: CacheStats | None = None


@contextmanager
def open_fresh_index(
    repo_root: str | Path,
    *,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    readonly_index: bool = False,
    no_cache: bool = False,
    scip_paths: Sequence[str | Path] = (),
    clangd_paths: Sequence[str | Path] = (),
    compile_commands: str | Path | None = None,
) -> Iterator[IndexContext]:
    """Check index freshness, incrementally update when possible, and yield a read-only IndexContext."""
    root = Path(repo_root).resolve()
    if not root.exists() or not root.is_dir():
        raise QueryError(f"仓库路径不存在或不是目录：{root}")

    builder = IndexBuilder(
        root,
        config_path=config_path,
        db_path=db_path,
        scip_paths=scip_paths,
        clangd_paths=clangd_paths,
        compile_commands=compile_commands,
        no_cache=no_cache,
    )
    try:
        staleness = builder.check_staleness()
    except Exception as exc:
        raise QueryError(f"检查索引状态失败：{exc}") from exc

    stale_count = 0
    stale_warning: str | None = None
    cache_stats: CacheStats | None = None
    memory_conn: sqlite3.Connection | None = None
    memory_cfg: CodeKeelConfig | None = None

    if staleness.is_stale or no_cache:
        if readonly_index and not no_cache:
            if not builder.db_path.exists():
                raise QueryError(
                    f"只读模式下找不到索引数据库：{builder.db_path}"
                )
            stale_count = staleness.stale_count
            if stale_count > 0:
                stale_warning = f"警告：索引有 {stale_count} 个文件过期"
            elif staleness.config_changed:
                stale_warning = "警告：索引有 0 个文件过期（配置已变更）"
        else:
            try:
                build_res = builder.build(force=no_cache)
                cache_stats = build_res.cache_stats
            except (OSError, PermissionError, sqlite3.Error) as exc:
                if staleness.db_missing:
                    # Read-only repository filesystem without an existing index:
                    # transparently fall back to an in-memory index without failing.
                    try:
                        memory_conn, memory_cfg, build_res = builder.build_into_memory(force=no_cache)
                        cache_stats = build_res.cache_stats
                    except Exception as mem_exc:
                        raise QueryError(
                            f"无法创建或更新索引数据库 {builder.db_path}：{exc}"
                        ) from mem_exc
                else:
                    stale_count = staleness.stale_count
                    if stale_count > 0:
                        stale_warning = f"警告：索引有 {stale_count} 个文件过期，更新失败（{exc}）"
                    elif staleness.config_changed:
                        stale_warning = f"警告：索引有 0 个文件过期（配置已变更），更新失败（{exc}）"
            except Exception as exc:
                raise QueryError(f"更新索引失败：{exc}") from exc

    if memory_conn is not None and memory_cfg is not None:
        try:
            yield IndexContext(
                repo_root=root,
                conn=memory_conn,
                config=memory_cfg,
                stale_count=0,
                stale_warning=None,
                db_path=Path(":memory:"),
                cache_stats=cache_stats,
            )
        finally:
            memory_conn.close()
        return

    if not builder.db_path.exists():
        raise QueryError(f"索引数据库不存在：{builder.db_path}")

    conn = sqlite3.connect(f"file:{builder.db_path}?mode=ro", uri=True, timeout=LOCK_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    try:
        indexed_files = [
            row["path"] for row in conn.execute("SELECT path FROM files ORDER BY path").fetchall()
        ]
        if cache_stats is None:
            loc = resolve_shared_cache_location(root, no_cache=no_cache, explicit_db_path=db_path)
            cache_stats = CacheStats(
                mode=loc.mode,
                cache_dir=str(loc.cache_dir) if loc.cache_dir is not None else None,
                files_total=len(indexed_files),
                hits=len(indexed_files),
                misses=0,
                local_hits=len(indexed_files),
                shared_hits=0,
                snapshot_hit=False,
            )
            if not readonly_index and not no_cache:
                with SharedFactCache(root, location=loc, explicit_db_path=db_path) as sc:
                    sc.record_run_stats(cache_stats)
        try:
            config = load_config(root, config_path, discovered_files=indexed_files)
        except Exception as exc:
            raise QueryError(f"加载配置失败：{exc}") from exc
        tool_failures, banner = coverage.tool_failures_banner(conn)
        if banner:
            stale_warning = f"{banner}\n{stale_warning}" if stale_warning else banner
        yield IndexContext(
            repo_root=root,
            conn=conn,
            config=config,
            stale_count=stale_count,
            stale_warning=stale_warning,
            db_path=builder.db_path,
            tool_failures=tool_failures,
            cache_stats=cache_stats,
        )
    finally:
        conn.close()


def load_all_nodes(conn: sqlite3.Connection) -> dict[str, NodeRecord]:
    return {
        row["id"]: row_to_node(row)
        for row in conn.execute("SELECT * FROM nodes").fetchall()
    }


def _read_story_thesis(repo_root: Path) -> str:
    """取 `KEEL_STORY.md` 里“主旨”小节的第一行正文；没有这个小节时取全文第一行正文。"""
    try:
        raw = (repo_root / "KEEL_STORY.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    first = ""
    in_thesis = False
    for line in raw.splitlines():
        text = line.strip()
        if text.startswith("#"):
            # 一级标题常写成“某某主旨”，那是文件名，不是小节
            in_thesis = text.startswith("##") and "主旨" in text
        elif text and text not in ("---", "***", "```") and not text.startswith(">"):
            if in_thesis:
                return truncate_utf8(sanitize_source_text(text), 180)
            first = first or text
    return truncate_utf8(sanitize_source_text(first), 180)


def _format_rolled_edge_meta(edge: RolledEdge) -> str:
    kinds = ", ".join(f"{k}:{v}" for k, v in edge.by_kind.items() if v > 0)
    confs = ", ".join(f"{k}:{v}" for k, v in edge.by_confidence.items() if v > 0)
    parts = [p for p in (kinds, confs) if p]
    return f"({'; '.join(parts)})" if parts else ""


def _strip_zone_prefix(node_id: str) -> str:
    return node_id.removeprefix("zone:")


def _descendant_ids(root_id: str, parents: dict[str, str | None]) -> set[str]:
    children: dict[str, list[str]] = {}
    for nid, par in parents.items():
        if par is not None:
            children.setdefault(par, []).append(nid)
    seen: set[str] = {root_id}
    stack = [root_id]
    while stack:
        cur = stack.pop()
        for ch in children.get(cur, ()):
            if ch not in seen:
                seen.add(ch)
                stack.append(ch)
    return seen


def _has_call_path(
    adj: dict[str, set[str]],
    parents: dict[str, str | None],
    src_id: str,
    dst_id: str,
    valid_nodes: set[str],
) -> bool:
    if src_id not in valid_nodes or dst_id not in valid_nodes:
        return False
    start_nodes = _descendant_ids(src_id, parents)
    goal_nodes = _descendant_ids(dst_id, parents)
    queue: deque[str] = deque(start_nodes)
    visited: set[str] = set(start_nodes)
    while queue:
        cur = queue.popleft()
        for nxt in adj.get(cur, ()):
            if nxt in goal_nodes:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def _signature_file_counts(impact: ImpactReport) -> str:
    text = f"{len(impact.signature_files)} 个文件"
    if not impact.signature_test_file_count:
        return text
    return (
        f"{text}（生产 {impact.signature_production_file_count}，"
        f"测试 {impact.signature_test_file_count}）"
    )


def _short_symbol_label(node_id: str) -> str:
    if "::" in node_id:
        return node_id.split("::", 1)[1]
    return node_id


def _subsystem_role_layer(config: CodeKeelConfig, sub_id: str) -> tuple[str, int | None]:
    sub = config.subsystems.get(sub_id)
    if sub is not None:
        return sub.role, sub.layer
    return "", None


def _build_prefix(stale_warning: str | None, header_lines: list[str]) -> list[str]:
    prefix: list[str] = []
    if stale_warning:
        prefix.append(stale_warning)
    prefix.append(SOURCE_DATA_NOTICE)
    prefix.extend(header_lines)
    return prefix


# ---------------------------------------------------------------------------
# L0: System Overview (<= 2.5 KiB)
# ---------------------------------------------------------------------------


def render_l0(ctx: IndexContext) -> QueryResult:
    """Render L0 system map: thesis, zones, inter-zone rolled edges, verified flows, and blind spots."""
    conn = ctx.conn
    config = ctx.config
    nodes = load_all_nodes(conn)
    parents, levels = build_parent_map(conn)

    zones = sorted(
        (n for n in nodes.values() if n.level == 0 and n.kind == "zone"),
        key=lambda n: n.name,
    )
    subsystems = [n for n in nodes.values() if n.level == 1 and n.kind == "subsystem"]
    files = [n for n in nodes.values() if n.level == 2 and n.kind == "file"]

    sub_count_by_zone: dict[str, int] = {}
    for s in subsystems:
        if s.parent:
            sub_count_by_zone[s.parent] = sub_count_by_zone.get(s.parent, 0) + 1

    file_count_by_zone: dict[str, int] = {}
    for f in files:
        zid = ancestor_at_level(f.id, 0, parents, levels)
        file_count_by_zone[zid] = file_count_by_zone.get(zid, 0) + 1

    rolled = rollup_edges(conn, level=0)

    # Traffic per zone for importance ordering
    traffic_by_zone: dict[str, int] = {}
    for e in rolled.cross_edges:
        traffic_by_zone[e.src] = traffic_by_zone.get(e.src, 0) + e.width
        traffic_by_zone[e.dst] = traffic_by_zone.get(e.dst, 0) + e.width

    # 声明了层号就从外到内排，工具与测试放最后；没有层号时按连接数排
    declared: dict[str, list[Any]] = {}
    for s in subsystems:
        if s.parent and s.id in config.subsystems:
            declared.setdefault(s.parent, []).append(config.subsystems[s.id])

    def _zone_rank(z: Any) -> tuple[Any, ...]:
        subs = declared.get(z.id, [])
        layers = [sub.layer for sub in subs if sub.layer is not None]
        return (
            bool(subs) and all(sub.role == "工具" for sub in subs),
            -max(layers, default=-1),
            -traffic_by_zone.get(z.id, 0),
            -file_count_by_zone.get(z.id, 0),
            z.name,
        )

    zones_ranked = sorted(zones, key=_zone_rank)

    # Verify flows (Section 6)
    flow_adj: dict[str, set[str]] = {}
    for row in conn.execute("SELECT src, dst, kind FROM edges").fetchall():
        if row["kind"] in _FLOW_EDGE_KINDS:
            flow_adj.setdefault(row["src"], set()).add(row["dst"])

    valid_ids = set(nodes)
    flows_data: list[dict[str, Any]] = []
    flow_lines: list[str] = []
    for fid in sorted(config.flows):
        flow = config.flows[fid]
        links: list[dict[str, Any]] = []
        parts: list[str] = []
        all_verified = True
        for idx, step in enumerate(flow.steps):
            label = _short_symbol_label(step)
            if idx == 0:
                parts.append(label)
                continue
            prev = flow.steps[idx - 1]
            verified = _has_call_path(flow_adj, parents, prev, step, valid_ids)
            links.append({"src": prev, "dst": step, "verified": verified})
            if verified:
                parts.append(f"-> {label}")
            else:
                all_verified = False
                parts.append(f"-[未证实]-> {label}")
        chain_str = " ".join(parts)
        title_str = sanitize_source_text(flow.title)
        marker = "" if all_verified else " [含未证实]"
        flow_lines.append(f"  {flow.id} {title_str}: {chain_str}{marker}")
        flows_data.append(
            {
                "id": flow.id,
                "title": title_str,
                "steps": list(flow.steps),
                "links": links,
                "verified": all_verified,
            }
        )

    # Blind spots (parse errors + total unresolved)
    unresolved_total = int(conn.execute("SELECT COUNT(*) FROM unresolved").fetchone()[0])
    parse_error_rows = conn.execute(
        "SELECT path, parse_error FROM files WHERE parse_error IS NOT NULL ORDER BY path"
    ).fetchall()
    parse_errors = [{"path": r["path"], "error": r["parse_error"]} for r in parse_error_rows]

    story_thesis = _read_story_thesis(ctx.repo_root)
    yaml_thesis = sanitize_source_text(config.thesis)

    auto_tag = " [自动划分]" if config.auto_partitioned else ""
    header_lines = [f"系统总览 (L0){auto_tag}"]
    if yaml_thesis:
        header_lines.append(f"主旨    {yaml_thesis}")
    if story_thesis and story_thesis != yaml_thesis:
        header_lines.append(f"故事    {story_thesis}")

    zone_lines = [
        f"  {z.name}   {sub_count_by_zone.get(z.id, 0)} 个子系统，{file_count_by_zone.get(z.id, 0)} 个文件"
        for z in zones_ranked
    ]
    edge_lines = [
        f"  {_strip_zone_prefix(e.src)} ──{e.width}──> {_strip_zone_prefix(e.dst)}   {_format_rolled_edge_meta(e)}"
        for e in rolled.cross_edges
    ]

    blind_parts: list[str] = []
    if unresolved_total > 0:
        blind_parts.append(f"{unresolved_total} 处调用无法判定")
    if parse_errors:
        err_names = ", ".join(pe["path"] for pe in parse_errors[:5])
        extra = f" 等 {len(parse_errors)} 个" if len(parse_errors) > 5 else ""
        blind_parts.append(f"{len(parse_errors)} 个文件解析失败：{err_names}{extra}")
    blind_line = f"盲区    {'；'.join(blind_parts)}" if blind_parts else "盲区    无"

    next_zone = zones_ranked[0].name if zones_ranked else "<zone>"
    suffix_lines = [blind_line, f"下一步  codekeel zoom {next_zone} --level 1"]

    sections = [
        TruncatableSection(
            key="zones",
            header=f"大区 {len(zones_ranked)}",
            items=zone_lines,
            follow_up="codekeel zoom --level 1",
            priority=3,
            empty_line="  无",
            item_unit="个大区",
        ),
        TruncatableSection(
            key="edges",
            header=f"大区连接 {len(edge_lines)}",
            items=edge_lines,
            follow_up="codekeel zoom --level 1",
            priority=2,
            empty_line="  无",
            item_unit="条连接",
        ),
    ]
    if flow_lines:
        sections.append(
            TruncatableSection(
                key="flows",
                header=f"主流程 {len(flow_lines)}",
                items=flow_lines,
                follow_up="codekeel orient <step>",
                priority=1,
                item_unit="条流程",
            )
        )

    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["L0"],
        prefix_lines=_build_prefix(ctx.stale_warning, header_lines),
        sections=sections,
        suffix_lines=suffix_lines,
    )

    data: dict[str, Any] = {
        "level": "L0",
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx.stale_count,
        "stale_warning": ctx.stale_warning,
        "auto_partitioned": config.auto_partitioned,
        "thesis": yaml_thesis,
        "story_thesis": story_thesis,
        "zones": [
            {
                "id": z.id,
                "name": z.name,
                "subsystem_count": sub_count_by_zone.get(z.id, 0),
                "file_count": file_count_by_zone.get(z.id, 0),
            }
            for z in zones_ranked
        ],
        "edges": [
            {
                "src": e.src,
                "dst": e.dst,
                "src_name": _strip_zone_prefix(e.src),
                "dst_name": _strip_zone_prefix(e.dst),
                "width": e.width,
                "raw_count": e.raw_count,
                "by_kind": e.by_kind,
                "by_confidence": e.by_confidence,
            }
            for e in rolled.cross_edges
        ],
        "flows": flows_data,
        "blind_spots": {
            "unresolved_count": unresolved_total,
            "parse_errors": parse_errors,
        },
        "truncated": fitted.truncated,
        "omitted": fitted.omitted_counts,
        "follow_ups": list(fitted.follow_ups),
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ok",
        level="L0",
        text=fitted.text,
        data=data,
        stale_warning=ctx.stale_warning,
        truncated=fitted.truncated,
    )


# ---------------------------------------------------------------------------
# L1: Zone / Subsystems Overview (<= 4 KiB)
# ---------------------------------------------------------------------------


def render_l1(ctx: IndexContext, zone_id: str | None = None) -> QueryResult:
    """Render L1 subsystem map for a zone (or all zones when zone_id is None)."""
    conn = ctx.conn
    config = ctx.config
    nodes = load_all_nodes(conn)

    if zone_id is not None:
        canon_zone = zone_id if zone_id.startswith("zone:") else f"zone:{zone_id}"
        if canon_zone not in nodes or nodes[canon_zone].kind != "zone":
            raise QueryError(f"未找到大区：{zone_id}")
        target_zone = canon_zone
        zone_display = _strip_zone_prefix(target_zone)
    else:
        target_zone = None
        zone_display = "全部"

    subsystems = [
        n
        for n in nodes.values()
        if n.level == 1
        and n.kind == "subsystem"
        and (target_zone is None or n.parent == target_zone)
    ]
    sub_ids = {s.id for s in subsystems}

    files = [n for n in nodes.values() if n.level == 2 and n.kind == "file"]
    file_count_by_sub: dict[str, int] = {}
    scope_file_paths: set[str] = set()
    for f in files:
        if f.parent in sub_ids:
            file_count_by_sub[f.parent] = file_count_by_sub.get(f.parent, 0) + 1
            scope_file_paths.add(f.path)

    rolled = rollup_edges(conn, level=1, scope_node=target_zone)
    traffic: dict[str, int] = {}
    for e in rolled.cross_edges:
        traffic[e.src] = traffic.get(e.src, 0) + e.width
        traffic[e.dst] = traffic.get(e.dst, 0) + e.width

    subs_ranked = sorted(
        subsystems,
        key=lambda s: (-traffic.get(s.id, 0), -file_count_by_sub.get(s.id, 0), s.id),
    )

    # Owned objects per subsystem
    owned_objects: dict[str, list[str]] = {}
    for obj in config.objects.values():
        owned_objects.setdefault(obj.owner, []).append(obj.name)

    sub_lines: list[str] = []
    subs_data: list[dict[str, Any]] = []
    for s in subs_ranked:
        sub_cfg = config.subsystems.get(s.id)
        role, layer = _subsystem_role_layer(config, s.id)
        claim = format_summary(sub_cfg.claim if sub_cfg else s.summary, max_bytes=120)
        homes = list(owned_objects.get(s.id, ()))
        if sub_cfg:
            for h in sub_cfg.home:
                if h not in homes:
                    homes.append(h)
        home_part = f" | 负责: {', '.join(homes)}" if homes else ""
        fcnt = file_count_by_sub.get(s.id, 0)
        sub_lines.append(f"  {s.id}   [{format_position(role, layer)}]   {fcnt} 个文件   {claim}{home_part}")
        subs_data.append(
            {
                "id": s.id,
                "zone": _strip_zone_prefix(s.parent or ""),
                "layer": layer,
                "role": role,
                "file_count": fcnt,
                "claim": claim,
                "home": homes,
            }
        )

    edge_lines = [
        f"  {e.src} ──{e.width}──> {e.dst}   {_format_rolled_edge_meta(e)}"
        for e in rolled.cross_edges
    ]

    # Blind spots in scope
    if scope_file_paths:
        placeholders = ",".join("?" for _ in scope_file_paths)
        path_list = sorted(scope_file_paths)
        unresolved_count = int(
            conn.execute(
                f"SELECT COUNT(*) FROM unresolved WHERE path IN ({placeholders})",
                path_list,
            ).fetchone()[0]
        )
        pe_rows = conn.execute(
            f"SELECT path, parse_error FROM files WHERE parse_error IS NOT NULL AND path IN ({placeholders}) ORDER BY path",
            path_list,
        ).fetchall()
    else:
        unresolved_count = 0
        pe_rows = []
    parse_errors = [{"path": r["path"], "error": r["parse_error"]} for r in pe_rows]

    blind_parts: list[str] = []
    if unresolved_count > 0:
        blind_parts.append(f"{unresolved_count} 处调用无法判定")
    if parse_errors:
        blind_parts.append(
            f"{len(parse_errors)} 个文件解析失败：{', '.join(pe['path'] for pe in parse_errors[:5])}"
        )
    blind_line = f"盲区    {'；'.join(blind_parts)}" if blind_parts else "盲区    无"

    auto_tag = " [自动划分]" if config.auto_partitioned else ""
    header_lines = [f"大区 {zone_display} (L1){auto_tag}"]
    next_sub = subs_ranked[0].id if subs_ranked else "<subsystem>"
    suffix_lines = [blind_line, f"下一步  codekeel zoom {next_sub} --level 2"]

    sections = [
        TruncatableSection(
            key="subsystems",
            header=f"子系统 {len(subs_ranked)}",
            items=sub_lines,
            follow_up=f"codekeel zoom {next_sub} --level 2",
            priority=2,
            empty_line="  无",
            item_unit="个子系统",
        ),
        TruncatableSection(
            key="edges",
            header=f"子系统连接 {len(edge_lines)}",
            items=edge_lines,
            follow_up=f"codekeel zoom {next_sub} --level 2",
            priority=1,
            empty_line="  无",
            item_unit="条连接",
        ),
    ]

    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["L1"],
        prefix_lines=_build_prefix(ctx.stale_warning, header_lines),
        sections=sections,
        suffix_lines=suffix_lines,
    )

    data: dict[str, Any] = {
        "level": "L1",
        "zone": zone_display,
        "zone_id": target_zone,
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx.stale_count,
        "stale_warning": ctx.stale_warning,
        "auto_partitioned": config.auto_partitioned,
        "subsystems": subs_data,
        "edges": [
            {
                "src": e.src,
                "dst": e.dst,
                "width": e.width,
                "raw_count": e.raw_count,
                "by_kind": e.by_kind,
                "by_confidence": e.by_confidence,
            }
            for e in rolled.cross_edges
        ],
        "blind_spots": {
            "unresolved_count": unresolved_count,
            "parse_errors": parse_errors,
        },
        "truncated": fitted.truncated,
        "omitted": fitted.omitted_counts,
        "follow_ups": list(fitted.follow_ups),
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ok",
        level="L1",
        text=fitted.text,
        data=data,
        stale_warning=ctx.stale_warning,
        truncated=fitted.truncated,
    )


# ---------------------------------------------------------------------------
# L2: Subsystem Card (<= 8 KiB, Section 5.4)
# ---------------------------------------------------------------------------


def render_l2(ctx: IndexContext, sub_id: str, *, namesakes: Sequence[str] = ()) -> QueryResult:
    """Render L2 Subsystem Card per Section 5.4.

    `namesakes` are symbol IDs sharing the subsystem's ID, noted at the end of the card.
    """
    conn = ctx.conn
    config = ctx.config
    nodes = load_all_nodes(conn)
    parents, levels = build_parent_map(conn)

    sub_node = nodes.get(sub_id)
    if sub_node is None or sub_node.kind != "subsystem":
        raise QueryError(f"未找到子系统：{sub_id}")

    sub_cfg = config.subsystems.get(sub_id)
    role, layer = _subsystem_role_layer(config, sub_id)
    claim = format_summary(sub_cfg.claim if sub_cfg else sub_node.summary)

    # Owned objects + home concepts
    owns: list[str] = []
    for obj in sorted(config.objects.values(), key=lambda o: o.name):
        if obj.owner == sub_id:
            owns.append(obj.name)
    if sub_cfg:
        for h in sub_cfg.home:
            if h not in owns:
                owns.append(h)

    sub_files = sorted(
        (n for n in nodes.values() if n.level == 2 and n.kind == "file" and n.parent == sub_id),
        key=lambda f: f.path,
    )
    sub_file_set = {f.path for f in sub_files}

    # Public top-level exports inside this subsystem (functions, classes, types, ports, and constants)
    public_symbols = [
        n
        for n in nodes.values()
        if n.level == 3
        and n.is_public == 1
        and n.kind in ("function", "class", "type", "port", "const")
        and n.path in sub_file_set
    ]

    # Count external and total uses for each public symbol (including methods for classes)
    all_edges = conn.execute(
        "SELECT src, dst, kind, confidence, path, line FROM edges"
    ).fetchall()

    # Map every symbol/method inside sub_id to its top-level L3 symbol
    top_for_node: dict[str, str] = {}
    for sym in public_symbols:
        top_for_node[sym.id] = sym.id
    for n in nodes.values():
        if n.level == 4 and n.parent in top_for_node:
            top_for_node[n.id] = n.parent

    ext_use_sites: dict[str, set[tuple[str, str, int]]] = {s.id: set() for s in public_symbols}
    all_use_sites: dict[str, set[tuple[str, str, int]]] = {s.id: set() for s in public_symbols}
    use_kinds = {"call", "import", "inherit", "implement", "use_type", "register", "consume", "read", "import_type"}

    for e in all_edges:
        if e["kind"] not in use_kinds:
            continue
        top_id = top_for_node.get(e["dst"])
        if top_id is None:
            continue
        if e["src"] == top_id or top_for_node.get(e["src"]) == top_id:
            continue
        site = (e["src"], e["path"], int(e["line"]))
        all_use_sites[top_id].add(site)
        src_sub = ancestor_at_level(e["src"], 1, parents, levels) if e["src"] in levels else ""
        if src_sub != sub_id:
            ext_use_sites[top_id].add(site)

    exports_ranked = sorted(
        public_symbols,
        key=lambda s: (-len(ext_use_sites[s.id]), -len(all_use_sites[s.id]), s.name, s.id),
    )

    export_lines: list[str] = []
    exports_data: list[dict[str, Any]] = []
    for sym in exports_ranked:
        ext_cnt = len(ext_use_sites[sym.id])
        tot_cnt = len(all_use_sites[sym.id])
        shown_uses = ext_cnt if ext_cnt > 0 else tot_cnt
        sig = sanitize_source_text(sym.signature or sym.name)
        sig_short = truncate_utf8(sig, 84)
        loc_part = f"{Path(sym.path).name}:L{sym.line_start}-{sym.line_end}" if sym.path and sym.line_start > 0 else ""
        summary = format_summary(sym.summary, max_bytes=100)
        export_lines.append(f"  {sig_short}   {loc_part}   {shown_uses} 处使用   {summary}")
        exports_data.append(
            {
                "id": sym.id,
                "name": sym.name,
                "kind": sym.kind,
                "signature": sig,
                "path": sym.path,
                "line_start": sym.line_start,
                "line_end": sym.line_end,
                "external_uses": ext_cnt,
                "total_uses": tot_cnt,
                "uses": shown_uses,
                "summary": summary,
            }
        )

    # Inter-subsystem connections (L1 rollup scoped to sub_id)
    sub_rolled = rollup_edges(conn, level=1, scope_node=sub_id)
    used_by = [e for e in sub_rolled.cross_edges if e.dst == sub_id]
    uses = [e for e in sub_rolled.cross_edges if e.src == sub_id]

    ext_un = () if used_by else coverage.relevant_unanalyzed_files(conn, sub_node, sub_file_set)
    used_by_str = (
        " | ".join(f"{e.src} {e.width}" for e in used_by) if used_by
        else (f"已分析文件中无（{coverage.unanalyzed_note(ext_un, '使用方')}）" if ext_un else "无")
    )
    uses_str = " | ".join(f"{e.dst} {e.width}" for e in uses) if uses else "无"

    # Internal file-to-file connections (L2 rollup internal_only)
    internal_rolled = rollup_edges(conn, level=2, scope_node=sub_id, internal_only=True)
    internal_file_edges = [
        e
        for e in internal_rolled.cross_edges
        if e.src in sub_file_set and e.dst in sub_file_set
    ]
    internal_lines = [
        f"  {Path(e.src).name} -> {Path(e.dst).name}   ({e.width})"
        for e in internal_file_edges
    ]

    # Lengauer-Tarjan dominator tree & encapsulation bypass analysis (rustworkx)
    ext_callers_by_file: dict[str, list[str]] = {}
    for e in all_edges:
        if e["kind"] not in use_kinds:
            continue
        dst_file = e["dst"].split("::", 1)[0]
        src_file = e["path"] or e["src"].split("::", 1)[0]
        if dst_file in sub_file_set and src_file not in sub_file_set and not is_test_file(src_file):
            ext_callers_by_file.setdefault(dst_file, []).append(src_file)
    dom_analysis = analyze_dominators(
        [f.path for f in sub_files if not is_test_file(f.path)],
        [(e.src, e.dst) for e in internal_file_edges],
        ext_callers_by_file,
    )
    dom_lines: list[str] = []
    for gw, privs in list(dom_analysis.dominated_subgraphs.items())[:4]:
        priv_names = ", ".join(Path(p).name for p in privs[:4]) + ("…" if len(privs) > 4 else "")
        dom_lines.append(f"  门面支配  {Path(gw).name} 独占支配 {len(privs)} 个内部文件：{priv_names}")
    for bp in dom_analysis.bypasses[:3]:
        callers = ", ".join(Path(c).name for c in bp.bypass_callers[:3])
        dom_lines.append(
            f"  封装绕过  {callers} 绕过门面 {Path(bp.gateway).name} 直接访问 {Path(bp.internal_target).name}"
        )

    # File list inside subsystem
    file_lines = [
        f"  {f.path}   {f.line_end} 行   {format_summary(f.summary, max_bytes=80)}"
        for f in sub_files
    ]

    # Blind spots: unresolved + parse_error files in this subsystem
    if sub_file_set:
        placeholders = ",".join("?" for _ in sub_file_set)
        path_list = sorted(sub_file_set)
        unresolved_count = int(
            conn.execute(
                f"SELECT COUNT(*) FROM unresolved WHERE path IN ({placeholders})",
                path_list,
            ).fetchone()[0]
        )
        pe_rows = conn.execute(
            f"SELECT path, parse_error FROM files WHERE parse_error IS NOT NULL AND path IN ({placeholders}) ORDER BY path",
            path_list,
        ).fetchall()
    else:
        unresolved_count = 0
        pe_rows = []
    parse_errors = [{"path": r["path"], "error": r["parse_error"]} for r in pe_rows]

    blind_parts: list[str] = []
    if unresolved_count > 0:
        blind_parts.append(f"{unresolved_count} 处调用无法判定")
    if parse_errors:
        err_names = ", ".join(Path(pe["path"]).name for pe in parse_errors[:5])
        blind_parts.append(f"{len(parse_errors)} 个文件解析失败：{err_names}")
    blind_line = f"盲区    {'；'.join(blind_parts)}" if blind_parts else "盲区    无"

    auto_tag = " [自动划分]" if config.auto_partitioned else ""
    header_lines = [
        f"{sub_id}   [{format_position(role, layer)}]   {len(sub_files)} 个文件{auto_tag}",
        f"职责    {claim}",
    ]
    if owns:
        header_lines.append(f"负责    {', '.join(owns)}")

    conn_lines = [
        f"  被使用  {used_by_str}",
        f"  使用    {uses_str}",
    ]

    # Section 8.3: Three verifiable module depth facts (fact-only, zero thresholds/scores)
    depth_facts = compute_subsystem_depth(conn, ctx.repo_root, sub_id)
    if depth_facts.external_consumers:
        usage_preview = "; ".join(
            f"{csub}({', '.join(syms[:3])}{'…' if len(syms) > 3 else ''})"
            for csub, syms in list(depth_facts.external_consumers.items())[:4]
        )
        if len(depth_facts.external_consumers) > 4:
            usage_preview += f" 等 {len(depth_facts.external_consumers)} 个"
    else:
        usage_preview = "无"
    depth_lines = [
        f"  接口负担  {depth_facts.public_symbol_count} 个公开符号，公开函数必填参数共 {depth_facts.required_param_total} 个",
        (
            f"  透传率    {depth_facts.passthrough_count}/{depth_facts.public_function_count} "
            f"({depth_facts.passthrough_rate * 100:.1f}%)"
        ),
        f"  使用面    {depth_facts.external_consumer_count} 个外部子系统：{usage_preview}",
    ]

    next_file = sub_files[0].path if sub_files else "<file>"
    suffix_lines = [blind_line, f"下一步  codekeel zoom {next_file} --level 3"]
    if namesakes:
        more = f" 等 {len(namesakes)} 个" if len(namesakes) > 3 else ""
        suffix_lines.append(f"另有同名符号  {'；'.join(namesakes[:3])}{more}（用完整 ID 查看）")

    sections = [
        TruncatableSection(
            key="exports",
            header="对外接口（按使用次数排序）",
            items=export_lines,
            follow_up=f"codekeel zoom {next_file} --level 3",
            priority=3,
            empty_line="  无",
            max_items=12,
            item_unit="个公开接口",
        ),
        TruncatableSection(
            key="connections",
            header="连接",
            items=conn_lines,
            follow_up=f"codekeel zoom {_strip_zone_prefix(sub_node.parent or '')} --level 1",
            priority=4,
            item_unit="项",
        ),
        TruncatableSection(
            key="depth_facts",
            header="模块事实（接口负担 / 透传率 / 使用面）",
            items=[*depth_lines, *dom_lines],
            follow_up=f"codekeel check --stats --subsystem {sub_id}",
            priority=3,
            item_unit="项",
        ),
        TruncatableSection(
            key="internal",
            header="内部",
            items=internal_lines,
            follow_up=f"codekeel zoom {next_file} --level 3",
            priority=2,
            empty_line="  无跨文件内部连接",
            max_items=10,
            item_unit="条内部连接",
        ),
        TruncatableSection(
            key="files",
            header=f"文件 {len(sub_files)}",
            items=file_lines,
            follow_up=f"codekeel zoom {next_file} --level 3",
            priority=1,
            empty_line="  无",
            max_items=15,
            item_unit="个文件",
        ),
    ]

    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["L2"],
        prefix_lines=_build_prefix(ctx.stale_warning, header_lines),
        sections=sections,
        suffix_lines=suffix_lines,
    )

    data: dict[str, Any] = {
        "level": "L2",
        "id": sub_id,
        "zone": _strip_zone_prefix(sub_node.parent or ""),
        "role": role,
        "layer": layer,
        "file_count": len(sub_files),
        "claim": claim,
        "responsible_for": owns,
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx.stale_count,
        "stale_warning": ctx.stale_warning,
        "auto_partitioned": config.auto_partitioned,
        "exports": exports_data,
        "connections": {
            "used_by": [
                {"subsystem": e.src, "width": e.width, "by_kind": e.by_kind, "by_confidence": e.by_confidence}
                for e in used_by
            ],
            "uses": [
                {"subsystem": e.dst, "width": e.width, "by_kind": e.by_kind, "by_confidence": e.by_confidence}
                for e in uses
            ],
        },
        "internal_edges": [
            {"src": e.src, "dst": e.dst, "width": e.width, "by_kind": e.by_kind}
            for e in internal_file_edges
        ],
        "depth_facts": depth_facts.to_dict(),
        "dominators": dom_analysis.to_dict(),
        "files": [f.path for f in sub_files],
        "namesakes": list(namesakes),
        "blind_spots": {
            "unresolved_count": unresolved_count,
            "parse_errors": parse_errors,
        },
        "truncated": fitted.truncated,
        "omitted": fitted.omitted_counts,
        "follow_ups": list(fitted.follow_ups),
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ok",
        level="L2",
        text=fitted.text,
        data=data,
        stale_warning=ctx.stale_warning,
        truncated=fitted.truncated,
    )


# ---------------------------------------------------------------------------
# L3: File Card (<= 8 KiB)
# ---------------------------------------------------------------------------


def render_l3(ctx: IndexContext, file_path: str) -> QueryResult:
    """Render L3 File Card: symbols, intra-file calls, incoming/outgoing calls, and unresolved calls."""
    conn = ctx.conn
    config = ctx.config
    nodes = load_all_nodes(conn)

    file_node = nodes.get(file_path)
    if file_node is None or file_node.kind != "file":
        raise QueryError(f"未找到文件节点：{file_path}")

    sub_id = file_node.parent or "unassigned"
    sub_node = nodes.get(sub_id)
    zone_name = _strip_zone_prefix(sub_node.parent or "") if sub_node else ""
    role, layer = _subsystem_role_layer(config, sub_id)

    file_symbols = sorted(
        (
            n
            for n in nodes.values()
            if n.path == file_path and n.kind in ("function", "class", "type", "port", "method", "const")
        ),
        key=lambda n: (-n.is_public, n.level, n.line_start, n.id),
    )
    file_node_ids = {file_path} | {s.id for s in file_symbols}

    symbol_lines: list[str] = []
    symbols_data: list[dict[str, Any]] = []
    for s in file_symbols:
        vis = "公开" if s.is_public else "私有"
        qual = _short_symbol_label(s.id)
        if s.kind == "const":
            preview = truncate_utf8(sanitize_source_text(s.signature), 100) if s.signature else "无备注"
            symbol_lines.append(f"  {qual}   L{s.line_start}-{s.line_end}   [const, {vis}]   {preview}")
            summary = preview
        else:
            summary = format_summary(s.summary, max_bytes=100)
            symbol_lines.append(
                f"  {qual}   L{s.line_start}-{s.line_end}   [{s.kind}, {vis}]   {summary}"
            )
        symbols_data.append(
            {
                "id": s.id,
                "name": s.name,
                "qualname": qual,
                "kind": s.kind,
                "line_start": s.line_start,
                "line_end": s.line_end,
                "is_public": bool(s.is_public),
                "signature": sanitize_source_text(s.signature),
                "summary": summary,
            }
        )

    # Edges involving this file
    all_edges = conn.execute(
        "SELECT src, dst, kind, confidence, path, line, via FROM edges ORDER BY path, line, src, dst"
    ).fetchall()

    intra_calls: list[dict[str, Any]] = []
    incoming_calls: list[dict[str, Any]] = []
    incoming_imports: list[dict[str, Any]] = []
    outgoing_calls: list[dict[str, Any]] = []

    call_kinds = {"call", "implement", "inherit", "register", "provide", "consume"}

    for e in all_edges:
        src_in = e["src"] in file_node_ids
        dst_in = e["dst"] in file_node_ids
        if src_in and dst_in:
            if e["kind"] in call_kinds:
                intra_calls.append(
                    {
                        "src": e["src"],
                        "dst": e["dst"],
                        "kind": e["kind"],
                        "confidence": e["confidence"],
                        "line": int(e["line"]),
                    }
                )
        elif dst_in and not src_in:
            if e["kind"] in (call_kinds | {"use_type"}):
                incoming_calls.append(
                    {
                        "src": e["src"],
                        "dst": e["dst"],
                        "kind": e["kind"],
                        "confidence": e["confidence"],
                        "path": e["path"],
                        "line": int(e["line"]),
                        "via": e["via"],
                    }
                )
            elif e["kind"] in _IMPORT_EDGE_KINDS:
                incoming_imports.append(
                    {
                        "src": e["src"],
                        "dst": e["dst"],
                        "kind": e["kind"],
                        "confidence": e["confidence"],
                        "path": e["path"],
                        "line": int(e["line"]),
                        "via": e["via"],
                    }
                )
        elif src_in and not dst_in and e["kind"] in (call_kinds | {"read", "write"}):
            dst_node = nodes.get(e["dst"])
            outgoing_calls.append(
                {
                    "src": e["src"],
                    "dst": e["dst"],
                    "dst_path": dst_node.path if dst_node else "",
                    "dst_line": dst_node.line_start if dst_node else 0,
                    "kind": e["kind"],
                    "confidence": e["confidence"],
                    "line": int(e["line"]),
                    "via": e["via"],
                }
            )

    # Append import/reexport edges from files not already represented in incoming_calls
    # (essential for data-only modules or callback-only imports).
    called_from_paths = {c["path"] for c in incoming_calls}
    for imp in incoming_imports:
        if imp["path"] not in called_from_paths:
            incoming_calls.append(imp)
            called_from_paths.add(imp["path"])

    file_impact = compute_impact(conn, config, file_node)

    intra_lines = [
        f"  {_short_symbol_label(c['src'])}:{c['line']} -> {_short_symbol_label(c['dst'])}   ({c['kind']}, {c['confidence']})"
        for c in intra_calls
    ]
    incoming_lines = [
        f"  {c['path']}:{c['line']}  {_short_symbol_label(c['src'])} -> {_short_symbol_label(c['dst'])}   ({c['kind']}, {c['confidence']})"
        for c in incoming_calls
    ]
    outgoing_lines = [
        f"  {_short_symbol_label(c['src'])}:{c['line']} -> {_short_symbol_label(c['dst'])}   ({c['kind']}, {c['confidence']})"
        for c in outgoing_calls
    ]

    # Parse error + unresolved calls in this file
    file_row = conn.execute(
        "SELECT parse_error FROM files WHERE path = ?", (file_path,)
    ).fetchone()
    parse_error = file_row["parse_error"] if file_row else None

    unres_rows = conn.execute(
        "SELECT src, called_name, line, reason FROM unresolved WHERE path = ? ORDER BY line, called_name",
        (file_path,),
    ).fetchall()
    unresolved_items = [
        {
            "src": r["src"],
            "called_name": r["called_name"],
            "line": int(r["line"]),
            "reason": r["reason"],
        }
        for r in unres_rows
    ]
    non_common_unres = [u for u in unresolved_items if u["reason"] != "常见名"]
    common_unres = [u for u in unresolved_items if u["reason"] == "常见名"]
    unres_lines: list[str] = []
    if parse_error:
        unres_lines.append(f"  解析失败：{sanitize_source_text(parse_error)}")
    for u in non_common_unres[:12]:
        unres_lines.append(f"  L{u['line']}  {u['called_name']}   ({u['reason']})")
    if len(non_common_unres) > 12:
        unres_lines.append(f"  ...（另有 {len(non_common_unres) - 12} 处动态/候选调用）")
    if common_unres:
        common_counts: dict[str, int] = {}
        for u in common_unres:
            short = u["called_name"].rsplit(".", 1)[-1]
            common_counts[short] = common_counts.get(short, 0) + 1
        top_common = ", ".join(
            f"{k}×{v}" for k, v in sorted(common_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        )
        unres_lines.append(f"  另有 {len(common_unres)} 处常见名调用（{top_common}）")

    header_lines = [
        f"{file_path}   [{sub_id}，{format_position(role, layer)}]   {file_node.line_end} 行",
        f"含义    {format_summary(file_node.summary)}",
        f"位置    系统 > {zone_name} > {sub_id} > {file_path}",
    ]

    first_sym = file_symbols[0].id if file_symbols else file_path
    suffix_lines: list[str] = []
    if file_impact.related_test_files:
        shown_tests = ", ".join(file_impact.related_test_files[:4])
        extra_t = f" 等 {len(file_impact.related_test_files)} 个" if len(file_impact.related_test_files) > 4 else ""
        suffix_lines.append(f"相关测试  {shown_tests}{extra_t}")
    suffix_lines.append(f"下一步  codekeel orient {first_sym}")

    sections = [
        TruncatableSection(
            key="symbols",
            header=f"符号 {len(file_symbols)}",
            items=symbol_lines,
            follow_up=f"codekeel orient {first_sym}",
            priority=4,
            empty_line="  无",
            item_unit="个符号",
        ),
        TruncatableSection(
            key="intra_calls",
            header=f"文件内调用 {len(intra_calls)}",
            items=intra_lines,
            follow_up=f"codekeel orient {first_sym}",
            priority=2,
            empty_line="  无",
            max_items=10,
            item_unit="条文件内调用",
        ),
        TruncatableSection(
            key="incoming_calls",
            header=f"进文件调用 {len(incoming_calls)}",
            items=incoming_lines,
            follow_up=f"codekeel trace {first_sym} --in",
            priority=3,
            empty_line=(
                f"  已分析文件中无进文件调用（{coverage.unanalyzed_note(file_impact.uncovered_files)}）"
                if file_impact.uncovered_files else "  无"
            ),
            max_items=12,
            item_unit="条进文件调用",
        ),
        TruncatableSection(
            key="outgoing_calls",
            header=f"出文件调用 {len(outgoing_calls)}",
            items=outgoing_lines,
            follow_up=f"codekeel trace {first_sym} --out",
            priority=2,
            empty_line="  无",
            max_items=12,
            item_unit="条出文件调用",
        ),
        TruncatableSection(
            key="blind_spots",
            header=f"盲区（无法判定 {len(unresolved_items)}）",
            items=unres_lines,
            follow_up=f"打开 {file_path}",
            priority=5,
            empty_line="  无",
            item_unit="处盲区",
        ),
    ]

    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["L3"],
        prefix_lines=_build_prefix(ctx.stale_warning, header_lines),
        sections=sections,
        suffix_lines=suffix_lines,
    )

    data: dict[str, Any] = {
        "level": "L3",
        "id": file_path,
        "path": file_path,
        "subsystem": sub_id,
        "zone": zone_name,
        "role": role,
        "layer": layer,
        "line_count": file_node.line_end,
        "summary": format_summary(file_node.summary),
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx.stale_count,
        "stale_warning": ctx.stale_warning,
        "symbols": symbols_data,
        "intra_calls": intra_calls,
        "incoming_calls": incoming_calls,
        "outgoing_calls": outgoing_calls,
        "blind_spots": {
            "parse_error": parse_error,
            "unresolved_count": len(unresolved_items),
            "unresolved": unresolved_items,
        },
        "truncated": fitted.truncated,
        "omitted": fitted.omitted_counts,
        "follow_ups": list(fitted.follow_ups),
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ok",
        level="L3",
        text=fitted.text,
        data=data,
        stale_warning=ctx.stale_warning,
        truncated=fitted.truncated,
    )


# ---------------------------------------------------------------------------
# L4: Function / Method / Class Card (<= 4 KiB, Section 5.3)
# ---------------------------------------------------------------------------


def render_l4(ctx: IndexContext, node_id: str) -> QueryResult:
    """Render L4 Function/Method/Class/Constant Card per Section 5.3 & 5.5."""
    conn = ctx.conn
    config = ctx.config
    lookup = NodeLookup(conn)

    node = lookup.get(node_id)
    if node is None or node.kind not in (
        "function",
        "method",
        "class",
        "type",
        "port",
        "const",
        "http",
        "wsf_type",
        "wsf_script",
    ):
        raise QueryError(f"未找到函数或类节点：{node_id}")

    sub_id = lookup.ancestor(node.id, 1) if node.level >= 1 else "unassigned"
    sub_node = lookup.get(sub_id)
    zone_name = _strip_zone_prefix(sub_node.parent or "") if sub_node else ""
    role, layer = _subsystem_role_layer(config, sub_id)

    # Notes: Invariant, Why, Effects, registered_name
    note_rows = conn.execute(
        "SELECT tag, text, line FROM notes WHERE node_id = ? ORDER BY line",
        (node.id,),
    ).fetchall()
    invariants = [format_author_note(r["text"]) for r in note_rows if r["tag"] == "Invariant"]
    whys = [format_author_note(r["text"]) for r in note_rows if r["tag"] == "Why"]
    reg_names = list(
        dict.fromkeys(
            sanitize_source_text(r["text"])
            for r in note_rows
            if r["tag"] == "registered_name" and r["text"]
        )
    )
    effects: list[str] = []
    for r in note_rows:
        if r["tag"] == "Effects":
            cleaned = sanitize_source_text(r["text"])
            if cleaned and cleaned not in effects:
                effects.append(cleaned)

    # 收录指向本符号的所有使用边（含传函数当值、读常量等）；除常量外，纯导入边只在文件无其它引用时补入。
    in_rows = conn.execute(
        "SELECT src, dst, kind, confidence, path, line, via FROM edges WHERE dst = ?",
        (node.id,),
    ).fetchall()

    callers_raw: list[dict[str, Any]] = []
    import_only_raw: list[dict[str, Any]] = []
    for r in in_rows:
        if r["src"] == node.id:
            continue
        src_node = lookup.get(r["src"])
        src_sub = lookup.ancestor(r["src"], 1) if src_node is not None else "unassigned"
        entry = {
            "src": r["src"],
            "src_name": _short_symbol_label(r["src"]),
            "src_subsystem": src_sub,
            "cross_subsystem": src_sub != sub_id,
            "kind": r["kind"],
            "confidence": r["confidence"],
            "path": r["path"] or (src_node.path if src_node else ""),
            "line": int(r["line"]),
            "via": r["via"],
        }
        if r["kind"] in _IMPORT_EDGE_KINDS and node.kind != "const":
            import_only_raw.append(entry)
        else:
            callers_raw.append(entry)

    # Include import/reexport references from files that have no direct call edge
    # (e.g., callback passing or package re-exports) so callers are never invisible.
    caller_paths = {c["path"] for c in callers_raw}
    for imp in import_only_raw:
        if imp["path"] and imp["path"] != node.path and imp["path"] not in caller_paths:
            callers_raw.append(imp)
            caller_paths.add(imp["path"])

    callers_raw.sort(
        key=lambda c: (
            is_test_file(c["path"]),
            0 if c["cross_subsystem"] else 1,
            _CONF_RANK.get(c["confidence"], 9),
            _CALLER_KIND_RANK.get(c["kind"], 9),
            c["path"],
            c["line"],
            c["src"],
        )
    )

    # Tests say how well a function is covered, not who depends on it, so they are only counted.
    # A helper that lives in a test file has no other callers, so there they are the answer.
    test_callers = (
        [] if is_test_file(node.path) else [c for c in callers_raw if is_test_file(c["path"])]
    )
    test_caller_files = {c["path"] for c in test_callers}
    listed_callers = callers_raw[: len(callers_raw) - len(test_callers)]
    callers_header = f"调用方 {len(callers_raw)}"
    if test_callers:
        callers_header += (
            f"（生产 {len(listed_callers)} 处；"
            f"测试 {len(test_callers)} 处，{len(test_caller_files)} 个文件）"
        )

    default_kinds = _DEFAULT_CALLER_KINDS.get(node.kind, frozenset())
    caller_lines: list[str] = []
    for c in listed_callers:
        via_suffix = f" [via {c['via']}]" if c["via"] else ""
        kind_suffix = "" if c["kind"] in default_kinds else f" ({c['kind']})"
        caller_lines.append(
            f"  {c['path']}:{c['line']}  {c['src_name']}  {c['confidence']}{kind_suffix}{via_suffix}"
        )

    # Outgoing calls, reads/writes, and class implements/inherits
    out_rows = conn.execute(
        "SELECT src, dst, kind, confidence, path, line, via FROM edges WHERE src = ? ORDER BY line, dst",
        (node.id,),
    ).fetchall()

    callees_raw: list[dict[str, Any]] = []
    callees_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    bases_raw: list[dict[str, Any]] = []
    for r in out_rows:
        if r["kind"] in ("read", "write"):
            dst_node = lookup.get(r["dst"])
            obj_name = dst_node.name if dst_node else r["dst"].removeprefix("object:")
            eff_str = f"{r['kind']} {obj_name}"
            if eff_str not in effects:
                effects.append(eff_str)
            continue
        if r["kind"] in ("implement", "inherit"):
            bases_raw.append(
                {
                    "dst": r["dst"],
                    "dst_name": _short_symbol_label(r["dst"]),
                    "kind": r["kind"],
                    "confidence": r["confidence"],
                }
            )
            continue
        if r["kind"] in ("call", "register", "provide", "consume"):
            key = (r["dst"], r["kind"], r["confidence"], r["via"] or "")
            if key in callees_by_key:
                callees_by_key[key]["count"] += 1
                continue
            dst_node = lookup.get(r["dst"])
            entry = {
                "dst": r["dst"],
                "dst_name": _short_symbol_label(r["dst"]),
                "dst_path": dst_node.path if dst_node else "",
                "dst_line": dst_node.line_start if dst_node else 0,
                "kind": r["kind"],
                "confidence": r["confidence"],
                "line": int(r["line"]),
                "via": r["via"],
                "count": 1,
            }
            callees_by_key[key] = entry
            callees_raw.append(entry)

    callee_lines: list[str] = []
    for c in callees_raw:
        cnt_suffix = f" ×{c['count']}" if c["count"] > 1 else ""
        if c["confidence"] == "声明":
            src_label = c["via"] or c["dst_name"]
            callee_lines.append(f"  {src_label}   -> {c['dst']}   声明{cnt_suffix}")
        else:
            loc = f"{c['dst_path']}:{c['dst_line']}" if c["dst_path"] else c["dst"]
            via_suffix = f" [via {c['via']}]" if c["via"] else ""
            callee_lines.append(f"  {c['dst_name']}   {loc}   {c['confidence']}{via_suffix}{cnt_suffix}")

    # Class / Port methods (indexed lookup via idx_nodes_parent)
    method_lines: list[str] = []
    if node.kind in ("class", "port"):
        method_rows = conn.execute(
            "SELECT * FROM nodes WHERE parent = ? AND kind = 'method' ORDER BY line_start, name",
            (node.id,),
        ).fetchall()
        for mr in method_rows:
            m = row_to_node(mr)
            method_lines.append(
                f"  {m.name}   L{m.line_start}-{m.line_end}   {format_summary(m.summary, max_bytes=80)}"
            )

    # Outgoing unresolved calls inside this symbol + file parse_error
    out_unres = conn.execute(
        "SELECT called_name, line, reason FROM unresolved WHERE src = ? ORDER BY line, called_name",
        (node.id,),
    ).fetchall()
    file_pe_row = (
        conn.execute("SELECT parse_error FROM files WHERE path = ?", (node.path,)).fetchone()
        if node.path
        else None
    )
    parse_error = file_pe_row["parse_error"] if file_pe_row else None

    # Blast radius (`影响面`)
    impact = compute_impact(conn, config, node)

    sig_line = sanitize_source_text(node.signature or node.name)
    loc_line = f"{node.path}:{node.line_start}-{node.line_end}   [{format_position(role, layer)}]"
    pos_parts = ["系统"]
    if zone_name:
        pos_parts.append(zone_name)
    pos_parts.append(sub_id)
    if node.kind == "method" and node.parent:
        parent_node = lookup.get(node.parent)
        if parent_node is not None:
            pos_parts.append(parent_node.name)

    header_lines = [
        sig_line,
        loc_line,
        f"含义    {format_summary(node.summary)}",
        f"位置    {' > '.join(pos_parts)}",
    ]
    if reg_names:
        shown_reg = ", ".join(reg_names[:8])
        extra_reg = f" 等 {len(reg_names)} 个" if len(reg_names) > 8 else ""
        header_lines.append(f"登记名  {shown_reg}{extra_reg}")
    for inv in invariants:
        header_lines.append(f"约束    {inv}")
    for why in whys:
        header_lines.append(f"原因    {why}")
    if bases_raw:
        bases_str = ", ".join(f"{b['dst_name']}({b['kind']})" for b in bases_raw)
        header_lines.append(f"端口/基类  {bases_str}")

    # Impact lines
    test_names = (
        f"（{', '.join(impact.related_test_files[:4])}"
        f"{'…' if len(impact.related_test_files) > 4 else ''}）"
        if impact.related_test_files
        else ""
    )
    internal_line = (
        f"  只改内部  {len(impact.internal_files)} 个文件；"
        f"相关测试 {len(impact.related_test_files)} 个文件{test_names}"
    )
    unres_clause = (
        f"；另有 {impact.unresolved_count} 处同名调用无法判定"
        if impact.unresolved_count > 0
        else ""
    )
    uncov_note = coverage.unanalyzed_note(impact.uncovered_files)
    uncovered_clause = f"；{uncov_note}" if listed_callers and uncov_note else ""
    sig_impact_line = (
        f"  改签名    {len(impact.signature_sites)} 个调用点，"
        f"{_signature_file_counts(impact)}，"
        f"{len(impact.signature_subsystems)} 个子系统{unres_clause}{uncovered_clause}"
    )
    severity_line = f"  评级      {impact.severity}（{impact.advice}）"
    impact_lines = ["影响面", internal_line, sig_impact_line, severity_line]
    ext_sig_files = [f for f in impact.signature_files if f != node.path]
    if ext_sig_files:
        shown_sig = ", ".join(ext_sig_files[:4])
        extra_sig = f" 等 {len(ext_sig_files)} 个" if len(ext_sig_files) > 4 else ""
        impact_lines.append(f"  受影响文件  {shown_sig}{extra_sig}")
    if impact.has_invariant:
        impact_lines.append(f"  注意      {impact.invariant_caveat}")

    suffix_lines: list[str] = []
    if effects:
        suffix_lines.append(f"副作用  {', '.join(effects)}")
    if out_unres or parse_error:
        blind_items: list[str] = []
        if out_unres:
            sample = ", ".join(f"L{r['line']}:{r['called_name']}({r['reason']})" for r in out_unres[:4])
            blind_items.append(f"本函数内 {len(out_unres)} 处调用无法判定（{sample}）")
        if parse_error:
            blind_items.append(f"文件解析失败：{sanitize_source_text(parse_error)}")
        suffix_lines.append(f"盲区    {'；'.join(blind_items)}")
    suffix_lines.extend(impact_lines)
    next_step_line = (
        f"下一步  打开 {node.path}:{node.line_start}-{node.line_end} | codekeel trace {node.id} --in"
    )

    sections: list[TruncatableSection] = [
        TruncatableSection(
            key="callers",
            header=callers_header,
            items=caller_lines,
            follow_up=f"codekeel trace {node.id} --in",
            priority=4,
            empty_line=coverage.empty_callers_line(
                node.id, bool(test_callers),
                impact.unresolved_count if coverage.by_tool(conn, node.path) else 0, impact.uncovered_files,
            ),
            max_items=8,
            item_unit="个调用方",
        ),
        TruncatableSection(
            key="callees",
            header=f"调用 {len(callees_raw)}",
            items=callee_lines,
            follow_up=f"codekeel trace {node.id} --out",
            priority=2,
            empty_line="  无",
            item_unit="个被调方",
        ),
    ]
    if method_lines:
        sections.append(
            TruncatableSection(
                key="methods",
                header=f"成员 {len(method_lines)}",
                items=method_lines,
                follow_up=f"codekeel zoom {node.path} --level 3",
                priority=1,
                item_unit="个成员",
            )
        )
    if impact.unresolved_locations:
        # The locations belong to the impact block, so everything above them becomes this header.
        test_count = sum(is_test_file(u["path"]) for u in impact.unresolved_locations)
        suffix_lines.append(
            f"  无法判定的同名调用 {impact.unresolved_count} 处"
            f"（生产 {impact.unresolved_count - test_count}，测试 {test_count}）"
        )
        sections.append(
            TruncatableSection(
                key="blind_spots",
                header="\n".join(suffix_lines),
                items=[f"    {format_unresolved_site(u)}" for u in impact.unresolved_locations],
                follow_up=full_blind_spot_command(node.id),
                priority=3,
                max_items=6,
                item_unit="处",
            )
        )
        suffix_lines = []
    suffix_lines.append(next_step_line)

    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["L4"],
        prefix_lines=_build_prefix(ctx.stale_warning, header_lines),
        sections=sections,
        suffix_lines=suffix_lines,
    )

    data: dict[str, Any] = {
        "level": "L4",
        "id": node.id,
        "name": node.name,
        "kind": node.kind,
        "signature": sig_line,
        "path": node.path,
        "line_start": node.line_start,
        "line_end": node.line_end,
        "subsystem": sub_id,
        "zone": zone_name,
        "role": role,
        "layer": layer,
        "summary": format_summary(node.summary),
        "invariants": invariants,
        "whys": whys,
        "effects": effects,
        "bases": bases_raw,
        "callers_total": len(callers_raw),
        "callers": callers_raw[:8],
        "test_callers": {"count": len(test_callers), "file_count": len(test_caller_files)},
        "callees_total": len(callees_raw),
        "callees": callees_raw,
        "impact": impact.to_dict(),
        "blind_spots": {
            "parse_error": parse_error,
            "outgoing_unresolved": [
                {"called_name": r["called_name"], "line": int(r["line"]), "reason": r["reason"]}
                for r in out_unres
            ],
            "incoming_unresolved_count": impact.unresolved_count,
            "uncovered_files": list(impact.uncovered_files),
        },
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx.stale_count,
        "stale_warning": ctx.stale_warning,
        "truncated": fitted.truncated,
        "omitted": fitted.omitted_counts,
        "follow_ups": list(fitted.follow_ups),
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ok",
        level="L4",
        text=fitted.text,
        data=data,
        stale_warning=ctx.stale_warning,
        truncated=fitted.truncated,
    )


def render_compact_preview(ctx: IndexContext, node: NodeRecord) -> list[str]:
    """Render a compact 4-7 line preview of a primary candidate for single-turn orient efficiency."""
    lines: list[str] = []
    if node.kind in ("function", "method", "class", "const", "http"):
        sig = truncate_utf8(sanitize_source_text(node.signature or node.name), 120)
        lines.append(f"  目标  {node.path}:{node.line_start}-{node.line_end}  {sig}")
        impact = compute_impact(ctx.conn, ctx.config, node)
        caller_samples: list[str] = []
        seen_paths: set[str] = set()
        for site in impact.signature_sites:
            if site.path and site.path != node.path and site.path not in seen_paths:
                seen_paths.add(site.path)
                caller_samples.append(f"{site.path}:{site.line}")
                if len(caller_samples) >= 4:
                    break
        if caller_samples:
            lines.append(f"  引用  {', '.join(caller_samples)}")
        test_str = (
            f"（{', '.join(impact.related_test_files[:3])}）"
            if impact.related_test_files
            else ""
        )
        unres_str = f"；无法判定 {impact.unresolved_count}" if impact.unresolved_count > 0 else ""
        uncov_str = f"；同语言 {len(impact.uncovered_files)} 个文件未分析" if impact.uncovered_files else ""
        lines.append(
            f"  影响  评级 {impact.severity}；改签名 {_signature_file_counts(impact)}/{len(impact.signature_subsystems)} 个子系统"
            f"；相关测试 {len(impact.related_test_files)} 个{test_str}{unres_str}{uncov_str}"
        )
    elif node.kind == "file":
        lines.append(f"  文件  {node.path}:1-{node.line_end}  {format_summary(node.summary, max_bytes=100)}")
        sym_rows = ctx.conn.execute(
            "SELECT name, kind, line_start, line_end FROM nodes WHERE path = ? AND kind IN ('function','class','const') "
            "ORDER BY is_public DESC, line_start LIMIT 6",
            (node.path,),
        ).fetchall()
        if sym_rows:
            sym_list = ", ".join(f"{r['name']}(L{r['line_start']}-{r['line_end']})" for r in sym_rows)
            lines.append(f"  成员  {sym_list}")
        impact = compute_impact(ctx.conn, ctx.config, node)
        if impact.related_test_files:
            lines.append(f"  测试  {', '.join(impact.related_test_files[:3])}")
    return lines
