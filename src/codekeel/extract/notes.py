"""Docstring parser for CodeKeel v2 function/class/module notes (Section 4.1-4.2)."""

from __future__ import annotations

import re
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
class ParsedDocstring:
    summary: str
    summary_source: str
    notes: tuple[NoteRecord, ...]
    effects: tuple[EffectSpec, ...]
    dispatches: tuple[DispatchSpec, ...]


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
    """Parse summary and optional Why/Invariant/Effects/Dispatches tags from a Python docstring.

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

    i = 0
    total = len(lines)
    while i < total:
        line_no, line = lines[i]
        if not line or line.startswith(" "):
            i += 1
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
    )
