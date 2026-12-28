"""Tests for `tools:` config, `program/registry.py`, `program/verify.py`, and `adapter-check`."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from collections.abc import Iterable
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest
from program_helpers import (
    SRC_DIR,
    StubAdapter,
    run_cli,
    stage_plugin,
    write_file,
    write_tree,
    write_yaml,
)

from codekeel.config import (
    ConfigError,
    ToolConfig,
    auto_partition_config,
    discover_files_by_extensions,
    load_config,
    parse_config_dict,
)
from codekeel.program.adapter import Request, ToolError
from codekeel.program.program import Blind, Definition, Program, Reference
from codekeel.program.registry import (
    ENTRY_POINT_GROUP,
    UnknownToolError,
    adapter_extensions,
    available_tool_names,
    list_adapters,
    load_adapter,
    prepare_tools,
)
from codekeel.program.verify import check_adapter, render_report, verify_program


def test_config_isolation_defaults_and_validation(tmp_path: Path) -> None:
    code = (
        f"import sys; sys.path.insert(0, {SRC_DIR!r}); import codekeel.config; "
        "assert not any(m == 'codekeel.program' or m.startswith('codekeel.program.') for m in sys.modules)"
    )
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, check=False).returncode == 0

    cfg = parse_config_dict({"schema": "codekeel.v2"})
    assert cfg.tools == {
        "rust": ToolConfig("rust-analyzer"), "python": ToolConfig("builtin"),
        "cpp": ToolConfig("builtin"), "typescript": ToolConfig("builtin"),
    }
    write_file(tmp_path, "src/a.py", "def f(): return 1\n")
    assert auto_partition_config(tmp_path).tools == cfg.tools

    rich = parse_config_dict({
        "schema": "codekeel.v2", "adapters": {"scip": ["indexes/app.scip"], "tach": True},
        "tools": {
            "python": "pyright",
            "go": {"use": "scip", "command": ["scip-go"], "output": "index.scip", "extensions": ["go"]},
        },
    })
    assert rich.adapters.scip == ("indexes/app.scip",) and rich.tools["python"] == ToolConfig("pyright")
    assert rich.tools["go"] == ToolConfig(
        "scip", {"command": ["scip-go"], "output": "index.scip", "extensions": [".go"]}
    )
    for bad_tools in (
        ["rust"], {"go": {"command": ["scip-go"]}},
        {"go": {"use": "scip", "extensions": []}}, {"go": {"use": "scip", "extensions": ["a/b"]}},
    ):
        with pytest.raises(ConfigError):
            parse_config_dict({"schema": "codekeel.v2", "tools": bad_tools})

    bad_cfg = parse_config_dict({"schema": "codekeel.v2", "tools": {"rust": "no-such-tool"}})
    with pytest.raises(UnknownToolError) as exc_info:
        prepare_tools(tmp_path, bad_cfg, tmp_path / "cache")
    msg = str(exc_info.value)
    assert all(t in msg for t in ("no-such-tool", "builtin", "clang", "pyright", "rust-analyzer", "scip"))


def test_file_discovery_for_tool_vs_builtin(tmp_path: Path) -> None:
    write_tree(tmp_path, {
        "src/lib.rs": "pub mod build;\n", "src/build/mod.rs": "pub fn ok() {}\n",
        "build/gen.rs": "pub fn skip() {}\n", "sub/build/CMakeCache.txt": "# cmake\n",
        "sub/build/gen.rs": "pub fn skip() {}\n", "target/debug/gen.rs": "pub fn skip() {}\n",
        "custom_cache/CACHEDIR.TAG": "Signature: 8a477f597d28d172789f06886806bc55\n",
        "custom_cache/gen.rs": "pub fn skip() {}\n",
    })
    # 外部工具保留非 CMake 的 src/build/ 并跳过 target/ 与 CACHEDIR.TAG；builtin 保持作者原规则。
    assert discover_files_by_extensions(tmp_path, (".rs",), for_tool=True) == [
        "src/build/mod.rs", "src/lib.rs",
    ]
    got_builtin = discover_files_by_extensions(tmp_path, (".rs",))
    assert got_builtin == ["custom_cache/gen.rs", "src/lib.rs", "target/debug/gen.rs"]


def test_registry_lazy_loading_class_rules_and_extensions(monkeypatch: pytest.MonkeyPatch) -> None:
    load_calls: list[str] = []

    class _Single:
        name, lang, extensions = "single", "toy", (".toy",)
        def version(self, req: Request) -> str: return "1"
        def inputs(self, req: Request) -> Iterable[str]: return ()
        def analyze(self, req: Request) -> Program: return Program()

    class _Multi(_Single):
        name, lang, extensions = "multi", "", ()
        def __init__(self, lang: str) -> None: self.lang = lang

    class _EP:
        def __init__(self, name: str, value: str, obj: Any) -> None:
            self.name, self.value, self._obj = name, value, obj
        def load(self) -> Any:
            load_calls.append(self.name)
            return self._obj

    eps = [
        _EP("single", "s:Single", _Single), _EP("multi", "m:Multi", _Multi),
        _EP("never", "n:Never", lambda: (_ for _ in ()).throw(AssertionError("should not load"))),
        _EP("bad-inst", "b:INST", _Single()),
    ]
    monkeypatch.setattr(
        metadata, "entry_points", lambda *, group=None: eps if group == ENTRY_POINT_GROUP else []
    )
    assert "single" in list_adapters() and "multi" in available_tool_names() and load_calls == []
    assert load_adapter("single", "toy").name == "single" and load_calls == ["single"]
    assert load_adapter("multi", "zig").lang == "zig"
    for name, lang, err_cls, pat in (
        ("single", "python", ToolError, "只支持语言 'toy'"),
        ("bad-inst", "toy", ToolError, "必须指向适配器类"),
        ("missing-tool", "rust", UnknownToolError, "rust-analyzer"),
    ):
        with pytest.raises(err_cls, match=pat):
            load_adapter(name, lang)
    assert adapter_extensions(_Single(), lang="toy") == (".toy",)
    assert adapter_extensions(_Single(), lang="toy", options={"extensions": [".t2"]}) == (".t2",)
    assert adapter_extensions(_Multi("go"), lang="go", options={"extensions": ["go"]}) == (".go",)
    with pytest.raises(ToolError, match="extensions"):
        adapter_extensions(_Multi("go"), lang="go")


def test_verify_program_valid_and_contract_violations(tmp_path: Path) -> None:
    b_src = "from a import helper as alias_fn\nimport a\n# 中文前缀\nmsg = '中文'; alias_fn(); a.helper()\n"
    write_tree(tmp_path, {
        "a.py": "def helper():\n    return 1\n", "b.py": b_src,
        "c.py": "def foobar():\n    # 中文\n    return helper()\n",
    })
    line4 = b_src.splitlines()[3]
    alias_col = len(line4[: line4.index("alias_fn")].encode("utf-8"))
    mod_col = len(line4[: line4.index("a.helper")].encode("utf-8"))
    valid = Program(
        ["a.py", "b.py"], [Definition("a::helper", "a.py", "helper", "function", (1, 0, 2, 12))],
        [Reference("b.py", 2, 7, "import_type", "a.py"),
         Reference("b.py", 4, alias_col, "call", "a::helper", source="a::helper"),
         Reference("b.py", 4, mod_col, "use", "a.py")],
        [Blind("b.py", 4, "dyn", "动态调用")], {"gen.py": "生成代码"}, {"a.py": [(1, 2)]},
    )
    assert verify_program(valid, repo_root=tmp_path) == []

    bad = Program(
        ["/abs.py", "missing.py", "c.py"],
        [Definition("k1", "c.py", "foo", "bogus", (1, 0, 1, 13)),
         Definition("k1", "c.py", "foobar", "function", (2, 7, 2, 9)),
         Definition("", "c.py", "foobar", "function", (3, 5, 3, 5)),
         Definition("k_gen", "c.py", "foobar<T>", "function", (1, 0, 1, 13)),
         Definition("k_anon", "c.py", "(unnamed)", "type", (1, 0, 1, 13)),
         Definition("ok", "c.py", "foobar", "function", (1, 0, 3, 19))],
        [Reference("c.py", 3, 11, "bogus"), Reference("c.py", 3, 11, "call", "ok", "ext.fn"),
         Reference("c.py", 3, 11, "call", "no-key", source="no-src"),
         Reference("c.py", 3, 12, "call", "ok"), Reference("c.py", 3, 0, "call", "ok"),
         Reference("c.py", 99, 0, "call", external="os.exit"),
         Reference("c.py", 2, 7, "call", external="os.exit")],
        [Blind("c.py", 50, "x", "oob")], {"../escape.py": "bad"}, {"c.py": [(1, 99)]},
    )
    probs = verify_program(bad, repo_root=tmp_path)
    assert {p.check for p in probs} == {
        "relative_path", "kind", "role", "unique_key",
        "target_xor_external", "target_exists", "span_in_file", "name_at_place",
    }
    details = "\n".join(p.detail for p in probs)
    assert all(tok in details for tok in ("泛型参数", "匿名描述", "空白字符", "标识符内部", "source=", "测试区间"))


def test_check_adapter_repo_mutation_and_three_examples_limit(tmp_path: Path) -> None:
    write_file(tmp_path, "m.toy", "fn run()\nend\n")
    ok_prog = Program(["m.toy"], [Definition("k", "m.toy", "run", "function", (1, 0, 2, 3))])
    ok_rep = check_adapter(
        tmp_path, "toy", adapter=StubAdapter("clean", "toy", (".toy",), result=ok_prog, write_scratch=True)
    )
    assert ok_rep.ok and "契约检查通过" in render_report(ok_rep)

    def _dirty(req: Request) -> Program:
        for i in range(4):
            write_file(req.repo_root, f"junk{i}.tmp", "x")
        write_file(req.repo_root, "m.toy", "fn run()\n// mod\nend\n")
        return ok_prog

    bad_rep = check_adapter(tmp_path, "toy", adapter=StubAdapter("dirty", "toy", (".toy",), result=_dirty))
    assert not bad_rep.ok and len([p for p in bad_rep.problems if p.check == "repo_unchanged"]) == 5
    txt = render_report(bad_rep)
    assert "契约检查失败" in txt and "[repo_unchanged]（5 处）" in txt and txt.count("    - ") == 3


def test_cli_adapter_check_and_scip_unknown_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, repo = tmp_path / "site", tmp_path / "repo"

    good_expr = (
        "Program(['a.toy'], [Definition('f1', 'a.toy', 'greet', 'function', (1, 0, 2, 3))], "
        "[Reference('a.toy', 2, 0, 'call', external='io.print')], [Blind('a.toy', 2, 'dyn', 'x')])"
    )
    bad_expr = "Program(['a.toy'], [Definition('f1', 'a.toy', 'wrong', 'bad', (1, 0, 1, 8))])"
    for name, expr in (("toy-good", good_expr), ("toy-bad", bad_expr)):
        body = (
            "from codekeel.program.program import Blind, Definition, Program, Reference\n"
            f"class PluginAdapter:\n    name, lang, extensions = {name!r}, 'toy', ('.toy',)\n"
            f"    def version(self, req): return '1.0'\n    def inputs(self, req): return ()\n"
            f"    def analyze(self, req): return {expr}\n"
        )
        stage_plugin(site, dist=name, ep_name=name, module_name=name.replace("-", "_"), module_src=body)
    stage_plugin(site, dist="zig-lazy", ep_name="zig-ls", module_name="zig_ls_mod",
                 module_src="raise RuntimeError('must not import during load_config!')\n")
    write_file(repo, "a.toy", "fn greet()\nio.print()\n")
    for tool, rc, stream, tokens in (
        ("toy-good", 0, "stdout", ("契约检查通过", "toy-good")),
        ("toy-bad", 1, "stdout", ("契约检查失败", "wrong")),
        ("nonexistent", 2, "stderr", ("nonexistent", "toy-good")),
    ):
        write_yaml(repo, tools={"toy": tool})
        res = run_cli(["adapter-check", "toy", "--repo", str(repo)], extra_pythonpath=[site])
        assert res.returncode == rc and all(t in getattr(res, stream) for t in tokens)
    write_yaml(repo, tools={"toy": "toy-good"})
    r_json = run_cli(["adapter-check", "toy", "--repo", str(repo), "--json"], extra_pythonpath=[site])
    p = json.loads(r_json.stdout)
    assert r_json.returncode == 0 and p["ok"]
    assert p["delivered"]["definitions"] == 1 and p["left_open"]["blind"] == 1
    write_yaml(repo, tools={"zig": "zig-ls"})
    monkeypatch.syspath_prepend(str(site))
    assert load_config(repo).tools["zig"] == ToolConfig("zig-ls")

    received: dict[str, Any] = {}

    class _FakeScip:
        name, extensions = "scip", ()
        def __init__(self, lang: str) -> None: self.lang = lang
        def version(self, req: Request) -> str: return "scip-fake 0.1"
        def inputs(self, req: Request) -> Iterable[str]: return ("go.mod",)
        def analyze(self, req: Request) -> Program:
            received["files"] = req.files
            return Program(list(req.files), [Definition("g", "main.go", "main", "function", (1, 0, 2, 1))])

    fake_mod = types.ModuleType("codekeel.program.scip_command")
    fake_mod.ScipCommandAdapter = _FakeScip  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "codekeel.program.scip_command", fake_mod)
    write_tree(go_repo := tmp_path / "go_repo", {"go.mod": "module demo\n", "main.go": "func main() {\n}\n"})
    write_yaml(go_repo, tools={"go": {"use": "scip", "command": ["scip-go"], "extensions": [".go"]}})
    rep = check_adapter(go_repo, "go")
    assert rep.ok and received["files"] == ("main.go",) and rep.inputs == ("go.mod",)
