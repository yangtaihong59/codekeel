"""`codekeel advise`：按架构经典给出的四条建议（DESIGN 8.5）。只提醒，从不让检查失败。

每条建议都写明看到的事实、原则与出处、什么情况下可以不听、可选做法。触发条件是为了少打扰人而定的
经验值，不是书里的标准，所以输出里直接写出数字，不合成分数。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import combinations, pairwise
from pathlib import Path
from typing import Any

from codekeel.check.dependency_rules import strongly_connected
from codekeel.check.git_log import BULK_COMMIT_FILES, ChangeHistory, read_change_history
from codekeel.check.model import DEPENDENCY_KINDS, RuleContext
from codekeel.config import AcceptedAdvice, is_cpp_path
from codekeel.index.depth import find_passthrough_functions
from codekeel.output import (
    LEVEL_BUDGETS,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
)
from codekeel.view.cards import QueryError, QueryResult, open_fresh_index
from codekeel.view.impact import is_test_file

# A1：一个文件里至少这么多个公开函数原样转交，且占其公开函数的这个比例。
MIN_PASSTHROUGH = 3
MIN_PASSTHROUGH_RATE = 0.3
# 这些角色的职责就是转接，薄是设计意图。
THIN_BY_DESIGN = frozenset({"契约", "端口", "适配", "接口", "组合根"})
# A3：至少一起改这么多次，且占其中每个文件改动次数的一半以上。
MIN_TOGETHER = 5
MIN_TOGETHER_SHARE = 0.5
# A4：至少有这么多个生产文件依赖它，且至少改过这么多次。
MIN_DEPENDENTS = 10
MIN_CHANGES = 10

MAX_EVIDENCE = 4


@dataclass(frozen=True)
class AdviceRule:
    title: str
    principle: str
    source: str
    ignore_when: str
    options: str


RULES: dict[str, AdviceRule] = {
    "A1": AdviceRule(
        title="模块太浅",
        principle="好模块用简单的接口藏住较多的实现；只转交参数的函数增加了接口，却没有藏住任何东西",
        source="Ousterhout《A Philosophy of Software Design》：深模块、透传方法",
        ignore_when="这一层有意隔开外部库，或为多个入口提供同一份稳定接口",
        options="让调用方直接用下层；或把调用前后的共同处理收进这一层；或把两层合并",
    ),
    "A2": AdviceRule(
        title="子系统互相依赖",
        principle="依赖关系不应成环；环里的任何一个都不能单独理解、测试或替换",
        source="Martin《Clean Architecture》：无环依赖原则",
        ignore_when="一侧只是集中登记另一侧的实现；或它们本来就是一个概念，那就合并成一个子系统",
        options="把最窄方向用到的内容移到被依赖的一侧；或提取成两边共用的下层；或在内层定义端口，由外层实现",
    ),
    "A3": AdviceRule(
        title="总是一起改，却分在两处",
        principle="因同一个原因而变的代码应放在一起，否则改一件事要记得改好几处",
        source="Martin《Clean Architecture》：共同封闭原则；Fowler《Refactoring》：霰弹式修改",
        ignore_when="两处是同一约定的两端（如前端与后端），或只是那段时间恰好同时开发",
        options="把共同变化的那部分移到一处；或让一处成为唯一来源，另一处由它推出；至少在两边备注里互相指明",
    ),
    "A4": AdviceRule(
        title="很多人依赖的部分经常变",
        principle="被依赖得越多，改动的代价越大，所以越应该稳定",
        source="Martin《Clean Architecture》：稳定依赖原则",
        ignore_when="项目仍在早期，或改动只是往里新增、没有动已有接口",
        options="把常变的部分拆出去，只留下稳定的接口；或让使用方依赖更窄的接口",
    ),
}


@dataclass(frozen=True)
class Advice:
    rule: str
    about: tuple[str, ...]  # 涉及的子系统或文件；与规则编号一起认同一条建议
    facts: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        rule = RULES[self.rule]
        return {
            "rule": self.rule,
            "title": rule.title,
            "about": list(self.about),
            "facts": list(self.facts),
            "principle": rule.principle,
            "source": rule.source,
            "ignore_when": rule.ignore_when,
            "options": rule.options,
        }


def find_shallow_modules(passthrough: dict[str, tuple[int, list[str]]], rules: RuleContext) -> Iterator[Advice]:
    """A1：公开函数里原样转交参数的占比高的文件。`passthrough` 见 `find_passthrough_functions`。"""
    for path, (public, functions) in sorted(passthrough.items()):
        if len(functions) < MIN_PASSTHROUGH or len(functions) < MIN_PASSTHROUGH_RATE * public or is_test_file(path):
            continue
        sub = rules.config.subsystems.get(rules.subsystem_of(path))
        if sub is not None and sub.role in THIN_BY_DESIGN:
            continue
        places = [f"第 {rules.nodes[f].line_start} 行  {rules.nodes[f].name}" for f in functions]
        yield Advice(
            "A1",
            (path,),
            (f"{public} 个公开函数中有 {len(functions)} 个只把参数原样转交给下一层", *_listed(places)),
        )


def find_mutual_dependencies(rules: RuleContext) -> Iterator[Advice]:
    """A2：子系统之间的环；测试代码引起的依赖不算。"""
    used: dict[tuple[str, str], dict[str, int]] = {}  # 方向 -> {哪个文件用到哪个名字: 首次出现的行}
    for edge, src, dst in rules.cross_subsystem_edges(DEPENDENCY_KINDS):
        if not is_test_file(edge["path"]):
            use = f"{edge['path']}:{{line}}  用到 {edge['dst'].split('::', 1)[-1]}"
            used.setdefault((src, dst), {}).setdefault(use, edge["line"])
    graph: dict[str, set[str]] = {}
    for src, dst in used:
        graph.setdefault(src, set()).add(dst)
    for members in strongly_connected(graph):
        inside = {pair: uses for pair, uses in used.items() if set(pair) <= set(members)}
        (src, dst), narrowest = min(inside.items(), key=lambda item: (len(item[1]), item[0]))
        cycle = [src, *_shortest_path(graph, dst, src)]
        yield Advice(
            "A2",
            tuple(members),
            (
                f"例如 {' -> '.join(cycle)}，各段依次 "
                + "、".join(str(len(inside[pair])) for pair in pairwise(cycle))
                + " 处",
                f"全部方向里最窄的是 {src} -> {dst}，共 {len(narrowest)} 处：",
                *_listed([use.format(line=line) for use, line in sorted(narrowest.items())]),
            ),
        )


def _shortest_path(graph: dict[str, set[str]], start: str, end: str) -> list[str]:
    """从 `start` 走到 `end` 经过的节点（含两端）；调用方保证走得到。"""
    came_from = {start: start}
    frontier = [start]
    while end not in came_from:
        reached = [(there, here) for here in frontier for there in sorted(graph.get(here, ()))]
        frontier = []
        for there, here in reached:
            if there not in came_from:
                came_from[there] = here
                frontier.append(there)
    path = [end]
    while path[-1] != start:
        path.append(came_from[path[-1]])
    return path[::-1]


def find_scattered_changes(rules: RuleContext, history: ChangeHistory) -> Iterator[Advice]:
    """A3：分属不同子系统、却多半在同一次提交里修改的生产文件。"""
    linked = {frozenset((_file_of(e["src"]), _file_of(e["dst"]))) for e in rules.edges}
    touched = [
        (path, sub)
        for path in sorted(history.commits_by_file)
        if history.changes(path) >= MIN_TOGETHER and not is_test_file(path) and (sub := rules.subsystem_of(path))
    ]
    pairs: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for (a, sub_a), (b, sub_b) in combinations(touched, 2):
        together = history.together(a, b)
        most_changed = max(history.changes(a), history.changes(b))
        if sub_a == sub_b or together < MIN_TOGETHER or together < MIN_TOGETHER_SHARE * most_changed:
            continue
        connection = "" if frozenset((a, b)) in linked else "；代码里没有直接连接，改一处时容易漏掉另一处"
        fact = (
            f"{a}（改 {history.changes(a)} 次）与 {b}（改 {history.changes(b)} 次）一起改了 {together} 次{connection}"
        )
        first, second = sorted((sub_a, sub_b))
        pairs.setdefault((first, second), []).append((-together, fact))
    for about, found in sorted(pairs.items(), key=lambda item: (min(item[1]), item[0])):
        yield Advice("A3", about, tuple(_listed([fact for _, fact in sorted(found)], indent="")))


def find_unstable_foundations(rules: RuleContext, history: ChangeHistory) -> Iterator[Advice]:
    """A4：被很多生产文件依赖、又经常修改的文件。"""
    dependents: dict[str, set[str]] = {}
    for edge in rules.edges:
        path = edge["path"]
        target = _file_of(edge["dst"])
        if edge["kind"] in DEPENDENCY_KINDS and path != target and not is_test_file(path):
            dependents.setdefault(target, set()).add(path)
    found = [
        (history.changes(path), len(users), path)
        for path, users in dependents.items()
        if len(users) >= MIN_DEPENDENTS and history.changes(path) >= MIN_CHANGES and not is_test_file(path)
    ]
    for changes, users, path in sorted(found, key=lambda item: (-item[0] * item[1], item[2])):
        yield Advice("A4", (path,), (f"{users} 个生产文件依赖它；最近 {history.commits_read} 次提交里改了 {changes} 次",))


def _file_of(node_id: str) -> str:
    return node_id.split("::", 1)[0]


def _listed(lines: list[str], indent: str = "  ") -> list[str]:
    shown = [f"{indent}{line}" for line in lines[:MAX_EVIDENCE]]
    if len(lines) > MAX_EVIDENCE:
        shown.append(f"{indent}另有 {len(lines) - MAX_EVIDENCE} 处")
    return shown


def run_advice(
    repo_root: Path,
    *,
    config_path: Path | None = None,
    db_path: Path | None = None,
    readonly_index: bool = False,
    subsystem: str | None = None,
) -> QueryResult:
    """跑完四条建议并组成报告；`subsystem` 只留下涉及该子系统的条目。"""
    with open_fresh_index(
        repo_root, config_path=config_path, db_path=db_path, readonly_index=readonly_index
    ) as ctx:
        if subsystem is not None and subsystem not in ctx.config.subsystems:
            raise QueryError(f"没有子系统 {subsystem}；用 `codekeel zoom --level 1` 查看全部子系统")
        rules = RuleContext.load(ctx.conn, ctx.config, ctx.repo_root)
        found = [
            *find_shallow_modules(find_passthrough_functions(ctx.conn, ctx.repo_root), rules),
            *find_mutual_dependencies(rules),
        ]
        history = read_change_history(ctx.repo_root, set(rules.file_paths))
        if history is not None:
            found += [*find_scattered_changes(rules, history), *find_unstable_foundations(rules, history)]
        limits = _limits(rules, history)
        stale_warning = ctx.stale_warning

    if subsystem is not None:
        found = [a for a in found if subsystem in {rules.subsystem_of(item) for item in a.about}]
    accepted = {(a.rule, a.about): a for a in ctx.config.accepted_advice}
    current = {(a.rule, a.about) for a in found}
    return _render(
        [a for a in found if (a.rule, a.about) not in accepted],
        [accepted[key] for key in accepted if key in current],
        # 只看一个子系统，或有建议没有运行时，查不到不代表已经解决
        [] if subsystem is not None or history is None else [accepted[key] for key in accepted if key not in current],
        limits,
        stale_warning,
    )


def _limits(rules: RuleContext, history: ChangeHistory | None) -> list[str]:
    """这次的结论受哪些条件限制；不说明的话，“没有建议”会被当成“没有问题”。"""
    limits: list[str] = []
    if history is None:
        limits.append("A3、A4 没有运行：这里读不到 Git 历史")
    else:
        skipped = f"，其中 {history.bulk_commits} 次因一次改动超过 {BULK_COMMIT_FILES} 个文件而不计" if history.bulk_commits else ""
        limits.append(f"A3、A4 只看最近 {history.commits_read} 次提交{skipped}")
    if rules.config.auto_partitioned:
        limits.append("没有 codekeel.yaml，子系统按目录划分；A2、A3 的结论取决于这种划分")
    if any(is_cpp_path(path) for path in rules.file_paths):
        limits.append("A1 不检查 C/C++ 文件")
    return limits


TRIGGERS: dict[str, str] = {
    "A1": f"一个文件里至少 {MIN_PASSTHROUGH} 个公开函数原样转交，且占 {MIN_PASSTHROUGH_RATE:.0%} 以上",
    "A2": "子系统之间有环",
    "A3": f"不同子系统的两个文件一起改过至少 {MIN_TOGETHER} 次，且占各自改动次数的 {MIN_TOGETHER_SHARE:.0%} 以上",
    "A4": f"至少 {MIN_DEPENDENTS} 个生产文件依赖，且至少改过 {MIN_CHANGES} 次",
}


def _render(
    found: list[Advice],
    accepted: list[AcceptedAdvice],
    outdated: list[AcceptedAdvice],
    limits: list[str],
    stale_warning: str | None,
) -> QueryResult:
    sections = [
        TruncatableSection(
            key=rule_id,
            header=f"\n{rule_id} {rule.title}（{len(items)} 条；触发条件：{TRIGGERS[rule_id]}）\n"
            f"  原则：{rule.principle}。{rule.source}\n"
            f"  可以不听：{rule.ignore_when}\n"
            f"  可选做法：{rule.options}",
            items=[f"  - {'、'.join(a.about)}\n" + "\n".join(f"      {fact}" for fact in a.facts) for a in items],
            follow_up="codekeel advise --subsystem <子系统编号>",
        )
        for rule_id, rule in RULES.items()
        if (items := [a for a in found if a.rule == rule_id])
    ]
    suffix = [""]
    if quiet := [rule_id for rule_id in RULES if rule_id not in {a.rule for a in found}]:
        suffix.append("没有新提醒：" + "、".join(f"{rule_id} {RULES[rule_id].title}" for rule_id in quiet))
    suffix += [f"已接受：{a.rule} {'、'.join(a.about)}；理由：{a.why}" for a in accepted]
    suffix += [f"已接受但不再出现，可从 accepted_advice 删去：{a.rule} {'、'.join(a.about)}" for a in outdated]
    suffix += [f"范围：{line}" for line in limits]
    if found:
        suffix.append("看过后决定不改的，写进 codekeel.yaml 的 accepted_advice（rule、about、why），以后不再重复提醒。")
    header = [SOURCE_DATA_NOTICE, f"架构建议 {len(found)} 条。只供参考，不影响 `codekeel check` 的结果。"]
    fitted = fit_to_budget(
        budget=LEVEL_BUDGETS["advise"],
        prefix_lines=[*([stale_warning] if stale_warning else []), *header],
        sections=sections,
        suffix_lines=suffix,
    )
    data = {
        "advice": [a.to_dict() for a in found],
        "accepted": [a.to_dict() for a in accepted],
        "accepted_outdated": [a.to_dict() for a in outdated],
        "limits": limits,
        "omitted": fitted.omitted_counts,
    }
    return QueryResult("ok", "advise", fitted.text, data, stale_warning, fitted.truncated)
