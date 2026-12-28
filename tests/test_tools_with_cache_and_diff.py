"""外部工具与共享缓存、`diff --base`、`impact` 的衔接。"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from program_helpers import TWO_LAYERS, mount_adapters, sub, write_tree, write_yaml

from codekeel.index.builder import IndexBuilder
from codekeel.program.adapter import Request, ToolError
from codekeel.program.clang import ClangAdapter
from codekeel.program.program import Definition, Program, Reference
from codekeel.program.rust_analyzer import RustAnalyzerAdapter
from codekeel.service import CodeKeelQueryService
from codekeel.view.cards import QueryError


class _LineTool:
    """`fn 名字` 是定义，`-> 名字` 是调用；`fail` 时抛错，`need` 是仓库里必须有的清单文件。"""

    name, lang, extensions = "rust-analyzer", "rust", (".rs",)
    fail, need, runs = "", "", 0

    def version(self, request: Request) -> str:
        return "1"

    def inputs(self, request: Request) -> tuple[str, ...]:
        return (self.need,) if (request.repo_root / self.need).is_file() else ()

    def analyze(self, request: Request) -> Program:
        self.runs += 1
        if self.fail or (self.need and not (request.repo_root / self.need).is_file()):
            raise ToolError(self.fail or f"缺少 {self.need}")
        prog, where = Program(files=list(request.files)), {}
        for rel in request.files:
            for ln, text in enumerate((request.repo_root / rel).read_text().splitlines(), 1):
                if m := re.match(r"fn (\w+)", text):
                    where[m[1]] = key = f"{rel}:{m[1]}"
                    prog.definitions.append(Definition(key, rel, m[1], "function", (ln, 0, ln, len(text))))
        for rel in request.files:
            for ln, text in enumerate((request.repo_root / rel).read_text().splitlines(), 1):
                if m := re.match(r"-> (\w+)", text):
                    prog.references.append(Reference(rel, ln, 3, "call", target=where[m[1]]))
        return prog


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo, check=True, capture_output=True,
    )


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> _LineTool:
    stub = _LineTool()
    mount_adapters(monkeypatch, {"rust": stub})
    return stub


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    write_tree(root, {
        "low/old.rs": "fn old\n-> top\n", "high/top.rs": "fn top\n", "low/Cargo.toml": "[package]\n",
    })
    write_yaml(root, layers=TWO_LAYERS, subsystems={"low": sub(0, "领域", ["low"]), "high": sub(1, "用例", ["high"])})
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


def test_diff_attributes_old_and_new_violations_of_tool_languages(repo: Path, tool: _LineTool) -> None:
    tool.need = "low/Cargo.toml"  # 旧版本也要带上构建清单，否则工具分析不了
    write_tree(repo, {"low/fresh.rs": "fn fresh\n-> top\n"})
    result, code = CodeKeelQueryService(repo).diff(base="HEAD", scope="check")
    k5 = {i["src"]: cat for cat, items in result.data["check"].items() for i in items if i["rule"] == "K5"}
    assert k5 == {"low/old.rs": "inherited", "low/fresh.rs": "new"} and code == 1


def test_diff_refuses_to_compare_when_a_side_was_not_analysed(repo: Path, tool: _LineTool) -> None:
    tool.fail = "没有安装"
    with pytest.raises(QueryError, match=r"无法对比：工作区 的 rust 代码没有分析成（没有安装"):
        CodeKeelQueryService(repo).diff(base="HEAD", scope="check")
    tool.fail, tool.need = "", "extra.toml"  # 只有工作区里有，旧版本分析不成
    write_tree(repo, {"extra.toml": ""})
    with pytest.raises(QueryError, match=r"无法对比：\w{8} 的 rust 代码没有分析成"):
        CodeKeelQueryService(repo).diff(base="HEAD", scope="check")


def test_failed_tool_result_never_enters_the_shared_cache(repo: Path, tool: _LineTool, tmp_path: Path) -> None:
    tool.fail = "内存不足"
    IndexBuilder(repo).build()
    tool.fail = ""
    _git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "wt")
    assert IndexBuilder(tmp_path / "wt").build().parse_errors == 0  # 没有取到上面失败的那份
    runs = tool.runs
    _git(repo, "worktree", "add", "-q", str(tmp_path / "wt2"), "-b", "wt2")
    again = IndexBuilder(tmp_path / "wt2").build()
    assert again.cache_stats is not None and again.cache_stats.snapshot_hit and tool.runs == runs


def test_impact_says_not_analysed_instead_of_parse_failure(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Partial(_LineTool):
        def analyze(self, request: Request) -> Program:
            prog = super().analyze(request)
            prog.uncovered["low/old.rs"] = "未启用的平台"
            return prog

    mount_adapters(monkeypatch, {"rust": _Partial()})
    text = CodeKeelQueryService(repo).impact(["high/top.rs"]).text
    assert "未分析：low/old.rs" in text and "解析失败" not in text


def test_every_cargo_manifest_is_an_input(tmp_path: Path) -> None:
    write_tree(tmp_path, {"Cargo.toml": "", "Cargo.lock": "", "crates/a/Cargo.toml": "", "target/x/Cargo.toml": ""})
    got = RustAnalyzerAdapter().inputs(Request(tmp_path, (), tmp_path, {}))
    assert sorted(got) == ["Cargo.lock", "Cargo.toml", "crates/a/Cargo.toml"]


def test_shared_program_cache_hits_across_worktrees_and_diff_base(
    repo: Path, tool: _LineTool, tmp_path: Path
) -> None:
    write_tree(repo, {"low/helper.py": "def v():\n    return 1\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add py")

    # 1. Initial build in main checkout writes Program cache into shared git-common-dir cache
    IndexBuilder(repo).build()
    assert tool.runs == 1
    status = CodeKeelQueryService(repo).cache_status().data
    assert status["program_entries"] >= 1

    # 2. Linked worktree modifies ONLY an unrelated Python file (Rust untouched, full snapshot misses)
    wt = tmp_path / "wt_py_only"
    _git(repo, "worktree", "add", "-q", str(wt), "-b", "wt_py_only")
    write_tree(wt, {"low/helper.py": "def v():\n    return 2\n"})
    IndexBuilder(wt).build()
    assert tool.runs == 1  # Hit shared Program cache across worktrees!

    # 3. diff --base HEAD~1 (base commit never built before, identical Rust files!) still hits shared cache
    CodeKeelQueryService(wt).diff(base="HEAD~1", scope="check")
    assert tool.runs == 1

    # 4. cache clean clears program cache files and reports them
    cleaned = CodeKeelQueryService(repo).cache_clean().data
    assert cleaned["removed_program_files"] >= 1
    assert CodeKeelQueryService(repo).cache_status().data["program_entries"] == 0


def test_clang_adapter_inputs_includes_out_of_tree_compile_commands(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ext_build = tmp_path / "external_build"
    repo.mkdir()
    ext_build.mkdir()
    ext_cc = ext_build / "compile_commands.json"
    ext_cc.write_text("[]", encoding="utf-8")

    req = Request(repo, ("src/a.cpp",), tmp_path / "work", {"compile_commands": str(ext_cc)})
    inputs = list(ClangAdapter().inputs(req))
    assert inputs == [str(ext_cc.resolve())]
