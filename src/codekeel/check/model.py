"""规则共用的数据：一条检查结果 `CheckIssue` 与一次检查的只读上下文 `RuleContext`。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property
from itertools import chain
from pathlib import Path
from typing import Any

from codekeel.config import CodeKeelConfig, is_rust_path
from codekeel.index.rollup import ancestor_at_level, build_parent_map
from codekeel.index.schema import NodeRecord

# 会形成子系统间依赖的连接类型；K4 的 may_use 与 K5 的层级方向共用。
DEPENDENCY_KINDS = ("call", "import", "import_type", "reexport", "inherit", "implement", "register", "use_type")
IMPORT_KINDS = ("import", "import_type", "reexport")
RUST_TEST_NOTE = "（测试代码，降为提示）"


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


def _load_meta_list(conn: sqlite3.Connection, key: str) -> list[Any]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else []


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
    rust_test_files: frozenset[str]  # 只在测试构建里的 `.rs` 文件，见 `resolve/rust.py`
    rust_external_refs: list[list[Any]]  # 指到仓外的引用，见 `resolve/rust.py`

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
            rust_test_files=frozenset(_load_meta_list(conn, "rust_test_files")),
            rust_external_refs=_load_meta_list(conn, "rust_external_refs"),
        )

    @cached_property
    def forbidden_libraries(self) -> dict[int, set[str]]:
        """`{层号: 该层禁用的外部库}`，库组已展开成具体的库名。"""
        groups = self.config.library_groups
        return {
            number: {lib for entry in layer.forbid for lib in groups.get(entry, (entry,))}
            for number, layer in self.config.layers.items()
        }

    @cached_property
    def _rust_test_sites(self) -> tuple[set[str], set[tuple[str, int]]]:
        """Rust 里写在生产文件内的测试代码：测试符号编号，以及只有测试代码引用的行。"""
        symbols: set[str] = set()
        lines: dict[tuple[str, int], bool] = {}
        for path, (lang, facts) in self.facts_by_path.items():
            if lang != "rust":
                continue
            symbols.update(f"{path}::{s['qualname']}" for s in facts.get("symbols", ()) if s.get("is_test"))
            refs = (facts.get(k, ()) for k in ("imports", "impls", "calls", "type_refs"))
            for fact in chain.from_iterable(refs):
                key = (path, int(fact["line"]))
                lines[key] = lines.get(key, True) and bool(fact.get("is_test"))
        return symbols, {key for key, only_test in lines.items() if only_test}

    def is_rust_test(self, path: str, src: str = "", line: int = 0) -> bool:
        """`path` 第 `line` 行、节点 `src` 处的连接是否来自 Rust 测试代码；其他语言一律为否。"""
        if not is_rust_path(path):
            return False
        symbols, lines = self._rust_test_sites
        return path in self.rust_test_files or src in symbols or (path, line) in lines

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
