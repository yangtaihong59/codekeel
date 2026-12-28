"""适配器契约校验器：用一组检查生成器校验 Program 与仓库只读契约。"""

from __future__ import annotations

import os
import re
import tempfile
from collections import defaultdict, namedtuple
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from codekeel import config
from codekeel.program import registry
from codekeel.program.adapter import Adapter, Request, ToolError
from codekeel.program.program import KINDS, ROLES, Program

_KINDS, _ROLES, _FILE_ROLES = frozenset(KINDS), frozenset(ROLES), frozenset({"import", "import_type", "use"})
_BAD_PATH = re.compile(r"^(/|[A-Za-z]:)|\\|(^|/)\.\.?(/|$)|//|/$")
_WORD = re.compile(r"\w")
_MACRO_CALL = re.compile(r"[\w:]+\s*!?\s*[(\[{]")  # `TEST(a, b)` 生成的类名不会原样出现在源码里
_MAX_HASH = 10 * 1024 * 1024
_Lines = dict[str, list[bytes] | None]
ContractProblem = namedtuple("ContractProblem", ("check", "location", "detail"))


@dataclass(frozen=True, slots=True)
class VerificationReport:
    lang: str
    tool: str
    version: str
    inputs: tuple[str, ...]
    delivered: dict[str, Any]
    left_open: dict[str, Any]
    problems: tuple[ContractProblem, ...]
    ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "inputs": list(self.inputs), "problems": [p._asdict() for p in self.problems]}


def _bad_path(p: Any) -> bool:
    return not isinstance(p, str) or not p or bool(_BAD_PATH.search(p))


def _file_lines(root: Path, rel: str, cache: _Lines) -> list[bytes] | None:
    if rel not in cache:
        full = (root / rel).resolve()
        ok = not _bad_path(rel) and root in full.parents and full.is_file()
        cache[rel] = full.read_bytes().splitlines() if ok else None
    return cache[rel]


def _utf8(line: bytes, col: int) -> str | None:
    try:
        return line[:col].decode("utf-8")
    except UnicodeDecodeError:
        try:
            line.decode("utf-8")
            return None  # 整行是合法 UTF-8，说明 col 切在多字节字符内部
        except UnicodeDecodeError:
            return line[:col].decode("utf-8", errors="replace")


def _check_paths(prog: Program, root: Path, cache: _Lines) -> Iterator[ContractProblem]:
    for p in prog.uncovered:
        if _bad_path(p):
            yield ContractProblem("relative_path", "program.uncovered", f"非法相对路径：{p!r}")
    for path, loc in (
        *((p, "program.files") for p in prog.files),
        *((d.path, f"{d.path}:{d.span[0]}") for d in prog.definitions),
        *((r.path, f"{r.path}:{r.line}:{r.col}") for r in prog.references),
        *((b.path, f"{b.path}:{b.line}") for b in prog.blind),
        *((p, f"test_regions:{p}") for p in prog.test_regions),
    ):
        if _file_lines(root, path, cache) is None:
            yield ContractProblem("relative_path", loc, f"非法或不存在的路径：{path!r}")


def _check_defs(prog: Program, root: Path, cache: _Lines) -> Iterator[ContractProblem]:
    seen: set[str] = set()
    for d in prog.definitions:
        loc = f"{d.path}:{d.span[0]}"
        if d.kind not in _KINDS:
            yield ContractProblem("kind", loc, f"定义 '{d.name}' 的 kind={d.kind!r} 非法")
        if not d.key or d.key in seen:
            yield ContractProblem("unique_key", loc, f"重复或空 key={d.key!r}")
        seen.add(d.key)
        if (ls := _file_lines(root, d.path, cache)) is None:
            continue
        sl, sc, el, ec = d.span
        ok = 1 <= sl <= el <= len(ls) and (sl, sc) < (el, ec)
        ok = ok and 0 <= sc <= len(ls[sl - 1]) and 0 <= ec <= len(ls[el - 1])
        if not ok or _utf8(ls[sl - 1], sc) is None or _utf8(ls[el - 1], ec) is None:
            yield ContractProblem("span_in_file", loc, f"定义 '{d.name}' 的 span={d.span} 非法")
            continue
        mid = [ls[sl - 1][sc:], *ls[sl : el - 1], ls[el - 1][:ec]]
        text = (ls[sl - 1][sc:ec] if sl == el else b"\n".join(mid)).decode("utf-8", "replace")
        if not d.name or d.name.startswith("(") or ("<" in d.name and not d.name.startswith("operator")):
            yield ContractProblem("name_at_place", loc, f"定义名含匿名描述或泛型参数：{d.name!r}")
            continue
        is_op = d.name.startswith("operator") and (len(d.name) == 8 or not _WORD.match(d.name[8]))
        nd = "operator" if is_op else d.name
        lb, rb = (r"(?<!\w)" if _WORD.match(nd[0]) else ""), (r"(?!\w)" if _WORD.match(nd[-1]) else "")
        if not _MACRO_CALL.match(text) and not re.search(f"{lb}{re.escape(nd)}{rb}", text):
            yield ContractProblem("name_at_place", loc, f"定义名 '{d.name}' 未出现在 span={d.span} 内")


def _check_refs(prog: Program, root: Path, cache: _Lines) -> Iterator[ContractProblem]:
    defs, files = {d.key for d in prog.definitions if d.key}, set(prog.files)
    for r in prog.references:
        loc = f"{r.path}:{r.line}:{r.col}"
        if r.role not in _ROLES:
            yield ContractProblem("role", loc, f"引用 role={r.role!r} 非法")
        if bool(r.target) == bool(r.external):
            yield ContractProblem("target_xor_external", loc, "target 与 external 须恰好一个非空")
        if r.target and r.target not in defs and not (
            r.role in _FILE_ROLES and (r.target in files or _file_lines(root, r.target, cache) is not None)
        ):
            yield ContractProblem("target_exists", loc, f"target={r.target!r} 不存在于定义表")
        if r.source and r.source not in defs:
            yield ContractProblem("target_exists", loc, f"source={r.source!r} 不存在于定义表")
        if (ls := _file_lines(root, r.path, cache)) is None:
            continue
        in_rng = 1 <= r.line <= len(ls) and 0 <= r.col < len(ls[r.line - 1])
        if not in_rng or (prefix := _utf8(ls[r.line - 1], r.col)) is None:
            yield ContractProblem("span_in_file", loc, f"引用位置 ({r.line},{r.col}) 越界或切在 UTF-8 内")
            continue
        rest = ls[r.line - 1][r.col :].decode("utf-8", "replace")
        if rest and rest[0].isspace():
            yield ContractProblem("name_at_place", loc, f"引用位置落在空白字符上：{rest[:30]!r}")
        elif prefix and rest and _WORD.match(prefix[-1]) and _WORD.match(rest[0]):
            yield ContractProblem("name_at_place", loc, f"引用位置落在标识符内部：{rest[:30]!r}")


def _check_misc(prog: Program, root: Path, cache: _Lines) -> Iterator[ContractProblem]:
    for b in prog.blind:
        if (ls := _file_lines(root, b.path, cache)) is not None and not (1 <= b.line <= len(ls)):
            yield ContractProblem("span_in_file", f"{b.path}:{b.line}", f"blind 行号 {b.line} 越界")
    for rel, regions in prog.test_regions.items():
        ls = _file_lines(root, rel, cache)
        for s in regions if ls is not None else ():
            if not (len(s) == 2 and 1 <= s[0] <= s[1] <= len(ls)):
                yield ContractProblem("span_in_file", f"{rel}:{s}", f"测试区间 {s!r} 越界")


def verify_program(program: Program, *, repo_root: Path) -> list[ContractProblem]:
    root, cache = repo_root.resolve(), {}
    checks = (_check_paths, _check_defs, _check_refs, _check_misc)
    return [p for check in checks for p in check(program, root, cache)]


def _snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    snap: dict[str, tuple[int, int, bytes]] = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d != ".git"]
        for p in (Path(dp, n) for n in fns):
            st = p.lstat()
            if p.is_symlink() or st.st_size > _MAX_HASH:
                dig = b""
            else:
                try:
                    dig = sha256(p.read_bytes()).digest()
                except OSError:
                    dig = b""
            snap[p.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns, dig)
    return snap


def check_adapter(
    repo_root: str | Path, lang: str, *, adapter: Adapter | None = None, config_path: str | Path | None = None
) -> VerificationReport:
    root, norm_lang, opts = Path(repo_root).resolve(), lang.strip().lower(), {}
    if not root.is_dir() or not norm_lang:
        raise ToolError(f"无效仓库路径或语言名：{repo_root} / {lang}")
    if adapter is None:
        cfg = config.load_config(root, config_path)
        if (tc := cfg.tools.get(norm_lang)) is None:
            tools = ", ".join(registry.available_tool_names())
            raise ToolError(f"未配置语言 '{norm_lang}'（可用工具：{tools}）")
        adapter, opts = registry.load_adapter(tc.use, norm_lang), tc.options
    exts = registry.adapter_extensions(adapter, lang=norm_lang, options=opts)
    src = tuple(config.discover_files_by_extensions(root, exts, for_tool=True))
    before = _snapshot(root)
    with tempfile.TemporaryDirectory(prefix="codekeel-check-") as work:
        req = Request(root, src, Path(work), dict(opts))
        ver, inputs = str(adapter.version(req)), tuple(str(p) for p in adapter.inputs(req))
        prog = adapter.analyze(req)
    after, probs = _snapshot(root), verify_program(prog, repo_root=root)
    probs += [ContractProblem("relative_path", "adapter.inputs", f"非法：{p!r}") for p in inputs if _bad_path(p)]
    probs += [
        ContractProblem("repo_unchanged", p, f"仓库路径被改动：{p}")
        for p in sorted(before.keys() | after.keys()) if before.get(p) != after.get(p)
    ]
    delivered = {
        "requested_files": len(src), "program_files": len(prog.files),
        "definitions": len(prog.definitions), "references": len(prog.references),
    }
    left_open = {"blind": len(prog.blind), "uncovered": len(prog.uncovered), "warnings": list(prog.warnings)}
    return VerificationReport(
        norm_lang, adapter.name, ver, inputs, delivered, left_open, tuple(probs), not probs
    )


def render_report(report: VerificationReport, *, max_examples: int = 3) -> str:
    d, lo = report.delivered, report.left_open
    verdict = "契约检查通过（0 个问题）" if report.ok else f"契约检查失败：{len(report.problems)} 个问题"
    lines = [
        f"适配器检查  {report.lang} / {report.tool} ({report.version})",
        f"交付  文件 {d['program_files']}/{d['requested_files']} | 定义 {d['definitions']} | 引用 {d['references']}",
        f"留白  blind {lo['blind']} | uncovered {lo['uncovered']} | warnings {len(lo['warnings'])}",
        f"结论  {verdict}",
    ]
    grouped: dict[str, list[ContractProblem]] = defaultdict(list)
    for p in report.problems:
        grouped[p.check].append(p)
    for k, items in grouped.items():
        lines.append(f"  [{k}]（{len(items)} 处）")
        lines.extend(f"    - {x.location}: {x.detail}" for x in items[:max_examples])
    return "\n".join(lines)
