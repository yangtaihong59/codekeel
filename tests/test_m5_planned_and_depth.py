"""M5 tests: Section 8.1 planned:true pre-flight checks & Section 8.3-8.4 depth facts / split comparison."""

from __future__ import annotations

import subprocess
from pathlib import Path

from codekeel.check.runner import run_check
from codekeel.service import CodeKeelQueryService


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _git(repo: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"


def test_planned_preflight_all_five_checks_and_clean_pass(tmp_path: Path) -> None:
    # 1. Clean planned architecture passes with 0 errors and 0 warnings
    clean = tmp_path / "clean_planned"
    _write(
        clean,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: ports, forbid: []}
  2: {name: application, forbid: []}
  3: {name: adapters, forbid: []}
  4: {name: interfaces, forbid: []}
subsystems:
  core.ports:
    layer: 0
    role: 端口
    paths: [src/ports]
    planned_symbols: [AuditSinkPort]
  app.commands:
    layer: 2
    role: 用例
    paths: [src/app]
    planned_uses: [core.ports::AuditSinkPort]
  pers.audit_ledger:
    planned: true
    layer: 3
    role: 存储
    paths: [src/pers/audit_ledger.py]
    home: [write_audit_ledger]
    implements: [core.ports::AuditSinkPort]
    wired_by: interfaces.bootstrap
  interfaces.bootstrap:
    layer: 4
    role: 组合根
    paths: [src/bootstrap]
""",
    )
    _write(clean, "src/ports/p.py", "X = 1\n")
    _write(clean, "src/app/cmd.py", "Y = 2\n")
    _write(clean, "src/bootstrap/main.py", "Z = 3\n")
    res_clean, code_clean = run_check(clean)
    assert code_clean == 0, res_clean.data["new_errors"]
    assert res_clean.data["warnings"] == []

    # 2. All 5 Section 8.1 pre-flight defects triggered cleanly!
    bad = tmp_path / "bad_planned"
    _write(
        bad,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: ports, forbid: []}
  2: {name: application, forbid: []}
  3: {name: adapters, forbid: []}
  4: {name: interfaces, forbid: []}
subsystems:
  core.ports:
    layer: 0
    role: 端口
    paths: [src/ports]
    planned_symbols: [UnimplementedPort, AlreadyRealPort, WiredPort]
  app.commands:
    layer: 2
    role: 用例
    paths: [src/app]
    home: [audit_ledger_writer]
    planned_uses:
      - pers.direct_adapter
      - core.ports::UnimplementedPort
  pers.direct_adapter:
    planned: true
    layer: 3
    role: 存储
    paths: [src/pers/direct.py]
    home: [audit_ledger_writer_v2]
    implements: [core.ports::WiredPort]
    wired_by: app.commands
  pers.already_built:
    planned: true
    layer: 3
    role: 存储
    paths: [src/pers/already_built.py]
""",
    )
    _write(bad, "src/ports/p.py", "class AlreadyRealPort:\n    pass\n")
    _write(bad, "src/app/cmd.py", "Y = 2\n")
    # This planned path already exists on disk!
    _write(bad, "src/pers/already_built.py", "DONE = True\n")

    res_bad, code_bad = run_check(bad)
    assert code_bad == 1
    err_codes = {e["code"] for e in res_bad.data["new_errors"]}
    warn_codes = {w["code"] for w in res_bad.data["warnings"]}
    info_codes = {i["code"] for i in res_bad.data["infos"]}

    # Check 1: K5 layer violation on planned_uses (L2 -> L3 direct!)
    assert "planned_layer_violation" in err_codes
    # Check 2: Consumed planned_symbol with zero implementers
    assert "planned_unimplemented_port" in err_codes
    # Check 3: Planned implements whose wired_by points to non-`组合根` subsystem
    assert "planned_unwired_adapter" in err_codes
    # Check 4: Similar planned home emits info candidate for human review
    assert "planned_similar_home" in info_codes
    # Check 5: Planned path and planned_symbol already existing in code emit warning
    assert "planned_already_exists" in warn_codes
    p5_warns = [w for w in res_bad.data["warnings"] if w["code"] == "planned_already_exists"]
    assert any("src/pers/already_built.py" in w["dst"] for w in p5_warns)
    assert any("core.ports::AlreadyRealPort" in w["dst"] for w in p5_warns)


def test_depth_facts_passthrough_exclusions_and_l2_display(tmp_path: Path) -> None:
    repo = tmp_path / "depth_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core.mod:
    layer: 0
    role: 领域
    paths: [src/core]
  app.mod:
    layer: 1
    role: 用例
    paths: [src/app]
""",
    )
    _write(repo, "src/core/__init__.py", "")
    _write(
        repo,
        "src/core/engine.py",
        """\
import logging

logger = logging.getLogger(__name__)


def _work(a: int, b: str = "x") -> str:
    return f"{a}:{b}"


def pure_passthrough(a: int, b: str = "x") -> str:
    return _work(a, b)


def type_converting_wrapper(a: str, b: int) -> str:
    return _work(int(a), str(b))


def error_handling_wrapper(a: int, b: str) -> str:
    try:
        return _work(a, b)
    except ValueError:
        return ""


def auth_guard_wrapper(a: int, b: str) -> str:
    if a < 0:
        raise PermissionError("denied")
    return _work(a, b)


def logging_wrapper(a: int, b: str) -> str:
    logger.info("calling work")
    return _work(a, b)
""",
    )
    _write(repo, "src/app/__init__.py", "")
    _write(
        repo,
        "src/app/caller.py",
        "from core.engine import pure_passthrough, logging_wrapper\n\ndef go() -> str:\n    return pure_passthrough(1) + logging_wrapper(2, 'y')\n",
    )

    res, code = run_check(repo, stats=True, subsystem="core.mod")
    assert code == 0
    assert len(res.data["depth_stats"]) == 1
    d = res.data["depth_stats"][0]

    # 5 public functions: pure_passthrough (1 req), type_converting (2 req), error_handling (2 req),
    # auth_guard (2 req), logging (2 req) => 9 required params total
    assert d["interface_burden"]["public_symbol_count"] == 5
    assert d["interface_burden"]["public_function_count"] == 5
    assert d["interface_burden"]["required_param_total"] == 9

    # ONLY `pure_passthrough` is counted as pass-through (1/5 = 20%);
    # type conversion, try/except, auth guard, and logging are EXCLUDED per Section 8.3!
    assert d["passthrough"]["count"] == 1
    assert d["passthrough"]["functions"] == ["src/core/engine.py::pure_passthrough"]
    assert abs(d["passthrough"]["rate"] - 0.2) < 1e-6

    # Usage surface: 1 external consumer (`app.mod`) using `logging_wrapper` & `pure_passthrough`
    assert d["usage_surface"]["external_consumer_count"] == 1
    assert d["usage_surface"]["consumers"]["app.mod"] == ["logging_wrapper", "pure_passthrough"]

    # L2 card also displays the 3 verifiable facts
    svc = CodeKeelQueryService(repo)
    l2 = svc.zoom("core.mod", level=2)
    assert "接口负担" in l2.text
    assert "透传率" in l2.text
    assert "使用面" in l2.text
    assert l2.data["depth_facts"]["passthrough"]["count"] == 1


def test_compare_split_warns_when_all_three_metrics_worsen(tmp_path: Path) -> None:
    repo = tmp_path / "split_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "audit@example.com")
    _git(repo, "config", "user.name", "Audit")

    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
subsystems:
  core.mod:
    layer: 0
    role: 领域
    paths: [src/core]
""",
    )
    _write(repo, "src/core/__init__.py", "")
    _write(
        repo,
        "src/core/pipeline.py",
        """\
def process(x: int) -> int:
    return x * 2 + 1
""",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "before split")

    # Mechanically split into 2 files with a pure pass-through wrapper + new public symbol & required param
    _write(
        repo,
        "src/core/step.py",
        """\
def run_step(x: int, scale: int) -> int:
    return x * scale + 1
""",
    )
    _write(
        repo,
        "src/core/pipeline.py",
        """\
from core.step import run_step


def process(x: int, scale: int) -> int:
    return run_step(x, scale)
""",
    )

    res, code = run_check(repo, compare_split="HEAD", subsystem="core.mod")
    assert code == 0
    cmp_data = res.data["split_comparison"]
    assert cmp_data is not None
    assert cmp_data["worsened"]["interface_burden"] is True
    assert cmp_data["worsened"]["passthrough_rate"] is True
    assert cmp_data["worsened"]["cross_file_edges"] is True
    assert cmp_data["worsened"]["all_three"] is True
    assert "撤回拆分" in cmp_data["advice"]
