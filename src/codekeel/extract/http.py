"""Cross-language HTTP interface extraction and provider/consumer matching (Section 8.2)."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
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
class RouterFact:
    """`name = APIRouter(prefix=...)`."""

    name: str
    prefix: str


@dataclass(frozen=True)
class RouterMountFact:
    """`app.include_router(router, prefix=...)`; `router` is the dotted text as written."""

    router: str
    prefix: str


@dataclass(frozen=True)
class ImportBindingFact:
    """A module-level import that may name a mounted router."""

    local: str
    name: str
    is_from: bool
    line: int


@dataclass(frozen=True)
class DecoratedRouteFact:
    """`@router.get("/path")` on a function; `router` is empty when it is not a plain dotted name."""

    router: str
    path: str
    methods: tuple[str, ...]
    qualname: str
    line: int


@dataclass(frozen=True)
class RouteCallFact:
    """Starlette `Route("/path", endpoint, methods=[...])`."""

    path: str
    methods: tuple[str, ...]
    endpoint: str | None
    scope: str | None
    line: int


@dataclass(frozen=True)
class ClientCallFact:
    """A call to a configured HTTP client; `url` is None when it is not statically known."""

    callee: str
    method: str
    url: str | None
    scope: str | None
    line: int


@dataclass(frozen=True)
class HttpFacts:
    """What one Python file says about HTTP, before any other file is consulted.

    These are cached with the file's other facts, so they hold only what the file itself
    determines: prefixes, handlers and mounts that span files are joined on every build.
    """

    routers: tuple[RouterFact, ...] = ()
    mounts: tuple[RouterMountFact, ...] = ()
    imports: tuple[ImportBindingFact, ...] = ()
    decorated_routes: tuple[DecoratedRouteFact, ...] = ()
    route_calls: tuple[RouteCallFact, ...] = ()
    client_calls: tuple[ClientCallFact, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HttpFacts:
        return cls(
            routers=tuple(RouterFact(**d) for d in data["routers"]),
            mounts=tuple(RouterMountFact(**d) for d in data["mounts"]),
            imports=tuple(ImportBindingFact(**d) for d in data["imports"]),
            decorated_routes=tuple(
                DecoratedRouteFact(**{**d, "methods": tuple(d["methods"])}) for d in data["decorated_routes"]
            ),
            route_calls=tuple(RouteCallFact(**{**d, "methods": tuple(d["methods"])}) for d in data["route_calls"]),
            client_calls=tuple(ClientCallFact(**d) for d in data["client_calls"]),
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


def _leaf(dotted: str) -> str:
    return dotted.rsplit(".", 1)[-1]


def _keyword(call: ast.Call, *names: str) -> ast.expr | None:
    return next((kw.value for kw in call.keywords if kw.arg in names), None)


def _extract_methods_list(node: ast.expr | None) -> tuple[str, ...]:
    if node is None:
        return ("GET",)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out = tuple(
            elt.value.upper()
            for elt in node.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.upper() in _HTTP_METHODS
        )
        return out or ("GET",)
    s = _str_const(node)
    if s and s.upper() in _HTTP_METHODS:
        return (s.upper(),)
    return ("GET",)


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


def extract_http_facts(tree: ast.Module, http_clients: frozenset[str]) -> HttpFacts | None:
    """Collect one parsed file's HTTP routes, mounts and client calls; None when it has none."""
    routers: list[RouterFact] = []
    mounts: list[RouterMountFact] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Call) and _leaf(_dotted_ast(node.value.func) or "") == "APIRouter":
                prefix = _str_const(_keyword(node.value, "prefix")) or ""
                routers.extend(RouterFact(tgt.id, prefix) for tgt in node.targets if isinstance(tgt, ast.Name))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "include_router":
            router = _dotted_ast(node.args[0]) if node.args else None
            if router:
                mounts.append(RouterMountFact(router, _str_const(_keyword(node, "prefix")) or ""))

    scopes = _HttpScopeVisitor(http_clients)
    scopes.visit(tree.body, None)
    facts = HttpFacts(
        routers=tuple(routers),
        mounts=tuple(mounts),
        imports=_import_bindings(tree) if mounts else (),
        decorated_routes=tuple(scopes.decorated_routes),
        route_calls=tuple(scopes.route_calls),
        client_calls=tuple(scopes.client_calls),
    )
    return facts if facts != HttpFacts() else None


def _import_bindings(tree: ast.Module) -> tuple[ImportBindingFact, ...]:
    bindings: list[ImportBindingFact] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            bindings.extend(ImportBindingFact(a.asname or a.name, a.name, True, stmt.lineno) for a in stmt.names)
        elif isinstance(stmt, ast.Import):
            bindings.extend(
                ImportBindingFact(a.asname or a.name.split(".")[0], a.name, False, stmt.lineno) for a in stmt.names
            )
    return tuple(bindings)


class _HttpScopeVisitor:
    """Collect routes and client calls together with the function or class they are written in."""

    def __init__(self, http_clients: frozenset[str]) -> None:
        self.client_leaves = {_leaf(c) for c in http_clients}
        self.decorated_routes: list[DecoratedRouteFact] = []
        self.route_calls: list[RouteCallFact] = []
        self.client_calls: list[ClientCallFact] = []

    def visit(self, stmts: list[ast.stmt], scope: str | None) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qualname = f"{scope}.{stmt.name}" if scope else stmt.name
                if not isinstance(stmt, ast.ClassDef):
                    self._visit_decorators(stmt, qualname)
                self.visit(stmt.body, qualname)
                continue
            for node in ast.walk(stmt):
                if not isinstance(node, ast.Call):
                    continue
                callee = _dotted_ast(node.func)
                if not callee:
                    continue
                leaf = _leaf(callee)
                if leaf == "Route":
                    self._visit_route_call(node, scope)
                if leaf in self.client_leaves:
                    self._visit_client_call(node, callee, scope)

    def _visit_decorators(self, func: ast.FunctionDef | ast.AsyncFunctionDef, qualname: str) -> None:
        for dec in func.decorator_list:
            if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                continue
            verb = dec.func.attr.lower()
            if verb not in _FASTAPI_DECORATOR_METHODS:
                continue
            path = _route_path(dec)
            if not path:
                continue
            methods = _extract_methods_list(_keyword(dec, "methods")) if verb == "api_route" else (verb.upper(),)
            router = _dotted_ast(dec.func.value) or ""
            self.decorated_routes.append(DecoratedRouteFact(router, path, methods, qualname, dec.lineno))

    def _visit_route_call(self, call: ast.Call, scope: str | None) -> None:
        path = _route_path(call)
        if not path or not path.startswith("/"):
            return
        endpoint = call.args[1] if len(call.args) >= 2 else _keyword(call, "endpoint")
        methods = _extract_methods_list(_keyword(call, "methods"))
        self.route_calls.append(RouteCallFact(path, methods, _dotted_ast(endpoint), scope, call.lineno))

    def _visit_client_call(self, call: ast.Call, callee: str, scope: str | None) -> None:
        url = call.args[0] if call.args else _keyword(call, "url", "path")
        if url is None:
            return
        explicit = (_str_const(_keyword(call, "method")) or "").upper()
        implied = _leaf(callee).upper()
        method = next((m for m in (explicit, implied) if m in _HTTP_METHODS), "GET")
        self.client_calls.append(ClientCallFact(callee, method, _static_url(url), scope, call.lineno))


def _route_path(call: ast.Call) -> str | None:
    positional = _str_const(call.args[0]) if call.args else None
    return positional if positional is not None else _str_const(_keyword(call, "path"))


def _static_url(expr: ast.expr) -> str | None:
    """URL text with `{}` for interpolated parts, or None if even its start is unknown."""
    if isinstance(expr, ast.JoinedStr):
        text = "".join(_str_const(part) or "{}" for part in expr.values)
        return text if text.startswith(("/", "http://", "https://")) else None
    return _str_const(expr)


class _PythonImports:
    """Resolved import edges, indexed the two ways route assembly looks them up."""

    def __init__(self, py_nodes: Mapping[str, NodeRecord], py_edges: tuple[EdgeRecord, ...]) -> None:
        self._file_by_line: dict[tuple[str, int], str] = {}
        self.by_name: dict[str, dict[str, str]] = {}
        for e in py_edges:
            if e.kind == "import" and e.src in py_nodes and py_nodes[e.src].kind == "file":
                file_id, _, qualname = e.dst.partition("::")
                self._file_by_line[(e.src, e.line)] = file_id
                name = _leaf(qualname) if qualname else Path(e.dst).stem
                self.by_name.setdefault(e.src, {})[name] = e.dst

    def target_file(self, rel: str, binding: ImportBindingFact) -> str | None:
        dst = self.by_name.get(rel, {}).get(binding.name if binding.is_from else _leaf(binding.name))
        return dst.split("::", 1)[0] if dst else self._file_by_line.get((rel, binding.line))


def _mounted_prefixes(
    http_facts: Mapping[str, HttpFacts],
    own_prefix: Mapping[tuple[str, str], str],
    imports: _PythonImports,
) -> dict[tuple[str, str], list[str]]:
    """Map each router `(file, name)` to the prefixes it is mounted under anywhere in the repository."""
    prefixes: dict[tuple[str, str], list[str]] = {}
    for rel, facts in http_facts.items():
        bound: dict[str, tuple[str, ImportBindingFact]] = {}
        for binding in facts.imports:
            target = imports.target_file(rel, binding)
            if target:
                bound[binding.local] = (target, binding)
        for mount in facts.mounts:
            if "." in mount.router:
                module, name = mount.router.rsplit(".", 1)
                routers = [(bound[module][0] if module in bound else rel, name)]
            elif (rel, mount.router) in own_prefix:
                routers = [(rel, mount.router)]
            elif mount.router in bound:
                target, binding = bound[mount.router]
                routers = [(target, binding.name)]
                if not binding.is_from or routers[0] not in own_prefix:
                    # Re-exported or renamed: the router is one of those the target file defines.
                    routers = [key for key in own_prefix if key[0] == target]
            else:
                continue
            for key in routers:
                prefixes.setdefault(key, []).append(mount.prefix)
    return prefixes


def _python_route_providers(
    http_facts: Mapping[str, HttpFacts],
    py_nodes: Mapping[str, NodeRecord],
    py_edges: tuple[EdgeRecord, ...],
) -> list[HttpProvider]:
    """Join per-file FastAPI and Starlette facts into full paths with their handlers."""
    imports = _PythonImports(py_nodes, py_edges)
    own_prefix = {(rel, r.name): r.prefix for rel, facts in http_facts.items() for r in facts.routers}
    mounted = _mounted_prefixes(http_facts, own_prefix, imports)
    providers: list[HttpProvider] = []

    def add(path: str, methods: tuple[str, ...], handler_id: str, rel: str, line: int, source: str) -> None:
        norm, catchall = normalize_http_path(path)
        if norm is not None:
            providers.extend(HttpProvider(m, norm, catchall, handler_id, rel, line, source) for m in methods)

    for rel, facts in http_facts.items():
        for route in facts.decorated_routes:
            key = (rel, route.router)
            handler_id = _scope_node(rel, route.qualname, py_nodes)
            for prefix in mounted.get(key, [""]):
                path = _join_route_prefix(prefix, own_prefix.get(key, ""), route.path)
                add(path, route.methods, handler_id, rel, route.line, "fastapi")

    defs_by_file: dict[str, dict[str, str]] = {rel: {} for rel, facts in http_facts.items() if facts.route_calls}
    for node_id, node in py_nodes.items():
        if node.path in defs_by_file and node.kind in ("function", "method", "class"):
            defs_by_file[node.path][node.name] = node_id
    for rel, local_defs in defs_by_file.items():
        for call in http_facts[rel].route_calls:
            handler_id = _endpoint_node(rel, call, local_defs, imports.by_name.get(rel, {}), py_nodes)
            add(call.path, call.methods, handler_id, rel, call.line, "starlette")
    return providers


def _scope_node(rel: str, scope: str | None, nodes: Mapping[str, NodeRecord]) -> str:
    """Node of the enclosing definition, or the file when the index has no such node."""
    node_id = f"{rel}::{scope}"
    return node_id if scope and node_id in nodes else rel


def _endpoint_node(
    rel: str,
    call: RouteCallFact,
    local_defs: Mapping[str, str],
    imported: Mapping[str, str],
    py_nodes: Mapping[str, NodeRecord],
) -> str:
    if call.endpoint:
        nested = f"{rel}::{call.scope}.{call.endpoint}"
        if call.scope and nested in py_nodes:
            return nested
        if call.endpoint in local_defs:
            return local_defs[call.endpoint]
        if imported.get(call.endpoint) in py_nodes:
            return imported[call.endpoint]
    return _scope_node(rel, call.scope, py_nodes)


def _python_http_consumers(
    http_facts: Mapping[str, HttpFacts], py_nodes: Mapping[str, NodeRecord]
) -> tuple[list[HttpConsumer], list[UnresolvedRecord]]:
    """Attribute configured `http_clients` calls to nodes; non-static URLs are reported, not dropped."""
    consumers: list[HttpConsumer] = []
    unresolved: list[UnresolvedRecord] = []
    for rel, facts in http_facts.items():
        for call in facts.client_calls:
            caller_id = _scope_node(rel, call.scope, py_nodes)
            if call.url is None:
                unresolved.append(UnresolvedRecord(caller_id, call.callee, rel, call.line, "动态", "[]"))
                continue
            norm, _ = normalize_http_path(call.url)
            if norm is not None:
                consumers.append(HttpConsumer(call.method, norm, caller_id, rel, call.line, "确定", call.callee))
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
    py_http_facts: Mapping[str, HttpFacts],
    py_nodes: dict[str, NodeRecord],
    py_edges: tuple[EdgeRecord, ...],
    ts_facts_by_path: dict[str, TSFileFacts],
    ts_nodes: dict[str, NodeRecord],
    all_parsed_docs: dict[str, ParsedDocstring],
) -> ResolvedHttpGraph:
    """Build cross-language `http:<METHOD> <path>` nodes, `provide`/`consume` edges, and blind spots."""
    # 1. Gather providers: OpenAPI preferred when present, plus Python FastAPI/Starlette routes
    openapi_providers = _extract_openapi_providers(repo_root, config, py_nodes)
    py_providers = _python_route_providers(py_http_facts, py_nodes, py_edges)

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

    py_consumers, py_unres = _python_http_consumers(py_http_facts, py_nodes)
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
