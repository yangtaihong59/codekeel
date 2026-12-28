"""AFSIM 2.9 WSF Type (`wsf_type:`) and UtScript (`wsf_script:`) cross-framework bridge."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from codekeel.config import CodeKeelConfig
from codekeel.extract.cpp import (
    HAS_TREE_SITTER_CPP,
    CppFileFacts,
    CppUtScriptAliasFact,
    CppUtScriptClassFact,
    CppUtScriptMethodFact,
    CppWsfTypeRegFact,
    extract_cpp_file,
)
from codekeel.index.schema import EdgeRecord, NodeRecord, NoteRecord, UnresolvedRecord

_WSF_TYPE_TOKEN_RE = re.compile(r"\b(WSF_[A-Z0-9_]{3,})\b")

_KNOWN_WSF_SUFFIXES: tuple[str, ...] = (
    "_MOVER",
    "_SENSOR",
    "_PROCESSOR",
    "_LETHALITY",
    "_WEAPON",
    "_COMM",
    "_COMPUTER",
    "_FUSE",
    "_ZONE",
    "_PLATFORM",
    "_SIGNATURE",
    "_TRACKER",
    "_EFFECT",
    "_EFFECTS",
    "_JAMMER",
    "_FILTER",
    "_ANTENNA",
    "_PATTERN",
    "_PROPAGATION",
    "_ATTENUATION",
    "_CLUTTER",
    "_ROUTER",
    "_FUEL",
    "_TASK",
    "_LAUNCHER",
    "_MODEL",
    "_GUIDANCE",
    "_STATE_MACHINE",
    "_INTERACTION",
    "_DATA_LINK",
    "_SERVER",
    "_TRAFFIC",
    "_CLOUD",
)

_SCRIPT_CLASS_STRIP_RE = re.compile(r"^(Wsf|Ut)?Script([A-Za-z0-9_]+)Class$")

_UTSCRIPT_BUILTIN_RECEIVERS: dict[str, str] = {
    "PLATFORM": "WsfPlatform",
    "PROCESSOR": "WsfProcessor",
    "WsfSimulation": "WsfSimulation",
    "WsfDraw": "WsfDraw",
    "WsfGeoPoint": "WsfGeoPoint",
    "WsfRoute": "WsfRoute",
    "WsfWeapon": "WsfWeapon",
    "WsfTrack": "WsfTrack",
    "WsfMover": "WsfMover",
    "WsfSensor": "WsfSensor",
    "WsfComm": "WsfComm",
    "WsfMessage": "WsfMessage",
    "WsfTask": "WsfTask",
    "WsfZone": "WsfZone",
}

# Match UtScript variable declarations like `WsfPlatform p = ...`, `WsfTrack aTrack`, `WsfWeapon w`
_UTSCRIPT_VAR_DECL_RE = re.compile(
    r"\b(Wsf[A-Z][A-Za-z0-9_]*)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
# Match UtScript PascalCase method calls like `PLATFORM.FollowRoute(...)`, `p.DamageFactor()`
_UTSCRIPT_CALL_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*([A-Z][A-Za-z0-9_]*)\s*\("
)
_UTSCRIPT_INDICATORS: tuple[str, ...] = (
    "PLATFORM.",
    "PROCESSOR.",
    "WsfSimulation.",
    "WsfPlatform",
    "WsfWeapon",
    "WsfTrack",
    "WsfGeoPoint",
    "WsfRoute",
    "WsfMover",
    "WsfSensor",
    "WsfComm",
    "WsfProcessor",
    "WsfTask",
    "end_script",
    "on_update",
)
_CPP_WSF_INDICATORS: tuple[str, ...] = (
    "WSF_",
    "UT_DEFINE_SCRIPT_METHOD",
    "SetClassName",
    "AddMethod",
    "AddStaticMethod",
    "AddCoreType",
    "make_unique",
    "make_shared",
)
_CPP_WSF_REG_RE = re.compile(
    r'\b(AddCoreType|Add)\s*\(\s*"(WSF_[A-Z0-9_]{3,})"\s*,\s*([^;]+?)\)',
    re.DOTALL,
)
_CPP_MAKE_UNIQUE_RE = re.compile(r"\b(?:make_unique|make_shared)\s*<\s*([A-Za-z_][A-Za-z0-9_:]*)\s*>")
_CPP_NEW_TYPE_RE = re.compile(r"\bnew\s+([A-Za-z_][A-Za-z0-9_:]*)")
_CPP_UT_MACRO_6_RE = re.compile(
    r"\b(UT_DEFINE_SCRIPT_METHOD(?:_NOCHECK|_NO_ARG_CHECK)?)\s*\(\s*"
    r"([A-Za-z0-9_:]+)\s*,\s*([A-Za-z0-9_:*&\s]+?)\s*,\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
    r"(\d+)\s*,\s*\"([^\"]*)\"\s*,\s*\"([^\"]*)\"\s*\)",
    re.DOTALL,
)
_CPP_UT_MACRO_5_RE = re.compile(
    r"\b(UT_DEFINE_SCRIPT_METHOD(?:_NOCHECK|_NO_ARG_CHECK)?_EXT)\s*\(\s*"
    r"([A-Za-z0-9_:*&\s]+?)\s*,\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
    r"(\d+)\s*,\s*\"([^\"]*)\"\s*,\s*\"([^\"]*)\"\s*\)",
    re.DOTALL,
)
_CPP_SCRIPT_MAKE_RE = re.compile(
    r'\b(?:make_unique|make_shared)\s*<\s*([A-Za-z0-9_:]*Script[A-Za-z0-9_]*Class)\s*>\s*\(\s*"([^"]+)"'
)
_CPP_ADD_METHOD_RE = re.compile(
    r'\b(?:AddMethod|AddStaticMethod)\s*\(\s*(?:(?:[A-Za-z0-9_:]*::)?make_unique|new)\s*<?\s*([A-Za-z0-9_:]+)\s*>?\s*\(\s*"([^"]+)"'
)
_CPP_SET_CLASS_NAME_RE = re.compile(r'\bSetClassName\s*\(\s*"([^"]+)"\s*\)')


def _line_at_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def extract_cpp_wsf_facts(file_path: Path, rel_path: str, sha: str) -> CppFileFacts | None:
    """Lightweight extraction of AFSIM WSF/UtScript bridge facts for external-tool C/C++ files."""
    if not file_path.is_file():
        return None
    try:
        raw = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not any(marker in raw for marker in _CPP_WSF_INDICATORS):
        return None

    if HAS_TREE_SITTER_CPP:
        full = extract_cpp_file(file_path, rel_path, sha)
        if not (full.wsf_type_regs or full.ut_script_classes or full.ut_script_aliases or full.ut_script_methods):
            return None
        return CppFileFacts(
            path=rel_path,
            sha=sha,
            wsf_type_regs=full.wsf_type_regs,
            ut_script_classes=full.ut_script_classes,
            ut_script_aliases=full.ut_script_aliases,
            ut_script_methods=full.ut_script_methods,
        )

    # Pure-Python fallback when tree-sitter-cpp is not installed (e.g. codekeel[clang]-only setups)
    wsf_regs: list[CppWsfTypeRegFact] = []
    ut_classes: list[CppUtScriptClassFact] = []
    ut_aliases: list[CppUtScriptAliasFact] = []
    ut_methods: list[CppUtScriptMethodFact] = []

    for m in _CPP_WSF_REG_RE.finditer(raw):
        reg_fn, wsf_type, arg2 = m.group(1), m.group(2), m.group(3)
        if not _WSF_TYPE_TOKEN_RE.fullmatch(wsf_type):
            continue
        cm = _CPP_MAKE_UNIQUE_RE.search(arg2) or _CPP_NEW_TYPE_RE.search(arg2)
        concrete = cm.group(1).strip() if cm else None
        wsf_regs.append(CppWsfTypeRegFact(wsf_type, concrete, reg_fn, None, _line_at_offset(raw, m.start())))

    for m in _CPP_UT_MACRO_6_RE.finditer(raw):
        macro_name, raw_cls, obj_type, mid, cnt, ret, args = m.groups()
        cpp_cls = raw_cls.rsplit("::", 1)[-1].strip()
        ut_methods.append(
            CppUtScriptMethodFact(
                macro_name=macro_name,
                cpp_class=cpp_cls,
                cpp_obj_type=" ".join(obj_type.split()),
                method_id=mid,
                arg_count=int(cnt),
                ret_type=ret,
                arg_types=args,
                scope_qualname=f"{cpp_cls}::{mid}",
                line=_line_at_offset(raw, m.start()),
            )
        )

    for m in _CPP_UT_MACRO_5_RE.finditer(raw):
        macro_name, obj_type, mid, cnt, ret, args = m.groups()
        obj_clean = " ".join(obj_type.split())
        cpp_cls = obj_clean.rsplit("::", 1)[-1].strip()
        ut_methods.append(
            CppUtScriptMethodFact(
                macro_name=macro_name,
                cpp_class=cpp_cls,
                cpp_obj_type=obj_clean,
                method_id=mid,
                arg_count=int(cnt),
                ret_type=ret,
                arg_types=args,
                scope_qualname=f"{cpp_cls}::{mid}",
                line=_line_at_offset(raw, m.start()),
            )
        )

    for m in _CPP_SCRIPT_MAKE_RE.finditer(raw):
        ut_classes.append(
            CppUtScriptClassFact(
                cpp_class=m.group(1).rsplit("::", 1)[-1],
                script_name=m.group(2),
                line=_line_at_offset(raw, m.start()),
            )
        )

    # Best-effort class context for SetClassName / AddMethod in fallback mode
    class_hdrs = [(m.start(), m.group(1)) for m in re.finditer(r"\b(?:class|struct)\s+([A-Za-z_][A-Za-z0-9_]*)\b", raw)]
    ctor_hdrs = [(m.start(), m.group(1)) for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)::\1\s*\(", raw)]
    scope_markers = sorted((*class_hdrs, *ctor_hdrs))

    def _enclosing_cls(pos: int) -> str | None:
        hit = None
        for mp, cname in scope_markers:
            if mp <= pos:
                hit = cname
            else:
                break
        return hit

    for m in _CPP_SET_CLASS_NAME_RE.finditer(raw):
        if cls_name := _enclosing_cls(m.start()):
            ut_classes.append(CppUtScriptClassFact(cls_name, m.group(1), _line_at_offset(raw, m.start())))

    for m in _CPP_ADD_METHOD_RE.finditer(raw):
        cls_name = _enclosing_cls(m.start())
        cpp_mid = m.group(1).rsplit("::", 1)[-1]
        alias = m.group(2)
        if cls_name and alias and alias != cpp_mid:
            ut_aliases.append(CppUtScriptAliasFact(cls_name, cpp_mid, alias, _line_at_offset(raw, m.start())))

    if not (wsf_regs or ut_classes or ut_aliases or ut_methods):
        return None
    return CppFileFacts(
        path=rel_path,
        sha=sha,
        wsf_type_regs=tuple(wsf_regs),
        ut_script_classes=tuple(ut_classes),
        ut_script_aliases=tuple(ut_aliases),
        ut_script_methods=tuple(ut_methods),
    )


def build_cpp_wsf_node_maps(
    cpp_nodes: Mapping[str, NodeRecord],
) -> tuple[dict[tuple[str, str], str], dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Derive `(scope_to_node_id, class_by_qual, class_by_short)` from Program-produced C/C++ nodes."""
    scope_to_node_id: dict[tuple[str, str], str] = {}
    qual_map: dict[str, list[str]] = {}
    short_map: dict[str, list[str]] = {}
    for nid, n in sorted(cpp_nodes.items()):
        if "::" not in nid or not n.path:
            continue
        raw_qual = nid.split("::", 1)[1]
        base_qual = raw_qual.split("#", 1)[0]
        if n.kind in ("function", "method", "class", "port"):
            for cand_qual in (raw_qual, base_qual, base_qual.replace(".", "::"), base_qual.replace("::", ".")):
                scope_to_node_id.setdefault((n.path, cand_qual), nid)
        if n.kind in ("class", "port"):
            norm_qual = base_qual.replace(".", "::")
            qual_map.setdefault(norm_qual, []).append(nid)
            short = norm_qual.rsplit("::", 1)[-1]
            short_map.setdefault(short, []).append(nid)
    return (
        scope_to_node_id,
        {k: tuple(v) for k, v in qual_map.items()},
        {k: tuple(v) for k, v in short_map.items()},
    )


@dataclass(frozen=True)
class ResolvedWsfBridge:
    nodes: tuple[NodeRecord, ...]
    edges: tuple[EdgeRecord, ...]
    unresolved: tuple[UnresolvedRecord, ...]
    notes: tuple[NoteRecord, ...]


def _infer_script_class_name(
    cpp_class: str,
    cpp_obj_type: str,
    macro_name: str,
    class_name_map: dict[str, str],
) -> str:
    """Resolve the exposed UtScript class name (e.g. `WsfPlatform`, `WsfWeapon`, `WsfTrack`)."""
    if macro_name.endswith("_EXT"):
        return cpp_obj_type.rsplit("::", 1)[-1].strip()
    if cpp_class in class_name_map:
        return class_name_map[cpp_class]
    obj_short = cpp_obj_type.rsplit("::", 1)[-1].strip()
    if obj_short and obj_short != cpp_class and "Script" not in obj_short:
        return obj_short
    m = _SCRIPT_CLASS_STRIP_RE.match(cpp_class)
    if m:
        prefix = m.group(1) or ""
        stem = m.group(2)
        return f"{prefix}{stem}" if prefix == "Wsf" else stem
    return cpp_class


def _collect_string_literals_in_python(
    tree: ast.Module,
    rel_path: str,
    py_nodes: dict[str, NodeRecord],
) -> list[tuple[str, str, int]]:
    """Collect non-docstring string literal snippets grouped by enclosing Python node.

    Returns list of `(enclosing_node_id, text, line_no)`.
    """
    out: list[tuple[str, str, int]] = []

    def _is_env_lookup(parent_call: ast.AST | None) -> bool:
        return (
            isinstance(parent_call, ast.Call)
            and isinstance(parent_call.func, ast.Attribute)
            and parent_call.func.attr in ("get", "getenv")
        )

    def _visit_stmt_list(stmts: list[ast.stmt], scope_qual: str | None) -> None:
        for idx, stmt in enumerate(stmts):
            # Skip module / class / function docstring
            if (
                idx == 0
                and isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue

            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{scope_qual}.{stmt.name}" if scope_qual else stmt.name
                _visit_stmt_list(stmt.body, qual)
                continue
            if isinstance(stmt, ast.ClassDef):
                qual = f"{scope_qual}.{stmt.name}" if scope_qual else stmt.name
                _visit_stmt_list(stmt.body, qual)
                continue

            # Determine enclosing node ID
            if scope_qual and f"{rel_path}::{scope_qual}" in py_nodes:
                enc_id = f"{rel_path}::{scope_qual}"
            else:
                enc_id = rel_path

            # Walk expressions inside this statement (without descending into nested defs/classes)
            stack: list[tuple[ast.AST, ast.AST | None]] = [(stmt, None)]
            while stack:
                node, parent = stack.pop()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if not _is_env_lookup(parent):
                        text = node.value
                        if text:
                            out.append((enc_id, text, getattr(node, "lineno", getattr(stmt, "lineno", 1))))
                elif isinstance(node, ast.JoinedStr):
                    parts = [
                        v.value
                        for v in node.values
                        if isinstance(v, ast.Constant) and isinstance(v.value, str)
                    ]
                    joined = " ".join(parts)
                    if joined:
                        out.append((enc_id, joined, getattr(node, "lineno", getattr(stmt, "lineno", 1))))
                    # Still visit formatted expressions in case they contain nested string literals
                    for v in node.values:
                        if isinstance(v, ast.FormattedValue):
                            stack.append((v.value, node))
                    continue
                else:
                    for ch in reversed(list(ast.iter_child_nodes(node))):
                        stack.append((ch, node))

    _visit_stmt_list(tree.body, None)
    return out


def resolve_wsf_bridge(
    repo_root: Path,
    config: CodeKeelConfig,
    py_paths: list[str],
    py_nodes: dict[str, NodeRecord],
    cpp_facts_by_path: dict[str, CppFileFacts],
    cpp_nodes: dict[str, NodeRecord],
    cpp_scope_to_node_id: dict[tuple[str, str], str],
    cpp_class_by_qual: dict[str, tuple[str, ...]],
    cpp_class_by_short: dict[str, tuple[str, ...]],
) -> ResolvedWsfBridge:
    """Build cross-framework `wsf_type:` and `wsf_script:` virtual bridge nodes and `provide`/`consume` edges."""
    if config.wsf_bridge is False:
        return ResolvedWsfBridge(nodes=(), edges=(), unresolved=(), notes=())

    nodes: list[NodeRecord] = []
    edges: list[EdgeRecord] = []
    unresolved: list[UnresolvedRecord] = []
    notes: list[NoteRecord] = []
    created_nodes: set[str] = set()
    external_hierarchy_created = False

    def _ensure_external_wsf_hierarchy() -> None:
        nonlocal external_hierarchy_created
        if external_hierarchy_created:
            return
        external_hierarchy_created = True
        nodes.extend(
            [
                NodeRecord(
                    id="zone:wsf",
                    parent=None,
                    level=0,
                    kind="zone",
                    lang="wsf",
                    path="",
                    line_start=0,
                    line_end=0,
                    name="wsf",
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="AFSIM WSF / UtScript 跨框架契约虚拟区",
                    summary_source="none",
                ),
                NodeRecord(
                    id="wsf.external",
                    parent="zone:wsf",
                    level=1,
                    kind="subsystem",
                    lang="wsf",
                    path="",
                    line_start=0,
                    line_end=0,
                    name="wsf.external",
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="未在当前仓内找到 C++ 提供方的 AFSIM WSF/UtScript 契约",
                    summary_source="none",
                ),
                NodeRecord(
                    id="wsf:external",
                    parent="wsf.external",
                    level=2,
                    kind="file",
                    lang="wsf",
                    path="wsf:external",
                    line_start=0,
                    line_end=0,
                    name="wsf:external",
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="外部 AFSIM 引擎 WSF 类型与 UtScript 契约节点",
                    summary_source="none",
                ),
            ]
        )

    # ------------------------------------------------------------------
    # 1. C++ Producers: `wsf_type:<WSF_TYPE_NAME>`
    # ------------------------------------------------------------------
    if cpp_facts_by_path and cpp_nodes:
        p_scope, p_qual, p_short = build_cpp_wsf_node_maps(cpp_nodes)
        if p_scope:
            cpp_scope_to_node_id = {**p_scope, **cpp_scope_to_node_id}
        if p_qual:
            merged_qual = dict(cpp_class_by_qual)
            for k, v in p_qual.items():
                merged_qual[k] = tuple(dict.fromkeys((*merged_qual.get(k, ()), *v)))
            cpp_class_by_qual = merged_qual
        if p_short:
            merged_short = dict(cpp_class_by_short)
            for k, v in p_short.items():
                merged_short[k] = tuple(dict.fromkeys((*merged_short.get(k, ()), *v)))
            cpp_class_by_short = merged_short

    provided_wsf_types: set[str] = set()
    seen_provide: set[tuple[str, str, int]] = set()

    cpp_callables_by_file: dict[str, list[NodeRecord]] = {}
    for n in cpp_nodes.values():
        if n.path and n.kind in ("function", "method", "class", "port"):
            cpp_callables_by_file.setdefault(n.path, []).append(n)

    def _enclosing_cpp_node(rel: str, line: int) -> str | None:
        cands = [
            n
            for n in cpp_callables_by_file.get(rel, ())
            if n.line_start > 0 and n.line_start <= line <= max(n.line_start, n.line_end)
        ]
        if not cands:
            return None
        best = min(cands, key=lambda n: (n.line_end - n.line_start, -n.level, n.id))
        return best.id

    def _resolve_concrete_class(name: str | None) -> str | None:
        if not name:
            return None
        cands = cpp_class_by_qual.get(name) or cpp_class_by_short.get(name.rsplit("::", 1)[-1])
        if cands and len(cands) == 1:
            return cands[0]
        return None

    for rel in sorted(cpp_facts_by_path):
        facts = cpp_facts_by_path[rel]
        for reg in facts.wsf_type_regs:
            wt_id = f"wsf_type:{reg.wsf_type}"
            provided_wsf_types.add(reg.wsf_type)
            concrete_cls_id = _resolve_concrete_class(reg.concrete_class)

            if wt_id not in created_nodes:
                parent_file = rel if rel in cpp_nodes else None
                if concrete_cls_id and concrete_cls_id in cpp_nodes:
                    cls_file = cpp_nodes[concrete_cls_id].path
                    if cls_file in cpp_nodes:
                        parent_file = cls_file
                if parent_file is None:
                    _ensure_external_wsf_hierarchy()
                    parent_file = "wsf:external"
                summary = (
                    f"AFSIM WSF 类型 {reg.wsf_type}（C++ 实现：{reg.concrete_class}）"
                    if reg.concrete_class
                    else f"AFSIM WSF 类型 {reg.wsf_type}"
                )
                nodes.append(
                    NodeRecord(
                        id=wt_id,
                        parent=parent_file,
                        level=3,
                        kind="wsf_type",
                        lang="wsf",
                        path=rel if rel in cpp_nodes else parent_file,
                        line_start=reg.line,
                        line_end=reg.line,
                        name=reg.wsf_type,
                        signature=f"WSF_TYPE {reg.wsf_type}" + (f" -> {reg.concrete_class}" if reg.concrete_class else ""),
                        is_public=1,
                        is_planned=0,
                        summary=summary,
                        summary_source="docstring",
                    )
                )
                created_nodes.add(wt_id)

            # Emit provide edge from registering function
            reg_src = (
                (cpp_scope_to_node_id.get((rel, reg.scope_qualname)) if reg.scope_qualname else None)
                or _enclosing_cpp_node(rel, reg.line)
                or (rel if rel in cpp_nodes else None)
            )
            if reg_src is not None:
                pkey = (reg_src, wt_id, reg.line)
                if pkey not in seen_provide:
                    seen_provide.add(pkey)
                    via = f"{reg.reg_fn} -> {reg.concrete_class}" if reg.concrete_class else reg.reg_fn
                    edges.append(
                        EdgeRecord(
                            src=reg_src,
                            dst=wt_id,
                            kind="provide",
                            confidence="确定",
                            path=rel,
                            line=reg.line,
                            via=via,
                        )
                    )

            # Also emit provide edge from the concrete C++ class node so `orient WsfRoadMover` links directly
            if concrete_cls_id is not None and concrete_cls_id != reg_src:
                ckey = (concrete_cls_id, wt_id, reg.line)
                if ckey not in seen_provide:
                    seen_provide.add(ckey)
                    edges.append(
                        EdgeRecord(
                            src=concrete_cls_id,
                            dst=wt_id,
                            kind="provide",
                            confidence="确定",
                            path=rel,
                            line=reg.line,
                            via=f"{reg.reg_fn}(impl)",
                        )
                    )

    # ------------------------------------------------------------------
    # 2. C++ Producers: `wsf_script:<ScriptClass>.<MethodName>`
    # ------------------------------------------------------------------
    script_class_map: dict[str, str] = {}
    script_alias_map: dict[tuple[str, str], str] = {}
    for rel in sorted(cpp_facts_by_path):
        facts = cpp_facts_by_path[rel]
        for sc in facts.ut_script_classes:
            script_class_map.setdefault(sc.cpp_class, sc.script_name)
        for al in facts.ut_script_aliases:
            script_alias_map[(al.cpp_class, al.cpp_method_id)] = al.exposed_name

    provided_wsf_scripts: set[str] = set()  # `"WsfPlatform.DamageFactor"`
    for rel in sorted(cpp_facts_by_path):
        facts = cpp_facts_by_path[rel]
        for sm in facts.ut_script_methods:
            script_cls = _infer_script_class_name(
                sm.cpp_class, sm.cpp_obj_type, sm.macro_name, script_class_map
            )
            exposed_method = script_alias_map.get((sm.cpp_class, sm.method_id), sm.method_id)
            key_name = f"{script_cls}.{exposed_method}"
            ws_id = f"wsf_script:{key_name}"
            provided_wsf_scripts.add(key_name)

            if ws_id not in created_nodes:
                parent_file = rel if rel in cpp_nodes else None
                if parent_file is None:
                    _ensure_external_wsf_hierarchy()
                    parent_file = "wsf:external"
                sig = f"{sm.ret_type} {key_name}({sm.arg_types})".strip()
                nodes.append(
                    NodeRecord(
                        id=ws_id,
                        parent=parent_file,
                        level=3,
                        kind="wsf_script",
                        lang="wsf",
                        path=rel if rel in cpp_nodes else parent_file,
                        line_start=sm.line,
                        line_end=sm.line,
                        name=key_name,
                        signature=sig[:240],
                        is_public=1,
                        is_planned=0,
                        summary=f"AFSIM UtScript 方法 {key_name}（由 {sm.cpp_class} 导出）",
                        summary_source="docstring",
                    )
                )
                created_nodes.add(ws_id)

            src_id = (
                cpp_scope_to_node_id.get((rel, sm.scope_qualname))
                or _enclosing_cpp_node(rel, sm.line)
                or (rel if rel in cpp_nodes else None)
            )
            if src_id is not None:
                pkey = (src_id, ws_id, sm.line)
                if pkey not in seen_provide:
                    seen_provide.add(pkey)
                    edges.append(
                        EdgeRecord(
                            src=src_id,
                            dst=ws_id,
                            kind="provide",
                            confidence="确定",
                            path=rel,
                            line=sm.line,
                            via=sm.macro_name,
                        )
                    )

    # ------------------------------------------------------------------
    # 3. Python Consumers (`consume` edges for `wsf_type:` & `wsf_script:`)
    # ------------------------------------------------------------------
    has_cpp_providers = bool(provided_wsf_types or provided_wsf_scripts)
    should_scan_py = bool(py_paths) and (config.wsf_bridge is True or has_cpp_providers or config.wsf_bridge is None)
    if should_scan_py:
        seen_consume: set[tuple[str, str, int]] = set()
        for rel in sorted(py_paths):
            abs_p = repo_root / rel
            if not abs_p.is_file():
                continue
            try:
                raw_text = abs_p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            # Fast pre-filter: skip Python files that contain neither WSF_ nor UtScript indicators
            if "WSF_" not in raw_text and not any(ind in raw_text for ind in _UTSCRIPT_INDICATORS):
                continue
            try:
                tree = ast.parse(raw_text, filename=rel)
            except SyntaxError:
                continue

            literals = _collect_string_literals_in_python(tree, rel, py_nodes)
            # Group literals by enclosing Python scope so multi-line script templates share variable types
            by_scope: dict[str, list[tuple[str, int]]] = {}
            for enc_id, text, line_no in literals:
                by_scope.setdefault(enc_id, []).append((text, line_no))

            for enc_id, items in by_scope.items():
                # 3a. `wsf_type:<WSF_...>` tokens
                for text, line_no in items:
                    if "WSF_" in text:
                        for m in _WSF_TYPE_TOKEN_RE.finditer(text):
                            tok = m.group(1)
                            in_cpp = tok in provided_wsf_types
                            is_known_suffix = tok.endswith(_KNOWN_WSF_SUFFIXES)
                            if not (in_cpp or config.wsf_bridge is True or is_known_suffix):
                                continue
                            wt_id = f"wsf_type:{tok}"
                            if wt_id not in created_nodes:
                                _ensure_external_wsf_hierarchy()
                                nodes.append(
                                    NodeRecord(
                                        id=wt_id,
                                        parent="wsf:external",
                                        level=3,
                                        kind="wsf_type",
                                        lang="wsf",
                                        path="wsf:external",
                                        line_start=0,
                                        line_end=0,
                                        name=tok,
                                        signature=f"WSF_TYPE {tok}",
                                        is_public=1,
                                        is_planned=0,
                                        summary=f"外部 AFSIM WSF 类型 {tok}（由 Python 编译器引用）",
                                        summary_source="none",
                                    )
                                )
                                created_nodes.add(wt_id)
                            ckey = (enc_id, wt_id, line_no)
                            if ckey not in seen_consume:
                                seen_consume.add(ckey)
                                edges.append(
                                    EdgeRecord(
                                        src=enc_id,
                                        dst=wt_id,
                                        kind="consume",
                                        confidence="确定" if in_cpp else "推断",
                                        path=rel,
                                        line=line_no,
                                        via="wsf_template",
                                    )
                                )

                # 3b. `wsf_script:<ScriptClass>.<MethodName>` calls inside UtScript blocks
                scope_joined = "\n".join(t for t, _ in items)
                if not any(ind in scope_joined for ind in _UTSCRIPT_INDICATORS):
                    continue
                var_cls: dict[str, str] = dict(_UTSCRIPT_BUILTIN_RECEIVERS)
                for dm in _UTSCRIPT_VAR_DECL_RE.finditer(scope_joined):
                    vcls, vname = dm.group(1), dm.group(2)
                    if vname not in _UTSCRIPT_BUILTIN_RECEIVERS:
                        var_cls[vname] = vcls

                for text, line_no in items:
                    if "." not in text or "(" not in text:
                        continue
                    for cm in _UTSCRIPT_CALL_RE.finditer(text):
                        recv, meth = cm.group(1), cm.group(2)
                        script_cls = var_cls.get(recv)
                        if not script_cls:
                            continue
                        key_name = f"{script_cls}.{meth}"
                        in_cpp = key_name in provided_wsf_scripts
                        if has_cpp_providers and not in_cpp:
                            # When C++ providers are indexed in this repo, avoid inventing spurious methods
                            continue
                        ws_id = f"wsf_script:{key_name}"
                        if ws_id not in created_nodes:
                            _ensure_external_wsf_hierarchy()
                            nodes.append(
                                NodeRecord(
                                    id=ws_id,
                                    parent="wsf:external",
                                    level=3,
                                    kind="wsf_script",
                                    lang="wsf",
                                    path="wsf:external",
                                    line_start=0,
                                    line_end=0,
                                    name=key_name,
                                    signature=f"{key_name}(...)",
                                    is_public=1,
                                    is_planned=0,
                                    summary=f"外部 AFSIM UtScript 方法 {key_name}（由 Python 脚本模板调用）",
                                    summary_source="none",
                                )
                            )
                            created_nodes.add(ws_id)
                        ckey = (enc_id, ws_id, line_no)
                        if ckey not in seen_consume:
                            seen_consume.add(ckey)
                            edges.append(
                                EdgeRecord(
                                    src=enc_id,
                                    dst=ws_id,
                                    kind="consume",
                                    confidence="确定" if in_cpp else "推断",
                                    path=rel,
                                    line=line_no,
                                    via=f"utscript:{recv}.{meth}",
                                )
                            )

    return ResolvedWsfBridge(
        nodes=tuple(nodes),
        edges=tuple(edges),
        unresolved=tuple(unresolved),
        notes=tuple(notes),
    )
