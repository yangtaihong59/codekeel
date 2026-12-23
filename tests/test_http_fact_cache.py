"""HTTP interfaces must come from cached per-file facts, and stay identical to a fresh build."""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path

import pytest

from codekeel.index.builder import IndexBuilder

_CONFIG = """\
schema: codekeel.v2
thesis: One service with a client.
layers:
  0: {name: app, forbid: []}
subsystems:
  app:
    layer: 0
    role: 接口
    paths: [pkg]
    claim: HTTP service.
"""

_REPO = {
    "pkg/__init__.py": "",
    "pkg/runs.py": (
        "from fastapi import APIRouter\n\n"
        "router = APIRouter(prefix='/runs')\n\n\n"
        "@router.get('/{run_id}')\n"
        "def read_run(run_id: str) -> dict:\n"
        "    return {}\n"
    ),
    "pkg/app.py": (
        "from fastapi import FastAPI\n\n"
        "from pkg.runs import router\n\n"
        "app = FastAPI()\n"
        "app.include_router(router, prefix='/api')\n"
    ),
    "pkg/handlers.py": "def health(request) -> str:\n    return 'ok'\n",
    "pkg/table.py": (
        "from starlette.routing import Route\n\n"
        "from pkg.handlers import health\n\n"
        "ROUTES = [Route('/health', health, methods=['GET', 'HEAD'])]\n"
    ),
    "pkg/client.py": (
        "def load(api, run_id: str, url: str) -> None:\n"
        "    api.request_json(f'/api/runs/{run_id}')\n"
        "    api.request_json(url)\n"
    ),
}


def _write_repo(root: Path, files: dict[str, str], config: str) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (root / "codekeel.yaml").write_text(config, encoding="utf-8")
    return root


def _dump(db: Path) -> dict[str, list[tuple]]:
    """Every resolver output table; file_facts is a cache keyed by path and is compared too."""
    tables = ("nodes", "edges", "unresolved", "notes", "files", "file_facts", "meta")
    with sqlite3.connect(db) as conn:
        return {t: sorted(conn.execute(f"SELECT * FROM {t}").fetchall(), key=repr) for t in tables}


def _provides(db: Path) -> set[tuple[str, str]]:
    with sqlite3.connect(db) as conn:
        return set(conn.execute("SELECT src, dst FROM edges WHERE kind = 'provide'"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _write_repo(tmp_path / "repo", _REPO, _CONFIG + "http_clients: [request_json]\n")


_HEALTH = {("pkg/handlers.py::health", "http:GET /health"), ("pkg/handlers.py::health", "http:HEAD /health")}
_RUN = {("pkg/runs.py::read_run", "http:GET /api/runs/{}")}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        pytest.param(
            {"pkg/app.py": _REPO["pkg/app.py"].replace("'/api'", "'/v2'")},
            _HEALTH | {("pkg/runs.py::read_run", "http:GET /v2/runs/{}")},
            id="include-prefix-file-changed",
        ),
        pytest.param(
            {"pkg/runs.py": _REPO["pkg/runs.py"].replace("'/runs'", "'/jobs'")},
            _HEALTH | {("pkg/runs.py::read_run", "http:GET /api/jobs/{}")},
            id="router-prefix-file-changed",
        ),
        pytest.param(
            # The unchanged route table still names `health`, which its module no longer defines.
            {"pkg/handlers.py": "def ping(request) -> str:\n    return 'ok'\n"},
            _RUN | {("pkg/table.py", "http:GET /health"), ("pkg/table.py", "http:HEAD /health")},
            id="handler-file-changed",
        ),
        pytest.param(
            {"pkg/app.py": None},
            _HEALTH | {("pkg/runs.py::read_run", "http:GET /runs/{}")},
            id="mounting-file-deleted",
        ),
        pytest.param(
            {
                "pkg/admin.py": (
                    "from pkg import runs\nfrom pkg.app import app\n\n"
                    "app.include_router(runs.router, prefix='/admin')\n"
                )
            },
            _HEALTH | _RUN | {("pkg/runs.py::read_run", "http:GET /admin/runs/{}")},
            id="mounting-file-added",
        ),
    ],
)
def test_incremental_http_graph_equals_fresh_build(
    repo: Path, tmp_path: Path, changes: dict[str, str | None], expected: set[tuple[str, str]]
) -> None:
    incremental = tmp_path / "incremental.db"
    IndexBuilder(repo, db_path=incremental).build()
    assert _provides(incremental) == _HEALTH | _RUN

    for rel, content in changes.items():
        if content is None:
            (repo / rel).unlink()
        else:
            (repo / rel).write_text(content, encoding="utf-8")
    IndexBuilder(repo, db_path=incremental).build()
    fresh = tmp_path / "fresh.db"
    IndexBuilder(repo, db_path=fresh).build()

    assert _provides(incremental) == expected
    assert _dump(incremental) == _dump(fresh)


def test_incremental_build_parses_only_the_changed_file(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parsed: list[str] = []
    real_parse = ast.parse

    def spy(source, filename="<unknown>", *args, **kwargs):
        if str(filename).endswith(".py"):
            parsed.append(str(filename))
        return real_parse(source, filename, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", spy)
    builder = IndexBuilder(repo)
    builder.build()
    assert sorted(parsed) == sorted(_REPO)  # a first build parses each file once, not once per pass

    parsed.clear()
    (repo / "pkg/app.py").write_text(_REPO["pkg/app.py"] + "# touched\n", encoding="utf-8")
    builder.build()
    assert parsed == ["pkg/app.py"]


def test_changing_http_clients_re_reads_unchanged_files(tmp_path: Path) -> None:
    repo = _write_repo(tmp_path / "repo", _REPO, _CONFIG)
    builder = IndexBuilder(repo)

    def consumed() -> set[tuple[str, str]]:
        builder.build()
        with sqlite3.connect(builder.db_path) as conn:
            return set(conn.execute("SELECT src, dst FROM edges WHERE kind = 'consume'"))

    def dynamic() -> int:
        with sqlite3.connect(builder.db_path) as conn:
            return conn.execute(
                "SELECT count(*) FROM unresolved WHERE called_name = 'api.request_json' AND reason = '动态' AND line = 3"
            ).fetchone()[0]

    assert consumed() == set()  # not a configured client, so its URL-looking argument means nothing
    baseline_dynamic = dynamic()

    (repo / "codekeel.yaml").write_text(_CONFIG + "http_clients: [request_json]\n", encoding="utf-8")
    assert consumed() == {("pkg/client.py::load", "http:GET /api/runs/{}")}
    assert dynamic() == baseline_dynamic + 1  # the non-literal URL is reported, not dropped

    (repo / "codekeel.yaml").write_text(_CONFIG, encoding="utf-8")
    assert consumed() == set()


def test_index_written_by_an_older_extractor_is_reported_stale(repo: Path) -> None:
    builder = IndexBuilder(repo)
    builder.build()
    assert builder.check_staleness().is_stale is False

    with sqlite3.connect(builder.db_path) as conn:
        conn.execute("UPDATE meta SET value = 'old' WHERE key = 'facts_version'")
    # Queries only rebuild when told the index is stale, so the version must count even if no file changed.
    assert set(builder.check_staleness().modified) == set(_REPO)
    builder.build()
    assert builder.check_staleness().is_stale is False


def test_routes_defined_inside_a_block_are_found(tmp_path: Path) -> None:
    source = (
        "import os\nfrom fastapi import FastAPI\n\napp = FastAPI()\n"
        "if os.environ.get('DEBUG'):\n    @app.get('/debug')\n    def debug() -> str:\n        return 'ok'\n"
    )
    repo = _write_repo(tmp_path / "repo", {"pkg/app.py": source}, _CONFIG)
    builder = IndexBuilder(repo)
    builder.build()
    assert _provides(builder.db_path) == {("pkg/app.py::debug", "http:GET /debug")}


def test_request_matching_two_routes_equally_names_both(tmp_path: Path) -> None:
    source = (
        "from fastapi import FastAPI\n\napp = FastAPI()\n\n"
        "@app.get('/{kind}/latest')\ndef by_kind(kind: str): ...\n\n"
        "@app.get('/runs/{rid}')\ndef by_run(rid: str): ...\n"
    )
    client = "def load(api):\n    api.request_json('/runs/latest')\n"
    files = {"pkg/app.py": source, "pkg/client.py": client}
    repo = _write_repo(tmp_path / "repo", files, _CONFIG + "http_clients: [request_json]\n")
    builder = IndexBuilder(repo)
    builder.build()
    with sqlite3.connect(builder.db_path) as conn:
        (text,) = conn.execute("SELECT text FROM notes WHERE tag = 'http_unmatched'").fetchone()
    assert "GET /runs/{}" in text and "GET /{}/latest" in text and "外部服务" not in text
