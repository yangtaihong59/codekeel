"""适配器注册表与工具选型：自带适配器、第三方入口点、文件后缀与 ToolRun 准备。"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path
from typing import Any, Protocol

from codekeel import config as cfg_mod
from codekeel.program.adapter import Adapter, ToolError
from codekeel.program.program import Program
from codekeel.program.runner import ToolRun

__all__ = [
    "BUILTIN",
    "ENTRY_POINT_GROUP",
    "OWN_ADAPTERS",
    "PreparedTool",
    "ToolRun",
    "UnknownToolError",
    "adapter_extensions",
    "available_tool_names",
    "external_extensions",
    "list_adapters",
    "load_adapter",
    "prepare_tools",
]


class PreparedTool(Protocol):
    """Public gateway handle exposed by `program.registry` for a prepared external tool run."""

    lang: str
    tool: str
    key: str
    files: tuple[str, ...]

    @property
    def failed(self) -> bool: ...

    def program(self) -> Program: ...

BUILTIN = "builtin"
ENTRY_POINT_GROUP = "codekeel.adapters"
OWN_ADAPTERS: dict[str, str] = {
    BUILTIN: "",
    "rust-analyzer": "codekeel.program.rust_analyzer:RustAnalyzerAdapter",
    "scip": "codekeel.program.scip_command:ScipCommandAdapter",
    "pyright": "codekeel.program.pyright:PyrightAdapter",
    "clang": "codekeel.program.clang:ClangAdapter",
}


class UnknownToolError(ToolError):
    """配置或命令请求了不存在的工具名。"""


def list_adapters() -> dict[str, str]:
    """返回全部已知适配器名 -> `module:Class`（自带优先，不导入实现模块）。"""
    found = {ep.name: ep.value for ep in metadata.entry_points(group=ENTRY_POINT_GROUP)}
    found.update(OWN_ADAPTERS)
    return found


def available_tool_names() -> tuple[str, ...]:
    return tuple(sorted(list_adapters()))


def _unknown_error(name: str, lang: str = "") -> UnknownToolError:
    scope = f"（语言 '{lang}'）" if lang else ""
    return UnknownToolError(f"未知工具 '{name}'{scope}；可用工具：{', '.join(available_tool_names())}")


def load_adapter(name: str, lang: str) -> Adapter:
    """按名称与语言延迟加载单个适配器类并实例化。"""
    norm_lang = lang.strip().lower()
    if not norm_lang:
        raise ToolError("语言名不能为空")
    if name == BUILTIN:
        raise ToolError(f"'{norm_lang}' 用的是龙骨自带的分析（builtin），不是外部工具，没有适配器可检查")
    if name in OWN_ADAPTERS:
        mod_path, _, attr = OWN_ADAPTERS[name].partition(":")
        try:
            loaded: Any = getattr(importlib.import_module(mod_path), attr)
        except (ImportError, AttributeError) as exc:
            raise ToolError(f"加载适配器 '{name}' 失败：{exc}") from exc
    else:
        eps = [ep for ep in metadata.entry_points(group=ENTRY_POINT_GROUP) if ep.name == name]
        if not eps:
            raise _unknown_error(name, norm_lang)
        unique = {ep.value: ep for ep in eps}
        if len(unique) > 1:
            raise ToolError(f"存在多个同名第三方适配器 '{name}'（{', '.join(sorted(unique))}）")
        try:
            loaded = next(iter(unique.values())).load()
        except Exception as exc:
            raise ToolError(f"加载第三方适配器 '{name}' 失败：{exc}") from exc

    if not isinstance(loaded, type):
        raise ToolError(f"适配器 '{name}' 的入口点必须指向适配器类，收到 {type(loaded).__name__}")
    fixed = getattr(loaded, "lang", "")
    is_single = isinstance(fixed, str) and bool(fixed.strip()) and fixed != "*"
    if is_single and fixed.lower() != norm_lang:
        raise ToolError(f"适配器 '{name}' 只支持语言 '{fixed}'，不能用于 '{norm_lang}'")
    try:
        adapter = loaded() if is_single else loaded(norm_lang)
    except Exception as exc:
        raise ToolError(f"适配器类 '{name}' 实例化失败：{exc}") from exc
    if any(not callable(getattr(adapter, m, None)) for m in ("version", "inputs", "analyze")):
        raise ToolError(f"适配器 '{name}' 缺少 version / inputs / analyze 方法")
    return adapter


def adapter_extensions(
    adapter: Adapter, *, lang: str, options: Mapping[str, Any] | None = None
) -> tuple[str, ...]:
    """确定要扫描的文件后缀：YAML 配置 > 适配器声明 > 龙骨内置表。"""
    norm_lang = lang.strip().lower()
    if options and options.get("extensions") is not None:
        raw: Any = options["extensions"]
    elif raw_ext := getattr(adapter, "extensions", None):
        raw = raw_ext
    elif norm_lang in cfg_mod.KNOWN_LANGUAGE_EXTENSIONS:
        return cfg_mod.KNOWN_LANGUAGE_EXTENSIONS[norm_lang]
    else:
        raise ToolError(f"语言 '{norm_lang}' 未声明文件后缀；请在 tools.{norm_lang}.extensions 中指定。")
    try:
        return cfg_mod.normalize_extensions(raw, f"tools.{norm_lang}.extensions")
    except (TypeError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


def external_extensions(config: cfg_mod.CodeKeelConfig) -> tuple[str, ...]:
    """配置里交给外部工具分析的全部文件后缀。"""
    return tuple(
        ext
        for lang, choice in config.tools.items()
        if choice.use != BUILTIN
        for ext in adapter_extensions(load_adapter(choice.use, lang), lang=lang, options=choice.options)
    )


def prepare_tools(repo_root: Path, config: cfg_mod.CodeKeelConfig, cache_dir: Path | None) -> list[ToolRun]:
    """校验配置的工具名，并为非 `builtin` 且仓内有源文件的语言准备 `ToolRun`。"""
    known = set(available_tool_names())
    for lang, choice in sorted(config.tools.items()):
        if choice.use not in known:
            raise _unknown_error(choice.use, lang)
    runs: list[ToolRun] = []
    for lang, choice in sorted(config.tools.items()):
        if choice.use == BUILTIN:
            continue
        adapter = load_adapter(choice.use, lang)
        exts = adapter_extensions(adapter, lang=lang, options=choice.options)
        if files := cfg_mod.discover_files_by_extensions(repo_root, exts, for_tool=True):
            runs.append(ToolRun(adapter, repo_root, files, choice.options, cache_dir))
    return runs
