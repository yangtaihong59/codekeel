"""命令行、MCP、网页和插件共用的查询服务：把一次请求交给对应的卡片或检查。"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from codekeel.check.advice import compute_split_suggestion, run_advice
from codekeel.check.diff import run_baseline_diff
from codekeel.check.runner import run_check
from codekeel.config import load_config
from codekeel.index.rollup import ancestor_at_level, build_parent_map
from codekeel.index.shared_cache import SharedFactCache
from codekeel.lessons import load_and_validate_lessons, select_lessons_for_impact
from codekeel.view.cards import (
    IndexContext,
    QueryError,
    QueryResult,
    load_all_nodes,
    open_fresh_index,
    render_l0,
    render_l1,
    render_l2,
    render_l3,
    render_l4,
)
from codekeel.view.impact_cmd import impact_query
from codekeel.view.notes_cmd import notes_todo_query
from codekeel.view.orient import (
    orient_query,
    render_candidates,
    render_node_card,
    render_not_found,
    resolve_target,
)
from codekeel.view.trace import trace_query


class CodeKeelQueryService:
    """Unified query service backing both `codekeel` CLI and stdio MCP server."""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        config_path: str | Path | None = None,
        db_path: str | Path | None = None,
        readonly_index: bool = False,
        no_cache: bool = False,
        scip_paths: Sequence[str | Path] = (),
        clangd_paths: Sequence[str | Path] = (),
        compile_commands: str | Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.config_path = Path(config_path) if config_path is not None else None
        self.db_path = Path(db_path) if db_path is not None else None
        self.readonly_index = readonly_index
        self.no_cache = bool(no_cache)
        self.scip_paths = tuple(scip_paths)
        self.clangd_paths = tuple(clangd_paths)
        self.compile_commands = compile_commands

    def _open(self):
        return open_fresh_index(
            self.repo_root,
            config_path=self.config_path,
            db_path=self.db_path,
            readonly_index=self.readonly_index,
            no_cache=self.no_cache,
            scip_paths=self.scip_paths,
            clangd_paths=self.clangd_paths,
            compile_commands=self.compile_commands,
        )

    def orient(self, query: str) -> QueryResult:
        """Locate a target via 5-tier matching and render its card (or <= 8 candidates)."""
        if not query or not query.strip():
            raise QueryError("orient 需要提供目标或关键词")
        with self._open() as ctx:
            return orient_query(ctx, query)

    def zoom(self, node: str | None = None, level: int | None = None) -> QueryResult:
        """Browse the 5-level architecture map (L0-L4)."""
        if level is not None and level not in (0, 1, 2, 3, 4):
            raise QueryError(f"--level 必须是 0..4 之间的整数，收到：{level}")

        with self._open() as ctx:
            return self._zoom_in_ctx(ctx, node=node, level=level)

    def _zoom_in_ctx(
        self,
        ctx: IndexContext,
        *,
        node: str | None,
        level: int | None,
    ) -> QueryResult:
        nodes = load_all_nodes(ctx.conn)
        parents, levels = build_parent_map(ctx.conn)

        # L0 or default empty zoom
        if level == 0 or (level is None and not node):
            return render_l0(ctx)

        # L1 with no node -> all subsystems across all zones
        if level == 1 and not node:
            return render_l1(ctx, zone_id=None)

        if not node or not node.strip():
            raise QueryError(f"L{level} 视图需要指定目标节点")

        q = node.strip()

        # Check direct zone match for L1 or unspecified level
        zone_candidate = q if q.startswith("zone:") else f"zone:{q}"
        if level == 1 and zone_candidate in nodes and nodes[zone_candidate].kind == "zone":
            return render_l1(ctx, zone_id=zone_candidate)

        match_result = resolve_target(ctx.conn, ctx.config, q)

        # When level is None and q is an exact zone name with no exact (T1/T2) node match,
        # open L1 for that zone instead of falling back to prefix candidates.
        if (
            level is None
            and zone_candidate in nodes
            and nodes[zone_candidate].kind == "zone"
            and (not match_result.matches or match_result.tier > 2)
        ):
            return render_l1(ctx, zone_id=zone_candidate)

        if not match_result.matches:
            return render_not_found(ctx, q)
        if len(match_result.matches) > 1 or match_result.tier == 5:
            return render_candidates(ctx, match_result, command_hint="codekeel zoom")

        target = match_result.matches[0]
        if level is None:
            return render_node_card(ctx, target)

        if level == 1:
            zid = ancestor_at_level(target.id, 0, parents, levels)
            return render_l1(ctx, zone_id=zid)

        if level == 2:
            if target.kind == "subsystem":
                return render_l2(ctx, target.id)
            if levels.get(target.id, 0) >= 1:
                sid = ancestor_at_level(target.id, 1, parents, levels)
                if sid in nodes and nodes[sid].kind == "subsystem":
                    return render_l2(ctx, sid)
            raise QueryError(f"节点 {target.id} 无法展开为 L2 子系统卡片")

        if level == 3:
            if target.kind == "file":
                return render_l3(ctx, target.id)
            if target.path and target.path in nodes and nodes[target.path].kind == "file":
                return render_l3(ctx, target.path)
            raise QueryError(f"节点 {target.id} 不是文件或文件内符号，无法展示 L3 文件卡片")

        # level == 4
        if target.kind in ("function", "method", "class", "const", "type", "port", "http", "wsf_type", "wsf_script"):
            return render_l4(ctx, target.id)
        raise QueryError(f"节点 {target.id} 不是函数或类，无法展示 L4 卡片")

    def trace(
        self,
        node: str,
        *,
        direction: str = "both",
        depth: int = 2,
    ) -> QueryResult:
        """Trace incoming/outgoing call chains (depth 1..3) with cycle safety and blind spots."""
        if not node or not node.strip():
            raise QueryError("trace 需要指定目标节点")
        with self._open() as ctx:
            return trace_query(ctx, node, direction=direction, depth=depth)

    def impact(
        self,
        targets: Sequence[str] = (),
        *,
        base: str | None = None,
        head: str | None = None,
        depth: int = 2,
        include_cache_stats: bool = False,
    ) -> QueryResult:
        """Compute pre-edit impact scope, module boundaries, callers/callees, bridges, regression tests, and verification hints."""
        with self._open() as ctx:
            res = impact_query(ctx, targets=targets, base_rev=base, head_rev=head, depth=depth)
            if include_cache_stats and ctx.cache_stats is not None:
                res.data["cache_stats"] = ctx.cache_stats.to_dict()
            return res

    def notes_todo(
        self,
        *,
        subsystem: str | None = None,
        limit: int = 20,
    ) -> QueryResult:
        """List prioritized public symbols used across subsystems that lack a summary note."""
        with self._open() as ctx:
            return notes_todo_query(ctx, subsystem=subsystem, limit=limit)

    def check(
        self,
        *,
        since: str | None = None,
        base: str | None = None,
        head: str | None = None,
        fail_on: str | None = None,
        write_baseline: bool = False,
        update_lock: bool = False,
        stats: bool = False,
        compare_split: str | None = None,
        suggest_split: str | None = None,
        with_external_gates: bool = False,
        subsystem: str | None = None,
        include_cache_stats: bool = False,
    ) -> tuple[QueryResult, int]:
        """Run K1-K8 deterministic rules, planned:true pre-flight, baseline, lockfile, depth, min-cut split & external gates."""
        if base is not None:
            return run_baseline_diff(
                self.repo_root,
                base_rev=base,
                head_rev=head,
                scope="check",
                fail_on=fail_on or "new",
                config_path=self.config_path,
                db_path=self.db_path,
                readonly_index=self.readonly_index,
                no_cache=self.no_cache,
                with_external_gates=with_external_gates,
                scip_paths=self.scip_paths,
                clangd_paths=self.clangd_paths,
                compile_commands=self.compile_commands,
                subsystem=subsystem,
                include_cache_stats=include_cache_stats,
            )
        return run_check(
            self.repo_root,
            config_path=self.config_path,
            db_path=self.db_path,
            readonly_index=self.readonly_index,
            no_cache=self.no_cache,
            since=since,
            write_baseline_flag=write_baseline,
            update_lock_flag=update_lock,
            stats=stats,
            compare_split=compare_split,
            suggest_split=suggest_split,
            with_external_gates=with_external_gates,
            scip_paths=self.scip_paths,
            clangd_paths=self.clangd_paths,
            compile_commands=self.compile_commands,
            subsystem=subsystem,
            include_cache_stats=include_cache_stats,
        )

    def suggest_split(self, target: str) -> dict | None:
        """Compute a rustworkx Min-Cut / Connected-Components split suggestion for a file or subsystem."""
        with self._open() as ctx:
            suggestion = compute_split_suggestion(ctx.conn, ctx.config, ctx.repo_root, target)
            return suggestion.to_dict() if suggestion is not None else None

    def advise(
        self,
        *,
        subsystem: str | None = None,
        base: str | None = None,
        head: str | None = None,
        fail_on: str | None = None,
        include_cache_stats: bool = False,
    ) -> QueryResult:
        """按架构经典给出八条建议（A1–A8）；只提醒，不影响 check 的结果。"""
        if base is not None:
            result, _ = run_baseline_diff(
                self.repo_root,
                base_rev=base,
                head_rev=head,
                scope="advise",
                fail_on=fail_on or "none",
                config_path=self.config_path,
                db_path=self.db_path,
                readonly_index=self.readonly_index,
                no_cache=self.no_cache,
                scip_paths=self.scip_paths,
                clangd_paths=self.clangd_paths,
                compile_commands=self.compile_commands,
                subsystem=subsystem,
                include_cache_stats=include_cache_stats,
            )
            return result
        return run_advice(
            self.repo_root,
            config_path=self.config_path,
            db_path=self.db_path,
            readonly_index=self.readonly_index,
            no_cache=self.no_cache,
            subsystem=subsystem,
            include_cache_stats=include_cache_stats,
        )

    def diff(
        self,
        *,
        base: str,
        head: str | None = None,
        scope: str = "all",
        fail_on: str | None = None,
        with_external_gates: bool = False,
        subsystem: str | None = None,
        include_cache_stats: bool = False,
    ) -> tuple[QueryResult, int]:
        """Run native in-process baseline comparison against `base` with 4-way attribution."""
        return run_baseline_diff(
            self.repo_root,
            base_rev=base,
            head_rev=head,
            scope=scope,
            fail_on=fail_on,
            config_path=self.config_path,
            db_path=self.db_path,
            readonly_index=self.readonly_index,
            no_cache=self.no_cache,
            with_external_gates=with_external_gates,
            scip_paths=self.scip_paths,
            clangd_paths=self.clangd_paths,
            compile_commands=self.compile_commands,
            subsystem=subsystem,
            include_cache_stats=include_cache_stats,
        )

    def cache_status(self) -> QueryResult:
        """Return shared cross-worktree cache status, entry counts, disk usage, and latest hit/miss stats."""
        with SharedFactCache(self.repo_root, no_cache=self.no_cache) as cache:
            data = cache.get_status()
        lines = [
            f"共享缓存模式  {data['mode']}",
            f"缓存目录      {data['cache_dir'] or '无（内存或已禁用）'}",
            f"Git 公共目录  {data['git_common_dir'] or '非 Git 仓库'}",
            (
                f"缓存条目      单文件事实 {data['fact_entries']} 条"
                f" | 完整快照 {data['snapshot_entries']} 份"
                f" | 程序缓存 {data.get('program_entries', 0)} 份"
                f" | 占用 {data['total_bytes']} 字节"
            ),
        ]
        last = data.get("last_run")
        if isinstance(last, dict):
            snap_tag = " [整库快照命中]" if last.get("snapshot_hit") else ""
            lines.append(
                f"最近统计      命中 {last.get('hits', 0)}（跨工作树共享 {last.get('shared_hits', 0)}，本地 {last.get('local_hits', 0)}）"
                f" | 未命中 {last.get('misses', 0)} | 文件总数 {last.get('files_total', 0)}{snap_tag}"
            )
        return QueryResult(status="ok", level="cache", text="\n".join(lines), data=data)

    def cache_clean(self) -> QueryResult:
        """Clear shared cross-worktree cache entries and snapshot files safely."""
        with SharedFactCache(self.repo_root, no_cache=False) as cache:
            data = cache.clean()
        text = (
            f"已清理共享缓存（{data['cache_dir'] or '无目录'}）："
            f"移除单文件事实 {data['removed_fact_entries']} 条，"
            f"快照记录 {data['removed_snapshot_entries']} 条，"
            f"快照文件 {data['removed_snapshot_files']} 个，"
            f"程序缓存文件 {data.get('removed_program_files', 0)} 个，"
            f"释放 {data['freed_bytes']} 字节。"
        )
        return QueryResult(status="ok", level="cache", text=text, data=data)

    def lessons(
        self,
        *,
        action: str = "check",
        module: str | None = None,
    ) -> tuple[QueryResult, int]:
        """Validate or list modular `lessons.yaml` entries bound to `codekeel.yaml` subsystems."""
        cfg = load_config(self.repo_root, self.config_path)
        loaded = load_and_validate_lessons(self.repo_root, cfg)

        if action == "list":
            if module:
                sel = select_lessons_for_impact(
                    self.repo_root,
                    cfg,
                    affected_subsystems=[module],
                )
                items = list(sel.items)
                over_limit = list(sel.over_limit_modules)
            else:
                items = [e.to_dict() for e in loaded.lessons]
                over_limit = [
                    {
                        "module": mod,
                        "active_count": cnt,
                        "limit": 5,
                        "recommendation": f"模块 {mod} 活跃教训共 {cnt} 条（> 5 条），建议精简或转自动化门禁",
                    }
                    for mod, cnt in sorted(loaded.over_limit_modules.items())
                ]
            lines = [
                f"模块教训库  {loaded.source_path or 'lessons.yaml'}  "
                + ("（文件不存在，静默跳过）" if not loaded.exists else f"共 {len(items)} 条")
            ]
            for it in items:
                lines.append(
                    f"  [{it['id']}] modules={', '.join(it['modules'])}\n"
                    f"      现象：{it['symptom']}\n"
                    f"      禁令：{it['rule']}\n"
                    f"      验证：{it['verify']}"
                )
            for al in over_limit:
                lines.append(f"  [收敛提醒] {al['recommendation']}")
            data = {
                "status": "ok",
                "source_path": loaded.source_path,
                "exists": loaded.exists,
                "module_filter": module,
                "count": len(items),
                "lessons": items,
                "over_limit_modules": over_limit,
                "issues": [i.to_dict() for i in loaded.issues],
            }
            return QueryResult(status="ok", level="lessons", text="\n".join(lines), data=data), 0

        # action == "check"
        exit_code = 1 if loaded.has_errors else 0
        status = "fail" if exit_code else "ok"
        if not loaded.exists:
            text = f"lessons 校验通过：未发现 {loaded.source_path}（静默零报错）"
        else:
            err_cnt = sum(1 for i in loaded.issues if i.severity == "error")
            warn_cnt = sum(1 for i in loaded.issues if i.severity == "warning")
            lines = [
                (
                    f"lessons 校验{'失败' if exit_code else '通过'}  {loaded.source_path}："
                    f"有效条目 {len(loaded.lessons)} | 错误 {err_cnt} | 警告 {warn_cnt}"
                )
            ]
            for iss in loaded.issues:
                lines.append(f"  [{iss.severity} {iss.code}] {iss.lesson_id or iss.path} -> {iss.target}  {iss.message}")
            text = "\n".join(lines)
        data = {
            "status": status,
            "exit_code": exit_code,
            "source_path": loaded.source_path,
            "exists": loaded.exists,
            "valid_lessons_count": len(loaded.lessons),
            "counts_by_module": dict(loaded.counts_by_module),
            "over_limit_modules": dict(loaded.over_limit_modules),
            "issues": [i.to_dict() for i in loaded.issues],
        }
        return QueryResult(status=status, level="lessons", text=text, data=data), exit_code
