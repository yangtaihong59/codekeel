"""Pure tree-sitter C/C++ AST extractor with AFSIM WSF/UtScript macro awareness."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from codekeel.config import is_cpp_header_path

try:
    import tree_sitter as _ts
    import tree_sitter_cpp as _ts_cpp

    HAS_TREE_SITTER_CPP = True
except ImportError:  # pragma: no cover - optional dependency [cpp]
    _ts = None  # type: ignore[assignment]
    _ts_cpp = None  # type: ignore[assignment]
    HAS_TREE_SITTER_CPP = False

CPP_FACTS_VERSION = "3"

# Neutralize C++ visibility/Qt attribute macros with equal-length ASCII spaces so
# tree-sitter-cpp parses `class WSF_EXPORT Foo : public Bar` cleanly while preserving
# 100% identical byte offsets and line numbers.
_ATTR_MACRO_RE = re.compile(
    rb"\b(?:[A-Z][A-Z0-9_]*_(?:EXPORT|DEPRECATED)|Q_OBJECT|Q_SLOTS|Q_SIGNALS|Q_EMIT)\b"
)

_WSF_TYPE_TOKEN_RE = re.compile(r"^WSF_[A-Z0-9_]{3,}$")
_TEMPLATE_ARG_RE = re.compile(r"<\s*([A-Za-z_][A-Za-z0-9_:]*)\s*(?:[*&\s]*)?>")
_MAKE_UNIQUE_TYPE_RE = re.compile(
    r"\b(?:make_unique|make_shared|static_cast|dynamic_cast|reinterpret_cast|const_cast)\s*<\s*([A-Za-z_][A-Za-z0-9_:]*)"
)
_NEW_TYPE_RE = re.compile(r"\bnew\s+([A-Za-z_][A-Za-z0-9_:]*)")
_STR_LITERAL_RE = re.compile(r'"([^"\\]*(?:\\.[^"\\]*)*)"')

_SMART_PTR_WRAPPERS: frozenset[str] = frozenset(
    {
        "unique_ptr",
        "shared_ptr",
        "weak_ptr",
        "auto_ptr",
        "CloneablePtr",
        "UtCloneablePtr",
        "ObserverPtr",
        "optional",
    }
)

_CPP_BUILTIN_TYPES: frozenset[str] = frozenset(
    {
        "void", "bool", "char", "signed", "unsigned", "short", "int", "long",
        "float", "double", "wchar_t", "char8_t", "char16_t", "char32_t", "auto",
        "size_t", "ssize_t", "ptrdiff_t", "int8_t", "int16_t", "int32_t", "int64_t",
        "uint8_t", "uint16_t", "uint32_t", "uint64_t", "nullptr_t", "time_t",
        "string", "wstring", "string_view", "vector", "list", "deque", "set",
        "multiset", "unordered_set", "map", "multimap", "unordered_map", "pair",
        "tuple", "array", "stack", "queue", "priority_queue", "bitset", "function",
        "istream", "ostream", "iostream", "ifstream", "ofstream", "fstream",
        "stringstream", "istringstream", "ostringstream", "exception", "runtime_error",
        "mutex", "recursive_mutex", "thread", "atomic", "condition_variable",
        "QString", "QStringList", "QWidget", "QObject", "QList", "QVector", "QMap",
        "QHash", "QSet", "QVariant", "QPoint", "QPointF", "QRect", "QSize", "QColor",
    }
)

_UT_SCRIPT_MACROS_6: frozenset[str] = frozenset(
    {
        "UT_DEFINE_SCRIPT_METHOD",
        "UT_DEFINE_SCRIPT_METHOD_NOCHECK",
        "UT_DEFINE_SCRIPT_METHOD_NO_ARG_CHECK",
    }
)
_UT_SCRIPT_MACROS_5: frozenset[str] = frozenset(
    {
        "UT_DEFINE_SCRIPT_METHOD_EXT",
        "UT_DEFINE_SCRIPT_METHOD_NOCHECK_EXT",
        "UT_DEFINE_SCRIPT_METHOD_NO_ARG_CHECK_EXT",
    }
)
_UT_SCRIPT_ALL_MACROS: frozenset[str] = _UT_SCRIPT_MACROS_6 | _UT_SCRIPT_MACROS_5

_PARSER: Any = None


def _get_parser() -> Any:
    global _PARSER
    if not HAS_TREE_SITTER_CPP:
        raise RuntimeError(
            "tree-sitter and tree-sitter-cpp are not installed; install with `pip install 'codekeel[cpp]'`"
        )
    if _PARSER is None:
        _PARSER = _ts.Parser(_ts.Language(_ts_cpp.language()))
    return _PARSER


def _preprocess_cpp_bytes(raw: bytes) -> bytes:
    """Replace DLL export/deprecated/Qt attribute macros with equal-length spaces."""
    return _ATTR_MACRO_RE.sub(lambda m: b" " * (m.end() - m.start()), raw)


def _node_text(node: Any, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _clean_ws(text: str) -> str:
    return " ".join(text.split())


def _extract_primary_type(raw_type: str | None) -> str | None:
    """Extract the core C++ class/type name from a raw type expression.

    Unwraps `const`/`volatile`/`mutable`/`static`/`inline`/`typename`/`class`/`struct`,
    pointers/references, and smart pointers (`std::unique_ptr<T>` -> `T`), while
    refusing to unwrap containers (`std::vector<T>`) or built-in primitive/STL types.
    """
    if not raw_type:
        return None
    text = raw_type.strip()
    if not text:
        return None
    # Strip qualifiers
    for kw in (
        "const", "volatile", "mutable", "static", "inline", "virtual",
        "explicit", "constexpr", "extern", "typename", "struct", "class", "enum",
    ):
        text = re.sub(rf"\b{kw}\b", " ", text)
    text = text.replace("*", " ").replace("&", " ").strip()
    text = " ".join(text.split())
    if not text:
        return None

    # Handle template types
    if "<" in text:
        head = text.split("<", 1)[0].strip()
        short_head = head.rsplit("::", 1)[-1]
        if short_head in _SMART_PTR_WRAPPERS:
            m = _TEMPLATE_ARG_RE.search(text[len(head) :])
            if m:
                inner = m.group(1).strip()
                inner_short = inner.rsplit("::", 1)[-1]
                if inner_short not in _CPP_BUILTIN_TYPES and not inner.startswith("std::"):
                    return inner
            return None
        # Non-smart-pointer template (e.g. std::vector<WsfTrack*> or WsfObjectTypeList<WsfMover>)
        if head.startswith("std::") or short_head in _CPP_BUILTIN_TYPES:
            return None
        text = head

    text = text.lstrip(":").strip()
    if not text:
        return None
    if text.startswith("std::"):
        return None
    short = text.rsplit("::", 1)[-1]
    if short in _CPP_BUILTIN_TYPES:
        return None
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_:]*$", text):
        return None
    return text


def _unquote_cpp_string(raw: str) -> str | None:
    m = _STR_LITERAL_RE.search(raw)
    if not m:
        return None
    return m.group(1)


@dataclass(frozen=True)
class CppParamFact:
    name: str
    raw_type: str | None
    primary_type: str | None
    line: int


@dataclass(frozen=True)
class CppSymbolFact:
    qualname: str
    parent_qualname: str | None
    owner_class: str | None  # for out-of-line `ClassName::Method` or in-class method
    name: str
    kind: str  # class | method | function | type | const
    line_start: int
    line_end: int
    signature: str
    visibility: str  # public | protected | private
    is_public: int
    is_definition: bool = True
    is_virtual: bool = False
    is_override: bool = False
    is_pure_virtual: bool = False
    is_static: bool = False
    is_ctor_dtor: bool = False
    in_anon_ns: bool = False
    namespace: str = ""
    bases: tuple[str, ...] = ()
    params: tuple[CppParamFact, ...] = ()
    return_type: str | None = None
    field_types: dict[str, str] = field(default_factory=dict)
    var_types: dict[str, str] = field(default_factory=dict)
    var_init_calls: dict[str, str] = field(default_factory=dict)
    doc_raw: str | None = None
    doc_line: int = 0


@dataclass(frozen=True)
class CppIncludeFact:
    target: str
    is_system: bool
    line: int


@dataclass(frozen=True)
class CppCallFact:
    scope_qualname: str | None
    kind: str  # qualified | this_method | member | chained_member | name | dynamic
    callee: str
    qualifier: str | None = None
    receiver: str | None = None
    receiver_call: str | None = None
    method: str | None = None
    arg_count: int = -1
    line: int = 0


@dataclass(frozen=True)
class CppTypeRefFact:
    scope_qualname: str
    name: str
    line: int


@dataclass(frozen=True)
class CppWsfTypeRegFact:
    wsf_type: str
    concrete_class: str | None
    reg_fn: str
    scope_qualname: str | None
    line: int


@dataclass(frozen=True)
class CppUtScriptClassFact:
    cpp_class: str
    script_name: str
    line: int


@dataclass(frozen=True)
class CppUtScriptAliasFact:
    cpp_class: str
    cpp_method_id: str
    exposed_name: str
    line: int


@dataclass(frozen=True)
class CppUtScriptMethodFact:
    macro_name: str
    cpp_class: str
    cpp_obj_type: str
    method_id: str
    arg_count: int
    ret_type: str
    arg_types: str
    scope_qualname: str
    line: int


@dataclass(frozen=True)
class CppFileFacts:
    path: str
    sha: str
    lang: str = "cpp"
    is_header: bool = False
    parse_error: str | None = None
    line_count: int = 0
    symbols: tuple[CppSymbolFact, ...] = ()
    includes: tuple[CppIncludeFact, ...] = ()
    forward_decls: tuple[str, ...] = ()
    calls: tuple[CppCallFact, ...] = ()
    type_refs: tuple[CppTypeRefFact, ...] = ()
    wsf_type_regs: tuple[CppWsfTypeRegFact, ...] = ()
    ut_script_classes: tuple[CppUtScriptClassFact, ...] = ()
    ut_script_aliases: tuple[CppUtScriptAliasFact, ...] = ()
    ut_script_methods: tuple[CppUtScriptMethodFact, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CppFileFacts:
        symbols = tuple(
            CppSymbolFact(
                qualname=s["qualname"],
                parent_qualname=s["parent_qualname"],
                owner_class=s.get("owner_class"),
                name=s["name"],
                kind=s["kind"],
                line_start=int(s["line_start"]),
                line_end=int(s["line_end"]),
                signature=s["signature"],
                visibility=s.get("visibility", "public"),
                is_public=int(s["is_public"]),
                is_definition=bool(s.get("is_definition", True)),
                is_virtual=bool(s.get("is_virtual", False)),
                is_override=bool(s.get("is_override", False)),
                is_pure_virtual=bool(s.get("is_pure_virtual", False)),
                is_static=bool(s.get("is_static", False)),
                is_ctor_dtor=bool(s.get("is_ctor_dtor", False)),
                in_anon_ns=bool(s.get("in_anon_ns", False)),
                namespace=s.get("namespace", ""),
                bases=tuple(s.get("bases", ())),
                params=tuple(CppParamFact(**p) for p in s.get("params", ())),
                return_type=s.get("return_type"),
                field_types=dict(s.get("field_types", {})),
                var_types=dict(s.get("var_types", {})),
                var_init_calls=dict(s.get("var_init_calls", {})),
                doc_raw=s.get("doc_raw"),
                doc_line=int(s.get("doc_line", 0)),
            )
            for s in data.get("symbols", ())
        )
        return cls(
            path=data["path"],
            sha=data["sha"],
            lang="cpp",
            is_header=bool(data.get("is_header", False)),
            parse_error=data.get("parse_error"),
            line_count=int(data.get("line_count", 0)),
            symbols=symbols,
            includes=tuple(CppIncludeFact(**i) for i in data.get("includes", ())),
            forward_decls=tuple(data.get("forward_decls", ())),
            calls=tuple(CppCallFact(**c) for c in data.get("calls", ())),
            type_refs=tuple(CppTypeRefFact(**t) for t in data.get("type_refs", ())),
            wsf_type_regs=tuple(CppWsfTypeRegFact(**w) for w in data.get("wsf_type_regs", ())),
            ut_script_classes=tuple(CppUtScriptClassFact(**u) for u in data.get("ut_script_classes", ())),
            ut_script_aliases=tuple(CppUtScriptAliasFact(**a) for a in data.get("ut_script_aliases", ())),
            ut_script_methods=tuple(CppUtScriptMethodFact(**m) for m in data.get("ut_script_methods", ())),
        )


def _first_error(root: Any, src: bytes) -> str | None:
    if not root.has_error:
        return None
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            # Ignore missing ';' immediately following AFSIM UT_DEFINE_SCRIPT_METHOD* macros
            if node.is_missing and node.type == ";":
                parent = node.parent
                if parent is not None and parent.type == "expression_statement":
                    ptxt = _node_text(parent, src)
                    if any(m in ptxt for m in _UT_SCRIPT_ALL_MACROS):
                        continue
            line = node.start_point[0] + 1
            col = node.start_point[1] + 1
            snippet = _clean_ws(_node_text(node, src))[:60]
            return f"C++ syntax error at L{line}:{col}: {snippet}"
        for child in reversed(node.children):
            if child.has_error:
                stack.append(child)
    return None


def _leading_comment_for(siblings: list[Any], idx: int, src: bytes) -> tuple[str | None, int]:
    """Collect contiguous leading comments immediately before `siblings[idx]`."""
    target = siblings[idx]
    target_start_line = target.start_point[0] + 1
    chunks: list[tuple[int, int, str]] = []
    cur_line = target_start_line

    j = idx - 1
    while j >= 0:
        prev = siblings[j]
        if prev.type != "comment":
            break
        p_start = prev.start_point[0] + 1
        p_end = prev.end_point[0] + 1
        raw = _node_text(prev, src)
        stripped = raw.strip()
        # Allow a 1-line gap only for Doxygen comments right before the target
        max_gap = 2 if (not chunks and stripped.startswith(("//!","///","/**","/*!"))) else 1
        if cur_line - p_end > max_gap:
            break
        # Stop at copyright banners or Doxygen end-of-group markers
        if "Copyright" in raw or stripped.startswith(("//@}", "//!@}", "////")):
            break
        chunks.append((p_start, p_end, raw))
        cur_line = p_start
        j -= 1

    if not chunks:
        return None, 0
    chunks.reverse()
    return "\n".join(c[2] for c in chunks), chunks[0][0]


class _CppExtractor:
    def __init__(self, rel_path: str, src_bytes: bytes, orig_bytes: bytes) -> None:
        self.rel_path = rel_path
        self.is_header = is_cpp_header_path(rel_path)
        self.src = src_bytes
        self.orig = orig_bytes

        self.symbols: list[CppSymbolFact] = []
        self.includes: list[CppIncludeFact] = []
        self.forward_decls: set[str] = set()
        self.calls: list[CppCallFact] = []
        self.type_refs: list[CppTypeRefFact] = []
        self.wsf_type_regs: list[CppWsfTypeRegFact] = []
        self.ut_script_classes: list[CppUtScriptClassFact] = []
        self.ut_script_aliases: list[CppUtScriptAliasFact] = []
        self.ut_script_methods: list[CppUtScriptMethodFact] = []

        self._seen_qualnames: dict[str, int] = {}

    def _unique_qualname(self, base_qual: str) -> str:
        cnt = self._seen_qualnames.get(base_qual, 0)
        self._seen_qualnames[base_qual] = cnt + 1
        return base_qual if cnt == 0 else f"{base_qual}#{cnt + 1}"

    def _ns_prefix(self, ns_stack: list[str]) -> str:
        named = [n for n in ns_stack if n]
        return "::".join(named)

    def _in_anon_ns(self, ns_stack: list[str]) -> bool:
        return any(n == "" for n in ns_stack)

    def _qualify(self, ns_stack: list[str], name: str) -> str:
        pref = self._ns_prefix(ns_stack)
        if not pref:
            return name
        if name.startswith(pref + "::"):
            return name
        return f"{pref}::{name}"

    def _extract_declarator_info(
        self, decl_node: Any
    ) -> tuple[str | None, Any | None, bool, bool]:
        """Unwrap pointer/ref/parenthesized/function declarators.

        Returns `(full_name, parameter_list_node, is_override, is_const_or_qual)`.
        """
        cur = decl_node
        param_list = None
        is_override = False
        while cur is not None:
            t = cur.type
            if t == "function_declarator":
                param_list = cur.child_by_field_name("parameters")
                for ch in cur.children:
                    if ch.type == "virtual_specifier":
                        txt = _node_text(ch, self.src).strip()
                        if txt in ("override", "final"):
                            is_override = True
                cur = cur.child_by_field_name("declarator")
            elif t in (
                "pointer_declarator",
                "reference_declarator",
                "parenthesized_declarator",
                "attributed_declarator",
                "init_declarator",
            ):
                inner = cur.child_by_field_name("declarator")
                if inner is None:
                    # reference_declarator may have identifier as direct named child
                    for ch in cur.children:
                        if ch.is_named and ch.type not in ("type_qualifier", "ms_pointer_modifier"):
                            inner = ch
                            break
                cur = inner
            elif t in (
                "identifier",
                "field_identifier",
                "qualified_identifier",
                "destructor_name",
                "operator_name",
                "template_function",
            ):
                name = _clean_ws(_node_text(cur, self.src))
                return name, param_list, is_override, True
            else:
                return None, param_list, is_override, False
        return None, param_list, is_override, False

    def _extract_params(self, param_list: Any | None) -> tuple[CppParamFact, ...]:
        if param_list is None:
            return ()
        params: list[CppParamFact] = []
        for ch in param_list.children:
            if ch.type in ("parameter_declaration", "optional_parameter_declaration"):
                type_node = ch.child_by_field_name("type")
                decl_node = ch.child_by_field_name("declarator")
                raw_type = _clean_ws(_node_text(type_node, self.src)) if type_node is not None else None
                pname = ""
                if decl_node is not None:
                    # Extract leaf identifier name
                    pname = self._leaf_identifier(decl_node)
                primary = _extract_primary_type(raw_type)
                if raw_type == "void" and not pname:
                    continue
                params.append(
                    CppParamFact(
                        name=pname,
                        raw_type=raw_type,
                        primary_type=primary,
                        line=ch.start_point[0] + 1,
                    )
                )
        return tuple(params)

    def _leaf_identifier(self, node: Any) -> str:
        cur = node
        while cur is not None:
            if cur.type in ("identifier", "field_identifier"):
                return _node_text(cur, self.src).strip()
            inner = cur.child_by_field_name("declarator")
            if inner is not None:
                cur = inner
                continue
            found = None
            for ch in cur.children:
                if ch.type in (
                    "identifier",
                    "field_identifier",
                    "pointer_declarator",
                    "reference_declarator",
                    "array_declarator",
                    "parenthesized_declarator",
                ):
                    found = ch
                    break
            cur = found
        return ""

    def _build_signature(
        self,
        ret_raw: str | None,
        name: str,
        param_list: Any | None,
        *,
        is_virtual: bool = False,
        is_override: bool = False,
        is_pure_virtual: bool = False,
        is_const: bool = False,
    ) -> str:
        p_txt = _clean_ws(_node_text(param_list, self.src)) if param_list is not None else "()"
        parts: list[str] = []
        if is_virtual:
            parts.append("virtual")
        if ret_raw:
            parts.append(ret_raw)
        parts.append(f"{name}{p_txt}")
        if is_const:
            parts.append("const")
        if is_override:
            parts.append("override")
        if is_pure_virtual:
            parts.append("= 0")
        sig = " ".join(parts)
        return sig[:240]

    def _has_const_qualifier(self, decl_node: Any) -> bool:
        cur = decl_node
        while cur is not None:
            if cur.type == "function_declarator":
                for ch in cur.children:
                    if ch.type == "type_qualifier" and _node_text(ch, self.src).strip() == "const":
                        return True
                return False
            cur = cur.child_by_field_name("declarator")
        return False

    def _collect_local_vars_and_calls(
        self,
        body_node: Any,
        scope_qual: str,
        var_types: dict[str, str],
        var_init_calls: dict[str, str],
        enclosing_cpp_class: str | None,
        is_script_ctor: bool,
    ) -> None:
        """Iterative DFS over a function/method body to extract local var types, calls, and AFSIM macros."""
        stack: list[Any] = [body_node]
        while stack:
            node = stack.pop()
            ntype = node.type

            # Local variable declarations: `WsfPlatform* p = ...;`, `auto x = make_unique<Foo>();`
            if ntype == "declaration":
                type_node = node.child_by_field_name("type")
                if type_node is not None:
                    raw_type = _clean_ws(_node_text(type_node, self.src))
                    is_auto = raw_type in ("auto", "const auto")
                    primary = None if is_auto else _extract_primary_type(raw_type)
                    for ch in node.children:
                        if ch.type == "init_declarator":
                            d_node = ch.child_by_field_name("declarator")
                            v_node = ch.child_by_field_name("value")
                            vname = self._leaf_identifier(d_node) if d_node is not None else ""
                            if vname:
                                if primary:
                                    var_types[vname] = primary
                                elif is_auto and v_node is not None:
                                    inferred = self._infer_auto_type(v_node)
                                    if inferred:
                                        var_types[vname] = inferred
                                    else:
                                        init_call = self._extract_init_call_name(v_node)
                                        if init_call:
                                            var_init_calls[vname] = init_call
                        elif primary and ch.type in (
                            "identifier",
                            "pointer_declarator",
                            "reference_declarator",
                        ):
                            vname = self._leaf_identifier(ch)
                            if vname:
                                var_types[vname] = primary

            # Range-based for: `for (WsfPlatform* p : platforms)`
            elif ntype == "for_range_loop":
                type_node = node.child_by_field_name("type")
                decl_node = node.child_by_field_name("declarator")
                if type_node is not None and decl_node is not None:
                    raw_type = _clean_ws(_node_text(type_node, self.src))
                    primary = _extract_primary_type(raw_type)
                    vname = self._leaf_identifier(decl_node)
                    if primary and vname:
                        var_types[vname] = primary

            # Calls
            elif ntype == "call_expression":
                self._extract_call(node, scope_qual, enclosing_cpp_class, is_script_ctor)

            # Traverse children in source order
            for ch in reversed(node.children):
                if ch.is_named:
                    stack.append(ch)

    def _infer_auto_type(self, value_node: Any) -> str | None:
        raw = _node_text(value_node, self.src)
        m = _MAKE_UNIQUE_TYPE_RE.search(raw)
        if m:
            return _extract_primary_type(m.group(1))
        m2 = _NEW_TYPE_RE.search(raw)
        if m2:
            return _extract_primary_type(m2.group(1))
        return None

    def _extract_init_call_name(self, value_node: Any) -> str | None:
        if value_node.type == "call_expression":
            fn = value_node.child_by_field_name("function")
            if fn is not None:
                if fn.type == "identifier":
                    return _node_text(fn, self.src).strip()
                if fn.type == "qualified_identifier":
                    return _clean_ws(_node_text(fn, self.src))
                if fn.type == "field_expression":
                    fld = fn.child_by_field_name("field")
                    arg = fn.child_by_field_name("argument")
                    if fld is not None and arg is not None and arg.type == "this":
                        return _node_text(fld, self.src).strip()
        return None

    def _extract_call(
        self,
        call_node: Any,
        scope_qual: str,
        enclosing_cpp_class: str | None,
        is_script_ctor: bool,
    ) -> None:
        fn_node = call_node.child_by_field_name("function")
        args_node = call_node.child_by_field_name("arguments")
        if fn_node is None:
            return
        line = call_node.start_point[0] + 1
        fn_type = fn_node.type
        arg_count = sum(1 for ch in args_node.children if ch.is_named) if args_node is not None else -1

        # Check AFSIM WSF / UtScript registration calls before general call extraction
        self._check_afsim_registration_call(
            fn_node, args_node, scope_qual, enclosing_cpp_class, is_script_ctor, line
        )

        # Unwrap template_function: `make_unique<Foo>(...)`
        if fn_type == "template_function":
            inner = fn_node.child_by_field_name("name")
            if inner is not None:
                fn_node = inner
                fn_type = fn_node.type

        if fn_type == "identifier":
            name = _node_text(fn_node, self.src).strip()
            if name and name not in _UT_SCRIPT_ALL_MACROS:
                self.calls.append(
                    CppCallFact(
                        scope_qualname=scope_qual,
                        kind="name",
                        callee=name,
                        arg_count=arg_count,
                        line=line,
                    )
                )
        elif fn_type == "qualified_identifier":
            full = _clean_ws(_node_text(fn_node, self.src))
            # Handle template_function inside qualified_identifier (`ut::make_unique<T>`)
            if "<" in full:
                full = full.split("<", 1)[0].strip()
            if "::" in full:
                qual, meth = full.rsplit("::", 1)
                self.calls.append(
                    CppCallFact(
                        scope_qualname=scope_qual,
                        kind="qualified",
                        callee=full,
                        qualifier=qual.strip(),
                        method=meth.strip(),
                        arg_count=arg_count,
                        line=line,
                    )
                )
        elif fn_type == "field_expression":
            arg_node = fn_node.child_by_field_name("argument")
            field_node = fn_node.child_by_field_name("field")
            if field_node is None:
                return
            meth = _node_text(field_node, self.src).strip()
            if "<" in meth:
                meth = meth.split("<", 1)[0].strip()
            if not meth:
                return
            if arg_node is None:
                return
            if arg_node.type == "this":
                self.calls.append(
                    CppCallFact(
                        scope_qualname=scope_qual,
                        kind="this_method",
                        callee=f"this->{meth}",
                        receiver="this",
                        method=meth,
                        arg_count=arg_count,
                        line=line,
                    )
                )
            elif arg_node.type in ("identifier", "field_identifier"):
                recv = _node_text(arg_node, self.src).strip()
                self.calls.append(
                    CppCallFact(
                        scope_qualname=scope_qual,
                        kind="member",
                        callee=f"{recv}.{meth}",
                        receiver=recv,
                        method=meth,
                        arg_count=arg_count,
                        line=line,
                    )
                )
            elif arg_node.type == "field_expression":
                # Handle `this->mField->Method()` or `a.b.Method()` (extract last field if `this->mField`)
                inner_arg = arg_node.child_by_field_name("argument")
                inner_fld = arg_node.child_by_field_name("field")
                if inner_arg is not None and inner_arg.type == "this" and inner_fld is not None:
                    recv = _node_text(inner_fld, self.src).strip()
                    self.calls.append(
                        CppCallFact(
                            scope_qualname=scope_qual,
                            kind="member",
                            callee=f"this->{recv}->{meth}",
                            receiver=f"this->{recv}",
                            method=meth,
                            arg_count=arg_count,
                            line=line,
                        )
                    )
                else:
                    self.calls.append(
                        CppCallFact(
                            scope_qualname=scope_qual,
                            kind="member",
                            callee=f"<expr>.{meth}",
                            receiver=None,
                            method=meth,
                            arg_count=arg_count,
                            line=line,
                        )
                    )
            elif arg_node.type == "call_expression":
                # Handle chained call `GetPlatform()->GetMover()`
                inner_fn = arg_node.child_by_field_name("function")
                recv_call = None
                if inner_fn is not None:
                    if inner_fn.type == "identifier":
                        recv_call = _node_text(inner_fn, self.src).strip()
                    elif inner_fn.type == "qualified_identifier":
                        recv_call = _clean_ws(_node_text(inner_fn, self.src))
                    elif inner_fn.type == "field_expression":
                        i_arg = inner_fn.child_by_field_name("argument")
                        i_fld = inner_fn.child_by_field_name("field")
                        if i_arg is not None and i_arg.type == "this" and i_fld is not None:
                            recv_call = _node_text(i_fld, self.src).strip()
                if recv_call:
                    self.calls.append(
                        CppCallFact(
                            scope_qualname=scope_qual,
                            kind="chained_member",
                            callee=f"{recv_call}()->{meth}",
                            receiver_call=recv_call,
                            method=meth,
                            arg_count=arg_count,
                            line=line,
                        )
                    )
                else:
                    self.calls.append(
                        CppCallFact(
                            scope_qualname=scope_qual,
                            kind="member",
                            callee=f"<call>.{meth}",
                            receiver=None,
                            method=meth,
                            arg_count=arg_count,
                            line=line,
                        )
                    )
            else:
                self.calls.append(
                    CppCallFact(
                        scope_qualname=scope_qual,
                        kind="member",
                        callee=f"<expr>.{meth}",
                        receiver=None,
                        method=meth,
                        arg_count=arg_count,
                        line=line,
                    )
                )
        elif fn_type in ("parenthesized_expression", "subscript_expression", "pointer_expression"):
            callee_txt = _clean_ws(_node_text(fn_node, self.src))[:80]
            self.calls.append(
                CppCallFact(
                    scope_qualname=scope_qual,
                    kind="dynamic",
                    callee=callee_txt,
                    arg_count=arg_count,
                    line=line,
                )
            )

    def _check_afsim_registration_call(
        self,
        fn_node: Any,
        args_node: Any | None,
        scope_qual: str,
        enclosing_cpp_class: str | None,
        is_script_ctor: bool,
        line: int,
    ) -> None:
        if args_node is None:
            return
        # Determine short call name
        fn_name = ""
        if fn_node.type == "identifier":
            fn_name = _node_text(fn_node, self.src).strip()
        elif fn_node.type == "field_expression":
            fld = fn_node.child_by_field_name("field")
            if fld is not None:
                fn_name = _node_text(fld, self.src).strip()
        elif fn_node.type == "qualified_identifier":
            fn_name = _clean_ws(_node_text(fn_node, self.src)).rsplit("::", 1)[-1]
        elif fn_node.type == "template_function":
            inner = fn_node.child_by_field_name("name")
            if inner is not None:
                fn_name = _clean_ws(_node_text(inner, self.src)).rsplit("::", 1)[-1]

        if not fn_name:
            return

        arg_nodes = [ch for ch in args_node.children if ch.is_named]

        # 1. WSF type registrations: `AddCoreType("WSF_...", ut::make_unique<Concrete>(...))`
        #    or `Add("WSF_...", ut::make_unique<Concrete>(...))`
        if fn_name in ("AddCoreType", "Add") and len(arg_nodes) >= 2:
            first_str = _unquote_cpp_string(_node_text(arg_nodes[0], self.src))
            if first_str and _WSF_TYPE_TOKEN_RE.match(first_str):
                second_raw = _node_text(arg_nodes[1], self.src)
                concrete = None
                m = _MAKE_UNIQUE_TYPE_RE.search(second_raw)
                if m:
                    concrete = _extract_primary_type(m.group(1))
                else:
                    m2 = _NEW_TYPE_RE.search(second_raw)
                    if m2:
                        concrete = _extract_primary_type(m2.group(1))
                self.wsf_type_regs.append(
                    CppWsfTypeRegFact(
                        wsf_type=first_str,
                        concrete_class=concrete,
                        reg_fn=fn_name,
                        scope_qualname=scope_qual,
                        line=line,
                    )
                )

        # 2. `SetClassName("WsfPlatform")` inside UtScriptClass constructor
        elif fn_name == "SetClassName" and enclosing_cpp_class and arg_nodes:
            sname = _unquote_cpp_string(_node_text(arg_nodes[0], self.src))
            if sname:
                self.ut_script_classes.append(
                    CppUtScriptClassFact(
                        cpp_class=enclosing_cpp_class,
                        script_name=sname,
                        line=line,
                    )
                )

        # 3. `AddMethod(ut::make_unique<Commander_1>("Commander"))` / `AddStaticMethod(...)`
        elif fn_name in ("AddMethod", "AddStaticMethod") and is_script_ctor and enclosing_cpp_class and arg_nodes:
            arg0_raw = _node_text(arg_nodes[0], self.src)
            m_cls = _MAKE_UNIQUE_TYPE_RE.search(arg0_raw) or _NEW_TYPE_RE.search(arg0_raw)
            if m_cls:
                cpp_mid = m_cls.group(1).rsplit("::", 1)[-1]
                alias = _unquote_cpp_string(arg0_raw)
                if alias and alias != cpp_mid:
                    self.ut_script_aliases.append(
                        CppUtScriptAliasFact(
                            cpp_class=enclosing_cpp_class,
                            cpp_method_id=cpp_mid,
                            exposed_name=alias,
                            line=line,
                        )
                    )

        # 4. `ut::make_unique<WsfScriptTaskClass>("WsfTask", ...)`
        elif fn_name in ("make_unique", "make_shared") and arg_nodes:
            fn_raw = _node_text(fn_node, self.src)
            m_cls = _TEMPLATE_ARG_RE.search(fn_raw)
            if m_cls:
                cls_name = m_cls.group(1).rsplit("::", 1)[-1]
                if "Script" in cls_name and cls_name.endswith("Class"):
                    sname = _unquote_cpp_string(_node_text(arg_nodes[0], self.src))
                    if sname:
                        self.ut_script_classes.append(
                            CppUtScriptClassFact(
                                cpp_class=cls_name,
                                script_name=sname,
                                line=line,
                            )
                        )

    def _extract_class(
        self,
        cls_node: Any,
        ns_stack: list[str],
        parent_cls_qual: str | None,
        doc_raw: str | None,
        doc_line: int,
        outer_vis: str,
    ) -> None:
        body = cls_node.child_by_field_name("body")
        if body is None:
            # Forward declaration (`class WsfTrack;`) — record name for type resolution, no symbol node
            fwd_name_node = cls_node.child_by_field_name("name")
            if fwd_name_node is not None:
                fwd_raw = _clean_ws(_node_text(fwd_name_node, self.src)).split("<", 1)[0].strip()
                if fwd_raw:
                    # Scope forward declaration strictly to its enclosing namespace so a nested
                    # `namespace wkf::bm { struct Configuration; }` never pollutes global lookup.
                    self.forward_decls.add(self._qualify(ns_stack, fwd_raw))
            return

        name_node = cls_node.child_by_field_name("name")
        if name_node is None:
            return
        raw_name = _clean_ws(_node_text(name_node, self.src))
        if not raw_name or "<" in raw_name:
            raw_name = raw_name.split("<", 1)[0].strip()
        if not raw_name:
            return

        short_name = raw_name.rsplit("::", 1)[-1]
        if parent_cls_qual:
            qual = f"{parent_cls_qual}::{short_name}"
        elif "::" in raw_name:
            qual = raw_name
        else:
            qual = self._qualify(ns_stack, raw_name)

        in_anon = self._in_anon_ns(ns_stack)
        is_struct = cls_node.type == "struct_specifier"
        vis = outer_vis if parent_cls_qual else ("private" if in_anon else "public")
        is_pub = 1 if (vis == "public" and not in_anon) else 0

        # Base classes
        bases: list[str] = []
        for ch in cls_node.children:
            if ch.type == "base_class_clause":
                for bc in ch.children:
                    if bc.type in ("type_identifier", "qualified_identifier", "template_type"):
                        bt = _extract_primary_type(_node_text(bc, self.src))
                        if bt:
                            bases.append(bt)
                            self.type_refs.append(
                                CppTypeRefFact(
                                    scope_qualname=qual,
                                    name=bt,
                                    line=bc.start_point[0] + 1,
                                )
                            )

        sig_kw = "struct" if is_struct else "class"
        sig = f"{sig_kw} {qual}" + (f" : {', '.join(bases)}" if bases else "")

        # Walk class body members
        field_types: dict[str, str] = {}
        cur_vis = "public" if is_struct else "private"
        children = body.children
        for idx, ch in enumerate(children):
            ctype = ch.type
            if ctype == "access_specifier":
                spec_txt = _node_text(ch, self.src).strip().rstrip(":").strip()
                if spec_txt in ("public", "protected", "private"):
                    cur_vis = spec_txt
                continue
            if ctype in ("preproc_ifdef", "preproc_if", "preproc_else", "preproc_elif"):
                self._walk_class_body_list(ch.children, qual, ns_stack, cur_vis, field_types)
                continue
            self._handle_class_member(children, idx, qual, ns_stack, cur_vis, field_types)

        self.symbols.append(
            CppSymbolFact(
                qualname=qual,
                parent_qualname=parent_cls_qual,
                owner_class=parent_cls_qual,
                name=short_name,
                kind="class",
                line_start=cls_node.start_point[0] + 1,
                line_end=cls_node.end_point[0] + 1,
                signature=sig[:240],
                visibility=vis,
                is_public=is_pub,
                is_definition=True,
                in_anon_ns=in_anon,
                namespace=self._ns_prefix(ns_stack),
                bases=tuple(bases),
                field_types=field_types,
                doc_raw=doc_raw,
                doc_line=doc_line,
            )
        )

    def _walk_class_body_list(
        self,
        children: list[Any],
        cls_qual: str,
        ns_stack: list[str],
        cur_vis: str,
        field_types: dict[str, str],
    ) -> None:
        for idx, ch in enumerate(children):
            if ch.type == "access_specifier":
                spec_txt = _node_text(ch, self.src).strip().rstrip(":").strip()
                if spec_txt in ("public", "protected", "private"):
                    cur_vis = spec_txt
                continue
            if ch.type in ("preproc_ifdef", "preproc_if", "preproc_else", "preproc_elif"):
                self._walk_class_body_list(ch.children, cls_qual, ns_stack, cur_vis, field_types)
                continue
            self._handle_class_member(children, idx, cls_qual, ns_stack, cur_vis, field_types)

    def _handle_class_member(
        self,
        siblings: list[Any],
        idx: int,
        cls_qual: str,
        ns_stack: list[str],
        cur_vis: str,
        field_types: dict[str, str],
    ) -> None:
        node = siblings[idx]
        ntype = node.type

        if ntype == "template_declaration":
            inner = None
            for ch in node.children:
                if ch.type in (
                    "class_specifier",
                    "struct_specifier",
                    "function_definition",
                    "field_declaration",
                    "declaration",
                ):
                    inner = ch
                    break
            if inner is None:
                return
            doc_raw, doc_line = _leading_comment_for(siblings, idx, self.src)
            self._handle_class_member_node(inner, cls_qual, ns_stack, cur_vis, field_types, doc_raw, doc_line)
            return

        doc_raw, doc_line = _leading_comment_for(siblings, idx, self.src)
        self._handle_class_member_node(node, cls_qual, ns_stack, cur_vis, field_types, doc_raw, doc_line)

    def _handle_class_member_node(
        self,
        node: Any,
        cls_qual: str,
        ns_stack: list[str],
        cur_vis: str,
        field_types: dict[str, str],
        doc_raw: str | None,
        doc_line: int,
    ) -> None:
        ntype = node.type

        # Nested class / struct
        if ntype in ("class_specifier", "struct_specifier"):
            self._extract_class(node, ns_stack, cls_qual, doc_raw, doc_line, cur_vis)
            return

        # Nested class inside field_declaration (`class Inner { ... };`)
        if ntype == "field_declaration":
            type_node = node.child_by_field_name("type")
            if (
                type_node is not None
                and type_node.type in ("class_specifier", "struct_specifier")
                and type_node.child_by_field_name("body") is not None
            ):
                self._extract_class(type_node, ns_stack, cls_qual, doc_raw, doc_line, cur_vis)
                return

        # Inline method definition inside class body
        if ntype == "function_definition":
            self._extract_method_or_function(
                node,
                ns_stack=ns_stack,
                in_class_qual=cls_qual,
                visibility=cur_vis,
                is_definition=True,
                doc_raw=doc_raw,
                doc_line=doc_line,
            )
            return

        # Method declaration OR member field inside class body
        if ntype in ("field_declaration", "declaration"):
            has_fn_decl = self._contains_node_type(node, "function_declarator")
            if has_fn_decl:
                self._extract_method_or_function(
                    node,
                    ns_stack=ns_stack,
                    in_class_qual=cls_qual,
                    visibility=cur_vis,
                    is_definition=False,
                    doc_raw=doc_raw,
                    doc_line=doc_line,
                )
            else:
                # Member field: record `field_name -> primary_type`
                type_node = node.child_by_field_name("type")
                if type_node is not None:
                    raw_type = _clean_ws(_node_text(type_node, self.src))
                    primary = _extract_primary_type(raw_type)
                    if primary:
                        for ch in node.children:
                            if ch.type in (
                                "field_identifier",
                                "identifier",
                                "pointer_declarator",
                                "reference_declarator",
                                "array_declarator",
                                "init_declarator",
                            ):
                                fname = self._leaf_identifier(ch)
                                if fname:
                                    field_types[fname] = primary
                        self.type_refs.append(
                            CppTypeRefFact(
                                scope_qualname=cls_qual,
                                name=primary,
                                line=node.start_point[0] + 1,
                            )
                        )

    def _contains_node_type(self, node: Any, target_type: str) -> bool:
        for ch in node.children:
            if ch.type == target_type:
                return True
            if ch.type in (
                "pointer_declarator",
                "reference_declarator",
                "parenthesized_declarator",
                "init_declarator",
            ) and self._contains_node_type(ch, target_type):
                return True
        return False

    def _extract_method_or_function(
        self,
        node: Any,
        *,
        ns_stack: list[str],
        in_class_qual: str | None,
        visibility: str,
        is_definition: bool,
        doc_raw: str | None,
        doc_line: int,
    ) -> None:
        # Check deleted / defaulted / pure virtual / virtual / static
        is_virtual = False
        is_static = False
        is_deleted = False
        is_defaulted = False
        is_pure_virtual = False

        for ch in node.children:
            ct = ch.type
            if ct == "virtual":
                is_virtual = True
            elif ct == "storage_class_specifier":
                if _node_text(ch, self.src).strip() == "static":
                    is_static = True
            elif ct == "delete_method_clause":
                is_deleted = True
            elif ct == "default_method_clause":
                is_defaulted = True
            elif ct == "number_literal" and _node_text(ch, self.src).strip() == "0":
                is_pure_virtual = True

        # Also check raw tail for `= delete;` / `= default;` / `= 0;` on declarations
        if not is_definition:
            raw_tail = _node_text(node, self.src).rstrip().rstrip(";").rstrip()
            if raw_tail.endswith("= delete"):
                is_deleted = True
            elif raw_tail.endswith("= default"):
                is_defaulted = True
            elif raw_tail.endswith("= 0"):
                is_pure_virtual = True

        if is_deleted:
            return

        decl_node = node.child_by_field_name("declarator")
        if decl_node is None:
            return
        full_name, param_list, is_override, ok = self._extract_declarator_info(decl_node)
        if not ok or not full_name:
            return
        # Skip declaration macros parsed as function prototypes (`UT_DECLARE_SCRIPT_METHOD(Sensor);`)
        short_macro_check = full_name.rsplit("::", 1)[-1]
        if short_macro_check.startswith(("UT_DECLARE_", "WSF_DECLARE_", "Q_DECLARE_", "DEFINE_")):
            return

        type_node = node.child_by_field_name("type")
        ret_raw = _clean_ws(_node_text(type_node, self.src)) if type_node is not None else None
        ret_primary = _extract_primary_type(ret_raw)
        params = self._extract_params(param_list)
        is_const = self._has_const_qualifier(decl_node)
        in_anon = self._in_anon_ns(ns_stack)

        # Determine kind, owner_class, qualname, short_name
        owner_class: str | None = None
        parent_qual: str | None = None
        if in_class_qual is not None:
            owner_class = in_class_qual
            parent_qual = in_class_qual
            short_name = full_name.rsplit("::", 1)[-1]
            base_qual = f"{in_class_qual}::{short_name}"
            kind = "method"
            cls_short = in_class_qual.rsplit("::", 1)[-1]
            is_ctor_dtor = short_name in (cls_short, f"~{cls_short}")
            is_pub = 1 if (visibility == "public" and not in_anon) else 0
            # `= default` inside header is an effective definition
            if is_defaulted:
                is_definition = True
        elif "::" in full_name:
            # Out-of-line method definition `ClassName::Method` or `ns::ClassName::Method`
            prefix, short_name = full_name.rsplit("::", 1)
            owner_class = self._qualify(ns_stack, prefix)
            parent_qual = owner_class
            base_qual = f"{owner_class}::{short_name}"
            kind = "method"
            cls_short = owner_class.rsplit("::", 1)[-1]
            is_ctor_dtor = short_name in (cls_short, f"~{cls_short}")
            is_pub = 0 if in_anon else 1  # will be refined by header declaration in resolver
        else:
            short_name = full_name
            base_qual = self._qualify(ns_stack, short_name)
            kind = "function"
            is_ctor_dtor = False
            # Free function: public if in header and not static/anon; in .cpp default private until matched to header
            is_pub = 1 if (self.is_header and not is_static and not in_anon) else 0

        qual = self._unique_qualname(base_qual)
        sig = self._build_signature(
            ret_raw,
            short_name,
            param_list,
            is_virtual=is_virtual,
            is_override=is_override,
            is_pure_virtual=is_pure_virtual,
            is_const=is_const,
        )

        # Type references from params and return type
        if ret_primary:
            self.type_refs.append(
                CppTypeRefFact(scope_qualname=qual, name=ret_primary, line=node.start_point[0] + 1)
            )
        var_types: dict[str, str] = {}
        var_init_calls: dict[str, str] = {}
        for p in params:
            if p.primary_type:
                self.type_refs.append(CppTypeRefFact(scope_qualname=qual, name=p.primary_type, line=p.line))
                if p.name:
                    var_types[p.name] = p.primary_type

        # Walk body + field initializer list if present
        body = node.child_by_field_name("body")
        is_script_ctor = bool(
            is_ctor_dtor
            and owner_class is not None
            and "Script" in owner_class.rsplit("::", 1)[-1]
            and not short_name.startswith("~")
        )
        enclosing_cls_short = owner_class.rsplit("::", 1)[-1] if owner_class else None
        for ch in node.children:
            if ch.type == "field_initializer_list":
                self._collect_local_vars_and_calls(
                    ch, qual, var_types, var_init_calls, enclosing_cls_short, is_script_ctor
                )
        if body is not None:
            self._collect_local_vars_and_calls(
                body, qual, var_types, var_init_calls, enclosing_cls_short, is_script_ctor
            )

        self.symbols.append(
            CppSymbolFact(
                qualname=qual,
                parent_qualname=parent_qual,
                owner_class=owner_class,
                name=short_name,
                kind=kind,
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
                signature=sig,
                visibility=visibility,
                is_public=is_pub,
                is_definition=is_definition,
                is_virtual=is_virtual or is_override or is_pure_virtual,
                is_override=is_override,
                is_pure_virtual=is_pure_virtual,
                is_static=is_static,
                is_ctor_dtor=is_ctor_dtor,
                in_anon_ns=in_anon,
                namespace=self._ns_prefix(ns_stack),
                params=params,
                return_type=ret_primary,
                var_types=var_types,
                var_init_calls=var_init_calls,
                doc_raw=doc_raw,
                doc_line=doc_line,
            )
        )

    def _try_extract_ut_script_macro(
        self,
        siblings: list[Any],
        idx: int,
        ns_stack: list[str],
    ) -> int:
        """Handle `UT_DEFINE_SCRIPT_METHOD*(...) { ... }` macro definitions.

        Returns number of sibling nodes consumed (0 if not a script method macro).
        """
        node = siblings[idx]
        call_node = None
        if node.type == "expression_statement":
            for ch in node.children:
                if ch.type == "call_expression":
                    call_node = ch
                    break
        elif node.type == "call_expression":
            call_node = node
        if call_node is None:
            return 0

        fn_node = call_node.child_by_field_name("function")
        if fn_node is None or fn_node.type != "identifier":
            return 0
        macro_name = _node_text(fn_node, self.src).strip()
        if macro_name not in _UT_SCRIPT_ALL_MACROS:
            return 0

        args_node = call_node.child_by_field_name("arguments")
        if args_node is None:
            return 0
        args = [ch for ch in args_node.children if ch.is_named]
        if macro_name in _UT_SCRIPT_MACROS_6 and len(args) >= 6:
            cpp_class = _clean_ws(_node_text(args[0], self.src)).rsplit("::", 1)[-1]
            cpp_obj_type = _clean_ws(_node_text(args[1], self.src))
            method_id = _clean_ws(_node_text(args[2], self.src))
            arg_count_raw = _clean_ws(_node_text(args[3], self.src))
            ret_type = _unquote_cpp_string(_node_text(args[4], self.src)) or ""
            arg_types = _unquote_cpp_string(_node_text(args[5], self.src)) or ""
        elif macro_name in _UT_SCRIPT_MACROS_5 and len(args) >= 5:
            cpp_obj_type = _clean_ws(_node_text(args[0], self.src))
            cpp_class = cpp_obj_type.rsplit("::", 1)[-1]
            method_id = _clean_ws(_node_text(args[1], self.src))
            arg_count_raw = _clean_ws(_node_text(args[2], self.src))
            ret_type = _unquote_cpp_string(_node_text(args[3], self.src)) or ""
            arg_types = _unquote_cpp_string(_node_text(args[4], self.src)) or ""
        else:
            return 0

        try:
            arg_count = int(arg_count_raw)
        except ValueError:
            arg_count = 0

        # Check if immediately followed by a compound_statement body
        body_node = None
        consumed = 1
        if idx + 1 < len(siblings) and siblings[idx + 1].type == "compound_statement":
            body_node = siblings[idx + 1]
            consumed = 2

        line_start = node.start_point[0] + 1
        line_end = body_node.end_point[0] + 1 if body_node is not None else node.end_point[0] + 1
        doc_raw, doc_line = _leading_comment_for(siblings, idx, self.src)

        base_qual = f"{cpp_class}::{method_id}"
        qual = self._unique_qualname(base_qual)
        sig = f"UT_SCRIPT {ret_type} {method_id}({arg_types})".strip()

        obj_primary = _extract_primary_type(cpp_obj_type)
        var_types: dict[str, str] = {}
        var_init_calls: dict[str, str] = {}
        if obj_primary:
            var_types["aObjectPtr"] = obj_primary
            self.type_refs.append(CppTypeRefFact(scope_qualname=qual, name=obj_primary, line=line_start))
        var_types["aReturnVal"] = "UtScriptData"

        if body_node is not None:
            self._collect_local_vars_and_calls(
                body_node, qual, var_types, var_init_calls, cpp_class, False
            )

        self.symbols.append(
            CppSymbolFact(
                qualname=qual,
                parent_qualname=None,
                owner_class=None,
                name=method_id,
                kind="function",
                line_start=line_start,
                line_end=line_end,
                signature=sig[:240],
                visibility="public",
                is_public=1,
                is_definition=True,
                namespace=self._ns_prefix(ns_stack),
                var_types=var_types,
                var_init_calls=var_init_calls,
                doc_raw=doc_raw,
                doc_line=doc_line,
            )
        )
        self.ut_script_methods.append(
            CppUtScriptMethodFact(
                macro_name=macro_name,
                cpp_class=cpp_class,
                cpp_obj_type=cpp_obj_type,
                method_id=method_id,
                arg_count=arg_count,
                ret_type=ret_type,
                arg_types=arg_types,
                scope_qualname=qual,
                line=line_start,
            )
        )
        return consumed

    def walk_top_level(self, children: list[Any], ns_stack: list[str]) -> None:
        i = 0
        total = len(children)
        while i < total:
            node = children[i]
            ntype = node.type

            if ntype == "preproc_include":
                path_node = node.child_by_field_name("path")
                if path_node is not None:
                    raw_inc = _node_text(path_node, self.src).strip()
                    if raw_inc.startswith('"') and raw_inc.endswith('"'):
                        self.includes.append(
                            CppIncludeFact(target=raw_inc[1:-1], is_system=False, line=node.start_point[0] + 1)
                        )
                    elif raw_inc.startswith("<") and raw_inc.endswith(">"):
                        self.includes.append(
                            CppIncludeFact(target=raw_inc[1:-1], is_system=True, line=node.start_point[0] + 1)
                        )
                i += 1
                continue

            if ntype in ("preproc_ifdef", "preproc_if", "preproc_else", "preproc_elif"):
                self.walk_top_level(node.children, ns_stack)
                i += 1
                continue

            if ntype == "linkage_specification":
                body = node.child_by_field_name("body")
                if body is not None:
                    self.walk_top_level(body.children, ns_stack)
                i += 1
                continue

            if ntype == "namespace_definition":
                name_node = node.child_by_field_name("name")
                body = node.child_by_field_name("body")
                if body is not None:
                    ns_name = _clean_ws(_node_text(name_node, self.src)) if name_node is not None else ""
                    ns_stack.append(ns_name)
                    self.walk_top_level(body.children, ns_stack)
                    ns_stack.pop()
                i += 1
                continue

            # Check UT_DEFINE_SCRIPT_METHOD* macros
            if ntype in ("expression_statement", "call_expression"):
                consumed = self._try_extract_ut_script_macro(children, i, ns_stack)
                if consumed > 0:
                    i += consumed
                    continue

            doc_raw, doc_line = _leading_comment_for(children, i, self.src)

            if ntype == "template_declaration":
                inner = None
                for ch in node.children:
                    if ch.type in ("class_specifier", "struct_specifier", "function_definition", "declaration"):
                        inner = ch
                        break
                if inner is not None:
                    self._handle_top_node(inner, ns_stack, doc_raw, doc_line)
                i += 1
                continue

            self._handle_top_node(node, ns_stack, doc_raw, doc_line)
            i += 1

    def _handle_top_node(
        self,
        node: Any,
        ns_stack: list[str],
        doc_raw: str | None,
        doc_line: int,
    ) -> None:
        ntype = node.type

        if ntype in ("class_specifier", "struct_specifier"):
            self._extract_class(node, ns_stack, None, doc_raw, doc_line, "public")
            return

        if ntype == "function_definition":
            self._extract_method_or_function(
                node,
                ns_stack=ns_stack,
                in_class_qual=None,
                visibility="public",
                is_definition=True,
                doc_raw=doc_raw,
                doc_line=doc_line,
            )
            return

        if ntype == "declaration":
            type_node = node.child_by_field_name("type")
            if type_node is not None and type_node.type in ("class_specifier", "struct_specifier"):
                self._extract_class(type_node, ns_stack, None, doc_raw, doc_line, "public")
                return
            if self._contains_node_type(node, "function_declarator"):
                self._extract_method_or_function(
                    node,
                    ns_stack=ns_stack,
                    in_class_qual=None,
                    visibility="public",
                    is_definition=False,
                    doc_raw=doc_raw,
                    doc_line=doc_line,
                )
            return

        if ntype == "enum_specifier":
            body = node.child_by_field_name("body")
            name_node = node.child_by_field_name("name")
            if body is not None and name_node is not None:
                short_name = _clean_ws(_node_text(name_node, self.src)).rsplit("::", 1)[-1]
                qual = self._qualify(ns_stack, short_name)
                in_anon = self._in_anon_ns(ns_stack)
                self.symbols.append(
                    CppSymbolFact(
                        qualname=self._unique_qualname(qual),
                        parent_qualname=None,
                        owner_class=None,
                        name=short_name,
                        kind="type",
                        line_start=node.start_point[0] + 1,
                        line_end=node.end_point[0] + 1,
                        signature=f"enum {qual}",
                        visibility="private" if in_anon else "public",
                        is_public=0 if in_anon else 1,
                        is_definition=True,
                        in_anon_ns=in_anon,
                        namespace=self._ns_prefix(ns_stack),
                        doc_raw=doc_raw,
                        doc_line=doc_line,
                    )
                )
            return

        if ntype == "alias_declaration":
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                short_name = _clean_ws(_node_text(name_node, self.src))
                qual = self._qualify(ns_stack, short_name)
                in_anon = self._in_anon_ns(ns_stack)
                self.symbols.append(
                    CppSymbolFact(
                        qualname=self._unique_qualname(qual),
                        parent_qualname=None,
                        owner_class=None,
                        name=short_name,
                        kind="type",
                        line_start=node.start_point[0] + 1,
                        line_end=node.end_point[0] + 1,
                        signature=_clean_ws(_node_text(node, self.src))[:200],
                        visibility="private" if in_anon else "public",
                        is_public=0 if in_anon else 1,
                        is_definition=True,
                        in_anon_ns=in_anon,
                        namespace=self._ns_prefix(ns_stack),
                        doc_raw=doc_raw,
                        doc_line=doc_line,
                    )
                )


def extract_cpp_source(source: str, rel_path: str, sha: str) -> CppFileFacts:
    """Extract deterministic C/C++ AST facts from source text using tree-sitter-cpp."""
    is_hdr = is_cpp_header_path(rel_path)
    if not HAS_TREE_SITTER_CPP:
        return CppFileFacts(
            path=rel_path,
            sha=sha,
            is_header=is_hdr,
            parse_error="tree-sitter-cpp not installed (install codekeel[cpp])",
        )

    orig_bytes = source.encode("utf-8", errors="replace")
    clean_bytes = _preprocess_cpp_bytes(orig_bytes)
    parser = _get_parser()
    tree = parser.parse(clean_bytes)
    parse_error = _first_error(tree.root_node, orig_bytes)
    line_count = source.count("\n") + (1 if source and not source.endswith("\n") else 0)

    extractor = _CppExtractor(rel_path, clean_bytes, orig_bytes)
    extractor.walk_top_level(tree.root_node.children, [])

    return CppFileFacts(
        path=rel_path,
        sha=sha,
        lang="cpp",
        is_header=is_hdr,
        parse_error=parse_error,
        line_count=line_count,
        symbols=tuple(extractor.symbols),
        includes=tuple(extractor.includes),
        forward_decls=tuple(sorted(extractor.forward_decls)),
        calls=tuple(extractor.calls),
        type_refs=tuple(extractor.type_refs),
        wsf_type_regs=tuple(extractor.wsf_type_regs),
        ut_script_classes=tuple(extractor.ut_script_classes),
        ut_script_aliases=tuple(extractor.ut_script_aliases),
        ut_script_methods=tuple(extractor.ut_script_methods),
    )


def extract_cpp_file(abs_path: Path, rel_path: str, sha: str) -> CppFileFacts:
    """Read a C/C++ file from disk and extract AST facts (never raises on decode/IO errors)."""
    try:
        source = abs_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return CppFileFacts(
            path=rel_path,
            sha=sha,
            is_header=is_cpp_header_path(rel_path),
            parse_error=f"{exc.__class__.__name__}: {exc}",
        )
    return extract_cpp_source(source, rel_path, sha)
