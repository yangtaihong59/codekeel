"""Check rules and advice adapted to Rust: each case has a hit and a near-miss."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from codekeel.check import advice
from codekeel.check.advice import run_advice
from codekeel.check.model import RuleContext
from codekeel.check.runner import run_check
from codekeel.config import load_config
from codekeel.extract.rust import HAS_TREE_SITTER_RUST
from codekeel.index.builder import IndexBuilder

pytestmark = pytest.mark.skipif(not HAS_TREE_SITTER_RUST, reason="tree-sitter-rust not installed")

MANIFEST = '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n'

LAYERED = """\
schema: codekeel.v2
library_groups:
  os: ["std::process"]
  net: [reqwest, tokio-util]
layers:
  0: {name: core, forbid: [os, net]}
  1: {name: outer, forbid: []}
subsystems:
  app.core: {layer: 0, role: 领域, paths: [src/core]}
  app.outer: {layer: 1, role: 适配, paths: [src/outer]}
  app.root: {layer: 1, role: 组合根, paths: [src/lib.rs]}
"""

OUTER = "pub struct Thing;\npub fn go() {}\n"


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _repo(root: Path, core: dict[str, str], yaml: str = LAYERED) -> Path:
    mods = "".join(f"pub mod {Path(name).stem};\n" for name in core if name != "mod.rs")
    files = {f"src/core/{name}": text for name, text in core.items()}
    files["src/core/mod.rs"] = mods + core.get("mod.rs", "")
    return _write(
        root,
        {
            "Cargo.toml": MANIFEST,
            "codekeel.yaml": yaml,
            "src/lib.rs": "pub mod core;\npub mod outer;\n",
            "src/outer/mod.rs": OUTER,
            **files,
        },
    )


def _data(root: Path, **kwargs: object) -> dict:
    result, _ = run_check(root, **kwargs)
    return result.data


def _issues(data: dict, rule: str) -> set[tuple[str, str, str, int]]:
    found = [*data["new_errors"], *data["warnings"], *data["infos"]]
    return {(i["severity"], i["src"], i["dst"], i["line"]) for i in found if i["rule"] == rule}


def test_k5_direction_via_use_path_and_type(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "by_use.rs": "use crate::outer::go;\npub fn f() {}\n",
            "by_path.rs": "pub fn f() {\n    crate::outer::go();\n}\n",
            "by_type.rs": "pub fn f(\n    _x: &crate::outer::Thing,\n) {}\n",
            "clean.rs": "use crate::core::by_use::f;\n// crate::outer::go()\npub fn g() { f() }\n",
        },
    )
    assert _issues(_data(repo), "K5") == {
        ("error", "src/core/by_use.rs", "app.outer", 1),
        ("error", "src/core/by_path.rs", "app.outer", 2),
        ("error", "src/core/by_type.rs", "app.outer", 2),
    }


def test_k4_may_use_treats_rust_type_use_as_hard(tmp_path: Path) -> None:
    yaml = LAYERED.replace("role: 领域,", "role: 领域, may_use: [],")
    repo = _repo(tmp_path / "bad", {"a.rs": "pub fn f(_x: crate::outer::Thing) {}\n"}, yaml)
    assert _issues(_data(repo), "K4") == {("error", "app.core", "app.outer", 1)}
    allowed = yaml.replace("may_use: []", "may_use: [app.outer]")
    repo = _repo(tmp_path / "ok", {"a.rs": "pub fn f(_x: crate::outer::Thing) {}\n"}, allowed)
    assert _issues(_data(repo), "K4") == set()


def test_test_code_is_info_and_never_hides_production(tmp_path: Path) -> None:
    yaml = LAYERED.replace("role: 领域,", "role: 领域, may_use: [],")
    source = """\
#[cfg(test)]
mod tests {
    use crate::outer::go;
    use std::process::Command;
    #[test]
    fn t() { go(); }
}
pub fn prod() { crate::outer::go(); std::process::exit(1); }
"""
    near = """\
#[cfg(feature = "test-utils")]
pub fn a() { crate::outer::go(); }
#[cfg(not(test))]
pub fn b() {}
"""
    block = "pub fn prod() {}\n#[test]\nfn t() {\n    use crate::outer::go;\n}\n"
    repo = _repo(
        tmp_path,
        {"a.rs": source, "near.rs": near, "block.rs": block, "tests.rs": "use crate::outer::go;\n"},
        yaml,
    )
    data = _data(repo)
    k5 = _issues(data, "K5")
    assert {i for i in k5 if i[1] == "src/core/a.rs"} == {
        ("info", "src/core/a.rs", "app.outer", 3),
        ("error", "src/core/a.rs", "app.outer", 8),
        ("info", "src/core/a.rs", "ext:std::process", 4),
        ("error", "src/core/a.rs", "ext:std::process", 8),
    }
    assert ("error", "src/core/near.rs", "app.outer", 2) in k5
    assert {i for i in k5 if i[1] in ("src/core/block.rs", "src/core/tests.rs")} == {
        ("info", "src/core/block.rs", "app.outer", 4),
        ("error", "src/core/tests.rs", "app.outer", 1),  # `pub mod tests;` 是生产代码，不看文件名
    }
    assert {(i[0], i[3]) for i in _issues(data, "K4")} >= {("info", 3), ("error", 8)}
    assert all("（测试代码，降为提示）" in i["message"] for i in data["infos"] if i["rule"] in ("K4", "K5"))


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("use std::process::Command;\n", ("error", "ext:std::process", 1)),
        ("use std::{fs, process};\n", ("error", "ext:std::process", 1)),
        ("pub fn f() {\n    ::std::process::exit(0);\n}\n", ("error", "ext:std::process", 2)),
        ("pub fn f(_c: std::process::Child) {}\n", ("error", "ext:std::process", 1)),
        ("pub fn f() {\n    reqwest::get(1);\n}\n", ("error", "ext:reqwest", 2)),
        ("extern crate reqwest;\n", ("error", "ext:reqwest", 1)),
        ("pub fn f() {\n    tokio_util::codec::new();\n}\n", ("error", "ext:tokio-util", 2)),
        ("use {crate::core::a::X,\n reqwest::Client};\n", ("error", "ext:reqwest", 2)),
        ("use {crate::core::a::X, reqwest::Client};\n", ("error", "ext:reqwest", 1)),
        ('pub fn f() {\n    println!("{}", reqwest::get(1));\n}\n', ("warning", "ext:reqwest", 2)),
    ],
)
def test_k5_forbidden_library_is_reported(tmp_path: Path, source: str, expected: tuple[str, str, int]) -> None:
    repo = _repo(tmp_path, {"a.rs": "pub struct X;\n", "b.rs": source})
    severity, dst, line = expected
    data = _data(repo)
    assert _issues(data, "K5") == {(severity, "src/core/b.rs", dst, line)}
    if severity == "warning":
        assert data["warnings"][0]["confidence"] == "推断"


def test_k5_forbidden_library_ignores_internal_and_lookalike_names(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "a.rs": "use std::fs;\nuse std::processor::X;\nuse reqwest_middleware::Y;\n"
            "pub fn f() { std::fs::read(1); fs::write(1, 2); }\n",
            "local.rs": "mod reqwest { pub fn get() {} }\nuse reqwest::get;\npub fn f() { reqwest::get(); }\n",
            "typed.rs": "#[allow(non_camel_case_types)]\npub struct reqwest;\n"
            "impl reqwest { pub fn new() {} }\npub fn f() { reqwest::new(); }\n",
            "parent.rs": "pub mod reqwest { pub fn get() {} }\n#[cfg(test)]\nmod tests {\n"
            "    use super::*;\n    fn t() { reqwest::get(); }\n}\n",
            "bound.rs": "use crate::core::parent::reqwest;\npub fn f() { reqwest::get(); }\n",
        },
    )
    assert _issues(_data(repo), "K5") == set()


def test_k5_test_only_use_does_not_bind_for_production(tmp_path: Path) -> None:
    source = "pub fn f() {\n    reqwest::get();\n}\n#[cfg(test)]\nmod tests {\n    use reqwest;\n}\n"
    repo = _repo(tmp_path, {"a.rs": source})
    assert _issues(_data(repo), "K5") == {
        ("error", "src/core/a.rs", "ext:reqwest", 2),
        ("info", "src/core/a.rs", "ext:reqwest", 6),
    }


DEEP = """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: ["std::process::Command", "std::fs::write", "std::os::unix"]}
  1: {name: outer, forbid: []}
subsystems:
  app.core: {layer: 0, role: 领域, paths: [src/core]}
  app.outer: {layer: 1, role: 适配, paths: [src/outer]}
"""


@pytest.mark.parametrize(
    ("source", "entry", "line"),
    [
        ('use std::process;\npub fn f() {\n    process::Command::new("a");\n}\n', "std::process::Command", 3),
        ("use std::fs;\npub fn f() { fs::write(1, 2); }\n", "std::fs::write", 2),
        ('use std as s;\npub fn f() { s::process::Command::new("a"); }\n', "std::process::Command", 2),
        ('use std::os;\nuse os::unix as u;\nfn f() { u::process::Command::new(1); }\n', "std::os::unix", 2),
        ("mod m {\n    use std::fs as disk;\n    fn f(_x: disk::write) {}\n}\n", "std::fs::write", 3),
    ],
)
def test_k5_entry_deeper_than_the_use(tmp_path: Path, source: str, entry: str, line: int) -> None:
    repo = _repo(tmp_path, {"a.rs": source}, DEEP)
    assert _issues(_data(repo), "K5") == {("error", "src/core/a.rs", f"ext:{entry}", line)}


def test_k5_alias_expansion_near_misses(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "read.rs": "use std::fs;\nuse std::process;\npub fn f() { fs::read(1); process::exit(0); }\n",
            # 本模块没有绑定 `fs`，别的模块的 `use` 不能借来用
            "scope.rs": "mod m { use std::fs; }\nmod n { fn f() { fs::write(1, 2); } }\n",
            "two.rs": "#[cfg(unix)]\nuse std::fs;\n#[cfg(windows)]\nuse tokio::fs;\npub fn f() { fs::write(1, 2); }\n",
            "own.rs": "use crate::core::shim::process;\npub fn f() { process::Command::new(1); }\n",
            "shim.rs": "pub mod process {}\n",
        },
        DEEP,
    )
    assert _issues(_data(repo), "K5") == set()


def test_k5_alias_expansion_ignores_test_only_use(tmp_path: Path) -> None:
    source = "pub fn f() { fs::write(1, 2); }\n#[cfg(test)]\nuse std::fs;\n"
    repo = _repo(tmp_path, {"a.rs": source}, DEEP)
    assert _issues(_data(repo), "K5") == set()


def test_files_reached_only_through_test_modules_are_test_code(tmp_path: Path) -> None:
    source = "use crate::outer::go;\n"
    repo = _repo(tmp_path, {})
    _write(
        repo,
        {
            "src/core/mod.rs": "mod gated;\n#[cfg(test)]\nmod helpers;\n#[cfg(test)]\nmod both;\n"
            "#[cfg(not(test))]\nmod both;\nmod plain;\n",
            "src/core/helpers.rs": source + "mod deep;\n",
            "src/core/helpers/deep.rs": source,
            "src/core/gated.rs": "#![cfg(test)]\n" + source + "mod below;\n",
            "src/core/gated/below.rs": source,
            "src/core/both.rs": source,
            "src/core/plain.rs": "#![cfg(not(test))]\n" + source,
        },
    )
    assert {(i[0], i[1]) for i in _issues(_data(repo), "K5")} == {
        ("info", "src/core/helpers.rs"),
        ("info", "src/core/helpers/deep.rs"),
        ("info", "src/core/gated.rs"),
        ("info", "src/core/gated/below.rs"),
        ("error", "src/core/both.rs"),
        ("error", "src/core/plain.rs"),
    }


def test_k6_rust_file_effect_is_a_write_in_storage(tmp_path: Path) -> None:
    yaml = """\
schema: codekeel.v2
layers:
  0: {name: all, forbid: []}
subsystems:
  app.query: {layer: 0, role: 查询, paths: [src/query.rs]}
  app.store: {layer: 0, role: 存储, paths: [src/store.rs]}
"""
    repo = _write(
        tmp_path,
        {
            "Cargo.toml": MANIFEST,
            "codekeel.yaml": yaml,
            "src/lib.rs": "mod query;\nmod store;\n",
            "src/store.rs": "pub fn save() { std::fs::write(\"a\", \"b\").ok(); }\n"
            "pub fn load() { std::fs::read(\"a\").ok(); }\n",
            "src/query.rs": "pub fn bad() {\n    crate::store::save();\n}\npub fn ok() { crate::store::load(); }\n",
        },
    )
    assert _issues(_data(repo), "K6") == {("error", "src/query.rs::bad", "src/store.rs::save", 1)}


def test_k7_skips_rust_cycles_but_not_python_ones(tmp_path: Path) -> None:
    rust = {
        "Cargo.toml": MANIFEST,
        "src/lib.rs": "pub mod a;\npub mod b;\n",
        "src/a.rs": "use crate::b::B;\npub struct A;\n",
        "src/b.rs": "use crate::a::A;\npub struct B;\n",
    }
    only_rust = _data(_write(tmp_path / "rust", rust))
    assert _issues(only_rust, "K7") == set()
    assert {(g["rule"], g["status"]) for g in only_rust["inactive_rules"] if g["rule"] == "K7"} == {("K7", "inactive")}

    mixed = _data(_write(tmp_path / "mixed", {**rust, "py/x.py": "import py.y\n", "py/y.py": "import py.x\n"}))
    assert _issues(mixed, "K7") == {("error", "py/x.py", "py/x.py -> py/y.py", 1)}
    assert {g["status"] for g in mixed["inactive_rules"] if g["rule"] == "K7"} == {"partial"}


def test_k8_skips_rust_but_not_python_private_names(tmp_path: Path) -> None:
    yaml = """\
schema: codekeel.v2
layers:
  0: {name: all, forbid: []}
subsystems:
  app.base: {layer: 0, role: 领域, paths: [src/base.rs, py/base.py]}
  app.child: {layer: 0, role: 领域, paths: [src/base/child.rs, py/child.py]}
"""
    rust = {
        "Cargo.toml": MANIFEST,
        "codekeel.yaml": yaml,
        "src/lib.rs": "mod base;\n",
        "src/base.rs": "mod child;\nfn hidden() {}\npub fn _underscored() {}\n",
        "src/base/child.rs": "use super::{hidden, _underscored};\n",
    }
    only_rust = _data(_write(tmp_path / "rust", rust))
    assert _issues(only_rust, "K8") == set()
    assert {g["status"] for g in only_rust["inactive_rules"] if g["rule"] == "K8"} == {"inactive"}

    python = {"py/base.py": "def _hidden():\n    pass\n", "py/child.py": "from py.base import _hidden\n"}
    mixed = _data(_write(tmp_path / "mixed", {**rust, **python, "extra.py": "x = 1\n"}))
    assert _issues(mixed, "K8") == {("error", "py/child.py", "py/base.py::_hidden", 1)}
    gaps = [g for g in mixed["inactive_rules"] if g["rule"] == "K8"]
    assert [(g["status"], g["reason"]) for g in gaps] == [
        ("partial", "Rust 的私有性由编译器保证，K8 不检查 .rs 文件；2 个文件不属于任何子系统")
    ]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
    )


def test_since_reports_stale_rust_notes(tmp_path: Path) -> None:
    before = """\
/// Adds one.
pub fn changed(x: u8) -> u8 { x + 1 }
/// Same.
pub fn reformatted(x: u8) -> u8 { x }
/// Old note.
pub fn documented(x: u8) -> u8 { x }
"""
    after = """\
/// Adds one.
pub fn changed(x: u8) -> u8 { x + 2 }
/// Same.
pub fn reformatted(x: u8) -> u8 {
    x // unchanged
}
/// New note.
pub fn documented(x: u8) -> u8 { x + 3 }
"""
    repo = _write(tmp_path, {"Cargo.toml": MANIFEST, "src/lib.rs": before})
    _git(repo, "init")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    _write(repo, {"src/lib.rs": after})
    stale = _data(repo, since="HEAD")["stale_notes"]
    assert [(s["node_id"], s["line"]) for s in stale] == [("src/lib.rs::changed", 2)]


def _graph(db: Path) -> tuple[dict[str, list[tuple]], str]:
    conn = sqlite3.connect(db)
    tables = {
        t: sorted(map(tuple, conn.execute(f"SELECT * FROM {t}")), key=repr)
        for t in ("nodes", "edges", "unresolved", "notes", "files")
    }
    sources = conn.execute("SELECT value FROM meta WHERE key = 'compiler_sources'").fetchone()[0]
    conn.close()
    return tables, sources


def test_scip_keeps_other_languages_beside_rust(tmp_path: Path) -> None:
    repo = _write(tmp_path / "repo", {"a.py": "def target():\n    pass\n", "b.py": "def run(f):\n    f()\n"})
    symbol = "scip-python python p 1 a/target()."
    index = {
        "documents": [
            {"relative_path": "a.py", "occurrences": [{"range": [0, 4, 10], "symbol": symbol, "symbol_roles": 1}]},
            {"relative_path": "b.py", "occurrences": [{"range": [1, 4, 5], "symbol": symbol}]},
        ]
    }
    scip = _write(tmp_path, {"index.scip.json": json.dumps(index)}) / "index.scip.json"
    IndexBuilder(repo, db_path=tmp_path / "scip.db", scip_paths=[scip]).build()
    tables, sources = _graph(tmp_path / "scip.db")
    assert any("scip" in edge for edge in tables["edges"])
    assert json.loads(sources) == ["scip:index.scip.json"]


def test_advice_says_a1_skips_rust_and_cpp(tmp_path: Path) -> None:
    rust = {"Cargo.toml": MANIFEST, "src/lib.rs": "pub fn f() {}\n"}
    cpp = {"c/a.cpp": "void f() {}\n"}
    for name, files, expected in (
        ("rust", rust, "A1 不检查 Rust 文件"),
        ("cpp", cpp, "A1 不检查 C/C++ 文件"),
        ("both", {**rust, **cpp}, "A1 不检查 C/C++ 和 Rust 文件"),
        ("python", {"a.py": "x = 1\n"}, None),
    ):
        limits = run_advice(_write(tmp_path / name, files)).data["limits"]
        assert [line for line in limits if line.startswith("A1")] == ([expected] if expected else [])


def test_rust_branch_count() -> None:
    for code in ("if a {}", "match x {}", "while let Some(a) = b {}", "for x in y {}", "a && b", "f(x)\n    || y"):
        assert len(advice._RUST_BRANCH_RE.findall(code)) == 1, code
    for code in ("foo()?;", "foo()?)", "impl Display for Id {}", "x.unwrap_or_else(|| 1)", "spawn(move || 1)", "&&x"):
        assert advice._RUST_BRANCH_RE.findall(code) == [], code


def test_a5_ignores_test_symbols_in_production_files(tmp_path: Path) -> None:
    clusters = "".join(f"pub fn a{i}() {{ b{i}() }}\nfn b{i}() {{}}\n" for i in range(3))
    padding = "// pad\n" * 400
    in_tests = "#[cfg(test)]\nmod tests {\n" + clusters + "}\n"
    for name, body, reported in (("prod", clusters, True), ("test", in_tests, False)):
        repo = _write(tmp_path / name, {"Cargo.toml": MANIFEST, "src/lib.rs": body + padding})
        found = run_advice(repo).data["advice"]
        assert any(a["rule"] == "A5" for a in found) is reported, name
    for name, attr, reported in (("plain_mod", "", True), ("test_mod", "#[cfg(test)]\n", False)):
        files = {"Cargo.toml": MANIFEST, "src/lib.rs": f"{attr}mod big;\n", "src/big.rs": clusters + padding}
        found = run_advice(_write(tmp_path / name, files)).data["advice"]
        assert any(a["rule"] == "A5" for a in found) is reported, name


def _k5_lib(data: dict) -> set[tuple[str, str, str, int]]:
    return {i for i in _issues(data, "K5") if i[2].startswith("ext:")}


def test_forbidden_library_follows_reexports_and_renames(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "using.rs": "use crate::outer::Client;\npub fn f() {}\n",
            "renamed.rs": "pub fn f() {\n    cli::get(1);\n}\n",
            "own.rs": "use crate::outer::Thing;\nuse other::Client;\npub fn f() {}\n",
        },
    )
    _write(
        repo,
        {
            "Cargo.toml": MANIFEST + '[dependencies]\ncli = { package = "reqwest", version = "1" }\n',
            "src/outer/mod.rs": OUTER + "pub use reqwest::Client;\n",
        },
    )
    assert _k5_lib(_data(repo)) == {
        ("error", "src/core/using.rs", "ext:reqwest", 1),
        ("error", "src/core/renamed.rs", "ext:reqwest", 2),
    }


@pytest.mark.parametrize(
    ("source", "severity", "line"),
    [
        ('use std::*;\npub fn f() {\n    process::Command::new("a");\n}\n', "warning", 3),
        ("#[cfg(unix)]\nuse crate::outer as reqwest;\npub fn f() {\n    reqwest::go();\n}\n", "warning", 4),
        ("thread_local! {\n    static X: u32 = std::process::id();\n}\n", "warning", 2),
        ("pub fn f() {\n    let _x = std::process::abort;\n}\n", "error", 2),
        ("pub fn f<T: reqwest::IntoUrl>() {}\n", "error", 1),
        ("pub fn f(x: u16) {\n    match x { reqwest::StatusCode::OK => {} _ => {} }\n}\n", "error", 2),
        ("pub struct S;\nimpl reqwest::Tr for S {}\n", "error", 2),
        ("pub fn f() {\n    println!(\"{}\", ::std::process::id());\n}\n", "warning", 2),
    ],
)
def test_forbidden_library_outside_plain_calls(tmp_path: Path, source: str, severity: str, line: int) -> None:
    yaml = LAYERED.replace("[reqwest, tokio-util]", "[reqwest]")
    repo = _repo(tmp_path, {"a.rs": source}, yaml)
    _write(repo, {"Cargo.toml": MANIFEST + '[dependencies]\nreqwest = "0.12"\n'})
    assert {(i[0], i[3]) for i in _k5_lib(_data(repo))} == {(severity, line)}


def test_forbidden_library_near_misses(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            # 仓内 glob 带进来的同名模块不是外部库
            "glob.rs": "use crate::core::shim::*;\npub fn f() {\n    reqwest::get();\n}\n",
            "shim.rs": "pub mod reqwest { pub fn get() {} }\n",
            "block.rs": "pub fn f() {\n    mod reqwest { pub fn get() {} }\n    use reqwest::get;\n    get();\n}\n",
            "generic.rs": "pub fn f<reqwest: Default>() {\n    reqwest::default();\n}\n",
            "quoted.rs": "pub fn f() {\n    stringify!(reqwest::get());\n}\n",
        },
    )
    assert _k5_lib(_data(repo)) == set()


def test_cfg_test_inside_items_is_test_code(tmp_path: Path) -> None:
    source = """\
pub struct S {
    #[cfg(test)]
    pub t: crate::outer::Thing,
}
pub enum E {
    #[cfg(test)]
    V(std::process::Child),
}
pub fn f(x: u8) {
    #[cfg(test)]
    crate::outer::go();
    #[cfg(test)]
    {
        crate::outer::go();
    }
    match x {
        #[cfg(test)]
        0 => crate::outer::go(),
        _ => {}
    }
}
pub mod inner {
    #![cfg(test)]
    pub fn g() { crate::outer::go(); }
}
pub struct Both { #[cfg(test)] a: crate::outer::Thing, b: crate::outer::Thing }
pub fn prod() {
    crate::outer::go();
}
"""
    found = _issues(_data(_repo(tmp_path, {"a.rs": source})), "K5")
    path = "src/core/a.rs"
    assert {i for i in found if i[0] == "info"} >= {("info", path, "ext:std::process", 7)}
    assert {i[3] for i in found if i[0] == "info" and i[2] == "app.outer"} == {3}
    assert {i[3] for i in found if i[0] == "error"} == {26}
    conn = sqlite3.connect(IndexBuilder(tmp_path).build().db_path)
    lines = {r[0] for r in conn.execute("SELECT line FROM edges WHERE kind IN ('call', 'use_type')")}
    conn.close()
    ctx_lines = {3, 11, 14, 18, 24, 26, 28}
    assert lines >= ctx_lines
    test_lines = _test_lines(tmp_path, path, ctx_lines)
    assert test_lines == {3, 11, 14, 18, 24}


def _test_lines(root: Path, path: str, lines: set[int]) -> set[int]:
    conn = sqlite3.connect(IndexBuilder(root).build().db_path)
    conn.row_factory = sqlite3.Row
    ctx = RuleContext.load(conn, load_config(root), root)
    conn.close()
    return {line for line in lines if ctx.is_rust_test(path, line=line)}


def test_note_diagnostics_skip_rust_test_symbols(tmp_path: Path) -> None:
    body = '/// @param gone x\nfn {name}(a: u8) {{ std::fs::write("a", "b").ok(); }}\n'
    source = body.format(name="prod") + "#[cfg(test)]\nmod t {\n" + body.format(name="helper") + "}\n"
    repo = _write(tmp_path, {"Cargo.toml": MANIFEST, "src/lib.rs": source})
    conn = sqlite3.connect(IndexBuilder(repo).build().db_path)
    found = set(conn.execute("SELECT node_id, tag FROM notes WHERE tag LIKE 'diag:%'"))
    conn.close()
    assert found == {("src/lib.rs::prod", "diag:args_mismatch"), ("src/lib.rs::prod", "diag:missing_effects")}


def test_only_the_module_tree_or_a_test_directory_makes_a_file_test_code(tmp_path: Path) -> None:
    use = "use crate::outer::go;\n"
    repo = _repo(tmp_path, {"speed_test.rs": use, "mod.rs": "#[cfg(test)]\nmod cases;\n"})
    _write(repo, {"src/core/cases.rs": use})
    assert _issues(_data(repo), "K5") == {
        ("error", "src/core/speed_test.rs", "app.outer", 1),
        ("info", "src/core/cases.rs", "app.outer", 1),
    }


def test_files_without_a_crate_are_test_code_only_by_directory(tmp_path: Path) -> None:
    yaml = """\
schema: codekeel.v2
library_groups: {os: ["std::process"]}
layers: {0: {name: core, forbid: [os]}}
subsystems:
  app: {layer: 0, role: 领域, paths: [src, tests, benches]}
"""
    use = "use std::process::Command;\n"
    files = {"codekeel.yaml": yaml, "src/tests.rs": use, "tests/it.rs": use, "benches/b.rs": use}
    assert _issues(_data(_write(tmp_path, files)), "K5") == {
        ("error", "src/tests.rs", "ext:std::process", 1),
        ("info", "tests/it.rs", "ext:std::process", 1),
        ("info", "benches/b.rs", "ext:std::process", 1),
    }


def test_cfg_attr_path_alternate_and_default_files_are_checked_by_layer_rules(tmp_path: Path) -> None:
    use = "use crate::outer::go;\n"
    repo = _repo(
        tmp_path,
        {
            "mod.rs": (
                '#[cfg_attr(not(feature = "web"), path = "remote_disabled.rs")]\nmod remote;\n'
                '#[cfg_attr(test, path = "fake.rs")]\nmod probe;\n'
            ),
        },
    )
    _write(
        repo,
        {
            "src/core/remote.rs": use,
            "src/core/remote_disabled.rs": "pub fn ok() {}\n",
            "src/core/probe.rs": use,
            "src/core/fake.rs": use,
        },
    )
    assert _issues(_data(repo), "K5") == {
        ("error", "src/core/remote.rs", "app.outer", 1),
        ("error", "src/core/probe.rs", "app.outer", 1),
        ("info", "src/core/fake.rs", "app.outer", 1),
    }


def test_trait_impl_in_a_test_module_is_test_code(tmp_path: Path) -> None:
    impl = "impl crate::outer::Port for A {}\n"
    repo = _repo(
        tmp_path,
        {
            "in_test.rs": f"pub struct A;\n#[cfg(test)]\nmod tests {{\n    use super::A;\n    {impl}}}\n",
            "in_prod.rs": f"pub struct A;\n{impl}",
        },
    )
    _write(repo, {"src/outer/mod.rs": "pub trait Port {}\n"})
    assert _issues(_data(repo), "K5") == {
        ("info", "src/core/in_test.rs", "app.outer", 5),
        ("error", "src/core/in_prod.rs", "app.outer", 2),
    }


def test_cfg_if_not_test_else_is_test_code_in_k5(tmp_path: Path) -> None:
    yaml = """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: outer, forbid: []}
subsystems:
  app.core: {layer: 0, role: 领域, paths: [src/core]}
  app.outer: {layer: 1, role: 适配, paths: [src/outer]}
  app.root: {layer: 1, role: 组合根, paths: [src/lib.rs]}
"""
    files = {
        "Cargo.toml": MANIFEST,
        "codekeel.yaml": yaml,
        "src/lib.rs": "pub mod core;\npub mod outer;\n",
        "src/outer/mod.rs": "pub fn go() {}\n",
        "src/core/mod.rs": "mod not_test;\nmod is_test;\nmod compound;\nmod three_arm;\n",
        "src/core/not_test.rs": """\
cfg_if::cfg_if! {
    if #[cfg(not(test))] {
        pub fn prod_arm() { crate::outer::go(); }
    } else {
        pub fn test_arm() { crate::outer::go(); }
        mod test_sub;
    }
}
""",
        "src/core/not_test/test_sub.rs": "pub fn sub() { crate::outer::go(); }\n",
        "src/core/is_test.rs": """\
cfg_if::cfg_if! {
    if #[cfg(test)] {
        pub fn t2() { crate::outer::go(); }
    } else {
        pub fn p2() { crate::outer::go(); }
    }
}
""",
        "src/core/compound.rs": """\
cfg_if::cfg_if! {
    if #[cfg(all(unix, not(test)))] {
        pub fn p3() { crate::outer::go(); }
    } else {
        pub fn p4() { crate::outer::go(); }
    }
}
""",
        "src/core/three_arm.rs": """\
cfg_if::cfg_if! {
    if #[cfg(not(test))] {
        pub fn p5() { crate::outer::go(); }
    } else if #[cfg(unix)] {
        pub fn p6() { crate::outer::go(); }
    } else {
        pub fn p7() { crate::outer::go(); }
    }
}
""",
    }
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    result, _ = run_check(tmp_path)
    found = [*result.data["new_errors"], *result.data["warnings"], *result.data["infos"]]
    k5 = {(i["severity"], i["src"], i["line"]) for i in found if i["rule"] == "K5"}
    assert k5 == {
        ("error", "src/core/not_test.rs", 3),
        ("info", "src/core/not_test.rs", 5),
        ("info", "src/core/not_test/test_sub.rs", 1),
        ("info", "src/core/is_test.rs", 3),
        ("error", "src/core/is_test.rs", 5),
        ("error", "src/core/compound.rs", 3),
        ("error", "src/core/three_arm.rs", 3),
    }
