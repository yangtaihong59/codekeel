"""索引 Rust 类型的方法、关联常量与 trait 实现，并按 Rust 查找顺序判定关联调用目标；不求值接收者表达式。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from codekeel.extract.rust_facts import RustFileFacts, RustSymbolFact
from codekeel.resolve.rust_scope import Item, Module, ScopeResolver

CONFIDENCE_CERTAIN = "确定"
CONFIDENCE_INFERRED = "推断"

REASON_DYNAMIC = "动态"
REASON_COMMON_NAME = "常见名"
REASON_CANDIDATE = "候选"

RUST_COMMON_METHOD_NAMES: frozenset[str] = frozenset({
    "new", "default", "clone", "len", "is_empty", "iter", "iter_mut", "into_iter", "next",
    "get", "get_mut", "insert", "remove", "push", "pop", "contains", "clear", "extend",
    "unwrap", "expect", "ok", "err", "map", "map_err", "and_then", "filter", "find",
    "collect", "join", "split", "to_string", "to_owned", "as_str", "as_ref", "into",
    "from", "parse", "read", "write", "flush", "open", "close", "lock", "send", "recv",
    "build", "run", "start", "stop", "name", "id", "value", "fmt", "eq", "cmp", "hash",
    "drop", "deref", "borrow", "path", "display", "load", "save",
})

_SELF_FORMS = frozenset({"self", "&self", "&mut self"})
# 能 `#[derive]` 出来的 trait 的方法：派生看不见，受限或带 `#[cfg]` 的同名固有方法不能认定。
_DERIVABLE_METHODS = frozenset({"default", "clone", "eq", "ne", "cmp", "partial_cmp", "hash", "fmt"})
# 仓外标准库 trait 的常见默认/转出方法：类型已实现该 trait 时，落到这些方法不记静默漏报。
_STD_TRAIT_METHODS: dict[str, frozenset[str]] = {
    trait: frozenset(methods.split())
    for trait, methods in {
        "Iterator": (
            "next size_hint count last nth step_by chain zip intersperse map for_each filter "
            "filter_map enumerate peekable skip_while take_while map_while skip take scan "
            "flat_map flatten fuse inspect by_ref collect partition try_fold try_for_each fold "
            "reduce all any find find_map position rposition max min max_by_key max_by "
            "min_by_key min_by rev unzip copied cloned cycle sum product cmp partial_cmp eq ne "
            "lt le gt ge is_sorted is_sorted_by is_sorted_by_key"
        ),
        "DoubleEndedIterator": "next_back nth_back rfold try_rfold rfind rev",
        "ExactSizeIterator": "len is_empty",
        "IntoIterator": "into_iter",
        "Display": "fmt to_string",
        "ToString": "to_string",
        "Read": "read read_vectored read_to_end read_to_string read_exact by_ref bytes chain take",
        "BufRead": "fill_buf consume read_until skip_until read_line split lines",
        "Write": "write write_vectored flush write_all write_fmt write_str write_char by_ref",
        "Seek": "seek rewind stream_len stream_position seek_relative",
        "Error": "source description cause",
        "Ord": "cmp max min clamp",
        "PartialOrd": "partial_cmp lt le gt ge",
        "PartialEq": "eq ne",
        "AsRef": "as_ref",
        "AsMut": "as_mut",
        "Borrow": "borrow",
        "BorrowMut": "borrow_mut",
        "ToOwned": "to_owned clone_into",
        "Into": "into",
        "TryInto": "try_into",
        "Future": "poll",
    }.items()
}


@dataclass(frozen=True)
class Method:
    """挂在某个类型或 trait 上的成员方法/关联常量。"""

    node_id: str
    sym: RustSymbolFact
    restricted: bool = False  # 受限实现：特化/约束/省略实参/重复生命周期或经带参别名


@dataclass(frozen=True)
class CallEdge:
    """调用或关联项解析出的唯一目标。"""

    dst: str
    confidence: str
    kind: str = "call"
    via: str = ""


@dataclass(frozen=True)
class CallUnresolved:
    """调用在某个挂载点下无法唯一确定，记录原因与候选集合。"""

    reason: str
    candidates: tuple[str, ...] = ()


CallOutcome = CallEdge | CallUnresolved


@dataclass(frozen=True)
class MemberPlacement:
    """成员符号在索引节点树中的挂接位置（跨文件实现挂在所在文件下，避免混入类型所在子系统）。"""

    rel: str
    sym: RustSymbolFact
    parent: str
    level: int


@dataclass(frozen=True)
class TypeRelation:
    """由 `impl Trait for Type` 或 trait 父子继承推导出的确定连接。"""

    src: str
    dst: str
    kind: Literal["implement", "inherit"]
    path: str
    line: int
    suppress_type_ref: bool = False  # `impl` 头里的 trait 路径不再另记 `use_type`


@dataclass(frozen=True)
class _AssocCandidates:
    """某类型上同名且当前调用形式可达的全部方法候选，按 Rust 查找来源分桶。"""

    inherent: tuple[Method, ...]
    trait_impls: tuple[Method, ...]
    ref_impls: tuple[Method, ...]
    trait_defaults: tuple[str, ...]
    blankets: tuple[str, ...]

    @property
    def non_inherent_ids(self) -> list[str]:
        return (
            [m.node_id for m in (*self.trait_impls, *self.ref_impls)]
            + list(self.trait_defaults)
            + list(self.blankets)
        )


def edge_to_type(item: Item) -> CallEdge:
    """元组结构体和枚举变体的构造是对类型的使用，不是函数调用。"""
    return CallEdge(dst=item.node_id, confidence=CONFIDENCE_CERTAIN, kind="use_type")


class MethodResolver:
    """构建仓内全部方法表与 trait 实现表，按 Rust 规则判定关联调用是否唯一落点。"""

    def __init__(self, scope: ScopeResolver, facts_by_path: dict[str, RustFileFacts]) -> None:
        self.scope = scope
        self.facts_by_path = facts_by_path
        self.inherent: dict[str, dict[str, list[Method]]] = {}
        self.trait_impl: dict[str, dict[str, list[Method]]] = {}
        self.trait_methods: dict[str, dict[str, list[Method]]] = {}
        self.inherent_consts: dict[str, dict[str, list[Method]]] = {}
        self.trait_impl_consts: dict[str, dict[str, list[Method]]] = {}
        self.trait_consts: dict[str, dict[str, list[Method]]] = {}
        self.blanket_consts: dict[str, list[str]] = {}
        self.implemented: dict[str, set[str]] = {}
        self.implementors: dict[str, set[str]] = {}
        self.external_traits: dict[str, set[str]] = {}  # 类型已实现的仓外 trait 名
        self.deref_types: set[str] = set()
        self.ref_impl: dict[str, dict[str, list[Method]]] = {}  # `impl .. for &T` 里的方法
        self.blanket: dict[str, list[str]] = {}
        self.foreign: dict[str, list[str]] = {}  # 给仓外类型写的实现里的方法
        self.by_method_name: dict[str, list[str]] = {}
        self.by_dot_name: dict[str, list[str]] = {}  # 其中有接收者、能用点号调用的
        self.non_plain_dot_methods: set[str] = set()  # 给非普通仓内类型写的 trait 点号方法名（挡住 std 规则表与指针穿透）
        self.blanket_traits: set[str] = set()  # 给裸类型参数 `impl<T> R for T`（或无约束 `&T`）过的 trait
        self.foreign_by_type: dict[tuple[str, str], list[str]] = {}
        self.member_placements: list[MemberPlacement] = []
        self.type_relations: list[TypeRelation] = []
        self._index_members()
        self._index_impls_and_traits()

    # ------------------------------------------------------------------ 索引成员与 impl

    def _index_members(self) -> None:
        """把 trait 方法、固有实现、trait 实现、引用实现、blanket、关联常量与仓外扩展方法分别建表。"""
        for rel in sorted(self.scope.known_files):
            for sym in self.facts_by_path[rel].symbols:
                if not sym.owner_kind:
                    continue
                owners = self._member_owners(rel, sym)
                # 类型写在别的文件时仍挂在本文件下，避免实现被汇总到类型所在的子系统。
                parent = next(iter(owners)) if len(owners) == 1 else rel
                if parent != rel and parent.split("::", 1)[0] != rel:
                    parent = rel
                nid = f"{rel}::{sym.qualname}"
                self.member_placements.append(MemberPlacement(rel, sym, parent, 4 if parent != rel else 3))
                if sym.kind == "const":
                    self._register_const(Method(nid, sym), owners)
                elif sym.kind == "method":
                    self._register_method(Method(nid, sym), owners)

    def _member_owners(self, rel: str, sym: RustSymbolFact) -> set[str]:
        if sym.owner_kind == "trait":
            trait = self.scope.items.get((rel, f"{sym.module}.{sym.owner}" if sym.module else sym.owner))
            return {trait.node_id} if trait is not None else set()
        return self.scope.types_named(rel, sym.module, sym.owner) if sym.owner_form in ("path", "ref") else set()

    def _register_const(self, const: Method, owners: set[str]) -> None:
        """把 trait 默认常量、blanket 常量以及固有/trait 实现里的关联常量分别建表。"""
        sym = const.sym
        if sym.owner_kind == "trait":
            for owner in owners:
                self.trait_consts.setdefault(owner, {}).setdefault(sym.name, []).append(const)
        elif sym.owner_form == "blanket":
            self.blanket_consts.setdefault(sym.name, []).append(const.node_id)
        elif sym.owner_form in ("path", "ref") and len(owners) == 1:
            written = self.scope.type_item[next(iter(owners))]
            alias = self.scope.unalias(written)
            if alias.status == "repo" and alias.item is not None and not (sym.owner_form == "ref" or alias.by_ref):
                omitted = sym.owner_arg_count >= 0 and len(written.sym.type_params) > sym.owner_arg_count
                entry = Method(const.node_id, sym, restricted=sym.restricted_impl or omitted or alias.restricted)
                index = self.trait_impl_consts if sym.owner_trait else self.inherent_consts
                index.setdefault(alias.item.node_id, {}).setdefault(sym.name, []).append(entry)

    def _register_method(self, method: Method, owners: set[str]) -> None:
        """按统一别名展开把方法归类到 trait、blanket、仓外、引用实现、trait 实现或固有实现。"""
        sym = method.sym
        self.by_method_name.setdefault(sym.name, []).append(method.node_id)
        if sym.self_form:
            self.by_dot_name.setdefault(sym.name, []).append(method.node_id)
        is_trait_dot = bool(sym.owner_trait and sym.self_form)
        if sym.owner_kind == "trait":
            for owner in owners:
                self.trait_methods.setdefault(owner, {}).setdefault(sym.name, []).append(method)
        elif sym.owner_form == "blanket":
            self.blanket.setdefault(sym.name, []).append(method.node_id)
            if is_trait_dot:
                self.non_plain_dot_methods.add(sym.name)
        elif not owners:
            self.foreign.setdefault(sym.name, []).append(method.node_id)
            self.foreign_by_type.setdefault((sym.owner.rsplit("::", 1)[-1], sym.name), []).append(method.node_id)
            if is_trait_dot:
                self.non_plain_dot_methods.add(sym.name)
        else:
            for oid in owners:
                written = self.scope.type_item[oid]
                alias = self.scope.unalias(written)
                if alias.status != "repo" or alias.item is None:
                    # 指向 std 包装类型或其他仓外类型的别名，按仓外扩展实现归类。
                    self.foreign.setdefault(sym.name, []).append(method.node_id)
                    if alias.ext_name:
                        self.foreign_by_type.setdefault((alias.ext_name, sym.name), []).append(method.node_id)
                    if is_trait_dot:
                        self.non_plain_dot_methods.add(sym.name)
                    continue
                is_ref = sym.owner_form == "ref" or alias.by_ref
                omitted = sym.owner_arg_count >= 0 and len(written.sym.type_params) > sym.owner_arg_count
                entry = Method(method.node_id, sym, restricted=sym.restricted_impl or omitted or alias.restricted)
                if is_ref:
                    self.ref_impl.setdefault(alias.item.node_id, {}).setdefault(sym.name, []).append(entry)
                    if is_trait_dot:
                        self.non_plain_dot_methods.add(sym.name)
                else:
                    index = self.trait_impl if sym.owner_trait else self.inherent
                    index.setdefault(alias.item.node_id, {}).setdefault(sym.name, []).append(entry)

    def _index_impls_and_traits(self) -> None:
        """收集 `impl Trait for Type`、`Deref`、仓外 trait、blanket trait 与 trait 继承关系。"""
        for rel in sorted(self.scope.known_files):
            facts = self.facts_by_path[rel]
            for impl in facts.impls:
                if impl.trait and impl.owner_form == "blanket" and (not impl.by_ref or not impl.has_bounds):
                    self.blanket_traits |= self.scope.types_named(rel, impl.in_module, impl.trait)
                if not impl.trait or impl.owner_form not in ("path", "ref"):
                    continue
                owners = self.scope.types_named(rel, impl.in_module, impl.owner)
                traits = self.scope.types_named(rel, impl.in_module, impl.trait)
                if not traits and owners:
                    # 解析仓外 trait 的规范名，同时识别改名导入的 `Deref`/`DerefMut` 与标准库 trait。
                    ext_names = {
                        (
                            self.scope.resolve(m, impl.trait.split("::"), "type", {}).single_external_path()
                            or impl.trait
                        ).rsplit("::", 1)[-1]
                        for m in self.scope.mounts.get((rel, impl.in_module), ())
                    }
                    for oid in owners:
                        alias = self.scope.unalias(self.scope.type_item[oid])
                        if alias.status == "repo" and alias.item is not None:
                            base_id = alias.item.node_id
                            if ext_names & {"Deref", "DerefMut"}:
                                self.deref_types.add(base_id)
                            self.external_traits.setdefault(base_id, set()).update(ext_names)
                if len(owners) == 1 and len(traits) == 1:
                    owner, trait = next(iter(owners)), next(iter(traits))
                    # 实现写在别的文件时从本文件起，避免算成类型所在子系统的依赖。
                    src = owner if owner.split("::", 1)[0] == rel else rel
                    self.type_relations.append(
                        TypeRelation(src, trait, "implement", rel, impl.line, suppress_type_ref=True)
                    )
                    alias = self.scope.unalias(self.scope.type_item[owner])
                    if alias.status == "repo" and alias.item is not None:
                        unaliased = alias.item.node_id
                        self.implemented.setdefault(unaliased, set()).add(trait)
                        self.implementors.setdefault(trait, set()).add(unaliased)
            for sym in facts.symbols:
                if sym.kind != "port":
                    continue
                for base in sym.bases:
                    bases = self.scope.types_named(rel, sym.module, base)
                    if len(bases) == 1:
                        self.type_relations.append(
                            TypeRelation(f"{rel}::{sym.qualname}", next(iter(bases)), "inherit", rel, sym.line_start)
                        )

    # ------------------------------------------------------------------ 辅助查询

    def dynamic_outcome(self, name: str, candidates: Iterable[str] = (), *, dot: bool = False) -> CallUnresolved | None:
        """只有仓里确实有同名方法或函数时才记无法判定。`dot`：点号调用，只算有接收者的方法。"""
        cands = tuple(candidates) or tuple((self.by_dot_name if dot else self.by_method_name).get(name, ()))
        return CallUnresolved(reason=REASON_DYNAMIC, candidates=cands) if cands else None

    def unknown_receiver_outcome(self, name: str, *, dot: bool = True) -> CallUnresolved | None:
        cands = tuple((self.by_dot_name if dot else self.by_method_name).get(name, ()))
        if not cands:
            return None
        reason = REASON_COMMON_NAME if name in RUST_COMMON_METHOD_NAMES else REASON_CANDIDATE
        return CallUnresolved(reason=reason, candidates=cands)

    def foreign_by_type_candidates(self, type_name: str, method_name: str) -> list[str]:
        return self.foreign_by_type.get((type_name, method_name), [])

    def has_non_plain_dot_method(self, name: str) -> bool:
        """仓内是否有实现在非普通仓内类型（标准库类型、引用、智能指针或 blanket）上的同名点号 trait 方法。"""
        return name in self.non_plain_dot_methods

    def has_any_clone(self, owner_id: str) -> bool:
        """类型上是否存在任何显式或泛型 `clone` 方法，决定是否可按 `#[derive(Clone)]` 推回自身类型。"""
        return bool(
            self.inherent.get(owner_id, {}).get("clone") or self.trait_impl.get(owner_id, {}).get("clone")
            or self.ref_impl.get(owner_id, {}).get("clone") or self._trait_default(owner_id, "clone")
            or self._blanket_for("clone", owner_id)
        )

    def foreign_and_blanket_dot_methods(self, name: str) -> list[str]:
        return [
            nid
            for nid in self.foreign.get(name, []) + self.blanket.get(name, [])
            if self.scope.sym_of(nid).self_form
        ]

    # ------------------------------------------------------------------ 关联项与方法分派

    def _blanket_for(self, name: str, owner_id: str) -> list[str]:
        """可能适用于该类型的泛型实现方法；类型未满足仓内 trait bound（且该 trait 无 blanket）时排除。"""

        def _excluded(node_id: str) -> bool:
            rel, sym = node_id.split("::", 1)[0], self.scope.sym_of(node_id)
            for bound in sym.owner_bounds:
                found = self.scope.types_named(rel, sym.module, bound)
                if len(found) != 1:
                    continue
                trait = next(iter(found))
                if (
                    self.scope.type_item[trait].sym.kind == "port"
                    and trait not in self.implemented.get(owner_id, ())
                    and trait not in self.blanket_traits
                ):
                    return True
            return False

        return [node_id for node_id in self.blanket.get(name, ()) if not _excluded(node_id)]

    def _trait_default(self, owner_id: str, name: str) -> list[str]:
        return [
            m.node_id for trait in sorted(self.implemented.get(owner_id, ()))
            for m in self.trait_methods.get(trait, {}).get(name, ())
        ]

    def _method_visible(self, method: Method, importer: Module) -> bool:
        path = method.node_id.split("::", 1)[0]
        return any(
            self.scope.is_visible(method.sym.visibility, owner, importer)
            for owner in self.scope.mounts.get((path, method.sym.module), ())
        )

    def _method_gated(self, method: Method, owner: Item) -> bool:
        """方法或它所在的 `impl` 模块比所属类型多受一层 `#[cfg]`。"""
        path = method.node_id.split("::", 1)[0]
        shared = set().union(*(m.gates() for m in self.scope.mounts[(owner.path, owner.sym.module)]))
        return bool(method.sym.cfg) or any(
            impl.gates() - shared for impl in self.scope.mounts.get((path, method.sym.module), ())
        )

    def _probed_first(self, inherent: Method, named: list[str]) -> bool:
        """点号调用探测按值、`&`、`&mut` 逐步进行，每步固有优先，接收者写法相同时 trait 方法轮不到。"""
        form = inherent.sym.self_form
        return not named or form in _SELF_FORMS and all(self.scope.sym_of(nid).self_form == form for nid in named)

    def _collect_candidates(self, owner_id: str, name: str, module: Module, *, method_syntax: bool) -> _AssocCandidates:
        """收集五类候选，并滤去调用处不可见的固有方法与点号调用不到的无接收者函数。"""
        def _callable_m(ms: list[Method]) -> tuple[Method, ...]:
            return tuple(m for m in ms if m.sym.self_form or not method_syntax)

        def _callable_id(ids: list[str]) -> tuple[str, ...]:
            return tuple(i for i in ids if self.scope.sym_of(i).self_form or not method_syntax)

        inherent = tuple(
            m
            for m in _callable_m(self.inherent.get(owner_id, {}).get(name, []))
            if self._method_visible(m, module)
        )
        return _AssocCandidates(
            inherent=inherent,
            trait_impls=_callable_m(self.trait_impl.get(owner_id, {}).get(name, [])),
            ref_impls=_callable_m(self.ref_impl.get(owner_id, {}).get(name, [])),
            trait_defaults=_callable_id(self._trait_default(owner_id, name)),
            blankets=_callable_id(self._blanket_for(name, owner_id)),
        )

    def _may_not_apply(self, method: Method, owner: Item) -> bool:
        """实现受限（具体/重复/嵌套实参、约束、省略实参、重复生命周期或带参别名）或比类型多受一层 `#[cfg]`。"""
        return method.restricted or self._method_gated(method, owner)

    def _restricted_blocked(self, method: Method, owner: Item, name: str, *, others: bool, derivable: bool) -> bool:
        """统一判断：受限或带 `#[cfg]` 的候选，在还可能有其他同名候选（含可派生方法）时不得独自胜出。"""
        return self._may_not_apply(method, owner) and (others or (derivable and name in _DERIVABLE_METHODS))

    def _external_trait_with_args(self, method: Method, *, method_syntax: bool) -> bool:
        """带类型实参的仓外 trait（`Into<X>`、`AsRef<X>`、`PartialEq<X>` 等）在 std 还有别的实现，路径和点号调用都不能单凭一条实现认定。"""
        if not method.sym.trait_has_args:
            return False
        if not method_syntax:
            return True
        path = method.node_id.split("::", 1)[0]
        return not self.scope.types_named(path, method.sym.module, method.sym.owner_trait)

    def _from_external_trait(self, owner_id: str, name: str) -> bool:
        return any(name in _STD_TRAIT_METHODS.get(trait, ()) for trait in self.external_traits.get(owner_id, ()))

    def _pick_inherent(
        self, owner: Item, name: str, cands: _AssocCandidates, *, method_syntax: bool, ref_self: bool
    ) -> Method | None:
        """唯一固有方法是否必然胜出：既不能因受限/`#[cfg]` 缺席，也不能在探测步骤上败给其他候选。"""
        if len(cands.inherent) != 1:
            return None
        only = cands.inherent[0]
        if self._restricted_blocked(only, owner, name, others=bool(cands.non_inherent_ids), derivable=True):
            return None
        # `&T` 的实现里 `self` 是 `&&T`，它的 `&self` 方法先于 `T` 的固有方法匹配。
        if ref_self and cands.ref_impls:
            return None
        if method_syntax:
            named = [m.node_id for m in cands.trait_impls] + list(cands.trait_defaults)
            # `impl<T> Tr for T` 的 `T` 可取 `&S`/`&mut S`，可能比固有方法早一步匹配。
            if cands.ref_impls or cands.blankets or not self._probed_first(only, named):
                return None
        return only

    def _pick_ref_impl(
        self, owner: Item, name: str, cands: _AssocCandidates, *, method_syntax: bool, ref_self: bool
    ) -> tuple[Method | None, list[str]]:
        """`self`/`Self` 为 `&T` 时的唯一引用实现判定：同样要排除 trait 实现、其他 trait 默认方法、blanket 与受限/`#[cfg]` 缺口。"""
        competing = self._competing_trait_defaults(
            owner.node_id, name, cands.ref_impls, method_syntax=method_syntax
        )
        if not (ref_self and len(cands.ref_impls) == 1):
            return None, competing
        only = cands.ref_impls[0]
        if cands.trait_impls or competing or cands.blankets:
            return None, competing
        if self._external_trait_with_args(only, method_syntax=method_syntax):
            return None, competing
        if self._restricted_blocked(only, owner, name, others=False, derivable=True):
            return None, competing
        return only, competing

    def _competing_trait_defaults(
        self, owner_id: str, name: str, trait_impls: tuple[Method, ...], *, method_syntax: bool, const: bool = False
    ) -> list[str]:
        """该类型已实现、但未被 `trait_impls` 覆盖的其他 trait 里的同名默认方法或默认常量。"""
        overridden = {
            t for m in trait_impls
            for t in self.scope.types_named(m.node_id.split("::", 1)[0], m.sym.module, m.sym.owner_trait)
        }
        table = self.trait_consts if const else self.trait_methods
        return [
            m.node_id for trait in sorted(self.implemented.get(owner_id, ())) if trait not in overridden
            for m in table.get(trait, {}).get(name, ()) if const or m.sym.self_form or not method_syntax
        ]

    def _pick_trait_impl(
        self, owner: Item, name: str, cands: _AssocCandidates, *, method_syntax: bool
    ) -> tuple[Method | None, list[str]]:
        """无固有与引用实现时，检查唯一 trait 实现是否无外部多实参缺口、无受限风险、无其他默认方法与 blanket 竞争。"""
        competing = self._competing_trait_defaults(
            owner.node_id, name, cands.trait_impls, method_syntax=method_syntax
        )
        only = cands.trait_impls[0]
        if (
            len(cands.trait_impls) == 1
            and not competing
            and not cands.blankets
            and not self._external_trait_with_args(only, method_syntax=method_syntax)
            and not self._restricted_blocked(only, owner, name, others=False, derivable=True)
        ):
            return only, competing
        return None, competing

    def _resolve_trait_assoc(self, trait_id: str, name: str) -> CallOutcome | None:
        """经 trait 自身发起的关联调用（`Trait::m`）只能记为动态分发，列出声明与仓内已知实现。"""
        declared = [m.node_id for m in self.trait_methods.get(trait_id, {}).get(name, ())]
        if not declared:
            return None
        impls = [
            m.node_id for t in sorted(self.implementors.get(trait_id, ()))
            for m in self.trait_impl.get(t, {}).get(name, ())
        ]
        return self.dynamic_outcome(name, declared + impls)

    def resolve_assoc_const(self, owner: Item, name: str, module: Module) -> Method | None:
        """按与方法相同的受限实现规则解析 `Type::CONST`：受限固有常量让位于 trait 实现、trait 默认常量与 blanket。"""
        if owner.sym.kind == "type" and not owner.sym.variants:
            alias = self.scope.unalias(owner)
            if alias.status != "repo" or alias.item is None or alias.by_ref:
                return None
            owner = alias.item
        oid = owner.node_id
        inherent = [c for c in self.inherent_consts.get(oid, {}).get(name, ()) if self._method_visible(c, module)]
        trait_impls = tuple(self.trait_impl_consts.get(oid, {}).get(name, ()))
        trait_defaults = [
            c.node_id for trait in sorted(self.implemented.get(oid, ()))
            for c in self.trait_consts.get(trait, {}).get(name, ())
        ]
        blankets = self.blanket_consts.get(name, ())
        if inherent:
            others = bool(trait_impls or trait_defaults or blankets)
            if len(inherent) == 1 and not self._restricted_blocked(
                inherent[0], owner, name, others=others, derivable=False
            ):
                return inherent[0]
            return None
        if len(trait_impls) == 1:
            competing = self._competing_trait_defaults(oid, name, trait_impls, method_syntax=False, const=True)
            only = trait_impls[0]
            if (
                not competing
                and not blankets
                and not self._external_trait_with_args(only, method_syntax=False)
                and not self._restricted_blocked(only, owner, name, others=False, derivable=False)
            ):
                return only
        return None

    def resolve_assoc(
        self, owner: Item, name: str, module: Module, *, method_syntax: bool, ref_self: bool = False
    ) -> CallOutcome | None:
        """按 Rust 顺序解析 `Type::name` 或已知类型的 `recv.name()`：展开别名 → 收集可达候选 → 依优先级判唯一胜者。"""
        if owner.sym.kind == "type" and not owner.sym.variants:  # 类型别名统一展开到底
            alias = self.scope.unalias(owner)
            if alias.status == "external":
                known = self.foreign_by_type.get((alias.ext_name, name), []) if alias.ext_name else []
                return CallUnresolved(reason=REASON_CANDIDATE, candidates=tuple(known)) if known else None
            if alias.status == "dynamic":
                return self.dynamic_outcome(name, dot=method_syntax)
            if alias.item is None:
                return self.unknown_receiver_outcome(name, dot=method_syntax)
            owner = alias.item
            ref_self = ref_self or alias.by_ref
            if name in owner.sym.variants and not method_syntax:
                return edge_to_type(owner)
        oid = owner.node_id
        if owner.sym.kind == "port":
            return self._resolve_trait_assoc(oid, name)

        cands = self._collect_candidates(oid, name, module, method_syntax=method_syntax)
        competing_defaults: list[str] = []
        # `<&T>::m()` 路径调用不走 `T` 的固有方法，只走 `&T` 的 trait 实现与 blanket。
        if cands.inherent and not (ref_self and not method_syntax):
            winner = self._pick_inherent(owner, name, cands, method_syntax=method_syntax, ref_self=ref_self)
            if winner is not None:
                conf = CONFIDENCE_INFERRED if method_syntax else CONFIDENCE_CERTAIN
                return CallEdge(dst=winner.node_id, confidence=conf)
        elif cands.ref_impls:
            winner, competing_defaults = self._pick_ref_impl(
                owner, name, cands, method_syntax=method_syntax, ref_self=ref_self
            )
            if winner is not None:
                return CallEdge(dst=winner.node_id, confidence=CONFIDENCE_INFERRED)
        elif cands.trait_impls and not (ref_self and not method_syntax):
            winner, competing_defaults = self._pick_trait_impl(owner, name, cands, method_syntax=method_syntax)
            if winner is not None:
                return CallEdge(dst=winner.node_id, confidence=CONFIDENCE_INFERRED)

        return self._unresolved_assoc(
            oid, name, cands, competing_defaults, method_syntax=method_syntax, ref_self=ref_self
        )

    def _unresolved_assoc(
        self, owner_id: str, name: str, cands: _AssocCandidates, competing_defaults: list[str], *,
        method_syntax: bool, ref_self: bool = False,
    ) -> CallOutcome | None:
        """没有唯一必然胜出的候选时，归类为多候选冲突、trait/blanket 动态分发或未知接收者（不静默吞掉仓内点号方法）。"""
        inherent = () if (ref_self and not method_syntax) else cands.inherent
        trait_impls = () if (ref_self and not method_syntax) else cands.trait_impls
        if inherent or trait_impls or cands.ref_impls:
            found = [m.node_id for m in (*inherent, *trait_impls, *cands.ref_impls)]
            if not (trait_impls or cands.ref_impls):
                found += cands.non_inherent_ids
            else:
                found += competing_defaults + list(cands.blankets)
            return CallUnresolved(reason=REASON_CANDIDATE, candidates=tuple(dict.fromkeys(found)))
        if cands.trait_defaults:
            return self.dynamic_outcome(name, cands.trait_defaults)
        if cands.blankets:
            return self.dynamic_outcome(name, cands.blankets)
        if owner_id in self.deref_types:
            return self.unknown_receiver_outcome(name, dot=method_syntax)
        if method_syntax and name not in _DERIVABLE_METHODS and not self._from_external_trait(owner_id, name):
            return self.unknown_receiver_outcome(name, dot=True)
        return None
