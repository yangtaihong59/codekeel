"""Position-based `rust-analyzer` SCIP import: hit and near-miss for every rule."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from codekeel.adapters.compiler_index import encode_scip_protobuf
from codekeel.check.runner import run_check
from codekeel.extract.rust import HAS_TREE_SITTER_RUST
from codekeel.index.builder import IndexBuilder

pytestmark = pytest.mark.skipif(not HAS_TREE_SITTER_RUST, reason="tree-sitter-rust not installed")

MANIFEST = '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n'
PKG = "rust-analyzer cargo demo 0.1.0"
EXT = "rust-analyzer cargo ext 1.0.0"


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


def _pos(text: str, needle: str, occurrence: int = 1) -> list[int]:
    """Return SCIP 3-element `[line0, col0, end_col0]` (UTF-8 byte offsets) for the Nth needle."""
    seen = 0
    for ln0, line in enumerate(text.splitlines()):
        start = 0
        while (idx := line.find(needle, start)) != -1:
            seen += 1
            if seen == occurrence:
                b0 = len(line[:idx].encode("utf-8"))
                return [ln0, b0, b0 + len(needle.encode("utf-8"))]
            start = idx + 1
    raise AssertionError(f"needle {needle!r} (#{occurrence}) not found")


def _scip(
    path: Path,
    docs: list[dict[str, Any]],
    *,
    project_root: str = "",
) -> Path:
    payload: dict[str, Any] = {
        "metadata": {"tool_info": {"name": "rust-analyzer"}, "project_root": project_root},
        "documents": docs,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _doc(
    rel: str,
    occs: list[tuple[list[int], str, int]],
    syms: list[tuple[str, int, str]] = (),
    *,
    encoding: int = 1,
) -> dict[str, Any]:
    return {
        "relative_path": rel,
        "position_encoding": encoding,
        "occurrences": [{"range": r, "symbol": s, "symbol_roles": roles} for r, s, roles in occs],
        "symbols": [{"symbol": s, "kind": k, "display_name": d} for s, k, d in syms],
    }


def _dump(db: Path) -> tuple[set[str], set[tuple], set[tuple], str]:
    conn = sqlite3.connect(db)
    nodes = {r[0] for r in conn.execute("SELECT id FROM nodes")}
    edges = set(conn.execute("SELECT src, dst, kind, confidence, path, line, via FROM edges"))
    unres = {
        (r[0], r[1], r[2], r[3], r[4], tuple(json.loads(r[5])))
        for r in conn.execute("SELECT src, called_name, path, line, reason, candidates FROM unresolved")
    }
    row = conn.execute("SELECT value FROM meta WHERE key = 'scip_rust_warning'").fetchone()
    conn.close()
    return nodes, edges, unres, (row[0] if row else "")


def test_mapping_variants_ignored_kinds_and_nodes_unchanged(tmp_path: Path) -> None:
    lib = (
        "pub struct A { pub f: u8 }\n"
        "pub enum E { Make(u8) }\n"
        "impl A { pub fn go(&self) {} }\n"
        "pub fn run(x: Unknown, e: E) {\n"
        "    x.go();\n"
        "    let _ = E::Make(1);\n"
        "    let _ = x.f;\n"
        "}\n"
    )
    repo = _write(tmp_path / "repo", {"Cargo.toml": MANIFEST, "src/lib.rs": lib})
    s_a, s_f = f"{PKG} lib/A#", f"{PKG} lib/A#f."
    s_e, s_v = f"{PKG} lib/E#", f"{PKG} lib/E#Make#"
    s_go, s_unmap = f"{PKG} lib/impl#[A]go().", f"{PKG} lib/macro_gen()."
    scip = _scip(
        tmp_path / "index.scip.json",
        [
            _doc(
                "src/lib.rs",
                [
                    (_pos(lib, "A", 1), s_a, 1),
                    (_pos(lib, "f", 1), s_f, 1),
                    (_pos(lib, "E", 1), s_e, 1),
                    (_pos(lib, "Make", 1), s_v, 1),
                    (_pos(lib, "go", 1), s_go, 1),
                    # macro-generated def at non-native position (unmapped repo symbol)
                    (_pos(lib, "Unknown", 1), s_unmap, 1),
                    (_pos(lib, "go", 2), s_go, 0),
                    (_pos(lib, "Make", 2), s_v, 0),
                    (_pos(lib, "f", 2), s_f, 0),
                    (_pos(lib, "x", 2), "local 0", 0),
                ],
                [
                    (s_a, 49, "A"),
                    (s_f, 15, "f"),
                    (s_e, 11, "E"),
                    (s_v, 12, "Make"),
                    (s_go, 26, "go"),
                    (s_unmap, 17, "Unknown"),
                ],
            )
        ],
    )
    plain_db, scip_db = tmp_path / "plain.db", tmp_path / "scip.db"
    IndexBuilder(repo, db_path=plain_db).build()
    IndexBuilder(repo, db_path=scip_db, scip_paths=[scip]).build()
    p_nodes, _, _, _ = _dump(plain_db)
    s_nodes, edges, unres, warn = _dump(scip_db)
    assert s_nodes == p_nodes
    assert warn == ""
    assert ("src/lib.rs::run", "src/lib.rs::A.go", "call", "确定", "src/lib.rs", 5, "scip") in edges
    assert ("src/lib.rs::run", "src/lib.rs::E", "use_type", "确定", "src/lib.rs", 6, "scip") in edges
    assert not any(e[2] == "call" and e[5] == 6 for e in edges)
    assert unres == set()


def test_colliding_defs_multi_symbol_pos_text_check_and_utf8(tmp_path: Path) -> None:
    lib = (
        "pub fn dup() {}\n"
        "pub fn target() {}\n"
        "pub fn r#match() {}\n"
        "pub use target as alias;\n"
        "pub fn run(x: Unknown) {\n"
        "    fn dup() {}\n"
        "    dup();\n"
        "    alias();\n"
        "    /* 中文🦀 */ r#match();\n"
        "    x.collide();\n"
        "}\n"
    )
    repo = _write(tmp_path / "repo", {"Cargo.toml": MANIFEST, "src/lib.rs": lib})
    s_dup = f"{PKG} lib/dup()."
    s_tgt = f"{PKG} lib/target()."
    s_raw = f"{PKG} lib/`r#match`()."
    s_c1, s_c2 = f"{PKG} lib/c1().", f"{PKG} lib/c2()."
    scip = _scip(
        tmp_path / "index.scip.json",
        [
            _doc(
                "src/lib.rs",
                [
                    (_pos(lib, "dup", 1), s_dup, 1),
                    (_pos(lib, "dup", 2), s_dup, 1),  # two defs for same symbol -> no answer
                    (_pos(lib, "target", 1), s_tgt, 1),
                    (_pos(lib, "r#match", 1), s_raw, 1),
                    (_pos(lib, "target", 2), s_tgt, 0),  # import leaf before `as`
                    (_pos(lib, "dup", 3), s_dup, 0),
                    (_pos(lib, "alias", 2), s_tgt, 0),  # text 'alias' != 'target' -> no answer
                    (_pos(lib, "r#match", 2), s_raw, 0),  # non-ASCII UTF-8 col + raw ident
                    (_pos(lib, "collide", 1), s_c1, 0),
                    (_pos(lib, "collide", 1), s_c2, 0),  # two different symbols at same pos
                ],
                [
                    (s_dup, 17, "dup"),
                    (s_tgt, 17, "target"),
                    (s_raw, 17, "r#match"),
                    (s_c1, 17, "collide"),
                    (s_c2, 17, "collide"),
                ],
            )
        ],
    )
    db = tmp_path / "i.db"
    IndexBuilder(repo, db_path=db, scip_paths=[scip]).build()
    _, edges, _, _ = _dump(db)
    # Nested dup() stays native (to local fn), alias() stays native (via=""), r#match() upgraded via scip
    assert ("src/lib.rs::run", "src/lib.rs::run.dup", "call", "确定", "src/lib.rs", 7, "") in edges
    assert ("src/lib.rs::run", "src/lib.rs::target", "call", "确定", "src/lib.rs", 8, "") in edges
    assert ("src/lib.rs", "src/lib.rs::target", "reexport", "确定", "src/lib.rs", 4, "scip") in edges
    assert ("src/lib.rs::run", "src/lib.rs::match", "call", "确定", "src/lib.rs", 9, "scip") in edges


def test_macro_namespace_isolation_and_bad_position_encoding(tmp_path: Path) -> None:
    lib = (
        "macro_rules! ping { () => {}; }\n"
        "pub fn ping() {}\n"
        "pub fn run() {\n"
        "    ping!();\n"
        "    ping();\n"
        "}\n"
    )
    repo = _write(tmp_path / "repo", {"Cargo.toml": MANIFEST, "src/lib.rs": lib})
    s_mac, s_fn = f"{PKG} lib/ping!", f"{PKG} lib/ping()."
    # Swap them deliberately at the call sites: namespace mismatch must give no answer (native wins)
    scip_swap = _scip(
        tmp_path / "swap.scip.json",
        [
            _doc(
                "src/lib.rs",
                [
                    (_pos(lib, "ping", 1), s_mac, 1),
                    (_pos(lib, "ping", 2), s_fn, 1),
                    (_pos(lib, "ping", 3), s_fn, 0),  # non-macro at macro call -> ignored
                    (_pos(lib, "ping", 4), s_mac, 0),  # macro at fn call -> ignored
                ],
                [(s_mac, 25, "ping"), (s_fn, 17, "ping")],
            )
        ],
    )
    db1 = tmp_path / "swap.db"
    IndexBuilder(repo, db_path=db1, scip_paths=[scip_swap]).build()
    _, edges1, _, _ = _dump(db1)
    assert ("src/lib.rs::run", "src/lib.rs::ping!", "call", "确定", "src/lib.rs", 4, "") in edges1
    assert ("src/lib.rs::run", "src/lib.rs::ping", "call", "确定", "src/lib.rs", 5, "") in edges1

    # UTF-16 position encoding (2) must be refused with warning
    utf16_doc = _doc(
        "src/lib.rs",
        [(_pos(lib, "ping", 2), s_fn, 1), (_pos(lib, "ping", 4), s_fn, 0)],
        [(s_fn, 17, "ping")],
        encoding=2,
    )
    scip_utf16 = _scip(tmp_path / "utf16.scip.json", [utf16_doc])
    db2 = tmp_path / "utf16.db"
    IndexBuilder(repo, db_path=db2, scip_paths=[scip_utf16]).build()
    _, edges2, _, warn2 = _dump(db2)
    assert "UTF-8" in warn2
    assert all(e[6] != "scip" for e in edges2)


def test_combining_rules_trait_conflict_external_and_cfg_test(tmp_path: Path) -> None:
    lib = (
        "mod extra;\n"
        "mod alt { pub fn pick() {} pub struct T; }\n"
        "pub trait Tr { fn step(&self); }\n"
        "pub struct S;\n"
        "impl Tr for S { fn step(&self) {} }\n"
        "pub fn pick() {}\n"
        "#[cfg(test)]\n"
        "pub fn only_test() {}\n"
        "pub fn prod<T: Tr>(s: S, d: &dyn Tr, u: Unknown, t: T) {\n"
        "    s.step();\n"
        "    d.step();\n"
        "    pick();\n"
        "    u.step();\n"
        "    t.ext_dyn();\n"
        "    u.only_test();\n"
        "    prod(s, d, u, t);\n"
        "}\n"
        "#[cfg(test)]\n"
        "fn test_caller(u: Unknown) {\n"
        "    u.only_test();\n"
        "}\n"
    )
    extra = "pub struct Dummy;\nimpl Dummy { pub fn ext_dyn(&self) {} }\n"
    repo = _write(tmp_path / "repo", {"Cargo.toml": MANIFEST, "src/lib.rs": lib, "src/extra.rs": extra})
    s_tr = f"{PKG} lib/Tr#step()."
    s_alt = f"{PKG} lib/alt/pick()."
    s_test = f"{PKG} lib/only_test()."
    s_prod = f"{PKG} lib/prod()."
    s_ext_m = f"{EXT} lib/Ext#step()."
    s_ext_d = f"{EXT} lib/Ext#ext_dyn()."
    scip = _scip(
        tmp_path / "index.scip.json",
        [
            _doc(
                "src/lib.rs",
                [
                    (_pos(lib, "step", 1), s_tr, 1),
                    (_pos(lib, "pick", 1), s_alt, 1),
                    (_pos(lib, "only_test", 1), s_test, 1),
                    (_pos(lib, "prod", 1), s_prod, 1),
                    # L10: s.step() native already has impl S.<Tr>.step -> trait answer keeps native
                    (_pos(lib, "step", 3), s_tr, 0),
                    # L11: d.step() native is 动态 -> trait answer emits 推断(scip) + 动态
                    (_pos(lib, "step", 4), s_tr, 0),
                    # L12: pick() native is 确定(lib::pick), SCIP says alt::pick -> conflict -> 候选 with both
                    (_pos(lib, "pick", 3), s_alt, 0),
                    # L13: u.step() native is 候选, SCIP says external -> unresolved dropped
                    (_pos(lib, "step", 5), s_ext_m, 0),
                    # L14: t.ext_dyn() native is 动态, SCIP says external -> 动态 kept
                    (_pos(lib, "ext_dyn", 1), s_ext_d, 0),
                    # L15: prod calling test-only symbol -> ignored (keeps native)
                    (_pos(lib, "only_test", 2), s_test, 0),
                    # L16: self recursion -> not stored
                    (_pos(lib, "prod", 2), s_prod, 0),
                    # L20: test caller calling test-only symbol -> accepted
                    (_pos(lib, "only_test", 3), s_test, 0),
                ],
                [
                    (s_tr, 70, "step"),
                    (s_alt, 17, "pick"),
                    (s_test, 17, "only_test"),
                    (s_prod, 17, "prod"),
                    (s_ext_m, 26, "step"),
                    (s_ext_d, 26, "ext_dyn"),
                ],
            ),
            _doc("src/extra.rs", []),
        ],
    )
    db = tmp_path / "i.db"
    IndexBuilder(repo, db_path=db, scip_paths=[scip]).build()
    _, edges, unres, warn = _dump(db)
    assert warn == ""
    # L10: s.step() keeps native impl edge
    assert ("src/lib.rs::prod", "src/lib.rs::S.<Tr>.step", "call", "推断", "src/lib.rs", 10, "") in edges
    # L11: d.step() gets trait decl 推断(scip) + 动态
    assert ("src/lib.rs::prod", "src/lib.rs::Tr.step", "call", "推断", "src/lib.rs", 11, "scip") in edges
    assert any(u[0] == "src/lib.rs::prod" and u[3] == 11 and u[4] == "动态" for u in unres)
    # L12: lib::pick vs alt::pick disagreement -> no edge, 候选 with both
    assert not any(e[0] == "src/lib.rs::prod" and e[5] == 12 for e in edges)
    assert (
        "src/lib.rs::prod",
        "pick",
        "src/lib.rs",
        12,
        "候选",
        ("src/lib.rs::alt.pick", "src/lib.rs::pick"),
    ) in unres
    # L13: u.step() external drops 候选
    assert not any(u[3] == 13 for u in unres)
    # L14: t.ext_dyn() external keeps 动态
    assert any(u[3] == 14 and u[4] == "动态" for u in unres)
    # L15: prod -> only_test ignored (no scip edge)
    assert not any(e[0] == "src/lib.rs::prod" and e[1] == "src/lib.rs::only_test" for e in edges)
    # L16: self recursion not stored
    assert not any(e[0] == "src/lib.rs::prod" and e[1] == "src/lib.rs::prod" for e in edges)
    # L20: test -> only_test accepted
    assert ("src/lib.rs::test_caller", "src/lib.rs::only_test", "call", "确定", "src/lib.rs", 20, "scip") in edges


def test_import_and_type_ref_combining(tmp_path: Path) -> None:
    a_rs = "#[cfg(unix)]\npub struct Item;\n#[cfg(windows)]\npub struct Item;\n"
    b_rs = (
        "use crate::a::Item;\n"
        "pub struct Cfg;\n"
        "impl Cfg { pub const MAX: usize = 1; }\n"
        "pub fn take(_x: Item) -> usize { Cfg::MAX }\n"
    )
    repo = _write(
        tmp_path / "repo",
        {"Cargo.toml": MANIFEST, "src/lib.rs": "pub mod a; pub mod b;\n", "src/a.rs": a_rs, "src/b.rs": b_rs},
    )
    s_item = f"{PKG} lib/a/Item#"
    s_max = f"{PKG} lib/b/impl#[Cfg]MAX."
    scip = _scip(
        tmp_path / "index.scip.json",
        [
            _doc("src/lib.rs", []),
            _doc("src/a.rs", [(_pos(a_rs, "Item", 1), s_item, 1)], [(s_item, 49, "Item")]),
            _doc(
                "src/b.rs",
                [
                    (_pos(b_rs, "Item", 1), s_item, 0),
                    (_pos(b_rs, "Item", 2), s_item, 0),
                    (_pos(b_rs, "MAX", 1), s_max, 1),
                    (_pos(b_rs, "MAX", 2), s_max, 0),
                ],
                [(s_item, 49, "Item"), (s_max, 8, "MAX")],
            ),
        ],
    )
    db = tmp_path / "i.db"
    IndexBuilder(repo, db_path=db, scip_paths=[scip]).build()
    _, edges, unres, warn = _dump(db)
    assert warn == ""
    assert ("src/b.rs", "src/a.rs::Item", "import", "确定", "src/b.rs", 1, "scip") in edges
    assert ("src/b.rs::take", "src/a.rs::Item", "use_type", "确定", "src/b.rs", 4, "scip") in edges
    assert ("src/b.rs::take", "src/b.rs::Cfg", "use_type", "确定", "src/b.rs", 4, "") in edges
    assert ("src/b.rs::take", "src/b.rs::Cfg.MAX", "use_type", "确定", "src/b.rs", 4, "scip") in edges
    assert unres == set()


def test_value_path_owner_fallback_not_a_contradiction(tmp_path: Path) -> None:
    lib = (
        "pub struct ExtType;\n"
        "pub struct RepoType;\n"
        "impl From<u8> for RepoType { fn from(_: u8) -> Self { RepoType } }\n"
        "pub trait Handler { const METHOD: &'static str; fn step(&self); }\n"
        "pub struct MyHandler;\n"
        "impl Handler for MyHandler { const METHOD: &'static str = \"m\"; fn step(&self) {} }\n"
        "pub enum Base { Var }\n"
        "#[cfg(unix)]\n"
        "pub type Alias = Base;\n"
        "pub struct Real;\n"
        "mod other { pub struct Real; }\n"
        "pub struct CallT;\n"
        "impl CallT { pub fn make() {} }\n"
        "pub fn run(opt: Option<u8>, _r: Real) {\n"
        "    let _ = opt.map(ExtType::from);\n"
        "    let _ = opt.map(RepoType::from);\n"
        "    let _ = MyHandler::METHOD;\n"
        "    let _ = opt.map(Handler::step);\n"
        "    let _ = Alias::Var;\n"
        "    CallT::make();\n"
        "}\n"
    )
    repo = _write(tmp_path / "repo", {"Cargo.toml": MANIFEST, "src/lib.rs": lib})
    s_ext_from = f"{EXT} core/convert/From#from()."
    s_ext_make = f"{EXT} ext/CallT#make()."
    s_repo_from = f"{PKG} lib/impl#[RepoType][From]from()."
    s_method = f"{PKG} lib/Handler#METHOD."
    s_step = f"{PKG} lib/Handler#step()."
    s_base = f"{PKG} lib/Base#"
    s_var = f"{PKG} lib/Base#Var#"
    s_other_real = f"{PKG} lib/other/Real#"
    scip = _scip(
        tmp_path / "index.scip.json",
        [
            _doc(
                "src/lib.rs",
                [
                    (_pos(lib, "from", 1), s_repo_from, 1),
                    (_pos(lib, "METHOD", 1), s_method, 1),
                    (_pos(lib, "step", 1), s_step, 1),
                    (_pos(lib, "Base", 1), s_base, 1),
                    (_pos(lib, "Var", 1), s_var, 1),
                    (_pos(lib, "Real", 2), s_other_real, 1),
                    # L14: real conflict on non-fallback type ref Real -> stays 候选
                    (_pos(lib, "Real", 3), s_other_real, 0),
                    # L15: ExtType::from -> external -> keeps native use_type ExtType
                    (_pos(lib, "from", 2), s_ext_from, 0),
                    # L16: RepoType::from -> repo impl method -> keeps RepoType + adds method (scip)
                    (_pos(lib, "from", 3), s_repo_from, 0),
                    # L17: MyHandler::METHOD -> trait const -> keeps MyHandler + adds Handler.METHOD (scip)
                    (_pos(lib, "METHOD", 3), s_method, 0),
                    # L18: Handler::step -> trait method -> keeps Handler + adds Handler.step (scip)
                    (_pos(lib, "step", 3), s_step, 0),
                    # L19: Alias::Var (gated alias) -> variant maps to Base -> keeps Alias + adds Base (scip)
                    (_pos(lib, "Var", 2), s_var, 0),
                    # L20: call CallT::make() is a call -> external answer stays 候选 (not affected)
                    (_pos(lib, "make", 2), s_ext_make, 0),
                ],
                [
                    (s_ext_from, 26, "from"),
                    (s_ext_make, 26, "make"),
                    (s_repo_from, 26, "from"),
                    (s_method, 8, "METHOD"),
                    (s_step, 70, "step"),
                    (s_base, 11, "Base"),
                    (s_var, 12, "Var"),
                    (s_other_real, 49, "Real"),
                ],
            )
        ],
    )
    db = tmp_path / "i.db"
    IndexBuilder(repo, db_path=db, scip_paths=[scip]).build()
    _, edges, unres, warn = _dump(db)
    assert warn == ""
    assert ("src/lib.rs::run", "src/lib.rs::ExtType", "use_type", "确定", "src/lib.rs", 15, "") in edges
    assert ("src/lib.rs::run", "src/lib.rs::RepoType", "use_type", "确定", "src/lib.rs", 16, "") in edges
    assert (
        "src/lib.rs::run", "src/lib.rs::RepoType.<From<u8>>.from", "use_type", "确定", "src/lib.rs", 16, "scip"
    ) in edges
    assert ("src/lib.rs::run", "src/lib.rs::MyHandler", "use_type", "确定", "src/lib.rs", 17, "") in edges
    assert ("src/lib.rs::run", "src/lib.rs::Handler.METHOD", "use_type", "确定", "src/lib.rs", 17, "scip") in edges
    assert ("src/lib.rs::run", "src/lib.rs::Handler", "use_type", "确定", "src/lib.rs", 18, "") in edges
    assert ("src/lib.rs::run", "src/lib.rs::Handler.step", "use_type", "确定", "src/lib.rs", 18, "scip") in edges
    assert ("src/lib.rs::run", "src/lib.rs::Alias", "use_type", "确定", "src/lib.rs", 19, "") in edges
    assert ("src/lib.rs::run", "src/lib.rs::Base", "use_type", "确定", "src/lib.rs", 19, "scip") in edges
    # Value paths L15..L19 produce zero 候选
    assert not any(u[3] in (15, 16, 17, 18, 19) for u in unres)
    # Real conflict on Real (L14) stays 候选 with no edge
    assert not any(e[0] == "src/lib.rs::run" and e[5] == 14 for e in edges)
    assert (
        "src/lib.rs::run",
        "Real",
        "src/lib.rs",
        14,
        "候选",
        ("src/lib.rs::Real", "src/lib.rs::other.Real"),
    ) in unres
    # Call CallT::make() (L20) stays 候选 with no edge
    assert not any(e[0] == "src/lib.rs::run" and e[5] == 20 for e in edges)
    assert ("src/lib.rs::run", "CallT::make", "src/lib.rs", 20, "候选", ("src/lib.rs::CallT.make",)) in unres


def test_first_mount_file_module_range_staleness(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "Cargo.toml").write_text(MANIFEST, encoding="utf-8")
    files_raw: dict[str, bytes] = {
        "src/lib.rs": b"pub mod lf;\npub mod nonl;\npub mod crlf;\npub mod crlf_nonl;\npub mod one;\npub mod emp;\n",
        "src/lf.rs": b"pub fn go() {}\npub fn run(x: Unknown) { x.go(); }\n",
        "src/nonl.rs": b"pub fn a() {}\npub fn b() {}",
        "src/crlf.rs": b"pub fn c() {}\r\npub fn d() {}\r\n",
        "src/crlf_nonl.rs": b"pub fn e() {}\r\npub fn f() {}",
        "src/one.rs": b"pub use crate::lf::go;",
        "src/emp.rs": b"",
    }
    for rel, raw in files_raw.items():
        (repo / rel).write_bytes(raw)
    s_go = f"{PKG} lib/lf/go()."
    docs = [
        _doc("src/lib.rs", [([0, 0, 6, 0], f"{PKG} lib/", 1)], [(f"{PKG} lib/", 29, "")]),
        _doc(
            "src/lf.rs",
            [
                ([0, 0, 2, 0], f"{PKG} lib/lf/", 1),
                ([0, 7, 9], s_go, 1),
                ([1, 27, 29], s_go, 0),
            ],
            [(f"{PKG} lib/lf/", 29, "lf"), (s_go, 17, "go")],
        ),
        _doc("src/nonl.rs", [([0, 0, 1, 13], f"{PKG} lib/nonl/", 1)], [(f"{PKG} lib/nonl/", 29, "nonl")]),
        _doc("src/crlf.rs", [([0, 0, 2, 0], f"{PKG} lib/crlf/", 1)], [(f"{PKG} lib/crlf/", 29, "crlf")]),
        _doc(
            "src/crlf_nonl.rs",
            [([0, 0, 1, 13], f"{PKG} lib/crlf_nonl/", 1)],
            [(f"{PKG} lib/crlf_nonl/", 29, "crlf_nonl")],
        ),
        _doc("src/one.rs", [([0, 0, 22], f"{PKG} lib/one/", 1)], [(f"{PKG} lib/one/", 29, "one")]),
        _doc("src/emp.rs", [([0, 0, 0], f"{PKG} lib/emp/", 1)], [(f"{PKG} lib/emp/", 29, "emp")]),
    ]
    scip = _scip(tmp_path / "index.scip.json", docs)

    # Unmodified: LF, no-LF, CRLF, CRLF+no-LF, 1-line, empty -> zero stale warnings
    db1 = tmp_path / "clean.db"
    IndexBuilder(repo, db_path=db1, scip_paths=[scip]).build()
    _, edges1, _, warn1 = _dump(db1)
    assert warn1 == ""
    assert ("src/lf.rs::run", "src/lf.rs::go", "call", "确定", "src/lf.rs", 2, "scip") in edges1

    # Fresh mount after EOF append (existing defs unshifted) & shift in definition-free re-export file
    (repo / "src/lf.rs").write_bytes(files_raw["src/lf.rs"] + b"pub fn appended() {}\n")
    (repo / "src/one.rs").write_bytes(b"// header\npub use crate::lf::go;")
    (repo / "src/nonl.rs").write_bytes(files_raw["src/nonl.rs"] + b" ")
    db2 = tmp_path / "stale.db"
    IndexBuilder(repo, db_path=db2, scip_paths=[scip]).build()
    _, edges2, _, warn2 = _dump(db2)
    assert "3 个 .rs 文件过期" in warn2
    assert "src/lf.rs" in warn2 and "src/nonl.rs" in warn2 and "src/one.rs" in warn2
    assert not any(e[0] == "src/lf.rs::run" and e[6] == "scip" for e in edges2)

    # Same-line-count & same-last-line-len edit keeping all defs in place stays undetected on first mount
    (repo / "src/lf.rs").write_bytes(b"pub fn go() {}\npub fn run(y: Unknown) { y.go(); }\n")
    (repo / "src/one.rs").write_bytes(files_raw["src/one.rs"])
    (repo / "src/nonl.rs").write_bytes(files_raw["src/nonl.rs"])
    db3 = tmp_path / "same_len.db"
    IndexBuilder(repo, db_path=db3, scip_paths=[scip]).build()
    _, _, _, warn3 = _dump(db3)
    assert warn3 == ""


def test_external_answer_conflicts_with_native_edge(tmp_path: Path) -> None:
    lib = "pub fn go() {}\npub fn run() {\n    go();\n}\n"
    repo = _write(tmp_path / "repo", {"Cargo.toml": MANIFEST, "src/lib.rs": lib})
    s_ext = f"{EXT} lib/go()."
    scip = _scip(
        tmp_path / "index.scip.json",
        [_doc("src/lib.rs", [(_pos(lib, "go", 2), s_ext, 0)], [(s_ext, 17, "go")])],
    )
    db = tmp_path / "i.db"
    IndexBuilder(repo, db_path=db, scip_paths=[scip]).build()
    _, edges, unres, _ = _dump(db)
    assert not any(e[0] == "src/lib.rs::run" and e[5] == 3 for e in edges)
    assert ("src/lib.rs::run", "go", "src/lib.rs", 3, "候选", ("src/lib.rs::go",)) in unres


def test_staleness_text_sha_force_cap_and_cached_warning(tmp_path: Path) -> None:
    a_rs = "pub fn target() {}\n"
    b_rs = "pub fn caller(x: Unknown) {\n    x.target();\n}\n"
    extra = {f"src/f{i}.rs": f"pub fn f{i}() {{}}\n" for i in range(4)}
    repo = _write(
        tmp_path / "repo",
        {
            "Cargo.toml": MANIFEST,
            "src/lib.rs": "pub mod a; pub mod b; pub mod f0; pub mod f1; pub mod f2; pub mod f3;\n",
            "src/a.rs": a_rs,
            "src/b.rs": b_rs,
            **extra,
            "src/uncovered.rs": "pub fn u() {}\n",
        },
    )
    s_tgt = f"{PKG} lib/a/target()."
    extra_docs = [
        _doc(
            f"src/f{i}.rs",
            [([0, 7, 9], f"{PKG} lib/f{i}/f{i}().", 1)],
            [(f"{PKG} lib/f{i}/f{i}().", 17, f"f{i}")],
        )
        for i in range(4)
    ]
    docs = [
        _doc("src/a.rs", [(_pos(a_rs, "target"), s_tgt, 1)], [(s_tgt, 17, "target")]),
        _doc("src/b.rs", [(_pos(b_rs, "target"), s_tgt, 0)], [(s_tgt, 17, "target")]),
        *extra_docs,
    ]
    scip = _scip(tmp_path / "index.scip.json", docs)
    db = tmp_path / "i.db"

    # First mount: a.rs & b.rs fresh -> SCIP resolves x.target(); 2 uncovered files (lib.rs, uncovered.rs)
    res1, _ = run_check(repo, db_path=db, scip_paths=[scip])
    _, edges1, _, _ = _dump(db)
    assert ("src/b.rs::caller", "src/a.rs::target", "call", "确定", "src/b.rs", 2, "scip") in edges1
    assert res1.stale_warning and "未覆盖 2 个 .rs 文件" in res1.stale_warning

    # Cached run must still deliver the warning via stale_warning
    res_cached, _ = run_check(repo, db_path=db, scip_paths=[scip])
    assert res_cached.stale_warning == res1.stale_warning
    assert res_cached.data["stale_warning"] == res1.stale_warning

    # Edit a.rs body (def range unchanged -> SHA staleness!) and break 3 more files' def text -> 4 stale total
    _write(
        repo,
        {
            "src/a.rs": "pub fn target() { /* edited */ }\n",
            "src/f0.rs": "// shifted\npub fn f0() {}\n",
            "src/f1.rs": "// shifted\npub fn f1() {}\n",
            "src/f2.rs": "// shifted\npub fn f2() {}\n",
        },
    )
    # Must survive force=True!
    IndexBuilder(repo, db_path=db, scip_paths=[scip]).build(force=True)
    _, edges2, _, warn2 = _dump(db)
    # Nothing maps to definitions in stale a.rs, so b.rs does NOT get an edge to a.rs::target
    assert not any(e[0] == "src/b.rs::caller" and e[1] == "src/a.rs::target" for e in edges2)
    assert "4 个 .rs 文件过期" in warn2 and " 等）" in warn2 and "另有 2 个 .rs 文件未覆盖" in warn2
    assert "rust-analyzer scip" in warn2

    # Cached check after forced stale build still surfaces the exact stale warning
    res_stale_cached, _ = run_check(repo, db_path=db, scip_paths=[scip])
    assert res_stale_cached.stale_warning == warn2


def test_subdirectory_project_root_and_foreign_index(tmp_path: Path) -> None:
    lib = "pub fn target() {}\npub fn run(x: Unknown) { x.target(); }\n"
    repo = _write(
        tmp_path / "repo",
        {"sub/Cargo.toml": MANIFEST, "sub/src/lib.rs": lib},
    )
    s_tgt = f"{PKG} lib/target()."
    sub_doc = _doc(
        "src/lib.rs",
        [(_pos(lib, "target", 1), s_tgt, 1), (_pos(lib, "target", 2), s_tgt, 0)],
        [(s_tgt, 17, "target")],
    )
    scip_sub = _scip(
        tmp_path / "sub.scip.json",
        [sub_doc],
        project_root=f"file://{(repo / 'sub').resolve()}",
    )
    db1 = tmp_path / "sub.db"
    IndexBuilder(repo, db_path=db1, scip_paths=[scip_sub]).build()
    _, edges1, _, warn1 = _dump(db1)
    assert warn1 == ""
    assert ("sub/src/lib.rs::run", "sub/src/lib.rs::target", "call", "确定", "sub/src/lib.rs", 2, "scip") in edges1

    # Foreign index (no matching .rs paths) -> ignored with warning
    scip_other = _scip(
        tmp_path / "other.scip.json",
        [_doc("unrelated/src/foo.rs", [([0, 3, 6], s_tgt, 1)], [(s_tgt, 17, "foo")])],
        project_root="file:///nonexistent/other_repo",
    )
    db2 = tmp_path / "other.db"
    IndexBuilder(repo, db_path=db2, scip_paths=[scip_other]).build()
    _, edges2, _, warn2 = _dump(db2)
    assert "不属于当前仓库" in warn2
    assert all(e[6] != "scip" for e in edges2)


def test_mixed_python_and_rust_scip_and_forbidden_libs(tmp_path: Path) -> None:
    yaml = (
        "schema: codekeel.v2\n"
        "library_groups:\n  os: ['std::process']\n"
        "layers:\n  0: {name: core, forbid: [os]}\n  1: {name: outer, forbid: []}\n"
        "subsystems:\n"
        "  core: {layer: 0, role: 领域, paths: [src/core.rs]}\n"
        "  outer: {layer: 1, role: 适配, paths: [src/outer.rs, py]}\n"
    )
    core = "pub fn work(x: Unknown) {\n    x.go();\n    std::process::exit(1);\n}\n"
    outer = "pub fn go() {}\n"
    repo = _write(
        tmp_path / "repo",
        {
            "Cargo.toml": MANIFEST,
            "codekeel.yaml": yaml,
            "src/lib.rs": "pub mod core; pub mod outer;\n",
            "src/core.rs": core,
            "src/outer.rs": outer,
            "py/a.py": "def py_tgt():\n    pass\n",
            "py/b.py": "def py_run(f):\n    f()\n",
        },
    )
    s_go = f"{PKG} lib/outer/go()."
    s_py = "scip-python python p 1 py/a/py_tgt()."
    scip = _scip(
        tmp_path / "mixed.scip.json",
        [
            _doc("src/outer.rs", [(_pos(outer, "go"), s_go, 1)], [(s_go, 17, "go")]),
            _doc("src/core.rs", [(_pos(core, "go"), s_go, 0)], [(s_go, 17, "go")]),
            _doc("src/lib.rs", []),
            {"relative_path": "py/a.py", "occurrences": [{"range": [0, 4, 10], "symbol": s_py, "symbol_roles": 1}]},
            {"relative_path": "py/b.py", "occurrences": [{"range": [1, 4, 5], "symbol": s_py}]},
        ],
    )
    db = tmp_path / "mixed.db"
    res, code = run_check(repo, db_path=db, scip_paths=[scip])
    assert code == 1
    k5 = {(i["src"], i["dst"], i["line"]) for i in res.data["new_errors"] if i["rule"] == "K5"}
    # SCIP discovered cross-layer call core -> outer AND native forbidden-library check still caught std::process
    assert ("src/core.rs", "outer", 2) in k5
    assert ("src/core.rs", "ext:std::process", 3) in k5
    _, edges, _, _ = _dump(db)
    assert any(e[0] == "py/b.py::py_run" and e[1] == "py/a.py::py_tgt" and e[6] == "scip" for e in edges)


def test_binary_scip_with_123_byte_metadata_is_not_misread_as_json(tmp_path: Path) -> None:
    lib = "pub fn go() {}\npub fn run(x: Unknown) {\n    x.go();\n}\n"
    repo = _write(tmp_path / "repo", {"Cargo.toml": MANIFEST, "src/lib.rs": lib})
    s_go = f"{PKG} lib/go()."
    # Pad project_root so Metadata protobuf payload is exactly 123 bytes (0x0a 0x7b -> "\n{").
    payload = {
        "metadata": {"tool_info": {"name": "rust-analyzer"}, "project_root": "file:///" + "a" * 96},
        "documents": [
            _doc("src/lib.rs", [(_pos(lib, "go", 1), s_go, 1), (_pos(lib, "go", 2), s_go, 0)], [(s_go, 17, "go")])
        ],
    }
    raw = encode_scip_protobuf(payload)
    assert raw[:2] == b"\x0a\x7b"
    scip = tmp_path / "index.scip"
    scip.write_bytes(raw)
    db = tmp_path / "bin.db"
    IndexBuilder(repo, db_path=db, scip_paths=[scip]).build()
    _, edges, _, warn = _dump(db)
    assert warn == ""
    assert ("src/lib.rs::run", "src/lib.rs::go", "call", "确定", "src/lib.rs", 3, "scip") in edges
