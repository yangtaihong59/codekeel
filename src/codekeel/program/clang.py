"""Clang（libclang）C/C++ 适配器：逐编译单元读取 AST 并合并为 `Program` 事实。"""

from __future__ import annotations

import multiprocessing
import os
import posixpath
import re
from collections import namedtuple
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import replace
from functools import lru_cache
from itertools import islice, takewhile
from typing import Any

from codekeel.config import CPP_EXTENSIONS, normalize_rel_path
from codekeel.program import compile_commands as cc
from codekeel.program.adapter import Request, ToolError
from codekeel.program.program import Blind, Definition, Program, Reference, Span

_PRIMITIVE_TOKS = frozenset({
    "void", "bool", "char", "signed", "unsigned", "short", "int", "long",
    "float", "double", "wchar_t", "char8_t", "char16_t", "char32_t", "auto",
})
_IDENT_RE = re.compile(r"^[A-Za-z_~][A-Za-z0-9_]*$")
_TEST_RE = re.compile(r"(?:^|/)(?:tests?/|test[_-]|[^/]*[_-](?:unit)?test\.[^/.]+$)", re.IGNORECASE)

# 游标分类表按 libclang CursorKind 名称组织为模块数据，无需运行期探测枚举成员。
_DEF_KINDS: dict[str, str] = {
    "CLASS_DECL": "class", "STRUCT_DECL": "class", "UNION_DECL": "class",
    "CLASS_TEMPLATE": "class", "CLASS_TEMPLATE_PARTIAL_SPECIALIZATION": "class",
    "CONCEPT_DECL": "port", "ENUM_DECL": "type", "TYPEDEF_DECL": "type",
    "TYPE_ALIAS_DECL": "type", "TYPE_ALIAS_TEMPLATE_DECL": "type",
    "CXX_METHOD": "method", "CONSTRUCTOR": "method", "DESTRUCTOR": "method",
    "CONVERSION_FUNCTION": "method", "FUNCTION_DECL": "function",
    "FUNCTION_TEMPLATE": "function", "ENUM_CONSTANT_DECL": "const", "VAR_DECL": "const",
}
_STOP_OWNER = frozenset({"TRANSLATION_UNIT", "UNEXPOSED_DECL", "INVALID_FILE", "NO_DECL_FOUND"})

RawRef = namedtuple("RawRef", "path line col role targets external source", defaults=((), "", ""))
TuResult = namedtuple("TuResult", "covered defs refs blinds missing_headers errors", defaults=((),))


def _safe_text(obj: Any, attr: str) -> str:
    # 非 UTF-8 注释或词元会让 libclang 的 utf8 解码抛错，降级为空串避免整仓中断。
    try:
        return getattr(obj, attr) or ""
    except UnicodeDecodeError:
        return ""


@lru_cache(maxsize=1)
def _cindex() -> Any:
    try:
        from clang import cindex as ci
        ci.conf.get_cindex_library()
        return ci
    except ImportError as exc:
        raise ToolError("未安装 Python 绑定 libclang，请先安装 `pip install libclang`。") from exc
    except Exception as exc:
        raise ToolError(f"无法加载 libclang 动态库（{exc}）；请安装 libclang/clang 并在环境中可见。") from exc


def _cursor_key(cur: Any, rel: str) -> str:
    usr = cur.get_usr() or ""
    if not usr or usr == "c:":
        return ""
    if usr.startswith("c:@"):
        return usr
    # 文件局部 USR（static、宏等）只带文件名，补全仓内相对路径防止同名文件冲突。
    return f"c:{rel}@{usr.split('@', 1)[1]}" if usr.startswith("c:") and "@" in usr else f"{rel}::{usr}"


def _span_of(cur: Any) -> Span:
    e = cur.extent
    return (e.start.line, max(0, e.start.column - 1), e.end.line, max(0, e.end.column - 1))


def _unwrap(node: Any) -> Any:
    """剥掉隐式转换与括号，返回里面真正的表达式。"""
    while node is not None and node.kind.name in ("UNEXPOSED_EXPR", "PAREN_EXPR"):
        node = next(node.get_children(), None)
    return node


def _callee_name(cur: Any) -> str:
    toks = (_safe_text(t, "spelling") for t in cur.get_tokens())
    before = list(takewhile(lambda s: s != "(", islice(toks, 16)))
    fallback = "".join(before[:4]) or _safe_text(cur, "spelling") or "<call>"
    return next((t for t in reversed(before) if _IDENT_RE.match(t)), fallback)


def _owner_of(cur: Any) -> tuple[str, bool]:
    parts, in_anon, p = [], False, cur.semantic_parent
    while p is not None and p.kind.name not in _STOP_OWNER:
        if p.kind.name == "NAMESPACE" and not p.spelling:
            in_anon = True
        elif p.kind.name != "LINKAGE_SPEC" and p.spelling and not p.spelling.startswith("("):
            parts.append(p.spelling)
        p = p.semantic_parent
    return "::".join(reversed(parts)), in_anon


def _is_local_var(cur: Any) -> bool:
    sp = cur.semantic_parent
    return cur.kind.name == "VAR_DECL" and sp is not None and (
        sp.kind.name == "COMPOUND_STMT" or _DEF_KINDS.get(sp.kind.name) in ("function", "method")
    )


class _TuReader:
    """读取单个 C/C++ 编译单元的 AST，提取定义、引用与盲区。"""

    def __init__(self, ci: Any, prefix: str, tracked: frozenset[str]) -> None:
        self.ci, self.prefix, self.tracked = ci, prefix, tracked
        self._path_cache: dict[str, str | None] = {}
        self.covered: set[str] = set()
        self.defs: list[tuple[Definition, bool]] = []
        self.refs: list[RawRef] = []
        self.blinds: list[Blind] = []

    def read(self, tu_file: str, args: Sequence[str]) -> TuResult:
        opts = self.ci.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
        try:
            tu = self.ci.Index.create().parse(tu_file, args=list(args), options=opts)
        except (self.ci.TranslationUnitLoadError, OSError) as exc:
            label = self._to_rel(tu_file) or tu_file
            return TuResult(set(), [], [], [], [], [f"libclang 无法解析 {label}：{exc}"])
        for path in (tu_file, *(inc.include.name for inc in tu.get_includes())):
            if rel := self._to_rel(path):
                self.covered.add(rel)
        missing = [
            f"{self._to_rel(tu_file) or tu_file}:{d.location.line}: {sp}"
            for d in tu.diagnostics
            if d.severity >= self.ci.Diagnostic.Error
            and "file not found" in (sp := _safe_text(d, "spelling"))
        ]
        self._walk(tu.cursor, skip_use_usr="", encl_key="")
        return TuResult(self.covered, self.defs, self.refs, self.blinds, missing)

    def _to_rel(self, raw: str | None) -> str | None:
        if not raw:
            return None
        if raw not in self._path_cache:
            norm = posixpath.normpath(raw.replace("\\", "/"))
            if not norm.startswith(self.prefix):
                norm = os.path.realpath(raw).replace("\\", "/")
            rel = normalize_rel_path(norm.removeprefix(self.prefix)) if norm.startswith(self.prefix) else ""
            self._path_cache[raw] = rel if rel in self.tracked else None
        return self._path_cache[raw]

    def _emit_ref(self, rel: str, loc: Any, role: str, ref_cur: Any, encl_key: str) -> None:
        rf = ref_cur.location.file.name if ref_cur.location and ref_cur.location.file else None
        rrel, col = self._to_rel(rf), max(0, loc.column - 1)
        if rrel is None:
            owner, _ = _owner_of(ref_cur)
            nm = ref_cur.spelling or ref_cur.displayname or ""
            if ext := (f"{owner}::{nm}" if owner and nm else nm):
                self.refs.append(RawRef(rel, loc.line, col, role, external=ext, source=encl_key))
            return
        chain, cur_r = [], ref_cur
        get_spec = self.ci.conf.lib.clang_getSpecializedCursorTemplate
        for _ in range(4):
            if (k := _cursor_key(cur_r, rrel)) and k not in chain:
                chain.append(k)
            nxt = get_spec(cur_r)
            if not nxt or nxt.kind.name in ("NO_DECL_FOUND", "INVALID_FILE") or nxt == cur_r:
                break
            cur_r = nxt
        # 隐式默认构造/析构未在源码中声明，回退到所属类型定义避免悬空 target。
        if ref_cur.kind.name in ("CONSTRUCTOR", "DESTRUCTOR") and ref_cur.semantic_parent is not None:
            pk = _cursor_key(ref_cur.semantic_parent, rrel)
            if pk and pk not in chain:
                chain.append(pk)
        if chain:
            self.refs.append(RawRef(rel, loc.line, col, role, tuple(chain), source=encl_key))

    def _classify_def(self, cur: Any) -> str:
        k = cur.kind.name
        kind = _DEF_KINDS.get(k, "")
        if ((kind == "class" or k == "ENUM_DECL") and not cur.is_definition()) or _is_local_var(cur):
            return ""
        if kind == "class":
            is_port = cur.is_abstract_record() or (
                k.startswith("CLASS_TEMPLATE") and any(c.is_pure_virtual_method() for c in cur.get_children())
            )
            return "port" if is_port else "class"
        if kind in ("function", "method") and cur.is_deleted_method():
            return ""
        sp = cur.semantic_parent
        if k == "FUNCTION_TEMPLATE" and sp is not None and _DEF_KINDS.get(sp.kind.name) == "class":
            return "method"
        return kind

    def _on_definition(self, cur: Any, rel: str) -> str:
        kind, sp = self._classify_def(cur), cur.spelling or ""
        if not kind or not sp or sp.startswith("(") or cur.is_anonymous():
            return ""
        name = sp.split("<", 1)[0].strip() if "<" in sp and not sp.startswith("operator<") else sp
        span = _span_of(cur)
        if not name or span[:2] >= span[2:] or not (key := _cursor_key(cur, rel)):
            return ""
        owner, in_anon = _owner_of(cur)
        if cur.access_specifier != self.ci.AccessSpecifier.INVALID:
            pub = cur.access_specifier == self.ci.AccessSpecifier.PUBLIC
        else:
            pub = not in_anon and cur.storage_class != self.ci.StorageClass.STATIC
        is_fn = kind in ("function", "method")
        ret = cur.result_type.spelling if is_fn and cur.result_type else ""
        sig = f"{ret} {cur.displayname or name}".strip() if is_fn else f"{kind} {name}"
        doc, is_test = _safe_text(cur, "raw_comment"), bool(_TEST_RE.search(rel))
        defn = Definition(key, rel, name, kind, span, owner, sig, doc, pub, is_test)
        self.defs.append((defn, cur.is_definition()))
        return key

    def _name_location(self, call: Any, callee: Any) -> Any:
        """跨多行的链式调用记在被调名字所在的行，而不是整个表达式的开头。"""
        for node in call.get_children():
            node = _unwrap(node)
            if node is not None and node.location.file and (ref := node.referenced) is not None and ref == callee:
                return node.location
        return call.location

    def _on_call(self, cur: Any, rel: str, loc: Any, encl_key: str) -> str:
        if (ref := cur.referenced) is not None:
            if _DEF_KINDS.get(ref.kind.name) in ("function", "method"):
                self._emit_ref(rel, self._name_location(cur, ref), "call", ref, encl_key)
                return ref.get_usr() or ""
            if ref.kind.name in ("VAR_DECL", "PARM_DECL", "FIELD_DECL"):
                self.blinds.append(Blind(rel, loc.line, cur.spelling or ref.spelling, "indirect_call"))
            return ""
        c0 = _unwrap(next(cur.get_children(), None))
        if c0 is None:
            return ""
        r0, ck = c0.referenced, c0.kind.name
        ov = next((x for x in (r0, c0) if x is not None and x.kind.name == "OVERLOADED_DECL_REF"), None)
        if ov is not None:
            lib = self.ci.conf.lib
            n_ov = lib.clang_getNumOverloadedDecls(ov)
            # 限定名与成员调用不触发 ADL，唯一重载候选可以确定；其余记为 Blind。
            has_qual = ck == "MEMBER_REF_EXPR" or any(
                x.kind.name in ("NAMESPACE_REF", "TYPE_REF", "TEMPLATE_REF") for x in c0.get_children()
            )
            if n_ov == 1 and has_qual:
                self._emit_ref(rel, loc, "call", lib.clang_getOverloadedDecl(ov, 0), encl_key)
            else:
                reason = "dependent_adl" if n_ov == 0 else "dependent_overload"
                self.blinds.append(Blind(rel, loc.line, ov.spelling or _callee_name(cur), reason))
            return ""
        # 模板内 `int(x)` 会暴露为无目标 CALL_EXPR，过滤基本类型强转与临时类型构造。
        if (ck in ("MEMBER_REF_EXPR", "DECL_REF_EXPR") and r0 is None) or (
            ck not in ("TYPE_REF", "TEMPLATE_REF", "NAMESPACE_REF", "LAMBDA_EXPR")
            and next((t.spelling for t in cur.get_tokens()), "") not in _PRIMITIVE_TOKS
        ):
            self.blinds.append(Blind(rel, loc.line, _callee_name(cur), "dependent_call"))
        return ""

    def _walk(self, cur: Any, *, skip_use_usr: str, encl_key: str) -> None:
        loc = cur.location
        rel = self._to_rel(loc.file.name) if loc and loc.file else None
        if rel is None:
            if cur.kind.name == "TRANSLATION_UNIT":
                for ch in cur.get_children():
                    self._walk(ch, skip_use_usr="", encl_key="")
            return
        self.covered.add(rel)
        k = cur.kind.name
        if k == "INCLUSION_DIRECTIVE":
            try:
                inc_f = cur.get_included_file()  # 头文件缺失时 clang.cindex 会抛 AssertionError
            except AssertionError:
                inc_f = None
            inc_rel = self._to_rel(inc_f.name) if inc_f else None
            if inc_rel or cur.spelling:
                tgt, ext = ((inc_rel,), "") if inc_rel else ((), cur.spelling)
                self.refs.append(RawRef(rel, loc.line, max(0, loc.column - 1), "import", tgt, ext))
            return
        if k == "MACRO_DEFINITION":
            name, span = cur.spelling or "", _span_of(cur)
            if name and span[:2] < span[2:] and (key := _cursor_key(cur, rel)):
                t = list(islice(cur.get_tokens(), 2))
                is_fn = len(t) == 2 and t[1].spelling == "(" and t[0].extent.end == t[1].extent.start
                mk, is_t = ("function" if is_fn else "const"), bool(_TEST_RE.search(rel))
                self.defs.append((Definition(key, rel, name, mk, span, is_test=is_t), True))
            return
        if k == "MACRO_INSTANTIATION":
            ref = cur.referenced
            if ref and ref.location and ref.location.file and self._to_rel(ref.location.file.name):
                self._emit_ref(rel, loc, "macro", ref, encl_key)
            return

        next_encl = self._on_definition(cur, rel) or encl_key
        child_skip = skip_use_usr if k in ("UNEXPOSED_EXPR", "PAREN_EXPR") else ""
        if k == "CXX_BASE_SPECIFIER" and (ref := cur.referenced) is not None:
            self._emit_ref(rel, loc, "inherit", ref, next_encl)
            child_skip = ref.get_usr() or ""
        elif k == "CALL_EXPR":
            child_skip = self._on_call(cur, rel, loc, next_encl)
        elif (
            k in ("TYPE_REF", "TEMPLATE_REF", "DECL_REF_EXPR", "MEMBER_REF_EXPR")
            and (ref := cur.referenced)
            and ref.kind.name in _DEF_KINDS
            and not _is_local_var(ref)
            and not (skip_use_usr and (ref.get_usr() or "") == skip_use_usr)
        ):
            self._emit_ref(rel, loc, "use", ref, next_encl)
        # `= default` 的函数体是编译器补出来的，源码里没有对应的位置。
        no_body = _DEF_KINDS.get(k) == "method" and cur.is_default_method()
        for ch in cur.get_children():
            if not (no_body and ch.kind.name == "COMPOUND_STMT"):
                self._walk(ch, skip_use_usr=child_skip, encl_key=next_encl)


def _parse_tu(task: tuple[str, tuple[str, ...], str, frozenset[str]]) -> TuResult:
    return _TuReader(_cindex(), task[2], task[3]).read(task[0], task[1])


def _resolve_references(raw_refs: Sequence[RawRef], defs: Mapping[str, Definition]) -> list[Reference]:
    ref_set: set[Reference] = set()
    for raw in raw_refs:
        if raw.role == "import":
            tgt = raw.targets[0] if raw.targets else ""
            if tgt or raw.external:
                ref_set.add(Reference(raw.path, raw.line, raw.col, "import", tgt, raw.external))
            continue
        d = defs.get(raw.source) if raw.source else None
        in_def = d is not None and d.path == raw.path and d.span[:2] <= (raw.line, raw.col) < d.span[2:]
        source = "" if (d is None or in_def) else d.key
        if raw.targets and (hit := next((k for k in raw.targets if k in defs), "")):
            kind, role = defs[hit].kind, raw.role
            if role == "macro":
                role = "call" if kind == "function" else "use"
            elif role == "inherit" and kind == "port":
                role = "implement"
            ref_set.add(Reference(raw.path, raw.line, raw.col, role, target=hit, source=source))
        elif raw.external:
            ref_set.add(Reference(raw.path, raw.line, raw.col, raw.role, "", raw.external, source))
    return sorted(ref_set, key=lambda r: (r.path, r.line, r.col, r.role, r.target, r.external, r.source))


def merge_tu_results(
    tracked_files: Sequence[str], tu_results: Iterable[TuResult], *, warnings: Sequence[str] = ()
) -> Program:
    """合并多编译单元结果：声明定义合一、多 TU 去重、登记测试区与未覆盖文件。"""
    covered: set[str] = set()
    merged: dict[str, tuple[Definition, bool]] = {}
    raw_refs: list[RawRef] = []
    blind_set: set[Blind] = set()
    missing_hdrs: set[str] = set()
    tu_errors: list[str] = []
    for res in tu_results:
        covered.update(res.covered)
        for defn, is_def in res.defs:
            prev = merged.get(defn.key)
            if prev is None:
                merged[defn.key] = (defn, is_def)
            elif is_def and not prev[1]:
                d = replace(defn, doc=defn.doc or prev[0].doc, is_public=defn.is_public and prev[0].is_public)
                merged[defn.key] = (d, True)
            elif not is_def and prev[1] and not prev[0].doc and defn.doc:
                merged[defn.key] = (replace(prev[0], doc=defn.doc), True)
        raw_refs.extend(res.refs)
        blind_set.update(res.blinds)
        missing_hdrs.update(res.missing_headers)
        tu_errors.extend(res.errors)

    out_warnings = [*warnings, *tu_errors]
    if missing_hdrs:
        uniq = sorted(missing_hdrs)
        msg = f"共 {len(uniq)} 处头文件未找到（如：{'; '.join(uniq[:3])}）；请检查编译数据库与内置头。"
        out_warnings.append(msg)
    covered_files = sorted(f for f in tracked_files if f in covered)
    def_map = {k: d for k, (d, _) in merged.items()}
    defs = sorted(def_map.values(), key=lambda d: (d.path, d.span, d.key))
    refs = _resolve_references(raw_refs, def_map)
    blinds = sorted(blind_set, key=lambda b: (b.path, b.line, b.name, b.reason))
    max_ln: dict[str, int] = {}
    for d in defs:
        max_ln[d.path] = max(max_ln.get(d.path, 0), d.span[2])
    for item in (*refs, *blinds):
        max_ln[item.path] = max(max_ln.get(item.path, 0), item.line)
    test_regions = {r: [(1, ln)] for r in covered_files if _TEST_RE.search(r) and (ln := max_ln.get(r, 0)) > 0}
    unc_msg = "未被 compile_commands.json 中任何编译单元覆盖"
    uncovered = {f: unc_msg for f in sorted(tracked_files) if f not in covered}
    return Program(covered_files, defs, refs, blinds, uncovered, test_regions, out_warnings)


class ClangAdapter:
    """基于 libclang 与 compile_commands.json 的 C/C++ 适配器。"""

    name: str = "clang"
    lang: str = "cpp"
    extensions: tuple[str, ...] = CPP_EXTENSIONS

    def version(self, request: Request) -> str:
        ci = _cindex()
        fn = ci.conf.lib.clang_getClangVersion
        fn.restype, fn.argtypes = ci._CXString, []
        return str(ci._CXString.from_result(fn()))

    def inputs(self, request: Request) -> Iterable[str]:
        root = request.repo_root.resolve()
        found = cc.find_compile_commands(root, explicit=request.options.get("compile_commands"))
        if found is None:
            return ()
        if found.is_relative_to(root):
            return (normalize_rel_path(found.relative_to(root).as_posix()),)
        return (str(found),)

    def analyze(self, request: Request) -> Program:
        ver, root = self.version(request), request.repo_root.resolve()
        cc_path = cc.find_compile_commands(root, explicit=request.options.get("compile_commands"))
        if cc_path is None:
            raise ToolError(
                "未找到 compile_commands.json；请用 cmake/bear 生成或在 tools.cpp.compile_commands 指定。"
            )
        entries = cc.read_compile_database(cc_path)
        hdr_args, hdr_warn = cc.find_resource_headers(ver, request.options)
        tracked = frozenset(normalize_rel_path(f) for f in request.files)
        repo_prefix = root.as_posix().rstrip("/") + "/"
        units = cc.build_compile_units(entries, cc_path.parent, root, tracked, extra_args=hdr_args)
        tasks = [(fp.as_posix(), args, repo_prefix, tracked) for fp, _, args in units]
        jobs = min(int(request.options.get("jobs", os.cpu_count() or 1)), 6, len(tasks))
        if jobs > 1:
            # libclang 初始化后会拉起内部线程，用 spawn 避免 fork 死锁。
            try:
                with ProcessPoolExecutor(jobs, mp_context=multiprocessing.get_context("spawn")) as pool:
                    results = list(pool.map(_parse_tu, tasks))
            except BrokenProcessPool as exc:
                raise ToolError(f"clang 并行解析子进程异常终止：{exc}") from exc
        else:
            results = [_parse_tu(t) for t in tasks]
        return merge_tu_results(sorted(tracked), results, warnings=[hdr_warn] if hdr_warn else ())
