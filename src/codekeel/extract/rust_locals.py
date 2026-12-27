"""Rust 函数体内的局部名称环境：词法作用域栈、块级 `use`、接收者表达式链与输出槽；不遍历控制流，也不采集调用或副作用。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from codekeel.extract import rust_syntax as sx
from codekeel.extract.rust_facts import (
    RustCallFact,
    RustExprFact,
    RustImportFact,
    RustStepFact,
    RustSymbolFact,
    RustTypeFact,
    RustTypeRefFact,
)

_BLOCK_ITEMS = frozenset(
    {
        "struct_item", "enum_item", "union_item", "type_item", "trait_item",
        "function_item", "const_item", "static_item", "mod_item",
    }
)
PATH_ROOTS = frozenset({"", "crate", "self", "super", "Self"})

_MAX_CHAIN_STEPS = 12
_WRAPPER_CALL_NAMES = frozenset({"Some", "Ok", "new", "clone"})
_UNARY_WRAP_STEPS = {"try_expression": "try", "await_expression": "await"}


@dataclass
class ExtractSink:
    """单文件提取期间由文件级遍历与函数体遍历共享的输出槽与模块级 `use` 表。"""

    src: bytes
    symbols: list[RustSymbolFact] = field(default_factory=list)
    imports: list[RustImportFact] = field(default_factory=list)
    calls: list[RustCallFact] = field(default_factory=list)
    type_refs: list[RustTypeRefFact] = field(default_factory=list)
    module_uses: dict[tuple[str, str], str] = field(default_factory=dict)
    cfg: str = ""  # 当前正在读取的 `cfg_if!` 分支条件
    _seen: dict[str, int] = field(default_factory=dict)

    def unique(self, base: str) -> str:
        """为同名符号（如不同 `#[cfg]` 下的重复定义）分配唯一 `qualname`（`#2`、`#3`）。"""
        cnt = self._seen.get(base, 0)
        self._seen[base] = cnt + 1
        return base if cnt == 0 else f"{base}#{cnt + 1}"


class ScopeFrame:
    """一层词法作用域。`barrier` 表示嵌套 fn：外层局部变量在其中不可见。"""

    def __init__(self, barrier: bool = False, nested_self: bool = False) -> None:
        self.barrier = barrier
        self.nested_self = nested_self  # 函数体内的 `impl`：`self`/`Self` 不是外层那个类型
        self.values: dict[str, RustExprFact | None] = {}
        self.items: set[str] = set()
        self.fns: dict[str, list[str]] = {}
        self.gated_fns: set[str] = set()
        self.fn_meta: dict[tuple[int, int], tuple[list[Any], int, str]] = {}
        self.uses: dict[str, str] = {}
        self.ambiguous: set[str] = set()  # 绑定到哪里不唯一：`#[cfg]` 的 `use`
        self.macro_ambiguous: set[str] = set()  # 传给未知语句宏的裸标识符，后续可能已是局部 fn/值/import
        self.macros: set[str] = set()  # 块内 `macro_rules!`
        self.globs: list[str] = []


@dataclass
class Binding:
    """词法作用域查找结果，区分局部值、嵌套项、块级 `use`、嵌套函数与歧义。"""

    kind: str = ""  # "" | value | item | use | local_fn | ambiguous
    expr: RustExprFact | None = None
    path: str = ""
    globs: tuple[str, ...] = ()
    local_fns: tuple[str, ...] = ()


class ScopeStack:
    """管理函数体内的词法作用域帧栈、块级 `use` 展开与名称查找。"""

    def __init__(
        self, generics: frozenset[str], self_type: str, frames: list[ScopeFrame] | None = None
    ) -> None:
        self.generics = generics
        self.self_type = self_type
        self.frames: list[ScopeFrame] = frames if frames is not None else [ScopeFrame()]

    @property
    def current(self) -> ScopeFrame:
        return self.frames[-1]

    def push(self, frame: ScopeFrame | None = None) -> ScopeFrame:
        created = frame if frame is not None else ScopeFrame()
        self.frames.append(created)
        return created

    def pop(self) -> ScopeFrame:
        return self.frames.pop()

    def bind_value(self, name: str, expr: RustExprFact | None) -> None:
        self.frames[-1].macro_ambiguous.discard(name)
        self.frames[-1].values[name] = expr

    def mark_macro_ambiguous(self, name: str) -> None:
        self.frames[-1].macro_ambiguous.add(name)

    def unbind(self, names: Iterable[str]) -> None:
        for name in names:
            self.frames[-1].values[name] = None

    def in_nested_self(self) -> bool:
        return any(frame.nested_self for frame in self.frames)

    def has_local_macro(self, name: str) -> bool:
        return any(name in frame.macros for frame in self.frames)

    def lookup(self, name: str, *, values: bool) -> Binding:
        """按 Rust 词法作用域从内向外查找 `name`，跨越 `barrier` 后停止可见局部变量。"""
        globs: list[str] = []
        local_fns: list[str] = []
        values_visible, ambiguous = values, False
        for frame in reversed(self.frames):
            if values_visible and name in frame.values:
                if ambiguous:
                    return Binding("ambiguous", globs=tuple(globs), local_fns=tuple(local_fns))
                return Binding("value", frame.values[name], globs=tuple(globs))
            if values and name in frame.macro_ambiguous:
                ambiguous = True
            if values and name in frame.fns:
                fns = frame.fns[name]
                clash = (
                    ambiguous or globs or name in frame.gated_fns
                    or name in frame.uses or name in frame.ambiguous or len(fns) > 1
                )
                if not clash:
                    return Binding("local_fn", local_fns=(fns[0],))
                ambiguous = True
                local_fns.extend(fns)
                # 本层嵌套函数带 `#[cfg]` 时，外层同名绑定仍可能生效，继续往外收集候选。
                if name not in frame.gated_fns:
                    return Binding("ambiguous", globs=tuple(globs), local_fns=tuple(local_fns))
            if name in frame.items or name in frame.ambiguous or name in frame.uses:
                # 更近的块内 glob 与更外层的具名绑定并存时，单文件内无法判定谁胜出。
                if ambiguous or globs or name in frame.ambiguous:
                    return Binding("ambiguous", globs=tuple(globs), local_fns=tuple(local_fns))
                return Binding("item") if name in frame.items else Binding("use", path=frame.uses[name])
            globs.extend(frame.globs)
            if frame.barrier:
                values_visible = False
        return Binding("ambiguous" if ambiguous else "", globs=tuple(globs), local_fns=tuple(local_fns))

    def resolve_path_head(self, segs: list[str], *, values: bool) -> tuple[list[str], str, tuple[str, ...]]:
        """展开路径首段的块级 `use`，并判断是否被局部绑定、泛型或嵌套 `Self` 遮蔽。"""
        if segs[0] == "Self" and self.in_nested_self():
            return segs, "item", ()
        if segs[0] in self.generics:
            return segs, "generic", ()
        if segs[0] in PATH_ROOTS:
            return segs, "", ()
        hit = self.lookup(segs[0], values=values)
        if hit.kind in ("value", "item", "ambiguous", "local_fn"):
            return segs, hit.kind, hit.globs
        if hit.kind == "use":
            return hit.path.split("::") + segs[1:], "", hit.globs
        return segs, "", hit.globs

    def resolve_local_type(self, fact: RustTypeFact, *, depth: int = 0) -> RustTypeFact:
        """把类型及其类型实参里的块级 `use` 别名展开；块内定义的同名类型标为 `local`。"""
        if depth > sx.MAX_TYPE_DEPTH:
            return RustTypeFact(kind="unknown", ref_depth=fact.ref_depth)
        args = tuple(self.resolve_local_type(a, depth=depth + 1) for a in fact.args)
        if fact.kind != "path":
            return replace(fact, args=args)
        head, sep, rest = fact.path.partition("::")
        if head in PATH_ROOTS:
            return replace(fact, args=args)
        hit = self.lookup(head, values=False)
        if hit.kind in ("item", "ambiguous"):
            return replace(fact, kind="local", args=args)
        if hit.kind == "use":
            return replace(fact, path=f"{hit.path}::{rest}" if sep else hit.path, args=args)
        return replace(fact, args=args, globs=hit.globs)

    def expand_block_use(self, path: str, seen: frozenset[tuple[int, str]]) -> str | None:
        """块内 `use` 路径的首段按外层各块展开；首段是块内条目时返回 None（跨不出块）。"""
        head, sep, rest = path.partition("::")
        if head in ("", "crate", "self", "super", "@use"):
            return path
        for frame in reversed(self.frames):
            if head in frame.items or head in frame.ambiguous:
                return None
            if head in frame.uses and (id(frame), head) not in seen:
                target = frame.uses[head]
                return self.expand_block_use(f"{target}{sep}{rest}", seen | {(id(frame), head)})
        return path

    def enter_block(
        self, node: Any, sink: ExtractSink, *, scope: str | None, module: str, fn_is_test: bool, in_test: bool
    ) -> ScopeFrame:
        """进入代码块：预扫块内全部条目与 `use`（在 Rust 中整个块可见，不受书写先后影响）。"""
        frame = self.push()
        uses = self._collect_block_items(
            frame, node.named_children, sink, scope=scope, module=module, in_test=in_test
        )
        self._finalize_block_uses(frame, uses, sink, fn_is_test)
        return frame

    def _register_nested_fn(
        self, frame: ScopeFrame, siblings: list[Any], idx: int, sink: ExtractSink, *, scope: str, in_test: bool
    ) -> None:
        """登记块内嵌套 `fn` 的唯一 `qualname` 与门控状态，使其在块内先于声明的调用也可见。"""
        ch = siblings[idx]
        if (name_node := ch.child_by_field_name("name")) is None:
            return
        name = sx.ident(name_node, sink.src)
        attrs = sx.read_attributes(siblings, idx, sink.src)
        qual = sink.unique(f"{scope}.{name}")
        frame.fn_meta[(ch.start_byte, ch.end_byte)] = (siblings, idx, qual)
        frame.fns.setdefault(name, []).append(qual)
        is_gated = bool(attrs.cfg) and not (in_test and attrs.cfg == "cfg(test)")
        if is_gated or len(frame.fns[name]) > 1:
            frame.gated_fns.add(name)

    def _collect_block_items(
        self, frame: ScopeFrame, siblings: list[Any], sink: ExtractSink, *,
        scope: str | None, module: str, in_test: bool,
    ) -> list[RustImportFact]:
        """收集块内的局部条目、宏定义、外部块声明与 `use`/`extern crate` 导入。"""
        src = sink.src
        uses: list[RustImportFact] = []
        for idx, ch in enumerate(siblings):
            if ch.type == "function_item" and scope is not None:
                self._register_nested_fn(frame, siblings, idx, sink, scope=scope, in_test=in_test)
            elif ch.type in _BLOCK_ITEMS:
                if (name := ch.child_by_field_name("name")) is not None:
                    frame.items.add(sx.ident(name, src))
            elif ch.type == "macro_definition":
                if (name := ch.child_by_field_name("name")) is not None:
                    frame.macros.add(sx.ident(name, src))
            elif ch.type == "foreign_mod_item":
                body = ch.child_by_field_name("body")
                for decl in body.named_children if body is not None else ():
                    if (name := decl.child_by_field_name("name")) is not None:
                        frame.items.add(sx.ident(name, src))
            elif ch.type in ("use_declaration", "extern_crate_declaration"):
                attrs = sx.read_attributes(siblings, idx, src)
                kw = {
                    "in_module": module, "scope_qualname": scope, "block_local": True,
                    "cfg": attrs.cfg, "is_test": in_test or attrs.is_test,
                }
                if ch.type == "extern_crate_declaration":
                    if (fact := sx.extern_crate_fact(ch, src, **kw)) is not None:
                        sink.imports.append(fact)
                        frame.items.add(fact.alias)
                else:
                    uses.extend(sx.use_facts(ch, src, **kw))
        return uses

    def _finalize_block_uses(
        self, frame: ScopeFrame, uses: list[RustImportFact], sink: ExtractSink, fn_is_test: bool
    ) -> None:
        """把块内 `use` 归类为唯一绑定、歧义绑定或 glob，并按外层块展开其路径首段。"""
        # 测试函数里的 `#[cfg(test)]` 总是成立，其余带 `#[cfg]` 的 `use` 不一定存在。
        gated = [bool(u.cfg) and not (fn_is_test and u.cfg == "cfg(test)") for u in uses]
        for fact, is_gated in zip(uses, gated, strict=True):
            if fact.alias:
                if is_gated or frame.uses.get(fact.alias, fact.module) != fact.module:
                    frame.ambiguous.add(fact.alias)
                frame.uses[fact.alias] = fact.module
        expanded: dict[str, str | None] = {}
        for fact, is_gated in zip(uses, gated, strict=True):
            path = self.expand_block_use(fact.module, frozenset({(id(frame), fact.alias)}))
            clean = path.removeprefix("@use::") if path is not None else None
            if clean is not None:
                sink.imports.append(replace(fact, module=clean))
            if fact.is_glob:
                frame.globs.append("?" if clean is None else f"~{clean}" if is_gated else clean)
            elif fact.alias:
                expanded[fact.alias] = path
        for alias, path in expanded.items():
            if path is None:
                frame.items.add(alias)
                del frame.uses[alias]
            else:
                # 2015 版块级 `use` 从 crate 根起：裸首段加 `@use::` 标记，由解析层在一处解码。
                head = path.partition("::")[0]
                frame.uses[alias] = path if head in (*PATH_ROOTS, "@use") else f"@use::{path}"


class ExprChainReader:
    """从表达式提取接收者表达式链，并把 `let`/`for`/`match` 模式绑定写进 `ScopeStack`。"""

    def __init__(self, src: bytes, scopes: ScopeStack) -> None:
        self.src = src
        self.scopes = scopes

    def append_step(self, expr: RustExprFact | None, step: RustStepFact) -> RustExprFact | None:
        if expr is None or len(expr.steps) >= _MAX_CHAIN_STEPS:
            return None
        return replace(expr, steps=(*expr.steps, step))

    def unwrap_ident_pattern(self, pat: Any | None) -> tuple[str, tuple[RustStepFact, ...]] | None:
        """剥除 `mut`/`ref`/`&` 模式包装，返回绑定的变量名及附加的 `ref`/`deref` 步。"""
        steps: list[RustStepFact] = []
        while pat is not None:
            if pat.type == "mut_pattern" and pat.named_children:
                pat = pat.named_children[-1]
            elif pat.type == "ref_pattern" and pat.named_children:
                steps.append(RustStepFact("ref"))
                pat = pat.named_children[-1]
            elif pat.type == "reference_pattern" and pat.named_children:
                steps.append(RustStepFact("deref"))
                pat = pat.named_children[-1]
            elif pat.type == "identifier":
                return sx.ident(pat, self.src), tuple(steps)
            else:
                return None
        return None

    def read(self, node: Any | None, *, depth: int = 0) -> RustExprFact | None:
        """从表达式提取接收者链；超出步数限制或遇到无法跟踪的表达式返回 None。"""
        while node is not None and node.type == "parenthesized_expression":
            named = sx.named_children(node)
            node = named[0] if named else None
        if node is None or depth > _MAX_CHAIN_STEPS:
            return None
        t = node.type
        if t == "reference_expression":
            return self.append_step(
                self.read(node.child_by_field_name("value"), depth=depth + 1), RustStepFact("ref")
            )
        if t == "unary_expression":
            op = next((c.type for c in node.children if c.type not in ("line_comment", "block_comment")), "")
            if op != "*":
                return None
            named = sx.named_children(node)
            return self.append_step(self.read(named[0], depth=depth + 1) if named else None, RustStepFact("deref"))
        if t in _UNARY_WRAP_STEPS:
            named = sx.named_children(node)
            inner = self.read(named[0], depth=depth + 1) if named else None
            return self.append_step(inner, RustStepFact(_UNARY_WRAP_STEPS[t]))
        if t == "field_expression":
            val, fld = node.child_by_field_name("value"), node.child_by_field_name("field")
            if val is None or fld is None:
                return None
            return self.append_step(self.read(val, depth=depth + 1), RustStepFact("field", sx.ident(fld, self.src)))
        if t == "call_expression":
            return self._read_call(node, depth)
        if t == "struct_expression":
            return self._read_struct(node)
        if t == "type_cast_expression":
            return self._read_cast(node)
        if t in ("self", "identifier", "scoped_identifier"):
            return self._read_value_root(node)
        return None

    def _read_call(self, node: Any, depth: int) -> RustExprFact | None:
        """读取调用表达式起点：方法调用追加 `method` 步；路径调用保留单参包装器的实参链。"""
        fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        while fn is not None and fn.type == "generic_function":
            fn = fn.child_by_field_name("function")
        if fn is None:
            return None
        if fn.type == "field_expression":
            val, fld = fn.child_by_field_name("value"), fn.child_by_field_name("field")
            if val is None or fld is None:
                return None
            return self.append_step(self.read(val, depth=depth + 1), RustStepFact("method", sx.ident(fld, self.src)))
        if fn.type in ("identifier", "scoped_identifier"):
            segs = sx.path_segments(fn, self.src)
            if segs is None:
                return None
            expanded, bound, globs = self.scopes.resolve_path_head(segs, values=(len(segs) == 1))
            if bound:
                return None
            arg_expr: RustExprFact | None = None
            if segs[-1] in _WRAPPER_CALL_NAMES and args is not None:
                arg_nodes = sx.named_children(args)
                if len(arg_nodes) == 1:
                    arg_expr = self.read(arg_nodes[0], depth=depth + 1)
            return RustExprFact(root="call", path="::".join(expanded), globs=globs, arg=arg_expr)
        return None

    def _read_struct(self, node: Any) -> RustExprFact | None:
        name_node = node.child_by_field_name("name")
        segs = sx.path_segments(name_node, self.src) if name_node is not None else None
        if segs is None:
            return None
        expanded, bound, globs = self.scopes.resolve_path_head(segs, values=False)
        return None if bound else RustExprFact(root="struct", path="::".join(expanded), globs=globs)

    def _read_cast(self, node: Any) -> RustExprFact | None:
        type_node = node.child_by_field_name("type")
        if type_node is None:
            return None
        tf = self.scopes.resolve_local_type(sx.type_fact(type_node, self.src, self.scopes.generics))
        return None if tf.kind in ("local", "unknown") else RustExprFact(root="type", type=tf)

    def _read_value_root(self, node: Any) -> RustExprFact | None:
        """读取 `self`、局部/全局标识符或限定路径作为接收者链的起点。"""
        if node.type == "self":
            if self.scopes.in_nested_self():
                return None
            hit = self.scopes.lookup("self", values=True)
            if hit.kind == "value":
                return hit.expr
            return RustExprFact(root="self") if self.scopes.self_type else None
        if node.type == "identifier":
            name = sx.ident(node, self.src)
            hit = self.scopes.lookup(name, values=True)
            if hit.kind == "value":
                return hit.expr
            if hit.kind in ("item", "ambiguous", "local_fn") or name in self.scopes.generics:
                return None
            return RustExprFact(root="value_path", path=hit.path if hit.kind == "use" else name, globs=hit.globs)
        segs = sx.path_segments(node, self.src)
        if segs is None:
            return None
        expanded, bound, globs = self.scopes.resolve_path_head(segs, values=False)
        return None if bound else RustExprFact(root="value_path", path="::".join(expanded), globs=globs)

    def bind_value(self, pattern: Any | None, type_node: Any | None, value_node: Any | None = None) -> None:
        """按写明类型或初值表达式把 `let`/参数模式绑定到当前作用域帧；先读旧值再遮蔽同名绑定。"""
        if pattern is None:
            return
        tf = (
            self.scopes.resolve_local_type(sx.type_fact(type_node, self.src, self.scopes.generics))
            if type_node is not None
            else None
        )
        known_tf = tf is not None and not sx.has_unknown_type(tf)
        val_expr = None if known_tf or value_node is None else self.read(value_node)
        self.scopes.unbind(sx.pattern_names(pattern, self.src))
        if (parsed := self.unwrap_ident_pattern(pattern)) is not None:
            name, post_steps = parsed
            expr = RustExprFact(root="type", type=tf) if known_tf else val_expr
            if expr is None and tf is not None and tf.kind != "unknown":
                expr = RustExprFact(root="type", type=tf)
            for step in post_steps:
                expr = self.append_step(expr, step)
            self.scopes.bind_value(name, expr)
            return
        if val_expr is not None or known_tf:
            scrutinee = RustExprFact(root="type", type=tf) if known_tf else val_expr
            self.bind_pattern_from(pattern, scrutinee)

    def bind_pattern_from(self, pattern: Any | None, value_expr: RustExprFact | None) -> None:
        """从单字段元组变体模式（如 `Some(x)`、`&Ok(ref v)`）推导绑定的接收者链。"""
        if pattern is None:
            return
        self.scopes.unbind(sx.pattern_names(pattern, self.src))
        if value_expr is None:
            return
        cur = pattern
        if cur.type == "match_pattern":
            cond = cur.child_by_field_name("condition")
            inner = [c for c in sx.named_children(cur) if c != cond]
            if len(inner) != 1:
                return
            cur = inner[0]
        pre_steps: list[RustStepFact] = []
        while cur.type == "reference_pattern" and cur.named_children:
            pre_steps.append(RustStepFact("deref"))
            cur = cur.named_children[-1]
        if cur.type != "tuple_struct_pattern":
            return
        type_node = cur.child_by_field_name("type")
        subs = [c for c in sx.named_children(cur) if c != type_node]
        if type_node is None or len(subs) != 1 or (segs := sx.path_segments(type_node, self.src)) is None:
            return
        expanded, bound, globs = self.scopes.resolve_path_head(segs, values=False)
        if bound or (parsed := self.unwrap_ident_pattern(subs[0])) is None:
            return
        name, post_steps = parsed
        expr: RustExprFact | None = value_expr
        for step in (*pre_steps, RustStepFact("pat_unwrap", "::".join(expanded), globs=globs), *post_steps):
            expr = self.append_step(expr, step)
        self.scopes.bind_value(name, expr)

    def bind_for(self, pattern: Any | None, value_node: Any | None) -> None:
        """把 `for pat in iter` 的循环变量绑定为 `iter` 链加 `iter_elem` 步。"""
        if pattern is None:
            return
        val_expr = self.read(value_node) if value_node is not None else None
        self.scopes.unbind(sx.pattern_names(pattern, self.src))
        if val_expr is None or (parsed := self.unwrap_ident_pattern(pattern)) is None:
            return
        name, post_steps = parsed
        expr = self.append_step(val_expr, RustStepFact("iter_elem"))
        for step in post_steps:
            expr = self.append_step(expr, step)
        self.scopes.bind_value(name, expr)

    def macro_receiver(self, root_type: str, root_name: str, fields: tuple[str, ...]) -> RustExprFact | None:
        """根据宏记号树里识别出的 `var.a.b` 字段链构造接收者表达式链。"""
        expr: RustExprFact | None = None
        if root_type == "self" and not self.scopes.in_nested_self():
            hit = self.scopes.lookup("self", values=True)
            expr = hit.expr if hit.kind == "value" else (RustExprFact(root="self") if self.scopes.self_type else None)
        elif root_type == "identifier":
            hit = self.scopes.lookup(root_name, values=True)
            if hit.kind == "value":
                expr = hit.expr
        for fld in fields:
            expr = self.append_step(expr, RustStepFact("field", fld))
        return expr
