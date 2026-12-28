"""Regression tests for defects found during the f_review audit (no external tools required)."""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codekeel.config import ConfigError, parse_config_dict
from codekeel.index.builder import IndexBuilder
from codekeel.program import compile_commands as cc
from codekeel.program import registry as reg_mod
from codekeel.program.adapter import Request, ToolError
from codekeel.program.clang import TuResult, _safe_text, _TuReader, merge_tu_results
from codekeel.program.process import find_tool, run_command
from codekeel.program.program import Definition, Program, Reference
from codekeel.program.runner import (
    ToolRun,
    _load_program,
    _write_json,
    program_cache_file,
)
from codekeel.program.verify import _snapshot, verify_program
from codekeel.repos import RepoRegistry, api_check
from codekeel.service import CodeKeelQueryService


class _SimpleAdapter:
    def __init__(
        self,
        lang: str = "toy",
        *,
        name: str = "toy-tool",
        extensions: tuple[str, ...] = (".toy",),
        fail_in: str = "",
        uncovered_all: bool = False,
    ) -> None:
        self.lang, self.name, self.extensions = lang, name, extensions
        self.fail_in, self.uncovered_all = fail_in, uncovered_all

    def version(self, request: Request) -> str:
        if self.fail_in == "version":
            raise RuntimeError("boom in version")
        return "1.0.0"

    def inputs(self, request: Request) -> Iterable[str]:
        if self.fail_in == "inputs":
            raise RuntimeError("boom in inputs")
        return ()

    def analyze(self, request: Request) -> Program:
        if self.fail_in == "analyze":
            raise RuntimeError("boom in analyze")
        if self.uncovered_all:
            return Program(
                files=list(request.files),
                uncovered=dict.fromkeys(request.files, "tool failed"),
                warnings=["tool failed"],
            )
        return Program(
            files=list(request.files),
            definitions=[
                Definition(f"k:{f}", f, "fn_ok", "function", (1, 0, 1, 5))
                for f in request.files
            ],
        )


def _patch_adapter(monkeypatch: pytest.MonkeyPatch, name: str, factory: Any) -> None:
    orig_load, orig_avail = reg_mod.load_adapter, reg_mod.available_tool_names
    monkeypatch.setattr(reg_mod, "load_adapter", lambda n, lg: factory(lg) if n == name else orig_load(n, lg))
    monkeypatch.setattr(reg_mod, "available_tool_names", lambda: tuple(sorted({*orig_avail(), name})))


def test_readonly_repo_tool_run_no_false_staleness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src/a.toy").write_text("fn_ok\n", encoding="utf-8")
    (repo / "codekeel.yaml").write_text(
        "schema: codekeel.v2\ntools:\n  toy:\n    use: toy-tool\n    extensions: ['.toy']\n",
        encoding="utf-8",
    )
    _patch_adapter(monkeypatch, "toy-tool", lambda lg: _SimpleAdapter(lg))
    CodeKeelQueryService(repo).orient("fn_ok")

    try:
        for dp, _, fns in os.walk(repo, topdown=False):
            for fn in fns:
                os.chmod(Path(dp) / fn, 0o444)
            os.chmod(dp, 0o555)
        res = CodeKeelQueryService(repo, readonly_index=True).orient("fn_ok")
        assert res.data["stale_count"] == 0 and res.data["stale_warning"] is None
    finally:
        for dp, _, fns in os.walk(repo):
            os.chmod(dp, 0o755)
            for fn in fns:
                os.chmod(Path(dp) / fn, 0o644)


def test_write_json_thread_safe(tmp_path: Path) -> None:
    target = tmp_path / "shared.json"
    errors: list[Exception] = []

    def _writer(tid: int) -> None:
        for i in range(40):
            try:
                _write_json(target, {"tid": tid, "i": i})
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_writer, range(6)))
    assert errors == []
    assert isinstance(json.loads(target.read_text("utf-8")), dict)


def test_damaged_cache_and_corrupt_versions_heal(tmp_path: Path) -> None:
    repo, cache = tmp_path / "repo", tmp_path / "cache"
    (repo / "src").mkdir(parents=True)
    (repo / "src/a.toy").write_text("fn_ok\n", encoding="utf-8")
    fake_bin = tmp_path / "toy-tool"
    fake_bin.write_text("#!/bin/sh\necho 1.0.0\n", encoding="utf-8")
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

    adapter = _SimpleAdapter()
    opts = {"command": str(fake_bin)}
    run = ToolRun(adapter, repo, ["src/a.toy"], opts, cache)
    run.program()
    cache_file = program_cache_file(cache, "toy", run.key)
    orig = json.loads(cache_file.read_text("utf-8"))

    for bad in (
        b"{bad",
        b"null",
        b"[]",
        b"123",
        b"\xff\xfe",
        json.dumps({**orig, "test_regions": None}).encode(),
        json.dumps({k: v for k, v in orig.items() if k != "files"}).encode(),
    ):
        cache_file.write_bytes(bad)
        assert _load_program(cache_file, run.key) is None

    vf = cache / "tools/versions.json"
    vf.write_text("{corrupt", encoding="utf-8")
    ToolRun(adapter, repo, ["src/a.toy"], opts, cache)
    healed = json.loads(vf.read_text("utf-8"))
    assert healed["toy:toy-tool"][1] == "1.0.0"


def test_unexpected_adapter_exception_degrades_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src/ok.py").write_text("def py_ok():\n    return 1\n", encoding="utf-8")
    (repo / "src/a.toy").write_text("x\n", encoding="utf-8")
    (repo / "codekeel.yaml").write_text(
        "schema: codekeel.v2\ntools:\n  python: builtin\n  toy:\n    use: crash-tool\n    extensions: ['.toy']\n",
        encoding="utf-8",
    )
    for where in ("version", "inputs", "analyze"):
        _patch_adapter(monkeypatch, "crash-tool", lambda lg, w=where: _SimpleAdapter(lg, name="crash-tool", fail_in=w))
        res = CodeKeelQueryService(repo).orient("py_ok")
        assert "py_ok" in res.text
        assert res.data["stale_warning"] and f"boom in {where}" in res.data["stale_warning"]

    class _BadInit:
        name = "bad-init"
        def __init__(self, lang: str) -> None:
            raise RuntimeError("boom in init")

    class _EP:
        name, value = "bad-init", "x:BadInit"
        def load(self) -> Any:
            return _BadInit

    monkeypatch.setattr(reg_mod.metadata, "entry_points", lambda **_: [_EP()])
    with pytest.raises(ToolError, match="boom in init"):
        reg_mod.load_adapter("bad-init", "toy")


def test_overlapping_tool_extensions_no_sqlite_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src/shared.h").write_text("int shared();\n", encoding="utf-8")
    (repo / "src/a.c").write_text("int a();\n", encoding="utf-8")
    (repo / "src/b.cpp").write_text("int b();\n", encoding="utf-8")
    (repo / "codekeel.yaml").write_text(
        "schema: codekeel.v2\ntools:\n"
        "  c:\n    use: dual\n    extensions: ['.c', '.h']\n"
        "  cpp:\n    use: dual\n    extensions: ['.cpp', '.h']\n",
        encoding="utf-8",
    )
    _patch_adapter(
        monkeypatch, "dual",
        lambda lg: _SimpleAdapter(lg, name="dual", uncovered_all=(lg == "c")),
    )
    res = IndexBuilder(repo).build()
    assert res.files_total == 3


def test_non_utf8_lines_and_cpp_operators_in_verify(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    ln1 = b"/* caf\xe9 */ int foo() { return 1; }"
    ln2 = b'int main() { const char *s = "caf\xe9"; return foo(); }'
    (tmp_path / "src/latin.cpp").write_bytes(ln1 + b"\n" + ln2 + b"\n")
    (tmp_path / "src/utf8.cpp").write_text("/* 中文 */ int bar() {}\n", encoding="utf-8")
    (tmp_path / "src/op.cpp").write_text(
        "struct S { bool operator ==(S) const; bool operator <(S) const; int operator ()() const; };\n",
        encoding="utf-8",
    )
    prog = Program(
        files=["src/latin.cpp", "src/op.cpp"],
        definitions=[
            Definition("d1", "src/latin.cpp", "foo", "function", (1, ln1.index(b"int"), 1, len(ln1))),
            Definition("d2", "src/latin.cpp", "main", "function", (2, 0, 2, len(ln2))),
            Definition("d3", "src/op.cpp", "operator==", "method", (1, 11, 1, 37)),
            Definition("d4", "src/op.cpp", "operator<", "method", (1, 38, 1, 63)),
            Definition("d5", "src/op.cpp", "operator()", "method", (1, 64, 1, 88)),
        ],
        references=[Reference("src/latin.cpp", 2, ln2.index(b"foo"), "call", target="d1")],
    )
    assert verify_program(prog, repo_root=tmp_path) == []

    # 合法 UTF-8 行切在多字节字符内部仍必须报错
    bad_utf8_cut = Program(
        files=["src/utf8.cpp"],
        definitions=[Definition("b1", "src/utf8.cpp", "bar", "function", (1, 4, 1, 20))],
    )
    assert any(p.check == "span_in_file" for p in verify_program(bad_utf8_cut, repo_root=tmp_path))

    # 仓库内有不可读文件时 _snapshot 不应抛 PermissionError
    unreadable = tmp_path / "src/secret.txt"
    unreadable.write_text("x", encoding="utf-8")
    os.chmod(unreadable, 0o000)
    try:
        snap = _snapshot(tmp_path)
        assert "src/secret.txt" in snap
    finally:
        os.chmod(unreadable, 0o644)


def test_clang_empty_test_file_safe_text_and_windows_paths(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_empty.cpp").write_bytes(b"")
    prog = merge_tu_results(
        ["tests/test_empty.cpp"],
        [TuResult({"tests/test_empty.cpp"}, [], [], [], [], ["parse failed"])],
    )
    assert prog.test_regions == {}
    assert prog.warnings == ["parse failed"]
    assert verify_program(prog, repo_root=tmp_path) == []

    class _BadDecode:
        @property
        def raw_comment(self) -> str:
            raise UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "invalid")

    assert _safe_text(_BadDecode(), "raw_comment") == ""

    reader = _TuReader(None, "C:/Users/dev/repo/", frozenset({"src/a.cpp"}))
    assert reader._to_rel("C:\\Users\\dev\\repo\\src\\a.cpp") == "src/a.cpp"


def test_compile_commands_fallback_dir_msvc_quotes_and_bad_quotes(tmp_path: Path) -> None:
    (tmp_path / "build").mkdir()
    (tmp_path / "include").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.cpp").write_text("int f() { return 1; }\n", encoding="utf-8")

    units = cc.build_compile_units(
        [{"command": "clang++ -I../include -c ../src/a.cpp", "file": "../src/a.cpp"}],
        tmp_path / "build", tmp_path, frozenset({"src/a.cpp"}),
    )
    assert units and f"-I{(tmp_path / 'include').resolve()}" in units[0][2]

    msvc = cc.normalize_compile_flags({
        "directory": str(tmp_path / "build"),
        "command": 'cl.exe /I"C:\\Program Files\\inc" /I "rel inc" /D "FOO=1" /std:c++latest /c a.cpp',
        "file": "a.cpp",
    })
    assert "-IC:\\Program Files\\inc" in msvc
    assert f"-I{(tmp_path / 'build/rel inc').resolve()}" in msvc
    assert "-DFOO=1" in msvc and "-std=c++23" in msvc

    with pytest.raises(ToolError, match="语法错误"):
        cc.normalize_compile_flags({"directory": str(tmp_path), "command": 'clang++ -D"unclosed -c a.cpp'})


def test_serve_api_check_exposes_tool_errors_and_stale_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src/a.toy").write_text("x\n", encoding="utf-8")
    (repo / "codekeel.yaml").write_text(
        "schema: codekeel.v2\nthesis: demo\nlayers:\n  0:\n    name: core\n"
        "zones:\n  app:\n    name: App\nsubsystems:\n  core:\n    zone: app\n    layer: 0\n"
        "    role: 领域\n    paths: ['src']\ntools:\n  toy:\n    use: fail-tool\n    extensions: ['.toy']\n",
        encoding="utf-8",
    )
    _patch_adapter(monkeypatch, "fail-tool", lambda lg: _SimpleAdapter(lg, name="fail-tool", fail_in="analyze"))
    reg = RepoRegistry.from_single_dir(repo, name="demo")
    res = api_check(reg, "demo")
    assert res["ok"] is False and res["summary"]["errors"] == 0
    assert len(res["tool_errors"]) == 1 and "boom in analyze" in res["tool_errors"][0]["reason"]
    assert res["stale_warning"] and "fail-tool" in res["stale_warning"]


def test_config_rejects_path_traversal_tool_lang() -> None:
    for bad_lang in ("../evil", "a/b", "a\\b", "a b"):
        with pytest.raises(ConfigError):
            parse_config_dict({"schema": "codekeel.v2", "tools": {bad_lang: "scip"}})


def test_process_windows_branch_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, repo = tmp_path / "home", tmp_path / "repo"
    exe = home / ".cargo/bin/demo-bin.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("bin", encoding="utf-8")
    exe.chmod(0o755)
    repo.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    # 只在被测模块里假装是 Windows：改全局的 os.name 会让 pathlib 也跟着变（Python 3.11 直接崩溃）。
    monkeypatch.setattr("codekeel.program.process.os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    assert find_tool("demo-bin", repo_root=repo) == exe.resolve()
    with pytest.raises(ToolError, match="超时"):
        run_command([sys.executable, "-c", "import time; time.sleep(5)"], timeout_s=0.1, tool_name="win-sim")
