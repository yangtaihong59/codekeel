"""Fact-only module depth indicators (Section 8.3) and split comparison (Section 8.4)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codekeel.extract.callables import callable_shapes
from codekeel.index.rollup import ancestor_at_level, build_parent_map, rollup_edges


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
        fn_stats.update(callable_shapes(repo_root / rel_path, rel_path, lang, intra_repo_callers))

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


def find_passthrough_functions(conn: sqlite3.Connection, repo_root: Path) -> dict[str, tuple[int, list[str]]]:
    """逐个文件给出 `{路径: (公开函数数, 只原样转交参数的公开函数编号)}`；没有这类函数的文件不列。"""
    public: dict[tuple[str, str], list[str]] = {}
    for row in conn.execute(
        "SELECT id, path, lang FROM nodes WHERE is_public = 1 AND is_planned = 0"
        " AND kind IN ('function', 'method') ORDER BY path, line_start, id"
    ):
        public.setdefault((str(row["path"]), str(row["lang"])), []).append(str(row["id"]))
    callers = {str(row["src"]) for row in conn.execute("SELECT DISTINCT src FROM edges WHERE kind = 'call'")}
    found: dict[str, tuple[int, list[str]]] = {}
    for (path, lang), functions in public.items():
        if callers.isdisjoint(functions):
            continue
        shapes = callable_shapes(repo_root / path, path, lang, callers)
        if passthrough := [f for f in functions if shapes.get(f, (0, False))[1]]:
            found[path] = (len(functions), passthrough)
    return found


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
