"""M1b precision regressions: each test pins a false-positive pattern found on real corpora.

Every fixture is self-contained and anonymized; each test has a positive case (edge still
emitted) and a negative case (wrong edge never emitted).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from codekeel.index.builder import IndexBuilder
from codekeel.index.rollup import verify_edge_conservation


def _build(tmp_path: Path, files: dict[str, str]) -> sqlite3.Connection:
    for rel, content in files.items():
        path = tmp_path / "repo" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    db = tmp_path / "out" / "index.db"
    IndexBuilder(tmp_path / "repo", db_path=db).build()
    conn = sqlite3.connect(db)
    verify_edge_conservation(conn)
    return conn


def _calls(conn: sqlite3.Connection, src_suffix: str) -> set[tuple[str, str]]:
    rows = conn.execute("SELECT dst, confidence FROM edges WHERE kind = 'call' AND src LIKE ?", (f"%{src_suffix}",))
    return {(r[0].split("::", 1)[1], r[1]) for r in rows}


def _unresolved(conn: sqlite3.Connection, src_suffix: str) -> set[tuple[str, str]]:
    rows = conn.execute("SELECT called_name, reason FROM unresolved WHERE src LIKE ?", (f"%{src_suffix}",))
    return {(r[0], r[1]) for r in rows}


def test_redefined_qualnames_merge_into_one_node(tmp_path: Path) -> None:
    conn = _build(
        tmp_path,
        {
            "pkg/a.py": (
                "from typing import overload\n"
                "def norm(v): return v\n"
                "class Box:\n"
                "    @property\n"
                "    def size(self) -> int: return 1\n"
                "    @size.setter\n"
                "    def size(self, v: int) -> None: norm(v)\n"
                "    @overload\n"
                "    def get(self, k: int) -> int: ...\n"
                "    @overload\n"
                "    def get(self, k: str) -> str: ...\n"
                "    def get(self, k): return k\n"
            )
        },
    )
    ids = [r[0] for r in conn.execute("SELECT id FROM nodes WHERE path = 'pkg/a.py'")]
    assert ids.count("pkg/a.py::Box.size") == 1
    assert ids.count("pkg/a.py::Box.get") == 1
    assert ("norm", "确定") in _calls(conn, "::Box.size")


def test_super_follows_c3_mro_not_dfs(tmp_path: Path) -> None:
    conn = _build(
        tmp_path,
        {
            "pkg/nodes.py": (
                "class Collector:\n"
                "    def collect(self): return []\n"
                "    def __init__(self): pass\n"
                "class FSCollector(Collector): pass\n"
                "class File(FSCollector): pass\n"
                "class Item(Collector):\n"
                "    def __init__(self): super().__init__()\n"
            ),
            "pkg/py.py": (
                "from pkg.nodes import Collector, File, Item\n"
                "class PyCollector(Collector):\n"
                "    def collect(self): return [1]\n"
                "class Module(File, PyCollector):\n"
                "    def collect(self): return super().collect()\n"
                "class Mixin(Collector): pass\n"
                "class Function(Mixin, Item):\n"
                "    def __init__(self): super().__init__()\n"
            ),
        },
    )
    # Python MRO of Module is Module, File, FSCollector, PyCollector, Collector.
    assert _calls(conn, "::Module.collect") == {("PyCollector.collect", "确定")}
    # Function, Mixin, Item, Collector: Item.__init__ comes before Collector.__init__.
    assert _calls(conn, "::Function.__init__") == {("Item.__init__", "确定")}
    assert _calls(conn, "::Item.__init__") == {("Collector.__init__", "确定")}


def test_with_binds_enter_result_and_rebinding_voids_inferred_type(tmp_path: Path) -> None:
    conn = _build(
        tmp_path,
        {
            "pkg/db.py": (
                "import contextlib\n"
                "from typing import Self\n"
                "class Conn:\n"
                "    def __enter__(self) -> Self: return self\n"
                "    def __exit__(self, *a) -> None: pass\n"
                "    def execute(self, q: str) -> None: pass\n"
                "class Session:\n"
                "    def run(self) -> None: pass\n"
                "class Pool:\n"
                "    def __enter__(self) -> Session: return Session()\n"
                "    def __exit__(self, *a) -> None: pass\n"
                "    def execute(self, q: str) -> None: pass\n"
                "def connect() -> Conn: return Conn()\n"
                "def single() -> None:\n"
                "    with connect() as db:\n"
                "        db.execute('x')\n"
                "def pooled() -> None:\n"
                "    with Pool() as s:\n"
                "        s.run()\n"
                "        s.execute('x')\n"
                "def rebound(raw) -> None:\n"
                "    with contextlib.closing(raw()) as db:\n"
                "        db.execute('a')\n"
                "    with connect() as db:\n"
                "        db.execute('b')\n"
                "def looped(items) -> None:\n"
                "    w = Conn()\n"
                "    for w in items:\n"
                "        w.execute('c')\n"
            )
        },
    )
    assert ("Conn.execute", "推断") in _calls(conn, "::single")
    assert _calls(conn, "::pooled") == {("Pool", "确定"), ("Session.run", "推断")}
    assert not {d for d, c in _calls(conn, "::rebound") if c == "推断"}
    assert ("Conn.execute", "推断") not in _calls(conn, "::looped")


def test_explicit_annotation_is_authoritative(tmp_path: Path) -> None:
    conn = _build(
        tmp_path,
        {
            "pkg/a.py": (
                "class Writer:\n"
                "    def flush(self) -> None: pass\n"
                "class Holder:\n"
                "    def __init__(self, parent) -> None:\n"
                "        self.w: Writer = Writer()\n"
                "        self.w = parent.w\n"
                "        self.v = Writer()\n"
                "        self.v = parent.v\n"
                "    def run(self) -> None:\n"
                "        self.w.flush()\n"
                "        self.v.flush()\n"
                "def make(): return object()\n"
                "def f() -> None:\n"
                "    x: Writer = make()\n"
                "    x.flush()\n"
            )
        },
    )
    run_lines = [r[0] for r in conn.execute("SELECT line FROM edges WHERE kind = 'call' AND src LIKE '%::Holder.run'")]
    assert run_lines == [10]  # `self.w.flush()` (annotated field) only; `self.v` was rebound to unknown
    assert ("Writer.flush", "推断") in _calls(conn, "::f")


def test_union_annotation_blocks_guess_from_one_branch(tmp_path: Path) -> None:
    conn = _build(
        tmp_path,
        {
            "pkg/a.py": (
                "class Null:\n"
                "    def emit(self) -> None: pass\n"
                "class Stream:\n"
                "    def emit(self) -> None: pass\n"
                "class Plugin:\n"
                "    def __init__(self, on: bool) -> None:\n"
                "        if on:\n"
                "            self.h: Stream | Null = Stream()\n"
                "        else:\n"
                "            self.h = Null()\n"
                "        self.n = Null()\n"
                "    def run(self) -> None:\n"
                "        self.h.emit()\n"
                "        self.n.emit()\n"
                "def g(on: bool) -> None:\n"
                "    y: Stream | Null = Null()\n"
                "    y.emit()\n"
            )
        },
    )
    run_lines = [r[0] for r in conn.execute("SELECT line FROM edges WHERE kind = 'call' AND src LIKE '%::Plugin.run'")]
    assert run_lines == [14]  # only `self.n.emit()`; `self.h` is declared as a union
    assert not {d for d, c in _calls(conn, "::g") if c == "推断"}


def test_local_rebinding_shadows_module_level_names(tmp_path: Path) -> None:
    conn = _build(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/config.py": "def load() -> None: pass\n",
            "pkg/a.py": (
                "from pkg import config\n"
                "def helper() -> None: pass\n"
                "def plain() -> None:\n"
                "    helper()\n"
                "    config.load()\n"
                "def subscript(table) -> None:\n"
                "    helper = table['x']\n"
                "    helper()\n"
                "def looped(fns, configs) -> None:\n"
                "    for helper in fns:\n"
                "        helper()\n"
                "    for config in configs:\n"
                "        config.load()\n"
                "def closure(helper, config) -> None:\n"
                "    def inner() -> None:\n"
                "        helper()\n"
                "        config.sub.load()\n"
                "    inner()\n"
                "def lam() -> None:\n"
                "    go = lambda helper: helper()\n"
                "    go(1)\n"
            ),
        },
    )
    assert _calls(conn, "::plain") == {("helper", "确定"), ("load", "确定")}
    assert _calls(conn, "::subscript") == set()
    assert ("helper", "动态") in _unresolved(conn, "::subscript")
    assert _calls(conn, "::looped") == set()
    assert _calls(conn, "::closure.inner") == set()
    assert ("helper", "确定") not in _calls(conn, "::lam")


def test_unknown_base_before_repo_base_blocks_certain_class_method(tmp_path: Path) -> None:
    conn = _build(
        tmp_path,
        {
            "pkg/a.py": (
                "from extlib import Mixin\n"
                "class Base:\n"
                "    @classmethod\n"
                "    def create(cls): return cls()\n"
                "class Clean(Base): pass\n"
                "class Mixed(Mixin, Base): pass\n"
                "def use() -> None:\n"
                "    Clean.create()\n"
                "    Mixed.create()\n"
            )
        },
    )
    assert _calls(conn, "::use") == {("Base.create", "确定")}
    assert ("Mixed.create", "候选") in _unresolved(conn, "::use")


def test_repo_method_candidates_take_precedence_over_callable_field_dynamic(tmp_path: Path) -> None:
    conn = _build(
        tmp_path,
        {
            "pkg/a.py": (
                "from typing import Callable\n"
                "class Resolver:\n"
                "    def resolve(self) -> None: pass\n"
                "class Hooks:\n"
                "    def __init__(self, resolve: Callable[[], None], notify: Callable[[], None]) -> None:\n"
                "        self.resolve = resolve\n"
                "        self.notify = notify\n"
                "def use(p, h) -> None:\n"
                "    p.resolve()\n"
                "    h.notify()\n"
            )
        },
    )
    assert _unresolved(conn, "::use") == {("p.resolve", "常见名"), ("h.notify", "动态")}


def test_cached_facts_from_older_extractor_are_reextracted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "a.py").write_text("def f() -> None: pass\n", encoding="utf-8")
    db = tmp_path / "out" / "index.db"
    builder = IndexBuilder(repo, db_path=db)
    assert builder.build().files_parsed == 1
    assert builder.build().files_cached == 1
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE meta SET value = 'old' WHERE key = 'facts_version'")
    again = builder.build()
    assert (again.files_parsed, again.files_cached) == (1, 0)
    assert not (repo / ".codekeel").exists()  # db_path override keeps read-only repos untouched
