"""Tests for the Rust (tree-sitter-rust) extractor and Rust file discovery."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codekeel.config import discover_python_files, discover_source_files
from codekeel.extract.rust import (
    HAS_TREE_SITTER_RUST,
    RustFileFacts,
    extract_rust_file,
    extract_rust_source,
)

pytestmark = pytest.mark.skipif(not HAS_TREE_SITTER_RUST, reason="tree-sitter-rust not installed")


def _facts(source: str) -> RustFileFacts:
    facts = extract_rust_source(source, "src/lib.rs", "sha")
    assert facts.parse_error is None, facts.parse_error
    return facts


def _calls(facts: RustFileFacts, scope: str) -> list[tuple[str, str, str]]:
    return [(c.kind, c.path, c.bound) for c in facts.calls if c.scope_qualname == scope]


def test_symbols_kinds_visibility_and_docs() -> None:
    facts = _facts(
        """//! Crate doc.

/// A store.
/// Why: keep rows
#[derive(Debug)]
pub struct Store { pub(crate) rows: Vec<u8> }
pub(super) enum Mode { A, B(u8) }
union Raw { a: u8 }
type Alias = Store;
/** Port doc. */
pub trait Port: Send { fn put(&self); fn flush(&self) {} }
pub(in crate::a) const LIMIT: usize = 3;
static NAME: &str = "x";
impl Store { pub fn new() -> Self { Store { rows: vec![] } } }
macro_rules! log_it { () => {} }
mod inner { pub fn helper() {} }
#[path = "other_file.rs"]
mod other;
"""
    )
    got = {s.qualname: (s.kind, s.visibility, s.is_public) for s in facts.symbols}
    assert got == {
        "Store": ("class", "pub", 1),
        "Mode": ("type", "pub(super)", 0),
        "Raw": ("class", "", 0),
        "Alias": ("type", "", 0),
        "Port": ("port", "pub", 1),
        "Port.put": ("method", "", 1),
        "Port.flush": ("method", "", 1),
        "LIMIT": ("const", "pub(in crate::a)", 0),
        "NAME": ("const", "", 0),
        "Store.new": ("method", "pub", 1),
        "log_it!": ("macro", "", 0),
        "inner.helper": ("function", "pub", 1),
    }
    by_name = {s.qualname: s for s in facts.symbols}
    assert by_name["Store"].doc_raw == "/// A store.\n/// Why: keep rows"
    assert by_name["Port"].doc_raw == "/** Port doc. */"
    assert by_name["Mode"].variants == ("A", "B")
    assert by_name["Port"].bases == ("Send",)
    assert facts.doc_raw == "//! Crate doc."
    assert [(m.name, m.inline, m.path_attr) for m in facts.mods] == [
        ("inner", True, ""),
        ("other", False, "other_file.rs"),
    ]


def test_use_trees_are_fully_expanded_with_lines() -> None:
    facts = _facts(
        """use crate::a::{
    self,
    b::C as D,
    e::*,
};
pub use super::Thing;
use ::serde::Serialize;
extern crate alloc as heap;
use std::fmt::Write as _;
"""
    )
    got = [
        (i.module, i.alias, i.line, i.is_glob, i.is_self, i.visibility)
        for i in sorted(facts.imports, key=lambda i: i.line)
    ]
    assert got == [
        ("crate::a", "a", 2, False, True, ""),
        ("crate::a::b::C", "D", 3, False, False, ""),
        ("crate::a::e", "", 4, True, False, ""),
        ("super::Thing", "Thing", 6, False, False, "pub"),
        ("::serde::Serialize", "Serialize", 7, False, False, ""),
        ("::alloc", "heap", 8, False, False, ""),
        ("std::fmt::Write", "", 9, False, False, ""),
    ]


def test_same_named_methods_from_two_trait_impls_do_not_collide() -> None:
    facts = _facts(
        """struct S;
impl std::fmt::Display for S { fn fmt(&self, f: &mut F) -> R { todo!() } }
impl std::fmt::Debug for S { fn fmt(&self, f: &mut F) -> R { todo!() } }
impl From<a::Error> for S { fn from(e: a::Error) -> Self { S } }
impl From<b::Error> for S { fn from(e: b::Error) -> Self { S } }
impl<'a> IntoIterator for &'a S { fn into_iter(self) {} }
#[cfg(unix)] fn twice() {}
#[cfg(windows)] fn twice() {}
"""
    )
    assert [s.qualname for s in facts.symbols] == [
        "S",
        "S.<Display>.fmt",
        "S.<Debug>.fmt",
        "S.<From<Error>>.from",
        "S.<From<Error>>.from#2",
        "&S.<IntoIterator>.into_iter",
        "twice",
        "twice#2",
    ]


def test_local_bindings_shadow_bare_calls_only_within_their_scope() -> None:
    facts = _facts(
        """fn f(param: fn()) {
    before();
    let before = 1;
    param();
    before();
    let c = |arg: fn()| arg();
    if let Some(found) = x { found() } else { found() }
    for item in items { item() }
    item();
    match x { Some(m) => m(), _ => m() }
    fn nested() { param() }
    nested();
}
"""
    )
    assert _calls(facts, "f") == [
        ("path", "before", ""),
        ("path", "param", "value"),
        ("path", "before", "value"),
        ("path", "arg", "value"),
        ("path", "found", "value"),
        ("path", "found", ""),
        ("path", "item", "value"),
        ("path", "item", ""),
        ("path", "m", "value"),
        ("path", "m", ""),
        ("path", "nested", "local_fn"),
    ]
    assert _calls(facts, "f.nested") == [
        ("path", "param", ""),  # 嵌套 fn 看不见外层局部变量
    ]


def test_block_level_use_and_generics() -> None:
    facts = _facts(
        """fn f<T: Tr>() {
    use crate::a::run as go;
    go();
    T::make();
    { #[cfg(a)] use x::pick; #[cfg(b)] use y::pick; pick(); }
}
"""
    )
    assert _calls(facts, "f") == [
        ("path", "crate::a::run", ""),
        ("path", "T::make", "generic"),
        ("path", "pick", "ambiguous"),
    ]


def test_macro_token_trees_yield_calls_and_keep_shadowing() -> None:
    facts = _facts(
        """fn f(cfg: &Config) {
    assert_eq!(a::b(1), cfg.check(), "{}", Foo::new().tail());
    assert!(items.iter().any(|h| h()));
    tokio::select! { picked = fut() => picked() }
    vec![make::<u8>()];
    stringify!(not_a_call());
}
"""
    )
    macro_calls = [(c.path, c.receiver, c.bound) for c in facts.calls if c.in_macro]
    assert macro_calls == [
        ("a::b", "", ""),
        ("check", "cfg", ""),
        ("Foo::new", "", ""),
        ("tail", "", ""),
        ("iter", "items", ""),
        ("any", "", ""),
        ("h", "", "value"),
        ("fut", "", ""),
        ("picked", "", "value"),
        ("make", "", ""),
    ]
    check = next(c for c in facts.calls if c.path == "check")
    assert check.receiver_expr is not None and check.receiver_expr.type is not None
    assert check.receiver_expr.type.path == "Config"


def test_receiver_types_and_chains_from_written_facts() -> None:
    facts = _facts(
        """fn f(a: &mut Repo, b: Arc<Repo>, c: &dyn Port, d: impl Port) {
    let e: Repo = make();
    let g = Repo::new();
    a.go(); b.go(); c.go(); d.go(); e.go(); g.go();
}
"""
    )
    got = {}
    for c in facts.calls:
        if c.kind != "method":
            continue
        expr = c.receiver_expr
        assert expr is not None
        if expr.root == "type":
            assert expr.type is not None
            inner = expr.type.args[0].path if expr.type.args else ""
            got[c.receiver] = ("type", expr.type.kind, expr.type.path, inner)
        else:
            got[c.receiver] = (expr.root, expr.path)
    assert got == {
        "a": ("type", "path", "Repo", ""),
        "b": ("type", "path", "Arc", "Repo"),
        "c": ("type", "dyn", "", ""),
        "d": ("type", "impl", "", ""),
        "e": ("type", "path", "Repo", ""),
        "g": ("call", "Repo::new"),
    }


def test_recursive_type_args_return_types_derives_and_cache_round_trip() -> None:
    facts = _facts(
        """#[derive(Clone, std::fmt::Debug)]
#[cfg_attr(feature = "x", derive(Copy))]
struct Foo;
type AppResult<T> = std::result::Result<T, Err>;
const DEFAULT_FOO: &Foo = todo!();
static GLOBAL_FOO: Option<Foo> = None;
async fn load() -> Result<Option<Arc<Foo>>, Err> { todo!() }
fn body(items: &[Foo]) {
    let x = load().await?.unwrap();
    for item in items.iter() { item.go(); }
    x.go();
}
"""
    )
    by_name = {s.qualname: s for s in facts.symbols}
    assert by_name["Foo"].derives == ("Clone", "std::fmt::Debug")
    assert by_name["AppResult"].type_params == ("T",)
    assert by_name["AppResult"].field_types["="].path == "std::result::Result"
    assert by_name["DEFAULT_FOO"].return_type is not None
    assert (by_name["DEFAULT_FOO"].return_type.path, by_name["DEFAULT_FOO"].return_type.ref_depth) == ("Foo", 1)
    assert by_name["GLOBAL_FOO"].return_type is not None
    assert by_name["GLOBAL_FOO"].return_type.args[0].path == "Foo"
    assert by_name["load"].is_async is True
    ret = by_name["load"].return_type
    assert ret is not None and ret.path == "Result"
    assert ret.args[0].path == "Option"
    assert ret.args[0].args[0].path == "Arc"
    assert ret.args[0].args[0].args[0].path == "Foo"
    assert RustFileFacts.from_dict(json.loads(json.dumps(facts, ensure_ascii=True, default=vars))) == facts


def test_test_markers_and_effects() -> None:
    facts = _facts(
        """use std::fs;
use tokio::process::Command;
use std::fs::OpenOptions;

fn save() { fs::write("a", "b").ok(); }
fn launch() { Command::new("ls").spawn(); }
fn append() { OpenOptions::new().append(true).open("log"); }
fn read_only() { OpenOptions::new().read(true).open("log"); fs::read("a"); }
struct Command2;
fn local() { let fs = Fake; fs::write(); }
#[cfg(test)]
mod tests { fn helper() {} #[tokio::test] async fn case() {} }
#[test]
fn top() {}
#[cfg(not(test))]
fn release() {}
"""
    )
    effects = {s.qualname: s.detected_effects for s in facts.symbols if s.kind == "function"}
    assert effects["save"] == ("file",)
    assert effects["launch"] == ("process",)
    assert effects["append"] == ("file",)
    assert effects["read_only"] == ()
    tests = {s.qualname for s in facts.symbols if s.is_test}
    assert tests == {"tests.helper", "tests.case", "top"}


def test_syntax_error_sets_parse_error_and_keeps_other_symbols() -> None:
    facts = extract_rust_source("fn good() {}\nfn bad( {\n", "src/lib.rs", "sha")
    assert facts.parse_error is not None
    assert facts.parse_error.startswith("Rust syntax error at L")
    assert "good" in {s.qualname for s in facts.symbols}


def test_facts_survive_the_cache_round_trip() -> None:
    facts = _facts(
        """//! doc
use a::*;
mod m { pub struct S { f: Box<dyn T> } impl S { fn g(&self) { use b::*; self.f.h(); k(); } } }
"""
    )
    assert RustFileFacts.from_dict(json.loads(json.dumps(facts, ensure_ascii=True, default=vars))) == facts


def test_cargo_output_is_skipped_for_rust_only(tmp_path: Path) -> None:
    def _write(rel: str, text: str = "") -> None:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    _write("src/lib.rs")
    _write("src/target/mod.rs")  # 名字叫 target 的真实模块目录要保留
    _write("target/CACHEDIR.TAG", "Signature: 8a477f597d28d172789f06886806bc55")
    _write("target/debug/out/out.rs")
    _write("target/debug/out/gen.py")
    _write("vendor/CACHEDIR.TAG")
    _write("vendor/dep/src/lib.rs")

    assert discover_source_files(tmp_path) == ["src/lib.rs", "src/target/mod.rs", "target/debug/out/gen.py"]
    assert discover_python_files(tmp_path) == ["target/debug/out/gen.py"]
    assert discover_source_files(tmp_path, include_rust=False) == ["target/debug/out/gen.py"]


def test_build_and_dist_are_walked_only_as_rust_module_directories(tmp_path: Path) -> None:
    for rel in (
        "src/build/mod.rs", "src/build/gen.py", "src/dist.rs", "src/dist/part.rs", "src/dist/x.ts",
        "Cargo.toml", "build.rs", "build/out.rs", "build/gen.py", "web/dist/bundle.js", "web/dist/x.rs",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")

    # `Cargo.toml` 旁边的 `build.rs` 是构建脚本，`build/` 仍是产物目录
    assert discover_source_files(tmp_path) == ["build.rs", "src/build/mod.rs", "src/dist/part.rs", "src/dist.rs"]
    assert discover_source_files(tmp_path, include_rust=False) == []
    assert discover_python_files(tmp_path) == []


def test_repeated_and_wrapped_type_params_mark_impl_specialised() -> None:
    facts = _facts(
        """struct P<A, B>(A, B);
struct F<T>(T);
struct L<'a, T>(&'a T);
struct A<const N: usize, const M: usize>;
impl<X> P<X, X> { fn rep() {} }
impl<X, Y> P<X, Y> { fn plain() {} }
impl<'a, X> F<&'a X> { fn by_ref() {} }
impl<X> F<Vec<X>> { fn wrapped() {} }
impl<'a, X> L<'a, X> { fn with_lt() {} }
impl<const N: usize> A<N, N> { fn const_rep() {} }
impl<const N: usize, const M: usize> A<N, M> { fn const_plain() {} }
"""
    )
    flags = {s.qualname: s.restricted_impl for s in facts.symbols if s.kind == "method"}
    assert flags == {
        "P.rep": True,
        "P.plain": False,
        "F.by_ref": True,
        "F.wrapped": True,
        "L.with_lt": False,
        "A.const_rep": True,
        "A.const_plain": False,
    }


def test_nested_functions_extract_as_block_local_symbols_with_own_effects_and_docs() -> None:
    facts = _facts(
        """use std::fs;
struct S;
impl S {
    fn work(&self) {
        /// Inner doc.
        #[cfg(unix)]
        pub fn helper(a: u8) {
            fs::write("x", "y").ok();
            fn leaf() { std::process::Command::new("ls"); }
            leaf();
        }
        helper(1);
        struct Local;
        impl Local { fn m(&self) { fs::write("z", "w").ok(); } }
    }
}
"""
    )
    by_q = {s.qualname: s for s in facts.symbols}
    assert set(by_q) == {"S", "S.work", "S.work.helper", "S.work.helper.leaf"}
    helper = by_q["S.work.helper"]
    leaf = by_q["S.work.helper.leaf"]
    assert (helper.kind, helper.block_local, helper.visibility, helper.is_public, helper.cfg) == (
        "function", True, "pub", 1, "cfg(unix)",
    )
    assert helper.doc_raw == "/// Inner doc."
    assert helper.params == ("a",)
    assert helper.detected_effects == ("file",)
    assert leaf.detected_effects == ("process",)
    assert by_q["S.work"].detected_effects == ("file",)  # 块内 impl 方法的副作用仍记到外层函数
    assert RustFileFacts.from_dict(json.loads(json.dumps(facts, ensure_ascii=True, default=vars))) == facts


def test_cfg_if_not_test_else_marks_only_exact_two_arm_form() -> None:
    facts = _facts(
        """cfg_if::cfg_if! {
    if #[cfg(not(test))] {
        fn prod_a() {}
    } else {
        fn test_b() {}
    }
}
cfg_if! {
    if #[cfg(test)] {
        fn test_c() {}
    } else {
        fn prod_d() {}
    }
}
cfg_if! {
    if #[cfg(all(unix, not(test)))] {
        fn prod_e() {}
    } else {
        fn prod_f() {}
    }
}
cfg_if! {
    if #[cfg(not(test))] {
        fn prod_g() {}
    } else if #[cfg(unix)] {
        fn prod_h() {}
    } else {
        fn prod_i() {}
    }
}
"""
    )
    got = {s.qualname: s.is_test for s in facts.symbols}
    assert got == {
        "prod_a": False,
        "test_b": True,
        "test_c": True,
        "prod_d": False,
        "prod_e": False,
        "prod_f": False,
        "prod_g": False,
        "prod_h": False,
        "prod_i": False,
    }


def _at_of(source: str, needle: str, occurrence: int = 0) -> tuple[int, int]:
    """Return expected (1-based line, 0-based UTF-8 byte col) of `needle` in `source` (BOM-stripped)."""
    clean = source.removeprefix("\ufeff")
    raw = clean.encode("utf-8")
    target = needle.encode("utf-8")
    idx = -1
    for _ in range(occurrence + 1):
        idx = raw.index(target, idx + 1)
    line = raw[:idx].count(b"\n") + 1
    line_start = raw.rfind(b"\n", 0, idx) + 1
    return (line, idx - line_start)


def test_name_token_positions_symbols_calls_refs_and_imports() -> None:
    src = (
        "/* 中文🚀 */ use a::\n"
        "    b::Item as Alias;\n"
        "use a::{self, b::C as D, e::*, self as root};\n"
        "use std::fmt::Write as _;\n"
        "use a::r#type as T;\n"
        "extern crate alloc as heap;\n"
        "/* 🦀 */ pub struct r#match { f: a::\n"
        "    b::Foo<c::Bar> }\n"
        "trait Tr { fn sig(&self); }\n"
        "impl Tr for r#match { fn sig(&self) {} }\n"
        "const K: usize = 1;\n"
        "macro_rules! r#try { () => {} }\n"
        "fn work(x: &r#match) -> a::b::Foo<()> {\n"
        "    /* 中文 */ a::\n"
        "        b::<u8>::r#fn::<i32>();\n"
        "    /* 🎉 */ x.r#type::<u8>();\n"
        "    my_mod::\n"
        "        my_mac!();\n"
        "    <T as a::Tr>::method::<u8>();\n"
        "    let _ = a::\n"
        "        b::<u8>::VAL;\n"
        "    fn inner() {}\n"
        "    inner();\n"
        "    todo!()\n"
        "}\n"
    )
    facts = _facts(src)

    sym_at = {s.qualname: s.at for s in facts.symbols}
    assert sym_at["match"] == _at_of(src, "r#match", 0)
    assert sym_at["Tr"] == _at_of(src, "Tr", 0)
    assert sym_at["Tr.sig"] == _at_of(src, "sig", 0)
    assert sym_at["match.<Tr>.sig"] == _at_of(src, "sig", 1)
    assert sym_at["K"] == _at_of(src, "K", 0)
    assert sym_at["try!"] == _at_of(src, "r#try", 0)
    assert sym_at["work"] == _at_of(src, "work", 0)
    assert sym_at["work.inner"] == _at_of(src, "inner", 0)

    # Imports: leaf name as written before `as`; globs stay (0, 0).
    imp_by_key = {(i.module, i.alias, i.is_glob, i.is_self): i for i in facts.imports}
    assert imp_by_key[("a::b::Item", "Alias", False, False)].at == _at_of(src, "Item")
    assert imp_by_key[("a::b::Item", "Alias", False, False)].line == 1  # existing `line` untouched
    assert imp_by_key[("a", "a", False, True)].at == _at_of(src, "self", 0)
    assert imp_by_key[("a::b::C", "D", False, False)].at == _at_of(src, "C")
    assert imp_by_key[("a::e", "", True, False)].at == (0, 0)
    assert imp_by_key[("a", "root", False, True)].at == _at_of(src, "self", 1)
    assert imp_by_key[("std::fmt::Write", "", False, False)].at == _at_of(src, "Write")
    assert imp_by_key[("a::type", "T", False, False)].at == _at_of(src, "r#type", 0)
    assert imp_by_key[("::alloc", "heap", False, False)].at == _at_of(src, "alloc")

    # Calls: last path segment, method name, macro name without `!`, turbofish & raw idents.
    calls = {(c.kind, c.path): c for c in facts.calls if c.scope_qualname == "work"}
    assert calls[("path", "a::b::fn")].at == _at_of(src, "r#fn")
    assert calls[("method", "type")].at == _at_of(src, "r#type", 1)
    assert calls[("macro", "my_mod::my_mac")].at == _at_of(src, "my_mac")
    assert calls[("macro", "my_mod::my_mac")].line == 17  # existing `line` stays on macro start
    assert calls[("dynamic", "<T as a::Tr>::method")].at == _at_of(src, "method")
    assert calls[("path", "inner")].at == _at_of(src, "inner", 1)
    assert calls[("macro", "todo")].at == _at_of(src, "todo")

    # Type & value refs: last path segment even across multi-line paths and turbofish.
    refs = {(r.path, r.ns): r for r in facts.type_refs}
    assert refs[("a::b::Foo", "type")].at == _at_of(src, "Foo", 1)
    assert refs[("c::Bar", "type")].at == _at_of(src, "Bar")
    assert refs[("a::b::VAL", "any")].at == _at_of(src, "VAL")
    assert refs[("a::b::VAL", "any")].line == 20  # existing `line` untouched
    field_foo = next(r for r in facts.type_refs if r.scope_qualname == "match" and r.path == "a::b::Foo")
    assert field_foo.at == _at_of(src, "Foo", 0)
    assert field_foo.line == 7

    # Survives JSON cache round-trip with `at` preserved as tuple[int, int].
    restored = RustFileFacts.from_dict(json.loads(json.dumps(facts, ensure_ascii=True, default=vars)))
    assert restored == facts
    assert isinstance(restored.symbols[0].at, tuple)


def test_name_token_positions_in_macro_arguments() -> None:
    src = (
        "fn f(x: &S) {\n"
        '    assert_eq!("中文🚀", a::b::<u8>::call_one(), make::<u8>());\n'
        "    /* 🦀 */ dbg!(x.r#type::<u8>(), inner::sub_mac!(), a::b::<T>::ITEM);\n"
        "}\n"
    )
    facts = _facts(src)
    macro_calls = {(c.kind, c.path): c.at for c in facts.calls if c.in_macro}
    assert macro_calls[("path", "a::b::call_one")] == _at_of(src, "call_one")
    assert macro_calls[("path", "make")] == _at_of(src, "make")
    assert macro_calls[("method", "type")] == _at_of(src, "r#type")
    assert macro_calls[("macro", "inner::sub_mac")] == _at_of(src, "sub_mac")
    macro_refs = {r.path: r.at for r in facts.type_refs if r.in_macro}
    assert macro_refs["a::b::ITEM"] == _at_of(src, "ITEM")


def test_name_token_positions_in_cfg_if_and_with_bom(tmp_path: Path) -> None:
    src = (
        "\ufeffuse a::First;\n"
        "/* 中文 */ cfg_if::cfg_if! {\n"
        "    if #[cfg(unix)] {\n"
        "        /* 🚀 */ fn arm_a() { First::go(); }\n"
        "    } else {\n"
        "        use b::Second as S;\n"
        "        fn arm_b(_: b::Arg) {}\n"
        "    }\n"
        "}\n"
    )
    facts_src = _facts(src)
    p = tmp_path / "bom.rs"
    p.write_bytes(src.encode("utf-8"))
    facts_file = extract_rust_file(p, "src/lib.rs", "sha")
    assert facts_file == facts_src

    # Line 1 must NOT be shifted by 3 bytes due to UTF-8 BOM.
    first_imp = next(i for i in facts_src.imports if i.name == "First")
    assert first_imp.at == (1, 7)
    assert first_imp.at == _at_of(src, "First", 0)

    sym_at = {s.qualname: s.at for s in facts_src.symbols}
    assert sym_at["arm_a"] == _at_of(src, "arm_a")
    assert sym_at["arm_b"] == _at_of(src, "arm_b")
    go_call = next(c for c in facts_src.calls if c.path == "First::go")
    assert go_call.at == _at_of(src, "go")
    sec_imp = next(i for i in facts_src.imports if i.name == "Second")
    assert sec_imp.at == _at_of(src, "Second")
    arg_ref = next(r for r in facts_src.type_refs if r.path == "b::Arg")
    assert arg_ref.at == _at_of(src, "Arg")


def test_impl_bounds_and_repeated_lifetimes_mark_impl_restricted() -> None:
    facts = _facts(
        """trait Special {}
struct Wrap<T>(T);
struct Pair<'a, 'b>(&'a u8, &'b u8);
impl<T: Special> Wrap<T> { fn inline_bound() {} }
impl<T> Wrap<T> where T: Special { fn where_bound() {} }
impl<T: ?Sized> Wrap<T> { fn relaxed_unsized() {} }
impl<'a> Pair<'a, 'a> { fn repeated_lt() {} }
impl<'a> Pair<'static, 'a> { fn static_lt() {} }
impl<'a, 'b> Pair<'a, 'b> { fn distinct_lt() {} }
"""
    )
    flags = {s.qualname: s.restricted_impl for s in facts.symbols if s.kind == "method"}
    assert flags == {
        "Wrap.inline_bound": True,
        "Wrap.where_bound": True,
        "Wrap.relaxed_unsized": False,
        "Pair.repeated_lt": True,
        "Pair.static_lt": True,
        "Pair.distinct_lt": False,
    }


def test_const_generic_params_and_parenthesised_bounded_dyn_types() -> None:
    facts = _facts(
        """type Pick<const N: usize, X, Y> = Result<Y, X>;
struct Tup(#[cfg(any())] A, B);
struct Plain(A, B);
fn f(
    a: &(dyn Tr + 'static),
    b: Box<(dyn Tr + Send)>,
    c: Arc<dyn Tr + 'static + Send + Sync>,
    d: (A),
    e: (A,),
) {}
"""
    )
    by_name = {s.name: s for s in facts.symbols}
    assert by_name["Pick"].type_params == ("N", "X", "Y")
    assert by_name["Tup"].field_types == {}
    assert set(by_name["Plain"].field_types) == {"0", "1"}
    fn_calls = {s.name: s for s in facts.symbols}
    assert "f" in fn_calls
    # Check type_fact via struct fields covering the exact same type forms
    holder = _facts(
        """struct H {
    a: &(dyn Tr + 'static),
    b: Box<(dyn Tr + Send)>,
    c: Arc<dyn Tr + 'static + Send + Sync>,
    d: (A),
    e: (A,),
}
"""
    )
    fields = next(s for s in holder.symbols if s.name == "H").field_types
    assert fields["a"].kind == "dyn" and fields["a"].ref_depth == 1
    assert fields["b"].path == "Box" and fields["b"].args[0].kind == "dyn"
    assert fields["c"].path == "Arc" and fields["c"].args[0].kind == "dyn"
    assert fields["d"].kind == "path" and fields["d"].path == "A"
    assert fields["e"].kind == "other"
