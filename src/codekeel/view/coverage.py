"""集中处理外部工具失败、相关未分析文件筛选与统一提示文案，供视图与检查共用。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from pathlib import PurePosixPath
from typing import Any

from codekeel.index.schema import NodeRecord
from codekeel.output import sanitize_source_text

_SYMBOL_KINDS = frozenset({"function", "method", "class", "type", "port", "const"})


def by_tool(conn: sqlite3.Connection, path: str) -> bool:
    """该文件是否由外部工具分析。下面的新提示只用于这些文件，`builtin` 的输出保持原样。"""
    q = "SELECT json_extract(facts_json, '$.facts.from_program') FROM file_facts WHERE path = ?"
    row = conn.execute(q, (path,)).fetchone()
    return bool(row and row[0])


def target_languages(conn: sqlite3.Connection, target: NodeRecord) -> set[str] | None:
    if target.kind == "subsystem":
        q = "SELECT DISTINCT lang FROM nodes WHERE parent = ? AND kind = 'file' AND lang != ''"
        return {r[0] for r in conn.execute(q, (target.id,))}
    return None if target.lang in ("", "config", "http", "wsf") else {target.lang}


def relevant_unanalyzed_files(
    conn: sqlite3.Connection, target: NodeRecord,
    internal_files: Iterable[str] = (), is_test: Callable[[str], bool] | None = None,
) -> tuple[dict[str, str], ...]:
    """返回可能包含 `target` 使用方的同语言外部未分析文件（排除自身与不可见范围）。"""
    langs = target_languages(conn, target)
    if (target.kind == "function" and target.level >= 4) or langs == set():
        return ()
    own = set(internal_files) | ({target.path} if target.path else set())
    q = (
        "SELECT f.path, f.parse_error, COALESCE(n.lang, '') AS lang FROM files f "
        "LEFT JOIN nodes n ON n.id = f.path AND n.kind = 'file' WHERE f.parse_error LIKE '未覆盖%'"
    )
    cands = [
        {"path": r["path"], "error": r["parse_error"]}
        for r in conn.execute(q + " ORDER BY f.path")
        if r["path"] not in own and (langs is None or r["lang"] in langs)
    ]
    if is_test and target.path and is_test(target.path):
        cands = [u for u in cands if is_test(u["path"])]
    if target.is_public == 0 and target.kind in _SYMBOL_KINDS:
        if target.lang in ("typescript", "javascript", "cpp", "c"):
            return ()
        p = PurePosixPath(target.path)
        if target.lang == "rust" and not target.signature.lstrip().startswith("pub"):
            base = p.parent if p.stem in ("lib", "main", "mod") else p.parent / p.stem
            pre = "" if base == PurePosixPath(".") else f"{base.as_posix()}/"
            cands = [u for u in cands if u["path"].startswith(pre)]
        elif target.lang == "go":
            cands = [u for u in cands if PurePosixPath(u["path"]).parent == p.parent]
    if is_test:
        cands.sort(key=lambda u: (is_test(u["path"]), u["path"]))
    return tuple(cands)


def unanalyzed_note(files: Iterable[dict[str, str]], label: str = "调用方") -> str:
    n = len(list(files))
    return f"同语言另有 {n} 个文件未分析（可能含{label}）" if n else ""


def empty_callers_line(node_id: str, has_tests: bool, unres: int, uncov: tuple[dict[str, str], ...]) -> str:
    if has_tests:
        note = f"（{unanalyzed_note(uncov)}）" if uncov else ""
        return f"  无生产调用方{note}；查看测试调用方：codekeel trace {node_id} --in"
    if not unres and not uncov:
        return "  无"
    caveats = [f"{unres} 处同名调用无法判定"] if unres else []
    if uncov:
        sample = ", ".join(u["path"] for u in uncov[:3]) + (f" 等 {len(uncov)} 个" if len(uncov) > 3 else "")
        caveats.append(f"同语言 {len(uncov)} 个文件未分析" + (f"：{sample}" if not unres else ""))
    return f"  已分析文件中无调用方（另有 {'、'.join(caveats)}，不能排除调用）"


def format_trace_errors(parse_errors: list[dict[str, str]]) -> tuple[list[str], str]:
    syn = [pe for pe in parse_errors if not pe["error"].startswith("未覆盖")]
    unc = [pe for pe in parse_errors if pe["error"].startswith("未覆盖")]
    lines = [f"  解析失败：{pe['path']} ({sanitize_source_text(pe['error'])})" for pe in syn]
    lines += [f"  未分析：{pe['path']} ({sanitize_source_text(pe['error'])})" for pe in unc[:4]]
    if len(unc) > 4:
        lines.append(f"  ...（另有 {len(unc) - 4} 个未分析文件；完整列表见 --json）")
    return lines, ("未分析" if unc else "解析失败")


def tool_failures_banner(conn: sqlite3.Connection) -> tuple[tuple[dict[str, Any], ...], str | None]:
    """检测外部工具完全失败（该语言全部源文件都未分析）并生成首行告警。"""
    q = (
        "SELECT COALESCE(json_extract(ff.facts_json, '$.lang'), '') AS lang, "
        "COALESCE(json_extract(ff.facts_json, '$.facts.tool'), '') AS tool, "
        "COUNT(*) AS cnt, MIN(f.parse_error) AS err FROM file_facts ff JOIN files f ON f.path = ff.path "
        "WHERE json_extract(ff.facts_json, '$.facts.from_program') "
        "GROUP BY lang, tool HAVING COUNT(*) = SUM(f.parse_error IS NOT NULL) ORDER BY lang, tool"
    )
    out, parts = [], []
    for r in conn.execute(q):
        raw = sanitize_source_text(str(r["err"])).removeprefix("未覆盖：").removeprefix("未覆盖")
        reason = raw.strip(" ：:") or "未返回分析结果"
        if "请" not in reason and "codekeel.yaml" not in reason:
            lg = r["lang"] or "unknown"
            reason = f"{reason}；请检查 codekeel.yaml 中的 tools.{lg} 配置或运行 codekeel adapter-check {lg}"
        out.append({"lang": r["lang"], "tool": r["tool"], "files": r["cnt"], "reason": reason})
        t = f"（{r['tool']}）" if r["tool"] else ""
        parts.append(f"{r['lang']} 分析工具{t}失败（{r['cnt']} 个文件未分析）：{reason}")
    return tuple(out), (f"警告：{'；'.join(parts)}" if parts else None)
