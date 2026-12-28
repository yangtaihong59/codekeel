"""`codekeel advise`：按架构经典给出的八条建议（A1–A8，含防耦合下界与反过度抽象上界）。只提醒，从不让检查失败。

下界（A2–A5）由挂载的 `rustworkx` 图内核（最小反馈弧集 MFAS、支配树封装绕过、LCOM4 连通分量、
Stoer-Wagner 最小割）以及 Code Maat 复杂度×变更热点驱动；上界（A1 与 A6–A8）检出同层空转洋葱皮
与零复用碎片并自动豁免六边形边界角色及单测替身，每条建议均写明事实、原则与出处、何时可不听、可选做法。
"""

from __future__ import annotations

import ast
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import combinations, pairwise
from pathlib import Path
from typing import Any

from codekeel.adapters.graph_engine import (
    SplitSuggestion,
    SplitSymbolInfo,
    analyze_dominators,
    compute_lcom4_islands,
    minimum_feedback_arc_set,
    strongly_connected_components,
    suggest_module_split,
)
from codekeel.check.git_log import BULK_COMMIT_FILES, ChangeHistory, read_change_history
from codekeel.check.model import DEPENDENCY_KINDS, RuleContext
from codekeel.check.upper_bound_advice import (
    HYSTERESIS_MERGE_MAX_LOC,
    MAX_FRAGMENT_CODE_LOC,
    MAX_FRAGMENT_PUBLIC_SYMBOLS,
    MIN_CHAIN_HOPS,
    MIN_CHAIN_MIDDLEMEN,
    find_upper_bound_findings,
)
from codekeel.config import AcceptedAdvice, CodeKeelConfig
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
# A5 (Emerge LCOM4)：大文件/大类至少 400 行、6 个函数/方法，且内部图裂成 >= 3 个孤岛。
MIN_LCOM4_LOC = 400
MIN_LCOM4_CALLABLES = 6
MIN_LCOM4_ISLANDS = 3
MONOLITH_SPLIT_HINT_LOC = 1000

MAX_EVIDENCE = 4

_DUNDER_OR_LOGGER = frozenset(
    {
        "__init__",
        "__new__",
        "__repr__",
        "__str__",
        "__eq__",
        "__ne__",
        "__hash__",
        "__len__",
        "__bool__",
        "__iter__",
        "__enter__",
        "__exit__",
        "__post_init__",
        "constructor",
        "toString",
        "valueOf",
        "log",
        "_log",
        "logger",
        "_logger",
    }
)
_BRANCH_RE = re.compile(r"\b(?:if|elif|else\s+if|for|while|switch|case|catch|except)\b|&&|\|\||\?[^.?]")
_SELF_ATTR_RE = re.compile(r"\b(?:self|this)\.([A-Za-z_][A-Za-z0-9_]*)")
_IDENT_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\b")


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
        source="Martin《Clean Architecture》：无环依赖原则（rustworkx 最小反馈弧集 MFAS）",
        ignore_when="一侧只是集中登记另一侧的实现；或它们本来就是一个概念，那就合并成一个子系统",
        options="优先切断最小反馈弧集（MFAS）指出的破环边，把用到的内容下沉或提取为共用层；或在内层定义端口由外层实现",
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
        principle="被依赖得越多，改动的代价越大，所以越应该稳定（已过滤纯声明式常量/类型表）",
        source="Martin《Clean Architecture》：稳定依赖原则；Tornhill《Code Maat》复杂度×变更热点",
        ignore_when="项目仍在早期，或改动只是往里新增、没有动已有接口",
        options="把常变的部分拆出去，只留下稳定的接口；或让使用方依赖更窄的接口",
    ),
    "A5": AdviceRule(
        title="职责混杂（LCOM4 偏高）",
        principle="高内聚模块应围绕同一组状态与协作函数组织；内部调用与共享状态图裂成多个互不相连的孤岛，说明多个职责被塞进同一文件或类",
        source="Hitz & Montazeri《LCOM4》/ Emerge 内聚度分析（rustworkx 连通分量 + 最小割）",
        ignore_when="文件是有意汇总独立纯函数的工具集合，或集中登记各类处理器的注册表",
        options="按连通孤岛把互不协作的职责拆分为独立模块；运行 `codekeel check --suggest-split <目标>` 查看最小割拆分方案",
    ),
    "A6": AdviceRule(
        title="单一实现的内部抽象",
        principle="抽象层需要多态替换收益来抵消跳转与维护成本；非边界内部抽象若全仓仅有唯一具体实现且无测试替身，只会增加空转间接层",
        source="Martin YAGNI 原则；Fowler《Refactoring》：Speculative Generality",
        ignore_when="近期即将接入第二种实现，或用于隔离外部慢依赖以便离线打桩测试",
        options="在真正出现第二种实现前直接使用具体类，减少无多态收益的间接跳转；若属边界扩展点，可将子系统角色标为端口或契约",
    ),
    "A7": AdviceRule(
        title="多层直线转交链",
        principle="跨函数或跨文件连续多层单进单出原样转交没有隐藏复杂度，反而让每次改参数或字段都必须连穿多层同步修改",
        source="Ousterhout《A Philosophy of Software Design》：Pass-Through Chain；Fowler《Refactoring》：Middle Man",
        ignore_when="中间节点承担了跨线程调度、权限拦截或协议边界转换",
        options="合并冗余中间跳板让调用方直连实际实现；或把跨切面共同逻辑收拢进中间层使其变深",
    ),
    "A8": AdviceRule(
        title="只服务一处的碎片文件",
        principle="只服务同子系统内唯一上游的超小逻辑文件会增加跳转与维护碎片，却未形成可复用的深模块；合并后仍远低于 A5 拆分阈值时应优先内联",
        source="Ousterhout《A Philosophy of Software Design》：Classitis / Over-Fragmentation",
        ignore_when="该文件承载独立演进的领域概念、刻意隔离重外部依赖，或即将被同子系统其他文件复用",
        options="将逻辑内联回唯一上游文件以消除零复用碎片；若上游文件接近膨胀线则会由防震荡守卫自动豁免",
    ),
}


@dataclass(frozen=True)
class Advice:
    rule: str
    about: tuple[str, ...]  # 涉及的子系统或文件；与规则编号一起认同一条建议
    facts: tuple[str, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        rule = RULES[self.rule]
        out: dict[str, Any] = {
            "rule": self.rule,
            "title": rule.title,
            "about": list(self.about),
            "facts": list(self.facts),
            "principle": rule.principle,
            "source": rule.source,
            "ignore_when": rule.ignore_when,
            "options": rule.options,
        }
        if self.metadata:
            out["metadata"] = self.metadata
        return out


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
    """A2：子系统之间的环，利用 `rustworkx` 最小反馈弧集（MFAS）精确定位真正破环的最小边集。"""
    used: dict[tuple[str, str], dict[str, int]] = {}  # 方向 -> {哪个文件用到哪个名字: 首次出现的行}
    for edge, src, dst in rules.cross_subsystem_edges(DEPENDENCY_KINDS):
        if not is_test_file(edge["path"]):
            use = f"{edge['path']}:{{line}}  用到 {edge['dst'].split('::', 1)[-1]}"
            used.setdefault((src, dst), {}).setdefault(use, edge["line"])
    graph: dict[str, set[str]] = {}
    for src, dst in used:
        graph.setdefault(src, set()).add(dst)

    for members in strongly_connected_components(graph):
        member_set = set(members)
        inside = {pair: uses for pair, uses in used.items() if set(pair) <= member_set}
        weights = {pair: len(uses) for pair, uses in inside.items()}
        mfas = minimum_feedback_arc_set(weights, members)
        if not mfas.edges:
            continue

        primary = mfas.edges[0]
        src, dst = primary.src, primary.dst
        cycle = [src, *_shortest_path(graph, dst, src)]
        cycle_line = (
            f"例如 {' -> '.join(cycle)}，各段依次 "
            + "、".join(str(len(inside[pair])) for pair in pairwise(cycle))
            + " 处"
        )

        # Build MFAS metadata for Web UI highlighting & JSON consumers
        mfas_sites = [
            {
                "src": arc.src,
                "dst": arc.dst,
                "weight": arc.weight,
                "sites": [use.format(line=line) for use, line in sorted(inside[(arc.src, arc.dst)].items())],
            }
            for arc in mfas.edges
        ]
        meta = {
            "mfas": mfas.to_dict(),
            "cut_edges": mfas_sites,
            "cycle_example": cycle,
        }

        if len(members) == 2 and len(mfas.edges) == 1:
            narrowest = inside[(src, dst)]
            facts = (
                cycle_line,
                f"全部方向里最窄的是 {src} -> {dst}，共 {len(narrowest)} 处：",
                *_listed([use.format(line=line) for use, line in sorted(narrowest.items())]),
            )
        elif len(mfas.edges) == 1:
            cut_uses = inside[(src, dst)]
            exact_tag = "精确最小反馈弧集 MFAS" if mfas.is_exact else "最小反馈弧集 MFAS"
            facts = (
                cycle_line,
                (
                    f"破环切口（{exact_tag}，切断此 1 条边即可解除全部 {len(members)} 个子系统的循环）："
                    f"{src} -> {dst}，共 {len(cut_uses)} 处："
                ),
                *_listed([use.format(line=line) for use, line in sorted(cut_uses.items())]),
            )
        else:
            exact_tag = "精确最小反馈弧集 MFAS" if mfas.is_exact else "最小反馈弧集 MFAS"
            arc_lines: list[str] = []
            for arc in mfas.edges:
                sites = [use.format(line=line) for use, line in sorted(inside[(arc.src, arc.dst)].items())]
                preview = f"（如 {sites[0]}）" if sites else ""
                arc_lines.append(f"{arc.src} -> {arc.dst}（{arc.weight} 处）{preview}")
            facts = (
                cycle_line,
                f"破环切口（{exact_tag}，切断以下 {len(mfas.edges)} 条边共 {mfas.total_weight} 处依赖即可解除全部循环）：",
                *_listed(arc_lines),
            )

        yield Advice("A2", tuple(members), facts, metadata=meta)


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
    pairs: dict[tuple[str, str], list[tuple[int, str, dict[str, Any]]]] = {}
    for (a, sub_a), (b, sub_b) in combinations(touched, 2):
        together = history.together(a, b)
        changes_a = history.changes(a)
        changes_b = history.changes(b)
        most_changed = max(changes_a, changes_b)
        if sub_a == sub_b or together < MIN_TOGETHER or together < MIN_TOGETHER_SHARE * most_changed:
            continue
        connection = "" if frozenset((a, b)) in linked else "；代码里没有直接连接，改一处时容易漏掉另一处"
        fact = f"{a}（改 {changes_a} 次）与 {b}（改 {changes_b} 次）一起改了 {together} 次{connection}"
        first, second = sorted((sub_a, sub_b))
        pair_meta = {
            "file_a": a,
            "file_b": b,
            "sub_a": sub_a,
            "sub_b": sub_b,
            "changes_a": changes_a,
            "changes_b": changes_b,
            "together": together,
            "share": round(together / most_changed, 4) if most_changed else 0.0,
            "cochange_commits": history.together_shas(a, b)[:10],
        }
        pairs.setdefault((first, second), []).append((-together, fact, pair_meta))
    for about, found in sorted(pairs.items(), key=lambda item: (min((x[0], x[1]) for x in item[1]), item[0])):
        ordered = sorted(found, key=lambda x: (x[0], x[1]))
        yield Advice(
            "A3",
            about,
            tuple(_listed([fact for _, fact, _ in ordered], indent="")),
            metadata={"pairs": [meta for _, _, meta in ordered]},
        )


def _file_logic_profile(path: str, rules: RuleContext) -> tuple[int, int, int, int]:
    """Code Maat 复杂度画像：返回 `(callable_count, const_count, branch_complexity, line_count)`。"""
    callable_count = 0
    const_count = 0
    for n in rules.nodes.values():
        if n.path != path:
            continue
        if n.kind in ("function", "method"):
            callable_count += 1
        elif n.kind == "const":
            const_count += 1
    file_node = rules.nodes.get(path)
    line_count = file_node.line_end if file_node is not None else 0

    branch_complexity = 0
    abs_path = rules.repo_root / path
    if abs_path.is_file():
        try:
            text = abs_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if path.endswith(".py") and text:
            try:
                tree = ast.parse(text)
                for node in ast.walk(tree):
                    if isinstance(
                        node,
                        (
                            ast.If,
                            ast.For,
                            ast.AsyncFor,
                            ast.While,
                            ast.Try,
                            ast.IfExp,
                            ast.BoolOp,
                            ast.Match,
                        ),
                    ):
                        branch_complexity += 1
            except SyntaxError:
                branch_complexity = len(_BRANCH_RE.findall(text))
        elif text:
            branch_complexity = len(_BRANCH_RE.findall(text))

    return callable_count, const_count, branch_complexity, line_count


def _is_declarative_data_registry(callable_count: int, const_count: int, branch_complexity: int) -> bool:
    """识别纯声明式数据/常量/类型表（如 builtin_data.py、types.ts），避免 Code Maat A4 误报。"""
    if callable_count == 0:
        return True
    return callable_count <= 2 and const_count >= 3 and branch_complexity <= 2


def find_unstable_foundations(rules: RuleContext, history: ChangeHistory) -> Iterator[Advice]:
    """A4：被很多生产文件依赖、又经常修改的逻辑热点文件（经 Code Maat 复杂度过滤纯数据表）。"""
    dependents: dict[str, set[str]] = {}
    for edge in rules.edges:
        path = edge["path"]
        target = _file_of(edge["dst"])
        if edge["kind"] in DEPENDENCY_KINDS and path != target and not is_test_file(path):
            dependents.setdefault(target, set()).add(path)
    found: list[tuple[int, int, str, int, int, int]] = []
    for path, users in dependents.items():
        changes = history.changes(path)
        if len(users) < MIN_DEPENDENTS or changes < MIN_CHANGES or is_test_file(path):
            continue
        callables, consts, branches, loc = _file_logic_profile(path, rules)
        if _is_declarative_data_registry(callables, consts, branches):
            continue
        found.append((changes, len(users), path, callables, branches, loc))

    for changes, users, path, callables, branches, loc in sorted(found, key=lambda item: (-item[0] * item[1], item[2])):
        facts = [f"{users} 个生产文件依赖它；最近 {history.commits_read} 次提交里改了 {changes} 次"]
        meta: dict[str, Any] = {
            "dependents": users,
            "changes": changes,
            "callable_count": callables,
            "branch_complexity": branches,
            "line_count": loc,
        }
        if loc >= MONOLITH_SPLIT_HINT_LOC:
            facts.append(
                f"结构规模 {loc} 行 / {callables} 个函数 / {branches} 处分支；可运行 `codekeel check --suggest-split {path}` 查看最小割拆分建议"
            )
            meta["suggest_split_target"] = path
        yield Advice("A4", (path,), tuple(facts), metadata=meta)


def _extract_intra_file_links(
    file_path: str,
    symbols: list[Any],
    edges: list[dict[str, Any]],
    repo_root: Path,
) -> tuple[list[tuple[str, str]], list[tuple[str, str, float]]]:
    """Build intra-file undirected links (direct calls/type refs + shared state/helpers) for LCOM4 & Min-Cut."""
    sym_ids = {s.id for s in symbols}
    sym_by_name = {s.name: s.id for s in symbols}
    links: list[tuple[str, str]] = []
    weighted: list[tuple[str, str, float]] = []

    # 1. Direct indexed edges between symbols in the file (including methods -> enclosing class)
    method_owner = {s.id: s.parent for s in symbols if s.kind == "method" and s.parent in sym_ids}
    for e in edges:
        src = method_owner.get(e["src"], e["src"])
        dst = method_owner.get(e["dst"], e["dst"])
        if src in sym_ids and dst in sym_ids and src != dst:
            links.append((src, dst))
            w = 2.0 if e["kind"] == "call" else 1.0
            weighted.append((src, dst, w))

    # 2. Shared internal state / helper / constant / field references from source line slices
    abs_path = repo_root / file_path
    if abs_path.is_file():
        try:
            src_lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            src_lines = []
        if src_lines:
            # Map non-callable module constants/types and instance fields to referencing callables
            token_users: dict[str, list[str]] = {}
            private_names = {s.name for s in symbols if s.kind in ("const", "type", "class", "function")}
            for s in symbols:
                if s.kind not in ("function", "method", "class"):
                    continue
                lo = max(0, s.line_start - 1)
                hi = min(len(src_lines), max(s.line_end, s.line_start))
                body = "\n".join(src_lines[lo:hi])
                # Instance attribute usage (`self.foo` / `this.foo`)
                for attr in set(_SELF_ATTR_RE.findall(body)):
                    if attr not in _DUNDER_OR_LOGGER:
                        token_users.setdefault(f"field:{attr}", []).append(s.id)
                # Direct references to sibling top-level symbols inside this file
                for ident in set(_IDENT_RE.findall(body)):
                    if ident != s.name and ident in private_names and ident not in _DUNDER_OR_LOGGER:
                        other_id = sym_by_name.get(ident)
                        if other_id and other_id != s.id:
                            links.append((s.id, other_id))
                            weighted.append((s.id, other_id, 1.0))

            for tok, users in token_users.items():
                if 2 <= len(users) <= 20:
                    # Connect via virtual state node for LCOM4, and pairwise with damped weight for Min-Cut
                    for u in users:
                        links.append((u, tok))
                    pair_w = 1.0 / max(1, len(users) - 1)
                    for a, b in combinations(sorted(set(users)), 2):
                        weighted.append((a, b, pair_w))

    return links, weighted


def find_low_cohesion_modules(rules: RuleContext) -> Iterator[Advice]:
    """A5 (Emerge LCOM4)：检测大文件或大类内部裂成 >= 3 个互不相连职责孤岛的模块。"""
    nodes_by_file: dict[str, list[Any]] = {}
    for n in rules.nodes.values():
        if n.path and n.kind in ("function", "method", "class", "type", "const"):
            nodes_by_file.setdefault(n.path, []).append(n)

    # Pre-bucket intra-file edges once in O(|E|) so 17k-file repos stay fast
    intra_edges_by_file: dict[str, list[dict[str, Any]]] = {}
    for e in rules.edges:
        sf = _file_of(e["src"])
        if sf == _file_of(e["dst"]):
            intra_edges_by_file.setdefault(sf, []).append(e)

    candidates: list[tuple[int, int, str, list[list[str]], str]] = []

    for path in sorted(rules.file_paths):
        if is_test_file(path):
            continue
        fnode = rules.nodes.get(path)
        if fnode is None or fnode.line_end < MIN_LCOM4_LOC:
            continue
        sub = rules.config.subsystems.get(rules.subsystem_of(path))
        if sub is not None and sub.role in THIN_BY_DESIGN:
            continue

        file_syms = nodes_by_file.get(path, [])
        file_edges = intra_edges_by_file.get(path, [])
        top_callables = [
            s
            for s in file_syms
            if s.kind in ("function", "class") and s.name not in _DUNDER_OR_LOGGER
        ]
        if len(top_callables) >= MIN_LCOM4_CALLABLES:
            links, _ = _extract_intra_file_links(path, file_syms, file_edges, rules.repo_root)
            islands = compute_lcom4_islands([s.id for s in top_callables], links)
            non_trivial_islands = [isl for isl in islands if len(isl) >= 2]
            # Require >= 3 disconnected islands with >= 2 multi-symbol clusters (or >= 4 islands on huge files)
            # to avoid flagging small pure-function utility toolboxes.
            if len(islands) >= MIN_LCOM4_ISLANDS and (len(non_trivial_islands) >= 2 or (fnode.line_end >= MONOLITH_SPLIT_HINT_LOC and len(islands) >= 4)):
                candidates.append((len(islands), fnode.line_end, path, islands, path))
                continue

        # Also inspect large classes inside the file (`>= 400` LOC, `>= 6` methods)
        for cls in [s for s in file_syms if s.kind == "class" and (s.line_end - s.line_start) >= MIN_LCOM4_LOC]:
            methods = [
                m
                for m in file_syms
                if m.kind == "method" and m.parent == cls.id and m.name not in _DUNDER_OR_LOGGER
            ]
            if len(methods) < MIN_LCOM4_CALLABLES:
                continue
            links, _ = _extract_intra_file_links(path, methods, file_edges, rules.repo_root)
            islands = compute_lcom4_islands([m.id for m in methods], links)
            if len(islands) >= MIN_LCOM4_ISLANDS:
                candidates.append((len(islands), cls.line_end - cls.line_start, cls.id, islands, path))

    for lcom4, loc, target_id, islands, split_path in sorted(candidates, key=lambda x: (-x[0], -x[1], x[2])):
        island_lines: list[str] = []
        island_meta: list[list[str]] = []
        for idx, isl in enumerate(islands, start=1):
            names = [rules.nodes[nid].name if nid in rules.nodes else nid.rsplit("::", 1)[-1] for nid in isl]
            island_meta.append(names)
            preview = "、".join(names[:4]) + (f" 等 {len(names)} 个" if len(names) > 4 else "")
            island_lines.append(f"孤岛 {idx}（{len(names)} 个符号）：{preview}")
        facts = (
            f"共 {loc} 行，内部调用与共享状态图裂成 {lcom4} 个互不相连的职责孤岛（LCOM4 = {lcom4}）：",
            *_listed(island_lines),
            f"可运行 `codekeel check --suggest-split {split_path}` 查看最小割拆分方案",
        )
        yield Advice(
            "A5",
            (target_id,),
            facts,
            metadata={
                "lcom4": lcom4,
                "line_count": loc,
                "islands": island_meta[:8],
                "suggest_split_target": split_path,
            },
        )


def compute_split_suggestion(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    repo_root: Path,
    target: str,
) -> SplitSuggestion | None:
    """Compute a `rustworkx` Min-Cut / Connected-Components split plan for a file or subsystem."""
    rules = RuleContext.load(conn, config, repo_root)
    norm_target = target.strip().lstrip("./")

    # Resolve target as exact file path, suffix match, or subsystem ID
    target_files: list[str] = []
    if norm_target in rules.nodes and rules.nodes[norm_target].kind == "file":
        target_files = [norm_target]
    elif norm_target in config.subsystems:
        target_files = sorted(
            p for p in rules.file_paths if config.path_to_subsystem(p) == norm_target and not is_test_file(p)
        )
    else:
        suffix_hits = [p for p in rules.file_paths if p.endswith("/" + norm_target) or p == norm_target]
        if len(suffix_hits) == 1:
            target_files = suffix_hits
        else:
            raise QueryError(f"未找到可拆分目标 {target!r}（请指定仓库相对文件路径或子系统 ID）")

    if not target_files:
        return None

    # Single-file symbol-level split
    if len(target_files) == 1:
        fpath = target_files[0]
        file_syms = [
            n
            for n in rules.nodes.values()
            if n.path == fpath and n.kind in ("function", "class", "type", "port", "const")
        ]
        # If the file is mostly a single giant class, split at the method level!
        top_callables = [s for s in file_syms if s.kind in ("function", "class")]
        if len(top_callables) < 4:
            methods = [
                n
                for n in rules.nodes.values()
                if n.path == fpath and n.kind == "method" and n.name not in _DUNDER_OR_LOGGER
            ]
            if len(methods) >= 4:
                file_syms = methods

        if len(file_syms) < 4:
            return None

        _, weighted = _extract_intra_file_links(fpath, file_syms, rules.edges, repo_root)
        infos = [
            SplitSymbolInfo(
                id=s.id,
                name=s.name,
                kind=s.kind,
                line_start=s.line_start,
                line_end=s.line_end,
                is_public=bool(s.is_public),
            )
            for s in file_syms
        ]
        return suggest_module_split(fpath, infos, weighted, max_parts=3)

    # Subsystem-level file split
    fset = set(target_files)
    file_infos = [
        SplitSymbolInfo(
            id=fp,
            name=Path(fp).name,
            kind="file",
            line_start=1,
            line_end=rules.nodes[fp].line_end if fp in rules.nodes else 1,
            is_public=True,
        )
        for fp in target_files
        if fp in rules.nodes
    ]
    weighted_file_edges: list[tuple[str, str, float]] = []
    for e in rules.edges:
        sf = _file_of(e["src"])
        df = _file_of(e["dst"])
        if sf in fset and df in fset and sf != df:
            weighted_file_edges.append((sf, df, 1.0))
    return suggest_module_split(norm_target, file_infos, weighted_file_edges, max_parts=3)


def find_encapsulation_bypasses(rules: RuleContext) -> list[dict[str, Any]]:
    """Run Lengauer-Tarjan dominator analysis across subsystems to find gateway encapsulation bypasses."""
    # Pre-group files and edges by destination subsystem in a single O(|E|) pass
    files_by_sub: dict[str, list[str]] = {}
    file_sub_map: dict[str, str] = {}
    for p in rules.file_paths:
        if is_test_file(p):
            continue
        sid = rules.subsystem_of(p)
        if sid:
            files_by_sub.setdefault(sid, []).append(p)
            file_sub_map[p] = sid

    internal_by_sub: dict[str, set[tuple[str, str]]] = {}
    ext_by_sub: dict[str, dict[str, list[str]]] = {}
    for e in rules.edges:
        if e["kind"] not in DEPENDENCY_KINDS:
            continue
        sf = _file_of(e["src"])
        df = _file_of(e["dst"])
        if sf == df or is_test_file(sf):
            continue
        dst_sub = file_sub_map.get(df)
        if not dst_sub:
            continue
        if file_sub_map.get(sf) == dst_sub:
            internal_by_sub.setdefault(dst_sub, set()).add((sf, df))
        else:
            ext_by_sub.setdefault(dst_sub, {}).setdefault(df, []).append(sf)

    out: list[dict[str, Any]] = []
    for sub_id in sorted(files_by_sub):
        sub_files = files_by_sub[sub_id]
        if len(sub_files) < 2 or len(sub_files) > 300:
            # Skip single-file subsystems or massive flat vendor directories where single-gateway
            # facade analysis is neither meaningful nor fast.
            continue
        internal_edges = sorted(internal_by_sub.get(sub_id, ()))
        ext_callers = ext_by_sub.get(sub_id)
        if not internal_edges or not ext_callers:
            continue
        dom = analyze_dominators(sub_files, internal_edges, ext_callers)
        for bp in dom.bypasses:
            out.append({"subsystem": sub_id, **bp.to_dict()})
    return out


def _file_of(node_id: str) -> str:
    return node_id.split("::", 1)[0]


def _listed(lines: list[str], indent: str = "  ") -> list[str]:
    shown = [f"{indent}{line}" for line in lines[:MAX_EVIDENCE]]
    if len(lines) > MAX_EVIDENCE:
        shown.append(f"{indent}另有 {len(lines) - MAX_EVIDENCE} 处")
    return shown


def collect_advice_in_context(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    repo_root: Path,
    *,
    git_repo_root: Path | None = None,
    history_rev: str = "HEAD",
    subsystem: str | None = None,
) -> tuple[list[Advice], list[AcceptedAdvice], list[AcceptedAdvice], ChangeHistory | None, list[dict[str, Any]], list[str]]:
    """Run A1-A8 rules on an already-open index context, optionally reading git log from `git_repo_root` at `history_rev`."""
    if subsystem is not None and subsystem not in config.subsystems:
        raise QueryError(f"没有子系统 {subsystem}；用 `codekeel zoom --level 1` 查看全部子系统")
    rules = RuleContext.load(conn, config, repo_root)
    found = [
        *find_shallow_modules(find_passthrough_functions(conn, repo_root), rules),
        *find_mutual_dependencies(rules),
    ]
    history = read_change_history(git_repo_root or repo_root, set(rules.file_paths), rev=history_rev)
    if history is not None:
        found += [*find_scattered_changes(rules, history), *find_unstable_foundations(rules, history)]
    found += [*find_low_cohesion_modules(rules)]
    found += [
        Advice(f.rule, f.about, f.facts, metadata=f.metadata)
        for f in find_upper_bound_findings(
            rules,
            thin_roles=THIN_BY_DESIGN,
            min_lcom4_loc=MIN_LCOM4_LOC,
        )
    ]
    bypasses = find_encapsulation_bypasses(rules)
    limits = _limits(rules, history)

    if subsystem is not None:
        found = [a for a in found if subsystem in {rules.subsystem_of(item) for item in a.about}]
        bypasses = [b for b in bypasses if b["subsystem"] == subsystem]
    accepted_map = {(a.rule, tuple(sorted(a.about))): a for a in config.accepted_advice}
    current = {(a.rule, tuple(sorted(a.about))) for a in found}
    active = [a for a in found if (a.rule, tuple(sorted(a.about))) not in accepted_map]
    accepted = [accepted_map[key] for key in accepted_map if key in current]
    outdated = (
        []
        if subsystem is not None or history is None
        else [accepted_map[key] for key in accepted_map if key not in current]
    )
    return active, accepted, outdated, history, bypasses, limits


def run_advice(
    repo_root: Path,
    *,
    config_path: Path | None = None,
    db_path: Path | None = None,
    readonly_index: bool = False,
    no_cache: bool = False,
    subsystem: str | None = None,
    include_cache_stats: bool = False,
) -> QueryResult:
    """跑完八条建议（A1–A8）并组成报告；`subsystem` 只留下涉及该子系统的条目。"""
    with open_fresh_index(
        repo_root,
        config_path=config_path,
        db_path=db_path,
        readonly_index=readonly_index,
        no_cache=no_cache,
    ) as ctx:
        active, accepted, outdated, _, bypasses, limits = collect_advice_in_context(
            ctx.conn,
            ctx.config,
            ctx.repo_root,
            subsystem=subsystem,
        )
        stale_warning = ctx.stale_warning
        cache_stats = ctx.cache_stats

    res = _render(
        active,
        accepted,
        outdated,
        limits,
        stale_warning,
        bypasses=bypasses,
    )
    if include_cache_stats and cache_stats is not None:
        res.data["cache_stats"] = cache_stats.to_dict()
    return res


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
    a1_skip = sorted({
        n.lang for n in rules.nodes.values()
        if n.kind == "file" and n.lang not in ("", "python", "typescript", "http")
    })
    if a1_skip:
        limits.append(f"A1、A6–A8 不检查 {'、'.join('C/C++' if lg == 'cpp' else lg for lg in a1_skip)} 文件")
    non_py_program_langs = sorted({
        lg
        for lg, facts in rules.facts_by_path.values()
        if facts.get("from_program") and lg != "python" and lg not in a1_skip
    })
    if non_py_program_langs:
        limits.append(f"A6–A8 不检查由外部工具分析的 {'、'.join(non_py_program_langs)} 文件")
    return limits


TRIGGERS: dict[str, str] = {
    "A1": f"一个文件里至少 {MIN_PASSTHROUGH} 个公开函数原样转交，且占 {MIN_PASSTHROUGH_RATE:.0%} 以上",
    "A2": "子系统之间有环（rustworkx 最小反馈弧集 MFAS 定位切口）",
    "A3": f"不同子系统的两个文件一起改过至少 {MIN_TOGETHER} 次，且占各自改动次数的 {MIN_TOGETHER_SHARE:.0%} 以上",
    "A4": f"至少 {MIN_DEPENDENTS} 个生产文件依赖、至少改过 {MIN_CHANGES} 次，且非纯声明式常量/类型表",
    "A5": f"生产文件或类至少 {MIN_LCOM4_LOC} 行且 {MIN_LCOM4_CALLABLES} 个函数/方法，内部图裂成 >= {MIN_LCOM4_ISLANDS} 个孤岛",
    "A6": "非边界子系统内行为抽象（ABC/Protocol/abstract class/方法接口）全仓仅 1 个生产实现且无测试替身",
    "A7": f"生产调用图上连续 >= {MIN_CHAIN_HOPS} 跳（>= {MIN_CHAIN_MIDDLEMEN} 个非边界单进单出低复杂度中间跳板）的直线转交链",
    "A8": (
        f"非边界非入口超小逻辑文件（有效代码 <= {MAX_FRAGMENT_CODE_LOC} 行、公开符号 <= {MAX_FRAGMENT_PUBLIC_SYMBOLS} 个）"
        f"仅被同子系统唯一上游依赖，且合并后 <= {HYSTERESIS_MERGE_MAX_LOC} 行（低于 A5 阈值 {MIN_LCOM4_LOC} 行）"
    ),
}


def _render(
    found: list[Advice],
    accepted: list[AcceptedAdvice],
    outdated: list[AcceptedAdvice],
    limits: list[str],
    stale_warning: str | None,
    *,
    bypasses: list[dict[str, Any]] | None = None,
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
    if bypasses:
        bp_preview = "；".join(
            f"{b['subsystem']}: {', '.join(b['bypass_callers'][:2])} 绕过 {Path(b['gateway']).name} 直连 {Path(b['internal_target']).name}"
            for b in bypasses[:3]
        )
        suffix.append(f"支配树封装绕过（Lengauer-Tarjan，共 {len(bypasses)} 处）：{bp_preview}")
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
        "encapsulation_bypasses": bypasses or [],
        "limits": limits,
        "omitted": fitted.omitted_counts,
    }
    return QueryResult("ok", "advise", fitted.text, data, stale_warning, fitted.truncated)
