"""新适配器与 Program 测试共用的轻量辅助函数和桩适配器。"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from codekeel.program import registry
from codekeel.program.adapter import Request
from codekeel.program.program import Program
from codekeel.program.registry import ENTRY_POINT_GROUP
from codekeel.program.runner import ToolRun

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
TWO_LAYERS: dict[int, dict[str, Any]] = {0: {"name": "core", "forbid": []}, 1: {"name": "app", "forbid": []}}


def sub(layer: int, role: str, paths: list[str], **extra: Any) -> dict[str, Any]:
    return {"layer": layer, "role": role, "paths": paths, **extra}


def write_file(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_tree(root: Path, files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        write_file(root, rel, text)


def write_yaml(root: Path, **data: Any) -> Path:
    body = yaml.safe_dump({"schema": "codekeel.v2", **data}, allow_unicode=True)
    return write_file(root, "codekeel.yaml", body)


def make_exec(path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    write_file(path.parent, path.name, body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def stage_plugin(site: Path, *, dist: str, ep_name: str, module_name: str, module_src: str) -> None:
    write_file(site, f"{module_name}.py", module_src)
    info = f"{dist.replace('-', '_')}-0.1.0.dist-info"
    write_file(site, f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {dist}\nVersion: 0.1.0\n")
    ep = f"[{ENTRY_POINT_GROUP}]\n{ep_name} = {module_name}:PluginAdapter\n"
    write_file(site, f"{info}/entry_points.txt", ep)


def run_cli(
    args: list[str], *, extra_pythonpath: list[Path] | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    paths = [SRC_DIR, *(str(p) for p in extra_pythonpath or ())]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return subprocess.run(
        [sys.executable, "-m", "codekeel.cli", *args], capture_output=True, text=True, env=env, check=False
    )


class StubAdapter:
    """无外部进程依赖的测试适配器，支持计数、失败注入与结果工厂。"""

    def __init__(
        self, name: str = "fake-tool", lang: str = "rust", extensions: tuple[str, ...] = (".rs",), *,
        result: Program | Callable[[Request], Program] | None = None, version_str: str = "1.0.0",
        extra_inputs: tuple[str, ...] = (), fail_version: Exception | None = None,
        fail_analyze: Exception | None = None, write_scratch: bool = False,
    ) -> None:
        self.name, self.lang, self.extensions = name, lang, extensions
        self.result, self.version_str, self.extra_inputs = result, version_str, extra_inputs
        self.fail_version, self.fail_analyze, self.write_scratch = fail_version, fail_analyze, write_scratch
        self.version_calls = self.analyze_calls = 0
        self.last_work_dir: Path | None = None

    def version(self, request: Request) -> str:
        self.version_calls += 1
        if self.fail_version:
            raise self.fail_version
        return self.version_str

    def inputs(self, request: Request) -> Iterable[str]:
        return self.extra_inputs

    def analyze(self, request: Request) -> Program:
        self.analyze_calls += 1
        self.last_work_dir = request.work_dir
        if self.write_scratch:
            write_file(request.work_dir, "scratch.tmp", "temp")
        if self.fail_analyze:
            raise self.fail_analyze
        if callable(self.result):
            return self.result(request)
        return self.result or Program(list(request.files))


def mount_adapters(monkeypatch: pytest.MonkeyPatch, stubs: Mapping[str, Any]) -> None:
    real = registry.load_adapter
    monkeypatch.setattr(registry, "load_adapter", lambda name, lang: stubs.get(lang) or real(name, lang))


def mount_programs(
    monkeypatch: pytest.MonkeyPatch, root: Path,
    programs: Mapping[str, Program], tools: Mapping[str, str] | None = None,
) -> None:
    tool_map, specs = tools or {}, []
    for lang, prog in sorted(programs.items()):
        tname = tool_map.get(lang) or prog.tool or f"fake-{lang}"
        files = tuple(sorted(set(prog.files) | set(prog.uncovered)))
        for rel in files:
            if not (root / rel).exists():
                write_file(root, rel, "")
        specs.append((lang, tname, prog, files))
    monkeypatch.setattr(
        "codekeel.index.builder.prepare_tools",
        lambda r, _c, cache: [
            ToolRun(StubAdapter(tn, lg, (), result=pg, version_str=f"{tn}-{id(pg)}"),
                    r, fls, {"tag": str(id(pg))}, cache)
            for lg, tn, pg, fls in specs
        ],
    )
