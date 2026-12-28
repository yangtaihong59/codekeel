"""Tests for Stage 3: agent pre-edit `codekeel impact` query, regression test mapping & UI/3D hints."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from codekeel.cli import main as cli_main
from codekeel.index.shared_cache import CACHE_ENV_VAR
from codekeel.mcp_server import CodeKeelMCPServer
from codekeel.service import CodeKeelQueryService


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _make_fullstack_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "fullstack"
    repo.mkdir()
    _write(
        repo,
        "codekeel.yaml",
        """schema: codekeel.v2
thesis: Fullstack impact test repo
library_groups:
  web: [fastapi]
  db: [sqlite3]
layers:
  0: {name: core, forbid: [web, db]}
  1: {name: app, forbid: [web]}
  2: {name: web, forbid: []}
subsystems:
  backend.core:
    layer: 0
    role: 领域
    paths: [backend/core]
    claim: Core pricing math
    home: [pricing_kernel]
    may_use: []
    verify_hints:
      - 保持纯函数零副作用
  backend.app:
    layer: 1
    role: 用例
    paths: [backend/app]
    claim: Order service
  backend.api:
    layer: 2
    role: 接口
    paths: [backend/api]
    claim: FastAPI endpoints
  frontend.ui_logistics:
    layer: 2
    role: 接口
    paths: [frontend/src/ui/logistics]
    claim: Logistics narrow table window
  frontend.spatial:
    layer: 2
    role: 适配
    paths: [frontend/src/spatial]
    claim: Cesium 3D globe renderer
  tooling.tests:
    layer: 2
    role: 工具
    paths: [backend/tests, frontend/tests]
    claim: Automated test suite
test_mappings:
  - match: [backend.core]
    tests: [backend/tests/test_smoke_e2e.py]
    command: pytest backend/tests/test_smoke_e2e.py -q
verification_rules:
  - id: custom_pricing_invariant
    match: [backend.core]
    title: 定价守恒核验
    checks:
      - 确认四舍五入精度误差 <= 0.01
""",
    )
    _write(repo, "backend/core/__init__.py", "")
    _write(
        repo,
        "backend/core/pricing.py",
        "def compute_total_price(qty: int, unit: int) -> int:\n    return qty * unit\n",
    )
    _write(repo, "backend/app/__init__.py", "")
    _write(
        repo,
        "backend/app/orders.py",
        "from backend.core.pricing import compute_total_price\n\ndef create_order(qty: int) -> int:\n    return compute_total_price(qty, 10)\n",
    )
    _write(repo, "backend/api/__init__.py", "")
    _write(
        repo,
        "backend/api/routes.py",
        "from fastapi import FastAPI\nfrom backend.app.orders import create_order\n\napp = FastAPI()\n\n@app.get('/api/orders/quote')\ndef get_quote() -> dict:\n    return {'total': create_order(3)}\n",
    )
    _write(
        repo,
        "frontend/src/ui/logistics/LogisticsTableWindow.tsx",
        "export async function loadQuote() {\n  return fetch('/api/orders/quote');\n}\nexport function LogisticsTableWindow() {\n  return '<table><thead><tr><th>Depot</th></tr></thead></table>';\n}\n",
    )
    _write(
        repo,
        "frontend/src/ui/styles/primitives.css",
        ".af-table-wrap thead th { position: sticky; top: 0; }\n",
    )
    _write(
        repo,
        "frontend/src/spatial/CameraRig.ts",
        "export function moveCesiumCamera(lat: number, lon: number): number {\n  return lat + lon;\n}\n",
    )
    # Direct test of backend.core
    _write(
        repo,
        "backend/tests/test_pricing.py",
        "from backend.core.pricing import compute_total_price\n\ndef test_price():\n    assert compute_total_price(2, 5) == 10\n",
    )
    # Caller test of backend.app
    _write(
        repo,
        "backend/tests/test_orders.py",
        "from backend.app.orders import create_order\n\ndef test_order():\n    assert create_order(2) == 20\n",
    )
    # Configured extra test
    _write(
        repo,
        "backend/tests/test_smoke_e2e.py",
        "def test_smoke():\n    assert True\n",
    )
    # Non-indexed .mjs contract test referencing LogisticsTableWindow and primitives.css via readFileSync
    _write(
        repo,
        "frontend/tests/unit/logistics-table.test.mjs",
        "import test from 'node:test';\nimport fs from 'node:fs';\nconst css = fs.readFileSync('frontend/src/ui/styles/primitives.css', 'utf8');\nconst src = fs.readFileSync('frontend/src/ui/logistics/LogisticsTableWindow.tsx', 'utf8');\ntest('sticky', () => { if (!css.includes('sticky') || !src) throw new Error(); });\n",
    )
    return repo


def test_impact_traces_direct_transitive_callers_tests_and_config_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    repo = _make_fullstack_repo(tmp_path)

    res = CodeKeelQueryService(repo).impact(["backend/core/pricing.py"], depth=2)
    data = res.data

    assert data["level"] == "impact"
    assert [m["id"] for m in data["modules"]] == ["backend.core"]
    mod = data["modules"][0]
    assert mod["layer"] == 0
    assert mod["may_use"] == []
    assert set(mod["forbidden_libraries"]) == {"fastapi", "sqlite3"}

    # Upstream: direct = orders.py (hop 1), transitive = routes.py (hop 2)
    direct_paths = {d["path"] for d in data["upstream"]["direct"]}
    trans_paths = {d["path"] for d in data["upstream"]["transitive"]}
    assert "backend/app/orders.py" in direct_paths
    assert "backend/api/routes.py" in trans_paths

    # Regression tests: direct_import (test_pricing), caller_import (test_orders), config_mapping (test_smoke_e2e)
    test_paths = {t["path"]: t for t in data["regression_tests"]["files"]}
    assert "backend/tests/test_pricing.py" in test_paths
    assert "direct_import" in test_paths["backend/tests/test_pricing.py"]["reasons"]
    assert "backend/tests/test_orders.py" in test_paths
    assert "caller_import" in test_paths["backend/tests/test_orders.py"]["reasons"]
    assert "backend/tests/test_smoke_e2e.py" in test_paths
    assert "config_mapping" in test_paths["backend/tests/test_smoke_e2e.py"]["reasons"]
    assert any("pytest" in cmd for cmd in data["regression_tests"]["commands"])

    # Configured verification rules & subsystem hints
    hint_ids = {h["id"] for h in data["verification_hints"]}
    assert "custom_pricing_invariant" in hint_ids
    assert "subsystem_hint:backend.core" in hint_ids


def test_impact_detects_http_bridge_and_ui_sticky_table_spatial_hints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    repo = _make_fullstack_repo(tmp_path)
    svc = CodeKeelQueryService(repo)

    # 1. Backend HTTP route -> surfaces cross-language HTTP bridge & TS consumer!
    res_api = svc.impact(["backend/api/routes.py"])
    bridges = res_api.data["cross_language_bridges"]
    assert any(b["kind"] == "http" and "/api/orders/quote" in b["id"] for b in bridges)
    assert any(h["id"] == "cross_language_contract" for h in res_api.data["verification_hints"])

    # 2. Frontend sticky table + CSS asset -> catches non-indexed .mjs test + desktop focus & sticky header hints!
    res_ui = svc.impact(
        ["frontend/src/ui/styles/primitives.css", "frontend/src/ui/logistics/LogisticsTableWindow.tsx"]
    )
    ui_hints = {h["id"] for h in res_ui.data["verification_hints"]}
    assert "desktop_focus_keyboard_mouse" in ui_hints
    assert "table_sticky_header_layout" in ui_hints
    assert "non_indexed_contract_guard" in ui_hints
    ui_tests = {t["path"] for t in res_ui.data["regression_tests"]["files"]}
    assert "frontend/tests/unit/logistics-table.test.mjs" in ui_tests

    # 3. 3D Spatial module -> emits spatial_3d_rendering hint!
    res_spatial = svc.impact(["frontend/src/spatial/CameraRig.ts"])
    spatial_hints = {h["id"] for h in res_spatial.data["verification_hints"]}
    assert "spatial_3d_rendering" in spatial_hints


def test_impact_base_flag_cli_and_mcp_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    repo = _make_fullstack_repo(tmp_path)
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Modify backend/core/pricing.py in working tree
    _write(
        repo,
        "backend/core/pricing.py",
        "def compute_total_price(qty: int, unit: int) -> int:\n    return qty * unit + 1\n",
    )

    assert cli_main(["impact", "--repo", str(repo), "--base", base_sha, "--json"]) == 0
    cli_data = json.loads(capsys.readouterr().out)
    assert cli_data["scope"]["git_changed_files"] == ["backend/core/pricing.py"]
    assert any(t["path"] == "backend/tests/test_pricing.py" for t in cli_data["regression_tests"]["files"])

    # MCP `codekeel_impact` uses the exact same service
    mcp = CodeKeelMCPServer(repo_root=repo)
    resp = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "codekeel_impact", "arguments": {"base": base_sha}},
        }
    )
    assert resp is not None
    assert resp["result"]["isError"] is False
    structured = resp["result"]["structuredContent"]
    assert structured["scope"]["git_changed_files"] == ["backend/core/pricing.py"]
    assert any(t["path"] == "backend/tests/test_pricing.py" for t in structured["regression_tests"]["files"])
