"""Cross-language HTTP interface extraction and provider/consumer matching (Section 8.2)."""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from codekeel.config import CodeKeelConfig
from codekeel.extract.notes import ParsedDocstring
from codekeel.extract.typescript import TSFileFacts
from codekeel.index.schema import EdgeRecord, NodeRecord, NoteRecord, UnresolvedRecord

_HTTP_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
_FASTAPI_DECORATOR_METHODS: frozenset[str] = frozenset(
    {"get", "post", "put", "delete", "patch", "head", "options", "api_route"}
)
_PARAM_BRACE_RE = re.compile(r"\{[^}]+\}")
_PARAM_COLON_RE = re.compile(r"/:[A-Za-z_][A-Za-z0-9_]*")
_TEMPLATE_EXPR_RE = re.compile(r"\$\{[^}]*\}")
_OPENAPI_DEFAULT_CANDIDATES: tuple[str, ...] = (
    "openapi.json",
    "openapi.yaml",
    "openapi.yml",
    "docs/openapi.json",
    "docs/openapi.yaml",
)


@dataclass(frozen=True)
class HttpProvider:
    method: str
    norm_path: str
    is_catchall: bool
    handler_id: str
    file_path: str
    line: int
    source: str  # openapi | fastapi | starlette
    summary: str = ""


@dataclass(frozen=True)
class HttpConsumer:
    method: str
    norm_path: str
    caller_id: str
    file_path: str
    line: int
    confidence: str  # 确定 | 声明
    via: str = ""


@dataclass(frozen=True)
class ResolvedHttpGraph:
    nodes: tuple[NodeRecord, ...]
    edges: tuple[EdgeRecord, ...]
    unresolved: tuple[UnresolvedRecord, ...]
    notes: tuple[NoteRecord, ...]


def normalize_http_path(raw: str) -> tuple[str | None, bool]:
    """Normalize an HTTP URL/route path to canonical `/{}` form.

    Returns `(normalized_path_or_None, has_path_catchall)`.
    Examples:
        `/api/runs/${runId}/contacts?view=1` -> `('/api/runs/{}/contacts', False)`
        `/api/ui/{path:path}` -> `('/api/ui/{}', True)`
        `/api/runs/{rid}/evaluation{}` (glued `${qs}`) -> `('/api/runs/{}/evaluation', False)`
    """
    text = raw.strip()
    if not text:
        return None, False

    if text.startswith(("http://", "https://")):
        parsed = urlsplit(text)
        text = parsed.path or "/"
    else:
        # Strip query string and fragment before param normalization
        text = text.split("?", 1)[0].split("#", 1)[0]

    if not text.startswith("/"):
        return None, False

    is_catchall = ":path}" in text or "*" in text

    # Replace `${expr}` -> `{}` first
    text = _TEMPLATE_EXPR_RE.sub("{}", text)
    # Strip trailing glued `{}` (e.g. `/api/runs/{}/evaluation${qs}` -> `/api/runs/{}/evaluation`)
    if text.endswith("{}") and not text.endswith("/{}") and text != "{}":
        text = text[:-2]
    # Replace `{param}` / `{param:type}` -> `{}`
    text = _PARAM_BRACE_RE.sub("{}", text)
    # Replace Express-style `/:id` -> `/{}`
    text = _PARAM_COLON_RE.sub("/{}", text)
    # Collapse repeated slashes
    while "//" in text:
        text = text.replace("//", "/")
    if len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    return text, is_catchall


def _join_route_prefix(*parts: str) -> str:
    cleaned = [p.strip() for p in parts if p and p.strip()]
    if not cleaned:
        return "/"
    joined = "/".join(p.strip("/") for p in cleaned if p.strip("/"))
    return "/" + joined if joined else "/"


def _str_const(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _dotted_ast(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_ast(node.value)
        if parent:
            return f"{parent}.{node.attr}"
    return None


def _extract_methods_list(node: ast.expr | None) -> list[str]:
    if node is None:
        return ["GET"]
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out = [
            elt.value.upper()
            for elt in node.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.upper() in _HTTP_METHODS
        ]
        return out or ["GET"]
    s = _str_const(node)
    if s and s.upper() in _HTTP_METHODS:
        return [s.upper()]
    return ["GET"]


def _extract_openapi_providers(
    repo_root: Path,
    config: CodeKeelConfig,
    py_nodes: dict[str, NodeRecord],
) -> list[HttpProvider]:
    """Load OpenAPI JSON/YAML providers when configured or present at repo root (Section 8.2)."""
    spec_path: Path | None = None
    if config.openapi:
        cand = repo_root / config.openapi
        if cand.is_file():
            spec_path = cand
    else:
        for rel in _OPENAPI_DEFAULT_CANDIDATES:
            cand = repo_root / rel
            if cand.is_file():
                spec_path = cand
                break
    if spec_path is None:
        return []

    try:
        raw = spec_path.read_text(encoding="utf-8")
        doc = json.loads(raw) if spec_path.suffix == ".json" else yaml.safe_load(raw)
    except (OSError, json.JSONDecodeError, yaml.YAMLError):
        return []
    if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
        return []

    # Map function name -> node_id for matching operationId when unambiguous
    fn_by_name: dict[str, list[str]] = {}
    for nid, n in py_nodes.items():
        if n.kind in ("function", "method"):
            fn_by_name.setdefault(n.name, []).append(nid)

    rel_spec = spec_path.resolve().relative_to(repo_root.resolve()).as_posix()
    providers: list[HttpProvider] = []
    for raw_path, item in doc["paths"].items():
        if not isinstance(raw_path, str) or not isinstance(item, dict):
            continue
        norm, catchall = normalize_http_path(raw_path)
        if norm is None:
            continue
        for method_raw, op in item.items():
            method = str(method_raw).upper()
            if method not in _HTTP_METHODS or not isinstance(op, dict):
                continue
            op_id = op.get("operationId")
            handler_id = ""
            file_path = rel_spec
            line = 1
            if isinstance(op_id, str) and op_id in fn_by_name and len(fn_by_name[op_id]) == 1:
                handler_id = fn_by_name[op_id][0]
                hnode = py_nodes[handler_id]
                file_path = hnode.path
                line = hnode.line_start
            summary = str(op.get("summary") or "")
            providers.append(
                HttpProvider(
                    method=method,
                    norm_path=norm,
                    is_catchall=catchall,
                    handler_id=handler_id,
                    file_path=file_path,
                    line=line,
                    source="openapi",
                    summary=summary,
                )
            )
    return providers


def _extract_python_route_providers(
    repo_root: Path,
    py_paths: list[str],
    py_nodes: dict[str, NodeRecord],
    py_edges: tuple[EdgeRecord, ...],
) -> list[HttpProvider]:
    """Extract FastAPI (@app/@router + APIRouter/include_router prefixes) & Starlette Route(...) providers."""
    # Map (file_path, import_line) -> target_file from resolved Python import edges
    import_target_by_line: dict[tuple[str, int], str] = {}
    file_imports: dict[str, dict[str, str]] = {}
    for e in py_edges:
        if e.kind == "import" and e.src in py_nodes and py_nodes[e.src].kind == "file":
            import_target_by_line[(e.src, e.line)] = e.dst.split("::", 1)[0]
            dst_name = e.dst.split("::", 1)[1].split(".")[-1] if "::" in e.dst else Path(e.dst).stem
            file_imports.setdefault(e.src, {})[dst_name] = e.dst

    router_own_prefix: dict[tuple[str, str], str] = {}
    include_prefixes: dict[tuple[str, str], list[str]] = {}
    raw_fastapi_routes: list[tuple[str, str, str, list[str], str, int]] = []
    # (rel_path, router_var, raw_path, methods, func_qualname, line)
    starlette_routes: list[HttpProvider] = []

    parsed_trees: dict[str, ast.Module] = {}
    for rel in py_paths:
        abs_p = repo_root / rel
        if not abs_p.is_file():
            continue
        try:
            src = abs_p.read_text(encoding="utf-8")
            parsed_trees[rel] = ast.parse(src, filename=rel)
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue

    # Pass 1a: discover APIRouter(prefix=...) variables across all files first
    for rel, tree in parsed_trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                callee = _dotted_ast(node.value.func) or ""
                if callee.rsplit(".", 1)[-1] == "APIRouter":
                    pref = ""
                    for kw in node.value.keywords:
                        if kw.arg == "prefix":
                            pref = _str_const(kw.value) or ""
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            router_own_prefix[(rel, tgt.id)] = pref

    # Pass 1b: discover include_router(..., prefix=...) and match to Pass 1a routers
    for rel, tree in parsed_trees.items():
        mod_import_targets: dict[str, tuple[str, str | None]] = {}
        # local_name -> (target_file, original_imported_name_or_None)
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom):
                line_file = import_target_by_line.get((rel, stmt.lineno))
                for alias in stmt.names:
                    local = alias.asname or alias.name
                    imp_dst = file_imports.get(rel, {}).get(alias.name)
                    target_file = imp_dst.split("::", 1)[0] if imp_dst else line_file
                    if target_file:
                        mod_import_targets[local] = (target_file, alias.name)
            elif isinstance(stmt, ast.Import):
                line_file = import_target_by_line.get((rel, stmt.lineno))
                for alias in stmt.names:
                    local = alias.asname or alias.name.split(".")[0]
                    imp_dst = file_imports.get(rel, {}).get(alias.name.split(".")[-1])
                    target_file = imp_dst.split("::", 1)[0] if imp_dst else line_file
                    if target_file:
                        mod_import_targets[local] = (target_file, None)

        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "include_router":
                if not node.args:
                    continue
                arg_dotted = _dotted_ast(node.args[0])
                if not arg_dotted:
                    continue
                inc_pref = ""
                for kw in node.keywords:
                    if kw.arg == "prefix":
                        inc_pref = _str_const(kw.value) or ""
                if "." in arg_dotted:
                    mod_alias, rvar = arg_dotted.rsplit(".", 1)
                    entry = mod_import_targets.get(mod_alias)
                    target_file = entry[0] if entry else rel
                    include_prefixes.setdefault((target_file, rvar), []).append(inc_pref)
                else:
                    if (rel, arg_dotted) in router_own_prefix:
                        include_prefixes.setdefault((rel, arg_dotted), []).append(inc_pref)
                    else:
                        entry = mod_import_targets.get(arg_dotted)
                        if entry:
                            target_file, orig_name = entry
                            if orig_name and (target_file, orig_name) in router_own_prefix:
                                include_prefixes.setdefault((target_file, orig_name), []).append(inc_pref)
                            else:
                                for rf, rv in list(router_own_prefix):
                                    if rf == target_file:
                                        include_prefixes.setdefault((rf, rv), []).append(inc_pref)

    # Pass 2: collect FastAPI decorators and Starlette Route(...) calls
    for rel, tree in parsed_trees.items():
        local_defs = {
            n.name: nid
            for nid, n in py_nodes.items()
            if n.path == rel and n.kind in ("function", "method", "class")
        }
        imp_map = file_imports.get(rel, {})

        def _visit_scope(
            stmts: list[ast.stmt],
            scope_qual: str | None,
            *,
            _rel: str = rel,
            _local_defs: dict[str, str] = local_defs,
            _imp_map: dict[str, str] = imp_map,
        ) -> None:
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qual = f"{scope_qual}.{stmt.name}" if scope_qual else stmt.name
                    for dec in stmt.decorator_list:
                        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                            meth_attr = dec.func.attr.lower()
                            if meth_attr in _FASTAPI_DECORATOR_METHODS:
                                rvar = _dotted_ast(dec.func.value) or ""
                                raw_p = _str_const(dec.args[0]) if dec.args else None
                                if raw_p is None:
                                    for kw in dec.keywords:
                                        if kw.arg == "path":
                                            raw_p = _str_const(kw.value)
                                if raw_p:
                                    if meth_attr == "api_route":
                                        m_kw = next((kw.value for kw in dec.keywords if kw.arg == "methods"), None)
                                        methods = _extract_methods_list(m_kw)
                                    else:
                                        methods = [meth_attr.upper()]
                                    raw_fastapi_routes.append((_rel, rvar, raw_p, methods, qual, dec.lineno))
                    _visit_scope(stmt.body, qual)
                elif isinstance(stmt, ast.ClassDef):
                    qual = f"{scope_qual}.{stmt.name}" if scope_qual else stmt.name
                    _visit_scope(stmt.body, qual)
                else:
                    # Scan for Starlette `Route('/api/...', endpoint, methods=[...])`
                    for sub in ast.walk(stmt):
                        if not isinstance(sub, ast.Call):
                            continue
                        callee = _dotted_ast(sub.func) or ""
                        if callee.rsplit(".", 1)[-1] != "Route":
                            continue
                        raw_p = _str_const(sub.args[0]) if sub.args else None
                        if raw_p is None:
                            for kw in sub.keywords:
                                if kw.arg == "path":
                                    raw_p = _str_const(kw.value)
                        if not raw_p or not raw_p.startswith("/"):
                            continue
                        ep_expr = sub.args[1] if len(sub.args) >= 2 else next(
                            (kw.value for kw in sub.keywords if kw.arg == "endpoint"), None
                        )
                        methods_expr = next(
                            (kw.value for kw in sub.keywords if kw.arg == "methods"), None
                        )
                        methods = _extract_methods_list(methods_expr)
                        norm, catchall = normalize_http_path(raw_p)
                        if norm is None:
                            continue
                        ep_name = _dotted_ast(ep_expr)
                        handler_id = ""
                        if ep_name:
                            if scope_qual and f"{_rel}::{scope_qual}.{ep_name}" in py_nodes:
                                handler_id = f"{_rel}::{scope_qual}.{ep_name}"
                            elif ep_name in _local_defs:
                                handler_id = _local_defs[ep_name]
                            elif ep_name in _imp_map and _imp_map[ep_name] in py_nodes:
                                handler_id = _imp_map[ep_name]
                        if not handler_id:
                            handler_id = (
                                f"{_rel}::{scope_qual}"
                                if (scope_qual and f"{_rel}::{scope_qual}" in py_nodes)
                                else _rel
                            )
                        starlette_routes.append(
                            HttpProvider(
                                method=methods[0],
                                norm_path=norm,
                                is_catchall=catchall,
                                handler_id=handler_id,
                                file_path=_rel,
                                line=sub.lineno,
                                source="starlette",
                            )
                        )
                        for extra_m in methods[1:]:
                            starlette_routes.append(
                                HttpProvider(
                                    method=extra_m,
                                    norm_path=norm,
                                    is_catchall=catchall,
                                    handler_id=handler_id,
                                    file_path=_rel,
                                    line=sub.lineno,
                                    source="starlette",
                                )
                            )

        _visit_scope(tree.body, None)

    providers: list[HttpProvider] = []
    for rel, rvar, raw_p, methods, qual, line in raw_fastapi_routes:
        own_pref = router_own_prefix.get((rel, rvar), "")
        inc_prefs = include_prefixes.get((rel, rvar), [""])
        handler_id = f"{rel}::{qual}" if f"{rel}::{qual}" in py_nodes else rel
        for inc_p in inc_prefs:
            full_raw = _join_route_prefix(inc_p, own_pref, raw_p)
            norm, catchall = normalize_http_path(full_raw)
            if norm is None:
                continue
            for m in methods:
                providers.append(
                    HttpProvider(
                        method=m,
                        norm_path=norm,
                        is_catchall=catchall,
                        handler_id=handler_id,
                        file_path=rel,
                        line=line,
                        source="fastapi",
                    )
                )

    providers.extend(starlette_routes)
    return providers, parsed_trees


def _extract_python_http_consumers(
    parsed_trees: dict[str, ast.Module],
    py_nodes: dict[str, NodeRecord],
    configured_clients: set[str],
) -> tuple[list[HttpConsumer], list[UnresolvedRecord]]:
    """Extract Python HTTP consumers when configured in `codekeel.yaml` `http_clients`."""
    if not configured_clients:
        return [], []
    configured_leaves = {c.rsplit(".", 1)[-1] for c in configured_clients}
    consumers: list[HttpConsumer] = []
    unresolved: list[UnresolvedRecord] = []

    def _url_from_expr(expr: ast.expr) -> tuple[str | None, bool]:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value, False
        if isinstance(expr, ast.JoinedStr):
            parts: list[str] = []
            for v in expr.values:
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    parts.append(v.value)
                else:
                    parts.append("{}")
            joined = "".join(parts)
            if joined.startswith(("/", "http://", "https://")):
                return joined, False
        return None, True

    for rel, tree in parsed_trees.items():
        def _walk(stmts: list[ast.stmt], scope_qual: str | None, *, _rel: str = rel) -> None:
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    q = f"{scope_qual}.{stmt.name}" if scope_qual else stmt.name
                    _walk(stmt.body, q)
                else:
                    for sub in ast.walk(stmt):
                        if not isinstance(sub, ast.Call):
                            continue
                        callee = _dotted_ast(sub.func) or ""
                        if not callee:
                            continue
                        leaf = callee.rsplit(".", 1)[-1]
                        if callee not in configured_clients and leaf not in configured_leaves:
                            continue
                        url_expr = sub.args[0] if sub.args else next(
                            (kw.value for kw in sub.keywords if kw.arg in ("url", "path")), None
                        )
                        if url_expr is None:
                            continue
                        method = leaf.upper() if leaf.upper() in _HTTP_METHODS else "GET"
                        for kw in sub.keywords:
                            if kw.arg == "method":
                                mval = _str_const(kw.value)
                                if mval and mval.upper() in _HTTP_METHODS:
                                    method = mval.upper()
                        caller_id = (
                            f"{_rel}::{scope_qual}"
                            if (scope_qual and f"{_rel}::{scope_qual}" in py_nodes)
                            else _rel
                        )
                        raw_url, is_dyn = _url_from_expr(url_expr)
                        if is_dyn or raw_url is None:
                            unresolved.append(
                                UnresolvedRecord(
                                    src=caller_id,
                                    called_name=callee,
                                    path=_rel,
                                    line=sub.lineno,
                                    reason="动态",
                                    candidates="[]",
                                )
                            )
                            continue
                        norm, _ = normalize_http_path(raw_url)
                        if norm is None:
                            continue
                        consumers.append(
                            HttpConsumer(
                                method=method,
                                norm_path=norm,
                                caller_id=caller_id,
                                file_path=_rel,
                                line=sub.lineno,
                                confidence="确定",
                                via=callee,
                            )
                        )

        _walk(tree.body, None)

    return consumers, unresolved


def _path_matches_provider(consumer_path: str, provider_path: str, is_catchall: bool) -> bool:
    """Return True if a concrete consumer path matches a parameterized/catchall provider route."""
    c_segs = [s for s in consumer_path.split("/") if s]
    p_segs = [s for s in provider_path.split("/") if s]
    if is_catchall and p_segs and p_segs[-1] == "{}":
        prefix = p_segs[:-1]
        if len(c_segs) < len(prefix):
            return False
        return all(ps == "{}" or ps == cs for ps, cs in zip(prefix, c_segs[: len(prefix)], strict=False))
    if len(c_segs) != len(p_segs):
        return False
    return all(ps == "{}" or ps == cs for ps, cs in zip(p_segs, c_segs, strict=False))


def resolve_http_interfaces(
    repo_root: Path,
    config: CodeKeelConfig,
    py_paths: list[str],
    py_nodes: dict[str, NodeRecord],
    py_edges: tuple[EdgeRecord, ...],
    ts_facts_by_path: dict[str, TSFileFacts],
    ts_nodes: dict[str, NodeRecord],
    all_parsed_docs: dict[str, ParsedDocstring],
) -> ResolvedHttpGraph:
    """Build cross-language `http:<METHOD> <path>` nodes, `provide`/`consume` edges, and blind spots."""
    # 1. Gather providers: OpenAPI preferred when present, plus Python FastAPI/Starlette routes
    openapi_providers = _extract_openapi_providers(repo_root, config, py_nodes)
    py_providers, py_parsed_trees = _extract_python_route_providers(repo_root, py_paths, py_nodes, py_edges)

    providers_by_id: dict[str, list[HttpProvider]] = {}
    # OpenAPI takes precedence for matching (method, norm_path), while Python routes supply handler links
    openapi_keys = {(p.method, p.norm_path) for p in openapi_providers}
    for p in openapi_providers:
        hid = f"http:{p.method} {p.norm_path}"
        providers_by_id.setdefault(hid, []).append(p)
    for p in py_providers:
        hid = f"http:{p.method} {p.norm_path}"
        if (p.method, p.norm_path) in openapi_keys:
            # Enrich OpenAPI provider with concrete Python handler if OpenAPI had no handler_id
            existing = providers_by_id[hid]
            if existing and not existing[0].handler_id and p.handler_id:
                providers_by_id[hid] = [
                    HttpProvider(
                        method=existing[0].method,
                        norm_path=existing[0].norm_path,
                        is_catchall=existing[0].is_catchall or p.is_catchall,
                        handler_id=p.handler_id,
                        file_path=p.file_path,
                        line=p.line,
                        source="openapi",
                        summary=existing[0].summary,
                    )
                ]
        else:
            providers_by_id.setdefault(hid, []).append(p)

    # 2. Gather consumers from TS `fetch(...)`, configured `http_clients`, and `@effects http ...` / `Effects: http ...`
    configured_clients = set(config.http_clients)
    configured_leaves = {c.rsplit(".", 1)[-1] for c in configured_clients}

    consumers: list[HttpConsumer] = []
    unresolved: list[UnresolvedRecord] = []

    for rel_path, tsf in ts_facts_by_path.items():
        for hc in tsf.http_calls:
            matches_client = hc.is_builtin_fetch or (
                hc.callee in configured_clients or hc.callee.rsplit(".", 1)[-1] in configured_leaves
            )
            if not matches_client:
                continue
            caller_id = (
                f"{rel_path}::{hc.scope_qualname}"
                if (hc.scope_qualname and f"{rel_path}::{hc.scope_qualname}" in ts_nodes)
                else rel_path
            )
            if hc.is_dynamic or hc.url_template is None:
                unresolved.append(
                    UnresolvedRecord(
                        src=caller_id,
                        called_name=hc.callee,
                        path=rel_path,
                        line=hc.line,
                        reason="动态",
                        candidates="[]",
                    )
                )
                continue
            norm, _ = normalize_http_path(hc.url_template)
            if norm is None:
                unresolved.append(
                    UnresolvedRecord(
                        src=caller_id,
                        called_name=hc.callee,
                        path=rel_path,
                        line=hc.line,
                        reason="动态",
                        candidates="[]",
                    )
                )
                continue
            consumers.append(
                HttpConsumer(
                    method=hc.method,
                    norm_path=norm,
                    caller_id=caller_id,
                    file_path=rel_path,
                    line=hc.line,
                    confidence="确定",
                    via=hc.callee if not hc.is_builtin_fetch else "",
                )
            )

    py_consumers, py_unres = _extract_python_http_consumers(py_parsed_trees, py_nodes, configured_clients)
    consumers.extend(py_consumers)
    unresolved.extend(py_unres)

    # Also honor explicit `Effects: http <METHOD> <path>` / `@effects http <METHOD> <path>`
    all_nodes_known = set(py_nodes) | set(ts_nodes)
    for node_id, parsed in all_parsed_docs.items():
        if node_id not in all_nodes_known:
            continue
        file_path = node_id.split("::", 1)[0] if "::" in node_id else node_id
        for eff in parsed.effects:
            if eff.action != "http":
                continue
            parts = eff.target.strip().split(None, 1)
            if len(parts) != 2 or parts[0].upper() not in _HTTP_METHODS:
                continue
            norm, _ = normalize_http_path(parts[1])
            if norm is None:
                continue
            consumers.append(
                HttpConsumer(
                    method=parts[0].upper(),
                    norm_path=norm,
                    caller_id=node_id,
                    file_path=file_path,
                    line=eff.line,
                    confidence="声明",
                    via="Effects",
                )
            )

    # 3. Materialize HTTP nodes & edges while preserving L0..L3 parent-chain edge conservation
    nodes: list[NodeRecord] = []
    edges: list[EdgeRecord] = []
    notes: list[NoteRecord] = []
    created_http_nodes: set[str] = set()
    need_external_http_hierarchy = False

    def _ensure_external_http_hierarchy() -> None:
        nonlocal need_external_http_hierarchy
        if need_external_http_hierarchy:
            return
        need_external_http_hierarchy = True
        nodes.extend(
            [
                NodeRecord(
                    id="zone:http",
                    parent=None,
                    level=0,
                    kind="zone",
                    lang="",
                    path="",
                    line_start=0,
                    line_end=0,
                    name="http",
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="外部或未匹配 HTTP 接口",
                    summary_source="none",
                ),
                NodeRecord(
                    id="http.external",
                    parent="zone:http",
                    level=1,
                    kind="subsystem",
                    lang="",
                    path="",
                    line_start=0,
                    line_end=0,
                    name="http.external",
                    signature="接口:L4",
                    is_public=1,
                    is_planned=0,
                    summary="未在仓内找到提供方的 HTTP 请求（可能指向外部服务）",
                    summary_source="none",
                ),
                NodeRecord(
                    id="http:external",
                    parent="http.external",
                    level=2,
                    kind="file",
                    lang="http",
                    path="http:external",
                    line_start=0,
                    line_end=0,
                    name="http:external",
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="外部 HTTP 接口节点",
                    summary_source="none",
                ),
            ]
        )

    # Emit provider-backed HTTP nodes and `provide` edges
    for http_id, plist in sorted(providers_by_id.items()):
        primary = plist[0]
        parent_file = primary.file_path if primary.file_path in py_nodes else None
        if parent_file is None:
            _ensure_external_http_hierarchy()
            parent_file = "http:external"
        nodes.append(
            NodeRecord(
                id=http_id,
                parent=parent_file,
                level=3,
                kind="http",
                lang="http",
                path=primary.file_path if primary.file_path in py_nodes else "http:external",
                line_start=primary.line,
                line_end=primary.line,
                name=f"{primary.method} {primary.norm_path}",
                signature=f"{primary.method} {primary.norm_path}",
                is_public=1,
                is_planned=0,
                summary=primary.summary,
                summary_source="docstring" if primary.summary else "none",
            )
        )
        created_http_nodes.add(http_id)
        seen_provide: set[tuple[str, int]] = set()
        for p in plist:
            if p.handler_id and p.handler_id in py_nodes:
                pkey = (p.handler_id, p.line)
                if pkey not in seen_provide:
                    seen_provide.add(pkey)
                    edges.append(
                        EdgeRecord(
                            src=p.handler_id,
                            dst=http_id,
                            kind="provide",
                            confidence="确定",
                            path=p.file_path,
                            line=p.line,
                            via=p.source,
                        )
                    )

    # Match consumers to provider HTTP nodes (exact -> parameterized/catchall -> unmatched external)
    seen_consume: set[tuple[str, str, int]] = set()
    for c in consumers:
        exact_id = f"http:{c.method} {c.norm_path}"
        target_id: str | None = None
        conf = c.confidence
        via = c.via

        if exact_id in created_http_nodes:
            target_id = exact_id
        else:
            # Try parameterized/catchall provider match with same HTTP method
            param_matches: list[tuple[int, str]] = []
            for pid, plist in providers_by_id.items():
                p0 = plist[0]
                if p0.method != c.method:
                    continue
                if _path_matches_provider(c.norm_path, p0.norm_path, p0.is_catchall):
                    # Prefer non-catchall and more literal segments
                    lit_score = (0 if p0.is_catchall else 100) + sum(
                        1 for seg in p0.norm_path.split("/") if seg and seg != "{}"
                    )
                    param_matches.append((lit_score, pid))
            if param_matches:
                param_matches.sort(key=lambda x: (-x[0], x[1]))
                top_score = param_matches[0][0]
                top_ids = [pid for sc, pid in param_matches if sc == top_score]
                if len(top_ids) == 1:
                    target_id = top_ids[0]
                    if conf == "确定":
                        conf = "推断"
                    via = f"{via} (param_match)" if via else "param_match"

        if target_id is None:
            _ensure_external_http_hierarchy()
            target_id = exact_id
            if target_id not in created_http_nodes:
                nodes.append(
                    NodeRecord(
                        id=target_id,
                        parent="http:external",
                        level=3,
                        kind="http",
                        lang="http",
                        path="http:external",
                        line_start=0,
                        line_end=0,
                        name=f"{c.method} {c.norm_path}",
                        signature=f"{c.method} {c.norm_path}",
                        is_public=1,
                        is_planned=0,
                        summary="未找到仓内提供方的 HTTP 请求（可能指向外部服务）",
                        summary_source="none",
                    )
                )
                created_http_nodes.add(target_id)
                notes.append(
                    NoteRecord(
                        node_id=target_id,
                        tag="http_unmatched",
                        text=f"HTTP 请求 {c.method} {c.norm_path} 未匹配到仓内提供方（可能指向外部服务）",
                        line=c.line,
                    )
                )

        ckey = (c.caller_id, target_id, c.line)
        if ckey not in seen_consume:
            seen_consume.add(ckey)
            edges.append(
                EdgeRecord(
                    src=c.caller_id,
                    dst=target_id,
                    kind="consume",
                    confidence=conf,
                    path=c.file_path,
                    line=c.line,
                    via=via,
                )
            )

    return ResolvedHttpGraph(
        nodes=tuple(nodes),
        edges=tuple(edges),
        unresolved=tuple(unresolved),
        notes=tuple(notes),
    )
