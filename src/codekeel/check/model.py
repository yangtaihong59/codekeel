"""规则共用的数据：一条检查结果 `CheckIssue` 与一次检查的只读上下文 `RuleContext`。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codekeel.config import CodeKeelConfig
from codekeel.index.rollup import ancestor_at_level, build_parent_map
from codekeel.index.schema import NodeRecord

# 会形成子系统间依赖的连接类型；K4 的 may_use 与 K5 的层级方向共用。
DEPENDENCY_KINDS = ("call", "import", "import_type", "reexport", "inherit", "implement", "register", "use_type")
IMPORT_KINDS = ("import", "import_type", "reexport")
TEST_NOTE = "（测试代码，降为提示）"
# 编译器允许同一个包内的文件互相引用，并自己保证私有性，K7、K8 不必查。
COMPILER_CHECKED_LANGS = frozenset({"rust"})


@dataclass(frozen=True)
class CheckIssue:
    rule: str  # K1..K8 or P1..P5 (planned preflight) or NOTE
    code: str
    severity: str  # error | warning | info
    src: str
    dst: str
    message: str
    path: str = ""
    line: int = 0
    confidence: str = "确定"
    baselined: bool = False

    def triple(self) -> tuple[str, str, str]:
        return (self.rule, self.src, self.dst)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "code": self.code,
            "severity": self.severity,
            "src": self.src,
            "dst": self.dst,
            "message": self.message,
            "path": self.path,
            "line": self.line,
            "confidence": self.confidence,
            "baselined": self.baselined,
        }


@dataclass(frozen=True)
class RuleGap:
    """一条规则没有生效（或只对一部分代码生效）的原因；没有它，“没有报错”会被当成“检查过了”。"""

    rule: str
    status: str  # inactive | partial
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"rule": self.rule, "status": self.status, "reason": self.reason}


def _load_nodes_map(conn: sqlite3.Connection) -> dict[str, NodeRecord]:
    rows = conn.execute(
        """
        SELECT id, parent, level, kind, lang, path,
               line_start, line_end, name, signature,
               is_public, is_planned, summary, summary_source
        FROM nodes
        """
    ).fetchall()
    return {
        str(r["id"]): NodeRecord(
            id=str(r["id"]),
            parent=r["parent"],
            level=int(r["level"]),
            kind=str(r["kind"]),
            lang=str(r["lang"]),
            path=str(r["path"]),
            line_start=int(r["line_start"]),
            line_end=int(r["line_end"]),
            name=str(r["name"]),
            signature=str(r["signature"]),
            is_public=int(r["is_public"]),
            is_planned=int(r["is_planned"]),
            summary=str(r["summary"]),
            summary_source=str(r["summary_source"]),
        )
        for r in rows
    }


def _load_facts_by_path(conn: sqlite3.Connection) -> dict[str, tuple[str, dict[str, Any]]]:
    """Return `{rel_path: (lang, facts_dict)}` from `file_facts`."""
    out: dict[str, tuple[str, dict[str, Any]]] = {}
    for row in conn.execute("SELECT path, facts_json FROM file_facts").fetchall():
        try:
            raw = json.loads(row["facts_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(raw, dict) and "lang" in raw and "facts" in raw:
            out[str(row["path"])] = (str(raw["lang"]), dict(raw["facts"]))
        elif isinstance(raw, dict):
            out[str(row["path"])] = ("python", raw)
    return out


@dataclass(frozen=True)
class RuleContext:
    """一次检查里各条规则共用的只读数据；规则函数只从这里取数，不自己查库。"""

    config: CodeKeelConfig
    repo_root: Path
    nodes: dict[str, NodeRecord]
    parents: dict[str, str | None]
    levels: dict[str, int]
    edges: list[dict[str, Any]]
    notes: list[dict[str, Any]]
    file_paths: list[str]
    facts_by_path: dict[str, tuple[str, dict[str, Any]]]

    @classmethod
    def load(cls, conn: sqlite3.Connection, config: CodeKeelConfig, repo_root: Path) -> RuleContext:
        parents, levels = build_parent_map(conn)
        return cls(
            config=config,
            repo_root=repo_root,
            nodes=_load_nodes_map(conn),
            parents=parents,
            levels=levels,
            edges=[
                dict(r)
                for r in conn.execute(
                    "SELECT src, dst, kind, confidence, path, line, via FROM edges ORDER BY path, line, src, dst"
                ).fetchall()
            ],
            notes=[
                dict(r)
                for r in conn.execute(
                    "SELECT node_id, tag, text, line FROM notes ORDER BY node_id, line, tag"
                ).fetchall()
            ],
            file_paths=[
                str(r["path"]) for r in conn.execute("SELECT path FROM files ORDER BY path").fetchall()
            ],
            facts_by_path=_load_facts_by_path(conn),
        )

    def lang_of(self, path: str) -> str:
        return self.facts_by_path.get(path, ("", {}))[0]

    def is_type_only(self, edge: dict[str, Any]) -> bool:
        facts = self.facts_by_path.get(str(edge["path"]), ("", {}))[1]
        return edge["kind"] == "import_type" or (edge["kind"] == "use_type" and not facts.get("from_program"))

    def is_tool_test(self, path: str, line: int) -> bool:
        spans = self.facts_by_path.get(path, ("", {}))[1].get("test_spans", ())
        return any(start <= line <= end for start, end in spans)

    @property
    def has_yaml(self) -> bool:
        return not self.config.auto_partitioned

    @property
    def config_label(self) -> str:
        return self.config.config_path or "codekeel.yaml"

    def subsystem_of(self, node_id: str) -> str:
        """节点所属的子系统；不在索引里或位于子系统之上时返回空串。"""
        if self.levels.get(node_id, 0) < 1:
            return ""
        return ancestor_at_level(node_id, 1, self.parents, self.levels)

    def is_member(self, node_id: str, sub_id: str) -> bool:
        """节点是否是该子系统内部的文件或符号（不含子系统节点本身）。"""
        return self.levels.get(node_id, 0) >= 2 and self.subsystem_of(node_id) == sub_id

    def cross_subsystem_edges(self, kinds: tuple[str, ...]) -> Iterator[tuple[dict[str, Any], str, str]]:
        """给出两端分属不同子系统的连接，以及两端的子系统编号。"""
        for e in self.edges:
            if e["kind"] not in kinds:
                continue
            src_sub = self.subsystem_of(e["src"])
            dst_sub = self.subsystem_of(e["dst"])
            if src_sub and dst_sub and src_sub != dst_sub:
                yield e, src_sub, dst_sub

    def resolve_ref(self, ref: str) -> tuple[str | None, str | None]:
        """把 `sub::Sym`、`path::qual` 或子系统编号解析成 `(节点编号, 所属子系统)`，找不到则为 None。"""
        if ref in self.nodes:
            return ref, self.subsystem_of(ref) or None
        if ref in self.config.subsystems:
            return ref, ref
        if "::" in ref:
            prefix, sym_name = ref.split("::", 1)
            if prefix in self.config.subsystems:
                for nid, n in self.nodes.items():
                    if n.is_planned == 0 and n.name == sym_name and self.is_member(nid, prefix):
                        return nid, prefix
        return None, None
