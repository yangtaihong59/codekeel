"""`codekeel.program.rust_blind` 的离线单元测试（仅构造小 `Program`，不依赖 rust-analyzer）。"""

from __future__ import annotations

import sqlite3
from dataclasses import astuple
from pathlib import Path

from codekeel.config import load_config
from codekeel.index.schema import SCHEMA_SQL, row_to_node
from codekeel.program.graph import program_to_graph
from codekeel.program.program import Blind, Definition, Program, Reference
from codekeel.program.rust_blind import add_blind_spots
from codekeel.program.verify import verify_program
from codekeel.view.impact import compute_impact


def _def(
    key: str, path: str, name: str, kind: str, span: tuple[int, int, int, int], *, signature: str = ""
) -> Definition:
    return Definition(key=key, path=path, name=name, kind=kind, span=span, signature=signature)


def test_macro_body_shared_path_and_inactive_cfg_are_flagged(tmp_path: Path) -> None:
    """覆盖三类实测盲区：macro_rules! 体内调用、#[path] 共享文件调用、失活 #[cfg] 调用。"""
    (tmp_path / "crate_a/src").mkdir(parents=True)
    (tmp_path / "crate_b/src").mkdir(parents=True)
    (tmp_path / "crate_a/src/lib.rs").write_text(
        "pub fn target_fn(x: u32) -> u32 { x + 1 }\n"
        "pub fn hardcoded_callee() -> u32 { 7 }\n"
        "pub fn shared_op() -> u32 { 99 }\n"
        "macro_rules! make_wrapper {\n"
        "    ($fn_name:ident, $callee:path) => {\n"
        "        pub fn $fn_name(v: u32) -> u32 {\n"
        "            $callee(v) + hardcoded_callee() + unknown_fn()\n"
        "        }\n"
        "    };\n"
        "}\n"
        "#[cfg(unix)]\n"
        "pub fn platform_id() -> u32 { target_fn(1) }\n"
        "#[cfg(not(unix))]\n"
        "pub fn platform_id() -> u32 { hardcoded_callee() + nonexistent_win_fn() }\n",
        encoding="utf-8",
    )
    (tmp_path / "crate_b/src/lib.rs").write_text(
        '#[path = "../../crate_a/src/lib.rs"]\npub mod shared;\n'
        "pub fn call_from_b() -> u32 { shared::shared_op() }\n",
        encoding="utf-8",
    )
    prog = Program(
        files=["crate_a/src/lib.rs", "crate_b/src/lib.rs"],
        definitions=[
            _def("k_target", "crate_a/src/lib.rs", "target_fn", "function", (1, 0, 1, 41)),
            _def("k_hard", "crate_a/src/lib.rs", "hardcoded_callee", "function", (2, 0, 2, 38)),
            _def("k_shared", "crate_a/src/lib.rs", "shared_op", "function", (3, 0, 3, 32)),
            _def("k_mac!", "crate_a/src/lib.rs", "make_wrapper", "function", (4, 0, 10, 1),
                 signature="macro_rules! make_wrapper"),
            _def("k_plat", "crate_a/src/lib.rs", "platform_id", "function", (11, 0, 12, 44)),
            _def("k_call_b", "crate_b/src/lib.rs", "call_from_b", "function", (3, 0, 3, 51)),
        ],
        references=[Reference("crate_a/src/lib.rs", 12, 30, "call", target="k_target")],
    )
    add_blind_spots(prog, tmp_path)
    assert {(b.path, b.line, b.name) for b in prog.blind} == {
        ("crate_a/src/lib.rs", 7, "hardcoded_callee"),
        ("crate_a/src/lib.rs", 14, "hardcoded_callee"),
        ("crate_b/src/lib.rs", 3, "shared_op"),
    }
    assert verify_program(prog, repo_root=tmp_path) == []


def test_live_function_nested_macro_and_trait_cfg_method(tmp_path: Path) -> None:
    """已分析函数内的局部闭包不误报，但其内嵌套宏体与 trait 内失活 cfg 默认方法会被捕获。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text(
        "pub fn filter() {}\n"
        "pub fn helper() {}\n"
        "pub fn active(filter: fn()) {\n"
        "    helper();\n"
        "    filter();\n"
        "    macro_rules! inner { () => { helper() }; }\n"
        "}\n"
        "pub trait Runner {\n"
        "    fn ok(&self) { helper(); }\n"
        "    #[cfg(windows)]\n"
        "    fn win(&self) { helper(); }\n"
        "}\n",
        encoding="utf-8",
    )
    prog = Program(
        files=["src/lib.rs"],
        definitions=[
            _def("k_filter", "src/lib.rs", "filter", "function", (1, 0, 1, 18)),
            _def("k_helper", "src/lib.rs", "helper", "function", (2, 0, 2, 18)),
            _def("k_active", "src/lib.rs", "active", "function", (3, 0, 7, 1)),
            _def("k_inner!", "src/lib.rs", "inner", "function", (6, 4, 6, 46)),
            _def("k_trait", "src/lib.rs", "Runner", "port", (8, 0, 12, 1)),
            _def("k_ok", "src/lib.rs", "ok", "method", (9, 4, 9, 30)),
        ],
        references=[
            Reference("src/lib.rs", 4, 4, "call", target="k_helper"),
            Reference("src/lib.rs", 9, 19, "call", target="k_helper"),
        ],
    )
    add_blind_spots(prog, tmp_path)
    assert {(b.path, b.line, b.name) for b in prog.blind} == {
        ("src/lib.rs", 6, "helper"),
        ("src/lib.rs", 11, "helper"),
    }


def test_comments_strings_and_attributes_ignored(tmp_path: Path) -> None:
    """块注释、行注释、原始/多行字符串、字符字面量与属性均不产生误报。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text(
        "/* block comment: helper(); */\n"
        "// helper()\n"
        "#[cfg_attr(test, allow(helper))]\n"
        'const A: &str = "helper()";\n'
        'const B: &str = "\\\nhelper()\n";\n'
        'const C: &str = r#"\nhelper()\n"#;\n'
        "const D: char = ')';\n"
        "#[cfg(windows)]\n"
        "fn win<'a>() { let _ = 'x'; helper::<u32>(); }\n"
        "pub fn helper<T>() {}\n",
        encoding="utf-8",
    )
    prog = Program(
        files=["src/lib.rs"],
        definitions=[_def("k_helper", "src/lib.rs", "helper", "function", (14, 0, 14, 21))],
    )
    add_blind_spots(prog, tmp_path)
    assert [(b.path, b.line, b.name) for b in prog.blind] == [("src/lib.rs", 13, "helper")]


def test_repo_minus_external_filtering(tmp_path: Path) -> None:
    """外部库也有的名字算噪声，但本仓同名定义一处使用都没查到时（这里的 `clone`）仍要报出来。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text(
        "pub struct RepoType;\n"
        "impl RepoType {\n"
        "    pub fn new() -> Self { Self }\n"
        "    pub fn custom_op(&self) {}\n"
        "    pub fn clone(&self) -> Self { Self }\n"
        "}\n"
        "pub fn format() {}\n"
        "macro_rules! repo_mac { () => {} }\n"
        "#[cfg(windows)]\n"
        "fn silent(x: &RepoType) {\n"
        "    let _ = RepoType::new();\n"
        "    x.custom_op();\n"
        "    x.clone();\n"
        "    format!();\n"
        "    repo_mac!();\n"
        "}\n",
        encoding="utf-8",
    )
    prog = Program(
        files=["src/lib.rs"],
        definitions=[
            _def("k_ty", "src/lib.rs", "RepoType", "class", (1, 0, 1, 20)),
            _def("k_new", "src/lib.rs", "new", "method", (3, 4, 3, 33)),
            _def("k_op", "src/lib.rs", "custom_op", "method", (4, 4, 4, 30)),
            _def("k_clone", "src/lib.rs", "clone", "method", (5, 4, 5, 40)),
            _def("k_fmt", "src/lib.rs", "format", "function", (7, 0, 7, 18)),
            _def("k_mac!", "src/lib.rs", "repo_mac", "function", (8, 0, 8, 34)),
        ],
        references=[
            Reference("src/lib.rs", 1, 0, "call", external="std::io::Error::new"),
            Reference("src/lib.rs", 1, 0, "call", external="core::clone::Clone::clone"),
            Reference("src/lib.rs", 1, 0, "call", external="alloc::format!"),
            Reference("src/lib.rs", 1, 0, "call", target="k_new"),
            Reference("src/lib.rs", 1, 0, "call", target="k_fmt"),
        ],
    )
    add_blind_spots(prog, tmp_path)
    assert [(b.line, b.name) for b in prog.blind] == [
        (12, "custom_op"), (13, "clone"), (15, "repo_mac"),
    ]


def test_uncovered_existing_refs_dedup_and_impact_view(tmp_path: Path) -> None:
    """uncovered 跳过、已有引用/Blind 去重，且盲区能经 `program_to_graph` 到达 `compute_impact`。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text(
        "pub fn foo() {}\n"
        "pub fn secret_callee() -> u32 { 7 }\n"
        "#[cfg(windows)]\n"
        "fn w() { foo(); foo(); }\n"
        "macro_rules! wrap { () => { secret_callee() }; }\n",
        encoding="utf-8",
    )
    (tmp_path / "src/win.rs").write_text("fn f() { foo(); }\n", encoding="utf-8")
    prog = Program(
        files=["src/lib.rs", "src/win.rs"],
        definitions=[
            _def("k_foo", "src/lib.rs", "foo", "function", (1, 0, 1, 15)),
            _def("k_secret", "src/lib.rs", "secret_callee", "function", (2, 0, 2, 35)),
            _def("k_wrap!", "src/lib.rs", "wrap", "function", (5, 0, 5, 48), signature="macro_rules! wrap"),
        ],
        references=[Reference("src/lib.rs", 4, 9, "call", target="k_foo")],
        blind=[Blind("src/lib.rs", 4, "foo", "已有盲区")],
        uncovered={"src/win.rs": "未出现在 SCIP 索引中"},
        tool="rust-analyzer",
    )
    add_blind_spots(prog, tmp_path)
    assert [(b.path, b.line, b.name) for b in prog.blind] == [
        ("src/lib.rs", 4, "foo"),
        ("src/lib.rs", 5, "secret_callee"),
    ]
    cfg = load_config(tmp_path, discovered_files=["src/lib.rs"])
    pg = program_to_graph(prog, lang="rust", tool="rust-analyzer", repo_root=tmp_path, config=cfg)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    conn.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [astuple(n) for n in pg.nodes])
    conn.executemany("INSERT INTO unresolved VALUES (?,?,?,?,?,?)", [astuple(u) for u in pg.unresolved])
    try:
        row = conn.execute("SELECT * FROM nodes WHERE id = ?", ("src/lib.rs::secret_callee",)).fetchone()
        rep = compute_impact(conn, cfg, row_to_node(row))
    finally:
        conn.close()
    assert rep.unresolved_count == 1
    assert rep.unresolved_locations[0]["called_name"] == "secret_callee"
