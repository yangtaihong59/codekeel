"""连接图：后端给出的邻居与数量正确，布局把正常依赖画成向下。"""

from __future__ import annotations

import itertools
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from codekeel.graph_view import api_graph
from codekeel.index.rollup import drill_down_between
from codekeel.repos import RepoRegistry, api_edge_drilldown

GRAPH_JS = Path(__file__).resolve().parents[1] / "src" / "codekeel" / "web" / "codekeel-graph.js"

YAML = """
schema: codekeel.v2
thesis: demo
layers:
  0: {name: 基础, forbid: []}
  1: {name: 入口, forbid: []}
subsystems:
  core.model: {layer: 0, role: 领域, paths: [src/model], claim: 模型}
  app.cli: {layer: 1, role: 接口, paths: [src/cli.py], claim: 命令行}
  dev.tests: {layer: 1, role: 工具, paths: [tests], claim: 测试}
"""

FILES = {
    "src/model/__init__.py": "",
    "src/model/base.py": "def load():\n    return 1\n",
    "src/model/run.py": "from src.model.base import load\n\ndef run():\n    return load()\n",
    "src/cli.py": "from src.model.run import run\nfrom src.model.base import load\n\n"
    "def main():\n    load()\n    return run()\n",
    "tests/test_run.py": "from src.model.run import run\n\ndef test_run():\n    assert run() == 1\n",
}


@pytest.fixture()
def registry(tmp_path: Path) -> RepoRegistry:
    root = tmp_path / "demo"
    for rel, text in {**FILES, "codekeel.yaml": YAML}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return RepoRegistry.from_single_dir(root, db_path=tmp_path / "index.db")


def test_entry_shows_subsystems_with_declared_layers_and_support_flag(registry: RepoRegistry) -> None:
    graph = api_graph(registry, None)

    assert graph["level"] == 1
    assert [item["name"] for item in graph["layers"]] == ["入口", "基础"]
    assert {n["id"]: (n["layer"], n["is_support"]) for n in graph["nodes"]} == {
        "core.model": (0, False),
        "app.cli": (1, False),
        "dev.tests": (1, True),
    }


def test_zone_inherits_layer_only_when_unanimous(registry: RepoRegistry) -> None:
    zones = {n["name"]: n["layer"] for n in api_graph(registry, None, level=0)["nodes"]}
    assert zones == {"core": 0, "app": 1, "dev": 1}


def test_scoped_graph_groups_outside_callers_without_losing_connections(registry: RepoRegistry) -> None:
    graph = api_graph(registry, None, level=2, scope="core.model")
    outside = {n["id"] for n in graph["nodes"] if n["is_external"]}
    assert outside == {"app.cli", "dev.tests"}

    entry = registry.resolve_repo(None)
    with registry.open_ctx(entry) as ctx:
        for edge in graph["edges"]:
            assert edge["raw_count"] == len(drill_down_between(ctx.conn, edge["src"], edge["dst"]))


def test_edge_between_different_levels_lists_source_lines(registry: RepoRegistry) -> None:
    result = api_edge_drilldown(
        registry, None, src="app.cli", dst="src/model/base.py", from_level=2
    )
    assert result["count"] >= 2
    assert {item["path"] for item in result["items"]} == {"src/cli.py"}


def _layout(nodes: list[dict], edges: list[tuple[str, str, int]], layers: list[dict] | None = None) -> dict:
    payload = json.dumps(
        {
            "nodes": nodes,
            "edges": [{"src": s, "dst": d, "width": w} for s, d, w in edges],
            "layers": layers or [],
        }
    )
    script = (
        f"const g=require({json.dumps(str(GRAPH_JS))});const p=JSON.parse(process.argv[1]);"
        "const l=g.layout(p.nodes,p.edges,{layers:p.layers});"
        "console.log(JSON.stringify({y:Object.fromEntries([...l.nodes].map(([k,v])=>[k,v.y])),"
        "x:Object.fromEntries([...l.nodes].map(([k,v])=>[k,v.x])),"
        "kinds:Object.fromEntries(l.edges.map(e=>[e.key,e.kind])),bands:l.bands.map(b=>b.title)}))"
    )
    out = subprocess.run(["node", "-e", script, payload], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 运行前端布局")


@needs_node
def test_layout_points_down_and_marks_cycle_on_the_thinner_edge() -> None:
    lay = _layout(
        [{"id": i} for i in "abcd"],
        [("a", "b", 5), ("b", "c", 9), ("a", "c", 3), ("c", "b", 1)],
    )
    assert lay["y"]["a"] < lay["y"]["b"] < lay["y"]["c"] < lay["y"]["d"]  # d 没有连接，放在最后
    assert lay["kinds"] == {"a=>b": "main", "b=>c": "main", "a=>c": "implied", "c=>b": "cycle"}


@needs_node
def test_layout_uses_declared_layers_and_marks_inner_to_outer() -> None:
    lay = _layout(
        [{"id": "in", "layer": 0}, {"id": "out", "layer": 1}],
        [("in", "out", 4)],
        [{"layer": 0, "name": "基础"}, {"layer": 1, "name": "入口"}],
    )
    assert lay["bands"] == ["入口", "基础"]
    assert lay["y"]["out"] < lay["y"]["in"]
    assert lay["kinds"] == {"in=>out": "upward"}


@needs_node
def test_layout_never_overlaps_nodes_in_a_wide_row() -> None:
    leaves = [f"n{i}" for i in range(23)]
    lay = _layout([{"id": i} for i in ["root", *leaves]], [("root", leaf, 1) for leaf in leaves])
    boxes = sorted((lay["y"][i], lay["x"][i]) for i in leaves)
    for (y0, x0), (y1, x1) in itertools.pairwise(boxes):
        assert y0 != y1 or x1 - x0 >= 212
