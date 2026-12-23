"""Positive and negative acceptance tests for Python extraction, notes, and resolution."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from codekeel.extract.notes import parse_docstring
from codekeel.index.builder import IndexBuilder


def _write_files(root: Path, mapping: dict[str, str]) -> None:
    for rel, content in mapping.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _query_edges(conn: sqlite3.Connection, **filters: str) -> list[sqlite3.Row]:
    clauses = [f"{col} = ?" for col in filters]
    sql = "SELECT * FROM edges"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return list(conn.execute(sql, tuple(filters.values())).fetchall())


def _query_unresolved(conn: sqlite3.Connection, **filters: str) -> list[sqlite3.Row]:
    clauses = [f"{col} = ?" for col in filters]
    sql = "SELECT * FROM unresolved"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return list(conn.execute(sql, tuple(filters.values())).fetchall())


def test_docstring_notes_parsing() -> None:
    doc = '''把一批结果原子写入主库，并追加审计记录。

    Args:
        batch: 已通过校验的结果；时间单位为秒。

    Raises:
        DuplicateBatch: 同一 batch_id 的内容不一致。

    Why: 先落盘再确认，
        崩溃后才能整批重试。
    Invariant: 同一 batch_id 重复提交，结果不变。
    Effects: write primary-state-db
    Effects: file /var/log/audit.log
    Dispatches: AuditSinkPort.append -> persistence.audit_ledger, persistence.storage
    '''
    parsed = parse_docstring("src/app/commit.py::commit_batch", doc, doc_start_line=10)
    assert parsed.summary == "把一批结果原子写入主库，并追加审计记录。"
    assert parsed.summary_source == "docstring"
    assert len(parsed.notes) == 5
    tags = [n.tag for n in parsed.notes]
    assert tags == ["Why", "Invariant", "Effects", "Effects", "Dispatches"]
    assert parsed.notes[0].text == "先落盘再确认， 崩溃后才能整批重试。"
    assert len(parsed.effects) == 2
    assert parsed.effects[0].action == "write"
    assert parsed.effects[0].target == "primary-state-db"
    assert parsed.effects[1].action == "file"
    assert len(parsed.dispatches) == 1
    assert parsed.dispatches[0].source == "AuditSinkPort.append"
    assert parsed.dispatches[0].targets == ("persistence.audit_ledger", "persistence.storage")

    empty = parse_docstring("src/app/x.py::f", None, 1)
    assert empty.summary == ""
    assert empty.summary_source == "none"
    assert empty.notes == ()

    tag_only = parse_docstring("src/app/x.py::g", "Why: must keep ordering.", 5)
    assert tag_only.summary == ""
    assert tag_only.summary_source == "none"
    assert len(tag_only.notes) == 1


def test_all_edge_kinds_and_confidence_discrimination(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "codekeel.yaml": """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
  2: {name: storage, forbid: []}
objects:
  primary-state-db:
    kind: store
    owner: persistence.storage
    aliases: [state.sqlite3]
subsystems:
  core.ports:
    layer: 0
    role: 端口
    paths: [src/app/core]
    claim: 端口定义
  persistence.storage:
    layer: 2
    role: 存储
    paths: [src/app/storage]
    claim: 主存储
  persistence.audit_ledger:
    planned: true
    layer: 2
    role: 存储
    paths: [src/app/audit_ledger.py]
    claim: 审计账本
  ingest.pipeline:
    layer: 1
    role: 用例
    paths: [src/app/ingest]
    claim: 导入流程
""",
            "src/app/__init__.py": "",
            "src/app/core/__init__.py": "",
            "src/app/core/ports.py": """\
from abc import ABC, abstractmethod
from typing import Protocol


class AuditSinkPort(Protocol):
    def append(self, event: str) -> None: ...


class BaseStore(ABC):
    @abstractmethod
    def flush(self) -> None: ...
""",
            "src/app/storage/__init__.py": """\
from .commit import Writer, commit_batch, make_writer

__all__ = ["Writer", "commit_batch", "make_writer"]
""",
            "src/app/storage/commit.py": """\
from __future__ import annotations
import sqlite3
from typing import TYPE_CHECKING

from app.core.ports import AuditSinkPort, BaseStore

if TYPE_CHECKING:
    from app.ingest.models import Batch


class BaseWriter:
    def prepare(self) -> None:
        pass


class Writer(BaseWriter, BaseStore):
    def prepare(self) -> None:
        super().prepare()

    def write(self, data: str) -> None:
        self.prepare()

    def flush(self) -> None:
        conn = sqlite3.connect("state.sqlite3")
        conn.execute("INSERT INTO log VALUES (1)")
        conn.commit()


def make_writer() -> Writer:
    return Writer()


def commit_batch(batch: Batch, sink: AuditSinkPort) -> None:
    \"\"\"原子写入批次。

    Effects: write primary-state-db
    Dispatches: AuditSinkPort.append -> persistence.audit_ledger
    \"\"\"
    w = Writer()
    w.write("ok")
    sink.append("done")
""",
            "src/app/ingest/__init__.py": "",
            "src/app/ingest/models.py": """\
class Batch:
    def validate(self) -> bool:
        return True
""",
            "src/app/ingest/run.py": """\
from __future__ import annotations
from typing import Optional

from app.storage import Writer, commit_batch, make_writer
from app.core.ports import AuditSinkPort
from app.ingest.models import Batch


class Registry:
    def add(self, fn) -> None:
        pass


registry = Registry()


class Runner:
    writer_field: Writer

    def __init__(self, sink: AuditSinkPort) -> None:
        self.writer = Writer()
        self.sink = sink

    def execute(self, batch: Optional[Batch]) -> None:
        self._helper()
        self.writer.write("from_init")
        self.writer_field.write("from_class_ann")
        self.sink.append("evt")
        if batch is not None:
            batch.validate()
        w = make_writer()
        w.write("from_return_type")
        commit_batch(batch, self.sink)

    def _helper(self) -> None:
        pass


def handle_done() -> None:
    pass


def wire() -> None:
    registry.add(handle_done)
""",
        },
    )

    builder = IndexBuilder(tmp_path)
    result = builder.build()
    assert result.parse_errors == 0
    assert result.auto_partitioned is False

    conn = sqlite3.connect(str(result.db_path))
    conn.row_factory = sqlite3.Row
    try:
        # 1. import_type under `if TYPE_CHECKING:`
        import_types = _query_edges(conn, kind="import_type")
        assert any(
            e["src"] == "src/app/storage/commit.py" and e["dst"] == "src/app/ingest/models.py::Batch"
            for e in import_types
        )

        # 2. reexport in __init__.py and `via` chased on consumer import & call
        reexports = _query_edges(conn, kind="reexport")
        assert any(
            e["src"] == "src/app/storage/__init__.py"
            and e["dst"] == "src/app/storage/commit.py::commit_batch"
            for e in reexports
        )
        run_imports = _query_edges(conn, src="src/app/ingest/run.py", kind="import")
        commit_imp = [e for e in run_imports if e["dst"] == "src/app/storage/commit.py::commit_batch"]
        assert len(commit_imp) == 1
        assert commit_imp[0]["via"] == "src/app/storage/__init__.py"

        # 3. inherit vs implement
        inherits = _query_edges(conn, src="src/app/storage/commit.py::Writer", kind="inherit")
        assert [e["dst"] for e in inherits] == ["src/app/storage/commit.py::BaseWriter"]
        implements = _query_edges(conn, src="src/app/storage/commit.py::Writer", kind="implement")
        assert [e["dst"] for e in implements] == ["src/app/core/ports.py::BaseStore"]

        # 4. use_type
        use_types = _query_edges(conn, src="src/app/storage/commit.py::commit_batch", kind="use_type")
        assert {e["dst"] for e in use_types} == {
            "src/app/ingest/models.py::Batch",
            "src/app/core/ports.py::AuditSinkPort",
        }

        # 5. 确定 calls: super(), self.method(), constructor, reexported imported call
        super_calls = _query_edges(conn, src="src/app/storage/commit.py::Writer.prepare", kind="call")
        assert any(
            e["dst"] == "src/app/storage/commit.py::BaseWriter.prepare" and e["confidence"] == "确定"
            for e in super_calls
        )
        self_calls = _query_edges(conn, src="src/app/storage/commit.py::Writer.write", kind="call")
        assert any(
            e["dst"] == "src/app/storage/commit.py::Writer.prepare" and e["confidence"] == "确定"
            for e in self_calls
        )
        exec_calls = _query_edges(conn, src="src/app/ingest/run.py::Runner.execute", kind="call")
        assert any(
            e["dst"] == "src/app/ingest/run.py::Runner._helper" and e["confidence"] == "确定"
            for e in exec_calls
        )
        chased_call = [
            e for e in exec_calls if e["dst"] == "src/app/storage/commit.py::commit_batch"
        ]
        assert len(chased_call) == 1
        assert chased_call[0]["confidence"] == "确定"
        assert chased_call[0]["via"] == "src/app/storage/__init__.py"

        init_calls = _query_edges(conn, src="src/app/ingest/run.py::Runner.__init__", kind="call")
        assert any(
            e["dst"] == "src/app/storage/commit.py::Writer" and e["confidence"] == "确定"
            for e in init_calls
        )

        # 6. 推断 calls: Optional[Batch], self.writer (from __init__), self.writer_field (class ann),
        #    self.sink (Protocol param in __init__), local return type propagation `w = make_writer(); w.write()`
        inferred_exec = [e for e in exec_calls if e["confidence"] == "推断"]
        inferred_dsts = [e["dst"] for e in inferred_exec]
        assert inferred_dsts.count("src/app/storage/commit.py::Writer.write") == 3
        assert "src/app/core/ports.py::AuditSinkPort.append" in inferred_dsts
        assert "src/app/ingest/models.py::Batch.validate" in inferred_dsts

        # 7. register edge
        regs = _query_edges(conn, src="src/app/ingest/run.py::wire", kind="register")
        assert len(regs) == 1
        assert regs[0]["dst"] == "src/app/ingest/run.py::handle_done"
        assert regs[0]["via"] == "registry.add"

        # 8. Effects write edge + direct sqlite alias write edge
        eff_writes = _query_edges(conn, src="src/app/storage/commit.py::commit_batch", kind="write")
        assert any(
            e["dst"] == "object:primary-state-db" and e["via"] == "Effects"
            for e in eff_writes
        )
        alias_writes = _query_edges(conn, src="src/app/storage/commit.py::Writer.flush", kind="write")
        assert any(
            e["dst"] == "object:primary-state-db" and e["via"] == "state.sqlite3"
            for e in alias_writes
        )

        # 9. Dispatches -> 声明 edge
        dispatches = _query_edges(
            conn,
            src="src/app/storage/commit.py::commit_batch",
            kind="call",
            confidence="声明",
        )
        assert len(dispatches) == 1
        assert dispatches[0]["dst"] == "persistence.audit_ledger"
        assert dispatches[0]["via"] == "AuditSinkPort.append"
    finally:
        conn.close()


def test_negative_anti_hallucination_unresolved_and_external(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/models.py": """\
class A:
    def save(self) -> None:
        pass

    def get(self, k: str):
        return k


class B:
    def save(self) -> None:
        pass
""",
            "pkg/runner.py": """\
import json


class CallbackHolder:
    def __init__(self, fn) -> None:
        self.callback = fn

    def trigger(self, x) -> None:
        self.callback(x)


def call_ambiguous_save(obj) -> None:
    obj.save()


def call_common_get(data) -> None:
    data.get("k")


def call_external_json(x) -> str:
    return json.dumps(x)


def call_dynamic_dispatch(d, k, fn) -> None:
    d[k]()
    getattr(d, "save")()
    fn(1)
""",
        },
    )

    result = IndexBuilder(tmp_path).build()
    conn = sqlite3.connect(str(result.db_path))
    conn.row_factory = sqlite3.Row
    try:
        # 1. Ambiguous obj.save() -> 0 call edges, 1 unresolved row reason="候选" with both candidates
        assert _query_edges(conn, src="pkg/runner.py::call_ambiguous_save", kind="call") == []
        amb = _query_unresolved(conn, src="pkg/runner.py::call_ambiguous_save")
        assert len(amb) == 1
        assert amb[0]["reason"] == "候选"
        assert json.loads(amb[0]["candidates"]) == [
            "pkg/models.py::A.save",
            "pkg/models.py::B.save",
        ]

        # 2. Unannotated data.get("k") when repo defines A.get -> 0 call edges, 1 unresolved reason="常见名"
        assert _query_edges(conn, src="pkg/runner.py::call_common_get", kind="call") == []
        common = _query_unresolved(conn, src="pkg/runner.py::call_common_get")
        assert len(common) == 1
        assert common[0]["reason"] == "常见名"
        assert json.loads(common[0]["candidates"]) == ["pkg/models.py::A.get"]

        # 3. self.callback(x) where self.callback = fn in __init__ -> 0 call edges, 1 unresolved reason="动态"
        assert _query_edges(conn, src="pkg/runner.py::CallbackHolder.trigger", kind="call") == []
        cb = _query_unresolved(conn, src="pkg/runner.py::CallbackHolder.trigger")
        assert len(cb) == 1
        assert cb[0]["reason"] == "动态"

        # 4. json.dumps(x) -> external call: 0 edges, 0 unresolved
        assert _query_edges(conn, src="pkg/runner.py::call_external_json", kind="call") == []
        assert _query_unresolved(conn, src="pkg/runner.py::call_external_json") == []

        # 5. Dynamic subscript, getattr()(), and param call -> all 动态
        dyn = _query_unresolved(conn, src="pkg/runner.py::call_dynamic_dispatch")
        assert len(dyn) == 3
        assert all(row["reason"] == "动态" for row in dyn)
    finally:
        conn.close()


def test_reexport_chains_cycle_safety_local_imports_and_decorators(tmp_path: Path) -> None:
    _write_files(
        tmp_path,
        {
            "app/__init__.py": "from .sub import compute\n",
            "app/sub/__init__.py": "from .impl import compute\n",
            "app/sub/impl.py": """\
class Factory:
    @classmethod
    def build(cls) -> "Factory":
        return cls()

    def run(self) -> int:
        def inner() -> int:
            return self._step()
        return inner()

    def _step(self) -> int:
        return 1


def compute(f: Factory | None) -> int:
    if f is not None:
        return f.run()
    return 0
""",
            "app/cyc_a/__init__.py": "from app.cyc_b import ghost\n",
            "app/cyc_b/__init__.py": "from app.cyc_a import ghost\n",
            "app/web.py": """\
class Router:
    def get(self, path: str):
        def deco(fn):
            return fn
        return deco


router = Router()


@router.get("/items")
def list_items() -> int:
    from app import compute
    f = _pick_ambiguous(True)
    f.run()
    return compute(None)


def _pick_ambiguous(flag: bool):
    from app.sub.impl import Factory
    if flag:
        x = Factory()
    else:
        x = Router()
    x.run()
    return x
""",
        },
    )

    result = IndexBuilder(tmp_path).build()
    assert result.parse_errors == 0
    conn = sqlite3.connect(str(result.db_path))
    conn.row_factory = sqlite3.Row
    try:
        # Multi-hop reexport chain populates `via` with both __init__.py hops
        local_imp = _query_edges(conn, src="app/web.py::list_items", kind="import")
        assert len(local_imp) == 1
        assert local_imp[0]["dst"] == "app/sub/impl.py::compute"
        assert local_imp[0]["via"] == "app/__init__.py -> app/sub/__init__.py"

        # Local import call resolves as 确定 with full via chain
        local_call = _query_edges(
            conn,
            src="app/web.py::list_items",
            dst="app/sub/impl.py::compute",
            kind="call",
        )
        assert len(local_call) == 1
        assert local_call[0]["confidence"] == "确定"
        assert local_call[0]["via"] == "app/__init__.py -> app/sub/__init__.py"

        # @router.get decorator emits register edge pointing to list_items
        regs = _query_edges(conn, src="app/web.py", dst="app/web.py::list_items", kind="register")
        assert len(regs) == 1
        assert regs[0]["via"] == "router.get"

        # `cls()` inside @classmethod resolves as 确定 call to Factory
        cls_call = _query_edges(
            conn,
            src="app/sub/impl.py::Factory.build",
            dst="app/sub/impl.py::Factory",
            kind="call",
        )
        assert len(cls_call) == 1
        assert cls_call[0]["confidence"] == "确定"

        # PEP 604 union `Factory | None` infers Factory.run
        union_call = _query_edges(
            conn,
            src="app/sub/impl.py::compute",
            dst="app/sub/impl.py::Factory.run",
            kind="call",
        )
        assert len(union_call) == 1
        assert union_call[0]["confidence"] == "推断"

        # Nested closure inside method resolves `self._step()` as 确定
        nested_self = _query_edges(
            conn,
            src="app/sub/impl.py::Factory.run.inner",
            dst="app/sub/impl.py::Factory._step",
            kind="call",
        )
        assert len(nested_self) == 1
        assert nested_self[0]["confidence"] == "确定"

        # Conflicting assignments `x = Factory()` vs `x = Router()` MUST NOT guess `x.run()`
        assert (
            _query_edges(
                conn,
                src="app/web.py::_pick_ambiguous",
                dst="app/sub/impl.py::Factory.run",
                kind="call",
            )
            == []
        )
        amb_run = _query_unresolved(conn, src="app/web.py::_pick_ambiguous")
        assert len(amb_run) == 1
        assert amb_run[0]["reason"] == "候选"
        assert json.loads(amb_run[0]["candidates"]) == ["app/sub/impl.py::Factory.run"]
    finally:
        conn.close()


def test_monorepo_nested_src_roots_resolve_imports_and_calls(tmp_path: Path) -> None:
    files = {
        "backend/src/demo/__init__.py": "",
        "backend/src/demo/storage/__init__.py": "",
        "backend/src/demo/storage/records.py": "def read_record(rid: str) -> dict:\n    return {'id': rid}\n",
        "backend/src/demo/http/__init__.py": "",
        "backend/src/demo/http/api.py": (
            "from demo.storage.records import read_record\n\n"
            "def handle_get(rid: str) -> dict:\n"
            "    return read_record(rid)\n"
        ),
        "mcp/src/demo/mcp_server.py": (
            "from demo.storage.records import read_record\n\n"
            "def mcp_get(rid: str) -> dict:\n"
            "    return read_record(rid)\n"
        ),
    }
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    builder = IndexBuilder(tmp_path)
    builder.build()
    conn = sqlite3.connect(str(builder.db_path))
    conn.row_factory = sqlite3.Row
    try:
        edges = _query_edges(
            conn,
            dst="backend/src/demo/storage/records.py::read_record",
            kind="call",
        )
        srcs = {e["src"] for e in edges}
        assert srcs == {
            "backend/src/demo/http/api.py::handle_get",
            "mcp/src/demo/mcp_server.py::mcp_get",
        }
        assert all(e["confidence"] == "确定" for e in edges)
    finally:
        conn.close()


def test_submodule_import_from_a_directory_without_init(tmp_path: Path) -> None:
    """A directory without `__init__.py` is still a package; calls through its submodules must not vanish."""
    files = {
        "low/impl.py": "def a(x): pass\n",
        "low/near.py": "from . import impl\ndef c(): impl.a(1)\n",
        "high/api.py": "from low import impl as i\nfrom low import missing\ndef b(): i.a(1); missing.a(1)\n",
    }
    _write_files(tmp_path, files)
    db = tmp_path / "index.db"
    IndexBuilder(tmp_path, db_path=db).build()
    calls = sqlite3.connect(db).execute("SELECT src, dst, confidence FROM edges WHERE kind = 'call' ORDER BY src")
    assert calls.fetchall() == [
        ("high/api.py::b", "low/impl.py::a", "确定"),
        ("low/near.py::c", "low/impl.py::a", "确定"),
    ]
