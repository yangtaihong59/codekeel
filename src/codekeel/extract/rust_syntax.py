"""无状态读取 tree-sitter Rust 语法节点（名称、位置、路径、类型、泛型、模式、属性、文档与 `use` 树）；不维护作用域，也不遍历函数体。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from codekeel.extract.rust_facts import RustImportFact, RustTypeFact

MAX_TYPE_DEPTH = 10
_PATH_ATOMS = frozenset(
    {"identifier", "type_identifier", "self", "super", "crate", "metavariable", "primitive_type"}
)
# 上下文关键字在记号树里是匿名记号，但在路径与调用位置上能当名字用（如 `S::default()`）。
_CONTEXTUAL = frozenset(
    {"default", "union", "gen", "raw", "safe", "auto", "dyn", "async", "await", "try", "yield", "macro_rules"}
)


def node_text(node: Any, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def clean_ws(text: str) -> str:
    return " ".join(text.split())


def ident(node: Any, src: bytes) -> str:
    return node_text(node, src).strip().removeprefix("r#")


def line_of(node: Any) -> int:
    return node.start_point[0] + 1


def pos_of(node: Any | None) -> tuple[int, int]:
    """返回记号起点的 `(1-based 行, 0-based UTF-8 字节列)`；节点为空时返回 `(0, 0)`。"""
    return (0, 0) if node is None else (node.start_point[0] + 1, node.start_point[1])


def named_children(node: Any) -> list[Any]:
    return [c for c in node.named_children if c.type not in ("line_comment", "block_comment")]


def path_leaf_node(node: Any | None) -> Any | None:
    """剥掉外层泛型/turbofish 包装后取路径末段的名称记号节点，用于定位 `at`。"""
    while node is not None:
        t = node.type
        if t in ("generic_type", "generic_type_with_turbofish"):
            node = node.child_by_field_name("type")
        elif t == "generic_function":
            node = node.child_by_field_name("function")
        elif t in ("scoped_identifier", "scoped_type_identifier"):
            return node.child_by_field_name("name")
        elif t in _PATH_ATOMS:
            return node
        else:
            return None
    return None


def path_segments(node: Any, src: bytes) -> list[str] | None:
    """展平 `a::b::<T>::c` 为各段名称；`<T as Trait>::c` 等无法按路径解析的返回 None。"""
    parts: list[str] = []
    while node is not None:
        t = node.type
        if t in _PATH_ATOMS:
            parts.append(ident(node, src))
            break
        if t in ("scoped_identifier", "scoped_type_identifier"):
            name = node.child_by_field_name("name")
            if name is None:
                return None
            parts.append(ident(name, src))
            path = node.child_by_field_name("path")
            if path is None:  # 绝对路径 `::a::b` 以空串标头
                parts.append("")
                break
            node = path
        elif t in ("generic_type", "generic_type_with_turbofish"):
            node = node.child_by_field_name("type")
        elif t == "generic_function":
            node = node.child_by_field_name("function")
        else:
            return None
    else:
        return None
    parts.reverse()
    return parts


def segment_args(node: Any | None) -> list[Any]:
    """收集路径各段上写的类型实参节点（如 `Vec::<A>::new` 里的 `<A>`）。"""
    out: list[Any] = []
    while node is not None:
        if node.type in ("scoped_identifier", "scoped_type_identifier"):
            node = node.child_by_field_name("path")
        elif node.type in ("generic_type", "generic_type_with_turbofish"):
            out.append(node.child_by_field_name("type_arguments"))
            node = node.child_by_field_name("type")
        else:
            break
    return [args for args in out if args is not None]


def type_fact(node: Any | None, src: bytes, generics: frozenset[str], *, depth: int = 0) -> RustTypeFact:
    """把写明的类型语法节点递归折成 `RustTypeFact`；`_`、关联类型 `Self::Item` 或过深嵌套记为 unknown。"""
    if node is None:
        return RustTypeFact()
    if depth > MAX_TYPE_DEPTH:
        return RustTypeFact(kind="unknown")
    ref_depth = 0
    while node is not None:
        if node.type == "reference_type":
            ref_depth += 1
            node = node.child_by_field_name("type")
        elif (
            node.type == "tuple_type"
            and len(named := named_children(node)) == 1
            and not any(c.type == "," for c in node.children)
        ):
            # `(T)` 在 tree-sitter-rust 里是无逗号单元素 `tuple_type`，脱去括号继续识别内层类型。
            node = named[0]
        elif node.type == "bounded_type":
            # `dyn A + B + 'static` / `impl A + B + 'static` 逐层剥到内层 `dynamic_type`/`abstract_type`。
            node = next((c for c in named_children(node) if c.type != "lifetime"), None)
        else:
            break
    if node is None:
        return RustTypeFact(ref_depth=ref_depth)
    t = node.type
    if t in ("dynamic_type", "abstract_type"):
        return RustTypeFact(kind="dyn" if t == "dynamic_type" else "impl", ref_depth=ref_depth)
    if t == "array_type":
        elem = type_fact(node.child_by_field_name("element"), src, generics, depth=depth + 1)
        return RustTypeFact(kind="slice", args=(elem,), ref_depth=ref_depth)
    args: tuple[RustTypeFact, ...] = ()
    if t in ("generic_type", "generic_type_with_turbofish"):
        type_args = node.child_by_field_name("type_arguments")
        if type_args is not None:
            args = tuple(
                type_fact(arg, src, generics, depth=depth + 1)
                for arg in named_children(type_args)
                if arg.type not in ("lifetime", "type_binding")
            )
        node = node.child_by_field_name("type")
    if node is None or node.type not in ("type_identifier", "scoped_type_identifier"):
        return RustTypeFact(ref_depth=ref_depth)
    segs = path_segments(node, src)
    if segs is None or segs == ["_"] or (segs[0] == "Self" and len(segs) > 1):
        return RustTypeFact(kind="unknown", ref_depth=ref_depth)
    return RustTypeFact(
        path="::".join(segs), kind="generic" if segs[0] in generics else "path", args=args, ref_depth=ref_depth
    )


def has_unknown_type(fact: RustTypeFact) -> bool:
    return fact.kind == "unknown" or any(has_unknown_type(a) for a in fact.args)


def type_param_list(node: Any, src: bytes) -> tuple[str, ...]:
    """按声明顺序返回类型与常量参数名（忽略生命周期），供泛型类型别名替换与省略实参判断。"""
    params = node.child_by_field_name("type_parameters")
    if params is None:
        return ()
    out: list[str] = []
    for ch in named_children(params):
        if ch.type in ("lifetime", "lifetime_parameter"):
            continue
        name = ch.child_by_field_name("name") or (ch if ch.type == "type_identifier" else None)
        if name is not None:
            out.append(ident(name, src))
    return tuple(out)


def is_async(node: Any) -> bool:
    return any(
        any(c.type == "async" for c in ch.children)
        for ch in node.children
        if ch.type == "function_modifiers"
    )


def type_paths(node: Any | None, src: bytes, generics: frozenset[str]) -> list[tuple[str, int, tuple[int, int]]]:
    """收集类型表达式与约束中出现的全部命名类型，返回 `(路径, 节点行号, 末段位置)`。"""
    out: list[tuple[str, int, tuple[int, int]]] = []
    stack = [node] if node is not None else []
    while stack:
        cur = stack.pop()
        if cur.type in ("type_identifier", "scoped_type_identifier"):
            segs = path_segments(cur, src)
            if segs and segs[0] not in generics and segs[0] != "Self":
                out.append(("::".join(segs), line_of(cur), pos_of(path_leaf_node(cur))))
            stack.extend(segment_args(cur))
        elif cur.type == "type_binding":  # `Iterator<Item = T>` 里的 `Item` 是关联类型名，只取右侧类型
            stack.append(cur.child_by_field_name("type"))
        elif cur.type != "scoped_identifier":  # 数组长度等常量表达式不属于类型名
            stack.extend(reversed(cur.named_children))
    return out


def type_paths_of_bounds(bounds: Any, src: bytes, generics: frozenset[str]) -> list[tuple[str, int]]:
    """提取 `trait T: A + b::C<X>` 的父 trait 本身（不含类型实参）。"""
    out: list[tuple[str, int]] = []
    for ch in named_children(bounds):
        node = ch.child_by_field_name("type") if ch.type == "generic_type" else ch
        if node is not None and node.type in ("type_identifier", "scoped_type_identifier"):
            segs = path_segments(node, src)
            if segs and segs[0] not in generics:
                out.append(("::".join(segs), line_of(node)))
    return out


def generic_names(node: Any, src: bytes) -> frozenset[str]:
    """收集条目自身声明的泛型参数名（含类型与常量参数），避免把它们误判为外部类型。"""
    params = node.child_by_field_name("type_parameters")
    if params is None:
        return frozenset()
    names: set[str] = set()
    for ch in named_children(params):
        name = ch.child_by_field_name("name") or (ch if ch.type == "type_identifier" else None)
        if name is not None:
            names.add(ident(name, src))
    return frozenset(names)


def pattern_names(node: Any | None, src: bytes) -> list[str]:
    """收集模式中绑定的局部变量名；跳过路径常量、范围边界与宏模式。"""
    names: list[str] = []
    stack = [node] if node is not None else []
    while stack:
        cur = stack.pop()
        if cur.type in ("identifier", "shorthand_field_identifier"):
            names.append(ident(cur, src))
        elif cur.type not in ("scoped_identifier", "scoped_type_identifier", "range_pattern", "macro_invocation"):
            skip = (cur.child_by_field_name("type"), cur.child_by_field_name("condition"))
            stack.extend(ch for ch in cur.named_children if ch not in skip)
    return names


def self_form(params: Any | None, src: bytes) -> str:
    """方法的接收者写法；生命周期和按值时的 `mut` 不影响点号调用匹配，略去。"""
    for ch in named_children(params) if params is not None else ():
        if ch.type == "self_parameter":
            tokens = {c.type for c in ch.children}
            if "&" not in tokens:
                return "self"
            return "&mut self" if "mutable_specifier" in tokens else "&self"
        if ch.type == "parameter":
            pattern = ch.child_by_field_name("pattern")
            return "typed" if pattern is not None and node_text(pattern, src) == "self" else ""
    return ""


def param_bounds(node: Any, name: str, src: bytes, generics: frozenset[str]) -> tuple[str, ...]:
    """`impl` 写给类型参数 `name` 的约束 trait（行内与 `where` 子句合并）。"""
    found: list[Any] = []
    params = node.child_by_field_name("type_parameters")
    for ch in named_children(params) if params is not None else ():
        own = ch.child_by_field_name("name")
        if own is not None and ident(own, src) == name:
            found.append(ch.child_by_field_name("bounds"))
    for clause in named_children(node):
        for pred in named_children(clause) if clause.type == "where_clause" else ():
            left = pred.child_by_field_name("left")
            if left is not None and node_text(left, src) == name:
                found.append(pred.child_by_field_name("bounds"))
    return tuple(p for b in found if b is not None for p, _ in type_paths_of_bounds(b, src, generics))


@dataclass
class ItemAttrs:
    """紧邻条目前的外部属性汇总（`#[cfg]`、`#[test]`、`#[path]`、`#[cfg_attr(.., path)]`、`#[derive]`、`macro_use/export`）。"""

    cfg: str = ""
    is_test: bool = False
    path: str = ""
    cfg_paths: list[tuple[str, bool]] = field(default_factory=list)
    macro_use: bool = False
    macro_export: bool = False
    derives: list[str] = field(default_factory=list)


def _item_attributes(siblings: list[Any], idx: int) -> list[Any]:
    attrs: list[Any] = []
    j = idx - 1
    while j >= 0 and siblings[j].type in ("attribute_item", "line_comment", "block_comment"):
        if siblings[j].type == "attribute_item":
            attrs.append(siblings[j])
        j -= 1
    attrs.reverse()
    return attrs


def has_cfg_attr(attr_item: Any, src: bytes) -> bool:
    """单条 `attribute_item` 是否是 `#[cfg(..)]`。"""
    return attr_item.type == "attribute_item" and any(
        a.type == "attribute" and a.named_children and node_text(a.named_children[0], src) == "cfg"
        for a in named_children(attr_item)
    )


def is_cfg_gated(node: Any, src: bytes) -> bool:
    """语句前面是否挂着 `#[cfg]`（成立与否未知，局部绑定类型须清空）。"""
    prev = node.prev_named_sibling
    while prev is not None and prev.type in ("attribute_item", "line_comment", "block_comment"):
        if has_cfg_attr(prev, src):
            return True
        prev = prev.prev_named_sibling
    return False


def is_test_cfg(text: str) -> bool:
    """判断 `cfg(..)` 条件是否仅在测试构建生效；`not(..)`、`any(..)` 下仍视作生产代码。"""
    cond = re.sub(r'"[^"]*"', "", text)  # `feature = "test-utils"` 不是测试条件
    return bool(re.search(r"\btest\b", cond)) and not re.search(r"\b(?:not|any)\s*\(", cond)


def inner_cfg(siblings: list[Any], src: bytes) -> tuple[str, bool]:
    """文件或内联模块开头的 `#![cfg(..)]`：`(条件文本, 是否测试条件)`。"""
    found = [
        clean_ws(node_text(attr, src))
        for item in siblings
        if item.type == "inner_attribute_item"
        for attr in named_children(item)
        if attr.type == "attribute" and attr.named_children and node_text(attr.named_children[0], src) == "cfg"
    ]
    return " ".join(found), any(map(is_test_cfg, found))


def read_attributes(siblings: list[Any], idx: int, src: bytes) -> ItemAttrs:
    """解析紧贴条目前的外部属性：合并 `cfg`、识别测试标记、`#[path]`、`macro_use/export` 与无条件 `#[derive]`。"""
    out = ItemAttrs()
    for item in _item_attributes(siblings, idx):
        raw_item = node_text(item, src)
        out.macro_use |= "macro_use" in raw_item
        out.macro_export |= "macro_export" in raw_item
        for attr in named_children(item):
            if attr.type != "attribute" or not attr.named_children:
                continue
            head = node_text(attr.named_children[0], src)
            text = clean_ws(node_text(attr, src))
            if head == "cfg":
                out.cfg = f"{out.cfg} {text}".strip()
                out.is_test |= is_test_cfg(text)
            elif head == "test" or head.endswith("::test"):
                out.is_test = True
            elif head == "path":
                if m := re.search(r'=\s*"([^"]*)"', text):
                    out.path = m.group(1)
            elif head == "cfg_attr":
                for m in re.finditer(r'\bpath\s*=\s*"([^"]*)"', text):
                    cond = text[: m.start()]
                    out.cfg_paths.append((m.group(1), is_test_cfg(cond)))
            elif head == "derive" and (args := attr.child_by_field_name("arguments")) is not None:
                inner = node_text(args, src).strip()
                if inner.startswith("(") and inner.endswith(")"):
                    out.derives.extend(c for part in inner[1:-1].split(",") if (c := "".join(part.split())))
    return out


def is_test_attr(node: Any, src: bytes) -> bool:
    return node.type == "attribute_item" and read_attributes([node, node], 1, src).is_test


def gated_children(node: Any, src: bytes) -> list[tuple[Any, bool]]:
    """子节点，以及它前面是否挂着测试属性（语句、字段、变体、match 分支）。"""
    out: list[tuple[Any, bool]] = []
    gated = False
    for ch in named_children(node):
        if ch.type == "attribute_item":
            gated |= is_test_attr(ch, src)
        else:
            out.append((ch, gated))
            gated = False
    return out


def _join_doc(chunks: list[tuple[int, str]]) -> tuple[str | None, int]:
    if not chunks:
        return None, 0
    start = chunks[0][0]
    lines: list[str] = []
    for line, text in chunks:
        lines.extend([""] * (line - start - len(lines)))
        lines.extend(text.splitlines())
    return "\n".join(lines), start


def doc_comment(siblings: list[Any], idx: int, src: bytes) -> tuple[str | None, int]:
    """紧挨在条目前的 `///`、`/** */`（中间可夹属性和普通注释）。"""
    chunks: list[tuple[int, str]] = []
    j = idx - 1
    while j >= 0:
        prev = siblings[j]
        if prev.type == "attribute_item":
            j -= 1
            continue
        if prev.type not in ("line_comment", "block_comment"):
            break
        if any(c.type == "outer_doc_comment_marker" for c in prev.children):
            chunks.append((line_of(prev), node_text(prev, src).rstrip("\r\n")))
        j -= 1
    return _join_doc(chunks[::-1])


def inner_doc(siblings: list[Any], src: bytes) -> tuple[str | None, int]:
    """文件或模块开头的 `//!`、`/*! */` 内部文档注释。"""
    chunks: list[tuple[int, str]] = []
    for node in siblings:
        if node.type not in ("line_comment", "block_comment", "inner_attribute_item"):
            break
        if any(c.type == "inner_doc_comment_marker" for c in node.children):
            chunks.append((line_of(node), node_text(node, src).rstrip("\r\n")))
    return _join_doc(chunks)


def visibility(node: Any, src: bytes) -> str:
    """读取可见性修饰符；`pub(self)` 等价于私有，归为空串。"""
    for ch in node.children:
        if ch.type == "visibility_modifier":
            text = clean_ws(node_text(ch, src))
            return "" if text == "pub(self)" else text
    return ""


def item_signature(node: Any, src: bytes) -> str:
    """截取函数、常量等条目在函数体或初值之前的签名文本（限长 240）。"""
    end = node.child_by_field_name("body") or node.child_by_field_name("value")
    raw = src[node.start_byte : end.start_byte if end is not None else node.end_byte]
    return clean_ws(raw.decode("utf-8", errors="replace")).rstrip(" ={;")[:240]


def item_meta(
    siblings: list[Any], idx: int, src: bytes, module: str, is_test: bool, *, cfg_prefix: str = ""
) -> tuple[dict[str, Any], ItemAttrs]:
    """汇总符号共享的元信息（模块、起止行、可见性、测试标记、cfg 与文档注释）并返回属性对象。"""
    node = siblings[idx]
    attrs = read_attributes(siblings, idx, src)
    doc, doc_line = doc_comment(siblings, idx, src)
    vis = visibility(node, src)
    meta = {
        "module": module,
        "line_start": line_of(node),
        "line_end": node.end_point[0] + 1,
        "visibility": vis,
        "is_public": 1 if vis == "pub" else 0,
        "is_test": is_test or attrs.is_test,
        "cfg": f"{cfg_prefix} {attrs.cfg}".strip(),
        "doc_raw": doc,
        "doc_line": doc_line,
    }
    return meta, attrs


def _expand_use(
    node: Any, src: bytes, prefix: list[str]
) -> list[tuple[list[str], str, bool, bool, int, tuple[int, int]]]:
    """展开 `use` 树为 `(路径段, 绑定名, 是否 glob, 是否 {self}, 行号, `as` 前叶子位置)`；glob 位置保持 `(0, 0)`。"""
    t = node.type
    if t == "use_list":
        return [leaf for ch in named_children(node) for leaf in _expand_use(ch, src, prefix)]
    if t == "scoped_use_list":
        path, inner = node.child_by_field_name("path"), node.child_by_field_name("list")
        if path is None:  # `::{a, b}` 绝对根前缀
            return _expand_use(inner, src, [""]) if inner is not None else []
        segs = path_segments(path, src)
        return [] if segs is None or inner is None else _expand_use(inner, src, prefix + segs)
    if t == "use_wildcard":
        named = named_children(node)
        segs = path_segments(named[0], src) if named else []
        return [] if segs is None else [(prefix + segs, "", True, False, line_of(node), (0, 0))]
    if t == "use_as_clause":
        path, alias_node = node.child_by_field_name("path"), node.child_by_field_name("alias")
        leaves = _expand_use(path, src, prefix) if path is not None else []
        alias = ident(alias_node, src) if alias_node is not None else ""
        return [(segs, "" if alias == "_" else alias, g, s, ln, at) for segs, _, g, s, ln, at in leaves]
    segs = path_segments(node, src)
    if segs is None:
        return []
    is_self = bool(prefix) and segs == ["self"]
    full = prefix if is_self else prefix + segs
    return [(full, full[-1], False, is_self, line_of(node), pos_of(path_leaf_node(node)))]


def use_facts(node: Any, src: bytes, **kw: Any) -> list[RustImportFact]:
    """把一条 `use_declaration` 展开为若干 `RustImportFact`。"""
    arg = node.child_by_field_name("argument")
    if arg is None:
        return []
    return [
        RustImportFact(
            module="::".join(segs), name="*" if glob else segs[-1], alias=alias,
            line=line, is_glob=glob, is_self=is_self, at=at, **kw,
        )
        for segs, alias, glob, is_self, line, at in _expand_use(arg, src, [])
        if segs
    ]


def extern_crate_fact(node: Any, src: bytes, **kw: Any) -> RustImportFact | None:
    """读取一条 `extern crate` 声明；`at` 指向 `as` 之前的 crate 名记号。"""
    name = node.child_by_field_name("name")
    if name is None:
        return None
    alias = node.child_by_field_name("alias")
    crate = ident(name, src)
    return RustImportFact(
        module="self" if crate == "self" else f"::{crate}", name=crate,
        alias=ident(alias, src) if alias is not None else crate,
        line=line_of(node), is_extern_crate=True, at=pos_of(name), **kw,
    )


def is_name(tok: Any) -> bool:
    return tok.type == "identifier" or (not tok.is_named and tok.type in _CONTEXTUAL)


def opens_call(tok: Any) -> bool:
    return tok.type == "token_tree" and tok.children[0].type == "("


def token_lists(root: Any) -> list[list[Any]]:
    """展平记号树及其中嵌套的各层 `token_tree`，跳过注释记号。"""
    trees, out = [root], []
    while trees:
        toks = [c for c in trees.pop().children if c.type not in ("line_comment", "block_comment")]
        out.append(toks)
        trees.extend(c for c in toks if c.type == "token_tree")
    return out


def first_error(root: Any, src: bytes) -> str | None:
    """深度优先查找第一处 `ERROR` 或缺失节点，供 `RustFileFacts.parse_error` 报告。"""
    if not root.has_error:
        return None
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            line, col = node.start_point[0] + 1, node.start_point[1] + 1
            return f"Rust syntax error at L{line}:{col}: {clean_ws(node_text(node, src))[:60]}"
        stack.extend(child for child in reversed(node.children) if child.has_error)
    return "Rust syntax error"
