"""Regression tests verifying cross-language HTTP & AFSIM WSF bridges under external tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from program_helpers import mount_adapters, write_tree

from codekeel.extract import wsf_bridge
from codekeel.index.builder import IndexBuilder
from codekeel.index.schema import open_index_db
from codekeel.program.adapter import Request
from codekeel.program.program import Definition, Program, Reference


class _StubPyrightBridgeAdapter:
    name, lang, extensions = "pyright", "python", (".py",)

    def version(self, request: Request) -> str:
        return "stub-pyright 1.0"

    def inputs(self, request: Request) -> tuple[str, ...]:
        return ()

    def analyze(self, request: Request) -> Program:
        return Program(
            files=list(request.files),
            definitions=[
                Definition("py:router", "backend/routes.py", "router", "const", (3, 0, 3, 30)),
                Definition("py:ping", "backend/routes.py", "ping", "function", (5, 0, 7, 25)),
                Definition("py:app", "backend/main.py", "app", "const", (4, 0, 4, 18)),
                Definition("py:call_ping", "backend/main.py", "call_ping", "function", (7, 0, 8, 40)),
                Definition("py:emit_wsf", "backend/wsf_gen.py", "emit_wsf", "function", (1, 0, 2, 60)),
            ],
            references=[
                Reference("backend/main.py", 2, 23, "import", target="py:router"),
            ],
        )


class _StubClangBridgeAdapter:
    name, lang, extensions = "clang", "cpp", (".cpp", ".hpp")

    def version(self, request: Request) -> str:
        return "stub-clang 18.1"

    def inputs(self, request: Request) -> tuple[str, ...]:
        return ()

    def analyze(self, request: Request) -> Program:
        return Program(
            files=list(request.files),
            definitions=[
                Definition("cpp:WsfAirMover", "engine/mover.cpp", "WsfAirMover", "class", (1, 0, 1, 22)),
                Definition(
                    "cpp:WsfScriptPlatformClass",
                    "engine/mover.cpp",
                    "WsfScriptPlatformClass",
                    "class",
                    (2, 0, 7, 2),
                ),
                Definition(
                    "cpp:Register",
                    "engine/mover.cpp",
                    "Register",
                    "method",
                    (4, 4, 6, 5),
                    owner="WsfScriptPlatformClass",
                ),
                Definition(
                    "cpp:DamageFactor",
                    "engine/mover.cpp",
                    "DamageFactor",
                    "function",
                    (8, 0, 9, 1),
                    owner="WsfScriptPlatformClass",
                ),
            ],
            references=[],
        )


def _write_bridge_repo(root: Path, *, use_external_tools: bool) -> None:
    write_tree(
        root,
        {
            "backend/routes.py": (
                "from fastapi import APIRouter\n"
                "\n"
                'router = APIRouter(prefix="/v1")\n'
                "\n"
                '@router.get("/ping")\n'
                "def ping():\n"
                '    return {"ok": True}\n'
            ),
            "backend/main.py": (
                "from fastapi import FastAPI\n"
                "from backend.routes import router\n"
                "\n"
                "app = FastAPI()\n"
                'app.include_router(router, prefix="/api")\n'
                "\n"
                "def call_ping():\n"
                '    return fetchJson("/api/v1/ping")\n'
            ),
            "backend/wsf_gen.py": (
                "def emit_wsf():\n"
                '    return "WSF_AIR_MOVER\\nPLATFORM.DamageFactor()\\n"\n'
            ),
            "frontend/client.ts": (
                "export async function fetchPing() {\n"
                '  return fetch("/api/v1/ping");\n'
                "}\n"
            ),
            "engine/mover.cpp": (
                "class WsfAirMover {};\n"
                "class WsfScriptPlatformClass {\n"
                "public:\n"
                "    void Register() {\n"
                '        AddCoreType("WSF_AIR_MOVER", ut::make_unique<WsfAirMover>());\n'
                "    }\n"
                "};\n"
                'UT_DEFINE_SCRIPT_METHOD(WsfScriptPlatformClass, WsfPlatform, DamageFactor, 0, "double", "") {\n'
                "}\n"
            ),
        },
    )
    tools_block = "tools:\n  python: pyright\n  cpp: clang\n" if use_external_tools else ""
    (root / "codekeel.yaml").write_text(
        f"""schema: codekeel.v2
wsf_bridge: true
http_clients: [fetchJson]
{tools_block}layers:
  0: {{ name: engine }}
  1: {{ name: backend }}
  2: {{ name: frontend }}
subsystems:
  engine: {{ layer: 0, role: 领域, paths: [engine] }}
  backend: {{ layer: 1, role: 用例, paths: [backend] }}
  frontend: {{ layer: 2, role: 接口, paths: [frontend] }}
""",
        encoding="utf-8",
    )


def _read_bridge_summary(db_path: Path) -> dict[str, Any]:
    conn = open_index_db(db_path, create=False)
    try:
        http_nodes = sorted(
            (r["id"], r["parent"]) for r in conn.execute("SELECT id, parent FROM nodes WHERE kind = 'http'")
        )
        http_edges = sorted(
            (r["src"], r["dst"], r["kind"])
            for r in conn.execute("SELECT src, dst, kind FROM edges WHERE dst LIKE 'http:%'")
        )
        wsf_nodes = sorted(
            (r["id"], r["kind"], r["parent"])
            for r in conn.execute("SELECT id, kind, parent FROM nodes WHERE kind IN ('wsf_type', 'wsf_script')")
        )
        wsf_edges = sorted(
            (r["src"], r["dst"], r["kind"])
            for r in conn.execute("SELECT src, dst, kind FROM edges WHERE dst LIKE 'wsf_%'")
        )
        return {
            "http_nodes": http_nodes,
            "http_edges": http_edges,
            "wsf_nodes": wsf_nodes,
            "wsf_edges": wsf_edges,
        }
    finally:
        conn.close()


def test_external_tools_preserve_http_and_wsf_bridges_parity_with_builtin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builtin_root = tmp_path / "builtin"
    _write_bridge_repo(builtin_root, use_external_tools=False)
    builtin_db = tmp_path / "builtin.db"
    IndexBuilder(builtin_root, db_path=builtin_db, no_cache=True).build(force=True)
    builtin_summary = _read_bridge_summary(builtin_db)

    # Sanity-check builtin extracted both HTTP and WSF bridges
    assert builtin_summary["http_nodes"] == [("http:GET /api/v1/ping", "backend/routes.py")]
    assert ("backend/routes.py::ping", "http:GET /api/v1/ping", "provide") in builtin_summary["http_edges"]
    assert ("frontend/client.ts::fetchPing", "http:GET /api/v1/ping", "consume") in builtin_summary["http_edges"]
    assert ("backend/main.py::call_ping", "http:GET /api/v1/ping", "consume") in builtin_summary["http_edges"]
    assert ("wsf_type:WSF_AIR_MOVER", "wsf_type", "engine/mover.cpp") in builtin_summary["wsf_nodes"]
    assert ("wsf_script:WsfPlatform.DamageFactor", "wsf_script", "engine/mover.cpp") in builtin_summary["wsf_nodes"]

    ext_root = tmp_path / "external"
    _write_bridge_repo(ext_root, use_external_tools=True)
    mount_adapters(
        monkeypatch,
        {"python": _StubPyrightBridgeAdapter(), "cpp": _StubClangBridgeAdapter()},
    )
    ext_db = tmp_path / "external.db"
    IndexBuilder(ext_root, db_path=ext_db).build(force=True)
    ext_summary = _read_bridge_summary(ext_db)

    assert ext_summary["http_nodes"] == builtin_summary["http_nodes"]
    assert ext_summary["http_edges"] == builtin_summary["http_edges"]
    assert ext_summary["wsf_nodes"] == builtin_summary["wsf_nodes"]
    # Concrete class provide, script method provide, and Python consumers all preserved
    assert ("engine/mover.cpp::WsfAirMover", "wsf_type:WSF_AIR_MOVER", "provide") in ext_summary["wsf_edges"]
    assert ("engine/mover.cpp::WsfScriptPlatformClass.Register", "wsf_type:WSF_AIR_MOVER", "provide") in ext_summary[
        "wsf_edges"
    ]
    assert (
        "engine/mover.cpp::WsfScriptPlatformClass::DamageFactor",
        "wsf_script:WsfPlatform.DamageFactor",
        "provide",
    ) in ext_summary["wsf_edges"]
    assert ("backend/wsf_gen.py::emit_wsf", "wsf_type:WSF_AIR_MOVER", "consume") in ext_summary["wsf_edges"]
    assert ("backend/wsf_gen.py::emit_wsf", "wsf_script:WsfPlatform.DamageFactor", "consume") in ext_summary[
        "wsf_edges"
    ]


def test_cpp_wsf_fallback_extractor_works_without_tree_sitter_cpp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cpp_file = tmp_path / "mover.cpp"
    cpp_file.write_text(
        "class WsfAirMover {};\n"
        "class WsfScriptPlatformClass {\n"
        "public:\n"
        "    WsfScriptPlatformClass() {\n"
        '        SetClassName("WsfPlatform");\n'
        '        AddMethod(ut::make_unique<DamageFactor_1>("DamageFactor"));\n'
        '        AddCoreType("WSF_AIR_MOVER", ut::make_unique<WsfAirMover>());\n'
        "    }\n"
        "};\n"
        'UT_DEFINE_SCRIPT_METHOD(WsfScriptPlatformClass, WsfPlatform, DamageFactor_1, 0, "double", "") {\n'
        "}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(wsf_bridge, "HAS_TREE_SITTER_CPP", False)
    facts = wsf_bridge.extract_cpp_wsf_facts(cpp_file, "mover.cpp", "abc")
    assert facts is not None
    assert [r.wsf_type for r in facts.wsf_type_regs] == ["WSF_AIR_MOVER"]
    assert facts.wsf_type_regs[0].concrete_class == "WsfAirMover"
    assert any(c.script_name == "WsfPlatform" for c in facts.ut_script_classes)
    assert any(a.exposed_name == "DamageFactor" for a in facts.ut_script_aliases)
    assert [m.method_id for m in facts.ut_script_methods] == ["DamageFactor_1"]
