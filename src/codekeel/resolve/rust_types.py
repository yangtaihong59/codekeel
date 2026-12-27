"""把 Rust 接收者表达式与类型标注求值为静态类型，并按规则表处理标准库包装类型的链式变换；不构建索引节点或边。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from codekeel.extract.rust_facts import (
    RustCallFact,
    RustExprFact,
    RustStepFact,
    RustSymbolFact,
    RustTypeFact,
)
from codekeel.resolve.rust_methods import CallEdge, CallOutcome, MethodResolver
from codekeel.resolve.rust_scope import (
    AssocDef,
    Item,
    ItemDef,
    LookupResult,
    Module,
    ScopeResolver,
    VariantDef,
)

# `Box`/`Rc`/`Arc` 自己就有（或实现了）的方法：同名调用落在智能指针上，不能穿透到内层类型。
_SMART_PTRS = frozenset({"Box", "Rc", "Arc"})
_DEREF_WRAPPERS = frozenset({"Box", "Rc", "Arc", "Guard"})
_WRAPPER_METHODS = frozenset({
    "new", "pin", "clone", "clone_from", "as_ref", "as_mut", "borrow", "borrow_mut", "deref",
    "deref_mut", "eq", "ne", "cmp", "partial_cmp", "max", "min", "clamp", "lt", "le", "gt",
    "ge", "hash", "fmt", "to_string", "to_owned", "into", "from", "try_into", "try_from",
    "drop", "default", "leak", "into_raw", "into_inner", "downcast", "downgrade",
    "strong_count", "weak_count", "ptr_eq", "try_unwrap", "make_mut", "get_mut",
    "unwrap_or_clone", "as_ptr", "type_id", "next", "poll", "read", "write", "flush",
    "seek", "source", "description", "cause", "call",
})
_GUARD_OWN_METHODS = frozenset({"deref", "deref_mut", "fmt", "drop"})
# `Arc<RwLock<T>>::read/write`、`Rc<RefCell<T>>::borrow/borrow_mut` 允许穿透智能指针到达内层锁/单元。
_SMART_PTR_FORWARDS: dict[str, frozenset[str]] = {
    "RwLock": frozenset({"read", "write"}),
    "TokioRwLock": frozenset({"read", "write"}),
    "RefCell": frozenset({"borrow", "borrow_mut"}),
}

# 标准库/常见外部包装类型：只在路径解析到仓外时生效。
_STD_WRAPPERS: dict[str, str] = {
    path: name
    for name, paths in (
        ("Option", ("Option", "std::option::Option", "core::option::Option")),
        ("Result", ("Result", "std::result::Result", "core::result::Result")),
        ("Box", ("Box", "std::boxed::Box", "alloc::boxed::Box")),
        ("Rc", ("Rc", "std::rc::Rc", "alloc::rc::Rc")),
        ("Arc", ("Arc", "std::sync::Arc", "alloc::sync::Arc")),
        ("Vec", ("Vec", "std::vec::Vec", "alloc::vec::Vec")),
        ("Mutex", ("Mutex", "std::sync::Mutex")),
        ("RwLock", ("RwLock", "std::sync::RwLock")),
        ("TokioMutex", ("tokio::sync::Mutex",)),
        ("TokioRwLock", ("tokio::sync::RwLock",)),
        ("RefCell", ("RefCell", "std::cell::RefCell", "core::cell::RefCell")),
    )
    for path in paths
}
_SOME_PATHS = frozenset({"Some", "std::option::Option::Some", "core::option::Option::Some"})
_OK_PATHS = frozenset({"Ok", "std::result::Result::Ok", "core::result::Result::Ok", "anyhow::Ok", "eyre::Ok"})
_CLONE_DERIVES = frozenset({"Clone", "std::clone::Clone", "core::clone::Clone"})
_UNWRAP_METHODS = ("unwrap", "expect", "unwrap_or", "unwrap_or_else", "unwrap_or_default")
_MAX_EVAL_DEPTH = 16


@dataclass(frozen=True)
class _WrapperEffect:
    """标准库包装类型上的一个方法对内层类型的变换规则。"""

    wrap: tuple[str, ...] = ()  # 由外到内套上的新包装层；空元组表示直接解包取出 inner
    inner_ref: Literal["keep", "add", "sub", "into_iter"] = "keep"


def _build_wrapper_table() -> dict[tuple[str, str], _WrapperEffect]:
    """把全部标准库包装方法（包装名, 方法名 -> 类型变换）收成一张声明表。"""
    rules: list[tuple[tuple[str, ...], tuple[str, ...], _WrapperEffect]] = [
        (("Option", "Result"), _UNWRAP_METHODS, _WrapperEffect()),
        (("Option",), ("as_ref", "as_mut"), _WrapperEffect(("Option",), inner_ref="add")),
        (("Option",), ("cloned", "copied"), _WrapperEffect(("Option",), inner_ref="sub")),
        (("Option",), ("take",), _WrapperEffect(("Option",))),
        (("Option",), ("ok_or", "ok_or_else"), _WrapperEffect(("Result",))),
        (("Option",), ("context", "with_context"), _WrapperEffect(("Result",))),
        (("Result",), ("ok",), _WrapperEffect(("Option",))),
        (("Result",), ("as_ref", "as_mut"), _WrapperEffect(("Result",), inner_ref="add")),
        (("Result",), ("cloned", "copied"), _WrapperEffect(("Result",), inner_ref="sub")),
        (("Result",), ("map_err",), _WrapperEffect(("Result",))),
        (("Result",), ("context", "with_context"), _WrapperEffect(("Result",))),
        (("Mutex",), ("lock",), _WrapperEffect(("Result", "Guard"))),
        (("RwLock",), ("read", "write"), _WrapperEffect(("Result", "Guard"))),
        (("TokioMutex",), ("lock",), _WrapperEffect(("Future", "Guard"))),
        (("TokioRwLock",), ("read", "write"), _WrapperEffect(("Future", "Guard"))),
        (("RefCell",), ("borrow", "borrow_mut"), _WrapperEffect(("Guard",))),
        (("Vec", "slice"), ("iter", "iter_mut"), _WrapperEffect(("Iter",), inner_ref="add")),
        (("Vec", "slice"), ("into_iter",), _WrapperEffect(("Iter",), inner_ref="into_iter")),
    ]
    return {(w, m): eff for wrappers, methods, eff in rules for w in wrappers for m in methods}


_WRAPPER_METHOD_EFFECTS: dict[tuple[str, str], _WrapperEffect] = _build_wrapper_table()


@dataclass(frozen=True)
class ReceiverVal:
    """接收者求值链上的一个中间类型（仓内类型、标准库包装、动态、仓外或未知）。"""

    kind: Literal["repo", "wrapper", "dynamic", "external", "unknown"]
    item: Item | None = None
    name: str = ""
    inner: ReceiverVal | None = None
    ref_depth: int = 0
    ref_self: bool = False


_UNKNOWN = ReceiverVal("unknown")
_DYNAMIC = ReceiverVal("dynamic")
_EXTERNAL = ReceiverVal("external")


def _std_wrapper(res: LookupResult) -> str:
    """仓外路径唯一指向已知标准库包装（或任意外部 `*::Result` 别名）时返回规范名。"""
    path = res.single_external_path()
    if path is None:
        return ""
    return _STD_WRAPPERS.get(path) or ("Result" if path.rsplit("::", 1)[-1] == "Result" else "")


def _add_ref(val: ReceiverVal | None, extra: int = 1) -> ReceiverVal:
    if val is None:
        return _UNKNOWN
    return val if extra == 0 else replace(val, ref_depth=val.ref_depth + extra, ref_self=False)


def _sub_ref(val: ReceiverVal | None) -> ReceiverVal:
    return _UNKNOWN if val is None else replace(val, ref_depth=max(0, val.ref_depth - 1), ref_self=False)


class TypeEvaluator:
    """把接收者表达式与类型标注求值为 `ReceiverVal`，并把点号方法调用交给 `MethodResolver` 落点。"""

    def __init__(self, scope: ScopeResolver, methods: MethodResolver) -> None:
        self.scope = scope
        self.methods = methods

    def resolve_method_call(self, call: RustCallFact, module: Module, sym: RustSymbolFact) -> CallOutcome | None:
        """求值点号调用的接收者类型，穿过智能指针/锁守卫后交给 `MethodResolver` 判定目标。"""
        name = call.path
        if call.receiver_expr is None:
            return self.methods.unknown_receiver_outcome(name)
        if call.receiver_expr.root == "self" and not call.receiver_expr.steps and sym.owner_form == "blanket":
            return self.methods.dynamic_outcome(name, dot=True)
        val = self.eval_expr(module, call.receiver_expr, sym)
        peeled, stopped = self._peel_for_method(val, name, clone_keeps_ptr=False)
        if stopped or peeled is None or peeled.kind == "unknown":
            return self.methods.unknown_receiver_outcome(name)
        if peeled.kind == "dynamic":
            return self.methods.dynamic_outcome(name, dot=True)
        if peeled.kind in ("external", "wrapper"):
            known = self.methods.foreign_and_blanket_dot_methods(name)
            return self.methods.dynamic_outcome(name, known) if known else None
        assert peeled.item is not None
        return self.methods.resolve_assoc(peeled.item, name, module, method_syntax=True, ref_self=peeled.ref_self)

    def eval_expr(self, module: Module, expr: RustExprFact, sym: RustSymbolFact, *, depth: int = 0) -> ReceiverVal:
        """从表达式起点开始逐步求值字段、方法、解引用、`?`、`.await` 等后缀步骤。"""
        val = self._eval_root(module, expr, sym, depth=depth)
        for step in expr.steps:
            val = self._eval_step(module, val, step, sym, depth=depth + 1)
            if val.kind == "unknown":
                break
        return val

    # ------------------------------------------------------------------ 智能指针与派生辅助

    def _derives_clone(self, item: Item) -> bool:
        """类型上是否无条件写了标准库 `#[derive(Clone)]`（且未被仓内同名项遮蔽）。"""
        for d in item.sym.derives:
            if d in _CLONE_DERIVES and not (
                d == "Clone" and self.scope.resolve(item.module, ["Clone"], "type", {}).defs
            ):
                return True
        return False

    def _step_gated(
        self, target_sym: RustSymbolFact, target_path: str, caller_module: Module, caller_sym: RustSymbolFact
    ) -> bool:
        """被调符号或所在模块比调用方多受一层 `#[cfg]` 时，不能信任它的返回类型。"""
        if (
            target_sym.cfg and target_sym.cfg != caller_sym.cfg
            and not (target_sym.cfg == "cfg(test)" and (caller_sym.is_test or caller_module.is_test))
        ):
            return True
        caller_gates = caller_module.gates()
        mounts = self.scope.mounts.get((target_path, target_sym.module), ())
        return not mounts or any(m.gates() - caller_gates for m in mounts)

    def _peel_deref(self, val: ReceiverVal) -> ReceiverVal:
        """字段访问或迭代时剥开外层智能指针与锁守卫。"""
        steps = 0
        while (
            val.kind == "wrapper"
            and val.name in _DEREF_WRAPPERS
            and val.inner is not None
            and steps < _MAX_EVAL_DEPTH
        ):
            val = val.inner
            steps += 1
        return val

    def _smart_ptr_forwards(self, val: ReceiverVal, name: str) -> bool:
        inner = self._peel_deref(val.inner) if val.inner is not None else None
        return inner is not None and inner.kind == "wrapper" and name in _SMART_PTR_FORWARDS.get(inner.name, ())

    def _peel_for_method(
        self, val: ReceiverVal, name: str, *, clone_keeps_ptr: bool
    ) -> tuple[ReceiverVal | None, bool]:
        """沿 `Box`/`Rc`/`Arc`/`Guard` 自动解引用；存在同名扩展 trait 时不穿透，返回 `(结果或 None, 是否已截断)`。"""
        steps = 0
        while (
            val.kind == "wrapper"
            and val.name in _DEREF_WRAPPERS
            and val.inner is not None
            and steps < _MAX_EVAL_DEPTH
        ):
            if self.methods.has_non_plain_dot_method(name):
                return None, True
            if val.name in _SMART_PTRS:
                if clone_keeps_ptr and name == "clone":
                    return replace(val, ref_depth=0, ref_self=False), True
                if name in _WRAPPER_METHODS and not self._smart_ptr_forwards(val, name):
                    return None, True
            elif name in _GUARD_OWN_METHODS:
                return None, True
            val = val.inner
            steps += 1
        return val, False

    # ------------------------------------------------------------------ 类型标注与返回类型

    def _eval_self(self, module: Module, sym: RustSymbolFact, *, rdepth: int = 0) -> ReceiverVal:
        """把当前方法所在 `impl` 的 `Self` 求值为具体类型、`dynamic`、`external` 或 `unknown`。"""
        if sym.owner_kind == "trait" or sym.owner_form == "blanket":
            return _DYNAMIC
        owned = sym.owner_form in ("path", "ref")
        owners = self.scope.types_named(module.path, sym.module, sym.owner) if owned else set()
        if len(owners) == 1:
            alias = self.scope.unalias(self.scope.type_item[next(iter(owners))])
            if alias.status == "repo" and alias.item is not None:
                if alias.item.sym.kind == "port":
                    return _DYNAMIC
                by_ref = sym.owner_form == "ref" or alias.by_ref
                return ReceiverVal(
                    "repo", item=alias.item, ref_depth=rdepth + int(by_ref), ref_self=by_ref and rdepth == 0
                )
            if alias.status == "dynamic":
                return _DYNAMIC
            return _EXTERNAL if alias.status == "external" else _UNKNOWN
        found = [
            self.scope.resolve(m, sym.owner.split("::"), "type", {})
            for m in self.scope.mounts.get((module.path, sym.module), ())
        ]
        return _EXTERNAL if (not owned or all(r.external and not r.defs for r in found)) else _UNKNOWN

    def _eval_type(
        self, module: Module, fact: RustTypeFact, sym: RustSymbolFact, *,
        self_owner: Item | None = None, subst: dict[str, ReceiverVal] | None = None,
        seen_aliases: frozenset[str] = frozenset(), depth: int = 0,
    ) -> ReceiverVal:
        """在写明该类型的作用域里求值，递归展开实参、别名与标准库包装类型。"""
        if depth > _MAX_EVAL_DEPTH:
            return _UNKNOWN
        rdepth = fact.ref_depth
        if fact.kind == "generic":
            return _add_ref(subst[fact.path], rdepth) if (subst is not None and fact.path in subst) else _DYNAMIC
        if fact.kind in ("dyn", "impl"):
            return _DYNAMIC
        if fact.kind in ("local", "unknown"):
            return _UNKNOWN
        if fact.kind == "slice":
            inner = (
                self._eval_type(
                    module,
                    fact.args[0],
                    sym,
                    self_owner=self_owner,
                    subst=subst,
                    seen_aliases=seen_aliases,
                    depth=depth + 1,
                )
                if fact.args
                else _UNKNOWN
            )
            return ReceiverVal("wrapper", name="slice", inner=inner, ref_depth=rdepth)
        if fact.kind != "path":
            return ReceiverVal("external", ref_depth=rdepth)
        return self._eval_path_type(module, fact, sym, self_owner, subst, seen_aliases, depth)

    def _eval_path_type(
        self, module: Module, fact: RustTypeFact, sym: RustSymbolFact,
        self_owner: Item | None, subst: dict[str, ReceiverVal] | None,
        seen_aliases: frozenset[str], depth: int,
    ) -> ReceiverVal:
        """解析路径形态的类型标注（`Self`、仓内类型、类型别名或标准库包装）。"""
        rdepth = fact.ref_depth
        if fact.path == "Self":
            if self_owner is not None:
                return ReceiverVal("repo", item=self_owner, ref_depth=rdepth + int(sym.owner_form == "ref"))
            return self._eval_self(module, sym, rdepth=rdepth)
        segs = fact.path.split("::")
        if segs[0] == "Self":
            return _UNKNOWN
        res = self.scope.resolve(module, segs, "type", {})
        if fact.globs:  # 更近的块内 glob 可能带进同名类型
            scoped = self.scope.resolve_scoped(module, segs, "type", fact.globs)
            if (scoped.defs, scoped.unknown) != (res.defs, res.unknown):
                return _UNKNOWN
        if (item := res.single_item()) is not None:
            if item.sym.kind == "port":
                return _DYNAMIC
            if item.sym.kind == "type" and not item.sym.variants:
                return self._eval_alias(item, fact.args, module, sym, self_owner, subst, rdepth, seen_aliases, depth)
            return ReceiverVal("repo", item=item, ref_depth=rdepth)
        if res.external and not res.defs:
            if (wname := _std_wrapper(res)) and fact.args:
                inner = self._eval_type(
                    module,
                    fact.args[0],
                    sym,
                    self_owner=self_owner,
                    subst=subst,
                    seen_aliases=seen_aliases,
                    depth=depth + 1,
                )
                return ReceiverVal("wrapper", name=wname, inner=inner, ref_depth=rdepth)
            return ReceiverVal("external", ref_depth=rdepth)
        return _UNKNOWN

    def _eval_alias(
        self, item: Item, call_args: tuple[RustTypeFact, ...], caller_module: Module, caller_sym: RustSymbolFact,
        self_owner: Item | None, caller_subst: dict[str, ReceiverVal] | None,
        rdepth: int, seen_aliases: frozenset[str], depth: int,
    ) -> ReceiverVal:
        """展开带可选泛型参数的类型别名，在别名声明作用域里求值右端类型。"""
        if item.sym.cfg or item.node_id in seen_aliases or (rhs := item.sym.field_types.get("=")) is None:
            return _UNKNOWN
        next_subst = (
            {
                tp: (
                    self._eval_type(
                        caller_module,
                        call_args[i],
                        caller_sym,
                        self_owner=self_owner,
                        subst=caller_subst,
                        seen_aliases=seen_aliases,
                        depth=depth + 1,
                    )
                    if i < len(call_args)
                    else _UNKNOWN
                )
                for i, tp in enumerate(item.sym.type_params)
            }
            if item.sym.type_params
            else None
        )
        val = self._eval_type(
            item.module,
            rhs,
            item.sym,
            subst=next_subst,
            seen_aliases=seen_aliases | {item.node_id},
            depth=depth + 1,
        )
        return _add_ref(val, rdepth)

    def _eval_return(
        self, target_id: str, caller_module: Module, caller_sym: RustSymbolFact, *,
        self_owner: Item | None = None, depth: int = 0,
    ) -> ReceiverVal:
        """在被调函数/方法自己的声明作用域里求值其返回类型；多挂载点结果不一致时记为未知。"""
        tpath, tqual = target_id.split("::", 1)
        tsym = self.scope.scope_sym[(tpath, tqual)]
        if self._step_gated(tsym, tpath, caller_module, caller_sym):
            return _UNKNOWN
        tmounts = self.scope.mounts.get((tpath, tsym.module), ())
        if not tmounts:
            return _UNKNOWN
        results = [
            _EXTERNAL if tsym.return_type is None
            else self._eval_type(tm, tsym.return_type, tsym, self_owner=self_owner, depth=depth + 1)
            for tm in tmounts
        ]
        if any(r != results[0] for r in results[1:]):
            return _UNKNOWN
        return ReceiverVal("wrapper", name="Future", inner=results[0]) if tsym.is_async else results[0]

    def _eval_assoc_const(
        self, owner: Item, name: str, caller_module: Module, caller_sym: RustSymbolFact, *, depth: int
    ) -> ReceiverVal:
        found = self.methods.resolve_assoc_const(owner, name, caller_module)
        if found is None:
            return _UNKNOWN
        base = self.scope.unalias(owner).item if (owner.sym.kind == "type" and not owner.sym.variants) else owner
        return self._eval_return(found.node_id, caller_module, caller_sym, self_owner=base, depth=depth)

    def _eval_assoc_call(
        self, module: Module, owner: Item, name: str, sym: RustSymbolFact, *, depth: int, ref_self: bool = False
    ) -> ReceiverVal:
        """求值 `Type::name(...)` / `Self::name(...)` 的返回类型（枚举变体构造或关联函数调用）。"""
        if owner.sym.kind == "type" and not owner.sym.variants:
            alias = self.scope.unalias(owner)
            if alias.status != "repo" or alias.item is None:
                return _UNKNOWN
            owner = alias.item
            ref_self = ref_self or alias.by_ref
        if name in owner.sym.variants and not ref_self:
            return ReceiverVal("repo", item=owner)
        out = self.methods.resolve_assoc(owner, name, module, method_syntax=False, ref_self=ref_self)
        if isinstance(out, CallEdge) and out.kind == "call":
            return self._eval_return(out.dst, module, sym, self_owner=owner, depth=depth + 1)
        return _UNKNOWN

    # ------------------------------------------------------------------ 表达式起点与后缀步骤

    def _eval_root(self, module: Module, expr: RustExprFact, sym: RustSymbolFact, *, depth: int) -> ReceiverVal:
        """按起点形态（`self`、类型标注、结构体字面量、值路径、路径调用）求值表达式根节点。"""
        if depth > _MAX_EVAL_DEPTH:
            return _UNKNOWN
        root = expr.root
        if root == "self":
            val = self._eval_self(module, sym)
            if val.kind == "repo" and sym.self_form in ("&self", "&mut self"):
                return replace(val, ref_depth=val.ref_depth + 1)
            return val
        if root == "type":
            return _UNKNOWN if expr.type is None else self._eval_type(module, expr.type, sym, depth=depth + 1)
        segs = expr.path.split("::") if expr.path else []
        if not segs:
            return _UNKNOWN
        if root == "struct":
            return self._eval_struct_root(module, segs, expr, sym)
        if root == "value_path":
            return self._eval_value_path_root(module, segs, expr, sym, depth=depth)
        return self._eval_call_root(module, segs, expr, sym, depth=depth) if root == "call" else _UNKNOWN

    def _eval_struct_root(
        self, module: Module, segs: list[str], expr: RustExprFact, sym: RustSymbolFact
    ) -> ReceiverVal:
        """结构体或枚举结构体变体字面量 `Foo { .. }`、`Self::Var { .. }`。"""
        if segs[0] == "Self":
            base = self._eval_self(module, sym)
            if (
                base.kind == "repo"
                and base.item is not None
                and (len(segs) == 1 or (len(segs) == 2 and segs[1] in base.item.sym.variants))
            ):
                return ReceiverVal("repo", item=base.item)
            return _UNKNOWN
        d = self.scope.resolve_scoped(module, segs, "type", expr.globs).single_def()
        if isinstance(d, VariantDef):
            return ReceiverVal("repo", item=d.enum_item)
        if isinstance(d, ItemDef):
            if d.item.sym.kind == "port":
                return _DYNAMIC
            if d.item.sym.kind == "type" and not d.item.sym.variants:
                alias = self.scope.unalias(d.item)
                if alias.status == "repo" and alias.item is not None and not alias.by_ref:
                    return ReceiverVal("repo", item=alias.item)
                return _DYNAMIC if alias.status == "dynamic" else _UNKNOWN
            return ReceiverVal("repo", item=d.item)
        return _UNKNOWN

    def _eval_value_path_root(
        self, module: Module, segs: list[str], expr: RustExprFact, sym: RustSymbolFact, *, depth: int
    ) -> ReceiverVal:
        """值路径起点：单元结构体、枚举单元变体、常量或关联常量。"""
        if segs[0] == "Self":
            if len(segs) != 2 or (base := self._eval_self(module, sym)).kind != "repo" or base.item is None:
                return _UNKNOWN
            if segs[1] in base.item.sym.variants:
                return ReceiverVal("repo", item=base.item)
            return self._eval_assoc_const(base.item, segs[1], module, sym, depth=depth + 1)
        d = self.scope.resolve_scoped(module, segs, "value", expr.globs).single_def()
        if isinstance(d, VariantDef):
            return ReceiverVal("repo", item=d.enum_item)
        if isinstance(d, ItemDef):
            if d.item.sym.kind == "const":
                return self._eval_return(d.item.node_id, module, sym, depth=depth + 1)
            return ReceiverVal("repo", item=d.item) if d.item.sym.kind == "class" else _UNKNOWN
        if isinstance(d, AssocDef):
            return self._eval_assoc_const(d.owner, d.name, module, sym, depth=depth + 1)
        return _UNKNOWN

    def _eval_call_root(
        self, module: Module, segs: list[str], expr: RustExprFact, sym: RustSymbolFact, *, depth: int
    ) -> ReceiverVal:
        """自由函数、关联函数、元组构造函数或标准库包装构造调用的返回类型。"""
        if segs[0] == "Self":
            if len(segs) != 2 or sym.owner_kind == "trait" or sym.owner_form not in ("path", "ref"):
                return _UNKNOWN
            base = self._eval_self(module, sym)
            if base.kind != "repo" or base.item is None:
                return _UNKNOWN
            return self._eval_assoc_call(
                module, base.item, segs[1], sym, depth=depth, ref_self=(sym.owner_form == "ref" or base.ref_self)
            )
        res = self.scope.resolve_scoped(module, segs, "value", expr.globs)
        if res.external and not res.defs and not res.unknown and expr.arg is not None:
            return self._eval_std_call(module, res, expr.arg, sym, depth=depth + 1)
        d = res.single_def()
        if isinstance(d, VariantDef):
            return ReceiverVal("repo", item=d.enum_item)
        if isinstance(d, ItemDef):
            if d.item.sym.kind == "function":
                return self._eval_return(d.item.node_id, module, sym, depth=depth + 1)
            return ReceiverVal("repo", item=d.item) if d.item.sym.kind == "class" else _UNKNOWN
        return self._eval_assoc_call(module, d.owner, d.name, sym, depth=depth) if isinstance(d, AssocDef) else _UNKNOWN

    def _eval_std_call(
        self, module: Module, res: LookupResult, arg: RustExprFact, sym: RustSymbolFact, *, depth: int
    ) -> ReceiverVal:
        """`Some(e)`、`Ok(e)`、`Arc::new(e)`/`Box::new(e)`/`Rc::new(e)`、`Arc::clone(&x)`。"""
        if (path := res.single_external_path()) is None:
            return _UNKNOWN
        if path in _SOME_PATHS:
            return ReceiverVal("wrapper", name="Option", inner=self.eval_expr(module, arg, sym, depth=depth + 1))
        if path in _OK_PATHS:
            return ReceiverVal("wrapper", name="Result", inner=self.eval_expr(module, arg, sym, depth=depth + 1))
        prefix, sep, tail = path.rpartition("::")
        if sep and (wname := _STD_WRAPPERS.get(prefix, "")) in _SMART_PTRS:
            inner = self.eval_expr(module, arg, sym, depth=depth + 1)
            if tail == "new":
                return ReceiverVal("wrapper", name=wname, inner=inner)
            if tail == "clone" and inner.kind == "wrapper" and inner.name == wname:
                return replace(inner, ref_depth=0, ref_self=False)
        return _UNKNOWN

    def _eval_pat_unwrap(self, module: Module, val: ReceiverVal, step: RustStepFact) -> ReceiverVal:
        """`if let Some(x)` / `Ok(x)` 模式解包：仅在模式路径解析到标准库 `Some`/`Ok` 时生效。"""
        if val.kind != "wrapper" or val.inner is None:
            return _UNKNOWN
        res = self.scope.resolve_scoped(module, step.name.split("::"), "value", step.globs)
        if not (res.external and not res.defs and not res.unknown):
            return _UNKNOWN
        ext_path = res.single_external_path()
        if (ext_path in _SOME_PATHS and val.name == "Option") or (ext_path in _OK_PATHS and val.name == "Result"):
            return _add_ref(val.inner, val.ref_depth)
        return _UNKNOWN

    def _eval_step(
        self, module: Module, val: ReceiverVal, step: RustStepFact, sym: RustSymbolFact, *, depth: int
    ) -> ReceiverVal:
        """推进表达式链上的单个后缀步骤。"""
        if depth > _MAX_EVAL_DEPTH or val.kind == "unknown":
            return _UNKNOWN
        kind = step.kind
        if kind == "ref":
            return _add_ref(val, 1)
        if kind == "deref":
            if val.ref_depth > 0:
                return replace(val, ref_depth=val.ref_depth - 1, ref_self=False)
            if val.kind == "wrapper" and val.name in _DEREF_WRAPPERS and val.inner is not None:
                return replace(val.inner, ref_self=False)
            return _UNKNOWN
        if kind == "try":
            if val.ref_depth == 0 and val.kind == "wrapper" and val.name in ("Option", "Result") and val.inner:
                return val.inner
            return _UNKNOWN
        if kind == "await":
            if val.ref_depth == 0 and val.kind == "wrapper" and val.name == "Future" and val.inner:
                return val.inner
            return _UNKNOWN
        if kind == "pat_unwrap":
            return self._eval_pat_unwrap(module, val, step)
        if kind == "iter_elem":
            cur = self._peel_deref(val)
            if cur.kind == "wrapper" and cur.inner is not None:
                if cur.name == "Iter":
                    return cur.inner
                if cur.name in ("Vec", "slice"):
                    return _add_ref(cur.inner, cur.ref_depth)
            return _UNKNOWN
        if kind == "field":
            cur = self._peel_deref(val)
            if cur.kind != "repo" or cur.item is None or (ff := cur.item.sym.field_types.get(step.name)) is None:
                return _UNKNOWN
            return self._eval_type(cur.item.module, ff, cur.item.sym, depth=depth + 1)
        return self._eval_method_step(module, val, step.name, sym, depth=depth + 1) if kind == "method" else _UNKNOWN

    def _apply_wrapper_effect(self, val: ReceiverVal, name: str, effect: _WrapperEffect) -> ReceiverVal:
        """按 `_WRAPPER_METHOD_EFFECTS` 中的一条规则把包装类型变换成方法返回类型；同名扩展 trait 存在时放弃。"""
        if self.methods.has_non_plain_dot_method(name):
            return _UNKNOWN
        inner = val.inner
        if effect.inner_ref == "add":
            inner = _add_ref(inner)
        elif effect.inner_ref == "sub":
            inner = _sub_ref(inner)
        elif effect.inner_ref == "into_iter":
            inner = inner if (val.name == "Vec" and val.ref_depth == 0) else _add_ref(inner)
        if not effect.wrap:
            return inner if inner is not None else _UNKNOWN
        cur = inner
        for wrapper_name in reversed(effect.wrap):
            cur = ReceiverVal("wrapper", name=wrapper_name, inner=cur)
        assert cur is not None
        return cur

    def _eval_method_step(
        self, module: Module, val: ReceiverVal, name: str, sym: RustSymbolFact, *, depth: int
    ) -> ReceiverVal:
        """链式调用中的方法一步：穿过智能指针 → 查标准库包装规则表 → 否则落到仓内方法并求其返回类型。"""
        peeled, done = self._peel_for_method(val, name, clone_keeps_ptr=True)
        if done:
            return peeled if peeled is not None else _UNKNOWN
        assert peeled is not None
        if peeled.kind == "wrapper":
            effect = _WRAPPER_METHOD_EFFECTS.get((peeled.name, name))
            return self._apply_wrapper_effect(peeled, name, effect) if effect is not None else _UNKNOWN
        if peeled.kind != "repo" or peeled.item is None:
            return _UNKNOWN
        owner = peeled.item
        out = self.methods.resolve_assoc(owner, name, module, method_syntax=True, ref_self=peeled.ref_self)
        if isinstance(out, CallEdge) and out.kind == "call":
            msym = self.scope.sym_of(out.dst)
            # 另一条非标准库 `Clone` trait 的同名 `clone` 与 `#[derive(Clone)]` 共存时，不能冒然采用其返回类型。
            if (
                name == "clone"
                and msym.owner_trait
                and msym.owner_trait.rsplit("::", 1)[-1] != "Clone"
                and self._derives_clone(owner)
            ):
                return _UNKNOWN
            return self._eval_return(out.dst, module, sym, self_owner=owner, depth=depth + 1)
        if name == "clone" and self._derives_clone(owner) and not self.methods.has_any_clone(owner.node_id):
            return ReceiverVal("repo", item=owner, ref_depth=max(0, peeled.ref_depth - 1))
        return _UNKNOWN
