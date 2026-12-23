"""Pure AST Python source extractor (never executes or imports analyzed code)."""

from __future__ import annotations

import ast
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from codekeel.extract.http import HttpFacts, extract_http_facts

_UNWRAPPABLE_TYPE_WRAPPERS: frozenset[str] = frozenset(
    {"Optional", "Annotated", "Final", "ClassVar", "Required", "NotRequired"}
)
_UNION_NAMES: frozenset[str] = frozenset({"Union"})
_CALLABLE_NAMES: frozenset[str] = frozenset({"Callable", "collections.abc.Callable", "typing.Callable"})
_ABSTRACT_BASES: frozenset[str] = frozenset({"Protocol", "ABC", "ABCMeta"})
_DECORATOR_REGISTRATION_METHODS: frozenset[str] = frozenset(
    {
        "add",
        "register",
        "subscribe",
        "on",
        "add_handler",
        "set_handler",
        "route",
        "get",
        "post",
        "put",
        "delete",
        "patch",
        "command",
        "tool",
    }
)
_CALL_REGISTRATION_METHODS: frozenset[str] = frozenset(
    {
        "add",
        "register",
        "register_tool",
        "subscribe",
        "on",
        "add_handler",
        "set_handler",
        "route",
        "add_route",
        "add_parser",
        "add_command",
    }
)
_ALIAS_CALL_METHODS: frozenset[str] = frozenset(
    {
        "add_parser",
        "add_command",
        "add_route",
        "register_tool",
        "register",
        "route",
        "command",
        "tool",
        "get",
        "post",
        "put",
        "delete",
        "patch",
    }
)
# `d.get("key", x)` is far more often a mapping lookup than a route, so these need a "/path" literal.
_HTTP_VERB_METHODS: frozenset[str] = frozenset({"get", "post", "put", "delete", "patch"})
_HANDLER_KWARGS: frozenset[str] = frozenset(
    {"handler", "fn", "func", "callback", "endpoint", "run", "setup", "action"}
)
_UPPER_CONST_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,}$")
_REG_TOKEN_RE = re.compile(r"^[A-Za-z0-9_./:{}-]{2,80}$")
_WRITE_SQL_RE = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE\s+[A-Za-z0-9_.\"`\[\]]+\s+SET|DELETE\s+FROM|REPLACE\s+INTO|"
    r"CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?(?:TABLE|INDEX|VIEW|TRIGGER)|"
    r"DROP\s+(?:TABLE|INDEX|VIEW|TRIGGER)|ALTER\s+TABLE)\b",
    re.IGNORECASE,
)
_READ_SQL_RE = re.compile(r"\bSELECT\b.+\bFROM\b", re.IGNORECASE | re.DOTALL)
# Bump whenever FileFacts content changes so cached per-file facts are re-extracted.
FACTS_VERSION = "8"


@dataclass(frozen=True)
class ParamFact:
    name: str
    annotation: str | None
    primary_type: str | None
    is_callable_type: bool
    line: int


@dataclass(frozen=True)
class VarBindingFact:
    var_name: str
    kind: str  # annotation | call_result | alias | callable | builtin | with_call | unknown
    expr: str
    line: int


@dataclass(frozen=True)
class AttrBindingFact:
    attr_name: str
    kind: str  # annotation (declared) | param_annotation | call_result | param_unannotated | name_ref | callable | unknown
    expr: str
    line: int


@dataclass(frozen=True)
class SymbolFact:
    qualname: str
    parent_qualname: str | None
    name: str
    kind: str  # class | function | method
    line_start: int
    line_end: int
    signature: str
    is_public: int
    is_async: bool = False
    decorators: tuple[str, ...] = ()
    is_abstract_or_protocol: bool = False
    bases: tuple[str, ...] = ()
    params: tuple[ParamFact, ...] = ()
    return_annotation: str | None = None
    return_primary_type: str | None = None
    doc_raw: str | None = None
    doc_line: int = 0
    class_attr_types: dict[str, str] = field(default_factory=dict)
    attr_bindings: tuple[AttrBindingFact, ...] = ()
    callable_attrs: tuple[str, ...] = ()
    var_bindings: tuple[VarBindingFact, ...] = ()
    local_names: tuple[str, ...] = ()
    detected_effects: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImportFact:
    scope_qualname: str | None
    module: str
    level: int
    name: str
    asname: str | None
    is_from: bool
    is_type_only: bool
    is_local: bool
    line: int
    is_script_only: bool = False  # under `if __name__ == "__main__":`, so importing the file skips it


@dataclass(frozen=True)
class CallFact:
    scope_qualname: str | None
    kind: str  # name | attr | super | call_attr | dynamic
    target: str
    receiver: str | None
    attr: str | None
    line: int
    arg_names: tuple[str, ...] = ()
    is_decorator_call: bool = False
    decorated_target: str | None = None


@dataclass(frozen=True)
class TypeRefFact:
    scope_qualname: str
    name: str
    line: int


@dataclass(frozen=True)
class RegistrationFact:
    scope_qualname: str | None
    container: str
    method: str
    target_expr: str
    line: int


@dataclass(frozen=True)
class ObjectHintFact:
    scope_qualname: str | None
    literal: str
    action: str  # read | write
    line: int


@dataclass(frozen=True)
class RegisteredAliasFact:
    scope_qualname: str | None
    target_expr: str | None
    alias: str
    kind: str  # decorator | call | dispatch | content (content = string held by a constant, not a registration)
    line: int


@dataclass(frozen=True)
class NameRefFact:
    scope_qualname: str | None
    expr: str
    line: int


@dataclass(frozen=True)
class FileFacts:
    path: str
    sha: str
    parse_error: str | None = None
    is_init: bool = False
    line_count: int = 0
    module_doc: str | None = None
    module_doc_line: int = 0
    has_all: bool = False
    all_names: tuple[str, ...] = ()
    symbols: tuple[SymbolFact, ...] = ()
    imports: tuple[ImportFact, ...] = ()
    calls: tuple[CallFact, ...] = ()
    type_refs: tuple[TypeRefFact, ...] = ()
    registrations: tuple[RegistrationFact, ...] = ()
    object_hints: tuple[ObjectHintFact, ...] = ()
    registered_aliases: tuple[RegisteredAliasFact, ...] = ()
    name_refs: tuple[NameRefFact, ...] = ()
    http: HttpFacts | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FileFacts:
        symbols = tuple(
            SymbolFact(
                qualname=s["qualname"],
                parent_qualname=s["parent_qualname"],
                name=s["name"],
                kind=s["kind"],
                line_start=s["line_start"],
                line_end=s["line_end"],
                signature=s["signature"],
                is_public=s["is_public"],
                is_async=s["is_async"],
                decorators=tuple(s["decorators"]),
                is_abstract_or_protocol=s["is_abstract_or_protocol"],
                bases=tuple(s["bases"]),
                params=tuple(ParamFact(**p) for p in s["params"]),
                return_annotation=s["return_annotation"],
                return_primary_type=s["return_primary_type"],
                doc_raw=s["doc_raw"],
                doc_line=s["doc_line"],
                class_attr_types=dict(s["class_attr_types"]),
                attr_bindings=tuple(AttrBindingFact(**ab) for ab in s["attr_bindings"]),
                callable_attrs=tuple(s["callable_attrs"]),
                var_bindings=tuple(VarBindingFact(**vb) for vb in s["var_bindings"]),
                local_names=tuple(s.get("local_names", ())),
                detected_effects=tuple(s.get("detected_effects", ())),
            )
            for s in data.get("symbols", ())
        )
        return cls(
            path=data["path"],
            sha=data["sha"],
            parse_error=data.get("parse_error"),
            is_init=bool(data.get("is_init", False)),
            line_count=int(data.get("line_count", 0)),
            module_doc=data.get("module_doc"),
            module_doc_line=int(data.get("module_doc_line", 0)),
            has_all=bool(data.get("has_all", False)),
            all_names=tuple(data.get("all_names", ())),
            symbols=symbols,
            imports=tuple(ImportFact(**imp) for imp in data.get("imports", ())),
            calls=tuple(
                CallFact(
                    scope_qualname=c["scope_qualname"],
                    kind=c["kind"],
                    target=c["target"],
                    receiver=c["receiver"],
                    attr=c["attr"],
                    line=c["line"],
                    arg_names=tuple(c.get("arg_names", ())),
                    is_decorator_call=bool(c.get("is_decorator_call", False)),
                    decorated_target=c.get("decorated_target"),
                )
                for c in data.get("calls", ())
            ),
            type_refs=tuple(TypeRefFact(**tr) for tr in data.get("type_refs", ())),
            registrations=tuple(RegistrationFact(**rg) for rg in data.get("registrations", ())),
            object_hints=tuple(ObjectHintFact(**oh) for oh in data.get("object_hints", ())),
            registered_aliases=tuple(
                RegisteredAliasFact(**ra) for ra in data.get("registered_aliases", ())
            ),
            name_refs=tuple(NameRefFact(**nr) for nr in data.get("name_refs", ())),
            http=HttpFacts.from_dict(data["http"]) if data.get("http") else None,
        )


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        if parent is not None:
            return f"{parent}.{node.attr}"
    return None


def _compact_unparse(node: ast.AST) -> str:
    return " ".join(ast.unparse(node).split())


def _unwrap_string_annotation(node: ast.expr) -> ast.expr:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            return ast.parse(node.value, mode="eval").body
        except SyntaxError:
            return node
    return node


def _is_none_expr(node: ast.expr) -> bool:
    return (isinstance(node, ast.Constant) and node.value is None) or (
        isinstance(node, ast.Name) and node.id == "None"
    )


def _is_callable_annotation(node: ast.expr | None) -> bool:
    if node is None:
        return False
    expr = _unwrap_string_annotation(node)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        sides = [s for s in (expr.left, expr.right) if not _is_none_expr(s)]
        return len(sides) == 1 and _is_callable_annotation(sides[0])
    if isinstance(expr, ast.Subscript):
        base = _dotted_name(expr.value)
        if base is None:
            return False
        short = base.rsplit(".", 1)[-1]
        if base in _CALLABLE_NAMES or short == "Callable":
            return True
        if short in _UNWRAPPABLE_TYPE_WRAPPERS:
            inner = expr.slice.elts[0] if isinstance(expr.slice, ast.Tuple) and expr.slice.elts else expr.slice
            return _is_callable_annotation(inner)
        if short in _UNION_NAMES and isinstance(expr.slice, ast.Tuple):
            non_none = [e for e in expr.slice.elts if not _is_none_expr(e)]
            return len(non_none) == 1 and _is_callable_annotation(non_none[0])
    dotted = _dotted_name(expr)
    return dotted is not None and (dotted in _CALLABLE_NAMES or dotted.rsplit(".", 1)[-1] == "Callable")


def _extract_primary_type(node: ast.expr | None) -> str | None:
    """Return the unwrapped concrete class expression for receiver type inference, or None.

    Unwraps Optional[T], T | None, Union[T, None], Annotated[T, ...], Final[T], ClassVar[T].
    Does NOT unwrap container types like list[T] or dict[K, T].
    """
    if node is None:
        return None
    expr = _unwrap_string_annotation(node)
    if _is_none_expr(expr):
        return None
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        members = _flatten_bitor(expr)
        non_none = [m for m in members if not _is_none_expr(m)]
        if len(non_none) == 1:
            return _extract_primary_type(non_none[0])
        return None
    if isinstance(expr, ast.Subscript):
        base = _dotted_name(expr.value)
        if base is None:
            return None
        short = base.rsplit(".", 1)[-1]
        if short in _UNWRAPPABLE_TYPE_WRAPPERS:
            inner = expr.slice.elts[0] if isinstance(expr.slice, ast.Tuple) and expr.slice.elts else expr.slice
            return _extract_primary_type(inner)
        if short in _UNION_NAMES and isinstance(expr.slice, ast.Tuple):
            non_none = [e for e in expr.slice.elts if not _is_none_expr(e)]
            if len(non_none) == 1:
                return _extract_primary_type(non_none[0])
            return None
        # `Registry[int]` is still a Registry instance; `list[T]`/`Iterator[T]` yield `list`/`Iterator`,
        # which the resolver treats as builtin/external, never as `T`.
        return base if short not in _UNION_NAMES else None
    return _dotted_name(expr)


def _flatten_bitor(node: ast.expr) -> list[ast.expr]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _flatten_bitor(node.left) + _flatten_bitor(node.right)
    return [node]


def _extract_type_tokens(node: ast.expr | None) -> list[str]:
    """Extract all type name tokens (including inside generics like list[Writer]) for use_type edges."""
    if node is None:
        return []
    expr = _unwrap_string_annotation(node)
    tokens: list[str] = []

    def _visit(cur: ast.expr) -> None:
        cur = _unwrap_string_annotation(cur)
        if isinstance(cur, ast.Name):
            tokens.append(cur.id)
        elif isinstance(cur, ast.Attribute):
            dotted = _dotted_name(cur)
            if dotted:
                tokens.append(dotted)
        elif isinstance(cur, ast.Subscript):
            _visit(cur.value)
            _visit(cur.slice)
        elif isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.BitOr):
            _visit(cur.left)
            _visit(cur.right)
        elif isinstance(cur, (ast.Tuple, ast.List)):
            for elt in cur.elts:
                _visit(elt)

    _visit(expr)
    return tokens


def _extract_doc(body: list[ast.stmt]) -> tuple[str | None, int]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[0].value.value, body[0].lineno
    return None, 0


def _is_type_checking_test(test: ast.expr) -> tuple[bool, bool]:
    """Return (is_tc_branch, negated) for `if TYPE_CHECKING:` or `if typing.TYPE_CHECKING:`."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner, _ = _is_type_checking_test(test.operand)
        return inner, True
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True, False
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True, False
    return False, False


def _script_only_lines(tree: ast.Module) -> set[int]:
    """Lines inside top-level `if __name__ == "__main__":` bodies."""
    lines: set[int] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.If) and ast.unparse(stmt.test) == "__name__ == '__main__'":
            lines.update(range(stmt.body[0].lineno, (stmt.body[-1].end_lineno or 0) + 1))
    return lines


def _format_func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    args_str = _compact_unparse(node.args)
    ret_str = f" -> {_compact_unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix}{node.name}({args_str}){ret_str}"


def _format_class_signature(node: ast.ClassDef) -> str:
    if node.bases:
        bases_str = ", ".join(_compact_unparse(b) for b in node.bases)
        return f"class {node.name}({bases_str})"
    return f"class {node.name}"


def _extract_all_names(tree: ast.Module) -> tuple[bool, tuple[str, ...]]:
    has_all = False
    names: list[str] = []

    def _collect_strings(expr: ast.expr) -> list[str]:
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return [
                elt.value
                for elt in expr.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
        return []

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    has_all = True
                    names = _collect_strings(stmt.value)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "__all__":
                has_all = True
                if stmt.value is not None:
                    names = _collect_strings(stmt.value)
        elif isinstance(stmt, ast.AugAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "__all__":
                has_all = True
                names.extend(_collect_strings(stmt.value))
        elif (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Attribute)
            and isinstance(stmt.value.func.value, ast.Name)
            and stmt.value.func.value.id == "__all__"
        ):
            if stmt.value.func.attr == "extend" and stmt.value.args:
                has_all = True
                names.extend(_collect_strings(stmt.value.args[0]))
            elif (
                stmt.value.func.attr == "append"
                and stmt.value.args
                and isinstance(stmt.value.args[0], ast.Constant)
                and isinstance(stmt.value.args[0].value, str)
            ):
                has_all = True
                names.append(stmt.value.args[0].value)

    return has_all, tuple(dict.fromkeys(names))


def _base_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Subscript):
        return _dotted_name(node.value)
    return _dotted_name(node)


def _is_super_call(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "super"


def _builtin_literal_kind(node: ast.expr) -> str | None:
    if isinstance(node, (ast.Dict, ast.DictComp)):
        return "dict"
    if isinstance(node, (ast.List, ast.ListComp)):
        return "list"
    if isinstance(node, (ast.Set, ast.SetComp)):
        return "set"
    if isinstance(node, ast.Tuple):
        return "tuple"
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return "str"
        if isinstance(node.value, bytes):
            return "bytes"
        if isinstance(node.value, (int, float, bool)):
            return type(node.value).__name__
    return None


def _scan_local_bindings(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[set[str], list[VarBindingFact]]:
    """Return (names bound in this function scope, binding sites whose type is never inferred).

    Plain `x = ...`, `x: T = ...` and `with ... as x` are typed elsewhere; every other binding
    (for/comprehension targets, unpacking, walrus, except/match captures, lambda args) is an
    "unknown" site so flow-insensitive typing never trusts a rebound name.
    """
    names: set[str] = set()
    declared_outer: set[str] = set()
    unknown: list[VarBindingFact] = []
    simple: set[int] = set()
    stack: list[ast.AST] = list(node.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, (ast.Global, ast.Nonlocal)):
            declared_outer.update(cur.names)
        elif isinstance(cur, ast.Assign):
            simple.update(id(t) for t in cur.targets if isinstance(t, ast.Name))
        elif isinstance(cur, (ast.AnnAssign, ast.AugAssign)) and isinstance(cur.target, ast.Name):
            simple.add(id(cur.target))
        elif isinstance(cur, (ast.With, ast.AsyncWith)):
            simple.update(id(i.optional_vars) for i in cur.items if isinstance(i.optional_vars, ast.Name))
        elif isinstance(cur, ast.Name) and isinstance(cur.ctx, (ast.Store, ast.Del)):
            names.add(cur.id)
            if id(cur) not in simple:
                unknown.append(VarBindingFact(cur.id, "unknown", "", cur.lineno))
        elif isinstance(cur, ast.Lambda):
            for arg in (*cur.args.posonlyargs, *cur.args.args, *cur.args.kwonlyargs, cur.args.vararg, cur.args.kwarg):
                if arg is not None:
                    names.add(arg.arg)
                    unknown.append(VarBindingFact(arg.arg, "unknown", "", cur.lineno))
        else:
            captured = getattr(cur, "name", None) if isinstance(cur, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) else None
            if isinstance(cur, ast.MatchMapping):
                captured = cur.rest
            if captured:
                names.add(captured)
                unknown.append(VarBindingFact(captured, "unknown", "", getattr(cur, "lineno", node.lineno)))
        stack.extend(ast.iter_child_nodes(cur))
    names -= declared_outer
    return names, [u for u in unknown if u.var_name not in declared_outer]


def _is_registration_literal(text: str) -> bool:
    """Return True if `text` looks like a command/tool/plugin/route identifier (not prose)."""
    if not text or len(text) < 2 or len(text) > 80:
        return False
    if "\n" in text or "\r" in text or "\t" in text or " " in text:
        return False
    return bool(_REG_TOKEN_RE.match(text))


def _is_registering_name(name: str) -> bool:
    return name.lower().lstrip("_").startswith("register") or name in ("command", "tool", "route")


def _first_str_arg(call: ast.Call, kwargs: tuple[str, ...]) -> str | None:
    """String literal passed first positionally, or else through one of `kwargs`."""
    if call.args:
        first = call.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    for kw in call.keywords:
        if kw.arg in kwargs and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return kw.value.value
    return None


def _is_module_const_name(name: str, all_set: set[str]) -> bool:
    if name in ("__all__", "TYPE_CHECKING") or (name.startswith("__") and name.endswith("__")):
        return False
    if _UPPER_CONST_RE.match(name):
        return True
    return name in all_set and not name.startswith("_")


def _extract_const_preview_and_aliases(
    name: str,
    ann: ast.expr | None,
    value: ast.expr | None,
) -> tuple[str, list[tuple[str, str | None]]]:
    """Build a compact signature preview and collect short string keys/literals for a const node."""
    aliases: list[tuple[str, str | None]] = []
    seen: set[tuple[str, str | None]] = set()

    def _add_alias(lit: str, handler: str | None) -> None:
        if len(aliases) >= 40:
            return
        if _is_registration_literal(lit):
            key = (lit, handler)
            if key not in seen:
                seen.add(key)
                aliases.append(key)

    preview_items: list[str] = []
    if isinstance(value, ast.Dict):
        for k, v in zip(value.keys, value.values, strict=False):
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                handler = _dotted_name(v) if isinstance(v, (ast.Name, ast.Attribute)) else None
                _add_alias(k.value, handler)
                if len(preview_items) < 10:
                    preview_items.append(repr(k.value))
                if isinstance(v, (ast.Tuple, ast.List, ast.Set)):
                    for elt in v.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            _add_alias(elt.value, None)
        rhs = "{" + ", ".join(preview_items) + (", ..." if len(value.keys) > len(preview_items) else "") + "}"
    elif isinstance(value, (ast.Tuple, ast.List, ast.Set)):
        for elt in value.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                _add_alias(elt.value, None)
                if len(preview_items) < 10:
                    preview_items.append(repr(elt.value))
            elif isinstance(elt, ast.Call):
                elt_handler = None
                for kw in elt.keywords:
                    if kw.arg in _HANDLER_KWARGS:
                        elt_handler = _dotted_name(kw.value)
                        break
                for kw in elt.keywords:
                    if kw.arg in ("name", "key", "id") and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        if elt_handler is None:
                            _add_alias(kw.value.value, None)
                        if len(preview_items) < 10:
                            preview_items.append(repr(kw.value.value))
        if preview_items:
            open_b, close_b = ("(", ")") if isinstance(value, ast.Tuple) else ("[", "]") if isinstance(value, ast.List) else ("{", "}")
            rhs = f"{open_b}{', '.join(preview_items)}{', ...' if len(value.elts) > len(preview_items) else ''}{close_b}"
        else:
            rhs = f"{type(value).__name__.lower()}({len(value.elts)})"
    elif isinstance(value, ast.Constant) and isinstance(value.value, str):
        _add_alias(value.value, None)
        raw = repr(value.value)
        rhs = raw if len(raw) <= 100 else raw[:97] + "..."
    elif value is not None:
        raw = _compact_unparse(value)
        rhs = raw if len(raw) <= 100 else raw[:97] + "..."
    else:
        rhs = ""

    ann_part = f": {_compact_unparse(ann)}" if ann is not None else ""
    if len(ann_part) > 60:
        ann_part = ann_part[:57] + "..."
    sig = f"{name}{ann_part} = {rhs}" if rhs else f"{name}{ann_part}"
    if len(sig) > 160:
        sig = sig[:157] + "..."
    return sig, aliases


class _ModuleExtractor:
    def __init__(self, rel_path: str, has_all: bool, all_names: tuple[str, ...]) -> None:
        self.rel_path = rel_path
        self.has_all = has_all
        self.all_set = set(all_names)
        self.symbols: list[SymbolFact] = []
        self.imports: list[ImportFact] = []
        self.calls: list[CallFact] = []
        self.type_refs: list[TypeRefFact] = []
        self.registrations: list[RegistrationFact] = []
        self.object_hints: list[ObjectHintFact] = []
        self.registered_aliases: list[RegisteredAliasFact] = []
        self.argparse_commands: dict[tuple[str | None, str], str | None] = {}
        self.name_refs: list[NameRefFact] = []

    def extract_module(self, tree: ast.Module) -> None:
        self._walk_stmts(
            tree.body,
            scope_qualname=None,
            enclosing_class=None,
            parent_is_public=True,
            in_type_checking=False,
            is_local=False,
            var_bindings=None,
            attr_bindings=None,
            callable_attrs=None,
            init_params=None,
            self_called_attrs=None,
            self_assigned_attrs=None,
        )

    def _walk_stmts(
        self,
        stmts: list[ast.stmt],
        *,
        scope_qualname: str | None,
        enclosing_class: str | None,
        parent_is_public: bool,
        in_type_checking: bool,
        is_local: bool,
        var_bindings: list[VarBindingFact] | None,
        attr_bindings: list[AttrBindingFact] | None,
        callable_attrs: set[str] | None,
        init_params: dict[str, ParamFact] | None,
        self_called_attrs: set[str] | None,
        self_assigned_attrs: set[str] | None,
    ) -> None:
        scope_has_write = self._detect_scope_write(stmts)
        for stmt in stmts:
            self._visit_stmt(
                stmt,
                scope_qualname=scope_qualname,
                enclosing_class=enclosing_class,
                parent_is_public=parent_is_public,
                in_type_checking=in_type_checking,
                is_local=is_local,
                var_bindings=var_bindings,
                attr_bindings=attr_bindings,
                callable_attrs=callable_attrs,
                init_params=init_params,
                self_called_attrs=self_called_attrs,
                self_assigned_attrs=self_assigned_attrs,
                scope_has_write=scope_has_write,
            )

    def _detect_scope_effects(self, stmts: list[ast.stmt]) -> tuple[str, ...]:
        """Detect static side-effect actions in a function/method body (without descending into nested defs)."""
        effects: set[str] = set()
        stack: list[ast.AST] = list(stmts)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if _WRITE_SQL_RE.search(node.value):
                    effects.add("write")
            elif isinstance(node, ast.Call):
                dotted = _dotted_name(node.func) or ""
                if isinstance(node.func, ast.Attribute):
                    leaf = node.func.attr
                elif isinstance(node.func, ast.Name):
                    leaf = node.func.id
                else:
                    leaf = ""
                recv_lower = dotted.rsplit(".", 1)[0].lower() if "." in dotted else ""
                if leaf in {"write_text", "write_bytes"}:
                    effects.add("file")
                elif leaf == "commit":
                    effects.add("write")
                elif dotted == "open":
                    mode_arg = node.args[1] if len(node.args) >= 2 else None
                    if mode_arg is None:
                        for kw in node.keywords:
                            if kw.arg == "mode":
                                mode_arg = kw.value
                                break
                    if (
                        isinstance(mode_arg, ast.Constant)
                        and isinstance(mode_arg.value, str)
                        and any(ch in mode_arg.value for ch in ("w", "a", "x", "+"))
                    ):
                        effects.add("file")
                elif (
                    (recv_lower == "subprocess" and leaf in {"run", "Popen", "call", "check_call", "check_output"})
                    or dotted in {"os.system", "os.popen"}
                    or leaf in {"create_subprocess_exec", "create_subprocess_shell"}
                ):
                    effects.add("process")
                elif leaf in {"post", "put", "delete", "patch"} and any(
                    tok in recv_lower for tok in ("http", "requests", "httpx", "client", "session", "aiohttp")
                ):
                    effects.add("http")
            stack.extend(ast.iter_child_nodes(node))
        return tuple(sorted(effects))

    def _detect_scope_write(self, stmts: list[ast.stmt]) -> bool:
        effs = self._detect_scope_effects(stmts)
        return "write" in effs or "file" in effs

    def _visit_stmt(
        self,
        stmt: ast.stmt,
        *,
        scope_qualname: str | None,
        enclosing_class: str | None,
        parent_is_public: bool,
        in_type_checking: bool,
        is_local: bool,
        var_bindings: list[VarBindingFact] | None,
        attr_bindings: list[AttrBindingFact] | None,
        callable_attrs: set[str] | None,
        init_params: dict[str, ParamFact] | None,
        self_called_attrs: set[str] | None,
        self_assigned_attrs: set[str] | None,
        scope_has_write: bool,
    ) -> None:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                self.imports.append(
                    ImportFact(
                        scope_qualname=scope_qualname,
                        module=alias.name,
                        level=0,
                        name=alias.name,
                        asname=alias.asname,
                        is_from=False,
                        is_type_only=in_type_checking,
                        is_local=is_local,
                        line=stmt.lineno,
                    )
                )
            return

        if isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            for alias in stmt.names:
                self.imports.append(
                    ImportFact(
                        scope_qualname=scope_qualname,
                        module=mod,
                        level=stmt.level,
                        name=alias.name,
                        asname=alias.asname,
                        is_from=True,
                        is_type_only=in_type_checking,
                        is_local=is_local,
                        line=stmt.lineno,
                    )
                )
            return

        if isinstance(stmt, ast.ClassDef):
            self._visit_class(
                stmt,
                scope_qualname=scope_qualname,
                parent_is_public=parent_is_public,
                in_type_checking=in_type_checking,
                is_local=is_local,
            )
            return

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._visit_function(
                stmt,
                scope_qualname=scope_qualname,
                enclosing_class=enclosing_class,
                parent_is_public=parent_is_public,
                in_type_checking=in_type_checking,
                is_local=is_local,
                attr_bindings=attr_bindings,
                callable_attrs=callable_attrs,
                self_called_attrs=self_called_attrs,
                self_assigned_attrs=self_assigned_attrs,
            )
            return

        if isinstance(stmt, ast.If):
            is_tc, negated = _is_type_checking_test(stmt.test)
            self._extract_expr_facts(
                stmt.test,
                scope_qualname=scope_qualname,
                self_called_attrs=self_called_attrs,
                scope_has_write=scope_has_write,
            )
            body_tc = in_type_checking or (is_tc and not negated)
            else_tc = in_type_checking or (is_tc and negated)
            for child in stmt.body:
                self._visit_stmt(
                    child,
                    scope_qualname=scope_qualname,
                    enclosing_class=enclosing_class,
                    parent_is_public=parent_is_public,
                    in_type_checking=body_tc,
                    is_local=is_local,
                    var_bindings=var_bindings,
                    attr_bindings=attr_bindings,
                    callable_attrs=callable_attrs,
                    init_params=init_params,
                    self_called_attrs=self_called_attrs,
                    self_assigned_attrs=self_assigned_attrs,
                    scope_has_write=scope_has_write,
                )
            for child in stmt.orelse:
                self._visit_stmt(
                    child,
                    scope_qualname=scope_qualname,
                    enclosing_class=enclosing_class,
                    parent_is_public=parent_is_public,
                    in_type_checking=else_tc,
                    is_local=is_local,
                    var_bindings=var_bindings,
                    attr_bindings=attr_bindings,
                    callable_attrs=callable_attrs,
                    init_params=init_params,
                    self_called_attrs=self_called_attrs,
                    self_assigned_attrs=self_assigned_attrs,
                    scope_has_write=scope_has_write,
                )
            return

        # Assignments for variable / self.attr type inference & module-level constants
        if isinstance(stmt, ast.AnnAssign):
            if (
                scope_qualname is None
                and not in_type_checking
                and not is_local
                and isinstance(stmt.target, ast.Name)
                and _is_module_const_name(stmt.target.id, self.all_set)
            ):
                self._record_module_const(stmt.target.id, stmt.annotation, stmt.value, stmt)
            self._handle_ann_assign(
                stmt,
                scope_qualname=scope_qualname,
                var_bindings=var_bindings,
                attr_bindings=attr_bindings,
                callable_attrs=callable_attrs,
                self_assigned_attrs=self_assigned_attrs,
            )
            if stmt.value is not None:
                self._extract_expr_facts(
                    stmt.value,
                    scope_qualname=scope_qualname,
                    self_called_attrs=self_called_attrs,
                    scope_has_write=scope_has_write,
                )
            return

        if isinstance(stmt, ast.Assign):
            if scope_qualname is None and not in_type_checking and not is_local:
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and _is_module_const_name(target.id, self.all_set):
                        self._record_module_const(target.id, None, stmt.value, stmt)
            self._record_argparse_command(stmt, scope_qualname)
            self._handle_assign(
                stmt,
                var_bindings=var_bindings,
                attr_bindings=attr_bindings,
                callable_attrs=callable_attrs,
                init_params=init_params,
                self_assigned_attrs=self_assigned_attrs,
            )
            for target in stmt.targets:
                self._extract_expr_facts(
                    target,
                    scope_qualname=scope_qualname,
                    self_called_attrs=self_called_attrs,
                    scope_has_write=scope_has_write,
                )
            self._extract_expr_facts(
                stmt.value,
                scope_qualname=scope_qualname,
                self_called_attrs=self_called_attrs,
                scope_has_write=scope_has_write,
            )
            return

        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self._extract_expr_facts(
                    item.context_expr,
                    scope_qualname=scope_qualname,
                    self_called_attrs=self_called_attrs,
                    scope_has_write=scope_has_write,
                )
                if var_bindings is not None and isinstance(item.optional_vars, ast.Name):
                    ctx = item.context_expr
                    ctx = ctx.value if isinstance(ctx, ast.Await) else ctx
                    callee = _dotted_name(ctx.func) if isinstance(ctx, ast.Call) else None
                    # `as` binds __enter__()'s result, not the context manager itself.
                    var_bindings.append(
                        VarBindingFact(item.optional_vars.id, "with_call" if callee else "unknown", callee or "", stmt.lineno)
                    )
            for child in stmt.body:
                self._visit_stmt(
                    child,
                    scope_qualname=scope_qualname,
                    enclosing_class=enclosing_class,
                    parent_is_public=parent_is_public,
                    in_type_checking=in_type_checking,
                    is_local=is_local,
                    var_bindings=var_bindings,
                    attr_bindings=attr_bindings,
                    callable_attrs=callable_attrs,
                    init_params=init_params,
                    self_called_attrs=self_called_attrs,
                    self_assigned_attrs=self_assigned_attrs,
                    scope_has_write=scope_has_write,
                )
            return

        # Compound statements containing nested statement lists
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            for expr_attr in ("iter", "test"):
                expr = getattr(stmt, expr_attr, None)
                if isinstance(expr, ast.expr):
                    self._extract_expr_facts(
                        expr,
                        scope_qualname=scope_qualname,
                        self_called_attrs=self_called_attrs,
                        scope_has_write=scope_has_write,
                    )
            for child in (*stmt.body, *stmt.orelse):
                self._visit_stmt(
                    child,
                    scope_qualname=scope_qualname,
                    enclosing_class=enclosing_class,
                    parent_is_public=parent_is_public,
                    in_type_checking=in_type_checking,
                    is_local=is_local,
                    var_bindings=var_bindings,
                    attr_bindings=attr_bindings,
                    callable_attrs=callable_attrs,
                    init_params=init_params,
                    self_called_attrs=self_called_attrs,
                    self_assigned_attrs=self_assigned_attrs,
                    scope_has_write=scope_has_write,
                )
            return

        if isinstance(stmt, (ast.Try, ast.TryStar)):
            for child in (*stmt.body, *stmt.orelse, *stmt.finalbody):
                self._visit_stmt(
                    child,
                    scope_qualname=scope_qualname,
                    enclosing_class=enclosing_class,
                    parent_is_public=parent_is_public,
                    in_type_checking=in_type_checking,
                    is_local=is_local,
                    var_bindings=var_bindings,
                    attr_bindings=attr_bindings,
                    callable_attrs=callable_attrs,
                    init_params=init_params,
                    self_called_attrs=self_called_attrs,
                    self_assigned_attrs=self_assigned_attrs,
                    scope_has_write=scope_has_write,
                )
            for handler in stmt.handlers:
                if handler.type is not None:
                    self._extract_expr_facts(
                        handler.type,
                        scope_qualname=scope_qualname,
                        self_called_attrs=self_called_attrs,
                        scope_has_write=scope_has_write,
                    )
                for child in handler.body:
                    self._visit_stmt(
                        child,
                        scope_qualname=scope_qualname,
                        enclosing_class=enclosing_class,
                        parent_is_public=parent_is_public,
                        in_type_checking=in_type_checking,
                        is_local=is_local,
                        var_bindings=var_bindings,
                        attr_bindings=attr_bindings,
                        callable_attrs=callable_attrs,
                        init_params=init_params,
                        self_called_attrs=self_called_attrs,
                        self_assigned_attrs=self_assigned_attrs,
                        scope_has_write=scope_has_write,
                    )
            return

        if isinstance(stmt, ast.Match):
            self._extract_expr_facts(
                stmt.subject,
                scope_qualname=scope_qualname,
                self_called_attrs=self_called_attrs,
                scope_has_write=scope_has_write,
            )
            for case in stmt.cases:
                if case.guard is not None:
                    self._extract_expr_facts(
                        case.guard,
                        scope_qualname=scope_qualname,
                        self_called_attrs=self_called_attrs,
                        scope_has_write=scope_has_write,
                    )
                for child in case.body:
                    self._visit_stmt(
                        child,
                        scope_qualname=scope_qualname,
                        enclosing_class=enclosing_class,
                        parent_is_public=parent_is_public,
                        in_type_checking=in_type_checking,
                        is_local=is_local,
                        var_bindings=var_bindings,
                        attr_bindings=attr_bindings,
                        callable_attrs=callable_attrs,
                        init_params=init_params,
                        self_called_attrs=self_called_attrs,
                        self_assigned_attrs=self_assigned_attrs,
                        scope_has_write=scope_has_write,
                    )
            return

        # Any other simple statement (Expr, Return, Raise, Assert, AugAssign, Delete, etc.)
        for child_node in ast.iter_child_nodes(stmt):
            if isinstance(child_node, ast.expr):
                self._extract_expr_facts(
                    child_node,
                    scope_qualname=scope_qualname,
                    self_called_attrs=self_called_attrs,
                    scope_has_write=scope_has_write,
                )

    def _visit_class(
        self,
        node: ast.ClassDef,
        *,
        scope_qualname: str | None,
        parent_is_public: bool,
        in_type_checking: bool,
        is_local: bool,
    ) -> None:
        qualname = f"{scope_qualname}.{node.name}" if scope_qualname else node.name
        if is_local:
            is_public = 0
        elif scope_qualname is None:
            is_public = (
                (1 if node.name in self.all_set else 0)
                if self.has_all
                else (0 if node.name.startswith("_") else 1)
            )
        else:
            is_public = 1 if (parent_is_public and not node.name.startswith("_")) else 0

        self._extract_decorators(node.decorator_list, scope_qualname=scope_qualname, target_qualname=qualname)

        bases: list[str] = []
        is_abstract = False
        for base in node.bases:
            bname = _base_name(base)
            if bname:
                bases.append(bname)
                if bname.rsplit(".", 1)[-1] in _ABSTRACT_BASES:
                    is_abstract = True
        for kw in node.keywords:
            if kw.arg == "metaclass":
                mname = _dotted_name(kw.value)
                if mname and mname.rsplit(".", 1)[-1] == "ABCMeta":
                    is_abstract = True

        # Check for @abstractmethod on any method in class body
        method_names: set[str] = set()
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                method_names.add(child.name)
                for dec in child.decorator_list:
                    dname = _dotted_name(dec)
                    if dname and dname.rsplit(".", 1)[-1] == "abstractmethod":
                        is_abstract = True

        class_attr_types: dict[str, str] = {}
        attr_bindings: list[AttrBindingFact] = []
        callable_attrs: set[str] = set()
        self_called_attrs: set[str] = set()
        self_assigned_attrs: set[str] = set()

        # Pre-scan class-body annotations so class attributes are recorded cleanly.
        for child in node.body:
            if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                attr = child.target.id
                for tok in _extract_type_tokens(child.annotation):
                    self.type_refs.append(TypeRefFact(scope_qualname=qualname, name=tok, line=child.lineno))
                if _is_callable_annotation(child.annotation):
                    callable_attrs.add(attr)
                else:
                    primary = _extract_primary_type(child.annotation)
                    if primary:
                        class_attr_types[attr] = primary
                    attr_bindings.append(
                        AttrBindingFact(attr_name=attr, kind="annotation", expr=primary or "", line=child.lineno)
                    )

        # Insert placeholder slot so parent class appears before its methods in self.symbols
        slot_index = len(self.symbols)
        self.symbols.append(
            SymbolFact(
                qualname=qualname,
                parent_qualname=scope_qualname,
                name=node.name,
                kind="class",
                line_start=node.lineno,
                line_end=node.end_lineno or node.lineno,
                signature=_format_class_signature(node),
                is_public=is_public,
            )
        )

        # Walk class body
        for child in node.body:
            if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                if child.value is not None:
                    self._extract_expr_facts(
                        child.value,
                        scope_qualname=qualname,
                        self_called_attrs=None,
                        scope_has_write=False,
                    )
                continue
            self._visit_stmt(
                child,
                scope_qualname=qualname,
                enclosing_class=qualname,
                parent_is_public=bool(is_public),
                in_type_checking=in_type_checking,
                is_local=is_local,
                var_bindings=None,
                attr_bindings=attr_bindings,
                callable_attrs=callable_attrs,
                init_params=None,
                self_called_attrs=self_called_attrs,
                self_assigned_attrs=self_assigned_attrs,
                scope_has_write=False,
            )

        # Any self.<attr>(...) directly invoked inside the class where <attr> is an assigned
        # instance attribute (not a method on the class) is a callable-stored field.
        for called_attr in self_called_attrs:
            if called_attr in self_assigned_attrs and called_attr not in method_names:
                callable_attrs.add(called_attr)

        doc_raw, doc_line = _extract_doc(node.body)
        self.symbols[slot_index] = SymbolFact(
            qualname=qualname,
            parent_qualname=scope_qualname,
            name=node.name,
            kind="class",
            line_start=node.lineno,
            line_end=node.end_lineno or node.lineno,
            signature=_format_class_signature(node),
            is_public=is_public,
            is_async=False,
            decorators=tuple(_compact_unparse(d) for d in node.decorator_list),
            is_abstract_or_protocol=is_abstract,
            bases=tuple(bases),
            doc_raw=doc_raw,
            doc_line=doc_line,
            class_attr_types=class_attr_types,
            attr_bindings=tuple(attr_bindings),
            callable_attrs=tuple(sorted(callable_attrs)),
        )

    def _visit_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        *,
        scope_qualname: str | None,
        enclosing_class: str | None,
        parent_is_public: bool,
        in_type_checking: bool,
        is_local: bool,
        attr_bindings: list[AttrBindingFact] | None,
        callable_attrs: set[str] | None,
        self_called_attrs: set[str] | None,
        self_assigned_attrs: set[str] | None,
    ) -> None:
        is_method = enclosing_class is not None and scope_qualname == enclosing_class
        qualname = f"{scope_qualname}.{node.name}" if scope_qualname else node.name
        kind = "method" if is_method else "function"

        if is_local and not is_method:
            is_public = 0
        elif is_method:
            if not parent_is_public:
                is_public = 0
            elif node.name == "__init__":
                is_public = 1
            elif node.name.startswith("_"):
                is_public = 0
            else:
                is_public = 1
        elif scope_qualname is None:
            is_public = (
                (1 if node.name in self.all_set else 0)
                if self.has_all
                else (0 if node.name.startswith("_") else 1)
            )
        else:
            is_public = 0

        self._extract_decorators(node.decorator_list, scope_qualname=scope_qualname, target_qualname=qualname)

        # Parameters and type annotations
        params: list[ParamFact] = []
        all_args: list[ast.arg] = [
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ]
        if node.args.vararg is not None:
            all_args.append(node.args.vararg)
        if node.args.kwarg is not None:
            all_args.append(node.args.kwarg)

        for arg in all_args:
            ann_str = _compact_unparse(arg.annotation) if arg.annotation is not None else None
            primary = _extract_primary_type(arg.annotation)
            is_cb = _is_callable_annotation(arg.annotation)
            params.append(
                ParamFact(
                    name=arg.arg,
                    annotation=ann_str,
                    primary_type=primary,
                    is_callable_type=is_cb,
                    line=arg.lineno,
                )
            )
            if arg.annotation is not None:
                for tok in _extract_type_tokens(arg.annotation):
                    self.type_refs.append(TypeRefFact(scope_qualname=qualname, name=tok, line=arg.lineno))

        ret_ann = _compact_unparse(node.returns) if node.returns is not None else None
        ret_primary = _extract_primary_type(node.returns)
        if node.returns is not None:
            for tok in _extract_type_tokens(node.returns):
                self.type_refs.append(TypeRefFact(scope_qualname=qualname, name=tok, line=node.lineno))

        # Default argument expressions execute in the enclosing scope
        for default_expr in (*node.args.defaults, *node.args.kw_defaults):
            if default_expr is not None:
                self._extract_expr_facts(
                    default_expr,
                    scope_qualname=scope_qualname,
                    self_called_attrs=None,
                    scope_has_write=False,
                )

        doc_raw, doc_line = _extract_doc(node.body)
        var_bindings: list[VarBindingFact] = []
        init_param_map = (
            {p.name: p for p in params}
            if is_method and node.name in ("__init__", "__post_init__")
            else None
        )

        slot_index = len(self.symbols)
        self.symbols.append(
            SymbolFact(
                qualname=qualname,
                parent_qualname=scope_qualname,
                name=node.name,
                kind=kind,
                line_start=node.lineno,
                line_end=node.end_lineno or node.lineno,
                signature=_format_func_signature(node),
                is_public=is_public,
            )
        )

        self._walk_stmts(
            node.body,
            scope_qualname=qualname,
            enclosing_class=enclosing_class if is_method else None,
            parent_is_public=False,
            in_type_checking=in_type_checking,
            is_local=True,
            var_bindings=var_bindings,
            attr_bindings=attr_bindings if is_method else None,
            callable_attrs=callable_attrs if is_method else None,
            init_params=init_param_map,
            self_called_attrs=self_called_attrs if is_method else None,
            self_assigned_attrs=self_assigned_attrs if is_method else None,
        )

        local_names, unknown_sites = _scan_local_bindings(node)
        detected_effects = self._detect_scope_effects(node.body)
        self.symbols[slot_index] = SymbolFact(
            qualname=qualname,
            parent_qualname=scope_qualname,
            name=node.name,
            kind=kind,
            line_start=node.lineno,
            line_end=node.end_lineno or node.lineno,
            signature=_format_func_signature(node),
            is_public=is_public,
            is_async=isinstance(node, ast.AsyncFunctionDef),
            decorators=tuple(_compact_unparse(d) for d in node.decorator_list),
            params=tuple(params),
            return_annotation=ret_ann,
            return_primary_type=ret_primary,
            doc_raw=doc_raw,
            doc_line=doc_line,
            var_bindings=tuple(var_bindings) + tuple(unknown_sites),
            local_names=tuple(sorted(local_names)),
            detected_effects=detected_effects,
        )

    def _record_module_const(
        self,
        name: str,
        ann: ast.expr | None,
        value: ast.expr | None,
        stmt: ast.stmt,
    ) -> None:
        is_public = (
            (1 if name in self.all_set else 0)
            if self.has_all
            else (0 if name.startswith("_") else 1)
        )
        sig, aliases = _extract_const_preview_and_aliases(name, ann, value)
        self.symbols.append(
            SymbolFact(
                qualname=name,
                parent_qualname=None,
                name=name,
                kind="const",
                line_start=stmt.lineno,
                line_end=stmt.end_lineno or stmt.lineno,
                signature=sig,
                is_public=is_public,
            )
        )
        for lit, handler in aliases:
            self.registered_aliases.append(RegisteredAliasFact(name, name, lit, "content", stmt.lineno))
            if handler:
                self.registered_aliases.append(RegisteredAliasFact(None, handler, lit, "dispatch", stmt.lineno))

    def _extract_decorators(
        self,
        decorators: list[ast.expr],
        *,
        scope_qualname: str | None,
        target_qualname: str,
    ) -> None:
        for dec in decorators:
            if isinstance(dec, ast.Call):
                self._record_call(
                    dec,
                    scope_qualname=scope_qualname,
                    self_called_attrs=None,
                    is_decorator_call=True,
                    decorated_target=target_qualname,
                )
                if isinstance(dec.func, ast.Attribute):
                    container = _dotted_name(dec.func.value)
                    if container and dec.func.attr in _DECORATOR_REGISTRATION_METHODS:
                        self.registrations.append(
                            RegistrationFact(
                                scope_qualname=scope_qualname,
                                container=container,
                                method=dec.func.attr,
                                target_expr=target_qualname,
                                line=dec.lineno,
                            )
                        )
                    if dec.func.attr in _DECORATOR_REGISTRATION_METHODS or _is_registering_name(dec.func.attr):
                        self._record_decorator_alias(dec, scope_qualname, target_qualname)
                elif isinstance(dec.func, ast.Name) and _is_registering_name(dec.func.id):
                    self._record_decorator_alias(dec, scope_qualname, target_qualname)
            elif isinstance(dec, ast.Attribute):
                container = _dotted_name(dec.value)
                if container and dec.attr in _DECORATOR_REGISTRATION_METHODS:
                    self.registrations.append(
                        RegistrationFact(
                            scope_qualname=scope_qualname,
                            container=container,
                            method=dec.attr,
                            target_expr=target_qualname,
                            line=dec.lineno,
                        )
                    )

    def _record_decorator_alias(self, dec: ast.Call, scope_qualname: str | None, target_qualname: str) -> None:
        lit = _first_str_arg(dec, ("name", "path"))
        if lit and _is_registration_literal(lit):
            self.registered_aliases.append(
                RegisteredAliasFact(scope_qualname, target_qualname, lit, "decorator", dec.lineno)
            )

    def _record_argparse_command(self, stmt: ast.Assign, scope_qualname: str | None) -> None:
        """Remember `x = sub.add_parser("cmd")` so a later `x.set_defaults(func=h)` can name `h`."""
        call = stmt.value
        is_parser = (
            isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "add_parser"
        )
        for target in stmt.targets:
            if isinstance(target, ast.Name):
                lit = _first_str_arg(call, ()) if is_parser else None
                self.argparse_commands[(scope_qualname, target.id)] = lit

    def _handle_ann_assign(
        self,
        stmt: ast.AnnAssign,
        *,
        scope_qualname: str | None,
        var_bindings: list[VarBindingFact] | None,
        attr_bindings: list[AttrBindingFact] | None,
        callable_attrs: set[str] | None,
        self_assigned_attrs: set[str] | None,
    ) -> None:
        if scope_qualname is not None:
            for tok in _extract_type_tokens(stmt.annotation):
                self.type_refs.append(TypeRefFact(scope_qualname=scope_qualname, name=tok, line=stmt.lineno))

        if isinstance(stmt.target, ast.Name) and var_bindings is not None:
            if _is_callable_annotation(stmt.annotation):
                var_bindings.append(
                    VarBindingFact(stmt.target.id, "callable", _compact_unparse(stmt.annotation), stmt.lineno)
                )
            else:
                # The declared type is authoritative even when it is a union/generic we cannot narrow;
                # then `expr` keeps the raw annotation (e.g. `dict[str, Any]`) for builtin detection.
                primary = _extract_primary_type(stmt.annotation)
                expr = primary or _compact_unparse(stmt.annotation)
                var_bindings.append(VarBindingFact(stmt.target.id, "annotation", expr, stmt.lineno))
        elif (
            isinstance(stmt.target, ast.Attribute)
            and isinstance(stmt.target.value, ast.Name)
            and stmt.target.value.id == "self"
        ):
            attr = stmt.target.attr
            if self_assigned_attrs is not None:
                self_assigned_attrs.add(attr)
            if _is_callable_annotation(stmt.annotation):
                if callable_attrs is not None:
                    callable_attrs.add(attr)
            else:
                primary = _extract_primary_type(stmt.annotation)
                if attr_bindings is not None:
                    attr_bindings.append(AttrBindingFact(attr, "annotation", primary or "", stmt.lineno))

    def _handle_assign(
        self,
        stmt: ast.Assign,
        *,
        var_bindings: list[VarBindingFact] | None,
        attr_bindings: list[AttrBindingFact] | None,
        callable_attrs: set[str] | None,
        init_params: dict[str, ParamFact] | None,
        self_assigned_attrs: set[str] | None,
    ) -> None:
        for target in stmt.targets:
            if isinstance(target, ast.Name) and var_bindings is not None:
                self._record_var_from_expr(target.id, stmt.value, stmt.lineno, var_bindings)
            elif (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
            ):
                attr = target.attr
                if self_assigned_attrs is not None:
                    self_assigned_attrs.add(attr)
                self._record_self_attr_from_expr(
                    attr,
                    stmt.value,
                    stmt.lineno,
                    attr_bindings=attr_bindings,
                    callable_attrs=callable_attrs,
                    init_params=init_params,
                )
            elif isinstance(target, (ast.Tuple, ast.List)) and attr_bindings is not None:
                for elt in ast.walk(target):
                    if (
                        isinstance(elt, ast.Attribute)
                        and isinstance(elt.value, ast.Name)
                        and elt.value.id == "self"
                    ):
                        attr_bindings.append(AttrBindingFact(elt.attr, "unknown", "", stmt.lineno))

    def _record_var_from_expr(
        self,
        var_name: str,
        value: ast.expr,
        line: int,
        var_bindings: list[VarBindingFact],
    ) -> None:
        expr = value.value if isinstance(value, ast.Await) else value
        if isinstance(expr, ast.Lambda):
            var_bindings.append(VarBindingFact(var_name, "callable", "lambda", line))
            return
        if isinstance(expr, ast.Call):
            callee = _dotted_name(expr.func)
            if callee:
                var_bindings.append(VarBindingFact(var_name, "call_result", callee, line))
                return
        elif isinstance(expr, (ast.Name, ast.Attribute)):
            dotted = _dotted_name(expr)
            if dotted:
                var_bindings.append(VarBindingFact(var_name, "alias", dotted, line))
                return
        else:
            bkind = _builtin_literal_kind(expr)
            if bkind:
                var_bindings.append(VarBindingFact(var_name, "builtin", bkind, line))
                return
        if not _is_none_expr(expr):
            # Subscript, IfExp, BoolOp, `f()()`...: a binding whose type is unknown.
            var_bindings.append(VarBindingFact(var_name, "unknown", "", line))

    def _record_self_attr_from_expr(
        self,
        attr: str,
        value: ast.expr,
        line: int,
        *,
        attr_bindings: list[AttrBindingFact] | None,
        callable_attrs: set[str] | None,
        init_params: dict[str, ParamFact] | None,
    ) -> None:
        expr = value.value if isinstance(value, ast.Await) else value
        if isinstance(expr, ast.Lambda):
            if callable_attrs is not None:
                callable_attrs.add(attr)
            if attr_bindings is not None:
                attr_bindings.append(AttrBindingFact(attr, "callable", "lambda", line))
            return

        if isinstance(expr, ast.Call):
            callee = _dotted_name(expr.func)
            if attr_bindings is not None:
                attr_bindings.append(AttrBindingFact(attr, "call_result" if callee else "unknown", callee or "", line))
            return

        if isinstance(expr, ast.Name):
            if init_params is not None and expr.id in init_params:
                param = init_params[expr.id]
                if param.is_callable_type:
                    if callable_attrs is not None:
                        callable_attrs.add(attr)
                    if attr_bindings is not None:
                        attr_bindings.append(AttrBindingFact(attr, "callable", param.name, line))
                elif param.primary_type and attr_bindings is not None:
                    attr_bindings.append(AttrBindingFact(attr, "param_annotation", param.primary_type, line))
                elif attr_bindings is not None:
                    attr_bindings.append(AttrBindingFact(attr, "param_unannotated", param.name, line))
            elif attr_bindings is not None:
                attr_bindings.append(AttrBindingFact(attr, "name_ref", expr.id, line))
            return

        if isinstance(expr, ast.Attribute):
            dotted = _dotted_name(expr)
            if dotted and attr_bindings is not None:
                attr_bindings.append(AttrBindingFact(attr, "name_ref", dotted, line))
                return
        if attr_bindings is not None and not _is_none_expr(expr):
            # BoolOp, IfExp, Subscript, literals...: the field's type is unknown from here on.
            attr_bindings.append(AttrBindingFact(attr, "unknown", "", line))

    def _extract_expr_facts(
        self,
        expr: ast.expr,
        *,
        scope_qualname: str | None,
        self_called_attrs: set[str] | None,
        scope_has_write: bool,
    ) -> None:
        # Walk expression tree without descending into nested lambdas' bodies as separate scopes
        stack: list[ast.AST] = [expr]
        while stack:
            cur = stack.pop()
            if isinstance(cur, ast.Call):
                self._record_call(
                    cur,
                    scope_qualname=scope_qualname,
                    self_called_attrs=self_called_attrs,
                    is_decorator_call=False,
                    decorated_target=None,
                )
            elif isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load):
                if _UPPER_CONST_RE.match(cur.id):
                    self.name_refs.append(NameRefFact(scope_qualname, cur.id, cur.lineno))
            elif isinstance(cur, ast.Attribute) and isinstance(cur.ctx, ast.Load):
                if _UPPER_CONST_RE.match(cur.attr):
                    dotted = _dotted_name(cur)
                    if dotted:
                        self.name_refs.append(NameRefFact(scope_qualname, dotted, cur.lineno))
            elif isinstance(cur, ast.Dict):
                # Possible dispatch table; the resolver keeps only values that name a repo callable or class.
                for k, v in zip(cur.keys, cur.values, strict=False):
                    if (
                        isinstance(k, ast.Constant)
                        and isinstance(k.value, str)
                        and _is_registration_literal(k.value)
                        and isinstance(v, (ast.Name, ast.Attribute))
                    ):
                        handler = _dotted_name(v)
                        if handler and not _UPPER_CONST_RE.match(handler.rsplit(".", 1)[-1]):
                            self.registered_aliases.append(
                                RegisteredAliasFact(
                                    scope_qualname=scope_qualname,
                                    target_expr=handler,
                                    alias=k.value,
                                    kind="dispatch",
                                    line=cur.lineno,
                                )
                            )
            elif isinstance(cur, ast.Constant) and isinstance(cur.value, str):
                text = cur.value
                if text and len(text) <= 128 and "\n" not in text:
                    action = "write" if scope_has_write else "read"
                    self.object_hints.append(
                        ObjectHintFact(
                            scope_qualname=scope_qualname,
                            literal=text,
                            action=action,
                            line=cur.lineno,
                        )
                    )
            stack.extend(ast.iter_child_nodes(cur))

    def _record_call(
        self,
        node: ast.Call,
        *,
        scope_qualname: str | None,
        self_called_attrs: set[str] | None,
        is_decorator_call: bool,
        decorated_target: str | None,
    ) -> None:
        arg_names: list[str] = []
        handlers: list[str] = []
        for arg in node.args:
            d = _dotted_name(arg)
            if d:
                arg_names.append(d)
        for kw in node.keywords:
            d = _dotted_name(kw.value)
            if d:
                arg_names.append(d)
                if kw.arg in _HANDLER_KWARGS:
                    handlers.append(d)

        # Extract string-keyed registration aliases from general Python registration calls
        # (add_parser, add_command, register_tool, Route, ToolSpec(name=...), Plugin(name=...)).
        if not is_decorator_call:
            callee_short = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else (node.func.id if isinstance(node.func, ast.Name) else "")
            )
            is_alias_call = callee_short in _ALIAS_CALL_METHODS or callee_short in ("Route", "WebSocketRoute")
            reg_lit: str | None = None
            if is_alias_call:
                reg_lit = _first_str_arg(node, ())
                # add_command("x", build_parser, run): both callables belong to "x"; the caller picks.
                handlers += [d for arg in node.args[1:] if (d := _dotted_name(arg))]
            if reg_lit is None and callee_short and (
                callee_short[0].isupper()
                or is_alias_call
                or any(
                    w in callee_short.lower()
                    for w in ("tool", "plugin", "command", "route", "register", "spec", "parser")
                )
            ):
                for kw in node.keywords:
                    if (
                        kw.arg in ("name", "path", "command")
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                    ):
                        reg_lit = kw.value.value
                        break
            if callee_short == "set_defaults" and isinstance(node.func, ast.Attribute):
                parser_name = _dotted_name(node.func.value) or ""
                reg_lit = self.argparse_commands.get((scope_qualname, parser_name))
            if callee_short in _HTTP_VERB_METHODS and not (reg_lit or "").startswith("/"):
                reg_lit = None
            if reg_lit and _is_registration_literal(reg_lit):
                self.registered_aliases.extend(
                    RegisteredAliasFact(scope_qualname, handler, reg_lit, "call", node.lineno) for handler in handlers
                )
                if is_alias_call and callee_short not in _HTTP_VERB_METHODS and scope_qualname:
                    # Without a resolvable handler the name still helps to find where it is wired up.
                    self.registered_aliases.append(
                        RegisteredAliasFact(scope_qualname, scope_qualname, reg_lit, "content", node.lineno)
                    )

        func = node.func
        if isinstance(func, ast.Name):
            self.calls.append(
                CallFact(
                    scope_qualname=scope_qualname,
                    kind="name",
                    target=func.id,
                    receiver=None,
                    attr=None,
                    line=node.lineno,
                    arg_names=tuple(arg_names),
                    is_decorator_call=is_decorator_call,
                    decorated_target=decorated_target,
                )
            )
            return

        if isinstance(func, ast.Attribute):
            if _is_super_call(func.value):
                self.calls.append(
                    CallFact(
                        scope_qualname=scope_qualname,
                        kind="super",
                        target=f"super().{func.attr}",
                        receiver="super",
                        attr=func.attr,
                        line=node.lineno,
                        arg_names=tuple(arg_names),
                        is_decorator_call=is_decorator_call,
                        decorated_target=decorated_target,
                    )
                )
                return

            receiver = _dotted_name(func.value)
            if receiver is not None:
                if receiver == "self" and self_called_attrs is not None:
                    self_called_attrs.add(func.attr)
                self.calls.append(
                    CallFact(
                        scope_qualname=scope_qualname,
                        kind="attr",
                        target=f"{receiver}.{func.attr}",
                        receiver=receiver,
                        attr=func.attr,
                        line=node.lineno,
                        arg_names=tuple(arg_names),
                        is_decorator_call=is_decorator_call,
                        decorated_target=decorated_target,
                    )
                )
                if not is_decorator_call and func.attr in _CALL_REGISTRATION_METHODS and arg_names:
                    for arg_expr in arg_names:
                        self.registrations.append(
                            RegistrationFact(
                                scope_qualname=scope_qualname,
                                container=receiver,
                                method=func.attr,
                                target_expr=arg_expr,
                                line=node.lineno,
                            )
                        )
                return

            if isinstance(func.value, ast.Call):
                inner_callee = _dotted_name(func.value.func)
                if inner_callee is not None:
                    self.calls.append(
                        CallFact(
                            scope_qualname=scope_qualname,
                            kind="call_attr",
                            target=f"{inner_callee}().{func.attr}",
                            receiver=inner_callee,
                            attr=func.attr,
                            line=node.lineno,
                            arg_names=tuple(arg_names),
                            is_decorator_call=is_decorator_call,
                            decorated_target=decorated_target,
                        )
                    )
                    return

            self.calls.append(
                CallFact(
                    scope_qualname=scope_qualname,
                    kind="attr",
                    target=f"<expr>.{func.attr}",
                    receiver=None,
                    attr=func.attr,
                    line=node.lineno,
                    arg_names=tuple(arg_names),
                    is_decorator_call=is_decorator_call,
                    decorated_target=decorated_target,
                )
            )
            return

        # Dynamic calls: d[k](), getattr(obj, name)(), get_fn()(), etc.
        self.calls.append(
            CallFact(
                scope_qualname=scope_qualname,
                kind="dynamic",
                target=_compact_unparse(func),
                receiver=None,
                attr=None,
                line=node.lineno,
                arg_names=tuple(arg_names),
                is_decorator_call=is_decorator_call,
                decorated_target=decorated_target,
            )
        )


def _merge_duplicate_symbols(symbols: list[SymbolFact]) -> tuple[SymbolFact, ...]:
    """Fold re-definitions of one qualname (property setters, overloads, if/else defs) into one fact.

    Node IDs are `path::qualname`, so each qualname must map to exactly one node. Params and
    bindings are concatenated so conflicting types degrade to "unknown" instead of guessing.
    """
    merged: dict[str, SymbolFact] = {}
    for sym in symbols:
        prev = merged.get(sym.qualname)
        if prev is None:
            merged[sym.qualname] = sym
            continue
        returns = {t for t in (prev.return_primary_type, sym.return_primary_type) if t}
        merged[sym.qualname] = replace(
            prev,
            line_start=min(prev.line_start, sym.line_start),
            line_end=max(prev.line_end, sym.line_end),
            is_public=max(prev.is_public, sym.is_public),
            is_async=prev.is_async or sym.is_async,
            decorators=prev.decorators + sym.decorators,
            is_abstract_or_protocol=prev.is_abstract_or_protocol or sym.is_abstract_or_protocol,
            bases=tuple(dict.fromkeys(prev.bases + sym.bases)),
            params=prev.params + sym.params,
            return_annotation=prev.return_annotation or sym.return_annotation,
            return_primary_type=next(iter(returns)) if len(returns) == 1 else None,
            doc_raw=prev.doc_raw or sym.doc_raw,
            doc_line=prev.doc_line if prev.doc_raw else sym.doc_line,
            class_attr_types={**sym.class_attr_types, **prev.class_attr_types},
            attr_bindings=prev.attr_bindings + sym.attr_bindings,
            callable_attrs=tuple(sorted(set(prev.callable_attrs) | set(sym.callable_attrs))),
            var_bindings=prev.var_bindings + sym.var_bindings,
            local_names=tuple(sorted(set(prev.local_names) | set(sym.local_names))),
            detected_effects=tuple(sorted(set(prev.detected_effects) | set(sym.detected_effects))),
        )
    return tuple(merged.values())


def extract_python_source(
    source: str, rel_path: str, sha: str, http_clients: frozenset[str] = frozenset()
) -> FileFacts:
    """Parse Python source string with stdlib ast and return FileFacts.

    Records SyntaxError in parse_error rather than raising.
    """
    is_init = rel_path == "__init__.py" or rel_path.endswith("/__init__.py")
    line_count = len(source.splitlines())
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        return FileFacts(
            path=rel_path,
            sha=sha,
            parse_error=f"{exc.__class__.__name__}: {exc}",
            is_init=is_init,
            line_count=line_count,
        )

    module_doc, module_doc_line = _extract_doc(tree.body)
    has_all, all_names = _extract_all_names(tree)
    extractor = _ModuleExtractor(rel_path=rel_path, has_all=has_all, all_names=all_names)
    extractor.extract_module(tree)
    script_lines = _script_only_lines(tree)

    return FileFacts(
        path=rel_path,
        sha=sha,
        parse_error=None,
        is_init=is_init,
        line_count=line_count,
        module_doc=module_doc,
        module_doc_line=module_doc_line,
        has_all=has_all,
        all_names=all_names,
        symbols=_merge_duplicate_symbols(extractor.symbols),
        imports=tuple(
            replace(imp, is_script_only=True) if imp.line in script_lines else imp for imp in extractor.imports
        ),
        calls=tuple(extractor.calls),
        type_refs=tuple(extractor.type_refs),
        registrations=tuple(extractor.registrations),
        object_hints=tuple(extractor.object_hints),
        registered_aliases=tuple(extractor.registered_aliases),
        name_refs=tuple(extractor.name_refs),
        http=extract_http_facts(tree, http_clients),
    )


def extract_python_file(
    abs_path: Path, rel_path: str, sha: str, http_clients: frozenset[str] = frozenset()
) -> FileFacts:
    """Read and extract AST facts from a Python file without executing or importing it."""
    is_init = rel_path == "__init__.py" or rel_path.endswith("/__init__.py")
    try:
        source = abs_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return FileFacts(
            path=rel_path,
            sha=sha,
            parse_error=f"{exc.__class__.__name__}: {exc}",
            is_init=is_init,
            line_count=0,
        )
    return extract_python_source(source, rel_path, sha, http_clients)
