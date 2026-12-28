"""Program 视图回归测试：非 call 使用方、未分析文件去噪与工具失败提示及自动重试（无需外部工具）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from program_helpers import (
    TWO_LAYERS,
    StubAdapter,
    mount_adapters,
    sub,
    write_tree,
    write_yaml,
)

from codekeel.program.adapter import ToolError
from codekeel.program.program import Blind, Definition, Program, Reference
from codekeel.service import CodeKeelQueryService


def test_function_passed_as_value_and_const_users_shown_across_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(tmp_path, tools={"rust": "rust-analyzer"}, layers=TWO_LAYERS,
               subsystems={"base.event": sub(0, "领域", ["event"]), "app.ui": sub(1, "接口", ["ui"])})
    r, a, p = "event/redraw.rs", "ui/app.rs", "ui/picker.rs"
    write_tree(tmp_path, {
        r: "pub const MAX_FPS: u32 = 60;\npub fn request_redraw() {}\n",
        a: "pub fn tick() {}\npub fn boot() {}\n", p: "pub fn spawn() {}\npub fn render() {}\n",
    })
    prog = Program(
        [r, a, p],
        [Definition("km", r, "MAX_FPS", "const", (1, 0, 1, 28)),
         Definition("kr", r, "request_redraw", "function", (2, 0, 2, 26)),
         Definition("kt", a, "tick", "function", (1, 0, 1, 16)),
         Definition("kb", a, "boot", "function", (2, 0, 2, 16)),
         Definition("ks", p, "spawn", "function", (1, 0, 1, 17)),
         Definition("kn", p, "render", "function", (2, 0, 2, 18))],
        [Reference(a, 1, 10, "call", "kr"), Reference(a, 2, 10, "call", "ks"),
         Reference(p, 1, 10, "use", "kr"), Reference(p, 2, 10, "use", "kr"),
         Reference(a, 1, 12, "use", "km")],
    )
    mount_adapters(monkeypatch, {"rust": StubAdapter("rust-analyzer", "rust", (".rs",), result=prog)})
    svc = CodeKeelQueryService(tmp_path)

    l4_fn = svc.zoom(f"{r}::request_redraw")
    assert l4_fn.data["callers_total"] == 3 and {c["src"] for c in l4_fn.data["callers"]} == {
        f"{a}::tick", f"{p}::spawn", f"{p}::render",
    }
    tick_ln = next(ln for ln in l4_fn.text.splitlines() if f"{a}:1" in ln)
    picker_ln = next(ln for ln in l4_fn.text.splitlines() if f"{p}:1" in ln)
    assert "(call)" not in tick_ln and "(use_type)" not in tick_ln and "(use_type)" in picker_ln
    assert l4_fn.data["impact"]["signature_change"]["call_site_count"] == 3

    tr_fn = svc.trace(f"{r}::request_redraw", direction="in", depth=2)
    assert {(h["neighbor"], h["kind"]) for h in tr_fn.data["in_hops"] if h["depth"] == 1} == {
        (f"{a}::tick", "call"), (f"{p}::spawn", "use_type"), (f"{p}::render", "use_type"),
    }
    assert any(h["neighbor"] == f"{a}::boot" for h in tr_fn.data["in_hops"] if h["depth"] == 2)

    l4_c = svc.zoom(f"{r}::MAX_FPS")
    assert l4_c.data["callers_total"] == 1 and "(use_type)" in l4_c.text
    assert l4_c.data["impact"]["signature_change"]["call_site_count"] == 1
    in_c = svc.trace(f"{r}::MAX_FPS", direction="in", depth=1).data["in_hops"]
    assert [(h["neighbor"], h["kind"]) for h in in_c] == [(f"{a}::tick", "use_type")]


def test_value_use_and_import_type_edges_are_handled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(tmp_path, tools={"rust": "rust-analyzer"})
    write_tree(tmp_path, {
        "src/a.rs": "pub fn parse() {}\npub struct Cfg {}\n",
        "src/b.rs": "pub fn run() {}\n",
    })
    prog = Program(
        ["src/a.rs", "src/b.rs"],
        [Definition("p", "src/a.rs", "parse", "function", (1, 0, 1, 17)),
         Definition("c", "src/a.rs", "Cfg", "class", (2, 0, 2, 17)),
         Definition("r", "src/b.rs", "run", "function", (1, 0, 1, 15))],
    )
    mount_adapters(monkeypatch, {"rust": StubAdapter("rust-analyzer", "rust", (".rs",), result=prog)})
    db = tmp_path / ".codekeel/cache/index.db"
    CodeKeelQueryService(tmp_path, db_path=db).zoom(level=0)

    ins = "INSERT INTO edges(src, dst, kind, confidence, path, line, via) VALUES (?, ?, ?, ?, ?, ?, ?)"
    with sqlite3.connect(str(db)) as conn:
        conn.executemany(ins, [
            ("src/b.rs::run", "src/a.rs::parse", "use_type", "确定", "src/b.rs", 1, "rust-analyzer"),
            ("src/b.rs", "src/a.rs::Cfg", "import_type", "确定", "src/b.rs", 1, "rust-analyzer"),
        ])

    svc = CodeKeelQueryService(tmp_path, db_path=db, readonly_index=True)
    l4_p = svc.zoom("src/a.rs::parse")
    assert l4_p.data["callers_total"] == 1 and "(use_type)" in l4_p.text
    assert svc.trace("src/a.rs::parse", direction="in", depth=1).data["in_hops"][0]["kind"] == "use_type"
    assert "(import_type)" in svc.zoom("src/a.rs::Cfg").text
    with sqlite3.connect(str(db)) as conn:
        conn.execute(ins, ("src/b.rs::run", "src/a.rs::Cfg", "use_type", "确定", "src/b.rs", 1, "ra"))
    out_hops = svc.trace("src/b.rs::run", direction="out", depth=1).data["out_hops"]
    assert [(h["neighbor"], h["kind"]) for h in out_hops] == [("src/a.rs::parse", "use_type")]


def test_unanalyzed_files_and_blind_same_language_scoped_once_per_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(tmp_path, tools={"rust": "rust-analyzer"}, layers=TWO_LAYERS, subsystems={
        "py.core": sub(0, "领域", ["py_core"]), "rs.core": sub(0, "领域", ["rs_core"]),
        "rs.app": sub(1, "接口", ["rs_app"]),
    })
    lib, eng, main = "rs_core/lib.rs", "rs_core/engine.rs", "rs_app/main.rs"
    write_tree(tmp_path, {
        "py_core/__init__.py": "", "py_core/worker.py": "def run() -> int:\n    return 1\n",
        lib: "pub fn quiet() {}\npub fn active() {}\npub(crate) fn ip() {}\nfn priv_r() {}\n",
        eng: "fn priv_h() {}\npub fn outer() {\n    fn local_s() {}\n}\n",
        "rs_core/win_sub.rs": "", main: "pub fn entry() {}\n",
        **{f"rs_app/win_{i}.rs": "" for i in range(1, 5)},
    })
    def _fn(k: str, p: str, n: str, ln: int, sig: str = "", owner: str = "", pub: bool = True) -> Definition:
        return Definition(k, p, n, "function", (ln, 0, ln, 18), owner, sig, is_public=pub)

    unc_paths = ("rs_core/win_sub.rs", *(f"rs_app/win_{i}.rs" for i in range(1, 5)))
    rust_prog = Program(
        [lib, eng, main],
        [_fn("kq", lib, "quiet", 1, "pub fn quiet()"), _fn("ka", lib, "active", 2, "pub fn active()"),
         _fn("ki", lib, "ip", 3, "pub(crate) fn ip()", pub=False),
         _fn("kr", lib, "priv_r", 4, "fn priv_r()", pub=False),
         _fn("kh", eng, "priv_h", 1, "fn priv_h()", pub=False),
         Definition("ko", eng, "outer", "function", (2, 0, 4, 1), "", "pub fn outer()"),
         _fn("kl", eng, "local_s", 3, owner="outer", pub=False), _fn("ke", main, "entry", 1)],
        [Reference(main, 1, 10, "call", "ka")],
        [Blind(main, 1, "dyn.run", "动态分派"), Blind(main, 1, "h.quiet", "动态分派")],
        dict.fromkeys(unc_paths, "Windows 专用"),
    )
    mount_adapters(monkeypatch, {"rust": StubAdapter("rust-analyzer", "rust", (".rs",), result=rust_prog)})
    svc = CodeKeelQueryService(tmp_path)

    py_l4 = svc.zoom("py_core/worker.py::run")
    assert "未分析" not in py_l4.text and py_l4.data["impact"]["unresolved"]["count"] == 0
    assert py_l4.data["impact"]["severity"] == "小" and "未分析" not in svc.zoom("py.core", level=2).text
    assert "未分析" not in svc.zoom("py_core/worker.py", level=3).text

    rs_q, rs_a = svc.zoom(f"{lib}::quiet"), svc.zoom(f"{lib}::active")
    assert rs_q.text.count("未分析") == 1 and "调用方 0\n  无\n" not in rs_q.text and "h.quiet" in rs_q.text
    assert rs_q.data["impact"]["severity"] == "中" and rs_a.data["impact"]["severity"] == "中"
    assert rs_a.text.count("未分析") == 1 and "盲区" not in rs_a.text

    assert svc.zoom(f"{eng}::priv_h").data["impact"]["uncovered_files"] == []
    assert svc.zoom(f"{eng}::outer.local_s").data["impact"]["uncovered_files"] == []
    priv_unc = [u["path"] for u in svc.zoom(f"{lib}::priv_r").data["impact"]["uncovered_files"]]
    assert priv_unc == ["rs_core/win_sub.rs"]
    assert len(svc.zoom(f"{lib}::ip").data["impact"]["uncovered_files"]) == 5
    assert "可能含使用方" not in svc.zoom("rs.core", level=2).text
    assert "同语言另有 1 个文件未分析" in svc.zoom("rs.app", level=2).text
    assert "未分析" not in svc.zoom(lib, level=3).text and svc.zoom(eng, level=3).text.count("未分析") == 1
    tr_in = svc.trace(f"{lib}::quiet", direction="in", depth=1)
    assert "未分析：" in tr_in.text and "解析失败：rs_app/win_1.rs" not in tr_in.text
    assert any(u["called_name"] == "h.quiet" for u in tr_in.data["blind_spots"]["unresolved"])
    assert svc.trace(f"{lib}::quiet", direction="out", depth=1).data["blind_spots"]["parse_errors"] == []
    l0 = svc.zoom(level=0).text
    assert "win_sub.rs" in l0 and not l0.splitlines()[0].startswith("警告：")


def test_visibility_and_test_scope_for_ts_go_and_test_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(tmp_path, tools={"typescript": "scip", "go": {"use": "scip", "extensions": [".go"]}},
               layers={0: {"name": "core", "forbid": []}},
               subsystems={"ts.core": sub(0, "领域", ["ts"]), "go.core": sub(0, "领域", ["go"])})
    write_tree(tmp_path, {
        "ts/a.ts": "function localOnly() {}\nexport function pubFn() {}\n", "ts/other.ts": "",
        "ts/tests/h.test.ts": "export function mk() {}\n", "ts/tests/bad.test.ts": "",
        "go/pkg/a.go": "package pkg\nfunc helper() {}\n", "go/pkg/b.go": "", "go/other/c.go": "",
    })
    mount_adapters(monkeypatch, {
        "typescript": StubAdapter("scip", "typescript", (".ts",), result=Program(
            ["ts/a.ts", "ts/tests/h.test.ts"],
            [Definition("t1", "ts/a.ts", "localOnly", "function", (1, 0, 1, 23), is_public=False),
             Definition("t2", "ts/a.ts", "pubFn", "function", (2, 0, 2, 26), is_public=True),
             Definition("t3", "ts/tests/h.test.ts", "mk", "function", (1, 0, 1, 23), is_test=True)],
            uncovered={"ts/other.ts": "未配置", "ts/tests/bad.test.ts": "未配置"},
        )),
        "go": StubAdapter("scip", "go", (".go",), result=Program(
            ["go/pkg/a.go"],
            [Definition("g1", "go/pkg/a.go", "helper", "function", (2, 0, 2, 16), is_public=False)],
            uncovered={"go/pkg/b.go": "未配置", "go/other/c.go": "未配置"},
        )),
    })
    svc = CodeKeelQueryService(tmp_path)
    unc = lambda nid: [u["path"] for u in svc.zoom(nid).data["impact"]["uncovered_files"]]
    assert unc("ts/a.ts::localOnly") == [] and len(unc("ts/a.ts::pubFn")) == 2
    assert unc("ts/tests/h.test.ts::mk") == ["ts/tests/bad.test.ts"]
    assert unc("go/pkg/a.go::helper") == ["go/pkg/b.go"]


def test_complete_tool_failure_is_first_line_of_check_orient_and_zoom(tmp_path: Path) -> None:
    write_yaml(
        tmp_path, tools={"rust": {"use": "rust-analyzer", "command": "/nonexistent/codekeel-missing-ra"}},
        layers={0: {"name": "core", "forbid": []}}, subsystems={"core": sub(0, "领域", ["src"])},
    )
    write_tree(tmp_path, {"src/lib.rs": "pub fn greet() {}\n", "src/util.rs": "pub fn help() {}\n"})
    svc = CodeKeelQueryService(tmp_path)
    chk, code = svc.check()
    zoom_l0 = svc.zoom(level=0)
    need = ("rust", "rust-analyzer", "2 个文件未分析", "/nonexistent/codekeel-missing-ra", "请检查")
    assert code == 1
    for res in (chk, svc.orient("greet"), svc.orient("src/lib.rs"), zoom_l0, svc.zoom("core", level=2)):
        first = res.text.splitlines()[0]
        assert first.startswith("警告：") and all(tok in first for tok in need)
    ro = CodeKeelQueryService(tmp_path, readonly_index=True)
    assert ro.zoom(level=0).text.splitlines()[0] == zoom_l0.text.splitlines()[0]
    (tmp_path / "src/lib.rs").write_text("pub fn greet() { /* edited */ }\n", encoding="utf-8")
    stale = ro.zoom(level=0).text.splitlines()
    assert stale[0] == zoom_l0.text.splitlines()[0] and stale[1].startswith("警告：索引有 1 个文件过期")


def test_analyze_failure_hint_and_retry_without_file_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_yaml(
        tmp_path, tools={"cpp": "clang"},
        layers={0: {"name": "core", "forbid": []}}, subsystems={"core": sub(0, "领域", ["src"])},
    )
    write_tree(tmp_path, {"src/a.cpp": "int f() { return 1; }\n"})
    good_prog = Program(
        ["src/a.cpp"], [Definition("k_f", "src/a.cpp", "f", "function", (1, 0, 1, 21), "", "int f()")]
    )
    stub = StubAdapter(
        "clang", "cpp", (".cpp",), result=good_prog, fail_analyze=ToolError("compile_commands.json missing")
    )
    mount_adapters(monkeypatch, {"cpp": stub})
    svc = CodeKeelQueryService(tmp_path)

    chk, code = svc.check()
    line1 = chk.text.splitlines()[0]
    assert code == 1 and line1.startswith("警告：cpp 分析工具（clang）失败")
    assert "compile_commands.json missing" in line1 and "codekeel adapter-check cpp" in line1
    assert svc.orient("f").text.splitlines()[0] == line1

    # 工具恢复后，不改动任何源码文件，下一次查询应自动重试并展示正常结果。
    stub.fail_analyze = None
    calls_before = stub.analyze_calls
    card = svc.zoom("src/a.cpp::f")
    assert stub.analyze_calls == calls_before + 1
    assert not card.text.splitlines()[0].startswith("警告：") and card.data["id"] == "src/a.cpp::f"
    assert not svc.zoom(level=0).text.splitlines()[0].startswith("警告：")
