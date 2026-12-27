"""构建 Rust 模块树并按可见性、`#[cfg]`、块内 glob 与版本规则解析路径；不处理方法分派或接收者类型求值。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Flag, auto
from pathlib import PurePosixPath
from typing import Literal

from codekeel.extract.rust_facts import (
    RustFileFacts,
    RustImportFact,
    RustModFact,
    RustSymbolFact,
)
from codekeel.resolve.rust_cargo import Crate, dirname_posix, join_posix

TYPE_KINDS = frozenset({"class", "type", "port"})

_STD_CRATES = frozenset({"std", "core", "alloc", "proc_macro", "test"})
# 标准库预导入里常见的名字：仓内同名声明带 `#[cfg]` 时，不带它的构建里指的就是这些。
_PRELUDE = frozenset({
    "Box", "Vec", "String", "ToString", "ToOwned", "Option", "Some", "None", "Result", "Ok", "Err",
    "Clone", "Copy", "Default", "Debug", "Drop", "drop", "Eq", "Ord", "PartialEq", "PartialOrd", "Hash",
    "Send", "Sync", "Sized", "Unpin", "Fn", "FnMut", "FnOnce", "From", "Into", "TryFrom", "TryInto",
    "AsRef", "AsMut", "Iterator", "IntoIterator", "DoubleEndedIterator", "ExactSizeIterator",
    "Extend", "FromIterator", "Future", "IntoFuture", "size_of", "align_of",
    "assert", "assert_eq", "assert_ne", "cfg", "concat", "dbg", "debug_assert", "env", "eprintln",
    "format", "matches", "panic", "print", "println", "todo", "unimplemented", "unreachable", "vec",
    "write", "writeln",
})
_MAX_LOOKUP_DEPTH = 100  # 再长的转出链记为走不通，免得递归溢出


class ExtOrigin(Flag):
    """仓外路径的来源标记：是否只可能经 glob 引入、是否经测试用 `use` 引入。"""

    DIRECT = 0
    VIA_GLOB = auto()
    FROM_TEST = auto()


@dataclass(frozen=True)
class ExternalPath:
    """指到仓外的限定路径；依赖在 Cargo 里改过名时分开保存代码名与真实包名。"""

    local_crate: str
    package: str
    tail: tuple[str, ...] = ()

    def extend(self, *segments: str) -> ExternalPath:
        return ExternalPath(self.local_crate, self.package, (*self.tail, *segments))

    def canonical(self) -> str:
        """按真实包名拼出的路径，供标准库包装类型识别使用。"""
        return "::".join((self.package, *self.tail))

    def rendered_variants(self) -> tuple[str, ...]:
        """记入 `external_refs` 的写法：未改名一份，改名后本地名与真实包名各一份。"""
        suffix = ("::" + "::".join(self.tail)) if self.tail else ""
        if self.local_crate == self.package:
            return (f"{self.local_crate}{suffix}",)
        return (f"{self.local_crate}{suffix}", f"{self.package}{suffix}")


@dataclass(frozen=True)
class BlockGlob:
    """块内 `use path::*;` 解码后的形态（在边界一次解开提取层的 `~`/`?` 编码）。"""

    segments: tuple[str, ...]
    cfg: bool = False
    opaque: bool = False


def decode_block_globs(raw_globs: tuple[str, ...]) -> tuple[BlockGlob, ...]:
    """把提取层编码的块内 glob 元组在边界一次解开为结构化的 `BlockGlob`。"""
    return tuple(
        BlockGlob((), opaque=True) if raw == "?"
        else BlockGlob(tuple(raw[1:].split("::")), cfg=True) if raw.startswith("~")
        else BlockGlob(tuple(raw.split("::")))
        for raw in raw_globs
    )


@dataclass(eq=False)
class Item:
    """挂载在某个模块里的仓内顶层条目（函数、类型、常量、宏）。"""

    node_id: str
    path: str
    sym: RustSymbolFact
    module: Module

    def in_ns(self, ns: str) -> bool:
        """Rust 区分类型、值、宏三个名字空间；单元/元组结构体同时属于类型和值空间。"""
        kind = self.sym.kind
        if ns == "type":
            return kind in TYPE_KINDS
        if ns == "macro":
            return kind == "macro"
        if kind == "class":
            return not self.sym.field_types or "0" in self.sym.field_types
        return kind in ("function", "const")


@dataclass(eq=False)
class Module:
    """crate 模块树中的一个节点（文件根模块或内联 `mod`）。"""

    crate: Crate | None
    path: str  # 所在文件
    qual: str  # 文件内的内联模块路径
    parent: Module | None = None
    fact: RustModFact | None = None  # 声明它的 `mod`
    child_dir: str = ""
    is_test: bool = False
    cfg: bool = False  # 整个模块受 `#[cfg]` 控制
    macro_names: set[str] = field(default_factory=set)
    items: dict[str, list[Item]] = field(default_factory=dict)
    mods: dict[str, list[Module]] = field(default_factory=dict)
    missing_mods: set[str] = field(default_factory=set)
    uses: dict[str, list[RustImportFact]] = field(default_factory=dict)
    globs: list[RustImportFact] = field(default_factory=list)

    def gates(self) -> set[tuple[str, str]]:
        """自己和外层模块里带 `#[cfg]` 的那些，按 `(文件, 内联路径)` 记（一个文件可挂在几个 crate 下）。"""
        cur: Module | None = self
        out: set[tuple[str, str]] = set()
        while cur is not None:
            if cur.cfg:
                out.add((cur.path, cur.qual))
            cur = cur.parent
        return out

    def is_within(self, other: Module) -> bool:
        cur: Module | None = self
        while cur is not None:
            if cur is other:
                return True
            cur = cur.parent
        return False


@dataclass(frozen=True)
class ItemDef:
    """路径解析到仓内条目。"""

    item: Item


@dataclass(frozen=True)
class ModDef:
    """路径解析到仓内模块。"""

    module: Module


@dataclass(frozen=True)
class VariantDef:
    """路径解析到仓内枚举变体。"""

    enum_item: Item


@dataclass(frozen=True)
class AssocDef:
    """路径解析到仓内类型下的关联成员（方法或关联常量）。"""

    owner: Item
    name: str


ResolvedDef = ItemDef | ModDef | VariantDef | AssocDef


def def_node_id(target: ResolvedDef) -> str | None:
    """把模块或条目标记转成图节点 ID；关联项尚未落到具体成员，返回 None。"""
    if isinstance(target, ItemDef):
        return target.item.node_id
    if isinstance(target, VariantDef):
        return target.enum_item.node_id
    return target.module.path if isinstance(target, ModDef) else None


def _merge_ext(into: dict[ExternalPath, ExtOrigin], paths: dict[ExternalPath, ExtOrigin]) -> None:
    """合并仓外路径来源：同一路径有更直接的引入方式时取标志交集。"""
    for path, origin in paths.items():
        into[path] = into.get(path, origin) & origin


def _extend_ext(
    paths: dict[ExternalPath, ExtOrigin], *segments: str, origin: ExtOrigin = ExtOrigin.DIRECT
) -> dict[ExternalPath, ExtOrigin]:
    return {path.extend(*segments): old | origin for path, old in paths.items()}


@dataclass
class LookupResult:
    """一次路径查找的结果。`ext`：来自仓外的路径；`unknown`：仓内路径走不通；`maybe`：仅仓外 glob 候选。"""

    defs: list[ResolvedDef] = field(default_factory=list)
    ext: dict[ExternalPath, ExtOrigin] = field(default_factory=dict)
    unknown: bool = False
    gated: bool = False  # 有一处声明带 `#[cfg]`
    maybe: dict[ExternalPath, ExtOrigin] = field(default_factory=dict)

    def add(self, other: LookupResult) -> None:
        for d in other.defs:
            if d not in self.defs:
                self.defs.append(d)
        _merge_ext(self.ext, other.ext)
        _merge_ext(self.maybe, other.maybe)
        self.unknown |= other.unknown
        self.gated |= other.gated

    def copy(self) -> LookupResult:
        return LookupResult(list(self.defs), dict(self.ext), self.unknown, self.gated, dict(self.maybe))

    @property
    def external(self) -> bool:
        return bool(self.ext)

    @property
    def empty(self) -> bool:
        return not (self.defs or self.ext or self.unknown)

    def single_def(self) -> ResolvedDef | None:
        """结果唯一且无仓外或未知分叉时返回该定义。"""
        if len(self.defs) == 1 and not (self.external or self.unknown):
            return self.defs[0]
        return None

    def single_item(self) -> Item | None:
        d = self.single_def()
        return d.item if isinstance(d, ItemDef) else None

    def single_external_path(self) -> str | None:
        """仓外路径按真实包名唯一时返回规范写法；多来源歧义返回 None。"""
        if not self.ext:
            return None
        direct = [p for p, origin in self.ext.items() if ExtOrigin.VIA_GLOB not in origin]
        norm = {p.canonical() for p in (direct or list(self.ext))}
        return next(iter(norm)) if len(norm) == 1 else None

    def drop_glob_externals(self) -> None:
        """某个名字空间在仓内找到后，舍弃别的名字空间里仅靠仓外 glob 猜出的路径。"""
        self.ext = {p: o for p, o in self.ext.items() if ExtOrigin.VIA_GLOB not in o}


@dataclass(frozen=True)
class AliasTarget:
    """顺着 `type A = B;` 展开到底的结论：仓内类型、仓外类型、动态对象或无法判定。"""

    status: Literal["repo", "external", "dynamic", "unknown"]
    item: Item | None = None
    ext_name: str = ""  # 仓外类型末段名（如 `Option`/`Box`），供扩展方法与别名路径查找
    by_ref: bool = False  # 别名链上经过了 `&T`/`&mut T`
    restricted: bool = False  # 别名固定了实参、重复/嵌套实参或省略了目标类型的参数


class ExternalRefTracker:
    """去重记录全部指到仓外的引用，按 `(文件, 路径, 是否推断, 是否测试)` 保留最早行号。"""

    def __init__(self) -> None:
        self._refs: dict[tuple[str, str, bool, bool], int] = {}

    def record(
        self, rel: str, line: int, res: LookupResult, *, in_macro: bool, is_test: bool, test_module: bool
    ) -> None:
        """记录一次查找产生的仓外引用；多条非 glob 仓外路径（如 `#[cfg]` 两份）歧义时不记。"""
        if sum(ExtOrigin.VIA_GLOB not in origin for origin in res.ext.values()) > 1:
            return
        for path, origin in res.ext.items():
            if ExtOrigin.FROM_TEST in origin and not (is_test or test_module):
                continue
            inferred = in_macro or (ExtOrigin.VIA_GLOB in origin) or bool(res.defs) or res.unknown
            for rendered in path.rendered_variants():
                key = (rel, rendered, inferred, is_test)
                self._refs[key] = min(line, self._refs.get(key, line))

    def sorted_refs(self) -> tuple[tuple[str, int, str, bool, bool], ...]:
        return tuple(sorted((rel, line, *key) for (rel, *key), line in self._refs.items()))


# 一次查找里已经算过（或正在算）的 `(模块, 名字, 名字空间, 发起方, 是否经 glob)`。
_Memo = dict[tuple[int, str, str, int, bool], LookupResult]


class ScopeResolver:
    """维护仓内 crate 模块树与条目索引，按 Rust 作用域、可见性与版本规则解析路径。"""

    def __init__(self, facts_by_path: dict[str, RustFileFacts], crates: list[Crate]) -> None:
        self.facts_by_path = facts_by_path
        self.known_files: set[str] = set(facts_by_path)
        self.crate_roots: dict[Crate, Module] = {}
        self.mounts: dict[tuple[str, str], list[Module]] = {}  # (文件, 内联路径) -> 模块实例
        self.items: dict[tuple[str, str], Item] = {}  # (文件, qualname)
        self.scope_sym: dict[tuple[str, str], RustSymbolFact] = {}
        self.type_item: dict[str, Item] = {}  # node_id -> 类型条目
        self.macros_by_name: dict[str, list[Item]] = {}  # 按 (文件, qualname) 排序
        self._depth = 0
        self._build_module_tree(crates)
        self._index_symbols()
        # 模块树和条目表从这里起不再变，同一路径在同一模块里的结论可以重用。
        self._resolved: dict[tuple[int, tuple[str, ...], str, bool, bool], LookupResult] = {}

    def crate_root(self, crate: Crate | None) -> Module | None:
        return self.crate_roots.get(crate) if crate is not None else None

    def sym_of(self, node_id: str) -> RustSymbolFact:
        path, qual = node_id.split("::", 1)
        return self.scope_sym[(path, qual)]

    def test_files(self) -> tuple[str, ...]:
        """每个挂载点都只在测试构建里的 `.rs` 文件。"""
        return tuple(
            sorted(path for (path, qual), found in self.mounts.items() if not qual and all(m.is_test for m in found))
        )

    # ------------------------------------------------------------------ 模块树与条目索引

    def _build_module_tree(self, crates: list[Crate]) -> None:
        for crate in crates:
            root_dir = dirname_posix(crate.root_file)
            self.crate_roots[crate] = self._mount(crate, crate.root_file, None, None, root_dir, ())
        # 没有任何 crate 根能走到的文件：节点照常生成，路径一律不猜。
        mounted = {path for path, _ in self.mounts}
        for path in sorted(self.known_files - mounted):
            if (path, "") not in self.mounts:
                self._mount(None, path, None, None, dirname_posix(path), ())

    def _mount(
        self, crate: Crate | None, path: str, parent: Module | None, fact: RustModFact | None,
        child_dir: str, chain: tuple[str, ...],
    ) -> Module:
        module = Module(crate, path, "", parent, fact, child_dir)
        self._fill(module, (*chain, path))
        return module

    def _fill(self, module: Module, chain: tuple[str, ...]) -> None:
        """填充单个模块的测试标记、`#[cfg]`、导入声明与全部子模块。"""
        facts = self.facts_by_path[module.path]
        parent, crate = module.parent, module.crate
        module.is_test = bool(
            (parent and parent.is_test)
            or (module.fact and module.fact.is_test)
            or (crate and crate.kind in ("test", "example", "bench"))
            or (not module.qual and facts.is_test)
            # 没有 crate 走得到的文件，只按所在目录认。
            or (crate is None and {"tests", "benches", "examples"} & set(PurePosixPath(module.path).parts[:-1]))
        )
        module.cfg = bool((module.fact and module.fact.cfg) or (not module.qual and facts.cfg))
        module.macro_names = {name for qual, name in facts.macro_names if qual == module.qual}
        self.mounts.setdefault((module.path, module.qual), []).append(module)
        for imp in facts.imports:
            if not imp.block_local and imp.in_module == module.qual:
                if imp.is_glob:
                    module.globs.append(imp)
                elif imp.alias:
                    module.uses.setdefault(imp.alias, []).append(imp)
        for mod in facts.mods:
            if mod.in_module == module.qual:
                for child in self._mount_child_mods(module, mod, chain):
                    module.mods.setdefault(mod.name, []).append(child)

    def _mount_child_mods(self, module: Module, mod: RustModFact, chain: tuple[str, ...]) -> list[Module]:
        """挂载内联 `mod {}` 或外部 `mod x;` 文件（含 `#[cfg_attr(.., path = ..)]` 各分支）；成环或全缺时记 `missing_mods`。"""
        if mod.inline:
            sub_dir = join_posix(module.child_dir, mod.path_attr or mod.name)
            child = Module(module.crate, module.path, mod.qual, module, mod, sub_dir)
            self._fill(child, chain)
            return [child]
        if module.crate is None:  # 孤立文件不猜 `mod x;` 指向哪里
            module.missing_mods.add(mod.name)
            return []
        if mod.cfg_paths:
            return self._mount_cfg_path_mods(module, mod, chain)
        target = self._mod_file(module, mod)
        if target is None or target in chain:
            module.missing_mods.add(mod.name)
            return []
        child_dir = (
            dirname_posix(target)
            if (mod.path_attr or PurePosixPath(target).name == "mod.rs")
            else target.removesuffix(".rs")
        )
        return [self._mount(module.crate, target, module, mod, child_dir, chain)]

    def _path_attr_file(self, module: Module, raw_path: str) -> str | None:
        target = join_posix(module.child_dir if module.qual else dirname_posix(module.path), raw_path)
        return target if target in self.known_files else None

    def _mount_cfg_path_mods(self, module: Module, mod: RustModFact, chain: tuple[str, ...]) -> list[Module]:
        """`#[cfg_attr(.., path = "..")] mod x;`：条件路径与默认文件一并按 `#[cfg]` 备选模块挂载。"""
        entries: list[tuple[str, bool, bool]] = []
        seen: set[str] = set()
        for raw_path, cfg_is_test in mod.cfg_paths:
            if (target := self._path_attr_file(module, raw_path)) is not None and target not in seen:
                seen.add(target)
                entries.append((target, True, mod.is_test or cfg_is_test))
        if (default_target := self._mod_file(module, mod)) is not None and default_target not in seen:
            seen.add(default_target)
            entries.append((default_target, bool(mod.path_attr), mod.is_test))
        mounted: list[Module] = []
        for target, from_attr, is_test_flag in entries:
            if target in chain:
                continue
            gated_fact = replace(mod, cfg=mod.cfg or "cfg_attr(path)", is_test=is_test_flag)
            child_dir = (
                dirname_posix(target)
                if (from_attr or PurePosixPath(target).name == "mod.rs")
                else target.removesuffix(".rs")
            )
            mounted.append(self._mount(module.crate, target, module, gated_fact, child_dir, chain))
        if not mounted:
            module.missing_mods.add(mod.name)
        return mounted

    def _mod_file(self, module: Module, mod: RustModFact) -> str | None:
        if mod.path_attr:
            return self._path_attr_file(module, mod.path_attr)
        candidates = (
            join_posix(module.child_dir, f"{mod.name}.rs"),
            join_posix(module.child_dir, mod.name, "mod.rs"),
        )
        found = [p for p in candidates if p in self.known_files]
        return found[0] if len(found) == 1 else None

    def _index_symbols(self) -> None:
        """登记全部符号，并把非块局部的顶层条目挂进所属模块与 crate 根（`#[macro_export]`）。"""
        for rel in sorted(self.known_files):
            for sym in self.facts_by_path[rel].symbols:
                self.scope_sym[(rel, sym.qualname)] = sym
                if sym.owner_kind or sym.block_local:
                    continue
                nid = f"{rel}::{sym.qualname}"
                for module in self.mounts.get((rel, sym.module), ()):
                    item = Item(nid, rel, sym, module)
                    module.items.setdefault(sym.name, []).append(item)
                    self.items[(rel, sym.qualname)] = item
                    # `#[macro_export]` 把宏挂到 crate 根，`crate::name!` 和 `use krate::name` 因此找得到。
                    root = self.crate_root(module.crate)
                    if sym.kind == "macro" and sym.is_public and root is not None and root is not module:
                        root.items.setdefault(sym.name, []).append(item)
                    if sym.kind in TYPE_KINDS:
                        self.type_item[nid] = item
        for _, item in sorted(self.items.items()):
            if item.sym.kind == "macro":
                self.macros_by_name.setdefault(item.sym.name, []).append(item)

    # ------------------------------------------------------------------ 可见性与路径查找

    def is_visible(self, visibility: str, owner: Module, importer: Module) -> bool:
        """`importer` 能否看到 `owner` 里带该可见性修饰的项。"""
        if visibility == "pub":
            return True
        if not visibility:
            return importer.is_within(owner)
        if importer.crate is not owner.crate:
            return False
        if visibility == "pub(super)":
            return owner.parent is None or importer.is_within(owner.parent)
        if visibility.startswith("pub(in "):
            segs = visibility[7:-1].split("::")
            root = self.crate_root(owner.crate)
            if segs[0] == "crate" and root is not None:
                cur: list[Module] = [root]
                for seg in segs[1:]:
                    cur = [c for m in cur for c in m.mods.get(seg, ())]
                return any(importer.is_within(m) for m in cur)
        return True

    def lookup(
        self, module: Module, name: str, ns: str, importer: Module, seen: _Memo, *, via_glob: bool = False
    ) -> LookupResult:
        """按 Rust 模块名字查找顺序（本地声明 → 具名 `use` → `use *`）在 `module` 中查 `name`。"""
        # 互相 glob、自己引用自己（`pub use commit::commit;`）都很常见：环上只给已经找到的部分。
        key = (id(module), name, ns, id(importer), via_glob)
        if key in seen:
            return seen[key].copy()
        if self._depth >= _MAX_LOOKUP_DEPTH:
            return LookupResult(unknown=True)
        res = seen[key] = LookupResult()
        self._depth += 1
        try:
            self._lookup_local_defs(module, name, ns, importer, via_glob, res)
            self._lookup_explicit_uses(module, name, ns, importer, via_glob, seen, res)
            # 具名的声明盖过 glob；带 `#[cfg]` 的那份不在时 glob 仍可能生效，所以也要算进来。
            has_named = not res.empty
            if not has_named or res.gated:
                self._lookup_globs(module, name, ns, importer, via_glob, seen, res, has_named)
        finally:
            self._depth -= 1
        return res.copy()

    def _lookup_local_defs(
        self, module: Module, name: str, ns: str, importer: Module, via_glob: bool, res: LookupResult
    ) -> None:
        """步骤 1：收集本模块内直接声明的条目与子模块（含找不到文件的 `mod`）。"""
        for item in module.items.get(name, ()):
            if item.in_ns(ns) and (not via_glob or self.is_visible(item.sym.visibility, module, importer)):
                res.defs.append(ItemDef(item))
                res.gated |= bool(item.sym.cfg)
        if ns == "type":
            for child in module.mods.get(name, ()):
                vis = child.fact.visibility if child.fact else ""
                if not via_glob or self.is_visible(vis, module, importer):
                    res.defs.append(ModDef(child))
                    res.gated |= bool(child.fact and child.fact.cfg)
            if name in module.missing_mods:
                res.unknown = True

    def _lookup_explicit_uses(
        self, module: Module, name: str, ns: str, importer: Module, via_glob: bool, seen: _Memo, res: LookupResult
    ) -> None:
        """步骤 2：展开本模块的具名 `use`；本名字空间已有无条件本地定义时，跳过仅指仓外的 `use`。"""
        has_unconditional_local = bool(res.defs) and not res.gated
        for use in module.uses.get(name, ()):
            if via_glob and not self.is_visible(use.visibility, module, importer):
                continue
            found = self.resolve_use(module, use, ns, seen)
            if has_unconditional_local and found.ext and not (found.defs or found.unknown):
                continue
            if use.is_test and not module.is_test:
                found.ext = {p: o | ExtOrigin.FROM_TEST for p, o in found.ext.items()}
            # 只看这条声明本身带不带 `#[cfg]`：它指向的东西带不带，都换不成别的来源。
            found.gated = bool(use.cfg) and not found.empty
            res.add(found)

    def _lookup_globs(
        self, module: Module, name: str, ns: str, importer: Module, via_glob: bool, seen: _Memo,
        res: LookupResult, has_named: bool,
    ) -> None:
        """步骤 3：展开模块级 `use ...::*`，记录可能的仓外来源并防范条目位置宏遮蔽。"""
        for use in module.globs:
            if via_glob and not self.is_visible(use.visibility, module, importer):
                continue
            target = self.resolve(module, use.module.split("::"), "type", seen, use=True)
            base_origin = ExtOrigin.FROM_TEST if use.is_test and not module.is_test else ExtOrigin.DIRECT
            origin = ExtOrigin.VIA_GLOB | base_origin
            _merge_ext(res.maybe, _extend_ext(target.ext, name, origin=origin))
            before = len(res.defs)
            for d in target.defs:
                if isinstance(d, ModDef) and d.module is not module:
                    res.add(self.lookup(d.module, name, ns, importer, seen, via_glob=True))
                elif isinstance(d, ItemDef) and name in d.item.sym.variants:
                    res.add(LookupResult([VariantDef(d.item)]))
            res.gated |= bool(use.cfg) and len(res.defs) > before
        # 条目位置的宏可能生成了同名定义，它会盖过 glob。
        if not has_named and res.defs and module.macro_names & {name, "*"}:
            res.unknown = True

    def resolve_use(self, module: Module, use: RustImportFact, ns: str, seen: _Memo) -> LookupResult:
        """解析一条 `use` 或 `extern crate` 声明的目标。"""
        segs = use.module.split("::")
        if use.is_extern_crate:
            if ns != "type":
                return LookupResult()
            if segs == ["self"]:
                root = self.crate_root(module.crate)
                return LookupResult([ModDef(root)]) if root is not None else LookupResult(unknown=True)
        res = self.resolve(module, segs, ns, seen, use=True, extern=use.is_extern_crate)
        if use.is_self:
            res.defs = [
                d
                for d in res.defs
                if isinstance(d, ModDef) or (isinstance(d, ItemDef) and d.item.sym.kind == "type")
            ]
        return res

    def _external_head(self, module: Module, head: str) -> dict[ExternalPath, ExtOrigin]:
        real = module.crate.deps.get(head) if module.crate else None
        return {ExternalPath(head, real or head): ExtOrigin.DIRECT}

    def _head(self, module: Module, head: str, ns: str, more: bool, seen: _Memo, use: bool) -> LookupResult:
        """解析路径首段：当前作用域/2015 根模块 → `extern crate` 改名 → 仓内依赖 → 仓外依赖或预导入。"""
        crate = module.crate
        root = self.crate_root(crate)
        # 2015 版的 `use` 路径只从 crate 根起。
        from_root = use and crate is not None and crate.edition == "2015" and root is not None
        found = self.lookup(root if from_root else module, head, "type" if more else ns, module, seen)
        as_crate = more or ns == "type"
        dep_root = self.crate_root(crate.externs.get(head)) if crate else None
        declared = crate is not None and head in crate.deps
        # crate 根的 `extern crate x as y;` 把 `y` 加进外部预导入，盖过同名依赖。
        renamed = [u for u in root.uses.get(head, ()) if u.is_extern_crate] if root is not None else []
        if found.empty and as_crate and renamed and root is not None:
            return self.resolve_use(root, renamed[0], "type", seen)
        if not found.empty:
            if found.gated:  # 不带这个 `#[cfg]` 的构建里，轮到优先级更低的来源
                if dep_root is not None and as_crate:
                    found.add(LookupResult([ModDef(dep_root)]))
                elif (declared and as_crate) or head in _PRELUDE or (head in _STD_CRATES and more):
                    _merge_ext(found.ext, self._external_head(module, head))
                _merge_ext(found.ext, found.maybe)
            return found
        if dep_root is not None and as_crate:
            return LookupResult([ModDef(dep_root)])
        if found.maybe and not (declared or head in _STD_CRATES):
            return LookupResult(ext=found.maybe)
        return LookupResult(ext=self._external_head(module, head))

    def _resolve_leading(
        self, module: Module, segs: list[str], ns: str, seen: _Memo, *, use: bool, extern: bool
    ) -> tuple[LookupResult, list[str]]:
        """解析路径前缀（`::`、`crate`、`self`、`super` 或普通首段），返回起点与剩余段。"""
        head, rest = segs[0], segs[1:]
        if head == "@use":  # 块级 `use` 展开的裸路径：2015 版下按 `use` 规则从 crate 根起
            if not rest:
                return LookupResult(), []
            return self._resolve_leading(module, rest, ns, seen, use=True, extern=extern)
        crate, root = module.crate, self.crate_root(module.crate)
        if head == "":
            if not rest:
                return LookupResult(), []
            dep_root = self.crate_root(crate.externs.get(rest[0])) if crate else None
            # 2015 版的 `::name` 先在 crate 根里找，找不到才是外部 crate。
            local = LookupResult()
            if not extern and crate is not None and crate.edition == "2015" and root is not None:
                local = self.lookup(root, rest[0], "type" if len(rest) > 1 else ns, module, seen)
            if not local.empty:
                return local, rest[1:]
            if dep_root is not None:
                return LookupResult([ModDef(dep_root)]), rest[1:]
            return LookupResult(ext=self._external_head(module, rest[0])), rest[1:]
        if head in ("crate", "$crate"):
            return (LookupResult([ModDef(root)]), rest) if root is not None else (LookupResult(unknown=True), [])
        if head == "self":
            return LookupResult([ModDef(module)]), rest
        if head == "super":
            return (LookupResult([ModDef(module.parent)]), rest) if module.parent else (LookupResult(unknown=True), [])
        return self._head(module, head, ns, bool(rest), seen, use), rest

    def _advance_segment(
        self, module: Module, current: LookupResult, seg: str, seg_ns: str, is_last: bool, seen: _Memo
    ) -> LookupResult:
        """从当前中间结果向下走一段路径，处理模块成员、枚举变体与类型关联项。"""
        nxt = LookupResult(ext=_extend_ext(current.ext, seg), unknown=current.unknown)
        for d in current.defs:
            if isinstance(d, ModDef):
                obj = d.module
                if seg == "super":
                    nxt.add(LookupResult([ModDef(obj.parent)])) if obj.parent else setattr(nxt, "unknown", True)
                elif seg == "self":
                    nxt.add(LookupResult([ModDef(obj)]))
                else:
                    found = self.lookup(obj, seg, seg_ns, module, seen)
                    nxt.add(found)
                    if found.empty:
                        if found.maybe:  # 模块在仓内却找不到名字：由它的仓外 glob 转出来
                            _merge_ext(nxt.ext, found.maybe)
                        elif not (obj.items.get(seg) or obj.mods.get(seg) or obj.uses.get(seg)):
                            nxt.unknown = True  # 多半是宏生成的
            elif isinstance(d, ItemDef) and d.item.sym.kind in TYPE_KINDS:
                if seg in d.item.sym.variants:
                    nxt.add(LookupResult([VariantDef(d.item)]))
                elif is_last:
                    nxt.add(LookupResult([AssocDef(d.item, seg)]))
                else:
                    nxt.unknown = True
            else:
                nxt.unknown = True
        return nxt

    def resolve(
        self, module: Module, segs: list[str], ns: str, seen: _Memo, *, use: bool = False, extern: bool = False
    ) -> LookupResult:
        """在 `module` 下解析完整路径 `segs`，逐段推进到目标定义或仓外路径。"""
        if seen or self._depth:  # 查找进行到一半：结论可能受环或深度上限影响，不能重用
            return self._resolve_steps(module, segs, ns, seen, use=use, extern=extern)
        key = (id(module), tuple(segs), ns, use, extern)
        if (known := self._resolved.get(key)) is None:
            known = self._resolved[key] = self._resolve_steps(module, segs, ns, seen, use=use, extern=extern)
        return known.copy()

    def _resolve_steps(
        self, module: Module, segs: list[str], ns: str, seen: _Memo, *, use: bool, extern: bool
    ) -> LookupResult:
        res, rest = self._resolve_leading(module, segs, ns, seen, use=use, extern=extern)
        for i, seg in enumerate(rest):
            is_last = i == len(rest) - 1
            res = self._advance_segment(module, res, seg, ns if is_last else "type", is_last, seen)
        return res

    def _resolve_block_globs(
        self, module: Module, segs: list[str], ns: str, raw_globs: tuple[str, ...]
    ) -> tuple[LookupResult, dict[ExternalPath, ExtOrigin], bool, bool]:
        """在块内 `use ...::*` 中查找 `segs`，返回 `(命中结果, 仓外候选, 是否含不透明 glob, 是否带 cfg)`。"""
        res = LookupResult()
        maybe: dict[ExternalPath, ExtOrigin] = {}
        opaque = gated = False
        for glob in decode_block_globs(raw_globs):
            if glob.opaque:
                opaque = True
                continue
            found = self.resolve(module, list(glob.segments), "type", {}, use=True)
            _merge_ext(maybe, _extend_ext(found.ext, *segs, origin=ExtOrigin.VIA_GLOB))
            before = len(res.defs)
            through = found.gated
            for d in found.defs:
                if isinstance(d, ModDef):
                    head = self.lookup(d.module, segs[0], ns if len(segs) == 1 else "type", module, {}, via_glob=True)
                    if not head.empty:
                        through |= head.gated
                        res.add(self.resolve(d.module, ["self", *segs], ns, {}))
                elif isinstance(d, ItemDef) and segs[0] in d.item.sym.variants and len(segs) == 1:
                    res.add(LookupResult([VariantDef(d.item)], gated=bool(d.item.sym.cfg)))
            # 匹配到的东西自己带 `#[cfg]`，不带它的构建里轮到优先级更低的来源。
            gated |= len(res.defs) > before and (glob.cfg or through or res.gated)
        return res, maybe, opaque, gated

    def resolve_scoped(self, module: Module, segs: list[str], ns: str, raw_globs: tuple[str, ...]) -> LookupResult:
        """函数体里写的路径：先查更近的块内 glob（边界一次解码 `~`/`?`），再落回模块级路径。"""
        if segs and segs[0] == "@use":
            return self.resolve(module, segs[1:], ns, {}, use=True)
        res, maybe, opaque, gated = self._resolve_block_globs(module, segs, ns, raw_globs)
        if not res.empty and not gated:
            return res
        outer = self.resolve(module, segs, ns, {})
        head = segs[0]
        declared = module.crate is not None and head in module.crate.deps
        # 仓内仓外都没有这个名字时的兜底路径，不算另一个来源。
        known = declared or head in _PRELUDE or head in _STD_CRATES
        fallback = {ExternalPath(head, head, tuple(segs[1:])): ExtOrigin.DIRECT}
        if res.defs and not (outer.defs or outer.unknown or known) and outer.ext == fallback:
            outer.ext = {}
        if maybe:
            if outer.defs:
                outer.unknown = True
            elif head not in _STD_CRATES and not declared:
                outer.ext = maybe
        if opaque and outer.defs:
            outer.unknown = True
        res.add(outer)
        return res

    # ------------------------------------------------------------------ 类型路径与别名

    def types_named(self, rel: str, module_qual: str, path: str) -> set[str]:
        """某个挂载点下，类型路径唯一指到的仓内类型节点。"""
        found: set[str] = set()
        for module in self.mounts.get((rel, module_qual), ()):
            item = self.resolve(module, path.split("::"), "type", {}).single_item()
            if item is not None:
                found.add(item.node_id)
        return found

    def unalias(self, item: Item) -> AliasTarget:
        """顺着 `type A = B;` 展开到底，统一给 impl 归属、接收者、`Alias::f` 与 `Deref` 使用。"""
        seen: set[str] = set()
        by_ref = restricted = False
        while item.sym.kind == "type" and not item.sym.variants:
            fact = item.sym.field_types.get("=")
            if fact is None or fact.kind in ("unknown", "local") or item.sym.cfg or item.node_id in seen:
                return AliasTarget("unknown")
            seen.add(item.node_id)
            by_ref |= fact.ref_depth > 0
            if fact.kind in ("dyn", "impl"):
                return AliasTarget("dynamic", by_ref=by_ref, restricted=restricted)
            if fact.kind == "slice":
                return AliasTarget("external", ext_name="slice", by_ref=by_ref, restricted=True)
            if fact.kind == "other":
                return AliasTarget("external", by_ref=by_ref, restricted=True)
            if fact.kind != "path":
                return AliasTarget("unknown")
            res = self.resolve(item.module, fact.path.split("::"), "type", {})
            if res.external and not res.defs:
                ext = res.single_external_path() or fact.path
                return AliasTarget("external", ext_name=ext.rsplit("::", 1)[-1], by_ref=by_ref, restricted=True)
            nxt = res.single_item()
            if nxt is None:
                return AliasTarget("unknown")
            own_params = set(item.sym.type_params)
            arg_names = [
                a.path if (a.kind == "generic" and a.ref_depth == 0 and not a.args and a.path in own_params) else ""
                for a in fact.args
            ]
            restricted |= (
                len(fact.args) < len(nxt.sym.type_params)
                or len(set(arg_names)) < len(arg_names)
                or any(not name for name in arg_names)
            )
            item = nxt
        return AliasTarget("repo", item, by_ref=by_ref, restricted=restricted)

    def macro_overridden(self, module: Module, local: RustSymbolFact, call_line: int) -> bool:
        """定义之后、调用之前的 `#[macro_use] mod` 里的同名宏会盖过它。"""
        later = [
            child
            for children in module.mods.values()
            for child in children
            if child.fact and child.fact.macro_use and local.line_start < child.fact.line < call_line
        ]
        return any(item.module.is_within(child) for child in later for item in self.macros_by_name.get(local.name, ()))
