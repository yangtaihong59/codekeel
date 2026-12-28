"""Command-line interface for CodeKeel (龙骨): orient, zoom, trace, notes, init, mcp."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from codekeel.config import (
    SCHEMA_V2,
    ConfigError,
    auto_partition_config,
    discover_source_files,
    parse_config_dict,
)
from codekeel.mcp_server import run_mcp_server
from codekeel.output import (
    OUTPUT_LIMIT,
    OutputLimitExceededError,
    emit_output,
    fit_json_to_budget,
    is_regular_file_stream,
)
from codekeel.program.adapter import ToolError
from codekeel.program.verify import check_adapter, render_report
from codekeel.repos import RepoLookupError, RepoRegistry, RepoSecurityError
from codekeel.serve import run_serve
from codekeel.service import CodeKeelQueryService
from codekeel.view import QueryError

EXIT_OK = 0
EXIT_CHECK_FAILED = 1
EXIT_ERROR = 2
EXIT_OUTPUT_LIMIT = 3


def _build_starter_yaml_dict(repo_root: Path) -> dict[str, Any]:
    """Generate a clean starter codekeel.v2 mapping inferred from the repository layout."""
    rel_paths = discover_source_files(repo_root, include_typescript=True)
    auto_cfg = auto_partition_config(repo_root, rel_paths)

    subsystems_dict: dict[str, dict[str, Any]] = {}
    for sub_id, sub in sorted(auto_cfg.subsystems.items()):
        subsystems_dict[sub_id] = {
            "layer": sub.layer,
            "role": sub.role or None,
            "paths": list(sub.paths),
            "claim": f"TODO: 描述 {sub_id} 的职责",
            "home": [],
        }

    starter: dict[str, Any] = {
        "schema": SCHEMA_V2,
        "thesis": "TODO: 用一句话写出本系统的核心边界与不变量。",
        "library_groups": {
            "web": ["fastapi", "starlette", "flask"],
            "db": ["sqlite3", "sqlalchemy"],
            "process": ["subprocess", "docker"],
            "network": ["httpx", "requests"],
        },
        "layers": {
            0: {"name": "contracts", "forbid": ["web", "db", "process", "network"]},
            1: {"name": "domain", "forbid": ["web", "db", "process", "network"]},
            2: {"name": "application", "forbid": ["web", "db", "process", "network"]},
            3: {"name": "adapters", "forbid": ["web"]},
            4: {"name": "interfaces", "forbid": []},
        },
        "objects": {},
        "subsystems": subsystems_dict,
        "flows": {},
    }
    # Self-validate against the v2 schema parser before writing.
    parse_config_dict(starter)
    return starter


def _run_init(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).resolve()
    if not repo_root.exists() or not repo_root.is_dir():
        raise QueryError(f"仓库路径不存在或不是目录：{repo_root}")

    if args.output:
        target = Path(args.output)
        if not target.is_absolute():
            target = repo_root / target
    else:
        target = repo_root / "codekeel.yaml"

    if target.exists() and not args.force:
        raise QueryError(f"{target} 已存在；如需覆盖请传入 --force")

    starter = _build_starter_yaml_dict(repo_root)
    header_comment = (
        "# CodeKeel v2 架构意图配置（由 `codekeel init` 生成，请按需人工审定修改）\n"
        "# 说明：只写人的意图；调用数量、导出列表与哈希由工具自动提取。\n"
    )
    rendered_yaml = header_comment + yaml.safe_dump(
        starter,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered_yaml, encoding="utf-8")

    payload = {
        "ok": True,
        "path": str(target),
        "schema": SCHEMA_V2,
        "subsystems_count": len(starter["subsystems"]),
        "written": True,
    }
    if args.json:
        emit_output(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        emit_output(
            f"已生成 {target}（共 {len(starter['subsystems'])} 个待审定子系统）。\n"
            "下一步  编辑 codekeel.yaml 填写 thesis / claim / layer / role，然后运行 codekeel zoom --level 0"
        )
    return EXIT_OK


def _add_common_options(parser: argparse.ArgumentParser, *, is_subparser: bool) -> None:
    str_default = argparse.SUPPRESS if is_subparser else None
    bool_default = argparse.SUPPRESS if is_subparser else False
    parser.add_argument(
        "--repo",
        default=str_default if is_subparser else ".",
        help="目标仓库根目录（默认当前目录）",
    )
    parser.add_argument(
        "--config",
        default=str_default,
        help="可选 codekeel.yaml 路径",
    )
    parser.add_argument(
        "--db-path",
        dest="db_path",
        default=str_default,
        help="可选 SQLite 索引文件路径（支持只读仓库外置索引）",
    )
    parser.add_argument(
        "--readonly-index",
        dest="readonly_index",
        action="store_true",
        default=bool_default,
        help="不自动写入或重建索引，仅以只读方式查询现有 index.db",
    )
    parser.add_argument(
        "--no-cache",
        dest="no_cache",
        action="store_true",
        default=bool_default,
        help="跳过本地与跨工作树共享缓存，强制全量重新解析与建图",
    )
    parser.add_argument(
        "--cache-stats",
        dest="cache_stats",
        action="store_true",
        default=bool_default,
        help="输出本次扫描的缓存命中数、未命中数与缓存目录统计",
    )
    parser.add_argument(
        "--scip",
        dest="scip",
        action="append",
        default=argparse.SUPPRESS if is_subparser else [],
        help="可选挂载 SCIP 编译器级索引文件（.scip 或 .scip.json，可多次传入）",
    )
    parser.add_argument(
        "--compile-commands",
        dest="compile_commands",
        default=str_default,
        help="可选 C/C++ compile_commands.json 所在目录或路径（发现配套 clangd/SCIP 索引）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=bool_default,
        help="以结构化 JSON 输出",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codekeel",
        description="CodeKeel (龙骨)：五层代码地图、定位、调用链追踪与 MCP 服务",
    )
    _add_common_options(parser, is_subparser=False)

    subparsers = parser.add_subparsers(dest="command", required=True)

    # orient
    p_orient = subparsers.add_parser("orient", help="定位目标，输出卡片、连接与影响面")
    _add_common_options(p_orient, is_subparser=True)
    p_orient.add_argument("query", nargs="+", help="函数 ID、函数名、路径、路径:行号、子系统名、概念或关键词")

    # zoom
    p_zoom = subparsers.add_parser("zoom", help="逐级浏览 L0-L4 架构地图")
    _add_common_options(p_zoom, is_subparser=True)
    p_zoom.add_argument("node", nargs="?", default=None, help="可选目标节点（大区、子系统、文件或符号）")
    p_zoom.add_argument("--level", type=int, choices=[0, 1, 2, 3, 4], default=None, help="目标层级 0..4")

    # trace
    p_trace = subparsers.add_parser("trace", help="展开入向/出向调用链（支持深度 1..3）")
    _add_common_options(p_trace, is_subparser=True)
    p_trace.add_argument("node", help="目标函数、方法或类")
    p_trace.add_argument("--in", dest="trace_in", action="store_true", help="追踪调用方（入向）")
    p_trace.add_argument("--out", dest="trace_out", action="store_true", help="追踪被调方（出向）")
    p_trace.add_argument("--depth", type=int, default=2, help="追踪深度 1..3（默认 2）")

    # impact
    p_impact = subparsers.add_parser(
        "impact",
        help="修改前影响面查询：所属模块边界、直接与传递上下游调用方、跨语言桥接、必跑回归测试与专项核验提示",
    )
    _add_common_options(p_impact, is_subparser=True)
    p_impact.add_argument(
        "targets",
        nargs="*",
        help="一个或多个目标文件、子系统 ID、函数/类 ID 或名称（与 --base 可二选一或联用）",
    )
    p_impact.add_argument("--base", default=None, help="对比指定 Git 基线的全部变更文件并聚合计算影响范围")
    p_impact.add_argument("--head", default=None, help="可选与 --base 配合的目标 Git 提交（默认当前工作区）")
    p_impact.add_argument("--depth", type=int, default=2, help="传递上下游追踪深度 1..3（默认 2）")

    # check
    p_check = subparsers.add_parser("check", help="运行 K1-K8 规则、待建预检、基线与公开接口指纹检查")
    _add_common_options(p_check, is_subparser=True)
    p_check.add_argument("--since", default=None, help="与指定 git 提交对比，提示函数体已改而备注未更新的函数")
    p_check.add_argument(
        "--write-baseline",
        "--update-baseline",
        dest="write_baseline",
        action="store_true",
        help="按当前结果重写 .codekeel/baseline.json：记入现有 K5-K8 错误，移除已修复的条目；不带此参数时基线只读",
    )
    p_check.add_argument(
        "--update-lock",
        dest="update_lock",
        action="store_true",
        help="生成或更新 .codekeel/lock.json（按 ID 排序、每公开符号一行）",
    )
    p_check.add_argument("--stats", action="store_true", help="输出各子系统的 3 项模块深度事实（接口负担/透传率/使用面）")
    p_check.add_argument(
        "--compare-split",
        dest="compare_split",
        default=None,
        help="与指定 git 提交对比拆分前后的接口负担、透传率与跨文件连接（第 8.4 节）",
    )
    p_check.add_argument(
        "--suggest-split",
        dest="suggest_split",
        default=None,
        help="使用 rustworkx 最小割 / 连通分量为指定大文件或子系统生成高内聚拆分方案",
    )
    p_check.add_argument(
        "--with-external-gates",
        dest="with_external_gates",
        action="store_true",
        help="同时运行已配置/检测到的外部单语言边界门禁（Tach / dependency-cruiser）并合并报告",
    )
    p_check.add_argument("--subsystem", default=None, help="与 --stats / --compare-split / --base 配合筛选单个子系统")
    p_check.add_argument("--base", default=None, help="原生对比指定 Git 基线（如 dev/main），输出四分类归因")
    p_check.add_argument("--head", default=None, help="可选对比目标 Git 提交（默认当前工作区）")
    p_check.add_argument(
        "--fail-on",
        dest="fail_on",
        choices=["new", "new-errors", "all", "none"],
        default=None,
        help="与 --base 配合的退出码策略（默认 new：仅对本次改动直接引入的 new 错误阻断）",
    )

    # advise
    p_advise = subparsers.add_parser(
        "advise", help="按架构经典给出建议（A1–A8，含防耦合下界与反过度抽象上界）；只提醒，不算失败"
    )
    _add_common_options(p_advise, is_subparser=True)
    p_advise.add_argument("--subsystem", default=None, help="只看涉及该子系统的建议")
    p_advise.add_argument("--base", default=None, help="原生对比指定 Git 基线，将建议归因为 new/window_shift/inherited/resolved")
    p_advise.add_argument("--head", default=None, help="可选对比目标 Git 提交（默认当前工作区）")
    p_advise.add_argument(
        "--fail-on",
        dest="fail_on",
        choices=["new", "all", "none"],
        default=None,
        help="与 --base 配合的退出码策略（默认 none；传入 new 时仅对 new 建议返回非零）",
    )

    # diff
    p_diff = subparsers.add_parser(
        "diff",
        help="原生对比当前工作区/提交与 Git 基线的门禁违规与架构建议（四分类：new/window_shift/inherited/resolved）",
    )
    _add_common_options(p_diff, is_subparser=True)
    p_diff.add_argument("--base", required=True, help="基线 Git 引用（分支名、标签或提交 SHA，如 dev/main）")
    p_diff.add_argument("--head", default=None, help="可选目标 Git 提交（默认当前工作区）")
    p_diff.add_argument(
        "--scope",
        choices=["all", "check", "advise"],
        default="all",
        help="对比范围：all（门禁+建议，默认）、check、advise",
    )
    p_diff.add_argument(
        "--fail-on",
        dest="fail_on",
        choices=["new", "new-errors", "all", "none"],
        default=None,
        help="门禁退出码策略：new（新增门禁或新增建议阻断）、new-errors（仅新增门禁错误阻断）、all、none",
    )
    p_diff.add_argument(
        "--with-external-gates",
        dest="with_external_gates",
        action="store_true",
        help="同时对比外部单语言边界门禁（Tach / dependency-cruiser）",
    )
    p_diff.add_argument("--subsystem", default=None, help="仅筛选涉及指定子系统的差异项")

    # notes
    p_notes = subparsers.add_parser("notes", help="查看缺备注优先清单与备注诊断")
    _add_common_options(p_notes, is_subparser=True)
    p_notes.add_argument("--todo", action="store_true", help="按跨子系统调用方数量列出待补备注的公开符号")
    p_notes.add_argument("--subsystem", default=None, help="仅筛选指定子系统")
    p_notes.add_argument("--limit", type=int, default=20, help="最多显示条目数（默认 20）")

    # cache
    p_cache = subparsers.add_parser("cache", help="查看或清理跨工作树共享增量分析缓存")
    _add_common_options(p_cache, is_subparser=True)
    p_cache.add_argument(
        "cache_action",
        choices=["status", "stats", "clean"],
        nargs="?",
        default="status",
        help="缓存操作：status/stats 查看状态与统计，clean 清理共享缓存",
    )

    # lessons
    p_lessons = subparsers.add_parser("lessons", help="校验或按模块查看 lessons.yaml 模块化踩坑教训库")
    _add_common_options(p_lessons, is_subparser=True)
    p_lessons.add_argument(
        "lessons_action",
        choices=["check", "list"],
        nargs="?",
        default="check",
        help="操作：check 校验字段与模块绑定（默认），list 列出教训",
    )
    p_lessons.add_argument("--module", default=None, help="与 list 配合按模块 ID（含前缀）筛选教训")

    # init
    p_init = subparsers.add_parser("init", help="根据目录结构生成待人工审定的 codekeel.yaml")
    _add_common_options(p_init, is_subparser=True)
    p_init.add_argument("--force", action="store_true", help="覆盖已存在的 codekeel.yaml")
    p_init.add_argument("--output", default=None, help="自定义输出路径（默认 <repo>/codekeel.yaml）")

    # serve
    p_serve = subparsers.add_parser("serve", help="启动只读 HTTP 双视图服务（可折叠树 + 分层连接导图）")
    _add_common_options(p_serve, is_subparser=True)
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=8799, help="监听端口（默认 8799）")
    p_serve.add_argument("--repos-config", dest="repos_config", default=None, help="可选多仓库 TOML 配置文件")

    # install-marglot-assets
    p_assets = subparsers.add_parser("install-marglot-assets", help="部署前端脚本与样式到 Marglot 的 static/ 目录")
    _add_common_options(p_assets, is_subparser=True)
    p_assets.add_argument("--marglot-root", dest="marglot_root", required=True, help="Marglot 仓库根目录")

    # mcp
    p_mcp = subparsers.add_parser("mcp", help="启动 stdio JSON-RPC 2.0 MCP 服务")
    _add_common_options(p_mcp, is_subparser=True)

    # adapter-check
    p_adapter = subparsers.add_parser("adapter-check", help="运行指定语言的适配器并按契约校验其 Program 输出")
    _add_common_options(p_adapter, is_subparser=True)
    p_adapter.add_argument("lang", help="目标语言名称（如 rust、python、go 或第三方适配器语言）")

    return parser


def _make_service(args: argparse.Namespace) -> CodeKeelQueryService:
    return CodeKeelQueryService(
        args.repo,
        config_path=args.config,
        db_path=args.db_path,
        readonly_index=bool(args.readonly_index),
        no_cache=bool(getattr(args, "no_cache", False)),
        scip_paths=tuple(getattr(args, "scip", ()) or ()),
        compile_commands=getattr(args, "compile_commands", None),
    )


def _format_cache_stats_line(stats: dict[str, Any]) -> str:
    snap_tag = " [整库快照命中]" if stats.get("snapshot_hit") else ""
    return (
        f"缓存统计  mode={stats.get('mode')} | hits={stats.get('hits', 0)}"
        f" (shared={stats.get('shared_hits', 0)}, local={stats.get('local_hits', 0)})"
        f" | misses={stats.get('misses', 0)} | total={stats.get('files_total', 0)}"
        f" | dir={stats.get('cache_dir') or 'none'}{snap_tag}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_ERROR

    try:
        if args.command == "init":
            return _run_init(args)

        if args.command == "install-marglot-assets":
            from codekeel.marglot_plugin import install_marglot_assets

            written = install_marglot_assets(args.marglot_root)
            payload = {"ok": True, "written": [str(p) for p in written]}
            if args.json:
                emit_output(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                emit_output("已部署 Marglot 前端资源：\n" + "\n".join(f"  {p}" for p in written))
            return EXIT_OK

        if args.command == "serve":
            if args.repos_config:
                registry = RepoRegistry.from_toml(Path(args.repos_config))
            else:
                repo_path = Path(args.repo).resolve()
                raw_name = repo_path.name.lower().replace("_", "-")
                safe_name = "".join(ch for ch in raw_name if ch.isalnum() or ch == "-").strip("-")
                if not safe_name or not safe_name[0].isalpha():
                    safe_name = "repo"
                safe_name = safe_name[:40]
                registry = RepoRegistry.from_single_dir(
                    repo_path,
                    name=safe_name,
                    config_path=args.config,
                    db_path=args.db_path,
                    readonly=bool(args.readonly_index),
                )
            run_serve(registry, host=args.host, port=args.port)
            return EXIT_OK

        if args.command == "mcp":
            run_mcp_server(
                repo_root=args.repo,
                config_path=args.config,
                db_path=args.db_path,
                readonly_index=bool(args.readonly_index),
            )
            return EXIT_OK

        if args.command == "adapter-check":
            report = check_adapter(args.repo, args.lang, config_path=args.config)
            if args.json:
                emit_output(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                emit_output(render_report(report))
            return EXIT_OK if report.ok else EXIT_CHECK_FAILED

        service = _make_service(args)
        if args.command == "orient":
            query_str = " ".join(args.query).strip()
            result = service.orient(query_str)
        elif args.command == "zoom":
            result = service.zoom(node=args.node, level=args.level)
        elif args.command == "trace":
            if args.trace_in and not args.trace_out:
                direction = "in"
            elif args.trace_out and not args.trace_in:
                direction = "out"
            else:
                direction = "both"
            result = service.trace(args.node, direction=direction, depth=args.depth)
        elif args.command == "impact":
            show_cache_stats = bool(getattr(args, "cache_stats", False))
            result = service.impact(
                targets=tuple(args.targets or ()),
                base=args.base,
                head=args.head,
                depth=args.depth,
                include_cache_stats=show_cache_stats,
            )
            if not args.json and show_cache_stats and isinstance(result.data.get("cache_stats"), dict):
                sys.stderr.write(_format_cache_stats_line(result.data["cache_stats"]) + "\n")
        elif args.command == "check":
            show_cache_stats = bool(getattr(args, "cache_stats", False))
            result, exit_code = service.check(
                since=args.since,
                base=args.base,
                head=args.head,
                fail_on=args.fail_on,
                write_baseline=bool(args.write_baseline),
                update_lock=bool(args.update_lock),
                stats=bool(args.stats),
                compare_split=args.compare_split,
                suggest_split=args.suggest_split,
                with_external_gates=bool(args.with_external_gates),
                subsystem=args.subsystem,
                include_cache_stats=show_cache_stats,
            )
            if args.json:
                emit_output(json.dumps(result.data, ensure_ascii=False, indent=2))
            else:
                emit_output(result.text)
                if show_cache_stats and isinstance(result.data.get("cache_stats"), dict):
                    sys.stderr.write(_format_cache_stats_line(result.data["cache_stats"]) + "\n")
            return exit_code
        elif args.command == "advise":
            show_cache_stats = bool(getattr(args, "cache_stats", False))
            if args.base is not None:
                result, exit_code = service.diff(
                    base=args.base,
                    head=args.head,
                    scope="advise",
                    fail_on=args.fail_on or "none",
                    subsystem=args.subsystem,
                    include_cache_stats=show_cache_stats,
                )
                if args.json:
                    emit_output(json.dumps(result.data, ensure_ascii=False, indent=2))
                else:
                    emit_output(result.text)
                    if show_cache_stats and isinstance(result.data.get("cache_stats"), dict):
                        sys.stderr.write(_format_cache_stats_line(result.data["cache_stats"]) + "\n")
                return exit_code
            result = service.advise(
                subsystem=args.subsystem,
                include_cache_stats=show_cache_stats,
            )
            if not args.json and show_cache_stats and isinstance(result.data.get("cache_stats"), dict):
                sys.stderr.write(_format_cache_stats_line(result.data["cache_stats"]) + "\n")
        elif args.command == "diff":
            show_cache_stats = bool(getattr(args, "cache_stats", False))
            result, exit_code = service.diff(
                base=args.base,
                head=args.head,
                scope=args.scope,
                fail_on=args.fail_on,
                with_external_gates=bool(args.with_external_gates),
                subsystem=args.subsystem,
                include_cache_stats=show_cache_stats,
            )
            if args.json:
                payload_data = (
                    result.data
                    if is_regular_file_stream()
                    else fit_json_to_budget(result.data, OUTPUT_LIMIT - 256)
                )
                emit_output(json.dumps(payload_data, ensure_ascii=False, indent=2))
            else:
                emit_output(result.text)
                if show_cache_stats and isinstance(result.data.get("cache_stats"), dict):
                    sys.stderr.write(_format_cache_stats_line(result.data["cache_stats"]) + "\n")
            return exit_code
        elif args.command == "cache":
            if args.cache_action == "clean":
                result = service.cache_clean()
            else:
                result = service.cache_status()
        elif args.command == "lessons":
            result, exit_code = service.lessons(action=args.lessons_action, module=args.module)
            if args.json:
                emit_output(json.dumps(result.data, ensure_ascii=False, indent=2))
            else:
                emit_output(result.text)
            return exit_code
        elif args.command == "notes":
            if not args.todo:
                raise QueryError("notes 当前需要传入 --todo（例如 `codekeel notes --todo`）")
            result = service.notes_todo(subsystem=args.subsystem, limit=args.limit)
        else:
            raise QueryError(f"未知命令：{args.command}")

        if args.json:
            payload_data = result.data
            if args.command in ("impact", "diff") and not is_regular_file_stream():
                payload_data = fit_json_to_budget(payload_data, OUTPUT_LIMIT - 256)
            emit_output(json.dumps(payload_data, ensure_ascii=False, indent=2))
        else:
            emit_output(result.text)
        return EXIT_OK

    except OutputLimitExceededError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return EXIT_OUTPUT_LIMIT
    except (
        QueryError,
        ConfigError,
        ToolError,
        RepoSecurityError,
        RepoLookupError,
        FileNotFoundError,
        OSError,
        ValueError,
    ) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
