"""Regression tests for #301 lexical closure resolution, A7 parameter packing, and from_program A6-A8 parity."""

from __future__ import annotations

from pathlib import Path

import pytest
from program_helpers import mount_adapters, write_tree

from codekeel.check.advice import collect_advice_in_context
from codekeel.config import load_config
from codekeel.index.builder import IndexBuilder
from codekeel.index.schema import open_index_db
from codekeel.program.adapter import Request
from codekeel.program.program import Definition, Program, Reference

_SAMPLE_REG_PY = """\
from typing import Protocol


class Problem:
    pass


def problem_from_exception(exc, *, trace_id="", tool_name="", context=None):
    return Problem()


def normalize_tool_exception(exc, *, tool_name="", channel="internal", actor="system", trace_id=""):
    return problem_from_exception(
        exc,
        trace_id=trace_id,
        tool_name=tool_name,
        context={"channel": channel, "actor": actor},
    )


class UnifiedToolRegistry:
    def normalize_exception(self, exc, *, tool_name="", channel="internal", actor="system", trace_id=""):
        return normalize_tool_exception(
            exc, tool_name=tool_name, channel=channel, actor=actor, trace_id=trace_id
        )

    def call(self, exc):
        return self.normalize_exception(exc)


def build_mcp_tool(registry: UnifiedToolRegistry):
    async def _dispatch(exc):
        try:
            return registry.normalize_exception(exc)
        except RuntimeError as err:
            return registry.normalize_exception(err)

    return _dispatch


def build_shadowed(registry: UnifiedToolRegistry):
    def _inner(registry):
        return registry.normalize_exception(ValueError())

    return _inner


class Dummy:
    def normalize_exception(self, exc):
        return exc


def call_unrelated(d: Dummy, exc):
    return d.normalize_exception(exc)


class Svc:
    @property
    def step1(self):
        return self.step2()

    @property
    def step2(self):
        return leaf_impl()


def entry_prop(s: Svc):
    return s.step1


def leaf_impl():
    return 1


class SingleImplPort(Protocol):
    def execute(self, payload: str) -> str: ...


class OnlyConcreteImpl(SingleImplPort):
    def execute(self, payload: str) -> str:
        return payload.upper()
"""


class _StubPyrightSampleAdapter:
    name, lang, extensions = "pyright", "python", (".py",)

    def version(self, request: Request) -> str:
        return "stub-pyright 1.0"

    def inputs(self, request: Request) -> tuple[str, ...]:
        return ()

    def analyze(self, request: Request) -> Program:
        return Program(
            files=list(request.files),
            definitions=[
                Definition("k:Problem", "app/reg.py", "Problem", "class", (4, 0, 5, 8)),
                Definition("k:pfe", "app/reg.py", "problem_from_exception", "function", (8, 0, 9, 20)),
                Definition("k:nte", "app/reg.py", "normalize_tool_exception", "function", (12, 0, 18, 5)),
                Definition("k:UTR", "app/reg.py", "UnifiedToolRegistry", "class", (21, 0, 28, 44)),
                Definition("k:UTR.ne", "app/reg.py", "normalize_exception", "method", (22, 4, 25, 9), owner="UnifiedToolRegistry"),
                Definition("k:UTR.call", "app/reg.py", "call", "method", (27, 4, 28, 44), owner="UnifiedToolRegistry"),
                Definition("k:build", "app/reg.py", "build_mcp_tool", "function", (31, 0, 38, 20)),
                Definition("k:dispatch", "app/reg.py", "_dispatch", "function", (32, 4, 36, 52), owner="build_mcp_tool"),
                Definition("k:Dummy", "app/reg.py", "Dummy", "class", (48, 0, 50, 18)),
                Definition("k:Dummy.ne", "app/reg.py", "normalize_exception", "method", (49, 4, 50, 18), owner="Dummy"),
                Definition("k:call_un", "app/reg.py", "call_unrelated", "function", (53, 0, 54, 36)),
                Definition("k:Svc", "app/reg.py", "Svc", "class", (57, 0, 64, 26)),
                Definition("k:Svc.s1", "app/reg.py", "step1", "method", (58, 4, 60, 27), owner="Svc"),
                Definition("k:Svc.s2", "app/reg.py", "step2", "method", (62, 4, 64, 26), owner="Svc"),
                Definition("k:entry_prop", "app/reg.py", "entry_prop", "function", (67, 0, 68, 18)),
                Definition("k:leaf", "app/reg.py", "leaf_impl", "function", (71, 0, 72, 12)),
                Definition("k:Port", "app/reg.py", "SingleImplPort", "port", (75, 0, 76, 47)),
                Definition("k:Port.exec", "app/reg.py", "execute", "method", (76, 4, 76, 47), owner="SingleImplPort"),
                Definition("k:Impl", "app/reg.py", "OnlyConcreteImpl", "class", (79, 0, 81, 31)),
                Definition("k:Impl.exec", "app/reg.py", "execute", "method", (80, 4, 81, 31), owner="OnlyConcreteImpl"),
            ],
            references=[
                Reference("app/reg.py", 13, 11, "call", target="k:pfe"),
                Reference("app/reg.py", 23, 15, "call", target="k:nte"),
                Reference("app/reg.py", 28, 20, "call", target="k:UTR.ne"),
                Reference("app/reg.py", 34, 28, "call", target="k:UTR.ne"),
                Reference("app/reg.py", 36, 28, "call", target="k:UTR.ne"),
                Reference("app/reg.py", 54, 13, "call", target="k:Dummy.ne"),
                Reference("app/reg.py", 68, 13, "call", target="k:Svc.s1"),
                Reference("app/reg.py", 60, 20, "call", target="k:Svc.s2"),
                Reference("app/reg.py", 64, 15, "call", target="k:leaf"),
                Reference("app/reg.py", 79, 23, "implement", target="k:Port"),
            ],
        )


def _setup_repo(root: Path, *, use_pyright: bool) -> None:
    write_tree(root, {"app/reg.py": _SAMPLE_REG_PY})
    tools_yaml = "tools:\n  python: pyright\n" if use_pyright else ""
    (root / "codekeel.yaml").write_text(
        f"""schema: codekeel.v2
{tools_yaml}layers:
  0: {{ name: app }}
subsystems:
  app: {{ layer: 0, role: 用例, paths: [app] }}
""",
        encoding="utf-8",
    )


def test_builtin_closure_inheritance_isolates_dummy_and_eliminates_a7_false_positive(tmp_path: Path) -> None:
    root = tmp_path / "builtin_repo"
    _setup_repo(root, use_pyright=False)
    db_path = tmp_path / "builtin.db"
    IndexBuilder(root, db_path=db_path, no_cache=True).build(force=True)
    conn = open_index_db(db_path, create=False)
    try:
        utr_callers = {
            r["src"]
            for r in conn.execute(
                "SELECT src FROM edges WHERE kind = 'call' AND dst = 'app/reg.py::UnifiedToolRegistry.normalize_exception'"
            )
        }
        dummy_callers = {
            r["src"]
            for r in conn.execute(
                "SELECT src FROM edges WHERE kind = 'call' AND dst = 'app/reg.py::Dummy.normalize_exception'"
            )
        }
        shadowed_unres = [
            dict(r)
            for r in conn.execute(
                "SELECT src, called_name FROM unresolved WHERE src = 'app/reg.py::build_shadowed._inner'"
            )
        ]
        assert utr_callers == {
            "app/reg.py::UnifiedToolRegistry.call",
            "app/reg.py::build_mcp_tool._dispatch",
        }
        # Same-named unrelated Dummy class stays strictly isolated
        assert dummy_callers == {"app/reg.py::call_unrelated"}
        # Locally shadowed parameter `registry` must NOT inherit outer type
        assert len(shadowed_unres) == 1
        assert shadowed_unres[0]["called_name"] == "registry.normalize_exception"

        cfg = load_config(root)
        active, _, _, _, _, _ = collect_advice_in_context(conn, cfg, root)
        a7_items = [a for a in active if a.rule == "A7"]
        assert a7_items == []
        a6_about = [a.about for a in active if a.rule == "A6"]
        assert ("app/reg.py::SingleImplPort",) in a6_about
    finally:
        conn.close()


def test_a7_exempts_structured_container_parameter_packing_even_with_single_caller(tmp_path: Path) -> None:
    root = tmp_path / "pack_repo"
    write_tree(
        root,
        {
            "app/pack.py": (
                "def entry(exc, channel, actor):\n"
                "    return hop_one(exc, channel=channel, actor=actor)\n"
                "\n"
                "def hop_one(exc, *, channel='x', actor='y'):\n"
                "    return pack_context(exc, channel=channel, actor=actor)\n"
                "\n"
                "def pack_context(exc, *, channel='x', actor='y'):\n"
                "    return leaf_sink(exc, context={'channel': channel, 'actor': actor})\n"
                "\n"
                "def leaf_sink(exc, *, context=None):\n"
                "    return (exc, context)\n"
            ),
            "codekeel.yaml": (
                "schema: codekeel.v2\n"
                "layers:\n"
                "  0: { name: app }\n"
                "subsystems:\n"
                "  app: { layer: 0, role: 用例, paths: [app] }\n"
            ),
        },
    )
    db_path = tmp_path / "pack.db"
    IndexBuilder(root, db_path=db_path, no_cache=True).build(force=True)
    conn = open_index_db(db_path, create=False)
    try:
        cfg = load_config(root)
        active, _, _, _, _, _ = collect_advice_in_context(conn, cfg, root)
        assert [a for a in active if a.rule == "A7"] == []
    finally:
        conn.close()


def test_program_pyright_mode_a6_a7_a8_respect_decorators_and_protocols_consistently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pyright_repo"
    _setup_repo(root, use_pyright=True)
    mount_adapters(monkeypatch, {"python": _StubPyrightSampleAdapter()})
    db_path = tmp_path / "pyright.db"
    IndexBuilder(root, db_path=db_path, no_cache=True).build(force=True)
    conn = open_index_db(db_path, create=False)
    try:
        cfg = load_config(root)
        active, _, _, _, _, limits = collect_advice_in_context(conn, cfg, root)
        # @property chain is exempted via AST decorator synthesis -> zero A7 false positives!
        assert [a for a in active if a.rule == "A7"] == []
        # A6 also works consistently on Python from_program files via disk AST
        a6_about = [a.about for a in active if a.rule == "A6"]
        assert ("app/reg.py::SingleImplPort",) in a6_about
        # limits must NOT contradict Python A6-A8 execution
        assert not any("A6–A8 不检查由外部工具分析的文件" in lim for lim in limits)
    finally:
        conn.close()
