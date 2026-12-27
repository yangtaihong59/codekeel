"""把原生 Rust 解析结果与外部按位置查询的索引答案按决策表合并；不依赖 adapters 层，也不直接写库。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from codekeel.index.schema import NodeRecord
from codekeel.resolve.rust_methods import (
    CONFIDENCE_CERTAIN,
    CONFIDENCE_INFERRED,
    REASON_CANDIDATE,
    REASON_DYNAMIC,
    CallEdge,
    CallUnresolved,
    MethodResolver,
)
from codekeel.resolve.rust_scope import ScopeResolver

# 元组结构体与枚举变体构造在 SCIP 里指向类型节点，即使出现在调用位置也应记为 `use_type`。
_TYPE_KINDS = frozenset({"class", "type", "port"})


class PositionAnswer(Protocol):
    """外部编译器索引在单个源码位置给出的最小答案契约。"""

    @property
    def kind(self) -> str: ...

    @property
    def target(self) -> str: ...

    @property
    def is_macro(self) -> bool: ...


@dataclass(frozen=True)
class SiteRef:
    """单处引用在源码中的位置、所属模块上下文与期望边类型。"""

    rel: str
    at: tuple[int, int]
    in_module: str
    is_test: bool
    default_kind: str
    macro_mode: str = "no"  # no | only | any


@dataclass(frozen=True)
class SiteOutcome:
    """单处引用的原生结果或合并后结果：零条或多条边，以及可选的一条无法判定记录。"""

    edges: tuple[CallEdge, ...] = ()
    unresolved: CallUnresolved | None = None
    owner_fallback: bool = False  # 非调用路径原生退回记到所属类型，SCIP 回答末段时二者并存而非冲突


class IndexCombiner:
    """持有按位置查询的索引答案，把单处原生解析结果与对应位置答案按固定决策表合并。"""

    def __init__(
        self,
        answers: Mapping[tuple[str, int, int], PositionAnswer] | None,
        scope: ScopeResolver,
        methods: MethodResolver,
        node_by_id: Mapping[str, NodeRecord],
    ) -> None:
        self._answers = answers or {}
        self._scope = scope
        self._methods = methods
        self._node_by_id = node_by_id

    def combine(self, site: SiteRef, native: SiteOutcome) -> SiteOutcome:
        """按决策表顺序合并单处原生结果与 SCIP 答案：无答案、所属类型退回、仓外、测试隔离、trait、具体节点。"""
        ans = self._lookup(site)
        if ans is None or ans.kind == "unmapped":
            return native
        if native.owner_fallback and native.edges:
            return self._combine_owner_fallback(site, native, ans)
        if ans.kind == "external":
            return self._combine_external(native)
        if self._blocked_by_cfg_test(site, ans.target):
            return native
        if ans.kind == "trait":
            return self._combine_trait(site, native, ans.target)
        return self._combine_node(site, native, ans.target)

    def _lookup(self, site: SiteRef) -> PositionAnswer | None:
        """按 `(文件, 行, UTF-8 列)` 查答案，并强制宏名字空间与普通名字空间互相隔离。"""
        if not self._answers or not site.at[0]:
            return None
        ans = self._answers.get((site.rel, site.at[0], site.at[1]))
        if ans is None:
            return None
        if (site.macro_mode == "only" and not ans.is_macro) or (site.macro_mode == "no" and ans.is_macro):
            return None
        return ans

    def _combine_external(self, native: SiteOutcome) -> SiteOutcome:
        """仓外目标：与原生边冲突则降为候选；仅保留可能仍落回仓内类型的 `动态` 未判定，其余清除。"""
        if native.edges:
            return SiteOutcome(unresolved=CallUnresolved(REASON_CANDIDATE, tuple(e.dst for e in native.edges)))
        if native.unresolved is not None and native.unresolved.reason == REASON_DYNAMIC:
            return SiteOutcome(unresolved=native.unresolved)
        return SiteOutcome()

    def _blocked_by_cfg_test(self, site: SiteRef, target: str) -> bool:
        """`rust-analyzer` 默认开启 `cfg(test)`：生产代码不采纳仅在测试构建里存在的目标。"""
        mounts = self._scope.mounts.get((site.rel, site.in_module), ())
        src_is_test = site.is_test or (bool(mounts) and all(m.is_test for m in mounts))
        if src_is_test or "::" not in target:
            return False
        tpath, tqual = target.split("::", 1)
        tsym = self._scope.scope_sym.get((tpath, tqual))
        if tsym is None:
            return False
        tmounts = self._scope.mounts.get((tpath, tsym.module), ())
        return tsym.is_test or (bool(tmounts) and all(m.is_test for m in tmounts))

    def _targets_trait_impl(self, native: SiteOutcome, method_name: str, trait_id: str) -> bool:
        """原生已经落到该 trait 某个具体实现方法时，不应被 SCIP 的抽象 trait 声明覆盖。"""
        for edge in native.edges:
            if "::" not in edge.dst:
                continue
            dpath, dqual = edge.dst.split("::", 1)
            ds = self._scope.scope_sym.get((dpath, dqual))
            if (
                ds is not None
                and ds.kind == "method"
                and ds.name == method_name
                and ds.owner_kind == "impl"
                and ds.owner_trait
                and trait_id in self._scope.types_named(dpath, ds.module, ds.owner_trait)
            ):
                return True
        return False

    def _combine_trait(self, site: SiteRef, native: SiteOutcome, target: str) -> SiteOutcome:
        """trait 声明方法：保留更具体的原生实现边；与别处边冲突记候选；否则记 `推断` 并附 `动态` 候选。"""
        tpath, tqual = target.split("::", 1)
        tsym = self._scope.scope_sym.get((tpath, tqual))
        trait_item = (
            self._scope.items.get((tpath, f"{tsym.module}.{tsym.owner}" if tsym.module else tsym.owner))
            if tsym is not None
            else None
        )
        trait_id = trait_item.node_id if trait_item is not None else ""
        if native.edges:
            if tsym is not None and self._targets_trait_impl(native, tsym.name, trait_id):
                return native
            if all(e.dst != target for e in native.edges):
                cands = tuple(e.dst for e in native.edges) + (target,)
                return SiteOutcome(unresolved=CallUnresolved(REASON_CANDIDATE, cands))
        impl_cands = (
            [
                m.node_id
                for t in sorted(self._methods.implementors.get(trait_id, ()))
                for m in self._methods.trait_impl.get(t, {}).get(tsym.name, ())
            ]
            if trait_id and tsym is not None
            else []
        )
        base_cands = (
            native.unresolved.candidates
            if (native.unresolved is not None and native.unresolved.reason == REASON_DYNAMIC)
            else ()
        )
        cands = tuple(dict.fromkeys((target, *impl_cands, *base_cands)))
        edge = CallEdge(dst=target, confidence=CONFIDENCE_INFERRED, kind=site.default_kind, via="scip")
        return SiteOutcome(edges=(edge,), unresolved=CallUnresolved(REASON_DYNAMIC, cands))

    @staticmethod
    def _upgrade_matching(native: SiteOutcome, target: str) -> SiteOutcome:
        """把原生结果里与 SCIP 目标一致的边升格为 `确定` 且标明 `via="scip"`。"""
        upgraded = tuple(
            CallEdge(
                dst=e.dst,
                confidence=CONFIDENCE_CERTAIN if e.dst == target else e.confidence,
                kind=e.kind,
                via="scip" if e.dst == target else e.via,
            )
            for e in native.edges
        )
        return SiteOutcome(edges=upgraded)

    def _combine_owner_fallback(self, site: SiteRef, native: SiteOutcome, ans: PositionAnswer) -> SiteOutcome:
        """值路径原生退回记到所属类型、SCIP 回答末段时二者皆真：保留原生边，仓内其他目标另补一条 `scip` 边。"""
        if ans.kind == "external" or self._blocked_by_cfg_test(site, ans.target):
            return native
        if any(e.dst == ans.target for e in native.edges):
            return self._upgrade_matching(native, ans.target)
        extra = CallEdge(dst=ans.target, confidence=CONFIDENCE_CERTAIN, kind=site.default_kind, via="scip")
        return SiteOutcome(edges=(*native.edges, extra))

    def _combine_node(self, site: SiteRef, native: SiteOutcome, target: str) -> SiteOutcome:
        """仓内具体节点：一致则升格 `确定`；不同目标属于真实冲突，退回 `候选`。"""
        if native.edges:
            if any(e.dst == target for e in native.edges):
                return self._upgrade_matching(native, target)
            cands = tuple(e.dst for e in native.edges) + (target,)
            return SiteOutcome(unresolved=CallUnresolved(REASON_CANDIDATE, cands))
        edge_kind = site.default_kind
        if site.default_kind == "call":
            tnode = self._node_by_id.get(target)
            if tnode is not None and tnode.kind in _TYPE_KINDS:
                edge_kind = "use_type"
        return SiteOutcome(edges=(CallEdge(dst=target, confidence=CONFIDENCE_CERTAIN, kind=edge_kind, via="scip"),))
