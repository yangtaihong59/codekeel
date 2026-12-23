"""Comprehensive tests for CodeKeel v3 mounted open-source engines (Item 149)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
import urllib.request
from pathlib import Path

import pytest

from codekeel.adapters.compiler_index import (
    encode_scip_protobuf,
    load_clangd_index,
    load_scip_index,
)
from codekeel.adapters.external_gates import parse_depcruise_json, parse_tach_output
from codekeel.adapters.graph_engine import (
    SplitSymbolInfo,
    analyze_dominators,
    compute_lcom4_islands,
    minimum_feedback_arc_set,
    personalized_pagerank,
    suggest_module_split,
)
from codekeel.cli import main
from codekeel.index.builder import IndexBuilder
from codekeel.repos import RepoRegistry
from codekeel.serve import create_server
from codekeel.service import CodeKeelQueryService

WEB_DIR = Path(__file__).resolve().parents[1] / "src" / "codekeel" / "web"


def _write(root: Path, rel: str, content: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def _git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True)


# ---------------------------------------------------------------------------
# 1. Backward-compatible lazy `codekeel.check.run_check` without K7 cycle
# ---------------------------------------------------------------------------


def test_lazy_check_run_check_compat_without_cycle() -> None:
    from codekeel.check import run_check as lazy_run_check
    from codekeel.check.runner import run_check as direct_run_check

    assert lazy_run_check is direct_run_check


# ---------------------------------------------------------------------------
# 2. Mount Slot A: rustworkx MFAS, Dominators, Personalized PageRank, Min-Cut
# ---------------------------------------------------------------------------


def test_mfas_pinpoints_true_cycle_breaker_over_narrow_decoy() -> None:
    # Topology modeled on real 6-node SCC:
    # `planners -> registry` has weight 1 (narrowest edge!) but removing it STILL leaves
    # `terrain -> ir -> tactics -> road -> terrain` cyclic!
    # True 1-edge MFAS is `terrain -> ir` (weight 4), which breaks 100% of cycles.
    weighted = {
        ("ir", "planners"): 7,
        ("ir", "tactics"): 5,
        ("planners", "registry"): 1,
        ("planners", "terrain"): 3,
        ("registry", "terrain"): 11,
        ("tactics", "road"): 6,
        ("road", "terrain"): 8,
        ("terrain", "ir"): 4,
    }
    res = minimum_feedback_arc_set(weighted)
    assert res.is_exact is True
    assert res.breaks_all_cycles is True
    assert [(a.src, a.dst, a.weight) for a in res.edges] == [("terrain", "ir", 4)]
    assert res.total_weight == 4


def test_graph_engine_stdlib_fallback_matches_rustworkx(monkeypatch: pytest.MonkeyPatch) -> None:
    import codekeel.adapters.graph_engine as ge

    weighted = {
        ("ir", "planners"): 7,
        ("planners", "registry"): 1,
        ("registry", "terrain"): 11,
        ("ir", "tactics"): 5,
        ("tactics", "terrain"): 6,
        ("terrain", "ir"): 4,
    }
    rx_mfas = ge.minimum_feedback_arc_set(weighted)
    rx_dom = ge.analyze_dominators(
        ["gw.py", "priv.py", "leaked.py"],
        [("gw.py", "priv.py"), ("gw.py", "leaked.py")],
        {"gw.py": ["c1.py", "c2.py"], "leaked.py": ["sneaky.py"]},
    )
    rx_ppr = ge.personalized_pagerank([("hub", "leaf", 1.0), ("caller", "hub", 1.0)], {"hub": 1.0})
    rx_lcom = ge.compute_lcom4_islands(["a1", "a2", "b1", "b2"], [("a1", "a2"), ("b1", "b2")])
    syms = [SplitSymbolInfo(f"m.py::a{i}", f"a{i}", "function", i + 1, i + 2) for i in range(3)] + [
        SplitSymbolInfo(f"m.py::b{i}", f"b{i}", "function", i + 10, i + 11) for i in range(3)
    ]
    split_edges = [
        ("m.py::a0", "m.py::a1", 3.0),
        ("m.py::a1", "m.py::a2", 3.0),
        ("m.py::a2", "m.py::a0", 3.0),
        ("m.py::b0", "m.py::b1", 3.0),
        ("m.py::b1", "m.py::b2", 3.0),
        ("m.py::b2", "m.py::b0", 3.0),
        ("m.py::a0", "m.py::b0", 0.5),
    ]
    rx_split = ge.suggest_module_split("m.py", syms, split_edges)

    monkeypatch.setattr(ge, "HAS_RUSTWORKX", False)
    py_mfas = ge.minimum_feedback_arc_set(weighted)
    py_dom = ge.analyze_dominators(
        ["gw.py", "priv.py", "leaked.py"],
        [("gw.py", "priv.py"), ("gw.py", "leaked.py")],
        {"gw.py": ["c1.py", "c2.py"], "leaked.py": ["sneaky.py"]},
    )
    py_ppr = ge.personalized_pagerank([("hub", "leaf", 1.0), ("caller", "hub", 1.0)], {"hub": 1.0})
    py_lcom = ge.compute_lcom4_islands(["a1", "a2", "b1", "b2"], [("a1", "a2"), ("b1", "b2")])
    py_split = ge.suggest_module_split("m.py", syms, split_edges)

    assert py_mfas == rx_mfas
    assert py_dom == rx_dom
    assert py_lcom == rx_lcom
    assert py_split is not None and rx_split is not None
    assert py_split.cross_cut_edges == rx_split.cross_cut_edges
    assert len(py_split.partitions) == len(rx_split.partitions)
    assert py_ppr["hub"] > py_ppr["leaf"] > 0
    assert abs(py_ppr["hub"] - rx_ppr["hub"]) < 0.02


def test_mfas_large_scc_heuristic_breaks_all_cycles() -> None:
    # 15-node ring + chords (> EXACT_MFAS_MAX_NODES=12) exercises Eades-Lin-Smyth + pruning
    nodes = [f"n{i:02d}" for i in range(15)]
    weighted: dict[tuple[str, str], int] = {}
    for i in range(15):
        weighted[(nodes[i], nodes[(i + 1) % 15])] = 10 if i != 14 else 1
    weighted[(nodes[0], nodes[7])] = 5
    weighted[(nodes[7], nodes[14])] = 5
    res = minimum_feedback_arc_set(weighted, nodes)
    assert res.breaks_all_cycles is True
    assert len(res.edges) >= 1
    assert res.total_weight <= 10


def test_dominator_tree_and_encapsulation_bypass_in_l2_card(tmp_path: Path) -> None:
    repo = tmp_path / "dom_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core.engine: {layer: 0, role: 领域, paths: [src/engine], claim: Core engine behind facade.}
  app.api: {layer: 1, role: 接口, paths: [src/app], claim: App entrypoint.}
""",
    )
    _write(repo, "src/engine/__init__.py", "")
    _write(repo, "src/engine/facade.py", "from engine.internal_a import step_a\nfrom engine.internal_b import step_b\n\ndef run():\n    return step_a() + step_b()\n")
    _write(repo, "src/engine/internal_a.py", "def step_a():\n    return 1\n")
    _write(repo, "src/engine/internal_b.py", "def step_b():\n    return 2\n")
    _write(repo, "src/app/__init__.py", "")
    _write(repo, "src/app/caller1.py", "from engine.facade import run\n\ndef c1():\n    return run()\n")
    _write(repo, "src/app/caller2.py", "from engine.facade import run\n\ndef c2():\n    return run()\n")
    # Bypass caller jumps directly into internal_b past facade!
    _write(repo, "src/app/bypass.py", "from engine.internal_b import step_b\n\ndef sneak():\n    return step_b()\n")

    svc = CodeKeelQueryService(repo, db_path=tmp_path / "idx.db")
    l2 = svc.zoom("core.engine", level=2)
    dom = l2.data["dominators"]
    assert "src/engine/facade.py" in dom["dominated_subgraphs"]
    assert "src/engine/internal_a.py" in dom["dominated_subgraphs"]["src/engine/facade.py"]
    assert any(
        bp["gateway"] == "src/engine/facade.py"
        and bp["internal_target"] == "src/engine/internal_b.py"
        and "src/app/bypass.py" in bp["bypass_callers"]
        for bp in dom["bypasses"]
    )
    assert "门面支配" in l2.text and "封装绕过" in l2.text


def test_dominator_unit_direct() -> None:
    res = analyze_dominators(
        ["gw.py", "priv.py", "leaked.py"],
        [("gw.py", "priv.py"), ("gw.py", "leaked.py")],
        {"gw.py": ["c1.py", "c2.py"], "leaked.py": ["sneaky.py"]},
    )
    assert res.dominated_subgraphs["gw.py"] == ("priv.py",)
    assert len(res.bypasses) == 1
    assert res.bypasses[0].internal_target == "leaked.py"


def test_personalized_pagerank_in_orient(tmp_path: Path) -> None:
    scores = personalized_pagerank(
        [("hub", "leaf1", 1.0), ("hub", "leaf2", 1.0), ("caller", "hub", 1.0)],
        {"hub": 1.0},
    )
    assert scores["hub"] > scores["leaf1"] > 0

    repo = tmp_path / "ppr_repo"
    _write(repo, "pkg/__init__.py", "")
    _write(repo, "pkg/core.py", "def plan_route():\n    return compute_cost()\n\ndef compute_cost():\n    return 42\n")
    _write(repo, "pkg/cli.py", "from pkg.core import plan_route\n\ndef entry():\n    return plan_route()\n")

    svc = CodeKeelQueryService(repo, db_path=tmp_path / "ppr.db")
    res = svc.orient("plan_route")
    assert res.status == "ok"
    assert "ppr_related" in res.data
    related_ids = {item["id"] for item in res.data["ppr_related"]}
    assert "pkg/core.py::compute_cost" in related_ids or "pkg/cli.py::entry" in related_ids


def test_min_cut_suggest_split_cli_and_engine(tmp_path: Path) -> None:
    # Two cohesive clusters joined by a single weak edge -> Stoer-Wagner min-cut finds cut=1
    syms = [
        SplitSymbolInfo(f"m.py::a{i}", f"a{i}", "function", i * 10 + 1, i * 10 + 9) for i in range(4)
    ] + [
        SplitSymbolInfo(f"m.py::b{i}", f"b{i}", "function", (i + 4) * 10 + 1, (i + 4) * 10 + 9) for i in range(4)
    ]
    edges = [
        ("m.py::a0", "m.py::a1", 3.0),
        ("m.py::a1", "m.py::a2", 3.0),
        ("m.py::a2", "m.py::a3", 3.0),
        ("m.py::a3", "m.py::a0", 3.0),
        ("m.py::b0", "m.py::b1", 3.0),
        ("m.py::b1", "m.py::b2", 3.0),
        ("m.py::b2", "m.py::b3", 3.0),
        ("m.py::b3", "m.py::b0", 3.0),
        ("m.py::a0", "m.py::b0", 0.5),
    ]
    sug = suggest_module_split("m.py", syms, edges)
    assert sug is not None
    assert sug.cross_cut_edges == 1
    assert len(sug.partitions) == 2

    # End-to-end CLI `codekeel check --suggest-split`
    repo = tmp_path / "split_repo"
    _write(
        repo,
        "src/monolith.py",
        (
            "def alpha_1(): return alpha_2()\n"
            "def alpha_2(): return alpha_3()\n"
            "def alpha_3(): return 1\n"
            "def beta_1(): return beta_2()\n"
            "def beta_2(): return beta_3()\n"
            "def beta_3(): return 2\n"
        ),
    )
    db = str(tmp_path / "split.db")
    rc = main(["--repo", str(repo), "--db-path", db, "--json", "check", "--suggest-split", "src/monolith.py"])
    assert rc == 0
    svc = CodeKeelQueryService(repo, db_path=db)
    res, _ = svc.check(suggest_split="src/monolith.py")
    assert res.data["split_suggestion"] is not None
    assert res.data["split_suggestion"]["cross_cut_edges"] == 0
    assert len(res.data["split_suggestion"]["partitions"]) == 2


# ---------------------------------------------------------------------------
# 3. Mount Slot B: Pure-Python SCIP, clangd, C++/TS parser fixes, External Gates
# ---------------------------------------------------------------------------


def test_pure_python_scip_binary_ingestion_and_clangd(tmp_path: Path) -> None:
    repo = tmp_path / "scip_repo"
    _write(
        repo,
        "pkg/provider.py",
        "def target_fn(x: int) -> int:\n    return x + 1\n",
    )
    _write(
        repo,
        "pkg/caller.py",
        "def run_dynamic(dispatch, x):\n    return dispatch(x)\n",
    )

    scip_dict = {
        "metadata": {"version": 0, "tool_info": {"name": "scip-python", "version": "0.6"}},
        "documents": [
            {
                "relative_path": "pkg/provider.py",
                "language": "python",
                "occurrences": [
                    {"range": [0, 4, 13], "symbol": "scip-python python pkg 0.1 provider/target_fn().", "symbol_roles": 1}
                ],
                "symbols": [
                    {
                        "symbol": "scip-python python pkg 0.1 provider/target_fn().",
                        "display_name": "target_fn",
                        "kind": 17,
                        "documentation": ["Compiler-indexed target function."],
                    }
                ],
            },
            {
                "relative_path": "pkg/caller.py",
                "language": "python",
                "occurrences": [
                    {"range": [1, 11, 19], "symbol": "scip-python python pkg 0.1 provider/target_fn().", "symbol_roles": 0}
                ],
            },
        ],
    }
    scip_file = tmp_path / "index.scip"
    scip_file.write_bytes(encode_scip_protobuf(scip_dict))

    parsed = load_scip_index(scip_file)
    assert parsed.source == "scip"
    assert len(parsed.symbols) == 1
    assert len(parsed.references) == 1

    db = tmp_path / "scip.db"
    builder = IndexBuilder(repo, db_path=db, scip_paths=[scip_file])
    builder.build()

    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT src, dst, kind, confidence, via FROM edges WHERE via = 'scip'"
    ).fetchall()
    conn.close()
    assert ("pkg/caller.py::run_dynamic", "pkg/provider.py::target_fn", "call", "确定", "scip") in rows

    # clangd YAML multi-document import
    clangd_yaml = tmp_path / "clangd-index.yaml"
    clangd_yaml.write_text(
        f"""---
ID: "ABC123"
Name: "ComputeTrajectory"
SymInfo:
  Kind: Function
Definition:
  FileURI: "file://{(repo / 'pkg/provider.py').as_posix()}"
  Start: {{Line: 0, Column: 0}}
  End: {{Line: 1, Column: 10}}
References:
  - Location:
      FileURI: "file://{(repo / 'pkg/caller.py').as_posix()}"
      Start: {{Line: 1, Column: 4}}
""",
        encoding="utf-8",
    )
    cdata = load_clangd_index(clangd_yaml, repo)
    assert cdata.source == "clangd"
    assert len(cdata.symbols) == 1 and cdata.symbols[0].display_name == "ComputeTrajectory"
    assert len(cdata.references) == 1 and cdata.references[0].path == "pkg/caller.py"


def test_cpp_unqualified_name_scoping_eliminates_cross_namespace_false_positives(tmp_path: Path) -> None:
    repo = tmp_path / "cpp_scope_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
wsf_bridge: false
layers:
  0: {name: foundation, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  foundation.ui: {layer: 0, role: 领域, paths: [tools/ui], claim: UI widgets.}
  app.postproc: {layer: 1, role: 接口, paths: [apps/post], claim: Post processor.}
""",
    )
    # Global `::Configuration` in apps/post (NOT included by tools/ui!)
    _write(repo, "apps/post/Configuration.hpp", "class Configuration { public: int x; };\n")
    # `tools/ui/Model.hpp` forward-declares `Configuration` INSIDE `namespace wkf::bm`
    _write(
        repo,
        "tools/ui/Model.hpp",
        """\
namespace wkf { namespace bm {
struct Configuration;
class ModelBase {
public:
    void SetHidden(const Configuration& cfg);
};
} }
""",
    )
    _write(
        repo,
        "tools/ui/Model.cpp",
        """\
#include "Model.hpp"
namespace wkf { namespace bm {
void ModelBase::SetHidden(const Configuration& cfg) {}
} }
""",
    )
    svc = CodeKeelQueryService(repo, db_path=tmp_path / "cpp.db")
    res, code = svc.check()
    assert code == 0
    k5_warns = [w for w in res.data["warnings"] if w["rule"] == "K5"]
    assert k5_warns == []


def test_typescript_inline_import_type_and_export_type_star_zero_parse_errors(tmp_path: Path) -> None:
    repo = tmp_path / "ts5_repo"
    _write(repo, "src/api-types.mts", "export interface WireMap { logs: string[]; }\nexport interface Observation { id: string; }\n")
    _write(
        repo,
        "src/app-types.mts",
        """\
export type * from "./api-types.mjs";
export interface AppState {
  logRequest?: { key: string; promise: Promise<import("./api-types.mjs").WireMap["logs"]> } | null;
}
export function share(a: import("./api-types.mjs").Observation[] | undefined): number {
  return a ? a.length : 0;
}
""",
    )
    db = tmp_path / "ts5.db"
    res = IndexBuilder(repo, db_path=db).build()
    assert res.parse_errors == 0

    conn = sqlite3.connect(db)
    edges = conn.execute(
        "SELECT src, dst, kind FROM edges WHERE src = 'src/app-types.mts'"
    ).fetchall()
    conn.close()
    assert any(dst.startswith("src/api-types.mts") and kind in ("import_type", "reexport") for _, dst, kind in edges)


def test_external_gates_parsers_and_cli_graceful_gap(tmp_path: Path) -> None:
    tach_json = json.dumps(
        {
            "errors": [
                {
                    "file_path": "src/core/bad.py",
                    "imported_module": "src.api.routes",
                    "line_number": 12,
                    "message": "core cannot depend on api",
                }
            ]
        }
    )
    t_issues = parse_tach_output(tach_json, "", 1)
    assert len(t_issues) == 1
    assert t_issues[0].rule == "EXT:tach" and t_issues[0].path == "src/core/bad.py" and t_issues[0].line == 12

    dc_json = json.dumps(
        {
            "summary": {
                "violations": [
                    {
                        "from": "web/domain/a.ts",
                        "to": "web/ui/b.ts",
                        "rule": {"name": "no-domain-to-ui", "severity": "error"},
                        "comment": "Domain must not import UI",
                    }
                ]
            }
        }
    )
    dc_issues = parse_depcruise_json(dc_json)
    assert len(dc_issues) == 1
    assert dc_issues[0].rule == "EXT:depcruise" and dc_issues[0].code == "no-domain-to-ui"


# ---------------------------------------------------------------------------
# 4. Mount Slot C: Code Maat A4 Filter & Emerge LCOM4 A5 Cohesion
# ---------------------------------------------------------------------------


def test_code_maat_filters_declarative_data_registry_from_a4(tmp_path: Path) -> None:
    repo = tmp_path / "maat_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for i in range(11):
        _write(repo, f"app/u{i}.py", "from catalog.builtin_data import ITEMS\nX = ITEMS\n")
    for rev in range(11):
        _write(repo, "catalog/builtin_data.py", f"ITEMS = {{'a': {rev}, 'b': {rev + 1}}}\nLABELS = ('x', 'y')\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", f"add catalog entry {rev}")

    svc = CodeKeelQueryService(repo, db_path=tmp_path / "maat.db")
    a4 = [a for a in svc.advise().data["advice"] if a["rule"] == "A4"]
    assert a4 == []


def test_emerge_lcom4_a5_detects_disconnected_responsibility_islands(tmp_path: Path) -> None:
    islands = compute_lcom4_islands(
        ["a1", "a2", "b1", "b2", "c1", "c2"],
        [("a1", "a2"), ("b1", "b2"), ("c1", "c2")],
    )
    assert len(islands) == 3

    repo = tmp_path / "lcom4_repo"
    lines: list[str] = []
    # 3 completely disconnected clusters padded to > 400 LOC
    for prefix in ("billing", "telemetry", "rendering"):
        lines.append(f"def {prefix}_entry(x):")
        lines.append(f"    return {prefix}_helper(x) + 1")
        lines.extend(["    # padding" for _ in range(70)])
        lines.append(f"def {prefix}_helper(x):")
        lines.append("    return x * 2")
        lines.extend(["    # padding" for _ in range(70)])
    _write(repo, "core/god_module.py", "\n".join(lines) + "\n")

    svc = CodeKeelQueryService(repo, db_path=tmp_path / "lcom4.db")
    a5 = [a for a in svc.advise().data["advice"] if a["rule"] == "A5"]
    assert len(a5) == 1
    assert a5[0]["about"] == ["core/god_module.py"]
    assert a5[0]["metadata"]["lcom4"] == 3
    assert any("--suggest-split core/god_module.py" in f for f in a5[0]["facts"])


# ---------------------------------------------------------------------------
# 5. Mount Slot D: Offline elkjs Layout & Web API (`/suggest-split`, `/vendor/elk.bundled.js`)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 验证 elkjs 离线布局")
def test_offline_elkjs_layered_orthogonal_layout_and_mfas_svg() -> None:
    elk_js = WEB_DIR / "vendor" / "elk.bundled.js"
    graph_js = WEB_DIR / "codekeel-graph.js"
    assert elk_js.is_file()
    script = f"""
const ELK = require({json.dumps(str(elk_js))});
const G = require({json.dumps(str(graph_js))});
const nodes = [
  {{ id: "ui", name: "ui", layer: 2, level: 1 }},
  {{ id: "app", name: "app", layer: 1, level: 1 }},
  {{ id: "core", name: "core", layer: 0, level: 1 }}
];
const edges = [
  {{ src: "ui", dst: "app", width: 5, by_confidence: {{ "确定": 5 }} }},
  {{ src: "app", dst: "core", width: 8, by_confidence: {{ "确定": 8 }} }},
  {{ src: "core", dst: "app", width: 1, by_confidence: {{ "确定": 1 }} }}
];
const layers = [{{ layer: 2, name: "接口" }}, {{ layer: 1, name: "应用" }}, {{ layer: 0, name: "核心" }}];
G.layoutWithElk(nodes, edges, {{ layers, ELK }}).then((lay) => {{
  const svg = G.renderSvg(lay, nodes, null, {{ cutEdges: ["core=>app"], cycleNodes: ["app", "core"] }});
  console.log(JSON.stringify({{
    engine: lay.engine,
    orthogonal: lay.orthogonal,
    bandCount: lay.bands.length,
    yUi: lay.nodes.get("ui").y,
    yApp: lay.nodes.get("app").y,
    yCore: lay.nodes.get("core").y,
    hasMfasClass: svg.includes("is-mfas-cut"),
    hasCycleMember: svg.includes("is-cycle-member")
  }}));
}});
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    res = json.loads(proc.stdout)
    assert res["engine"] == "elk"
    assert res["orthogonal"] is True
    assert res["bandCount"] == 3
    assert res["yUi"] < res["yApp"] < res["yCore"]
    assert res["hasMfasClass"] is True
    assert res["hasCycleMember"] is True


def test_serve_exposes_elk_vendor_favicon_advise_and_suggest_split(tmp_path: Path) -> None:
    repo = tmp_path / "web_repo"
    _write(
        repo,
        "pkg/big.py",
        "def a1(): return a2()\ndef a2(): return 1\ndef b1(): return b2()\ndef b2(): return 2\n",
    )
    reg = RepoRegistry.from_single_dir(repo, name="webdemo", cache_dir=tmp_path / "cache")
    server = create_server(reg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(base + "/vendor/elk.bundled.js", timeout=5) as resp:
            assert resp.status == 200
            assert len(resp.read()) > 100_000
        with urllib.request.urlopen(base + "/favicon.svg", timeout=5) as resp:
            assert resp.status == 200
            assert b"<svg" in resp.read()
        with urllib.request.urlopen(base + "/api/codekeel/advise?repo=webdemo", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True and "encapsulation_bypasses" in data
        with urllib.request.urlopen(
            base + "/api/codekeel/suggest-split?repo=webdemo&target=pkg/big.py", timeout=5
        ) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True and data["suggestion"]["cross_cut_edges"] == 0
    finally:
        server.shutdown()
        server.server_close()
