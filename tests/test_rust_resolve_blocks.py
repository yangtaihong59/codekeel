"""Rust resolver tests: block scopes, nested functions, shadowing, type refs, and notes."""

from __future__ import annotations

from pathlib import Path

import pytest
from rust_resolve_helpers import _build, _edges, _run_body

from codekeel.extract.rust import HAS_TREE_SITTER_RUST

pytestmark = pytest.mark.skipif(not HAS_TREE_SITTER_RUST, reason="tree-sitter-rust not installed")


def test_local_shadowing_never_links_to_a_same_named_function(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """
fn render() {}
fn by_param(render: fn()) { render() }
fn by_let() { let render = || {}; render() }
fn by_nested() { fn render() {} render() }
fn by_closure(v: Vec<fn()>) { v.iter().for_each(|render| render()) }
fn by_macro(v: Vec<fn()>) { assert!(v.iter().all(|render| render())) }
fn direct() { render() }
"""
        },
    )
    for name in ("by_param", "by_let", "by_closure", "by_macro"):
        assert g.out(f"src/lib.rs::{name}") == set(), name
    assert g.out("src/lib.rs::by_nested") == {("src/lib.rs::by_nested.render", "确定")}
    assert g.unknown("src/lib.rs::by_param") == {"render": ("动态", [])}
    assert g.out("src/lib.rs::direct") == {("src/lib.rs::render", "确定")}

def test_type_edges_methods_in_other_files_and_notes(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": "pub mod types;\nmod ext;\n",
            "src/types.rs": "pub trait Base {}\npub trait Port: Base { fn put(&self); }\npub struct Row;\n",
            "src/ext.rs": """
use crate::types::{Port, Row};
impl Port for Row {
    /// Why: persist one row
    /// Effects: file disk
    fn put(&self) { std::fs::write("a", "b").ok(); }
}
pub fn undocumented(r: Row) -> Option<Row> { std::fs::write("a", "b").ok(); Some(r) }
""",
        },
    )
    method = "src/ext.rs::Row.<Port>.put"
    # 实现写在别的文件时挂在本文件下，不搬到类型所在处
    assert g.nodes[method]["parent"] == "src/ext.rs"
    assert g.out("src/ext.rs", "implement") == {("src/types.rs::Port", "确定")}
    assert g.out("src/types.rs::Port", "inherit") == {("src/types.rs::Base", "确定")}
    assert g.out("src/ext.rs::undocumented", "use_type") == {("src/types.rs::Row", "确定")}
    tags = {(n["node_id"], n["tag"]) for n in g.notes}
    assert (method, "Why") in tags
    assert ("src/ext.rs::undocumented", "diag:missing_effects") in tags

def test_block_scope_names_beat_module_names(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
mod h {
    pub fn f() {}
}
mod k {
    pub fn f() {}
}
fn block_mod() {
    mod h { pub fn f() {} }
    use h::f;
    f();
}
fn chain() {
    use k as h;
    use h::f;
    f();
}
fn closer_glob() {
    use k::f;
    {
        use h::*;
        f();
    }
}
fn gated() {
    #[cfg(unix)]
    use h::f;
    f();
}
fn items() {
    extern "C" { fn abs(); }
    macro_rules! m { () => {} }
    abs();
    m!();
}
fn abs() {}
macro_rules! m { () => {} }
#[test]
fn in_test() {
    #[cfg(test)]
    use h::f;
    f();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::chain", "src/lib.rs::k.f", "确定", 15),
        ("src/lib.rs::in_test", "src/lib.rs::h.f", "确定", 41),
    }
    assert set(g.unknown("src/lib.rs::closer_glob")) == {"f"}
    assert set(g.unknown("src/lib.rs::gated")) == {"f"}
    assert not g.unknown("src/lib.rs::block_mod") and not g.unknown("src/lib.rs::items")

def test_paths_outside_call_position_are_type_uses(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": "mod a;\nmod b;\n",
            "src/a.rs": """\
pub fn f() {}
pub const LIMIT: u8 = 1;
pub enum E { V, W }
pub trait Tr {}
pub trait Sup {}
pub struct S;
impl S {
    pub const ONE: u8 = 1;
    pub fn make() {}
}
""",
            "src/b.rs": """\
use crate::a;
fn values(e: a::E) {
    let h = a::f;
    let n = a::LIMIT + a::S::ONE;
    let m = a::S::make;
    match e { a::E::V => {} _ => {} }
    if let a::E::W = e {}
    assert_eq!(a::LIMIT, 1);
}
fn bounds<T: a::Tr>() where T: a::Sup {}
trait Child: a::Sup {}
struct W;
impl a::Tr for W {}
impl From<a::S> for W { fn from(_x: a::S) -> Self { <a::S as a::Tr>::nope(); W } }
const K: u8 = a::LIMIT;
fn single() { let _ = LIMIT; let v = a; }
""",
        },
    )
    a, b = "src/a.rs::", "src/b.rs::"
    assert {e for e in _edges(g, "use_type") if e[0] != f"{b}values" or e[3] > 2} == {
        (f"{b}values", f"{a}f", "确定", 3),
        (f"{b}values", f"{a}LIMIT", "确定", 4),
        (f"{b}values", f"{a}S", "确定", 4),
        (f"{b}values", f"{a}S.make", "确定", 5),
        (f"{b}values", f"{a}E", "确定", 6),
        (f"{b}values", f"{a}E", "确定", 7),
        (f"{b}values", f"{a}LIMIT", "推断", 8),
        (f"{b}bounds", f"{a}Tr", "确定", 10),
        (f"{b}bounds", f"{a}Sup", "确定", 10),
        ("src/b.rs", f"{a}S", "确定", 14),
        (f"{b}W.<From<S>>.from", f"{a}S", "确定", 14),
        (f"{b}W.<From<S>>.from", f"{a}Tr", "确定", 14),
        (f"{b}K", f"{a}LIMIT", "确定", 15),
    }
    # `impl` 头和父 trait 已经有连接的，不再重复记 use_type
    assert _edges(g, "implement") == {(f"{b}W", f"{a}Tr", "确定", 13)}
    assert _edges(g, "inherit") == {(f"{b}Child", f"{a}Sup", "确定", 11)}

def test_implement_edge_starts_at_the_file_when_the_impl_is_elsewhere(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": "mod types;\nmod ui;\nmod port;\n",
            "src/types.rs": "pub struct Info;\npub struct Near;\nimpl crate::port::Port for Near {}\n",
            "src/port.rs": "pub trait Port {}\n",
            "src/ui.rs": "use crate::port::Port;\nimpl Port for crate::types::Info {}\n",
        },
    )
    assert _edges(g, "implement") == {
        ("src/ui.rs", "src/port.rs::Port", "确定", 2),
        ("src/types.rs::Near", "src/port.rs::Port", "确定", 3),
    }

@pytest.mark.parametrize(("gate", "certain"), [("#[cfg(unix)] ", False), ("", True)])
def test_gated_block_glob_match_lets_the_outer_name_compete(tmp_path: Path, gate: str, certain: bool) -> None:
    g = _run_body(tmp_path, "    use m::*;\n    go();", f"mod m {{ {gate}pub fn go() {{}} }}\nfn go() {{}}\n")
    if certain:
        assert g.out("src/lib.rs::run") == {("src/lib.rs::m.go", "确定")}
        assert not g.unknown("src/lib.rs::run")
    else:
        assert g.out("src/lib.rs::run") == set()
        assert g.unknown("src/lib.rs::run") == {"go": ("候选", ["src/lib.rs::go", "src/lib.rs::m.go"])}

def test_gated_block_glob_match_without_a_competitor_stays(tmp_path: Path) -> None:
    g = _run_body(tmp_path, "    use m::*;\n    go();", "mod m { #[cfg(unix)] pub fn go() {} }\n")
    assert g.out("src/lib.rs::run") == {("src/lib.rs::m.go", "确定")}

def test_anonymous_const_is_read_as_part_of_the_file(tmp_path: Path) -> None:
    source = (
        "pub struct S;\npub fn f() {}\n"
        "const _: () = {\n    static X: Option<S> = None;\n    fn g() {\n        f();\n    }\n};\n"
        "const _: usize = 1;\n"
    )
    g = _build(tmp_path, {"src/lib.rs": source})
    assert _edges(g, "call") == {("src/lib.rs", "src/lib.rs::f", "确定", 6)}
    assert _edges(g, "use_type") == {("src/lib.rs", "src/lib.rs::S", "确定", 4)}
    assert set(g.nodes) >= {"src/lib.rs::S", "src/lib.rs::f"}
    assert not [n for n in g.nodes if n.endswith("::_")]

def test_types_written_on_items_in_function_bodies_are_type_uses(tmp_path: Path) -> None:
    body = """\
    struct L { a: A }
    enum E { V(B) }
    type N = C;
    const K: Option<D> = None;
    fn h() -> Option<F> { None }
    impl L { fn m(&self, _: G) -> H { todo!() } }
    impl I for L {}
    let _f = || -> J { todo!() };
    struct Own<A> { a: A }"""
    decls = "".join(f"struct {n};\n" for n in "ABCDFGHJ") + "trait I {}\n"
    g = _run_body(tmp_path, body, decls)
    start = decls.count("\n") + 2
    want = {
        ("run", "A", 0), ("run", "B", 1), ("run", "C", 2), ("run", "D", 3),
        ("run.h", "F", 4), ("run", "G", 5), ("run", "H", 5), ("run", "I", 6), ("run", "J", 7),
    }
    assert _edges(g, "use_type") == {
        (f"src/lib.rs::{src}", f"src/lib.rs::{name}", "确定", start + offset) for src, name, offset in want
    }

def test_type_arguments_in_path_segments_are_type_uses(tmp_path: Path) -> None:
    body = """\
    Vec::<A>::new();
    Option::<crate::B>::None;
    let _x: Holder::<C>::Out;
    match None { Option::<D>::None => {} _ => {} }
    Vec::<u8>::new();"""
    g = _run_body(tmp_path, body, "struct A;\nstruct B;\nstruct C;\nstruct D;\n")
    assert _edges(g, "use_type") == {
        ("src/lib.rs::run", f"src/lib.rs::{name}", "确定", line) for name, line in zip("ABCD", range(6, 10), strict=True)
    }

def test_nested_functions_nodes_edges_and_scoping(tmp_path: Path) -> None:
    source = """\
struct T;
impl T { fn go(&self) {} }
fn x() {}
fn leaf_target() {}
fn outer<T>(x: fn()) {
    first();
    /// Helper doc.
    fn first() {
        second();
        first();
    }
    fn second() {
        fn deep(v: T) {
            x();
            v.go();
            leaf_target();
        }
        deep(T);
    }
    { first(); }
    let _c = || second();
    assert_eq!(first(), ());
    m!(let first = || {}; first());
}
fn bystander() { first(); }
"""
    g = _build(tmp_path, {"src/lib.rs": source})
    for q, ls, le in (
        ("outer.first", 8, 11),
        ("outer.second", 12, 19),
        ("outer.second.deep", 13, 17),
    ):
        node = g.nodes[f"src/lib.rs::{q}"]
        assert (node["kind"], node["parent"], node["level"], node["line_start"], node["line_end"]) == (
            "function", "src/lib.rs", 3, ls, le,
        )
    assert g.nodes["src/lib.rs::outer.first"]["summary"] == "Helper doc."
    assert _edges(g, "call") == {
        ("src/lib.rs::outer", "src/lib.rs::outer.first", "确定", 6),
        ("src/lib.rs::outer.first", "src/lib.rs::outer.second", "确定", 9),
        ("src/lib.rs::outer.second.deep", "src/lib.rs::x", "确定", 14),
        ("src/lib.rs::outer.second.deep", "src/lib.rs::T.go", "推断", 15),
        ("src/lib.rs::outer.second.deep", "src/lib.rs::leaf_target", "确定", 16),
        ("src/lib.rs::outer.second", "src/lib.rs::outer.second.deep", "确定", 18),
        ("src/lib.rs::outer", "src/lib.rs::outer.first", "确定", 20),
        ("src/lib.rs::outer", "src/lib.rs::outer.second", "确定", 21),
        ("src/lib.rs::outer", "src/lib.rs::outer.first", "推断", 22),
    }
    assert _edges(g, "use_type") == {
        ("src/lib.rs::outer.second.deep", "src/lib.rs::T", "确定", 13),
    }
    assert g.unknown("src/lib.rs::outer") == {"first": ("动态", [])}
    assert g.out("src/lib.rs::bystander") == set()

def test_nested_functions_shadowing_siblings_globs_and_cfg(tmp_path: Path) -> None:
    source = """\
mod m { pub fn h() {} }
struct Foo;
impl Foo { fn go() {} }
fn h() {}
fn a() {}
fn b() {}
fn outer() {
    {
        fn sib() { a(); }
        sib();
    }
    {
        fn sib() { b(); }
        sib();
    }
    fn shadowed() { a(); }
    shadowed();
    let shadowed = || {};
    shadowed();
    #[cfg(unix)]
    fn h() {}
    h();
    fn g() {}
    {
        use m::*;
        g();
    }
    {
        use m::*;
        fn k() {}
        k();
    }
    fn Foo() {}
    Foo();
    Foo::go();
}
#[test]
fn in_test() {
    #[cfg(test)]
    fn helper() { a(); }
    helper();
}
"""
    g = _build(tmp_path, {"src/lib.rs": source})
    assert _edges(g, "call") == {
        ("src/lib.rs::outer.sib", "src/lib.rs::a", "确定", 9),
        ("src/lib.rs::outer", "src/lib.rs::outer.sib", "确定", 10),
        ("src/lib.rs::outer.sib#2", "src/lib.rs::b", "确定", 13),
        ("src/lib.rs::outer", "src/lib.rs::outer.sib#2", "确定", 14),
        ("src/lib.rs::outer.shadowed", "src/lib.rs::a", "确定", 16),
        ("src/lib.rs::outer", "src/lib.rs::outer.shadowed", "确定", 17),
        ("src/lib.rs::outer", "src/lib.rs::outer.k", "确定", 31),
        ("src/lib.rs::outer", "src/lib.rs::outer.Foo", "确定", 34),
        ("src/lib.rs::outer", "src/lib.rs::Foo.go", "确定", 35),
        ("src/lib.rs::in_test.helper", "src/lib.rs::a", "确定", 40),
        ("src/lib.rs::in_test", "src/lib.rs::in_test.helper", "确定", 41),
    }
    assert g.unknown("src/lib.rs::outer") == {
        "shadowed": ("动态", []),
        "h": ("候选", ["src/lib.rs::h", "src/lib.rs::outer.h"]),
        "g": ("候选", ["src/lib.rs::outer.g"]),
    }

def test_block_local_types_and_impl_methods_stay_on_enclosing_function(tmp_path: Path) -> None:
    source = """\
fn target() {}
fn outer() {
    struct Local;
    impl Local {
        fn work(&self) { target(); }
    }
    Local.work();
}
"""
    g = _build(tmp_path, {"src/lib.rs": source})
    assert "src/lib.rs::outer.Local" not in g.nodes
    assert "src/lib.rs::outer.work" not in g.nodes
    assert _edges(g, "call") == {("src/lib.rs::outer", "src/lib.rs::target", "确定", 5)}


def test_nested_function_effects_and_test_scope_are_own(tmp_path: Path) -> None:
    source = """\
fn outer() {
    fn writer() { std::fs::write("a", "b").ok(); }
    #[cfg(test)]
    fn test_writer() { std::fs::write("a", "b").ok(); }
    writer();
}
"""
    g = _build(tmp_path, {"src/lib.rs": source})
    diags = {(n["node_id"], n["tag"]) for n in g.notes if n["tag"].startswith("diag:")}
    assert diags == {("src/lib.rs::outer.writer", "diag:missing_effects")}

def test_let_shadowing_reads_previous_binding_before_rebinding(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct A;
struct B;
impl A { fn to_b(self) -> B { B } }
impl B { fn go(&self) {} }
fn run() {
    let x = A;
    let x = x.to_b();
    x.go();
    let y = A;
    let y = mystery();
    y.go();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::A.to_b", "推断", 7),
        ("src/lib.rs::run", "src/lib.rs::B.go", "推断", 8),
    }
    assert g.unknown("src/lib.rs::run") == {"y.go": ("候选", ["src/lib.rs::B.go"])}
