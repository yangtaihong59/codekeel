"""M2 end-to-end tests: CLI subcommands, exit codes, external --db-path, and stdio MCP parity."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

from codekeel.config import load_config
from codekeel.mcp_server import run_mcp_server


def _run_cli(args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    src_path = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    return subprocess.run(
        [sys.executable, "-m", "codekeel.cli", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _make_sample_repo(root: Path) -> Path:
    (root / "src" / "demo" / "core").mkdir(parents=True)
    (root / "src" / "demo" / "api").mkdir(parents=True)
    (root / "src" / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "demo" / "core" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "demo" / "api" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "demo" / "core" / "calc.py").write_text(
        '''"""核心计算。"""


def compute_score(value: int) -> int:
    """计算归一化得分。

    Invariant: 返回值恒非负。
    """
    return max(0, value * 2)
''',
        encoding="utf-8",
    )
    (root / "src" / "demo" / "api" / "handler.py").write_text(
        '''"""接口层。"""
from demo.core.calc import compute_score


def handle_score(value: int) -> int:
    """处理评分请求。"""
    return compute_score(value)
''',
        encoding="utf-8",
    )
    return root


def test_cli_init_refuses_overwrite_without_force_and_validates_yaml(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "repo")

    # Initial `codekeel init`
    r1 = _run_cli(["init", "--repo", str(repo), "--json"])
    assert r1.returncode == 0, r1.stderr
    payload = json.loads(r1.stdout)
    assert payload["ok"] is True
    assert payload["schema"] == "codekeel.v2"
    yaml_path = repo / "codekeel.yaml"
    assert yaml_path.is_file()

    # Generated YAML must load cleanly through M1 config parser
    cfg = load_config(repo)
    assert cfg.auto_partitioned is False
    assert len(cfg.subsystems) >= 2

    # Second `codekeel init` without --force must exit 2
    r2 = _run_cli(["init", "--repo", str(repo)])
    assert r2.returncode == 2
    assert "已存在" in r2.stderr

    # With --force succeeds
    r3 = _run_cli(["init", "--repo", str(repo), "--force"])
    assert r3.returncode == 0


def test_cli_orient_zoom_trace_and_external_db_path(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "readonly_repo")
    ext_db = tmp_path / "external_cache" / "index.db"

    # Run with --db-path outside repo -> repo must NOT get a `.codekeel/` directory
    r_zoom = _run_cli(["zoom", "--level", "0", "--repo", str(repo), "--db-path", str(ext_db)])
    assert r_zoom.returncode == 0, r_zoom.stderr
    assert ext_db.is_file()
    assert not (repo / ".codekeel").exists()
    assert "系统总览 (L0)" in r_zoom.stdout

    # Orient text & JSON
    r_orient_txt = _run_cli(["orient", "compute_score", "--repo", str(repo), "--db-path", str(ext_db)])
    assert r_orient_txt.returncode == 0, r_orient_txt.stderr
    assert "计算归一化得分" in r_orient_txt.stdout
    assert "影响面" in r_orient_txt.stdout

    r_orient_json = _run_cli(
        ["orient", "compute_score", "--json", "--repo", str(repo), "--db-path", str(ext_db)]
    )
    assert r_orient_json.returncode == 0, r_orient_json.stderr
    orient_data = json.loads(r_orient_json.stdout)
    assert orient_data["level"] == "L4"
    assert orient_data["name"] == "compute_score"
    assert orient_data["callers_total"] == 1

    # Trace JSON
    r_trace = _run_cli(
        ["trace", "compute_score", "--in", "--depth", "2", "--json", "--repo", str(repo), "--db-path", str(ext_db)]
    )
    assert r_trace.returncode == 0, r_trace.stderr
    trace_data = json.loads(r_trace.stdout)
    assert trace_data["direction"] == "in"
    assert len(trace_data["in_hops"]) == 1
    assert trace_data["in_hops"][0]["neighbor_name"] == "handle_score"

    # Non-existent repo -> exit code 2
    r_bad = _run_cli(["zoom", "--repo", str(tmp_path / "does_not_exist")])
    assert r_bad.returncode == 2


def test_cli_exit_code_3_on_output_exceeding_32kib_vs_regular_file(tmp_path: Path) -> None:
    # Build a repo with huge JSON payload (many symbols in one file -> JSON exceeds 32 KiB)
    repo = tmp_path / "big_json_repo"
    repo.mkdir()
    lines = ['"""超大文件用于触发 --json 超过 32 KiB 保护。"""\n']
    for i in range(250):
        lines.append(
            f'def long_function_name_{i:03d}(param_one: int, param_two: str) -> str:\n'
            f'    """这是第 {i:03d} 个公开函数的较长说明文本，用于放大结构化 JSON 输出体积。"""\n'
            f'    return str(param_one) + param_two\n'
        )
    (repo / "huge.py").write_text("\n".join(lines), encoding="utf-8")

    # Piped stdout (NOT a regular file) -> must fail with exit code 3!
    r_pipe = _run_cli(["zoom", "huge.py", "--level", "3", "--json", "--repo", str(repo)])
    assert r_pipe.returncode == 3
    assert r_pipe.stdout == ""
    assert "超过上限" in r_pipe.stderr

    # Redirected directly to a regular file -> allowed (exit code 0)!
    out_file = tmp_path / "out.json"
    env = dict(os.environ)
    src_path = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    with out_file.open("w", encoding="utf-8") as fh:
        r_file = subprocess.run(
            [sys.executable, "-m", "codekeel.cli", "zoom", "huge.py", "--level", "3", "--json", "--repo", str(repo)],
            stdout=fh,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            check=False,
        )
    assert r_file.returncode == 0, r_file.stderr
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    assert parsed["level"] == "L3"
    assert len(parsed["symbols"]) == 250


def test_mcp_stdio_roundtrip_matches_cli_identically(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "mcp_repo")
    ext_db = tmp_path / "mcp_cache" / "index.db"

    # First capture CLI outputs as ground truth
    cli_orient = json.loads(
        _run_cli(["orient", "compute_score", "--json", "--repo", str(repo), "--db-path", str(ext_db)]).stdout
    )
    cli_orient_txt = _run_cli(
        ["orient", "compute_score", "--repo", str(repo), "--db-path", str(ext_db)]
    ).stdout.rstrip("\n")
    cli_zoom = json.loads(
        _run_cli(["zoom", "--level", "0", "--json", "--repo", str(repo), "--db-path", str(ext_db)]).stdout
    )
    cli_trace = json.loads(
        _run_cli(["trace", "compute_score", "--in", "--depth", "2", "--json", "--repo", str(repo), "--db-path", str(ext_db)]).stdout
    )

    # Spawn stdio MCP server over subprocess (newline-delimited JSON-RPC 2.0)
    env = dict(os.environ)
    src_path = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "codekeel_orient", "arguments": {"query": "compute_score"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "codekeel_zoom", "arguments": {"level": 0}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "codekeel_trace",
                "arguments": {"node": "compute_score", "direction": "in", "depth": 2},
            },
        },
    ]
    stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"

    proc = subprocess.run(
        [sys.executable, "-m", "codekeel.cli", "mcp", "--repo", str(repo), "--db-path", str(ext_db)],
        input=stdin_payload,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    # 5 responses (notifications/initialized produces no response)
    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5]

    # initialize
    assert responses[0]["result"]["serverInfo"]["name"] == "codekeel"
    assert "tools" in responses[0]["result"]["capabilities"]

    # tools/list
    tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
    assert tool_names == {
        "codekeel_orient",
        "codekeel_zoom",
        "codekeel_trace",
        "codekeel_impact",
        "codekeel_notes_todo",
        "codekeel_check",
        "codekeel_advise",
    }

    # tools/call parity with CLI
    assert responses[2]["result"]["isError"] is False
    assert responses[2]["result"]["structuredContent"] == cli_orient
    assert responses[2]["result"]["content"][0]["text"] == cli_orient_txt

    assert responses[3]["result"]["isError"] is False
    assert responses[3]["result"]["structuredContent"] == cli_zoom

    assert responses[4]["result"]["isError"] is False
    assert responses[4]["result"]["structuredContent"] == cli_trace


def test_mcp_content_length_framing_roundtrip(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path / "cl_repo")
    req = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "codekeel_orient", "arguments": {"query": "compute_score"}}}
    body = json.dumps(req, ensure_ascii=False).encode("utf-8")
    framed = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body

    in_buf = io.BytesIO(framed)
    out_buf = io.BytesIO()
    run_mcp_server(repo_root=repo, in_stream=in_buf, out_stream=out_buf)

    raw_out = out_buf.getvalue()
    assert raw_out.startswith(b"Content-Length: ")
    header, resp_body = raw_out.split(b"\r\n\r\n", 1)
    declared_len = int(header.split(b":", 1)[1].strip())
    assert len(resp_body) == declared_len
    parsed = json.loads(resp_body.decode("utf-8"))
    assert parsed["id"] == 7
    assert parsed["result"]["structuredContent"]["name"] == "compute_score"


def test_mcp_structured_content_is_importance_truncated_within_32kib(tmp_path: Path) -> None:
    """MCP has no file-redirect escape hatch: the whole tool result must stay <= 32 KiB.

    The text card is already level-budgeted; the structured payload (full impact sites,
    callers, symbols) must be importance-truncated with explicit omission counts rather
    than silently exceeding the cap (Section 5.1).
    """
    repo = tmp_path / "hot_repo"
    repo.mkdir()
    (repo / "hub.py").write_text(
        'def hub(value: int) -> int:\n    """被大量调用的中心函数。"""\n    return value\n',
        encoding="utf-8",
    )
    for i in range(40):
        body = ["from hub import hub", ""]
        for j in range(15):
            body.append(f"def caller_{i:02d}_{j:02d}_with_a_long_descriptive_name(x: int) -> int:")
            body.append("    return hub(x) + hub(x + 1)")
        (repo / f"user_{i:02d}.py").write_text("\n".join(body) + "\n", encoding="utf-8")

    # Full data is larger than 32 KiB when written to a regular file.
    out_file = tmp_path / "full.json"
    env = dict(os.environ)
    src_path = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    with out_file.open("w", encoding="utf-8") as fh:
        r_file = subprocess.run(
            [sys.executable, "-m", "codekeel.cli", "trace", "hub", "--in", "--depth", "1", "--json", "--repo", str(repo)],
            stdout=fh, stderr=subprocess.PIPE, text=True, env=env, check=False,
        )
    assert r_file.returncode == 0, r_file.stderr
    full = json.loads(out_file.read_text(encoding="utf-8"))
    assert len(full["in_hops"]) == 1200  # 600 callers x 2 call sites
    assert len(out_file.read_bytes()) > 32 * 1024

    req = {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": "codekeel_trace", "arguments": {"node": "hub", "direction": "in", "depth": 1}},
    }
    in_buf = io.BytesIO((json.dumps(req) + "\n").encode("utf-8"))
    out_buf = io.BytesIO()
    run_mcp_server(repo_root=repo, in_stream=in_buf, out_stream=out_buf)
    raw = out_buf.getvalue()
    assert len(raw) <= 32 * 1024
    resp = json.loads(raw.decode("utf-8"))
    result = resp["result"]
    assert result["isError"] is False
    structured = result["structuredContent"]
    assert structured["truncated"] is True
    assert structured["json_omitted"]["in_hops"] > 0
    assert len(structured["in_hops"]) + structured["json_omitted"]["in_hops"] == 1200
    assert "json_follow_up" in structured
    # Kept hops are the importance-ordered head of the full list.
    assert structured["in_hops"] == full["in_hops"][: len(structured["in_hops"])]
