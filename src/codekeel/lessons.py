"""Modular lessons-learned registry loader, validator, and impact-scoped selector (`codekeel.lessons.v1`).

Reads `lessons.yaml` (or the path configured under `lessons:` in `codekeel.yaml`), validates
field completeness and module bindings against `codekeel.yaml`, and delivers only the lessons
relevant to the affected modules/paths in `codekeel impact`.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from codekeel.config import CodeKeelConfig, normalize_rel_path

LESSONS_SCHEMA_V1 = "codekeel.lessons.v1"
DEFAULT_LESSONS_FILENAME = "lessons.yaml"
MAX_ACTIVE_LESSONS_PER_MODULE = 5


@dataclass(frozen=True)
class LessonEntry:
    """One structured lesson bound to one or more `codekeel.yaml` modules."""

    id: str
    modules: tuple[str, ...]
    symptom: str
    rule: str
    verify: str
    tags: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "modules": list(self.modules),
            "symptom": self.symptom,
            "rule": self.rule,
            "verify": self.verify,
        }
        if self.tags:
            out["tags"] = list(self.tags)
        if self.paths:
            out["paths"] = list(self.paths)
        return out


@dataclass(frozen=True)
class LessonValidationIssue:
    """Structured schema or module-binding error/warning found in `lessons.yaml`."""

    code: str
    severity: str  # "error" | "warning"
    lesson_id: str
    target: str
    message: str
    path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "lesson_id": self.lesson_id,
            "target": self.target,
            "message": self.message,
            "path": self.path,
        }


@dataclass(frozen=True)
class LessonsLoadResult:
    """Parsed lessons + validation issues + per-module active counts."""

    source_path: str | None
    exists: bool
    lessons: tuple[LessonEntry, ...]
    issues: tuple[LessonValidationIssue, ...]
    counts_by_module: Mapping[str, int]
    over_limit_modules: Mapping[str, int]

    @property
    def has_errors(self) -> bool:
        return any(i.severity == "error" for i in self.issues)


@dataclass(frozen=True)
class ImpactLessonsSelection:
    """Lessons scoped strictly to affected modules/paths of a `codekeel impact` query."""

    source_path: str | None
    exists: bool
    items: tuple[dict[str, Any], ...]
    total_matched: int
    over_limit_modules: tuple[dict[str, Any], ...]
    validation_issues: tuple[LessonValidationIssue, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "exists": self.exists,
            "count": len(self.items),
            "total_matched": self.total_matched,
            "items": list(self.items),
            "over_limit_modules": list(self.over_limit_modules),
            "validation_issues": [i.to_dict() for i in self.validation_issues],
        }


def resolve_lessons_path(repo_root: str | Path, config: CodeKeelConfig) -> Path:
    """Resolve `lessons.yaml` path from `config.lessons_path` or `<repo_root>/lessons.yaml`."""
    root = Path(repo_root).resolve()
    if config.lessons_path:
        cand = Path(config.lessons_path)
        return cand if cand.is_absolute() else (root / cand)
    return root / DEFAULT_LESSONS_FILENAME


def _module_matches(bound_module: str, subsystem_id: str) -> bool:
    """Return True if `bound_module` matches `subsystem_id` exactly or as a dotted prefix."""
    return subsystem_id == bound_module or subsystem_id.startswith(bound_module + ".")


def _module_exists_in_config(bound_module: str, config: CodeKeelConfig) -> bool:
    if config.auto_partitioned or not config.subsystems:
        return True
    return any(_module_matches(bound_module, sid) for sid in config.subsystems)


def _as_clean_str_list(raw: Any) -> list[str] | None:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        return None
    return [x.strip() for x in raw if x.strip()]


def load_and_validate_lessons(
    repo_root: str | Path,
    config: CodeKeelConfig,
    *,
    lessons_path: str | Path | None = None,
) -> LessonsLoadResult:
    """Load and validate `lessons.yaml` (`codekeel.lessons.v1`).

    When the file does not exist (and no explicit path was forced), returns silently with zero issues.
    """
    root = Path(repo_root).resolve()
    target = (
        (Path(lessons_path) if Path(lessons_path).is_absolute() else root / lessons_path)
        if lessons_path is not None
        else resolve_lessons_path(root, config)
    )
    try:
        rel_label = target.resolve().relative_to(root).as_posix()
    except ValueError:
        rel_label = str(target)

    if not target.is_file():
        return LessonsLoadResult(
            source_path=rel_label,
            exists=False,
            lessons=(),
            issues=(),
            counts_by_module={},
            over_limit_modules={},
        )

    issues: list[LessonValidationIssue] = []
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        issues.append(
            LessonValidationIssue(
                code="lessons_yaml_invalid",
                severity="error",
                lesson_id="",
                target=rel_label,
                message=f"lessons.yaml 解析失败：{exc}",
                path=rel_label,
            )
        )
        return LessonsLoadResult(rel_label, True, (), tuple(issues), {}, {})

    if not isinstance(raw, dict):
        issues.append(
            LessonValidationIssue(
                code="lessons_schema_invalid",
                severity="error",
                lesson_id="",
                target=rel_label,
                message="lessons.yaml 根节点必须是映射对象",
                path=rel_label,
            )
        )
        return LessonsLoadResult(rel_label, True, (), tuple(issues), {}, {})

    schema = raw.get("schema")
    if schema != LESSONS_SCHEMA_V1:
        issues.append(
            LessonValidationIssue(
                code="lessons_schema_invalid",
                severity="error",
                lesson_id="",
                target="schema",
                message=f"schema 无效或缺失：{schema!r}，必须为 {LESSONS_SCHEMA_V1!r}",
                path=rel_label,
            )
        )

    raw_lessons = raw.get("lessons")
    if not isinstance(raw_lessons, list):
        issues.append(
            LessonValidationIssue(
                code="lessons_schema_invalid",
                severity="error",
                lesson_id="",
                target="lessons",
                message="lessons 字段必须为列表",
                path=rel_label,
            )
        )
        return LessonsLoadResult(rel_label, True, (), tuple(issues), {}, {})

    entries: list[LessonEntry] = []
    seen_ids: set[str] = set()
    counts_by_module: dict[str, int] = {}

    for idx, item in enumerate(raw_lessons):
        label = f"lessons[{idx}]"
        if not isinstance(item, dict):
            issues.append(
                LessonValidationIssue(
                    code="lesson_entry_invalid",
                    severity="error",
                    lesson_id=label,
                    target=label,
                    message=f"{label} 必须是映射对象",
                    path=rel_label,
                )
            )
            continue

        lid = str(item.get("id") or "").strip()
        if not lid:
            issues.append(
                LessonValidationIssue(
                    code="lesson_field_missing",
                    severity="error",
                    lesson_id=label,
                    target="id",
                    message=f"{label} 缺少必填字段 id",
                    path=rel_label,
                )
            )
            lid = label
        elif lid in seen_ids:
            issues.append(
                LessonValidationIssue(
                    code="duplicate_lesson_id",
                    severity="error",
                    lesson_id=lid,
                    target=lid,
                    message=f"教训 id 重复：{lid}",
                    path=rel_label,
                )
            )
        else:
            seen_ids.add(lid)

        modules = _as_clean_str_list(item.get("modules"))
        if modules is None or not modules:
            issues.append(
                LessonValidationIssue(
                    code="lesson_field_missing",
                    severity="error",
                    lesson_id=lid,
                    target="modules",
                    message=f"教训 {lid} 的 modules 必须为非空字符串列表",
                    path=rel_label,
                )
            )
            modules = []

        tags = _as_clean_str_list(item.get("tags"))
        if tags is None:
            issues.append(
                LessonValidationIssue(
                    code="lesson_field_invalid",
                    severity="error",
                    lesson_id=lid,
                    target="tags",
                    message=f"教训 {lid} 的 tags 必须为字符串列表",
                    path=rel_label,
                )
            )
            tags = []

        paths_raw = _as_clean_str_list(item.get("paths"))
        if paths_raw is None:
            issues.append(
                LessonValidationIssue(
                    code="lesson_field_invalid",
                    severity="error",
                    lesson_id=lid,
                    target="paths",
                    message=f"教训 {lid} 的 paths 必须为字符串列表",
                    path=rel_label,
                )
            )
            paths = ()
        else:
            paths = tuple(n for p in paths_raw if (n := normalize_rel_path(p)))

        symptom = str(item.get("symptom") or "").strip()
        rule = str(item.get("rule") or "").strip()
        verify = str(item.get("verify") or "").strip()
        for fname, fval in (("symptom", symptom), ("rule", rule), ("verify", verify)):
            if not fval:
                issues.append(
                    LessonValidationIssue(
                        code="lesson_field_missing",
                        severity="error",
                        lesson_id=lid,
                        target=fname,
                        message=f"教训 {lid} 缺少必填字段 {fname}",
                        path=rel_label,
                    )
                )

        for mod in modules:
            counts_by_module[mod] = counts_by_module.get(mod, 0) + 1
            if not _module_exists_in_config(mod, config):
                issues.append(
                    LessonValidationIssue(
                        code="unknown_lesson_module",
                        severity="error",
                        lesson_id=lid,
                        target=mod,
                        message=f"教训 {lid} 绑定的模块 {mod!r} 在 codekeel.yaml 的 subsystems 中不存在",
                        path=rel_label,
                    )
                )

        if lid and modules and symptom and rule and verify:
            entries.append(
                LessonEntry(
                    id=lid,
                    modules=tuple(modules),
                    symptom=symptom,
                    rule=rule,
                    verify=verify,
                    tags=tuple(tags),
                    paths=paths,
                )
            )

    over_limit: dict[str, int] = {}
    for mod, cnt in sorted(counts_by_module.items()):
        if cnt > MAX_ACTIVE_LESSONS_PER_MODULE:
            over_limit[mod] = cnt
            issues.append(
                LessonValidationIssue(
                    code="module_lessons_over_limit",
                    severity="warning",
                    lesson_id="",
                    target=mod,
                    message=(
                        f"模块 {mod} 活跃教训共 {cnt} 条（超过 {MAX_ACTIVE_LESSONS_PER_MODULE} 条上限），"
                        "建议精简合并或将高频约束转化为自动化门禁测试"
                    ),
                    path=rel_label,
                )
            )

    return LessonsLoadResult(
        source_path=rel_label,
        exists=True,
        lessons=tuple(entries),
        issues=tuple(issues),
        counts_by_module=counts_by_module,
        over_limit_modules=over_limit,
    )


def _path_matches_any(rel_paths: Iterable[str], patterns: Sequence[str]) -> bool:
    for rp in rel_paths:
        norm = normalize_rel_path(rp)
        for pat in patterns:
            if norm == pat or norm.startswith(pat + "/") or fnmatch.fnmatch(norm, pat):
                return True
    return False


def select_lessons_for_impact(
    repo_root: str | Path,
    config: CodeKeelConfig,
    *,
    affected_subsystems: Iterable[str],
    target_files: Iterable[str] = (),
    max_per_module: int = MAX_ACTIVE_LESSONS_PER_MODULE,
) -> ImpactLessonsSelection:
    """Select only the lessons matching `affected_subsystems` (exact/prefix) or `target_files`."""
    loaded = load_and_validate_lessons(repo_root, config)
    if not loaded.exists:
        return ImpactLessonsSelection(
            source_path=loaded.source_path,
            exists=False,
            items=(),
            total_matched=0,
            over_limit_modules=(),
            validation_issues=(),
        )

    sub_list = sorted({s for s in affected_subsystems if s and s != "unassigned"})
    file_list = sorted({normalize_rel_path(f) for f in target_files if f})

    matched_entries: list[tuple[LessonEntry, list[str]]] = []
    matched_count_by_sub: dict[str, int] = {}

    for entry in loaded.lessons:
        matched_subs = [
            sid for sid in sub_list if any(_module_matches(bound, sid) for bound in entry.modules)
        ]
        path_hit = bool(entry.paths) and _path_matches_any(file_list, entry.paths)
        if not matched_subs and not path_hit:
            continue
        matched_entries.append((entry, matched_subs))
        for sid in matched_subs:
            matched_count_by_sub[sid] = matched_count_by_sub.get(sid, 0) + 1

    # Detect modules exceeding active lesson threshold (either in lessons.yaml binding or matched count)
    over_limit_alerts: list[dict[str, Any]] = []
    seen_alert_mods: set[str] = set()
    for sid in sub_list:
        cnt = matched_count_by_sub.get(sid, 0)
        if cnt > max_per_module:
            seen_alert_mods.add(sid)
            over_limit_alerts.append(
                {
                    "module": sid,
                    "active_count": cnt,
                    "limit": max_per_module,
                    "recommendation": (
                        f"模块 {sid} 命中活跃教训 {cnt} 条（> {max_per_module} 条），"
                        "建议精简过时条目或将高频约束升级为自动化门禁测试"
                    ),
                }
            )
    for bound_mod, cnt in sorted(loaded.over_limit_modules.items()):
        if bound_mod not in seen_alert_mods and any(_module_matches(bound_mod, sid) for sid in sub_list):
            over_limit_alerts.append(
                {
                    "module": bound_mod,
                    "active_count": cnt,
                    "limit": max_per_module,
                    "recommendation": (
                        f"模块 {bound_mod} 登记活跃教训 {cnt} 条（> {max_per_module} 条），"
                        "建议精简合并或转为自动化门禁"
                    ),
                }
            )

    # Compact per-module delivery: if a module has > max_per_module lessons, keep at most max_per_module per module
    delivered: list[dict[str, Any]] = []
    delivered_per_sub: dict[str, int] = {}
    for entry, matched_subs in matched_entries:
        if matched_subs and all(delivered_per_sub.get(sid, 0) >= max_per_module for sid in matched_subs):
            continue
        for sid in matched_subs:
            delivered_per_sub[sid] = delivered_per_sub.get(sid, 0) + 1
        item = entry.to_dict()
        item["matched_modules"] = matched_subs
        delivered.append(item)

    return ImpactLessonsSelection(
        source_path=loaded.source_path,
        exists=True,
        items=tuple(delivered),
        total_matched=len(matched_entries),
        over_limit_modules=tuple(over_limit_alerts),
        validation_issues=loaded.issues,
    )
