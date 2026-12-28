"""Cross-language HTTP interface extraction and provider/consumer matching (Section 8.2)."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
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


def extract_http_facts_from_file(abs_path: Path, http_clients: frozenset[str]) -> HttpFacts | None:
    """Lightweight read-only AST extraction of Python HTTP routes/clients for external-tool files."""
    if not abs_path.is_file():
        return None
    try:
        raw = abs_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # Fast pre-filter: skip files without route decorators, APIRouter, Starlette Route, or configured clients
    client_leaves = {_leaf(c) for c in http_clients}
    has_marker = (
        "APIRouter" in raw
        or "include_router" in raw
        or "Route(" in raw
        or "@" in raw
        or any(leaf in raw for leaf in client_leaves)
    )
    if not has_marker:
        return None
    try:
        tree = ast.parse(raw, filename=str(abs_path))
    except SyntaxError:
        return None
    return extract_http_facts(tree, http_clients)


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

    def visit(self, nodes: Iterable[ast.AST], scope: str | None) -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qualname = f"{scope}.{node.name}" if scope else node.name
                if not isinstance(node, ast.ClassDef):
                    self._visit_decorators(node, qualname)
                self.visit(node.body, qualname)
                continue
            callee = _dotted_ast(node.func) if isinstance(node, ast.Call) else None
            if callee:
                leaf = _leaf(callee)
                if leaf == "Route":
                    self._visit_route_call(node, scope)
                if leaf in self.client_leaves:
                    self._visit_client_call(node, callee, scope)
            self.visit(ast.iter_child_nodes(node), scope)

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


def _http_node_id(method: str, norm_path: str) -> str:
    return f"http:{method} {norm_path}"


def _merge_providers(
    openapi_providers: list[HttpProvider], py_providers: list[HttpProvider]
) -> dict[str, list[HttpProvider]]:
    """Providers per HTTP node id. OpenAPI wins; Python routes then only supply a missing handler."""
    providers_by_id: dict[str, list[HttpProvider]] = {}
    for p in openapi_providers:
        providers_by_id.setdefault(_http_node_id(p.method, p.norm_path), []).append(p)
    openapi_ids = set(providers_by_id)
    for p in py_providers:
        http_id = _http_node_id(p.method, p.norm_path)
        if http_id not in openapi_ids:
            providers_by_id.setdefault(http_id, []).append(p)
            continue
        documented = providers_by_id[http_id][0]
        if not documented.handler_id and p.handler_id:
            providers_by_id[http_id] = [
                replace(
                    documented,
                    is_catchall=documented.is_catchall or p.is_catchall,
                    handler_id=p.handler_id,
                    file_path=p.file_path,
                    line=p.line,
                    source="openapi",
                )
            ]
    return providers_by_id


def _ts_http_consumers(
    config: CodeKeelConfig, ts_facts_by_path: Mapping[str, TSFileFacts], ts_nodes: Mapping[str, NodeRecord]
) -> tuple[list[HttpConsumer], list[UnresolvedRecord]]:
    """`fetch(...)` and configured `http_clients` calls; a URL that is not static is a blind spot."""
    configured_leaves = {c.rsplit(".", 1)[-1] for c in config.http_clients}
    consumers: list[HttpConsumer] = []
    unresolved: list[UnresolvedRecord] = []
    for rel_path, tsf in ts_facts_by_path.items():
        for hc in tsf.http_calls:
            if not hc.is_builtin_fetch and hc.callee.rsplit(".", 1)[-1] not in configured_leaves:
                continue
            caller_id = _scope_node(rel_path, hc.scope_qualname, ts_nodes)
            norm = None
            if not hc.is_dynamic and hc.url_template is not None:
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
                    via="" if hc.is_builtin_fetch else hc.callee,
                )
            )
    return consumers, unresolved


def _declared_http_consumers(
    parsed_docs: Mapping[str, ParsedDocstring], known_nodes: set[str]
) -> list[HttpConsumer]:
    """`Effects: http <METHOD> <path>` / `@effects http <METHOD> <path>` written by the author."""
    consumers: list[HttpConsumer] = []
    for node_id, parsed in parsed_docs.items():
        if node_id not in known_nodes:
            continue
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
                    file_path=node_id.split("::", 1)[0],
                    line=eff.line,
                    confidence="声明",
                    via="Effects",
                )
            )
    return consumers


class _HttpGraphBuilder:
    """Accumulates `http:<METHOD> <path>` nodes with their `provide` and `consume` edges."""

    def __init__(self, providers_by_id: dict[str, list[HttpProvider]], py_nodes: Mapping[str, NodeRecord]) -> None:
        self.providers_by_id = providers_by_id
        self.py_nodes = py_nodes
        self.nodes: list[NodeRecord] = []
        self.edges: list[EdgeRecord] = []
        self.notes: list[NoteRecord] = []
        self.http_ids: set[str] = set()
        self.seen_consume: set[tuple[str, str, int]] = set()
        self.has_external_hierarchy = False

    def add_provider(self, http_id: str) -> None:
        providers = self.providers_by_id[http_id]
        primary = providers[0]
        in_repo = primary.file_path in self.py_nodes
        if not in_repo:
            self._ensure_external_hierarchy()
        file_id = primary.file_path if in_repo else "http:external"
        self._add_http_node(
            http_id,
            file_id,
            primary.line,
            primary.summary,
            "docstring" if primary.summary else "none",
        )
        seen_provide: set[tuple[str, int]] = set()
        for p in providers:
            if p.handler_id not in self.py_nodes or (p.handler_id, p.line) in seen_provide:
                continue
            seen_provide.add((p.handler_id, p.line))
            self.edges.append(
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

    def add_consumer(self, c: HttpConsumer) -> None:
        """Link to the exact path if known, else the one best parameterized provider, else external."""
        target_id = _http_node_id(c.method, c.norm_path)
        confidence = c.confidence
        via = c.via
        if target_id not in self.http_ids:
            matches = self._best_parameterized_providers(c)
            if len(matches) == 1:
                target_id = matches[0]
                confidence = "推断" if confidence == "确定" else confidence
                via = f"{via} (param_match)" if via else "param_match"
            else:
                self._add_unmatched_node(target_id, c, matches)

        key = (c.caller_id, target_id, c.line)
        if key in self.seen_consume:
            return
        self.seen_consume.add(key)
        self.edges.append(
            EdgeRecord(
                src=c.caller_id,
                dst=target_id,
                kind="consume",
                confidence=confidence,
                path=c.file_path,
                line=c.line,
                via=via,
            )
        )

    def _best_parameterized_providers(self, c: HttpConsumer) -> list[str]:
        """Matching providers with the most literal segments (catch-alls last); several if tied."""
        scored: list[tuple[int, str]] = []
        for http_id, providers in self.providers_by_id.items():
            p = providers[0]
            if p.method == c.method and _path_matches_provider(c.norm_path, p.norm_path, p.is_catchall):
                literals = sum(1 for seg in p.norm_path.split("/") if seg and seg != "{}")
                scored.append((literals + (0 if p.is_catchall else 100), http_id))
        top_score = max((score for score, _ in scored), default=0)
        return sorted(http_id for score, http_id in scored if score == top_score)

    def _add_unmatched_node(self, http_id: str, c: HttpConsumer, tied: list[str]) -> None:
        self._ensure_external_hierarchy()
        if tied:
            names = "、".join(t.removeprefix("http:") for t in tied)
            why = f"同时匹配多条仓内路由，无法判定是哪一条：{names}"
        else:
            why = "未匹配到仓内提供方（可能指向外部服务）"
        self._add_http_node(http_id, "http:external", 0, f"HTTP 请求{why}", "none")
        self.notes.append(
            NoteRecord(
                node_id=http_id,
                tag="http_unmatched",
                text=f"HTTP 请求 {c.method} {c.norm_path} {why}",
                line=c.line,
            )
        )

    def _add_http_node(self, http_id: str, file_id: str, line: int, summary: str, summary_source: str) -> None:
        label = http_id.removeprefix("http:")
        self.nodes.append(
            NodeRecord(
                id=http_id,
                parent=file_id,
                level=3,
                kind="http",
                lang="http",
                path=file_id,
                line_start=line,
                line_end=line,
                name=label,
                signature=label,
                is_public=1,
                is_planned=0,
                summary=summary,
                summary_source=summary_source,
            )
        )
        self.http_ids.add(http_id)

    def _ensure_external_hierarchy(self) -> None:
        """Interfaces without a repo file still need an L0..L2 parent chain."""
        if self.has_external_hierarchy:
            return
        self.has_external_hierarchy = True
        self.nodes.extend(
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
    providers_by_id = _merge_providers(
        _extract_openapi_providers(repo_root, config, py_nodes),
        _python_route_providers(py_http_facts, py_nodes, py_edges),
    )
    ts_consumers, ts_unresolved = _ts_http_consumers(config, ts_facts_by_path, ts_nodes)
    py_consumers, py_unresolved = _python_http_consumers(py_http_facts, py_nodes)
    declared_consumers = _declared_http_consumers(all_parsed_docs, set(py_nodes) | set(ts_nodes))

    graph = _HttpGraphBuilder(providers_by_id, py_nodes)
    for http_id in sorted(providers_by_id):
        graph.add_provider(http_id)
    # Calls seen in code come first: a declared effect on the same line must not replace their edge.
    for consumer in (*ts_consumers, *py_consumers, *declared_consumers):
        graph.add_consumer(consumer)

    return ResolvedHttpGraph(
        nodes=tuple(graph.nodes),
        edges=tuple(graph.edges),
        unresolved=(*ts_unresolved, *py_unresolved),
        notes=tuple(graph.notes),
    )
