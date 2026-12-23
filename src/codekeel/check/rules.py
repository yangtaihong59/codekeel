"""按固定顺序运行全部规则：K1–K8（设计文档第 7 节）与待建检查（8.1）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from codekeel.check.declaration_rules import (
    check_config_refs,
    check_duplicate_home,
    check_file_owners,
    check_may_use,
    check_note_refs,
    check_unknown_paths,
    validate_yaml_k1,
)
from codekeel.check.dependency_rules import (
    check_file_cycle,
    check_forbidden_libraries,
    check_layer_direction,
    check_private_import,
    check_write_in_read,
)
from codekeel.check.model import CheckIssue, RuleContext
from codekeel.check.planned_rules import (
    check_already_exists,
    check_planned_layer_direction,
    check_similar_home,
    check_unimplemented_port,
    check_unwired_adapter,
)
from codekeel.config import CodeKeelConfig

# 顺序就是报告里的顺序。K1 直接读原始 YAML，由调用方在建索引之前单独运行。
_RULES = (
    check_unknown_paths,
    check_file_owners,
    check_duplicate_home,
    check_config_refs,
    check_may_use,
    check_note_refs,
    check_layer_direction,
    check_forbidden_libraries,
    check_write_in_read,
    check_file_cycle,
    check_private_import,
    check_planned_layer_direction,
    check_unimplemented_port,
    check_unwired_adapter,
    check_similar_home,
    check_already_exists,
)
# 只看代码和注释、没有 `codekeel.yaml` 也成立的规则。
_WITHOUT_YAML = frozenset({check_note_refs, check_file_cycle, check_private_import})


def evaluate_rules(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    repo_root: Path,
) -> list[CheckIssue]:
    """对已建好的索引运行 K2–K8 与待建检查，返回全部问题。"""
    ctx = RuleContext.load(conn, config, repo_root)
    return [
        issue
        for rule in _RULES
        if ctx.has_yaml or rule in _WITHOUT_YAML
        for issue in rule(ctx)
    ]


__all__ = ["CheckIssue", "evaluate_rules", "validate_yaml_k1"]
