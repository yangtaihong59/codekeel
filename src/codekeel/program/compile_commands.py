"""查找并加载 compile_commands.json，筛留影响解析的编译参数并定位内置头目录。"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from codekeel.config import normalize_rel_path
from codekeel.program.adapter import ToolError

_MAJOR_RE = re.compile(r"(\d+)\.\d+")
_MSVC_TOK_RE = re.compile(r'(?:[^\s"]|"[^"]*")+')
_MSVC_DRIVERS = frozenset({"cl", "cl.exe", "clang-cl", "clang-cl.exe"})

# 仅保留真正影响预处理、头文件查找与语法/语义解析的参数，其余全部舍弃。
_PATH_FLAGS: tuple[str, ...] = (
    "-isystem", "-iquote", "-idirafter", "-include", "-imacros", "-isysroot", "-iframework", "-I", "-F",
)
_EQ_PATH_FLAGS: tuple[str, ...] = ("--sysroot", "-resource-dir")
_ARG_FLAGS = frozenset({"-D", "-U", "-x", "-target", "--target", "-arch"})
_KEEP_EXACT = frozenset({
    "-frtti", "-fno-rtti", "-fexceptions", "-fno-exceptions",
    "-fms-extensions", "-fms-compatibility", "-fgnu-keywords", "-fno-gnu-keywords",
    "-fshort-wchar", "-fsigned-char", "-funsigned-char", "-fobjc-arc", "-fblocks",
    "-pthread", "-nostdinc", "-nostdinc++", "-nobuiltininc", "-ansi", "-undef", "-m32", "-m64", "-mx32",
})
_KEEP_PREFIXES: tuple[str, ...] = (
    "-D", "-U", "-std=", "--std=", "-stdlib=", "-x", "-target=", "--target=",
    "-fms-compatibility-version=", "-fconstexpr-depth=", "-fconstexpr-steps=", "-ftemplate-depth=",
)
_MSVC_OPTS: tuple[tuple[str, str, bool], ...] = (
    ("/external:I", "-isystem", True),
    ("/FI", "-include", True),
    ("/I", "-I", True),
    ("/D", "-D", False),
    ("/U", "-U", False),
)


def find_compile_commands(repo_root: Path, *, explicit: str | Path | None = None) -> Path | None:
    """按显式配置 -> 仓库根 -> `build/` 查找 compile_commands.json。"""
    root = repo_root.resolve()
    if explicit is not None and (raw := str(explicit).strip()):
        p = Path(raw).expanduser()
        p = p if p.is_absolute() else root / p
        p = p / "compile_commands.json" if p.is_dir() else p
        if p.is_file():
            return p.resolve()
        raise ToolError(f"未找到指定的 compile_commands.json：{explicit}；请先生成或修正路径。")

    for rel in ("compile_commands.json", "build/compile_commands.json"):
        if (cand := root / rel).is_file():
            return cand.resolve()
    return None


def _query_dir(exe: str, flag: str) -> Path | None:
    try:
        out = subprocess.run([exe, flag], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = out.stdout.strip()
    return Path(text) if out.returncode == 0 and text else None


def find_resource_headers(version_str: str, options: Mapping[str, Any]) -> tuple[tuple[str, ...], str]:
    """定位 libclang 内置头：显式配置 > 同主版本 Clang > GCC 内置头 > 安装提示告警。"""
    if explicit := options.get("resource_dir"):
        p = Path(str(explicit))
        if not (p / "include/stddef.h").is_file():
            raise ToolError(f"指定的 resource_dir 缺少 Clang 内置头文件（stddef.h）：{p}")
        return (f"-resource-dir={p}",), ""

    major = m.group(1) if (m := _MAJOR_RE.search(version_str)) else ""
    cands: list[Path] = []
    for exe in ([f"clang-{major}", "clang"] if major else ["clang"]):
        if (p := _query_dir(exe, "-print-resource-dir")) and (not major or p.name.startswith(major)):
            cands.append(p)
    if major:
        for base in (Path(f"/usr/lib/llvm-{major}/lib/clang"), Path("/usr/lib/clang")):
            cands.extend(sorted(base.glob(f"{major}*"), reverse=True))
    if hit := next((c for c in cands if (c / "include/stddef.h").is_file()), None):
        return (f"-resource-dir={hit}",), ""

    hint = f"apt install libclang-common-{major}-dev" if major else "安装 clang"
    gcc_cands = [p] if (p := _query_dir("gcc", "-print-file-name=include")) else []
    gcc_cands.extend(sorted(Path("/usr/lib/gcc").glob("*/*/include"), reverse=True))
    if gcc_inc := next((c for c in gcc_cands if (c / "stddef.h").is_file()), None):
        # 用 -idirafter 放在系统头之后，补齐 stddef.h/stdarg.h 且不遮蔽 /usr/include。
        msg = f"未找到匹配的 Clang 内置头，已借用 GCC 内置头（{gcc_inc}）；如遇报错请执行 {hint}。"
        return ("-idirafter", str(gcc_inc)), msg

    msg = (
        f"未找到与 {version_str} 匹配的 Clang 或 GCC 内置头（缺 stddef.h）；"
        f"请安装（Linux: {hint}；macOS: xcode-select --install）或设置 tools.cpp.resource_dir。"
    )
    return (), msg


def _abs(val: str, cwd: Path) -> str:
    if os.path.isabs(val) or (len(val) >= 3 and val[1] == ":" and val[2] in ("/", "\\")):
        return val
    return str((cwd / val).resolve())


def _split_tokens(text: str, *, posix: bool) -> list[str]:
    if not posix:
        return _MSVC_TOK_RE.findall(text)
    try:
        return shlex.split(text, posix=True)
    except ValueError as exc:
        raise ToolError(f"compile_commands.json 编译命令语法错误：{exc}") from exc


def _split_command(entry: Mapping[str, Any]) -> tuple[list[str], bool]:
    if isinstance(entry.get("arguments"), list):
        tokens = [str(x) for x in entry["arguments"]]
    else:
        cmd = str(entry.get("command") or "")
        head = cmd.lstrip().split(None, 1)[0].strip("\"'") if cmd.strip() else ""
        drv = Path(head.replace("\\", "/")).name.lower()
        tokens = _split_tokens(cmd, posix=drv not in _MSVC_DRIVERS and " /I" not in cmd)
    drv = Path(tokens[0].replace("\\", "/")).name.lower() if tokens else ""
    is_msvc = drv in _MSVC_DRIVERS or any(t.startswith(("/I", "/D", "/std:", "/FI")) for t in tokens[1:8])
    return tokens, is_msvc


def _expand_rsp(tokens: Sequence[str], cwd: Path, posix: bool) -> list[str]:
    out: list[str] = []
    for tok in tokens:
        if tok.startswith("@") and len(tok) > 1 and (rsp := Path(_abs(tok[1:].strip('"'), cwd))).is_file():
            out.extend(_split_tokens(rsp.read_text(encoding="utf-8", errors="replace"), posix=posix))
        else:
            out.append(tok)
    return out


def _translate_msvc(tok: str, nxt: str | None, cwd: Path) -> tuple[list[str], int]:
    for pref, flag, is_path in _MSVC_OPTS:
        if tok == pref and nxt is not None:
            raw = nxt.strip('"')
            val = _abs(raw, cwd) if is_path else raw
            return ([flag, val] if len(flag) > 2 else [flag + val]), 2
        if tok.startswith(pref) and len(tok) > len(pref):
            raw = tok[len(pref) :].strip('"')
            val = _abs(raw, cwd) if is_path else raw
            return ([flag, val] if len(flag) > 2 else [flag + val]), 1
    if tok.lower().startswith("/std:"):
        std = tok[5:].lower()
        return [f"-std={'c++23' if std == 'c++latest' else std}"], 1
    return [], 1


def normalize_compile_flags(
    entry: Mapping[str, Any],
    *,
    resource_dir: str | None = None,
    extra_args: Sequence[str] = (),
    fallback_dir: Path | None = None,
) -> list[str]:
    """仅保留影响预处理与语法/语义解析的参数，把相对路径锚定到 entry.directory。"""
    cwd = Path(str(entry.get("directory") or fallback_dir or ".")).resolve()
    raw_tokens, is_msvc = _split_command(entry)
    tokens = _expand_rsp(raw_tokens[1:], cwd, posix=not is_msvc)
    out, has_res, i = [], False, 0
    while i < len(tokens):
        tok, nxt = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else None
        if is_msvc and tok.startswith("/"):
            added, step = _translate_msvc(tok, nxt, cwd)
            out.extend(added)
            i += step
        elif (tok in _PATH_FLAGS or tok in _EQ_PATH_FLAGS) and nxt is not None:
            has_res = has_res or tok == "-resource-dir"
            out.extend((tok, _abs(nxt, cwd)))
            i += 2
        elif tok in _ARG_FLAGS and nxt is not None:
            out.extend((tok, nxt))
            i += 2
        elif p := next((x for x in _PATH_FLAGS if tok.startswith(x) and len(tok) > len(x)), ""):
            out.append(p + _abs(tok[len(p) :], cwd))
            i += 1
        elif p := next((f"{x}=" for x in _EQ_PATH_FLAGS if tok.startswith(f"{x}=")), ""):
            has_res = has_res or p == "-resource-dir="
            out.append(p + _abs(tok[len(p) :], cwd))
            i += 1
        else:
            if tok in _KEEP_EXACT or tok.startswith(_KEEP_PREFIXES):
                out.append(tok)
            i += 1
    if is_msvc:
        out.extend(("-fms-extensions", "-fms-compatibility"))
    if not has_res:
        out.extend([f"-resource-dir={resource_dir}"] if resource_dir else extra_args)
    return out


def read_compile_database(cc_path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(cc_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError(f"无法读取 compile_commands.json（{cc_path}）：{exc}") from exc
    if not isinstance(raw, list):
        raise ToolError(f"compile_commands.json 格式错误，应为 JSON 数组：{cc_path}")
    return [item for item in raw if isinstance(item, dict) and item.get("file")]


def build_compile_units(
    entries: Sequence[Mapping[str, Any]],
    fallback_dir: Path,
    repo_root: Path,
    tracked: frozenset[str],
    *,
    extra_args: Sequence[str] = (),
) -> list[tuple[Path, str, tuple[str, ...]]]:
    """筛出仓内待分析源文件的编译单元，按路径排序去重。"""
    repo_prefix = repo_root.resolve().as_posix().rstrip("/") + "/"
    units: dict[str, tuple[Path, str, tuple[str, ...]]] = {}
    for entry in entries:
        cwd = Path(str(entry.get("directory") or fallback_dir)).resolve()
        fp = Path(_abs(str(entry["file"]), cwd)).resolve()
        fstr = fp.as_posix()
        if fp.is_file() and fstr.startswith(repo_prefix):
            rel = normalize_rel_path(fstr[len(repo_prefix) :])
            if rel in tracked and fstr not in units:
                args = tuple(normalize_compile_flags(entry, extra_args=extra_args, fallback_dir=fallback_dir))
                units[fstr] = (fp, rel, args)
    return [units[k] for k in sorted(units)]
