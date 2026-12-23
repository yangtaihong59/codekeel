"""Keyword search behind Tier 5 of `orient` (Section 5.2): evidence-ranked candidates, never a verdict."""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from codekeel.config import CodeKeelConfig
from codekeel.index.schema import NodeRecord
from codekeel.view.impact import is_test_file

_SYMBOL_KINDS = frozenset(
    {"function", "method", "class", "type", "port", "const", "http", "wsf_type", "wsf_script"}
)
_MAX_SQL_PATHS = 400

KIND_SORT_RANK: dict[str, int] = {
    "subsystem": 0,
    "file": 1,
    "class": 2,
    "port": 2,
    "type": 2,
    "function": 3,
    "const": 3,
    "method": 4,
    "http": 5,
    "wsf_type": 5,
    "wsf_script": 5,
    "zone": 6,
    "object": 7,
}

_WORD_RE = re.compile(r"[A-Z]+(?![a-z])[0-9]*|[A-Z]?[a-z]+[0-9]*|[0-9]+")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "the", "of", "in", "for", "to", "with", "and", "or", "is", "are",
        "was", "were", "be", "been", "from", "by", "on", "as", "at", "that", "this",
        "it", "its", "when", "not", "no", "all", "any", "only", "into", "if", "else",
        "then", "than", "also", "must", "should", "can", "will", "has", "have", "had",
        "do", "does", "did", "but", "so", "per", "via", "new", "old", "same", "other",
        "both", "each", "every", "some", "still", "more", "most", "such", "use", "used",
    }
)

# Function characters glue Chinese content words together; a pair containing one is never a word.
_CJK_FUNCTION_CHARS = frozenset("的了在是和与把被并而则也都就该其这那")

# Words saying what the reader wants done, not where the code is. They still show up as
# matches, but must not count as evidence that a candidate is relevant.
_TASK_WORDS: frozenset[str] = frozenset(
    {
        "修复", "增加", "新增", "添加", "加入", "支持", "优化", "调整", "修改", "更新", "删除",
        "移除", "改为", "实现", "重构", "完善", "补充", "处理", "统一", "改进", "引入", "接入",
        "问题", "功能", "相关", "进行", "使用", "默认",
        "fix", "add", "support", "update", "remove", "improve", "refactor", "implement", "change",
        "make", "handle", "default",
    }
)
_TASK_WORD_WEIGHT = 0.3

_NAME_WEIGHT = 3.0
_SUMMARY_WEIGHT = 2.0
_OTHER_WEIGHT = 1.0
_TEST_WEIGHT = 0.45

# A partial match needs two independent terms, or one that makes up about half the query by
# rarity. Below that the overlap is usually chance: in a 5,000-node repository nearly every
# unrelated sentence shares some two-character pair with some docstring.
_LONE_TERM_COVERAGE = 0.45
_MIN_COVERAGE = 0.1

FIELD_LABELS = ("名称", "备注", "路径", "内容", "签名")
_FIELD_WEIGHTS = (_NAME_WEIGHT, _SUMMARY_WEIGHT, _OTHER_WEIGHT, _OTHER_WEIGHT, _OTHER_WEIGHT)


@dataclass(frozen=True)
class SearchHit:
    """Why one node surfaced: the query terms it matched, grouped by the field they matched in."""

    terms: dict[str, tuple[str, ...]]
    contents: tuple[str, ...] = ()

    @property
    def matched_terms(self) -> tuple[str, ...]:
        return tuple(t for label in FIELD_LABELS for t in self.terms.get(label, ()))


@dataclass(frozen=True)
class SearchResult:
    nodes: tuple[NodeRecord, ...] = ()
    hits: dict[str, SearchHit] = field(default_factory=dict)
    partial: bool = False


@dataclass(frozen=True)
class QueryTerm:
    text: str
    is_evidence: bool

    def found_in(self, raw: str, words: str) -> bool:
        if not self.text.isascii():
            return self.text in raw
        # Prefix matching absorbs inflection (window/windows/windowed); short terms must be
        # whole words, or `log` would hit `catalog` and `login`.
        return f" {self.text}" in words if len(self.text) >= 4 else f" {self.text} " in words


@dataclass(frozen=True)
class _Doc:
    """Lowercased search text of one node; every tuple is aligned with FIELD_LABELS."""

    node: NodeRecord
    raw: tuple[str, ...]
    squashed_name: str
    contents: tuple[str, ...]


def normalize_name(text: str) -> str:
    """Collapse snake_case, kebab-case and CamelCase spellings of one name to the same string."""
    return re.sub(r"[_\-\s]+", "", text).lower()


def production_use_counts(
    conn: sqlite3.Connection, wanted: Sequence[NodeRecord] | None = None
) -> dict[str, int]:
    """Return node id -> number of distinct production callers outside the node itself.

    A symbol's `import` lines are left out because the importing file's real uses are already
    counted; a file counts the production files that depend on anything in it. With `wanted`, only
    edges into those nodes' files are read, which keeps a lookup fast in a very large repository.
    """
    sql = "SELECT e.src, e.dst, e.kind, e.path, n.path, n.kind FROM edges e JOIN nodes n ON n.id = e.dst"
    paths = sorted({n.path for n in wanted}) if wanted is not None else []
    if wanted is not None and len(paths) <= _MAX_SQL_PATHS:
        sql += f" WHERE n.path IN ({','.join('?' * len(paths))})"
    else:
        paths = []
    callers: dict[str, set[str]] = {}
    for src, dst, kind, path, target_path, target_kind in conn.execute(sql, paths):
        if not path or is_test_file(path):
            continue
        if target_path and path != target_path:
            callers.setdefault(target_path, set()).add(path)
        if target_kind == "file" or kind in ("import", "import_type", "reexport"):
            continue
        if src != dst and not src.startswith(f"{dst}."):
            callers.setdefault(dst, set()).add(src)
    return {node_id: len(srcs) for node_id, srcs in callers.items()}


def split_words(text: str) -> list[str]:
    """Split identifiers and prose into lowercase words, keeping each joined spelling too.

    `SwanLabRun` yields swan, lab, run and swanlabrun, so both `swan` and `swanlab` find it.
    """
    out: list[str] = []
    for chunk in re.findall(r"[A-Za-z0-9]+", text):
        parts = [p.lower() for p in _WORD_RE.findall(chunk)]
        out.extend(parts)
        # `sha256` must also be reachable as plain `sha`.
        out.extend(bare for p in parts if (bare := p.rstrip("0123456789")) and bare != p)
        if len(parts) > 1:
            out.append(chunk.lower())
    return out


def _singularize(tok: str) -> str:
    """Light ASCII plural stemmer (e.g. packs -> pack, entries -> entry, routes -> route)."""
    if not tok.isascii() or len(tok) < 5:
        return tok
    if tok.endswith("ies"):
        return tok[:-3] + "y"
    if tok.endswith(("sses", "shes", "ches", "xes", "zes")):
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def query_terms(query: str) -> tuple[QueryTerm, ...]:
    """Break `query` into ASCII words and two-character Chinese pairs, in reading order."""
    found: dict[str, bool] = {}
    for m in re.finditer(r"[A-Za-z0-9]+|[\u3400-\u9fff]+", query):
        chunk = m.group()
        if chunk.isascii():
            for part in _WORD_RE.findall(chunk):
                word = _singularize(part.lower())
                if len(word) > 1 and word not in _STOPWORDS:
                    found.setdefault(word, word not in _TASK_WORDS)
            continue
        for i in range(len(chunk) - 1):
            pair = chunk[i : i + 2]
            if not _CJK_FUNCTION_CHARS.intersection(pair):
                found.setdefault(pair, pair not in _TASK_WORDS)
    return tuple(QueryTerm(text, is_evidence) for text, is_evidence in found.items())


def _build_docs(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    nodes: dict[str, NodeRecord],
    aliases_by_node: dict[str, list[str]],
) -> list[_Doc]:
    contents: dict[str, list[str]] = {}
    for node_id, text in conn.execute("SELECT node_id, text FROM notes WHERE tag = 'content' ORDER BY line"):
        contents.setdefault(node_id, []).append(text)
    members: dict[str, list[str]] = {}
    for n in nodes.values():
        if n.kind in _SYMBOL_KINDS and n.path:
            members.setdefault(n.path, []).append(f"{n.name} {n.summary}")

    docs: list[_Doc] = []
    for n in nodes.values():
        aliases = " ".join(aliases_by_node.get(n.id, ()))
        content = tuple(contents.get(n.id, ()))
        if n.kind in _SYMBOL_KINDS:
            own_name = n.name
            qualname = n.id.split("::", 1)[1] if "::" in n.id else n.name
            fields = (f"{qualname} {aliases}", n.summary, n.path, " ".join(content), n.signature)
        elif n.kind == "file":
            own_name = PurePosixPath(n.path).stem
            fields = (
                f"{PurePosixPath(n.path).name} {aliases}",
                n.summary,
                n.path,
                " ".join((*members.get(n.path, ()), *content)),
                "",
            )
        elif n.kind == "subsystem":
            own_name = n.name
            sub = config.subsystems.get(n.id)
            homes, paths = (" ".join(sub.home), " ".join(sub.paths)) if sub else ("", "")
            fields = (f"{n.id} {n.name} {homes}", sub.claim if sub else n.summary, paths, "", "")
        else:
            continue
        docs.append(_Doc(n, fields, normalize_name(own_name), content))
    return docs


def _is_low_priority_test(node: NodeRecord, query: str) -> bool:
    return is_test_file(node.path) and "test" not in query.lower() and "测试" not in query


def _matching_contents(doc: _Doc, terms: Iterable[QueryTerm]) -> tuple[str, ...]:
    return tuple(
        text
        for text in doc.contents
        if any(t.found_in(text.lower(), f" {' '.join(split_words(text))} ") for t in terms)
    )


def _search_full(docs: list[_Doc], query: str, uses: dict[str, int]) -> SearchResult:
    """Return nodes matching every whitespace-separated keyword, name matches first."""
    tokens = list(dict.fromkeys(query.lower().split()))
    squashed = {tok: normalize_name(tok) for tok in tokens}
    ranked: list[tuple[tuple, NodeRecord]] = []
    hits: dict[str, SearchHit] = {}
    for doc in docs:
        fields = [f.lower() for f in doc.raw]
        grouped: dict[str, list[str]] = {}
        for tok in tokens:
            stem = _singularize(tok)
            where = next((i for i, text in enumerate(fields) if tok in text or stem in text), None)
            if len(squashed[tok]) >= 3 and squashed[tok] in doc.squashed_name:
                where = 0
            if where is None:
                break
            grouped.setdefault(FIELD_LABELS[where], []).append(tok)
        else:
            node = doc.node
            if normalize_name(query) == doc.squashed_name:
                grade = 0
            else:
                grade = 1 + max((0, 1, 2, 2, 2)[FIELD_LABELS.index(label)] for label in grouped)
            ranked.append(
                (
                    (
                        _is_low_priority_test(node, query),
                        grade,
                        -uses.get(node.id, 0),
                        KIND_SORT_RANK.get(node.kind, 9),
                        node.id,
                    ),
                    node,
                )
            )
            content_tokens = grouped.get("内容", ())
            hits[node.id] = SearchHit(
                {label: tuple(toks) for label, toks in grouped.items()},
                tuple(
                    c
                    for c in doc.contents
                    if any(tok in c.lower() or _singularize(tok) in c.lower() for tok in content_tokens)
                ),
            )
    # A file listed only because of one of its members repeats that member less precisely.
    member_paths = {node.path for _, node in ranked if node.kind != "file"}
    ranked = [
        (key, node)
        for key, node in ranked
        if not (node.kind == "file" and node.path in member_paths and set(hits[node.id].terms) == {"内容"})
    ]
    ranked.sort(key=lambda item: item[0])
    return SearchResult(tuple(node for _, node in ranked), hits)


def _independent_count(positions: list[tuple[int, str]]) -> int:
    """Count matched terms, letting overlapping Chinese pairs (论文/文审) count once."""
    count = 0
    previous: tuple[int, str] | None = None
    for pos, text in positions:
        if (
            previous
            and previous[0] == pos - 1
            and not text.isascii()
            and previous[1][-1] == text[0]
        ):
            previous = None
            continue
        count += 1
        previous = (pos, text)
    return count


def _find_terms(docs: list[_Doc], terms: tuple[QueryTerm, ...]) -> dict[int, list[tuple[int, int]]]:
    """Return doc index -> [(term index, index of the most telling field containing it)]."""
    matched: dict[int, list[tuple[int, int]]] = {}
    for doc_idx, doc in enumerate(docs):
        fields = [(f.lower(), f" {' '.join(split_words(f))} ") for f in doc.raw]
        for term_idx, term in enumerate(terms):
            for field_idx, (raw, words) in enumerate(fields):
                if term.found_in(raw, words):
                    matched.setdefault(doc_idx, []).append((term_idx, field_idx))
                    break
    return matched


def _search_partial(
    docs: list[_Doc], terms: tuple[QueryTerm, ...], query: str, uses: dict[str, int]
) -> SearchResult:
    """Rank nodes by the summed rarity of the query terms they contain."""
    matched = _find_terms(docs, terms)
    counts = Counter(i for found in matched.values() for i, _ in found)
    rarity = [math.log((len(docs) + 1) / (1 + counts[i])) for i in range(len(terms))]
    total = sum(r for term, r in zip(terms, rarity, strict=True) if term.is_evidence)
    ranked: list[tuple[tuple, _Doc, SearchHit]] = []
    for doc_idx, found in matched.items():
        evidence = [(i, terms[i].text) for i, _ in found if terms[i].is_evidence]
        coverage = sum(rarity[i] for i, _ in evidence) / total if total else 0.0
        if not (
            coverage >= _LONE_TERM_COVERAGE
            or (_independent_count(evidence) >= 2 and coverage >= _MIN_COVERAGE)
        ):
            continue
        doc = docs[doc_idx]
        score = sum(
            _FIELD_WEIGHTS[f] * rarity[i] * (1.0 if terms[i].is_evidence else _TASK_WORD_WEIGHT)
            for i, f in found
        )
        if _is_low_priority_test(doc.node, query):
            score *= _TEST_WEIGHT
        grouped: dict[str, list[str]] = {}
        for i, f in found:
            grouped.setdefault(FIELD_LABELS[f], []).append(terms[i].text)
        in_contents = [terms[i] for i, f in found if FIELD_LABELS[f] == "内容"]
        hit = SearchHit(
            {label: tuple(texts) for label, texts in grouped.items()},
            _matching_contents(doc, in_contents),
        )
        ranked.append(((-score, -uses.get(doc.node.id, 0), doc.node.id), doc, hit))
    ranked.sort(key=lambda item: item[0])
    return SearchResult(
        tuple(doc.node for _, doc, _ in ranked),
        {doc.node.id: hit for _, doc, hit in ranked},
        partial=True,
    )


def search_keywords(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    nodes: dict[str, NodeRecord],
    query: str,
    aliases_by_node: dict[str, list[str]],
) -> SearchResult:
    """Return candidates containing every keyword, else those sharing enough rare terms."""
    docs = _build_docs(conn, config, nodes, aliases_by_node)
    uses = production_use_counts(conn)
    full = _search_full(docs, query, uses)
    if full.nodes:
        return full
    return _search_partial(docs, query_terms(query), query, uses)


def count_term_nodes(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    nodes: dict[str, NodeRecord],
    query: str,
) -> dict[str, int]:
    """Return query term -> number of nodes containing it, to explain an unsuccessful search."""
    terms = query_terms(query)
    matched = _find_terms(_build_docs(conn, config, nodes, {}), terms)
    counts = Counter(i for found in matched.values() for i, _ in found)
    return {term.text: counts[i] for i, term in enumerate(terms)}
