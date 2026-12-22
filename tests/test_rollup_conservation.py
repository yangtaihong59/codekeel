"""Tests for 5-level edge rollup conservation, width deduplication, and L0->L1->L2->L4 drill-down."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from codekeel.index.builder import IndexBuilder
from codekeel.index.rollup import (
    DrillDownEdge,
    RolledEdge,
    drill_down,
    rollup_edges,
    verify_edge_conservation,
)


def _write_files(root: Path, mapping: dict[str, str]) -> None:
    for rel, content in mapping.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_rollup_conservation_width_and_drill_down(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "codekeel.yaml": """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: ingest, forbid: []}
  2: {name: persistence, forbid: []}
objects:
  primary-state-db:
    kind: store
    owner: persistence.storage
    aliases: [state.sqlite3]
subsystems:
  ingest.pipeline:
    layer: 1
    role: 用例
    paths: [src/app/ingest]
    claim: 导入流水线
  persistence.storage:
    layer: 2
    role: 存储
    paths: [src/app/persistence/storage]
    claim: 主库写入
  persistence.audit:
    planned: true
    layer: 2
    role: 存储
    paths: [src/app/persistence/audit.py]
    claim: 审计记录
""",
            "src/app/__init__.py": "",
            "src/app/persistence/__init__.py": "",
            "src/app/persistence/storage/__init__.py": "",
            "src/app/persistence/storage/commit.py": """\
class Writer:
    def write_row(self, x: int) -> None:
        self._flush()

    def _flush(self) -> None:
        pass


def commit_batch(w: Writer) -> None:
    \"\"\"提交批次。

    Effects: write primary-state-db
    Dispatches: audit -> persistence.audit
    \"\"\"
    w.write_row(1)
    w.write_row(2)
""",
            "src/app/ingest/__init__.py": "",
            "src/app/ingest/run.py": """\
from app.persistence.storage.commit import Writer, commit_batch


def run_ingest() -> None:
    w = Writer()
    # Repeated calls from same function to same target test width deduplication!
    commit_batch(w)
    commit_batch(w)
    commit_batch(w)
""",
        },
    )

    result = IndexBuilder(tmp_path).build()
    assert result.parse_errors == 0
    assert result.edges_count > 0

    conn = sqlite3.connect(str(result.db_path))
    try:
        # 1. Exact edge conservation across L0, L1, L2, L3
        conservation = verify_edge_conservation(conn)
        assert set(conservation.keys()) == {0, 1, 2, 3}
        for level, (cross, intra, total) in conservation.items():
            assert total == result.edges_count
            assert cross + intra == total, f"Failed at L{level}"

        # 2. Width deduplication: run_ingest calls commit_batch 3 times -> raw_count includes all 3,
        #    while width counts distinct (src, dst) pairs only once!
        l2 = rollup_edges(conn, 2)
        run_to_commit = [
            e
            for e in l2.cross_edges
            if e.src == "src/app/ingest/run.py"
            and e.dst == "src/app/persistence/storage/commit.py"
        ]
        assert len(run_to_commit) == 1
        edge_l2 = run_to_commit[0]
        # Distinct pairs:
        #   (run.py, commit.py::Writer) [import]
        #   (run.py, commit.py::commit_batch) [import]
        #   (run.py::run_ingest, commit.py::Writer) [call]
        #   (run.py::run_ingest, commit.py::commit_batch) [call x3 -> width 1]
        assert edge_l2.width == 4
        assert edge_l2.raw_count == 6
        assert edge_l2.by_kind == {"call": 4, "import": 2}
        assert edge_l2.by_confidence == {"确定": 6, "推断": 0, "声明": 0}

        # 3. Drill-down from L0 -> L1 -> L2 -> L4 (Section 2.2)
        l0 = rollup_edges(conn, 0)
        zone_edge = [
            e for e in l0.cross_edges if e.src == "zone:ingest" and e.dst == "zone:persistence"
        ]
        assert len(zone_edge) == 1
        assert zone_edge[0].raw_count == 6

        l1_drill = drill_down(conn, "zone:ingest", "zone:persistence", from_level=0, to_level=1)
        assert len(l1_drill) == 1
        assert isinstance(l1_drill[0], RolledEdge)
        assert l1_drill[0].src == "ingest.pipeline"
        assert l1_drill[0].dst == "persistence.storage"
        assert l1_drill[0].raw_count == 6

        l2_drill = drill_down(
            conn, "ingest.pipeline", "persistence.storage", from_level=1, to_level=2
        )
        assert len(l2_drill) == 1
        assert isinstance(l2_drill[0], RolledEdge)
        assert l2_drill[0].src == "src/app/ingest/run.py"
        assert l2_drill[0].dst == "src/app/persistence/storage/commit.py"

        l4_drill = drill_down(
            conn,
            "src/app/ingest/run.py",
            "src/app/persistence/storage/commit.py",
            from_level=2,
            to_level=4,
        )
        assert len(l4_drill) == 6
        assert all(isinstance(e, DrillDownEdge) for e in l4_drill)
        commit_calls = [
            e
            for e in l4_drill
            if e.src == "src/app/ingest/run.py::run_ingest"
            and e.dst == "src/app/persistence/storage/commit.py::commit_batch"
            and e.kind == "call"
        ]
        assert len(commit_calls) == 3
        assert [c.line for c in commit_calls] == [7, 8, 9]
        assert all(c.confidence == "确定" for c in commit_calls)
    finally:
        conn.close()


def test_self_repo_rollup_conservation(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    db_path = tmp_path / "codekeel_self.db"
    res = IndexBuilder(repo_root, db_path=db_path).build()
    assert res.parse_errors == 0
    assert res.edges_count > 100

    conn = sqlite3.connect(str(db_path))
    try:
        conservation = verify_edge_conservation(conn)
        for level in (0, 1, 2, 3):
            cross, intra, total = conservation[level]
            assert cross + intra == total == res.edges_count
    finally:
        conn.close()
