"""SCIP 通用阅读器、语言子类与 rust-analyzer 适配器的离线单元测试（不依赖外部工具）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from program_helpers import write_tree

from codekeel.program import rust_analyzer, scip_command
from codekeel.program.adapter import Request, ToolError
from codekeel.program.process import CommandResult
from codekeel.program.pyright import PythonLanguage
from codekeel.program.rust_analyzer import RustAnalyzerAdapter, RustLanguage
from codekeel.program.scip import _names_after, read_scip
from codekeel.program.scip_command import ScipCommandAdapter


def _enc_varint(val: int) -> bytes:
    if val < 0:
        val += 1 << 64
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        out.append(b | 0x80 if val else b)
        if not val:
            return bytes(out)


def _pb_varint(fnum: int, val: int) -> bytes:
    return _enc_varint((fnum << 3) | 0) + _enc_varint(val)


def _pb_bytes(fnum: int, payload: bytes) -> bytes:
    return _enc_varint((fnum << 3) | 2) + _enc_varint(len(payload)) + payload


def _occ(rng: list[int], sym: str, roles: int = 0, encl: list[int] | None = None) -> dict[str, Any]:
    d: dict[str, Any] = {"range": rng, "symbol": sym}
    if roles:
        d["roles"] = roles
    if encl:
        d["enclosing_range"] = encl
    return d


def _sym(sym: str, kind: int, name: str = "", sig: str = "") -> dict[str, Any]:
    return {"symbol": sym, "kind": kind, "display_name": name, "signature": sig}


def _encode_scip(
    *, tool_name: str = "rust-analyzer", documents: list[dict[str, Any]] = (),
    external_symbols: list[dict[str, Any]] = (),
) -> bytes:
    chunks: list[bytes] = []
    if tool_name:
        chunks.append(_pb_bytes(1, _pb_bytes(2, _pb_bytes(1, tool_name.encode("utf-8")))))

    def _enc_sym(s: dict[str, Any]) -> bytes:
        parts = [_pb_bytes(1, s["symbol"].encode("utf-8"))] if s.get("symbol") else []
        for d in s.get("documentation", ()):
            parts.append(_pb_bytes(3, d.encode("utf-8")))
        for r in s.get("relationships", ()):
            rp = [_pb_bytes(1, r["symbol"].encode("utf-8"))]
            if r.get("is_implementation"):
                rp.append(_pb_varint(3, 1))
            parts.append(_pb_bytes(4, b"".join(rp)))
        if s.get("kind"):
            parts.append(_pb_varint(5, int(s["kind"])))
        if s.get("display_name"):
            parts.append(_pb_bytes(6, s["display_name"].encode("utf-8")))
        if s.get("signature"):
            parts.append(_pb_bytes(7, _pb_bytes(5, s["signature"].encode("utf-8"))))
        return b"".join(parts)

    for doc in documents:
        dp = [_pb_bytes(1, doc["relative_path"].encode("utf-8"))] if doc.get("relative_path") else []
        for occ in doc.get("occurrences", ()):
            op: list[bytes] = []
            if occ.get("range"):
                op.append(_pb_bytes(1, b"".join(_enc_varint(int(x)) for x in occ["range"])))
            if occ.get("symbol"):
                op.append(_pb_bytes(2, occ["symbol"].encode("utf-8")))
            if occ.get("roles"):
                op.append(_pb_varint(3, int(occ["roles"])))
            if occ.get("enclosing_range"):
                op.append(_pb_bytes(7, b"".join(_enc_varint(int(x)) for x in occ["enclosing_range"])))
            dp.append(_pb_bytes(2, b"".join(op)))
        for s in doc.get("symbols", ()):
            dp.append(_pb_bytes(3, _enc_sym(s)))
        if doc.get("language"):
            dp.append(_pb_bytes(4, doc["language"].encode("utf-8")))
        if doc.get("position_encoding"):
            dp.append(_pb_varint(6, int(doc["position_encoding"])))
        chunks.append(_pb_bytes(2, b"".join(dp)))
    for ext in external_symbols:
        chunks.append(_pb_bytes(3, _enc_sym(ext)))
    return b"".join(chunks)


def test_rust_scip_defs_roles_externals_and_test_detection(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src/lib.rs").write_text(
        "mod sub;\nuse {\n    sub::Helper,\n};\n"
        "/// Doc link to [`Helper`] must not create an edge.\n"
        "pub trait Runner {}\npub trait SubRunner: Runner {}\n"
        "pub(crate) struct App { h: Helper }\n"
        "impl Runner for App {\n    fn run(&self) { self.h.go::<u32>(1); }\n}\n"
        "macro_rules! ping { () => {} }\n"
        'pub fn entry(a: &App) { ping!(); std::process::Command::new("x"); }\n'
        "#[cfg(test)]\nmod tests {\n    #[tokio::test]\n    async fn smoke() {}\n}",
        encoding="utf-8",
    )
    (tmp_path / "src/sub.rs").write_text(
        "pub struct Helper;\nimpl Helper { pub fn go<T>(&self, _x: T) {} }\n", encoding="utf-8",
    )
    (tmp_path / "tests/int_test.rs").write_text("fn check() {}\n", encoding="utf-8")
    (tmp_path / "src/unused_win.rs").write_text("fn win_only() {}\n", encoding="utf-8")

    p = "rust-analyzer cargo demo 0.1.0 "
    lib, sub = f"{p}lib/", f"{p}lib/sub/"
    scip = tmp_path / "index.scip"
    scip.write_bytes(_encode_scip(documents=[
        {
            "relative_path": "src/lib.rs", "language": "rust", "position_encoding": 1,
            "symbols": [
                _sym(lib, 29),
                _sym(f"{lib}Runner#", 53, "Runner", "pub trait Runner"),
                _sym(f"{lib}SubRunner#", 53, "SubRunner", "pub trait SubRunner"),
                _sym(f"{lib}App#", 49, "App", "pub(crate) struct App"),
                _sym(f"{lib}App#h.", 15, "h"),
                _sym(f"{lib}impl#[App][Runner]run().", 26, "run", "fn run(&self)"),
                _sym(f"{lib}ping!", 25, "ping", "macro_rules! ping"),
                _sym(f"{lib}entry().", 17, "entry", "pub fn entry(a: &App)"),
                _sym(f"{lib}tests/", 29, "tests"),
                _sym(f"{lib}tests/smoke().", 17, "smoke", "async fn smoke()"),
            ],
            "occurrences": [
                _occ([0, 0, 17, 1], lib, 1, [0, 0, 17, 1]),
                _occ([0, 4, 7], sub),
                _occ([2, 4, 7], sub),
                _occ([2, 9, 15], f"{sub}Helper#"),
                _occ([4, 17, 23], f"{sub}Helper#"),
                _occ([5, 10, 16], f"{lib}Runner#", 1, [5, 0, 5, 19]),
                _occ([6, 10, 19], f"{lib}SubRunner#", 1, [6, 0, 6, 30]),
                _occ([6, 21, 27], f"{lib}Runner#"),
                _occ([7, 4, 9], lib),
                _occ([7, 18, 21], f"{lib}App#", 1, [7, 0, 7, 35]),
                _occ([7, 24, 25], f"{lib}App#h.", 1, [7, 24, 33]),
                _occ([7, 27, 33], f"{sub}Helper#"),
                _occ([8, 5, 11], f"{lib}Runner#"),
                _occ([8, 16, 19], f"{lib}App#"),
                _occ([9, 7, 10], f"{lib}impl#[App][Runner]run().", 1, [9, 4, 9, 45]),
                _occ([9, 25, 26], f"{lib}App#h."),
                _occ([9, 27, 29], f"{sub}impl#[Helper]go()."),
                _occ([11, 13, 17], f"{lib}ping!", 1, [11, 0, 11, 28]),
                _occ([12, 7, 12], f"{lib}entry().", 1, [12, 0, 12, 65]),
                _occ([12, 24, 28], f"{lib}ping!"),
                _occ([12, 56, 59], "rust-analyzer cargo std 1.0 lib/process/impl#[Command]new()."),
                _occ([12, 13, 14], "local 0", 1),
                _occ([14, 4, 9], f"{lib}tests/", 1, [13, 0, 17, 1]),
                _occ([16, 13, 18], f"{lib}tests/smoke().", 1, [16, 4, 16, 23]),
            ],
        },
        {
            "relative_path": "src/sub.rs", "language": "rust", "position_encoding": 1,
            "symbols": [
                _sym(sub, 29),
                _sym(f"{sub}Helper#", 49, "Helper", "pub struct Helper"),
                _sym(f"{sub}impl#[Helper]go().", 26, "go", "pub fn go<T>(&self, _x: T)"),
            ],
            "occurrences": [
                _occ([0, 0, 1, 50], sub, 1, [0, 0, 1, 50]),
                _occ([0, 11, 17], f"{sub}Helper#", 1, [0, 0, 0, 18]),
                _occ([1, 21, 23], f"{sub}impl#[Helper]go().", 1, [1, 14, 1, 45]),
            ],
        },
        {
            "relative_path": "tests/int_test.rs", "language": "rust", "position_encoding": 1,
            "symbols": [_sym(f"{p}test/int_test/check().", 17, "check", "fn check()")],
            "occurrences": [_occ([0, 3, 8], f"{p}test/int_test/check().", 1, [0, 0, 0, 13])],
        },
    ]))

    files = ["src/lib.rs", "src/sub.rs", "tests/int_test.rs", "src/unused_win.rs"]
    prog = read_scip(scip, tmp_path, RustLanguage(), files=files)
    assert prog.uncovered == {"src/unused_win.rs": "未出现在 SCIP 索引中"}
    by_name = {(d.path, d.owner, d.name): d for d in prog.definitions}
    assert by_name[("src/lib.rs", "", "Runner")].kind == "port"
    assert by_name[("src/lib.rs", "", "App")].is_public is False
    assert by_name[("src/lib.rs", "App.<Runner>", "run")].kind == "method"
    assert by_name[("src/lib.rs", "tests", "smoke")].is_test is True
    assert by_name[("tests/int_test.rs", "", "check")].is_test is True
    assert all(d.name not in ("h", "a") for d in prog.definitions)

    refs = {(r.path, r.line, r.role, r.target, r.external) for r in prog.references}
    assert ("src/lib.rs", 1, "import", "src/sub.rs", "") in refs
    assert ("src/lib.rs", 3, "import", f"{sub}Helper#", "") in refs
    assert not any(r.path == "src/lib.rs" and r.line == 5 for r in prog.references)
    assert not any(r.target == "src/lib.rs" for r in prog.references)
    impl_ref = next(
        r for r in prog.references if r.path == "src/lib.rs" and r.line == 9 and r.role == "implement"
    )
    inh_ref = next(
        r for r in prog.references if r.path == "src/lib.rs" and r.line == 7 and r.role == "inherit"
    )
    assert impl_ref.source == f"{lib}App#" and inh_ref.source == f"{lib}SubRunner#"
    assert prog.test_regions == {"src/lib.rs": [(14, 18)], "tests/int_test.rs": [(1, 1)]}
    assert ("src/lib.rs", 10, "use", f"{lib}App#", "") in refs
    assert ("src/lib.rs", 10, "call", f"{sub}impl#[Helper]go().", "") in refs
    assert ("src/lib.rs", 13, "call", f"{lib}ping!", "") in refs
    assert ("src/lib.rs", 13, "call", "", "std::process::Command::new") in refs


def test_enclosing_scope_disambiguation_ambiguous_blind_and_shared_files(tmp_path: Path) -> None:
    """同名符号按最近外层作用域消歧（含外层/内层遮蔽）；无法唯一定位时记 `Blind`，绝不发多目标。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/cfg.rs").write_text(
        "#[cfg(unix)]\npub fn plat() {}\n"
        "#[cfg(windows)]\npub fn plat() {}\n"
        "pub fn caller() { plat(); }\n"
        "pub fn a() { fn imp() {} imp(); }\n"
        "pub fn b() { fn imp() {} imp(); }\n"
        "pub fn outer() {\n    fn outer() {}\n    outer();\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "src/shared.rs").write_text(
        "pub fn shared_fn() { shared_fn(); }\n", encoding="utf-8",
    )

    p1, p2 = "rust-analyzer cargo c1 0.1.0 lib/", "rust-analyzer cargo c2 0.1.0 lib/"
    scip = tmp_path / "index.scip"
    scip.write_bytes(_encode_scip(documents=[
        {
            "relative_path": "src/cfg.rs", "language": "rust", "position_encoding": 1,
            "symbols": [
                _sym(f"{p1}plat().", 17, "plat"),
                _sym(f"{p1}caller().", 17, "caller"),
                _sym(f"{p1}a().", 17, "a"),
                _sym(f"{p1}b().", 17, "b"),
                _sym(f"{p1}imp().", 17, "imp"),
                _sym(f"{p1}outer().", 17, "outer"),
            ],
            "occurrences": [
                _occ([1, 7, 11], f"{p1}plat().", 1, [0, 0, 1, 16]),
                _occ([3, 7, 11], f"{p1}plat().", 1, [2, 0, 3, 16]),
                _occ([4, 7, 13], f"{p1}caller().", 1, [4, 0, 4, 27]),
                _occ([4, 18, 22], f"{p1}plat()."),
                _occ([5, 7, 8], f"{p1}a().", 1, [5, 0, 5, 33]),
                _occ([5, 16, 19], f"{p1}imp().", 1, [5, 13, 5, 24]),
                _occ([5, 25, 28], f"{p1}imp()."),
                _occ([6, 7, 8], f"{p1}b().", 1, [6, 0, 6, 33]),
                _occ([6, 16, 19], f"{p1}imp().", 1, [6, 13, 6, 24]),
                _occ([6, 25, 28], f"{p1}imp()."),
                _occ([7, 7, 12], f"{p1}outer().", 1, [7, 0, 10, 1]),
                _occ([8, 7, 12], f"{p1}outer().", 1, [8, 4, 8, 17]),
                _occ([9, 4, 9], f"{p1}outer()."),
            ],
        },
        {
            "relative_path": "src/shared.rs", "language": "rust", "position_encoding": 1,
            "symbols": [_sym(f"{p1}shared_fn().", 17, "shared_fn")],
            "occurrences": [_occ([0, 7, 16], f"{p1}shared_fn().", 1, [0, 0, 0, 35])],
        },
        {
            "relative_path": "src/shared.rs", "language": "rust", "position_encoding": 1,
            "symbols": [_sym(f"{p2}shared_fn().", 17, "shared_fn")],
            "occurrences": [
                _occ([0, 7, 16], f"{p2}shared_fn().", 1, [0, 0, 0, 35]),
                _occ([0, 21, 30], f"{p2}shared_fn()."),
            ],
        },
    ]))

    prog = read_scip(scip, tmp_path, RustLanguage())
    assert len([d for d in prog.definitions if d.name == "plat"]) == 2
    assert not any(r.path == "src/cfg.rs" and r.line == 5 for r in prog.references)
    assert [(b.path, b.line, b.name) for b in prog.blind] == [("src/cfg.rs", 5, "plat")]

    imp_by_owner = {d.owner: d.key for d in prog.definitions if d.name == "imp"}
    assert set(imp_by_owner) == {"a", "b"}
    assert [r.target for r in prog.references if r.path == "src/cfg.rs" and r.line == 6] == [
        imp_by_owner["a"]
    ]
    assert [r.target for r in prog.references if r.path == "src/cfg.rs" and r.line == 7] == [
        imp_by_owner["b"]
    ]
    inner_outer = next(d.key for d in prog.definitions if d.name == "outer" and d.owner == "outer")
    assert [r.target for r in prog.references if r.path == "src/cfg.rs" and r.line == 10] == [
        inner_outer
    ]

    shared_defs = [d for d in prog.definitions if d.path == "src/shared.rs"]
    assert len(shared_defs) == 1
    assert any(r.target == shared_defs[0].key for r in prog.references if r.path == "src/shared.rs")


def test_rust_impl_format() -> None:
    ext = RustLanguage().format_external("rust-analyzer cargo alloc 1.0 lib/slice/impl#[`[T]`]to_vec().")
    assert ext == "alloc::slice::[T]::to_vec"


def test_quote_char_literal_does_not_hide_later_uses(tmp_path: Path) -> None:
    """`'"'` 不是字符串开头；看错的话，后面字符串里的 `//` 会被当成注释，同行的调用就丢了。"""
    lines = ["fn hit(_: &str) {}", "fn run() { let _ = '\"'; }", 'fn go() { let _ = "http://x"; hit("a"); }']
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text("\n".join(lines) + "\n", encoding="utf-8")
    hit, col = "rust-analyzer cargo demo 0.1.0 lib/hit().", lines[2].index("hit(")
    scip = tmp_path / "i.scip"
    scip.write_bytes(_encode_scip(documents=[{
        "relative_path": "src/lib.rs", "position_encoding": 1, "symbols": [_sym(hit, 17, "hit")],
        "occurrences": [_occ([0, 3, 6], hit, 1, [0, 0, 0, 18]), _occ([2, col, col + 3], hit)],
    }]))
    prog = read_scip(scip, tmp_path, RustLanguage())
    assert [(r.line, r.role, r.target) for r in prog.references] == [(3, "call", hit)]


def test_shared_test_file_and_missing_repo_definition(tmp_path: Path) -> None:
    """多个测试程序共用一个文件时仍能对上定义；本仓的包里找不到定义时报“答不上来”，不说成外部库。"""
    pkg = "rust-analyzer cargo demo 0.1.0 "
    files = {"tests/util/mod.rs": "pub fn edition() {}\n", "benches/b.rs": "fn main() { util::edition(); derived(); }\n"}
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    seen_as, used_as = f"{pkg}test/t1/util/edition().", f"{pkg}bench/b/util/edition()."
    row = files["benches/b.rs"]
    ed, de = row.index("edition"), row.index("derived")
    scip = tmp_path / "i.scip"
    scip.write_bytes(_encode_scip(documents=[
        {"relative_path": "tests/util/mod.rs", "position_encoding": 1, "symbols": [_sym(seen_as, 17, "edition")],
         "occurrences": [_occ([0, 7, 14], seen_as, 1, [0, 0, 0, 19])]},
        {"relative_path": "benches/b.rs", "position_encoding": 1, "symbols": [],
         "occurrences": [_occ([0, ed, ed + 7], used_as), _occ([0, de, de + 7], f"{pkg}bench/b/derived().")]},
    ]))
    prog = read_scip(scip, tmp_path, RustLanguage())
    assert [(r.role, r.target, r.external) for r in prog.references] == [("call", seen_as, "")]
    assert [(b.path, b.line, b.name) for b in prog.blind] == [("benches/b.rs", 1, "derived")]


def test_rust_analyzer_adapter_toolchain_shadow_and_no_deps_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, work = tmp_path / "repo", tmp_path / "work"
    (repo / "src").mkdir(parents=True)
    (repo / ".cargo").mkdir()
    (repo / "target").mkdir()
    (repo / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / ".cargo/config.toml").write_text("", encoding="utf-8")
    (repo / "target/Cargo.toml").write_text("", encoding="utf-8")
    (repo / "src/lib.rs").write_text("pub fn hi() {}\n", encoding="utf-8")

    fake_bin = tmp_path / "rust-analyzer"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    adapter = RustAnalyzerAdapter()
    req = Request(
        repo, ("src/lib.rs",), work, {"command": str(fake_bin), "features": "all", "timeout": 60},
    )
    assert list(adapter.inputs(req)) == [".cargo/config.toml", "Cargo.toml"]

    calls: list[tuple[list[str], Path | None, dict[str, str] | None]] = []
    hi_sym = "rust-analyzer cargo demo 0.1.0 lib/hi()."
    scip_bytes = _encode_scip(documents=[{
        "relative_path": "src/lib.rs", "language": "rust", "position_encoding": 1,
        "symbols": [_sym(hi_sym, 17, "hi", "pub fn hi()")],
        "occurrences": [_occ([0, 7, 9], hi_sym, 1, [0, 0, 0, 14])],
    }])
    fail_no_deps = False

    def _fake_run(argv, *, cwd=None, env=None, **kw):
        calls.append((list(argv), cwd, dict(env) if env else None))
        if argv[0] == "rustup":
            assert cwd == Path("/")
            return CommandResult("1.101.0-x86_64-unknown-linux-gnu (default)\n", "")
        if "--version" in argv:
            if not (env and env.get("RUSTUP_TOOLCHAIN")):
                assert env and env.get("RUSTUP_AUTO_INSTALL") == "0"
                raise ToolError("toolchain 'nightly' is not installed")
            return CommandResult("rust-analyzer 1.101.0\n", "")
        if "--output" in argv:
            Path(argv[argv.index("--output") + 1]).write_bytes(scip_bytes)
            err = (
                "`cargo metadata` failed and returning succeeded result with `--no-deps`\nerror: offline"
                if fail_no_deps else ""
            )
            return CommandResult("", err)
        return CommandResult("", "")

    monkeypatch.setattr(rust_analyzer, "run_command", _fake_run)

    assert adapter.version(req) == "rust-analyzer 1.101.0"
    prog = adapter.analyze(req)
    assert [d.name for d in prog.definitions] == ["hi"]
    assert any("1.101.0" in w for w in prog.warnings)

    ws_dir = work / "workspace"
    assert (ws_dir / "Cargo.toml").is_file() and not (ws_dir / "Cargo.toml").is_symlink()
    assert (ws_dir / "src").is_symlink()
    assert not (repo / "Cargo.lock").exists()
    cfg = json.loads((work / "ra-config.json").read_text(encoding="utf-8"))
    assert cfg["cargo"]["features"] == "all" and cfg["procMacro"]["enable"] is False
    assert calls[-1][1] == ws_dir

    fail_no_deps = True
    with pytest.raises(ToolError, match="Cargo 元数据失败"):
        adapter.analyze(req)

    bare = tmp_path / "bare"
    bare.mkdir()
    with pytest.raises(ToolError):
        adapter.analyze(Request(bare, ("a.rs",), work, {"command": str(fake_bin)}))


def test_rust_enum_variant_parent_mod_impl_array_header_and_file_reconciliation(
    tmp_path: Path,
) -> None:
    for d in ("src/build", "target/debug", "my_cache"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "my_cache/CACHEDIR.TAG").write_text(
        "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8",
    )
    (tmp_path / "src/a.rs").write_text(
        "#![cfg(test)]\n"
        "pub enum Mode { Fast { v: u32 } }\n"
        "pub fn use_mode(m: Mode) { let _ = Mode::Fast { v: 1 }; }\n",
        encoding="utf-8",
    )
    (tmp_path / "src/lib.rs").write_text(
        "pub trait Base<S> {}\n"
        "pub trait Sub<T>: Base<T> where T: Base<T> {}\n"
        "pub struct Item;\n"
        "impl Base<[Item; 2]>\n    for Item\n{\n}\n"
        "mod parsing {\n    impl super::Item { fn p(&self) -> Self { unimplemented!() } }\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "src/build/mod.rs").write_text("pub fn plan() {}\n", encoding="utf-8")
    (tmp_path / "target/debug/gen.rs").write_text("pub fn gen() {}\n", encoding="utf-8")
    (tmp_path / "my_cache/tmp.rs").write_text("pub fn tmp() {}\n", encoding="utf-8")
    (tmp_path / "src/win_only.rs").write_text("pub fn win() {}\n", encoding="utf-8")

    lib = "rust-analyzer cargo demo 0.1.0 lib/"
    scip = tmp_path / "index.scip"
    scip.write_bytes(_encode_scip(documents=[
        {
            "relative_path": "src/a.rs", "language": "rust", "position_encoding": 1,
            "symbols": [
                _sym(f"{lib}a/", 29),
                _sym(f"{lib}a/Mode#", 11, "Mode"),
                _sym(f"{lib}a/use_mode().", 17, "use_mode"),
            ],
            "occurrences": [
                _occ([0, 0, 2, 55], f"{lib}a/", 1, [0, 0, 2, 55]),
                _occ([1, 9, 13], f"{lib}a/Mode#", 1, [1, 0, 1, 33]),
                _occ([2, 7, 15], f"{lib}a/use_mode().", 1, [2, 0, 2, 55]),
                _occ([2, 43, 47], f"{lib}a/Mode#Fast#v."),
            ],
        },
        {
            "relative_path": "src/lib.rs", "language": "rust", "position_encoding": 1,
            "symbols": [
                _sym(lib, 29),
                _sym(f"{lib}Base#", 53, "Base"),
                _sym(f"{lib}Sub#", 53, "Sub"),
                _sym(f"{lib}Item#", 49, "Item"),
                _sym(f"{lib}parsing/impl#[Item]p().", 26, "p"),
            ],
            "occurrences": [
                _occ([0, 0, 9, 1], lib, 1, [0, 0, 9, 1]),
                _occ([0, 10, 14], f"{lib}Base#", 1, [0, 0, 0, 20]),
                _occ([1, 10, 13], f"{lib}Sub#", 1, [1, 0, 1, 45]),
                _occ([1, 18, 22], f"{lib}Base#"),
                _occ([1, 35, 39], f"{lib}Base#"),
                _occ([2, 11, 15], f"{lib}Item#", 1, [2, 0, 2, 16]),
                _occ([3, 5, 9], f"{lib}Base#"),
                _occ([3, 11, 15], f"{lib}Item#"),
                _occ([4, 8, 12], f"{lib}Item#"),
                _occ([8, 26, 27], f"{lib}parsing/impl#[Item]p().", 1, [8, 23, 8, 63]),
                _occ([8, 39, 43], f"{lib}parsing/impl#[Item]"),
            ],
        },
        {
            "relative_path": "src/build/mod.rs", "language": "rust", "position_encoding": 1,
            "symbols": [_sym(f"{lib}build/plan().", 17, "plan")],
            "occurrences": [_occ([0, 7, 11], f"{lib}build/plan().", 1, [0, 0, 0, 16])],
        },
    ]))

    files = ["src/a.rs", "src/lib.rs", "src/win_only.rs", "target/debug/gen.rs", "my_cache/tmp.rs"]
    prog = read_scip(scip, tmp_path, RustLanguage(), files=files)
    assert all(d.is_test for d in prog.definitions if d.path == "src/a.rs")
    assert prog.test_regions["src/a.rs"] == [(1, 3)]
    assert any(
        r.path == "src/a.rs" and r.line == 3 and r.target == f"{lib}a/Mode#"
        for r in prog.references
    )

    impl_refs = [r for r in prog.references if r.path == "src/lib.rs" and r.role == "implement"]
    assert len(impl_refs) == 1
    assert (impl_refs[0].line, impl_refs[0].target, impl_refs[0].source) == (
        4, f"{lib}Base#", f"{lib}Item#",
    )
    inh_refs = [r for r in prog.references if r.path == "src/lib.rs" and r.role == "inherit"]
    assert len(inh_refs) == 1 and (inh_refs[0].line, inh_refs[0].source) == (2, f"{lib}Sub#")
    assert any(
        r.path == "src/lib.rs" and r.line == 9 and r.target == f"{lib}Item#"
        for r in prog.references
    )
    assert prog.files == ["src/a.rs", "src/build/mod.rs", "src/lib.rs", "src/win_only.rs"]
    assert prog.uncovered == {"src/win_only.rs": "未出现在 SCIP 索引中"}


def test_scip_command_adapter_placeholder_and_fixed_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, work = tmp_path / "repo", tmp_path / "work"
    repo.mkdir()
    work.mkdir()
    (repo / "main.go").write_text("func Run() {}\n", encoding="utf-8")
    run_sym = "scip-go gomod demo 0.1 Run()."
    scip_bytes = _encode_scip(tool_name="scip-go", documents=[{
        "relative_path": "main.go", "language": "go",
        "symbols": [_sym(run_sym, 17, "Run")],
        "occurrences": [_occ([0, 5, 8], run_sym, 1, [0, 0, 0, 13])],
    }])

    def _fake_run(argv, *, cwd, **kw):
        out = Path(argv[argv.index("--out") + 1]) if "--out" in argv else cwd / "index.scip"
        out.write_bytes(scip_bytes)

    monkeypatch.setattr(scip_command, "run_command", _fake_run)
    adapter = ScipCommandAdapter("go")
    req1 = Request(
        repo, ("main.go",), work, {"command": ["scip-go", "--out", "{output}"], "inputs": ["go.mod"]},
    )
    assert adapter.version(req1) == "scip-go --out {output}"
    assert tuple(adapter.inputs(req1)) == ("go.mod",)
    assert [d.name for d in adapter.analyze(req1).definitions] == ["Run"]

    work2 = tmp_path / "work2"
    work2.mkdir()
    req2 = Request(repo, ("main.go",), work2, {"command": ["scip-go"], "output": "index.scip"})
    assert [d.name for d in adapter.analyze(req2).definitions] == ["Run"]
    assert not (repo / "index.scip").exists()
    with pytest.raises(ToolError, match="command"):
        adapter.version(Request(repo, (), work, {}))


@pytest.mark.parametrize(("text", "sep", "names"), [
    ("crate::config::LIMIT", RustLanguage, ["config"]),
    ("crate::{config::LIMIT, r#type, // note\n  Root}", RustLanguage, ["config", "r#type", "Root"]),
    ("crate::{tests::{a, *}, Root}", RustLanguage, ["tests", "Root"]),
    ("crate::{a, *}", RustLanguage, []), ("crate::*", RustLanguage, []), ("crate;", RustLanguage, []),
    ("pkg import (a as b,  # note\n  c)", PythonLanguage, ["a", "c"]),
    ("pkg import a, b\nc", PythonLanguage, ["a", "b"]), ("pkg import *", PythonLanguage, []),
    ("pkg.sub.run()", PythonLanguage, ["sub"]),
])
def test_names_that_follow_a_module_in_a_path(text: str, sep: type, names: list[str]) -> None:
    lines, start = text.encode().split(b"\n"), len(re.match(r"\w+", text)[0])
    got = _names_after(lines, 1, start, sep.path_sep)
    assert [re.match(rb"(?:r#)?\w+", lines[ln - 1][col:])[0].decode() for ln, col in got] == names


def test_path_segments_are_not_dependencies(tmp_path: Path) -> None:
    """`crate::config::LIMIT` 只依赖 config.rs 里的 LIMIT；整个引入、`self`、查不到的名字才算依赖模块本身。"""
    files = {
        "src/lib.rs": "pub mod config;\npub mod user;\n", "src/config.rs": "pub const LIMIT: u32 = 1;\n",
        "src/user.rs": "use crate::config::LIMIT;\nuse crate::config::*;\nuse crate::config::{self, LIMIT};\n"
                       "fn f() { crate::config::generated(); }\npub(in crate::config) fn g() {}\n",
    }
    write_tree(tmp_path, files)
    pkg = "rust-analyzer cargo demo 0.1.0 "
    root, config, user, limit = (f"{pkg}lib/{x}" for x in ("", "config/", "user/", "config/LIMIT."))
    symbols = {"crate": root, "config": config, "self": config, "LIMIT": limit}
    occs = [_occ([0, 0, 0], user, 1)]
    for ln, row in enumerate(files["src/user.rs"].splitlines()):
        occs += [_occ([ln, m.start(), m.end()], symbols[m[0]]) for m in re.finditer(r"\w+", row) if m[0] in symbols]
    (scip := tmp_path / "i.scip").write_bytes(_encode_scip(documents=[
        {"relative_path": "src/lib.rs", "position_encoding": 1, "occurrences": [_occ([0, 0, 0], root, 1)]},
        {"relative_path": "src/config.rs", "position_encoding": 1, "symbols": [_sym(limit, 8, "LIMIT")],
         "occurrences": [_occ([0, 0, 0], config, 1), _occ([0, 10, 15], limit, 1, [0, 0, 0, 25])]},
        {"relative_path": "src/user.rs", "position_encoding": 1, "occurrences": occs},
    ]))
    refs = read_scip(scip, tmp_path, RustLanguage()).references
    assert [(r.line, r.target) for r in refs if r.path == "src/user.rs"] == [
        (1, limit), (2, "src/config.rs"), (3, "src/config.rs"), (3, limit), (4, "src/config.rs"),
    ]


def test_files_and_imports_compiled_only_for_tests(tmp_path: Path) -> None:
    files = {
        "src/lib.rs": "#[cfg(test)]\nmod checks;\n#[cfg(test)]\nuse a::b;\nmod shared;\n",
        "src/checks/mod.rs": "mod deep;\n", "src/checks/deep.rs": "fn d() {}\n", "src/shared.rs": "fn s() {}\n",
    }
    write_tree(tmp_path, files)
    pkg = "rust-analyzer cargo demo 0.1.0 lib/"
    mods = {"src/lib.rs": "", "src/checks/mod.rs": "checks/", "src/checks/deep.rs": "checks/deep/", "src/shared.rs": "shared/"}
    uses = {"src/lib.rs": [_occ([1, 4, 10], f"{pkg}checks/"), _occ([4, 4, 10], f"{pkg}shared/")],
            "src/checks/mod.rs": [_occ([0, 4, 8], f"{pkg}checks/deep/")]}
    (scip := tmp_path / "i.scip").write_bytes(_encode_scip(documents=[
        {"relative_path": rel, "position_encoding": 1, "occurrences": [_occ([0, 0, 0], pkg + mod, 1), *uses.get(rel, ())]}
        for rel, mod in mods.items()
    ]))
    assert read_scip(scip, tmp_path, RustLanguage()).test_regions == {
        "src/lib.rs": [(1, 2), (3, 4)], "src/checks/mod.rs": [(1, 1)], "src/checks/deep.rs": [(1, 1)],
    }


@pytest.mark.parametrize(("item", "last"), [
    ("use a::{b,\n c};\nfn x() {}", 3), ("impl<T, U> X<T, U> {\n fn f() { \"}\"; }\n}\nfn x() {}", 4),
    ("{\n a();\n}\nb();", 4), ("let x = f(1,\n 2);\nb();", 3), ("thread_local! { static A: u8 = 1; }\nb();", 2),
    ("pub envs: Vec<u8>,\nb: u8,", 2), ("#[path = \"t.rs\"]\nmod t;\nmod u;", 3), ("fn t<A, B>(a: [u8; 2]) {\n}\nb();", 3),
])
def test_everything_under_cfg_test_is_test_code(item: str, last: int) -> None:
    for attr, end in (("#[cfg(test)]", last), ("#[cfg(all(unix, test))]", last), ("#[cfg(any(test, unix))]", 0)):
        got = (rust := RustLanguage()).test_statements(rust.scan_file(f"{attr}\n{item}\n".encode().split(b"\n")))
        assert got == ([(1, end)] if end else []), attr


def test_reexported_library_name_is_kept_as_written(tmp_path: Path) -> None:
    """Arc 定义在 alloc，代码里写的是 `std::sync::Arc`：两个名字都要有，按哪个写禁用规则都能生效。"""
    write_tree(tmp_path, {"src/lib.rs": (text := "use std::{sync::{Arc, Weak}, fs::File};\n")})
    std, alloc = "rust-analyzer cargo std 1.0 lib/", "rust-analyzer cargo alloc 1.0 lib/sync/"
    symbols = {"std": std, "sync": f"{std}sync/", "Arc": f"{alloc}Arc#", "Weak": f"{alloc}Weak#",
               "fs": f"{std}fs/", "File": f"{std}fs/File#"}
    (scip := tmp_path / "i.scip").write_bytes(_encode_scip(documents=[{
        "relative_path": "src/lib.rs", "position_encoding": 1,
        "occurrences": [_occ([0, m.start(), m.end()], symbols[m[0]]) for m in re.finditer(r"\w+", text) if m[0] in symbols],
    }]))
    assert [r.external for r in read_scip(scip, tmp_path, RustLanguage()).references] == [
        "std", "std::sync", "alloc::sync::Arc", "std::sync::Arc", "alloc::sync::Weak", "std::sync::Weak",
        "std::fs", "std::fs::File",
    ]
