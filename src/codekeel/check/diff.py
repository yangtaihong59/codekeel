"""Native baseline diff & deterministic 4-way attribution (`new`, `window_shift`, `inherited`, `resolved`).

Loads `--base <rev>` (and optional `--head <rev>`) directly from Git tree/blob objects
in-process via `git ls-tree` + `git cat-file --batch` without creating any Git worktree,
reusing Stage 1's content-addressed `SharedFactCache` across revisions.
"""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from codekeel.adapters.external_gates import run_external_gates
from codekeel.check.advice import (
    MIN_CHANGES,
    MIN_DEPENDENTS,
    MIN_TOGETHER,
    MIN_TOGETHER_SHARE,
    Advice,
    collect_advice_in_context,
)
from codekeel.check.advice import RULES as ADVICE_RULES_META
from codekeel.check.git_log import ChangeHistory
from codekeel.check.model import DEPENDENCY_KINDS, CheckIssue, RuleGap
from codekeel.check.rules import (
    GAPS_AFTER_K1_FAILURE,
    evaluate_rules,
    find_rule_gaps,
    validate_yaml_k1,
)
from codekeel.config import (
    IGNORED_DIRS,
    SCHEMA_V2,
    CodeKeelConfig,
    ConfigError,
    is_cpp_path,
    is_typescript_path,
    load_config,
    normalize_rel_path,
    parse_config_dict,
)
from codekeel.index.builder import IndexBuilder
from codekeel.index.schema import LOCK_TIMEOUT_S, open_index_db
from codekeel.index.shared_cache import SharedFactCache
from codekeel.output import (
    OUTPUT_LIMIT,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
)
from codekeel.program.adapter import ToolError
from codekeel.program.registry import external_extensions
from codekeel.view.cards import IndexContext, QueryError, QueryResult, open_fresh_index
from codekeel.view.coverage import tool_failures_banner
from codekeel.view.impact import is_test_file

VALID_FAIL_ON: frozenset[str] = frozenset({"new", "new-errors", "all", "none"})
VALID_DIFF_SCOPES: frozenset[str] = frozenset({"all", "check", "advise"})

_OPENAPI_NAMES: frozenset[str] = frozenset(
    {
        "openapi.json",
        "openapi.yaml",
        "openapi.yml",
        "docs/openapi.json",
        "docs/openapi.yaml",
        "docs/openapi.yml",
    }
)


@dataclass(frozen=True)
class AttributedCheckItem:
    category: str  # "new" | "window_shift" | "inherited" | "resolved"
    issue: CheckIssue
    reason: str = ""
    evidence: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out = self.issue.to_dict()
        out["category"] = self.category
        if self.reason:
            out["attribution_reason"] = self.reason
        if self.evidence:
            out["window_evidence"] = self.evidence
        return out


@dataclass(frozen=True)
class AttributedAdviceItem:
    category: str  # "new" | "window_shift" | "inherited" | "resolved"
    advice: Advice
    reason: str = ""
    evidence: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out = self.advice.to_dict()
        out["category"] = self.category
        if self.reason:
            out["attribution_reason"] = self.reason
        if self.evidence:
            out["window_evidence"] = self.evidence
        return out


@dataclass(frozen=True)
class _SnapshotEval:
    rev_label: str
    commit_sha: str
    config: CodeKeelConfig | None
    issues: list[CheckIssue]
    rule_gaps: list[RuleGap]
    advice: list[Advice]
    history: ChangeHistory | None
    dependents_by_file: dict[str, set[str]]


def _run_git(repo_root: Path, args: Sequence[str], *, text: bool = True) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=text,
        check=False,
    )


def _resolve_git_commit(repo_root: Path, rev: str) -> str:
    proc = _run_git(repo_root, ["rev-parse", "--verify", f"{rev}^{{commit}}"])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise QueryError(f"无法解析 Git 基线引用 {rev!r}：{err}")
    return proc.stdout.strip()


def _resolve_merge_base(repo_root: Path, rev_a: str, rev_b: str) -> str | None:
    proc = _run_git(repo_root, ["merge-base", rev_a, rev_b])
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _list_changed_files(repo_root: Path, from_commit: str, to_commit: str | None) -> set[str]:
    """List repo-relative POSIX paths changed between `from_commit` and `to_commit` (or working tree)."""
    changed: set[str] = set()
    diff_args = (
        ["diff", "--name-status", "-M", "-z", from_commit, to_commit]
        if to_commit is not None
        else ["diff", "--name-status", "-M", "-z", from_commit]
    )
    proc = _run_git(repo_root, diff_args, text=False)
    if proc.returncode == 0 and proc.stdout:
        tokens = proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")
        idx = 0
        while idx < len(tokens):
            status = tokens[idx].strip()
            idx += 1
            if not status:
                continue
            if idx >= len(tokens):
                break
            path1 = normalize_rel_path(tokens[idx])
            idx += 1
            if path1:
                changed.add(path1)
            if status[0] in ("R", "C") and idx < len(tokens):
                path2 = normalize_rel_path(tokens[idx])
                idx += 1
                if path2:
                    changed.add(path2)

    if to_commit is None:
        untracked = _run_git(repo_root, ["ls-files", "--others", "--exclude-standard", "-z"], text=False)
        if untracked.returncode == 0 and untracked.stdout:
            for raw in untracked.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
                norm = normalize_rel_path(raw)
                if norm:
                    changed.add(norm)
    return changed


def _is_ignored_rel_path(rel_path: str) -> bool:
    parts = rel_path.split("/")
    for part in parts[:-1]:
        if part in IGNORED_DIRS or part.endswith(".egg-info"):
            return True
    return False


def _should_materialize_path(rel_path: str, explicit_config_rel: str | None) -> bool:
    if _is_ignored_rel_path(rel_path):
        return False
    if rel_path == "codekeel.yaml" or (explicit_config_rel and rel_path == explicit_config_rel):
        return True
    if rel_path == "KEEL_STORY.md" or rel_path in _OPENAPI_NAMES:
        return True
    name = rel_path.rsplit("/", 1)[-1]
    if name == "tsconfig.json" or (name.startswith("tsconfig.") and name.endswith(".json")):
        return True
    return rel_path.endswith(".py") or is_typescript_path(rel_path) or is_cpp_path(rel_path)


def _extract_declared_config_paths(raw_yaml_bytes: bytes) -> tuple[set[str], tuple[str, ...]]:
    """Return `(exact_paths, dir_prefixes)` declared under `subsystems.*.paths` in `codekeel.yaml`."""
    try:
        parsed = yaml.safe_load(raw_yaml_bytes.decode("utf-8", errors="replace"))
    except yaml.YAMLError:
        return set(), ()
    if not isinstance(parsed, dict) or not isinstance(parsed.get("subsystems"), dict):
        return set(), ()
    exact: set[str] = set()
    prefixes: list[str] = []
    for spec in parsed["subsystems"].values():
        if not isinstance(spec, dict):
            continue
        raw_paths = spec.get("paths")
        if isinstance(raw_paths, list):
            for p in raw_paths:
                if isinstance(p, str):
                    norm = normalize_rel_path(p)
                    if norm:
                        exact.add(norm)
                        prefixes.append(norm + "/")
    return exact, tuple(prefixes)


def _external_tool_extensions(raw_yaml_bytes: bytes) -> tuple[str, ...]:
    try:
        config = parse_config_dict(yaml.safe_load(raw_yaml_bytes) or {"schema": SCHEMA_V2})
        return external_extensions(config)
    except (yaml.YAMLError, ConfigError, ToolError):
        return ()  # 配置或适配器写错时由随后的 K1/工具检查报告


def _require_tools_ok(rev_label: str, failures: Sequence[dict[str, Any]]) -> None:
    """任何一侧没分析成都不能对比：缺的那一侧会让旧问题看起来像新增或已消除。"""
    if failures:
        first = failures[0]
        raise QueryError(f"无法对比：{rev_label} 的 {first['lang']} 代码没有分析成（{first['reason']}）")


def _materialize_git_tree(
    repo_root: Path,
    commit_sha: str,
    dest_dir: Path,
    *,
    explicit_config_rel: str | None = None,
) -> int:
    """Materialize source & config blobs from `commit_sha` via `git ls-tree` + `git cat-file --batch` (no worktree)."""
    ls_proc = _run_git(repo_root, ["ls-tree", "-r", "-z", commit_sha], text=False)
    if ls_proc.returncode != 0:
        err = ls_proc.stderr.decode("utf-8", errors="replace").strip()
        raise QueryError(f"git ls-tree {commit_sha} 失败：{err}")

    all_blobs: list[tuple[str, str]] = []
    cfg_rel = explicit_config_rel or "codekeel.yaml"
    cfg_oid: str | None = None
    for entry in ls_proc.stdout.split(b"\0"):
        if not entry or b"\t" not in entry:
            continue
        meta_bytes, path_bytes = entry.split(b"\t", 1)
        meta_parts = meta_bytes.decode("ascii", errors="replace").split()
        if len(meta_parts) < 3 or meta_parts[1] != "blob":
            continue
        oid = meta_parts[2]
        rel_path = normalize_rel_path(path_bytes.decode("utf-8", errors="surrogateescape"))
        if not rel_path:
            continue
        all_blobs.append((oid, rel_path))
        if rel_path == cfg_rel:
            cfg_oid = oid

    declared_exact: set[str] = set()
    declared_dirs: set[str] = set()
    raw_cfg = b""
    if cfg_oid is not None:
        show_cfg = _run_git(repo_root, ["cat-file", "blob", cfg_oid], text=False)
        if show_cfg.returncode == 0 and show_cfg.stdout:
            raw_cfg = show_cfg.stdout
            declared_exact, declared_prefixes = _extract_declared_config_paths(raw_cfg)
            # Ensure directories declared in codekeel.yaml exist if they have any blob in git
            for _, rp in all_blobs:
                for pref in declared_prefixes:
                    if rp.startswith(pref):
                        declared_dirs.add(pref.rstrip("/"))

    # 外部工具还要读构建清单等文件（如各级 Cargo.toml），名单随工具而变，因此除忽略目录外整棵树都取出来。
    tool_exts = _external_tool_extensions(raw_cfg)
    needs_all = any(rel_path.endswith(tool_exts) for _, rel_path in all_blobs)
    selected: list[tuple[str, str]] = []
    for oid, rel_path in all_blobs:
        if (
            (needs_all and not _is_ignored_rel_path(rel_path))
            or _should_materialize_path(rel_path, explicit_config_rel)
            or rel_path in declared_exact
        ):
            selected.append((oid, rel_path))

    for d in sorted(declared_dirs):
        (dest_dir / d).mkdir(parents=True, exist_ok=True)

    if not selected:
        return 0

    batch_proc = subprocess.Popen(
        ["git", "-C", str(repo_root), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert batch_proc.stdin is not None and batch_proc.stdout is not None
    written = 0
    try:
        for oid, rel_path in selected:
            batch_proc.stdin.write(f"{oid}\n".encode("ascii"))
            batch_proc.stdin.flush()
            header = batch_proc.stdout.readline()
            if not header:
                break
            parts = header.decode("ascii", errors="replace").strip().split()
            if len(parts) < 3 or parts[1] == "missing":
                continue
            size = int(parts[2])
            content = batch_proc.stdout.read(size)
            # Consume trailing LF emitted by git cat-file --batch
            batch_proc.stdout.read(1)
            target = dest_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            written += 1
    finally:
        batch_proc.stdin.close()
        batch_proc.stdout.close()
        batch_proc.wait(timeout=30)
    return written


def _compute_dependents_map(conn: Any) -> dict[str, set[str]]:
    dependents: dict[str, set[str]] = {}
    for row in conn.execute("SELECT src, dst, kind, path FROM edges").fetchall():
        if row["kind"] not in DEPENDENCY_KINDS:
            continue
        src_path = str(row["path"] or "")
        dst_file = str(row["dst"]).split("::", 1)[0]
        if src_path and dst_file and src_path != dst_file and not is_test_file(src_path):
            dependents.setdefault(dst_file, set()).add(src_path)
    return dependents


@contextmanager
def _open_git_rev_context(
    repo_root: Path,
    commit_sha: str,
    *,
    config_path: Path | None,
    shared_cache: SharedFactCache,
    no_cache: bool,
    scip_paths: Sequence[str | Path],
    clangd_paths: Sequence[str | Path],
    compile_commands: str | Path | None,
) -> Iterator[tuple[IndexContext | None, list[CheckIssue], list[RuleGap]]]:
    """Build and yield an in-process IndexContext for `commit_sha` using Stage 1's shared cache."""
    explicit_rel: str | None = None
    if config_path is not None:
        cfg_abs = config_path if config_path.is_absolute() else (repo_root / config_path)
        try:
            explicit_rel = normalize_rel_path(cfg_abs.resolve().relative_to(repo_root.resolve()).as_posix())
        except ValueError:
            explicit_rel = None

    with tempfile.TemporaryDirectory(prefix="codekeel_diff_rev_") as tmp_str:
        tmp_dir = Path(tmp_str)
        snap_root = tmp_dir / "tree"
        snap_root.mkdir(parents=True, exist_ok=True)
        _materialize_git_tree(repo_root, commit_sha, snap_root, explicit_config_rel=explicit_rel)

        snap_cfg_path: Path | None = None
        if config_path is not None:
            if explicit_rel is not None and (snap_root / explicit_rel).is_file():
                snap_cfg_path = snap_root / explicit_rel
            elif config_path.is_absolute() and config_path.is_file():
                snap_cfg_path = config_path

        cfg_file = snap_cfg_path if snap_cfg_path is not None else (snap_root / "codekeel.yaml")
        if cfg_file.is_file():
            k1_issues = validate_yaml_k1(cfg_file)
            if k1_issues:
                yield None, k1_issues, list(GAPS_AFTER_K1_FAILURE)
                return

        snap_db = tmp_dir / "snap.db"
        builder = IndexBuilder(
            snap_root,
            config_path=snap_cfg_path,
            db_path=snap_db,
            scip_paths=scip_paths,
            clangd_paths=clangd_paths,
            compile_commands=compile_commands,
            no_cache=no_cache,
            shared_cache=shared_cache,
        )
        try:
            build_res = builder.build(force=no_cache)
        except ConfigError as exc:
            k1 = CheckIssue(
                rule="K1",
                code="schema_invalid",
                severity="error",
                src=cfg_file.name,
                dst="config",
                message=str(exc),
                path=cfg_file.name,
            )
            yield None, [k1], list(GAPS_AFTER_K1_FAILURE)
            return

        conn = open_index_db(snap_db, create=False)
        conn.execute(f"PRAGMA busy_timeout = {int(LOCK_TIMEOUT_S * 1000)}")
        try:
            indexed_files = [
                str(r["path"]) for r in conn.execute("SELECT path FROM files ORDER BY path").fetchall()
            ]
            cfg = load_config(snap_root, snap_cfg_path, discovered_files=indexed_files)
            _require_tools_ok(commit_sha[:8], tool_failures_banner(conn)[0])
            yield (
                IndexContext(
                    repo_root=snap_root,
                    conn=conn,
                    config=cfg,
                    stale_count=0,
                    stale_warning=None,
                    db_path=snap_db,
                    cache_stats=build_res.cache_stats,
                ),
                [],
                [],
            )
        finally:
            conn.close()


def _evaluate_context(
    ctx: IndexContext,
    *,
    rev_label: str,
    commit_sha: str,
    git_repo_root: Path,
    scope: str,
    subsystem: str | None,
    with_external_gates: bool,
) -> _SnapshotEval:
    issues: list[CheckIssue] = []
    rule_gaps: list[RuleGap] = []
    advice: list[Advice] = []
    history: ChangeHistory | None = None

    if scope in ("all", "check"):
        issues = evaluate_rules(ctx.conn, ctx.config, ctx.repo_root)
        file_paths = [str(r["path"]) for r in ctx.conn.execute("SELECT path FROM files")]
        tool_langs = {
            str(r["path"]): str(r["lang"])
            for r in ctx.conn.execute(
                "SELECT path, json_extract(facts_json, '$.lang') AS lang FROM file_facts"
                " WHERE json_extract(facts_json, '$.facts.from_program')"
            )
        }
        rule_gaps = find_rule_gaps(ctx.config, file_paths, tool_langs=tool_langs)
        if with_external_gates:
            ext_res = run_external_gates(ctx.repo_root, ctx.config)
            issues.extend(
                CheckIssue(
                    rule=f.rule,
                    code=f.code,
                    severity=f.severity,
                    src=f.src,
                    dst=f.dst,
                    message=f.message,
                    path=f.path,
                    line=f.line,
                    confidence=f.confidence,
                )
                for f in ext_res.issues
            )
            rule_gaps.extend(RuleGap(rule=g.rule, status=g.status, reason=g.reason) for g in ext_res.gaps)
        if subsystem is not None:
            issues = [
                iss
                for iss in issues
                if iss.src == subsystem
                or iss.dst == subsystem
                or (iss.path and ctx.config.path_to_subsystem(iss.path) == subsystem)
                or (iss.src and ctx.config.path_to_subsystem(iss.src.split("::", 1)[0]) == subsystem)
            ]

    if scope in ("all", "advise"):
        active_adv, _, _, history, _, _ = collect_advice_in_context(
            ctx.conn,
            ctx.config,
            ctx.repo_root,
            git_repo_root=git_repo_root,
            history_rev=commit_sha,
            subsystem=subsystem,
        )
        advice = active_adv

    dependents = _compute_dependents_map(ctx.conn)
    return _SnapshotEval(
        rev_label=rev_label,
        commit_sha=commit_sha,
        config=ctx.config,
        issues=issues,
        rule_gaps=rule_gaps,
        advice=advice,
        history=history,
        dependents_by_file=dependents,
    )


def _issue_key(issue: CheckIssue) -> tuple[str, str, str, str]:
    return (issue.rule, issue.code, issue.src, issue.dst)


def _advice_key(advice: Advice) -> tuple[str, tuple[str, ...]]:
    return (advice.rule, tuple(sorted(advice.about)))


def _config_changed_subsystems(
    base_cfg: CodeKeelConfig | None,
    head_cfg: CodeKeelConfig | None,
) -> tuple[set[str], set[tuple[str, tuple[str, ...]]]]:
    changed_subs: set[str] = set()
    removed_accepted: set[tuple[str, tuple[str, ...]]] = set()
    if base_cfg is None or head_cfg is None:
        return changed_subs, removed_accepted

    all_sids = set(base_cfg.subsystems) | set(head_cfg.subsystems)
    for sid in all_sids:
        if base_cfg.subsystems.get(sid) != head_cfg.subsystems.get(sid):
            changed_subs.add(sid)

    base_acc = {(a.rule, tuple(sorted(a.about))) for a in base_cfg.accepted_advice}
    head_acc = {(a.rule, tuple(sorted(a.about))) for a in head_cfg.accepted_advice}
    removed_accepted = base_acc - head_acc
    return changed_subs, removed_accepted


def _window_summary(history: ChangeHistory | None) -> dict[str, Any] | None:
    if history is None:
        return None
    return {
        "window_head": history.window_head,
        "commits_read": history.commits_read,
        "bulk_commits": history.bulk_commits,
        "newest_commit": history.newest_commit[:12] if history.newest_commit else "",
        "oldest_commit": history.oldest_commit[:12] if history.oldest_commit else "",
    }


def _build_window_delta(
    base_history: ChangeHistory | None,
    head_history: ChangeHistory | None,
) -> dict[str, Any]:
    base_shas = list(base_history.commit_shas) if base_history is not None else []
    head_shas = list(head_history.commit_shas) if head_history is not None else []
    base_set = set(base_shas)
    head_set = set(head_shas)
    entered = [s for s in head_shas if s not in base_set]
    dropped = [s for s in base_shas if s not in head_set]
    return {
        "base_window": _window_summary(base_history),
        "head_window": _window_summary(head_history),
        "window_changed": base_shas != head_shas,
        "commits_entered_count": len(entered),
        "commits_entered_sample": [s[:12] for s in entered[:8]],
        "commits_dropped_count": len(dropped),
        "commits_dropped_sample": [s[:12] for s in dropped[:8]],
    }


def _issue_touched(
    issue: CheckIssue,
    touched_files: set[str],
    touched_subs: set[str],
    base_cfg: CodeKeelConfig | None,
    head_cfg: CodeKeelConfig | None,
) -> bool:
    if issue.rule == "K1":
        return True
    candidate_paths: set[str] = set()
    if issue.path:
        candidate_paths.add(normalize_rel_path(issue.path))
    if "::" in issue.src:
        candidate_paths.add(normalize_rel_path(issue.src.split("::", 1)[0]))
    elif "/" in issue.src or issue.src.endswith((".py", ".ts", ".tsx", ".mts", ".cts", ".cpp", ".h", ".hpp")):
        candidate_paths.add(normalize_rel_path(issue.src))
    if "::" in issue.dst:
        candidate_paths.add(normalize_rel_path(issue.dst.split("::", 1)[0]))
    elif "/" in issue.dst:
        candidate_paths.add(normalize_rel_path(issue.dst))

    if candidate_paths & touched_files:
        return True

    candidate_subs: set[str] = set()
    for sub_cand in (issue.src, issue.dst):
        if (base_cfg and sub_cand in base_cfg.subsystems) or (head_cfg and sub_cand in head_cfg.subsystems):
            candidate_subs.add(sub_cand)
    for p in candidate_paths:
        for cfg in (base_cfg, head_cfg):
            if cfg is not None:
                sid = cfg.path_to_subsystem(p)
                if sid:
                    candidate_subs.add(sid)
    return bool(candidate_subs & touched_subs)


def _classify_check_issues(
    base_eval: _SnapshotEval,
    head_eval: _SnapshotEval,
    *,
    touched_files: set[str],
    touched_subs: set[str],
    base_advanced: bool,
    base_commit: str,
    head_commit: str,
    merge_base: str | None,
) -> list[AttributedCheckItem]:
    base_map = {_issue_key(iss): iss for iss in base_eval.issues}
    head_map = {_issue_key(iss): iss for iss in head_eval.issues}

    out: list[AttributedCheckItem] = []
    for key, iss in head_map.items():
        if key in base_map:
            out.append(AttributedCheckItem("inherited", iss, reason="基线已存在的历史项"))
            continue
        touched = _issue_touched(iss, touched_files, touched_subs, base_eval.config, head_eval.config)
        if not touched and base_advanced:
            out.append(
                AttributedCheckItem(
                    "window_shift",
                    iss,
                    reason=(
                        f"本次改动（{merge_base[:8] if merge_base else '?'}..{head_commit[:8]}）未触碰相关文件或子系统，"
                        f"仅因基线 {base_eval.rev_label}({base_commit[:8]}) 在分叉后前进导致差异"
                    ),
                    evidence={
                        "kind": "baseline_advanced_without_touch",
                        "base_commit": base_commit[:12],
                        "head_commit": head_commit[:12],
                        "merge_base": merge_base[:12] if merge_base else None,
                        "touched_by_change": False,
                    },
                )
            )
        else:
            out.append(AttributedCheckItem("new", iss, reason="本次改动直接引入的新增违规"))

    for key, iss in base_map.items():
        if key not in head_map:
            out.append(AttributedCheckItem("resolved", iss, reason="基线存在、当前已消除"))

    cat_order = {"new": 0, "window_shift": 1, "inherited": 2, "resolved": 3}
    out.sort(key=lambda item: (cat_order[item.category], item.issue.rule, item.issue.src, item.issue.dst))
    return out


def _classify_advice_items(
    base_eval: _SnapshotEval,
    head_eval: _SnapshotEval,
    *,
    touched_files: set[str],
    touched_subs: set[str],
    removed_accepted: set[tuple[str, tuple[str, ...]]],
    base_advanced: bool,
    base_commit: str,
    head_commit: str,
    merge_base: str | None,
) -> list[AttributedAdviceItem]:
    base_map = {_advice_key(a): a for a in base_eval.advice}
    head_map = {_advice_key(a): a for a in head_eval.advice}
    window_delta = _build_window_delta(base_eval.history, head_eval.history)

    out: list[AttributedAdviceItem] = []
    for key, adv in head_map.items():
        if key in base_map:
            out.append(AttributedAdviceItem("inherited", adv, reason="基线已存在的历史建议"))
            continue

        if key in removed_accepted:
            out.append(AttributedAdviceItem("new", adv, reason="本次改动移除了 codekeel.yaml 中的 accepted_advice 豁免"))
            continue

        if adv.rule == "A3":
            pairs = list(adv.metadata.get("pairs") or [])
            involved_files = {p["file_a"] for p in pairs if "file_a" in p} | {
                p["file_b"] for p in pairs if "file_b" in p
            }
            # Check whether this change directly touched any file in the triggering A3 pairs
            # or re-mapped their subsystem assignment in codekeel.yaml.
            file_touched = bool(involved_files & touched_files)
            remapped = False
            if base_eval.config is not None and head_eval.config is not None:
                for fp in involved_files:
                    if base_eval.config.path_to_subsystem(fp) != head_eval.config.path_to_subsystem(fp):
                        remapped = True
                        break
            touched = file_touched or remapped

            pair_deltas: list[dict[str, Any]] = []
            reason_parts: list[str] = []
            for p in pairs:
                fa = str(p.get("file_a") or "")
                fb = str(p.get("file_b") or "")
                b_ca = base_eval.history.changes(fa) if base_eval.history is not None else 0
                b_cb = base_eval.history.changes(fb) if base_eval.history is not None else 0
                b_tog = base_eval.history.together(fa, fb) if base_eval.history is not None else 0
                b_max = max(b_ca, b_cb)
                b_share = round(b_tog / b_max, 4) if b_max else 0.0
                h_ca = int(p.get("changes_a", 0))
                h_cb = int(p.get("changes_b", 0))
                h_tog = int(p.get("together", 0))
                h_max = max(h_ca, h_cb)
                h_share = round(h_tog / h_max, 4) if h_max else 0.0
                pair_deltas.append(
                    {
                        "file_a": fa,
                        "file_b": fb,
                        "base": {
                            "changes_a": b_ca,
                            "changes_b": b_cb,
                            "together": b_tog,
                            "share": b_share,
                            "threshold_met": b_tog >= MIN_TOGETHER and b_tog >= MIN_TOGETHER_SHARE * b_max,
                        },
                        "head": {
                            "changes_a": h_ca,
                            "changes_b": h_cb,
                            "together": h_tog,
                            "share": h_share,
                            "threshold_met": h_tog >= MIN_TOGETHER and h_tog >= MIN_TOGETHER_SHARE * h_max,
                        },
                    }
                )
                reason_parts.append(
                    f"{Path(fa).name}+{Path(fb).name}: 基线 {b_tog}/{b_max} ({b_share * 100:.1f}%) -> 当前 {h_tog}/{h_max} ({h_share * 100:.1f}%)"
                )

            if not touched and (window_delta["window_changed"] or base_advanced):
                ev = {
                    **window_delta,
                    "kind": "rolling_commit_window_shift",
                    "rule": "A3",
                    "touched_by_change": False,
                    "involved_files": sorted(involved_files),
                    "pair_deltas": pair_deltas,
                }
                summary_detail = "；".join(reason_parts[:2])
                reason = (
                    f"本次改动未触碰相关文件（{', '.join(sorted(Path(f).name for f in involved_files)[:4])}），"
                    f"仅因 500 提交滚动窗口变化（新进 {window_delta['commits_entered_count']} / 滑出 {window_delta['commits_dropped_count']}）"
                    f"跨过 A3 阈值：{summary_detail}"
                )
                out.append(AttributedAdviceItem("window_shift", adv, reason=reason, evidence=ev))
            else:
                out.append(
                    AttributedAdviceItem(
                        "new",
                        adv,
                        reason="本次改动直接触碰相关文件或子系统边界后新增 A3 建议",
                        evidence={"pair_deltas": pair_deltas, "touched_by_change": True} if pair_deltas else None,
                    )
                )
            continue

        if adv.rule == "A4":
            target_file = adv.about[0] if adv.about else ""
            base_deps = base_eval.dependents_by_file.get(target_file, set())
            head_deps = head_eval.dependents_by_file.get(target_file, set())
            added_deps = head_deps - base_deps
            touched = (target_file in touched_files) or bool(added_deps & touched_files)
            b_chg = base_eval.history.changes(target_file) if base_eval.history is not None else 0
            h_chg = head_eval.history.changes(target_file) if head_eval.history is not None else 0
            file_delta = {
                "file": target_file,
                "base_changes": b_chg,
                "head_changes": h_chg,
                "base_dependents": len(base_deps),
                "head_dependents": len(head_deps),
                "min_changes": MIN_CHANGES,
                "min_dependents": MIN_DEPENDENTS,
            }
            if not touched and (window_delta["window_changed"] or base_advanced):
                ev = {
                    **window_delta,
                    "kind": "rolling_commit_window_shift",
                    "rule": "A4",
                    "touched_by_change": False,
                    "file_delta": file_delta,
                }
                reason = (
                    f"本次改动未触碰 {target_file} 或新增对其依赖，"
                    f"仅因提交窗口变化导致改动次数 {b_chg} -> {h_chg} 跨过 A4 阈值"
                )
                out.append(AttributedAdviceItem("window_shift", adv, reason=reason, evidence=ev))
            else:
                out.append(
                    AttributedAdviceItem(
                        "new",
                        adv,
                        reason="本次改动触碰热点文件或新增其依赖边后引入 A4 建议",
                        evidence={"file_delta": file_delta, "touched_by_change": True},
                    )
                )
            continue

        # Structural advice: A1, A2, A5, A6, A7, A8
        involved_files: set[str] = set()
        involved_subs: set[str] = set()
        extra_refs: list[str] = []
        if isinstance(adv.metadata.get("implementation"), str):
            extra_refs.append(adv.metadata["implementation"])
        if isinstance(adv.metadata.get("sole_caller"), str):
            extra_refs.append(adv.metadata["sole_caller"])
        if isinstance(adv.metadata.get("files"), list):
            extra_refs.extend(str(f) for f in adv.metadata["files"] if isinstance(f, str))
        for item in (*adv.about, *extra_refs):
            fp = item.split("::", 1)[0]
            if (head_eval.config and item in head_eval.config.subsystems) or (
                base_eval.config and item in base_eval.config.subsystems
            ):
                involved_subs.add(item)
            else:
                involved_files.add(normalize_rel_path(fp))
                for cfg in (base_eval.config, head_eval.config):
                    if cfg is not None:
                        sid = cfg.path_to_subsystem(fp)
                        if sid:
                            involved_subs.add(sid)

        touched = bool(involved_files & touched_files) or bool(involved_subs & touched_subs)
        if not touched and base_advanced:
            out.append(
                AttributedAdviceItem(
                    "window_shift",
                    adv,
                    reason=(
                        f"本次改动未触碰相关模块（{', '.join(adv.about)}），"
                        f"仅因基线 {base_eval.rev_label}({base_commit[:8]}) 在分叉后前进导致差异"
                    ),
                    evidence={
                        "kind": "baseline_advanced_without_touch",
                        "base_commit": base_commit[:12],
                        "head_commit": head_commit[:12],
                        "merge_base": merge_base[:12] if merge_base else None,
                        "touched_by_change": False,
                    },
                )
            )
        else:
            out.append(AttributedAdviceItem("new", adv, reason=f"本次改动引入的新增 {adv.rule} 建议"))

    for key, adv in base_map.items():
        if key not in head_map:
            out.append(AttributedAdviceItem("resolved", adv, reason="基线存在、当前已消除"))

    cat_order = {"new": 0, "window_shift": 1, "inherited": 2, "resolved": 3}
    out.sort(key=lambda item: (cat_order[item.category], item.advice.rule, item.advice.about))
    return out


def _compute_exit_code(
    *,
    scope: str,
    fail_on: str,
    check_items: list[AttributedCheckItem],
    advice_items: list[AttributedAdviceItem],
) -> int:
    if fail_on == "none":
        return 0
    new_check_errors = [i for i in check_items if i.category == "new" and i.issue.severity == "error"]
    inherited_check_errors = [i for i in check_items if i.category == "inherited" and i.issue.severity == "error"]
    new_advice = [a for a in advice_items if a.category == "new"]
    inherited_advice = [a for a in advice_items if a.category == "inherited"]

    if fail_on == "new-errors":
        return 1 if new_check_errors else 0
    if fail_on == "new":
        if scope == "check":
            return 1 if new_check_errors else 0
        if scope == "advise":
            return 1 if new_advice else 0
        return 1 if (new_check_errors or new_advice) else 0
    # fail_on == "all"
    if scope == "check":
        return 1 if (new_check_errors or inherited_check_errors) else 0
    if scope == "advise":
        return 1 if (new_advice or inherited_advice) else 0
    return 1 if (new_check_errors or inherited_check_errors or new_advice or inherited_advice) else 0


def _bucket_counts(items: Sequence[AttributedCheckItem | AttributedAdviceItem]) -> dict[str, int]:
    counts = {"new": 0, "window_shift": 0, "inherited": 0, "resolved": 0}
    for item in items:
        counts[item.category] = counts.get(item.category, 0) + 1
    return counts


def _format_check_item(item: AttributedCheckItem) -> str:
    iss = item.issue
    loc = f" ({iss.path}:{iss.line})" if iss.path and iss.line else (f" ({iss.path})" if iss.path else "")
    suffix = f"  [{item.reason}]" if item.reason and item.category == "window_shift" else ""
    return f"  [{item.category}] [{iss.rule} {iss.code}] {iss.src} -> {iss.dst}{loc}  {iss.message}{suffix}"


def _format_advice_item(item: AttributedAdviceItem) -> str:
    adv = item.advice
    title = ADVICE_RULES_META[adv.rule].title if adv.rule in ADVICE_RULES_META else adv.rule
    head = f"  [{item.category}] [{adv.rule} {title}] {'、'.join(adv.about)}"
    detail = f"\n      归因：{item.reason}" if item.reason else ""
    fact_preview = f"\n      事实：{adv.facts[0]}" if adv.facts else ""
    return head + detail + fact_preview


def run_baseline_diff(
    repo_root: str | Path,
    *,
    base_rev: str,
    head_rev: str | None = None,
    scope: str = "all",
    fail_on: str | None = None,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    readonly_index: bool = False,
    no_cache: bool = False,
    with_external_gates: bool = False,
    scip_paths: Sequence[str | Path] = (),
    clangd_paths: Sequence[str | Path] = (),
    compile_commands: str | Path | None = None,
    subsystem: str | None = None,
    include_cache_stats: bool = False,
) -> tuple[QueryResult, int]:
    """Compare current working tree (or `head_rev`) against `base_rev` in-process with 4-way attribution."""
    if scope not in VALID_DIFF_SCOPES:
        raise QueryError(f"无效的对比范围 {scope!r}，可选：{sorted(VALID_DIFF_SCOPES)}")

    effective_fail_on = fail_on
    if effective_fail_on is None:
        effective_fail_on = "new" if scope == "check" else ("none" if scope == "advise" else "new-errors")
    if effective_fail_on not in VALID_FAIL_ON:
        raise QueryError(f"无效的 --fail-on 策略 {effective_fail_on!r}，可选：{sorted(VALID_FAIL_ON)}")

    root = Path(repo_root).resolve()
    if not root.exists() or not root.is_dir():
        raise QueryError(f"仓库路径不存在或不是目录：{root}")

    cfg_path_obj = Path(config_path) if config_path is not None else None
    base_commit = _resolve_git_commit(root, base_rev)
    head_commit = _resolve_git_commit(root, head_rev) if head_rev else _resolve_git_commit(root, "HEAD")
    merge_base = _resolve_merge_base(root, base_commit, head_commit)
    base_advanced = merge_base is not None and merge_base != base_commit
    diff_origin = merge_base or base_commit
    touched_files = _list_changed_files(root, diff_origin, head_commit if head_rev else None)

    head_cache_stats = None
    with SharedFactCache(root, no_cache=no_cache, explicit_db_path=db_path) as shared_cache:
        # 1. Evaluate HEAD (working tree or specified commit) FIRST so it warms shared cache for BASE!
        if head_rev is None:
            head_cfg_file = cfg_path_obj if cfg_path_obj is not None else (root / "codekeel.yaml")
            if not head_cfg_file.is_absolute():
                head_cfg_file = root / head_cfg_file
            if head_cfg_file.is_file() and (k1_head := validate_yaml_k1(head_cfg_file)):
                head_eval = _SnapshotEval(
                    rev_label="WORKTREE",
                    commit_sha=head_commit,
                    config=None,
                    issues=k1_head,
                    rule_gaps=list(GAPS_AFTER_K1_FAILURE),
                    advice=[],
                    history=None,
                    dependents_by_file={},
                )
            else:
                with open_fresh_index(
                    root,
                    config_path=cfg_path_obj,
                    db_path=db_path,
                    readonly_index=readonly_index,
                    no_cache=no_cache,
                    scip_paths=scip_paths,
                    clangd_paths=clangd_paths,
                    compile_commands=compile_commands,
                ) as head_ctx:
                    head_cache_stats = head_ctx.cache_stats
                    _require_tools_ok("工作区", head_ctx.tool_failures)
                    head_eval = _evaluate_context(
                        head_ctx,
                        rev_label="WORKTREE",
                        commit_sha=head_commit,
                        git_repo_root=root,
                        scope=scope,
                        subsystem=subsystem,
                        with_external_gates=with_external_gates,
                    )
        else:
            with _open_git_rev_context(
                root,
                head_commit,
                config_path=cfg_path_obj,
                shared_cache=shared_cache,
                no_cache=no_cache,
                scip_paths=scip_paths,
                clangd_paths=clangd_paths,
                compile_commands=compile_commands,
            ) as (head_ctx, k1_head, k1_gaps):
                if head_ctx is None:
                    head_eval = _SnapshotEval(
                        rev_label=head_rev,
                        commit_sha=head_commit,
                        config=None,
                        issues=k1_head,
                        rule_gaps=k1_gaps,
                        advice=[],
                        history=None,
                        dependents_by_file={},
                    )
                else:
                    head_cache_stats = head_ctx.cache_stats
                    head_eval = _evaluate_context(
                        head_ctx,
                        rev_label=head_rev,
                        commit_sha=head_commit,
                        git_repo_root=root,
                        scope=scope,
                        subsystem=subsystem,
                        with_external_gates=with_external_gates,
                    )

        # 2. Evaluate BASE directly from Git tree/blob objects using Stage 1's shared cache (no git worktree!)
        with _open_git_rev_context(
            root,
            base_commit,
            config_path=cfg_path_obj,
            shared_cache=shared_cache,
            no_cache=no_cache,
            scip_paths=scip_paths,
            clangd_paths=clangd_paths,
            compile_commands=compile_commands,
        ) as (base_ctx, k1_base, k1_base_gaps):
            if base_ctx is None:
                base_eval = _SnapshotEval(
                    rev_label=base_rev,
                    commit_sha=base_commit,
                    config=None,
                    issues=k1_base,
                    rule_gaps=k1_base_gaps,
                    advice=[],
                    history=None,
                    dependents_by_file={},
                )
            else:
                base_eval = _evaluate_context(
                    base_ctx,
                    rev_label=base_rev,
                    commit_sha=base_commit,
                    git_repo_root=root,
                    scope=scope,
                    subsystem=subsystem,
                    with_external_gates=with_external_gates,
                )

    changed_cfg_subs, removed_accepted = _config_changed_subsystems(base_eval.config, head_eval.config)
    touched_subs: set[str] = set(changed_cfg_subs)
    for rel in touched_files:
        for cfg in (base_eval.config, head_eval.config):
            if cfg is not None:
                sid = cfg.path_to_subsystem(rel)
                if sid:
                    touched_subs.add(sid)

    check_items = (
        _classify_check_issues(
            base_eval,
            head_eval,
            touched_files=touched_files,
            touched_subs=touched_subs,
            base_advanced=base_advanced,
            base_commit=base_commit,
            head_commit=head_commit,
            merge_base=merge_base,
        )
        if scope in ("all", "check")
        else []
    )
    advice_items = (
        _classify_advice_items(
            base_eval,
            head_eval,
            touched_files=touched_files,
            touched_subs=touched_subs,
            removed_accepted=removed_accepted,
            base_advanced=base_advanced,
            base_commit=base_commit,
            head_commit=head_commit,
            merge_base=merge_base,
        )
        if scope in ("all", "advise")
        else []
    )

    exit_code = _compute_exit_code(
        scope=scope,
        fail_on=effective_fail_on,
        check_items=check_items,
        advice_items=advice_items,
    )
    status = "fail" if exit_code else "ok"

    check_counts = _bucket_counts(check_items)
    advice_counts = _bucket_counts(advice_items)
    check_new_error_count = sum(1 for i in check_items if i.category == "new" and i.issue.severity == "error")

    head_label = head_rev or f"WORKTREE@{head_commit[:8]}"
    prefix_lines = [
        SOURCE_DATA_NOTICE,
        (
            f"CodeKeel 基线对比{'失败' if exit_code else '通过'}  "
            f"base={base_rev}({base_commit[:8]}) -> head={head_label}  "
            f"[fail-on={effective_fail_on}]"
        ),
        f"变更范围  触碰 {len(touched_files)} 个文件、{len(touched_subs)} 个子系统"
        + (f"（merge-base={merge_base[:8]}）" if merge_base else ""),
    ]
    if scope in ("all", "check"):
        prefix_lines.append(
            f"门禁归因  new={check_counts['new']}(error={check_new_error_count}) | "
            f"window_shift={check_counts['window_shift']} | "
            f"inherited={check_counts['inherited']} | resolved={check_counts['resolved']}"
        )
    if scope in ("all", "advise"):
        prefix_lines.append(
            f"建议归因  new={advice_counts['new']} | "
            f"window_shift={advice_counts['window_shift']} | "
            f"inherited={advice_counts['inherited']} | resolved={advice_counts['resolved']}"
        )

    sections: list[TruncatableSection] = []
    if scope in ("all", "check"):
        for cat, title, prio in (
            ("new", "新增门禁违规 (new)", 6),
            ("window_shift", "基线漂移门禁项 (window_shift)", 4),
            ("resolved", "已消除门禁违规 (resolved)", 3),
            ("inherited", "历史继承门禁项 (inherited)", 2),
        ):
            subset = [i for i in check_items if i.category == cat]
            if subset:
                sections.append(
                    TruncatableSection(
                        key=f"check_{cat}",
                        header=f"{title} {len(subset)}",
                        items=[_format_check_item(i) for i in subset],
                        follow_up=f"codekeel diff --base {base_rev} --json",
                        priority=prio,
                        item_unit="项",
                    )
                )

    if scope in ("all", "advise"):
        for cat, title, prio in (
            ("new", "新增架构建议 (new)", 5),
            ("window_shift", "统计窗口漂移建议 (window_shift)", 5),
            ("resolved", "已消除架构建议 (resolved)", 3),
            ("inherited", "历史继承架构建议 (inherited)", 1),
        ):
            subset = [a for a in advice_items if a.category == cat]
            if subset:
                sections.append(
                    TruncatableSection(
                        key=f"advice_{cat}",
                        header=f"{title} {len(subset)}",
                        items=[_format_advice_item(a) for a in subset],
                        follow_up=f"codekeel diff --base {base_rev} --json",
                        priority=prio,
                        item_unit="条",
                    )
                )

    suffix_lines = [
        (
            "结论  存在本次改动直接引入的 new 阻塞项，请修复后重试"
            if exit_code
            else "结论  无新增阻塞项（inherited 与 window_shift 已清晰归因，不阻断无关验收）"
        )
    ]
    fitted = fit_to_budget(
        budget=OUTPUT_LIMIT - 2048,
        prefix_lines=prefix_lines,
        sections=sections,
        suffix_lines=suffix_lines,
    )

    def _group_by_cat(items: Sequence[AttributedCheckItem | AttributedAdviceItem]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {
            "new": [],
            "window_shift": [],
            "inherited": [],
            "resolved": [],
        }
        for item in items:
            grouped[item.category].append(item.to_dict())
        return grouped

    data: dict[str, Any] = {
        "status": status,
        "exit_code": exit_code,
        "scope": scope,
        "fail_on": effective_fail_on,
        "revisions": {
            "base": base_rev,
            "base_commit": base_commit,
            "head": head_rev or "WORKTREE",
            "head_commit": head_commit,
            "merge_base": merge_base,
            "base_advanced": base_advanced,
        },
        "touched": {
            "file_count": len(touched_files),
            "files": sorted(touched_files),
            "subsystem_count": len(touched_subs),
            "subsystems": sorted(touched_subs),
        },
        "window_delta": _build_window_delta(base_eval.history, head_eval.history) if scope in ("all", "advise") else None,
        "summary": {
            "check": {**check_counts, "new_errors": check_new_error_count},
            "advice": advice_counts,
        },
        "check": _group_by_cat(check_items),
        "advice": _group_by_cat(advice_items),
        "inactive_rules": [g.to_dict() for g in head_eval.rule_gaps],
        "provenance": SOURCE_DATA_NOTICE,
        "truncated": fitted.truncated,
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    if include_cache_stats and head_cache_stats is not None:
        data["cache_stats"] = head_cache_stats.to_dict()

    return (
        QueryResult(
            status=status,
            level="diff",
            text=fitted.text,
            data=data,
            truncated=fitted.truncated,
        ),
        exit_code,
    )
