"""Blast-radius (`影响面`) computation for Section 5.5."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from codekeel.config import CodeKeelConfig
from codekeel.index.rollup import NodeLookup
from codekeel.index.schema import NodeRecord, row_to_node
from codekeel.view import coverage

_PORT_SIG_RE = re.compile(r"\b(Protocol|ABC)\b")
_CALL_SEPARATOR_RE = re.compile(r"\.|->|::")
_MAX_SQL_CONDITIONS = 200

_DIRECT_SIG_EDGE_KINDS: frozenset[str] = frozenset(
    {"call", "import", "import_type", "reexport", "inherit", "implement", "register", "consume"}
)
_VALUE_USER_EDGE_KINDS = frozenset({"use_type", "read"})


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
    uncovered_files: tuple[dict[str, str], ...] = ()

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
            "uncovered_files": list(self.uncovered_files),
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
    langs: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """List unresolved calls that may reach `target_ids`, plus every one made inside `from_ids`.

    The L4 card and `trace` both count blind spots with this function: the card truncates its list
    and sends the reader to `trace`, so the two must never disagree. Production code comes first
    because a missed production call is what breaks a change.
    """
    skip_paths: set[str] = set()
    if langs is not None:
        q = "SELECT id, lang FROM nodes WHERE kind = 'file'"
        skip_paths = {p for p, lg in conn.execute(q) if lg and lg not in langs}
    # Let SQLite drop most rows: a large C++ repository has hundreds of thousands of them. The
    # patterns may let extra rows through (`_` is a wildcard), so each row is still checked below.
    conditions = ["src = ?"] * len(from_ids) + ["called_name LIKE ?"] * len(target_names)
    conditions += ["candidates LIKE ?"] * len(target_ids)
    params = [*from_ids, *(f"%{name}" for name in target_names), *(f"%{i}%" for i in target_ids)]
    if len(params) > _MAX_SQL_CONDITIONS:
        conditions, params = ["1"], []
    found: dict[tuple[str, str, int, str], dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT src, called_name, path, line, reason, candidates FROM unresolved"
        f" WHERE {' OR '.join(conditions) or '0'}",
        params,
    ).fetchall():
        called_name = row["called_name"] or ""
        if row["src"] not in from_ids and row["path"] in skip_paths:
            continue
        if row["src"] not in from_ids and _CALL_SEPARATOR_RE.split(called_name)[-1] not in target_names:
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


def possible_callee_scope(lookup: NodeLookup, node: NodeRecord) -> tuple[set[str], set[str]]:
    """Node IDs and bare names through which an unresolved call may refer to `node`."""
    ids = lookup.descendants(node.id) if node.kind in ("subsystem", "file", "class") else {node.id}
    names = {node.name} if node.kind in ("function", "method", "class") else set()
    return ids, names


def _node_subsystem(lookup: NodeLookup, node_id: str, config: CodeKeelConfig, path_fallback: str) -> str:
    if lookup.get(node_id) is not None:
        return lookup.ancestor(node_id, 1)
    return (config.path_to_subsystem(path_fallback) if path_fallback else None) or "unassigned"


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


def is_port_class(lookup: NodeLookup, config: CodeKeelConfig, cls_node: NodeRecord) -> bool:
    """Return True if `cls_node` is a Port (TS kind=='port', role=='端口', Protocol/ABC, or implemented)."""
    if cls_node.kind == "port":
        return True
    if cls_node.kind != "class":
        return False
    sub_cfg = config.subsystems.get(_node_subsystem(lookup, cls_node.id, config, cls_node.path))
    if sub_cfg is not None and sub_cfg.role == "端口":
        return True
    if _PORT_SIG_RE.search(cls_node.signature or ""):
        return True
    if _is_abstract_or_protocol_in_facts(lookup.conn, cls_node):
        return True
    impl_row = lookup.conn.execute(
        "SELECT 1 FROM edges WHERE dst = ? AND kind = 'implement' LIMIT 1",
        (cls_node.id,),
    ).fetchone()
    return impl_row is not None


def _edges_into(conn: sqlite3.Connection, node_ids: Iterable[str]) -> list[sqlite3.Row]:
    """Every edge ending at one of `node_ids`, in stored order, read through the index on `dst`."""
    ids = sorted(node_ids)
    rows: list[sqlite3.Row] = []
    for start in range(0, len(ids), 400):
        chunk = ids[start : start + 400]
        rows += conn.execute(
            f"SELECT rowid, src, kind, path, line FROM edges WHERE dst IN ({','.join('?' * len(chunk))})", chunk
        ).fetchall()
    # Where several edges share one line, callers keep the first; the order must not depend on chunks.
    return sorted(rows, key=lambda row: row["rowid"])


def _classify_severity(
    sig_file_count: int,
    sig_subsystem_count: int,
    unresolved_count: int,
    uncovered_count: int = 0,
) -> tuple[str, str]:
    if sig_file_count > 10 or sig_subsystem_count >= 3:
        return "大", "先加兼容接口，再分批迁移"
    if sig_file_count <= 3 and sig_subsystem_count <= 1 and unresolved_count == 0 and uncovered_count == 0:
        return "小", "一次改完"
    return "中", "改前核对全部调用点"


def compute_impact(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    target: NodeRecord,
) -> ImpactReport:
    """Compute Section 5.5 Blast Radius (`影响面`) for `target` (1-hop deduplicated)."""
    lookup = NodeLookup(conn)
    descendants = lookup.descendants(target.id)
    if target.kind == "subsystem":
        rows = conn.execute("SELECT id, path FROM nodes WHERE path != ''").fetchall()
        internal_files = tuple(sorted({r["path"] for r in rows if r["id"] in descendants}))
    else:
        internal_files = (target.path,) if target.path else ()

    # 1. `只改内部` — test files referencing the target, anything in it, its parent class, or its file
    test_ref_targets = set(descendants)
    if target.parent and target.kind == "method":
        test_ref_targets.add(target.parent)
    if target.path:
        test_ref_targets.add(target.path)

    def edge_path(src_id: str, path: str) -> str:
        if path:
            return path
        src_node = lookup.get(src_id)
        return src_node.path if src_node else ""

    related_tests = {
        path
        for edge in _edges_into(conn, test_ref_targets)
        if (path := edge_path(edge["src"], edge["path"])) not in internal_files and is_test_file(path)
    }

    # 2. `改签名` — 1-hop sites, deduplicated by (path, line, source); the first reason wins
    sites: dict[tuple[str, int, str], ImpactSite] = {}

    def add_site(src_id: str, path: str, line: int, kind: str, reason: str) -> None:
        path = edge_path(src_id, path)
        key = (path, int(line), src_id)
        if key not in sites:
            subsystem = _node_subsystem(lookup, src_id, config, path)
            sites[key] = ImpactSite(src_id, path, int(line), kind, subsystem, reason)

    # Rule 1: direct callers, importers, or inheritors
    if target.kind == "subsystem":
        sub_kinds = _DIRECT_SIG_EDGE_KINDS | _VALUE_USER_EDGE_KINDS
        for edge in _edges_into(conn, descendants):
            if edge["src"] not in descendants and edge["kind"] in sub_kinds:
                add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "direct")
    else:
        skip = {"use_type"} if target.kind in ("class", "type", "port", "interface") else set()
        direct_kinds = (_DIRECT_SIG_EDGE_KINDS | _VALUE_USER_EDGE_KINDS) - skip
        for edge in _edges_into(conn, {target.id}):
            if edge["src"] != target.id and edge["kind"] in direct_kinds:
                add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "direct")

    # Rule 2: a port or its method -> all implementers and all callers through the port
    parent = lookup.get(target.parent) if target.kind == "method" and target.parent else None
    port = parent or target
    if is_port_class(lookup, config, port):
        _add_port_sites(lookup, target, port, add_site)

    # Rule 3: class, type or port -> every user of the type
    if target.kind in ("class", "type", "port", "interface"):
        for edge in _edges_into(conn, {target.id}):
            if edge["kind"] == "use_type" and edge["src"] != target.id:
                add_site(edge["src"], edge["path"], edge["line"], "use_type", "type_user")

    # Rule 4: provider of a cross-language interface -> its consumers. Consumers of a targeted
    # interface node itself are already direct sites.
    provided = {
        r["dst"] for r in conn.execute("SELECT dst FROM edges WHERE src = ? AND kind = 'provide'", (target.id,))
    }
    for edge in _edges_into(conn, provided):
        if edge["kind"] == "consume":
            add_site(edge["src"], edge["path"], edge["line"], "consume", "bridge_consumer")

    sorted_sites = tuple(
        sorted(sites.values(), key=lambda s: (is_test_file(s.path), s.subsystem, s.path, s.line, s.src))
    )
    sig_files = tuple(sorted({s.path for s in sorted_sites if s.path}, key=lambda p: (is_test_file(p), p)))
    sig_subsystems = tuple(sorted({s.subsystem for s in sorted_sites if s.subsystem}))

    # 3. `无法判定` — unresolved calls that may reach the target
    langs = coverage.target_languages(conn, target)
    unresolved_matches = find_unresolved_calls(conn, *possible_callee_scope(lookup, target), langs=langs)
    uncovered_files = coverage.relevant_unanalyzed_files(conn, target, internal_files, is_test_file)
    q_err = "SELECT 1 FROM files WHERE path = ? AND parse_error LIKE '未覆盖%'"
    own_err = bool(target.path and conn.execute(q_err, (target.path,)).fetchone())

    # 4. Invariant check (Section 5.5 caveat)
    has_invariant = (
        conn.execute(
            "SELECT 1 FROM notes WHERE node_id = ? AND tag = 'Invariant' LIMIT 1", (target.id,)
        ).fetchone()
        is not None
    )
    severity, advice = _classify_severity(
        len(sig_files), len(sig_subsystems), len(unresolved_matches), len(uncovered_files) + int(own_err)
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
        invariant_caveat=(
            "存在 Invariant 约束（作者说明）：若改动可能破坏行为约定，须按「改签名」处理。"
            if has_invariant
            else ""
        ),
        uncovered_files=uncovered_files,
    )


def _add_port_sites(
    lookup: NodeLookup,
    target: NodeRecord,
    port: NodeRecord,
    add_site: Callable[[str, str, int, str, str], None],
) -> None:
    """Sites affected through `port`, where `target` is the port itself or one of its methods."""
    conn = lookup.conn
    into_port = _edges_into(conn, {port.id})
    implementations = [e for e in into_port if e["kind"] in ("implement", "inherit")]
    if target.id == port.id:
        for edge in implementations:
            add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "port_implementer")
        methods = {
            r["id"] for r in conn.execute("SELECT id FROM nodes WHERE parent = ? AND kind = 'method'", (port.id,))
        }
        for edge in _edges_into(conn, methods):
            if edge["src"] != port.id:
                add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "port_method_caller")
        return

    implementers = {e["src"] for e in implementations}
    for cls_id in sorted(implementers):
        overrides = conn.execute(
            "SELECT * FROM nodes WHERE parent = ? AND kind = 'method' AND name = ?", (cls_id, target.name)
        ).fetchall()
        cls_node = lookup.get(cls_id)
        # An implementer without its own version of the method still has to be checked as a class.
        for node in map(row_to_node, overrides) if overrides else [cls_node] if cls_node else []:
            add_site(node.id, node.path, node.line_start, "implement", "port_implementer")
    skipped = implementers | {target.id}
    for edge in into_port:
        if edge["kind"] in ("call", "use_type") and edge["src"] not in skipped:
            add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "port_caller")
    port_method = f"{port.name}.{target.name}"
    for edge in conn.execute(
        "SELECT src, kind, path, line FROM edges WHERE instr(via, ?) > 0", (port_method,)
    ).fetchall():
        if edge["src"] not in skipped:
            add_site(edge["src"], edge["path"], edge["line"], edge["kind"], "port_dispatch")
