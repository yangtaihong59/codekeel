"""Blast-radius (`影响面`) computation for Section 5.5."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from codekeel.config import CodeKeelConfig
from codekeel.index.rollup import ancestor_at_level, build_parent_map
from codekeel.index.schema import NodeRecord

_PORT_SIG_RE = re.compile(r"\b(Protocol|ABC)\b")

_DIRECT_SIG_EDGE_KINDS: frozenset[str] = frozenset(
    {"call", "import", "import_type", "reexport", "inherit", "implement", "register", "consume"}
)


@dataclass(frozen=True)
class ImpactSite:
    src: str
    path: str
    line: int
    kind: str
    subsystem: str
    reason: str


@dataclass(frozen=True)
class ImpactReport:
    target_id: str
    internal_files: tuple[str, ...]
    related_test_files: tuple[str, ...]
    signature_sites: tuple[ImpactSite, ...]
    signature_files: tuple[str, ...]
    signature_subsystems: tuple[str, ...]
    unresolved_count: int
    unresolved_locations: tuple[dict[str, Any], ...]
    severity: str
    advice: str
    has_invariant: bool
    invariant_caveat: str

    @property
    def signature_test_file_count(self) -> int:
        return sum(is_test_file(f) for f in self.signature_files)

    @property
    def signature_production_file_count(self) -> int:
        return len(self.signature_files) - self.signature_test_file_count

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "internal_change": {
                "file_count": len(self.internal_files),
                "files": list(self.internal_files),
                "related_test_count": len(self.related_test_files),
                "related_test_files": list(self.related_test_files),
            },
            "signature_change": {
                "call_site_count": len(self.signature_sites),
                "file_count": len(self.signature_files),
                "production_file_count": self.signature_production_file_count,
                "test_file_count": self.signature_test_file_count,
                "files": list(self.signature_files),
                "subsystem_count": len(self.signature_subsystems),
                "subsystems": list(self.signature_subsystems),
                "sites": [
                    {
                        "src": s.src,
                        "path": s.path,
                        "line": s.line,
                        "kind": s.kind,
                        "subsystem": s.subsystem,
                        "reason": s.reason,
                    }
                    for s in self.signature_sites
                ],
            },
            "unresolved": {
                "count": self.unresolved_count,
                "locations": list(self.unresolved_locations),
            },
            "severity": self.severity,
            "advice": self.advice,
            "has_invariant": self.has_invariant,
            "invariant_caveat": self.invariant_caveat,
        }


def is_test_file(rel_path: str) -> bool:
    """Return True if `rel_path` follows a common Python or JavaScript/TypeScript test file convention."""
    if not rel_path:
        return False
    posix = PurePosixPath(rel_path)
    parts = posix.parts
    if any(part in ("tests", "test", "__tests__") for part in parts[:-1]):
        return True
    name = posix.name
    if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
        return True
    # `Panel.test.tsx`, `scene.spec.ts`
    return len(posix.suffixes) >= 2 and posix.suffixes[-2] in (".test", ".spec")


def find_unresolved_calls(
    conn: sqlite3.Connection,
    target_ids: set[str],
    target_names: set[str],
    *,
    from_ids: set[str] = frozenset(),
) -> list[dict[str, Any]]:
    """List unresolved calls that may reach `target_ids`, plus every one made inside `from_ids`.

    The L4 card and `trace` both count blind spots with this function: the card truncates its list
    and sends the reader to `trace`, so the two must never disagree. Production code comes first
    because a missed production call is what breaks a change.
    """
    found: dict[tuple[str, str, int, str], dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT src, called_name, path, line, reason, candidates FROM unresolved"
    ).fetchall():
        called_name = row["called_name"] or ""
        if row["src"] not in from_ids and called_name.rsplit(".", 1)[-1] not in target_names:
            try:
                candidates = json.loads(row["candidates"]) if row["candidates"] else []
            except (TypeError, json.JSONDecodeError):
                candidates = []
            if target_ids.isdisjoint(candidates):
                continue
        # Two identical calls on one line are one place to look at.
        found[(row["src"], row["path"], int(row["line"]), called_name)] = {
            "src": row["src"],
            "called_name": called_name,
            "path": row["path"],
            "line": int(row["line"]),
            "reason": row["reason"],
        }
    return sorted(
        found.values(),
        key=lambda u: (is_test_file(u["path"]), u["path"], u["line"], u["called_name"], u["src"]),
    )


def format_unresolved_site(call: dict[str, Any]) -> str:
    """`path:line  enclosing function  call text` for one entry of `find_unresolved_calls`."""
    _, separator, symbol = call["src"].partition("::")
    enclosing = symbol.rsplit("::", 1)[-1] if separator else "模块顶层"
    return f"{call['path']}:{call['line']}  {enclosing}  {call['called_name']}"


def full_blind_spot_command(node_id: str, direction: str = "in", depth: int = 1) -> str:
    """Command that lists every blind spot: only JSON written to a regular file is never clipped."""
    flag = "" if direction == "both" else f" --{direction}"
    return f"codekeel trace {node_id}{flag} --depth {depth} --json > /tmp/blind.json"


def possible_callee_scope(
    node: NodeRecord, parents: dict[str, str | None]
) -> tuple[set[str], set[str]]:
    """Node IDs and bare names through which an unresolved call may refer to `node`."""
    ids = _descendant_ids(node.id, parents) if node.kind in ("subsystem", "file", "class") else {node.id}
    names = {node.name} if node.kind in ("function", "method", "class") else set()
    return ids, names


def _row_to_node(row: sqlite3.Row) -> NodeRecord:
    return NodeRecord(
        id=row["id"],
        parent=row["parent"],
        level=int(row["level"]),
        kind=row["kind"],
        lang=row["lang"],
        path=row["path"],
        line_start=int(row["line_start"]),
        line_end=int(row["line_end"]),
        name=row["name"],
        signature=row["signature"],
        is_public=int(row["is_public"]),
        is_planned=int(row["is_planned"]),
        summary=row["summary"],
        summary_source=row["summary_source"],
    )


def _node_subsystem(
    node_id: str,
    parents: dict[str, str | None],
    levels: dict[str, int],
    config: CodeKeelConfig,
    path_fallback: str = "",
) -> str:
    if node_id in levels:
        if levels[node_id] >= 1:
            return ancestor_at_level(node_id, 1, parents, levels)
        return node_id
    if path_fallback:
        sub = config.path_to_subsystem(path_fallback)
        if sub is not None:
            return sub
    return "unassigned"


def _is_abstract_or_protocol_in_facts(conn: sqlite3.Connection, cls_node: NodeRecord) -> bool:
    if not cls_node.path or "::" not in cls_node.id:
        return False
    row = conn.execute(
        "SELECT facts_json FROM file_facts WHERE path = ?", (cls_node.path,)
    ).fetchone()
    if row is None:
        return False
    try:
        raw = json.loads(row["facts_json"])
    except (TypeError, json.JSONDecodeError):
        return False
    facts = raw.get("facts", raw) if isinstance(raw, dict) else raw
    qualname = cls_node.id.split("::", 1)[1]
    for sym in facts.get("symbols", ()):
        if sym.get("qualname") == qualname:
            return bool(sym.get("is_abstract_or_protocol", False))
    return False


def is_port_class(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    cls_node: NodeRecord,
    parents: dict[str, str | None],
    levels: dict[str, int],
) -> bool:
    """Return True if `cls_node` is a Port (TS kind=='port', role=='端口', Protocol/ABC, or implemented)."""
    if cls_node.kind == "port":
        return True
    if cls_node.kind != "class":
        return False
    sub_id = _node_subsystem(cls_node.id, parents, levels, config, cls_node.path)
    sub_cfg = config.subsystems.get(sub_id)
    if sub_cfg is not None and sub_cfg.role == "端口":
        return True
    if _PORT_SIG_RE.search(cls_node.signature or ""):
        return True
    if _is_abstract_or_protocol_in_facts(conn, cls_node):
        return True
    impl_row = conn.execute(
        "SELECT 1 FROM edges WHERE dst = ? AND kind = 'implement' LIMIT 1",
        (cls_node.id,),
    ).fetchone()
    return impl_row is not None


def _descendant_ids(root_id: str, parents: dict[str, str | None]) -> set[str]:
    children: dict[str, list[str]] = {}
    for nid, par in parents.items():
        if par is not None:
            children.setdefault(par, []).append(nid)
    seen: set[str] = {root_id}
    stack = [root_id]
    while stack:
        cur = stack.pop()
        for ch in children.get(cur, ()):
            if ch not in seen:
                seen.add(ch)
                stack.append(ch)
    return seen


def _classify_severity(
    sig_file_count: int,
    sig_subsystem_count: int,
    unresolved_count: int,
) -> tuple[str, str]:
    if sig_file_count > 10 or sig_subsystem_count >= 3:
        return "大", "先加兼容接口，再分批迁移"
    if sig_file_count <= 3 and sig_subsystem_count <= 1 and unresolved_count == 0:
        return "小", "一次改完"
    return "中", "改前核对全部调用点"


def compute_impact(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    target: NodeRecord,
) -> ImpactReport:
    """Compute Section 5.5 Blast Radius (`影响面`) for `target` (1-hop deduplicated)."""
    parents, levels = build_parent_map(conn)
    nodes_by_id: dict[str, NodeRecord] = {
        r["id"]: _row_to_node(r) for r in conn.execute("SELECT * FROM nodes").fetchall()
    }
    all_edges = conn.execute(
        "SELECT src, dst, kind, confidence, path, line, via FROM edges"
    ).fetchall()

    # Determine target scope & descendants (for subsystem/file targets)
    target_descendants = _descendant_ids(target.id, parents)
    if target.kind == "subsystem":
        internal_files = tuple(
            sorted({n.path for nid in target_descendants if (n := nodes_by_id.get(nid)) and n.path})
        )
    elif target.path:
        internal_files = (target.path,)
    else:
        internal_files = ()
    internal_file_set = set(internal_files)

    # 1. `只改内部` — target file(s) + test files directly referencing target, its parent class, or its file
    test_ref_targets: set[str] = set(target_descendants)
    if target.parent and target.kind == "method":
        test_ref_targets.add(target.parent)
    if target.path:
        test_ref_targets.add(target.path)

    related_tests: set[str] = set()
    for edge in all_edges:
        if edge["dst"] not in test_ref_targets:
            continue
        edge_path = edge["path"] or ""
        src_node = nodes_by_id.get(edge["src"])
        src_path = edge_path or (src_node.path if src_node else "")
        if src_path and src_path not in internal_file_set and is_test_file(src_path):
            related_tests.add(src_path)

    # 2. `改签名` — 1-hop deduplicated sites across Rules 1..4
    # Deduplicate by (path, line, src_id)
    sites_map: dict[tuple[str, int, str], ImpactSite] = {}

    def _add_site(src_id: str, path: str, line: int, kind: str, reason: str) -> None:
        src_node = nodes_by_id.get(src_id)
        eff_path = path or (src_node.path if src_node else "")
        eff_line = int(line)
        sub_id = _node_subsystem(src_id, parents, levels, config, eff_path)
        key = (eff_path, eff_line, src_id)
        if key not in sites_map:
            sites_map[key] = ImpactSite(
                src=src_id,
                path=eff_path,
                line=eff_line,
                kind=kind,
                subsystem=sub_id,
                reason=reason,
            )

    # Rule 1: Direct callers, importers, or inheritors of `t`
    direct_kinds = (
        _DIRECT_SIG_EDGE_KINDS | {"read"} if target.kind == "const" else _DIRECT_SIG_EDGE_KINDS
    )
    if target.kind == "subsystem":
        # External sites referencing any descendant of the subsystem
        for edge in all_edges:
            if (
                edge["dst"] in target_descendants
                and edge["src"] not in target_descendants
                and edge["kind"] in (_DIRECT_SIG_EDGE_KINDS | {"use_type", "read"})
            ):
                _add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "direct")
    else:
        for edge in all_edges:
            if (
                edge["dst"] == target.id
                and edge["src"] != target.id
                and edge["kind"] in direct_kinds
            ):
                _add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "direct")

    # Rule 2: Port class/interface or Port method -> all implementers AND all callers of Port / Port method
    port_cls_id: str | None = None
    is_port_target = False
    if target.kind in ("class", "port") and is_port_class(conn, config, target, parents, levels):
        port_cls_id = target.id
        is_port_target = True
    elif target.kind == "method" and target.parent in nodes_by_id:
        parent_cls = nodes_by_id[target.parent]
        if is_port_class(conn, config, parent_cls, parents, levels):
            port_cls_id = parent_cls.id
            is_port_target = True

    if is_port_target and port_cls_id is not None:
        # Find all classes implementing/inheriting this port
        impl_class_ids: set[str] = set()
        for edge in all_edges:
            if edge["dst"] == port_cls_id and edge["kind"] in ("implement", "inherit"):
                impl_class_ids.add(edge["src"])
                if target.kind in ("class", "port"):
                    _add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "port_implementer")

        if target.kind == "method":
            # Add every implementer (its matching method if defined, else the class itself)
            for impl_cls_id in sorted(impl_class_ids):
                impl_methods = [
                    n
                    for n in nodes_by_id.values()
                    if n.parent == impl_cls_id and n.kind == "method" and n.name == target.name
                ]
                if impl_methods:
                    for m in impl_methods:
                        _add_site(m.id, m.path, m.line_start, "implement", "port_implementer")
                        # Also direct callers of the implementer's method if called concretely?
                        # Section 5.5 says: "加上所有实现和端口的调用方" — add implementers and callers of the port/method.
                else:
                    impl_cls = nodes_by_id.get(impl_cls_id)
                    if impl_cls is not None:
                        _add_site(
                            impl_cls.id,
                            impl_cls.path,
                            impl_cls.line_start,
                            "implement",
                            "port_implementer",
                        )

            # Callers of the port class or dispatches referencing the port method
            port_cls_name = nodes_by_id[port_cls_id].name
            port_method_ref = f"{port_cls_name}.{target.name}"
            for edge in all_edges:
                if edge["src"] == target.id or edge["src"] in impl_class_ids:
                    continue
                if edge["dst"] == port_cls_id and edge["kind"] in ("call", "use_type"):
                    _add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "port_caller")
                elif edge["via"] and port_method_ref in edge["via"]:
                    _add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "port_dispatch")
        else:
            # Target is the Port class itself: include callers of any method defined on the Port
            port_method_ids = {
                n.id for n in nodes_by_id.values() if n.parent == port_cls_id and n.kind == "method"
            }
            for edge in all_edges:
                if edge["dst"] in port_method_ids and edge["src"] != port_cls_id:
                    _add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "port_method_caller")

    # Rule 3: Class / Type / Port -> all functions/methods with `use_type` edges to `t`
    if target.kind in ("class", "type", "port", "interface"):
        for edge in all_edges:
            if edge["dst"] == target.id and edge["kind"] == "use_type" and edge["src"] != target.id:
                _add_site(edge["src"], edge["path"], edge["line"], "use_type", "type_user")

    # Rule 4: `http:...` endpoint node -> all consumer locations;
    #         also if target is a backend handler providing `http:...` endpoints -> include all consumers!
    if target.id.startswith("http:") or target.kind == "http":
        for edge in all_edges:
            if edge["dst"] == target.id and edge["kind"] == "consume":
                _add_site(edge["src"], edge["path"], edge["line"], "consume", "http_consumer")
    else:
        provided_http_ids = {
            edge["dst"]
            for edge in all_edges
            if edge["src"] == target.id and edge["kind"] == "provide"
        }
        if provided_http_ids:
            for edge in all_edges:
                if edge["dst"] in provided_http_ids and edge["kind"] == "consume":
                    _add_site(edge["src"], edge["path"], edge["line"], "consume", "http_consumer")

    sorted_sites = tuple(
        sorted(
            sites_map.values(),
            key=lambda s: (is_test_file(s.path), s.subsystem, s.path, s.line, s.src),
        )
    )
    sig_files = tuple(
        sorted({s.path for s in sorted_sites if s.path}, key=lambda p: (is_test_file(p), p))
    )
    sig_subsystems = tuple(sorted({s.subsystem for s in sorted_sites if s.subsystem}))

    # 3. `无法判定` — unresolved rows whose candidates contain `t` (or descendant) or called_name matches `t.name`
    unresolved_matches = find_unresolved_calls(conn, *possible_callee_scope(target, parents))

    # 4. Invariant check (Section 5.5 caveat)
    inv_row = conn.execute(
        "SELECT text FROM notes WHERE node_id = ? AND tag = 'Invariant' LIMIT 1",
        (target.id,),
    ).fetchone()
    has_invariant = inv_row is not None
    invariant_caveat = (
        "存在 Invariant 约束（作者说明）：若改动可能破坏行为约定，须按「改签名」处理。"
        if has_invariant
        else ""
    )

    severity, advice = _classify_severity(
        len(sig_files),
        len(sig_subsystems),
        len(unresolved_matches),
    )

    return ImpactReport(
        target_id=target.id,
        internal_files=internal_files,
        related_test_files=tuple(sorted(related_tests)),
        signature_sites=sorted_sites,
        signature_files=sig_files,
        signature_subsystems=sig_subsystems,
        unresolved_count=len(unresolved_matches),
        unresolved_locations=tuple(unresolved_matches),
        severity=severity,
        advice=advice,
        has_invariant=has_invariant,
        invariant_caveat=invariant_caveat,
    )
