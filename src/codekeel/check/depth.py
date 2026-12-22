"""Fact-only module depth indicators (Section 8.3) and split comparison (Section 8.4)."""

from __future__ import annotations

import ast
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codekeel.extract.typescript import HAS_TREE_SITTER
from codekeel.index.rollup import ancestor_at_level, build_parent_map, rollup_edges

try:
    import tree_sitter as _ts
    import tree_sitter_typescript as _ts_lang
except ImportError:
    _ts = None  # type: ignore[assignment]
    _ts_lang = None  # type: ignore[assignment]

_DEPTH_TS_PARSERS: dict[bool, Any] = {}


def _ts_parser(is_tsx: bool) -> Any:
    if is_tsx not in _DEPTH_TS_PARSERS:
        lang_ptr = _ts_lang.language_tsx() if is_tsx else _ts_lang.language_typescript()
        _DEPTH_TS_PARSERS[is_tsx] = _ts.Parser(_ts.Language(lang_ptr))
    return _DEPTH_TS_PARSERS[is_tsx]


@dataclass(frozen=True)
class SubsystemDepthFacts:
    """Three verifiable module depth facts (Section 8.3) — zero synthetic scores or thresholds."""

    subsystem_id: str
    public_symbol_count: int
    public_function_count: int
    required_param_total: int
    passthrough_count: int
    passthrough_functions: tuple[str, ...]
    external_consumer_count: int
    external_consumers: dict[str, tuple[str, ...]]  # consumer_sub -> sorted used symbol names
    cross_file_edge_count: int

    @property
    def passthrough_rate(self) -> float:
        if self.public_function_count == 0:
            return 0.0
        return self.passthrough_count / self.public_function_count

    def to_dict(self) -> dict[str, Any]:
        return {
            "subsystem_id": self.subsystem_id,
            "interface_burden": {
                "public_symbol_count": self.public_symbol_count,
                "public_function_count": self.public_function_count,
                "required_param_total": self.required_param_total,
            },
            "passthrough": {
                "count": self.passthrough_count,
                "total_public_functions": self.public_function_count,
                "rate": round(self.passthrough_rate, 4),
                "functions": list(self.passthrough_functions),
            },
            "usage_surface": {
                "external_consumer_count": self.external_consumer_count,
                "consumers": {k: list(v) for k, v in sorted(self.external_consumers.items())},
            },
            "cross_file_edge_count": self.cross_file_edge_count,
        }


@dataclass(frozen=True)
class SplitComparison:
    """Before/after comparison for Section 8.4 anti-fragmentation check."""

    scope: str
    before_public_symbols: int
    after_public_symbols: int
    before_required_params: int
    after_required_params: int
    before_passthrough_rate: float
    after_passthrough_rate: float
    before_cross_file_edges: int
    after_cross_file_edges: int
    burden_worsened: bool
    passthrough_worsened: bool
    cross_file_worsened: bool
    all_three_worsened: bool
    advice: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "before": {
                "public_symbols": self.before_public_symbols,
                "required_params": self.before_required_params,
                "passthrough_rate": round(self.before_passthrough_rate, 4),
                "cross_file_edges": self.before_cross_file_edges,
            },
            "after": {
                "public_symbols": self.after_public_symbols,
                "required_params": self.after_required_params,
                "passthrough_rate": round(self.after_passthrough_rate, 4),
                "cross_file_edges": self.after_cross_file_edges,
            },
            "worsened": {
                "interface_burden": self.burden_worsened,
                "passthrough_rate": self.passthrough_worsened,
                "cross_file_edges": self.cross_file_worsened,
                "all_three": self.all_three_worsened,
            },
            "advice": self.advice,
        }


def _strip_py_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _py_required_params_and_all_names(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    is_method: bool,
) -> tuple[int, list[str]]:
    args = fn.args
    pos_all = [*args.posonlyargs, *args.args]
    if is_method and pos_all and pos_all[0].arg in ("self", "cls"):
        pos_all = pos_all[1:]
    num_defaults = len(args.defaults)
    req_pos = max(0, len(pos_all) - num_defaults)

    req_kw = sum(1 for d in args.kw_defaults if d is None)
    req_count = req_pos + req_kw

    param_names = [a.arg for a in pos_all] + [a.arg for a in args.kwonlyargs]
    if args.vararg is not None:
        param_names.append(args.vararg.arg)
    if args.kwarg is not None:
        param_names.append(args.kwarg.arg)
    return req_count, param_names


def _is_py_pure_passthrough(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    param_names: list[str],
    *,
    has_intra_repo_call: bool,
) -> bool:
    """Return True iff `fn` is a pure single-call pass-through forwarding all params unchanged.

    Excludes type conversion, error handling (try/except), auth/validation guards (if),
    logging, or any extra statements per Section 8.3.
    """
    if not has_intra_repo_call:
        return False
    stmts = _strip_py_docstring(fn.body)
    if len(stmts) != 1:
        return False

    only = stmts[0]
    if isinstance(only, (ast.Return, ast.Expr)):
        expr = only.value
    else:
        return False

    if isinstance(expr, ast.Await):
        expr = expr.value
    if not isinstance(expr, ast.Call):
        return False

    # Every argument passed to the callee must be a bare forwarding of a parameter (no conversion/wrapping)
    forwarded: list[str] = []
    for arg in expr.args:
        if isinstance(arg, ast.Name):
            forwarded.append(arg.id)
        elif isinstance(arg, ast.Starred) and isinstance(arg.value, ast.Name):
            forwarded.append(arg.value.id)
        else:
            return False

    for kw in expr.keywords:
        if kw.arg is None:
            # **kwargs forwarding
            if isinstance(kw.value, ast.Name):
                forwarded.append(kw.value.id)
            else:
                return False
        else:
            if isinstance(kw.value, ast.Name) and kw.value.id == kw.arg:
                forwarded.append(kw.value.id)
            else:
                return False

    # All declared parameters must be forwarded unchanged (1-to-1)
    if not param_names:
        return len(forwarded) == 0
    return len(forwarded) == len(param_names) and set(forwarded) == set(param_names)


def _analyze_python_file_functions(
    file_path: Path,
    rel_path: str,
    intra_repo_callers: set[str],
) -> dict[str, tuple[int, bool]]:
    """Return `{node_id: (required_param_count, is_passthrough)}` for functions/methods in one `.py` file."""
    if not file_path.is_file():
        return {}
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=rel_path)
    except (OSError, UnicodeDecodeError, SyntaxError):
        return {}

    result: dict[str, tuple[int, bool]] = {}

    def _walk(stmts: list[ast.stmt], scope: str | None, in_class: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                qual = f"{scope}.{stmt.name}" if scope else stmt.name
                _walk(stmt.body, qual, True)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{scope}.{stmt.name}" if scope else stmt.name
                nid = f"{rel_path}::{qual}"
                req_cnt, pnames = _py_required_params_and_all_names(stmt, is_method=in_class)
                is_pt = _is_py_pure_passthrough(
                    stmt,
                    pnames,
                    has_intra_repo_call=(nid in intra_repo_callers),
                )
                result[nid] = (req_cnt, is_pt)
                _walk(stmt.body, qual, False)

    _walk(tree.body, None, False)
    return result


def _ts_node_text(src: bytes, node: Any) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _analyze_ts_file_functions(
    file_path: Path,
    rel_path: str,
    intra_repo_callers: set[str],
) -> dict[str, tuple[int, bool]]:
    """Return `{node_id: (required_param_count, is_passthrough)}` for TS functions/methods."""
    if not HAS_TREE_SITTER or _ts is None or _ts_lang is None or not file_path.is_file():
        return {}
    try:
        src = file_path.read_bytes()
        tree = _ts_parser(rel_path.endswith(".tsx")).parse(src)
    except OSError:
        return {}

    result: dict[str, tuple[int, bool]] = {}

    def _parse_params(params_node: Any) -> tuple[int, list[str]]:
        if params_node is None:
            return 0, []
        req = 0
        names: list[str] = []
        for ch in params_node.children:
            if ch.type == "required_parameter":
                pat = ch.child_by_field_name("pattern")
                val = ch.child_by_field_name("value")
                if val is None:
                    req += 1
                if pat is not None:
                    names.append(_ts_node_text(src, pat).lstrip("."))
            elif ch.type == "optional_parameter":
                pat = ch.child_by_field_name("pattern")
                if pat is not None:
                    names.append(_ts_node_text(src, pat).lstrip("."))
            elif ch.type == "identifier":
                req += 1
                names.append(_ts_node_text(src, ch))
        return req, names

    def _is_ts_passthrough(body_node: Any, pnames: list[str], has_intra_call: bool) -> bool:
        if not has_intra_call or body_node is None:
            return False
        expr = body_node
        if body_node.type == "statement_block":
            stmts = [c for c in body_node.children if c.is_named and c.type != "comment"]
            if len(stmts) != 1:
                return False
            only = stmts[0]
            if only.type in ("return_statement", "expression_statement"):
                named = [c for c in only.children if c.is_named]
                if len(named) != 1:
                    return False
                expr = named[0]
            else:
                return False
        if expr.type == "await_expression":
            named = [c for c in expr.children if c.is_named]
            if len(named) != 1:
                return False
            expr = named[0]
        if expr.type != "call_expression":
            return False
        args_node = expr.child_by_field_name("arguments")
        if args_node is None:
            return False
        forwarded: list[str] = []
        for arg in args_node.children:
            if not arg.is_named:
                continue
            if arg.type == "identifier":
                forwarded.append(_ts_node_text(src, arg))
            elif arg.type == "spread_element":
                inner = [c for c in arg.children if c.is_named]
                if len(inner) == 1 and inner[0].type == "identifier":
                    forwarded.append(_ts_node_text(src, inner[0]))
                else:
                    return False
            else:
                return False
        if not pnames:
            return len(forwarded) == 0
        return len(forwarded) == len(pnames) and set(forwarded) == set(pnames)

    def _visit(node: Any, scope: str | None) -> None:
        ntype = node.type
        if ntype in ("export_statement", "program", "statement_block"):
            for ch in node.children:
                if ch.is_named:
                    _visit(ch, scope)
            return
        if ntype in ("class_declaration", "abstract_class_declaration"):
            name_n = node.child_by_field_name("name")
            cname = _ts_node_text(src, name_n) if name_n else ""
            qual = f"{scope}.{cname}" if (scope and cname) else cname
            body = node.child_by_field_name("body")
            if body is not None:
                for ch in body.children:
                    if ch.type == "method_definition":
                        mname_n = ch.child_by_field_name("name")
                        if mname_n is not None and qual:
                            mname = _ts_node_text(src, mname_n)
                            nid = f"{rel_path}::{qual}.{mname}"
                            req, pnames = _parse_params(ch.child_by_field_name("parameters"))
                            result[nid] = (
                                req,
                                _is_ts_passthrough(ch.child_by_field_name("body"), pnames, nid in intra_repo_callers),
                            )
            return
        if ntype == "function_declaration":
            name_n = node.child_by_field_name("name")
            if name_n is not None:
                fname = _ts_node_text(src, name_n)
                qual = f"{scope}.{fname}" if scope else fname
                nid = f"{rel_path}::{qual}"
                req, pnames = _parse_params(node.child_by_field_name("parameters"))
                result[nid] = (
                    req,
                    _is_ts_passthrough(node.child_by_field_name("body"), pnames, nid in intra_repo_callers),
                )
            return
        if ntype in ("lexical_declaration", "variable_declaration"):
            for ch in node.children:
                if ch.type == "variable_declarator":
                    name_n = ch.child_by_field_name("name")
                    val_n = ch.child_by_field_name("value")
                    if name_n is not None and val_n is not None and val_n.type in ("arrow_function", "function_expression"):
                        fname = _ts_node_text(src, name_n)
                        qual = f"{scope}.{fname}" if scope else fname
                        nid = f"{rel_path}::{qual}"
                        req, pnames = _parse_params(val_n.child_by_field_name("parameters"))
                        result[nid] = (
                            req,
                            _is_ts_passthrough(val_n.child_by_field_name("body"), pnames, nid in intra_repo_callers),
                        )

    _visit(tree.root_node, None)
    return result


def compute_subsystem_depth(
    conn: sqlite3.Connection,
    repo_root: Path,
    subsystem_id: str,
) -> SubsystemDepthFacts:
    """Compute the 3 Section 8.3 verifiable facts for `subsystem_id` (zero thresholds/scores)."""
    parents, levels = build_parent_map(conn)

    # All files in this subsystem
    file_rows = conn.execute(
        "SELECT id, path, lang FROM nodes WHERE parent = ? AND kind = 'file' ORDER BY path",
        (subsystem_id,),
    ).fetchall()
    sub_files = {str(r["path"]): str(r["lang"]) for r in file_rows}
    if not sub_files:
        return SubsystemDepthFacts(
            subsystem_id=subsystem_id,
            public_symbol_count=0,
            public_function_count=0,
            required_param_total=0,
            passthrough_count=0,
            passthrough_functions=(),
            external_consumer_count=0,
            external_consumers={},
            cross_file_edge_count=0,
        )

    placeholders = ",".join("?" for _ in sub_files)
    path_list = sorted(sub_files)
    sym_rows = conn.execute(
        f"""
        SELECT id, name, kind, lang, path, level, is_public
        FROM nodes
        WHERE path IN ({placeholders})
          AND is_public = 1
          AND is_planned = 0
          AND kind IN ('function', 'method', 'class', 'port', 'type', 'const')
        ORDER BY id
        """,
        path_list,
    ).fetchall()

    # Nodes in this subsystem that make at least 1 intra-repo `call` edge
    intra_call_rows = conn.execute(
        f"SELECT DISTINCT src FROM edges WHERE kind = 'call' AND path IN ({placeholders})",
        path_list,
    ).fetchall()
    intra_repo_callers = {str(r["src"]) for r in intra_call_rows}

    # Analyze each file once for required param count & pure pass-through classification
    fn_stats: dict[str, tuple[int, bool]] = {}
    for rel_path, lang in sub_files.items():
        abs_path = repo_root / rel_path
        if lang == "python":
            fn_stats.update(_analyze_python_file_functions(abs_path, rel_path, intra_repo_callers))
        elif lang == "typescript":
            fn_stats.update(_analyze_ts_file_functions(abs_path, rel_path, intra_repo_callers))

    top_public_symbols = [r for r in sym_rows if int(r["level"]) == 3]
    pub_callables = [r for r in sym_rows if str(r["kind"]) in ("function", "method")]

    req_param_total = 0
    passthrough_ids: list[str] = []
    for r in pub_callables:
        nid = str(r["id"])
        req_cnt, is_pt = fn_stats.get(nid, (0, False))
        req_param_total += req_cnt
        if is_pt:
            passthrough_ids.append(nid)

    # Usage surface: external subsystems and which symbols of `subsystem_id` each uses
    sym_name_by_id = {str(r["id"]): str(r["name"]) for r in sym_rows}
    all_sub_node_ids = set(sub_files) | set(sym_name_by_id)
    ext_map: dict[str, set[str]] = {}
    for edge in conn.execute("SELECT src, dst, kind FROM edges").fetchall():
        dst = str(edge["dst"])
        if dst not in all_sub_node_ids:
            continue
        src = str(edge["src"])
        if src not in levels:
            continue
        src_sub = ancestor_at_level(src, 1, parents, levels) if levels[src] >= 1 else ""
        if not src_sub or src_sub == subsystem_id:
            continue
        label = sym_name_by_id.get(dst, Path(dst).name)
        ext_map.setdefault(src_sub, set()).add(label)

    # Cross-file connections involving this subsystem's files (both internal cross-file and outgoing/incoming)
    internal_rolled = rollup_edges(conn, level=2, scope_node=subsystem_id, internal_only=True)
    cross_file_edges = sum(e.width for e in internal_rolled.cross_edges)

    return SubsystemDepthFacts(
        subsystem_id=subsystem_id,
        public_symbol_count=len(top_public_symbols),
        public_function_count=len(pub_callables),
        required_param_total=req_param_total,
        passthrough_count=len(passthrough_ids),
        passthrough_functions=tuple(sorted(passthrough_ids)),
        external_consumer_count=len(ext_map),
        external_consumers={k: tuple(sorted(v)) for k, v in sorted(ext_map.items())},
        cross_file_edge_count=cross_file_edges,
    )


def compare_split_metrics(
    scope: str,
    before: list[SubsystemDepthFacts],
    after: list[SubsystemDepthFacts],
) -> SplitComparison:
    """Compare (接口负担, 透传率, 跨文件连接数) before vs after refactor/split (Section 8.4)."""
    b_pub = sum(d.public_symbol_count for d in before)
    a_pub = sum(d.public_symbol_count for d in after)
    b_req = sum(d.required_param_total for d in before)
    a_req = sum(d.required_param_total for d in after)
    b_fn = sum(d.public_function_count for d in before)
    a_fn = sum(d.public_function_count for d in after)
    b_pt = (sum(d.passthrough_count for d in before) / b_fn) if b_fn > 0 else 0.0
    a_pt = (sum(d.passthrough_count for d in after) / a_fn) if a_fn > 0 else 0.0
    b_cf = sum(d.cross_file_edge_count for d in before)
    a_cf = sum(d.cross_file_edge_count for d in after)

    burden_worsened = (a_pub > b_pub) or (a_req > b_req)
    passthrough_worsened = a_pt > b_pt + 1e-9
    cross_file_worsened = a_cf > b_cf
    all_three = burden_worsened and passthrough_worsened and cross_file_worsened

    if all_three:
        advice = "接口负担、透传率与跨文件连接三项均变差，按第 8.4 节建议撤回拆分"
    else:
        advice = "未出现三项同时变差"

    return SplitComparison(
        scope=scope,
        before_public_symbols=b_pub,
        after_public_symbols=a_pub,
        before_required_params=b_req,
        after_required_params=a_req,
        before_passthrough_rate=b_pt,
        after_passthrough_rate=a_pt,
        before_cross_file_edges=b_cf,
        after_cross_file_edges=a_cf,
        burden_worsened=burden_worsened,
        passthrough_worsened=passthrough_worsened,
        cross_file_worsened=cross_file_worsened,
        all_three_worsened=all_three,
        advice=advice,
    )
