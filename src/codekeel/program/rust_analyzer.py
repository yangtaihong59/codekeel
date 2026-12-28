"""Rust 语言的 SCIP 规则与 `rust-analyzer` 适配器。"""

from __future__ import annotations

import json
import os
import re
from bisect import bisect_right
from itertools import accumulate
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from codekeel.config import discover_files_by_extensions
from codekeel.program.adapter import Request, ToolError
from codekeel.program.process import find_tool, run_command
from codekeel.program.program import Program
from codekeel.program.rust_blind import add_blind_spots
from codekeel.program.scip import FileContext, read_scip, to_utf8_col
from codekeel.program.scip_index import ROLE_DEFINITION, ROLE_IMPORT
from codekeel.program.scip_languages import Language, split_descriptors

_HINT = "请安装 rust-analyzer（rustup component add rust-analyzer）或在 tools.rust.command 指定路径。"
_INPUTS = (".cargo/config", ".cargo/config.toml", "Cargo.lock",
           "rust-project.json", "rust-toolchain", "rust-toolchain.toml")
_FALLBACK = "`cargo metadata` failed and returning succeeded result with `--no-deps`"
_STR_CMT_RE = re.compile(
    rb'(?<![A-Za-z0-9_])[bc]?r(#*)"[\s\S]*?"\1|"(?:\\[\s\S]|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/'
    rb"|(?<![A-Za-z0-9_])b?'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]+\}|.)|[^'\\\n])'"
)
_USE_RE = re.compile(
    rb"(?m)^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?(?:use\b[^;]*;|(?:mod\s+(?:r#)?\w+|extern\s+crate\b[^;]*);)"
)
_HDR_RE = re.compile(
    rb"(?m)^[ \t]*(?:(?P<i>(?:unsafe[ \t]+)?impl)|(?:pub(?:\([^)]*\))?[ \t]+)?(?:unsafe[ \t]+)?trait)"
    rb"\b(?:[^{;\[]|\[[^\]]*\])*"
)
_IMPL_RE = re.compile(r"impl#\[((?:`[^`]*`|[^\]])+)\](?:\[((?:`[^`]*`|[^\]])+)\])?(.*)$")
_CRATE_RE = re.compile(r"^(?:(?:bin|test|bench|example)/[^/]+/|lib/|custom-build/|proc-macro/)")
_VISIBILITY_RE = re.compile(rb"\bpub\s*\(\s*(?:in\s+)?[\w:]*$")  # `pub(in crate::a)` 只说明给谁看，不是使用
_MOD_DECL_RE = re.compile(rb"(?m)^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?mod\s+(?:r#)?\w+\s*;")
# `#[cfg(test)]`、`#[cfg(all(unix, test))]`；`any(test, …)` 在正式编译时也可能启用，不算
_CFG_TEST = r"cfg\(\s*(?:test\s*\)|all\(\s*(?:[^()]*,\s*)?test\b)"
_CFG_TEST_RE = re.compile(rb"#\[" + _CFG_TEST.encode() + rb"[^\]]*\]\s*(?:#\[[^\]]*\]\s*)*")
_FIELD_RE = re.compile(rb"(?:pub(?:\([^)]*\))?\s+)?(?:r#)?\w+\s*:(?!:)")
_TARGET_RE = re.compile(r"^((?:\S+ ){4})(?:bin|test|bench|example)/[^/]+/(?=[^/#]+/)")
_TEST_RE = re.compile(rf"#\[(?:{_CFG_TEST}|test\b|[\w:]+::test\b|rstest\b|bench\b)")


def _strip_gen(text: str) -> str:
    s = text.strip().strip("`").replace("``", "`").strip()
    return re.sub(r"^&(?:'[A-Za-z0-9_]+\s+)?(?:mut\s+)?", "", s).split("<", 1)[0].strip()


def _mask_angles(text: bytes) -> bytes:
    s = text.replace(b"->", b"  ").replace(b"=>", b"  ")
    while (nxt := re.sub(rb"<[^<>]*>", lambda m: b" " * len(m.group(0)), s)) != s:
        s = nxt
    return s


def _item_end(code: bytes, pos: int) -> int:
    """`pos` 处的语句、块、`impl` 或字段在哪里结束：到配对的 `}`、分号，字段则到逗号。"""
    depth, stops = 0, b";," if _FIELD_RE.match(code, pos) else b";"
    for m in re.finditer(rb"[{}()\[\];,]", code[pos:]):
        ch = m.group()
        if ch in b"{([":
            depth += 1
        elif ch in b"})]":
            depth -= 1
            if depth < 0 or (depth == 0 and ch == b"}"):
                return pos + m.start()
        elif depth == 0 and ch in stops:
            return pos + m.start()
    return len(code)


def _impl_parts(desc: str, *, with_trait: bool = False) -> tuple[list[str], list[tuple[str, str]]]:
    if not (m := _IMPL_RE.search(desc)):
        return [], split_descriptors(desc)
    mods = [t for t, s in split_descriptors(desc[: m.start()]) if s == "/" and t]
    tr = f"<{_strip_gen(m.group(2))}>" if with_trait and m.group(2) else ""
    return [p for p in (*mods, _strip_gen(m.group(1)), tr) if p], split_descriptors(m.group(3))


class RustLanguage(Language):
    """Rust 语言的 SCIP 翻译规则。"""

    lang, joiner, missing_is_blind = "rust", "::", True
    _shared: dict[str, list[str]] | None = None

    def is_public(self, name: str, sig: str, header: list[str]) -> bool:
        return sig.startswith("pub ") or any("#[macro_export]" in ln for ln in header)

    def is_test(self, path: str, sym: str = "", owner: str = "", name: str = "",
                hdr: Any = (), scan: Any = None) -> bool:
        return (any(p in ("tests", "benches", "examples") for p in Path(path).parts[:-1])
                or bool(scan and scan.file_is_test)
                or (bool(sym) and sym.split(" ", 4)[-1].startswith(("test/", "bench/", "example/")))
                or any(_TEST_RE.search(h) for h in hdr))

    def scan_file(self, lines: list[bytes]) -> SimpleNamespace:
        starts = [0, *accumulate(len(ln) + 1 for ln in lines[:-1])] if lines else []
        code = _STR_CMT_RE.sub(
            lambda m: m.group(0) if m.group(0)[0] != 47 else re.sub(rb"[^\n]", b" ", m.group(0)),
            b"\n".join(lines))
        imports = {ln for m in _USE_RE.finditer(code)
                   for ln in range(bisect_right(starts, m.start()) - 1, bisect_right(starts, m.end() - 1))}
        return SimpleNamespace(code=code, starts=starts, imports=imports,
                               file_is_test=b"#![cfg(test)]" in code, hdr_roles={}, hdr_spans=[])

    def test_statements(self, scan: SimpleNamespace) -> list[tuple[int, int]]:
        code = _STR_CMT_RE.sub(lambda m: re.sub(rb"[^\n]", b" ", m.group(0)), scan.code)
        return [(bisect_right(scan.starts, m.start()), bisect_right(scan.starts, _item_end(code, m.end())))
                for m in _CFG_TEST_RE.finditer(code)]

    def find_test_files(self, docs: Any, fctx_map: dict[str, FileContext]) -> set[str]:
        """`#[cfg(test)] mod x;` 让 x 的整个文件，连同它再声明的子模块，都只在测试时编译。"""
        home = {o.symbol: rel for rel, doc in docs.items() for o in doc.occurrences
                if o.roles & ROLE_DEFINITION and o.range[:2] == (0, 0) and o.symbol.endswith("/")}
        always: dict[str, set[str]] = {}
        todo: list[str] = []
        for rel, doc in docs.items():
            scan = fctx_map[rel].scan
            if not (decl := {bisect_right(scan.starts, m.end() - 1) for m in _MOD_DECL_RE.finditer(scan.code)}):
                continue
            gated = {ln for a, b in self.test_statements(scan) for ln in range(a, b + 1)}
            for o in doc.occurrences:
                if (line := o.range[0] + 1) in decl and (child := home.get(o.symbol, rel)) != rel:
                    todo.append(child) if line in gated else always.setdefault(rel, set()).add(child)
        found: set[str] = set()
        while todo:
            if (rel := todo.pop()) not in found:
                found.add(rel)
                todo += always.get(rel, ())
        return found.difference(*(kids for rel, kids in always.items() if rel not in found))

    def prepare_file(self, doc: Any, fctx: FileContext, resolve: Any) -> None:
        scan = fctx.scan
        occs = sorted(((scan.starts[o.range[0]] + to_utf8_col(
            fctx.lines[o.range[0]], o.range[1], fctx.encoding), o)
            for o in doc.occurrences if o.range[0] < len(scan.starts)), key=lambda x: x[0])
        for m in _HDR_RE.finditer(scan.code):
            hdr, top = m.group(0), re.split(rb"\bwhere\b", _mask_angles(m.group(0)), maxsplit=1)[0]
            base, end = m.start(), m.start() + len(top)
            in_hdr = [(p, o) for p, o in occs if base <= p < end]
            refs = [(p, o) for p, o in in_hdr if not (o.roles & ROLE_DEFINITION) and top[p - base] != 32]
            if m.group("i"):
                fp = next((f.start() for f in re.finditer(rb"\bfor\b", top)
                           if not hdr[f.end() :].lstrip().startswith(b"<")), -1)
                if fp < 0:
                    continue
                sp, role = base + fp, "implement"
                targets, srcs = [p for p, _ in refs if p < sp][-1:], [(p, o) for p, o in refs if p > sp]
            elif cm := re.search(rb"(?<!:):(?!:)", top):
                sp, role = base + cm.start(), "inherit"
                targets = [p for p, _ in refs if p > sp]
                srcs = [(p, o) for p, o in in_hdr if p < sp and (o.roles & ROLE_DEFINITION)]
            else:
                continue
            scan.hdr_spans.append((base, end))
            src = next((k for p, o in srcs if (k := resolve(
                o.symbol, fctx.path, o.range[0] + 1, p - scan.starts[o.range[0]]))), "")
            scan.hdr_roles.update((p, (role, src)) for p in targets)

    def split_owner_name(self, sym: str, disp: str, root_mod: str) -> tuple[str, str]:
        desc = sym.split(" ", 4)[-1]
        desc = desc.removeprefix(root_mod.split(" ", 4)[-1]) if root_mod else _CRATE_RE.sub("", desc)
        pre, tail = _impl_parts(desc, with_trait=True)
        owner = ".".join((*pre, *(p.removeprefix("r#") for p, _ in tail[:-1] if p)))
        return owner, (disp or (tail[-1][0] if tail else "")).removeprefix("r#").rstrip("!")

    def format_external(self, sym: str) -> str:
        p = sym.split(" ", 4)
        pkg, desc = (p[2], p[4]) if len(p) == 5 else ("", sym)
        pre, tail = _impl_parts(desc.removeprefix("lib/").removeprefix("proc-macro/"))
        segs = [*([] if not pkg or pkg == "." else [pkg.replace("-", "_")]), *pre]
        return "::".join([*segs, *(f"{n}!" if s == "!" else n for n, s in tail if n)]) or sym

    def resolve_alias(self, sym: str, path: str, defs: Any, mods: Any) -> tuple[str, str] | None:
        if "#" in sym and "/impl#[" not in sym and (parent := sym.split("#", 1)[0] + "#") in defs:
            return parent, "use"
        if m := _IMPL_RE.search(sym):
            if ty := _strip_gen(m.group(1)):
                mod = sym[: m.start()].rstrip("/")
                while True:
                    if (cand := f"{mod}/{ty}#") in defs:
                        return cand, "use"
                    if "/" not in mod:
                        break
                    mod = mod.rsplit("/", 1)[0]
            if not m.group(3):
                return "", "skip"
        # 同一文件被多个测试/示例程序用 `mod` 引入时，索引只在其中一个程序名下给出定义
        if self._shared is None:
            self._shared = {}
            for s in (*defs, *mods):
                if (k := _TARGET_RE.sub(r"\1", s)) != s:
                    self._shared.setdefault(k, []).append(s)
        hits = self._shared.get(_TARGET_RE.sub(r"\1", sym), ())
        return (mods.get(hits[0], hits[0]), "") if len(hits) == 1 else None

    def classify_role(self, fctx: FileContext, occ: Any, c0: int, c1: int, tkind: str) -> Any:
        scan, idx = fctx.scan, occ.range[0]
        pos = scan.starts[idx] + c0 if idx < len(scan.starts) else -1
        line = fctx.lines[idx] if idx < len(fctx.lines) else b""
        if (0 <= pos < len(scan.code) and scan.code[pos] == 32) or (
                tkind == "module" and _VISIBILITY_RE.search(line, 0, c0)):
            return None
        if (occ.roles & ROLE_IMPORT) or idx in scan.imports:
            return "import"
        if tkind != "module" and (hit := scan.hdr_roles.get(pos)):
            return hit
        if any(a <= pos < b for a, b in scan.hdr_spans) or idx >= len(scan.starts):
            return "use"
        chunk = scan.code[scan.starts[idx] + c1 : scan.starts[idx] + c1 + 256]
        if re.match(rb"\s*!\s*[\(\[\{]", chunk):
            return "call"
        tok, af = line[c0:c1], chunk.lstrip()
        if (tkind in ("function", "method") or occ.symbol.endswith(").")) and tok and (
            tok[0] >= 128 or tok[:1].isalpha() or tok[:1] == b"_"
        ) and (_mask_angles(af[2:]).lstrip() if af.startswith(b"::<") else af).startswith(b"("):
            return "call"
        return "use"


def _probe_toolchain(binary: Path, root: Path) -> tuple[str, dict[str, str], list[str]]:
    env, cmd = {"RUSTUP_AUTO_INSTALL": "0"}, [str(binary), "--version"]

    def probe() -> str:
        return run_command(cmd, cwd=root, env=env, timeout_s=15.0, install_hint=_HINT).stdout.strip()

    try:
        return probe(), env, []
    except ToolError as first:
        # 项目固定的 Rust 版本没装时，借用本机默认的那一套
        try:
            out = run_command(["rustup", "default"], cwd=Path(root.anchor), env=env, timeout_s=15.0).stdout
            env["RUSTUP_TOOLCHAIN"] = tc = out.split()[0]
        except (ToolError, IndexError):
            raise first from None
        return probe(), env, [f"项目指定的 Rust 工具链没有安装，改用默认工具链 '{tc}'。"]


class RustAnalyzerAdapter:
    """基于 `rust-analyzer scip` 的 Rust 程序事实适配器。"""

    name, lang, extensions = "rust-analyzer", "rust", (".rs",)

    def _bin(self, req: Request) -> Path:
        return find_tool(
            "rust-analyzer", req.options.get("command"), repo_root=req.repo_root, install_hint=_HINT)

    def version(self, request: Request) -> str:
        return _probe_toolchain(self._bin(request), request.repo_root)[0]

    def inputs(self, request: Request) -> tuple[str, ...]:
        manifests = discover_files_by_extensions(request.repo_root, ("Cargo.toml",), for_tool=True)
        return (*(p for p in _INPUTS if (request.repo_root / p).is_file()), *manifests)

    def analyze(self, request: Request) -> Program:
        if not request.files:
            return Program()
        root, work = request.repo_root.resolve(), request.work_dir
        if not ((root / "Cargo.toml").is_file() or (root / "rust-project.json").is_file()):
            raise ToolError(f"仓库根目录 {root} 缺少 Cargo.toml 或 rust-project.json。")
        binary = self._bin(request)
        _, env, warns = _probe_toolchain(binary, root)
        work.mkdir(parents=True, exist_ok=True)
        env["CARGO_TARGET_DIR"] = tdir = str(work / "target")
        cargo: dict[str, Any] = {
            "buildScripts": {"enable": False, "overrideCommand": ["true"]}, "targetDir": tdir}
        if (feat := request.options.get("features")) is not None:
            cargo["features"] = feat
        ws = root
        if (root / "Cargo.toml").is_file() and not (root / "Cargo.lock").is_file():
            # 复制 Cargo.toml 避免 Cargo 在只读仓库内生成 Cargo.lock
            (ws := work / "workspace").mkdir(exist_ok=True)
            for e in root.iterdir():
                dst = ws / e.name
                if e.name not in (".codekeel", "target", "Cargo.lock") and not os.path.lexists(dst):
                    dst.write_bytes(e.read_bytes()) if e.name == "Cargo.toml" else dst.symlink_to(e)
        cfg, scip_out = work / "ra-config.json", work / "index.scip"
        cfg.write_text(json.dumps({"cargo": cargo, "procMacro": {"enable": False}}), encoding="utf-8")
        cmd = [str(binary), "scip", str(ws), "--output", str(scip_out),
               "--config-path", str(cfg), "--exclude-vendored-libraries"]
        res = run_command(cmd, cwd=ws, env=env, timeout_s=float(request.options.get("timeout", 300.0)),
                          tool_name="rust-analyzer", install_hint=_HINT)
        if _FALLBACK in res.stderr:
            err = next((s for ln in res.stderr.splitlines()
                        if "error:" in (s := ln.strip()).lower()), _FALLBACK)
            raise ToolError(f"rust-analyzer 加载 Cargo 元数据失败（已拒绝不完整结果）：{err}")
        if not scip_out.is_file():
            raise ToolError(f"rust-analyzer scip 已退出但未生成索引文件：{scip_out}")
        prog = read_scip(scip_out, root, RustLanguage(), files=request.files)
        add_blind_spots(prog, root)
        prog.warnings.extend(warns)
        return prog
