"""Python 语言的 SCIP 规则与 `scip-python`（Pyright）适配器。"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from codekeel.program.adapter import Request, ToolError
from codekeel.program.process import find_tool, run_command
from codekeel.program.program import Blind, Definition, Program
from codekeel.program.scip import FileContext, package_of, range_to_span, read_scip
from codekeel.program.scip_index import ROLE_DEFINITION, ROLE_IMPORT, is_non_def_symbol
from codekeel.program.scip_languages import Language, split_descriptors

_HINT = "请先安装 scip-python：npm install -g @sourcegraph/scip-python"
_INPUTS = ("pyproject.toml", "pyrightconfig.json", "setup.cfg", "setup.py")
_PORT_BASES = ("typing/Protocol#", "typing_extensions/Protocol#", "abc/ABC#", "abc/ABCMeta#")
_TYPE_BASES = (
    "enum/Enum#", "enum/IntEnum#", "enum/StrEnum#", "enum/Flag#", "enum/IntFlag#",
    "typing/TypedDict#", "typing_extensions/TypedDict#", "typing/NamedTuple#")
_MOD_RE = re.compile(r"^(?:`[^`]*`|[^/]*)/")


def _is_tc(n: ast.expr) -> tuple[bool, bool]:
    if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
        return (r := _is_tc(n.operand))[0], not r[1]
    if isinstance(n, ast.BoolOp) and isinstance(n.op, ast.And):
        return any(_is_tc(v) == (True, False) for v in n.values), False
    return "TYPE_CHECKING" in (getattr(n, "id", ""), getattr(n, "attr", "")), False


def _tok_span(e: ast.expr) -> tuple[tuple[int, int, int], str] | None:
    if isinstance(e, ast.Name) and e.end_col_offset is not None:
        return (e.lineno, e.col_offset, e.end_col_offset), e.id
    if isinstance(e, ast.Attribute) and e.end_lineno is not None and e.end_col_offset is not None:
        return (e.end_lineno, e.end_col_offset - len(e.attr.encode()), e.end_col_offset), e.attr
    return None


def _py_parts(sym: str) -> list[tuple[str, str]]:
    parts = split_descriptors(_MOD_RE.sub("", sym.split(" ", 4)[-1]))
    return parts[:-1] if len(parts) >= 2 and parts[-1] == parts[-2] and parts[-1][1] == "." else parts


def _mod_name(sym: str) -> str:
    return sym.split(" ", 4)[-1].removesuffix("/__init__:").strip("`").replace("``", "`")


class PythonLanguage(Language):
    """Python（scip-python）语言的 SCIP 翻译规则。"""

    lang, default_col_encoding = "python", "utf-16"
    module_suffixes, port_suffixes = ("/__init__:", "/"), _PORT_BASES
    # `from pkg import name` 用到的是 name，pkg 只是路过
    path_sep = re.compile(rb"(?P<list>\s+import\s+)|" + Language.path_sep.pattern)
    _py_mods: dict[str, str] | None = None
    _py_pkgs: frozenset[str] = frozenset()

    def split_owner_name(self, sym: str, disp: str, root_mod: str) -> tuple[str, str]:
        parts = _py_parts(sym)
        return ".".join(p for p, _ in parts[:-1] if p), disp or (parts[-1][0] if parts else "")

    def infer_kind(self, sym: str, sig: str, impls: tuple[str, ...]) -> str | None:
        if not (parts := _py_parts(sym)):
            return None
        suf = parts[-1][1]
        if suf == "().":
            return "method" if len(parts) >= 2 and parts[-2][1] == "#" else "function"
        if suf == "#":
            return ("port" if any(t.endswith(_PORT_BASES) for t in impls)
                    else "type" if any(t.endswith(_TYPE_BASES) for t in impls) else "class")
        if suf == "." and not any(s in ("#", "().") for _, s in parts[:-1]):
            return "type" if "TypeAlias" in sig else "const"
        return None

    def format_external(self, sym: str) -> str:
        desc = sym.split(" ", 4)[-1].removesuffix("/__init__:")
        return ".".join(p for p, _ in split_descriptors(desc) if p and p != "__init__") or sym

    def is_test(self, path: str, sym: str = "", owner: str = "", name: str = "",
                hdr: Any = (), scan: Any = None) -> bool:
        p = Path(path)
        return (any(d in ("tests", "test") for d in p.parts[:-1]) or name.startswith("test_")
                or p.name.startswith("test_") or p.name.endswith("_test.py") or p.name == "conftest.py"
                or any(s.startswith("Test") for s in owner.split(".")))

    def scan_file(self, lines: list[bytes]) -> SimpleNamespace:
        s = SimpleNamespace(imports=set(), type_imports=set(), calls={}, dynamic=[], bases=set(), defs={})

        def visit(n: ast.AST, in_tc: bool = False) -> None:
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                (s.type_imports if in_tc else s.imports).update(
                    range(n.lineno, (n.end_lineno or n.lineno) + 1))
                return
            if isinstance(n, ast.If):
                hit, neg = _is_tc(n.test)
                visit(n.test, in_tc)
                for br, f in ((n.body, hit and not neg), (n.orelse, hit and neg)):
                    for ch in br:
                        visit(ch, in_tc or f)
                return
            if isinstance(n, ast.Call):
                if hit := _tok_span(n.func):
                    s.calls[hit[0]] = hit[1]
                else:
                    s.dynamic.append((n.lineno, "<dynamic>"))
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                s.calls.update(hit for d in n.decorator_list
                               if not isinstance(d, ast.Call) and (hit := _tok_span(d)))
                if isinstance(n, ast.ClassDef):
                    s.bases.update(hit[0] for b in n.bases if (hit := _tok_span(b)))
                else:
                    st = (n.decorator_list or [n])[0]
                    ds = [d.func if isinstance(d, ast.Call) else d for d in n.decorator_list]
                    ov = any("overload" in (getattr(t, "id", ""), getattr(t, "attr", "")) for t in ds)
                    acc = any(getattr(t, "attr", "") in ("setter", "deleter") for t in ds)
                    lb = lines[n.lineno - 1]
                    pos = lb.find(n.name.encode(), max(n.col_offset, lb.find(b"def", n.col_offset) + 3))
                    s.defs[(n.lineno, pos if pos >= 0 else n.col_offset)] = (
                        (st.lineno, st.col_offset, n.end_lineno or n.lineno, n.end_col_offset or 0), ov, acc
                    )
            for ch in ast.iter_child_nodes(n):
                visit(ch, in_tc)

        try:
            visit(ast.parse(b"\n".join(lines).decode("utf-8", "replace")))
        except SyntaxError:
            pass
        return s

    def adjust_file_defs(self, doc: Any, fctx: FileContext, defs: list[Definition], start: int) -> None:
        by_sym = {defs[i].key: i for i in range(start, len(defs))}
        ov_ls = {x for (ln, _), (sp, ov, _) in fctx.scan.defs.items() if ov for x in (sp[0], ln)}
        for occ in doc.occurrences:
            if not (occ.roles & ROLE_DEFINITION) and (idx := by_sym.get(occ.symbol)) is not None:
                ln, col, _, _ = range_to_span(occ.range, fctx.lines, fctx.encoding)
                if (syn := fctx.scan.defs.get((ln, col))) and not syn[1]:
                    base, (sp, _, acc) = defs[idx], syn
                    if acc:
                        defs.append(replace(base, key=f"{base.key}@accessor:{sp[0]}:{sp[1]}", span=sp))
                    elif base.span[0] in ov_ls:
                        defs[idx] = replace(base, span=sp)

    def classify_role(self, fctx: FileContext, occ: Any, c0: int, c1: int, tkind: str) -> Any:
        scan, ln = fctx.scan, occ.range[0] + 1
        if (ln, c0) in scan.defs:
            return None
        if ln in scan.type_imports:
            return "import_type"
        if (occ.roles & ROLE_IMPORT) or ln in scan.imports:
            return "import"
        if (tok := (ln, c0, c1)) in scan.calls:
            return "call"
        if tok in scan.bases:
            return "implement" if (tkind == "port" or occ.symbol.endswith(_PORT_BASES)) else "inherit"
        return "use"

    def resolve_alias(self, sym: str, path: str, defs: Any, mods: Any) -> tuple[str, str] | None:
        if hit := super().resolve_alias(sym, path, defs, mods):
            return hit
        if not sym.endswith("/__init__:"):
            return None
        if self._py_mods is None:
            self._py_mods, self._py_pkgs = {}, frozenset(package_of(s) for s in mods)
            for s, rel in mods.items():
                if s.endswith("/__init__:"):
                    self._py_mods[m := _mod_name(s)] = rel
                    self._py_mods.setdefault(m.removeprefix("src."), rel)
        if package_of(sym) not in self._py_pkgs:
            return None  # 标准库或已装的三方库，不能猜成仓内同名文件（`import json` 不是 pkg/json.py）
        mod, pkg = _mod_name(sym), Path(path).parent.as_posix().replace("/", ".")
        cands = [mod, f"src.{mod}", *(f"{p}.{mod}" for p in (pkg, pkg.removeprefix("src.")) if p != ".")]
        return next(((self._py_mods[c], "import") for c in cands if c in self._py_mods), None)

    def collect_file_blind(self, fctx: FileContext, doc: Any, res: set[tuple[int, int, int]]) -> list[Blind]:
        scan, reasons = fctx.scan, {}
        for occ in (doc.occurrences if scan.calls else ()):
            if not (occ.roles & ROLE_DEFINITION) and is_non_def_symbol(occ.symbol):
                ln, c0, _, c1 = range_to_span(occ.range, fctx.lines, fctx.encoding)
                if (tok := (ln, c0, c1)) in scan.calls:
                    reasons[tok] = "indirect callable"
        return [
            *(Blind(fctx.path, t[0], nm, reasons.get(t, "pyright silent"))
              for t, nm in sorted(scan.calls.items()) if t not in res),
            *(Blind(fctx.path, ln, nm, "dynamic call expression") for ln, nm in scan.dynamic),
        ]


class PyrightAdapter:
    """基于 `scip-python`（Pyright）的 Python 程序事实适配器。"""

    name, lang, extensions = "pyright", "python", (".py", ".pyi")

    def _bin(self, req: Request) -> Path:
        return find_tool("scip-python", req.options.get("command"),
                         repo_root=req.repo_root, install_hint=_HINT)

    def version(self, request: Request) -> str:
        res = run_command([str(self._bin(request)), "--version"], timeout_s=15.0,
                          tool_name="scip-python", install_hint=_HINT)
        return f"scip-python {(res.stdout.strip().splitlines() or ['unknown'])[0]}"

    def inputs(self, request: Request) -> tuple[str, ...]:
        return tuple(n for n in _INPUTS if (request.repo_root / n).is_file())

    def analyze(self, request: Request) -> Program:
        if not request.files:
            return Program()
        request.work_dir.mkdir(parents=True, exist_ok=True)
        out_scip, src_dir = request.work_dir / "index.scip", request.repo_root / "src"
        pp = f"{src_dir}{os.pathsep}{cur}" if (cur := os.environ.get("PYTHONPATH", "")) else str(src_dir)
        env = {"PYTHONPATH": pp} if src_dir.is_dir() else None
        run_command(
            [str(self._bin(request)), "index", "--cwd", str(request.repo_root), "--output", str(out_scip),
             "--project-name", request.repo_root.name, "--project-version", "0.0.0", "--quiet"],
            env=env, timeout_s=float(request.options.get("timeout", 120.0)),
            tool_name="scip-python", install_hint=_HINT)
        if not out_scip.is_file():
            raise ToolError(f"scip-python 已退出但未生成索引文件：{out_scip}")
        return read_scip(out_scip, request.repo_root, PythonLanguage(), files=request.files)
