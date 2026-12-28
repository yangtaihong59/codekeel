"""通用 SCIP 阅读器：将解码后的 `ScipIndex` 按 `Language` 规则翻译为 `Program`。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from codekeel.config import normalize_rel_path
from codekeel.program import scip_index as si
from codekeel.program.program import Blind, Definition, Program, Reference, Span
from codekeel.program.scip_languages import Language

_KIND_MAP = {
    3: "type", 4: "function", 7: "class", 8: "const", 9: "method", 11: "type", 17: "function", 21: "port",
    25: "function", 26: "method", 27: "port", 31: "class", 42: "port", 43: "class", 47: "class", 49: "class",
    53: "port", 54: "type", 55: "type", 56: "port", 59: "class", 61: "const", 66: "method", 68: "method",
    69: "method", 70: "method", 80: "method", 82: "const",
}
_MOD_KINDS = frozenset({16, 29, 30, 35})
_PATH_TOK_RE = re.compile(rb"//[^\n]*|r#\w+|#[^\n]*|[^\W\d]\w*|[*{}(),\n]")
_WORD_RE = re.compile(rb"\w+")
_POS_ENC, _EMPTY = {1: "utf-8", 2: "utf-16"}, si.ScipSymbolInfo()


@dataclass(frozen=True, slots=True)
class FileContext:
    path: str
    lines: list[bytes]
    encoding: str
    scan: Any


def to_utf8_col(line_bytes: bytes, col: int, enc: str) -> int:
    if col <= 0 or enc == "utf-8" or line_bytes.isascii():
        return max(0, min(col, len(line_bytes)))
    text = line_bytes.decode("utf-8", "replace")
    return len(text.encode("utf-16-le")[: col * 2].decode("utf-16-le", "ignore").encode("utf-8"))


def range_to_span(rng: tuple[int, ...], lines: list[bytes], enc: str) -> Span:
    l0 = rng[0]
    l1, rc1 = (l0, rng[2]) if len(rng) == 3 else (rng[2], rng[3])
    c0 = to_utf8_col(lines[l0], rng[1], enc) if 0 <= l0 < len(lines) else rng[1]
    c1 = to_utf8_col(lines[l1], rc1, enc) if 0 <= l1 < len(lines) else rc1
    return (l0 + 1, c0, l1 + 1, c1)


def package_of(sym: str) -> str:
    return " ".join(sym.split(" ", 4)[:4])


def _names_after(lines: list[bytes], line: int, col: int, sep: re.Pattern[bytes]) -> list[tuple[int, int]]:
    """`line` 行 `col` 列的模块名后面紧跟的名字的位置；`{a, b}` 逐项给出。没有名字，或带 `*` 时为空。"""
    if not (m := sep.match(b"\n".join(lines[line - 1 : line + 2]), col)):
        return []
    group = m.string[m.end() : m.end() + 1] in (b"{", b"(")
    text, out, depth, fresh = b"\n".join(lines[line - 1 : line + 400]) if group else m.string, [], 0, True
    for t in _PATH_TOK_RE.finditer(text, m.end() + group):
        tok = t.group()
        if tok in b"{(":
            depth += 1
        elif tok in b"})":
            if (depth := depth - 1) < 0:
                break
        elif depth or tok[:1] in b"/#":
            continue
        elif tok == b"\n":
            if not group and out:
                break
        elif tok == b",":
            fresh = True
        elif fresh:
            if tok == b"*":
                return []
            before, fresh = text[: t.start()], False
            out.append((line + before.count(b"\n"), t.start() - before.rfind(b"\n") - 1))
            if not group and m.lastgroup != "list":
                break
    return out


def _header_lines(lines: list[bytes], l0: int, nl0: int) -> list[str]:
    st = max(0, l0)
    while st > 0 and lines[st - 1].lstrip().startswith(b"#"):
        st -= 1
    return [lines[i].decode("utf-8", "replace") for i in range(st, min(len(lines), max(l0, nl0) + 1))]


def _excluded(root: Path, rel: str, *, skip_target: bool = False) -> bool:
    p = Path(rel)
    return (not rel or rel.startswith("/") or ".." in p.parts or (skip_target and "target" in p.parts[:-1])
            or any((root / d / "CACHEDIR.TAG").is_file() for d in p.parents if d.parts))


def _enrich_nested(defs: list[Definition]) -> tuple[dict[str, list[Definition]], dict[str, str]]:
    """原地为嵌套在函数/方法体内的定义补上外层 owner，并返回按文件索引与父定义映射。"""
    by_idx: dict[str, list[int]] = {}
    for i, d in enumerate(defs):
        by_idx.setdefault(d.path, []).append(i)
    parent: dict[str, str] = {}
    for idxs in by_idx.values():
        idxs.sort(key=lambda i: (defs[i].span[0], defs[i].span[1], -defs[i].span[2], -defs[i].span[3]))
        stack: list[int] = []
        for i in idxs:
            d = defs[i]
            while stack and not (defs[stack[-1]].span[:2] <= d.span[:2]
                                 and d.span[2:] <= defs[stack[-1]].span[2:]):
                stack.pop()
            if stack and (o := defs[stack[-1]]).span != d.span:
                parent[d.key] = o.key
                oq = f"{o.owner}.{o.name}" if o.owner else o.name
                rem = d.owner.removeprefix(o.owner).lstrip(".") if o.owner else d.owner
                if o.kind in ("function", "method") and rem != o.name and not rem.startswith(f"{o.name}."):
                    defs[i] = replace(d, owner=f"{oq}.{rem}" if rem else oq)
            stack.append(i)
    return {p: [defs[i] for i in xs] for p, xs in by_idx.items()}, parent


def read_scip(index_path: Path, repo_root: Path, chosen: Language, *, files: Iterable[str] = ()) -> Program:
    index = si.parse_scip_index(index_path.read_bytes())
    docs = {rel: doc for rel, doc in index.documents.items() if not _excluded(repo_root, rel)}
    fctx_map, modules, raw_defs, test_regions, loc_to_idx, sym_to_idxs = {}, {}, [], {}, {}, {}
    for rel, doc in docs.items():
        lines = fp.read_bytes().split(b"\n") if (fp := repo_root / rel).is_file() else []
        enc = _POS_ENC.get(doc.position_encoding, chosen.default_col_encoding)
        fctx_map[rel] = FileContext(rel, lines, enc, chosen.scan_file(lines))
    test_files = chosen.find_test_files(docs, fctx_map)
    for rel, doc in docs.items():
        fctx = fctx_map[rel]
        lines, enc = fctx.lines, fctx.encoding
        root_mod, test_mods, item_occs = "", chosen.test_statements(fctx.scan), []
        for o in doc.occurrences:
            if not (o.roles & si.ROLE_DEFINITION) or si.is_non_def_symbol(o.symbol):
                continue
            info = index.symbols.get(o.symbol, _EMPTY)
            if info.kind in _MOD_KINDS or o.symbol.endswith(chosen.module_suffixes):
                modules[o.symbol] = rel
                if o.range[:2] == (0, 0) and not root_mod:
                    root_mod = o.symbol
                elif o.enclosing_range and chosen.is_test(
                    rel, o.symbol, hdr=_header_lines(lines, o.enclosing_range[0], o.range[0])):
                    s = range_to_span(o.enclosing_range, lines, enc)
                    test_mods.append((s[0], max(s[0], s[2] - (s[3] == 0 and s[2] > s[0]))))
            else:
                item_occs.append(o)
        if file_is_test := rel in test_files or chosen.is_test(rel, scan=fctx.scan):
            if n_lines := len(lines) - (lines[-1:] == [b""]):
                test_regions[rel] = [(1, n_lines)]
        elif test_mods:
            test_regions[rel] = sorted(set(test_mods))
        start = len(raw_defs)
        for occ in item_occs:
            info = index.symbols.get(occ.symbol, _EMPTY)
            kind = _KIND_MAP.get(info.kind) or (
                None if info.kind else chosen.infer_kind(occ.symbol, info.signature, info.impls))
            owner, name = chosen.split_owner_name(occ.symbol, info.display_name, root_mod)
            if not kind or not name:
                continue
            span = range_to_span(rng := occ.enclosing_range or occ.range, lines, enc)
            if (prev := loc_to_idx.get(lk := (rel, span, name))) is not None:
                sym_to_idxs.setdefault(occ.symbol, {})[prev] = None
                continue
            hdr = _header_lines(lines, rng[0], occ.range[0])
            is_test = (file_is_test or bool(occ.roles & si.ROLE_TEST)
                       or any(a <= span[0] and span[2] <= b for a, b in test_mods)
                       or chosen.is_test(rel, occ.symbol, owner, name, hdr))
            loc_to_idx[lk] = idx = len(raw_defs)
            sym_to_idxs.setdefault(occ.symbol, {})[idx] = None
            raw_defs.append(Definition(occ.symbol, rel, name, kind, span, owner, info.signature,
                                       info.doc, chosen.is_public(name, info.signature, hdr), is_test))
        chosen.adjust_file_defs(doc, fctx, raw_defs, start)

    counts = Counter(d.key for d in raw_defs)
    defs = [d if counts[d.key] == 1 else replace(d, key=f"{d.key}@{d.path}:{d.span[0]}:{d.span[1]}")
            for d in raw_defs]
    by_file, parent = _enrich_nested(defs)
    by_key = {d.key: d for d in defs}
    sym_to_keys = {sym: [defs[i].key for i in idxs] for sym, idxs in sym_to_idxs.items()}
    repo_pkgs = {package_of(s) for s in (*sym_to_keys, *modules)}
    refs, blinds, seen_rel, seen_blind = [], [], set(), set()

    def add_blind(path: str, line: int, name: str, reason: str) -> None:
        if (bkey := (path, line, name)) not in seen_blind:
            seen_blind.add(bkey)
            blinds.append(Blind(path, line, name, reason))

    def disamb(keys: list[str], path: str, line: int, col: int) -> str | None:
        if len(keys) == 1:
            return keys[0]
        encl = sorted((d for d in by_file.get(path, ()) if d.span[:2] <= (line, col) <= d.span[2:]),
                      key=lambda d: (d.span[2] - d.span[0], d.span[3] - d.span[1]))
        for enc in encl:
            if same := [k for k in keys if by_key[k].path == path and parent.get(k) == enc.key]:
                return same[0] if len(same) == 1 else None
            if enc.key in keys:
                return enc.key
        top = [k for k in keys if k not in parent]
        return top[0] if len(top) == 1 else None

    def resolve_sym(sym: str, path: str, line1: int, col: int) -> str | None:
        keys = sym_to_keys.get(sym)
        if not keys and (al := chosen.resolve_alias(sym, path, sym_to_keys, modules)) and al[1] != "skip":
            keys = sym_to_keys.get(al[0])
        return disamb(keys, path, line1, col) if keys else None

    def is_found(sym: str, path: str) -> bool:
        return (sym in sym_to_keys or sym in modules or package_of(sym) not in repo_pkgs
                or chosen.resolve_alias(sym, path, sym_to_keys, modules) is not None)

    for rel, doc in docs.items():
        fctx, resolved = fctx_map[rel], set()
        chosen.prepare_file(doc, fctx, resolve_sym)
        found = {range_to_span(o.range, fctx.lines, fctx.encoding)[:2]
                 for o in doc.occurrences if si.is_non_def_symbol(o.symbol) or is_found(o.symbol, rel)}
        written: dict[tuple[int, int], str] = {}
        for occ in doc.occurrences:
            if (occ.roles & si.ROLE_DEFINITION) or si.is_non_def_symbol(occ.symbol):
                continue
            line1, c0, l1, c1 = range_to_span(occ.range, fctx.lines, fctx.encoding)
            row = fctx.lines[line1 - 1] if line1 <= len(fctx.lines) else b""
            c1 = len(row) if l1 != line1 else c1
            if row and not row[c0:c1].strip():
                continue
            resolved.add((line1, c0, c1))
            sym, keys, target, external, override = occ.symbol, None, "", "", ""
            if sym in sym_to_keys:
                keys = sym_to_keys[sym]
            elif sym in modules:
                if (target := modules[sym]) == rel:
                    continue
            elif (alias := chosen.resolve_alias(sym, rel, sym_to_keys, modules)) is not None:
                hit, override = alias
                if override == "skip" or hit == rel:
                    continue
                keys, target = (sym_to_keys[hit], "") if hit in sym_to_keys else (None, hit)
            else:
                external = chosen.format_external(sym)
            tkind = by_key[keys[0]].kind if keys else ("module" if target else "")
            # `crate::config::LIMIT` 用到的是 LIMIT；`crate`、`config` 只是路过，不算依赖那两个文件。
            # 后面有名字查不到时仍保留它前面的模块，免得漏掉依赖。
            is_ext_module = bool(external) and sym.endswith(chosen.module_suffixes)
            names = []
            if tkind == "module" or is_ext_module:
                names = _names_after(fctx.lines, line1, c1, chosen.path_sep)
            if tkind == "module" and names and found.issuperset(names):
                continue
            # `std::sync::Arc` 其实定义在 alloc；按代码里的写法也记一份，禁用 `std::sync::Arc` 才能生效。
            for ln, col in names if is_ext_module else ():
                name = _WORD_RE.match(fctx.lines[ln - 1], col).group().decode()
                written[ln, col] = f"{written.get((line1, c0), external)}{chosen.joiner}{name}"
            if (classified := chosen.classify_role(fctx, occ, c0, c1, tkind)) is None:
                continue
            role, src = classified if isinstance(classified, tuple) else (classified, "")
            if override and role not in ("import", "import_type", "implement", "inherit"):
                role = override
            if keys is not None and not (target := disamb(keys, rel, line1, c0) or ""):
                add_blind(rel, line1, by_key[keys[0]].name, "同名符号无法唯一定位")
                continue
            if external and chosen.missing_is_blind and package_of(sym) in repo_pkgs:
                name = chosen.split_owner_name(sym, index.symbols.get(sym, _EMPTY).display_name, "")[1]
                add_blind(rel, line1, name or external, "索引缺少仓内定义（宏展开或派生生成）")
                continue
            refs.append(Reference(rel, line1, c0, role, target=target, external=external, source=src))
            if external and written.get((line1, c0), external) != external:
                refs.append(Reference(rel, line1, c0, role, external=written[line1, c0], source=src))
            if role in ("inherit", "implement"):
                seen_rel.add((rel, line1, target or external))
        blinds.extend(chosen.collect_file_blind(fctx, doc, resolved))

    for sym, keys in sym_to_keys.items():
        for tsym in index.symbols.get(sym, _EMPTY).impls:
            dkeys = sym_to_keys.get(tsym)
            for sk in keys:
                sd = by_key[sk]
                tgt = disamb(dkeys, sd.path, sd.span[0], sd.span[1]) if dkeys else ""
                ext = "" if dkeys else chosen.format_external(tsym)
                if not (tgt or ext) or (dedup := (sd.path, sd.span[0], tgt or ext)) in seen_rel:
                    continue
                seen_rel.add(dedup)
                is_impl = sd.kind == "method" or (
                    by_key[tgt].kind == "port" if tgt else tsym.endswith(chosen.port_suffixes))
                refs.append(Reference(sd.path, sd.span[0], sd.span[1],
                                      "implement" if is_impl else "inherit", target=tgt, external=ext))

    indexed = set(docs)
    listed = [n for r in files if (n := normalize_rel_path(r))
              and (n in indexed or not _excluded(repo_root, n, skip_target=True))]
    uncovered = {p: "未出现在 SCIP 索引中" for p in listed if p not in indexed}
    return Program(sorted(set(listed) | indexed), defs, refs, blinds, uncovered, test_regions)
