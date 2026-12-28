"""Pure-stdlib stdio JSON-RPC 2.0 MCP server sharing CodeKeelQueryService with CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from codekeel import __version__
from codekeel.config import ConfigError
from codekeel.output import (
    OUTPUT_LIMIT,
    OutputLimitExceededError,
    enforce_global_limit,
    fit_json_to_budget,
    utf8_len,
)
from codekeel.service import CodeKeelQueryService
from codekeel.view import QueryError

DEFAULT_PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "codekeel_orient",
        "description": (
            "Locate a symbol, file, path:line, subsystem, home concept, or keyword and return "
            "its CodeKeel card, connections, and blast radius (影响面). Returns up to 8 candidates "
            "without guessing when ambiguous."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Symbol ID, name, path, path:line, subsystem, home concept, or keywords.",
                },
                "repo": {
                    "type": "string",
                    "description": "Optional repository root override.",
                },
                "db_path": {
                    "type": "string",
                    "description": "Optional external SQLite index path.",
                },
                "readonly_index": {
                    "type": "boolean",
                    "description": "Query existing index read-only without updating.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "codekeel_zoom",
        "description": (
            "Browse the 5-level CodeKeel architecture map (L0 system, L1 zone/subsystems, "
            "L2 subsystem card, L3 file card, L4 function/class card)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {
                    "type": "string",
                    "description": "Optional target zone, subsystem, file, or symbol.",
                },
                "level": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 4,
                    "description": "Optional zoom level 0..4.",
                },
                "repo": {"type": "string"},
                "db_path": {"type": "string"},
                "readonly_index": {"type": "boolean"},
            },
        },
    },
    {
        "name": "codekeel_trace",
        "description": (
            "Trace incoming (--in) and/or outgoing (--out) call chains up to depth 1..3 "
            "with cycle protection, confidence tags, and unresolved blind spots."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {
                    "type": "string",
                    "description": "Target function, method, or class ID/name.",
                },
                "direction": {
                    "type": "string",
                    "enum": ["both", "in", "out"],
                    "default": "both",
                },
                "depth": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3,
                    "default": 2,
                },
                "repo": {"type": "string"},
                "db_path": {"type": "string"},
                "readonly_index": {"type": "boolean"},
            },
            "required": ["node"],
        },
    },
    {
        "name": "codekeel_notes_todo",
        "description": (
            "List public functions, methods, and classes used by other subsystems that lack a "
            "docstring/TSDoc summary, ranked descending by cross-subsystem callers. Never auto-generates summaries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "subsystem": {
                    "type": "string",
                    "description": "Optional subsystem ID filter.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 20,
                    "description": "Maximum number of backlog entries to return.",
                },
                "repo": {"type": "string"},
                "db_path": {"type": "string"},
                "readonly_index": {"type": "boolean"},
            },
        },
    },
    {
        "name": "codekeel_impact",
        "description": (
            "Pre-edit impact briefing for files, modules, symbols, or --base <rev> changes: "
            "owning module boundaries, direct & transitive upstream/downstream callers, "
            "cross-language HTTP/WSF bridges, required regression tests/commands, and UI/3D verification hints."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "targets": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of file paths, subsystem IDs, or symbol IDs/names.",
                },
                "base": {
                    "type": "string",
                    "description": "Optional git base revision to inspect changed files.",
                },
                "head": {
                    "type": "string",
                    "description": "Optional git head revision paired with base.",
                },
                "depth": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3,
                    "default": 2,
                },
                "repo": {"type": "string"},
                "db_path": {"type": "string"},
                "readonly_index": {"type": "boolean"},
            },
        },
    },
    {
        "name": "codekeel_check",
        "description": (
            "Run CodeKeel deterministic architectural rules (K1-K8), planned:true pre-flight checks, "
            "baseline filtering, lockfile diff, optional --since note staleness, and fact-only depth stats."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {
                    "type": "string",
                    "description": "Optional git revision to detect functions whose body changed while notes stayed unchanged.",
                },
                "stats": {
                    "type": "boolean",
                    "description": "Include Section 8.3 fact-only module depth indicators.",
                },
                "subsystem": {
                    "type": "string",
                    "description": "Optional subsystem filter for depth stats.",
                },
                "repo": {"type": "string"},
                "db_path": {"type": "string"},
                "readonly_index": {"type": "boolean"},
            },
        },
    },
    {
        "name": "codekeel_advise",
        "description": (
            "Architecture advice drawn from the classics, with evidence, source and when to ignore it: shallow "
            "modules, mutually dependent subsystems, files that always change together across subsystems, and "
            "widely used files that keep changing. Advisory only; never fails a check. Use before restructuring."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "subsystem": {"type": "string", "description": "Only advice that involves this subsystem ID."},
                "repo": {"type": "string"},
                "db_path": {"type": "string"},
                "readonly_index": {"type": "boolean"},
            },
        },
    },
]


class CodeKeelMCPServer:
    """Stateless JSON-RPC 2.0 handler backed directly by CodeKeelQueryService."""

    def __init__(
        self,
        repo_root: str | Path = ".",
        *,
        config_path: str | Path | None = None,
        db_path: str | Path | None = None,
        readonly_index: bool = False,
    ) -> None:
        self.default_repo_root = Path(repo_root).resolve()
        self.default_config_path = Path(config_path) if config_path is not None else None
        self.default_db_path = Path(db_path) if db_path is not None else None
        self.default_readonly_index = readonly_index

    def _service_for_args(self, arguments: dict[str, Any]) -> CodeKeelQueryService:
        repo = arguments.get("repo") or self.default_repo_root
        db_path = arguments.get("db_path") if "db_path" in arguments else self.default_db_path
        readonly = (
            bool(arguments["readonly_index"])
            if "readonly_index" in arguments
            else self.default_readonly_index
        )
        return CodeKeelQueryService(
            repo,
            config_path=self.default_config_path,
            db_path=db_path,
            readonly_index=readonly,
        )

    def _error_response(self, req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    def _ok_response(self, req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": result,
        }

    def _handle_tool_call(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str) or not name:
            return self._error_response(req_id, -32602, "Missing tool name")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return self._error_response(req_id, -32602, "Tool arguments must be an object")

        try:
            service = self._service_for_args(arguments)
            if name == "codekeel_orient":
                query = arguments.get("query")
                if not isinstance(query, str) or not query.strip():
                    return self._error_response(req_id, -32602, "'query' must be a non-empty string")
                result = service.orient(query)
            elif name == "codekeel_zoom":
                node = arguments.get("node")
                if node is not None and not isinstance(node, str):
                    return self._error_response(req_id, -32602, "'node' must be a string")
                level = arguments.get("level")
                if level is not None and (isinstance(level, bool) or not isinstance(level, int)):
                    return self._error_response(req_id, -32602, "'level' must be an integer 0..4")
                result = service.zoom(node=node, level=level)
            elif name == "codekeel_trace":
                node = arguments.get("node")
                if not isinstance(node, str) or not node.strip():
                    return self._error_response(req_id, -32602, "'node' must be a non-empty string")
                direction = str(arguments.get("direction") or "both")
                depth_raw = arguments.get("depth", 2)
                if isinstance(depth_raw, bool) or not isinstance(depth_raw, int):
                    return self._error_response(req_id, -32602, "'depth' must be an integer 1..3")
                result = service.trace(node, direction=direction, depth=depth_raw)
            elif name == "codekeel_notes_todo":
                subsystem = arguments.get("subsystem")
                if subsystem is not None and not isinstance(subsystem, str):
                    return self._error_response(req_id, -32602, "'subsystem' must be a string")
                limit_raw = arguments.get("limit", 20)
                if isinstance(limit_raw, bool) or not isinstance(limit_raw, int):
                    return self._error_response(req_id, -32602, "'limit' must be an integer")
                result = service.notes_todo(subsystem=subsystem, limit=limit_raw)
            elif name == "codekeel_impact":
                raw_targets = arguments.get("targets") or []
                if not isinstance(raw_targets, list) or not all(isinstance(t, str) for t in raw_targets):
                    return self._error_response(req_id, -32602, "'targets' must be a list of strings")
                base = arguments.get("base")
                if base is not None and not isinstance(base, str):
                    return self._error_response(req_id, -32602, "'base' must be a string")
                head = arguments.get("head")
                if head is not None and not isinstance(head, str):
                    return self._error_response(req_id, -32602, "'head' must be a string")
                depth_raw = arguments.get("depth", 2)
                if isinstance(depth_raw, bool) or not isinstance(depth_raw, int):
                    return self._error_response(req_id, -32602, "'depth' must be an integer 1..3")
                result = service.impact(raw_targets, base=base, head=head, depth=depth_raw)
            elif name == "codekeel_check":
                since = arguments.get("since")
                if since is not None and not isinstance(since, str):
                    return self._error_response(req_id, -32602, "'since' must be a string")
                subsystem = arguments.get("subsystem")
                if subsystem is not None and not isinstance(subsystem, str):
                    return self._error_response(req_id, -32602, "'subsystem' must be a string")
                stats_flag = bool(arguments.get("stats", False))
                result, _ = service.check(since=since, stats=stats_flag, subsystem=subsystem)
            elif name == "codekeel_advise":
                subsystem = arguments.get("subsystem")
                if subsystem is not None and not isinstance(subsystem, str):
                    return self._error_response(req_id, -32602, "'subsystem' must be a string")
                result = service.advise(subsystem=subsystem)
            else:
                return self._error_response(req_id, -32602, f"Unknown tool: {name}")

            # Enforce global 32 KiB cap on the WHOLE tool result (text + structuredContent);
            # MCP is never redirected to a regular file (Section 5.1).
            enforce_global_limit(result.text, limit=OUTPUT_LIMIT, allow_file_bypass=False)
            text_cost = utf8_len(json.dumps(result.text, ensure_ascii=False))
            structured = fit_json_to_budget(
                result.data,
                max(1024, OUTPUT_LIMIT - text_cost - 512),
                serializer=lambda d: json.dumps(d, ensure_ascii=False),
                follow_up="使用 CLI `codekeel --json ... > file.json` 获取完整数据",
            )
            payload = {
                "content": [{"type": "text", "text": result.text}],
                "structuredContent": structured,
                "isError": False,
            }
            enforce_global_limit(
                json.dumps(payload, ensure_ascii=False), limit=OUTPUT_LIMIT, allow_file_bypass=False
            )
            return self._ok_response(req_id, payload)
        except (QueryError, ConfigError, OutputLimitExceededError, FileNotFoundError, OSError, ValueError) as exc:
            return self._ok_response(
                req_id,
                {
                    "content": [{"type": "text", "text": f"error: {exc}"}],
                    "isError": True,
                },
            )

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request/notification; return None for notifications."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._error_response(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid Request")

        method = message.get("method")
        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params") or {}

        if not isinstance(method, str):
            return self._error_response(req_id, -32600, "Missing method") if has_id else None

        # Notifications have no id and expect no reply
        if not has_id or method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_proto = (
                params.get("protocolVersion")
                if isinstance(params, dict) and isinstance(params.get("protocolVersion"), str)
                else DEFAULT_PROTOCOL_VERSION
            )
            return self._ok_response(
                req_id,
                {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "codekeel", "version": __version__},
                },
            )

        if method == "ping":
            return self._ok_response(req_id, {})

        if method == "tools/list":
            return self._ok_response(req_id, {"tools": TOOL_DEFINITIONS})

        if method == "tools/call":
            if not isinstance(params, dict):
                return self._error_response(req_id, -32602, "params must be an object")
            return self._handle_tool_call(req_id, params)

        return self._error_response(req_id, -32601, f"Method not found: {method}")


def _read_message(in_stream: BinaryIO) -> tuple[dict[str, Any] | None, bool, bool]:
    """Read one JSON-RPC message supporting both newline-delimited JSON and Content-Length framing.

    Returns `(parsed_dict_or_None, use_content_length, is_eof)`.
    Raises `json.JSONDecodeError` or `ValueError` on malformed framing.
    """
    while True:
        line = in_stream.readline()
        if line == b"":
            return None, False, True
        if line.strip() == b"":
            continue

        if line.lower().startswith(b"content-length:"):
            raw_len = line.split(b":", 1)[1].strip()
            content_length = int(raw_len)
            # Consume remaining headers until blank line
            while True:
                hdr = in_stream.readline()
                if hdr in (b"", b"\r\n", b"\n"):
                    break
            body = in_stream.read(content_length)
            if len(body) < content_length:
                return None, True, True
            return json.loads(body.decode("utf-8")), True, False

        return json.loads(line.decode("utf-8")), False, False


def _write_message(out_stream: BinaryIO, response: dict[str, Any], *, use_content_length: bool) -> None:
    payload = json.dumps(response, ensure_ascii=False).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
        out_stream.write(header + payload)
    else:
        out_stream.write(payload + b"\n")
    out_stream.flush()


def run_mcp_server(
    *,
    repo_root: str | Path = ".",
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    readonly_index: bool = False,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> None:
    """Run the stdio MCP JSON-RPC 2.0 loop until EOF."""
    reader = sys.stdin.buffer if in_stream is None else in_stream
    writer = sys.stdout.buffer if out_stream is None else out_stream
    server = CodeKeelMCPServer(
        repo_root=repo_root,
        config_path=config_path,
        db_path=db_path,
        readonly_index=readonly_index,
    )

    while True:
        use_cl = False
        try:
            msg, use_cl, is_eof = _read_message(reader)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            err = server._error_response(None, -32700, f"Parse error: {exc}")
            _write_message(writer, err, use_content_length=use_cl)
            continue

        if is_eof or msg is None:
            break

        resp = server.handle_message(msg)
        if resp is not None:
            _write_message(writer, resp, use_content_length=use_cl)
