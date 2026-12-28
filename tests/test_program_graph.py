"""`program/graph.py`、`check/*` 与 `IndexBuilder` 接入外部工具的无真实工具回归测试。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from program_helpers import (
    TWO_LAYERS,
    StubAdapter,
    mount_programs,
    sub,
    write_file,
    write_tree,
    write_yaml,
)

from codekeel.check.dependency_rules import _match_forbid
from codekeel.check.runner import run_check
from codekeel.config import load_config
from codekeel.index.builder import IndexBuilder
from codekeel.index.rollup import verify_edge_conservation
from codekeel.program.adapter import ToolError
from codekeel.program.graph import program_to_graph
from codekeel.program.program import Blind, Definition, Program, Reference
from codekeel.program.runner import ToolRun
from codekeel.service import CodeKeelQueryService


def test_node_ids_and_collision_suffixes_ignore_tool_order(tmp_path: Path) -> None:
    cfg, p = load_config(tmp_path, discovered_files=["src/math.cpp"]), "src/math.cpp"
    d1 = Definition("k1", p, "add", "function", (2, 0, 4, 1), signature="int add(int)")
    d2 = Definition("k2", p, "add", "function", (6, 0, 8, 1), signature="double add(double)")
    dc = Definition("kc", p, "Fixture", "class", (9, 0, 13, 1), owner="tests")
    dm = Definition("km", p, "run", "method", (10, 4, 12, 5), owner="tests::Fixture")
    ga = program_to_graph(
        Program([p], [d1, d2, dc, dm], [Reference(p, 11, 8, "call", "k2")], tool="clangd"),
        lang="cpp", repo_root=tmp_path, config=cfg,
    )
    gb = program_to_graph(
        Program([p], [replace(d, key=f"b{i}") for i, d in enumerate((dm, d2, d1, dc), 1)],
                [Reference(p, 11, 8, "call", "b2")], tool="libclang"),
        lang="cpp", repo_root=tmp_path, config=cfg,
    )
    ids = lambda g: {n.id: (n.parent, n.level, n.signature) for n in g.nodes if n.kind != "file"}
    assert ids(ga) == ids(gb) and set(ids(ga)) == {
        f"{p}::add", f"{p}::add#2", f"{p}::tests::Fixture", f"{p}::tests::Fixture.run",
    }
    assert ids(ga)[f"{p}::tests::Fixture.run"][:2] == (f"{p}::tests::Fixture", 4)
    exp = [(f"{p}::tests::Fixture.run", f"{p}::add#2", "call", "确定")]
    assert [(e.src, e.dst, e.kind, e.confidence) for e in ga.edges] == exp
    assert [(e.src, e.dst, e.kind, e.confidence) for e in gb.edges] == exp
    assert (ga.edges[0].via, gb.edges[0].via) == ("clangd", "libclang")


def test_enclosing_span_roles_docs_and_edge_conservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(
        tmp_path, layers=TWO_LAYERS,
        objects={"state-db": {"kind": "store", "owner": "core", "aliases": ["state.db"]}},
        subsystems={"core": sub(0, "领域", ["src/core"]), "app": sub(1, "用例", ["src/app"])},
    )
    core, app, ra = "src/core/lib.rs", "src/app/main.rs", "rust-analyzer"
    run_doc = f"/// 主流程。\n/// Why: 收敛入口。\n/// Dispatches:\n///   router -> {core}::helper"
    prog = Program(
        [core, app],
        [Definition("port", core, "Store", "port", (1, 0, 5, 1), doc="/// 端口。\n/// Invariant: 幂等。"),
         Definition("c_max", core, "MAX_ROWS", "const", (6, 0, 6, 30)),
         Definition("base", core, "Base", "class", (8, 0, 10, 1)),
         Definition("hlp", core, "helper", "function", (12, 0, 15, 1),
                    doc="/// 辅助。\n/// Effects: write state-db"),
         Definition("cls", app, "AppStore", "class", (3, 0, 20, 1)),
         Definition("run", app, "run", "method", (5, 4, 18, 5), "AppStore", doc=run_doc),
         Definition("step", app, "step", "function", (8, 8, 12, 9), "AppStore.run")],
        [Reference(app, 1, 4, "import", core), Reference(app, 2, 4, "import_type", "port"),
         Reference(app, 3, 20, "implement", "port"), Reference(app, 3, 30, "inherit", "base"),
         Reference(app, 6, 12, "use", "port"), Reference(app, 7, 12, "use", "c_max"),
         Reference(app, 10, 12, "call", "hlp"), Reference(app, 12, 9, "use", "hlp")],  # 半开端点落在 run 内
    )
    mount_programs(monkeypatch, tmp_path, {"rust": prog}, {"rust": ra})
    res = IndexBuilder(tmp_path).build()
    assert res.parse_errors == 0
    with sqlite3.connect(str(res.db_path)) as conn:
        verify_edge_conservation(conn)
        edges = set(conn.execute("SELECT src, dst, kind, confidence, via FROM edges"))
        notes = set(conn.execute("SELECT node_id, tag, text FROM notes"))
    assert {
        (app, core, "import", "确定", ra), (app, f"{core}::Store", "import_type", "确定", ra),
        (f"{app}::AppStore", f"{core}::Store", "implement", "确定", ra),
        (f"{app}::AppStore", f"{core}::Base", "inherit", "确定", ra),
        (f"{app}::AppStore.run", f"{core}::Store", "use_type", "确定", ra),
        (f"{app}::AppStore.run", f"{core}::MAX_ROWS", "use_type", "确定", ra),
        (f"{app}::AppStore.run.step", f"{core}::helper", "call", "确定", ra),
        (f"{app}::AppStore.run", f"{core}::helper", "use_type", "确定", ra),
        (f"{core}::helper", "object:state-db", "write", "声明", "Effects"),
        (f"{app}::AppStore.run", f"{core}::helper", "call", "声明", "router"),
    } <= edges
    assert {(f"{core}::Store", "Invariant", "幂等。"), (f"{app}::AppStore.run", "Why", "收敛入口。")} <= notes


def test_cross_subsystem_impl_source_and_same_subsystem_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(tmp_path, layers=TWO_LAYERS, subsystems={
        "lower": sub(0, "领域", ["src/lower"], may_use=[]),
        "upper": sub(1, "适配", ["src/upper"], may_use=["lower"]),
    })
    low, up = "src/lower/ty.rs", "src/upper/impl.rs"
    prog = Program(
        [low, up],
        [Definition("low_tr", low, "LowTrait", "port", (1, 0, 3, 1)),
         Definition("low_ty", low, "LowType", "class", (5, 0, 5, 20)),
         Definition("up_tr", up, "UpTrait", "port", (1, 0, 3, 1))],
        [Reference(up, 6, 4, "implement", "up_tr", source="low_ty"),     # 跨子系统：归属上层文件，无 K4/K5
         Reference(low, 7, 4, "implement", "low_tr", source="low_ty"),   # 同子系统：起于类型本身
         Reference(low, 9, 0, "use", "low_tr", source="missing_key")],
    )
    mount_programs(monkeypatch, tmp_path, {"rust": prog}, {"rust": "rust-analyzer"})
    res, code = run_check(tmp_path)
    assert code == 0 and res.data["new_errors"] == []
    with sqlite3.connect(str(tmp_path / ".codekeel/cache/index.db")) as conn:
        edges = set(conn.execute("SELECT src, dst, kind FROM edges"))
    assert {(up, f"{up}::UpTrait", "implement"), (f"{low}::LowType", f"{low}::LowTrait", "implement"),
            (low, f"{low}::LowTrait", "use_type")} <= edges
    assert (f"{low}::LowType", f"{up}::UpTrait", "implement") not in edges


def test_test_regions_and_is_test_downgrade_k4_and_k5_to_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(
        tmp_path, library_groups={"proc": ["std::process"]},
        layers={0: {"name": "core", "forbid": ["proc"]}, 1: {"name": "outer", "forbid": []}},
        subsystems={"core": sub(0, "领域", ["src/core"], may_use=[]), "outer": sub(1, "适配", ["src/outer"])},
    )
    c, o = "src/core/lib.rs", "src/outer/helper.rs"
    prog = Program(
        [c, o],
        [Definition("prod", c, "prod_fn", "function", (1, 0, 4, 1)),
         Definition("tf", c, "checks", "function", (18, 4, 23, 5), "tests", is_test=True),
         Definition("out", o, "assist", "function", (1, 0, 3, 1))],
        [Reference(c, 15, 4, "import", "out"),
         Reference(c, 16, 4, "import", external="std::process::Command"),
         Reference(c, 21, 8, "call", "out"),
         Reference(c, 22, 8, "call", external="std::process::Command::new")],
        test_regions={c: [(13, 24)]},
    )
    mount_programs(monkeypatch, tmp_path, {"rust": prog}, {"rust": "rust-analyzer"})
    res, code = run_check(tmp_path)
    assert code == 0 and res.data["new_errors"] == []
    infos = {(i["rule"], i["src"], i["dst"]) for i in res.data["infos"]}
    assert {("K4", "core", "outer"), ("K5", c, "outer"), ("K5", c, "ext:std::process")} <= infos

    prod_ref = Reference(c, 2, 4, "call", external="std::process::Command::new")
    mount_programs(monkeypatch, tmp_path, {"rust": replace(prog, references=[*prog.references, prod_ref])})
    res2, code2 = run_check(tmp_path)
    errs2 = {(e["rule"], e["dst"]) for e in res2.data["new_errors"]}
    assert code2 == 1 and ("K5", "ext:std::process") in errs2


def test_k5_forbid_matches_external_references_by_path_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(
        tmp_path,
        library_groups={"proc": ["std::process", "subprocess"], "web": ["@nestjs/common", "net/http"]},
        layers={0: {"name": "core", "forbid": ["proc", "web"]}, 1: {"name": "outer", "forbid": []}},
        subsystems={
            "core.rs": sub(0, "领域", ["rs/core"]), "core.py": sub(0, "领域", ["py/core"]),
            "core.ts": sub(0, "领域", ["ts/core"]), "core.go": sub(0, "领域", ["go/core"]),
            "outer.rs": sub(1, "适配", ["rs/outer"]),
        },
    )
    cases = (
        ("rust", "rs/core/a.rs", "call", "std::process::Command::new", "use", "std::proc_macro::TokenStream"),
        ("python", "py/core/a.py", "call", "subprocess.run", "call", "subprocess_helper.run"),
        ("typescript", "ts/core/a.ts", "import_type", "@nestjs/common/dec", "import", "@nestjs/common_x/a"),
        ("go", "go/core/a.go", "import", "net/http/httptest", "import", "net/http2"),
    )
    progs = {
        lang: Program([fp], references=[
            Reference(fp, 2, 0, r1, external=hit), Reference(fp, 3, 0, r2, external=miss),
        ])
        for lang, fp, r1, hit, r2, miss in cases
    }
    progs["rust"].files.append("rs/outer/b.rs")
    progs["rust"].references.append(Reference("rs/outer/b.rs", 3, 4, "call", external="std::process::Cmd"))
    mount_programs(monkeypatch, tmp_path, progs)
    res, code = run_check(tmp_path)
    assert code == 1
    assert {(e["src"], e["dst"]) for e in res.data["new_errors"] if e["rule"] == "K5"} == {
        ("rs/core/a.rs", "ext:std::process"),
        ("py/core/a.py", "ext:subprocess"),
        ("go/core/a.go", "ext:net/http"),
    }
    assert {(w["src"], w["dst"]) for w in res.data["warnings"] if w["rule"] == "K5"} == {
        ("ts/core/a.ts", "ext:@nestjs/common"),
    }


def test_swapping_two_programs_keeps_yaml_valid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_yaml(
        tmp_path, layers=TWO_LAYERS,
        subsystems={"core": sub(0, "领域", ["src/core"]), "app": sub(1, "用例", ["src/app"], may_use=["core"])},
        flows={"F1": {"title": "主", "steps": ["src/app/e.py::handle", "src/core/c.py::run"]}},
    )
    write_tree(tmp_path, {
        "src/core/c.py": "def run(): return 1\ndef extra(): pass\n",
        "src/app/e.py": "def handle(): return 0\n",
    })
    c_py, e_py = "src/core/c.py", "src/app/e.py"
    defs_a = [Definition("a1", c_py, "run", "function", (1, 0, 1, 19)),
              Definition("a2", c_py, "extra", "function", (2, 0, 2, 17)),
              Definition("a3", e_py, "handle", "function", (1, 0, 1, 22))]
    prog_a = Program([c_py, e_py], defs_a, [Reference(e_py, 1, 14, "call", "a1")])
    prog_b = Program(
        [e_py, c_py], [replace(d, key=f"b{i}") for i, d in enumerate(reversed(defs_a), 1)],
        [Reference(e_py, 1, 14, "call", "b3"), Reference(e_py, 1, 20, "call", "b2")],
    )
    db, snaps = tmp_path / ".codekeel/cache/swap.db", []
    no_builtin = lambda *_a: (_ for _ in ()).throw(AssertionError())
    for tname, prog in (("tool-a", prog_a), ("tool-b", prog_b)):
        mount_programs(monkeypatch, tmp_path, {"python": prog}, {"python": tname})
        IndexBuilder(tmp_path, db_path=db, extractor=no_builtin).build()
        assert run_check(tmp_path, db_path=db)[1] == 0
        assert CodeKeelQueryService(tmp_path, db_path=db).zoom(level=0).data["flows"][0]["verified"]
        with sqlite3.connect(str(db)) as c:
            snaps.append(({r[0] for r in c.execute("SELECT id FROM nodes")},
                          set(c.execute("SELECT src, dst, kind, via FROM edges"))))
    (na, ea), (nb, eb) = snaps
    assert na == nb and ({v for *_, v in ea}, {v for *_, v in eb}) == ({"tool-a"}, {"tool-b"})
    assert {(s, d, k) for s, d, k, _ in eb} - {(s, d, k) for s, d, k, _ in ea} == {
        (f"{e_py}::handle", f"{c_py}::extra", "call"),
    }


def test_k6_k7_k8_and_advise_limits_for_program_languages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(tmp_path, layers=TWO_LAYERS, objects={"main-db": {"kind": "store", "owner": "store"}},
               subsystems={"store": sub(0, "存储", ["src/store"]), "query": sub(1, "查询", ["src/query"])})
    w_def = Definition("w", "src/store/db.rs", "save", "function", (1, 0, 3, 1))
    prog1 = Program(["src/store/db.rs", "src/query/view.rs"], [w_def],
                    [Reference("src/query/view.rs", 2, 4, "call", "w")])
    mount_programs(monkeypatch, tmp_path, {"rust": prog1}, {"rust": "rust-analyzer"})
    res1, code1 = run_check(tmp_path)
    gaps = {g["rule"]: g["status"] for g in res1.data["inactive_rules"]}
    assert code1 == 0 and (gaps["K6"], gaps["K7"], gaps["K8"]) == ("partial", "inactive", "inactive")
    assert any("A1、A6–A8 不检查 rust 文件" in lim for lim in CodeKeelQueryService(tmp_path).advise().data["limits"])

    w_doc = replace(w_def, doc="/// 保存。\n/// Effects: write main-db")
    mount_programs(monkeypatch, tmp_path, {"rust": replace(prog1, definitions=[w_doc])})
    res2, code2 = run_check(tmp_path)
    assert code2 == 0 and any(w["rule"] == "K6" for w in res2.data["warnings"])

    py_defs = [Definition("priv", "src/store/a.py", "_secret", "function", (3, 0, 4, 10), is_public=False)]
    for role, expect_k7 in (("import", True), ("import_type", False)):
        refs = [Reference("src/store/a.py", 1, 0, role, "src/query/b.py"),
                Reference("src/query/b.py", 1, 0, "import", "priv")]
        mount_programs(monkeypatch, tmp_path,
                       {"python": Program(["src/store/a.py", "src/query/b.py"], py_defs, refs)},
                       {"python": "pyright"})
        res_py, code_py = run_check(tmp_path)
        err_rules = {e["rule"] for e in res_py.data["new_errors"]}
        assert code_py == 1 and ("K7" in err_rules) is expect_k7 and "K8" in err_rules
        assert expect_k7 or any(w["rule"] == "K5" for w in res_py.data["warnings"])


def test_mixed_builtin_and_program_with_openapi_http_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(tmp_path, openapi="openapi.json", layers=TWO_LAYERS,
               subsystems={"api": sub(0, "接口", ["rs/api"]), "client": sub(1, "用例", ["py/client"])})
    spec = {"openapi": "3.0.0", "paths": {"/api/orders": {"get": {"operationId": "list_orders"}}}}
    fetch = 'def load_orders():\n    """读订单。\n\n    Effects:\n        http GET /api/orders\n    """\n'
    write_tree(tmp_path, {"openapi.json": json.dumps(spec), "py/client/fetch.py": fetch})
    lo = Definition("lo", "rs/api/orders.rs", "list_orders", "function", (1, 0, 5, 1))
    mount_programs(monkeypatch, tmp_path, {"rust": Program(["rs/api/orders.rs"], [lo])})
    res = IndexBuilder(tmp_path).build()
    with sqlite3.connect(str(res.db_path)) as conn:
        verify_edge_conservation(conn)
        edges = set(conn.execute("SELECT src, dst, kind FROM edges"))
    assert {("rs/api/orders.rs::list_orders", "http:GET /api/orders", "provide"),
            ("py/client/fetch.py::load_orders", "http:GET /api/orders", "consume")} <= edges


def test_blind_only_and_tsdoc_k4_k5_import_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subs = {"core": sub(0, "领域", ["src/core"], may_use=[]), "outer": sub(1, "适配", ["src/outer"])}
    write_yaml(tmp_path, layers=TWO_LAYERS, subsystems=subs)
    doc = "/**\n * 计算入口。\n * @why 统一口径\n * @effects write bad-obj\n * @dispatches h -> no_fn\n */"
    prog = Program(
        ["src/core/a.ts", "src/outer/b.ts"],
        [Definition("fa", "src/core/a.ts", "compute", "function", (1, 0, 5, 1), doc=doc),
         Definition("cb", "src/outer/b.ts", "LIMIT", "const", (1, 0, 1, 25)),
         Definition("tb", "src/outer/b.ts", "Config", "type", (3, 0, 5, 1))],
        [Reference("src/core/a.ts", 3, 4, "use", "cb"),
         Reference("src/core/a.ts", 4, 4, "import_type", "tb")],
        [Blind("src/outer/b.ts", 8, "svc.compute", "动态分派")],
    )
    mount_programs(monkeypatch, tmp_path, {"typescript": prog}, {"typescript": "scip-ts"})
    card = CodeKeelQueryService(tmp_path).zoom("src/core/a.ts::compute")
    assert "svc.compute" in card.text and card.data["impact"]["severity"] == "中"
    assert card.data["summary"] == "计算入口。" and any("统一口径" in w for w in card.data["whys"])

    res, code = run_check(tmp_path)
    assert code == 1 and {("K4", "outer"), ("K4", "no_fn"), ("K5", "outer")} <= {
        (e["rule"], e["dst"]) for e in res.data["new_errors"]
    }
    assert any(e["rule"] == "K4" and "bad-obj" in e["message"] for e in res.data["new_errors"])
    assert {("K4", "outer"), ("K5", "outer")} <= {(w["rule"], w["dst"]) for w in res.data["warnings"]}


def test_nested_overlapping_and_boundary_spans(tmp_path: Path) -> None:
    cfg = load_config(tmp_path, discovered_files=["f.rs"])
    defs = [
        Definition("tgt", "f.rs", "target", "function", (90, 0, 92, 1)),
        Definition("outer", "f.rs", "Outer", "class", (1, 0, 50, 1)),
        Definition("m", "f.rs", "run", "method", (4, 4, 10, 5), "Outer"),
        Definition("inner", "f.rs", "step", "function", (6, 8, 7, 12), "Outer.run"),
        Definition("ov_a", "f.rs", "OvA", "class", (20, 0, 30, 0)),
        Definition("ov_b", "f.rs", "OvB", "class", (25, 0, 35, 0)),
        Definition("wide", "f.rs", "Wide", "class", (40, 0, 48, 0)),
        Definition("narrow", "f.rs", "Narrow", "method", (40, 0, 42, 10), "Wide"),
        Definition("zero", "f.rs", "Zero", "const", (49, 0, 49, 0)),
    ]
    pos_cases = [
        ((4, 3), "f.rs::Outer"), ((6, 8), "f.rs::Outer.run.step"), ((7, 12), "f.rs::Outer.run"),
        ((28, 0), "f.rs::OvB"), ((41, 0), "f.rs::Wide.Narrow"), ((49, 0), "f.rs::Outer"), ((50, 1), "f.rs"),
    ]
    line_cases = [(6, "f.rs::Outer.run.step"), (28, "f.rs::OvB"), (48, "f.rs::Outer"), (55, "f.rs")]
    prog = Program(
        ["f.rs"], defs, [Reference("f.rs", ln, col, "call", "tgt") for (ln, col), _ in pos_cases],
        [Blind("f.rs", ln, f"b_{ln}", "dyn") for ln, _ in line_cases], tool="fake",
    )
    g = program_to_graph(prog, lang="rust", repo_root=tmp_path, config=cfg)
    assert {(e.line, e.src) for e in g.edges} == {(ln, src) for (ln, _), src in pos_cases}
    assert {u.line: u.src for u in g.unresolved} == dict(line_cases)


def test_cpp_out_of_line_ctor_attaches_to_header_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(tmp_path, layers={0: {"name": "core", "forbid": []}},
               subsystems={"core": sub(0, "领域", ["include", "src"])})
    prog = Program(
        ["include/os.hpp", "src/os.cc"],
        [Definition("cls", "include/os.hpp", "buffered_file", "class", (2, 0, 10, 1), "fmt"),
         Definition("ctor", "src/os.cc", "buffered_file", "method", (3, 0, 6, 1), "fmt::buffered_file")],
    )
    mount_programs(monkeypatch, tmp_path, {"cpp": prog}, {"cpp": "clang"})
    res = IndexBuilder(tmp_path).build()
    with sqlite3.connect(str(res.db_path)) as conn:
        q = "SELECT parent, level FROM nodes WHERE id = 'src/os.cc::fmt::buffered_file.buffered_file'"
        assert conn.execute(q).fetchone() == ("include/os.hpp::fmt::buffered_file", 4)
    hit = CodeKeelQueryService(tmp_path).orient("buffered_file").data["id"]
    assert hit == "include/os.hpp::fmt::buffered_file"


def test_forbidden_library_names_per_language() -> None:
    cases = (
        ("socket.io-client", "typescript", None), ("@scope/pkg/sub", "typescript", "@scope/pkg"),
        ("socket.create_connection", "python", "socket"), ("socketserver", "python", None),
        ("std::process::Command", "rust", "std::process"), ("std::fs::read", "rust", None),
        ("tree_sitter::Parser", "rust", "tree-sitter"), ("boost/asio.hpp", "cpp", "boost"),
    )
    forbid = ["std::process", "tree-sitter", "@scope/pkg", "socket", "boost"]
    for name, lang, want in cases:
        assert _match_forbid(name, forbid, lang) == want, name


def test_tool_failure_check_fails_and_skips_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(tmp_path, layers={0: {"name": "core", "forbid": []}},
               subsystems={"core": sub(0, "领域", ["src"])})
    write_file(tmp_path, "src/lib.rs", "pub fn hi() {}\n")
    cases = (
        ("version", "未安装 rust-analyzer",
         StubAdapter("rust-analyzer", "rust", fail_version=ToolError("未安装 rust-analyzer"))),
        ("analyze", "cyclic package dependency",
         StubAdapter("rust-analyzer", "rust", fail_analyze=ToolError("cyclic package dependency"))),
    )
    for phase, expected, ad in cases:
        monkeypatch.setattr(
            "codekeel.index.builder.prepare_tools",
            lambda r, _c, cache, a=ad, p=phase: [ToolRun(a, r, ("src/lib.rs",), {"p": p}, cache)],
        )
        res, code = run_check(tmp_path, write_baseline_flag=True)
        assert code == 1 and res.status == "fail" and res.data["summary"]["baseline_written"] == 0
        assert res.text.splitlines()[0].startswith("警告：") and expected in res.text.splitlines()[0]
        assert "没有检查成" in res.text and "检查通过" not in res.text
        assert len(res.data["tool_errors"]) == 1 and expected in res.data["tool_errors"][0]["reason"]
        assert not (tmp_path / ".codekeel/baseline.json").exists()
