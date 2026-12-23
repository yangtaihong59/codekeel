"""待建检查（设计文档 8.1）：把 `planned: true` 的声明并入现有结构图后先行检查。"""

from __future__ import annotations

import re
from collections.abc import Iterator

from codekeel.check.model import CheckIssue, RuleContext
from codekeel.config import SubsystemConfig

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")




def _concept_tokens(text: str) -> set[str]:
    # Split camelCase + snake_case + punctuation into lowercase tokens
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return {t for t in _TOKEN_SPLIT_RE.split(spaced.lower()) if len(t) >= 2}


def _are_similar_concepts(a: str, b: str) -> bool:
    al = a.strip().lower()
    bl = b.strip().lower()
    if not al or not bl or al == bl:
        return False
    if len(al) >= 4 and len(bl) >= 4 and (al in bl or bl in al):
        return True
    ta = _concept_tokens(al)
    tb = _concept_tokens(bl)
    if not ta or not tb:
        return False
    shared = ta & tb
    return bool(shared) and (len(shared) / min(len(ta), len(tb)) >= 0.5)


def _planned_subsystems(ctx: RuleContext) -> list[SubsystemConfig]:
    return sorted((s for s in ctx.config.subsystems.values() if s.planned), key=lambda s: s.id)


def check_planned_layer_direction(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K5：待建连接（`planned_uses`、`implements`）同样遵守层级方向。"""
    for sub in sorted(ctx.config.subsystems.values(), key=lambda x: x.id):
        if sub.role == "组合根":
            continue
        for ref in (*sub.planned_uses, *sub.implements):
            _, target_sub_id = ctx.resolve_ref(ref)
            if target_sub_id is None or target_sub_id == sub.id:
                continue
            target_sub = ctx.config.subsystems.get(target_sub_id)
            if target_sub is None:
                continue
            if sub.layer is None or target_sub.layer is None:
                continue
            if sub.layer < target_sub.layer:
                yield CheckIssue(
                    rule="K5",
                    code="planned_layer_violation",
                    severity="error",
                    src=sub.id,
                    dst=ref,
                    message=(
                        f"待建连接违反层级方向：内层 {sub.id}(L{sub.layer}) 计划依赖外层 "
                        f"{target_sub_id}(L{target_sub.layer}) ({ref})"
                    ),
                    path=ctx.config_label,
                    confidence="确定",
                )


def check_unimplemented_port(ctx: RuleContext) -> Iterator[CheckIssue]:
    """P2：已被使用的待建端口至少要有一个实现者。"""
    planned_sym_ids: set[str] = {
        nid for nid, n in ctx.nodes.items() if n.is_planned == 1 and n.kind == "planned_symbol"
    }
    consumed_planned_syms: set[str] = set()
    for sub in ctx.config.subsystems.values():
        for ref in sub.planned_uses:
            if ref in planned_sym_ids:
                consumed_planned_syms.add(ref)
    for e in ctx.edges:
        if str(e["dst"]) in planned_sym_ids:
            consumed_planned_syms.add(str(e["dst"]))

    implemented_targets: set[str] = set()
    for sub in ctx.config.subsystems.values():
        for impl_ref in sub.implements:
            implemented_targets.add(impl_ref)
            rid, _ = ctx.resolve_ref(impl_ref)
            if rid:
                implemented_targets.add(rid)
    for e in ctx.edges:
        if e["kind"] == "implement":
            implemented_targets.add(str(e["dst"]))

    for psym_id in sorted(consumed_planned_syms):
        if psym_id not in implemented_targets:
            yield CheckIssue(
                rule="P2",
                code="planned_unimplemented_port",
                severity="error",
                src=psym_id,
                dst="implements:missing",
                message=f"待建端口 {psym_id} 已被计划使用，但没有任何子系统或类声明实现它",
                path=ctx.config_label,
                confidence="确定",
            )


def check_unwired_adapter(ctx: RuleContext) -> Iterator[CheckIssue]:
    """P3：声明了 `implements` 的待建子系统必须由组合根装配。"""
    for sub in _planned_subsystems(ctx):
        if not sub.implements:
            continue
        if not sub.wired_by:
            yield CheckIssue(
                rule="P3",
                code="planned_unwired_adapter",
                severity="error",
                src=sub.id,
                dst="wired_by:missing",
                message=f"待建实现子系统 {sub.id} 声明了 implements，但缺少 wired_by 装配目标",
                path=ctx.config_label,
                confidence="确定",
            )
        else:
            wire_sub = ctx.config.subsystems.get(sub.wired_by)
            if wire_sub is not None and wire_sub.role != "组合根":
                yield CheckIssue(
                    rule="P3",
                    code="planned_unwired_adapter",
                    severity="error",
                    src=sub.id,
                    dst=sub.wired_by,
                    message=(
                        f"待建实现子系统 {sub.id} 的 wired_by 指向 {sub.wired_by}（角色为 {wire_sub.role}），"
                        "必须指向角色为 组合根 的子系统"
                    ),
                    path=ctx.config_label,
                    confidence="确定",
                )


def check_similar_home(ctx: RuleContext) -> Iterator[CheckIssue]:
    """P4：待建概念与已有概念相似时提示人工确认（完全相同的已由 K3 报错）。"""
    existing_concepts: list[tuple[str, str]] = []
    for sub in ctx.config.subsystems.values():
        if not sub.planned:
            for h in sub.home:
                existing_concepts.append((sub.id, h))
    for obj_name, obj in ctx.config.objects.items():
        for tok in (obj_name, *obj.aliases):
            existing_concepts.append((obj.owner, tok))

    for sub in _planned_subsystems(ctx):
        for ph in sub.home:
            similar: list[str] = []
            for esub, eh in existing_concepts:
                if esub == sub.id:
                    continue
                if _are_similar_concepts(ph, eh):
                    similar.append(f"{esub}:{eh}")
            if similar:
                shown = ", ".join(sorted(set(similar))[:5])
                yield CheckIssue(
                    rule="P4",
                    code="planned_similar_home",
                    severity="info",
                    src=sub.id,
                    dst=ph,
                    message=f"待建概念 '{ph}' 与已有概念相似，请人工确认是否重复：{shown}",
                    path=ctx.config_label,
                    confidence="声明",
                )


def check_already_exists(ctx: RuleContext) -> Iterator[CheckIssue]:
    """P5：待建路径或符号已经出现在代码里，提示移除 planned 标记。"""
    for sub in _planned_subsystems(ctx):
        for p in sub.paths:
            exists_on_disk = (ctx.repo_root / p).exists() or any(
                fp == p or fp.startswith(p + "/") for fp in ctx.file_paths
            )
            if exists_on_disk:
                yield CheckIssue(
                    rule="P5",
                    code="planned_already_exists",
                    severity="warning",
                    src=sub.id,
                    dst=p,
                    message=f"待建路径 {p} 已在代码中出现，应移除 planned 标记转为正常检查",
                    path=ctx.config_label,
                    confidence="确定",
                )

    for sub in sorted(ctx.config.subsystems.values(), key=lambda x: x.id):
        for psym in sub.planned_symbols:
            real_match = any(
                n.is_planned == 0
                and n.name == psym
                and ctx.is_member(nid, sub.id)
                for nid, n in ctx.nodes.items()
            )
            if real_match:
                yield CheckIssue(
                    rule="P5",
                    code="planned_already_exists",
                    severity="warning",
                    src=sub.id,
                    dst=f"{sub.id}::{psym}",
                    message=f"待建符号 {sub.id}::{psym} 已在代码中出现，应移除 planned 标记转为正常检查",
                    path=ctx.config_label,
                    confidence="确定",
                )
