"""Tests for Clang (libclang) C/C++ adapter and compile_commands loader."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from program_helpers import write_file, write_tree

from codekeel.config import auto_partition_config
from codekeel.extract.cpp import HAS_TREE_SITTER_CPP, extract_cpp_file
from codekeel.program.adapter import Request, ToolError
from codekeel.program.clang import ClangAdapter, RawRef, TuResult, merge_tu_results
from codekeel.program.compile_commands import (
    build_compile_units,
    find_compile_commands,
    find_resource_headers,
    normalize_compile_flags,
    read_compile_database,
)
from codekeel.program.graph import program_to_graph
from codekeel.program.program import Blind, Definition
from codekeel.resolve.cpp import resolve_cpp_repo


def _has_libclang() -> bool:
    try:
        from clang import cindex as ci
        ci.conf.get_cindex_library()
        return True
    except (ImportError, OSError, RuntimeError, AttributeError):
        return False


HAS_LIBCLANG = _has_libclang()
needs_libclang = pytest.mark.skipif(not HAS_LIBCLANG, reason="libclang is not available")
needs_both_cpp = pytest.mark.skipif(
    not (HAS_LIBCLANG and HAS_TREE_SITTER_CPP), reason="libclang and tree-sitter-cpp are required"
)


def _write_cc(root: Path, entries: list[dict[str, str]]) -> None:
    write_file(root, "compile_commands.json", json.dumps(entries))


def test_normalize_gcc_and_msvc_flags(tmp_path: Path) -> None:
    write_file(tmp_path, "build/flags.rsp", "-DFROM_RSP=1 -I../extra\n")
    g = normalize_compile_flags({
        "directory": str(tmp_path / "build"), "file": str(tmp_path / "src/app.cpp"),
        "command": (
            "/usr/bin/g++ -I../include -isystem ../third_party @flags.rsp -std=c++20 -x c++ "
            "-include ../pre.h --sysroot=/sys -target x86_64-linux-gnu -fno-rtti -fno-exceptions "
            "-O2 -g3 -Wall -Wlogical-op -Werror=return-type -fconserve-stack -march=native "
            "-MD -MF app.d -o app.o -c ../src/app.cpp"
        ),
    }, resource_dir="/opt/clang/18")
    res = lambda rel: str((tmp_path / rel).resolve())
    assert all(tok in g for tok in (
        f"-I{res('include')}", f"-I{res('extra')}", "-isystem", res("third_party"), "-include", res("pre.h"),
        "-DFROM_RSP=1", "-std=c++20", "-x", "c++", "--sysroot=/sys", "-target", "x86_64-linux-gnu",
        "-fno-rtti", "-fno-exceptions", "-resource-dir=/opt/clang/18",
    ))
    dropped_g = ("-c", "-o", "app.o", "-MD", "-MF", "app.d", "-O2", "-g3", "-Wall",
                 "-Wlogical-op", "-Werror=return-type", "-fconserve-stack", "-march=native")
    assert not any(d in g for d in dropped_g) and not any(tok.endswith("app.cpp") for tok in g)

    m = normalize_compile_flags({
        "directory": str(tmp_path), "file": str(tmp_path / "src/main.cpp"),
        "arguments": [
            "C:\\MSVC\\cl.exe", "/nologo", "/Iinclude", "/I", "deps/inc", "/external:Ithird",
            "/external:I", "ext2", "/DWIN32", "/D", "UNICODE=1", "/UDEBUG", "/FIpre.h",
            "/std:c++latest", "/EHsc", "/W4", "/WX", "/Foobj/m.obj", "/c", "src/main.cpp",
        ],
    }, extra_args=("-idirafter", "/usr/lib/gcc/include"))
    assert all(k in m for k in (
        f"-I{res('include')}", f"-I{res('deps/inc')}", res("third"), res("ext2"), "-DWIN32", "-DUNICODE=1",
        "-UDEBUG", "-include", res("pre.h"), "-std=c++23", "-fms-extensions", "-fms-compatibility",
        "-idirafter", "/usr/lib/gcc/include",
    ))
    dropped_m = ("/nologo", "/EHsc", "/W4", "/WX", "/Foobj/m.obj", "/c", "/Iinclude", "/DWIN32")
    assert not any(d in m for d in dropped_m) and not any(tok.endswith("main.cpp") for tok in m)


def test_find_compile_commands_and_read_units(tmp_path: Path) -> None:
    (repo := tmp_path / "cpp_repo").mkdir()
    assert find_compile_commands(repo) is None
    with pytest.raises(ToolError, match="未找到指定的 compile_commands.json"):
        find_compile_commands(repo, explicit="missing/compile_commands.json")
    build_cc = write_file(repo, "build/compile_commands.json", "[]")
    assert find_compile_commands(repo) == build_cc.resolve()
    root_cc = write_file(repo, "compile_commands.json", "[]")
    assert find_compile_commands(repo) == root_cc.resolve()
    assert find_compile_commands(repo, explicit="build") == build_cc.resolve()
    with pytest.raises(ToolError, match="JSON 数组"):
        read_compile_database(write_file(tmp_path, "bad.json", '{"not": "a list"}'))
    write_tree(repo, {"src/a.cpp": "int a() { return 1; }\n", "src/b.cpp": "int b() { return 2; }\n"})
    _write_cc(repo, [
        {"directory": str(repo), "file": f, "command": f"g++ -std=c++17 -c {f}"}
        for f in ("src/a.cpp", "src/a.cpp", "src/b.cpp")
    ])
    entries = read_compile_database(root_cc)
    units = build_compile_units(entries, repo, repo, frozenset({"src/a.cpp"}))
    assert len(entries) == 3 and [rel for _, rel, _ in units] == ["src/a.cpp"]


def test_find_resource_headers_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (bad_res := tmp_path / "bad_res").mkdir()
    with pytest.raises(ToolError, match="stddef.h"):
        find_resource_headers("clang version 18.1.1", {"resource_dir": str(bad_res)})
    clang_dir = tmp_path / "18"
    write_file(clang_dir, "include/stddef.h", "")
    exp_res = ((f"-resource-dir={clang_dir}",), "")
    assert find_resource_headers("clang version 18.1.1", {"resource_dir": str(clang_dir)}) == exp_res
    q_attr = "codekeel.program.compile_commands._query_dir"
    monkeypatch.setattr(q_attr, lambda exe, _f: clang_dir if exe == "clang-18" else None)
    assert find_resource_headers("clang version 18.1.1", {}) == exp_res
    write_file(gcc_inc := tmp_path / "gcc_inc", "stddef.h", "")
    monkeypatch.setattr(q_attr, lambda exe, _f: gcc_inc if exe == "gcc" else None)
    monkeypatch.setattr(Path, "glob", lambda self, _pat: iter(()))
    args_gcc, warn_gcc = find_resource_headers("clang version 99.0.0", {})
    assert args_gcc == ("-idirafter", str(gcc_inc))
    assert "GCC" in warn_gcc and "libclang-common-99-dev" in warn_gcc
    monkeypatch.setattr(q_attr, lambda *_a: None)
    args_none, warn_none = find_resource_headers("clang version 99.0.0", {})
    assert args_none == () and "stddef.h" in warn_none and "libclang-common-99-dev" in warn_none


def test_merge_tu_results_and_adapter_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h, c, t = "include/foo.hpp", "src/foo.cpp", "tests/foo_test.cpp"
    port_def = Definition("c:@S@Runner", h, "Runner", "port", (2, 0, 5, 1))
    arg_def = Definition("c:@S@Arg", h, "Arg", "class", (7, 0, 7, 14))
    decl = Definition("c:@S@Foo@F@run#I#", h, "run", "method", (10, 4, 10, 26),
                      "Foo", "int run(Arg)", "/// Compute result.", False)
    impl = Definition("c:@S@Foo@F@run#I#", c, "run", "method", (4, 0, 12, 1),
                      "Foo", "int run(Arg)", "", True)
    tmpl = Definition("c:@FT@>1#Twrap#t0.0#", h, "wrap", "function", (20, 0, 22, 1))
    fn_mac = Definition("c:include/foo.hpp@macro@M", h, "M", "function", (1, 0, 1, 15))
    tu1 = TuResult(
        {h, c},
        [(port_def, True), (arg_def, True), (decl, False), (impl, True), (tmpl, True), (fn_mac, True)],
        [RawRef(c, 1, 0, "import", (h,)), RawRef(h, 9, 15, "inherit", ("c:@S@Runner",)),
         RawRef(h, 10, 12, "use", ("c:@S@Arg",), source=impl.key),
         RawRef(c, 6, 4, "call", ("c:@F@wrap<#I>#I#", tmpl.key), source=impl.key),
         RawRef(c, 7, 4, "macro", (fn_mac.key,), source=impl.key),
         RawRef(c, 8, 4, "call", external="std::memcpy", source=impl.key)],
        [Blind(h, 21, "step", "dependent_call")], [],
    )
    tu2 = TuResult(
        {h, t}, [(decl, False), (tmpl, True)], [RawRef(t, 1, 0, "import", (h,))],
        [Blind(h, 21, "step", "dependent_call")], [f"{t}:2: 'missing.h' file not found"],
    )
    prog = merge_tu_results([h, c, "src/unused.cpp", t], [tu1, tu2])
    assert prog.files == [h, c, t] and list(prog.uncovered) == ["src/unused.cpp"]
    assert prog.test_regions == {t: [(1, 1)]}
    run_def = next(d for d in prog.definitions if d.name == "run")
    assert (run_def.path, run_def.span, run_def.doc, run_def.is_public) == (
        c, (4, 0, 12, 1), "/// Compute result.", False
    )
    assert {(r.role, r.target, r.source) for r in prog.references if r.target} >= {
        ("implement", "c:@S@Runner", ""), ("call", fn_mac.key, ""),
        ("use", "c:@S@Arg", impl.key), ("call", tmpl.key, ""),
    }
    assert len(prog.blind) == 1 and len(prog.warnings) == 1 and "missing.h" in prog.warnings[0]

    adapter, req = ClangAdapter(), Request(tmp_path, ("a.cpp",), tmp_path / "work", {})
    assert list(adapter.inputs(req)) == []
    monkeypatch.setattr(ClangAdapter, "version", lambda self, _r: "clang version 18.1.1")
    with pytest.raises(ToolError, match="compile_commands.json"):
        adapter.analyze(req)
    write_file(tmp_path, "compile_commands.json", "[]")
    assert list(adapter.inputs(req)) == ["compile_commands.json"]


@needs_libclang
def test_clang_cpp_features_and_blinds(tmp_path: Path) -> None:
    write_tree(tmp_path, {
        "include/base.hpp": (
            "#pragma once\n#define SCALE 10\n#define MUL(a, b) ((a) * (b))\n"
            "namespace demo { inline namespace v1 {\n"
            "struct Runner { virtual ~Runner() = default; virtual int run(int x) const = 0; };\n"
            "struct Input { int v; };\n"
            "struct Base : public Runner { Base(); Base(const Base&) = delete;\n"
            "    int run(int x) const override; virtual int compute(Input in) const; };\n"
            "template <typename T> void only_one(T x) { (void)x; }\n"
            "template <typename T> void ambig(T x) { (void)x; }\ninline void ambig(int x) { (void)x; }\n"
            "template <typename T> struct Box { T val;\n"
            "    template <typename U> void apply(U u) {\n"
            "        u.run(); demo::v1::only_one(val);\n        ambig(val);\n"
            "        int c = int(val); (void)c;\n    }\n};\nint free_api(int a);\n} }\n"
        ),
        "src/impl.cpp": (
            '#include "base.hpp"\nnamespace demo { inline namespace v1 {\n'
            "namespace { int local_helper(int v) { return v + 1; } }\nBase::Base() {}\n"
            "int Base::run(int x) const { return compute(Input{x}); }\n"
            "int Base::compute(Input in) const { return MUL(in.v, SCALE) + local_helper(in.v); }\n"
            "struct Derived : public Base { int compute(Input in) const override { return 0; } };\n"
            "int free_api(int a) {\n"
            "    Derived d; int (*fp)(int) = &local_helper; return d.run(a) + fp(a);\n}\n} }\n"
        ),
        "tests/api_test.cpp": (
            '#include "base.hpp"\n#include <stddef.h>\n'
            "int test_api(int x) { return demo::v1::free_api(x); }\n"
        ),
        "src/orphan.cpp": "int orphan() { return 0; }\n",
        "include/orphan.hpp": "#pragma once\nstruct Orphan {};\n",
    })
    _write_cc(tmp_path, [
        {"directory": str(tmp_path), "file": str(tmp_path / "src/impl.cpp"),
         "command": f"g++ -std=c++17 -Iinclude -Wall -Wlogical-op -c {tmp_path / 'src/impl.cpp'} -o impl.o"},
        {"directory": str(tmp_path), "file": str(tmp_path / "tests/api_test.cpp"),
         "command": f"g++ -std=c++17 -Iinclude -c {tmp_path / 'tests/api_test.cpp'} -o api_test.o"},
    ])
    files = ("include/base.hpp", "include/orphan.hpp", "src/impl.cpp", "src/orphan.cpp", "tests/api_test.cpp")
    adapter = ClangAdapter()
    prog = adapter.analyze(Request(tmp_path, files, tmp_path, {"jobs": 1}))
    assert prog == adapter.analyze(Request(tmp_path, files, tmp_path, {"jobs": 2}))
    assert "clang" in adapter.version(Request(tmp_path, files, tmp_path, {})).lower()
    # User-space `pip install libclang` on Linux without `libclang-common-*-dev` cleanly borrows GCC builtin headers.
    assert [w for w in prog.warnings if "已借用 GCC 内置头" not in w] == []
    assert prog.files == ["include/base.hpp", "src/impl.cpp", "tests/api_test.cpp"]
    assert set(prog.uncovered) == {"include/orphan.hpp", "src/orphan.cpp"}
    assert prog.test_regions == {"tests/api_test.cpp": [(1, 3)]}

    defs = {d.key: d for d in prog.definitions}
    assert len(defs) == len(prog.definitions)
    assert any(d.name == "Runner" and d.kind == "port" for d in prog.definitions)
    assert len([d for d in prog.definitions if d.owner == "demo::v1::Base" and d.name == "Base"]) == 1
    bc = next(d for d in prog.definitions if d.name == "compute" and d.owner == "demo::v1::Base")
    assert bc.path == "src/impl.cpp" and bc.is_public is True
    assert any(
        r.path == "include/base.hpp" and r.target and defs[r.target].name == "Input" and r.source == bc.key
        for r in prog.references
    )
    roles = {(r.role, defs[r.target].name) for r in prog.references if r.target and r.role != "import"}
    assert {("implement", "Runner"), ("inherit", "Base"),
            ("call", "MUL"), ("use", "SCALE"), ("call", "only_one")} <= roles
    imports = {(r.path, r.target, r.external) for r in prog.references if r.role == "import"}
    assert {("src/impl.cpp", "include/base.hpp", ""), ("tests/api_test.cpp", "", "stddef.h")} <= imports
    blinds = {(b.path, b.line, b.name): b.reason for b in prog.blind}
    assert blinds[("include/base.hpp", 14, "run")] == "dependent_call"
    assert blinds[("include/base.hpp", 15, "ambig")] == "dependent_overload"
    assert blinds[("src/impl.cpp", 9, "fp")] == "indirect_call"
    assert all(b.line != 16 for b in prog.blind if b.path == "include/base.hpp")
    assert all(r.target in defs for r in prog.references if r.target and r.role != "import")


@needs_libclang
def test_clang_multiline_chain_call_recorded_on_name_line(tmp_path: Path) -> None:
    write_file(tmp_path, "src/chain.cpp", (
        "struct Builder {\n    Builder& first() { return *this; }\n"
        "    Builder& second() { return *this; }\n    int finish() { return 1; }\n};\n"
        "int run_chain(Builder& b) {\n    return b\n        .first()\n        .second()\n"
        "        .finish();\n}\n"
    ))
    _write_cc(tmp_path, [{
        "directory": str(tmp_path), "file": str(tmp_path / "src/chain.cpp"),
        "command": f"g++ -std=c++17 -c {tmp_path / 'src/chain.cpp'}",
    }])
    prog = ClangAdapter().analyze(Request(tmp_path, ("src/chain.cpp",), tmp_path, {"jobs": 1}))
    defs = {d.key: d for d in prog.definitions}
    calls = {defs[r.target].name: r.line for r in prog.references if r.role == "call" and r.target in defs}
    assert calls == {"first": 8, "second": 9, "finish": 10}


@needs_libclang
def test_clang_c_files_and_missing_include_warning(tmp_path: Path) -> None:
    write_tree(tmp_path, {
        "math_c.h": (
            "#pragma once\n#define OFFSET 7\n"
            "typedef struct Pair { int a, b; } Pair;\nint c_sum(Pair);\n"
        ),
        "math_c.c": (
            '#include "math_c.h"\nstatic int helper(int x) { return x + OFFSET; }\n'
            "int c_sum(Pair p) { return helper(p.a) + p.b; }\n"
        ),
        "broken.c": '#include "nonexistent_hdr.h"\nint f(void) { return 1; }\n',
    })
    _write_cc(tmp_path, [
        {"directory": str(tmp_path), "file": str(tmp_path / "math_c.c"),
         "command": f"gcc -std=c11 -isystem {tmp_path}/. -c {tmp_path / 'math_c.c'}"},
        {"directory": str(tmp_path), "file": str(tmp_path / "broken.c"),
         "command": f"gcc -std=c11 -c {tmp_path / 'broken.c'}"},
    ])
    req = Request(tmp_path, ("math_c.h", "math_c.c", "broken.c"), tmp_path, {"jobs": 1})
    prog = ClangAdapter().analyze(req)
    defs, by_name = {d.key: d for d in prog.definitions}, {d.name: d for d in prog.definitions}
    assert by_name["c_sum"].is_public is True and by_name["helper"].is_public is False
    assert any(r.role == "import" and r.target == "math_c.h" for r in prog.references)
    assert any(r.role == "call" and r.target and defs[r.target].name == "helper" for r in prog.references)
    assert any("nonexistent_hdr.h" in w for w in prog.warnings)


@needs_both_cpp
def test_clang_cpp_definitions_match_builtin_ids(tmp_path: Path) -> None:
    write_tree(tmp_path, {
        "include/engine.hpp": (
            "#pragma once\nnamespace sim {\nenum Mode { Fast, Slow }; using Count = int;\n"
            "class Engine { public:\n    struct Config { int threads; };\n"
            "    Engine(); Engine(const Engine&) = delete;\n"
            "    int step(int n); int step(int n, int m); int ready() const { return 1; }\n};\n"
            "template <typename T> struct Holder { T item; Holder(T x) : item(x) {} ~Holder() = default;\n"
            "    T get() const { return item; } };\nint start(int x);\n}\n"
        ),
        "src/engine.cpp": (
            '#include "engine.hpp"\nnamespace sim {\nEngine::Engine() {}\n'
            "int Engine::step(int n) { return n + 1; }\nint Engine::step(int n, int m) { return n + m; }\n"
            "int start(int x) { Engine e; Holder<int> h(x); return e.step(h.get(), e.ready()); }\n}\n"
        ),
    })
    _write_cc(tmp_path, [{"directory": str(tmp_path), "file": str(tmp_path / "src/engine.cpp"),
                          "command": f"g++ -std=c++17 -Iinclude -c {tmp_path / 'src/engine.cpp'}"}])
    files = ("include/engine.hpp", "src/engine.cpp")
    cfg = auto_partition_config(tmp_path, files)
    facts = {rel: extract_cpp_file(tmp_path / rel, rel, "sha") for rel in files}
    builtin_ids = {n.id for n in resolve_cpp_repo(tmp_path, facts, cfg).nodes if n.level >= 3}
    prog = ClangAdapter().analyze(Request(tmp_path, files, tmp_path / "work", {"jobs": 1}))
    pg = program_to_graph(prog, lang="cpp", repo_root=tmp_path, config=cfg)
    assert builtin_ids <= {n.id for n in pg.nodes if n.level >= 3}
