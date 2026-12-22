"""Multi-repository registry, path-jail sandbox, and shared read-only API handlers (Section 11.2-11.3)."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codekeel.index.rollup import (
    DrillDownEdge,
    RolledEdge,
    ancestor_at_level,
    build_parent_map,
    drill_down,
    rollup_edges,
)
from codekeel.index.schema import default_db_path
from codekeel.view import CodeKeelQueryService, QueryError
from codekeel.view.cards import load_all_nodes, open_fresh_index

REPO_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")


class RepoSecurityError(ValueError):
    """Raised on invalid repo name, path traversal, or symlink escape."""


class RepoLookupError(LookupError):
    """Raised when a requested repository is not registered."""


class AmbiguousRepoError(ValueError):
    """Raised when no repo is specified, default_repo is unset, and multiple repos exist."""

    def __init__(self, candidates: list[str]) -> None:
        self.candidates = list(candidates)
        super().__init__(f"未指定仓库且无默认仓库，请从候选列表中选择：{', '.join(candidates)}")


@dataclass(frozen=True)
class RepoEntry:
    name: str
    root: Path
    config_path: Path | None = None
    db_path: Path | None = None
    readonly: bool = False


def validate_repo_name(name: str) -> str:
    """Validate repo identifier strictly against Section 11.2 `^[a-z][a-z0-9-]{0,39}$`."""
    if not isinstance(name, str) or not REPO_NAME_RE.fullmatch(name):
        raise RepoSecurityError(
            f"仓库名不合法：{name!r}（仅允许匹配 ^[a-z][a-z0-9-]{{0,39}}$ 的已登记仓库名，不接受任意路径）"
        )
    return name


def resolve_safe_path(repo_root: Path, rel_path: str) -> Path:
    """Resolve `rel_path` strictly inside `repo_root`, rejecting absolute paths, `..`, and escaping symlinks."""
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
        raise RepoSecurityError("文件路径不能为空或包含非法字符")
    if os.path.isabs(rel_path) or rel_path.startswith(("/", "\\")):
        raise RepoSecurityError(f"拒绝绝对路径：{rel_path!r}")
    # Reject Windows drive letters or explicit parent traversal segments
    norm_slash = rel_path.replace("\\", "/")
    parts = [p for p in norm_slash.split("/") if p]
    if any(p == ".." for p in parts) or (len(rel_path) >= 2 and rel_path[1] == ":"):
        raise RepoSecurityError(f"拒绝越界路径：{rel_path!r}")

    real_root = os.path.realpath(str(repo_root))
    candidate = os.path.join(real_root, *parts)
    real_target = os.path.realpath(candidate)
    if real_target != real_root and not real_target.startswith(real_root + os.sep):
        raise RepoSecurityError(f"路径或符号链接指向仓库根目录之外：{rel_path!r}")
    return Path(real_target)


def _is_dir_writable(path: Path) -> bool:
    cur = path
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return os.access(cur, os.W_OK)


class RepoRegistry:
    """Registry of named repositories with strict path-jail & external cache fallback."""

    def __init__(
        self,
        repos: dict[str, RepoEntry],
        *,
        default_repo: str | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        self.repos: dict[str, RepoEntry] = {}
        for name, entry in sorted(repos.items()):
            validate_repo_name(name)
            self.repos[name] = entry
        if default_repo is not None:
            validate_repo_name(default_repo)
            if default_repo not in self.repos:
                raise RepoLookupError(f"default_repo={default_repo!r} 不在已登记仓库列表中")
        self.default_repo = default_repo
        self.cache_dir = cache_dir if cache_dir is not None else (Path.home() / ".cache" / "codekeel")

    @classmethod
    def from_plugin_config(
        cls,
        plugin_cfg: dict[str, Any] | None,
        *,
        cache_dir: Path | None = None,
    ) -> RepoRegistry:
        """Build registry from Marglot `[plugins.codekeel]` TOML table."""
        cfg = plugin_cfg or {}
        raw_repos = cfg.get("repos") or {}
        if not isinstance(raw_repos, dict):
            raise RepoSecurityError("[plugins.codekeel.repos] 必须是映射表")

        entries: dict[str, RepoEntry] = {}
        for name, spec in raw_repos.items():
            validate_repo_name(str(name))
            if not isinstance(spec, dict) or not isinstance(spec.get("root"), str) or not spec["root"].strip():
                raise RepoSecurityError(f"仓库 {name!r} 必须配置非空 root 路径")
            root = Path(spec["root"]).expanduser().resolve()
            cfg_p = Path(spec["config"]).expanduser().resolve() if spec.get("config") else None
            db_p = Path(spec["db_path"]).expanduser().resolve() if spec.get("db_path") else None
            readonly = bool(spec.get("readonly", False))
            entries[str(name)] = RepoEntry(
                name=str(name),
                root=root,
                config_path=cfg_p,
                db_path=db_p,
                readonly=readonly,
            )

        default_raw = cfg.get("default_repo")
        default_repo = str(default_raw).strip() if isinstance(default_raw, str) and default_raw.strip() else None
        if default_repo and default_repo not in entries:
            raise RepoLookupError(f"default_repo={default_repo!r} 未在 repos 中登记")

        cdir = Path(cfg["cache_dir"]).expanduser().resolve() if cfg.get("cache_dir") else cache_dir
        return cls(entries, default_repo=default_repo, cache_dir=cdir)

    @classmethod
    def from_toml(cls, toml_path: Path, *, cache_dir: Path | None = None) -> RepoRegistry:
        raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        plugins = raw.get("plugins") or {}
        ck_cfg = plugins.get("codekeel") if isinstance(plugins, dict) else {}
        return cls.from_plugin_config(ck_cfg if isinstance(ck_cfg, dict) else {}, cache_dir=cache_dir)

    @classmethod
    def from_single_dir(
        cls,
        repo_dir: str | Path,
        *,
        name: str = "default",
        config_path: str | Path | None = None,
        db_path: str | Path | None = None,
        readonly: bool = False,
        cache_dir: Path | None = None,
    ) -> RepoRegistry:
        safe_name = validate_repo_name(name)
        entry = RepoEntry(
            name=safe_name,
            root=Path(repo_dir).resolve(),
            config_path=Path(config_path).resolve() if config_path is not None else None,
            db_path=Path(db_path).resolve() if db_path is not None else None,
            readonly=readonly,
        )
        return cls({safe_name: entry}, default_repo=safe_name, cache_dir=cache_dir)

    def resolve_repo(self, repo_name: str | None) -> RepoEntry:
        if repo_name is not None and repo_name.strip():
            valid = validate_repo_name(repo_name.strip())
            if valid not in self.repos:
                raise RepoLookupError(f"未登记的仓库名：{valid!r}")
            return self.repos[valid]
        if self.default_repo is not None:
            return self.repos[self.default_repo]
        if len(self.repos) == 1:
            return next(iter(self.repos.values()))
        if not self.repos:
            raise RepoLookupError("尚未在配置中登记任何仓库（[plugins.codekeel.repos.<name>]）")
        raise AmbiguousRepoError(sorted(self.repos))

    def db_path_for(self, entry: RepoEntry) -> Path:
        if entry.db_path is not None:
            return entry.db_path
        in_repo = default_db_path(entry.root)
        if not entry.readonly and _is_dir_writable(in_repo.parent):
            return in_repo
        real_root = os.path.realpath(str(entry.root))
        digest = hashlib.sha256(real_root.encode("utf-8")).hexdigest()[:16]
        return self.cache_dir / f"{entry.name}-{digest}" / "index.db"

    def query_service(self, entry: RepoEntry) -> CodeKeelQueryService:
        db_path = self.db_path_for(entry)
        # Keep index updates isolated to cache db_path; only set readonly_index when DB already exists and caller forced readonly
        readonly_idx = entry.readonly and db_path.is_file()
        return CodeKeelQueryService(
            entry.root,
            config_path=entry.config_path,
            db_path=db_path,
            readonly_index=readonly_idx,
        )

    def open_ctx(self, entry: RepoEntry):
        db_path = self.db_path_for(entry)
        readonly_idx = entry.readonly and db_path.is_file()
        return open_fresh_index(
            entry.root,
            config_path=entry.config_path,
            db_path=db_path,
            readonly_index=readonly_idx,
        )


# ---------------------------------------------------------------------------
# Shared Read-Only API Handlers (used identically by `serve.py` and `marglot_plugin`)
# ---------------------------------------------------------------------------


def _issue_counts_by_node(
    conn: sqlite3.Connection,
    config: Any,
    repo_root: Path,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Evaluate read-only K1-K8 + planned issues and aggregate error/warning counts per node & ancestor."""
    from codekeel.check.rules import evaluate_rules

    issues = evaluate_rules(conn, config, repo_root)
    parents, _ = build_parent_map(conn)
    counts: dict[str, int] = {}
    for iss in issues:
        if iss.severity not in ("error", "warning"):
            continue
        cur: str | None = iss.src if iss.src in parents else (iss.path if iss.path in parents else None)
        while cur is not None:
            counts[cur] = counts.get(cur, 0) + 1
            cur = parents.get(cur)
    return [i.to_dict() for i in issues], counts


def api_list_repos(registry: RepoRegistry) -> dict[str, Any]:
    return {
        "ok": True,
        "default_repo": registry.default_repo,
        "repos": [
            {
                "name": entry.name,
                "exists": entry.root.is_dir(),
                "readonly": entry.readonly,
            }
            for entry in registry.repos.values()
        ],
    }


def api_tree(
    registry: RepoRegistry,
    repo_name: str | None,
    *,
    parent: str | None = None,
) -> dict[str, Any]:
    """Return collapsible tree items for `parent` (None -> L0 zones with L1 children; sub -> L2 files; file -> L3/L4)."""
    entry = registry.resolve_repo(repo_name)
    with registry.open_ctx(entry) as ctx:
        nodes = load_all_nodes(ctx.conn)
        _, issue_counts = _issue_counts_by_node(ctx.conn, ctx.config, entry.root)

        # Compute edge degree per node at each level for badges
        children_by_parent: dict[str | None, list[Any]] = {}
        for n in nodes.values():
            children_by_parent.setdefault(n.parent, []).append(n)
        for ch_list in children_by_parent.values():
            ch_list.sort(key=lambda x: (x.level, x.line_start, x.name, x.id))

        def _node_summary(n: Any) -> dict[str, Any]:
            sub_cfg = ctx.config.subsystems.get(n.id) if n.kind == "subsystem" else None
            kids = children_by_parent.get(n.id, [])
            return {
                "id": n.id,
                "parent": n.parent,
                "level": n.level,
                "kind": n.kind,
                "lang": n.lang,
                "name": n.name,
                "path": n.path,
                "line_start": n.line_start,
                "line_end": n.line_end,
                "signature": n.signature,
                "is_public": bool(n.is_public),
                "is_planned": bool(n.is_planned),
                "role": sub_cfg.role if sub_cfg else "",
                "layer": sub_cfg.layer if sub_cfg else None,
                "summary": n.summary or "无备注",
                "has_children": len(kids) > 0,
                "child_count": len(kids),
                "issue_count": issue_counts.get(n.id, 0),
            }

        if not parent:
            zones = children_by_parent.get(None, [])
            items = []
            for z in zones:
                z_item = _node_summary(z)
                z_item["children"] = [_node_summary(s) for s in children_by_parent.get(z.id, [])]
                items.append(z_item)
            return {
                "ok": True,
                "repo": entry.name,
                "thesis": ctx.config.thesis,
                "auto_partitioned": ctx.config.auto_partitioned,
                "parent": None,
                "items": items,
            }

        if parent not in nodes:
            raise QueryError(f"未找到节点：{parent}")
        kids = children_by_parent.get(parent, [])
        return {
            "ok": True,
            "repo": entry.name,
            "parent": parent,
            "items": [_node_summary(c) for c in kids],
        }


def api_graph(
    registry: RepoRegistry,
    repo_name: str | None,
    *,
    level: int = 0,
    scope: str | None = None,
) -> dict[str, Any]:
    """Return ONLY the currently focused level's nodes and rolled-up edges (never dumps whole repo functions)."""
    if level not in (0, 1, 2, 3):
        raise QueryError(f"导图层级 level 必须为 0..3，收到：{level}")

    entry = registry.resolve_repo(repo_name)
    with registry.open_ctx(entry) as ctx:
        nodes = load_all_nodes(ctx.conn)
        parents, levels = build_parent_map(ctx.conn)
        _, issue_counts = _issue_counts_by_node(ctx.conn, ctx.config, entry.root)

        if scope and scope not in nodes:
            # Allow shorthand zone name without `zone:` prefix
            if f"zone:{scope}" in nodes:
                scope = f"zone:{scope}"
            else:
                raise QueryError(f"未找到导图作用域节点：{scope}")

        # Determine focused nodes at `level` inside `scope`
        if level == 0:
            focused = [n for n in nodes.values() if n.level == 0]
            rolled = rollup_edges(ctx.conn, level=0)
        elif level == 1:
            if scope and nodes[scope].kind == "zone":
                focused = [n for n in nodes.values() if n.level == 1 and n.parent == scope]
                rolled = rollup_edges(ctx.conn, level=1, scope_node=scope, internal_only=True)
            else:
                focused = [n for n in nodes.values() if n.level == 1]
                rolled = rollup_edges(ctx.conn, level=1)
        elif level == 2:
            if not scope:
                # Default to the first subsystem so we NEVER dump all files across the entire repo
                subs = sorted((n for n in nodes.values() if n.level == 1), key=lambda n: n.id)
                scope = subs[0].id if subs else None
            focused = [n for n in nodes.values() if n.level == 2 and (scope is None or n.parent == scope)]
            rolled = rollup_edges(ctx.conn, level=2, scope_node=scope, internal_only=bool(scope))
        else:  # level == 3 (top-level symbols in one focused file)
            if not scope:
                files = sorted((n for n in nodes.values() if n.level == 2 and n.kind == "file"), key=lambda n: n.id)
                scope = files[0].id if files else None
            focused = [n for n in nodes.values() if n.level == 3 and (scope is None or n.parent == scope)]
            rolled = rollup_edges(ctx.conn, level=3, scope_node=scope, internal_only=bool(scope))

        focused.sort(key=lambda n: (n.line_start, n.name, n.id))
        focused_ids = {n.id for n in focused}

        # Breadcrumb chain up to L0
        breadcrumbs: list[dict[str, Any]] = [{"id": None, "level": 0, "label": "系统 (L0)"}]
        if scope and scope in nodes:
            chain: list[Any] = []
            cur: str | None = scope
            while cur is not None and cur in nodes:
                chain.append(nodes[cur])
                cur = parents.get(cur)
            for anc in reversed(chain):
                breadcrumbs.append({"id": anc.id, "level": anc.level, "label": anc.name})

        # Keep edges connecting focused nodes; also surface external neighbors cleanly for context
        graph_edges: list[dict[str, Any]] = []
        external_ids: set[str] = set()
        for e in rolled.cross_edges:
            if e.src in focused_ids and e.dst in focused_ids:
                graph_edges.append(
                    {
                        "src": e.src,
                        "dst": e.dst,
                        "width": e.width,
                        "raw_count": e.raw_count,
                        "by_kind": e.by_kind,
                        "by_confidence": e.by_confidence,
                    }
                )
            elif e.src in focused_ids or e.dst in focused_ids:
                other = e.dst if e.src in focused_ids else e.src
                if other in nodes:
                    external_ids.add(other)
                    graph_edges.append(
                        {
                            "src": e.src,
                            "dst": e.dst,
                            "width": e.width,
                            "raw_count": e.raw_count,
                            "by_kind": e.by_kind,
                            "by_confidence": e.by_confidence,
                        }
                    )

        def _fmt_node(n: Any, *, external: bool = False) -> dict[str, Any]:
            sub_cfg = ctx.config.subsystems.get(n.id) if n.kind == "subsystem" else None
            sub_id = ancestor_at_level(n.id, 1, parents, levels) if levels.get(n.id, 0) >= 1 else ""
            sub_cfg = sub_cfg or ctx.config.subsystems.get(sub_id)
            return {
                "id": n.id,
                "parent": n.parent,
                "level": n.level,
                "kind": n.kind,
                "lang": n.lang,
                "name": n.name,
                "path": n.path,
                "line_start": n.line_start,
                "line_end": n.line_end,
                "is_planned": bool(n.is_planned),
                "is_external": external,
                "role": sub_cfg.role if sub_cfg else "",
                "layer": sub_cfg.layer if sub_cfg else None,
                "summary": n.summary or "无备注",
                "issue_count": issue_counts.get(n.id, 0),
                "can_drill": n.level < 3,
            }

        out_nodes = [_fmt_node(n, external=False) for n in focused] + [
            _fmt_node(nodes[eid], external=True) for eid in sorted(external_ids) if eid not in focused_ids
        ]

        return {
            "ok": True,
            "repo": entry.name,
            "level": level,
            "scope": scope,
            "breadcrumbs": breadcrumbs,
            "nodes": out_nodes,
            "edges": graph_edges,
            "total_intra_raw": rolled.total_intra_raw,
        }


def api_card(
    registry: RepoRegistry,
    repo_name: str | None,
    *,
    node: str | None = None,
    query: str | None = None,
    level: int | None = None,
) -> dict[str, Any]:
    """Return the exact CLI-identical `orient`/`zoom` card plus node check issues."""
    entry = registry.resolve_repo(repo_name)
    svc = registry.query_service(entry)
    if query and query.strip():
        result = svc.orient(query.strip())
    else:
        result = svc.zoom(node=node, level=level)

    # Attach check issues scoped to this node for the right-hand card drawer
    target_id = result.data.get("id")
    node_issues: list[dict[str, Any]] = []
    if target_id:
        with registry.open_ctx(entry) as ctx:
            all_issues, _ = _issue_counts_by_node(ctx.conn, ctx.config, entry.root)
            parents, _ = build_parent_map(ctx.conn)
            for iss in all_issues:
                src = iss.get("src")
                path = iss.get("path")
                if src == target_id or path == target_id:
                    node_issues.append(iss)
                    continue
                cur = src if src in parents else (path if path in parents else None)
                while cur is not None:
                    if cur == target_id:
                        node_issues.append(iss)
                        break
                    cur = parents.get(cur)

    return {
        "ok": True,
        "repo": entry.name,
        "level": result.level,
        "text": result.text,
        "data": result.data,
        "issues": node_issues[:20],
    }


def api_edge_drilldown(
    registry: RepoRegistry,
    repo_name: str | None,
    *,
    src: str,
    dst: str,
    from_level: int,
    to_level: int | None = None,
) -> dict[str, Any]:
    """Expand an aggregated edge `src -> dst` at `from_level` into exact underlying connections."""
    entry = registry.resolve_repo(repo_name)
    with registry.open_ctx(entry) as ctx:
        items = drill_down(ctx.conn, src, dst, from_level=from_level, to_level=to_level)
        rows: list[dict[str, Any]] = []
        for it in items:
            if isinstance(it, RolledEdge):
                rows.append(
                    {
                        "kind": "rolled",
                        "src": it.src,
                        "dst": it.dst,
                        "width": it.width,
                        "raw_count": it.raw_count,
                        "by_kind": it.by_kind,
                        "by_confidence": it.by_confidence,
                    }
                )
            elif isinstance(it, DrillDownEdge):
                rows.append(
                    {
                        "kind": "raw",
                        "src": it.src,
                        "dst": it.dst,
                        "edge_kind": it.kind,
                        "confidence": it.confidence,
                        "path": it.path,
                        "line": it.line,
                        "via": it.via,
                    }
                )
        return {
            "ok": True,
            "repo": entry.name,
            "src": src,
            "dst": dst,
            "from_level": from_level,
            "to_level": (from_level + 1 if to_level is None else to_level),
            "count": len(rows),
            "items": rows,
        }


def api_check(
    registry: RepoRegistry,
    repo_name: str | None,
    *,
    stats: bool = False,
) -> dict[str, Any]:
    """Run strictly read-only K1-K8 + planned pre-flight check (zero writes, zero subprocess)."""
    from codekeel.check.rules import evaluate_rules, validate_yaml_k1

    entry = registry.resolve_repo(repo_name)
    cfg_file = entry.config_path if entry.config_path is not None else (entry.root / "codekeel.yaml")
    if cfg_file.is_file():
        k1 = validate_yaml_k1(cfg_file)
        if k1:
            return {
                "ok": False,
                "repo": entry.name,
                "summary": {"errors": len(k1), "warnings": 0, "infos": 0},
                "issues": [i.to_dict() for i in k1],
                "depth_stats": [],
            }

    with registry.open_ctx(entry) as ctx:
        issues = evaluate_rules(ctx.conn, ctx.config, entry.root)
        err_cnt = sum(1 for i in issues if i.severity == "error")
        warn_cnt = sum(1 for i in issues if i.severity == "warning")
        info_cnt = sum(1 for i in issues if i.severity == "info")
        depth_list: list[dict[str, Any]] = []
        if stats:
            from codekeel.check.depth import compute_subsystem_depth

            for sid in sorted(ctx.config.subsystems):
                depth_list.append(compute_subsystem_depth(ctx.conn, entry.root, sid).to_dict())
        return {
            "ok": err_cnt == 0,
            "repo": entry.name,
            "summary": {"errors": err_cnt, "warnings": warn_cnt, "infos": info_cnt},
            "issues": [i.to_dict() for i in issues],
            "depth_stats": depth_list,
        }


def api_resolve_link(
    registry: RepoRegistry,
    *,
    repo: str,
    subsystem: str,
    symbol: str | None = None,
) -> dict[str, Any]:
    """Resolve `marglot:codekeel/<repo>/<subsystem>?symbol=<encoded_fn_id>` without fuzzy jumping.

    Returns explicit `{"ok": False, "status": "missing_target", ...}` if the target no longer exists.
    """
    try:
        entry = registry.resolve_repo(repo)
    except (RepoSecurityError, RepoLookupError) as exc:
        return {"ok": False, "status": "missing_repo", "reason": str(exc), "repo": repo}

    with registry.open_ctx(entry) as ctx:
        nodes = load_all_nodes(ctx.conn)
        if subsystem not in nodes or nodes[subsystem].kind != "subsystem":
            return {
                "ok": False,
                "status": "missing_subsystem",
                "reason": f"仓库 {entry.name} 中不存在子系统 {subsystem!r}",
                "repo": entry.name,
                "subsystem": subsystem,
            }
        if symbol:
            if symbol not in nodes:
                return {
                    "ok": False,
                    "status": "missing_target",
                    "reason": f"符号 {symbol!r} 已不存在（不跳转到相似目标）",
                    "repo": entry.name,
                    "subsystem": subsystem,
                    "symbol": symbol,
                }
            # Verify symbol actually belongs under `subsystem`
            parents, levels = build_parent_map(ctx.conn)
            sym_sub = ancestor_at_level(symbol, 1, parents, levels) if levels.get(symbol, 0) >= 1 else ""
            if sym_sub != subsystem:
                return {
                    "ok": False,
                    "status": "missing_target",
                    "reason": f"符号 {symbol!r} 当前不属于子系统 {subsystem!r}（实际属于 {sym_sub or '无'}）",
                    "repo": entry.name,
                    "subsystem": subsystem,
                    "symbol": symbol,
                }
            node = nodes[symbol]
            return {
                "ok": True,
                "status": "ok",
                "repo": entry.name,
                "subsystem": subsystem,
                "symbol": symbol,
                "target": {
                    "id": node.id,
                    "level": node.level,
                    "kind": node.kind,
                    "path": node.path,
                    "line_start": node.line_start,
                    "line_end": node.line_end,
                },
            }

        sub_node = nodes[subsystem]
        return {
            "ok": True,
            "status": "ok",
            "repo": entry.name,
            "subsystem": subsystem,
            "symbol": None,
            "target": {
                "id": sub_node.id,
                "level": sub_node.level,
                "kind": sub_node.kind,
                "path": sub_node.path,
                "line_start": 0,
                "line_end": 0,
            },
        }
