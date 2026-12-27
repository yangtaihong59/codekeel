"""Mount Slot B1: Compiler-grade symbol & cross-file reference importer (`SCIP` & `clangd`).

Supports:
1. Binary `.scip` protobuf wire format decoded in pure Python (zero `protobuf` dependency),
   plus SCIP JSON export (`.scip.json` / `.json`).
2. `clangd` YAML/JSON symbol index exports (multi-document `clangd-indexer` YAML or JSON) and
   `compile_commands.json` companion discovery.

Imported edges receive `confidence="确定"` and `via="scip"` / `"clangd"` (upgrading lower-confidence
fallback edges where they overlap) while preserving CodeKeel's upper-layer HTTP and AFSIM
`wsf_type`/`wsf_script` cross-language bridges on top.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import yaml

from codekeel.config import CodeKeelConfig, is_rust_path, normalize_rel_path
from codekeel.index.schema import EdgeRecord, NodeRecord

CONFIDENCE_CERTAIN = "确定"

# Official SCIP SymbolRole bitmask
SCIP_ROLE_DEFINITION = 0x1
SCIP_ROLE_IMPORT = 0x2
SCIP_ROLE_WRITE_ACCESS = 0x4
SCIP_ROLE_READ_ACCESS = 0x8
SCIP_ROLE_FORWARD_DEFINITION = 0x40

# Subset of SCIP SymbolInformation.Kind enum -> CodeKeel node kind
_SCIP_KIND_MAP: dict[int, str] = {
    7: "class",
    8: "const",
    11: "type",   # Enum
    17: "function",
    21: "port",   # Interface
    26: "method",
    49: "class",  # Struct
    53: "port",   # Trait
    54: "type",   # TypeAlias
}

_CLANGD_KIND_MAP: dict[str, str] = {
    "Function": "function",
    "Method": "method",
    "StaticMethod": "method",
    "Constructor": "method",
    "Destructor": "method",
    "Class": "class",
    "Struct": "class",
    "Interface": "port",
    "Enum": "type",
    "TypeAlias": "type",
    "Typedef": "type",
    "Constant": "const",
    "Variable": "const",
}


@dataclass(frozen=True)
class CompilerSymbol:
    """Normalized symbol definition imported from SCIP or clangd."""

    symbol_id: str
    display_name: str
    kind: str  # function | method | class | type | port | const
    path: str
    line: int
    end_line: int
    documentation: str
    source: str  # "scip" | "clangd"
    enclosing_symbol: str = ""


@dataclass(frozen=True)
class CompilerReference:
    """Normalized symbol reference/occurrence imported from SCIP or clangd."""

    symbol_id: str
    path: str
    line: int
    kind: str  # call | import | use_type | implement | inherit | write | read
    source: str  # "scip" | "clangd"


@dataclass(frozen=True)
class CompilerIndexData:
    source: str  # "scip" | "clangd"
    tool_name: str
    symbols: tuple[CompilerSymbol, ...]
    references: tuple[CompilerReference, ...]
    relationships: tuple[tuple[str, str, str], ...] = ()  # (src_sym, dst_sym, kind)


@dataclass(frozen=True)
class CompilerMergeResult:
    nodes_added: tuple[NodeRecord, ...]
    edges_added: tuple[EdgeRecord, ...]
    upgraded_count: int
    sources_used: tuple[str, ...]


# ---------------------------------------------------------------------------
# Pure-Python SCIP Protobuf Wire Reader & Writer (Zero `protobuf` Dependency)
# ---------------------------------------------------------------------------


def _read_varint(buf: bytes | memoryview, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 64:
            raise ValueError("SCIP protobuf varint overflow")
    raise ValueError("SCIP protobuf truncated varint")


def iter_pb_fields(buf: bytes | memoryview) -> Iterable[tuple[int, int, Any]]:
    """Yield `(field_number, wire_type, value)` for a protobuf message buffer."""
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x7
        if wire_type == 0:  # varint
            val, pos = _read_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:  # 64-bit
            if pos + 8 > n:
                raise ValueError("SCIP protobuf truncated 64-bit field")
            yield field_num, wire_type, bytes(buf[pos : pos + 8])
            pos += 8
        elif wire_type == 2:  # length-delimited
            length, pos = _read_varint(buf, pos)
            if pos + length > n:
                raise ValueError("SCIP protobuf truncated length-delimited field")
            yield field_num, wire_type, buf[pos : pos + length]
            pos += length
        elif wire_type == 5:  # 32-bit
            if pos + 4 > n:
                raise ValueError("SCIP protobuf truncated 32-bit field")
            yield field_num, wire_type, bytes(buf[pos : pos + 4])
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}")


def decode_packed_varints(buf: bytes | memoryview) -> list[int]:
    out: list[int] = []
    pos = 0
    n = len(buf)
    while pos < n:
        val, pos = _read_varint(buf, pos)
        # int32 two's complement sign decode
        if val >= (1 << 31):
            val -= 1 << 32
        out.append(val)
    return out


def _encode_varint(val: int) -> bytes:
    if val < 0:
        val += 1 << 64
    out = bytearray()
    while True:
        byte = val & 0x7F
        val >>= 7
        if val:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _pb_varint_field(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _pb_bytes_field(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


def encode_scip_protobuf(index_dict: dict[str, Any]) -> bytes:
    """Encode a SCIP index mapping into standard binary `.scip` protobuf wire bytes."""
    chunks: list[bytes] = []
    meta = index_dict.get("metadata") or {}
    if meta:
        m_parts: list[bytes] = []
        if meta.get("version") is not None:
            m_parts.append(_pb_varint_field(1, int(meta["version"])))
        tool = meta.get("tool_info") or {}
        if tool:
            t_parts: list[bytes] = []
            if tool.get("name"):
                t_parts.append(_pb_bytes_field(1, str(tool["name"]).encode("utf-8")))
            if tool.get("version"):
                t_parts.append(_pb_bytes_field(2, str(tool["version"]).encode("utf-8")))
            m_parts.append(_pb_bytes_field(2, b"".join(t_parts)))
        if meta.get("project_root"):
            m_parts.append(_pb_bytes_field(3, str(meta["project_root"]).encode("utf-8")))
        tde = meta.get("text_document_encoding", meta.get("textDocumentEncoding"))
        if tde is not None:
            m_parts.append(_pb_varint_field(4, int(tde)))
        chunks.append(_pb_bytes_field(1, b"".join(m_parts)))

    for doc in index_dict.get("documents", ()):
        d_parts: list[bytes] = []
        rel = doc.get("relative_path") or doc.get("relativePath") or ""
        if rel:
            d_parts.append(_pb_bytes_field(1, str(rel).encode("utf-8")))
        for occ in doc.get("occurrences", ()):
            o_parts: list[bytes] = []
            rng = occ.get("range") or []
            if rng:
                packed = b"".join(_encode_varint(int(x)) for x in rng)
                o_parts.append(_pb_bytes_field(1, packed))
            if occ.get("symbol"):
                o_parts.append(_pb_bytes_field(2, str(occ["symbol"]).encode("utf-8")))
            roles = occ.get("symbol_roles", occ.get("symbolRoles", 0))
            if roles:
                o_parts.append(_pb_varint_field(3, int(roles)))
            d_parts.append(_pb_bytes_field(2, b"".join(o_parts)))
        for sym in doc.get("symbols", ()):
            s_parts: list[bytes] = []
            if sym.get("symbol"):
                s_parts.append(_pb_bytes_field(1, str(sym["symbol"]).encode("utf-8")))
            for doc_str in sym.get("documentation", ()):
                s_parts.append(_pb_bytes_field(3, str(doc_str).encode("utf-8")))
            for rel_item in sym.get("relationships", ()):
                r_parts: list[bytes] = []
                if rel_item.get("symbol"):
                    r_parts.append(_pb_bytes_field(1, str(rel_item["symbol"]).encode("utf-8")))
                if rel_item.get("is_reference"):
                    r_parts.append(_pb_varint_field(2, 1))
                if rel_item.get("is_implementation"):
                    r_parts.append(_pb_varint_field(3, 1))
                if rel_item.get("is_type_definition"):
                    r_parts.append(_pb_varint_field(4, 1))
                if rel_item.get("is_definition"):
                    r_parts.append(_pb_varint_field(5, 1))
                s_parts.append(_pb_bytes_field(4, b"".join(r_parts)))
            if sym.get("kind"):
                s_parts.append(_pb_varint_field(5, int(sym["kind"])))
            disp = sym.get("display_name") or sym.get("displayName") or ""
            if disp:
                s_parts.append(_pb_bytes_field(6, str(disp).encode("utf-8")))
            enc = sym.get("enclosing_symbol") or sym.get("enclosingSymbol") or ""
            if enc:
                s_parts.append(_pb_bytes_field(7, str(enc).encode("utf-8")))
            d_parts.append(_pb_bytes_field(3, b"".join(s_parts)))
        if doc.get("language"):
            d_parts.append(_pb_bytes_field(4, str(doc["language"]).encode("utf-8")))
        pos_enc = doc.get("position_encoding", doc.get("positionEncoding"))
        if pos_enc is not None:
            d_parts.append(_pb_varint_field(6, int(pos_enc)))
        chunks.append(_pb_bytes_field(2, b"".join(d_parts)))

    return b"".join(chunks)


def _symbol_short_name(scip_symbol: str) -> str:
    """Derive a clean readable name from a SCIP descriptor string (e.g. `foo/Bar#baz().` -> `baz`)."""
    cleaned = scip_symbol.strip().rstrip(".#/:!()[]")
    if not cleaned:
        return ""
    tokens = re.split(r"[/.#: ]+", cleaned)
    for tok in reversed(tokens):
        t = tok.strip("`()[]")
        if t:
            return t
    return cleaned


def _infer_scip_kind(scip_symbol: str, kind_code: int) -> str:
    if kind_code in _SCIP_KIND_MAP:
        return _SCIP_KIND_MAP[kind_code]
    if scip_symbol.endswith("()."):
        return "method" if "#" in scip_symbol else "function"
    if scip_symbol.endswith("#"):
        return "class"
    return "function"


def _parse_scip_pb_bytes(raw: bytes) -> CompilerIndexData:
    tool_name = "scip"
    symbols_meta: dict[str, dict[str, Any]] = {}
    doc_entries: list[tuple[str, list[tuple[list[int], str, int]], list[dict[str, Any]]]] = []
    relationships: list[tuple[str, str, str]] = []

    def _decode_symbol_info(buf: bytes | memoryview) -> dict[str, Any]:
        info: dict[str, Any] = {
            "symbol": "",
            "documentation": [],
            "kind": 0,
            "display_name": "",
            "enclosing_symbol": "",
            "relationships": [],
        }
        for fnum, wtype, val in iter_pb_fields(buf):
            if fnum == 1 and wtype == 2:
                info["symbol"] = bytes(val).decode("utf-8", errors="replace")
            elif fnum == 3 and wtype == 2:
                info["documentation"].append(bytes(val).decode("utf-8", errors="replace"))
            elif fnum == 4 and wtype == 2:
                rel_sym = ""
                is_impl = False
                is_type_def = False
                for rf, rw, rv in iter_pb_fields(val):
                    if rf == 1 and rw == 2:
                        rel_sym = bytes(rv).decode("utf-8", errors="replace")
                    elif rf == 3 and rw == 0:
                        is_impl = bool(rv)
                    elif rf == 4 and rw == 0:
                        is_type_def = bool(rv)
                if rel_sym:
                    info["relationships"].append((rel_sym, is_impl, is_type_def))
            elif fnum == 5 and wtype == 0:
                info["kind"] = int(val)
            elif fnum == 6 and wtype == 2:
                info["display_name"] = bytes(val).decode("utf-8", errors="replace")
            elif fnum == 7 and wtype == 2:
                info["enclosing_symbol"] = bytes(val).decode("utf-8", errors="replace")
        return info

    for fnum, wtype, val in iter_pb_fields(memoryview(raw)):
        if fnum == 1 and wtype == 2:  # Metadata
            for mf, mw, mv in iter_pb_fields(val):
                if mf == 2 and mw == 2:  # ToolInfo
                    for tf, tw, tv in iter_pb_fields(mv):
                        if tf == 1 and tw == 2:
                            tool_name = bytes(tv).decode("utf-8", errors="replace") or "scip"
        elif fnum == 2 and wtype == 2:  # Document
            rel_path = ""
            occs: list[tuple[list[int], str, int]] = []
            doc_syms: list[dict[str, Any]] = []
            for df, dw, dv in iter_pb_fields(val):
                if df == 1 and dw == 2:
                    rel_path = normalize_rel_path(bytes(dv).decode("utf-8", errors="replace"))
                    if is_rust_path(rel_path):
                        rel_path = ""
                        break
                elif df == 2 and dw == 2:  # Occurrence
                    rng: list[int] = []
                    sym_str = ""
                    roles = 0
                    for of, ow, ov in iter_pb_fields(dv):
                        if of == 1:
                            if ow == 2:
                                rng.extend(decode_packed_varints(ov))
                            elif ow == 0:
                                rng.append(int(ov))
                        elif of == 2 and ow == 2:
                            sym_str = bytes(ov).decode("utf-8", errors="replace")
                        elif of == 3 and ow == 0:
                            roles = int(ov)
                    if sym_str:
                        occs.append((rng, sym_str, roles))
                elif df == 3 and dw == 2:  # SymbolInformation
                    sinfo = _decode_symbol_info(dv)
                    if sinfo["symbol"]:
                        doc_syms.append(sinfo)
                        symbols_meta[sinfo["symbol"]] = sinfo
            if rel_path and not is_rust_path(rel_path):
                doc_entries.append((rel_path, occs, doc_syms))
        elif fnum == 3 and wtype == 2:  # external_symbols
            sinfo = _decode_symbol_info(val)
            if sinfo["symbol"]:
                symbols_meta[sinfo["symbol"]] = sinfo

    out_symbols: list[CompilerSymbol] = []
    out_refs: list[CompilerReference] = []
    seen_defs: set[str] = set()

    for rel_path, occs, doc_syms in doc_entries:
        for sinfo in doc_syms:
            for rel_target, is_impl, is_type_def in sinfo["relationships"]:
                rkind = "implement" if is_impl else ("use_type" if is_type_def else "call")
                relationships.append((sinfo["symbol"], rel_target, rkind))
        for rng, sym_str, roles in occs:
            if sym_str.startswith("local "):
                continue
            start_line = (rng[0] + 1) if len(rng) >= 1 else 1
            end_line = (rng[2] + 1) if len(rng) >= 4 else start_line
            if roles & SCIP_ROLE_DEFINITION:
                if sym_str not in seen_defs:
                    seen_defs.add(sym_str)
                    meta = symbols_meta.get(sym_str) or {}
                    disp = meta.get("display_name") or _symbol_short_name(sym_str)
                    doc_txt = "\n".join(meta.get("documentation") or ()).strip()
                    out_symbols.append(
                        CompilerSymbol(
                            symbol_id=sym_str,
                            display_name=disp,
                            kind=_infer_scip_kind(sym_str, int(meta.get("kind") or 0)),
                            path=rel_path,
                            line=start_line,
                            end_line=max(start_line, end_line),
                            documentation=doc_txt,
                            source="scip",
                            enclosing_symbol=str(meta.get("enclosing_symbol") or ""),
                        )
                    )
            else:
                if roles & SCIP_ROLE_IMPORT:
                    ekind = "import"
                elif roles & SCIP_ROLE_WRITE_ACCESS:
                    ekind = "write"
                else:
                    meta = symbols_meta.get(sym_str) or {}
                    skind = _infer_scip_kind(sym_str, int(meta.get("kind") or 0))
                    ekind = "use_type" if skind in ("class", "type", "port") else "call"
                out_refs.append(
                    CompilerReference(
                        symbol_id=sym_str,
                        path=rel_path,
                        line=start_line,
                        kind=ekind,
                        source="scip",
                    )
                )

    return CompilerIndexData(
        source="scip",
        tool_name=tool_name,
        symbols=tuple(out_symbols),
        references=tuple(out_refs),
        relationships=tuple(relationships),
    )


def _parse_scip_json(data: dict[str, Any]) -> CompilerIndexData:
    """Parse a SCIP JSON export (supports both snake_case and camelCase field names)."""
    raw_bytes = encode_scip_protobuf(data)
    return _parse_scip_pb_bytes(raw_bytes)


def load_scip_index(path: Path) -> CompilerIndexData:
    """Load a SCIP index from either binary `.scip` protobuf or `.scip.json`/`.json`."""
    raw = path.read_bytes()
    if path.suffix.lower() == ".json":
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid SCIP JSON index: {path}")
        return _parse_scip_json(data)
    # protobuf Metadata 字段的 tag 为 0x0a('\n')，长度恰为 123(0x7b='{') 时 lstrip() 会误判为 JSON。
    if raw.lstrip().startswith(b"{"):
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _parse_scip_pb_bytes(raw)
        if isinstance(data, dict):
            return _parse_scip_json(data)
    return _parse_scip_pb_bytes(raw)


# ---------------------------------------------------------------------------
# clangd YAML / JSON Symbol Index Importer
# ---------------------------------------------------------------------------


def _uri_to_rel_path(uri: str, repo_root: Path) -> str | None:
    if not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        p = Path(unquote(parsed.path))
    else:
        p = Path(uri)
    try:
        if p.is_absolute():
            rel = p.resolve().relative_to(repo_root.resolve()).as_posix()
        else:
            rel = normalize_rel_path(p.as_posix())
        return normalize_rel_path(rel)
    except ValueError:
        return None


def load_clangd_index(path: Path, repo_root: Path) -> CompilerIndexData:
    """Load a clangd YAML (multi-doc `clangd-indexer`) or JSON symbol/reference export."""
    text = path.read_text(encoding="utf-8", errors="replace")
    docs: list[Any]
    if path.suffix.lower() == ".json" or text.lstrip().startswith(("{", "[")):
        parsed = json.loads(text)
        docs = parsed if isinstance(parsed, list) else [parsed]
    else:
        docs = [d for d in yaml.safe_load_all(text) if d is not None]

    symbols: list[CompilerSymbol] = []
    refs: list[CompilerReference] = []

    def _consume_symbol_dict(item: dict[str, Any]) -> None:
        sym_id = str(item.get("ID") or item.get("id") or item.get("usr") or "")
        name = str(item.get("Name") or item.get("name") or "")
        if not sym_id:
            return
        sym_info = item.get("SymInfo") or {}
        raw_kind = str(sym_info.get("Kind") or item.get("kind") or "Function")
        ck_kind = _CLANGD_KIND_MAP.get(raw_kind, "function")
        loc = item.get("Definition") or item.get("CanonicalDeclaration") or item.get("location") or {}
        uri = str(loc.get("FileURI") or loc.get("file") or loc.get("path") or "")
        rel = _uri_to_rel_path(uri, repo_root)
        if rel:
            start = loc.get("Start") or {}
            end = loc.get("End") or start
            line = int(start.get("Line", loc.get("line", 0))) + (1 if "Line" in start else 0)
            end_line = int(end.get("Line", line - 1)) + (1 if "Line" in end else 0)
            symbols.append(
                CompilerSymbol(
                    symbol_id=sym_id,
                    display_name=name or _symbol_short_name(sym_id),
                    kind=ck_kind,
                    path=rel,
                    line=max(1, line),
                    end_line=max(1, line, end_line),
                    documentation=str(item.get("Documentation") or item.get("doc") or "").strip(),
                    source="clangd",
                )
            )
        # Optional inline references array in JSON/YAML export
        for ref in item.get("References") or item.get("references") or ():
            if not isinstance(ref, dict):
                continue
            r_loc = ref.get("Location") or ref
            r_uri = str(r_loc.get("FileURI") or r_loc.get("file") or r_loc.get("path") or "")
            r_rel = _uri_to_rel_path(r_uri, repo_root)
            if not r_rel:
                continue
            r_start = r_loc.get("Start") or {}
            r_line = int(r_start.get("Line", r_loc.get("line", 0))) + (1 if "Line" in r_start else 0)
            ekind = "use_type" if ck_kind in ("class", "type", "port") else "call"
            refs.append(
                CompilerReference(
                    symbol_id=sym_id,
                    path=r_rel,
                    line=max(1, r_line),
                    kind=ekind,
                    source="clangd",
                )
            )

    for doc in docs:
        if not isinstance(doc, dict):
            continue
        if "ID" in doc or "SymInfo" in doc:
            _consume_symbol_dict(doc)
        elif "symbols" in doc or "refs" in doc or "references" in doc:
            for item in doc.get("symbols") or ():
                if isinstance(item, dict):
                    _consume_symbol_dict(item)
            for ref in doc.get("refs") or doc.get("references") or ():
                if not isinstance(ref, dict):
                    continue
                sid = str(ref.get("symbol_id") or ref.get("ID") or ref.get("symbol") or "")
                r_rel = _uri_to_rel_path(str(ref.get("file") or ref.get("path") or ref.get("FileURI") or ""), repo_root)
                if sid and r_rel:
                    refs.append(
                        CompilerReference(
                            symbol_id=sid,
                            path=r_rel,
                            line=max(1, int(ref.get("line", 1))),
                            kind=str(ref.get("kind") or "call"),
                            source="clangd",
                        )
                    )

    return CompilerIndexData(
        source="clangd",
        tool_name="clangd",
        symbols=tuple(symbols),
        references=tuple(refs),
    )


def discover_compiler_index_files(
    repo_root: Path,
    config: CodeKeelConfig,
    *,
    scip_paths: Sequence[str | Path] = (),
    clangd_paths: Sequence[str | Path] = (),
    compile_commands: str | Path | None = None,
) -> list[tuple[str, Path]]:
    """Resolve configured and CLI-provided SCIP / clangd index files."""
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def _add(kind: str, raw: str | Path) -> None:
        p = Path(raw)
        if not p.is_absolute():
            p = repo_root / p
        p = p.resolve()
        if p.is_file() and p not in seen:
            seen.add(p)
            found.append((kind, p))

    for s in (*config.adapters.scip, *scip_paths):
        _add("scip", s)
    for c in (*config.adapters.clangd, *clangd_paths):
        _add("clangd", c)

    cc_target = compile_commands or config.adapters.compile_commands
    if cc_target:
        cc_path = Path(cc_target)
        if not cc_path.is_absolute():
            cc_path = repo_root / cc_path
        cc_dir = cc_path.parent if cc_path.is_file() else cc_path
        # Discover standard companion compiler index files alongside compile_commands.json
        for candidate in (
            cc_dir / "index.scip",
            cc_dir / "index.scip.json",
            cc_dir / "clangd-index.yaml",
            cc_dir / "clangd-index.json",
        ):
            if candidate.is_file():
                kind = "scip" if "scip" in candidate.name else "clangd"
                _add(kind, candidate)

    return found


# ---------------------------------------------------------------------------
# Merge Compiler-Exact Symbols & Cross-File References into CodeKeel Graph
# ---------------------------------------------------------------------------


def merge_compiler_indexes(
    repo_root: Path,
    config: CodeKeelConfig,
    existing_nodes: dict[str, NodeRecord],
    existing_edges: list[EdgeRecord],
    *,
    scip_paths: Sequence[str | Path] = (),
    clangd_paths: Sequence[str | Path] = (),
    compile_commands: str | Path | None = None,
) -> CompilerMergeResult:
    """Ingest SCIP / clangd indexes into the CodeKeel graph with `confidence='确定'`.

    Existing edges at `(src, dst, kind)` with lower confidence (`推断`) are upgraded in-place to
    `确定` (`via='scip'` / `'clangd'`); newly discovered compiler-exact edges are appended.
    """
    index_files = discover_compiler_index_files(
        repo_root,
        config,
        scip_paths=scip_paths,
        clangd_paths=clangd_paths,
        compile_commands=compile_commands,
    )
    if not index_files:
        return CompilerMergeResult(nodes_added=(), edges_added=(), upgraded_count=0, sources_used=())

    # Build fast lookup of existing nodes by file path for enclosing-scope & symbol matching
    nodes_by_path: dict[str, list[NodeRecord]] = {}
    for n in existing_nodes.values():
        if n.path:
            nodes_by_path.setdefault(n.path, []).append(n)

    def _match_or_create_symbol_node(sym: CompilerSymbol, new_nodes: dict[str, NodeRecord]) -> str | None:
        # 1. Exact line + name match in existing nodes
        cands = nodes_by_path.get(sym.path, [])
        for n in cands:
            if n.kind != "file" and n.name == sym.display_name and abs(n.line_start - sym.line) <= 2:
                return n.id
        # 2. Unique name match in the same file
        by_name = [n for n in cands if n.kind != "file" and n.name == sym.display_name]
        if len(by_name) == 1:
            return by_name[0].id
        # 3. Create canonical node if file exists or is known
        if sym.path in existing_nodes or (repo_root / sym.path).is_file():
            if sym.path not in existing_nodes and sym.path not in new_nodes:
                sub = config.path_to_subsystem(sym.path) or "unassigned"
                new_nodes[sym.path] = NodeRecord(
                    id=sym.path,
                    parent=sub,
                    level=2,
                    kind="file",
                    lang=sym.source,
                    path=sym.path,
                    line_start=1,
                    line_end=max(1, sym.end_line),
                    name=Path(sym.path).name,
                    signature="",
                    is_public=1,
                    is_planned=0,
                    summary="",
                    summary_source="none",
                )
            nid = f"{sym.path}::{sym.display_name}"
            if nid not in existing_nodes and nid not in new_nodes:
                summary = sym.documentation.splitlines()[0][:160] if sym.documentation else ""
                rec = NodeRecord(
                    id=nid,
                    parent=sym.path,
                    level=3,
                    kind=sym.kind,
                    lang=sym.source,
                    path=sym.path,
                    line_start=sym.line,
                    line_end=max(sym.line, sym.end_line),
                    name=sym.display_name,
                    signature=sym.display_name,
                    is_public=0 if sym.display_name.startswith("_") else 1,
                    is_planned=0,
                    summary=summary,
                    summary_source="doc" if summary else "none",
                )
                new_nodes[nid] = rec
                nodes_by_path.setdefault(sym.path, []).append(rec)
            return nid
        return None

    def _enclosing_node(rel_path: str, line: int) -> str | None:
        cands = [
            n
            for n in nodes_by_path.get(rel_path, ())
            if n.kind in ("function", "method", "class", "const")
            and n.line_start <= line <= max(n.line_end, n.line_start)
        ]
        if cands:
            return min(cands, key=lambda n: (n.line_end - n.line_start, -n.level, n.id)).id
        if rel_path in existing_nodes or any(n.id == rel_path for n in nodes_by_path.get(rel_path, ())):
            return rel_path
        return None

    # Track existing edge keys for deduplication and confidence upgrade
    edge_index_by_key: dict[tuple[str, str, str], int] = {}
    for idx, e in enumerate(existing_edges):
        edge_index_by_key.setdefault((e.src, e.dst, e.kind), idx)

    new_nodes: dict[str, NodeRecord] = {}
    added_edges: list[EdgeRecord] = []
    seen_added: set[tuple[str, str, str, int]] = set()
    upgraded = 0
    sources_used: list[str] = []

    for kind, fpath in index_files:
        idx_data = load_scip_index(fpath) if kind == "scip" else load_clangd_index(fpath, repo_root)
        sources_used.append(f"{idx_data.source}:{fpath.name}")

        sym_to_node: dict[str, str] = {}
        for sym in idx_data.symbols:
            nid = _match_or_create_symbol_node(sym, new_nodes)
            if nid is not None:
                sym_to_node[sym.symbol_id] = nid

        # Emit compiler-exact reference edges
        for ref in idx_data.references:
            dst_id = sym_to_node.get(ref.symbol_id)
            if dst_id is None:
                continue
            src_id = _enclosing_node(ref.path, ref.line)
            if src_id is None or src_id == dst_id:
                continue
            ekey = (src_id, dst_id, ref.kind)
            if ekey in edge_index_by_key:
                eidx = edge_index_by_key[ekey]
                prev = existing_edges[eidx]
                if prev.confidence != CONFIDENCE_CERTAIN:
                    existing_edges[eidx] = EdgeRecord(
                        src=prev.src,
                        dst=prev.dst,
                        kind=prev.kind,
                        confidence=CONFIDENCE_CERTAIN,
                        path=prev.path,
                        line=prev.line,
                        via=ref.source,
                    )
                    upgraded += 1
                continue
            dedup = (src_id, dst_id, ref.kind, ref.line)
            if dedup in seen_added:
                continue
            seen_added.add(dedup)
            added_edges.append(
                EdgeRecord(
                    src=src_id,
                    dst=dst_id,
                    kind=ref.kind,
                    confidence=CONFIDENCE_CERTAIN,
                    path=ref.path,
                    line=ref.line,
                    via=ref.source,
                )
            )

        # Emit symbol-to-symbol relationships (implements / inherits)
        for src_sym, dst_sym, rkind in idx_data.relationships:
            src_id = sym_to_node.get(src_sym)
            dst_id = sym_to_node.get(dst_sym)
            if not src_id or not dst_id or src_id == dst_id:
                continue
            ekey = (src_id, dst_id, rkind)
            if ekey in edge_index_by_key:
                continue
            src_node = existing_nodes.get(src_id) or new_nodes.get(src_id)
            src_path = src_node.path if src_node else ""
            src_line = src_node.line_start if src_node else 1
            dedup = (src_id, dst_id, rkind, src_line)
            if dedup in seen_added:
                continue
            seen_added.add(dedup)
            added_edges.append(
                EdgeRecord(
                    src=src_id,
                    dst=dst_id,
                    kind=rkind,
                    confidence=CONFIDENCE_CERTAIN,
                    path=src_path,
                    line=src_line,
                    via=idx_data.source,
                )
            )

    return CompilerMergeResult(
        nodes_added=tuple(new_nodes.values()),
        edges_added=tuple(added_edges),
        upgraded_count=upgraded,
        sources_used=tuple(sources_used),
    )
