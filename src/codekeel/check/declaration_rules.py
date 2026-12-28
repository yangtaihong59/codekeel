"""声明类规则 K1–K4：`codekeel.yaml` 与注释里写的东西是否合法、是否存在。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import yaml

from codekeel.check.model import DEPENDENCY_KINDS, TEST_NOTE, CheckIssue, RuleContext
from codekeel.config import SCHEMA_V2, VALID_ROLES, normalize_rel_path
from codekeel.lessons import load_and_validate_lessons


def validate_yaml_k1(yaml_path: Path) -> list[CheckIssue]:
    """K1：直接检查原始 `codekeel.yaml`，一次报出全部格式错误，而不是在加载配置时停在第一处。"""
    rel_name = yaml_path.name
    try:
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return [_k1_issue(rel_name, rel_name, "yaml", f"codekeel.yaml 解析失败：{exc}")]
    if not isinstance(raw, dict):
        return [_k1_issue(rel_name, rel_name, "root", "codekeel.yaml 根节点必须是映射对象")]

    issues: list[CheckIssue] = []
    schema = raw.get("schema")
    if schema != SCHEMA_V2:
        issues.append(
            _k1_issue(rel_name, rel_name, "schema", f"schema 无效或缺失：{schema!r}，必须为 {SCHEMA_V2!r}")
        )
    layer_issues, layer_nums = _layer_issues(raw.get("layers"), rel_name)
    return [*issues, *layer_issues, *_subsystem_issues(raw.get("subsystems"), layer_nums, rel_name)]


def _k1_issue(rel_name: str, src: str, dst: str, message: str) -> CheckIssue:
    return CheckIssue(
        rule="K1", code="schema_invalid", severity="error", src=src, dst=dst, message=message, path=rel_name
    )


def _layer_issues(raw_layers: object, rel_name: str) -> tuple[list[CheckIssue], set[int]]:
    """检查 `layers` 段，同时返回已定义的层号供子系统段核对。"""
    if not isinstance(raw_layers, dict) or not raw_layers:
        return [_k1_issue(rel_name, rel_name, "layers", "缺少必填字段 layers 或 layers 为空")], set()
    issues: list[CheckIssue] = []
    layer_nums: set[int] = set()
    for k, spec in raw_layers.items():
        try:
            num = int(k)
        except (TypeError, ValueError):
            issues.append(_k1_issue(rel_name, rel_name, f"layers.{k}", f"层号 {k!r} 必须是整数"))
            continue
        layer_nums.add(num)
        if not isinstance(spec, dict) or not spec.get("name"):
            issues.append(_k1_issue(rel_name, rel_name, f"layers.{num}", f"第 {num} 层缺少 name 字段"))
    return issues, layer_nums


def _subsystem_issues(raw_subs: object, layer_nums: set[int], rel_name: str) -> Iterator[CheckIssue]:
    if not isinstance(raw_subs, dict) or not raw_subs:
        yield _k1_issue(rel_name, rel_name, "subsystems", "缺少必填字段 subsystems 或 subsystems 为空")
        return
    for sid, spec in sorted(raw_subs.items()):
        if not isinstance(spec, dict):
            yield _k1_issue(rel_name, str(sid), "subsystem", f"子系统 {sid} 必须是映射对象")
            continue
        # 显式 null 表示“尚未指定”，合法；漏写字段才是错误。
        role = spec.get("role")
        role_unspecified = "role" in spec and role is None
        if not role_unspecified and (not isinstance(role, str) or role not in VALID_ROLES):
            yield _k1_issue(rel_name, str(sid), f"role:{role}", f"子系统 {sid} 的角色 {role!r} 不在 10 个固定角色集合内")
        if "layer" not in spec:
            yield _k1_issue(rel_name, str(sid), "layer:missing", f"子系统 {sid} 缺少 layer 字段")
            continue
        layer = spec["layer"]
        if layer is None:
            continue
        try:
            lnum = int(layer)
        except (TypeError, ValueError):
            yield _k1_issue(rel_name, str(sid), f"layer:{layer}", f"子系统 {sid} 的 layer={layer!r} 必须是整数")
            continue
        if layer_nums and lnum not in layer_nums:
            yield _k1_issue(rel_name, str(sid), f"layer:{lnum}", f"子系统 {sid} 引用了未定义的层号 {lnum}")


def check_unknown_paths(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K2：非待建子系统必须声明路径，且路径要能对上磁盘或已索引的文件。"""
    non_planned_subs = [s for s in ctx.config.subsystems.values() if not s.planned]
    for sub in sorted(non_planned_subs, key=lambda s: s.id):
        if not sub.paths:
            yield CheckIssue(
                rule="K2",
                code="unknown_path",
                severity="error",
                src=sub.id,
                dst="paths:empty",
                message=f"非待建子系统 {sub.id} 未声明 paths",
                path=ctx.config_label,
            )
            continue
        for p in sub.paths:
            target = ctx.repo_root / p
            matched_files = [
                fp for fp in ctx.file_paths if fp == p or fp.startswith(p + "/")
            ]
            if not target.exists() and not matched_files:
                yield CheckIssue(
                    rule="K2",
                    code="unknown_path",
                    severity="error",
                    src=sub.id,
                    dst=p,
                    message=f"非待建子系统 {sub.id} 的路径 {p} 不存在且无匹配文件",
                    path=ctx.config_label,
                )


def check_file_owners(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K2：同一个文件不能被两个子系统以同样长的前缀认领。"""
    non_planned_subs = [s for s in ctx.config.subsystems.values() if not s.planned]
    # Duplicate ownership: two non-planned subsystems claim the same file with equal longest prefix
    for fp in ctx.file_paths:
        norm = normalize_rel_path(fp)
        best_len = -1
        owners: list[str] = []
        for sub in non_planned_subs:
            sub_best = -1
            for pref in sub.paths:
                if norm == pref or norm.startswith(pref + "/"):
                    sub_best = max(sub_best, len(pref))
            if sub_best < 0:
                continue
            if sub_best > best_len:
                best_len = sub_best
                owners = [sub.id]
            elif sub_best == best_len:
                owners.append(sub.id)
        if len(owners) >= 2:
            owners_sorted = sorted(set(owners))
            yield CheckIssue(
                rule="K2",
                code="unknown_path",
                severity="error",
                src=fp,
                dst=", ".join(owners_sorted),
                message=f"文件 {fp} 同时归属于多个子系统：{', '.join(owners_sorted)}",
                path=fp,
            )


def check_duplicate_home(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K3：同一个概念或对象别名只能有一个归属子系统。"""
    concept_owners: dict[str, list[tuple[str, str]]] = {}  # norm -> [(sub_id, orig)]
    for sub in sorted(ctx.config.subsystems.values(), key=lambda s: s.id):
        for h in sub.home:
            key = h.strip().lower()
            if key:
                concept_owners.setdefault(key, []).append((sub.id, h))
    for obj_name, obj in sorted(ctx.config.objects.items()):
        for tok in (obj_name, *obj.aliases):
            key = tok.strip().lower()
            if key:
                concept_owners.setdefault(key, []).append((obj.owner, tok))

    for _, entries in sorted(concept_owners.items()):
        distinct_subs = sorted({sid for sid, _ in entries})
        if len(distinct_subs) >= 2:
            orig = entries[0][1]
            yield CheckIssue(
                rule="K3",
                code="duplicate_home",
                severity="error",
                src=orig,
                dst=", ".join(distinct_subs),
                message=f"概念/别名 '{orig}' 同时归属于多个子系统：{', '.join(distinct_subs)}",
                path=ctx.config_label,
            )


def check_config_refs(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K4：`codekeel.yaml` 里引用的子系统、符号必须存在。"""
    for obj_name, obj in sorted(ctx.config.objects.items()):
        if obj.owner not in ctx.config.subsystems:
            yield CheckIssue(
                rule="K4",
                code="dangling_ref",
                severity="error",
                src=f"object:{obj_name}",
                dst=obj.owner,
                message=f"对象 {obj_name} 的 owner '{obj.owner}' 不存在",
                path=ctx.config_label,
            )

    for fid, flow in sorted(ctx.config.flows.items()):
        for step in flow.steps:
            resolved_id, _ = ctx.resolve_ref(step)
            if resolved_id is None:
                yield CheckIssue(
                    rule="K4",
                    code="dangling_ref",
                    severity="error",
                    src=f"flow:{fid}",
                    dst=step,
                    message=f"流程 {fid} 步骤 '{step}' 指向不存在的目标",
                    path=ctx.config_label,
                )

    for sub in sorted(ctx.config.subsystems.values(), key=lambda s: s.id):
        if sub.may_use is not None:
            for target_sub in sub.may_use:
                if target_sub not in ctx.config.subsystems:
                    yield CheckIssue(
                        rule="K4",
                        code="dangling_ref",
                        severity="error",
                        src=sub.id,
                        dst=target_sub,
                        message=f"子系统 {sub.id} 的 may_use 引用了不存在的子系统 '{target_sub}'",
                        path=ctx.config_label,
                    )
        if sub.wired_by is not None and sub.wired_by not in ctx.config.subsystems:
            yield CheckIssue(
                rule="K4",
                code="dangling_ref",
                severity="error",
                src=sub.id,
                dst=sub.wired_by,
                message=f"子系统 {sub.id} 的 wired_by 指向不存在的子系统 '{sub.wired_by}'",
                path=ctx.config_label,
            )
        for impl_ref in sub.implements:
            rid, _ = ctx.resolve_ref(impl_ref)
            if rid is None:
                yield CheckIssue(
                    rule="K4",
                    code="dangling_ref",
                    severity="error",
                    src=sub.id,
                    dst=impl_ref,
                    message=f"子系统 {sub.id} 的 implements 指向不存在的目标 '{impl_ref}'",
                    path=ctx.config_label,
                )
        for use_ref in sub.planned_uses:
            rid, _ = ctx.resolve_ref(use_ref)
            if rid is None:
                yield CheckIssue(
                    rule="K4",
                    code="dangling_ref",
                    severity="error",
                    src=sub.id,
                    dst=use_ref,
                    message=f"子系统 {sub.id} 的 planned_uses 指向不存在的目标 '{use_ref}'",
                    path=ctx.config_label,
                )


def check_may_use(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K4：声明了 `may_use` 的子系统，实际依赖不得超出声明。"""
    seen_may_use: set[tuple[str, str, str]] = set()
    for e, src_sub, dst_sub in ctx.cross_subsystem_edges(DEPENDENCY_KINDS):
        sub_cfg = ctx.config.subsystems.get(src_sub)
        if sub_cfg is None or sub_cfg.may_use is None or dst_sub not in ctx.config.subsystems:
            continue
        if dst_sub not in sub_cfg.may_use:
            conf = str(e["confidence"])
            is_test = ctx.is_tool_test(str(e["path"]), int(e["line"]))
            is_err = conf == "确定" and not ctx.is_type_only(e)
            sev = "info" if is_test else ("error" if is_err else "warning")
            note = TEST_NOTE if is_test else ""
            key = (src_sub, dst_sub, sev)
            if key in seen_may_use:
                continue
            seen_may_use.add(key)
            yield CheckIssue(
                rule="K4",
                code="may_use_undeclared",
                severity=sev,
                src=src_sub,
                dst=dst_sub,
                message=f"子系统 {src_sub} 实际依赖 {dst_sub}，但未在 may_use 中声明（{e['path']}:{e['line']}）{note}",
                path=str(e["path"]),
                line=int(e["line"]),
                confidence=conf,
            )


def check_note_refs(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K4：注释里 Dispatches 的目标、Effects 的对象必须存在（不依赖 `codekeel.yaml`）。"""
    declared_dispatches_by_src: dict[str, set[str]] = {}
    for e in ctx.edges:
        if e["kind"] == "call" and e["confidence"] == "声明":
            declared_dispatches_by_src.setdefault(str(e["src"]), set()).add(str(e["dst"]))

    for nt in ctx.notes:
        nid = str(nt["node_id"])
        tag = str(nt["tag"])
        text = str(nt["text"])
        ln = int(nt["line"])
        n_path = ctx.nodes[nid].path if nid in ctx.nodes else ""
        if tag == "diag:unknown_effect_object":
            yield CheckIssue(
                rule="K4",
                code="dangling_ref",
                severity="error",
                src=nid,
                dst=text,
                message=text,
                path=n_path,
                line=ln,
            )
        elif tag == "Dispatches" and "->" in text:
            _, rhs = text.split("->", 1)
            for raw_t in rhs.split(","):
                tgt = raw_t.strip()
                if not tgt:
                    continue
                if tgt in ctx.nodes or tgt in ctx.config.subsystems:
                    continue
                local_id = f"{n_path}::{tgt}" if n_path else ""
                if local_id in ctx.nodes:
                    continue
                if any(
                    dst == tgt or dst.endswith((f"::{tgt}", f".{tgt}"))
                    for dst in declared_dispatches_by_src.get(nid, ())
                ):
                    continue
                yield CheckIssue(
                    rule="K4",
                    code="dangling_ref",
                    severity="error",
                    src=nid,
                    dst=tgt,
                    message=f"Dispatches 指向不存在的目标 '{tgt}'",
                    path=n_path,
                    line=ln,
                )


def check_lessons_registry(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K4：若仓库存在 lessons.yaml，校验字段完整性、唯一 ID 与所绑 modules 是否在 codekeel.yaml 存在。"""
    loaded = load_and_validate_lessons(ctx.repo_root, ctx.config)
    if not loaded.exists:
        return
    for iss in loaded.issues:
        yield CheckIssue(
            rule="K4",
            code=iss.code,
            severity=iss.severity,
            src=iss.lesson_id or iss.path,
            dst=iss.target,
            message=iss.message,
            path=iss.path,
            line=0,
            confidence="确定",
        )
