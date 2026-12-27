"""Rust 单文件提取事实的数据结构与缓存序列化；不依赖 tree-sitter，也不解析源码。"""

from __future__ import annotations

from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from functools import cache
from types import UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

RUST_FACTS_VERSION = "6"


@dataclass(frozen=True)
class RustTypeFact:
    """一处写明的类型。`kind`: path | slice | dyn | impl | generic | local | unknown | other。"""

    path: str = ""
    kind: str = "other"
    args: tuple[RustTypeFact, ...] = ()  # 递归类型实参；slice/array 放元素类型
    ref_depth: int = 0  # 外层 `&`/`&mut` 层数
    globs: tuple[str, ...] = ()  # 写这个类型处更近的块内 glob，同 `RustCallFact.local_globs`


@dataclass(frozen=True)
class RustStepFact:
    """接收者表达式链上的一步：`field | method | try | await | ref | deref | pat_unwrap | iter_elem`。"""

    kind: str
    name: str = ""  # field: 字段名；method: 方法名；pat_unwrap: 变体路径
    globs: tuple[str, ...] = ()


@dataclass(frozen=True)
class RustExprFact:
    """接收者或无类型 `let` 初始值的表达式链（起点 `self | type | struct | call | value_path` 加若干步）。"""

    root: str
    type: RustTypeFact | None = None
    path: str = ""
    globs: tuple[str, ...] = ()
    arg: RustExprFact | None = None  # `Some(e)`/`Ok(e)`/`Arc::new(e)`/`Arc::clone(&x)` 的实参链
    steps: tuple[RustStepFact, ...] = ()


@dataclass(frozen=True)
class RustSymbolFact:
    """Rust 源码中声明的一个符号（函数、方法、类型、trait、常量或宏定义）。"""

    qualname: str
    name: str
    kind: str  # function | method | class | type | port | const | macro
    module: str  # 所在内联模块，点号分隔
    line_start: int
    line_end: int
    signature: str
    visibility: str  # "" | pub | pub(crate) | pub(super) | pub(in ..)
    is_public: int
    owner: str = ""  # impl 的自身类型路径；trait 内方法为 trait 名
    owner_kind: str = ""  # "" | impl | trait
    owner_trait: str = ""  # `impl Trait for T` 的 Trait 路径
    trait_has_args: bool = False
    restricted_impl: bool = False  # impl 带具体/重复/嵌套实参、泛型约束、`where` 子句或重复生命周期
    owner_arg_count: int = -1  # impl 自身类型写出的非生命周期实参个数；非 impl 为 -1
    owner_form: str = ""  # path | ref（`impl .. for &T`）| blanket | other
    owner_bounds: tuple[str, ...] = ()  # `blanket` 实现写给自身类型参数的约束 trait
    self_form: str = ""  # 接收者写法：self | &self | &mut self | typed（`self: T`）| 无
    is_test: bool = False
    cfg: str = ""
    params: tuple[str, ...] = ()
    detected_effects: tuple[str, ...] = ()
    field_types: dict[str, RustTypeFact] = field(default_factory=dict)
    variants: tuple[str, ...] = ()
    bases: tuple[str, ...] = ()  # trait 的父 trait
    return_type: RustTypeFact | None = None  # 函数/方法的返回类型，或 const/static 写明的类型
    is_async: bool = False
    derives: tuple[str, ...] = ()  # 无条件 `#[derive(..)]` 里的 trait 路径
    type_params: tuple[str, ...] = ()  # 类型/别名声明的类型与常量参数名（不含生命周期）
    doc_raw: str | None = None
    doc_line: int = 0
    block_local: bool = False  # 函数体内的嵌套函数：不进模块作用域
    at: tuple[int, int] = (0, 0)  # 声明名记号的 (1-based 行, 0-based UTF-8 字节列)


@dataclass(frozen=True)
class RustImportFact:
    """`use` 树展开后的一个叶子，或一条 `extern crate` 声明。"""

    module: str  # 完整路径，如 `crate::a::B`
    name: str  # 路径最后一段；glob 为 `*`
    alias: str  # 绑定进作用域的名字；glob 或 `as _` 为空
    line: int
    in_module: str = ""
    scope_qualname: str | None = None
    block_local: bool = False
    visibility: str = ""
    cfg: str = ""
    is_glob: bool = False
    is_self: bool = False  # `{self}`：只引入模块
    is_extern_crate: bool = False
    is_test: bool = False  # 写在测试模块或测试函数里
    at: tuple[int, int] = (0, 0)  # `as` 前叶子名记号的位置；glob 保持 (0, 0)


@dataclass(frozen=True)
class RustModFact:
    """文件内出现的一条 `mod` 声明（内联或指向外部文件）。"""

    name: str
    in_module: str
    inline: bool
    line: int
    path_attr: str = ""
    cfg_paths: tuple[tuple[str, bool], ...] = ()  # `#[cfg_attr(cond, path = "..")]`：(路径, 是否测试条件)
    qual: str = ""  # 内联模块：其中条目的 `module` 值
    cfg: str = ""
    visibility: str = ""
    is_test: bool = False
    macro_use: bool = False


@dataclass(frozen=True)
class RustImplFact:
    """一条 `impl` 块的头信息，用于解析 trait 实现与方法归属。"""

    owner: str
    trait: str
    line: int
    in_module: str
    owner_form: str = "path"
    is_test: bool = False  # 检查规则据此给 `impl` 头所在的行降级
    by_ref: bool = False  # `impl .. for &T`
    has_bounds: bool = False  # impl 头部或 where 子句带除 `?Sized` 外的约束


@dataclass(frozen=True)
class RustCallFact:
    """一条函数、方法、宏或动态调用记录。"""

    scope_qualname: str | None
    in_module: str
    kind: str  # path | method | macro | dynamic
    path: str  # path/macro: 被调路径；method: 方法名
    line: int
    receiver: str = ""  # 接收者文本
    receiver_expr: RustExprFact | None = None  # 接收者表达式链
    bound: str = ""  # "" | value（局部值遮蔽）| item（函数体内嵌套项）| local_fn（嵌套函数）| generic | ambiguous
    local_globs: tuple[str, ...] = ()  # 更近的块内 glob：`~` 开头的带 `#[cfg]`，`?` 是看不进去的
    in_macro: bool = False
    is_test: bool = False
    local_fns: tuple[str, ...] = ()  # 指向或竞争的块内嵌套函数 qualname
    at: tuple[int, int] = (0, 0)  # 被调名记号的位置（末段、方法名或不含 `!` 的宏名）


@dataclass(frozen=True)
class RustTypeRefFact:
    """调用位置之外写到的路径。`scope_qualname` 为 None 时记到文件上。"""

    scope_qualname: str | None
    in_module: str
    path: str
    line: int
    is_test: bool = False
    ns: str = "type"  # type | any（值位置：先按值找，再按类型找）
    in_macro: bool = False
    local_globs: tuple[str, ...] = ()
    at: tuple[int, int] = (0, 0)  # 路径末段记号的位置


@cache
def _dataclass_fields(cls: type[Any]) -> tuple[tuple[str, Any, bool], ...]:
    """缓存数据类字段类型注解与默认值标记，避免反序列化每个节点时重复反射。"""
    hints = get_type_hints(cls, globalns=globals())
    return tuple(
        (f.name, hints[f.name], f.default is not MISSING or f.default_factory is not MISSING)
        for f in fields(cls)
    )


def _decode_value(raw: Any, tp: Any) -> Any:
    """按字段类型注解递归还原 JSON 容器为对应的数据类、元组或字典，新加字段无需改反序列化代码。"""
    if raw is None:
        return None
    origin = get_origin(tp)
    if origin in (Union, UnionType):
        target = next(arg for arg in get_args(tp) if arg is not type(None))
        return _decode_value(raw, target)
    if origin is tuple:
        args = get_args(tp)
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_decode_value(item, args[0]) for item in raw)
        return tuple(_decode_value(item, arg) for item, arg in zip(raw, args, strict=True))
    if origin is dict:
        key_tp, val_tp = get_args(tp)
        return {_decode_value(k, key_tp): _decode_value(v, val_tp) for k, v in raw.items()}
    if isinstance(tp, type) and is_dataclass(tp):
        kwargs = {
            name: _decode_value(raw[name], field_tp)
            for name, field_tp, has_default in _dataclass_fields(tp)
            if name in raw or not has_default
        }
        return tp(**kwargs)
    return bool(raw) if tp is bool else int(raw) if tp is int else raw


@dataclass(frozen=True)
class RustFileFacts:
    """单个 `.rs` 文件的全部提取事实，是提取层与解析层及磁盘缓存的交接格式。"""

    path: str
    sha: str
    lang: str = "rust"
    parse_error: str | None = None
    line_count: int = 0
    doc_raw: str | None = None
    doc_line: int = 0
    is_test: bool = False  # 文件开头写了 `#![cfg(test)]`
    cfg: str = ""  # 文件开头的 `#![cfg(..)]`
    macro_names: tuple[tuple[str, str], ...] = ()  # (模块, 条目位置宏实参里的名字)；`include!` 记 `*`
    symbols: tuple[RustSymbolFact, ...] = ()
    imports: tuple[RustImportFact, ...] = ()
    mods: tuple[RustModFact, ...] = ()
    impls: tuple[RustImplFact, ...] = ()
    calls: tuple[RustCallFact, ...] = ()
    type_refs: tuple[RustTypeRefFact, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RustFileFacts:
        """按字段类型注解系统地从缓存字典还原 `RustFileFacts`。"""
        return _decode_value(data, cls)
