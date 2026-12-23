"""AFSIM 2.9 WSF Type (`wsf_type:`) and UtScript (`wsf_script:`) cross-framework bridge."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from codekeel.config import CodeKeelConfig
from codekeel.extract.cpp import CppFileFacts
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
    provided_wsf_types: set[str] = set()
    seen_provide: set[tuple[str, str, int]] = set()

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
                cpp_scope_to_node_id.get((rel, reg.scope_qualname))
                if reg.scope_qualname
                else None
            ) or (rel if rel in cpp_nodes else None)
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

            src_id = cpp_scope_to_node_id.get((rel, sm.scope_qualname)) or (
                rel if rel in cpp_nodes else None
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
