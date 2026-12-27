"""汇总 Rust 解析结果：生成节点、连接、无法判定记录与文档备注，并提供公开入口；作用域、方法分派与类型求值由下层模块完成。

可信度只分两种来源：写明的路径唯一指到一个仓内条目记 `确定`；依赖接收者类型、或写在宏实参里的调用记
`推断`。指不唯一、接收者类型不明、trait 动态分发的记无法判定；标准库和外部 crate 不记连接。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from codekeel.config import CodeKeelConfig, normalize_rel_path
from codekeel.extract.notes import (
    ParsedDocstring,
    diagnose_callable_notes,
    parse_cppdoc,
)
from codekeel.extract.rust_facts import (
    RustCallFact,
    RustFileFacts,
    RustImportFact,
    RustSymbolFact,
)
from codekeel.index.schema import (
    EdgeRecord,
    FileRecord,
    NodeRecord,
    NoteRecord,
    UnresolvedRecord,
)
from codekeel.resolve.rust_cargo import CargoWorkspace, find_manifests
from codekeel.resolve.rust_index import (
    IndexCombiner,
    PositionAnswer,
    SiteOutcome,
    SiteRef,
)
from codekeel.resolve.rust_methods import (
    CONFIDENCE_CERTAIN,
    CONFIDENCE_INFERRED,
    REASON_CANDIDATE,
    REASON_COMMON_NAME,
    REASON_DYNAMIC,
    RUST_COMMON_METHOD_NAMES,
    CallEdge,
    CallOutcome,
    CallUnresolved,
    MethodResolver,
    edge_to_type,
)
from codekeel.resolve.rust_scope import (
    AssocDef,
    ExternalRefTracker,
    ItemDef,
    LookupResult,
    ModDef,
    Module,
    ScopeResolver,
    VariantDef,
    def_node_id,
)
from codekeel.resolve.rust_types import TypeEvaluator

CONFIDENCE_DECLARED = "声明"


@dataclass(frozen=True)
class ResolvedRustRepo:
    """整个仓库的 Rust 解析产物，直接交由索引构建器入库。"""

    nodes: tuple[NodeRecord, ...]
    edges: tuple[EdgeRecord, ...]
    unresolved: tuple[UnresolvedRecord, ...]
    notes: tuple[NoteRecord, ...]
    files: tuple[FileRecord, ...]
    parsed_docs: dict[str, ParsedDocstring]
    test_files: tuple[str, ...]  # 每个挂载点都只在测试构建里的文件
    # 指到仓外的引用：`(文件, 行号, 写全的路径, 是否推断, 是否测试代码)`
    external_refs: tuple[tuple[str, int, str, bool, bool], ...]


class _RustRepoResolver:
    """编排 Cargo、作用域、方法表与类型求值器，把单文件事实拼装成 `ResolvedRustRepo`。"""

    def __init__(
        self,
        repo_root: Path,
        facts_by_path: dict[str, RustFileFacts],
        config: CodeKeelConfig,
        scip_answers: Mapping[tuple[str, int, int], PositionAnswer] | None = None,
    ) -> None:
        self.facts_by_path = facts_by_path
        self.config = config
        self.known_files: set[str] = set(facts_by_path)

        crates = CargoWorkspace(repo_root.resolve(), self.known_files).crates()
        self.scope = ScopeResolver(facts_by_path, crates)
        self.methods = MethodResolver(self.scope, facts_by_path)
        self.types = TypeEvaluator(self.scope, self.methods)
        self.external_refs = ExternalRefTracker()

        self.nodes: list[NodeRecord] = []
        self.node_by_id: dict[str, NodeRecord] = {}
        self.index = IndexCombiner(scip_answers, self.scope, self.methods, self.node_by_id)
        self.edges: list[EdgeRecord] = []
        self._edge_keys: set[tuple[str, str, str, int, str]] = set()
        self.unresolved: list[UnresolvedRecord] = []
        self._unresolved_keys: set[tuple[str, str, int, str, str]] = set()
        self._candidates_json: dict[tuple[str, ...], str] = {}  # 同名方法的候选列表会反复出现
        self.notes: list[NoteRecord] = []
        self.files: list[FileRecord] = []
        self.parsed_docs: dict[str, ParsedDocstring] = {}
        self._linked: set[tuple[str, str, int]] = set()  # 已有依赖连接的 `(源, 目标, 行)`

    def resolve(self) -> ResolvedRustRepo:
        """按固定阶段产出节点、impl 边、导入边、调用边、类型引用与注释诊断。"""
        self._emit_file_nodes()
        self._emit_symbol_nodes()
        self._resolve_impl_edges()
        self._resolve_imports()
        self._resolve_calls()
        self._resolve_type_refs()
        self._emit_declared_note_edges()
        self._emit_callable_diagnostics()
        return ResolvedRustRepo(
            nodes=tuple(self.nodes), edges=tuple(self.edges), unresolved=tuple(self.unresolved),
            notes=tuple(self.notes), files=tuple(self.files), parsed_docs=self.parsed_docs,
            test_files=self.scope.test_files(), external_refs=self.external_refs.sorted_refs(),
        )

    def _add_node(self, node: NodeRecord) -> None:
        if node.id not in self.node_by_id:
            self.node_by_id[node.id] = node
            self.nodes.append(node)

    def _add_edge(
        self, src: str, dst: str, kind: str, confidence: str, path: str, line: int, via: str = ""
    ) -> None:
        key = (src, dst, kind, line, confidence)
        if src != dst and key not in self._edge_keys:
            self._edge_keys.add(key)
            self._linked.add((src, dst, line))
            self.edges.append(EdgeRecord(src, dst, kind, confidence, path, line, via))

    def _add_unresolved(
        self, src: str, name: str, path: str, line: int, reason: str, candidates: Iterable[str] = ()
    ) -> None:
        found = tuple(candidates)
        if (cands := self._candidates_json.get(found)) is None:
            cands = self._candidates_json[found] = json.dumps(sorted(set(found))[:20], ensure_ascii=False)
        key = (src, name, line, reason, cands)
        if key not in self._unresolved_keys:
            self._unresolved_keys.add(key)
            self.unresolved.append(UnresolvedRecord(src, name, path, line, reason, cands))

    # ------------------------------------------------------------------ 节点与 impl 边

    def _emit_file_nodes(self) -> None:
        """为每个 `.rs` 文件建立文件节点与文档备注，必要时补齐 `unassigned` 子系统。"""
        need_unassigned = False
        for rel in sorted(self.known_files):
            facts = self.facts_by_path[rel]
            sub = self.config.path_to_subsystem(rel) or "unassigned"
            need_unassigned |= sub == "unassigned"
            self.files.append(FileRecord(path=rel, sha=facts.sha, parse_error=facts.parse_error))
            parsed = parse_cppdoc(rel, facts.doc_raw, facts.doc_line or 1)
            self.parsed_docs[rel] = parsed
            self.notes.extend(parsed.notes)
            self._add_node(
                NodeRecord(
                    id=rel, parent=sub, level=2, kind="file", lang="rust", path=rel,
                    line_start=1, line_end=max(1, facts.line_count), name=PurePosixPath(rel).name,
                    signature="", is_public=1, is_planned=0, summary=parsed.summary,
                    summary_source=parsed.summary_source,
                )
            )
        if need_unassigned:
            summary = "未在 codekeel.yaml 中分配子系统的文件"
            unassigned_nodes = (
                ("zone:unassigned", None, 0, "zone"),
                ("unassigned", "zone:unassigned", 1, "subsystem"),
            )
            for node_id, parent, level, kind in unassigned_nodes:
                self._add_node(
                    NodeRecord(
                        id=node_id, parent=parent, level=level, kind=kind, lang="config", path="",
                        line_start=0, line_end=0, name="unassigned", signature="", is_public=1,
                        is_planned=0, summary=summary, summary_source="none",
                    )
                )

    def _symbol_node(self, rel: str, sym: RustSymbolFact, parent: str, level: int) -> None:
        nid = f"{rel}::{sym.qualname}"
        parsed = parse_cppdoc(nid, sym.doc_raw, sym.doc_line or sym.line_start)
        self.parsed_docs[nid] = parsed
        self.notes.extend(parsed.notes)
        self._add_node(
            NodeRecord(
                id=nid, parent=parent, level=level, kind="function" if sym.kind == "macro" else sym.kind,
                lang="rust", path=rel, line_start=sym.line_start, line_end=sym.line_end, name=sym.name,
                signature=sym.signature, is_public=sym.is_public, is_planned=0,
                summary=parsed.summary, summary_source=parsed.summary_source,
            )
        )

    def _emit_symbol_nodes(self) -> None:
        for rel in sorted(self.known_files):
            for sym in self.facts_by_path[rel].symbols:
                if not sym.owner_kind:
                    self._symbol_node(rel, sym, rel, 3)
        for p in self.methods.member_placements:
            self._symbol_node(p.rel, p.sym, p.parent, p.level)

    def _resolve_impl_edges(self) -> None:
        for rel in self.methods.type_relations:
            self._add_edge(rel.src, rel.dst, rel.kind, CONFIDENCE_CERTAIN, rel.path, rel.line)
            if rel.suppress_type_ref:
                self._linked.add((rel.path, rel.dst, rel.line))  # `impl` 头里的 trait 路径不再另记

    # ------------------------------------------------------------------ import 连接

    def _resolve_imports(self) -> None:
        for rel in sorted(self.known_files):
            for imp in self.facts_by_path[rel].imports:
                src = f"{rel}::{imp.scope_qualname}" if imp.scope_qualname else rel
                if src not in self.node_by_id:
                    src = rel
                kind = "reexport" if imp.visibility.startswith("pub") else "import"
                for module in self.scope.mounts.get((rel, imp.in_module), ()):
                    self._resolve_one_import(rel, src, kind, module, imp)

    def _resolve_one_import(self, rel: str, src: str, kind: str, module: Module, imp: RustImportFact) -> None:
        """按名字空间解析单条 `use`/`extern crate`，并记录仓内边、仓外引用或歧义。"""
        segs = imp.module.split("::")
        namespaces: tuple[str, ...] = (
            ("type",) if (imp.is_glob or imp.is_self or imp.is_extern_crate) else ("type", "value", "macro")
        )
        targets: dict[str, None] = {}
        candidates: set[str] = set()
        outside = LookupResult()
        ambiguous = unknown = False
        for ns in namespaces:
            res = self.scope.resolve_use(module, imp, ns, {})
            outside.add(res)
            unknown |= res.unknown
            nodes = {n for d in res.defs if (n := def_node_id(d)) is not None}
            candidates |= nodes
            # 同一名字空间里有两个候选（`#[cfg]` 两份、仓内仓外各一份）就不能认定。
            if len(res.defs) > 1 and len(nodes) > 1 or (res.defs and (res.external or res.unknown)):
                ambiguous = True
            targets.update(dict.fromkeys(sorted(nodes)))
        if targets:  # 某个名字空间在仓内找到了，别的名字空间里靠仓外 glob 猜的不算
            outside.drop_glob_externals()
        self.external_refs.record(
            rel, imp.line, outside, in_macro=False, is_test=imp.is_test, test_module=module.is_test
        )
        name = imp.alias or segs[-1]
        native_edges = (
            tuple(CallEdge(dst=dst, confidence=CONFIDENCE_CERTAIN, kind=kind) for dst in targets if dst != rel)
            if not ambiguous
            else ()
        )
        native_unres: CallUnresolved | None = None
        if ambiguous:
            native_unres = CallUnresolved(REASON_CANDIDATE, tuple(candidates))
        elif not targets and unknown and segs[0] not in ("", "std", "core", "alloc"):
            native_unres = CallUnresolved(REASON_DYNAMIC)
        macro_mode = "no" if (imp.is_glob or imp.is_self or imp.is_extern_crate) else "any"
        combined = self.index.combine(
            SiteRef(rel, imp.at, imp.in_module, imp.is_test, kind, macro_mode=macro_mode),
            SiteOutcome(native_edges, native_unres),
        )
        for edge in combined.edges:
            if edge.dst != rel:
                self._add_edge(src, edge.dst, edge.kind, edge.confidence, rel, imp.line, edge.via)
        if combined.unresolved is not None:
            self._add_unresolved(
                src, name, rel, imp.line, combined.unresolved.reason, combined.unresolved.candidates
            )

    # ------------------------------------------------------------------ 调用与宏

    def _resolve_calls(self) -> None:
        for rel in sorted(self.known_files):
            for call in self.facts_by_path[rel].calls:
                src = f"{rel}::{call.scope_qualname}" if call.scope_qualname else rel
                if src not in self.node_by_id:
                    continue
                sym = self.scope.scope_sym.get((rel, call.scope_qualname)) or RustSymbolFact(
                    "", "", "", call.in_module, 0, 0, "", "", 0  # 写在函数之外的调用
                )
                mounts = self.scope.mounts.get((rel, call.in_module), ())
                outcomes = [self._resolve_call(rel, call, m, sym) for m in mounts]
                self._record_call(rel, src, call, outcomes)

    def _record_call(self, rel: str, src: str, call: RustCallFact, outcomes: list[CallOutcome | None]) -> None:
        """合并同一文件在多个 crate 挂载点下的调用结论；各挂载点结论分叉时记为多候选。"""
        distinct = list(dict.fromkeys(outcomes))
        raw_path = call.path.removeprefix("@use::")
        name = (
            f"{call.receiver}.{raw_path}"
            if (call.kind == "method" and call.receiver)
            else (f"{raw_path}!" if call.kind == "macro" else raw_path)
        )
        native_edges: tuple[CallEdge, ...] = ()
        native_unres: CallUnresolved | None = None
        if len(distinct) == 1:
            out = distinct[0]
            if isinstance(out, CallEdge):
                conf = CONFIDENCE_INFERRED if call.in_macro else out.confidence
                native_edges = (CallEdge(out.dst, conf, out.kind),)
            elif isinstance(out, CallUnresolved):
                native_unres = out
        else:
            # 同一文件挂在几个 crate 下而结论不同。
            cands: set[str] = set()
            for out in distinct:
                if isinstance(out, CallEdge):
                    cands.add(out.dst)
                elif isinstance(out, CallUnresolved):
                    cands.update(out.candidates)
            if cands or any(o is not None for o in distinct):
                native_unres = CallUnresolved(REASON_CANDIDATE, tuple(cands))
        combined = self.index.combine(
            SiteRef(
                rel,
                call.at,
                call.in_module,
                call.is_test,
                "call",
                macro_mode="only" if call.kind == "macro" else "no",
            ),
            SiteOutcome(native_edges, native_unres),
        )
        for edge in combined.edges:
            if edge.dst != src:
                self._add_edge(src, edge.dst, edge.kind, edge.confidence, rel, call.line, edge.via)
        if combined.unresolved is not None:
            self._add_unresolved(
                src, name, rel, call.line, combined.unresolved.reason, combined.unresolved.candidates
            )

    def _resolve_call(self, rel: str, call: RustCallFact, module: Module, sym: RustSymbolFact) -> CallOutcome | None:
        """按调用形式分发：动态调用、点号方法、宏调用、局部绑定、`Self::` 或普通路径调用。"""
        if call.kind == "dynamic":
            return CallUnresolved(reason=REASON_DYNAMIC)
        if call.kind == "method":
            return self.types.resolve_method_call(call, module, sym)
        if call.kind == "macro":
            return self._macro_call(rel, call, module)
        segs = call.path.split("::")
        if call.bound:
            return self._resolve_bound_call(rel, call, module, segs)
        if segs[0] == "Self":
            return self._resolve_self_path_call(rel, call, module, sym, segs)
        res = self.scope.resolve_scoped(module, segs, "value", call.local_globs)
        eff_segs = segs[1:] if segs[0] == "@use" else segs
        self._note_path(rel, call, module, eff_segs, res)
        if res.external and not res.defs and len(eff_segs) > 1:
            # `u64::helper()`：仓内给仓外类型写过实现时，记一条待判定。
            known = self.methods.foreign_by_type_candidates(eff_segs[-2], eff_segs[-1])
            return CallUnresolved(reason=REASON_CANDIDATE, candidates=tuple(known)) if known else None
        return self._classify_path_call(res, module)

    def _resolve_bound_call(self, rel: str, call: RustCallFact, module: Module, segs: list[str]) -> CallOutcome | None:
        """处理词法作用域内已绑定到局部函数、局部变量、局部项或泛型参数的调用。"""
        if call.bound == "local_fn":
            return CallEdge(dst=f"{rel}::{call.local_fns[0]}", confidence=CONFIDENCE_CERTAIN)
        if call.bound == "ambiguous":
            cands = [f"{rel}::{q}" for q in call.local_fns]
            res = self.scope.resolve_scoped(module, segs, "value", call.local_globs)
            cands.extend(n for d in res.defs if (n := def_node_id(d)) is not None)
            return CallUnresolved(reason=REASON_CANDIDATE, candidates=tuple(dict.fromkeys(cands)))
        if call.bound == "value":
            return CallUnresolved(reason=REASON_DYNAMIC)
        return self.methods.dynamic_outcome(segs[-1]) if (call.bound == "generic" and len(segs) > 1) else None

    def _resolve_self_path_call(
        self, rel: str, call: RustCallFact, module: Module, sym: RustSymbolFact, segs: list[str]
    ) -> CallOutcome | None:
        """处理 `Self::name()`：统一经 `unalias` 与 `resolve_assoc` 判定（含 `impl .. for &T`）。"""
        if len(segs) != 2 or not call.scope_qualname:
            return None
        if sym.owner_kind == "trait" or sym.owner_form not in ("path", "ref"):
            return self.methods.dynamic_outcome(segs[1])
        owners = self.scope.types_named(rel, sym.module, sym.owner)
        if len(owners) != 1:
            return self.methods.unknown_receiver_outcome(segs[1], dot=False)
        owner = self.scope.type_item[next(iter(owners))]
        return self.methods.resolve_assoc(
            owner, segs[1], module, method_syntax=False, ref_self=(sym.owner_form == "ref")
        )

    def _note_path(self, rel: str, call: RustCallFact, module: Module, segs: list[str], res: LookupResult) -> None:
        if len(segs) > 1:  # 单段名字由引入它的 `use` 记
            self.external_refs.record(
                rel, call.line, res, in_macro=call.in_macro, is_test=call.is_test, test_module=module.is_test
            )

    def _classify_path_call(self, res: LookupResult, module: Module) -> CallOutcome | None:
        """把路径查找结果转为调用边、类型使用边或无法判定。"""
        if not res.defs:
            return CallUnresolved(reason=REASON_DYNAMIC) if res.unknown else None
        if (d := res.single_def()) is None:
            cands = tuple(n for x in res.defs if not isinstance(x, AssocDef) and (n := def_node_id(x)) is not None)
            return CallUnresolved(reason=REASON_CANDIDATE, candidates=cands)
        if isinstance(d, AssocDef):
            return self.methods.resolve_assoc(d.owner, d.name, module, method_syntax=False)
        if isinstance(d, VariantDef):
            return edge_to_type(d.enum_item)
        if isinstance(d, ModDef):
            return None
        if d.item.sym.kind == "function":
            return CallEdge(dst=d.item.node_id, confidence=CONFIDENCE_CERTAIN)
        if d.item.sym.kind == "class":
            return edge_to_type(d.item)
        return CallUnresolved(reason=REASON_DYNAMIC, candidates=(d.item.node_id,))

    def _macro_call(self, rel: str, call: RustCallFact, module: Module) -> CallOutcome | None:
        """按 Rust 宏的文本作用域优先、路径作用域次之的规则解析 `name!()`。"""
        segs = call.path.split("::")
        name = segs[-1]
        if call.bound:
            return None
        if len(segs) == 1:
            # 文本作用域：本文件里写在调用之前、位于本模块或外层模块的定义。
            textual = [
                s for s in self.facts_by_path[rel].symbols
                if s.kind == "macro" and s.name == name and s.line_start < call.line
                and (not s.module or call.in_module == s.module or call.in_module.startswith(s.module + "."))
            ]
            if (
                len(textual) == 1
                and not textual[0].cfg
                and not self.scope.macro_overridden(module, textual[0], call.line)
            ):
                return CallEdge(dst=f"{rel}::{textual[0].qualname}", confidence=CONFIDENCE_CERTAIN)
            res = LookupResult() if textual else self.scope.resolve(module, segs, "macro", {})
        else:
            res = self.scope.resolve(module, segs, "macro", {})
            eff_segs = segs[1:] if segs[0] == "@use" else segs
            self._note_path(rel, call, module, eff_segs, res)
        if (item := res.single_item()) is not None:
            return CallEdge(dst=item.node_id, confidence=CONFIDENCE_CERTAIN)
        crate = module.crate
        cands = [
            m.node_id
            for m in self.scope.macros_by_name.get(name, ())
            if m.module.crate is crate
            or (m.sym.is_public and crate is not None and m.module.crate in crate.externs.values())
        ]
        if not cands or (len(segs) > 1 and res.external):
            return None
        return CallUnresolved(reason=REASON_CANDIDATE, candidates=tuple(cands))

    # ------------------------------------------------------------------ use_type 与备注

    def _ref_target(self, res: LookupResult, module: Module) -> tuple[str, str, bool] | None:
        """调用位置之外的路径指到的节点、可信度与是否退回记到所属类型（未落到末段成员）。"""
        if (d := res.single_def()) is None or isinstance(d, ModDef):
            return None
        if isinstance(d, ItemDef):
            return d.item.node_id, CONFIDENCE_CERTAIN, False
        if isinstance(d, VariantDef):
            return d.enum_item.node_id, CONFIDENCE_CERTAIN, False
        outcome = self.methods.resolve_assoc(d.owner, d.name, module, method_syntax=False)
        if isinstance(outcome, CallEdge):
            return outcome.dst, outcome.confidence, outcome.kind == "use_type"
        return d.owner.node_id, CONFIDENCE_CERTAIN, True  # 关联常量/方法等未落到成员节点：退回记到所属类型

    def _resolve_type_refs(self) -> None:
        """为类型标注与值路径引用补齐 `use_type` 边，跳过同行已由调用或 impl 覆盖的连接。"""
        for rel in sorted(self.known_files):
            for ref in self.facts_by_path[rel].type_refs:
                src = f"{rel}::{ref.scope_qualname}" if ref.scope_qualname else rel
                if src not in self.node_by_id:
                    continue
                segs = ref.path.split("::")
                eff_segs = segs[1:] if segs[0] == "@use" else segs
                targets: set[tuple[str, str]] = set()
                fallbacks: list[bool] = []
                for module in self.scope.mounts.get((rel, ref.in_module), ()):
                    ns = "value" if ref.ns == "any" else "type"
                    res = self.scope.resolve_scoped(module, segs, ns, ref.local_globs)
                    if ref.ns == "any" and not res.defs:
                        res = self.scope.resolve_scoped(module, segs, "type", ref.local_globs)
                    if len(eff_segs) > 1:
                        self.external_refs.record(
                            rel, ref.line, res, in_macro=ref.in_macro, is_test=ref.is_test, test_module=module.is_test
                        )
                    if (hit := self._ref_target(res, module)) is not None:
                        targets.add((hit[0], hit[1]))
                        fallbacks.append(hit[2])
                native_edges: tuple[CallEdge, ...] = ()
                owner_fallback = False
                if len(targets) == 1:
                    dst, confidence = targets.pop()
                    conf = CONFIDENCE_INFERRED if ref.in_macro else confidence
                    native_edges = (CallEdge(dst, conf, "use_type"),)
                    owner_fallback = all(fallbacks)
                combined = self.index.combine(
                    SiteRef(rel, ref.at, ref.in_module, ref.is_test, "use_type"),
                    SiteOutcome(native_edges, owner_fallback=owner_fallback),
                )
                for edge in combined.edges:
                    # 同一行已经有调用、`impl` 或父 trait 连接的不重复记。
                    if (src, edge.dst, ref.line) not in self._linked:
                        self._add_edge(src, edge.dst, edge.kind, edge.confidence, rel, ref.line, edge.via)
                if combined.unresolved is not None:
                    self._add_unresolved(
                        src, ref.path.removeprefix("@use::"), rel, ref.line,
                        combined.unresolved.reason, combined.unresolved.candidates,
                    )

    def _emit_declared_note_edges(self) -> None:
        """从 Rust 文档注释的 `Effects` 与 `Dispatches` 段落生成声明类边。"""
        obj_by_name = {alias: name for name, obj in self.config.objects.items() for alias in (name, *obj.aliases)}
        for node_id, parsed in self.parsed_docs.items():
            file_path = node_id.split("::", 1)[0]
            for eff in parsed.effects:
                if eff.action in ("read", "write") and (obj_name := obj_by_name.get(eff.target)) is not None:
                    self._add_edge(
                        node_id, f"object:{obj_name}", eff.action, CONFIDENCE_DECLARED, file_path, eff.line, "Effects"
                    )
            for disp in parsed.dispatches:
                for raw_target in disp.targets:
                    for dst in (raw_target, f"{file_path}::{raw_target}"):
                        if dst in self.node_by_id:
                            self._add_edge(node_id, dst, "call", CONFIDENCE_DECLARED, file_path, disp.line, disp.source)
                            break

    def _emit_callable_diagnostics(self) -> None:
        """检查可调用项注释与实际签名/副作用的一致性；仅测试构建里的项跳过参数与副作用告警。"""
        for (rel, qualname), sym in sorted(self.scope.scope_sym.items()):
            if sym.kind not in ("function", "method"):
                continue
            nid = f"{rel}::{qualname}"
            test_only = sym.is_test or all(m.is_test for m in self.scope.mounts[(rel, "")])
            for d in diagnose_callable_notes(
                node_id=nid, parsed=self.parsed_docs[nid], actual_params=list(sym.params),
                detected_effect_actions=sym.detected_effects, line_start=sym.line_start,
            ):
                if test_only and d.kind in ("missing_effects", "args_mismatch"):
                    continue
                self.notes.append(NoteRecord(node_id=d.node_id, tag=f"diag:{d.kind}", text=d.message, line=d.line))


def resolve_rust_repo(
    repo_root: Path,
    facts_by_path: dict[str, RustFileFacts],
    config: CodeKeelConfig,
    scip_answers: Mapping[tuple[str, int, int], PositionAnswer] | None = None,
) -> ResolvedRustRepo:
    """Resolve all extracted Rust files into nodes, edges, unresolved calls, and notes."""
    normalized = {normalize_rel_path(k): v for k, v in facts_by_path.items()}
    return _RustRepoResolver(repo_root, normalized, config, scip_answers=scip_answers).resolve()


__all__ = [
    "CONFIDENCE_CERTAIN",
    "CONFIDENCE_DECLARED",
    "CONFIDENCE_INFERRED",
    "REASON_CANDIDATE",
    "REASON_COMMON_NAME",
    "REASON_DYNAMIC",
    "RUST_COMMON_METHOD_NAMES",
    "ResolvedRustRepo",
    "find_manifests",
    "resolve_rust_repo",
]
