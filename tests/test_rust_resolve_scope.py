"""Rust resolver tests: crates, module trees, imports, editions, cfg, macros, and caching."""

from __future__ import annotations

from pathlib import Path

import pytest
from rust_resolve_helpers import MANIFEST, Graph, _build, _edges, _with_dep

from codekeel.extract.rust import HAS_TREE_SITTER_RUST
from codekeel.index.builder import IndexBuilder

pytestmark = pytest.mark.skipif(not HAS_TREE_SITTER_RUST, reason="tree-sitter-rust not installed")


def test_use_and_paths_are_certain(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """
mod a;
mod b;
use a::helper as h;
use a::*;
fn local() {}
fn run() {
    local();
    h();
    other();
    crate::a::helper();
    self::local();
    a::deep::leaf();
}
""",
            "src/a/mod.rs": "pub mod deep;\npub fn helper() {}\npub fn other() { super::local(); }\n",
            "src/a/deep.rs": "pub fn leaf() { super::helper(); }\n",
            "src/b.rs": "use crate::a::helper;\nfn go() { helper() }\n",
        },
    )
    assert g.out("src/lib.rs::run") == {
        ("src/lib.rs::local", "确定"),
        ("src/a/mod.rs::helper", "确定"),
        ("src/a/mod.rs::other", "确定"),
        ("src/a/deep.rs::leaf", "确定"),
    }
    assert g.out("src/a/mod.rs::other") == {("src/lib.rs::local", "确定")}
    assert g.out("src/a/deep.rs::leaf") == {("src/a/mod.rs::helper", "确定")}
    assert g.out("src/b.rs", "import") == {("src/a/mod.rs::helper", "确定")}
    assert g.out("src/b.rs::go") == {("src/a/mod.rs::helper", "确定")}
    # `mod x;` 不是依赖
    assert not [e for e in g.edges if e["src"] == "src/lib.rs" and e["dst"] == "src/a/deep.rs"]
    assert not g.unresolved

def test_cfg_alternatives_and_two_sources_are_not_certain(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """
mod a;
mod b;
use a::*;
use b::*;
#[cfg(unix)] fn os() {}
#[cfg(windows)] fn os() {}
#[cfg(unix)] mod sys { pub fn init() {} }
#[cfg(windows)] mod sys { pub fn init() {} }
fn run() { os(); sys::init(); both(); }
""",
            "src/a.rs": "pub fn both() {}\n",
            "src/b.rs": "pub fn both() {}\n",
        },
    )
    assert g.out("src/lib.rs::run") == set()
    assert g.unknown("src/lib.rs::run") == {
        "os": ("候选", ["src/lib.rs::os", "src/lib.rs::os#2"]),
        "sys::init": ("候选", ["src/lib.rs::sys#2.init", "src/lib.rs::sys.init"]),
        "both": ("候选", ["src/a.rs::both", "src/b.rs::both"]),
    }

def test_reexport_chain_and_cycle(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """
mod inner;
mod facade;
mod loops;
pub use facade::Thing as Public;
use loops::a::Nothing;
fn run() { Public::make(); Nothing(); }
""",
            "src/inner.rs": "pub struct Thing;\nimpl Thing { pub fn make() -> Self { Thing } }\n",
            "src/facade.rs": "pub use crate::inner::Thing;\n",
            "src/loops.rs": "pub mod a { pub use super::b::*; }\npub mod b { pub use super::a::*; }\n",
        },
    )
    assert g.out("src/lib.rs", "reexport") == {("src/inner.rs::Thing", "确定")}
    assert g.out("src/facade.rs", "reexport") == {("src/inner.rs::Thing", "确定")}
    assert g.out("src/lib.rs::run") == {("src/inner.rs::Thing.make", "确定")}

def test_workspace_renamed_path_dependency_and_externals(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "Cargo.toml": """
[workspace]
members = ["app", "core-lib", "util"]
[workspace.dependencies]
engine = { path = "core-lib", package = "core-lib" }
""",
            "app/Cargo.toml": """
[package]
name = "app"
version = "0.1.0"
edition = "2021"
[dependencies]
engine.workspace = true
helpers = { path = "../util", package = "util" }
serde = "1"
""",
            "app/src/main.rs": """
use engine::start;
use serde::Serialize;
fn main() {
    start();
    helpers::assist();
    core_lib::start();
    serde::nothing();
    std::fs::read("x");
    String::from("x");
}
""",
            "core-lib/Cargo.toml": '[package]\nname = "core-lib"\nversion = "0.1.0"\n',
            "core-lib/src/lib.rs": "pub fn start() {}\n",
            "util/Cargo.toml": '[package]\nname = "util"\nversion = "0.1.0"\n',
            "util/src/lib.rs": "pub fn assist() {}\n",
        },
    )
    assert g.out("app/src/main.rs::main") == {
        ("core-lib/src/lib.rs::start", "确定"),
        ("util/src/lib.rs::assist", "确定"),
    }
    assert g.out("app/src/main.rs", "import") == {("core-lib/src/lib.rs::start", "确定")}
    # 改名依赖的原名、外部 crate、标准库：没有边，也不塞进无法判定
    assert not g.unresolved

def test_inline_modules_path_attribute_and_orphan_file(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """
#[path = "impl/real.rs"]
mod renamed;
pub fn top() {}
mod outer {
    pub mod inner { pub fn f() { super::super::top(); crate::renamed::real(); } }
}
#[cfg(test)]
mod tests {
    use super::*;
    fn t() { top(); outer::inner::f(); }
}
""",
            "src/impl/real.rs": "pub fn real() {}\n",
            "src/orphan.rs": """
use crate::top;
fn helper() {}
fn lost() { helper(); crate::top(); super::top(); top(); }
""",
        },
    )
    assert g.out("src/lib.rs::outer.inner.f") == {
        ("src/lib.rs::top", "确定"),
        ("src/impl/real.rs::real", "确定"),
    }
    assert g.out("src/lib.rs::tests.t") == {
        ("src/lib.rs::top", "确定"),
        ("src/lib.rs::outer.inner.f", "确定"),
    }
    # 孤立文件：节点照常，本文件内的名字可认，任何路径都不猜
    assert "src/orphan.rs::lost" in g.nodes
    assert g.out("src/orphan.rs::lost") == {("src/orphan.rs::helper", "确定")}
    assert g.out("src/orphan.rs", "import") == set()
    assert {name for name, _ in g.unknown("src/orphan.rs::lost").items()} == {"crate::top", "super::top", "top"}

def test_calls_inside_macros_are_only_inferred(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """
fn expected() -> u8 { 1 }
pub struct S;
impl S { fn get2(&self) -> u8 { 1 } }
macro_rules! check { ($e:expr) => { assert!($e > hidden()) }; }
fn hidden() -> u8 { 0 }
fn run(s: S, v: Vec<S>) {
    assert_eq!(expected(), s.get2());
    check!(v.first().get2());
}
"""
        },
    )
    assert g.out("src/lib.rs::run") == {
        ("src/lib.rs::expected", "推断"),
        ("src/lib.rs::S.get2", "推断"),
        ("src/lib.rs::check!", "确定"),
    }
    # 宏实参里接收者不明的调用记无法判定；宏定义体里的调用是宏生成代码，不连
    assert set(g.unknown("src/lib.rs::run")) == {"get2"}
    assert not [e for e in g.edges if e["dst"] == "src/lib.rs::hidden"]

def test_exported_macro_and_crate_root_path(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": "mod m;\nmod user;\n",
            "src/m.rs": "#[macro_export]\nmacro_rules! shout { () => {} }\npub use crate::shout;\n",
            "src/user.rs": "use crate::shout;\nfn a() { shout!(); }\nfn b() { crate::shout!(); println!(); }\n",
        },
    )
    assert g.out("src/user.rs::a") == {("src/m.rs::shout!", "确定")}
    assert g.out("src/user.rs::b") == {("src/m.rs::shout!", "确定")}
    assert not g.unresolved

def test_incremental_cache_rebuild_and_syntax_error(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {"src/lib.rs": "mod a;\nfn run() { a::f(); }\n", "src/a.rs": "pub fn f() {}\n"},
    )
    assert g.out("src/lib.rs::run") == {("src/a.rs::f", "确定")}
    again = Graph(tmp_path)
    assert (again.result.files_parsed, again.result.files_cached) == (0, 2)
    assert again.edges == g.edges

    (tmp_path / "src/a.rs").write_text("pub fn g() {}\npub fn broken( {\n", encoding="utf-8")
    changed = Graph(tmp_path)
    assert (changed.result.files_parsed, changed.result.files_cached) == (1, 1)
    assert changed.result.parse_errors == 1
    assert changed.out("src/lib.rs::run") == set()
    assert changed.unknown("src/lib.rs::run") == {"a::f": ("动态", [])}

def test_missing_dependency_warns_and_records_parse_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import codekeel.extract.rust as extract
    from codekeel.index import builder

    monkeypatch.setattr(extract, "HAS_TREE_SITTER_RUST", False)
    monkeypatch.setattr(builder, "HAS_TREE_SITTER_RUST", False)
    (tmp_path / "lib.rs").write_text("fn f() {}\n", encoding="utf-8")
    with pytest.warns(RuntimeWarning, match="tree-sitter-rust"):
        result = IndexBuilder(tmp_path).build()
    assert result.parse_errors == 1

def test_same_name_module_and_reexport_resolves(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": "mod sync;\nfn run() {\n    sync::commit();\n    sync::nothing();\n}\n",
            "src/sync.rs": "pub mod commit;\npub use commit::commit;\npub use nothing::nothing;\n",
            "src/sync/commit.rs": "pub fn commit() {}\n",
        },
    )
    assert _edges(g, "call") == {("src/lib.rs::run", "src/sync/commit.rs::commit", "确定", 3)}
    assert ("src/sync.rs", "src/sync/commit.rs::commit", "确定", 2) in _edges(g, "reexport")
    assert not g.unresolved

def test_cfg_gated_name_yields_to_dependencies_and_prelude(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "Cargo.toml": _with_dep(),
            "src/lib.rs": """\
mod mock {
    pub fn get() {}
}
#[cfg(test)] use mock as reqwest;
use gate::ungated;
#[cfg(unix)] mod gate { pub fn ungated() {} }
#[cfg(test)] fn drop() {}
#[cfg(test)] fn only_here() {}
fn run() {
    reqwest::get();
    drop();
    only_here();
    ungated();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::only_here", "确定", 12),
        ("src/lib.rs::run", "src/lib.rs::gate.ungated", "确定", 13),
    }
    assert {name: reason for name, (reason, _) in g.unknown("src/lib.rs::run").items()} == {
        "reqwest::get": "候选",
        "drop": "候选",
    }

def test_macro_argument_names_in_non_call_position_may_be_bindings(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct S;
impl S { fn go(&self) {} fn default() {} }
fn h() {}
fn g() {}
fn bound(s: S) {
    m!(let h = 1; h());
    m!(fn g() {} g());
    m!(use a::b::h; h());
    m!(s, s.go());
}
fn free(s: S) {
    m!(h(), g(), s.go(), S::default(), x::h);
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::free", "src/lib.rs::h", "推断", 12),
        ("src/lib.rs::free", "src/lib.rs::g", "推断", 12),
        ("src/lib.rs::free", "src/lib.rs::S.go", "推断", 12),
        ("src/lib.rs::free", "src/lib.rs::S.default", "推断", 12),
    }

def test_glob_match_may_be_shadowed_by_macro_generated_name(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": "mod a;\nmod b;\nmod c;\n",
            "src/a.rs": "pub fn init() {}\npub fn other() {}\n",
            "src/b.rs": "use crate::a::*;\ndefine!(init);\nfn run() {\n    init();\n    other();\n}\n",
            "src/c.rs": 'use crate::a::*;\ninclude!("gen.rs");\nfn run() {\n    other();\n}\n',
        },
    )
    assert _edges(g, "call") == {("src/b.rs::run", "src/a.rs::other", "确定", 5)}
    assert set(g.unknown("src/b.rs::run")) == {"init"}
    assert set(g.unknown("src/c.rs::run")) == {"other"}

@pytest.mark.parametrize(("edition", "dst"), [("2015", "src/lib.rs::a.f"), ("2021", "src/lib.rs::m.a.f")])
def test_use_paths_start_at_the_crate_root_in_edition_2015(tmp_path: Path, edition: str, dst: str) -> None:
    g = _build(
        tmp_path,
        {
            "Cargo.toml": MANIFEST.replace("2021", edition),
            "src/lib.rs": """\
mod a { pub fn f() {} }
mod m {
    pub mod a { pub fn f() {} }
    use a::f;
    fn run() { f() }
}
""",
        },
    )
    assert g.out("src/lib.rs::m.run") == {(dst, "确定")}

def test_extern_crate_alias_in_the_root_overrides_a_dependency(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "Cargo.toml": _with_dep('a = { path = "a" }\nb = { path = "b" }'),
            "a/Cargo.toml": MANIFEST.replace("demo", "a"),
            "a/src/lib.rs": "pub fn f() {}\n",
            "b/Cargo.toml": MANIFEST.replace("demo", "b"),
            "b/src/lib.rs": "pub fn f() {}\n",
            "src/lib.rs": "extern crate b as a;\nmod m {\n    fn run() {\n        a::f();\n    }\n}\n",
        },
    )
    assert g.out("src/lib.rs::m.run") == {("b/src/lib.rs::f", "确定")}

def test_later_macro_use_module_overrides_a_textual_macro(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
macro_rules! a { () => {} }
macro_rules! b { () => {} }
#[macro_use]
mod x { macro_rules! a { () => {} } }
fn run() {
    a!();
    b!();
}
""",
        },
    )
    assert _edges(g, "call") == {("src/lib.rs::run", "src/lib.rs::b!", "确定", 7)}
    assert set(g.unknown("src/lib.rs::run")) == {"a!"}

def test_calls_in_item_position_macros_and_cfg_if_arms(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct S;
fn init() {}
lazy_static! {
    static ref X: u8 = init();
}
impl S {
    cfg_if::cfg_if! {
        if #[cfg(unix)] {
            fn os(&self) { init(); }
        }
    }
    thread_local!(static Y: u8 = init());
}
cfg_if! {
    if #[cfg(unix)] {
        fn twin() {}
        fn solo() {}
    } else {
        fn twin() {}
    }
}
macro_rules! skipped { () => { init() } }
fn run() {
    solo();
    twin();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs", "src/lib.rs::init", "推断", 4),
        ("src/lib.rs::S.os", "src/lib.rs::init", "确定", 9),
        ("src/lib.rs", "src/lib.rs::init", "推断", 12),
        ("src/lib.rs::run", "src/lib.rs::solo", "确定", 24),
    }
    assert g.nodes["src/lib.rs::solo"]["line_start"] == 17
    assert set(g.unknown("src/lib.rs::run")) == {"twin"}

def test_contextual_keywords_are_names_inside_macros(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
struct S;
impl S { fn default() {} fn union() {} fn raw() {} }
fn run() {
    m!(S::default(), S::union(), S::raw(), async move {});
}
""",
        },
    )
    assert g.out("src/lib.rs::run") == {
        ("src/lib.rs::S.default", "推断"),
        ("src/lib.rs::S.union", "推断"),
        ("src/lib.rs::S.raw", "推断"),
    }

def test_malformed_manifest_values_and_bom_do_not_abort(tmp_path: Path) -> None:
    bad = "\ufeff" + MANIFEST + 'workspace = 1\nbuild = 1\nlib = 1\nbin = [1, {name = 2, path = 3}]\n'
    g = _build(
        tmp_path,
        {
            "Cargo.toml": bad + "dependencies = 1\ntarget = {x = 1}\n",
            "src/lib.rs": "\ufefffn a() {}\nfn b() { a() }\n",
        },
    )
    assert g.out("src/lib.rs::b") == {("src/lib.rs::a", "确定")}

def test_overlong_reexport_chain_is_unresolved_not_fatal(tmp_path: Path) -> None:
    chain = "".join(f"mod m{i} {{ pub use super::m{i + 1}::f; }}\n" for i in range(1, 600))
    source = chain + "mod m600 { pub fn f() {} }\nfn main() { m1::f(); m590::f(); }\n"
    g = _build(tmp_path, {"src/lib.rs": source})
    assert g.out("src/lib.rs::main") == {("src/lib.rs::m600.f", "确定")}
    assert set(g.unknown("src/lib.rs::main")) == {"m1::f"}

def test_manifest_only_change_makes_the_index_stale(tmp_path: Path) -> None:
    g = _build(tmp_path, {"src/lib.rs": "mod a;\nfn run() { crate::a::f(); }\n", "src/a.rs": "pub fn f() {}\n"})
    assert g.out("src/lib.rs::run") == {("src/a.rs::f", "确定")}
    builder = IndexBuilder(tmp_path)
    assert not builder.check_staleness().is_stale
    (tmp_path / "notes.toml").write_text("x = 1\n", encoding="utf-8")  # 别的 toml 不算
    assert not builder.check_staleness().is_stale

    (tmp_path / "Cargo.toml").write_text(MANIFEST + '[lib]\npath = "src/other.rs"\n', encoding="utf-8")
    assert builder.check_staleness().is_stale
    assert Graph(tmp_path).out("src/lib.rs::run") == set()

def test_manifest_does_not_matter_without_rust(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "Cargo.toml").write_text(MANIFEST, encoding="utf-8")
    builder = IndexBuilder(tmp_path)
    builder.build()
    (tmp_path / "Cargo.toml").write_text(MANIFEST + "# changed\n", encoding="utf-8")
    assert not builder.check_staleness().is_stale

@pytest.mark.parametrize(("edition", "dst"), [("2015", "src/lib.rs::dep.f"), ("2021", "dep/src/lib.rs::f")])
def test_leading_colons_start_at_the_crate_root_in_edition_2015(tmp_path: Path, edition: str, dst: str) -> None:
    manifest = MANIFEST.replace("2021", edition) + '[dependencies]\ndep = { path = "dep" }\n'
    g = _build(
        tmp_path,
        {
            "Cargo.toml": manifest,
            "src/lib.rs": "mod dep { pub fn f() {} }\nmod m {\n    fn run() {\n        ::dep::f();\n    }\n}\n",
            "dep/Cargo.toml": MANIFEST.replace("demo", "dep"),
            "dep/src/lib.rs": "pub fn f() {}\n",
        },
    )
    assert g.out("src/lib.rs::m.run") == {(dst, "确定")}

def test_leading_colons_fall_back_to_dependencies_in_edition_2015(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "Cargo.toml": MANIFEST.replace("2021", "2015") + '[dependencies]\ndep = { path = "dep" }\n',
            "src/lib.rs": "extern crate dep;\nfn run() {\n    ::dep::f();\n}\n",
            "dep/Cargo.toml": MANIFEST.replace("demo", "dep"),
            "dep/src/lib.rs": "pub fn f() {}\n",
        },
    )
    assert g.out("src/lib.rs::run") == {("dep/src/lib.rs::f", "确定")}

def test_external_use_beside_a_local_item_binds_another_namespace(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "Cargo.toml": _with_dep('serde_json = "1"'),
            "src/lib.rs": "use serde_json::json;\nfn json() {}\nfn run() {\n    json();\n}\n",
        },
    )
    assert g.out("src/lib.rs::run") == {("src/lib.rs::json", "确定")}
    assert not g.unresolved

def test_external_use_beside_a_gated_local_item_is_not_certain(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "Cargo.toml": _with_dep('serde_json = "1"'),
            "src/lib.rs": "use serde_json::json;\n#[cfg(unix)]\nfn json() {}\nfn run() {\n    json();\n}\n",
        },
    )
    assert g.out("src/lib.rs::run") == set()
    assert g.unknown("src/lib.rs::run") == {"json": ("候选", ["src/lib.rs::json"])}

def test_statement_macro_bare_ident_makes_later_bare_call_ambiguous(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
fn target() {}
fn safe() {}
fn in_call() {}
macro_rules! import_it { ($n:ident) => {}; }
macro_rules! pass_call { ($e:expr) => { $e }; }
fn run() {
    import_it!(target);
    target();
    println!("{:?}", safe);
    safe();
    pass_call!(in_call());
    in_call();
}
""",
        },
    )
    assert _edges(g, "call") == {
        ("src/lib.rs::run", "src/lib.rs::import_it!", "确定", 7),
        ("src/lib.rs::run", "src/lib.rs::safe", "确定", 10),
        ("src/lib.rs::run", "src/lib.rs::pass_call!", "确定", 11),
        ("src/lib.rs::run", "src/lib.rs::in_call", "推断", 11),
        ("src/lib.rs::run", "src/lib.rs::in_call", "确定", 12),
    }
    assert g.unknown("src/lib.rs::run") == {"target": ("候选", ["src/lib.rs::target"])}

def test_cfg_attr_path_mounts_both_default_and_alternate_module_files(tmp_path: Path) -> None:
    g = _build(
        tmp_path,
        {
            "src/lib.rs": """\
pub fn root_fn() {}
#[cfg_attr(not(feature = "web"), path = "alt.rs")]
mod remote;
#[cfg_attr(unix, path = "unix.rs")]
#[cfg_attr(windows, path = "win.rs")]
mod os;
fn run() {
    remote::shared();
    os::ping();
}
""",
            "src/remote.rs": "pub fn shared() { crate::root_fn(); }\n",
            "src/alt.rs": "pub fn shared() { crate::root_fn(); }\n",
            "src/unix.rs": "pub fn ping() { crate::root_fn(); }\n",
            "src/win.rs": "pub fn ping() { crate::root_fn(); }\n",
        },
    )
    assert _edges(g, "call") == {
        ("src/remote.rs::shared", "src/lib.rs::root_fn", "确定", 1),
        ("src/alt.rs::shared", "src/lib.rs::root_fn", "确定", 1),
        ("src/unix.rs::ping", "src/lib.rs::root_fn", "确定", 1),
        ("src/win.rs::ping", "src/lib.rs::root_fn", "确定", 1),
    }
    assert g.unknown("src/lib.rs::run") == {
        "remote::shared": ("候选", ["src/alt.rs::shared", "src/remote.rs::shared"]),
        "os::ping": ("候选", ["src/unix.rs::ping", "src/win.rs::ping"]),
    }

@pytest.mark.parametrize(
    ("edition", "expected_helper"),
    [("2015", "src/lib.rs::helper.go"), ("2021", "src/lib.rs::sub.helper.go")],
)
def test_edition_2015_block_use_starts_at_crate_root(tmp_path: Path, edition: str, expected_helper: str) -> None:
    g = _build(
        tmp_path,
        {
            "Cargo.toml": MANIFEST.replace("2021", edition),
            "src/lib.rs": """\
pub struct A;
impl A { pub fn go(&self) {} }
mod helper { pub fn go() {} }
mod sub {
    pub struct A;
    impl A { pub fn go(&self) {} }
    mod helper { pub fn go() {} }
    pub fn run(x: ::A) {
        use helper::go;
        use self::helper::go as local_go;
        go();
        local_go();
        use A;
        let y: A = x;
        y.go();
    }
}
""",
        },
    )
    expected_a = "src/lib.rs::A.go" if edition == "2015" else "src/lib.rs::sub.A.go"
    assert _edges(g, "call") == {
        ("src/lib.rs::sub.run", expected_helper, "确定", 11),
        ("src/lib.rs::sub.run", "src/lib.rs::sub.helper.go", "确定", 12),
        ("src/lib.rs::sub.run", expected_a, "推断", 15),
    }
