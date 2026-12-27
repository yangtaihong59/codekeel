"""Shared fixtures and graph-building helpers for Rust resolver test modules."""

from __future__ import annotations

import json
from pathlib import Path

from codekeel.index.builder import IndexBuilder
from codekeel.index.rollup import verify_edge_conservation
from codekeel.index.schema import open_index_db

MANIFEST = '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n'


class Graph:
    def __init__(self, root: Path) -> None:
        self.result = IndexBuilder(root).build()
        conn = open_index_db(self.result.db_path, create=False)
        verify_edge_conservation(conn)
        self.nodes = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM nodes")}
        self.edges = [dict(r) for r in conn.execute("SELECT * FROM edges")]
        self.unresolved = [dict(r) for r in conn.execute("SELECT * FROM unresolved")]
        self.notes = [dict(r) for r in conn.execute("SELECT * FROM notes")]
        conn.close()

    def out(self, src: str, kind: str = "call") -> set[tuple[str, str]]:
        return {(e["dst"], e["confidence"]) for e in self.edges if e["src"] == src and e["kind"] == kind}

    def unknown(self, src: str) -> dict[str, tuple[str, list[str]]]:
        return {
            u["called_name"]: (u["reason"], json.loads(u["candidates"]))
            for u in self.unresolved
            if u["src"] == src
        }


def _build(tmp_path: Path, files: dict[str, str]) -> Graph:
    for rel, content in {"Cargo.toml": MANIFEST, **files}.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return Graph(tmp_path)


def _edges(g: Graph, kind: str) -> set[tuple[str, str, str, int]]:
    return {(e["src"], e["dst"], e["confidence"], e["line"]) for e in g.edges if e["kind"] == kind}


def _with_dep(dep: str = 'reqwest = "0.12"') -> str:
    return f"{MANIFEST}[dependencies]\n{dep}\n"


def _run_body(tmp_path: Path, body: str, extra: str = "") -> Graph:
    return _build(tmp_path, {"src/lib.rs": f"{extra}fn run() {{\n{body}\n}}\n"})
