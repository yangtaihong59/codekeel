"""Standalone read-only HTTP server (`codekeel serve`) sharing the zero-build frontend core."""

from __future__ import annotations

import json
import mimetypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from codekeel.graph_view import api_graph
from codekeel.repos import (
    AmbiguousRepoError,
    RepoLookupError,
    RepoRegistry,
    RepoSecurityError,
    api_advise,
    api_card,
    api_check,
    api_edge_drilldown,
    api_list_repos,
    api_resolve_link,
    api_suggest_split,
    api_tree,
)
from codekeel.view import QueryError

WEB_DIR = Path(__file__).resolve().parent / "web"

_STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/vendor/elk.bundled.js": ("vendor/elk.bundled.js", "application/javascript; charset=utf-8"),
    "/codekeel-core.js": ("codekeel-core.js", "application/javascript; charset=utf-8"),
    "/codekeel-graph.js": ("codekeel-graph.js", "application/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/codekeel.css": ("codekeel.css", "text/css; charset=utf-8"),
}

_CSP_HEADER = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:"
)


def create_server(
    registry: RepoRegistry,
    *,
    host: str = "127.0.0.1",
    port: int = 8799,
) -> ThreadingHTTPServer:
    """Create a read-only ThreadingHTTPServer backed by `registry`."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", _CSP_HEADER)
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, filename: str, content_type: str) -> None:
            fpath = WEB_DIR / filename
            if not fpath.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Asset missing: {filename}"})
                return
            body = fpath.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", _CSP_HEADER)
            self.end_headers()
            self.wfile.write(body)

        def _reject_write(self) -> None:
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "error": "CodeKeel HTTP 服务为只读模式，仅支持 GET/HEAD 请求"},
            )

        do_POST = _reject_write
        do_PUT = _reject_write
        do_PATCH = _reject_write
        do_DELETE = _reject_write

        def do_HEAD(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path in _STATIC_FILES or parsed.path.startswith("/api/codekeel/"):
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Security-Policy", _CSP_HEADER)
                self.end_headers()
            else:
                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            route = parsed.path
            qs = parse_qs(parsed.query, keep_blank_values=False)

            def _q(key: str) -> str | None:
                vals = qs.get(key)
                return vals[0] if vals else None

            if route == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                return

            if route in _STATIC_FILES:
                fname, ctype = _STATIC_FILES[route]
                self._send_static(fname, ctype)
                return

            try:
                if route == "/api/codekeel/repos":
                    self._send_json(HTTPStatus.OK, api_list_repos(registry))
                    return

                if route == "/api/codekeel/tree":
                    payload = api_tree(registry, _q("repo"), parent=_q("parent"))
                    self._send_json(HTTPStatus.OK, payload)
                    return

                if route == "/api/codekeel/graph":
                    lvl_raw = _q("level")
                    lvl = int(lvl_raw) if lvl_raw is not None else None
                    payload = api_graph(registry, _q("repo"), level=lvl, scope=_q("scope"))
                    self._send_json(HTTPStatus.OK, payload)
                    return

                if route == "/api/codekeel/card":
                    lvl_raw = _q("level")
                    lvl = int(lvl_raw) if lvl_raw is not None else None
                    payload = api_card(
                        registry,
                        _q("repo"),
                        node=_q("node"),
                        query=_q("query"),
                        level=lvl,
                    )
                    self._send_json(HTTPStatus.OK, payload)
                    return

                if route == "/api/codekeel/edge-drilldown":
                    src = _q("src") or ""
                    dst = _q("dst") or ""
                    from_lvl = int(_q("from_level") or "0")
                    to_raw = _q("to_level")
                    to_lvl = int(to_raw) if to_raw is not None else None
                    if not src or not dst:
                        raise QueryError("edge-drilldown 需要 src 和 dst 参数")
                    payload = api_edge_drilldown(
                        registry,
                        _q("repo"),
                        src=src,
                        dst=dst,
                        from_level=from_lvl,
                        to_level=to_lvl,
                    )
                    self._send_json(HTTPStatus.OK, payload)
                    return

                if route == "/api/codekeel/check":
                    stats_flag = (_q("stats") or "").lower() in ("1", "true", "yes")
                    payload = api_check(registry, _q("repo"), stats=stats_flag)
                    self._send_json(HTTPStatus.OK, payload)
                    return

                if route == "/api/codekeel/advise":
                    self._send_json(HTTPStatus.OK, api_advise(registry, _q("repo")))
                    return

                if route == "/api/codekeel/suggest-split":
                    target = _q("target") or ""
                    if not target:
                        raise QueryError("suggest-split 需要 target 参数")
                    self._send_json(HTTPStatus.OK, api_suggest_split(registry, _q("repo"), target=target))
                    return

                if route == "/api/codekeel/link":
                    repo = _q("repo") or ""
                    sub = _q("subsystem") or ""
                    sym = _q("symbol")
                    payload = api_resolve_link(registry, repo=repo, subsystem=sub, symbol=sym)
                    status = HTTPStatus.OK if payload.get("ok") else HTTPStatus.NOT_FOUND
                    self._send_json(status, payload)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"未知路径：{route}"})

            except AmbiguousRepoError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": str(exc), "candidates": exc.candidates},
                )
            except RepoSecurityError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except RepoLookupError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
            except (QueryError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    server = ThreadingHTTPServer((host, port), _Handler)
    server.daemon_threads = True
    return server


def run_serve(
    registry: RepoRegistry,
    *,
    host: str = "127.0.0.1",
    port: int = 8799,
) -> None:
    """Start the standalone read-only CodeKeel HTTP view server until interrupted."""
    server = create_server(registry, host=host, port=port)
    actual_host, actual_port = server.server_address[:2]
    print(f"CodeKeel 只读视图服务已启动：http://{actual_host}:{actual_port}/（Ctrl+C 退出）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
