"""反过度抽象上界诊断（A6–A8）与防耦合下界联动守卫（Hysteresis Guard）。

设计哲学（不对称上下界）：
- 下界（K1–K8 门禁与 A2–A5 解耦拆分建议）守住防跨层耦合与防巨石底线；
- 上界（A1 与本模块 A6–A8）一律作为非阻断建议输出，自动豁免六边形边界角色（`THIN_BY_DESIGN`）
  与拥有单测多态替身的抽象，并通过 A8/A5 缓冲带防止“拆了报碎片、合了报巨石”的左右互搏。
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from codekeel.check.model import DEPENDENCY_KINDS, RuleContext
from codekeel.config import is_cpp_path
from codekeel.view.impact import is_test_file

# 与 advice.py 对齐的边界角色和防震荡参数默认值
DEFAULT_THIN_BY_DESIGN: frozenset[str] = frozenset({"契约", "端口", "适配", "接口", "组合根"})
DEFAULT_MIN_LCOM4_LOC = 400

# A7：直线转交链最少跳数（F0 -> F1 -> F2 -> F3 为 3 跳，至少 2 个连续单进单出中间跳板）
MIN_CHAIN_HOPS = 3
MIN_CHAIN_MIDDLEMEN = 2
MAX_MIDDLEMAN_STATEMENTS = 4
MAX_MIDDLEMAN_CALLS = 2
MAX_MIDDLEMAN_CODE_LINES = 12

# A8：只服务一处的碎片文件阈值与上下界防震荡守卫（低于 A5 的 400 行留足 20% 缓冲带）
MAX_FRAGMENT_CODE_LOC = 40
MAX_FRAGMENT_PUBLIC_SYMBOLS = 2
HYSTERESIS_MERGE_MAX_LOC = 320

_DATA_OR_ERROR_BASES: frozenset[str] = frozenset(
    {
        "TypedDict",
        "NamedTuple",
        "Enum",
        "IntEnum",
        "StrEnum",
        "Flag",
        "IntFlag",
        "BaseModel",
        "Exception",
        "BaseException",
        "Error",
        "ValueError",
        "TypeError",
        "RuntimeError",
        "KeyError",
        "LookupError",
        "OSError",
    }
)
_LIFECYCLE_OR_DUNDER: frozenset[str] = frozenset(
    {
        "__init__",
        "__new__",
        "__del__",
        "__repr__",
        "__str__",
        "__eq__",
        "__ne__",
        "__lt__",
        "__le__",
        "__gt__",
        "__ge__",
        "__hash__",
        "__len__",
        "__bool__",
        "__iter__",
        "__next__",
        "__enter__",
        "__exit__",
        "__aenter__",
        "__aexit__",
        "__post_init__",
        "__getattr__",
        "__setattr__",
        "__getitem__",
        "__setitem__",
        "constructor",
        "toString",
        "valueOf",
        "toJSON",
    }
)
_MIDDLEMAN_SKIP_DECORATORS: frozenset[str] = frozenset(
    {
        "contextmanager",
        "asynccontextmanager",
        "property",
        "cached_property",
        "abstractmethod",
        "overload",
        "route",
        "get",
        "post",
        "put",
        "delete",
        "patch",
        "command",
        "tool",
        "task",
        "fixture",
        "handler",
        "subscribe",
        "on",
    }
)
_ENTRY_OR_BARREL_NAMES: frozenset[str] = frozenset(
    {
        "__init__.py",
        "__main__.py",
        "index.ts",
        "index.tsx",
        "index.mts",
        "index.cts",
        "index.d.ts",
        "mod.ts",
        "conftest.py",
    }
)
_TEST_DOUBLE_NAME_RE = re.compile(
    r"(?:^|_)(?:fake|stub|mock|dummy|spy|inmemory|duck|recording|test)"
    r"|(?:Fake|Stub|Mock|Dummy|Spy|InMemory|Duck|Recording)"
)
_DI_HOOK_PREFIXES: tuple[str, ...] = ("configure_", "register_", "set_", "install_")
_TS_CONTROL_FLOW_RE = re.compile(
    r"\b(?:if|else\s+if|for|while|do|switch|case|try|catch|throw|yield)\b|&&|\|\||\?\?|\?(?!\.)"
)
_TS_MUTATION_RE = re.compile(r"\bthis\.[A-Za-z_$][A-Za-z0-9_$]*\s*(?:=|\+=|-=|\*=|/=)|(?<![=!<>])=(?![=>])")
_TS_CALL_RE = re.compile(r"\b[A-Za-z_$][A-Za-z0-9_$]*\s*\(")
_TS_STRING_OR_COMMENT_RE = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`"
)


@dataclass(frozen=True)
class UpperBoundFinding:
    """单条反过度抽象上界建议事实载体（与 `Advice` 同构，无反向依赖）。"""

    rule: str
    about: tuple[str, ...]
    facts: tuple[str, ...]
    metadata: dict[str, Any] = field(default_factory=dict)


def _file_of(node_id: str) -> str:
    return node_id.split("::", 1)[0]


def _short_name(dotted: str) -> str:
    return dotted.rsplit(".", 1)[-1]


def _decorator_leaf(dec: str) -> str:
    head = dec.split("(", 1)[0].strip()
    return _short_name(head)


def _is_thin_by_design(path: str, rules: RuleContext, thin_roles: frozenset[str]) -> bool:
    sub = rules.config.subsystems.get(rules.subsystem_of(path))
    return sub is not None and sub.role in thin_roles


def _is_tooling_role(path: str, rules: RuleContext) -> bool:
    sub = rules.config.subsystems.get(rules.subsystem_of(path))
    return sub is not None and sub.role == "工具"


def _read_text_cached(path: str, repo_root: Path, cache: dict[str, str]) -> str:
    if path not in cache:
        abs_path = repo_root / path
        if abs_path.is_file():
            try:
                cache[path] = abs_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                cache[path] = ""
        else:
            cache[path] = ""
    return cache[path]


def _parse_py_ast_cached(path: str, repo_root: Path, text_cache: dict[str, str], ast_cache: dict[str, ast.Module | None]) -> ast.Module | None:
    if path not in ast_cache:
        text = _read_text_cached(path, repo_root, text_cache)
        if not text:
            ast_cache[path] = None
        else:
            try:
                ast_cache[path] = ast.parse(text, filename=path)
            except SyntaxError:
                ast_cache[path] = None
    return ast_cache[path]


_PY_EFFECT_CALL_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "write_text",
        "write_bytes",
        "unlink",
        "mkdir",
        "rmdir",
        "rmtree",
        "execute",
        "executemany",
        "commit",
        "run",
        "Popen",
        "check_call",
        "check_output",
    }
)


def _ast_expr_dotted(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        parent = _ast_expr_dotted(expr.value)
        return f"{parent}.{expr.attr}" if parent else expr.attr
    if isinstance(expr, ast.Subscript):
        return _ast_expr_dotted(expr.value)
    if isinstance(expr, ast.Call):
        return _ast_expr_dotted(expr.func)
    return ""


def _py_fn_has_detected_effects(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            callee = _ast_expr_dotted(node.func)
            leaf = callee.rsplit(".", 1)[-1] if callee else ""
            if leaf in _PY_EFFECT_CALL_NAMES:
                return ("effect",)
    return ()


def _synthesize_py_symbols_from_ast(tree: ast.Module) -> list[dict[str, Any]]:
    """Synthesize A6/A7/A8 symbol metadata directly from Python AST for `from_program` files."""
    out: list[dict[str, Any]] = []

    def _walk(stmts: list[ast.stmt], parent_qual: str | None, in_class: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                qual = f"{parent_qual}.{stmt.name}" if parent_qual else stmt.name
                bases = [b for b in (_ast_expr_dotted(base) for base in stmt.bases) if b]
                decs = [d for d in (_ast_expr_dotted(dec) for dec in stmt.decorator_list) if d]
                base_shorts = {_short_name(b) for b in bases}
                has_abc_meta = any(
                    kw.arg == "metaclass" and _short_name(_ast_expr_dotted(kw.value)) == "ABCMeta"
                    for kw in stmt.keywords
                )
                has_abs_method = False
                for ch in stmt.body:
                    if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        ch_decs = {_decorator_leaf(_ast_expr_dotted(d)) for d in ch.decorator_list}
                        if "abstractmethod" in ch_decs:
                            has_abs_method = True
                            break
                is_abs_or_proto = bool(
                    base_shorts & {"Protocol", "ABC", "ABCMeta"} or has_abc_meta or has_abs_method
                )
                out.append(
                    {
                        "qualname": qual,
                        "parent_qualname": parent_qual,
                        "name": stmt.name,
                        "kind": "class",
                        "bases": bases,
                        "decorators": decs,
                        "is_abstract_or_protocol": is_abs_or_proto,
                        "detected_effects": (),
                    }
                )
                _walk(stmt.body, qual, True)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{parent_qual}.{stmt.name}" if parent_qual else stmt.name
                decs = [d for d in (_ast_expr_dotted(dec) for dec in stmt.decorator_list) if d]
                out.append(
                    {
                        "qualname": qual,
                        "parent_qualname": parent_qual,
                        "name": stmt.name,
                        "kind": "method" if in_class else "function",
                        "bases": [],
                        "decorators": decs,
                        "is_abstract_or_protocol": False,
                        "detected_effects": _py_fn_has_detected_effects(stmt),
                    }
                )
                _walk(stmt.body, qual, False)

    _walk(tree.body, None, False)
    return out


def _symbols_for_file(
    path: str,
    lang: str,
    facts: dict[str, Any],
    rules: RuleContext,
    text_cache: dict[str, str],
    ast_cache: dict[str, ast.Module | None],
) -> list[dict[str, Any]]:
    """Return builtin `facts['symbols']`, or AST-synthesized symbols for Python `from_program` files."""
    if not facts.get("from_program"):
        return list(facts.get("symbols") or ())
    if lang != "python":
        return []
    tree = _parse_py_ast_cached(path, rules.repo_root, text_cache, ast_cache)
    return _synthesize_py_symbols_from_ast(tree) if tree is not None else []


# ---------------------------------------------------------------------------
# A6: 单一实现的内部抽象 (Single-Implementation Internal Abstraction)
# ---------------------------------------------------------------------------


def _is_py_data_or_error_class(sym: dict[str, Any]) -> bool:
    bases = [_short_name(str(b)) for b in sym.get("bases", ())]
    for b in bases:
        if b in _DATA_OR_ERROR_BASES or b.endswith(("Error", "Exception")):
            return True
    for dec in sym.get("decorators", ()):
        if _decorator_leaf(str(dec)) == "dataclass":
            return True
    return False


def _class_behavior_methods(
    class_id: str,
    symbols_by_path: dict[str, list[dict[str, Any]]],
) -> tuple[set[str], bool]:
    """Return `(behavior_method_names, has_abstractmethod)` for a class/port symbol."""
    path, _, qual = class_id.partition("::")
    methods: set[str] = set()
    has_abstract_method = False
    for sym in symbols_by_path.get(path, ()):
        if sym.get("kind") != "method" or sym.get("parent_qualname") != qual:
            continue
        mname = str(sym.get("name") or "")
        if not mname:
            continue
        decs = {_decorator_leaf(str(d)) for d in sym.get("decorators", ())}
        if "abstractmethod" in decs:
            has_abstract_method = True
        if mname == "__call__" or (not mname.startswith("__") and mname not in _LIFECYCLE_OR_DUNDER):
            methods.add(mname)
    return methods, has_abstract_method


def _is_candidate_behavior_abstraction(
    node_id: str,
    lang: str,
    sym: dict[str, Any],
    symbols_by_path: dict[str, list[dict[str, Any]]],
) -> tuple[bool, bool, set[str]]:
    """Return `(is_abstraction, is_structural_protocol, required_behavior_methods)`."""
    if lang == "python":
        if sym.get("kind") != "class" or not sym.get("is_abstract_or_protocol"):
            return False, False, set()
        if _is_py_data_or_error_class(sym):
            return False, False, set()
        bases = {_short_name(str(b)) for b in sym.get("bases", ())}
        is_protocol = "Protocol" in bases
        methods, has_abstractmethod = _class_behavior_methods(node_id, symbols_by_path)
        if not methods:
            # 排除纯属性 Protocol 或无行为方法的标记类
            return False, False, set()
        if is_protocol or has_abstractmethod or "ABC" in bases or "ABCMeta" in bases:
            return True, is_protocol, methods
        return False, False, set()

    if lang == "typescript":
        # extract/typescript.py 已将纯字段 interface 归为 `type`，
        # 仅将 `abstract class` 和含方法签名的 `interface` 归为 `port` 且 `is_abstract=True`。
        if sym.get("kind") != "port" or not sym.get("is_abstract"):
            return False, False, set()
        sig = str(sym.get("signature") or "")
        is_iface = sig.startswith("interface ")
        methods, _ = _class_behavior_methods(node_id, symbols_by_path)
        if is_iface and not methods:
            # 排除仅有函数属性回调（如 React Props `onClose?: () => void`）的数据接口
            return False, False, set()
        return True, is_iface, methods

    return False, False, set()


def _test_file_mocks_abstraction(
    test_path: str,
    abstract_name: str,
    repo_root: Path,
    text_cache: dict[str, str],
) -> bool:
    text = _read_text_cached(test_path, repo_root, text_cache)
    if not text or abstract_name not in text:
        return False
    escaped = re.escape(abstract_name)
    pattern = re.compile(
        rf"\b(?:spec|spec_set)\s*=\s*{escaped}\b"
        rf"|\b(?:create_autospec|Mock|MagicMock|AsyncMock)\s*\(\s*{escaped}\b"
    )
    return bool(pattern.search(text))


def _is_k5_dip_protected(
    abs_sub_id: str,
    impl_sub_id: str,
    rules: RuleContext,
    thin_roles: frozenset[str],
) -> bool:
    """A6↔K5 依赖倒置（DIP）防震荡守卫：若删掉抽象会导致违反 K5 分层/白名单或把内层直接绑死到外层适配器/存储，自动豁免。"""
    if not abs_sub_id or not impl_sub_id or abs_sub_id == impl_sub_id:
        return False
    abs_sub = rules.config.subsystems.get(abs_sub_id)
    impl_sub = rules.config.subsystems.get(impl_sub_id)
    if abs_sub is None or impl_sub is None:
        return False
    # 1. 层号倒置（K5 方向规则）：内层（低层）不能直接依赖外层（高层）的具体实现
    if abs_sub.layer is not None and impl_sub.layer is not None and impl_sub.layer > abs_sub.layer:
        return True
    # 2. may_use 白名单（K5 显式边界）：抽象所在子系统禁止直接依赖实现所在子系统
    if abs_sub.may_use is not None and impl_sub_id not in abs_sub.may_use:
        return True
    # 3. 六边形基础设施实现：内层定义端口、独立的外层适配/接口/存储/组合根提供实现
    return impl_sub.role in thin_roles or impl_sub.role == "存储"


def find_single_impl_abstractions(
    rules: RuleContext,
    *,
    thin_roles: frozenset[str] = DEFAULT_THIN_BY_DESIGN,
) -> Iterator[UpperBoundFinding]:
    """A6：非边界子系统中全仓仅 1 个生产实现、且无测试替身的内部抽象接口/抽象基类。"""
    symbols_by_path: dict[str, list[dict[str, Any]]] = {}
    sym_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
    text_cache: dict[str, str] = {}
    ast_cache: dict[str, ast.Module | None] = {}
    for path, (lang, facts) in rules.facts_by_path.items():
        syms = _symbols_for_file(path, lang, facts, rules, text_cache, ast_cache)
        symbols_by_path[path] = syms
        for s in syms:
            qual = s.get("qualname")
            if qual:
                sym_by_id[f"{path}::{qual}"] = (lang, s)

    # 1. 识别全仓所有抽象节点（包含边界与非边界，便于判断子类本身是否仍是抽象基类）
    abstract_info: dict[str, tuple[str, bool, set[str]]] = {}  # id -> (lang, is_structural, req_methods)
    for nid, (lang, sym) in sym_by_id.items():
        node = rules.nodes.get(nid)
        if node is None or node.is_planned:
            continue
        is_abs, is_struct, req_methods = _is_candidate_behavior_abstraction(nid, lang, sym, symbols_by_path)
        if is_abs:
            abstract_info[nid] = (lang, is_struct, req_methods)

    if not abstract_info:
        return

    # 2. 反向构建 implement / inherit 边与引用文件表
    direct_subs: dict[str, set[str]] = {}
    referencing_files: dict[str, set[str]] = {}  # abstract_id -> {files referencing symbol}
    file_importers: dict[str, set[str]] = {}  # target_file -> {files referencing anything in target_file}
    di_wired_files: set[str] = set()  # files whose configure_*/register_*/set_*/install_* hook is called by THIN_BY_DESIGN
    for e in rules.edges:
        dst = e["dst"]
        src = e["src"]
        kind = e["kind"]
        src_path = e["path"]
        dst_file = _file_of(dst)
        if kind in ("implement", "inherit") and dst in abstract_info:
            direct_subs.setdefault(dst, set()).add(src)
        if dst in abstract_info:
            referencing_files.setdefault(dst, set()).add(src_path)
        if dst_file and src_path and src_path != dst_file:
            file_importers.setdefault(dst_file, set()).add(src_path)
        if kind == "call" and not is_test_file(src_path) and _is_thin_by_design(src_path, rules, thin_roles):
            dst_node = rules.nodes.get(dst)
            if dst_node is not None and dst_node.kind in ("function", "method") and dst_node.name.startswith(_DI_HOOK_PREFIXES):
                di_wired_files.add(dst_node.path)

    # 预计算全仓具体类的方法集合，用于支持 Python Protocol / TS interface 的鸭子类型与跨层 DIP 实现识别
    concrete_class_methods: dict[str, tuple[str, str, set[str]]] = {}  # cls_id -> (path, name, methods)
    for nid, (lang, sym) in sym_by_id.items():
        if nid in abstract_info:
            continue
        if sym.get("kind") != "class":
            continue
        node = rules.nodes.get(nid)
        if node is None or node.is_planned:
            continue
        methods, _ = _class_behavior_methods(nid, symbols_by_path)
        if methods:
            concrete_class_methods[nid] = (node.path, node.name, methods)

    def _collect_concrete_descendants(root_abs: str) -> set[str]:
        found: set[str] = set()
        stack = list(direct_subs.get(root_abs, ()))
        visited: set[str] = {root_abs}
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            if cur in abstract_info:
                stack.extend(direct_subs.get(cur, ()))
            else:
                node = rules.nodes.get(cur)
                if node is not None and not node.is_planned and node.kind == "class":
                    found.add(cur)
        return found

    findings: list[tuple[str, UpperBoundFinding]] = []
    for abs_id in sorted(abstract_info):
        abs_node = rules.nodes.get(abs_id)
        if abs_node is None or is_test_file(abs_node.path) or is_cpp_path(abs_node.path):
            continue
        sub_id = rules.subsystem_of(abs_node.path)
        if rules.has_yaml and (not sub_id or sub_id == "unassigned"):
            continue
        if _is_thin_by_design(abs_node.path, rules, thin_roles) or _is_tooling_role(abs_node.path, rules):
            continue

        lang, is_struct, req_methods = abstract_info[abs_id]
        # 跳过已由外层边界（接口/适配/组合根）通过 configure_*/register_* 注入外部库实现的结构化 Protocol
        if is_struct and abs_node.path in di_wired_files:
            continue

        concrete_impls = _collect_concrete_descendants(abs_id)
        prod_impls = {cid for cid in concrete_impls if not is_test_file(_file_of(cid))}
        test_impls = {cid for cid in concrete_impls if is_test_file(_file_of(cid))}

        sym_ref_files = referencing_files.get(abs_id, set()) | {abs_node.path}
        mod_ref_files = sym_ref_files | file_importers.get(abs_node.path, set())

        # 鸭子类型/结构化子类型补充（Python Protocol 与 TS 行为 interface）：
        # - 生产侧：多方法 Protocol (>=2) 允许跨模块零导入的结构化实现（如六边形 DIP 持久化适配器）；
        #   单方法 Protocol 仅在引用该模块的范围内做结构化匹配，避免撞名误排除。
        # - 测试侧：凡满足全部行为方法（多方法 Protocol 或导入该模块/具替身命名），或替身类覆盖 >= 2 个行为方法（部分桩），即视为测试替身。
        if is_struct and req_methods:
            for cid, (cpath, cname, cmethods) in concrete_class_methods.items():
                if rules.has_yaml and not is_test_file(cpath) and rules.subsystem_of(cpath) == "unassigned":
                    continue
                if is_test_file(cpath):
                    full_match = req_methods.issubset(cmethods)
                    is_named_double = bool(_TEST_DOUBLE_NAME_RE.search(cname))
                    if (
                        full_match and (len(req_methods) >= 2 or cpath in mod_ref_files or is_named_double)
                    ) or (
                        is_named_double and len(req_methods) >= 3 and len(req_methods & cmethods) >= 2
                    ):
                        test_impls.add(cid)
                else:
                    if req_methods.issubset(cmethods) and (len(req_methods) >= 2 or cpath in sym_ref_files):
                        prod_impls.add(cid)

        # 必须恰好仅有 1 个生产实现且 0 个测试实现类
        if len(prod_impls) != 1 or test_impls:
            continue

        # 再检查测试文件中是否使用 Mock(spec=Abs) / create_autospec(Abs) 等测试替身
        test_ref_files = [p for p in mod_ref_files if is_test_file(p)]
        if any(_test_file_mocks_abstraction(tp, abs_node.name, rules.repo_root, text_cache) for tp in test_ref_files):
            continue

        only_impl = next(iter(prod_impls))
        impl_sub_id = rules.subsystem_of(_file_of(only_impl))
        # A6↔K5 联动防震荡守卫：依赖倒置端口（跨层/受 may_use 保护/由独立适配器或存储实现）自动豁免
        if _is_k5_dip_protected(sub_id, impl_sub_id, rules, thin_roles):
            continue
        sub_label = sub_id or "unassigned"
        sub_cfg = rules.config.subsystems.get(sub_label)
        role_note = f"{sub_label}（{sub_cfg.role}）" if (sub_cfg and sub_cfg.role) else sub_label
        kind_label = "Protocol" if (lang == "python" and is_struct) else ("interface" if (lang == "typescript" and is_struct) else "抽象基类")
        facts = (
            f"内部{kind_label} {abs_node.name}（所属 {role_note}）在全仓生产代码中仅有 1 个具体实现：{only_impl}",
            "测试代码中未发现第二个实现类或测试替身（Fake/Stub/Mock）",
        )
        findings.append(
            (
                abs_id,
                UpperBoundFinding(
                    rule="A6",
                    about=(abs_id,),
                    facts=facts,
                    metadata={
                        "abstract": abs_id,
                        "abstract_kind": kind_label,
                        "implementation": only_impl,
                        "subsystem": sub_label,
                        "lang": lang,
                    },
                ),
            )
        )

    for _, finding in sorted(findings, key=lambda item: item[0]):
        yield finding


# ---------------------------------------------------------------------------
# A7: 多层直线转交链 (Multi-Hop Pass-Through Chain)
# ---------------------------------------------------------------------------


def _build_py_func_ast_index(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    out: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def _walk(stmts: list[ast.stmt], scope: str | None) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                qual = f"{scope}.{stmt.name}" if scope else stmt.name
                _walk(stmt.body, qual)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{scope}.{stmt.name}" if scope else stmt.name
                out[qual] = stmt
                _walk(stmt.body, qual)

    _walk(tree.body, None)
    return out


def _strip_py_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _is_py_simple_passthrough_body(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True iff `fn` has zero substantive branching/state-mutation and simply forwards."""
    stmts = _strip_py_docstring(fn.body)
    if not (1 <= len(stmts) <= MAX_MIDDLEMAN_STATEMENTS):
        return False

    # 跳过纯空占位函数
    if len(stmts) == 1 and isinstance(stmts[0], ast.Pass):
        return False

    branch_or_complex = (
        ast.If,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.Try,
        ast.With,
        ast.AsyncWith,
        ast.Match,
        ast.IfExp,
        ast.ListComp,
        ast.SetComp,
        ast.DictComp,
        ast.GeneratorExp,
        ast.BoolOp,
        ast.Raise,
        ast.Yield,
        ast.YieldFrom,
        ast.Lambda,
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
    )
    if hasattr(ast, "TryStar"):
        branch_or_complex = (*branch_or_complex, ast.TryStar)

    container_packing = (ast.Dict, ast.List, ast.Tuple, ast.Set)
    call_count = 0
    for stmt in stmts:
        # 禁止对属性或下标写状态（如 self.x = ...、d[k] = ...、x += ...）
        if isinstance(stmt, ast.AugAssign):
            return False
        if isinstance(stmt, ast.Assign):
            if any(not isinstance(t, ast.Name) for t in stmt.targets):
                return False
            if any(isinstance(sub, container_packing) for sub in ast.walk(stmt.value)):
                return False
        elif isinstance(stmt, ast.AnnAssign):
            if not isinstance(stmt.target, ast.Name):
                return False
            if stmt.value is not None and any(isinstance(sub, container_packing) for sub in ast.walk(stmt.value)):
                return False
        elif not isinstance(stmt, (ast.Return, ast.Expr)):
            return False

        for node in ast.walk(stmt):
            if isinstance(node, branch_or_complex):
                return False
            if isinstance(node, ast.Call):
                call_count += 1
                # 与 A1 透传口径对齐：若向被调方构造新的结构化容器参数（如 context={"channel": ...}），
                # 属于协议/参数打包适配，不视为纯传话筒跳板。
                for arg_expr in (*node.args, *(kw.value for kw in node.keywords)):
                    if any(isinstance(sub, container_packing) for sub in ast.walk(arg_expr)):
                        return False

    if not (1 <= call_count <= MAX_MIDDLEMAN_CALLS):
        return False

    first_line = stmts[0].lineno
    last_line = stmts[-1].end_lineno or stmts[-1].lineno
    return (last_line - first_line + 1) <= MAX_MIDDLEMAN_CODE_LINES


def _is_ts_simple_passthrough_body(
    path: str,
    line_start: int,
    line_end: int,
    repo_root: Path,
    text_cache: dict[str, str],
) -> bool:
    """Heuristic AST-free low-complexity pass-through check for TypeScript functions/methods."""
    text = _read_text_cached(path, repo_root, text_cache)
    if not text or line_start <= 0 or line_end < line_start:
        return False
    lines = text.splitlines()
    snippet_lines = lines[line_start - 1 : min(len(lines), line_end)]
    non_empty = [ln.strip() for ln in snippet_lines if ln.strip() and not ln.strip().startswith(("//", "/*", "*"))]
    if len(non_empty) > MAX_MIDDLEMAN_CODE_LINES + 2:
        return False

    snippet = "\n".join(snippet_lines)
    # 剥离注释与字符串字面量，提取函数体（`{...}` 或 `=> ...`）
    cleaned = _TS_STRING_OR_COMMENT_RE.sub(" ", snippet)
    brace_idx = cleaned.find("{")
    arrow_idx = cleaned.find("=>")
    if brace_idx != -1 and (arrow_idx == -1 or brace_idx < arrow_idx or cleaned[arrow_idx + 2 :].lstrip().startswith("{")):
        body = cleaned[brace_idx + 1 :]
        rbrace = body.rfind("}")
        if rbrace != -1:
            body = body[:rbrace]
    elif arrow_idx != -1:
        body = cleaned[arrow_idx + 2 :]
    else:
        return False

    if _TS_CONTROL_FLOW_RE.search(body):
        return False
    if _TS_MUTATION_RE.search(body):
        return False
    calls = _TS_CALL_RE.findall(body)
    if not (1 <= len(calls) <= MAX_MIDDLEMAN_CALLS):
        return False
    stmts = [s.strip() for s in body.split(";") if s.strip()]
    return 1 <= len(stmts) <= MAX_MIDDLEMAN_STATEMENTS


def find_passthrough_chains(
    rules: RuleContext,
    *,
    thin_roles: frozenset[str] = DEFAULT_THIN_BY_DESIGN,
) -> Iterator[UpperBoundFinding]:
    """A7：生产调用图上跨函数/跨文件连续 >= 3 跳（>= 2 个单进单出低复杂度中间跳板）的直线转交链。"""
    # 1. 构建生产调用图：仅统计非测试文件的 call/register 边
    prod_in: dict[str, set[str]] = {}
    prod_out: dict[str, set[str]] = {}
    registered_targets: set[str] = set()

    for e in rules.edges:
        if is_test_file(e["path"]):
            continue
        src = e["src"]
        dst = e["dst"]
        kind = e["kind"]
        if src == dst:
            continue
        if kind == "register":
            registered_targets.add(dst)
            prod_in.setdefault(dst, set()).add(src)
        elif kind == "call":
            prod_in.setdefault(dst, set()).add(src)
            prod_out.setdefault(src, set()).add(dst)

    # 索引每个符号的元信息（装饰器、副作用、静态调用总数）
    text_cache: dict[str, str] = {}
    ast_cache: dict[str, ast.Module | None] = {}
    py_fn_index_cache: dict[str, dict[str, ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    sym_meta: dict[str, tuple[str, dict[str, Any]]] = {}
    raw_call_counts: dict[str, int] = {}
    unsupported_program_paths: set[str] = set()
    for path, (lang, facts) in rules.facts_by_path.items():
        if is_test_file(path) or is_cpp_path(path):
            continue
        if facts.get("from_program") and lang != "python":
            unsupported_program_paths.add(path)
            continue
        for s in _symbols_for_file(path, lang, facts, rules, text_cache, ast_cache):
            qual = s.get("qualname")
            if qual:
                sym_meta[f"{path}::{qual}"] = (lang, s)
        for c in facts.get("calls") or ():
            scope = c.get("scope_qualname")
            if scope:
                cid = f"{path}::{scope}"
                raw_call_counts[cid] = raw_call_counts.get(cid, 0) + 1

    # 2. 筛选符合“单进单出 + 非边界角色 + 低复杂度纯转交”条件的中间跳板集合 M
    middlemen: set[str] = set()
    pred_of: dict[str, str] = {}
    succ_of: dict[str, str] = {}

    for nid, node in rules.nodes.items():
        if node.is_planned or node.kind not in ("function", "method"):
            continue
        if is_test_file(node.path) or is_cpp_path(node.path) or node.path in unsupported_program_paths:
            continue
        if node.name in _LIFECYCLE_OR_DUNDER:
            continue
        if rules.has_yaml and rules.subsystem_of(node.path) in ("", "unassigned"):
            continue
        if _is_thin_by_design(node.path, rules, thin_roles) or _is_tooling_role(node.path, rules):
            continue
        if nid in registered_targets:
            continue

        ins = prod_in.get(nid, set())
        outs = prod_out.get(nid, set())
        if len(ins) != 1 or len(outs) != 1:
            continue

        only_in = next(iter(ins))
        only_out = next(iter(outs))
        out_node = rules.nodes.get(only_out)
        if out_node is None or out_node.kind not in ("function", "method"):
            continue

        # 若静态源码里调用了多于阈值个外部/标准库/动态目标，说明它不是简单转交
        if raw_call_counts.get(nid, 0) > MAX_MIDDLEMAN_CALLS:
            continue

        lang_sym = sym_meta.get(nid)
        if lang_sym is not None:
            lang, sym = lang_sym
            if sym.get("detected_effects"):
                continue
            decs = {_decorator_leaf(str(d)) for d in sym.get("decorators", ())}
            if decs & _MIDDLEMAN_SKIP_DECORATORS:
                continue
        else:
            lang = node.lang

        if lang == "python":
            tree = _parse_py_ast_cached(node.path, rules.repo_root, text_cache, ast_cache)
            if tree is None:
                continue
            if node.path not in py_fn_index_cache:
                py_fn_index_cache[node.path] = _build_py_func_ast_index(tree)
            qual = nid.split("::", 1)[1] if "::" in nid else node.name
            fn_ast = py_fn_index_cache[node.path].get(qual)
            if fn_ast is None or not _is_py_simple_passthrough_body(fn_ast):
                continue
        elif lang == "typescript":
            if not _is_ts_simple_passthrough_body(node.path, node.line_start, node.line_end, rules.repo_root, text_cache):
                continue
        else:
            continue

        middlemen.add(nid)
        pred_of[nid] = only_in
        succ_of[nid] = only_out

    if not middlemen:
        return

    # 3. 极大链去重归并：由于每个 middleman 入度与出度均为 1，
    #    仅从 `pred_of[m] not in middlemen` 的链头出发，天然产出互不重叠的极大链。
    chains: list[tuple[list[str], list[str]]] = []  # (full_chain, middlemen_segment)
    for start in sorted(middlemen):
        if pred_of[start] in middlemen:
            continue
        seg: list[str] = []
        seen: set[str] = set()
        cur: str | None = start
        while cur is not None and cur in middlemen and cur not in seen:
            seen.add(cur)
            seg.append(cur)
            cur = succ_of[cur]
        if len(seg) < MIN_CHAIN_MIDDLEMEN:
            continue
        head_caller = pred_of[seg[0]]
        tail_callee = succ_of[seg[-1]]
        full_chain = [head_caller, *seg, tail_callee]
        # 排除首尾闭合或自环
        if len(set(full_chain)) != len(full_chain):
            continue
        if len(full_chain) - 1 < MIN_CHAIN_HOPS:
            continue
        chains.append((full_chain, seg))

    chains.sort(key=lambda item: (-len(item[1]), item[0]))
    for full_chain, seg in chains:
        hops = len(full_chain) - 1
        involved_files = sorted({_file_of(nid) for nid in full_chain})
        facts = (
            f"连续 {hops} 跳直线转交链（含 {len(seg)} 个单进单出低复杂度中间跳板）：",
            f"  {' -> '.join(full_chain)}",
            f"每次调整参数或字段都需连穿 {hops} 层同步修改，且中间节点无复用扇入、无聚合扇出",
        )
        yield UpperBoundFinding(
            rule="A7",
            about=tuple(seg),
            facts=facts,
            metadata={
                "chain": full_chain,
                "middlemen": seg,
                "hops": hops,
                "files": involved_files,
            },
        )


# ---------------------------------------------------------------------------
# A8: 只服务一处的碎片文件 (Single-Use Fragment File + Hysteresis Guard)
# ---------------------------------------------------------------------------


def _count_effective_code_lines(path: str, lang: str, repo_root: Path, text_cache: dict[str, str]) -> int:
    """Count non-empty, non-comment effective code lines."""
    text = _read_text_cached(path, repo_root, text_cache)
    if not text:
        return 0
    if lang == "python":
        # 跳过纯空行与 # 注释行；模块文档字符串行也剔除，以免注释拉大行数掩盖碎片文件
        doc_lines: set[int] = set()
        try:
            tree = ast.parse(text, filename=path)
            if (
                tree.body
                and isinstance(tree.body[0], ast.Expr)
                and isinstance(tree.body[0].value, ast.Constant)
                and isinstance(tree.body[0].value.value, str)
            ):
                s0 = tree.body[0]
                doc_lines.update(range(s0.lineno, (s0.end_lineno or s0.lineno) + 1))
        except SyntaxError:
            pass
        count = 0
        for lineno, line in enumerate(text.splitlines(), start=1):
            if lineno in doc_lines:
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            count += 1
        return count

    # TypeScript / JS
    count = 0
    in_block_comment = False
    for line in text.splitlines():
        stripped = line.strip()
        if in_block_comment:
            if "*/" in stripped:
                in_block_comment = False
            continue
        if not stripped or stripped.startswith("//"):
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped[2:]:
                in_block_comment = True
            continue
        count += 1
    return count


def _is_pure_contract_or_declarative_file(
    path: str,
    rules: RuleContext,
    text_cache: dict[str, str],
    ast_cache: dict[str, ast.Module | None],
) -> bool:
    """Exclude pure data/exception/enum/constant/type-definition files from A8 fragmentation."""
    lang_facts = rules.facts_by_path.get(path)
    if lang_facts is None:
        return True
    lang, facts = lang_facts
    top_syms = [
        s for s in _symbols_for_file(path, lang, facts, rules, text_cache, ast_cache) if s.get("parent_qualname") is None
    ]
    if not top_syms:
        return True

    has_behavioral_def = False
    for s in top_syms:
        kind = s.get("kind")
        if kind == "function":
            has_behavioral_def = True
            break
        if kind == "class":
            if lang == "python":
                if not _is_py_data_or_error_class(s) and not s.get("is_abstract_or_protocol"):
                    has_behavioral_def = True
                    break
            else:
                has_behavioral_def = True
                break
    return not has_behavioral_def


def find_single_use_fragments(
    rules: RuleContext,
    *,
    thin_roles: frozenset[str] = DEFAULT_THIN_BY_DESIGN,
    min_lcom4_loc: int = DEFAULT_MIN_LCOM4_LOC,
    hysteresis_max_loc: int = HYSTERESIS_MERGE_MAX_LOC,
) -> Iterator[UpperBoundFinding]:
    """A8：同子系统内只被唯一上游依赖的超小生产碎片文件，并内置与 A5 联动的防震荡缓冲带。"""
    # 1. 构建全仓生产文件级依赖入边：dst_file -> {src_prod_files}
    prod_dependents: dict[str, set[str]] = {}
    for e in rules.edges:
        if e["kind"] not in DEPENDENCY_KINDS:
            continue
        src_file = e["path"]
        dst_file = _file_of(e["dst"])
        if not src_file or not dst_file or src_file == dst_file or is_test_file(src_file):
            continue
        prod_dependents.setdefault(dst_file, set()).add(src_file)

    # 预统计每个文件的顶层公开符号数
    top_public_by_file: dict[str, list[str]] = {}
    for n in rules.nodes.values():
        if n.is_planned or n.level != 3 or not n.is_public:
            continue
        if n.kind in ("function", "class", "port", "type", "const"):
            top_public_by_file.setdefault(n.path, []).append(n.name)

    text_cache: dict[str, str] = {}
    ast_cache: dict[str, ast.Module | None] = {}
    candidates: list[tuple[int, int, str, UpperBoundFinding]] = []

    for path in sorted(rules.file_paths):
        if is_test_file(path) or is_cpp_path(path):
            continue
        fname = Path(path).name
        if fname in _ENTRY_OR_BARREL_NAMES or path.endswith(".d.ts"):
            continue
        if _is_thin_by_design(path, rules, thin_roles) or _is_tooling_role(path, rules):
            continue

        frag_sub = rules.subsystem_of(path)
        if not frag_sub or frag_sub == "unassigned":
            continue

        # 仅当全仓生产入度 == 1 且跨子系统入度 == 0（唯一上游与碎片同子系统，且非入口桶文件）
        callers = prod_dependents.get(path, set())
        if len(callers) != 1:
            continue
        sole_caller = next(iter(callers))
        if Path(sole_caller).name in _ENTRY_OR_BARREL_NAMES:
            continue
        if rules.subsystem_of(sole_caller) != frag_sub:
            continue

        # 排除纯异常/枚举/DTO/常量定义文件，聚焦行为碎片
        if _is_pure_contract_or_declarative_file(path, rules, text_cache, ast_cache):
            continue

        pub_syms = top_public_by_file.get(path, [])
        if len(pub_syms) > MAX_FRAGMENT_PUBLIC_SYMBOLS:
            continue

        frag_node = rules.nodes.get(path)
        caller_node = rules.nodes.get(sole_caller)
        if frag_node is None or caller_node is None:
            continue

        effective_loc = _count_effective_code_lines(path, frag_node.lang, rules.repo_root, text_cache)
        if not (1 <= effective_loc <= MAX_FRAGMENT_CODE_LOC):
            continue

        # 关键防震荡守卫（Hysteresis Guard）：
        # 只有合并后总行数 <= 320（低于 A5 的 400 行留足 20% 缓冲带）才建议内联！
        frag_loc = frag_node.line_end
        caller_loc = caller_node.line_end
        combined_loc = frag_loc + caller_loc
        if combined_loc > hysteresis_max_loc:
            continue

        sym_preview = "、".join(sorted(pub_syms)) if pub_syms else "无公开符号"
        facts = (
            (
                f"有效代码仅 {effective_loc} 行（总 {frag_loc} 行）、公开符号 {len(pub_syms)} 个（{sym_preview}），"
                f"在全仓生产依赖图中仅被同子系统（{frag_sub}）唯一上游 {sole_caller}（{caller_loc} 行）依赖"
            ),
            f"合并后预计 {combined_loc} 行 <= {hysteresis_max_loc} 行防震荡上限（低于 A5 拆分下界 {min_lcom4_loc} 行），可安全内联化简",
        )
        candidates.append(
            (
                effective_loc,
                combined_loc,
                path,
                UpperBoundFinding(
                    rule="A8",
                    about=(path,),
                    facts=facts,
                    metadata={
                        "fragment_file": path,
                        "sole_caller": sole_caller,
                        "subsystem": frag_sub,
                        "effective_loc": effective_loc,
                        "fragment_loc": frag_loc,
                        "caller_loc": caller_loc,
                        "combined_loc": combined_loc,
                        "hysteresis_max_loc": hysteresis_max_loc,
                        "lcom4_min_loc": min_lcom4_loc,
                        "public_symbol_count": len(pub_syms),
                        "public_symbols": sorted(pub_syms),
                    },
                ),
            )
        )

    for _, _, _, finding in sorted(candidates, key=lambda item: (item[0], item[1], item[2])):
        yield finding


def find_upper_bound_findings(
    rules: RuleContext,
    *,
    thin_roles: frozenset[str] = DEFAULT_THIN_BY_DESIGN,
    min_lcom4_loc: int = DEFAULT_MIN_LCOM4_LOC,
) -> list[UpperBoundFinding]:
    """统一运行全部反过度抽象上界诊断（A6–A8）。"""
    return [
        *find_single_impl_abstractions(rules, thin_roles=thin_roles),
        *find_passthrough_chains(rules, thin_roles=thin_roles),
        *find_single_use_fragments(rules, thin_roles=thin_roles, min_lcom4_loc=min_lcom4_loc),
    ]
