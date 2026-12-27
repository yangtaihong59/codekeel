"""Rust resolver tests: receiver chains, std wrappers, smart pointers, patterns, and loops."""

from __future__ import annotations

from pathlib import Path

import pytest
from rust_resolve_helpers import _build, _edges, _with_dep

from codekeel.extract.rust import HAS_TREE_SITTER_RUST

pytestmark = pytest.mark.skipif(not HAS_TREE_SITTER_RUST, reason="tree-sitter-rust not installed")

_TWO = "struct A;\nimpl A { fn go(&self) {} }\nstruct B;\nimpl B { fn go(&self) {} }\n"


@pytest.mark.parametrize(
    ("run", "linked"),
    [
        (
            (
                "struct H {\n    #[cfg(unix)]\n    x: A,\n    #[cfg(windows)]\n    x: B,\n}\n"
                "fn run(h: H) { h.x.go(); }"
            ),
            False,
        ),
        ("struct H {\n    #[cfg(unix)]\n    x: A,\n    y: B,\n}\nfn run(h: H) { h.x.go(); }", True),
        ("fn run() {\n    #[cfg(unix)]\n    let x: A = A;\n    x.go();\n}", False),
        ("fn run() {\n    #[allow(unused)]\n    let x: A = A;\n    x.go();\n}", True),
        ("fn run(#[cfg(unix)] x: A, #[cfg(windows)] x: B) { x.go(); }", False),
        ("fn run(#[cfg(unix)] x: A, y: B) { x.go(); }", True),
    ],
)
def test_cfg_twins_have_no_known_receiver_type(tmp_path: Path, run: str, linked: bool) -> None:
    g = _build(tmp_path, {"src/lib.rs": f"{_TWO}{run}\n"})
    assert g.out("src/lib.rs::run") == ({("src/lib.rs::A.go", "推断")} if linked else set())
    assert bool(g.unknown("src/lib.rs::run")) is not linked

@pytest.mark.parametrize(("inside", "linked"), [("T", False), ("U", True)])
def test_block_glob_may_supply_the_receiver_type_name(tmp_path: Path, inside: str, linked: bool) -> None:
    source = (
        "struct T;\nimpl T { fn go(&self) {} }\n"
        f"mod m {{ pub struct {inside}; impl {inside} {{ pub fn go(&self) {{}} }} }}\n"
        "fn run() {\n    use m::*;\n    let x: T = make();\n    x.go();\n}\n"
    )
    g = _build(tmp_path, {"src/lib.rs": source})
    assert g.out("src/lib.rs::run") == ({("src/lib.rs::T.go", "推断")} if linked else set())
    assert set(g.unknown("src/lib.rs::run")) == (set() if linked else {"x.go"})

def test_receiver_roots_constructors_consts_casts_and_transparency(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
mod m;
pub struct A { pub b: B }
impl A {
    pub const DEF: A = A { b: B };
    pub fn new() -> Self { A { b: B } }
    pub fn go(&self) {}
}
pub struct B;
impl B { pub fn ping(&self) {} }
pub struct Tup(B);
impl Tup { pub fn hit(&self) {} }
pub struct Unit;
impl Unit { pub fn hit(&self) {} }
pub enum En { U, T(B), S { b: B } }
impl En { pub fn hit(&self) {} }
pub const C_A: A = A { b: B };
pub static S_A: A = A { b: B };
pub struct Wrap(B);
impl std::ops::Deref for Wrap { type Target = B; fn deref(&self) -> &B { &self.0 } }
impl Wrap { pub fn hit(&self) {} }

fn run(a: &A, w: Wrap, raw: *const A) {
    let v1 = m::make();
    v1.go();
    A::new().b.ping();
    C_A.go();
    S_A.go();
    A::DEF.go();
    (A { b: B }).go();
    Tup(B).hit();
    Unit.hit();
    En::U.hit();
    En::T(B).hit();
    (En::S { b: B }).hit();
    (a as &A).go();
    (&*(&a)).go();
    (*w).hit();
    (raw as *const A).go();
    struct Local;
    (Local).go();
}
""",
            "src/m.rs": "use crate::A;\npub fn make() -> A { A::new() }\n",
        },
    )
    assert _edges(g, "call") == {
        ("src/m.rs::make", "src/lib.rs::A.new", "确定", 2),
        ("src/lib.rs::run", "src/m.rs::make", "确定", 23),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 24),
        ("src/lib.rs::run", "src/lib.rs::A.new", "确定", 25),
        ("src/lib.rs::run", "src/lib.rs::B.ping", "推断", 25),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 26),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 27),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 28),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 29),
        ("src/lib.rs::run", "src/lib.rs::Tup.hit", "推断", 30),
        ("src/lib.rs::run", "src/lib.rs::Unit.hit", "推断", 31),
        ("src/lib.rs::run", "src/lib.rs::En.hit", "推断", 32),
        ("src/lib.rs::run", "src/lib.rs::En.hit", "推断", 33),
        ("src/lib.rs::run", "src/lib.rs::En.hit", "推断", 34),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 35),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 36),
    }
    # 擦边：`*w` 不是引用解引用（自定义 Deref）；`raw as *const A` 是裸指针；`Local` 是局部结构体
    assert set(g.unknown("src/lib.rs::run")) == {"(*w).hit", "(Local).go"}

def test_async_await_and_trait_impl_return_signatures(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
pub struct A;
impl A { pub fn go(&self) {} }
pub trait Maker { type Out; fn make(&self) -> Self::Out; fn def_make(&self) -> Self::Out { todo!() } }
pub struct Factory;
impl Maker for Factory {
    type Out = A;
    fn make(&self) -> A { A }
}
async fn fetch() -> A { A }
async fn run(f: Factory) {
    f.make().go();
    f.def_make().go();
    fetch().await.go();
    let fut = fetch();
    fut.go();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::Factory.<Maker>.make", "推断", 11),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 11),
        ("src/lib.rs::run", "src/lib.rs::fetch", "确定", 13),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 13),
        ("src/lib.rs::run", "src/lib.rs::fetch", "确定", 14),
    }
    # 擦边：trait 默认方法 `def_make` 未重写；`fut` 未 `.await`
    assert "f.def_make" in g.unknown("src/lib.rs::run")
    assert "f.def_make().go" in g.unknown("src/lib.rs::run")
    assert "fut.go" not in g.unknown("src/lib.rs::run")  # Future 是仓外类型，不报仓内方法

@pytest.mark.parametrize(
    ("expr", "hit"),
    [
        ("opt?", True),
        ("res?", True),
        ("opt.unwrap()", True),
        ("opt.expect(\"m\")", True),
        ("opt.unwrap_or(A)", True),
        ("opt.unwrap_or_else(|| A)", True),
        ("opt.unwrap_or_default()", True),
        ("res.unwrap()", True),
        ("res.expect(\"m\")", True),
        ("res.unwrap_or(A)", True),
        ("res.unwrap_or_else(|_| A)", True),
        ("res.unwrap_or_default()", True),
        ("res.ok()?", True),
        ("opt.as_ref().unwrap()", True),
        ("opt.as_mut().unwrap()", True),
        ("res.as_ref().unwrap()", True),
        ("res.as_mut().unwrap()", True),
        ("opt.take().unwrap()", True),
        ("opt_ref.cloned().unwrap()", True),
        ("opt_ref.copied().unwrap()", True),
        ("res_ref.cloned().unwrap()", True),
        ("res_ref.copied().unwrap()", True),
        ("res.map_err(|e| e)?", True),
        ("opt.ok_or(1)?", True),
        ("opt.ok_or_else(|| 1)?", True),
        ("opt.context(\"m\")?", True),
        ("opt.with_context(|| \"m\")?", True),
        ("res.context(\"m\")?", True),
        ("res.with_context(|| \"m\")?", True),
        ("deep?.unwrap()", True),
        ("Some(A).unwrap()", True),
        ("Ok(A).unwrap()", True),
        # 擦边：不在表内的方法 / 不匹配的方法 / 闭包方法 / 未解包
        ("res.err().unwrap()", False),
        ("res.unwrap_err()", False),
        ("opt.map(|x| x).unwrap()", False),
        ("opt.and_then(|x| Some(x)).unwrap()", False),
        ("res.take().unwrap()", False),
        ("opt.or_else(|| None).unwrap()", False),
        ("(&opt)?", False),
        ("opt", False),
    ],
)
def test_option_and_result_wrapper_table(tmp_path: Path, expr: str, hit: bool) -> None:
    source = f"""\
use std::sync::Arc;
pub struct A;
impl A {{ pub fn go(&self) {{}} }}
fn run(
    mut opt: Option<A>,
    mut res: Result<A, ()>,
    opt_ref: Option<&A>,
    res_ref: Result<&A, ()>,
    deep: Result<Option<Arc<A>>, ()>,
) -> Option<()> {{
    let x = {expr};
    x.go();
    None
}}
"""
    g = _build(tmp_path, {"src/lib.rs": source})
    want = {("src/lib.rs::run", "src/lib.rs::A.go", "推断", 12)} if hit else set()
    assert _edges(g, "call") == want

def test_smart_pointers_locks_refcell_and_clone_table(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
use std::cell::RefCell;
use std::rc::Rc;
use std::sync::{Arc, Mutex, RwLock};
use tokio::sync::{Mutex as AMutex, RwLock as ARwLock};

#[derive(Clone)]
pub struct Derived;
impl Derived { pub fn go(&self) {} }

pub struct Manual;
impl Clone for Manual { fn clone(&self) -> Self { Manual } }
impl Manual { pub fn go(&self) {} }

pub struct NoClone;
impl NoClone { pub fn go(&self) {} }

#[cfg_attr(feature = "x", derive(Clone))]
pub struct CfgClone;
impl CfgClone { pub fn go(&self) {} }

pub struct Weird;
impl Weird { pub fn clone(&self) -> Derived { Derived } pub fn go(&self) {} }

async fn run(
    a: Arc<Derived>,
    m: Arc<Mutex<Derived>>,
    rw: Arc<RwLock<Derived>>,
    am: Arc<AMutex<Derived>>,
    arw: Arc<ARwLock<Derived>>,
    rc: Rc<RefCell<Derived>>,
    d: Derived,
    man: Manual,
    nc: NoClone,
    cc: CfgClone,
    w: Weird,
) -> Result<(), ()> {
    Arc::new(Derived).go();
    Box::new(Derived).go();
    Rc::new(Derived).go();
    Arc::clone(&a).go();
    a.clone().go();
    m.lock().unwrap().go();
    m.lock().expect("m").go();
    m.lock()?.go();
    rw.read().unwrap().go();
    rw.write()?.go();
    am.lock().await.go();
    arw.read().await.go();
    arw.write().await.go();
    rc.borrow().go();
    rc.borrow_mut().go();
    d.clone().go();
    man.clone().go();
    w.clone().go();
    // 擦边：无 Clone / cfg_attr derive / 锁未解包 / sync 锁用 await / tokio 锁用 unwrap / 非 Arc 传给 Arc::clone
    nc.clone().go();
    cc.clone().go();
    m.lock().go();
    m.lock().await.go();
    am.lock().unwrap().go();
    Arc::clone(&d).go();
    Ok(())
}
""",
        },
    )
    calls = _edges(g, "call")
    assert calls == {
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 37),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 38),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 39),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 40),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 41),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 42),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 43),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 44),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 45),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 46),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 47),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 48),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 49),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 50),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 51),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 52),
        ("src/lib.rs::run", "src/lib.rs::Manual.<Clone>.clone", "推断", 53),
        ("src/lib.rs::run", "src/lib.rs::Manual.go", "推断", 53),
        ("src/lib.rs::run", "src/lib.rs::Weird.clone", "推断", 54),
        ("src/lib.rs::run", "src/lib.rs::Derived.go", "推断", 54),
    }

def test_result_aliases_repo_and_external(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "Cargo.toml": _with_dep('anyhow = "1"'),
            "src/lib.rs": """\
use std::io;
pub struct A;
impl A { pub fn go(&self) {} }
pub struct Err;
pub type Result<T> = std::result::Result<T, Err>;
pub type AppResult<T, E = Err> = std::result::Result<T, E>;
#[cfg(unix)]
pub type GatedResult<T> = std::result::Result<T, Err>;
pub struct NonResult<T>(T);

fn f1() -> Result<A> { Ok(A) }
fn f2() -> AppResult<A> { Ok(A) }
fn f3() -> anyhow::Result<A> { anyhow::Ok(A) }
fn f4() -> io::Result<A> { Ok(A) }
fn f5() -> GatedResult<A> { Ok(A) }
fn f6() -> NonResult<A> { NonResult(A) }

fn run() -> anyhow::Result<()> {
    f1()?.go();
    f2()?.go();
    f3()?.go();
    f4()?.go();
    f5()?.go();
    f6()?.go();
    anyhow::Ok(())
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::f1", "确定", 19),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 19),
        ("src/lib.rs::run", "src/lib.rs::f2", "确定", 20),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 20),
        ("src/lib.rs::run", "src/lib.rs::f3", "确定", 21),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 21),
        ("src/lib.rs::run", "src/lib.rs::f4", "确定", 22),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 22),
        ("src/lib.rs::run", "src/lib.rs::f5", "确定", 23),
        ("src/lib.rs::run", "src/lib.rs::f6", "确定", 24),
    }
    assert {"f5()?.go", "f6()?.go"} == set(g.unknown("src/lib.rs::run"))

def test_patterns_and_for_loops_hit_and_near_miss(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
pub struct A;
impl A { pub fn go(&self) {} pub fn ok(&self) -> bool { true } }
pub struct B;
impl B { pub fn go(&self) {} }
pub struct CustomVec<T>(T);

fn run(
    opt: Option<A>,
    res: Result<A, B>,
    v: Vec<A>,
    sl: &[A],
    arr: [A; 2],
    cv: CustomVec<A>,
) {
    if let Some(x) = opt { x.go(); } else { x.go(); }
    while let Ok(y) = res { y.go(); }
    let Some(z) = opt else { z.go(); return; };
    z.go();
    match res {
        Ok(ref a) if a.ok() => a.go(),
        Err(e) => e.go(),
    }
    match res {
        Ok(k) | Err(k) => k.go(),
    }
    for x in v { x.go(); }
    for x in &v { x.go(); }
    for x in sl { x.go(); }
    for x in arr { x.go(); }
    for x in &arr { x.go(); }
    for x in v.iter() { x.go(); }
    for x in v.iter_mut() { x.go(); }
    for x in v.into_iter() { x.go(); }
    for x in sl.iter() { x.go(); }
    for x in cv { x.go(); }
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 15),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 16),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 18),
        ("src/lib.rs::run", "src/lib.rs::A.ok", "推断", 20),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 20),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 26),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 27),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 28),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 29),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 30),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 31),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 32),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 33),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 34),
    }
    # 擦边：else 分支、Err 分支、or-pattern、自定义集合 `cv`
    assert {"x.go", "z.go", "e.go", "k.go"} == set(g.unknown("src/lib.rs::run"))

def test_required_traps_shadowing_unwrap_generic_cfg_and_broken_chain(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
pub struct A;
impl A { pub fn new() -> Self { A } pub fn go(&self) {} pub fn next(&self) -> B { B } }
pub struct B;
impl B { pub fn new() -> Self { B } pub fn go(&self) {} pub fn generic_out<T>(&self) -> T { todo!() } }

mod shadow_opt {
    use super::{A, B};
    pub enum Option<T> { Some(T), None }
    impl<T> Option<T> { pub fn unwrap(self) -> B { B } }
    use Option::Some;
    pub fn run(o: Option<A>) {
        o.unwrap().go();
        if let Some(x) = o { x.go(); }
        Some(A).unwrap().go();
    }
}

pub struct RepoUnwrap(A);
impl RepoUnwrap { pub fn unwrap(self) -> B { B } }

fn id<T>(x: T) -> T { x }
fn ret_impl() -> impl Tr { A }
fn ret_dyn() -> Box<dyn Tr> { Box::new(A) }
pub trait Tr { fn go(&self); }
impl Tr for A { fn go(&self) {} }

#[cfg(unix)]
fn twin() -> A { A }
#[cfg(windows)]
fn twin() -> B { B }

trait BoxExt { fn go(self); }
impl BoxExt for Box<A> { fn go(self) {} }
trait CtxExt { fn context(self, m: &str) -> Result<B, ()>; }
impl CtxExt for Result<A, ()> { fn context(self, _m: &str) -> Result<B, ()> { Ok(B) } }

macro_rules! rebind { ($v:ident) => { let $v = B; }; }

fn run(u: RepoUnwrap, b: Box<A>, r: Result<A, ()>) -> Result<(), ()> {
    u.unwrap().go();
    id(A).go();
    ret_impl().go();
    ret_dyn().go();
    twin().go();
    let x = A::new();
    {
        let x = B::new();
        x.go();
    }
    x.go();
    x.next().generic_out::<A>().go();
    b.go();
    r.context("x")?.go();
    assert!(x.go() == ());
    m!(A::new().go());
    rebind!(x);
    x.go();
    Ok(())
}
""",
        },
    )
    assert _edges(g, "call") == {
        # 仓内同名 Option/Some 不当标准库解包，走仓内 Option.unwrap -> B.go
        ("src/lib.rs::shadow_opt.run", "src/lib.rs::shadow_opt.Option.unwrap", "推断", 12),
        ("src/lib.rs::shadow_opt.run", "src/lib.rs::B.go", "推断", 12),
        ("src/lib.rs::shadow_opt.run", "src/lib.rs::shadow_opt.Option.unwrap", "推断", 14),
        ("src/lib.rs::shadow_opt.run", "src/lib.rs::B.go", "推断", 14),
        # 仓内同名 unwrap 方法 -> B.go
        ("src/lib.rs::run", "src/lib.rs::RepoUnwrap.unwrap", "推断", 40),
        ("src/lib.rs::run", "src/lib.rs::B.go", "推断", 40),
        ("src/lib.rs::run", "src/lib.rs::id", "确定", 41),
        ("src/lib.rs::run", "src/lib.rs::ret_impl", "确定", 42),
        ("src/lib.rs::run", "src/lib.rs::ret_dyn", "确定", 43),
        # 内层块遮蔽 + 外层恢复
        ("src/lib.rs::run", "src/lib.rs::A.new", "确定", 45),
        ("src/lib.rs::run", "src/lib.rs::B.new", "确定", 47),
        ("src/lib.rs::run", "src/lib.rs::B.go", "推断", 48),
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 50),
        # 链条中段断在泛型方法，前半段仍解析，后半段不猜
        ("src/lib.rs::run", "src/lib.rs::A.next", "推断", 51),
        ("src/lib.rs::run", "src/lib.rs::B.generic_out", "推断", 51),
        # 宏实参里的具名变量接收者按无类型 let 链解析，直接写表达式链的仍不解析
        ("src/lib.rs::run", "src/lib.rs::A.go", "推断", 54),
        ("src/lib.rs::run", "src/lib.rs::A.new", "推断", 55),
        ("src/lib.rs::run", "src/lib.rs::rebind!", "确定", 56),
    }
    assert set(g.unknown("src/lib.rs::shadow_opt.run")) == {"x.go"}
    # `b.go`, `r.context("x")?.go`, `rebind!(x)` 之后的 `x.go`、泛型/impl/dyn 返回、`twin()` 都记无法判定
    unknown = g.unknown("src/lib.rs::run")
    expected_keys = (
        "id(A).go", "ret_impl().go", "ret_dyn().go", "twin", "twin().go",
        "b.go", 'r.context("x")?.go', "go", "x.go",
    )
    for key in expected_keys:
        assert key in unknown, (key, unknown)

def test_chain_length_bound_and_cycle_guard(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
pub struct Node { next: Box<Node> }
impl Node {
    pub fn new() -> Self { todo!() }
    pub fn step(&self) -> &Self { self }
    pub fn go(&self) {}
}
type Cyc<T> = Cyc<T>;
fn run(c: Cyc<Node>) {
    let n = Node::new();
    n.step().step().step().go();
    n.step().step().step().step().step().step().step().step().step().step().step().step().step().go();
    n.next.next.go();
    c.go();
}
""",
        },
    )
    calls = _edges(g, "call")
    assert ("src/lib.rs::run", "src/lib.rs::Node.go", "推断", 10) in calls
    assert ("src/lib.rs::run", "src/lib.rs::Node.go", "推断", 12) in calls
    # 超出链长上限（13 步）与循环泛型别名均不误连且不崩
    assert ("src/lib.rs::run", "src/lib.rs::Node.go", "推断", 11) not in calls
    assert ("src/lib.rs::run", "src/lib.rs::Node.go", "推断", 13) not in calls
    assert "c.go" in g.unknown("src/lib.rs::run")

def test_parenthesised_and_bounded_dyn_types_record_dynamic_dispatch(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
use std::sync::Arc;
trait Sys { fn ping(&self); }
struct A;
impl A { fn hit(&self) {} }
struct Holder {
    sys: Arc<dyn Sys + 'static + Send + Sync>,
    boxed: Box<(dyn Sys + Send)>,
    paren: (A),
    tup: (A,),
}
fn run(h: Holder, r: &(dyn Sys + 'static)) {
    h.sys.ping();
    h.boxed.ping();
    r.ping();
    h.paren.hit();
    h.tup.hit();
}
""",
        },
    )
    assert _edges(g, "call") == {("src/lib.rs::run", "src/lib.rs::A.hit", "推断", 15)}
    unk = g.unknown("src/lib.rs::run")
    assert unk["h.sys.ping"] == ("动态", ["src/lib.rs::Sys.ping"])
    assert unk["h.boxed.ping"] == ("动态", ["src/lib.rs::Sys.ping"])
    assert unk["r.ping"] == ("动态", ["src/lib.rs::Sys.ping"])
    assert "h.tup.hit" not in unk

def test_cfg_gated_tuple_struct_field_leaves_positions_unknown(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct A; impl A { fn go(&self) {} }
struct B; impl B { fn go(&self) {} }
struct Gated(#[cfg(any())] A, B);
struct Plain(A, B);
fn run(g: Gated, p: Plain) {
    g.0.go();
    p.0.go();
}
""",
        },
    )
    assert _edges(g, "call") == {("src/lib.rs::run", "src/lib.rs::A.go", "推断", 7)}
    assert g.unknown("src/lib.rs::run") == {"g.0.go": ("候选", ["src/lib.rs::A.go", "src/lib.rs::B.go"])}
