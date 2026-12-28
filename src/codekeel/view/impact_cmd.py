"""Agent pre-edit impact analysis & required regression test query (`codekeel impact`).

Provides a fast, single-call impact briefing for files, modules, symbols, or `--base <rev>`
changes:
  - Owning subsystems, layers, roles, allowed dependency boundaries (`may_use` / forbidden libs)
  - Direct and transitive upstream callers & downstream dependencies (cycle-safe, depth 1..3)
  - Indexed cross-language HTTP & AFSIM WSF bridges (`http:`, `wsf_type:`, `wsf_script:`)
  - Required regression test files & runner commands (Pytest / Vitest / Playwright / Node test,
    covering both AST-indexed edges and non-indexed `.mjs`/`.js`/e2e contract tests + `codekeel.yaml`)
  - Structured UI / sticky-table / focus / 3D spatial / bridge verification hints
"""

from __future__ import annotations

import fnmatch
import subprocess
from collections import deque
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from codekeel.config import (
    IGNORED_DIRS,
    CodeKeelConfig,
    format_position,
    normalize_rel_path,
)
from codekeel.index.rollup import NodeLookup
from codekeel.index.schema import NodeRecord
from codekeel.lessons import select_lessons_for_impact
from codekeel.output import (
    OUTPUT_LIMIT,
    SOURCE_DATA_NOTICE,
    TruncatableSection,
    fit_to_budget,
)
from codekeel.view import coverage
from codekeel.view.cards import IndexContext, QueryError, QueryResult, load_all_nodes
from codekeel.view.impact import (
    find_unresolved_calls,
    format_unresolved_site,
    is_test_file,
    possible_callee_scope,
)
from codekeel.view.orient import resolve_target

_GRAPH_EDGE_KINDS: frozenset[str] = frozenset(
    {
        "call",
        "import",
        "import_type",
        "reexport",
        "inherit",
        "implement",
        "register",
        "use_type",
        "read",
        "provide",
        "consume",
    }
)
_BRIDGE_NODE_KINDS: frozenset[str] = frozenset({"http", "wsf_type", "wsf_script"})
_TEST_FILE_EXTS: tuple[str, ...] = (".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".mjs", ".cjs")
_UI_KEYWORDS = (
    "ui/",
    "/ui",
    "window",
    "panel",
    "dialog",
    "drawer",
    "modal",
    "popover",
    "inspector",
    "warroom",
    "focus",
    "keyboard",
    "tabindex",
    "onkeydown",
    "aria-",
)
_TABLE_STICKY_KEYWORDS = (
    "table",
    "thead",
    "sticky",
    "logistics",
    "scroll-padding",
    "overflow-x",
    "narrow",
    "clamp",
    "datatable",
    "primitives.css",
)
_SPATIAL_3D_KEYWORDS = (
    "spatial",
    "cesium",
    "camera",
    "webgl",
    "shader",
    "canvas",
    "orbit",
    "terrain",
    "globe",
    "polyline",
    "spacecraft",
    "cubemap",
    "swath",
)
_VM_TEST_MARKERS = ("vm.runInContext", "readFileSync", "indexOf(")


def _list_git_changed_files(repo_root: Path, base_rev: str, head_rev: str | None = None) -> list[str]:
    """List repo-relative changed files between `base_rev` and `head_rev` (or current working tree)."""
    args = (
        ["git", "-C", str(repo_root), "diff", "--name-status", "-M", "-z", base_rev, head_rev]
        if head_rev
        else ["git", "-C", str(repo_root), "diff", "--name-status", "-M", "-z", base_rev]
    )
    proc = subprocess.run(args, capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise QueryError(f"git diff {base_rev} 失败：{err}")

    changed: set[str] = set()
    tokens = proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    idx = 0
    while idx < len(tokens):
        status = tokens[idx].strip()
        idx += 1
        if not status:
            continue
        if idx >= len(tokens):
            break
        p1 = normalize_rel_path(tokens[idx])
        idx += 1
        if status[0] in ("R", "C") and idx < len(tokens):
            p2 = normalize_rel_path(tokens[idx])
            idx += 1
            if p2:
                changed.add(p2)
        elif p1:
            changed.add(p1)

    if not head_rev:
        untracked = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard", "-z"],
            capture_output=True,
            check=False,
        )
        if untracked.returncode == 0 and untracked.stdout:
            for raw in untracked.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
                norm = normalize_rel_path(raw)
                if norm:
                    changed.add(norm)
    return sorted(changed)


def _node_file_path(node_id: str, nodes: dict[str, NodeRecord]) -> str:
    node = nodes.get(node_id)
    if node is not None and node.path:
        return node.path
    if "::" in node_id:
        return node_id.split("::", 1)[0]
    return node_id if "/" in node_id or "." in node_id else ""


def _infer_subsystem_for_unindexed_path(rel_path: str, config: CodeKeelConfig) -> str:
    direct = config.path_to_subsystem(rel_path)
    if direct:
        return direct
    # Sibling directory fallback for non-indexed assets (e.g. `frontend/src/ui/styles/primitives.css`)
    norm = normalize_rel_path(rel_path)
    parts = norm.split("/")
    for cut in range(len(parts) - 1, 0, -1):
        prefix = "/".join(parts[:cut])
        best: list[str] = []
        for sid, sub in sorted(config.subsystems.items()):
            for sp in sub.paths:
                if sp == prefix or sp.startswith(prefix + "/") or prefix.startswith(sp + "/"):
                    best.append(sid)
                    break
        if best:
            # Prefer ui_primitives / ui_modules over generic catch-all when matching `ui/styles`
            for preferred in best:
                if "primitives" in preferred:
                    return preferred
            return best[0]
    return "unassigned"


def _module_boundary_info(sub_id: str, config: CodeKeelConfig) -> dict[str, Any]:
    sub = config.subsystems.get(sub_id)
    if sub is None:
        return {
            "id": sub_id,
            "zone": sub_id.split(".", 1)[0] if "." in sub_id else sub_id,
            "layer": None,
            "layer_name": "",
            "role": "",
            "position": "未声明子系统",
            "claim": "",
            "home": [],
            "may_use": None,
            "allowed_dependency_rule": "未在 codekeel.yaml 中声明",
            "forbidden_libraries": [],
            "verify_hints": [],
        }

    layer_cfg = config.layers.get(sub.layer) if sub.layer is not None else None
    forbid_libs: list[str] = []
    if layer_cfg is not None:
        for grp in layer_cfg.forbid:
            if grp in config.library_groups:
                forbid_libs.extend(config.library_groups[grp])
            else:
                forbid_libs.append(grp)
    forbid_libs = sorted(set(forbid_libs))

    if sub.may_use is not None:
        allowed_rule = (
            f"仅允许显式声明依赖：{', '.join(sub.may_use)}"
            if sub.may_use
            else "零外部子系统依赖（may_use: []）"
        )
    elif sub.role == "组合根":
        allowed_rule = "组合根角色，允许装配各层实现"
    elif sub.layer is not None:
        allowed_rule = f"仅允许依赖第 {sub.layer} 层及更内层（layer <= {sub.layer}）"
    else:
        allowed_rule = "未指定层号约束"

    return {
        "id": sub.id,
        "zone": sub.zone,
        "layer": sub.layer,
        "layer_name": layer_cfg.name if layer_cfg is not None else "",
        "role": sub.role,
        "position": format_position(sub.role, sub.layer),
        "claim": sub.claim,
        "home": list(sub.home),
        "may_use": list(sub.may_use) if sub.may_use is not None else None,
        "allowed_dependency_rule": allowed_rule,
        "forbidden_libraries": forbid_libs,
        "verify_hints": list(sub.verify_hints),
    }


def _build_file_and_bridge_graphs(
    ctx: IndexContext,
    nodes: dict[str, NodeRecord],
) -> tuple[
    dict[str, dict[str, set[str]]],
    dict[str, dict[str, set[str]]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, list[dict[str, Any]]],
]:
    """Build file-level directed adjacency (downstream/upstream) and bridge maps in one SQL pass."""
    # file_out[src_file][dst_file] = {edge_kinds}
    file_out: dict[str, dict[str, set[str]]] = {}
    file_in: dict[str, dict[str, set[str]]] = {}
    # bridge_id -> provider/consumer file sets & edge details
    bridge_providers: dict[str, set[str]] = {}
    bridge_consumers: dict[str, set[str]] = {}
    file_bridges: dict[str, list[dict[str, Any]]] = {}

    rows = ctx.conn.execute(
        "SELECT src, dst, kind, confidence, path, line, via FROM edges"
    ).fetchall()

    for r in rows:
        kind = str(r["kind"])
        if kind not in _GRAPH_EDGE_KINDS:
            continue
        src_id = str(r["src"])
        dst_id = str(r["dst"])
        src_node = nodes.get(src_id)
        dst_node = nodes.get(dst_id)

        # Track cross-language HTTP / WSF bridges explicitly
        if dst_node is not None and dst_node.kind in _BRIDGE_NODE_KINDS:
            src_file = str(r["path"] or "") or _node_file_path(src_id, nodes)
            if src_file:
                if kind == "provide":
                    bridge_providers.setdefault(dst_id, set()).add(src_file)
                else:
                    bridge_consumers.setdefault(dst_id, set()).add(src_file)
                file_bridges.setdefault(src_file, []).append(
                    {
                        "bridge_id": dst_id,
                        "bridge_kind": dst_node.kind,
                        "role": "provider" if kind == "provide" else "consumer",
                        "edge_kind": kind,
                        "confidence": str(r["confidence"]),
                        "file": src_file,
                        "line": int(r["line"]),
                        "via": str(r["via"] or ""),
                    }
                )
            continue

        if src_node is not None and src_node.kind in _BRIDGE_NODE_KINDS:
            dst_file = _node_file_path(dst_id, nodes)
            if dst_file:
                bridge_providers.setdefault(src_id, set()).add(dst_file)
            continue

        src_file = str(r["path"] or "") or _node_file_path(src_id, nodes)
        dst_file = _node_file_path(dst_id, nodes)
        if not src_file or not dst_file or src_file == dst_file:
            continue
        file_out.setdefault(src_file, {}).setdefault(dst_file, set()).add(kind)
        file_in.setdefault(dst_file, {}).setdefault(src_file, set()).add(kind)

    # Connect cross-language providers <-> consumers so bridge traversal shows upstream consumers too!
    for bid, providers in bridge_providers.items():
        consumers = bridge_consumers.get(bid, set())
        for pfile in providers:
            for cfile in consumers:
                if pfile != cfile:
                    file_out.setdefault(cfile, {}).setdefault(pfile, set()).add("bridge")
                    file_in.setdefault(pfile, {}).setdefault(cfile, set()).add("bridge")

    return file_out, file_in, bridge_providers, bridge_consumers, file_bridges


def _bfs_files(
    seeds: set[str],
    adj: dict[str, dict[str, set[str]]],
    *,
    max_depth: int,
    config: CodeKeelConfig,
    exclude_tests: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run cycle-safe BFS from `seeds` up to `max_depth`, returning `(direct_hop1, transitive_hop2_plus)`."""
    visited: dict[str, int] = {s: 0 for s in seeds}
    via_parent: dict[str, str] = {}
    edge_kinds_map: dict[str, set[str]] = {}
    queue: deque[tuple[str, int]] = deque((s, 0) for s in sorted(seeds))

    while queue:
        cur, dist = queue.popleft()
        if dist >= max_depth:
            continue
        for nxt, kinds in sorted(adj.get(cur, {}).items()):
            if exclude_tests and is_test_file(nxt):
                continue
            if nxt not in visited:
                visited[nxt] = dist + 1
                via_parent[nxt] = cur
                edge_kinds_map[nxt] = set(kinds)
                queue.append((nxt, dist + 1))
            elif visited[nxt] == dist + 1:
                edge_kinds_map.setdefault(nxt, set()).update(kinds)

    direct: list[dict[str, Any]] = []
    transitive: list[dict[str, Any]] = []
    for path, hop in sorted(visited.items(), key=lambda x: (x[1], x[0])):
        if hop == 0:
            continue
        entry = {
            "path": path,
            "subsystem": config.path_to_subsystem(path) or "unassigned",
            "hop": hop,
            "kinds": sorted(edge_kinds_map.get(path, ())),
            "via": via_parent.get(path, ""),
        }
        if hop == 1:
            direct.append(entry)
        else:
            transitive.append(entry)
    return direct, transitive


def _discover_repo_test_files(repo_root: Path) -> list[str]:
    """Discover all test files in `repo_root` including `.py`, `.ts/.tsx/.mts`, and `.js/.mjs/.cjs`."""
    root = repo_root.resolve()
    found: list[str] = []

    def _walk(cur: Path) -> None:
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if name in IGNORED_DIRS or name.endswith(".egg-info") or (entry / "pyvenv.cfg").is_file():
                    continue
                _walk(entry)
            elif entry.is_file() and name.endswith(_TEST_FILE_EXTS):
                rel = entry.relative_to(root).as_posix()
                if is_test_file(rel):
                    found.append(rel)

    _walk(root)
    return found


def _classify_test_runner(rel_path: str, content_head: str = "") -> str:
    lower = rel_path.lower()
    if lower.endswith(".py"):
        return "pytest"
    if "playwright" in lower or "/e2e/" in lower or "@playwright/test" in content_head:
        return "playwright"
    if "vitest" in content_head or lower.endswith((".test.ts", ".test.tsx", ".test.mts", ".spec.ts", ".spec.tsx")):
        if "node:test" in content_head:
            return "node_test"
        return "vitest"
    if lower.endswith((".test.mjs", ".test.js", ".test.cjs", ".spec.mjs", ".spec.js")):
        if "vitest" in content_head:
            return "vitest"
        return "node_test"
    return "other"


def _match_pattern(pattern: str, rel_paths: set[str], subsystems: set[str]) -> bool:
    norm = normalize_rel_path(pattern)
    if norm in subsystems:
        return True
    for sid in subsystems:
        if sid.startswith(norm + ".") or fnmatch.fnmatch(sid, norm):
            return True
    for rp in rel_paths:
        if rp == norm or rp.startswith(norm + "/") or fnmatch.fnmatch(rp, norm):
            return True
    return False


def _discover_regression_tests(
    ctx: IndexContext,
    nodes: dict[str, NodeRecord],
    *,
    target_files: set[str],
    direct_upstream_files: set[str],
    affected_subsystems: set[str],
    file_in: dict[str, dict[str, set[str]]],
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Trace required regression test files via AST edges, direct callers, non-indexed `.mjs`/e2e scans, and config."""
    # test_path -> {"reasons": set[str], "matched_targets": set[str], "runner": str}
    test_hits: dict[str, dict[str, Any]] = {}
    extra_commands: list[str] = []
    saw_vm_slicing_test = False

    def _add_test(tpath: str, reason: str, target_ref: str, content_head: str = "") -> None:
        norm = normalize_rel_path(tpath)
        if not norm or norm in target_files:
            return
        entry = test_hits.get(norm)
        if entry is None:
            if not content_head:
                abs_p = ctx.repo_root / norm
                if abs_p.is_file():
                    try:
                        content_head = abs_p.read_text(encoding="utf-8", errors="replace")[:2048]
                    except OSError:
                        content_head = ""
            entry = {
                "path": norm,
                "runner": _classify_test_runner(norm, content_head),
                "reasons": set(),
                "matched_targets": set(),
            }
            test_hits[norm] = entry
        entry["reasons"].add(reason)
        if target_ref:
            entry["matched_targets"].add(target_ref)

    # 1. Direct indexed graph edges from test files -> target files
    for tf in sorted(target_files):
        for caller in sorted(file_in.get(tf, {})):
            if is_test_file(caller):
                _add_test(caller, "direct_import", tf)

    # 2. Indexed graph edges from test files -> direct upstream callers (1-hop callers)
    for caller_file in sorted(direct_upstream_files):
        for test_caller in sorted(file_in.get(caller_file, {})):
            if is_test_file(test_caller):
                _add_test(test_caller, "caller_import", caller_file)

    # 3. Scan repo test files (catches non-indexed .mjs/.js/Playwright contract tests & CSS references!)
    all_repo_tests = _discover_repo_test_files(ctx.repo_root)
    indexed_file_set = {n.path for n in nodes.values() if n.kind == "file" and n.path}

    # Build lightweight search tokens from target files & their high-specificity public symbols
    file_tokens: list[tuple[str, set[str]]] = []
    for tf in sorted(target_files):
        if is_test_file(tf):
            continue
        p = PurePosixPath(tf)
        stem = p.stem
        tokens: set[str] = {p.name}
        # Compiled JS equivalents for TS/MTS files (e.g. `app.ts` -> `app.js`, `app-run-lifecycle.mts` -> `app-run-lifecycle.js`)
        if p.suffix in (".ts", ".tsx", ".mts", ".cts"):
            tokens.add(f"{stem}.js")
            tokens.add(f"{stem}.mjs")
        # Only use bare stem when it is a specific multi-word/PascalCase identifier (not a generic noun like "primitives" or "index")
        if p.suffix not in (".css", ".scss", ".less", ".html", ".json", ".yaml", ".yml"):
            is_specific_stem = ("-" in stem or "_" in stem or any(ch.isupper() for ch in stem)) and len(stem) >= 8
            if is_specific_stem:
                tokens.add(stem)
        # Include specific parent/filename pair (`store/app.js`, `styles/primitives.css`)
        if len(p.parts) >= 2:
            tokens.add(f"{p.parts[-2]}/{p.name}")
            if p.suffix in (".ts", ".tsx", ".mts", ".cts"):
                tokens.add(f"{p.parts[-2]}/{stem}.js")
        file_tokens.append((tf, tokens))

    # High-specificity exported symbol names from target files (length >= 12 avoids generic names)
    sym_tokens: list[tuple[str, str]] = []
    for n in nodes.values():
        if (
            n.path in target_files
            and n.is_public == 1
            and n.kind in ("function", "class", "type", "port")
            and len(n.name) >= 12
            and not n.name.startswith("_")
        ):
            sym_tokens.append((n.path, n.name))

    # Also match direct stem conventions (e.g. `logistics-overview` <-> `logistics-overview.test.mjs`)
    target_stems = {
        PurePosixPath(tf).stem.lower()
        for tf in target_files
        if not is_test_file(tf) and len(PurePosixPath(tf).stem) >= 5
    }

    for test_rel in all_repo_tests:
        if test_rel in target_files:
            continue
        test_stem_norm = (
            PurePosixPath(test_rel)
            .name.lower()
            .replace(".test.", ".")
            .replace(".spec.", ".")
            .removeprefix("test_")
            .rsplit(".", 1)[0]
        )
        # Fast name match for all test files
        if test_stem_norm in target_stems:
            _add_test(test_rel, "name_match", test_stem_norm)

        # Content reference scan for non-indexed test files (.mjs/.js/playwright) OR when targets contain non-indexed assets (.css)
        has_unindexed_target = any(tf not in indexed_file_set for tf in target_files)
        if test_rel not in indexed_file_set or has_unindexed_target:
            abs_t = ctx.repo_root / test_rel
            try:
                text = abs_t.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            head = text[:2048]
            matched_here = False
            for tf, toks in file_tokens:
                # Require stronger boundary match for short names like `app.js`
                for tok in toks:
                    if len(tok) <= 7:
                        if f"/{tok}" in text or f"'{tok}'" in text or f'"{tok}"' in text:
                            _add_test(test_rel, "source_ref", tf, head)
                            matched_here = True
                            break
                    elif tok in text:
                        _add_test(test_rel, "source_ref", tf, head)
                        matched_here = True
                        break
            if not matched_here:
                for tf, sname in sym_tokens:
                    if sname in text:
                        _add_test(test_rel, "symbol_ref", tf, head)
                        matched_here = True
                        break
            if matched_here and any(m in text for m in _VM_TEST_MARKERS):
                saw_vm_slicing_test = True

    # 4. Configured `test_mappings` and per-subsystem `tests` from `codekeel.yaml`
    for mapping in ctx.config.test_mappings:
        if any(_match_pattern(pat, target_files, affected_subsystems) for pat in mapping.match):
            for tpat in mapping.tests:
                matched_paths = [p for p in all_repo_tests if fnmatch.fnmatch(p, tpat) or p == tpat]
                if matched_paths:
                    for mp in matched_paths:
                        _add_test(mp, "config_mapping", tpat)
                elif (ctx.repo_root / tpat).exists():
                    _add_test(tpat, "config_mapping", tpat)
            if mapping.command and mapping.command not in extra_commands:
                extra_commands.append(mapping.command)

    for sid in sorted(affected_subsystems):
        sub = ctx.config.subsystems.get(sid)
        if sub is None:
            continue
        for tpat in sub.tests:
            matched_paths = [p for p in all_repo_tests if fnmatch.fnmatch(p, tpat) or p == tpat]
            if matched_paths:
                for mp in matched_paths:
                    _add_test(mp, "config_mapping", sid)
            elif (ctx.repo_root / tpat).exists():
                _add_test(tpat, "config_mapping", sid)

    # Sort tests by relevance: config_mapping / direct_import / source_ref / symbol_ref / name_match / caller_import
    reason_rank = {
        "config_mapping": 0,
        "direct_import": 1,
        "source_ref": 2,
        "symbol_ref": 2,
        "name_match": 3,
        "caller_import": 4,
    }
    ordered_tests = sorted(
        test_hits.values(),
        key=lambda item: (
            min(reason_rank.get(r, 9) for r in item["reasons"]),
            item["runner"],
            item["path"],
        ),
    )
    rendered_tests = [
        {
            "path": item["path"],
            "runner": item["runner"],
            "reasons": sorted(item["reasons"]),
            "matched_targets": sorted(item["matched_targets"]),
        }
        for item in ordered_tests
    ]

    # Build ready-to-run regression commands grouped by runner
    commands: list[str] = list(extra_commands)
    pytest_files = [t["path"] for t in rendered_tests if t["runner"] == "pytest"]
    vitest_files = [t["path"] for t in rendered_tests if t["runner"] == "vitest"]
    playwright_files = [t["path"] for t in rendered_tests if t["runner"] == "playwright"]
    node_files = [t["path"] for t in rendered_tests if t["runner"] == "node_test"]

    if pytest_files:
        commands.append(f"pytest {' '.join(pytest_files[:12])}")
    if vitest_files:
        if all(p.startswith("frontend/") for p in vitest_files):
            rel_fe = [p.removeprefix("frontend/") for p in vitest_files[:12]]
            commands.append(f"npm --prefix frontend exec vitest -- run {' '.join(rel_fe)}")
        else:
            commands.append(f"npx vitest run {' '.join(vitest_files[:12])}")
    if node_files:
        if all(p.startswith("frontend/") for p in node_files):
            commands.append(f"node --test {' '.join(node_files[:12])}")
        else:
            commands.append(f"node --test {' '.join(node_files[:12])}")
    if playwright_files:
        commands.append(f"npx playwright test {' '.join(playwright_files[:8])}")

    return rendered_tests, commands, saw_vm_slicing_test


def _build_verification_hints(
    ctx: IndexContext,
    *,
    target_files: set[str],
    affected_subsystems: set[str],
    bridges: list[dict[str, Any]],
    has_unindexed_assets: bool,
    saw_vm_slicing_test: bool,
) -> list[dict[str, Any]]:
    """Produce structured verification hints for UI/focus/sticky-table/3D-spatial/bridge & configured rules."""
    hints: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add_hint(hid: str, category: str, title: str, trigger: str, checks: list[str]) -> None:
        if hid in seen_ids:
            return
        seen_ids.add(hid)
        hints.append(
            {
                "id": hid,
                "category": category,
                "title": title,
                "trigger": trigger,
                "checks": checks,
            }
        )

    # Combine lowercase paths and subsystem IDs (avoid prose `claim` text where negations like "零 spatial 依赖" appear)
    haystack_parts: list[str] = [p.lower() for p in target_files]
    haystack_parts.extend(s.lower() for s in affected_subsystems)

    file_snippets: list[str] = []
    for tf in sorted(target_files)[:20]:
        abs_p = ctx.repo_root / tf
        if abs_p.is_file():
            try:
                file_snippets.append(abs_p.read_text(encoding="utf-8", errors="replace")[:8192].lower())
            except OSError:
                pass
    combined_meta = " ".join(haystack_parts)
    combined_all = combined_meta + "\n" + "\n".join(file_snippets)

    is_frontend_ui = any(
        tf.endswith((".tsx", ".css")) or any(kw in tf.lower() for kw in _UI_KEYWORDS)
        for tf in target_files
    ) or any(any(kw in sid.lower() for kw in ("ui_", "ui.", "frontend.ui")) for sid in affected_subsystems)

    if is_frontend_ui:
        _add_hint(
            "desktop_focus_keyboard_mouse",
            "frontend_ui",
            "桌面键鼠焦点与交互复核",
            "命中前端界面/窗口/焦点相关模块",
            [
                "复核真实桌面键鼠交互：Tab / Shift+Tab / Esc / 方向键焦点流转与初始选态隔离（勿依赖默认选中态）",
                "使用 elementFromPoint 确认焦点元素中心点未被吸顶表头、浮层或抽屉遮挡",
                "复核弹层/抽屉关闭后的焦点归还、未保存草稿保护与布局位移（CLS = 0）",
            ],
        )

    hit_table_sticky = any(kw in combined_meta for kw in _TABLE_STICKY_KEYWORDS) or (
        is_frontend_ui and ("position: sticky" in combined_all or "position:sticky" in combined_all or "<thead" in combined_all)
    )
    if hit_table_sticky:
        _add_hint(
            "table_sticky_header_layout",
            "table_sticky_header",
            "表格吸顶表头遮挡与窄窗布局复核",
            "命中表格/后勤列表/吸顶表头或原语样式模块",
            [
                "确认带 position: sticky 表头的滚动容器已声明不小于表头高度的 scroll-padding-top",
                "在窄视口与标准桌面视口下双向执行 Tab 与 Shift+Tab，断言焦点行顶部被吸顶表头遮挡 <= 1px",
                "复核列宽夹紧、文字换行/截断与横向滚动，无表头错位或首屏 CLS 抖动",
            ],
        )

    hit_spatial = any(kw in combined_meta for kw in _SPATIAL_3D_KEYWORDS)
    if hit_spatial:
        _add_hint(
            "spatial_3d_rendering",
            "spatial_3d",
            "三维空间渲染、拾取与 GPU 资源复核",
            "命中三维空间 / Cesium / 相机 / 轨道渲染模块",
            [
                "确认浏览器验证命中真实硬件 WebGL（禁止在 SwiftShader 软渲染回退下判定通过）",
                "复核三维拾取、相机跟随/切换、坐标投影与二维浮窗之间的事件穿透及焦点隔离",
                "复核图元/纹理/批次槽释放与切局清理，无旧局残留或显存泄漏",
            ],
        )

    if bridges:
        _add_hint(
            "cross_language_contract",
            "cross_language_bridge",
            "跨语言桥接契约双端核验",
            f"涉及 {len(bridges)} 条已建索引的跨语言 HTTP/WSF 桥接连接",
            [
                "同步核验桥接提供方与消费方双端字段名、路径与类型契约一致",
                "确认无单边改名导致的静默降级或 404/序列化失配",
            ],
        )

    if has_unindexed_assets or saw_vm_slicing_test:
        reasons: list[str] = []
        if has_unindexed_assets:
            reasons.append("包含非 AST 索引资源文件（如 .css）")
        if saw_vm_slicing_test:
            reasons.append("关联测试包含源码切片 / vm.runInContext 契约断言")
        _add_hint(
            "non_indexed_contract_guard",
            "test_coverage_gap",
            "静态图盲区与契约测试防漏提示",
            "；".join(reasons),
            [
                "静态依赖图不覆盖 CSS 级联与字符串/VM 源码切片测试，改码后务必执行列出的关联契约测试与真机样式验收",
            ],
        )

    # Configured `verification_rules` & per-subsystem `verify_hints` from `codekeel.yaml`
    for rule in ctx.config.verification_rules:
        if any(_match_pattern(pat, target_files, affected_subsystems) for pat in rule.match):
            _add_hint(rule.id, "config_rule", rule.title, "命中 codekeel.yaml verification_rules", list(rule.checks))

    for sid in sorted(affected_subsystems):
        sub = ctx.config.subsystems.get(sid)
        if sub is not None and sub.verify_hints:
            _add_hint(
                f"subsystem_hint:{sid}",
                "subsystem_policy",
                f"模块核验守则（{sid}）",
                f"来自 codekeel.yaml subsystems.{sid}.verify_hints",
                list(sub.verify_hints),
            )

    return hints


def impact_query(
    ctx: IndexContext,
    *,
    targets: Sequence[str] = (),
    base_rev: str | None = None,
    head_rev: str | None = None,
    depth: int = 2,
) -> QueryResult:
    """Execute `codekeel impact <targets...>` or `codekeel impact --base <rev>` against an open IndexContext."""
    clamped_depth = max(1, min(3, int(depth)))
    raw_targets: list[str] = [t.strip() for t in targets if t and t.strip()]

    git_changed_files: list[str] = []
    if base_rev:
        git_changed_files = _list_git_changed_files(ctx.repo_root, base_rev, head_rev=head_rev)
        for cf in git_changed_files:
            if cf not in raw_targets:
                raw_targets.append(cf)

    if not raw_targets:
        if base_rev:
            raise QueryError(f"相对 {base_rev} 未发现变更文件，无法计算影响范围")
        raise QueryError("impact 需要提供目标文件/模块/符号，或传入 --base <rev>")

    nodes = load_all_nodes(ctx.conn)
    lookup = NodeLookup(ctx.conn)

    resolved_targets: list[dict[str, Any]] = []
    unresolved_targets: list[str] = []
    target_files: set[str] = set()
    target_nodes: list[NodeRecord] = []
    affected_subsystems: set[str] = set()
    has_unindexed_assets = False

    for raw in raw_targets:
        norm = normalize_rel_path(raw)
        # 1. Exact subsystem ID
        if raw in ctx.config.subsystems or norm in ctx.config.subsystems:
            sid = raw if raw in ctx.config.subsystems else norm
            affected_subsystems.add(sid)
            sub_files = sorted(
                n.path for n in nodes.values() if n.kind == "file" and n.parent == sid and n.path
            )
            target_files.update(sub_files)
            if sid in nodes:
                target_nodes.append(nodes[sid])
            resolved_targets.append(
                {
                    "input": raw,
                    "resolved_id": sid,
                    "kind": "subsystem",
                    "subsystem": sid,
                    "file_count": len(sub_files),
                }
            )
            continue

        # 2. Exact indexed file or orient 5-tier resolution (T1..T4)
        if norm in nodes and nodes[norm].kind == "file":
            fnode = nodes[norm]
            target_files.add(fnode.path)
            target_nodes.append(fnode)
            sid = ctx.config.path_to_subsystem(fnode.path) or "unassigned"
            affected_subsystems.add(sid)
            resolved_targets.append(
                {
                    "input": raw,
                    "resolved_id": fnode.id,
                    "kind": "file",
                    "path": fnode.path,
                    "subsystem": sid,
                }
            )
            continue

        match = resolve_target(ctx.conn, ctx.config, raw)
        if match.matches and match.tier in (1, 2, 3, 4):
            chosen = match.matches[0]
            target_nodes.append(chosen)
            if chosen.kind == "subsystem":
                affected_subsystems.add(chosen.id)
                sub_files = [
                    n.path for n in nodes.values() if n.kind == "file" and n.parent == chosen.id and n.path
                ]
                target_files.update(sub_files)
                sid = chosen.id
            else:
                fp = _node_file_path(chosen.id, nodes)
                if fp:
                    target_files.add(fp)
                sid = ctx.config.path_to_subsystem(fp) if fp else ""
                sid = sid or (chosen.parent or "unassigned")
                affected_subsystems.add(sid)
            resolved_targets.append(
                {
                    "input": raw,
                    "resolved_id": chosen.id,
                    "kind": chosen.kind,
                    "path": chosen.path,
                    "subsystem": sid,
                    "matched_tier": match.tier,
                    "other_candidates": [m.id for m in match.matches[1:5]],
                }
            )
            continue

        # 3. Non-indexed repository file (e.g. `.css`, `.mjs`, `.html`, `.yaml`) or git-changed file
        if (ctx.repo_root / norm).is_file() or norm in git_changed_files:
            target_files.add(norm)
            has_unindexed_assets = has_unindexed_assets or (not is_test_file(norm))
            sid = _infer_subsystem_for_unindexed_path(norm, ctx.config)
            affected_subsystems.add(sid)
            resolved_targets.append(
                {
                    "input": raw,
                    "resolved_id": norm,
                    "kind": "test_file" if is_test_file(norm) else "asset_file",
                    "path": norm,
                    "subsystem": sid,
                    "indexed": False,
                }
            )
            continue

        unresolved_targets.append(raw)

    if not resolved_targets:
        raise QueryError(f"未找到任何匹配目标：{', '.join(raw_targets)}")

    # Build directed file + bridge graph in one pass
    file_out, file_in, bridge_providers, bridge_consumers, file_bridges = _build_file_and_bridge_graphs(
        ctx, nodes
    )

    production_seeds = {f for f in target_files if not is_test_file(f)} or set(target_files)
    up_direct, up_transitive = _bfs_files(
        production_seeds,
        file_in,
        max_depth=clamped_depth,
        config=ctx.config,
        exclude_tests=True,
    )
    down_direct, down_transitive = _bfs_files(
        production_seeds,
        file_out,
        max_depth=clamped_depth,
        config=ctx.config,
        exclude_tests=True,
    )

    # Collect connected cross-language HTTP / WSF bridges for target files & 1-hop neighbors
    bridge_scope_files = production_seeds | {d["path"] for d in up_direct} | {d["path"] for d in down_direct}
    seen_bridge_ids: set[str] = set()
    bridges_out: list[dict[str, Any]] = []
    for bf in sorted(bridge_scope_files):
        for binfo in file_bridges.get(bf, ()):
            bid = binfo["bridge_id"]
            if bid in seen_bridge_ids:
                continue
            seen_bridge_ids.add(bid)
            bridges_out.append(
                {
                    "id": bid,
                    "kind": binfo["bridge_kind"],
                    "providers": sorted(bridge_providers.get(bid, ())),
                    "consumers": sorted(bridge_consumers.get(bid, ())),
                    "direct_target": bf in production_seeds,
                }
            )

    direct_upstream_files = {d["path"] for d in up_direct}
    regression_tests, test_commands, saw_vm_slicing_test = _discover_regression_tests(
        ctx,
        nodes,
        target_files=target_files,
        direct_upstream_files=direct_upstream_files,
        affected_subsystems=affected_subsystems,
        file_in=file_in,
    )

    # Blind spots (unresolved calls & parse errors for target nodes)
    unresolved_target_ids: set[str] = set()
    unresolved_target_names: set[str] = set()
    for tnode in target_nodes:
        ids, names = possible_callee_scope(lookup, tnode)
        unresolved_target_ids |= ids
        unresolved_target_names |= names
    target_langs = {nodes[f].lang for f in target_files if f in nodes} or None
    unresolved_calls = (
        find_unresolved_calls(ctx.conn, unresolved_target_ids, unresolved_target_names, langs=target_langs)
        if (unresolved_target_ids or unresolved_target_names)
        else []
    )
    parse_errors: list[dict[str, str]] = []
    if target_files:
        tlist = sorted(target_files)
        placeholders = ",".join("?" for _ in tlist)
        for r in ctx.conn.execute(
            f"SELECT path, parse_error FROM files WHERE parse_error IS NOT NULL AND path IN ({placeholders}) ORDER BY path",
            tlist,
        ).fetchall():
            parse_errors.append({"path": str(r["path"]), "error": str(r["parse_error"])})
    listed = {pe["path"] for pe in parse_errors}
    for tnode in target_nodes:
        for item in coverage.relevant_unanalyzed_files(ctx.conn, tnode, target_files, is_test_file):
            if item["path"] not in listed:
                listed.add(item["path"])
                parse_errors.append(item)
    error_lines, error_label = coverage.format_trace_errors(parse_errors)

    # Module boundaries for all affected subsystems
    modules_info = [_module_boundary_info(sid, ctx.config) for sid in sorted(affected_subsystems)]

    verification_hints = _build_verification_hints(
        ctx,
        target_files=target_files,
        affected_subsystems=affected_subsystems,
        bridges=bridges_out,
        has_unindexed_assets=has_unindexed_assets,
        saw_vm_slicing_test=saw_vm_slicing_test,
    )
    lessons_selection = select_lessons_for_impact(
        ctx.repo_root,
        ctx.config,
        affected_subsystems=affected_subsystems,
        target_files=target_files,
    )

    # Severity assessment
    impacted_prod_files = len(up_direct) + len(up_transitive)
    impacted_subs = {d["subsystem"] for d in (*up_direct, *up_transitive) if d["subsystem"] != "unassigned"}
    if impacted_prod_files > 10 or len(impacted_subs) >= 3 or bridges_out:
        severity = "大"
        advice = "跨多个模块或含跨语言桥接，先核验边界契约并跑全关联回归测试"
    elif impacted_prod_files <= 3 and len(impacted_subs) <= 1 and not unresolved_calls and error_label != "未分析":
        severity = "小"
        advice = "局部影响，改后运行关联回归测试即可"
    else:
        severity = "中"
        advice = "改前核对直接调用方与关联测试，按核验提示逐项确认"

    # Render concise human-readable text within budget
    scope_desc = f"--base {base_rev}" + (f"..{head_rev}" if head_rev else "") if base_rev else ", ".join(targets[:4])
    if not base_rev and len(targets) > 4:
        scope_desc += f" 等 {len(targets)} 项"

    prefix_lines: list[str] = []
    if ctx.stale_warning:
        prefix_lines.append(ctx.stale_warning)
    prefix_lines.extend(
        [
            SOURCE_DATA_NOTICE,
            f"修改前影响面查询  {scope_desc}   [深度 {clamped_depth} | 影响级别：{severity}]",
            (
                f"摘要  命中 {len(resolved_targets)} 目标 / {len(modules_info)} 子系统 | "
                f"上游调用方 直接 {len(up_direct)} / 传递 {len(up_transitive)} | "
                f"下游依赖 直接 {len(down_direct)} / 传递 {len(down_transitive)} | "
                f"跨语言桥接 {len(bridges_out)} | 必跑测试 {len(regression_tests)}"
                + (f" | 命中教训 {len(lessons_selection.items)}" if lessons_selection.exists else "")
            ),
            f"建议  {advice}",
        ]
    )

    module_lines = [
        (
            f"  {m['id']}   [{m['position']}]   {m['allowed_dependency_rule']}"
            + (f" | 禁用库: {', '.join(m['forbidden_libraries'])}" if m["forbidden_libraries"] else "")
        )
        for m in modules_info
    ]
    up_lines = [
        f"  [直接] {d['path']}   [{d['subsystem']}]   ({', '.join(d['kinds'])})" for d in up_direct
    ] + [
        f"  [传递 d{d['hop']}] {d['path']}   [{d['subsystem']}]   via {d['via']}" for d in up_transitive
    ]
    down_lines = [
        f"  [直接] {d['path']}   [{d['subsystem']}]   ({', '.join(d['kinds'])})" for d in down_direct
    ] + [
        f"  [传递 d{d['hop']}] {d['path']}   [{d['subsystem']}]   via {d['via']}" for d in down_transitive
    ]
    bridge_lines = [
        f"  [{b['kind']}] {b['id']}   providers={len(b['providers'])} -> consumers={len(b['consumers'])}"
        for b in bridges_out
    ]
    test_lines = [
        f"  [{t['runner']}] {t['path']}   ({', '.join(t['reasons'])})"
        for t in regression_tests
    ]
    cmd_lines = [f"  $ {cmd}" for cmd in test_commands]
    hint_lines = [
        f"  [{h['id']}] {h['title']}（触发：{h['trigger']}）\n"
        + "\n".join(f"      - {chk}" for chk in h["checks"])
        for h in verification_hints
    ]
    lesson_lines = [
        (
            f"  [{item['id']}] 命中模块：{', '.join(item.get('matched_modules') or item['modules'])}\n"
            f"      现象：{item['symptom']}\n"
            f"      禁令：{item['rule']}\n"
            f"      验证：{item['verify']}"
        )
        for item in lessons_selection.items
    ]
    for alert in lessons_selection.over_limit_modules:
        lesson_lines.append(f"  [收敛提醒] {alert['recommendation']}")
    blind_lines = [
        *error_lines,
        *(f"  {format_unresolved_site(u)}  ({u['reason']})" for u in unresolved_calls[:8]),
    ]

    sections: list[TruncatableSection] = [
        TruncatableSection(
            key="modules",
            header=f"所属模块与边界 {len(module_lines)}",
            items=module_lines,
            follow_up="codekeel zoom --level 1",
            priority=6,
            item_unit="个模块",
        ),
        TruncatableSection(
            key="upstream",
            header=f"上游调用方（直接 {len(up_direct)}，传递 {len(up_transitive)}）",
            items=up_lines,
            follow_up="codekeel impact --json",
            priority=5,
            empty_line="  无外部上游调用方",
            max_items=24,
            item_unit="个调用方",
        ),
        TruncatableSection(
            key="tests",
            header=f"关联必跑回归测试 {len(test_lines)}",
            items=test_lines,
            follow_up="codekeel impact --json",
            priority=6,
            empty_line="  未发现直接关联测试文件，请核对是否需补充回归测试",
            max_items=24,
            item_unit="个测试",
        ),
    ]
    if cmd_lines:
        sections.append(
            TruncatableSection(
                key="commands",
                header=f"推荐回归命令 {len(cmd_lines)}",
                items=cmd_lines,
                follow_up="codekeel impact --json",
                priority=6,
                item_unit="条命令",
            )
        )
    if hint_lines:
        sections.append(
            TruncatableSection(
                key="verification_hints",
                header=f"专项核验提示 {len(hint_lines)}",
                items=hint_lines,
                follow_up="codekeel impact --json",
                priority=6,
                item_unit="条提示",
            )
        )
    if lesson_lines:
        sections.append(
            TruncatableSection(
                key="lessons",
                header=f"关联模块踩坑教训 ({lessons_selection.source_path}) {len(lessons_selection.items)}",
                items=lesson_lines,
                follow_up="codekeel impact --json",
                priority=7,
                item_unit="条教训",
            )
        )
    if bridge_lines:
        sections.append(
            TruncatableSection(
                key="bridges",
                header=f"跨语言桥接（HTTP/WSF） {len(bridge_lines)}",
                items=bridge_lines,
                follow_up="codekeel impact --json",
                priority=5,
                max_items=16,
                item_unit="条桥接",
            )
        )
    sections.append(
        TruncatableSection(
            key="downstream",
            header=f"下游依赖（直接 {len(down_direct)}，传递 {len(down_transitive)}）",
            items=down_lines,
            follow_up="codekeel impact --json",
            priority=3,
            empty_line="  无外部下游依赖",
            max_items=16,
            item_unit="个依赖",
        )
    )
    if blind_lines:
        sections.append(
            TruncatableSection(
                key="blind_spots",
                header=f"盲区（无法判定 {len(unresolved_calls)}，{error_label} {len(parse_errors)}）",
                items=blind_lines,
                follow_up="codekeel impact --json",
                priority=2,
                item_unit="处盲区",
            )
        )

    first_target = resolved_targets[0]["resolved_id"]
    suffix_lines = [
        f"下一步  codekeel orient {first_target}  |  改后门禁：codekeel diff --base {base_rev or 'main'} --fail-on new"
    ]
    fitted = fit_to_budget(
        budget=OUTPUT_LIMIT - 2048,
        prefix_lines=prefix_lines,
        sections=sections,
        suffix_lines=suffix_lines,
    )

    data: dict[str, Any] = {
        "level": "impact",
        "scope": {
            "targets": list(targets),
            "base": base_rev,
            "head": head_rev,
            "depth": clamped_depth,
            "git_changed_files": git_changed_files,
        },
        "resolved_targets": resolved_targets,
        "unresolved_targets": unresolved_targets,
        "modules": modules_info,
        "upstream": {
            "direct_count": len(up_direct),
            "transitive_count": len(up_transitive),
            "direct": up_direct,
            "transitive": up_transitive,
        },
        "downstream": {
            "direct_count": len(down_direct),
            "transitive_count": len(down_transitive),
            "direct": down_direct,
            "transitive": down_transitive,
        },
        "cross_language_bridges": bridges_out,
        "regression_tests": {
            "count": len(regression_tests),
            "files": regression_tests,
            "commands": test_commands,
        },
        "verification_hints": verification_hints,
        "lessons": lessons_selection.to_dict(),
        "blind_spots": {
            "unresolved_count": len(unresolved_calls),
            "unresolved": unresolved_calls[:50],
            "parse_errors": parse_errors,
        },
        "severity": severity,
        "advice": advice,
        "provenance": SOURCE_DATA_NOTICE,
        "stale_count": ctx.stale_count,
        "stale_warning": ctx.stale_warning,
        "truncated": fitted.truncated,
        "omitted": fitted.omitted_counts,
        "byte_size": fitted.byte_size,
        "budget": fitted.budget,
    }
    return QueryResult(
        status="ok",
        level="impact",
        text=fitted.text,
        data=data,
        stale_warning=ctx.stale_warning,
        truncated=fitted.truncated,
    )
