"""Rust resolver tests: method probing, impls, traits, blankets, aliases, and assoc consts."""

from __future__ import annotations

from pathlib import Path

import pytest
from rust_resolve_helpers import _build, _edges, _run_body

from codekeel.extract.rust import HAS_TREE_SITTER_RUST

pytestmark = pytest.mark.skipif(not HAS_TREE_SITTER_RUST, reason="tree-sitter-rust not installed")

REPO_AND_PORT = """
use std::sync::Arc;
pub struct Repo { child: Child, shared: Arc<Child>, port: Box<dyn Port> }
pub struct Child;
impl Child { pub fn ping(&self) {} pub fn clone(&self) -> Child { Child } }
pub trait Port { fn put(&self); fn flush(&self) {} }
impl Port for Child { fn put(&self) {} }
impl Repo { pub fn save(&self) {} }
"""


def test_self_and_annotated_receivers_are_inferred(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": REPO_AND_PORT
            + """
impl Repo {
    fn run(&self) { self.save(); self.child.ping(); self.shared.ping(); Self::save(self); }
}
fn typed(r: &Repo, c: Arc<Child>) { r.save(); c.ping(); r.child.put(); }
"""
        },
    )
    assert g.out("src/lib.rs::Repo.run") == {
        ("src/lib.rs::Repo.save", "推断"),
        ("src/lib.rs::Child.ping", "推断"),
        ("src/lib.rs::Repo.save", "确定"),  # `Self::save` 是写明的路径
    }
    assert g.out("src/lib.rs::typed") == {
        ("src/lib.rs::Repo.save", "推断"),
        ("src/lib.rs::Child.ping", "推断"),
        ("src/lib.rs::Child.<Port>.put", "推断"),
    }

def test_unknown_receivers_and_dynamic_dispatch_are_admitted(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": REPO_AND_PORT
            + """
fn guess(v: CustomList) { let r = make(); r.save(); for x in v { x.ping() } }
fn dynamic(p: &dyn Port, q: impl Port, r: &Repo) { p.put(); q.put(); r.port.put(); Port::put(p); }
fn generic<T: Port>(t: T) { t.put(); }
fn wrapped(c: Arc<Child>, v: Vec<Child>) { c.clone(); v.len(); }
fn default_method(c: &Child) { c.flush(); }
"""
        },
    )
    for name in ("guess", "dynamic", "generic", "wrapped", "default_method"):
        assert g.out(f"src/lib.rs::{name}") == set(), name
    assert g.unknown("src/lib.rs::guess")["r.save"] == ("常见名", ["src/lib.rs::Repo.save"])
    assert g.unknown("src/lib.rs::guess")["x.ping"] == ("候选", ["src/lib.rs::Child.ping"])
    dynamic = g.unknown("src/lib.rs::dynamic")
    assert {name: reason for name, (reason, _) in dynamic.items()} == {
        "p.put": "动态",
        "q.put": "动态",
        "r.port.put": "动态",
        "Port::put": "动态",
    }
    assert g.unknown("src/lib.rs::generic")["t.put"][0] == "动态"
    # `Arc` 自己的 `clone` 不能穿透到 `Child::clone`；`Vec` 是仓外类型，不记
    assert set(g.unknown("src/lib.rs::wrapped")) == {"c.clone"}
    assert g.unknown("src/lib.rs::default_method")["c.flush"] == ("动态", ["src/lib.rs::Port.flush"])

def test_reference_impls_do_not_pretend_to_be_certain(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """
pub struct B;
impl B { fn bytes(&self) {} fn only(&self) {} }
pub trait AsBytes { fn bytes(&self); fn len2(&self); }
impl AsBytes for &B { fn bytes(&self) {} fn len2(&self) { self.only(); } }
pub trait Off { fn off(&self); }
impl Off for &B { fn off(&self) { self.bytes(); self.len2(); } }
"""
        },
    )
    assert g.out("src/lib.rs::&B.<Off>.off") == {("src/lib.rs::&B.<AsBytes>.len2", "推断")}
    assert g.unknown("src/lib.rs::&B.<Off>.off") == {
        "self.bytes": ("候选", ["src/lib.rs::&B.<AsBytes>.bytes", "src/lib.rs::B.bytes"])
    }
    assert g.out("src/lib.rs::&B.<AsBytes>.len2") == {("src/lib.rs::B.only", "推断")}

def test_assoc_functions_respect_cfg_visibility_and_probing(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
pub trait T { fn gated() {} fn hidden() {} fn dot(&self) {} fn open() {} }
mod m {
    pub struct S;
    impl S {
        #[cfg(unix)]
        pub fn gated() {}
        #[cfg(unix)]
        pub fn alone() {}
        fn hidden() {}
        pub fn dot(&self) {}
        pub fn open() {}
    }
}
use m::S;
impl T for S {
    fn gated() {}
    fn hidden() {}
    fn dot(&self) {}
}
fn run(s: S) {
    S::gated();
    S::alone();
    S::hidden();
    S::open();
    s.dot();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::m.S.alone", "确定", 22),
        ("src/lib.rs::run", "src/lib.rs::S.<T>.hidden", "推断", 23),
        ("src/lib.rs::run", "src/lib.rs::m.S.open", "确定", 24),
        ("src/lib.rs::run", "src/lib.rs::m.S.dot", "推断", 25),  # 接收者写法相同，固有方法先匹配
    }
    assert set(g.unknown("src/lib.rs::run")) == {"S::gated"}

def test_plain_type_alias_is_followed(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct Match;
impl Match { fn len(&self) {} fn make() {} }
type Range = Match;
type Again = Range;
type Many<T> = Match;
type Loop = Loop;
fn run(r: Again, m: Many<u8>, l: Loop) {
    r.len();
    Range::make();
    m.len();
    l.len();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::Match.len", "推断", 8),
        ("src/lib.rs::run", "src/lib.rs::Match.make", "确定", 9),
        ("src/lib.rs::run", "src/lib.rs::Match.len", "推断", 10),
    }
    assert set(g.unknown("src/lib.rs::run")) == {"l.len"}

@pytest.mark.parametrize(
    ("inherent", "other", "linked"),
    [
        ("&self", "impl T for S { fn go(&'_ self) {} }", True),
        ("self", "impl T for S { fn go(mut self) {} }", True),
        ("&mut self", "impl T for S { fn go(&mut self) {} }", True),
        ("&self", "impl T for S { fn go(self) {} }", False),
        ("&mut self", "impl T for S { fn go(&self) {} }", False),
        ("&self", "impl T for S { fn go(self: &Self) {} }", False),
        ("&self", "impl<X> T for X { fn go(self) {} }", False),
        ("self", "impl<X> T for X { fn go(self) {} }", False),
        ("&self", "impl<X> T for X { fn go(&self) {} }", False),
        ("&self", "impl T for &S { fn go(&self) {} }", False),
        ("&self", "trait D { fn go(&self) {} }\nimpl D for S {}", True),
        ("&self", "trait D { fn go(self) {} }\nimpl D for S {}", False),
    ],
)
def test_dot_call_keeps_the_inherent_method_only_when_probed_first(
    tmp_path: Path, inherent: str, other: str, linked: bool
) -> None:
    source = f"struct S;\nimpl S {{ fn go({inherent}) {{}} }}\n{other}\nfn run(s: S) {{\n    s.go();\n}}\n"
    g = _build(tmp_path, {"src/lib.rs": source})
    assert g.out("src/lib.rs::run") == ({("src/lib.rs::S.go", "推断")} if linked else set())
    assert set(g.unknown("src/lib.rs::run")) == (set() if linked else {"s.go"})

@pytest.mark.parametrize(("owner", "certain"), [("impl F<u8>", False), ("impl<T> F<T>", True)])
def test_specialised_inherent_impl_yields_to_trait_defaults(tmp_path: Path, owner: str, certain: bool) -> None:
    decls = f"struct F<T>(T);\ntrait Tr {{ fn go() {{}} }}\n{owner} {{ fn go() {{}} }}\nimpl Tr for F<u16> {{}}\n"
    g = _run_body(tmp_path, "    F::<u16>::go();", decls)
    assert g.out("src/lib.rs::run") == ({("src/lib.rs::F.go", "确定")} if certain else set())
    expected_unknown = {} if certain else {"F::go": ("候选", ["src/lib.rs::F.go", "src/lib.rs::Tr.go"])}
    assert g.unknown("src/lib.rs::run") == expected_unknown

@pytest.mark.parametrize(("name", "certain"), [("default", False), ("make", True)])
def test_gated_inherent_method_may_be_a_derived_one(tmp_path: Path, name: str, certain: bool) -> None:
    decls = f"#[derive(Default)]\nstruct S;\nimpl S {{\n    #[cfg(unix)]\n    fn {name}() -> S {{ S }}\n}}\n"
    g = _run_body(tmp_path, f"    S::{name}();", decls)
    assert g.out("src/lib.rs::run") == ({(f"src/lib.rs::S.{name}", "确定")} if certain else set())
    assert set(g.unknown("src/lib.rs::run")) == (set() if certain else {"S::default"})

@pytest.mark.parametrize(
    ("blanket", "extra", "excluded"),
    [
        ("impl<T: R> Tr for T", "", True),
        ("impl<T> Tr for T where T: R", "", True),
        ("impl<T: R> Tr for T", "impl<'a, X: R> R for &'a X {}\n", True),
        ("impl<T: R> Tr for T", "impl R for S {}\n", False),
        ("impl<T: R> Tr for T", "impl R for &S {}\n", False),
        ("impl<T: R> Tr for T", "impl<X> R for X {}\n", False),
        ("impl<T: std::fmt::Debug> Tr for T", "", False),
        ("impl<T> Tr for T", "", False),
    ],
)
def test_blanket_impl_is_excluded_only_by_an_unmet_repo_bound(
    tmp_path: Path, blanket: str, extra: str, excluded: bool
) -> None:
    decls = f"trait R {{}}\ntrait Tr {{ fn go(&self); }}\n{blanket} {{ fn go(&self) {{}} }}\n{extra}"
    decls += "struct S;\nimpl S { fn go(&self) {} }\n"
    g = _build(tmp_path, {"src/lib.rs": f"{decls}fn run(s: S) {{\n    s.go();\n}}\n"})
    assert g.out("src/lib.rs::run") == ({("src/lib.rs::S.go", "推断")} if excluded else set())
    assert set(g.unknown("src/lib.rs::run")) == (set() if excluded else {"s.go"})

@pytest.mark.parametrize(("receiver", "certain"), [("", True), ("self", False)])
def test_dot_calls_only_consider_methods_with_a_receiver(tmp_path: Path, receiver: str, certain: bool) -> None:
    param = receiver or "x: u8"
    source = (
        "struct S;\nimpl S { fn from(&self) {} }\n"
        f"trait Make {{ fn from({param}) -> S; }}\nimpl Make for S {{ fn from({param}) -> S {{ S }} }}\n"
        "fn run(s: S) {\n    s.from();\n}\n"
    )
    g = _build(tmp_path, {"src/lib.rs": source})
    # 带 `self` 的那份按值接收，比固有的 `&self` 先匹配。
    assert g.out("src/lib.rs::run") == ({("src/lib.rs::S.from", "推断")} if certain else set())
    assert set(g.unknown("src/lib.rs::run")) == (set() if certain else {"s.from"})

@pytest.mark.parametrize(
    ("decl", "owner", "call", "certain"),
    [
        ("struct P<A, B>(A, B);", "impl<X> P<X, X>", "P::<u8, u16>::go();", False),
        ("struct P<A, B>(A, B);", "impl<X, Y> P<X, Y>", "P::<u8, u16>::go();", True),
        ("struct F<T>(T);", "impl<'a, X> F<&'a X>", "F::<u8>::go();", False),
        ("struct F<T>(T);", "impl<X> F<Vec<X>>", "F::<u8>::go();", False),
        ("struct F<'a, T>(&'a T);", "impl<'a, X> F<'a, X>", "F::<u8>::go();", True),
    ],
)
def test_repeated_or_wrapped_type_params_in_impl_yield_to_trait(
    tmp_path: Path, decl: str, owner: str, call: str, certain: bool
) -> None:
    target = "P<A, B>" if "P<" in decl else ("F<'_, T>" if "'a" in decl else "F<T>")
    params = "<A, B>" if "P<" in decl else "<T>"
    sym_name = "P" if "P<" in decl else "F"
    decls = f"{decl}\ntrait Tr {{ fn go() {{}} }}\n{owner} {{ fn go() {{}} }}\nimpl{params} Tr for {target} {{}}\n"
    g = _run_body(tmp_path, f"    {call}", decls)
    assert g.out("src/lib.rs::run") == ({(f"src/lib.rs::{sym_name}.go", "确定")} if certain else set())
    assert g.unknown("src/lib.rs::run") == (
        {} if certain else {f"{sym_name}::go": ("候选", [f"src/lib.rs::{sym_name}.go", "src/lib.rs::Tr.go"])}
    )

@pytest.mark.parametrize(("has_competing", "linked"), [(False, True), (True, False)])
def test_trait_impl_method_does_not_win_over_competing_trait_default(
    tmp_path: Path, has_competing: bool, linked: bool
) -> None:
    extra = "mod u { pub trait U { fn go(&self) {} } impl U for super::S {} }\n" if has_competing else ""
    source = (
        "struct S;\n"
        "mod t { pub trait T { fn go(&self) {} } impl T for super::S { fn go(&self) {} } }\n"
        f"{extra}"
        "fn run() {\n    S.go();\n}\n"
    )
    g = _build(tmp_path, {"src/lib.rs": source})
    expected = {("src/lib.rs::run", "src/lib.rs::t.S.<T>.go", "推断", 5 if has_competing else 4)} if linked else set()
    assert _edges(g, "call") == expected
    assert set(g.unknown("src/lib.rs::run")) == (set() if linked else {"S.go"})

def test_restricted_inherent_impl_yields_to_trait_and_derivable_methods(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
trait Special {}
trait Fallback { fn go(&self); }
struct Wrap<T: ?Sized>(T);
impl<T: Special> Wrap<T> { fn go(&self) {} fn only_special(&self) {} }
impl<T: ?Sized> Wrap<T> { fn unsized_ok(&self) {} }
impl<T> Fallback for Wrap<T> { fn go(&self) {} }
struct Defaulted<T = u8>(T);
impl Defaulted { fn go(&self) {} }
impl<T> Fallback for Defaulted<T> { fn go(&self) {} }
#[derive(Clone)]
struct Cloned<T>(T);
impl Cloned<u8> { fn clone(&self) -> Self { Cloned(self.0) } }
struct Lt<'a, 'b>(&'a u8, &'b u8);
impl<'a> Lt<'a, 'a> { fn go(&self) {} }
impl<'a, 'b> Fallback for Lt<'a, 'b> { fn go(&self) {} }
fn run(w: Wrap<u32>, d: Defaulted<u16>, c: Cloned<u16>, l: Lt<'_, '_>) {
    Wrap::<u32>::go(&w);
    w.go();
    w.only_special();
    w.unsized_ok();
    Defaulted::<u16>::go(&d);
    d.go();
    let _ = Cloned::<u16>::clone(&c);
    let _ = c.clone();
    l.go();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::Wrap.only_special", "推断", 19),
        ("src/lib.rs::run", "src/lib.rs::Wrap.unsized_ok", "推断", 20),
    }
    unk = g.unknown("src/lib.rs::run")
    assert unk["Wrap::go"] == ("候选", ["src/lib.rs::Wrap.<Fallback>.go", "src/lib.rs::Wrap.go"])
    assert unk["w.go"] == ("候选", ["src/lib.rs::Wrap.<Fallback>.go", "src/lib.rs::Wrap.go"])
    assert unk["Defaulted::go"] == ("候选", ["src/lib.rs::Defaulted.<Fallback>.go", "src/lib.rs::Defaulted.go"])
    assert unk["d.go"] == ("候选", ["src/lib.rs::Defaulted.<Fallback>.go", "src/lib.rs::Defaulted.go"])
    assert unk["Cloned::clone"] == ("候选", ["src/lib.rs::Cloned.clone"])
    assert unk["c.clone"] == ("候选", ["src/lib.rs::Cloned.clone"])
    assert unk["l.go"] == ("候选", ["src/lib.rs::Lt.<Fallback>.go", "src/lib.rs::Lt.go"])

def test_ref_impl_yields_to_blanket_and_competing_trait_default(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct A;
trait Blanket { fn m(&self); fn path_m(); }
impl<T> Blanket for T { fn m(&self) {} fn path_m() {} }
trait Tr { fn m(&self); fn path_m(); fn solo(); fn run(self); }
impl Tr for &A {
    fn m(&self) {}
    fn path_m() {}
    fn solo() {}
    fn run(self) {
        self.m();
        Self::path_m();
        Self::solo();
    }
}
""",
        },
    )
    assert g.out("src/lib.rs::&A.<Tr>.run") == {("src/lib.rs::&A.<Tr>.solo", "推断")}
    unk = g.unknown("src/lib.rs::&A.<Tr>.run")
    assert unk["self.m"] == ("候选", ["src/lib.rs::&A.<Tr>.m", "src/lib.rs::T.<Blanket>.m"])
    assert unk["Self::path_m"] == ("候选", ["src/lib.rs::&A.<Tr>.path_m", "src/lib.rs::T.<Blanket>.path_m"])

def test_restricted_assoc_const_yields_to_trait_default_const(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct A;
impl A { fn go(&self) {} }
struct B;
impl B { fn go(&self) {} }
struct Foo<T>(T);
impl Foo<u8> { const C: A = A; }
impl<T> Foo<T> { const D: A = A; }
trait Tr { const C: B = B; const D: B = B; }
impl<T> Tr for Foo<T> {}
fn run() {
    Foo::<u16>::C.go();
    Foo::<u16>::D.go();
}
""",
        },
    )
    assert _edges(g, "call") == {("src/lib.rs::run", "src/lib.rs::A.go", "推断", 12)}
    assert set(g.unknown("src/lib.rs::run")) == {"Foo::<u16>::C.go"}

def test_type_alias_impl_follows_base_type_and_marks_specialised_impls_restricted(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
use std::ops::Deref;
struct Inner;
impl Inner { fn inner_fn(&self) {} }
struct Boxed<T>(T);
type K = Boxed<u8>;
type M = Boxed<u16>;
impl K { fn shared(&self) {} fn only_k(&self) {} }
impl M { fn shared(&self) {} }
trait Tr { fn only_k_vs_tr(&self); }
impl K { fn only_k_vs_tr(&self) {} }
impl<T> Tr for Boxed<T> { fn only_k_vs_tr(&self) {} }
struct Wrap(Inner);
type W = Wrap;
impl Deref for W { type Target = Inner; fn deref(&self) -> &Inner { &self.0 } }
struct Plain;
type PlainAlias = Plain;
impl PlainAlias { fn hit(&self) {} }
impl Tr for Plain { fn hit(&self) {} }
fn run(k: K, w: Wrap, p: PlainAlias) {
    k.shared();
    k.only_k();
    k.only_k_vs_tr();
    w.inner_fn();
    p.hit();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::K.only_k", "推断", 21),
        ("src/lib.rs::run", "src/lib.rs::PlainAlias.hit", "推断", 24),
    }
    unk = g.unknown("src/lib.rs::run")
    assert unk["k.shared"] == ("候选", ["src/lib.rs::K.shared", "src/lib.rs::M.shared"])
    assert unk["k.only_k_vs_tr"] == ("候选", ["src/lib.rs::Boxed.<Tr>.only_k_vs_tr", "src/lib.rs::K.only_k_vs_tr"])
    assert unk["w.inner_fn"] == ("候选", ["src/lib.rs::Inner.inner_fn"])

def test_type_alias_const_generic_parameters_align_type_arguments(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct A; impl A { fn go(&self) {} }
struct B; impl B { fn go(&self) {} }
type Pick<const N: usize, X, Y> = Result<Y, X>;
type Res<const N: usize, T> = Result<T, ()>;
fn make_pick() -> Pick<0, A, B> { Ok(B) }
fn make_res() -> Res<1, A> { Ok(A) }
fn run() {
    make_pick().unwrap().go();
    make_res().unwrap().go();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::make_pick", "确定", 8),
        ("src/lib.rs::run", "src/lib.rs::B.go", "推断", 8),
        ("src/lib.rs::run", "src/lib.rs::make_res", "确定", 9),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 9),
    }

def test_non_plain_dot_trait_blocks_std_wrapper_table_and_smart_pointer_peeling(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct A; impl A { fn go(&self) {} fn safe(&self) {} }
struct B; impl B { fn go(&self) {} }
struct Plain;
trait VecExt { fn iter(&self) -> Vec<B>; }
impl<T> VecExt for Vec<T> { fn iter(&self) -> Vec<B> { vec![B] } }
trait OptRefExt { fn unwrap(self) -> B; }
impl OptRefExt for &Option<A> { fn unwrap(self) -> B { B } }
trait BoxClone { fn clone(&self) -> B; }
impl BoxClone for Box<A> { fn clone(&self) -> B { B } }
trait Mark {}
impl<T> Mark for Box<T> {}
trait BlanketExt { fn go(&self); }
impl<T: Mark> BlanketExt for T { fn go(&self) {} }
trait PlainOnly { fn expect(&self) -> B; }
impl PlainOnly for Plain { fn expect(&self) -> B { B } }
fn run(v: Vec<A>, o: &Option<A>, ok_opt: Option<A>, b: Box<A>) {
    for x in v.iter() { x.go(); }
    o.unwrap().go();
    b.clone().go();
    b.go();
    ok_opt.expect("ok").safe();
    b.safe();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::A.safe", "推断", 21),
        ("src/lib.rs::run", "src/lib.rs::A.safe", "推断", 22),
    }
    unk = g.unknown("src/lib.rs::run")
    for key in ("x.go", "o.unwrap().go", "b.clone().go", "b.go"):
        assert key in unk

def test_external_trait_with_type_args_does_not_decide_dot_call(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct Other;
struct A;
impl Into<Other> for A { fn into(self) -> Other { Other } }
impl AsRef<str> for A { fn as_ref(&self) -> &str { "" } }
trait LocalInto<X> { fn local_into(self) -> X; }
impl LocalInto<Other> for A { fn local_into(self) -> Other { Other } }
fn run(a: A, b: A, c: A) {
    let _: A = a.into();
    let _ = b.as_ref();
    let _ = c.local_into();
}
""",
        },
    )
    assert _edges(g, "call") == {("src/lib.rs::run", "src/lib.rs::A.<LocalInto<Other>>.local_into", "推断", 10)}
    unk = g.unknown("src/lib.rs::run")
    assert unk["a.into"] == ("候选", ["src/lib.rs::A.<Into<Other>>.into"])
    assert unk["b.as_ref"] == ("候选", ["src/lib.rs::A.<AsRef<str>>.as_ref"])

def test_missing_method_on_known_repo_type_is_recorded_unless_derivable_or_std_trait(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
#[derive(Clone, Default)]
struct A;
struct B;
impl B { fn custom(&self) {} fn collect(&self) {} fn clone(&self) {} }
struct MyIter;
impl Iterator for MyIter { type Item = u8; fn next(&mut self) -> Option<u8> { None } }
fn run(a: A, it: MyIter) {
    a.custom();
    let _ = a.clone();
    let _ = it.collect();
    let _: A = Default::default();
    a.nowhere();
}
""",
        },
    )
    assert _edges(g, "call") == set()
    assert g.unknown("src/lib.rs::run") == {"a.custom": ("候选", ["src/lib.rs::B.custom"])}
