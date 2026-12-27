"""Pure tree-sitter Rust AST extractor: file-level items, parser setup and public entry points.

单个文件内能确定的事都在这里定下来（条目符号、`use` 树、`mod`/`impl` 与 `cfg_if!`）；函数体内部遍历
委托给 `rust_body.py`，无状态节点读取委托给 `rust_syntax.py`，跨文件解析留给 `resolve/rust.py`。

符号的 `qualname` 同时是节点编号里 `::` 后面的部分：
- 内联模块用点号串接：`tests.helper`；
- 固有方法是 `Type.method`（`impl .. for &T` 里的类型写作 `&T`），trait 实现的方法一律写成 `Type.<Trait>.method`
  （`Trait` 去掉路径前缀、保留泛型实参，如 `Type.<From<Error>>.from`），因此同名方法不会撞号；
- `macro_rules!` 写成 `name!`；
- 仍然重名（如 `#[cfg]` 的两份定义）时按出现顺序加 `#2`、`#3`。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from codekeel.extract import rust_syntax as sx
from codekeel.extract.rust_body import (
    NON_CODE_MACROS,
    NOT_A_MEMBER,
    BodyWalker,
    MemberContext,
    extract_function,
)
from codekeel.extract.rust_facts import (
    RUST_FACTS_VERSION,
    RustCallFact,
    RustExprFact,
    RustFileFacts,
    RustImplFact,
    RustImportFact,
    RustModFact,
    RustStepFact,
    RustSymbolFact,
    RustTypeFact,
    RustTypeRefFact,
)
from codekeel.extract.rust_locals import ExtractSink

__all__ = [
    "HAS_TREE_SITTER_RUST",
    "RUST_FACTS_VERSION",
    "RustCallFact",
    "RustExprFact",
    "RustFileFacts",
    "RustImplFact",
    "RustImportFact",
    "RustModFact",
    "RustStepFact",
    "RustSymbolFact",
    "RustTypeFact",
    "RustTypeRefFact",
    "extract_rust_file",
    "extract_rust_source",
]

try:
    import tree_sitter as _ts
    import tree_sitter_rust as _ts_rust

    HAS_TREE_SITTER_RUST = True
except ImportError:  # pragma: no cover - optional dependency [rust]
    _ts = None  # type: ignore[assignment]
    _ts_rust = None  # type: ignore[assignment]
    HAS_TREE_SITTER_RUST = False

_PARSER: Any = None

_TYPE_ITEMS = frozenset({"struct_item", "enum_item", "union_item", "type_item", "trait_item"})
_TYPE_ITEM_KINDS = {"struct_item": "class", "union_item": "class", "trait_item": "port"}
_NOT_TEST_CFG_RE = re.compile(r"cfg\s*\(\s*not\s*\(\s*test\s*\)\s*\)")


def _get_parser() -> Any:
    """惰性初始化并复用单进程 tree-sitter Rust 解析器。"""
    global _PARSER
    if not HAS_TREE_SITTER_RUST:
        raise RuntimeError(
            "tree-sitter and tree-sitter-rust are not installed; install with `pip install 'codekeel[rust]'`"
        )
    if _PARSER is None:
        _PARSER = _ts.Parser(_ts.Language(_ts_rust.language()))
    return _PARSER


def _has_real_bounds(bounds: Any | None) -> bool:
    """约束列表里是否含除 `?Sized` 外的实质约束（`?Sized` 是放宽约束，不算受限）。"""
    return bounds is not None and any(ch.type != "removed_trait_bound" for ch in sx.named_children(bounds))


def _has_impl_bounds(node: Any) -> bool:
    """`impl` 头部的行内约束或 `where` 子句是否对类型/生命周期参数施加了实质约束。"""
    params = node.child_by_field_name("type_parameters")
    if params is not None and any(
        _has_real_bounds(ch.child_by_field_name("bounds")) for ch in sx.named_children(params)
    ):
        return True
    return any(
        clause.type == "where_clause"
        and any(_has_real_bounds(pred.child_by_field_name("bounds")) for pred in sx.named_children(clause))
        for clause in sx.named_children(node)
    )


def _has_restricted_lifetimes(type_node: Any, src: bytes) -> bool:
    """`impl` 自身类型里写了 `'static` 或重复出现同一具名生命周期（如 `Foo<'a, 'a>`、`&'a Foo<'a>`）。"""
    seen: set[str] = set()
    stack = [type_node]
    while stack:
        cur = stack.pop()
        if cur.type == "lifetime":
            name = sx.node_text(cur, src).strip()
            if name == "'static" or (name != "'_" and name in seen):
                return True
            if name != "'_":
                seen.add(name)
        else:
            stack.extend(cur.named_children)
    return False


def _parse_impl_owner(
    type_node: Any, generics: frozenset[str], src: bytes
) -> tuple[str, str, str, bool, bool, int] | None:
    """拆解 `impl` 块的自身类型，返回 `(owner, form, label, arg_restricted, by_ref, arg_count)`。"""
    arg_restricted, inner, by_ref, arg_count = False, type_node, False, 0
    while inner is not None:
        if inner.type == "reference_type":
            inner, by_ref = inner.child_by_field_name("type"), True
        elif (
            inner.type == "tuple_type"
            and len(named := sx.named_children(inner)) == 1
            and not any(c.type == "," for c in inner.children)
        ):
            inner = named[0]
        else:
            break
    if inner is None:
        return None
    if inner.type == "generic_type":
        if (args := inner.child_by_field_name("type_arguments")) is not None:
            # 具体实参、重复参数（`P<X, X>`）或嵌套包装（`F<&'a X>`、`F<Vec<X>>`）都算受限。
            non_lt = [a for a in sx.named_children(args) if a.type != "lifetime"]
            arg_count = len(non_lt)
            params = [
                sx.ident(a, src) if a.type in ("type_identifier", "identifier") else ""
                for a in non_lt
            ]
            arg_restricted = len(set(params)) < len(params) or any(p not in generics for p in params)
        inner = inner.child_by_field_name("type") or inner
    segs = sx.path_segments(inner, src) if inner.type in ("type_identifier", "scoped_type_identifier") else None
    if segs is None:
        owner = "".join(sx.node_text(type_node, src).split()).replace("::", ".")
        return owner, "other", owner, arg_restricted, by_ref, arg_count
    owner = "::".join(segs)
    form = "blanket" if len(segs) == 1 and segs[0] in generics else "path"
    label = segs[-1]
    if by_ref and form == "path":
        form, label = "ref", f"&{label}"
    return owner, form, label, arg_restricted, by_ref, arg_count


class _RustExtractor:
    """遍历单个 Rust 文件的顶层与模块级条目，把函数体委托给 `rust_body`。"""

    def __init__(self, src: bytes) -> None:
        self.src = src
        self.sink = ExtractSink(src)
        self.mods: list[RustModFact] = []
        self.impls: list[RustImplFact] = []
        self.macro_names: set[tuple[str, str]] = set()

    def walk_items(self, node: Any, module: str, is_test: bool) -> None:
        """先收本模块全部 `use`（供函数体识别标准库副作用），再逐条提取模块内条目。"""
        siblings = node.named_children
        for idx, ch in enumerate(siblings):
            if ch.type == "use_declaration":
                attrs = sx.read_attributes(siblings, idx, self.src)
                for fact in sx.use_facts(
                    ch, self.src, in_module=module, visibility=sx.visibility(ch, self.src),
                    cfg=f"{self.sink.cfg} {attrs.cfg}".strip(), is_test=is_test or attrs.is_test,
                ):
                    self.sink.imports.append(fact)
                    if fact.alias:
                        self.sink.module_uses[(module, fact.alias)] = fact.module
        for idx, ch in enumerate(siblings):
            t = ch.type
            if t == "mod_item":
                self._mod(siblings, idx, module, is_test)
            elif t == "extern_crate_declaration":
                attrs = sx.read_attributes(siblings, idx, self.src)
                fact = sx.extern_crate_fact(
                    ch, self.src, in_module=module, visibility=sx.visibility(ch, self.src),
                    cfg=f"{self.sink.cfg} {attrs.cfg}".strip(), is_test=is_test or attrs.is_test,
                )
                if fact is not None:
                    self.sink.imports.append(fact)
            elif t in ("macro_invocation", "expression_statement"):
                self._item_macro(siblings, idx, module, is_test)
            elif t in _TYPE_ITEMS:
                self._type_item(siblings, idx, module, is_test)
            elif t in ("function_item", "function_signature_item"):
                extract_function(self.sink, siblings, idx, module, is_test)
            elif t in ("const_item", "static_item"):
                self._const(siblings, idx, module, is_test)
            elif t == "impl_item":
                self._impl(siblings, idx, module, is_test)
            elif t == "macro_definition":
                self._macro_rules(siblings, idx, module, is_test)
            elif t == "foreign_mod_item" and (body := ch.child_by_field_name("body")) is not None:
                self.walk_items(body, module, is_test)

    def _item_macro(
        self, siblings: list[Any], idx: int, module: str, is_test: bool, ctx: MemberContext | None = None
    ) -> None:
        """模块或 `impl` 里直接写的宏调用：里面的调用记到文件上；`cfg_if!` 分支按普通条目读。"""
        node = siblings[idx]
        if node.type == "expression_statement":
            node = next(iter(node.named_children), node)
        if node.type != "macro_invocation":
            return
        name = node.child_by_field_name("macro")
        tree = next((c for c in node.named_children if c.type == "token_tree"), None)
        segs = sx.path_segments(name, self.src) if name is not None else None
        if segs is None or tree is None:
            return
        is_test = is_test or sx.read_attributes(siblings, idx, self.src).is_test
        if segs[-1] == "cfg_if":
            self._cfg_if(tree, module, is_test, ctx)
            return
        generics = ctx.generics if ctx is not None else frozenset()
        BodyWalker(self.sink, None, module, generics, "", is_test).walk(node)
        if ctx is not None or segs[-1] in NON_CODE_MACROS:
            return
        if segs[-1] == "include":
            self.macro_names.add((module, "*"))
        self.macro_names.update(
            (module, sx.ident(t, self.src)) for toks in sx.token_lists(tree) for t in toks if sx.is_name(t)
        )

    def _cfg_if(self, tree: Any, module: str, is_test: bool, ctx: MemberContext | None = None) -> None:
        """`if #[cfg(a)] { .. } else { .. }`：把分支以外的字节按字节抹成空格后重解析，保持原文件行列号不变。"""
        blank = re.sub(rb"[^\n]", b" ", self.src)
        cond, arms = "", []
        for tok in tree.children:
            if tok.type != "token_tree":
                continue
            if tok.children[0].type == "[":
                cond = sx.clean_ws(sx.node_text(tok, self.src))[1:-1].strip()
            elif tok.children[0].type == "{":
                arms.append((cond, tok))
                cond = ""
        # 仅认 `if #[cfg(not(test))] { A } else { B }`（B 为测试代码）和 `if #[cfg(test)] { A } else { B }`（B 为生产代码）。
        else_is_test = len(arms) == 2 and not arms[1][0] and bool(_NOT_TEST_CFG_RE.fullmatch(arms[0][0]))
        for idx, (cond, tok) in enumerate(arms):
            start, end = tok.start_byte + 1, tok.end_byte - 1
            root = _get_parser().parse(blank[:start] + self.src[start:end] + blank[end:]).root_node
            outer, self.sink.cfg = self.sink.cfg, f"{self.sink.cfg} {cond or 'cfg_if(else)'}".strip()
            arm_test = is_test or sx.is_test_cfg(cond) or (idx == 1 and else_is_test)
            if ctx is not None:
                self._members(root, module, arm_test, ctx)
            else:
                self.walk_items(root, module, arm_test)
            self.sink.cfg = outer

    def _mod(self, siblings: list[Any], idx: int, module: str, is_test: bool) -> None:
        """提取 `mod` 声明，内联模块递归遍历其条目并为其分配唯一子模块路径。"""
        node = siblings[idx]
        if (name_node := node.child_by_field_name("name")) is None:
            return
        name = sx.ident(name_node, self.src)
        attrs = sx.read_attributes(siblings, idx, self.src)
        body = node.child_by_field_name("body")
        qual, inner_cfg_text, inner_test = "", "", False
        if body is not None:
            # 同名内联模块（`#[cfg]` 的两份）要分开：后一份记为 `name#2`。
            qual = self.sink.unique(f"mod:{module}.{name}" if module else f"mod:{name}")[4:]
            inner_cfg_text, inner_test = sx.inner_cfg(body.named_children, self.src)
        is_test = is_test or attrs.is_test or inner_test
        self.mods.append(
            RustModFact(
                name=name, in_module=module, inline=body is not None, line=sx.line_of(node),
                path_attr=attrs.path, cfg_paths=tuple(attrs.cfg_paths),
                cfg=" ".join(filter(None, (self.sink.cfg, attrs.cfg, inner_cfg_text))),
                visibility=sx.visibility(node, self.src), qual=qual, is_test=is_test, macro_use=attrs.macro_use,
            )
        )
        if body is not None:
            outer, self.sink.cfg = self.sink.cfg, ""  # 分支条件记在模块上即可
            self.walk_items(body, qual, is_test)
            self.sink.cfg = outer

    def _type_item_details(
        self, node: Any, generics: frozenset[str]
    ) -> tuple[dict[str, RustTypeFact], list[str], list[str], tuple[str, ...], list[tuple[Any, bool]]]:
        """按 struct/enum/type/trait 类别收集字段类型、变体、父 trait、别名目标与待记引用的类型节点。"""
        t, body = node.type, node.child_by_field_name("body")
        fields: dict[str, RustTypeFact] = {}
        variants: list[str] = []
        bases: list[str] = []
        type_params = sx.type_param_list(node, self.src) if t != "trait_item" else ()
        type_nodes: list[tuple[Any, bool]] = []
        if t in ("struct_item", "union_item") and body is not None:
            # 元组结构体任一字段带 `#[cfg]` 时，后续下标都会偏移，全部字段位置不可知。
            cfg_tuple = body.type == "ordered_field_declaration_list" and any(
                sx.has_cfg_attr(ch, self.src) for ch in sx.named_children(body)
            )
            twins: set[str] = set()  # `#[cfg]` 写了两份的具名字段类型不可知
            position = 0
            for ch, gated in sx.gated_children(body, self.src):
                if ch.type == "field_declaration":
                    fname, ftype = ch.child_by_field_name("name"), ch.child_by_field_name("type")
                    if fname is not None:
                        key = sx.ident(fname, self.src)
                        if key in fields:
                            twins.add(key)
                        fields[key] = sx.type_fact(ftype, self.src, generics)
                    type_nodes.append((ftype, gated))
                elif ch.type != "visibility_modifier":
                    if not cfg_tuple:
                        fields[str(position)] = sx.type_fact(ch, self.src, generics)
                    type_nodes.append((ch, gated))
                    position += 1
            for key in twins:
                del fields[key]
        elif t == "enum_item" and body is not None:
            for ch, gated in sx.gated_children(body, self.src):
                if ch.type == "enum_variant":
                    if (vname := ch.child_by_field_name("name")) is not None:
                        variants.append(sx.ident(vname, self.src))
                    type_nodes.append((ch.child_by_field_name("body"), gated))
        elif t == "type_item":
            target = node.child_by_field_name("type")
            type_nodes.append((target, False))
            if target is not None:
                fields["="] = sx.type_fact(target, self.src, generics)
        elif t == "trait_item" and (bounds := node.child_by_field_name("bounds")) is not None:
            bases = [p for p, _ in sx.type_paths_of_bounds(bounds, self.src, generics)]
        return fields, variants, bases, type_params, type_nodes

    def _type_item(self, siblings: list[Any], idx: int, module: str, is_test: bool) -> None:
        """提取 struct/enum/union/type/trait 符号并记录其约束与字段/变体里的类型引用。"""
        node = siblings[idx]
        if (name_node := node.child_by_field_name("name")) is None:
            return
        name, t = sx.ident(name_node, self.src), node.type
        base, attrs = sx.item_meta(siblings, idx, self.src, module, is_test, cfg_prefix=self.sink.cfg)
        derives = tuple(attrs.derives) if t in ("struct_item", "enum_item", "union_item") else ()
        qual = self.sink.unique(f"{module}.{name}" if module else name)
        generics = sx.generic_names(node, self.src)
        fields, variants, bases, type_params, type_nodes = self._type_item_details(node, generics)
        walker = BodyWalker(self.sink, qual, module, generics, "", base["is_test"])
        walker.recorder.record_bounds(node)
        if t == "trait_item":
            walker.recorder.record_types(node.child_by_field_name("bounds"), min_segs=2)
        for type_node, gated in type_nodes:
            walker.recorder.test_depth = int(gated)
            walker.recorder.record_types(type_node)
        signature = f"{base['visibility']} {t.removesuffix('_item')} {name}".strip()
        self.sink.symbols.append(
            RustSymbolFact(
                qualname=qual, name=name, kind=_TYPE_ITEM_KINDS.get(t, "type"), signature=signature,
                field_types=fields, variants=tuple(variants), bases=tuple(bases),
                derives=derives, type_params=type_params, at=sx.pos_of(name_node), **base,
            )
        )
        if t == "trait_item" and (body := node.child_by_field_name("body")) is not None:
            ctx = MemberContext(
                prefix=qual, generics=generics | {"Self"}, fn_public=base["is_public"], cfg=base["cfg"],
                owner_facts={
                    "owner": name, "owner_kind": "trait", "owner_trait": "",
                    "trait_has_args": False, "restricted_impl": False, "owner_arg_count": -1,
                    "owner_form": "path", "owner_bounds": (),
                },
            )
            self._members(body, module, base["is_test"], ctx)

    def _impl(self, siblings: list[Any], idx: int, module: str, is_test: bool) -> None:
        """提取 `impl` 块的头信息、约束引用及其内部方法/关联常量。"""
        node = siblings[idx]
        type_node, body = node.child_by_field_name("type"), node.child_by_field_name("body")
        if type_node is None:
            return
        attrs = sx.read_attributes(siblings, idx, self.src)
        generics = sx.generic_names(node, self.src)
        trait_node = node.child_by_field_name("trait")
        trait, trait_label, trait_has_args = "", "", False
        if trait_node is not None:
            bare = trait_node
            if bare.type == "generic_type":
                trait_has_args = True
                bare = bare.child_by_field_name("type") or bare
            segs = sx.path_segments(bare, self.src)
            trait = "::".join(segs) if segs else ""
            trait_label = re.sub(
                r"(?:[A-Za-z_][A-Za-z0-9_]*)?::", "", "".join(sx.node_text(trait_node, self.src).split())
            )
        if (parsed := _parse_impl_owner(type_node, generics, self.src)) is None:
            return
        owner, form, label, arg_restricted, by_ref, arg_count = parsed
        has_bounds = _has_impl_bounds(node)
        restricted = arg_restricted or has_bounds or _has_restricted_lifetimes(type_node, self.src)
        impl_test = is_test or attrs.is_test
        self.impls.append(
            RustImplFact(owner, trait, sx.line_of(node), module, form, impl_test, by_ref, has_bounds)
        )
        bounds = sx.param_bounds(node, owner, self.src, generics) if form == "blanket" else ()
        header = BodyWalker(self.sink, None, module, generics, "", impl_test)
        header.recorder.record_bounds(node)
        header.recorder.record_types(trait_node, min_segs=2)
        header.recorder.record_types(type_node, min_segs=2)
        if body is None:
            return
        prefix = f"{module}.{label}" if module else label
        if trait_node is not None:
            prefix = f"{prefix}.<{trait_label}>"
        ctx = MemberContext(
            prefix=prefix, generics=generics, fn_public=None if trait_node is None else 1,
            cfg=f"{self.sink.cfg} {attrs.cfg}".strip(),
            owner_facts={
                "owner": owner, "owner_kind": "impl",
                "owner_trait": trait if trait or trait_node is None else "?",
                "trait_has_args": trait_has_args, "restricted_impl": restricted,
                "owner_arg_count": arg_count, "owner_form": form, "owner_bounds": bounds,
            },
        )
        self._members(body, module, impl_test, ctx)

    def _members(self, body: Any, module: str, is_test: bool, ctx: MemberContext) -> None:
        """提取 `impl` 或 `trait` 块内的成员（方法、关联常量、关联类型与条目宏）。"""
        siblings = body.named_children
        for idx, ch in enumerate(siblings):
            if ch.type in ("function_item", "function_signature_item"):
                extract_function(self.sink, siblings, idx, module, is_test, ctx)
            elif ch.type in ("const_item", "static_item"):
                self._const(siblings, idx, module, is_test, ctx)
            elif ch.type in ("type_item", "associated_type"):
                gated = is_test or sx.read_attributes(siblings, idx, self.src).is_test
                walker = BodyWalker(self.sink, None, module, ctx.generics, "", gated)
                walker.recorder.record_types(ch.child_by_field_name("type"), min_segs=2)
                walker.recorder.record_types(ch.child_by_field_name("bounds"), min_segs=2)
            elif ch.type in ("macro_invocation", "expression_statement"):
                self._item_macro(siblings, idx, module, is_test, ctx)

    def _const(
        self, siblings: list[Any], idx: int, module: str, is_test: bool, member: MemberContext = NOT_A_MEMBER
    ) -> None:
        """提取 `const`/`static` 符号及其初值表达式里的调用与类型引用；`const _` 记到文件上。"""
        node = siblings[idx]
        if (name_node := node.child_by_field_name("name")) is None:
            return
        name = sx.ident(name_node, self.src)
        base, _ = sx.item_meta(siblings, idx, self.src, module, is_test, cfg_prefix=self.sink.cfg)
        base["cfg"] = f"{member.cfg} {base['cfg']}".strip()
        prefix = member.prefix or module
        qual = None if name == "_" else self.sink.unique(f"{prefix}.{name}" if prefix else name)
        owner = member.owner_facts.get("owner", "")
        walker = BodyWalker(self.sink, qual, module, member.generics, owner, base["is_test"])
        type_node = node.child_by_field_name("type")
        ret_fact = sx.type_fact(type_node, self.src, member.generics) if type_node is not None else None
        if type_node is not None:
            walker.recorder.record_types(type_node)
        if (value := node.child_by_field_name("value")) is not None:
            walker.walk(value)
        if qual is None:
            return
        self.sink.symbols.append(
            RustSymbolFact(
                qualname=qual, name=name, kind="const", signature=sx.item_signature(node, self.src),
                return_type=ret_fact, at=sx.pos_of(name_node), **base, **member.owner_facts,
            )
        )

    def _macro_rules(self, siblings: list[Any], idx: int, module: str, is_test: bool) -> None:
        """提取 `macro_rules!` 声明；带 `#[macro_export]` 时视为公开符号。"""
        node = siblings[idx]
        if (name_node := node.child_by_field_name("name")) is None:
            return
        name = sx.ident(name_node, self.src)
        base, attrs = sx.item_meta(siblings, idx, self.src, module, is_test, cfg_prefix=self.sink.cfg)
        if attrs.macro_export:
            base["visibility"], base["is_public"] = "pub", 1
        self.sink.symbols.append(
            RustSymbolFact(
                qualname=self.sink.unique(f"{module}.{name}!" if module else f"{name}!"),
                name=name, kind="macro", signature=f"macro_rules! {name}", at=sx.pos_of(name_node), **base,
            )
        )


def extract_rust_source(source: str, rel_path: str, sha: str) -> RustFileFacts:
    """提取一份 Rust 源码字符串的全部单文件事实；遇到语法错误也不抛异常。"""
    source = source.removeprefix("\ufeff")  # 去掉开头的 UTF-8 BOM，避免首行列号偏移 3 字节
    line_count = source.count("\n") + 1
    if not HAS_TREE_SITTER_RUST:
        return RustFileFacts(
            path=rel_path, sha=sha,
            parse_error="tree-sitter-rust not installed (install codekeel[rust])", line_count=line_count,
        )
    src = source.encode("utf-8")
    root = _get_parser().parse(src).root_node
    extractor = _RustExtractor(src)
    cfg, is_test = sx.inner_cfg(root.named_children, src)
    extractor.walk_items(root, "", is_test)
    doc_raw, doc_line = sx.inner_doc(root.named_children, src)
    return RustFileFacts(
        path=rel_path, sha=sha, parse_error=sx.first_error(root, src), line_count=line_count,
        doc_raw=doc_raw, doc_line=doc_line, is_test=is_test, cfg=cfg,
        macro_names=tuple(sorted(extractor.macro_names)),
        symbols=tuple(extractor.sink.symbols), imports=tuple(extractor.sink.imports),
        mods=tuple(extractor.mods), impls=tuple(extractor.impls),
        calls=tuple(extractor.sink.calls), type_refs=tuple(extractor.sink.type_refs),
    )


def extract_rust_file(abs_path: Path, rel_path: str, sha: str) -> RustFileFacts:
    """读取磁盘上的 Rust 文件并提取事实；IO/编码错误记入 `parse_error`。"""
    try:
        return extract_rust_source(abs_path.read_text(encoding="utf-8-sig"), rel_path, sha)
    except (OSError, UnicodeDecodeError, RecursionError) as exc:
        return RustFileFacts(path=rel_path, sha=sha, parse_error=f"{exc.__class__.__name__}: {exc}")
