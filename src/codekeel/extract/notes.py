"""Docstring and TSDoc parser + note diagnostics for CodeKeel v2 (Section 4.1-4.4)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from codekeel.index.schema import NoteRecord

TAG_CANONICAL: dict[str, str] = {
    "why": "Why",
    "invariant": "Invariant",
    "effects": "Effects",
    "dispatches": "Dispatches",
}

VALID_EFFECT_ACTIONS: frozenset[str] = frozenset({"read", "write", "file", "process", "http"})

_TAG_LINE_RE = re.compile(r"^(Why|Invariant|Effects|Dispatches)\s*:\s*(.*)$")
_GOOGLE_SECTION_RE = re.compile(
    r"^(Args|Arguments|Parameters|Returns|Return|Yields|Yield|Raises|Raise|"
    r"Attributes|Examples|Example|Note|Notes|Warning|Warnings|Todo|See Also)\s*:\s*$"
)
_ARGS_SECTION_RE = re.compile(r"^(Args|Arguments|Parameters)\s*:\s*$")
_GOOGLE_PARAM_RE = re.compile(r"^\*{0,2}([A-Za-z_][A-Za-z0-9_]*)(?:\s*\([^)]*\))?\s*:")

# TSDoc block tags: @why, @invariant, @effects, @dispatches, @param, and any other @tag
_TSDOC_TAG_RE = re.compile(r"^@([A-Za-z][A-Za-z0-9_-]*)\b\s*(.*)$")
_TSDOC_PARAM_RE = re.compile(r"^(?:\{[^}]*\}\s+)?(?:\[\s*)?(?:\.\.\.)?([A-Za-z_$][A-Za-z0-9_$]*)(?:\s*=[^\]]*)?\]?")


@dataclass(frozen=True)
class EffectSpec:
    action: str
    target: str
    line: int
    raw: str


@dataclass(frozen=True)
class DispatchSpec:
    source: str
    targets: tuple[str, ...]
    line: int
    raw: str


@dataclass(frozen=True)
class NoteDiagnostic:
    node_id: str
    kind: str  # args_mismatch | missing_effects | unverified_effects | invalid_effect
    severity: str  # warning | info | error
    message: str
    line: int


@dataclass(frozen=True)
class ParsedDocstring:
    summary: str
    summary_source: str
    notes: tuple[NoteRecord, ...]
    effects: tuple[EffectSpec, ...]
    dispatches: tuple[DispatchSpec, ...]
    documented_params: tuple[str, ...] = ()
    invalid_effects: tuple[tuple[int, str], ...] = ()


def _dedent_with_lines(raw_doc: str, start_line: int) -> list[tuple[int, str]]:
    """Split a raw docstring into (1-based line_no, dedented_line) preserving relative indentation."""
    raw_lines = raw_doc.expandtabs().splitlines()
    if not raw_lines:
        return []

    margin: int | None = None
    for line in raw_lines[1:]:
        stripped = line.lstrip(" ")
        if stripped:
            indent = len(line) - len(stripped)
            margin = indent if margin is None else min(margin, indent)
    if margin is None:
        margin = 0

    result: list[tuple[int, str]] = [(start_line, raw_lines[0].strip())]
    for idx, line in enumerate(raw_lines[1:], start=1):
        if not line.strip():
            result.append((start_line + idx, ""))
        else:
            result.append((start_line + idx, line[margin:].rstrip()))
    return result


def _strip_tsdoc_with_lines(raw_comment: str, start_line: int) -> list[tuple[int, str]]:
    """Strip `/**`, `*/`, and leading `*` margins from a TSDoc comment while tracking line numbers."""
    text = raw_comment.strip()
    if text.startswith("/**"):
        text = text[3:]
    elif text.startswith("/*"):
        text = text[2:]
    text = text.removesuffix("*/")

    raw_lines = text.expandtabs().splitlines()
    out: list[tuple[int, str]] = []
    for idx, line in enumerate(raw_lines):
        cleaned = line.lstrip()
        if cleaned.startswith("*"):
            cleaned = cleaned[1:].removeprefix(" ")
        out.append((start_line + idx, cleaned.rstrip()))
    return out


def _parse_effect_line(text: str, line_no: int) -> EffectSpec | None:
    parts = text.strip().split(None, 1)
    if len(parts) != 2:
        return None
    action = parts[0].lower()
    target = parts[1].strip()
    if action not in VALID_EFFECT_ACTIONS or not target:
        return None
    return EffectSpec(action=action, target=target, line=line_no, raw=text.strip())


def _parse_dispatch_line(text: str, line_no: int) -> DispatchSpec | None:
    if "->" not in text:
        return None
    left, right = text.split("->", 1)
    source = left.strip()
    targets = tuple(t.strip() for t in right.split(",") if t.strip())
    if not source or not targets:
        return None
    return DispatchSpec(source=source, targets=targets, line=line_no, raw=text.strip())


def parse_docstring(
    node_id: str,
    raw_docstring: str | None,
    doc_start_line: int = 1,
) -> ParsedDocstring:
    """Parse summary, documented Args, and optional Why/Invariant/Effects/Dispatches tags from Python docstring.

    Never fabricates a summary when absent, and preserves other Google docstring sections
    without raising errors.
    """
    if not raw_docstring or not raw_docstring.strip():
        return ParsedDocstring(
            summary="",
            summary_source="none",
            notes=(),
            effects=(),
            dispatches=(),
        )

    lines = _dedent_with_lines(raw_docstring, doc_start_line)

    # Extract summary: first non-empty line before any blank line, tag block, or Google section.
    summary = ""
    summary_source = "none"
    for _, line in lines:
        if not line:
            if summary:
                break
            continue
        if _TAG_LINE_RE.match(line) or _GOOGLE_SECTION_RE.match(line):
            break
        summary = line.strip()
        summary_source = "docstring"
        break

    notes: list[NoteRecord] = []
    effects: list[EffectSpec] = []
    dispatches: list[DispatchSpec] = []
    doc_params: list[str] = []
    invalid_effects: list[tuple[int, str]] = []

    i = 0
    total = len(lines)
    while i < total:
        line_no, line = lines[i]
        if not line or line.startswith(" "):
            i += 1
            continue

        # Parse Google `Args:` / `Arguments:` / `Parameters:` section for param mismatch checking
        if _ARGS_SECTION_RE.match(line):
            j = i + 1
            base_indent: int | None = None
            while j < total:
                _, next_line = lines[j]
                if not next_line:
                    j += 1
                    continue
                if not next_line.startswith(" "):
                    break
                cur_indent = len(next_line) - len(next_line.lstrip(" "))
                if base_indent is None:
                    base_indent = cur_indent
                if cur_indent <= base_indent:
                    pm = _GOOGLE_PARAM_RE.match(next_line.strip())
                    if pm:
                        pname = pm.group(1)
                        if pname not in doc_params:
                            doc_params.append(pname)
                j += 1
            i = j
            continue

        match = _TAG_LINE_RE.match(line)
        if not match:
            i += 1
            continue

        tag = TAG_CANONICAL[match.group(1).lower()]
        inline_text = match.group(2).strip()
        continuations: list[tuple[int, str]] = []

        j = i + 1
        while j < total:
            next_no, next_line = lines[j]
            if not next_line:
                break
            if next_line.startswith(" "):
                continuations.append((next_no, next_line.strip()))
                j += 1
            else:
                break

        if tag in ("Effects", "Dispatches") and not inline_text and continuations:
            for cont_no, cont_text in continuations:
                notes.append(NoteRecord(node_id=node_id, tag=tag, text=cont_text, line=cont_no))
                if tag == "Effects":
                    eff = _parse_effect_line(cont_text, cont_no)
                    if eff is not None:
                        effects.append(eff)
                    else:
                        invalid_effects.append((cont_no, cont_text))
                else:
                    disp = _parse_dispatch_line(cont_text, cont_no)
                    if disp is not None:
                        dispatches.append(disp)
        else:
            parts = [inline_text] if inline_text else []
            parts.extend(c_text for _, c_text in continuations)
            full_text = " ".join(p for p in parts if p).strip()
            if full_text:
                notes.append(NoteRecord(node_id=node_id, tag=tag, text=full_text, line=line_no))
                if tag == "Effects":
                    eff = _parse_effect_line(full_text, line_no)
                    if eff is not None:
                        effects.append(eff)
                    else:
                        invalid_effects.append((line_no, full_text))
                elif tag == "Dispatches":
                    disp = _parse_dispatch_line(full_text, line_no)
                    if disp is not None:
                        dispatches.append(disp)

        i = j

    return ParsedDocstring(
        summary=summary,
        summary_source=summary_source,
        notes=tuple(notes),
        effects=tuple(effects),
        dispatches=tuple(dispatches),
        documented_params=tuple(doc_params),
        invalid_effects=tuple(invalid_effects),
    )


def parse_tsdoc(
    node_id: str,
    raw_comment: str | None,
    doc_start_line: int = 1,
) -> ParsedDocstring:
    """Parse summary, @param names, and @why/@invariant/@effects/@dispatches from TSDoc `/** ... */`.

    Preserves all other TSDoc/JSDoc tags (@returns, @throws, @deprecated, etc.) without error.
    """
    if not raw_comment or not raw_comment.strip():
        return ParsedDocstring(
            summary="",
            summary_source="none",
            notes=(),
            effects=(),
            dispatches=(),
        )

    lines = _strip_tsdoc_with_lines(raw_comment, doc_start_line)

    summary = ""
    summary_source = "none"
    for _, line in lines:
        stripped = line.strip()
        if not stripped:
            if summary:
                break
            continue
        if stripped.startswith("@"):
            break
        summary = stripped
        summary_source = "docstring"
        break

    notes: list[NoteRecord] = []
    effects: list[EffectSpec] = []
    dispatches: list[DispatchSpec] = []
    doc_params: list[str] = []
    invalid_effects: list[tuple[int, str]] = []

    i = 0
    total = len(lines)
    while i < total:
        line_no, line = lines[i]
        stripped = line.strip()
        tm = _TSDOC_TAG_RE.match(stripped)
        if not tm:
            i += 1
            continue

        raw_tag = tm.group(1).lower()
        rest = tm.group(2).strip()
        continuations: list[tuple[int, str]] = []

        j = i + 1
        while j < total:
            next_no, next_line = lines[j]
            ns = next_line.strip()
            if not ns or ns.startswith("@"):
                break
            continuations.append((next_no, ns))
            j += 1

        if raw_tag == "param":
            pm = _TSDOC_PARAM_RE.match(rest)
            if pm:
                pname = pm.group(1)
                if pname not in doc_params:
                    doc_params.append(pname)
        elif raw_tag in TAG_CANONICAL:
            tag = TAG_CANONICAL[raw_tag]
            if tag in ("Effects", "Dispatches") and not rest and continuations:
                for cont_no, cont_text in continuations:
                    notes.append(NoteRecord(node_id=node_id, tag=tag, text=cont_text, line=cont_no))
                    if tag == "Effects":
                        eff = _parse_effect_line(cont_text, cont_no)
                        if eff is not None:
                            effects.append(eff)
                        else:
                            invalid_effects.append((cont_no, cont_text))
                    else:
                        disp = _parse_dispatch_line(cont_text, cont_no)
                        if disp is not None:
                            dispatches.append(disp)
            else:
                parts = [rest] if rest else []
                parts.extend(c_text for _, c_text in continuations)
                full_text = " ".join(p for p in parts if p).strip()
                if full_text:
                    notes.append(NoteRecord(node_id=node_id, tag=tag, text=full_text, line=line_no))
                    if tag == "Effects":
                        eff = _parse_effect_line(full_text, line_no)
                        if eff is not None:
                            effects.append(eff)
                        else:
                            invalid_effects.append((line_no, full_text))
                    elif tag == "Dispatches":
                        disp = _parse_dispatch_line(full_text, line_no)
                        if disp is not None:
                            dispatches.append(disp)

        i = j

    return ParsedDocstring(
        summary=summary,
        summary_source=summary_source,
        notes=tuple(notes),
        effects=tuple(effects),
        dispatches=tuple(dispatches),
        documented_params=tuple(doc_params),
        invalid_effects=tuple(invalid_effects),
    )


_CPP_DECORATIVE_RE = re.compile(r"^[\s*=~#/\-_!@{}]+$")
_DOXY_TAG_RE = re.compile(r"^[@\\]([A-Za-z][A-Za-z0-9_-]*)\b\s*(.*)$")
_DOXY_PARAM_RE = re.compile(r"^(?:\[(?:in|out|in,out)\]\s+)?([A-Za-z_][A-Za-z0-9_]*)")
_DOXY_GROUP_IGNORE: frozenset[str] = frozenset({"name", "ingroup", "defgroup", "addtogroup", "{", "}"})


def _strip_cppdoc_with_lines(raw_comment: str, start_line: int) -> list[tuple[int, str]]:
    """Strip C/C++ `//!`, `///`, `//`, `/** ... */`, `/* ... */` comment markers with line numbers."""
    raw_lines = raw_comment.expandtabs().splitlines()
    out: list[tuple[int, str]] = []
    in_block = False
    for idx, raw_line in enumerate(raw_lines):
        s = raw_line.strip()
        if not s:
            out.append((start_line + idx, ""))
            continue
        if s.startswith(("/**", "/*!")):
            in_block = True
            s = s[3:]
            if "*/" in s:
                s = s.split("*/", 1)[0]
                in_block = False
        elif s.startswith("/*"):
            in_block = True
            s = s[2:]
            if "*/" in s:
                s = s.split("*/", 1)[0]
                in_block = False
        elif in_block:
            if "*/" in s:
                s = s.split("*/", 1)[0]
                in_block = False
            s = s.lstrip().removeprefix("*")
        elif s.startswith(("///", "//!")):
            s = s[3:]
        elif s.startswith("//"):
            s = s[2:]
        s = s.strip()
        if s.startswith(("@{", "@}", "\\{", "\\}")):
            continue
        if s and _CPP_DECORATIVE_RE.match(s):
            continue
        out.append((start_line + idx, s))
    return out


def parse_cppdoc(
    node_id: str,
    raw_comment: str | None,
    comment_start_line: int = 1,
) -> ParsedDocstring:
    """Parse summary, Doxygen `@brief`/`@param`, and CodeKeel 4-tag notes from C/C++ comments."""
    if not raw_comment or not raw_comment.strip():
        return ParsedDocstring(
            summary="",
            summary_source="none",
            notes=(),
            effects=(),
            dispatches=(),
        )

    lines = _strip_cppdoc_with_lines(raw_comment, comment_start_line)

    summary = ""
    summary_source = "none"
    notes: list[NoteRecord] = []
    effects: list[EffectSpec] = []
    dispatches: list[DispatchSpec] = []
    doc_params: list[str] = []
    invalid_effects: list[tuple[int, str]] = []

    i = 0
    total = len(lines)
    while i < total:
        line_no, line = lines[i]
        if not line:
            i += 1
            continue

        doxy = _DOXY_TAG_RE.match(line)
        if doxy:
            raw_tag = doxy.group(1).lower()
            rest = doxy.group(2).strip()
            if raw_tag in _DOXY_GROUP_IGNORE:
                i += 1
                continue
            if raw_tag == "brief":
                if rest and not summary:
                    summary = rest
                    summary_source = "docstring"
                i += 1
                continue
            if raw_tag == "param":
                pm = _DOXY_PARAM_RE.match(rest)
                if pm:
                    pname = pm.group(1)
                    if pname not in doc_params:
                        doc_params.append(pname)
                i += 1
                continue
            if raw_tag in TAG_CANONICAL:
                tag = TAG_CANONICAL[raw_tag]
                continuations: list[tuple[int, str]] = []
                j = i + 1
                while j < total:
                    next_no, next_line = lines[j]
                    if not next_line or _DOXY_TAG_RE.match(next_line) or _TAG_LINE_RE.match(next_line):
                        break
                    continuations.append((next_no, next_line))
                    j += 1
                if tag in ("Effects", "Dispatches") and not rest and continuations:
                    for cont_no, cont_text in continuations:
                        notes.append(NoteRecord(node_id=node_id, tag=tag, text=cont_text, line=cont_no))
                        if tag == "Effects":
                            eff = _parse_effect_line(cont_text, cont_no)
                            if eff is not None:
                                effects.append(eff)
                            else:
                                invalid_effects.append((cont_no, cont_text))
                        else:
                            disp = _parse_dispatch_line(cont_text, cont_no)
                            if disp is not None:
                                dispatches.append(disp)
                else:
                    parts = [rest] if rest else []
                    parts.extend(ct for _, ct in continuations)
                    full_text = " ".join(p for p in parts if p).strip()
                    if full_text:
                        notes.append(NoteRecord(node_id=node_id, tag=tag, text=full_text, line=line_no))
                        if tag == "Effects":
                            eff = _parse_effect_line(full_text, line_no)
                            if eff is not None:
                                effects.append(eff)
                            else:
                                invalid_effects.append((line_no, full_text))
                        elif tag == "Dispatches":
                            disp = _parse_dispatch_line(full_text, line_no)
                            if disp is not None:
                                dispatches.append(disp)
                i = j
                continue
            i += 1
            continue

        colon_tag = _TAG_LINE_RE.match(line)
        if colon_tag:
            tag = TAG_CANONICAL[colon_tag.group(1).lower()]
            rest = colon_tag.group(2).strip()
            continuations = []
            j = i + 1
            while j < total:
                next_no, next_line = lines[j]
                if not next_line or _DOXY_TAG_RE.match(next_line) or _TAG_LINE_RE.match(next_line):
                    break
                continuations.append((next_no, next_line))
                j += 1
            if tag in ("Effects", "Dispatches") and not rest and continuations:
                for cont_no, cont_text in continuations:
                    notes.append(NoteRecord(node_id=node_id, tag=tag, text=cont_text, line=cont_no))
                    if tag == "Effects":
                        eff = _parse_effect_line(cont_text, cont_no)
                        if eff is not None:
                            effects.append(eff)
                        else:
                            invalid_effects.append((cont_no, cont_text))
                    else:
                        disp = _parse_dispatch_line(cont_text, cont_no)
                        if disp is not None:
                            dispatches.append(disp)
            else:
                parts = [rest] if rest else []
                parts.extend(ct for _, ct in continuations)
                full_text = " ".join(p for p in parts if p).strip()
                if full_text:
                    notes.append(NoteRecord(node_id=node_id, tag=tag, text=full_text, line=line_no))
                    if tag == "Effects":
                        eff = _parse_effect_line(full_text, line_no)
                        if eff is not None:
                            effects.append(eff)
                        else:
                            invalid_effects.append((line_no, full_text))
                    elif tag == "Dispatches":
                        disp = _parse_dispatch_line(full_text, line_no)
                        if disp is not None:
                            dispatches.append(disp)
            i = j
            continue

        if not summary:
            summary = line
            summary_source = "docstring"
        i += 1

    return ParsedDocstring(
        summary=summary,
        summary_source=summary_source,
        notes=tuple(notes),
        effects=tuple(effects),
        dispatches=tuple(dispatches),
        documented_params=tuple(doc_params),
        invalid_effects=tuple(invalid_effects),
    )


def diagnose_callable_notes(
    node_id: str,
    parsed: ParsedDocstring,
    actual_params: Sequence[str],
    detected_effect_actions: Sequence[str],
    line_start: int,
) -> tuple[NoteDiagnostic, ...]:
    """Compute Section 4.4 note staleness & consistency diagnostics for one callable.

    Checks:
    - `args_mismatch`: documented param in `Args:`/`@param` absent from callable signature;
    - `invalid_effect`: `Effects` line violates `<action> <target>` grammar;
    - `missing_effects`: AST detected external write (`write`/`file`/`process`/`http`) while
      no `Effects` tag is written;
    - `unverified_effects` (info): `Effects` declared in note but not statically detected in AST.
    """
    diags: list[NoteDiagnostic] = []

    actual_set = {p.lstrip("*").lstrip(".") for p in actual_params if p}
    for doc_p in parsed.documented_params:
        if doc_p not in actual_set:
            diags.append(
                NoteDiagnostic(
                    node_id=node_id,
                    kind="args_mismatch",
                    severity="warning",
                    message=f"备注参数 '{doc_p}' 不在函数签名参数中",
                    line=line_start,
                )
            )

    for inv_line, inv_raw in parsed.invalid_effects:
        diags.append(
            NoteDiagnostic(
                node_id=node_id,
                kind="invalid_effect",
                severity="warning",
                message=f"Effects 格式无效：{inv_raw}（需为 <read|write|file|process|http> <目标>）",
                line=inv_line,
            )
        )

    detected_writes = sorted(
        {a for a in detected_effect_actions if a in ("write", "file", "process", "http")}
    )

    if detected_writes and not parsed.effects:
        diags.append(
            NoteDiagnostic(
                node_id=node_id,
                kind="missing_effects",
                severity="warning",
                message=f"代码中检出外部写入/副作用（{', '.join(detected_writes)}），但未填写 Effects 备注",
                line=line_start,
            )
        )

    detected_all = set(detected_effect_actions)
    for eff in parsed.effects:
        if eff.action not in detected_all:
            diags.append(
                NoteDiagnostic(
                    node_id=node_id,
                    kind="unverified_effects",
                    severity="info",
                    message=f"Effects 已写 '{eff.raw}'，代码中未静态检出（仅供参考）",
                    line=eff.line,
                )
            )

    return tuple(diags)
