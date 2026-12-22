"""Tests for codekeel.v2 YAML configuration loading and directory auto-partition fallback."""

from __future__ import annotations

from pathlib import Path

import pytest

from codekeel.config import VALID_ROLES, ConfigError, auto_partition_config, load_config

FULL_V2_YAML = """\
schema: codekeel.v2
thesis: 核心规则不依赖外部环境；主状态库只有一个写入口。

library_groups:
  web: [fastapi, starlette, flask]
  db: [sqlite3, sqlalchemy]
  process: [subprocess, docker]
  network: [httpx, requests]

layers:
  0: {name: contracts,   forbid: [web, db, process, network]}
  1: {name: domain,      forbid: [web, db, process, network]}
  2: {name: application, forbid: [web, db, process, network]}
  3: {name: adapters,    forbid: [web]}
  4: {name: interfaces,  forbid: []}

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
    planned_symbols: [FuturePort]
  persistence.storage:
    layer: 3
    role: 存储
    paths: [src/app/persistence/storage]
    claim: 主状态库的唯一写入口。
    home: [batch_commit]
    may_use: [core.contracts, core.ports, domain.batch]
  persistence.audit_ledger:
    planned: true
    layer: 3
    role: 存储
    paths: [src/app/persistence/audit_ledger.py]
    claim: 追加不可变审计记录。
    home: [write_audit_ledger]
    implements: [core.ports::AuditSinkPort]
    wired_by: interfaces.bootstrap
  persistence.root:
    layer: 3
    role: 存储
    paths: [src/app/persistence]
    claim: 持久层公共代码。

flows:
  F1:
    title: 导入并保存一批结果
    steps:
      - src/app/cli/import_cmd.py::import_command
      - src/app/ingest/run.py::run_ingest
      - src/app/persistence/storage/commit.py::commit_batch
"""


def test_load_valid_v2_yaml(tmp_path: Path) -> None:
    cfg_file = tmp_path / "codekeel.yaml"
    cfg_file.write_text(FULL_V2_YAML, encoding="utf-8")

    cfg = load_config(tmp_path)
    assert cfg.auto_partitioned is False
    assert cfg.schema == "codekeel.v2"
    assert cfg.thesis.startswith("核心规则")
    assert cfg.config_sha and len(cfg.config_sha) == 64

    assert cfg.library_groups["db"] == ("sqlite3", "sqlalchemy")
    assert cfg.layers[0].name == "contracts"
    assert cfg.layers[0].forbid == ("web", "db", "process", "network")
    assert cfg.layers[4].forbid == ()

    obj = cfg.objects["primary-state-db"]
    assert obj.kind == "store"
    assert obj.owner == "persistence.storage"
    assert obj.aliases == ("state.sqlite3",)

    storage = cfg.subsystems["persistence.storage"]
    assert storage.zone == "persistence"
    assert storage.layer == 3
    assert storage.role == "存储"
    assert storage.may_use == ("core.contracts", "core.ports", "domain.batch")
    assert storage.planned is False

    planned = cfg.subsystems["persistence.audit_ledger"]
    assert planned.planned is True
    assert planned.implements == ("core.ports::AuditSinkPort",)
    assert planned.wired_by == "interfaces.bootstrap"

    ports = cfg.subsystems["core.ports"]
    assert ports.may_use is None
    assert ports.planned_symbols == ("FuturePort",)

    assert cfg.flows["F1"].title == "导入并保存一批结果"
    assert len(cfg.flows["F1"].steps) == 3

    # Longest-prefix matching for path_to_subsystem
    assert cfg.path_to_subsystem("src/app/persistence/storage/commit.py") == "persistence.storage"
    assert cfg.path_to_subsystem("src/app/persistence/audit_ledger.py") == "persistence.audit_ledger"
    assert cfg.path_to_subsystem("src/app/persistence/common.py") == "persistence.root"
    # Prefix boundary check: `src/app/persistence_extra/a.py` must NOT match `src/app/persistence`
    assert cfg.path_to_subsystem("src/app/persistence_extra/a.py") is None
    assert cfg.zones() == ("core", "persistence")


def test_invalid_schema_and_role_rejected(tmp_path: Path) -> None:
    assert len(VALID_ROLES) == 10

    bad_schema = tmp_path / "codekeel.yaml"
    bad_schema.write_text("schema: codekeel.v1\nsubsystems: {}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="schema"):
        load_config(tmp_path)

    bad_role = tmp_path / "codekeel.yaml"
    bad_role.write_text(
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
subsystems:
  core.x:
    layer: 0
    role: 评估
    paths: [src/x]
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="invalid role"):
        load_config(tmp_path)

    bad_layer = tmp_path / "codekeel.yaml"
    bad_layer.write_text(
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
subsystems:
  core.x:
    layer: 9
    role: 领域
    paths: [src/x]
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="undefined layer"):
        load_config(tmp_path)


def test_auto_partition_fallback_when_yaml_missing(tmp_path: Path) -> None:
    files = [
        "src/app/__init__.py",
        "src/app/ingest/pipeline/run.py",
        "src/app/ingest/loader.py",
        "src/app/persistence/storage/commit.py",
        "tests/test_smoke.py",
    ]
    for rel in files:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x = 1\n", encoding="utf-8")

    cfg = load_config(tmp_path)
    assert cfg.auto_partitioned is True
    assert cfg.config_sha == ""
    assert cfg.path_to_subsystem("src/app/ingest/pipeline/run.py") == "ingest.pipeline"
    assert cfg.path_to_subsystem("src/app/ingest/loader.py") == "ingest"
    assert cfg.path_to_subsystem("src/app/persistence/storage/commit.py") == "persistence.storage"
    assert cfg.path_to_subsystem("tests/test_smoke.py") == "tests"
    assert set(cfg.zones()) >= {"ingest", "persistence", "tests"}
    assert all(sub.claim == "自动划分" for sub in cfg.subsystems.values())


def test_auto_partition_flat_and_top_level_packages(tmp_path: Path) -> None:
    cfg = auto_partition_config(
        tmp_path,
        ["alpha/sub/a.py", "alpha/top.py", "beta/b.py", "script.py"],
    )
    assert cfg.auto_partitioned is True
    assert cfg.path_to_subsystem("alpha/sub/a.py") == "alpha.sub"
    assert cfg.path_to_subsystem("alpha/top.py") == "alpha"
    assert cfg.path_to_subsystem("beta/b.py") == "beta"
    assert cfg.path_to_subsystem("script.py") == "root"


def test_auto_partition_monorepo_nested_src_and_tests(tmp_path: Path) -> None:
    cfg = auto_partition_config(
        tmp_path,
        [
            "backend/src/demo/core/contracts/ui.py",
            "backend/src/demo/application/app/flow.py",
            "mcp/src/demo/interfaces/mcp/server.py",
            "backend/tests/unit/test_ui.py",
        ],
    )
    assert cfg.auto_partitioned is True
    assert cfg.path_to_subsystem("backend/src/demo/core/contracts/ui.py") == "core.contracts"
    assert cfg.path_to_subsystem("backend/src/demo/application/app/flow.py") == "application.app"
    assert cfg.path_to_subsystem("mcp/src/demo/interfaces/mcp/server.py") == "interfaces.mcp"
    assert cfg.path_to_subsystem("backend/tests/unit/test_ui.py") == "tests.unit"
    assert cfg.subsystems["tests.unit"].role == "工具"
    assert set(cfg.zones()) == {"application", "core", "interfaces", "tests"}
