"""Pure tree-sitter TypeScript / TSX AST extractor (no Node.js required, Section 8.2)."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

try:
    import tree_sitter as _ts
    import tree_sitter_typescript as _ts_lang

    HAS_TREE_SITTER = True
except ImportError:  # pragma: no cover - optional dependency [ts]
    _ts = None  # type: ignore[assignment]
    _ts_lang = None  # type: ignore[assignment]
    HAS_TREE_SITTER = False

TS_FACTS_VERSION = "3"

# TS 5.x grammar constructs not yet supported by tree-sitter-typescript 0.23.x:
# 1) Inline `import("...").Type` in generic/indexed/array type positions
# 2) `export type * [as ns] from "..."`
_TS_INLINE_IMPORT_TYPE_RE = re.compile(
    r"""(?<!typeof\s)\bimport\(\s*(["'])([^"']+)\1\s*\)\s*\.\s*([A-Za-z_$][A-Za-z0-9_$]*)"""
)
_TS_EXPORT_TYPE_STAR_RE = re.compile(r"""(\bexport\s+)(type)(\s+\*)""")

_UPPER_CONST_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,}$")
_HTTP_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
_BUILTIN_FETCH_CALLEES: frozenset[str] = frozenset({"fetch", "window.fetch", "globalThis.fetch"})
_METHOD_NAME_HINTS: dict[str, str] = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
    "del": "DELETE",
    "head": "HEAD",
}
_TS_BUILTIN_TYPES: frozenset[str] = frozenset(
    {
        "string",
        "number",
        "boolean",
        "void",
        "any",
        "unknown",
        "never",
        "null",
        "undefined",
        "object",
        "symbol",
        "bigint",
        "Promise",
        "Array",
        "ReadonlyArray",
        "Record",
        "Partial",
        "Required",
        "Readonly",
        "Pick",
        "Omit",
        "Exclude",
        "Extract",
        "NonNullable",
        "ReturnType",
        "Parameters",
        "Map",
        "Set",
        "WeakMap",
        "WeakSet",
        "Date",
        "RegExp",
        "Error",
        "Response",
        "Request",
        "Headers",
        "URL",
        "URLSearchParams",
        "AbortSignal",
        "HTMLElement",
        "Event",
        "Uint8Array",
        "Float32Array",
        "Float64Array",
        "ArrayBuffer",
        "Blob",
        "File",
        "FormData",
    }
)
_UNWRAPPABLE_TS_WRAPPERS: frozenset[str] = frozenset(
    {"Promise", "Readonly", "Partial", "Required", "NonNullable"}
)

_PARSERS: dict[bool, Any] = {}


def _get_parser(is_tsx: bool) -> Any:
    if not HAS_TREE_SITTER:
        raise RuntimeError(
            "tree-sitter and tree-sitter-typescript are not installed; install with `pip install 'codekeel[ts]'`"
        )
    if is_tsx not in _PARSERS:
        lang_ptr = _ts_lang.language_tsx() if is_tsx else _ts_lang.language_typescript()
        _PARSERS[is_tsx] = _ts.Parser(_ts.Language(lang_ptr))
    return _PARSERS[is_tsx]


@dataclass(frozen=True)
class TSParamFact:
    name: str
    annotation: str | None
    primary_type: str | None
    line: int


@dataclass(frozen=True)
class TSSymbolFact:
    qualname: str
    parent_qualname: str | None
    name: str
    kind: str  # function | class | method | type | port | const
    line_start: int
    line_end: int
    signature: str
    is_public: int
    is_default_export: bool = False
    is_abstract: bool = False
    extends: tuple[str, ...] = ()
    implements: tuple[str, ...] = ()
    params: tuple[TSParamFact, ...] = ()
    return_type: str | None = None
    field_types: dict[str, str] = field(default_factory=dict)
    var_types: dict[str, str] = field(default_factory=dict)
    local_names: tuple[str, ...] = ()
    doc_raw: str | None = None
    doc_line: int = 0
    detected_effects: tuple[str, ...] = ()


@dataclass(frozen=True)
class TSImportFact:
    module: str
    name: str  # imported name, "default", or "*"
    local_name: str
    is_type_only: bool
    is_namespace: bool
    line: int


@dataclass(frozen=True)
class TSReexportFact:
    module: str
    name: str  # source export name or "*"
    as_name: str  # re-exported name, "*", or namespace alias
    is_type_only: bool
    is_star: bool
    is_namespace: bool
    line: int


@dataclass(frozen=True)
class TSExportLocalFact:
    local_name: str
    export_name: str
    is_type_only: bool
    is_default: bool
    line: int


@dataclass(frozen=True)
class TSCallFact:
    scope_qualname: str | None
    kind: str  # name | member | this_method | new | dynamic
    callee: str
    receiver: str | None
    method: str | None
    line: int


@dataclass(frozen=True)
class TSTypeRefFact:
    scope_qualname: str
    name: str
    line: int


@dataclass(frozen=True)
class TSHttpCallFact:
    scope_qualname: str | None
    callee: str
    url_template: str | None
    method: str
    is_dynamic: bool
    is_builtin_fetch: bool
    line: int


@dataclass(frozen=True)
class TSFileFacts:
    path: str
    sha: str
    lang: str = "typescript"
    parse_error: str | None = None
    line_count: int = 0
    module_doc: str | None = None
    module_doc_line: int = 0
    symbols: tuple[TSSymbolFact, ...] = ()
    imports: tuple[TSImportFact, ...] = ()
    reexports: tuple[TSReexportFact, ...] = ()
    local_exports: tuple[TSExportLocalFact, ...] = ()
    calls: tuple[TSCallFact, ...] = ()
    type_refs: tuple[TSTypeRefFact, ...] = ()
    http_calls: tuple[TSHttpCallFact, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TSFileFacts:
        symbols = tuple(
            TSSymbolFact(
                qualname=s["qualname"],
                parent_qualname=s["parent_qualname"],
                name=s["name"],
                kind=s["kind"],
                line_start=int(s["line_start"]),
                line_end=int(s["line_end"]),
                signature=s["signature"],
                is_public=int(s["is_public"]),
                is_default_export=bool(s.get("is_default_export", False)),
                is_abstract=bool(s.get("is_abstract", False)),
                extends=tuple(s.get("extends", ())),
                implements=tuple(s.get("implements", ())),
                params=tuple(TSParamFact(**p) for p in s.get("params", ())),
                return_type=s.get("return_type"),
                field_types=dict(s.get("field_types", {})),
                var_types=dict(s.get("var_types", {})),
                local_names=tuple(s.get("local_names", ())),
                doc_raw=s.get("doc_raw"),
                doc_line=int(s.get("doc_line", 0)),
                detected_effects=tuple(s.get("detected_effects", ())),
            )
            for s in data.get("symbols", ())
        )
        return cls(
            path=data["path"],
            sha=data["sha"],
            lang="typescript",
            parse_error=data.get("parse_error"),
            line_count=int(data.get("line_count", 0)),
            module_doc=data.get("module_doc"),
            module_doc_line=int(data.get("module_doc_line", 0)),
            symbols=symbols,
            imports=tuple(TSImportFact(**i) for i in data.get("imports", ())),
            reexports=tuple(TSReexportFact(**r) for r in data.get("reexports", ())),
            local_exports=tuple(TSExportLocalFact(**e) for e in data.get("local_exports", ())),
            calls=tuple(TSCallFact(**c) for c in data.get("calls", ())),
            type_refs=tuple(TSTypeRefFact(**t) for t in data.get("type_refs", ())),
            http_calls=tuple(TSHttpCallFact(**h) for h in data.get("http_calls", ())),
        )


def _node_text(src: bytes, node: Any) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _strip_quotes(text: str) -> str:
    t = text.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"', "`"):
        return t[1:-1]
    return t


def _first_error(root: Any, src: bytes) -> str | None:
    if not root.has_error:
        return None
    stack = [root]
    while stack:
        cur = stack.pop()
        if cur.type == "ERROR" or cur.is_missing:
            line = cur.start_point[0] + 1
            snippet = _node_text(src, cur).strip().replace("\n", " ")[:60]
            return f"SyntaxError at line {line}: {snippet or cur.type}"
        for ch in reversed(cur.children):
            if ch.has_error or ch.type == "ERROR" or ch.is_missing:
                stack.append(ch)
    return "SyntaxError: tree-sitter parse error"


def _extract_type_identifiers(type_node: Any, src: bytes) -> list[str]:
    """Collect referenced type names inside a TypeScript type annotation node."""
    names: list[str] = []
    if type_node is None:
        return names
    stack = [type_node]
    while stack:
        cur = stack.pop()
        if cur.type == "type_identifier":
            name = _node_text(src, cur)
            if name and name not in _TS_BUILTIN_TYPES:
                names.append(name)
            continue
        if cur.type == "nested_type_identifier":
            txt = _node_text(src, cur)
            if txt:
                names.append(txt)
            continue
        stack.extend(reversed(cur.children))
    return names


def _extract_primary_type(type_node: Any, src: bytes) -> str | None:
    """Extract a single concrete non-builtin repo type for receiver inference (unwrapping null/undefined)."""
    if type_node is None:
        return None
    cur = type_node
    if cur.type == "type_annotation":
        named = [c for c in cur.children if c.is_named]
        if not named:
            return None
        cur = named[0]
    if cur.type == "parenthesized_type":
        named = [c for c in cur.children if c.is_named]
        if len(named) == 1:
            return _extract_primary_type(named[0], src)
        return None
    if cur.type == "union_type":
        members = [
            c
            for c in cur.children
            if c.is_named and _node_text(src, c).strip() not in ("null", "undefined")
        ]
        if len(members) == 1:
            return _extract_primary_type(members[0], src)
        return None
    if cur.type == "generic_type":
        name_node = cur.child_by_field_name("name")
        if name_node is None:
            return None
        base = _node_text(src, name_node)
        if base in _UNWRAPPABLE_TS_WRAPPERS:
            targs = cur.child_by_field_name("type_arguments")
            if targs is not None:
                args = [c for c in targs.children if c.is_named]
                if len(args) == 1:
                    return _extract_primary_type(args[0], src)
            return None
        return None if base in _TS_BUILTIN_TYPES else base
    if cur.type in ("type_identifier", "nested_type_identifier"):
        name = _node_text(src, cur)
        return None if name in _TS_BUILTIN_TYPES else name
    return None


def _dotted_expr(node: Any, src: bytes) -> str | None:
    if node is None:
        return None
    if node.type in ("identifier", "this", "super", "property_identifier", "type_identifier"):
        return _node_text(src, node)
    if node.type == "member_expression":
        obj = _dotted_expr(node.child_by_field_name("object"), src)
        prop = node.child_by_field_name("property")
        if obj and prop is not None:
            return f"{obj}.{_node_text(src, prop)}"
    return None


def _extract_url_from_expr(node: Any, src: bytes) -> tuple[str | None, bool]:
    """Return `(url_template_or_None, is_dynamic)` for a JS/TS URL expression."""
    if node is None:
        return None, True
    if node.type == "string":
        return _strip_quotes(_node_text(src, node)), False
    if node.type == "template_string":
        parts: list[str] = []
        has_static_prefix = False
        for ch in node.children:
            if ch.type == "string_fragment":
                frag = _node_text(src, ch)
                parts.append(frag)
                if frag:
                    has_static_prefix = True
            elif ch.type == "template_substitution":
                parts.append("{}")
            elif ch.type == "escape_sequence":
                parts.append(_node_text(src, ch))
        if not has_static_prefix:
            return None, True
        return "".join(parts), False
    if node.type == "binary_expression":
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        op_txt = ""
        for ch in node.children:
            if not ch.is_named:
                op_txt = _node_text(src, ch).strip()
                break
        if op_txt == "+":
            l_url, l_dyn = _extract_url_from_expr(left, src)
            r_url, r_dyn = _extract_url_from_expr(right, src)
            if l_url is not None and not l_dyn:
                if r_url is not None and not r_dyn:
                    return l_url + r_url, False
                return l_url + "{}", False
    return None, True


def _extract_http_method_from_options(args: list[Any], callee: str, src: bytes) -> str:
    """Infer HTTP method from fetch/client options `{ method: 'POST' }` or wrapper method name."""
    for arg in args[1:]:
        if arg.type == "object":
            for prop in arg.children:
                if prop.type == "pair":
                    key = prop.child_by_field_name("key")
                    val = prop.child_by_field_name("value")
                    if key is not None and _strip_quotes(_node_text(src, key)) == "method" and val is not None and val.type == "string":
                        m = _strip_quotes(_node_text(src, val)).upper()
                        if m in _HTTP_METHODS:
                            return m
    leaf = callee.rsplit(".", 1)[-1].lower()
    if leaf in _METHOD_NAME_HINTS:
        return _METHOD_NAME_HINTS[leaf]
    for prefix, method in (
        ("post", "POST"),
        ("put", "PUT"),
        ("patch", "PATCH"),
        ("delete", "DELETE"),
        ("del", "DELETE"),
    ):
        if leaf.startswith(prefix) and (len(leaf) == len(prefix) or leaf[len(prefix)] in ("_",) or callee.rsplit(".", 1)[-1][len(prefix)].isupper()):
            return method
    return "GET"


def _extract_params(params_node: Any, src: bytes) -> tuple[list[TSParamFact], list[TSTypeRefFact]]:
    params: list[TSParamFact] = []
    type_refs: list[TSTypeRefFact] = []
    if params_node is None:
        return params, type_refs
    for ch in params_node.children:
        if ch.type not in ("required_parameter", "optional_parameter", "rest_parameter"):
            continue
        pat = ch.child_by_field_name("pattern")
        if pat is None:
            for sub in ch.children:
                if sub.type in ("identifier", "rest_pattern", "object_pattern", "array_pattern"):
                    pat = sub
                    break
        pname = _node_text(src, pat).lstrip(".") if pat is not None else ""
        if pat is not None and pat.type == "rest_pattern":
            for sub in pat.children:
                if sub.type == "identifier":
                    pname = _node_text(src, sub)
                    break
        t_node = ch.child_by_field_name("type")
        ann_str = _node_text(src, t_node).lstrip(":").strip() if t_node is not None else None
        primary = _extract_primary_type(t_node, src)
        line = ch.start_point[0] + 1
        if pname and re.match(r"^[A-Za-z_$][A-Za-z0-9_$]*$", pname):
            params.append(TSParamFact(name=pname, annotation=ann_str, primary_type=primary, line=line))
        if t_node is not None:
            for tname in _extract_type_identifiers(t_node, src):
                type_refs.append(TSTypeRefFact(scope_qualname="", name=tname, line=line))
    return params, type_refs


class _TSModuleExtractor:
    def __init__(self, src: bytes, rel_path: str) -> None:
        self.src = src
        self.rel_path = rel_path
        self.symbols: list[TSSymbolFact] = []
        self.imports: list[TSImportFact] = []
        self.reexports: list[TSReexportFact] = []
        self.local_exports: list[TSExportLocalFact] = []
        self.calls: list[TSCallFact] = []
        self.type_refs: list[TSTypeRefFact] = []
        self.http_calls: list[TSHttpCallFact] = []
        self.module_doc: str | None = None
        self.module_doc_line: int = 0

    def extract(self, root: Any) -> None:
        pending_doc: tuple[str, int, int] | None = None  # (raw, start_line, end_line)
        seen_non_comment = False

        for ch in root.children:
            if ch.type == "comment":
                raw = _node_text(self.src, ch)
                if raw.startswith("/**"):
                    sline = ch.start_point[0] + 1
                    eline = ch.end_point[0] + 1
                    if not seen_non_comment and self.module_doc is None and pending_doc is not None:
                        # Earlier TSDoc followed by another TSDoc -> earlier was module doc
                        self.module_doc = pending_doc[0]
                        self.module_doc_line = pending_doc[1]
                    pending_doc = (raw, sline, eline)
                continue

            node_start = ch.start_point[0] + 1
            attached_doc: tuple[str, int] | None = None
            if pending_doc is not None:
                if node_start - pending_doc[2] <= 2 and ch.type not in ("import_statement",):
                    attached_doc = (pending_doc[0], pending_doc[1])
                elif not seen_non_comment and self.module_doc is None:
                    self.module_doc = pending_doc[0]
                    self.module_doc_line = pending_doc[1]
                pending_doc = None
            seen_non_comment = True

            if ch.type == "import_statement":
                self._visit_import(ch)
            elif ch.type == "export_statement":
                self._visit_export(ch, doc=attached_doc)
            else:
                self._visit_top_decl(ch, is_exported=False, is_default=False, doc=attached_doc)

    def _visit_import(self, node: Any) -> None:
        line = node.start_point[0] + 1
        src_node = node.child_by_field_name("source")
        if src_node is None:
            return
        module = _strip_quotes(_node_text(self.src, src_node))
        stmt_type_only = any(not c.is_named and _node_text(self.src, c) == "type" for c in node.children)
        clause = None
        for ch in node.children:
            if ch.type == "import_clause":
                clause = ch
                break
        if clause is None:
            # Side-effect import `import './polyfill'`
            self.imports.append(
                TSImportFact(
                    module=module,
                    name="",
                    local_name="",
                    is_type_only=stmt_type_only,
                    is_namespace=False,
                    line=line,
                )
            )
            return

        for ch in clause.children:
            if ch.type == "identifier":
                local = _node_text(self.src, ch)
                self.imports.append(
                    TSImportFact(
                        module=module,
                        name="default",
                        local_name=local,
                        is_type_only=stmt_type_only,
                        is_namespace=False,
                        line=line,
                    )
                )
            elif ch.type == "namespace_import":
                ident = next((s for s in ch.children if s.type == "identifier"), None)
                if ident is not None:
                    local = _node_text(self.src, ident)
                    self.imports.append(
                        TSImportFact(
                            module=module,
                            name="*",
                            local_name=local,
                            is_type_only=stmt_type_only,
                            is_namespace=True,
                            line=line,
                        )
                    )
            elif ch.type == "named_imports":
                for spec in ch.children:
                    if spec.type != "import_specifier":
                        continue
                    spec_type_only = stmt_type_only or any(
                        not s.is_named and _node_text(self.src, s) == "type" for s in spec.children
                    )
                    orig_node = spec.child_by_field_name("name")
                    alias_node = spec.child_by_field_name("alias")
                    if orig_node is None:
                        continue
                    orig = _node_text(self.src, orig_node)
                    local = _node_text(self.src, alias_node) if alias_node is not None else orig
                    self.imports.append(
                        TSImportFact(
                            module=module,
                            name=orig,
                            local_name=local,
                            is_type_only=spec_type_only,
                            is_namespace=False,
                            line=spec.start_point[0] + 1,
                        )
                    )

    def _visit_export(self, node: Any, *, doc: tuple[str, int] | None) -> None:
        line = node.start_point[0] + 1
        src_node = node.child_by_field_name("source")
        stmt_type_only = any(not c.is_named and _node_text(self.src, c) == "type" for c in node.children)
        is_default = any(not c.is_named and _node_text(self.src, c) == "default" for c in node.children)

        # Case 1: Re-export from another module (`export ... from './mod'`)
        if src_node is not None:
            module = _strip_quotes(_node_text(self.src, src_node))
            ns_export = next((c for c in node.children if c.type == "namespace_export"), None)
            if ns_export is not None:
                ident = next((s for s in ns_export.children if s.type == "identifier"), None)
                if ident is not None:
                    self.reexports.append(
                        TSReexportFact(
                            module=module,
                            name="*",
                            as_name=_node_text(self.src, ident),
                            is_type_only=stmt_type_only,
                            is_star=False,
                            is_namespace=True,
                            line=line,
                        )
                    )
                return
            if any(not c.is_named and _node_text(self.src, c) == "*" for c in node.children):
                self.reexports.append(
                    TSReexportFact(
                        module=module,
                        name="*",
                        as_name="*",
                        is_type_only=stmt_type_only,
                        is_star=True,
                        is_namespace=False,
                        line=line,
                    )
                )
                return
            clause = next((c for c in node.children if c.type == "export_clause"), None)
            if clause is not None:
                for spec in clause.children:
                    if spec.type != "export_specifier":
                        continue
                    spec_type_only = stmt_type_only or any(
                        not s.is_named and _node_text(self.src, s) == "type" for s in spec.children
                    )
                    orig_node = spec.child_by_field_name("name")
                    alias_node = spec.child_by_field_name("alias")
                    if orig_node is None:
                        continue
                    orig = _node_text(self.src, orig_node)
                    as_name = _node_text(self.src, alias_node) if alias_node is not None else orig
                    self.reexports.append(
                        TSReexportFact(
                            module=module,
                            name=orig,
                            as_name=as_name,
                            is_type_only=spec_type_only,
                            is_star=False,
                            is_namespace=False,
                            line=spec.start_point[0] + 1,
                        )
                    )
            return

        # Case 2: Local `export { a, b as c }`
        clause = next((c for c in node.children if c.type == "export_clause"), None)
        if clause is not None:
            for spec in clause.children:
                if spec.type != "export_specifier":
                    continue
                spec_type_only = stmt_type_only or any(
                    not s.is_named and _node_text(self.src, s) == "type" for s in spec.children
                )
                orig_node = spec.child_by_field_name("name")
                alias_node = spec.child_by_field_name("alias")
                if orig_node is None:
                    continue
                orig = _node_text(self.src, orig_node)
                exp_name = _node_text(self.src, alias_node) if alias_node is not None else orig
                self.local_exports.append(
                    TSExportLocalFact(
                        local_name=orig,
                        export_name=exp_name,
                        is_type_only=spec_type_only,
                        is_default=exp_name == "default",
                        line=spec.start_point[0] + 1,
                    )
                )
            return

        # Case 3: `export default <ident>` or `export <declaration>`
        decl = node.child_by_field_name("declaration")
        if decl is not None:
            self._visit_top_decl(decl, is_exported=True, is_default=is_default, doc=doc)
            return

        value = node.child_by_field_name("value")
        if is_default and value is not None:
            if value.type == "identifier":
                self.local_exports.append(
                    TSExportLocalFact(
                        local_name=_node_text(self.src, value),
                        export_name="default",
                        is_type_only=False,
                        is_default=True,
                        line=line,
                    )
                )
            else:
                self._walk_body_exprs(value, scope_qualname=None, var_types={}, local_names=set(), detected_effects=set())

    def _visit_top_decl(
        self,
        node: Any,
        *,
        is_exported: bool,
        is_default: bool,
        doc: tuple[str, int] | None,
    ) -> None:
        ntype = node.type
        if ntype in ("function_declaration", "generator_function_declaration", "function_signature"):
            self._extract_function(node, is_exported=is_exported, is_default=is_default, doc=doc)
        elif ntype in ("class_declaration", "abstract_class_declaration"):
            self._extract_class(node, is_exported=is_exported, is_default=is_default, doc=doc)
        elif ntype == "interface_declaration":
            self._extract_interface(node, is_exported=is_exported, doc=doc)
        elif ntype == "type_alias_declaration":
            self._extract_type_alias(node, is_exported=is_exported, doc=doc)
        elif ntype == "enum_declaration":
            self._extract_enum(node, is_exported=is_exported, doc=doc)
        elif ntype in ("lexical_declaration", "variable_declaration"):
            self._extract_var_decl(node, is_exported=is_exported, is_default=is_default, doc=doc)
        elif ntype == "ambient_declaration":
            for ch in node.children:
                if ch.is_named:
                    self._visit_top_decl(ch, is_exported=is_exported, is_default=is_default, doc=doc)
        else:
            # Top-level executable statement (e.g. register call, fetch, etc.)
            self._walk_body_exprs(node, scope_qualname=None, var_types={}, local_names=set(), detected_effects=set())

    def _extract_function(
        self,
        node: Any,
        *,
        is_exported: bool,
        is_default: bool,
        doc: tuple[str, int] | None,
    ) -> None:
        name_node = node.child_by_field_name("name")
        name = _node_text(self.src, name_node) if name_node is not None else ("default" if is_default else "")
        if not name:
            return
        params_node = node.child_by_field_name("parameters")
        ret_node = node.child_by_field_name("return_type")
        body_node = node.child_by_field_name("body")
        params, param_trefs = _extract_params(params_node, self.src)
        for tr in param_trefs:
            self.type_refs.append(TSTypeRefFact(scope_qualname=name, name=tr.name, line=tr.line))
        ret_str = _node_text(self.src, ret_node).lstrip(":").strip() if ret_node is not None else None
        if ret_node is not None:
            for tname in _extract_type_identifiers(ret_node, self.src):
                self.type_refs.append(TSTypeRefFact(scope_qualname=name, name=tname, line=node.start_point[0] + 1))

        is_async = any(not c.is_named and _node_text(self.src, c) == "async" for c in node.children)
        p_txt = _node_text(self.src, params_node) if params_node is not None else "()"
        sig = f"{'async ' if is_async else ''}function {name}{p_txt}{f': {ret_str}' if ret_str else ''}"
        if len(sig) > 160:
            sig = sig[:157] + "..."

        var_types: dict[str, str] = {p.name: p.primary_type for p in params if p.primary_type}
        local_names: set[str] = {p.name for p in params}
        detected_effects: set[str] = set()
        if body_node is not None:
            self._walk_body_exprs(
                body_node,
                scope_qualname=name,
                var_types=var_types,
                local_names=local_names,
                detected_effects=detected_effects,
            )

        self.symbols.append(
            TSSymbolFact(
                qualname=name,
                parent_qualname=None,
                name=name,
                kind="function",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                signature=" ".join(sig.split()),
                is_public=1 if is_exported else 0,
                is_default_export=is_default,
                params=tuple(params),
                return_type=_extract_primary_type(ret_node, self.src),
                var_types=var_types,
                local_names=tuple(sorted(local_names)),
                doc_raw=doc[0] if doc else None,
                doc_line=doc[1] if doc else 0,
                detected_effects=tuple(sorted(detected_effects)),
            )
        )

    def _extract_class(
        self,
        node: Any,
        *,
        is_exported: bool,
        is_default: bool,
        doc: tuple[str, int] | None,
    ) -> None:
        name_node = node.child_by_field_name("name")
        name = _node_text(self.src, name_node) if name_node is not None else ("default" if is_default else "")
        if not name:
            return
        is_abstract = node.type == "abstract_class_declaration"
        extends_list: list[str] = []
        implements_list: list[str] = []

        heritage = next((c for c in node.children if c.type == "class_heritage"), None)
        if heritage is not None:
            for ch in heritage.children:
                if ch.type == "extends_clause":
                    for sub in ch.children:
                        if sub.is_named:
                            t = _extract_primary_type(sub, self.src) or _dotted_expr(sub, self.src)
                            if t:
                                extends_list.append(t)
                elif ch.type == "implements_clause":
                    for sub in ch.children:
                        if sub.is_named:
                            t = _extract_primary_type(sub, self.src) or _dotted_expr(sub, self.src)
                            if t:
                                implements_list.append(t)

        body = node.child_by_field_name("body")
        field_types: dict[str, str] = {}
        if body is not None:
            for member in body.children:
                if member.type == "public_field_definition":
                    fname_node = member.child_by_field_name("name")
                    ftype_node = member.child_by_field_name("type")
                    if fname_node is not None and ftype_node is not None:
                        fname = _node_text(self.src, fname_node)
                        pt = _extract_primary_type(ftype_node, self.src)
                        if pt:
                            field_types[fname] = pt
                        for tname in _extract_type_identifiers(ftype_node, self.src):
                            self.type_refs.append(
                                TSTypeRefFact(scope_qualname=name, name=tname, line=member.start_point[0] + 1)
                            )

        her_parts: list[str] = []
        if extends_list:
            her_parts.append("extends " + ", ".join(extends_list))
        if implements_list:
            her_parts.append("implements " + ", ".join(implements_list))
        her_str = (" " + " ".join(her_parts)) if her_parts else ""
        sig = f"{'abstract ' if is_abstract else ''}class {name}{her_str}"

        cls_kind = "port" if is_abstract else "class"
        self.symbols.append(
            TSSymbolFact(
                qualname=name,
                parent_qualname=None,
                name=name,
                kind=cls_kind,
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                signature=sig,
                is_public=1 if is_exported else 0,
                is_default_export=is_default,
                is_abstract=is_abstract,
                extends=tuple(extends_list),
                implements=tuple(implements_list),
                field_types=field_types,
                doc_raw=doc[0] if doc else None,
                doc_line=doc[1] if doc else 0,
            )
        )

        if body is None:
            return

        pending_mdoc: tuple[str, int, int] | None = None
        for member in body.children:
            if member.type == "comment":
                raw = _node_text(self.src, member)
                if raw.startswith("/**"):
                    pending_mdoc = (raw, member.start_point[0] + 1, member.end_point[0] + 1)
                continue

            m_doc: tuple[str, int] | None = None
            if pending_mdoc is not None and (member.start_point[0] + 1) - pending_mdoc[2] <= 2:
                m_doc = (pending_mdoc[0], pending_mdoc[1])
            pending_mdoc = None

            if member.type not in ("method_definition", "abstract_method_signature"):
                continue
            mname_node = member.child_by_field_name("name")
            if mname_node is None:
                continue
            mname = _node_text(self.src, mname_node)
            qual = f"{name}.{mname}"
            acc = next((c for c in member.children if c.type == "accessibility_modifier"), None)
            is_priv = (acc is not None and _node_text(self.src, acc) == "private") or mname.startswith("_")
            m_public = 1 if (is_exported and not is_priv) else 0

            params_node = member.child_by_field_name("parameters")
            ret_node = member.child_by_field_name("return_type")
            mbody = member.child_by_field_name("body")
            params, param_trefs = _extract_params(params_node, self.src)
            for tr in param_trefs:
                self.type_refs.append(TSTypeRefFact(scope_qualname=qual, name=tr.name, line=tr.line))
            ret_str = _node_text(self.src, ret_node).lstrip(":").strip() if ret_node is not None else None
            if ret_node is not None:
                for tname in _extract_type_identifiers(ret_node, self.src):
                    self.type_refs.append(TSTypeRefFact(scope_qualname=qual, name=tname, line=member.start_point[0] + 1))

            # Constructor parameter properties (`constructor(private readonly svc: RepoPort)`)
            if mname == "constructor" and params_node is not None:
                for p in params:
                    if p.primary_type and p.name not in field_types:
                        field_types[p.name] = p.primary_type

            p_txt = _node_text(self.src, params_node) if params_node is not None else "()"
            msig = f"{mname}{p_txt}{f': {ret_str}' if ret_str else ''}"
            if len(msig) > 160:
                msig = msig[:157] + "..."

            var_types: dict[str, str] = {p.name: p.primary_type for p in params if p.primary_type}
            local_names: set[str] = {p.name for p in params}
            detected_effects: set[str] = set()
            if mbody is not None:
                self._walk_body_exprs(
                    mbody,
                    scope_qualname=qual,
                    var_types=var_types,
                    local_names=local_names,
                    detected_effects=detected_effects,
                )

            self.symbols.append(
                TSSymbolFact(
                    qualname=qual,
                    parent_qualname=name,
                    name=mname,
                    kind="method",
                    line_start=member.start_point[0] + 1,
                    line_end=member.end_point[0] + 1,
                    signature=" ".join(msig.split()),
                    is_public=m_public,
                    params=tuple(params),
                    return_type=_extract_primary_type(ret_node, self.src),
                    var_types=var_types,
                    local_names=tuple(sorted(local_names)),
                    doc_raw=m_doc[0] if m_doc else None,
                    doc_line=m_doc[1] if m_doc else 0,
                    detected_effects=tuple(sorted(detected_effects)),
                )
            )

    def _extract_interface(
        self,
        node: Any,
        *,
        is_exported: bool,
        doc: tuple[str, int] | None,
    ) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = _node_text(self.src, name_node)
        extends_list: list[str] = []
        for ch in node.children:
            if ch.type == "extends_type_clause":
                for sub in ch.children:
                    if sub.is_named:
                        t = _extract_primary_type(sub, self.src) or _dotted_expr(sub, self.src)
                        if t:
                            extends_list.append(t)

        body = node.child_by_field_name("body")
        has_methods = False
        method_nodes: list[Any] = []
        field_types: dict[str, str] = {}
        if body is not None:
            for member in body.children:
                if member.type in ("method_signature", "call_signature"):
                    has_methods = True
                    method_nodes.append(member)
                elif member.type == "property_signature":
                    fn_node = member.child_by_field_name("name")
                    ft_node = member.child_by_field_name("type")
                    if ft_node is not None:
                        if any(c.type == "function_type" for c in ft_node.children):
                            has_methods = True
                        if fn_node is not None:
                            pt = _extract_primary_type(ft_node, self.src)
                            if pt:
                                field_types[_node_text(self.src, fn_node)] = pt
                        for tname in _extract_type_identifiers(ft_node, self.src):
                            self.type_refs.append(
                                TSTypeRefFact(scope_qualname=name, name=tname, line=member.start_point[0] + 1)
                            )

        # Section 6.1: pure-field TS interface -> `type` (契约); method-declaring interface -> `port` (端口)
        kind = "port" if has_methods else "type"
        ext_str = (" extends " + ", ".join(extends_list)) if extends_list else ""
        self.symbols.append(
            TSSymbolFact(
                qualname=name,
                parent_qualname=None,
                name=name,
                kind=kind,
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                signature=f"interface {name}{ext_str}",
                is_public=1 if is_exported else 0,
                is_abstract=has_methods,
                extends=tuple(extends_list),
                field_types=field_types,
                doc_raw=doc[0] if doc else None,
                doc_line=doc[1] if doc else 0,
            )
        )

        for mnode in method_nodes:
            if mnode.type != "method_signature":
                continue
            mname_node = mnode.child_by_field_name("name")
            if mname_node is None:
                continue
            mname = _node_text(self.src, mname_node)
            qual = f"{name}.{mname}"
            params_node = mnode.child_by_field_name("parameters")
            ret_node = mnode.child_by_field_name("return_type")
            params, param_trefs = _extract_params(params_node, self.src)
            for tr in param_trefs:
                self.type_refs.append(TSTypeRefFact(scope_qualname=qual, name=tr.name, line=tr.line))
            if ret_node is not None:
                for tname in _extract_type_identifiers(ret_node, self.src):
                    self.type_refs.append(TSTypeRefFact(scope_qualname=qual, name=tname, line=mnode.start_point[0] + 1))
            msig = " ".join(_node_text(self.src, mnode).rstrip(";").split())
            if len(msig) > 160:
                msig = msig[:157] + "..."
            self.symbols.append(
                TSSymbolFact(
                    qualname=qual,
                    parent_qualname=name,
                    name=mname,
                    kind="method",
                    line_start=mnode.start_point[0] + 1,
                    line_end=mnode.end_point[0] + 1,
                    signature=msig,
                    is_public=1 if is_exported else 0,
                    params=tuple(params),
                    return_type=_extract_primary_type(ret_node, self.src),
                )
            )

    def _extract_type_alias(
        self,
        node: Any,
        *,
        is_exported: bool,
        doc: tuple[str, int] | None,
    ) -> None:
        name_node = node.child_by_field_name("name")
        val_node = node.child_by_field_name("value")
        if name_node is None:
            return
        name = _node_text(self.src, name_node)
        if val_node is not None:
            for tname in _extract_type_identifiers(val_node, self.src):
                self.type_refs.append(TSTypeRefFact(scope_qualname=name, name=tname, line=node.start_point[0] + 1))
        sig = " ".join(_node_text(self.src, node).rstrip(";").split())
        if len(sig) > 140:
            sig = sig[:137] + "..."
        self.symbols.append(
            TSSymbolFact(
                qualname=name,
                parent_qualname=None,
                name=name,
                kind="type",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                signature=sig,
                is_public=1 if is_exported else 0,
                doc_raw=doc[0] if doc else None,
                doc_line=doc[1] if doc else 0,
            )
        )

    def _extract_enum(
        self,
        node: Any,
        *,
        is_exported: bool,
        doc: tuple[str, int] | None,
    ) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = _node_text(self.src, name_node)
        self.symbols.append(
            TSSymbolFact(
                qualname=name,
                parent_qualname=None,
                name=name,
                kind="type",
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                signature=f"enum {name}",
                is_public=1 if is_exported else 0,
                doc_raw=doc[0] if doc else None,
                doc_line=doc[1] if doc else 0,
            )
        )

    def _extract_var_decl(
        self,
        node: Any,
        *,
        is_exported: bool,
        is_default: bool,
        doc: tuple[str, int] | None,
    ) -> None:
        for ch in node.children:
            if ch.type != "variable_declarator":
                continue
            name_node = ch.child_by_field_name("name")
            val_node = ch.child_by_field_name("value")
            type_node = ch.child_by_field_name("type")
            if name_node is None or name_node.type != "identifier":
                if val_node is not None:
                    self._walk_body_exprs(val_node, scope_qualname=None, var_types={}, local_names=set(), detected_effects=set())
                continue
            name = _node_text(self.src, name_node)
            # Arrow function or function expression assigned to const/let
            if val_node is not None and val_node.type in ("arrow_function", "function_expression"):
                params_node = val_node.child_by_field_name("parameters")
                ret_node = val_node.child_by_field_name("return_type")
                body_node = val_node.child_by_field_name("body")
                params, param_trefs = _extract_params(params_node, self.src)
                for tr in param_trefs:
                    self.type_refs.append(TSTypeRefFact(scope_qualname=name, name=tr.name, line=tr.line))
                ret_str = _node_text(self.src, ret_node).lstrip(":").strip() if ret_node is not None else None
                if ret_node is not None:
                    for tname in _extract_type_identifiers(ret_node, self.src):
                        self.type_refs.append(TSTypeRefFact(scope_qualname=name, name=tname, line=ch.start_point[0] + 1))
                p_txt = _node_text(self.src, params_node) if params_node is not None else "()"
                sig = f"const {name} = {p_txt}{f': {ret_str}' if ret_str else ''} => ..."
                if len(sig) > 160:
                    sig = sig[:157] + "..."
                var_types: dict[str, str] = {p.name: p.primary_type for p in params if p.primary_type}
                local_names: set[str] = {p.name for p in params}
                detected_effects: set[str] = set()
                if body_node is not None:
                    self._walk_body_exprs(
                        body_node,
                        scope_qualname=name,
                        var_types=var_types,
                        local_names=local_names,
                        detected_effects=detected_effects,
                    )
                self.symbols.append(
                    TSSymbolFact(
                        qualname=name,
                        parent_qualname=None,
                        name=name,
                        kind="function",
                        line_start=node.start_point[0] + 1,
                        line_end=node.end_point[0] + 1,
                        signature=" ".join(sig.split()),
                        is_public=1 if is_exported else 0,
                        is_default_export=is_default,
                        params=tuple(params),
                        return_type=_extract_primary_type(ret_node, self.src),
                        var_types=var_types,
                        local_names=tuple(sorted(local_names)),
                        doc_raw=doc[0] if doc else None,
                        doc_line=doc[1] if doc else 0,
                        detected_effects=tuple(sorted(detected_effects)),
                    )
                )
            elif is_exported or _UPPER_CONST_RE.match(name):
                raw_sig = " ".join(_node_text(self.src, ch).split())
                if len(raw_sig) > 140:
                    raw_sig = raw_sig[:137] + "..."
                if type_node is not None:
                    for tname in _extract_type_identifiers(type_node, self.src):
                        self.type_refs.append(TSTypeRefFact(scope_qualname=name, name=tname, line=ch.start_point[0] + 1))
                self.symbols.append(
                    TSSymbolFact(
                        qualname=name,
                        parent_qualname=None,
                        name=name,
                        kind="const",
                        line_start=node.start_point[0] + 1,
                        line_end=node.end_point[0] + 1,
                        signature=raw_sig,
                        is_public=1 if is_exported else 0,
                        is_default_export=is_default,
                        doc_raw=doc[0] if doc else None,
                        doc_line=doc[1] if doc else 0,
                    )
                )
                if val_node is not None:
                    self._walk_body_exprs(val_node, scope_qualname=name, var_types={}, local_names=set(), detected_effects=set())
            elif val_node is not None:
                self._walk_body_exprs(val_node, scope_qualname=None, var_types={}, local_names=set(), detected_effects=set())

    def _walk_body_exprs(
        self,
        root: Any,
        *,
        scope_qualname: str | None,
        var_types: dict[str, str],
        local_names: set[str],
        detected_effects: set[str],
    ) -> None:
        stack = [root]
        while stack:
            cur = stack.pop()
            ctype = cur.type
            if ctype == "variable_declarator":
                name_node = cur.child_by_field_name("name")
                type_node = cur.child_by_field_name("type")
                val_node = cur.child_by_field_name("value")
                if name_node is not None and name_node.type == "identifier":
                    vname = _node_text(self.src, name_node)
                    local_names.add(vname)
                    if type_node is not None:
                        pt = _extract_primary_type(type_node, self.src)
                        if pt:
                            var_types[vname] = pt
                    elif val_node is not None and val_node.type == "new_expression":
                        ctor = val_node.child_by_field_name("constructor")
                        cname = _dotted_expr(ctor, self.src)
                        if cname:
                            var_types[vname] = cname
            elif ctype == "new_expression":
                ctor = cur.child_by_field_name("constructor")
                cname = _dotted_expr(ctor, self.src)
                if cname:
                    self.calls.append(
                        TSCallFact(
                            scope_qualname=scope_qualname,
                            kind="new",
                            callee=cname,
                            receiver=None,
                            method=None,
                            line=cur.start_point[0] + 1,
                        )
                    )
            elif ctype == "call_expression":
                self._record_call(cur, scope_qualname=scope_qualname, detected_effects=detected_effects)

            stack.extend(reversed(cur.children))

    def _record_call(
        self,
        node: Any,
        *,
        scope_qualname: str | None,
        detected_effects: set[str],
    ) -> None:
        func = node.child_by_field_name("function")
        args_node = node.child_by_field_name("arguments")
        args = [c for c in args_node.children if c.is_named] if args_node is not None else []
        line = node.start_point[0] + 1
        if func is None:
            return

        dotted = _dotted_expr(func, self.src)
        if dotted is not None:
            is_fetch = dotted in _BUILTIN_FETCH_CALLEES
            # Check for potential HTTP call (builtin fetch OR string/template arg starting with / or http)
            if args:
                # Some wrappers take (tag, url, opts) like fetchWire('tag', '/api/...', ...)
                url_arg_idx = 0
                url_tpl, is_dyn = _extract_url_from_expr(args[0], self.src)
                if (
                    not is_fetch
                    and (url_tpl is None or not url_tpl.startswith(("/", "http://", "https://")))
                    and len(args) >= 2
                ):
                    alt_url, alt_dyn = _extract_url_from_expr(args[1], self.src)
                    if alt_url is not None and alt_url.startswith(("/", "http://", "https://")):
                        url_arg_idx = 1
                        url_tpl, is_dyn = alt_url, alt_dyn
                looks_like_url = url_tpl is not None and url_tpl.startswith(("/", "http://", "https://"))
                if is_fetch or looks_like_url:
                    http_method = _extract_http_method_from_options(args[url_arg_idx:], dotted, self.src)
                    if is_fetch and http_method in ("POST", "PUT", "DELETE", "PATCH"):
                        detected_effects.add("http")
                    self.http_calls.append(
                        TSHttpCallFact(
                            scope_qualname=scope_qualname,
                            callee=dotted,
                            url_template=url_tpl if not is_dyn else None,
                            method=http_method,
                            is_dynamic=is_dyn,
                            is_builtin_fetch=is_fetch,
                            line=line,
                        )
                    )
            elif is_fetch:
                self.http_calls.append(
                    TSHttpCallFact(
                        scope_qualname=scope_qualname,
                        callee=dotted,
                        url_template=None,
                        method="GET",
                        is_dynamic=True,
                        is_builtin_fetch=True,
                        line=line,
                    )
                )

            # Detect fs write / child_process effects for Section 4.4 note diagnostics
            leaf = dotted.rsplit(".", 1)[-1]
            if leaf in ("writeFile", "writeFileSync", "appendFile", "appendFileSync", "rmSync", "unlinkSync"):
                detected_effects.add("file")
            elif leaf in ("exec", "execSync", "spawn", "spawnSync", "execFile"):
                detected_effects.add("process")

            if "." not in dotted:
                self.calls.append(
                    TSCallFact(
                        scope_qualname=scope_qualname,
                        kind="name",
                        callee=dotted,
                        receiver=None,
                        method=None,
                        line=line,
                    )
                )
            else:
                recv, meth = dotted.rsplit(".", 1)
                ckind = "this_method" if recv == "this" else "member"
                self.calls.append(
                    TSCallFact(
                        scope_qualname=scope_qualname,
                        kind=ckind,
                        callee=dotted,
                        receiver=recv,
                        method=meth,
                        line=line,
                    )
                )
            return

        # Member call on non-dotted expression (e.g. `(items || []).filter(...)`, `(x / 1000).toFixed(2)`)
        if func.type == "member_expression":
            prop = func.child_by_field_name("property")
            if prop is not None:
                meth = _node_text(self.src, prop)
                if meth:
                    self.calls.append(
                        TSCallFact(
                            scope_qualname=scope_qualname,
                            kind="member",
                            callee=f"<expr>.{meth}",
                            receiver=None,
                            method=meth,
                            line=line,
                        )
                    )
                    return

        # Dynamic call expression (e.g. handlers[k](), getFn()())
        self.calls.append(
            TSCallFact(
                scope_qualname=scope_qualname,
                kind="dynamic",
                callee=_node_text(self.src, func)[:80],
                receiver=None,
                method=None,
                line=line,
            )
        )


def _normalize_ts5_type_constructs(
    source: str,
) -> tuple[str, list[TSImportFact], set[int]]:
    """Normalize valid TS 5.x `import("...").Type` and `export type *` for tree-sitter-typescript 0.23.

    Preserves exact line numbers and character lengths so every extracted line number remains
    identical to the original source, while capturing inline `import_type` dependencies and
    `export type *` type-only flags.
    """
    inline_imports: list[TSImportFact] = []
    type_only_star_lines: set[int] = set()

    def _replace_inline_import(match: re.Match[str]) -> str:
        module = match.group(2)
        sym_name = match.group(3)
        line = source.count("\n", 0, match.start()) + 1
        inline_imports.append(
            TSImportFact(
                module=module,
                name=sym_name,
                local_name=sym_name,
                is_type_only=True,
                is_namespace=False,
                line=line,
            )
        )
        prefix_len = match.start(3) - match.start(0)
        # Preserve any newlines inside the `import(...)` call so line numbers never shift
        prefix_raw = source[match.start(0) : match.start(3)]
        blanked = "".join("\n" if ch == "\n" else " " for ch in prefix_raw)
        assert len(blanked) == prefix_len
        return blanked + sym_name

    def _replace_export_type_star(match: re.Match[str]) -> str:
        line = source.count("\n", 0, match.start()) + 1
        type_only_star_lines.add(line)
        return match.group(1) + (" " * len(match.group(2))) + match.group(3)

    normalized = _TS_INLINE_IMPORT_TYPE_RE.sub(_replace_inline_import, source)
    normalized = _TS_EXPORT_TYPE_STAR_RE.sub(_replace_export_type_star, normalized)
    return normalized, inline_imports, type_only_star_lines


def extract_typescript_source(source: str, rel_path: str, sha: str) -> TSFileFacts:
    """Parse TypeScript/TSX source string via tree-sitter and return TSFileFacts."""
    line_count = len(source.splitlines())
    if not HAS_TREE_SITTER:
        return TSFileFacts(
            path=rel_path,
            sha=sha,
            parse_error="tree-sitter-typescript not installed (install codekeel[ts])",
            line_count=line_count,
        )

    is_tsx = rel_path.endswith(".tsx")
    parser = _get_parser(is_tsx)
    src_bytes = source.encode("utf-8")
    tree = parser.parse(src_bytes)
    parse_error = _first_error(tree.root_node, src_bytes)

    extra_inline_imports: list[TSImportFact] = []
    type_only_star_lines: set[int] = set()
    if parse_error is not None:
        normalized, extra_inline_imports, type_only_star_lines = _normalize_ts5_type_constructs(source)
        if normalized != source:
            norm_bytes = normalized.encode("utf-8")
            norm_tree = parser.parse(norm_bytes)
            norm_err = _first_error(norm_tree.root_node, norm_bytes)
            if norm_err is None:
                src_bytes = norm_bytes
                tree = norm_tree
                parse_error = None

    extractor = _TSModuleExtractor(src_bytes, rel_path)
    extractor.extract(tree.root_node)

    # Merge any inline `import("...").Type` imports (deduplicated) and mark `export type *` lines
    imports_out = list(extractor.imports)
    seen_imps = {(i.module, i.name, i.local_name, i.line) for i in imports_out}
    for imp in extra_inline_imports:
        key = (imp.module, imp.name, imp.local_name, imp.line)
        if key not in seen_imps:
            seen_imps.add(key)
            imports_out.append(imp)

    reexports_out = [
        TSReexportFact(
            module=r.module,
            name=r.name,
            as_name=r.as_name,
            is_type_only=True if r.line in type_only_star_lines else r.is_type_only,
            is_star=r.is_star,
            is_namespace=r.is_namespace,
            line=r.line,
        )
        for r in extractor.reexports
    ]

    return TSFileFacts(
        path=rel_path,
        sha=sha,
        lang="typescript",
        parse_error=parse_error,
        line_count=line_count,
        module_doc=extractor.module_doc,
        module_doc_line=extractor.module_doc_line,
        symbols=tuple(extractor.symbols),
        imports=tuple(imports_out),
        reexports=tuple(reexports_out),
        local_exports=tuple(extractor.local_exports),
        calls=tuple(extractor.calls),
        type_refs=tuple(extractor.type_refs),
        http_calls=tuple(extractor.http_calls),
    )


def extract_typescript_file(abs_path: Path, rel_path: str, sha: str) -> TSFileFacts:
    """Read and parse a TypeScript/TSX file without executing Node.js."""
    try:
        source = abs_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return TSFileFacts(
            path=rel_path,
            sha=sha,
            parse_error=f"{exc.__class__.__name__}: {exc}",
            line_count=0,
        )
    return extract_typescript_source(source, rel_path, sha)
