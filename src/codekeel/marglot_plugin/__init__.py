"""Read-only Marglot plugin for CodeKeel (龙骨), verified against Marglot commit b3fa3064 (Section 11)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from codekeel.graph_view import api_graph
from codekeel.repos import (
    AmbiguousRepoError,
    RepoLookupError,
    RepoRegistry,
    RepoSecurityError,
    api_advise,
    api_card,
    api_check,
    api_edge_drilldown,
    api_list_repos,
    api_resolve_link,
    api_suggest_split,
    api_tree,
)
from codekeel.view import QueryError
from codekeel.view.cards import load_all_nodes

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

MARGLOT_ASSET_MAP: tuple[tuple[str, str], ...] = (
    ("vendor/elk.bundled.js", "static/shell/apps/codekeel-elk.js"),
    ("codekeel-graph.js", "static/shell/apps/codekeel-graph.js"),
    ("codekeel-core.js", "static/shell/apps/codekeel-core.js"),
    ("marglot-codekeel.js", "static/shell/apps/codekeel.js"),
    ("codekeel.css", "static/codekeel.css"),
    ("favicon.svg", "static/codekeel-favicon.svg"),
)

# Strictly <= 256 UTF-8 bytes (Section 11.1)
MCP_INSTRUCTIONS = "用 codekeel.orient 定位符号或概念，zoom 查看层级地图，trace 查调用链，check 核对规则，advise 查看架构建议。"


def install_marglot_assets(marglot_root: str | Path) -> list[Path]:
    """Copy CodeKeel zero-build frontend assets into Marglot's allowed `static/` subdirectories."""
    root = Path(marglot_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Marglot 目录不存在：{root}")
    written: list[Path] = []
    for src_name, rel_dst in MARGLOT_ASSET_MAP:
        src_path = WEB_DIR / src_name
        if not src_path.is_file():
            raise FileNotFoundError(f"缺少前端资源文件：{src_path}")
        dst_path = root / rel_dst
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src_path, dst_path)
        written.append(dst_path)
    return written


def _build_registry_from_config(plugin_cfg: dict[str, Any] | None) -> RepoRegistry:
    return RepoRegistry.from_plugin_config(plugin_cfg or {})


def setup(ctx: Any) -> None:
    """Register read-only CodeKeel routes, CLI/MCP command, search source, link target, and frontend assets."""
    plugin_cfg = dict(getattr(ctx, "config", {}) or {})

    def _get_registry() -> RepoRegistry:
        return _build_registry_from_config(plugin_cfg)

    def register_routes(app: Any, services: dict[str, Any]) -> None:
        from fastapi import HTTPException

        def _call(fn):
            try:
                return fn()
            except AmbiguousRepoError as exc:
                raise HTTPException(
                    status_code=400,
                    detail={"error": str(exc), "candidates": exc.candidates},
                ) from None
            except RepoSecurityError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            except RepoLookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from None
            except (QueryError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None

        @app.get("/api/codekeel/repos")
        def get_repos() -> dict[str, Any]:
            return _call(lambda: api_list_repos(_get_registry()))

        @app.get("/api/codekeel/tree")
        def get_tree(repo: str | None = None, parent: str | None = None) -> dict[str, Any]:
            return _call(lambda: api_tree(_get_registry(), repo, parent=parent))

        @app.get("/api/codekeel/graph")
        def get_graph(repo: str | None = None, level: int | None = None, scope: str | None = None) -> dict[str, Any]:
            return _call(lambda: api_graph(_get_registry(), repo, level=level, scope=scope))

        @app.get("/api/codekeel/card")
        def get_card(
            repo: str | None = None,
            node: str | None = None,
            query: str | None = None,
            level: int | None = None,
        ) -> dict[str, Any]:
            return _call(lambda: api_card(_get_registry(), repo, node=node, query=query, level=level))

        @app.get("/api/codekeel/edge-drilldown")
        def get_edge_drilldown(
            src: str,
            dst: str,
            from_level: int = 0,
            to_level: int | None = None,
            repo: str | None = None,
        ) -> dict[str, Any]:
            return _call(
                lambda: api_edge_drilldown(
                    _get_registry(),
                    repo,
                    src=src,
                    dst=dst,
                    from_level=from_level,
                    to_level=to_level,
                )
            )

        @app.get("/api/codekeel/check")
        def get_check(repo: str | None = None, stats: bool = False) -> dict[str, Any]:
            return _call(lambda: api_check(_get_registry(), repo, stats=stats))

        @app.get("/api/codekeel/advise")
        def get_advise(repo: str | None = None) -> dict[str, Any]:
            return _call(lambda: api_advise(_get_registry(), repo))

        @app.get("/api/codekeel/suggest-split")
        def get_suggest_split(target: str, repo: str | None = None) -> dict[str, Any]:
            return _call(lambda: api_suggest_split(_get_registry(), repo, target=target))

        @app.get("/api/codekeel/link")
        def get_link(repo: str, subsystem: str, symbol: str | None = None) -> dict[str, Any]:
            payload = api_resolve_link(_get_registry(), repo=repo, subsystem=subsystem, symbol=symbol)
            if not payload.get("ok"):
                raise HTTPException(status_code=404, detail=payload)
            return payload

    def add_parser(subparsers: Any, add_common: Any) -> None:
        p = subparsers.add_parser("codekeel", help="只读查询 CodeKeel 代码地图（orient / zoom / trace / check / advise）")
        add_common(p)
        p.add_argument("action", choices=["repos", "orient", "zoom", "trace", "check", "advise"], default="repos", nargs="?")
        p.add_argument("target", nargs="?", default=None, help="目标符号、路径、子系统或关键词")
        p.add_argument("--repo", default=None, help="已登记的仓库名")
        p.add_argument("--level", type=int, choices=[0, 1, 2, 3, 4], default=None)
        p.add_argument("--direction", choices=["both", "in", "out"], default="both")
        p.add_argument("--depth", type=int, default=2)

    def run_command(cfg: Any, paper: Any, args: Any) -> int:
        registry = _get_registry()
        action = getattr(args, "action", "repos") or "repos"
        repo_name = getattr(args, "repo", None)
        target = getattr(args, "target", None)

        try:
            if action == "repos":
                payload = api_list_repos(registry)
            elif action == "orient":
                if not target:
                    raise QueryError("orient 需要指定目标或关键词")
                entry = registry.resolve_repo(repo_name)
                res = registry.query_service(entry).orient(target)
                payload = {"ok": True, "repo": entry.name, "text": res.text, "data": res.data}
            elif action == "zoom":
                entry = registry.resolve_repo(repo_name)
                res = registry.query_service(entry).zoom(node=target, level=getattr(args, "level", None))
                payload = {"ok": True, "repo": entry.name, "text": res.text, "data": res.data}
            elif action == "trace":
                if not target:
                    raise QueryError("trace 需要指定目标节点")
                entry = registry.resolve_repo(repo_name)
                res = registry.query_service(entry).trace(
                    target,
                    direction=getattr(args, "direction", "both"),
                    depth=int(getattr(args, "depth", 2)),
                )
                payload = {"ok": True, "repo": entry.name, "text": res.text, "data": res.data}
            elif action == "check":
                payload = api_check(registry, repo_name, stats=False)
            elif action == "advise":
                payload = api_advise(registry, repo_name)
            else:
                raise QueryError(f"未知操作：{action}")
        except AmbiguousRepoError as exc:
            print(json.dumps({"ok": False, "error": str(exc), "candidates": exc.candidates}, ensure_ascii=False))
            return 2
        except (RepoSecurityError, RepoLookupError, QueryError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2

        print(json.dumps(payload, ensure_ascii=False))
        return 0 if payload.get("ok", True) else 1

    def resolve_link(registry_host: Any, link: dict[str, Any]) -> dict[str, Any]:
        """Resolve `marglot:codekeel/<repo>/<subsystem>?symbol=<encoded_fn_id>` strictly without fuzzy jump."""
        repo = str(link.get("repo") or "")
        subsystem = str(link.get("subsystem") or "")
        symbol = str(link["symbol"]) if link.get("symbol") else None
        res = api_resolve_link(_get_registry(), repo=repo, subsystem=subsystem, symbol=symbol)
        if not res.get("ok"):
            raise ValueError(str(res.get("reason") or "目标不存在"))
        out = {**link, "repo": res["repo"], "subsystem": res["subsystem"]}
        if symbol:
            out["symbol"] = res["symbol"]
        return out

    def search_scan(registry_host: Any, pid: str):
        """Read-only search stream across registered repositories' subsystems and public symbols."""
        repo_reg = _get_registry()
        for entry in repo_reg.repos.values():
            if not entry.root.is_dir():
                continue
            try:
                with repo_reg.open_ctx(entry) as ck_ctx:
                    nodes = load_all_nodes(ck_ctx.conn)
            except (OSError, QueryError, ValueError):
                nodes = {}
            for n in sorted(nodes.values(), key=lambda x: x.id):
                if n.kind == "subsystem":
                    yield {
                        "key": [entry.name, n.id],
                        "type": "codekeel",
                        "title": f"{entry.name}/{n.id}",
                        "text": n.summary or n.name,
                        "ref": {"kind": "codekeel", "repo": entry.name, "subsystem": n.id},
                    }
                elif n.is_public and n.kind in ("function", "class", "port", "http") and n.parent:
                    sub_id = ck_ctx.config.path_to_subsystem(n.path) or "unassigned"
                    yield {
                        "key": [entry.name, n.id],
                        "type": "codekeel",
                        "title": f"{entry.name}::{n.name}",
                        "text": f"{n.signature} {n.summary}".strip(),
                        "ref": {
                            "kind": "codekeel",
                            "repo": entry.name,
                            "subsystem": sub_id,
                            "symbol": n.id,
                        },
                    }

    ctx.add_routes(register_routes)
    ctx.add_command("codekeel", add_parser, run_command, group="codekeel")
    ctx.add_search_source("codekeel", scan=search_scan)
    ctx.add_link(
        "codekeel",
        title="代码龙骨",
        path=("repo", "subsystem"),
        query=("symbol",),
        resolve=resolve_link,
    )
    ctx.add_script("static/shell/apps/codekeel-elk.js")
    ctx.add_script("static/shell/apps/codekeel-graph.js")
    ctx.add_script("static/shell/apps/codekeel-core.js")
    ctx.add_script("static/shell/apps/codekeel.js")
    ctx.add_style("static/codekeel.css")
    ctx.add_mcp_instructions(MCP_INSTRUCTIONS)


def _make_plugin() -> Any:
    try:
        from marglot.plugins import Plugin
    except ImportError:
        return None
    return Plugin(
        name="codekeel",
        version="0.1.0",
        summary="从系统到函数逐级查看代码结构",
        setup=setup,
        default=False,
        display_name="龙骨",
        category="架构质量",
    )


PLUGIN = _make_plugin()

__all__ = [
    "MARGLOT_ASSET_MAP",
    "MCP_INSTRUCTIONS",
    "PLUGIN",
    "install_marglot_assets",
    "setup",
]
