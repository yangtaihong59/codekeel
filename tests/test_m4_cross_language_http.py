"""M4 tests: Cross-language HTTP interface nodes, providers, consumers, orient/impact, and conservation."""

from __future__ import annotations

from pathlib import Path

from codekeel.config import load_config
from codekeel.extract.http import normalize_http_path
from codekeel.index.builder import IndexBuilder
from codekeel.index.rollup import verify_edge_conservation
from codekeel.index.schema import NodeRecord, open_index_db
from codekeel.service import CodeKeelQueryService
from codekeel.view import compute_impact


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_http_path_normalization() -> None:
    assert normalize_http_path("/api/runs/{run_id}/contacts?view=1") == ("/api/runs/{}/contacts", False)
    assert normalize_http_path("/api/scenes/${kind}/${id}/view?include_manifest=false") == (
        "/api/scenes/{}/{}/view",
        False,
    )
    assert normalize_http_path("/api/items/:itemId/detail") == ("/api/items/{}/detail", False)
    assert normalize_http_path("/api/ui/{path:path}") == ("/api/ui/{}", True)
    assert normalize_http_path("/api/runs/${id}/evaluation${qs}") == ("/api/runs/{}/evaluation", False)
    assert normalize_http_path("https://example.com/api/v1/health?ok=1") == ("/api/v1/health", False)
    assert normalize_http_path("not-a-path") == (None, False)


def test_fastapi_starlette_ts_fetch_custom_clients_impact_and_conservation(tmp_path: Path) -> None:
    repo = tmp_path / "fullstack_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
thesis: Backend exposes HTTP API consumed by TypeScript frontend.
http_clients:
  - getJson
  - postJson
  - apiClient.delete
layers:
  0: {name: backend, forbid: []}
  1: {name: frontend, forbid: []}
subsystems:
  backend.api:
    layer: 0
    role: 接口
    paths: [backend/src/api]
    claim: FastAPI and Starlette HTTP endpoints.
  frontend.api:
    layer: 1
    role: 适配
    paths: [frontend/src/api]
    claim: Frontend HTTP API clients.
  frontend.ui:
    layer: 1
    role: 接口
    paths: [frontend/src/ui]
    claim: Frontend UI views.
""",
    )
    # FastAPI router with prefix + include_router prefix merging
    _write(repo, "backend/src/api/__init__.py", "")
    _write(
        repo,
        "backend/src/api/runs.py",
        '''\
class APIRouter:
    def __init__(self, prefix: str = "") -> None:
        self.prefix = prefix

    def get(self, path: str):
        return lambda fn: fn

    def post(self, path: str):
        return lambda fn: fn


router = APIRouter(prefix="/runs")


@router.get("/{run_id}")
def get_run(run_id: str) -> dict:
    """Return a single run summary."""
    return {"id": run_id}


@router.post("/{run_id}/cancel")
def cancel_run(run_id: str) -> dict:
    """Cancel an active run."""
    return {"cancelled": run_id}
''',
    )
    # Main app mounting FastAPI router + Starlette Route(...)
    _write(
        repo,
        "backend/src/api/app.py",
        """\
from api.runs import router as runs_router


class Route:
    def __init__(self, path: str, endpoint, methods=None) -> None:
        pass


class FastAPI:
    def include_router(self, router, prefix: str = "") -> None:
        pass


def delete_scene(request) -> dict:
    return {"deleted": True}


app = FastAPI()
app.include_router(runs_router, prefix="/api/v1")

routes = [
    Route("/api/v1/scenes/{scene_id}", delete_scene, methods=["DELETE"]),
]
""",
    )
    # TypeScript frontend consumers: builtin fetch, custom http_clients, dynamic URL, unmatched external URL
    _write(
        repo,
        "frontend/src/api/client.ts",
        """\
export async function getJson<T>(url: string): Promise<T> {
  const res = await fetch(url);
  return res.json();
}

export async function postJson<T>(url: string, body: unknown): Promise<T> {
  const res = await fetch(url, { method: "POST", body: JSON.stringify(body) });
  return res.json();
}

export const apiClient = {
  async delete(url: string): Promise<void> {
    await fetch(url, { method: "DELETE" });
  },
};

export async function fetchRunById(runId: string): Promise<unknown> {
  return fetch(`/api/v1/runs/${encodeURIComponent(runId)}?expand=true`);
}

export async function cancelActiveRun(runId: string): Promise<unknown> {
  return postJson(`/api/v1/runs/${runId}/cancel`, {});
}

export async function removeScene(sceneId: string): Promise<void> {
  await apiClient.delete(`/api/v1/scenes/${sceneId}`);
}

export async function fetchExternalStatus(): Promise<unknown> {
  return getJson("/external/third-party/status");
}

export async function fetchDynamic(arbitraryUrl: string): Promise<unknown> {
  return fetch(arbitraryUrl);
}
""",
    )

    builder = IndexBuilder(repo)
    res = builder.build()
    assert res.parse_errors == 0

    conn = open_index_db(builder.db_path, create=False)
    try:
        # 1. Edge conservation across L0..L3 holds with 0 dropped edges!
        conservation = verify_edge_conservation(conn)
        assert set(conservation) == {0, 1, 2, 3}

        nodes = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM nodes").fetchall()}
        edges = [dict(r) for r in conn.execute("SELECT * FROM edges").fetchall()]
        unresolved = [dict(r) for r in conn.execute("SELECT * FROM unresolved").fetchall()]
        notes = [dict(r) for r in conn.execute("SELECT * FROM notes").fetchall()]

        # 2. HTTP nodes exist with normalized IDs
        assert "http:GET /api/v1/runs/{}" in nodes
        assert "http:POST /api/v1/runs/{}/cancel" in nodes
        assert "http:DELETE /api/v1/scenes/{}" in nodes
        assert "http:GET /external/third-party/status" in nodes

        # 3. Provide edges from Python handlers (FastAPI prefix merged + Starlette Route)
        provide_pairs = {(e["src"], e["dst"]) for e in edges if e["kind"] == "provide"}
        assert ("backend/src/api/runs.py::get_run", "http:GET /api/v1/runs/{}") in provide_pairs
        assert ("backend/src/api/runs.py::cancel_run", "http:POST /api/v1/runs/{}/cancel") in provide_pairs
        assert ("backend/src/api/app.py::delete_scene", "http:DELETE /api/v1/scenes/{}") in provide_pairs

        # 4. Consume edges from TS fetch & custom http_clients
        consume_pairs = {(e["src"], e["dst"]) for e in edges if e["kind"] == "consume"}
        assert ("frontend/src/api/client.ts::fetchRunById", "http:GET /api/v1/runs/{}") in consume_pairs
        assert ("frontend/src/api/client.ts::cancelActiveRun", "http:POST /api/v1/runs/{}/cancel") in consume_pairs
        assert ("frontend/src/api/client.ts::removeScene", "http:DELETE /api/v1/scenes/{}") in consume_pairs
        assert (
            "frontend/src/api/client.ts::fetchExternalStatus",
            "http:GET /external/third-party/status",
        ) in consume_pairs

        # 5. Dynamic fetch(arbitraryUrl) recorded in unresolved(reason='动态')
        assert any(
            u["src"] == "frontend/src/api/client.ts::fetchDynamic" and u["reason"] == "动态"
            for u in unresolved
        )

        # 6. Unmatched consumer emits informational `http_unmatched` notice (does NOT fail build)
        assert any(
            nt["node_id"] == "http:GET /external/third-party/status" and nt["tag"] == "http_unmatched"
            for nt in notes
        )

        # 7. Impact on backend handler propagates through HTTP node to TS consumer file & subsystem!
        cfg = load_config(repo)
        target_node = NodeRecord(**nodes["backend/src/api/runs.py::get_run"])
        impact = compute_impact(conn, cfg, target_node)
        assert "frontend/src/api/client.ts" in impact.signature_files
        assert "frontend.api" in impact.signature_subsystems
        assert any(s.src == "frontend/src/api/client.ts::fetchRunById" for s in impact.signature_sites)
    finally:
        conn.close()

    # 8. `orient` works directly on `http:GET /api/v1/runs/{}` and backend handler
    svc = CodeKeelQueryService(repo)
    orient_http = svc.orient("http:GET /api/v1/runs/{}")
    assert orient_http.data["level"] == "L4"
    assert "fetchRunById" in orient_http.text
    assert "frontend/src/api/client.ts" in orient_http.text

    orient_handler = svc.orient("backend/src/api/runs.py::get_run")
    assert "frontend/src/api/client.ts" in orient_handler.text


def test_openapi_provider_priority_and_handler_enrichment(tmp_path: Path) -> None:
    repo = tmp_path / "openapi_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
openapi: openapi.json
layers:
  0: {name: api, forbid: []}
subsystems:
  api.server:
    layer: 0
    role: 接口
    paths: [src/server]
    claim: API server.
  web.client:
    layer: 0
    role: 适配
    paths: [web]
    claim: Web client.
""",
    )
    _write(
        repo,
        "openapi.json",
        """\
{
  "openapi": "3.0.0",
  "paths": {
    "/api/health": {
      "get": {
        "operationId": "health_check",
        "summary": "Check server health"
      }
    }
  }
}
""",
    )
    _write(
        repo,
        "src/server/health.py",
        """\
def health_check() -> dict:
    return {"ok": True}
""",
    )
    _write(
        repo,
        "web/ping.ts",
        """\
/**
 * Ping health endpoint.
 * @effects http GET /api/health
 */
export function ping(): void {
  return;
}
""",
    )

    builder = IndexBuilder(repo)
    res = builder.build()
    assert res.parse_errors == 0

    conn = open_index_db(builder.db_path, create=False)
    try:
        conservation = verify_edge_conservation(conn)
        assert set(conservation) == {0, 1, 2, 3}
        edges = [dict(r) for r in conn.execute("SELECT * FROM edges").fetchall()]
        assert any(
            e["src"] == "src/server/health.py::health_check"
            and e["dst"] == "http:GET /api/health"
            and e["kind"] == "provide"
            and e["via"] == "openapi"
            for e in edges
        )
        assert any(
            e["src"] == "web/ping.ts::ping"
            and e["dst"] == "http:GET /api/health"
            and e["kind"] == "consume"
            and e["confidence"] == "声明"
            for e in edges
        )
    finally:
        conn.close()
