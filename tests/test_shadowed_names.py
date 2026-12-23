"""A name that may mean something else must never yield a 确定 edge to the wrong definition."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from codekeel.index.builder import IndexBuilder


def _build(tmp_path: Path, files: dict[str, str]) -> sqlite3.Connection:
    for rel, content in files.items():
        path = tmp_path / "repo" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    IndexBuilder(tmp_path / "repo", db_path=tmp_path / "index.db").build()
    return sqlite3.connect(tmp_path / "index.db")


def _calls(conn: sqlite3.Connection, src: str) -> set[tuple[str, str]]:
    return set(conn.execute("SELECT dst, confidence FROM edges WHERE kind = 'call' AND src = ?", (src,)))


def _unresolved(conn: sqlite3.Connection, src: str) -> set[tuple[str, str]]:
    return set(conn.execute("SELECT called_name, reason FROM unresolved WHERE src = ?", (src,)))


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("    def h(): return 1\n    h = g\n    return h()\n", id="reassigned"),
        pytest.param("    def h(): return 1\n    if h:\n        from pkg.b import h\n    return h()\n", id="reimported"),
    ],
)
def test_rebound_inner_function_is_not_certain(tmp_path: Path, body: str) -> None:
    conn = _build(tmp_path, {"pkg/a.py": f"def g(): pass\ndef f():\n{body}", "pkg/b.py": "def h(): pass\n"})
    assert _calls(conn, "pkg/a.py::f") == set()
    rows = conn.execute("SELECT reason, candidates FROM unresolved WHERE src = 'pkg/a.py::f'").fetchall()
    assert rows == [("候选", '["pkg/a.py::f.h"]')]


def test_inner_scope_hides_an_outer_inner_function(tmp_path: Path) -> None:
    source = (
        "def outer():\n"
        "    def h(): pass\n"
        "    def by_param(h): h()\n"
        "    def by_import():\n"
        "        from pkg.b import h\n"
        "        h()\n"
        "    def plain(): h()\n"
    )
    conn = _build(tmp_path, {"pkg/a.py": source, "pkg/b.py": "def h(): pass\n"})
    assert _calls(conn, "pkg/a.py::outer.by_param") == set()
    assert _unresolved(conn, "pkg/a.py::outer.by_param") == {("h", "动态")}
    assert _calls(conn, "pkg/a.py::outer.by_import") == {("pkg/b.py::h", "确定")}
    assert _calls(conn, "pkg/a.py::outer.plain") == {("pkg/a.py::outer.h", "确定")}


def test_self_is_the_instance_only_when_a_method_binds_it(tmp_path: Path) -> None:
    source = (
        "class C:\n"
        "    def run(self): pass\n"
        "    def method(self):\n"
        "        def closure(): self.run()\n"
        "        def own(self): self.run()\n"
        "        class Inner:\n"
        "            def run(self): pass\n"
        "            def outer_self(this): self.run()\n"
        "        self.run()\n"
        "    @staticmethod\n"
        "    def static(self): self.run()\n"
        "    @classmethod\n"
        "    def make(cls): cls.run(None)\n"
    )
    conn = _build(tmp_path, {"pkg/a.py": source})
    certain = {("pkg/a.py::C.run", "确定")}
    for scope in ("C.method", "C.method.closure", "C.method.Inner.outer_self", "C.make"):
        assert _calls(conn, f"pkg/a.py::{scope}") == certain, scope
    for scope in ("C.method.own", "C.static"):
        assert _calls(conn, f"pkg/a.py::{scope}") == set(), scope
        assert _unresolved(conn, f"pkg/a.py::{scope}") == {("self.run", "候选")}, scope


def test_parameter_hides_a_dotted_import(tmp_path: Path) -> None:
    source = "import pkg.a\ndef shadowed(pkg): pkg.a.f()\ndef plain(): pkg.a.f()\n"
    conn = _build(tmp_path, {"pkg/__init__.py": "", "pkg/a.py": "def f(): pass\n", "main.py": source})
    assert _calls(conn, "main.py::shadowed") == set()
    assert _unresolved(conn, "main.py::shadowed") == {("pkg.a.f", "候选")}
    assert _calls(conn, "main.py::plain") == {("pkg/a.py::f", "确定")}


def test_import_after_a_definition_of_the_same_name(tmp_path: Path) -> None:
    files = {
        "pkg/a.py": "def f(): pass\n",
        "pkg/later.py": "def f(): pass\nfrom pkg.a import f\ndef use(): f()\n",
        "pkg/fallback.py": "try:\n    from fast import f\nexcept ImportError:\n    def f(): pass\ndef use(): f()\n",
        "pkg/speedup.py": "def f(): pass\ntry:\n    from fast import f\nexcept ImportError:\n    pass\ndef use(): f()\n",
        "pkg/outside.py": "from pkg.later import f\ndef use(): f()\n",
    }
    conn = _build(tmp_path, files)
    for rel, candidates in (
        ("pkg/later.py", '["pkg/a.py::f", "pkg/later.py::f"]'),
        ("pkg/speedup.py", '["pkg/speedup.py::f"]'),
    ):
        assert _calls(conn, f"{rel}::use") == set(), rel
        rows = conn.execute("SELECT reason, candidates FROM unresolved WHERE src = ?", (f"{rel}::use",)).fetchall()
        assert rows == [("候选", candidates)], rel
    assert _calls(conn, "pkg/fallback.py::use") == {("pkg/fallback.py::f", "确定")}
    assert _calls(conn, "pkg/outside.py::use") == {("pkg/a.py::f", "确定")}


def test_missing_methods_are_reported_unless_an_external_base_may_have_them(tmp_path: Path) -> None:
    source = (
        "from ext import Base, Mixin\n"
        "class Root:\n"
        "    def go(self): pass\n"
        "class Known(Root):\n"
        "    def m(self): self.nowhere()\n"
        "class Unknown(Base):\n"
        "    def m(self): self.nowhere()\n"
        "class Mixed(Mixin, Root):\n"
        "    def m(self): super().go()\n"
        "class SearchMixin:\n"
        "    def m(self): self.go()\n"
    )
    conn = _build(tmp_path, {"pkg/a.py": source})
    assert _unresolved(conn, "pkg/a.py::Known.m") == {("self.nowhere", "动态")}
    assert _unresolved(conn, "pkg/a.py::Unknown.m") == set()
    assert _calls(conn, "pkg/a.py::Mixed.m") == set()
    assert [reason for _, reason in _unresolved(conn, "pkg/a.py::Mixed.m")] == ["候选"]
    rows = conn.execute("SELECT reason, candidates FROM unresolved WHERE src = 'pkg/a.py::SearchMixin.m'").fetchall()
    assert rows == [("候选", '["pkg/a.py::Root.go"]')]
