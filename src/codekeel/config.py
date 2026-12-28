"""Configuration loader for codekeel.yaml (codekeel.v2) and auto-partition fallback."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SCHEMA_V2 = "codekeel.v2"

VALID_ROLES: frozenset[str] = frozenset(
    {
        "契约",
        "端口",
        "领域",
        "用例",
        "适配",
        "存储",
        "查询",
        "接口",
        "组合根",
        "工具",
    }
)

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".codekeel",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        "build",
        "dist",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)


class ConfigError(ValueError):
    """Raised when codekeel.yaml is malformed or violates schema constraints."""


def normalize_rel_path(path: str) -> str:
    """Normalize a repository-relative path to POSIX format without leading './' or trailing '/'."""
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    return cleaned


@dataclass(frozen=True)
class LayerConfig:
    number: int
    name: str
    forbid: tuple[str, ...] = ()


@dataclass(frozen=True)
class ObjectConfig:
    name: str
    kind: str
    owner: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class SubsystemConfig:
    id: str
    zone: str
    layer: int | None  # None：未指定，K5 层级规则不适用
    role: str  # 空字符串：未指定，K6 等按角色判断的规则不适用
    paths: tuple[str, ...]
    claim: str = ""
    home: tuple[str, ...] = ()
    may_use: tuple[str, ...] | None = None
    planned: bool = False
    implements: tuple[str, ...] = ()
    wired_by: str | None = None
    planned_uses: tuple[str, ...] = ()
    planned_symbols: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    verify_hints: tuple[str, ...] = ()

    @property
    def position_label(self) -> str:
        """给人看的“角色，层号”；没有声明过的部分写明未指定，不用默认值冒充事实。"""
        return format_position(self.role, self.layer)


@dataclass(frozen=True)
class TestMappingConfig:
    """Optional `test_mappings:` entry binding path/module patterns to regression test paths or commands."""

    match: tuple[str, ...]
    tests: tuple[str, ...] = ()
    command: str = ""


@dataclass(frozen=True)
class VerificationRuleConfig:
    """Optional `verification_rules:` entry declaring module/path-specific verification checklists."""

    id: str
    match: tuple[str, ...]
    title: str
    checks: tuple[str, ...] = ()


def format_position(role: str, layer: int | None) -> str:
    """统一生成“存储，第 3 层”“工具，层未指定”“角色与层未指定”。"""
    if layer is None:
        return f"{role}，层未指定" if role else "角色与层未指定"
    return f"{role or '角色未指定'}，第 {layer} 层"


@dataclass(frozen=True)
class FlowConfig:
    id: str
    title: str
    steps: tuple[str, ...]


ADVICE_RULES: tuple[str, ...] = ("A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8")


@dataclass(frozen=True)
class AdaptersConfig:
    """Optional `adapters:` stanza mounting external open-source indexers and boundary linters."""

    scip: tuple[str, ...] = ()
    clangd: tuple[str, ...] = ()
    compile_commands: str | None = None
    tach: bool = False
    tach_config: str | None = None
    dependency_cruiser: bool = False
    dependency_cruiser_config: str | None = None


@dataclass(frozen=True)
class AcceptedAdvice:
    """看过后决定不改的一条架构建议；`about` 与 `codekeel advise` 列出的对象一致，次序不限。"""

    rule: str
    about: tuple[str, ...]
    why: str

    def to_dict(self) -> dict[str, Any]:
        return {"rule": self.rule, "about": list(self.about), "why": self.why}


@dataclass(frozen=True)
class ToolConfig:
    """`codekeel.yaml` 里一种语言选用的分析工具及附加设置。"""

    use: str
    options: dict[str, Any] = field(default_factory=dict)


DEFAULT_TOOL_NAMES: dict[str, str] = {
    "rust": "rust-analyzer",
    "python": "builtin",
    "cpp": "builtin",
    "typescript": "builtin",
}


def default_tools() -> dict[str, ToolConfig]:
    """未写 `tools:` 段时的默认工具映射。"""
    return {lang: ToolConfig(use=tool) for lang, tool in DEFAULT_TOOL_NAMES.items()}


@dataclass(frozen=True)
class CodeKeelConfig:
    schema: str = SCHEMA_V2
    thesis: str = ""
    library_groups: dict[str, tuple[str, ...]] = field(default_factory=dict)
    layers: dict[int, LayerConfig] = field(default_factory=dict)
    objects: dict[str, ObjectConfig] = field(default_factory=dict)
    subsystems: dict[str, SubsystemConfig] = field(default_factory=dict)
    flows: dict[str, FlowConfig] = field(default_factory=dict)
    accepted_advice: tuple[AcceptedAdvice, ...] = ()
    http_clients: tuple[str, ...] = ()
    openapi: str | None = None
    wsf_bridge: bool | None = None
    adapters: AdaptersConfig = field(default_factory=AdaptersConfig)
    tools: dict[str, ToolConfig] = field(default_factory=default_tools)
    test_mappings: tuple[TestMappingConfig, ...] = ()
    verification_rules: tuple[VerificationRuleConfig, ...] = ()
    lessons_path: str | None = None
    auto_partitioned: bool = False
    config_sha: str = ""
    config_path: str | None = None

    def zones(self) -> tuple[str, ...]:
        """Return sorted unique zone names across all subsystems."""
        return tuple(sorted({sub.zone for sub in self.subsystems.values()}))

    def path_to_subsystem(self, rel_path: str) -> str | None:
        """Map a repo-relative file path to its subsystem via longest matching path prefix."""
        norm = normalize_rel_path(rel_path)
        best_match: tuple[int, str] | None = None
        for sub_id, sub in self.subsystems.items():
            for prefix in sub.paths:
                if not prefix:
                    continue
                if norm == prefix or norm.startswith(prefix + "/"):
                    candidate = (len(prefix), sub_id)
                    if best_match is None or (
                        candidate[0] > best_match[0]
                        or (candidate[0] == best_match[0] and candidate[1] < best_match[1])
                    ):
                        best_match = candidate
        return best_match[1] if best_match is not None else None


def _as_str_tuple(raw: Any, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ConfigError(f"Field '{field_name}' must be a list of strings")
    return tuple(raw)


def _zone_from_subsystem_id(sub_id: str) -> str:
    return sub_id.split(".", 1)[0] if "." in sub_id else sub_id


def _parse_adapters(raw: Any) -> AdaptersConfig:
    if raw is None:
        return AdaptersConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'adapters' must be a mapping")

    def _path_tuple(val: Any, name: str) -> tuple[str, ...]:
        if val is None:
            return ()
        if isinstance(val, str):
            norm = normalize_rel_path(val)
            return (norm,) if norm else ()
        if isinstance(val, list) and all(isinstance(x, str) for x in val):
            return tuple(n for x in val if (n := normalize_rel_path(x)))
        raise ConfigError(f"Field '{name}' must be a path string or list of path strings")

    scip = _path_tuple(raw.get("scip"), "adapters.scip")
    clangd = _path_tuple(raw.get("clangd"), "adapters.clangd")
    cc_raw = raw.get("compile_commands")
    compile_commands = normalize_rel_path(str(cc_raw)) if isinstance(cc_raw, str) and cc_raw.strip() else None

    tach_raw = raw.get("tach")
    tach = bool(tach_raw) if tach_raw is not None else False
    tach_config = normalize_rel_path(tach_raw) if isinstance(tach_raw, str) and tach_raw.strip() else None

    dc_raw = raw.get("dependency_cruiser")
    dependency_cruiser = bool(dc_raw) if dc_raw is not None else False
    dependency_cruiser_config = normalize_rel_path(dc_raw) if isinstance(dc_raw, str) and dc_raw.strip() else None

    return AdaptersConfig(
        scip=scip,
        clangd=clangd,
        compile_commands=compile_commands,
        tach=tach,
        tach_config=tach_config,
        dependency_cruiser=dependency_cruiser,
        dependency_cruiser_config=dependency_cruiser_config,
    )


def normalize_extensions(raw: Any, field_name: str = "extensions") -> tuple[str, ...]:
    """校验并规范化文件后缀列表，统一补齐前导点号。"""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise TypeError(f"字段 '{field_name}' 必须是非空字符串列表")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise TypeError(f"字段 '{field_name}' 中的后缀必须是字符串，收到 {item!r}")
        cleaned = item.strip()
        if not cleaned or cleaned == "." or "/" in cleaned or "\\" in cleaned:
            raise ValueError(f"字段 '{field_name}' 包含非法后缀 {item!r}")
        if not cleaned.startswith("."):
            cleaned = "." + cleaned
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    if not normalized:
        raise ValueError(f"字段 '{field_name}' 不能为空列表")
    return tuple(normalized)


def _parse_tools(raw: Any) -> dict[str, ToolConfig]:
    """解析 `tools:` 段并在默认映射上覆盖；工具名存在性留到选型阶段校验以保持底层无反向依赖。"""
    tools = default_tools()
    if raw is None:
        return tools
    if not isinstance(raw, dict):
        raise ConfigError("'tools' must be a mapping")

    for raw_lang, spec in raw.items():
        if not isinstance(raw_lang, str) or not raw_lang.strip():
            raise ConfigError(f"Tool language key must be a non-empty string, got {raw_lang!r}")
        lang = raw_lang.strip().lower()
        if any(bad in lang for bad in ("/", "\\", "..")) or any(ch.isspace() for ch in lang):
            raise ConfigError(f"Tool language key contains invalid characters: {raw_lang!r}")

        if isinstance(spec, str):
            use = spec.strip()
            if not use:
                raise ConfigError(f"tools.{lang} must be a non-empty tool name")
            options: dict[str, Any] = {}
        elif isinstance(spec, dict):
            raw_use = spec.get("use")
            if not isinstance(raw_use, str) or not raw_use.strip():
                raise ConfigError(f"tools.{lang} mapping must define a non-empty 'use' tool name")
            use = raw_use.strip()
            options = {str(k): v for k, v in spec.items() if k != "use"}
            if "extensions" in options and options["extensions"] is not None:
                try:
                    options["extensions"] = list(
                        normalize_extensions(options["extensions"], f"tools.{lang}.extensions")
                    )
                except (TypeError, ValueError) as exc:
                    raise ConfigError(str(exc)) from exc
        else:
            raise ConfigError(
                f"tools.{lang} must be a tool name string or a mapping with 'use', got {type(spec).__name__}"
            )

        tools[lang] = ToolConfig(use=use, options=options)

    return tools


def _parse_test_mappings(raw: Any) -> tuple[TestMappingConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ConfigError("'test_mappings' must be a list of mappings")
    out: list[TestMappingConfig] = []
    for idx, item in enumerate(raw):
        where = f"test_mappings[{idx}]"
        raw_match = item.get("match")
        if isinstance(raw_match, str):
            match_tuple = (raw_match.strip(),) if raw_match.strip() else ()
        else:
            match_tuple = _as_str_tuple(raw_match, f"{where}.match")
        tests_tuple = tuple(
            n for p in _as_str_tuple(item.get("tests"), f"{where}.tests") if (n := normalize_rel_path(p))
        )
        command = str(item.get("command") or "").strip()
        if not match_tuple or (not tests_tuple and not command):
            raise ConfigError(f"{where} must define non-empty 'match' and at least one of 'tests' or 'command'")
        out.append(TestMappingConfig(match=match_tuple, tests=tests_tuple, command=command))
    return tuple(out)


def _parse_verification_rules(raw: Any) -> tuple[VerificationRuleConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ConfigError("'verification_rules' must be a list of mappings")
    out: list[VerificationRuleConfig] = []
    for idx, item in enumerate(raw):
        where = f"verification_rules[{idx}]"
        rid = str(item.get("id") or f"custom_verify_{idx + 1}").strip()
        title = str(item.get("title") or "").strip()
        raw_match = item.get("match")
        if isinstance(raw_match, str):
            match_tuple = (raw_match.strip(),) if raw_match.strip() else ()
        else:
            match_tuple = _as_str_tuple(raw_match, f"{where}.match")
        checks = _as_str_tuple(item.get("checks"), f"{where}.checks")
        if not match_tuple or not title or not checks:
            raise ConfigError(f"{where} must define non-empty 'match', 'title', and 'checks'")
        out.append(VerificationRuleConfig(id=rid, match=match_tuple, title=title, checks=checks))
    return tuple(out)


def _parse_accepted_advice(raw: Any) -> tuple[AcceptedAdvice, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ConfigError("'accepted_advice' must be a list of mappings")
    accepted: list[AcceptedAdvice] = []
    for number, item in enumerate(raw):
        where = f"accepted_advice[{number}]"
        about = tuple(sorted(_as_str_tuple(item.get("about"), f"{where}.about")))
        why = str(item.get("why") or "").strip()
        if item.get("rule") not in ADVICE_RULES:
            raise ConfigError(f"{where}.rule must be one of {list(ADVICE_RULES)}, got {item.get('rule')!r}")
        # 没有理由的接受，以后没人知道当时为什么不改，也就没法重新判断。
        if not about or not why:
            raise ConfigError(f"{where} must define a non-empty 'about' list and 'why'")
        accepted.append(AcceptedAdvice(str(item["rule"]), about, why))
    return tuple(accepted)


def parse_config_dict(
    data: dict[str, Any],
    *,
    config_sha: str = "",
    config_path: str | None = None,
) -> CodeKeelConfig:
    """Validate and construct a CodeKeelConfig from a parsed YAML mapping."""
    if not isinstance(data, dict):
        raise ConfigError("codekeel.yaml root must be a YAML mapping")

    schema = data.get("schema")
    if schema != SCHEMA_V2:
        raise ConfigError(f"Unsupported or missing schema: {schema!r}; expected {SCHEMA_V2!r}")

    thesis = str(data.get("thesis") or "")

    raw_groups = data.get("library_groups") or {}
    if not isinstance(raw_groups, dict):
        raise ConfigError("'library_groups' must be a mapping")
    library_groups: dict[str, tuple[str, ...]] = {
        str(group): _as_str_tuple(libs, f"library_groups.{group}")
        for group, libs in raw_groups.items()
    }

    raw_layers = data.get("layers") or {}
    if not isinstance(raw_layers, dict):
        raise ConfigError("'layers' must be a mapping")
    layers: dict[int, LayerConfig] = {}
    for raw_num, spec in raw_layers.items():
        try:
            num = int(raw_num)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"Layer key {raw_num!r} must be an integer") from exc
        if not isinstance(spec, dict) or not spec.get("name"):
            raise ConfigError(f"Layer {num} must define a 'name'")
        layers[num] = LayerConfig(
            number=num,
            name=str(spec["name"]),
            forbid=_as_str_tuple(spec.get("forbid"), f"layers.{num}.forbid"),
        )

    raw_objects = data.get("objects") or {}
    if not isinstance(raw_objects, dict):
        raise ConfigError("'objects' must be a mapping")
    objects: dict[str, ObjectConfig] = {}
    for obj_name, spec in raw_objects.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"Object '{obj_name}' must be a mapping")
        kind = spec.get("kind")
        owner = spec.get("owner")
        if not isinstance(kind, str) or not kind:
            raise ConfigError(f"Object '{obj_name}' must define 'kind'")
        if not isinstance(owner, str) or not owner:
            raise ConfigError(f"Object '{obj_name}' must define 'owner'")
        objects[str(obj_name)] = ObjectConfig(
            name=str(obj_name),
            kind=kind,
            owner=owner,
            aliases=_as_str_tuple(spec.get("aliases"), f"objects.{obj_name}.aliases"),
        )

    raw_subsystems = data.get("subsystems") or {}
    if not isinstance(raw_subsystems, dict):
        raise ConfigError("'subsystems' must be a mapping")
    subsystems: dict[str, SubsystemConfig] = {}
    for sub_id, spec in raw_subsystems.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"Subsystem '{sub_id}' must be a mapping")
        sid = str(sub_id)
        if "layer" not in spec:
            raise ConfigError(f"Subsystem '{sid}' must define 'layer'")
        # 显式写 null 表示“尚未指定”；漏写字段仍然报错，避免把遗漏当成决定。
        layer_num: int | None = None
        if spec["layer"] is not None:
            try:
                layer_num = int(spec["layer"])
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"Subsystem '{sid}' layer must be an integer or null") from exc
        if layers and layer_num is not None and layer_num not in layers:
            raise ConfigError(f"Subsystem '{sid}' references undefined layer {layer_num}")

        if "role" not in spec:
            raise ConfigError(f"Subsystem '{sid}' must define 'role'")
        role = "" if spec["role"] is None else spec["role"]
        if role != "" and (not isinstance(role, str) or role not in VALID_ROLES):
            raise ConfigError(
                f"Subsystem '{sid}' has invalid role {role!r}; expected one of {sorted(VALID_ROLES)}"
            )

        raw_paths = _as_str_tuple(spec.get("paths"), f"subsystems.{sid}.paths")
        norm_paths = tuple(normalize_rel_path(p) for p in raw_paths if normalize_rel_path(p))

        may_use = (
            _as_str_tuple(spec.get("may_use"), f"subsystems.{sid}.may_use")
            if "may_use" in spec and spec["may_use"] is not None
            else None
        )
        wired_by_raw = spec.get("wired_by")
        wired_by = str(wired_by_raw) if wired_by_raw is not None else None

        subsystems[sid] = SubsystemConfig(
            id=sid,
            zone=_zone_from_subsystem_id(sid),
            layer=layer_num,
            role=role,
            paths=norm_paths,
            claim=str(spec.get("claim") or ""),
            home=_as_str_tuple(spec.get("home"), f"subsystems.{sid}.home"),
            may_use=may_use,
            planned=bool(spec.get("planned", False)),
            implements=_as_str_tuple(spec.get("implements"), f"subsystems.{sid}.implements"),
            wired_by=wired_by,
            planned_uses=_as_str_tuple(spec.get("planned_uses"), f"subsystems.{sid}.planned_uses"),
            planned_symbols=_as_str_tuple(
                spec.get("planned_symbols"), f"subsystems.{sid}.planned_symbols"
            ),
            tests=tuple(
                n for p in _as_str_tuple(spec.get("tests"), f"subsystems.{sid}.tests") if (n := normalize_rel_path(p))
            ),
            verify_hints=_as_str_tuple(spec.get("verify_hints"), f"subsystems.{sid}.verify_hints"),
        )

    raw_flows = data.get("flows") or {}
    if not isinstance(raw_flows, dict):
        raise ConfigError("'flows' must be a mapping")
    flows: dict[str, FlowConfig] = {}
    for flow_id, spec in raw_flows.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"Flow '{flow_id}' must be a mapping")
        fid = str(flow_id)
        title = str(spec.get("title") or "")
        steps = _as_str_tuple(spec.get("steps"), f"flows.{fid}.steps")
        flows[fid] = FlowConfig(id=fid, title=title, steps=steps)

    http_clients = _as_str_tuple(data.get("http_clients"), "http_clients")
    openapi_raw = data.get("openapi")
    openapi = normalize_rel_path(str(openapi_raw)) if openapi_raw else None
    wsf_bridge_raw = data.get("wsf_bridge")
    wsf_bridge = bool(wsf_bridge_raw) if wsf_bridge_raw is not None else None
    lessons_raw = data.get("lessons")
    lessons_path = normalize_rel_path(str(lessons_raw)) if isinstance(lessons_raw, str) and lessons_raw.strip() else None

    return CodeKeelConfig(
        schema=SCHEMA_V2,
        thesis=thesis,
        library_groups=library_groups,
        layers=layers,
        objects=objects,
        subsystems=subsystems,
        flows=flows,
        accepted_advice=_parse_accepted_advice(data.get("accepted_advice")),
        http_clients=http_clients,
        openapi=openapi,
        wsf_bridge=wsf_bridge,
        adapters=_parse_adapters(data.get("adapters")),
        tools=_parse_tools(data.get("tools")),
        test_mappings=_parse_test_mappings(data.get("test_mappings")),
        verification_rules=_parse_verification_rules(data.get("verification_rules")),
        lessons_path=lessons_path,
        auto_partitioned=False,
        config_sha=config_sha,
        config_path=config_path,
    )


TS_EXTENSIONS: tuple[str, ...] = (".ts", ".tsx", ".mts", ".cts")
CPP_HEADER_EXTENSIONS: tuple[str, ...] = (".h", ".hpp", ".hh", ".hxx", ".ipp", ".inl")
CPP_SOURCE_EXTENSIONS: tuple[str, ...] = (".c", ".cc", ".cpp", ".cxx")
CPP_EXTENSIONS: tuple[str, ...] = CPP_HEADER_EXTENSIONS + CPP_SOURCE_EXTENSIONS
RUST_EXTENSIONS: tuple[str, ...] = (".rs",)
KNOWN_LANGUAGE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "python": (".py",),
    "typescript": TS_EXTENSIONS,
    "cpp": CPP_EXTENSIONS,
    "rust": RUST_EXTENSIONS,
}


def is_typescript_path(rel_path: str) -> bool:
    """Return True if `rel_path` has a supported TypeScript extension."""
    return rel_path.endswith(TS_EXTENSIONS)


def is_cpp_header_path(rel_path: str) -> bool:
    """Return True if `rel_path` has a supported C/C++ header extension."""
    return rel_path.endswith(CPP_HEADER_EXTENSIONS)


def is_cpp_path(rel_path: str) -> bool:
    """Return True if `rel_path` has a supported C/C++ source or header extension."""
    return rel_path.endswith(CPP_EXTENSIONS)


def discover_files_by_extensions(
    repo_root: Path, extensions: Sequence[str], *, for_tool: bool = False
) -> list[str]:
    """按后缀列出未忽略的源文件。

    `for_tool`：交给外部工具的文件。`src/build/` 可能是源码模块，只跳过仓库根的 `build/`；
    另外跳过 Cargo 的 `target/` 和其他带 `CACHEDIR.TAG` 的缓存目录。
    """
    suffixes = tuple(extensions)
    if not suffixes:
        return []
    root = repo_root.resolve()
    results: list[str] = []

    def _walk(current: Path) -> None:
        for entry in sorted(current.iterdir(), key=lambda p: p.name):
            name = entry.name
            if entry.is_symlink():
                try:
                    resolved = entry.resolve()
                except OSError:
                    continue
                if root not in resolved.parents and resolved != root:
                    continue
            if entry.is_dir():
                nested_build = for_tool and name == "build" and current != root
                if (
                    (name in IGNORED_DIRS and not nested_build)
                    or name.endswith(".egg-info")
                    or (entry / "pyvenv.cfg").is_file()
                    or (for_tool and (name == "target" or (entry / "CACHEDIR.TAG").is_file()))
                    or (nested_build and (entry / "CMakeCache.txt").is_file())
                ):
                    continue
                _walk(entry)
            elif entry.is_file() and name.endswith(suffixes):
                results.append(entry.relative_to(root).as_posix())

    _walk(root)
    return results


def discover_source_files(
    repo_root: Path,
    *,
    include_typescript: bool = True,
    include_cpp: bool = True,
) -> list[str]:
    """Return sorted repo-relative POSIX paths for all non-ignored Python, TS, and C/C++ files."""
    suffixes: list[str] = [".py"]
    if include_typescript:
        suffixes.extend(TS_EXTENSIONS)
    if include_cpp:
        suffixes.extend(CPP_EXTENSIONS)
    return discover_files_by_extensions(repo_root, suffixes)


def discover_python_files(repo_root: Path) -> list[str]:
    """Return sorted repo-relative POSIX paths for all non-ignored .py files."""
    return discover_source_files(repo_root, include_typescript=False, include_cpp=False)


def auto_partition_config(
    repo_root: Path,
    rel_paths: Sequence[str] | None = None,
) -> CodeKeelConfig:
    """Derive L0 zones and L1 subsystems from the directory tree when codekeel.yaml is absent."""
    paths = [normalize_rel_path(p) for p in (rel_paths if rel_paths is not None else discover_source_files(repo_root))]
    paths = sorted(p for p in paths if p)

    # Detect single root package under `src/<pkg>/...` that itself has subdirectories.
    src_pkgs: set[str] = set()
    src_pkg_has_subdir: dict[str, bool] = {}
    for rel in paths:
        parts = rel.split("/")
        if len(parts) >= 3 and parts[0] == "src":
            pkg = parts[1]
            src_pkgs.add(pkg)
            if len(parts) >= 4:
                src_pkg_has_subdir[pkg] = True

    single_src_pkg = next(iter(src_pkgs)) if len(src_pkgs) == 1 and src_pkg_has_subdir.get(next(iter(src_pkgs)), False) else None

    # Detect nested `<container>/src/<pkg>/...` packages that have subdirectories (monorepo layouts).
    # Distinguish single-package Python wrappers (`backend/src/afsim_mcp/...`) from multi-area
    # source trees (`frontend/src/{domain,spatial,ui}/...`).
    nested_src_pkgs: dict[str, set[str]] = {}
    nested_src_has_subdir: dict[tuple[str, str], bool] = {}
    for rel in paths:
        parts = rel.split("/")
        if len(parts) >= 4 and parts[1] == "src":
            nested_src_pkgs.setdefault(parts[0], set()).add(parts[2])
        if len(parts) >= 5 and parts[1] == "src":
            nested_src_has_subdir[(parts[0], parts[2])] = True

    single_nested_pkg: dict[str, str] = {}
    for container, pkgs in nested_src_pkgs.items():
        if len(pkgs) == 1:
            only_pkg = next(iter(pkgs))
            if nested_src_has_subdir.get((container, only_pkg), False):
                single_nested_pkg[container] = only_pkg

    # Map subsystem_id -> (zone, set of matching paths)
    sub_buckets: dict[str, tuple[str, set[str]]] = {}

    for rel in paths:
        parts = rel.split("/")
        dir_parts = parts[:-1]

        if not dir_parts:
            zone = "root"
            sub_id = "root"
            match_path = rel
        elif dir_parts[0] == "src" and len(dir_parts) >= 2:
            if single_src_pkg is not None and dir_parts[1] == single_src_pkg:
                rest = dir_parts[2:]
                if not rest:
                    zone = single_src_pkg
                    sub_id = single_src_pkg
                    match_path = rel
                elif len(rest) == 1:
                    zone = rest[0]
                    sub_id = rest[0]
                    match_path = "/".join(dir_parts[:3])
                else:
                    zone = rest[0]
                    sub_id = f"{rest[0]}.{rest[1]}"
                    match_path = "/".join(dir_parts[:4])
            else:
                rest = dir_parts[1:]
                if len(rest) == 1:
                    zone = rest[0]
                    sub_id = rest[0]
                    match_path = "/".join(dir_parts[:2])
                else:
                    zone = rest[0]
                    sub_id = f"{rest[0]}.{rest[1]}"
                    match_path = "/".join(dir_parts[:3])
        elif len(dir_parts) >= 3 and dir_parts[1] == "src" and single_nested_pkg.get(dir_parts[0]) == dir_parts[2]:
            pkg = dir_parts[2]
            rest = dir_parts[3:]
            if not rest:
                zone = pkg
                sub_id = pkg
                match_path = rel
            elif len(rest) == 1:
                zone = rest[0]
                sub_id = rest[0]
                match_path = "/".join(dir_parts[:4])
            else:
                zone = rest[0]
                sub_id = f"{rest[0]}.{rest[1]}"
                match_path = "/".join(dir_parts[:5])
        elif len(dir_parts) >= 2 and dir_parts[1] == "src":
            container = dir_parts[0]
            rest = dir_parts[2:]
            if not rest:
                zone = container
                sub_id = container
                match_path = "/".join(dir_parts[:2])
            else:
                zone = container
                sub_id = f"{container}.{rest[0]}"
                match_path = "/".join(dir_parts[:3])
        elif len(dir_parts) >= 2 and dir_parts[1] in {"tests", "test"}:
            zone = dir_parts[1]
            if len(dir_parts) == 2:
                sub_id = zone
                match_path = "/".join(dir_parts[:2])
            else:
                sub_id = f"{zone}.{dir_parts[2]}"
                match_path = "/".join(dir_parts[:3])
        else:
            if len(dir_parts) == 1:
                zone = dir_parts[0]
                sub_id = dir_parts[0]
                match_path = dir_parts[0]
            else:
                zone = dir_parts[0]
                sub_id = f"{dir_parts[0]}.{dir_parts[1]}"
                match_path = "/".join(dir_parts[:2])

        if sub_id not in sub_buckets:
            sub_buckets[sub_id] = (zone, set())
        sub_buckets[sub_id][1].add(match_path)

    subsystems: dict[str, SubsystemConfig] = {}
    for sub_id in sorted(sub_buckets):
        zone, match_paths = sub_buckets[sub_id]
        # 目录名只足以认出测试和脚本；其余角色与全部层号留空，等人写 codekeel.yaml。
        role = "工具" if zone in {"tests", "test", "scripts", "tools"} else ""
        subsystems[sub_id] = SubsystemConfig(
            id=sub_id,
            zone=zone,
            layer=None,
            role=role,
            paths=tuple(sorted(match_paths)),
            claim="自动划分",
        )

    return CodeKeelConfig(
        schema=SCHEMA_V2,
        thesis="",
        library_groups={},
        layers={},
        objects={},
        subsystems=subsystems,
        flows={},
        auto_partitioned=True,
        config_sha="",
        config_path=None,
    )


def load_config(
    repo_root: str | Path,
    config_path: str | Path | None = None,
    *,
    discovered_files: Sequence[str] | None = None,
) -> CodeKeelConfig:
    """Load codekeel.yaml if present, or fall back to directory auto-partitioning."""
    root = Path(repo_root).resolve()
    explicit = config_path is not None
    target = Path(config_path) if config_path is not None else root / "codekeel.yaml"
    if not target.is_absolute():
        target = root / target

    if not target.exists():
        if explicit:
            raise FileNotFoundError(f"Config file not found: {target}")
        return auto_partition_config(root, discovered_files)

    raw_bytes = target.read_bytes()
    config_sha = hashlib.sha256(raw_bytes).hexdigest()
    try:
        parsed = yaml.safe_load(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ConfigError(f"Failed to parse {target}: {exc}") from exc

    rel_cfg = (
        target.resolve().relative_to(root).as_posix()
        if root in target.resolve().parents
        else str(target)
    )
    return parse_config_dict(parsed, config_sha=config_sha, config_path=rel_cfg)
