"""M6 tests: multi-repo registry, path-jail sandbox, read-only serve API, JS syntax & Marglot plugin contract."""

from __future__ import annotations

import ast
import json
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from codekeel.marglot_plugin import MCP_INSTRUCTIONS, install_marglot_assets
from codekeel.repos import (
    AmbiguousRepoError,
    RepoLookupError,
    RepoRegistry,
    RepoSecurityError,
    api_check,
    api_resolve_link,
    resolve_safe_path,
    validate_repo_name,
)
from codekeel.serve import create_server


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _make_polyglot_repo(repo: Path) -> None:
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
thesis: Core rules stay pure while interfaces expose HTTP endpoints.
layers:
  0: {name: core, forbid: []}
  1: {name: interfaces, forbid: []}
subsystems:
  core.domain:
    layer: 0
    role: 领域
    paths: [src/core]
    claim: Core computation logic.
    home: [score_batch]
  interfaces.api:
    layer: 1
    role: 接口
    paths: [src/api]
    claim: HTTP interface routes.
  web.ui:
    layer: 1
    role: 接口
    paths: [web]
    claim: TypeScript UI client.
""",
    )
    _write(repo, "src/core/__init__.py", "")
    _write(
        repo,
        "src/core/calc.py",
        '''\
def score_batch(n: int) -> int:
    """Compute batch score."""
    return n * 2
''',
    )
    _write(repo, "src/api/__init__.py", "")
    _write(
        repo,
        "src/api/routes.py",
        '''\
from core.calc import score_batch


class APIRouter:
    def get(self, path: str):
        return lambda fn: fn


router = APIRouter()


@router.get("/api/score/{batch_id}")
def handle_score(batch_id: str) -> dict:
    """Return batch score over HTTP."""
    return {"score": score_batch(len(batch_id))}
''',
    )
    _write(
        repo,
        "web/client.ts",
        """\
export async function fetchScore(batchId: string): Promise<unknown> {
  return fetch(`/api/score/${batchId}`);
}
""",
    )


def test_repo_registry_validation_ambiguity_and_path_jail_sandbox(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")
    _write(repo_a, "src/ok.py", "X = 1\n")
    _write(repo_b, "src/ok.py", "Y = 2\n")

    # Symlink pointing outside repo_a MUST be rejected by resolve_safe_path
    escape_link = repo_a / "src" / "escape.py"
    escape_link.symlink_to(outside)

    # Repo name regex enforcement (`^[a-z][a-z0-9-]{0,39}$`)
    assert validate_repo_name("alpha-1") == "alpha-1"
    for bad_name in ("", "/etc/passwd", "../repo", "UpperCase", "has_underscore", "1leading", "a" * 41):
        with pytest.raises(RepoSecurityError):
            validate_repo_name(bad_name)

    # Safe path resolution vs traversal / absolute / symlink escape
    ok_path = resolve_safe_path(repo_a, "src/ok.py")
    assert ok_path == (repo_a / "src" / "ok.py").resolve()

    for bad_rel in ("/etc/passwd", "../secret.txt", "src/../../secret.txt", "src/escape.py", "a\x00b"):
        with pytest.raises(RepoSecurityError):
            resolve_safe_path(repo_a, bad_rel)

    # TOML loading without default_repo -> raises AmbiguousRepoError listing candidates (never guesses!)
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(
        f"""\
[plugins.codekeel.repos.alpha]
root = "{repo_a.as_posix()}"

[plugins.codekeel.repos.beta]
root = "{repo_b.as_posix()}"
""",
        encoding="utf-8",
    )
    reg = RepoRegistry.from_toml(toml_file, cache_dir=tmp_path / "cache")
    with pytest.raises(AmbiguousRepoError) as exc_info:
        reg.resolve_repo(None)
    assert exc_info.value.candidates == ["alpha", "beta"]

    # Arbitrary path or unregistered name rejected
    with pytest.raises(RepoSecurityError):
        reg.resolve_repo(str(repo_a))
    with pytest.raises(RepoLookupError):
        reg.resolve_repo("unknown-repo")


def test_readonly_serve_http_endpoints_and_missing_link_status(tmp_path: Path) -> None:
    repo = tmp_path / "demo_repo"
    _make_polyglot_repo(repo)
    reg = RepoRegistry.from_single_dir(repo, name="demo", cache_dir=tmp_path / "cache", readonly=True)

    server = create_server(reg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"

    def _get_json(path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(base + path, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    try:
        # 1. Static HTML / JS / CSS served with CSP header
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            assert resp.status == 200
            assert "Content-Security-Policy" in resp.headers
            assert "CodeKeelUI.mount" in resp.read().decode("utf-8")

        # 2. Write methods rejected with 405 Method Not Allowed
        req_post = urllib.request.Request(base + "/api/codekeel/repos", method="POST", data=b"{}")
        with pytest.raises(urllib.error.HTTPError) as post_err:
            urllib.request.urlopen(req_post, timeout=5)
        assert post_err.value.code == 405

        # 3. /repos, /tree, /graph (focused level only), /card (CLI-identical), /edge-drilldown, /check
        st, repos_data = _get_json("/api/codekeel/repos")
        assert st == 200 and repos_data["default_repo"] == "demo"

        st, tree_data = _get_json("/api/codekeel/tree?repo=demo")
        assert st == 200 and len(tree_data["items"]) >= 2

        st, graph_l1 = _get_json("/api/codekeel/graph?repo=demo&level=1")
        assert st == 200
        assert all(n["level"] == 1 for n in graph_l1["nodes"])
        assert any(e["src"] == "interfaces.api" and e["dst"] == "core.domain" for e in graph_l1["edges"])

        st, drill = _get_json(
            "/api/codekeel/edge-drilldown?repo=demo&src=interfaces.api&dst=core.domain&from_level=1"
        )
        assert st == 200 and drill["count"] >= 1

        st, card = _get_json("/api/codekeel/card?repo=demo&node=core.domain")
        assert st == 200 and "core.domain" in card["text"] and "接口负担" in card["text"]

        st, chk = _get_json("/api/codekeel/check?repo=demo&stats=1")
        assert st == 200 and chk["ok"] is True

        # 4. Reject arbitrary path in `?repo=`
        st_bad, _ = _get_json(f"/api/codekeel/tree?repo={repo.as_posix()}")
        assert st_bad == 400

        # 5. Link resolution: exact match succeeds; missing symbol returns explicit missing_target (never fuzzy jumps!)
        ok_link = api_resolve_link(
            reg,
            repo="demo",
            subsystem="core.domain",
            symbol="src/core/calc.py::score_batch",
        )
        assert ok_link["ok"] is True and ok_link["symbol"] == "src/core/calc.py::score_batch"

        st_miss, miss_link = _get_json(
            "/api/codekeel/link?repo=demo&subsystem=core.domain&symbol=src/core/calc.py::deleted_fn"
        )
        assert st_miss == 404
        assert miss_link["ok"] is False
        assert miss_link["status"] == "missing_target"
    finally:
        server.shutdown()
        server.server_close()


def test_frontend_js_syntax_and_marglot_plugin_static_invariants(tmp_path: Path) -> None:
    web_dir = Path(__file__).resolve().parents[1] / "src" / "codekeel" / "web"
    for js_file in ("codekeel-graph.js", "codekeel-core.js", "marglot-codekeel.js"):
        proc = subprocess.run(
            ["node", "--check", str(web_dir / js_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for {js_file}: {proc.stderr}"

    # Verify Marglot plugin invariants: <= 256B MCP instructions, zero `subprocess` imports, asset installer works
    assert len(MCP_INSTRUCTIONS.encode("utf-8")) <= 256

    plugin_src = (
        Path(__file__).resolve().parents[1] / "src" / "codekeel" / "marglot_plugin" / "__init__.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(plugin_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "subprocess"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "subprocess"
            if node.module and node.module.startswith("marglot"):
                for alias in node.names:
                    assert not alias.name.startswith("_")

    fake_marglot = tmp_path / "marglot_root"
    fake_marglot.mkdir()
    written = install_marglot_assets(fake_marglot)
    assert len(written) == 6
    assert (fake_marglot / "static" / "shell" / "apps" / "codekeel-elk.js").is_file()
    assert (fake_marglot / "static" / "shell" / "apps" / "codekeel-graph.js").is_file()
    assert (fake_marglot / "static" / "shell" / "apps" / "codekeel-core.js").is_file()
    assert (fake_marglot / "static" / "shell" / "apps" / "codekeel.js").is_file()
    assert (fake_marglot / "static" / "codekeel.css").is_file()
    assert (fake_marglot / "static" / "codekeel-favicon.svg").is_file()


def test_web_check_reports_the_same_result_as_the_cli(tmp_path: Path) -> None:
    """网页曾自己跑规则：不认基线，也不说明哪些规则没有生效。"""
    root = tmp_path / "demo"
    for rel, text in {"a/__init__.py": "", "a/m.py": "def _x():\n    return 1\n", "b/n.py": "from a.m import _x\n"}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    registry = RepoRegistry.from_single_dir(root, db_path=tmp_path / "index.db")

    before = api_check(registry, None)
    assert before["summary"]["errors"] == 1 and not before["ok"]
    assert {g["rule"] for g in before["inactive_rules"]} == {"K1", "K2", "K3", "K4", "K5", "K6"}
    assert not (root / ".codekeel" / "baseline.json").exists()

    registry.query_service(registry.resolve_repo(None)).check(write_baseline=True)
    after = api_check(registry, None)
    assert after["ok"] and after["summary"]["baselined"] == 1
