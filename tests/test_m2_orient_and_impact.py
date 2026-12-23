"""M2 tests: 5-tier orient matching, candidate disambiguation, and Section 5.5 blast radius."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from codekeel.index.builder import IndexBuilder
from codekeel.service import CodeKeelQueryService
from codekeel.view import compute_impact
from codekeel.view.cards import open_fresh_index
from codekeel.view.orient import resolve_target


def _build_rich_repo(root: Path) -> Path:
    """Create a realistic multi-subsystem Python repo covering ports, types, unresolved, tests, and Chinese docs."""
    (root / "codekeel.yaml").write_text(
        """schema: codekeel.v2
thesis: 核心规则不依赖外部环境；主状态库只有一个写入口。

layers:
  0: {name: contracts, forbid: [web, db]}
  1: {name: domain, forbid: [web, db]}
  2: {name: application, forbid: [web, db]}
  3: {name: adapters, forbid: [web]}
  4: {name: interfaces, forbid: []}

objects:
  primary-state-db:
    kind: store
    owner: persistence.storage
    aliases: [state.sqlite3]

subsystems:
  core.ports:
    layer: 0
    role: 端口
    paths: [src/app/core/ports]
    claim: 定义核心逻辑需要的外部能力。
    home: [audit_sink]
  domain.batch:
    layer: 1
    role: 领域
    paths: [src/app/domain]
    claim: 批次模型与校验规则。
    home: [batch_validation]
  ingest.pipeline:
    layer: 2
    role: 用例
    paths: [src/app/ingest]
    claim: 编排数据导入流程。
    home: [ingest_flow]
  persistence.storage:
    layer: 3
    role: 存储
    paths: [src/app/persistence/storage]
    claim: 主状态库的唯一写入口。
    home: [batch_commit]
  persistence.audit:
    layer: 3
    role: 存储
    paths: [src/app/persistence/audit]
    claim: 追加不可变审计记录。
    home: [audit_ledger]
  cli.commands:
    layer: 4
    role: 接口
    paths: [src/app/cli]
    claim: 命令行入口。
  tests.suite:
    layer: 4
    role: 工具
    paths: [tests]
    claim: 单元测试。

flows:
  F1:
    title: 导入并保存一批结果
    steps:
      - src/app/cli/import_cmd.py::import_command
      - src/app/ingest/run.py::run_ingest
      - src/app/persistence/storage/commit.py::commit_batch
  F2:
    title: 未证实的断链流程
    steps:
      - src/app/cli/import_cmd.py::import_command
      - src/app/persistence/audit/ledger.py::LedgerSink.append
""",
        encoding="utf-8",
    )

    files = {
        "src/app/__init__.py": "",
        "src/app/core/__init__.py": "",
        "src/app/core/ports/__init__.py": "",
        "src/app/core/ports/sink.py": '''"""审计端口定义。"""
from typing import Protocol


class AuditSinkPort(Protocol):
    """审计落盘端口。"""

    def append(self, record: str) -> None:
        """追加一条审计记录。"""
        ...
''',
        "src/app/domain/__init__.py": "",
        "src/app/domain/batch.py": '''"""批次领域模型。"""


class Batch:
    """待提交的结果批次。"""

    def __init__(self, batch_id: str) -> None:
        self.batch_id = batch_id


def validate_batch(batch: Batch) -> bool:
    """校验批次字段完整性。"""
    return bool(batch.batch_id)


def helper_check(x: Batch) -> bool:
    return validate_batch(x)
''',
        "src/app/persistence/__init__.py": "",
        "src/app/persistence/storage/__init__.py": "",
        "src/app/persistence/storage/writer.py": '''"""底层写入器。"""


class Writer:
    """负责把记录刷盘。"""

    def write(self, data: str) -> int:
        return len(data)


def open_writer(path: str) -> Writer:
    return Writer()
''',
        "src/app/persistence/storage/commit.py": '''"""主库提交模块。"""
from app.core.ports.sink import AuditSinkPort
from app.domain.batch import Batch, validate_batch
from app.persistence.storage.writer import Writer, open_writer


def commit_batch(batch: Batch, sink: AuditSinkPort) -> int:
    """把一批结果原子写入主库，并追加审计记录。

    Why: 先落盘再确认，崩溃后才能整批重试。
    Invariant: 同一 batch_id 重复提交，结果不变。
    Effects: write primary-state-db
    Dispatches: AuditSinkPort.append -> persistence.audit
    """
    validate_batch(batch)
    writer: Writer = open_writer("state.sqlite3")
    written = writer.write(batch.batch_id)
    sink.append(batch.batch_id)
    return written


def commit_preview(batch: Batch) -> str:
    """预览待提交的批次摘要。"""
    return batch.batch_id
''',
        "src/app/persistence/audit/__init__.py": "",
        "src/app/persistence/audit/ledger.py": '''"""审计账本实现。"""
from app.core.ports.sink import AuditSinkPort


class LedgerSink(AuditSinkPort):
    """基于账本文件的审计实现。"""

    def append(self, record: str) -> None:
        """把记录写入不可变账本。"""
        _ = record


class MemorySink(AuditSinkPort):
    """内存审计实现。"""

    def append(self, record: str) -> None:
        _ = record
''',
        "src/app/ingest/__init__.py": "",
        "src/app/ingest/run.py": '''"""导入管线。"""
from app.core.ports.sink import AuditSinkPort
from app.domain.batch import Batch
from app.persistence.storage.commit import commit_batch


def run_ingest(batch: Batch, sink: AuditSinkPort) -> int:
    """执行单批次导入并持久化。"""
    return commit_batch(batch, sink)


def dynamic_dispatch(handler, batch: Batch) -> None:
    """演示动态调用盲区。"""
    handler.commit_batch(batch)
''',
        "src/app/cli/__init__.py": "",
        "src/app/cli/import_cmd.py": '''"""CLI 导入命令。"""
from app.core.ports.sink import AuditSinkPort
from app.domain.batch import Batch
from app.ingest.run import run_ingest
from app.persistence.storage.commit import commit_batch


def import_command(batch_id: str, sink: AuditSinkPort) -> int:
    """命令行导入入口。"""
    batch = Batch(batch_id)
    run_ingest(batch, sink)
    return commit_batch(batch, sink)
''',
        "tests/test_commit.py": '''"""提交测试。"""
from app.domain.batch import Batch
from app.persistence.audit.ledger import MemorySink
from app.persistence.storage.commit import commit_batch


def test_commit_works() -> None:
    assert commit_batch(Batch("b1"), MemorySink()) == 2
''',
    }

    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def test_orient_five_tier_strict_priority(tmp_path: Path) -> None:
    repo = _build_rich_repo(tmp_path)
    svc = CodeKeelQueryService(repo)

    # Tier 1a: exact node ID (`path::QualName`)
    r_id = svc.orient("src/app/persistence/storage/commit.py::commit_batch")
    assert r_id.status == "ok"
    assert r_id.level == "L4"
    assert r_id.data["matched_tier"] == 1
    assert r_id.data["id"] == "src/app/persistence/storage/commit.py::commit_batch"

    # Tier 1b: `path:line` inside function -> encloses commit_batch (L4)
    r_line = svc.orient("src/app/persistence/storage/commit.py:12")
    assert r_line.status == "ok"
    assert r_line.level == "L4"
    assert r_line.data["matched_tier"] == 1
    assert r_line.data["id"] == "src/app/persistence/storage/commit.py::commit_batch"

    # Tier 1c: `path:line` on module-level line -> falls back to file (L3)
    r_file_line = svc.orient("src/app/persistence/storage/commit.py:1")
    assert r_file_line.status == "ok"
    assert r_file_line.level == "L3"
    assert r_file_line.data["matched_tier"] == 1
    assert r_file_line.data["id"] == "src/app/persistence/storage/commit.py"

    # Tier 1d: exact file path -> L3 file card
    r_file = svc.orient("src/app/persistence/storage/commit.py")
    assert r_file.status == "ok"
    assert r_file.level == "L3"
    assert r_file.data["matched_tier"] == 1

    # Tier 2a: exact function name
    r_fn = svc.orient("commit_batch")
    assert r_fn.status == "ok"
    assert r_fn.level == "L4"
    assert r_fn.data["matched_tier"] == 2
    assert r_fn.data["name"] == "commit_batch"

    # Tier 1: a subsystem ID is a complete node ID
    r_sub = svc.orient("persistence.storage")
    assert r_sub.status == "ok"
    assert r_sub.level == "L2"
    assert r_sub.data["matched_tier"] == 1
    assert r_sub.data["id"] == "persistence.storage"

    # Tier 3a: registered `home` concept -> owning subsystem L2
    r_home = svc.orient("batch_commit")
    assert r_home.status == "ok"
    assert r_home.level == "L2"
    assert r_home.data["matched_tier"] == 3
    assert r_home.data["id"] == "persistence.storage"

    # Tier 3b: registered `objects` alias (`state.sqlite3`) -> owning subsystem L2
    r_alias = svc.orient("state.sqlite3")
    assert r_alias.status == "ok"
    assert r_alias.level == "L2"
    assert r_alias.data["matched_tier"] == 3
    assert r_alias.data["id"] == "persistence.storage"

    # Tier 4: name prefix (`commit_` matches both commit_batch and commit_preview -> ambiguous, never guesses)
    r_prefix = svc.orient("commit_")
    assert r_prefix.status == "ambiguous"
    assert r_prefix.data["matched_tier"] == 4
    cand_ids = {c["id"] for c in r_prefix.data["candidates"]}
    assert cand_ids == {
        "src/app/persistence/storage/commit.py::commit_batch",
        "src/app/persistence/storage/commit.py::commit_preview",
    }

    # Tier 5a: Chinese direct substring without spaces; keyword hits are only ever candidates
    r_zh = svc.orient("原子写入主库")
    assert r_zh.status == "ambiguous"
    assert r_zh.data["matched_tier"] == 5
    assert [c["id"] for c in r_zh.data["candidates"]] == [
        "src/app/persistence/storage/commit.py::commit_batch"
    ]

    # Tier 5b: Multi-keyword AND match across subsystem claim
    r_claim = svc.orient("主状态库 写入口")
    assert r_claim.status == "ambiguous"
    assert r_claim.data["matched_tier"] == 5
    assert [c["id"] for c in r_claim.data["candidates"]] == ["persistence.storage"]

    # Tier 5 negative: nothing in the query matches, must return not_found
    r_miss = svc.orient("邮件通知 不存在的关键词")
    assert r_miss.status == "not_found"
    assert r_miss.data["matched_tier"] == 0


def test_orient_ambiguous_caps_at_8_candidates_and_never_guesses(tmp_path: Path) -> None:
    # Create 12 files each defining `process()` -> Tier 2 returns 12 matches -> capped at 8!
    for i in range(12):
        f = tmp_path / "pkg" / f"mod_{i:02d}.py"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'def process() -> int:\n    """处理器 {i}。"""\n    return {i}\n', encoding="utf-8")

    svc = CodeKeelQueryService(tmp_path)
    res = svc.orient("process")
    assert res.status == "ambiguous"
    assert res.level == "candidates"
    assert res.data["total_matches"] == 12
    assert len(res.data["candidates"]) == 8
    assert res.data["omitted_count"] == 4
    assert "省略 4 个候选" in res.text
    for cand in res.data["candidates"]:
        assert cand["id"].endswith("::process")
        assert cand["level_label"] == "L4 函数"
        assert "处理器" in cand["summary"]


def test_impact_internal_tests_direct_unresolved_and_invariant(tmp_path: Path) -> None:
    repo = _build_rich_repo(tmp_path)
    with open_fresh_index(repo) as ctx:
        m = resolve_target(ctx.conn, ctx.config, "commit_batch")
        assert len(m.matches) == 1
        impact = compute_impact(ctx.conn, ctx.config, m.matches[0])

    # Internal edit: commit.py + tests/test_commit.py
    assert impact.internal_files == ("src/app/persistence/storage/commit.py",)
    assert "tests/test_commit.py" in impact.related_test_files

    # Direct callers include run_ingest (ingest.pipeline), import_command (cli.commands), and test_commit (tests.suite)
    assert "src/app/ingest/run.py" in impact.signature_files
    assert "src/app/cli/import_cmd.py" in impact.signature_files
    assert len(impact.signature_subsystems) >= 3  # ingest.pipeline, cli.commands, tests.suite -> 大

    # Unresolved: handler.commit_batch(...) in src/app/ingest/run.py
    assert impact.unresolved_count >= 1
    assert any(u["called_name"].endswith("commit_batch") for u in impact.unresolved_locations)

    # Invariant caveat present
    assert impact.has_invariant is True
    assert "Invariant" in impact.invariant_caveat
    assert impact.severity == "大"
    assert "兼容接口" in impact.advice


def test_impact_port_method_propagates_to_implementers_and_callers(tmp_path: Path) -> None:
    repo = _build_rich_repo(tmp_path)
    with open_fresh_index(repo) as ctx:
        m = resolve_target(ctx.conn, ctx.config, "src/app/core/ports/sink.py::AuditSinkPort.append")
        assert len(m.matches) == 1
        impact = compute_impact(ctx.conn, ctx.config, m.matches[0])

    # Must include both implementers (LedgerSink.append, MemorySink.append) AND callers (commit_batch)
    site_srcs = {s.src for s in impact.signature_sites}
    assert "src/app/persistence/audit/ledger.py::LedgerSink.append" in site_srcs
    assert "src/app/persistence/audit/ledger.py::MemorySink.append" in site_srcs
    assert "src/app/persistence/storage/commit.py::commit_batch" in site_srcs
    assert "persistence.audit" in impact.signature_subsystems
    assert "persistence.storage" in impact.signature_subsystems


def test_impact_use_type_and_http_endpoint_and_severity_tiers(tmp_path: Path) -> None:
    repo = _build_rich_repo(tmp_path)

    # 1. `Batch` class -> includes `use_type` users (validate_batch, helper_check, commit_batch, run_ingest)
    with open_fresh_index(repo) as ctx:
        m_batch = resolve_target(ctx.conn, ctx.config, "Batch")
        assert len(m_batch.matches) == 1
        batch_impact = compute_impact(ctx.conn, ctx.config, m_batch.matches[0])
    batch_srcs = {s.src for s in batch_impact.signature_sites}
    assert "src/app/domain/batch.py::validate_batch" in batch_srcs
    assert "src/app/domain/batch.py::helper_check" in batch_srcs
    assert any(s.kind == "use_type" for s in batch_impact.signature_sites)

    # 2. Small severity (`小`): `commit_preview` has 0 callers, 0 unresolved, 0 invariant
    with open_fresh_index(repo) as ctx:
        m_small = resolve_target(ctx.conn, ctx.config, "commit_preview")
        small_impact = compute_impact(ctx.conn, ctx.config, m_small.matches[0])
    assert small_impact.severity == "小"
    assert small_impact.advice == "一次改完"
    assert small_impact.has_invariant is False

    # 3. Medium severity (`中`): `open_writer` called only in commit.py (1 file, 1 subsystem) -> 小;
    #    `validate_batch` called in batch.py (domain.batch) and commit.py (persistence.storage) -> 2 subsystems -> 中!
    with open_fresh_index(repo) as ctx:
        m_med = resolve_target(ctx.conn, ctx.config, "validate_batch")
        med_impact = compute_impact(ctx.conn, ctx.config, m_med.matches[0])
    assert len(med_impact.signature_subsystems) == 2
    assert med_impact.severity == "中"
    assert med_impact.advice == "改前核对全部调用点"

    # 4. Rule 4: `http:...` endpoint node -> all `consume` edges
    db_path = IndexBuilder(repo).db_path
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    with conn:
        conn.execute(
            """
            INSERT INTO nodes(id, parent, level, kind, lang, path, line_start, line_end,
                              name, signature, is_public, is_planned, summary, summary_source)
            VALUES ('http:POST /api/batches/{}', 'cli.commands', 3, 'http', 'http',
                    'src/app/cli/import_cmd.py', 1, 1, 'POST /api/batches/{}', 'POST /api/batches/{}',
                    1, 0, '提交批次接口', 'docstring')
            """
        )
        conn.execute(
            """
            INSERT INTO edges(src, dst, kind, confidence, path, line, via)
            VALUES ('src/app/cli/import_cmd.py::import_command', 'http:POST /api/batches/{}',
                    'consume', '确定', 'src/app/cli/import_cmd.py', 9, '')
            """
        )
    conn.close()

    with open_fresh_index(repo, readonly_index=True) as ctx:
        m_http = resolve_target(ctx.conn, ctx.config, "http:POST /api/batches/{}")
        assert len(m_http.matches) == 1
        http_impact = compute_impact(ctx.conn, ctx.config, m_http.matches[0])
    assert len(http_impact.signature_sites) == 1
    assert http_impact.signature_sites[0].kind == "consume"
    assert http_impact.signature_sites[0].path == "src/app/cli/import_cmd.py"


def test_orient_file_search_partial_fallback_and_import_only_caller(tmp_path: Path) -> None:
    # Data-only module (no functions/classes) + callback passed as argument (import-only caller)
    files = {
        "pkg/__init__.py": "",
        "pkg/catalog_support.py": '"""Built-in support vehicle catalog profiles."""\nPROFILES = {"VAN": 1}\n',
        "pkg/completer.py": '''"""Draft completion helpers."""


def complete_draft(data: dict) -> dict:
    """Return a completed copy of draft."""
    return dict(data)
''',
        "pkg/preflight.py": '''"""Preflight runner."""
from pkg.catalog_support import PROFILES
from pkg.completer import complete_draft


def run_preflight(runner, data: dict) -> dict:
    _ = PROFILES
    return runner(data, complete_fn=complete_draft)
''',
        "tests/test_completer.py": '''from pkg.completer import complete_draft


def test_ok() -> None:
    assert complete_draft({}) == {}
''',
    }
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    svc = CodeKeelQueryService(tmp_path)

    # Multi-word natural query with extra words hits Tier 5 partial fallback -> candidates (never guesses)
    res_data = svc.orient("support vehicle catalog profiles nonexistentword")
    assert res_data.status == "ambiguous"
    assert res_data.data["partial_fallback"] is True
    assert any(c["id"] == "pkg/catalog_support.py" for c in res_data.data["candidates"])

    # L3 card of data-only module surfaces its importer
    l3_data = svc.orient("pkg/catalog_support.py")
    assert l3_data.status == "ok"
    assert l3_data.level == "L3"
    assert "pkg/preflight.py" in l3_data.text

    # L4 card of callback target surfaces import-only caller AND inline related test file
    l4_comp = svc.orient("complete_draft")
    assert l4_comp.status == "ok"
    assert l4_comp.level == "L4"
    assert "pkg/preflight.py" in l4_comp.text
    assert "(import)" in l4_comp.text
    assert "tests/test_completer.py" in l4_comp.text


def test_const_nodes_string_registrations_and_l2_l3_line_ranges(tmp_path: Path) -> None:
    from codekeel.index.rollup import verify_edge_conservation

    files = {
        "pkg/__init__.py": "",
        "pkg/registry.py": '''"""Plugin and tool registry."""


class ToolSpec:
    def __init__(self, name: str, handler) -> None:
        self.name = name
        self.handler = handler


PRESETS = {
    "default": ("builds", "alpha-sync"),
    "minimal": ("builds",),
}

ALLOWED_ACTIONS = ("open", "close", "morning")


def handle_list_items() -> list[str]:
    """List registered items."""
    return list(ALLOWED_ACTIONS)


TOOLS = (
    ToolSpec(name="list_registered_items", handler=handle_list_items),
)
''',
        "pkg/cli.py": '''"""CLI parser setup."""
from pkg.registry import ALLOWED_ACTIONS, PRESETS


def build_cli(subparsers) -> tuple[str, ...]:
    subparsers.add_parser("briefs-cmd")
    _ = PRESETS
    return ALLOWED_ACTIONS
''',
        "tests/test_registry.py": '''from pkg.registry import ALLOWED_ACTIONS, handle_list_items


def test_items() -> None:
    assert "open" in ALLOWED_ACTIONS
    assert handle_list_items()
''',
    }
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    svc = CodeKeelQueryService(tmp_path)

    # 1. Edge conservation across all levels (L0..L3) with const nodes & read edges
    with open_fresh_index(tmp_path) as ctx:
        conserved = verify_edge_conservation(ctx.conn)
        assert set(conserved.keys()) == {0, 1, 2, 3}

    # 2. Constant node lookup shows readers + impact + test file
    res_const = svc.orient("ALLOWED_ACTIONS")
    assert res_const.status == "ok"
    assert res_const.level == "L4"
    assert "pkg/cli.py" in res_const.text
    assert "tests/test_registry.py" in res_const.text

    # 3. Handler registrations resolve directly at Tier 3
    res_tool = svc.orient("list_registered_items")
    assert res_tool.status == "ok"
    assert res_tool.data["matched_tier"] == 3
    assert res_tool.data["id"] == "pkg/registry.py::handle_list_items"

    # A subcommand without a handler and a preset key name no callable: still searchable, but
    # only as tier 5 candidates.
    res_cmd = svc.orient("briefs-cmd")
    assert res_cmd.status == "ambiguous"
    assert res_cmd.data["matched_tier"] == 5
    assert res_cmd.data["candidates"][0]["id"] == "pkg/cli.py::build_cli"

    res_preset = svc.orient("alpha-sync")
    assert res_preset.status == "ambiguous"
    assert res_preset.data["matched_tier"] == 5
    assert res_preset.data["candidates"][0]["id"] == "pkg/registry.py::PRESETS"

    # 4. L2 subsystem card includes path:Lstart-Lend on exports and includes consts
    res_l2 = svc.zoom("pkg", level=2)
    assert res_l2.status == "ok"
    assert "PRESETS" in res_l2.text
    assert ":L" in res_l2.text
    assert all("line_end" in e for e in res_l2.data["exports"])

    # 5. L3 file card shows consts with line ranges
    res_l3 = svc.zoom("pkg/registry.py", level=3)
    assert res_l3.status == "ok"
    assert "[const, 公开]" in res_l3.text
    assert "PRESETS" in res_l3.text
