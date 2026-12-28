"""Tests for `codekeel.program.process` and `codekeel.program.runner` (no external tools required)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from program_helpers import StubAdapter, make_exec, write_file, write_tree

from codekeel.program.adapter import Request, ToolError
from codekeel.program.process import find_tool, run_command
from codekeel.program.program import Blind, Definition, Program, Reference
from codekeel.program.runner import ToolRun, program_cache_file


def _sample_program(req: Request) -> Program:
    f = req.files[0]
    return Program(
        list(req.files),
        [Definition(f"def:{f}", f, "main", "function", (1, 0, 3, 1), "", "fn main()", "entry")],
        [Reference(f, 2, 4, "call", external="std::println", source=f"def:{f}")],
        [Blind(f, 2, "dyn_fn", "trait object")], test_regions={f: [(4, 8)]}, warnings=["sample warning"],
    )


def test_run_command_success_env_large_output_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CK_REMOVE_ME", "old")
    script = (
        "import os, sys; print(os.environ.get('CK_ADDED'), os.environ.get('CK_REMOVE_ME')); "
        "sys.stdout.write('x' * 100000); sys.stderr.write('warn\\n')"
    )
    res = run_command([sys.executable, "-c", script], env={"CK_ADDED": "ok", "CK_REMOVE_ME": None})
    assert res.stdout.startswith("ok None\n") and len(res.stdout) > 100000 and res.stderr.strip() == "warn"

    with pytest.raises(ToolError) as exc_fail:
        run_command(
            [sys.executable, "-c", "import sys; sys.stderr.write('l1\\nboom last\\n'); sys.exit(7)"],
            tool_name="demo-tool", install_hint="install demo",
        )
    msg = str(exc_fail.value)
    assert "\n" not in msg and all(tok in msg for tok in ("demo-tool", "退出码 7", "boom last", "install demo"))

    with pytest.raises(ToolError) as exc_miss:
        run_command(["/nonexistent/no-such-bin"], tool_name="demo-tool", install_hint="install demo")
    m2 = str(exc_miss.value)
    assert "\n" not in m2 and "demo-tool" in m2 and "install demo" in m2


def test_run_command_timeout_kills_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); time.sleep(30)"
    )
    with pytest.raises(ToolError, match="超时"):
        run_command([sys.executable, "-c", script], timeout_s=0.4, tool_name="hang-tool")
    if pid_file.exists():
        gc_pid, deadline, alive = int(pid_file.read_text("utf-8").strip()), time.monotonic() + 2.0, True
        while time.monotonic() < deadline:
            try:
                os.kill(gc_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        assert not alive, f"Grandchild PID {gc_pid} survived timeout!"


def test_find_tool_order_configured_cargo_and_node_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, home = tmp_path / "repo", tmp_path / "home"
    repo.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty_bin"))

    with pytest.raises(ToolError, match="不存在或不可执行"):
        find_tool("rust-analyzer", tmp_path / "no-such-bin")
    assert find_tool("rust-analyzer", custom := make_exec(tmp_path / "custom/my-ra")) == custom.resolve()
    cargo_ra = make_exec(home / ".cargo/bin/rust-analyzer")
    assert find_tool("rust-analyzer") == cargo_ra.resolve()
    local_scip = make_exec(repo / "node_modules/.bin/scip-python")
    assert find_tool("scip-python", repo_root=repo) == local_scip.resolve()


def test_tool_run_caching_roundtrip_and_invalidation(tmp_path: Path) -> None:
    repo, cache = tmp_path / "repo", tmp_path / "cache"
    toml = '[package]\nname = "a"\nversion = "0.1.0"\n'
    write_tree(repo, {"src/main.rs": "fn main() {}\n", "Cargo.toml": toml})
    adapter = StubAdapter(result=_sample_program, extra_inputs=("Cargo.toml",), write_scratch=True)
    r1 = ToolRun(adapter, repo, ["src/main.rs"], {}, cache)
    p1 = r1.program()
    assert adapter.analyze_calls == 1 and p1.tool == "fake-tool"
    assert p1.references[0].source == "def:src/main.rs" and p1.test_regions == {"src/main.rs": [(4, 8)]}
    assert adapter.last_work_dir is not None and not adapter.last_work_dir.exists()
    cache_file = program_cache_file(cache, "rust", r1.key)
    assert cache_file.is_file()
    r2 = ToolRun(adapter, repo, ["src/main.rs"], {}, cache)
    assert r2.key == r1.key and r2.program() == p1 and adapter.analyze_calls == 1
    opts, prev_key = {}, r2.key
    for expected_calls, mutate in (
        (2, lambda: write_file(repo, "src/main.rs", 'fn main() { println!("hi"); }\n')),
        (3, lambda: write_file(repo, "Cargo.toml", '[package]\nname = "a"\nversion = "0.2.0"\n')),
        (4, lambda: opts.update(features="all")),
        (5, lambda: setattr(adapter, "version_str", "2.0.0")),
    ):
        mutate()
        run = ToolRun(adapter, repo, ["src/main.rs"], opts, cache)
        assert run.key != prev_key and run.program() and adapter.analyze_calls == expected_calls
        prev_key = run.key
    program_cache_file(cache, "rust", prev_key).write_text("{corrupt", encoding="utf-8")
    ToolRun(adapter, repo, ["src/main.rs"], opts, cache).program()
    assert adapter.analyze_calls == 6


def test_tool_run_version_cache_and_binary_invalidation(tmp_path: Path) -> None:
    repo, cache = tmp_path / "repo", tmp_path / "cache"
    write_file(repo, "src/a.py", "x = 1\n")
    fake_bin = make_exec(tmp_path / "bin/fake-cli", "#!/bin/sh\necho 1.0\n")
    adapter = StubAdapter("fake-cli", "python", (".py",), result=_sample_program)
    opts = {"command": str(fake_bin)}

    r1 = ToolRun(adapter, repo, ["src/a.py"], opts, cache)
    r2 = ToolRun(adapter, repo, ["src/a.py"], opts, cache)
    assert (r1.version, r2.version, adapter.version_calls) == ("1.0.0", "1.0.0", 1) and r2.key == r1.key

    adapter.version_str = "2.0.0"
    fake_bin.write_text("#!/bin/sh\necho 2.0.0-updated\n", encoding="utf-8")
    r3 = ToolRun(adapter, repo, ["src/a.py"], opts, cache)
    assert r3.version == "2.0.0" and r3.key != r1.key and adapter.version_calls == 2


def test_tool_run_failures_mark_uncovered_and_never_cache(tmp_path: Path) -> None:
    repo, cache, files = tmp_path / "repo", tmp_path / "cache", ["src/lib.rs", "src/util.rs"]
    write_tree(repo, {
        "src/lib.rs": "pub fn f() {}\n", "src/util.rs": "pub fn g() {}\n",
    })
    r_ver = ToolRun(StubAdapter(fail_version=ToolError("rust-analyzer 未安装")), repo, files, {}, cache)
    p_ver = r_ver.program()
    assert "未安装" in r_ver.error and set(p_ver.uncovered) == set(files)
    assert not list((cache / "tools/rust").glob("*.json")) and not (repo / ".codekeel").exists()
    flaky = StubAdapter(result=_sample_program, fail_analyze=ToolError("rust-analyzer 崩溃：oom"))
    r_bad = ToolRun(flaky, repo, files, {}, cache)
    key_before, p_bad = r_bad.key, r_bad.program()
    assert r_bad.key == f"failed:{key_before}" and set(p_bad.uncovered) == set(files)
    assert "\n" not in p_bad.warnings[0] and not list((cache / "tools/rust").glob("*.json"))
    flaky.fail_analyze = None
    r_good = ToolRun(flaky, repo, files, {}, cache)
    p_good = r_good.program()
    assert p_good.uncovered == {} and len(p_good.definitions) == 1
    assert program_cache_file(cache, "rust", r_good.key).is_file()
