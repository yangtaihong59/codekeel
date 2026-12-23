"""单个文件里各函数的必填参数数，以及是否只是把参数原样转交（设计 8.3 的“透传”）。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from codekeel.extract.typescript import HAS_TREE_SITTER, _get_parser


def callable_shapes(
    file_path: Path,
    rel_path: str,
    lang: str,
    intra_repo_callers: set[str],
) -> dict[str, tuple[int, bool]]:
    """返回 `{节点编号: (必填参数数, 是否透传)}`；不支持的语言返回空表。"""
    if lang == "python":
        return _analyze_python_file_functions(file_path, rel_path, intra_repo_callers)
    if lang == "typescript":
        return _analyze_ts_file_functions(file_path, rel_path, intra_repo_callers)
    return {}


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
    if not HAS_TREE_SITTER or not file_path.is_file():
        return {}
    try:
        src = file_path.read_bytes()
        tree = _get_parser(rel_path.endswith(".tsx")).parse(src)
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
