"""单个 Rust 函数体或常量初始值的遍历：调用与引用采集、副作用识别、宏记号扫描与显式栈遍历；局部作用域与接收者链委托给 `rust_locals.py`，不处理文件级条目。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from codekeel.extract import rust_syntax as sx
from codekeel.extract.rust_facts import (
    RustCallFact,
    RustExprFact,
    RustSymbolFact,
    RustTypeRefFact,
)
from codekeel.extract.rust_locals import (
    PATH_ROOTS,
    ExprChainReader,
    ExtractSink,
    ScopeFrame,
    ScopeStack,
)

# 这些宏的实参不是会执行的代码，跳过记号扫描和重绑定检查。
NON_CODE_MACROS = frozenset({"quote", "stringify", "concat", "quote_spanned", "parse_quote"})
# 常见断言、输出和日志宏：不会在当前块里重新绑定实参里的局部变量。
_NON_REBIND_MACROS = frozenset(
    {
        "assert", "assert_eq", "assert_ne", "debug_assert", "debug_assert_eq", "debug_assert_ne",
        "print", "println", "eprint", "eprintln", "write", "writeln", "panic", "todo",
        "unimplemented", "unreachable", "dbg", "format", "vec", "matches", "cfg", "compile_error",
        "trace", "debug", "info", "warn", "error", "event", "span",
    }
)
_TURBOFISH_DELTA = {"<": 1, "<<": 2, ">": -1, ">>": -2}

_FS_WRITES = frozenset(
    {
        "write", "create_dir", "create_dir_all", "remove_file", "remove_dir", "remove_dir_all",
        "rename", "copy", "hard_link", "set_permissions",
    }
)
_FILE_WRITE_PATHS = frozenset(
    {f"{root}::fs::{fn}" for root in ("std", "tokio") for fn in _FS_WRITES}
    | {f"{root}::fs::File::{fn}" for root in ("std", "tokio") for fn in ("create", "create_new")}
)
_OPEN_OPTIONS_PATHS = frozenset({"std::fs::OpenOptions::new", "tokio::fs::OpenOptions::new"})
_PROCESS_PATHS = frozenset({"std::process::Command::new", "tokio::process::Command::new"})
_WRITE_OPTION_RE = re.compile(r"\.\s*(?:write|append|create|create_new|truncate)\s*\(\s*true\s*\)")

_SKIP_BODY_NODES = frozenset(
    {
        "use_declaration", "mod_item", "macro_definition", "attribute_item",
        "line_comment", "block_comment", "foreign_mod_item", "extern_crate_declaration",
    }
)
_CONTROL_NODES = frozenset(
    {"let_declaration", "closure_expression", "match_expression", "match_arm", "for_expression",
     "if_expression", "while_expression", "let_condition"}
)


class _CallRecorder:
    """记录单个作用域内的调用、类型/值引用，并跟踪测试深度与标准库副作用。"""

    def __init__(
        self, sink: ExtractSink, scopes: ScopeStack, scope: str | None, module: str, is_test: bool
    ) -> None:
        self.sink = sink
        self.src = sink.src
        self.scopes = scopes
        self.scope = scope
        self.module = module
        self.is_test = is_test
        self.test_depth = 0  # 当前在几层 `#[cfg(test)]` 语句/分支之内
        self.effects: set[str] = set()

    @property
    def in_test(self) -> bool:
        return self.is_test or self.test_depth > 0

    def emit_call(
        self, kind: str, path: str, line: int, *, at: tuple[int, int] = (0, 0), **kw: Any
    ) -> None:
        self.sink.calls.append(
            RustCallFact(self.scope, self.module, kind, path, line, is_test=self.in_test, at=at, **kw)
        )

    def _full_path(self, segs: list[str]) -> str:
        """按块级与模块级 `use` 展开首段，仅用于识别标准库文件/进程副作用。"""
        hit = self.scopes.lookup(segs[0], values=len(segs) == 1)
        if hit.kind in ("value", "item", "ambiguous", "local_fn"):
            return ""
        head = (
            hit.path.removeprefix("@use::")
            if hit.kind == "use"
            else self.sink.module_uses.get((self.module, segs[0]), segs[0])
        )
        return "::".join([head.removeprefix("::"), *segs[1:]])

    def _is_open_options(self, node: Any) -> bool:
        while node is not None and node.type == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is None:
                return False
            if fn.type == "field_expression":
                node = fn.child_by_field_name("value")
                continue
            segs = sx.path_segments(fn, self.src)
            return segs is not None and self._full_path(segs) in _OPEN_OPTIONS_PATHS
        return False

    def check_open_options(self, value_node: Any) -> None:
        """识别 `OpenOptions::new().write(true)...open(..)` 形式的写文件副作用。"""
        if (
            value_node.type == "call_expression"
            and self._is_open_options(value_node)
            and _WRITE_OPTION_RE.search(sx.node_text(value_node, self.src))
        ):
            self.effects.add("file")

    def record_path(
        self, kind: str, segs: list[str], line: int, *,
        at: tuple[int, int] = (0, 0), in_macro: bool, shadowed: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        """记录路径或宏调用，展开块级 `use`、标记遮蔽来源并记录标准库副作用。"""
        full = self._full_path(segs) if kind == "path" else ""
        if full in _FILE_WRITE_PATHS:
            self.effects.add("file")
        elif full in _PROCESS_PATHS:
            self.effects.add("process")
        bound, globs, local_fns = "", (), ()
        if segs[0] == "Self" and self.scopes.in_nested_self():
            bound = "item"
        elif segs[0] in self.scopes.generics:
            bound = "generic"
        elif kind == "macro" and len(segs) == 1 and self.scopes.has_local_macro(segs[0]):
            bound = "item"
        elif segs[0] not in PATH_ROOTS:
            single = len(segs) == 1 and kind == "path"
            if single and segs[0] in shadowed:
                bound = "value"
            else:
                hit = self.scopes.lookup(segs[0], values=single)
                globs, local_fns = hit.globs, hit.local_fns
                if hit.kind in ("value", "item", "ambiguous", "local_fn"):
                    bound = hit.kind
                elif hit.kind == "use":
                    segs = hit.path.split("::") + segs[1:]
        self.emit_call(
            kind, "::".join(segs), line, at=at, bound=bound,
            local_globs=globs, local_fns=local_fns, in_macro=in_macro,
        )

    def record_method(
        self, value_node: Any, name: str, line: int, *,
        at: tuple[int, int], receiver_expr: RustExprFact | None, in_macro: bool,
    ) -> None:
        text = sx.clean_ws(sx.node_text(value_node, self.src))[:60]
        self.emit_call("method", name, line, at=at, receiver=text, receiver_expr=receiver_expr, in_macro=in_macro)

    def record_ref(
        self, path: str, line: int, *, at: tuple[int, int] = (0, 0), ns: str = "type", in_macro: bool = False
    ) -> None:
        """记录非调用位置的类型或值路径引用；跳过泛型、`Self` 与块内局部条目。"""
        head, sep, rest = path.partition("::")
        if head == "Self" or head in self.scopes.generics:
            return
        hit = self.scopes.lookup(head, values=False)
        if hit.kind in ("item", "ambiguous"):
            return
        if hit.kind == "use":
            path = f"{hit.path}{sep}{rest}"
        self.sink.type_refs.append(
            RustTypeRefFact(
                self.scope, self.module, path, line, is_test=self.in_test,
                ns=ns, in_macro=in_macro, local_globs=hit.globs, at=at,
            )
        )

    def record_types(self, node: Any | None, *, min_segs: int = 1) -> None:
        for path, line, at in sx.type_paths(node, self.src, self.scopes.generics):
            if path.count("::") >= min_segs - 1:
                self.record_ref(path, line, at=at)

    def record_bounds(self, node: Any) -> None:
        """泛型参数约束和 `where` 子句；只记两段以上的限定路径。"""
        self.record_types(node.child_by_field_name("type_parameters"), min_segs=2)
        for ch in node.named_children:
            if ch.type == "where_clause":
                self.record_types(ch, min_segs=2)

    def record_value_path(self, node: Any) -> None:
        """不在调用位置的路径：值、模式里的常量与变体、`<T>::X` 的类型部分。"""
        for args in sx.segment_args(node):
            self.record_types(args)
        segs = sx.path_segments(node, self.src)
        if segs is None:
            path = node.child_by_field_name("path")
            if path is not None and path.type == "bracketed_type":
                self.record_types(path, min_segs=2)
        elif len(segs) > 1:
            self.record_ref("::".join(segs), sx.line_of(node), at=sx.pos_of(sx.path_leaf_node(node)), ns="any")

    def record_pattern_paths(self, node: Any | None) -> None:
        stack = [node] if node is not None else []
        while stack:
            cur = stack.pop()
            if cur.type in ("scoped_identifier", "scoped_type_identifier"):
                self.record_value_path(cur)
            else:
                stack.extend(reversed(cur.named_children))


class _MacroScanner:
    """扫描宏调用记号树中的调用、引用与接收者，并处理语句位置宏的局部变量重绑定。"""

    def __init__(self, src: bytes, scopes: ScopeStack, chains: ExprChainReader, recorder: _CallRecorder) -> None:
        self.src = src
        self.scopes = scopes
        self.chains = chains
        self.recorder = recorder

    def scan_invocation(self, node: Any) -> None:
        """记录宏调用本身（`at` 指向不含 `!` 的宏名末段），再扫描可执行宏的记号树。"""
        name = node.child_by_field_name("macro")
        tree = next((c for c in node.named_children if c.type == "token_tree"), None)
        segs = sx.path_segments(name, self.src) if name is not None else None
        if segs is None:
            return
        self.recorder.record_path(
            "macro", segs, sx.line_of(node), at=sx.pos_of(sx.path_leaf_node(name)), in_macro=False
        )
        if tree is not None and segs[-1] not in NON_CODE_MACROS:
            self._scan_token_tree(tree)

    def rebind_locals(self, node: Any) -> None:
        """语句位置的自定义宏（如 `pin!(x);`）可能用 `let x = ...` 遮蔽传进去的局部变量。"""
        name = node.child_by_field_name("macro")
        tree = next((c for c in node.named_children if c.type == "token_tree"), None)
        segs = sx.path_segments(name, self.src) if name is not None else None
        if segs is None or tree is None or segs[-1] in NON_CODE_MACROS:
            return
        local_macro = len(segs) == 1 and self.scopes.has_local_macro(segs[0])
        if not local_macro and segs[-1] in _NON_REBIND_MACROS:
            return
        for toks in sx.token_lists(tree):
            for i, tok in enumerate(toks):
                if tok.type != "identifier":
                    continue
                prev = toks[i - 1].type if i else ""
                nxt = toks[i + 1] if i + 1 < len(toks) else None
                if prev in (".", "::") or (nxt is not None and (nxt.type in (".", "::", "!") or sx.opens_call(nxt))):
                    continue
                ident_name = sx.ident(tok, self.src)
                if self.scopes.lookup(ident_name, values=True).kind == "value":
                    self.scopes.bind_value(ident_name, None)
                else:
                    # 未知语句宏可能展开出同名局部 `fn`/`let`/`use`，后续裸调用须判为歧义。
                    self.scopes.mark_macro_ambiguous(ident_name)

    def _collect_shadowed(self, lists: list[list[Any]]) -> tuple[set[str], set[str]]:
        """宏实参里在非调用位置出现过的名字都可能被宏自己重新绑定，分别收集裸调用与接收者遮蔽集。"""
        bare: set[str] = set()
        passed: set[str] = set()  # 后面接 `.` 的那次就是接收者自己，不遮蔽自身接收者
        for toks in lists:
            in_use = False
            for i, tok in enumerate(toks):
                if tok.type in ("use", ";"):
                    in_use = tok.type == "use"
                if not sx.is_name(tok):
                    continue
                prev = toks[i - 1].type if i else ""
                nxt = toks[i + 1] if i + 1 < len(toks) else None
                if prev in (".", "::"):
                    if not (in_use and prev == "::" and nxt is not None and nxt.type == ";"):
                        continue
                elif prev != "fn" and nxt is not None and (nxt.type in ("::", "!") or sx.opens_call(nxt)):
                    continue
                name = sx.ident(tok, self.src)
                bare.add(name)
                if nxt is None or nxt.type != ".":
                    passed.add(name)
        return bare, passed

    def _read_token_path(self, toks: list[Any], start: int) -> tuple[list[str], int, Any]:
        """从记号流读取一段可能带 `::<..>` turbofish 的路径，返回 `(各段, 下标, 末段名称记号)`。"""
        n = len(toks)
        segs, last_name_tok, i = [sx.ident(toks[start], self.src)], toks[start], start + 1
        while i + 1 < n and toks[i].type == "::":
            nxt = toks[i + 1]
            if sx.is_name(nxt) or nxt.type in ("self", "crate", "super", "primitive_type"):
                segs.append(sx.ident(nxt, self.src))
                last_name_tok = nxt
                i += 2
            elif nxt.type == "<":  # 跳过 turbofish 尖括号，保持末段名指向其前的名称记号
                depth, i = 0, i + 1
                while i < n:
                    depth += _TURBOFISH_DELTA.get(toks[i].type, 0)
                    i += 1
                    if depth <= 0:
                        break
            else:
                break
        return segs, i, last_name_tok

    def _record_macro_method(
        self, toks: list[Any], start: int, method_name: str, line: int, at: tuple[int, int], passed: set[str]
    ) -> None:
        """从 `.method(` 向前倒推纯变量/字段接收者链；若前面接着 `)` 或 `::` 则仅记无接收者方法调用。"""
        j, chain = start - 1, []
        while j >= 1 and toks[j].type == "." and toks[j - 1].type in ("identifier", "self"):
            chain.append(toks[j - 1])
            j -= 2
        if not (chain and not (j >= 0 and toks[j].type in (".", "::"))):
            self.recorder.emit_call("method", method_name, line, at=at, in_macro=True)
            return
        root_tok = chain[-1]
        fields = tuple(sx.ident(c, self.src) for c in reversed(chain[:-1]))
        rname = sx.ident(root_tok, self.src)
        if rname in passed:
            self.recorder.emit_call("method", method_name, line, at=at, receiver=rname, in_macro=True)
            return
        expr = self.chains.macro_receiver(root_tok.type, rname, fields)
        self.recorder.emit_call(
            "method", method_name, line, at=at, receiver=".".join((rname, *fields)),
            receiver_expr=expr, in_macro=True,
        )

    def _scan_token_tree(self, root: Any) -> None:
        """宏实参只有记号：按 `路径 (`、`.名字 (`、`名字 !` 认调用，其余两段以上路径记引用。"""
        lists = sx.token_lists(root)
        bare, passed = self._collect_shadowed(lists)
        for toks in lists:
            i, n = 0, len(toks)
            while i < n:
                if not (sx.is_name(toks[i]) or toks[i].type in ("self", "crate", "super")):
                    i += 1
                    continue
                start = i
                segs, i, last_name_tok = self._read_token_path(toks, start)
                prev = toks[start - 1].type if start else ""
                nxt = toks[i] if i < n else None
                line, at = sx.line_of(toks[i - 1]), sx.pos_of(last_name_tok)
                if prev == "::":  # `::a::b` 是绝对路径；`<T>::a` 之类无法还原
                    before = toks[start - 2] if start > 1 else None
                    if before is not None and (sx.is_name(before) or before.type in (">", ">>")):
                        continue
                    segs.insert(0, "")
                    prev = ""
                if nxt is not None and nxt.type == "!" and i + 1 < n and toks[i + 1].type == "token_tree":
                    self.recorder.record_path("macro", segs, line, at=at, in_macro=True)
                elif prev in ("fn", "struct"):
                    continue
                elif nxt is None or not sx.opens_call(nxt):
                    if len(segs) > 1 and prev != ".":
                        self.recorder.record_ref("::".join(segs), line, at=at, ns="any", in_macro=True)
                elif prev == ".":
                    if len(segs) == 1:
                        self._record_macro_method(toks, start, segs[0], line, at, passed)
                else:
                    self.recorder.record_path("path", segs, line, at=at, in_macro=True, shadowed=bare)


class BodyWalker:
    """遍历一个函数体或常量初始值，按词法作用域驱动调用、引用与接收者链采集。用显式栈避免深链爆递归。"""

    def __init__(
        self, sink: ExtractSink, scope: str | None, module: str, generics: frozenset[str],
        self_type: str, is_test: bool, *, frames: list[ScopeFrame] | None = None,
    ) -> None:
        self.sink = sink
        self.src = sink.src
        self.scope = scope
        self.module = module
        self.scopes = ScopeStack(generics, self_type, frames=frames)
        self.chains = ExprChainReader(self.src, self.scopes)
        self.recorder = _CallRecorder(sink, self.scopes, scope, module, is_test)
        self.macros = _MacroScanner(self.src, self.scopes, self.chains, self.recorder)
        self.match_scrutinees: list[RustExprFact | None] = []
        self.todo: list[tuple[str, Any]] = []

    def bind_params(self, params: Any | None) -> None:
        """绑定函数或闭包参数；同名参数仅能来自不同 `#[cfg]` 分支，清空其推断类型。"""
        if params is None:
            return
        seen: set[str] = set()
        for ch in sx.named_children(params):
            if ch.type in ("self_parameter", "attribute_item"):
                continue
            if ch.type in ("parameter", "closure_parameter"):
                pattern, type_node = ch.child_by_field_name("pattern"), ch.child_by_field_name("type")
                if type_node is not None:
                    self.recorder.record_types(type_node)
                self.chains.bind_value(pattern, type_node)
                names = set(sx.pattern_names(pattern, self.src))
            else:
                names = set(sx.pattern_names(ch, self.src))
                self.scopes.unbind(names)
            self.scopes.unbind(names & seen)
            seen |= names

    def walk(self, root: Any) -> None:
        """显式栈驱动遍历，按求值顺序维护作用域入出栈、模式绑定与测试深度。"""
        self.todo.append(("visit", root))
        while self.todo:
            op, node = self.todo.pop()
            if op == "visit":
                self._visit(node)
            elif op == "pop":
                self.scopes.pop()
            elif op == "push":
                self.scopes.push()
            elif op == "nested_method":
                member, generics = node
                frame = ScopeFrame(barrier=True, nested_self=True)
                frame.items.update(generics, sx.generic_names(member, self.src))
                self.scopes.push(frame)
                self._item_types(member)
                self.bind_params(member.child_by_field_name("parameters"))
                self._then(("visit", member.child_by_field_name("body")), ("pop", None))
            elif op == "bind_pat_from":
                pattern, value_node = node
                self.recorder.record_pattern_paths(pattern)
                self.chains.bind_pattern_from(pattern, self.chains.read(value_node))
            elif op == "bind_for":
                pattern, value_node = node
                self.recorder.record_pattern_paths(pattern)
                self.chains.bind_for(pattern, value_node)
            elif op == "push_match":
                self.match_scrutinees.append(self.chains.read(node))
            elif op == "pop_match":
                self.match_scrutinees.pop()
            elif op == "bind_let":
                self._apply_bind_let(node)
            elif op == "macro_rebind":
                self.macros.rebind_locals(node)
            elif op == "test":
                self.recorder.test_depth += node

    def _apply_bind_let(self, node: Any) -> None:
        pat, type_node = node.child_by_field_name("pattern"), node.child_by_field_name("type")
        self.recorder.record_pattern_paths(pat)
        if type_node is not None:
            self.recorder.record_types(type_node)
        self.chains.bind_value(pat, type_node, node.child_by_field_name("value"))
        if sx.is_cfg_gated(node, self.src):  # 条件绑定不一定执行，类型不可知
            self.scopes.unbind(sx.pattern_names(pat, self.src))

    def _then(self, *ops: tuple[str, Any]) -> None:
        """按给出顺序压栈执行（忽略节点为 None 的空步）。"""
        self.todo.extend(
            reversed([op for op in ops if op[1] is not None or op[0] in ("push", "pop", "push_match", "pop_match")])
        )

    def _children(self, node: Any) -> list[tuple[str, Any]]:
        ops: list[tuple[str, Any]] = []
        for ch, gated in sx.gated_children(node, self.src):
            ops.extend([("test", 1), ("visit", ch), ("test", -1)] if gated else [("visit", ch)])
        return ops

    def _item_types(self, node: Any) -> None:
        """函数体内条目的声明里写到的类型：这些条目没有独立节点，记到外层函数。"""
        outer = self.scopes.generics
        self.scopes.generics = outer | sx.generic_names(node, self.src)
        self.recorder.record_bounds(node)
        for field_name in ("type", "trait", "bounds", "return_type"):
            self.recorder.record_types(node.child_by_field_name(field_name))
        params = node.child_by_field_name("parameters")
        for ch in sx.named_children(params) if params is not None else ():
            if ch.type == "parameter":
                self.recorder.record_types(ch.child_by_field_name("type"))
        body = node.child_by_field_name("body")
        if body is not None and node.type in ("struct_item", "enum_item", "union_item"):
            for ch, gated in sx.gated_children(body, self.src):
                self.recorder.test_depth += gated
                self.recorder.record_types(ch)
                self.recorder.test_depth -= gated
        elif body is not None and node.type in ("impl_item", "trait_item"):
            for ch, gated in sx.gated_children(body, self.src):
                if ch.type != "function_item":  # 有函数体的方法在遍历时处理
                    self.recorder.test_depth += gated
                    self._item_types(ch)
                    self.recorder.test_depth -= gated
        self.scopes.generics = outer

    def _visit_block(self, node: Any) -> None:
        """进入代码块并按语句顺序排程，在语句位置的宏之后追加局部变量重绑定检查。"""
        self.scopes.enter_block(
            node, self.sink, scope=self.scope, module=self.module,
            fn_is_test=self.recorder.is_test, in_test=self.recorder.in_test,
        )
        ops: list[tuple[str, Any]] = []
        for ch, gated in sx.gated_children(node, self.src):
            stmt_macro = ch if ch.type == "macro_invocation" else None
            if stmt_macro is None and ch.type == "expression_statement":
                named = sx.named_children(ch)
                if len(named) == 1 and named[0].type == "macro_invocation":
                    stmt_macro = named[0]
            step = [("visit", ch), ("macro_rebind", stmt_macro)] if stmt_macro is not None else [("visit", ch)]
            ops.extend([("test", 1), *step, ("test", -1)] if gated else step)
        self._then(*ops, ("pop", None))

    def _visit_function(self, node: Any) -> None:
        """块内嵌套函数：有外层节点时走统一的 `extract_function`，否则把调用记到文件上。"""
        meta = self.scopes.current.fn_meta.get((node.start_byte, node.end_byte))
        if meta is None:  # `const _` 等无外层节点时，调用仍记到文件上
            frame = self.scopes.push(ScopeFrame(barrier=True))
            frame.items.update(sx.generic_names(node, self.src))
            self._item_types(node)
            self.bind_params(node.child_by_field_name("parameters"))
            self._then(("visit", node.child_by_field_name("body")), ("pop", None))
            return
        siblings, idx, qual = meta
        extract_function(
            self.sink, siblings, idx, self.module, self.recorder.in_test,
            qual=qual, outer_frames=self.scopes.frames,
        )

    def _visit_control(self, node: Any) -> None:
        """处理带局部绑定的控制流节点（`let`/闭包/`match`/`for`/`if`/`while`），保持求值顺序。"""
        t = node.type
        if t == "let_declaration":
            self._then(
                ("visit", node.child_by_field_name("value")),
                ("visit", node.child_by_field_name("alternative")),
                ("bind_let", node),
            )
        elif t == "closure_expression":
            self.scopes.push()
            self.recorder.record_types(node.child_by_field_name("return_type"))
            self.bind_params(node.child_by_field_name("parameters"))
            self._then(("visit", node.child_by_field_name("body")), ("pop", None))
        elif t == "match_expression":
            scrutinee = node.child_by_field_name("value")
            self._then(
                ("visit", scrutinee), ("push_match", scrutinee),
                ("visit", node.child_by_field_name("body")), ("pop_match", None),
            )
        elif t == "match_arm":
            scrutinee_expr = self.match_scrutinees[-1] if self.match_scrutinees else None
            self.scopes.push()
            pattern = node.child_by_field_name("pattern")
            guard = pattern.child_by_field_name("condition") if pattern is not None else None
            gated = int(any(sx.is_test_attr(c, self.src) for c in node.named_children))
            self.recorder.test_depth += gated
            self.recorder.record_pattern_paths(pattern)
            self.recorder.test_depth -= gated
            self.chains.bind_pattern_from(pattern, scrutinee_expr)
            self._then(
                ("test", gated), ("visit", guard), ("visit", node.child_by_field_name("value")),
                ("test", -gated), ("pop", None),
            )
        elif t == "for_expression":
            val = node.child_by_field_name("value")
            self._then(
                ("visit", val), ("push", None), ("bind_for", (node.child_by_field_name("pattern"), val)),
                ("visit", node.child_by_field_name("body")), ("pop", None),
            )
        elif t == "if_expression":
            self._then(
                ("push", None), ("visit", node.child_by_field_name("condition")),
                ("visit", node.child_by_field_name("consequence")), ("pop", None),
                ("visit", node.child_by_field_name("alternative")),
            )
        elif t == "while_expression":
            self._then(
                ("push", None), ("visit", node.child_by_field_name("condition")),
                ("visit", node.child_by_field_name("body")), ("pop", None),
            )
        elif t == "let_condition":
            val = node.child_by_field_name("value")
            self._then(("visit", val), ("bind_pat_from", (node.child_by_field_name("pattern"), val)))

    def _visit_call(self, node: Any) -> None:
        """拆解普通调用表达式（方法、路径或动态），记录 turbofish 类型实参与被调名称位置。"""
        fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        if fn is None:
            return
        turbofish = None
        while fn.type == "generic_function":
            turbofish = fn.child_by_field_name("type_arguments")
            fn = fn.child_by_field_name("function")
        if turbofish is not None:
            self.recorder.record_types(turbofish)
        if fn.type == "scoped_identifier" and sx.path_segments(fn, self.src) is not None:
            for type_args in sx.segment_args(fn):  # 认不出路径的那种由 `record_value_path` 记
                self.recorder.record_types(type_args)
        line = sx.line_of(node)
        follow: list[tuple[str, Any]] = [("visit", args)]
        if fn.type == "field_expression":
            value, name = fn.child_by_field_name("value"), fn.child_by_field_name("field")
            if value is None or name is None:
                return
            self.recorder.record_method(
                value, sx.ident(name, self.src), sx.line_of(name),
                at=sx.pos_of(name), receiver_expr=self.chains.read(value), in_macro=False,
            )
            self.recorder.check_open_options(value)
            follow.insert(0, ("visit", value))
        elif fn.type in ("identifier", "scoped_identifier"):
            segs = sx.path_segments(fn, self.src)
            if segs is None:
                self.recorder.record_value_path(fn)
                self.recorder.emit_call(
                    "dynamic", sx.clean_ws(sx.node_text(fn, self.src))[:80], line, at=sx.pos_of(sx.path_leaf_node(fn))
                )
            else:
                leaf = sx.path_leaf_node(fn) or fn
                self.recorder.record_path("path", segs, sx.line_of(leaf), at=sx.pos_of(leaf), in_macro=False)
        else:
            self.recorder.emit_call("dynamic", sx.clean_ws(sx.node_text(fn, self.src))[:80], line)
            follow.insert(0, ("visit", fn))
        self._then(*follow)

    def _visit(self, node: Any) -> None:
        """按语法节点类型分派遍历逻辑，保持求值先后与作用域边界一致。"""
        t = node.type
        if t == "block":
            self._visit_block(node)
        elif t == "function_item":
            self._visit_function(node)
        elif t in ("impl_item", "trait_item"):  # 函数体内的实现没有节点，其中的调用记到外层函数
            self._item_types(node)
            body, generics = node.child_by_field_name("body"), sx.generic_names(node, self.src)
            for member in body.named_children if body is not None else ():
                if member.type == "function_item":
                    self.todo.append(("nested_method", (member, generics)))
        elif t in ("struct_item", "enum_item", "union_item", "type_item"):
            self._item_types(node)
        elif t in _SKIP_BODY_NODES:
            return
        elif t in ("const_item", "static_item"):  # 函数体内的常量：初值里的调用记到外层函数
            self._item_types(node)
            self._then(("visit", node.child_by_field_name("value")))
        elif t in _CONTROL_NODES:
            self._visit_control(node)
        elif t == "macro_invocation":
            self.macros.scan_invocation(node)
        elif t == "call_expression":
            self._visit_call(node)
        elif t == "scoped_identifier":
            self.recorder.record_value_path(node)
        elif t == "scoped_type_identifier":
            self.recorder.record_types(node)
        else:
            if t == "struct_expression":
                self.recorder.record_types(node.child_by_field_name("name"))
            elif t == "type_cast_expression":
                self.recorder.record_types(node.child_by_field_name("type"))
            self._then(*self._children(node))


@dataclass(frozen=True)
class MemberContext:
    """`impl` 或 `trait` 块传给其成员的上下文；各字段的默认值对应不在块里的条目。"""

    prefix: str = ""
    generics: frozenset[str] = frozenset()
    owner_facts: dict[str, Any] = field(default_factory=dict)  # 原样写进成员符号的 `owner*` 等字段
    fn_public: int | None = None  # 方法是否公开由所在的块决定时的取值
    cfg: str = ""


NOT_A_MEMBER = MemberContext()


def extract_function(
    sink: ExtractSink, siblings: list[Any], idx: int, module: str, is_test: bool,
    member: MemberContext = NOT_A_MEMBER, *,
    qual: str | None = None, outer_frames: list[ScopeFrame] | None = None,
) -> None:
    """提取一条顶层函数、方法或块内嵌套函数，共用同一条签名解析、体遍历与符号写入路径。

    嵌套函数由外层先定好 `qual`，并传入外层的作用域帧。
    """
    src, node = sink.src, siblings[idx]
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    name = sx.ident(name_node, src)
    base, _ = sx.item_meta(siblings, idx, src, module, is_test, cfg_prefix=sink.cfg)
    if member.fn_public is not None:
        base["is_public"] = member.fn_public
    base["cfg"] = f"{member.cfg} {base['cfg']}".strip()
    if qual is None:
        prefix = member.prefix or module
        qual = sink.unique(f"{prefix}.{name}" if prefix else name)
    fn_generics = member.generics | sx.generic_names(node, src)
    params, body = node.child_by_field_name("parameters"), node.child_by_field_name("body")
    if outer_frames is not None:
        outer_frames.append(ScopeFrame(barrier=True))
    try:
        walker = BodyWalker(
            sink, qual, module, fn_generics, member.owner_facts.get("owner", ""), base["is_test"],
            frames=outer_frames,
        )
        slot = len(sink.symbols)
        sink.symbols.append(None)  # type: ignore[arg-type]
        param_names: list[str] = []
        for ch in sx.named_children(params) if params is not None else ():
            if ch.type == "parameter":
                param_names.extend(sx.pattern_names(ch.child_by_field_name("pattern"), src))
                walker.recorder.record_types(ch.child_by_field_name("type"))
        ret = node.child_by_field_name("return_type")
        ret_fact = sx.type_fact(ret, src, fn_generics) if ret is not None else None
        if ret is not None:
            walker.recorder.record_types(ret)
        walker.recorder.record_bounds(node)
        walker.bind_params(params)
        if body is not None:
            walker.walk(body)
        sink.symbols[slot] = RustSymbolFact(
            qualname=qual, name=name, kind="method" if member.owner_facts else "function",
            signature=sx.item_signature(node, src), params=tuple(param_names),
            self_form=sx.self_form(params, src), detected_effects=tuple(sorted(walker.recorder.effects)),
            return_type=ret_fact, is_async=sx.is_async(node), block_local=outer_frames is not None,
            at=sx.pos_of(name_node), **base, **member.owner_facts,
        )
    finally:
        if outer_frames is not None:
            outer_frames.pop()
