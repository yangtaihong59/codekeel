"""把一次检查的结果 `CheckReport` 排成文本与 JSON。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from codekeel.adapters.graph_engine import SplitSuggestion
from codekeel.check.baseline import BASELINABLE_RULES, LockDiff
from codekeel.check.history import StaleNotePrompt
from codekeel.check.model import CheckIssue, RuleGap
from codekeel.index.depth import SplitComparison, SubsystemDepthFacts
from codekeel.output import (
    OUTPUT_LIMIT,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
)
from codekeel.view.cards import QueryResult


@dataclass(frozen=True)
class CheckReport:
    """一次检查的全部结果；`issues` 已标好哪些属于基线存量。"""

    issues: list[CheckIssue]
    rule_gaps: list[RuleGap]
    baseline_written: int
    baseline_pruned: int
    baseline_fixed: int
    lock_written: int
    lock_diff: LockDiff
    since: str | None
    stale_notes: list[StaleNotePrompt]
    note_diags: list[dict[str, Any]]
    depth_stats: list[SubsystemDepthFacts]
    split_cmp: SplitComparison | None
    stale_warning: str | None
    stale_count: int
    split_suggestion: SplitSuggestion | None = None
    external_gates_run: tuple[str, ...] = ()
    tool_errors: tuple[dict[str, Any], ...] = ()

    @property
    def new_errors(self) -> list[CheckIssue]:
        return [i for i in self.issues if i.severity == "error" and not i.baselined]

    @property
    def baselined_errors(self) -> list[CheckIssue]:
        return [i for i in self.issues if i.severity == "error" and i.baselined]

    @property
    def warnings(self) -> list[CheckIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def infos(self) -> list[CheckIssue]:
        return [i for i in self.issues if i.severity == "info"]

    @property
    def exit_code(self) -> int:
        return 1 if (self.new_errors or self.tool_errors) else 0


def _issue_line(issue: CheckIssue) -> str:
    return f"  [{issue.rule} {issue.code}] {issue.src} -> {issue.dst}  {issue.message}"


def _gap_lines(gaps: list[RuleGap]) -> list[str]:
    """每种原因一行，把原因相同的规则并在一起。"""
    rules: dict[tuple[str, str], list[str]] = {}
    for gap in gaps:
        rules.setdefault((gap.status, gap.reason), []).append(gap.rule)
    return [
        f"{'、'.join(names)} {'未生效' if status == 'inactive' else '部分未生效'}：{reason}"
        for (status, reason), names in rules.items()
    ]


def render_k1_failure(k1_issues: list[CheckIssue], gaps: list[RuleGap]) -> QueryResult:
    err_lines = [_issue_line(i) for i in k1_issues]
    fitted = fit_to_budget(
        budget=OUTPUT_LIMIT - 2048,
        prefix_lines=[
            SOURCE_DATA_NOTICE,
            f"CodeKeel 检查失败：{len(k1_issues)} 个新增错误（K1 配置无效）",
            *_gap_lines(gaps),
        ],
        sections=[
            TruncatableSection(
                key="errors",
                header=f"新增错误 {len(k1_issues)}",
                items=err_lines,
                follow_up="修复 codekeel.yaml 后重新运行 codekeel check",
                priority=4,
                item_unit="个错误",
            )
        ],
        suffix_lines=["下一步  修复 codekeel.yaml 中的 K1 错误"],
    )
    data = {
        "status": "fail",
        "exit_code": 1,
        "summary": {
            "new_errors": len(k1_issues),
            "baselined_errors": 0,
            "warnings": 0,
            "infos": 0,
        },
        "new_errors": [i.to_dict() for i in k1_issues],
        "baselined_errors": [],
        "warnings": [],
        "infos": [],
        "inactive_rules": [g.to_dict() for g in gaps],
        "provenance": SOURCE_DATA_NOTICE,
    }
    return QueryResult(status="fail", level="check", text=fitted.text, data=data, truncated=fitted.truncated)


def render_check_report(report: CheckReport) -> QueryResult:
    status = "fail" if report.exit_code else "ok"
    fitted = fit_to_budget(
        budget=OUTPUT_LIMIT - 2048,
        prefix_lines=_prefix_lines(report),
        sections=[
            *_issue_sections(report),
            *_lock_section(report.lock_diff),
            *_since_section(report),
            *_depth_section(report.depth_stats),
            *_split_section(report.split_cmp),
            *_split_suggestion_section(report.split_suggestion),
        ],
        suffix_lines=[
            "下一步  先按上方工具提示修复环境或配置，再重新运行 codekeel check"
            if report.tool_errors
            else ("下一步  修复新增错误后重新运行 codekeel check" if report.exit_code else "结论  已生效的规则未发现新增错误")
        ],
    )
    data: dict[str, Any] = {
        "status": status,
        "exit_code": report.exit_code,
        "summary": {
            "new_errors": len(report.new_errors),
            "baselined_errors": len(report.baselined_errors),
            "warnings": len(report.warnings),
            "infos": len(report.infos),
            "baseline_written": report.baseline_written,
            "baseline_pruned": report.baseline_pruned,
            "baseline_fixed": report.baseline_fixed,
            "lock_written": report.lock_written,
        },
        "new_errors": [i.to_dict() for i in report.new_errors],
        "baselined_errors": [i.to_dict() for i in report.baselined_errors],
        "warnings": [i.to_dict() for i in report.warnings],
        "infos": [i.to_dict() for i in report.infos],
        "inactive_rules": [g.to_dict() for g in report.rule_gaps],
        "lock_diff": report.lock_diff.to_dict(),
        "since": report.since,
        "stale_notes": [p.to_dict() for p in report.stale_notes],
        "note_diagnostics": report.note_diags,
        "depth_stats": [d.to_dict() for d in report.depth_stats],
        "split_comparison": report.split_cmp.to_dict() if report.split_cmp is not None else None,
        "split_suggestion": report.split_suggestion.to_dict() if report.split_suggestion is not None else None,
        "external_gates_run": list(report.external_gates_run),
        "tool_errors": list(report.tool_errors),
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": report.stale_count,
        "stale_warning": report.stale_warning,
        "truncated": fitted.truncated,
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status=status,
        level="check",
        text=fitted.text,
        data=data,
        stale_warning=report.stale_warning,
        truncated=fitted.truncated,
    )


def _prefix_lines(report: CheckReport) -> list[str]:
    lines = [report.stale_warning] if report.stale_warning else []
    label = "没有检查成（工具运行失败）" if report.tool_errors else f"检查{'失败' if report.exit_code else '通过'}"
    lines += [
        SOURCE_DATA_NOTICE,
        (
            f"CodeKeel {label}："
            f"新增错误 {len(report.new_errors)} | 基线存量 {len(report.baselined_errors)} | "
            f"警告 {len(report.warnings)} | 提示 {len(report.infos)}"
        ),
        *_gap_lines(report.rule_gaps),
    ]
    if report.baseline_written or report.baseline_pruned:
        lines.append(f"基线    已写入 {report.baseline_written} 条 K5-K8 存量记录（移除已修复 {report.baseline_pruned} 条）")
    if report.baseline_fixed:
        lines.append(f"基线    基线中有 {report.baseline_fixed} 条已修复，可运行 --write-baseline 移除{_write_caution(report)}")
    if report.lock_written > 0:
        lines.append(f"接口锁  已更新 .codekeel/lock.json（共 {report.lock_written} 个公开符号，每符号一行）")
    return lines


def _write_caution(report: CheckReport) -> str:
    """`--write-baseline` 按当前结果重写整个文件，会连新增错误一起记入，提示移除时必须说清。"""
    count = sum(i.rule in BASELINABLE_RULES for i in report.new_errors)
    return f"（也会把 {count} 条新增错误记入基线，请先处理）" if count else ""


def _issue_sections(report: CheckReport) -> list[TruncatableSection]:
    sections: list[TruncatableSection] = []
    if report.new_errors:
        sections.append(
            TruncatableSection(
                key="new_errors",
                header=f"新增错误 {len(report.new_errors)}",
                items=[_issue_line(i) for i in report.new_errors],
                follow_up="codekeel check --json",
                priority=5,
                item_unit="个错误",
            )
        )
    if report.warnings:
        sections.append(
            TruncatableSection(
                key="warnings",
                header=f"警告 {len(report.warnings)}",
                items=[_issue_line(i) for i in report.warnings],
                follow_up="codekeel check --json",
                priority=3,
                max_items=20,
                item_unit="条警告",
            )
        )
    if report.infos:
        sections.append(
            TruncatableSection(
                key="infos",
                header=f"提示 {len(report.infos)}",
                items=[_issue_line(i) for i in report.infos],
                follow_up="codekeel check --json",
                priority=2,
                max_items=15,
                item_unit="条提示",
            )
        )
    return sections


def _lock_section(lock_diff: LockDiff) -> list[TruncatableSection]:
    if not (lock_diff.lock_exists and lock_diff.has_changes):
        return []
    lock_items = [
        *(f"  [变更] {old.id}: {old.signature} -> {new.signature}" for old, new in lock_diff.changed),
        *(f"  [移除] {e.id}: {e.signature}" for e in lock_diff.removed),
        *(f"  [新增] {e.id}: {e.signature}" for e in lock_diff.added),
    ]
    return [
        TruncatableSection(
            key="lock_diff",
            header=f"公开接口指纹变更（.codekeel/lock.json） {len(lock_items)}",
            items=lock_items,
            follow_up="确认无误后运行 codekeel check --update-lock",
            priority=3,
            max_items=20,
            item_unit="处变更",
        )
    ]


def _since_section(report: CheckReport) -> list[TruncatableSection]:
    if report.since is None:
        return []
    since_items = [
        f"  [备注待核对] {p.node_id} ({p.path}:{p.line})  {p.reason}"
        for p in report.stale_notes
    ] + [
        f"  [{d['kind']}] {d['node_id']}:{d['line']}  {d['message']}"
        for d in report.note_diags
    ]
    return [
        TruncatableSection(
            key="since_notes",
            header=f"备注核对（--since {report.since}） {len(since_items)}",
            items=since_items,
            follow_up="codekeel notes --todo",
            priority=4,
            empty_line="  无函数体已改而备注未更新的符号",
            max_items=25,
            item_unit="条提醒",
        )
    ]


def _depth_section(depth_stats: list[SubsystemDepthFacts]) -> list[TruncatableSection]:
    if not depth_stats:
        return []
    stat_items = [
        (
            f"  {d.subsystem_id}   接口负担: {d.public_symbol_count} 公开符号 / {d.required_param_total} 必填参数"
            f" | 透传率: {d.passthrough_count}/{d.public_function_count} ({d.passthrough_rate * 100:.1f}%)"
            f" | 使用面: {d.external_consumer_count} 个外部子系统"
        )
        for d in depth_stats
    ]
    return [
        TruncatableSection(
            key="depth_stats",
            header=f"模块深度事实（第 8.3 节，仅展示不设阈值） {len(depth_stats)}",
            items=stat_items,
            follow_up="codekeel check --stats --json",
            priority=3,
            item_unit="个子系统",
        )
    ]


def _split_section(split_cmp: SplitComparison | None) -> list[TruncatableSection]:
    if split_cmp is None:
        return []
    cmp_items = [
        f"  接口负担    {split_cmp.before_public_symbols} 符号 / {split_cmp.before_required_params} 必填参 -> {split_cmp.after_public_symbols} 符号 / {split_cmp.after_required_params} 必填参",
        f"  透传率      {split_cmp.before_passthrough_rate * 100:.1f}% -> {split_cmp.after_passthrough_rate * 100:.1f}%",
        f"  跨文件连接  {split_cmp.before_cross_file_edges} -> {split_cmp.after_cross_file_edges}",
        f"  结论        {split_cmp.advice}",
    ]
    return [
        TruncatableSection(
            key="split_comparison",
            header=f"拆分前后对比（{split_cmp.scope}，第 8.4 节）",
            items=cmp_items,
            follow_up="codekeel check --stats",
            priority=4,
            item_unit="项",
        )
    ]


def _split_suggestion_section(suggestion: SplitSuggestion | None) -> list[TruncatableSection]:
    if suggestion is None:
        return []
    method_label = "连通分量零割拆分" if suggestion.method == "connected_components" else "Stoer-Wagner 最小割拆分"
    items = [
        f"  目标        {suggestion.target}（{suggestion.symbol_count} 个符号，LCOM4 = {suggestion.lcom4}，{method_label}）",
        f"  跨分区割边  {suggestion.cross_cut_edges} 条（权重 {suggestion.cross_cut_weight:.1f}）",
    ]
    for part in suggestion.partitions:
        preview = "、".join(part.symbol_names[:6]) + (
            f" 等 {len(part.symbol_names)} 个" if len(part.symbol_names) > 6 else ""
        )
        items.append(
            f"  分区 {part.index} [{part.suggested_label}]  L{part.line_min}-L{part.line_max}  "
            f"内部边 {part.internal_edges}  符号: {preview}"
        )
    return [
        TruncatableSection(
            key="split_suggestion",
            header=f"模块最小割拆分建议（rustworkx，共 {len(suggestion.partitions)} 个高内聚分区）",
            items=items,
            follow_up=f"codekeel check --suggest-split {suggestion.target} --json",
            priority=4,
            item_unit="项",
        )
    ]
