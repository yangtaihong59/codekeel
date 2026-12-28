"""按固定顺序运行全部规则：K1–K8（设计文档第 7 节）与待建检查（8.1）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from codekeel.check.declaration_rules import (
    check_config_refs,
    check_duplicate_home,
    check_file_owners,
    check_lessons_registry,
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
from codekeel.check.model import (
    COMPILER_CHECKED_LANGS,
    CheckIssue,
    RuleContext,
    RuleGap,
)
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
    check_lessons_registry,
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


def find_rule_gaps(
    config: CodeKeelConfig, file_paths: list[str], *, tool_langs: dict[str, str] | None = None
) -> list[RuleGap]:
    """列出 K1–K8 中没有生效或只部分生效的规则。

    与 `_WITHOUT_YAML` 和各规则跳过“未指定”的条件对应，改动任一处时要一起核对。
    配置已写全、只是没有可报的问题，不算未生效。
    """
    gaps: list[RuleGap] = []
    no_yaml = "没有 codekeel.yaml"
    subsystems = config.subsystems.values()
    total = len(subsystems)
    without_layer = sum(s.layer is None for s in subsystems)
    without_role = sum(not s.role for s in subsystems)
    has_query = any(s.role == "查询" for s in subsystems)

    if config.auto_partitioned:
        gaps += [RuleGap(rule, "inactive", f"{no_yaml}，无声明可核对") for rule in ("K1", "K2", "K3")]
        gaps.append(RuleGap("K4", "partial", f"{no_yaml}，只核对注释中的 Dispatches 与 Effects"))
        gaps.append(RuleGap("K5", "inactive", f"{no_yaml}，{without_layer} 个子系统未指定层号"))
        gaps.append(RuleGap("K6", "inactive", f"{no_yaml}，没有角色为“查询”的子系统"))
    else:
        if without_layer == total:
            gaps.append(RuleGap("K5", "inactive", f"{total} 个子系统未指定层号"))
        elif without_layer:
            gaps.append(RuleGap("K5", "partial", f"{total} 个子系统中有 {without_layer} 个未指定层号"))
        if without_role and not has_query:
            gaps.append(
                RuleGap("K6", "inactive", f"{without_role} 个子系统未指定角色，且没有角色为“查询”的子系统")
            )
        elif without_role:
            gaps.append(RuleGap("K6", "partial", f"{total} 个子系统中有 {without_role} 个未指定角色"))

    inactive = {gap.rule for gap in gaps if gap.status == "inactive"}
    if tool_langs:
        has_tool_store = any(
            (s := config.subsystems.get(config.path_to_subsystem(p) or "")) and s.role == "存储"
            for p in tool_langs
        )
        if has_query and "K6" not in inactive and has_tool_store:
            gaps.append(RuleGap("K6", "partial", "由外部工具分析的存储代码只核对注释里声明的 Effects: write"))
        if checked := sorted(COMPILER_CHECKED_LANGS & set(tool_langs.values())):
            only_chk = set(tool_langs.values()) <= COMPILER_CHECKED_LANGS
            status = "inactive" if len(tool_langs) == len(file_paths) and only_chk else "partial"
            reason = f"{'、'.join(checked)} 的包内互相引用合法，私有性由编译器保证，不检查"
            gaps += [RuleGap(rule, status, reason) for rule in ("K7", "K8")]
            if status == "inactive":
                inactive |= {"K7", "K8"}

    unowned = sum(config.path_to_subsystem(path) is None for path in file_paths)
    if unowned:
        gaps += [
            RuleGap(rule, "partial", f"{unowned} 个文件不属于任何子系统")
            for rule in ("K5", "K6", "K8")
            if rule not in inactive
        ]
    return gaps


# K1 不通过时配置不可信，其余规则都不会运行。
GAPS_AFTER_K1_FAILURE = [
    RuleGap(f"K{n}", "inactive", "K1 未通过，尚未运行") for n in range(2, 9)
]

__all__ = ["GAPS_AFTER_K1_FAILURE", "CheckIssue", "evaluate_rules", "find_rule_gaps", "validate_yaml_k1"]
