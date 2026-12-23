"""Deterministic architectural rules K1-K8 (Section 7) and planned:true pre-flight checks (Section 8.1)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from codekeel.config import SCHEMA_V2, VALID_ROLES, CodeKeelConfig, normalize_rel_path
from codekeel.index.rollup import ancestor_at_level, build_parent_map
from codekeel.index.schema import NodeRecord

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")


@dataclass(frozen=True)
class CheckIssue:
    rule: str  # K1..K8 or P1..P5 (planned preflight) or NOTE
    code: str
    severity: str  # error | warning | info
    src: str
    dst: str
    message: str
    path: str = ""
    line: int = 0
    confidence: str = "确定"
    baselined: bool = False

    def triple(self) -> tuple[str, str, str]:
        return (self.rule, self.src, self.dst)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "code": self.code,
            "severity": self.severity,
            "src": self.src,
            "dst": self.dst,
            "message": self.message,
            "path": self.path,
            "line": self.line,
            "confidence": self.confidence,
            "baselined": self.baselined,
        }


def validate_yaml_k1(yaml_path: Path) -> list[CheckIssue]:
    """Run K1 (`schema_invalid`) directly against raw `codekeel.yaml` so all schema errors are reported."""
    issues: list[CheckIssue] = []
    rel_name = yaml_path.name
    try:
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        issues.append(
            CheckIssue(
                rule="K1",
                code="schema_invalid",
                severity="error",
                src=rel_name,
                dst="yaml",
                message=f"codekeel.yaml 解析失败：{exc}",
                path=rel_name,
            )
        )
        return issues

    if not isinstance(raw, dict):
        issues.append(
            CheckIssue(
                rule="K1",
                code="schema_invalid",
                severity="error",
                src=rel_name,
                dst="root",
                message="codekeel.yaml 根节点必须是映射对象",
                path=rel_name,
            )
        )
        return issues

    schema = raw.get("schema")
    if schema != SCHEMA_V2:
        issues.append(
            CheckIssue(
                rule="K1",
                code="schema_invalid",
                severity="error",
                src=rel_name,
                dst="schema",
                message=f"schema 无效或缺失：{schema!r}，必须为 {SCHEMA_V2!r}",
                path=rel_name,
            )
        )

    raw_layers = raw.get("layers")
    valid_layer_nums: set[int] = set()
    if not isinstance(raw_layers, dict) or not raw_layers:
        issues.append(
            CheckIssue(
                rule="K1",
                code="schema_invalid",
                severity="error",
                src=rel_name,
                dst="layers",
                message="缺少必填字段 layers 或 layers 为空",
                path=rel_name,
            )
        )
    else:
        for k, spec in raw_layers.items():
            try:
                num = int(k)
            except (TypeError, ValueError):
                issues.append(
                    CheckIssue(
                        rule="K1",
                        code="schema_invalid",
                        severity="error",
                        src=rel_name,
                        dst=f"layers.{k}",
                        message=f"层号 {k!r} 必须是整数",
                        path=rel_name,
                    )
                )
                continue
            valid_layer_nums.add(num)
            if not isinstance(spec, dict) or not spec.get("name"):
                issues.append(
                    CheckIssue(
                        rule="K1",
                        code="schema_invalid",
                        severity="error",
                        src=rel_name,
                        dst=f"layers.{num}",
                        message=f"第 {num} 层缺少 name 字段",
                        path=rel_name,
                    )
                )

    raw_subs = raw.get("subsystems")
    if not isinstance(raw_subs, dict) or not raw_subs:
        issues.append(
            CheckIssue(
                rule="K1",
                code="schema_invalid",
                severity="error",
                src=rel_name,
                dst="subsystems",
                message="缺少必填字段 subsystems 或 subsystems 为空",
                path=rel_name,
            )
        )
    else:
        for sid, spec in sorted(raw_subs.items()):
            if not isinstance(spec, dict):
                issues.append(
                    CheckIssue(
                        rule="K1",
                        code="schema_invalid",
                        severity="error",
                        src=str(sid),
                        dst="subsystem",
                        message=f"子系统 {sid} 必须是映射对象",
                        path=rel_name,
                    )
                )
                continue
            # 显式 null 表示“尚未指定”，合法；漏写字段才是错误。
            role = spec.get("role")
            role_unspecified = "role" in spec and role is None
            if not role_unspecified and (not isinstance(role, str) or role not in VALID_ROLES):
                issues.append(
                    CheckIssue(
                        rule="K1",
                        code="schema_invalid",
                        severity="error",
                        src=str(sid),
                        dst=f"role:{role}",
                        message=f"子系统 {sid} 的角色 {role!r} 不在 10 个固定角色集合内",
                        path=rel_name,
                    )
                )
            if "layer" not in spec:
                issues.append(
                    CheckIssue(
                        rule="K1",
                        code="schema_invalid",
                        severity="error",
                        src=str(sid),
                        dst="layer:missing",
                        message=f"子系统 {sid} 缺少 layer 字段",
                        path=rel_name,
                    )
                )
            elif spec["layer"] is not None:
                try:
                    lnum = int(spec["layer"])
                except (TypeError, ValueError):
                    issues.append(
                        CheckIssue(
                            rule="K1",
                            code="schema_invalid",
                            severity="error",
                            src=str(sid),
                            dst=f"layer:{spec['layer']}",
                            message=f"子系统 {sid} 的 layer={spec['layer']!r} 必须是整数",
                            path=rel_name,
                        )
                    )
                else:
                    if valid_layer_nums and lnum not in valid_layer_nums:
                        issues.append(
                            CheckIssue(
                                rule="K1",
                                code="schema_invalid",
                                severity="error",
                                src=str(sid),
                                dst=f"layer:{lnum}",
                                message=f"子系统 {sid} 引用了未定义的层号 {lnum}",
                                path=rel_name,
                            )
                        )

    return issues


def _load_nodes_map(conn: sqlite3.Connection) -> dict[str, NodeRecord]:
    rows = conn.execute(
        """
        SELECT id, parent, level, kind, lang, path,
               line_start, line_end, name, signature,
               is_public, is_planned, summary, summary_source
        FROM nodes
        """
    ).fetchall()
    return {
        str(r["id"]): NodeRecord(
            id=str(r["id"]),
            parent=r["parent"],
            level=int(r["level"]),
            kind=str(r["kind"]),
            lang=str(r["lang"]),
            path=str(r["path"]),
            line_start=int(r["line_start"]),
            line_end=int(r["line_end"]),
            name=str(r["name"]),
            signature=str(r["signature"]),
            is_public=int(r["is_public"]),
            is_planned=int(r["is_planned"]),
            summary=str(r["summary"]),
            summary_source=str(r["summary_source"]),
        )
        for r in rows
    }


def _load_facts_by_path(conn: sqlite3.Connection) -> dict[str, tuple[str, dict[str, Any]]]:
    """Return `{rel_path: (lang, facts_dict)}` from `file_facts`."""
    out: dict[str, tuple[str, dict[str, Any]]] = {}
    for row in conn.execute("SELECT path, facts_json FROM file_facts").fetchall():
        try:
            raw = json.loads(row["facts_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(raw, dict) and "lang" in raw and "facts" in raw:
            out[str(row["path"])] = (str(raw["lang"]), dict(raw["facts"]))
        elif isinstance(raw, dict):
            out[str(row["path"])] = ("python", raw)
    return out


def _is_private_symbol_name(name: str) -> bool:
    if not name or not name.startswith("_"):
        return False
    return not (name.startswith("__") and name.endswith("__"))


def _tarjan_sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    """Deterministic iterative Tarjan SCC returning sorted components of size >= 2."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    all_nodes = sorted(set(graph.keys()) | {dst for dsts in graph.values() for dst in dsts})
    for start in all_nodes:
        if start in indices:
            continue
        call_stack: list[tuple[str, list[str], int]] = [(start, sorted(graph.get(start, ())), 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, nbrs, idx = call_stack[-1]
            if idx < len(nbrs):
                call_stack[-1] = (v, nbrs, idx + 1)
                w = nbrs[idx]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, sorted(graph.get(w, ())), 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) >= 2:
                        sccs.append(sorted(comp))

    sccs.sort(key=lambda c: tuple(c))
    return sccs


def _resolve_ref_node(
    ref: str,
    nodes: dict[str, NodeRecord],
    config: CodeKeelConfig,
    parents: dict[str, str | None],
    levels: dict[str, int],
) -> tuple[str | None, str | None]:
    """Resolve a reference string (`sub::Sym`, `path::qual`, or `sub_id`) to `(node_id, sub_id)`.

    Returns `(resolved_id_or_None, owning_subsystem_or_None)`.
    """
    if ref in nodes:
        sub = ancestor_at_level(ref, 1, parents, levels) if levels.get(ref, 0) >= 1 else None
        return ref, sub
    if ref in config.subsystems:
        return ref, ref
    if "::" in ref:
        prefix, sym_name = ref.split("::", 1)
        if prefix in config.subsystems:
            # Check real non-planned symbols inside `prefix` matching `sym_name`
            for nid, n in nodes.items():
                if (
                    n.is_planned == 0
                    and n.name == sym_name
                    and levels.get(nid, 0) >= 2
                    and ancestor_at_level(nid, 1, parents, levels) == prefix
                ):
                    return nid, prefix
    return None, None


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


def evaluate_rules(
    conn: sqlite3.Connection,
    config: CodeKeelConfig,
    repo_root: Path,
) -> list[CheckIssue]:
    """Evaluate all 8 deterministic rules K1..K8 and Section 8.1 planned:true pre-flight checks."""
    issues: list[CheckIssue] = []
    nodes = _load_nodes_map(conn)
    parents, levels = build_parent_map(conn)
    facts_by_path = _load_facts_by_path(conn)
    file_paths = [
        str(r["path"]) for r in conn.execute("SELECT path FROM files ORDER BY path").fetchall()
    ]
    edge_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT src, dst, kind, confidence, path, line, via FROM edges ORDER BY path, line, src, dst"
        ).fetchall()
    ]
    note_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT node_id, tag, text, line FROM notes ORDER BY node_id, line, tag"
        ).fetchall()
    ]

    cfg_path_label = config.config_path or "codekeel.yaml"
    has_yaml = not config.auto_partitioned

    # ------------------------------------------------------------------
    # K2: unknown_path (missing path for non-planned subsystem OR duplicate file ownership)
    # ------------------------------------------------------------------
    if has_yaml:
        non_planned_subs = [s for s in config.subsystems.values() if not s.planned]
        for sub in sorted(non_planned_subs, key=lambda s: s.id):
            if not sub.paths:
                issues.append(
                    CheckIssue(
                        rule="K2",
                        code="unknown_path",
                        severity="error",
                        src=sub.id,
                        dst="paths:empty",
                        message=f"非待建子系统 {sub.id} 未声明 paths",
                        path=cfg_path_label,
                    )
                )
                continue
            for p in sub.paths:
                target = repo_root / p
                matched_files = [
                    fp for fp in file_paths if fp == p or fp.startswith(p + "/")
                ]
                if not target.exists() and not matched_files:
                    issues.append(
                        CheckIssue(
                            rule="K2",
                            code="unknown_path",
                            severity="error",
                            src=sub.id,
                            dst=p,
                            message=f"非待建子系统 {sub.id} 的路径 {p} 不存在且无匹配文件",
                            path=cfg_path_label,
                        )
                    )

        # Duplicate ownership: two non-planned subsystems claim the same file with equal longest prefix
        for fp in file_paths:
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
                issues.append(
                    CheckIssue(
                        rule="K2",
                        code="unknown_path",
                        severity="error",
                        src=fp,
                        dst=", ".join(owners_sorted),
                        message=f"文件 {fp} 同时归属于多个子系统：{', '.join(owners_sorted)}",
                        path=fp,
                    )
                )

    # ------------------------------------------------------------------
    # K3: duplicate_home (same concept or object alias owned by >= 2 subsystems)
    # ------------------------------------------------------------------
    if has_yaml:
        concept_owners: dict[str, list[tuple[str, str]]] = {}  # norm -> [(sub_id, orig)]
        for sub in sorted(config.subsystems.values(), key=lambda s: s.id):
            for h in sub.home:
                key = h.strip().lower()
                if key:
                    concept_owners.setdefault(key, []).append((sub.id, h))
        for obj_name, obj in sorted(config.objects.items()):
            for tok in (obj_name, *obj.aliases):
                key = tok.strip().lower()
                if key:
                    concept_owners.setdefault(key, []).append((obj.owner, tok))

        for _, entries in sorted(concept_owners.items()):
            distinct_subs = sorted({sid for sid, _ in entries})
            if len(distinct_subs) >= 2:
                orig = entries[0][1]
                issues.append(
                    CheckIssue(
                        rule="K3",
                        code="duplicate_home",
                        severity="error",
                        src=orig,
                        dst=", ".join(distinct_subs),
                        message=f"概念/别名 '{orig}' 同时归属于多个子系统：{', '.join(distinct_subs)}",
                        path=cfg_path_label,
                    )
                )

    # ------------------------------------------------------------------
    # K4: dangling_ref (flows, may_use, objects.owner, implements, wired_by,
    #     planned_uses, Dispatches, Effects unknown object) + opt-in may_use enforcement
    # ------------------------------------------------------------------
    if has_yaml:
        for obj_name, obj in sorted(config.objects.items()):
            if obj.owner not in config.subsystems:
                issues.append(
                    CheckIssue(
                        rule="K4",
                        code="dangling_ref",
                        severity="error",
                        src=f"object:{obj_name}",
                        dst=obj.owner,
                        message=f"对象 {obj_name} 的 owner '{obj.owner}' 不存在",
                        path=cfg_path_label,
                    )
                )

        for fid, flow in sorted(config.flows.items()):
            for step in flow.steps:
                resolved_id, _ = _resolve_ref_node(step, nodes, config, parents, levels)
                if resolved_id is None:
                    issues.append(
                        CheckIssue(
                            rule="K4",
                            code="dangling_ref",
                            severity="error",
                            src=f"flow:{fid}",
                            dst=step,
                            message=f"流程 {fid} 步骤 '{step}' 指向不存在的目标",
                            path=cfg_path_label,
                        )
                    )

        for sub in sorted(config.subsystems.values(), key=lambda s: s.id):
            if sub.may_use is not None:
                for target_sub in sub.may_use:
                    if target_sub not in config.subsystems:
                        issues.append(
                            CheckIssue(
                                rule="K4",
                                code="dangling_ref",
                                severity="error",
                                src=sub.id,
                                dst=target_sub,
                                message=f"子系统 {sub.id} 的 may_use 引用了不存在的子系统 '{target_sub}'",
                                path=cfg_path_label,
                            )
                        )
            if sub.wired_by is not None and sub.wired_by not in config.subsystems:
                issues.append(
                    CheckIssue(
                        rule="K4",
                        code="dangling_ref",
                        severity="error",
                        src=sub.id,
                        dst=sub.wired_by,
                        message=f"子系统 {sub.id} 的 wired_by 指向不存在的子系统 '{sub.wired_by}'",
                        path=cfg_path_label,
                    )
                )
            for impl_ref in sub.implements:
                rid, _ = _resolve_ref_node(impl_ref, nodes, config, parents, levels)
                if rid is None:
                    issues.append(
                        CheckIssue(
                            rule="K4",
                            code="dangling_ref",
                            severity="error",
                            src=sub.id,
                            dst=impl_ref,
                            message=f"子系统 {sub.id} 的 implements 指向不存在的目标 '{impl_ref}'",
                            path=cfg_path_label,
                        )
                    )
            for use_ref in sub.planned_uses:
                rid, _ = _resolve_ref_node(use_ref, nodes, config, parents, levels)
                if rid is None:
                    issues.append(
                        CheckIssue(
                            rule="K4",
                            code="dangling_ref",
                            severity="error",
                            src=sub.id,
                            dst=use_ref,
                            message=f"子系统 {sub.id} 的 planned_uses 指向不存在的目标 '{use_ref}'",
                            path=cfg_path_label,
                        )
                    )

        # Opt-in `may_use` enforcement (Section 6)
        seen_may_use: set[tuple[str, str, str]] = set()
        for e in edge_rows:
            if e["kind"] not in ("call", "import", "import_type", "reexport", "inherit", "implement", "register", "use_type"):
                continue
            src, dst = str(e["src"]), str(e["dst"])
            if src not in levels or dst not in levels:
                continue
            src_sub = ancestor_at_level(src, 1, parents, levels) if levels[src] >= 1 else ""
            dst_sub = ancestor_at_level(dst, 1, parents, levels) if levels[dst] >= 1 else ""
            if not src_sub or not dst_sub or src_sub == dst_sub:
                continue
            sub_cfg = config.subsystems.get(src_sub)
            if sub_cfg is None or sub_cfg.may_use is None or dst_sub not in config.subsystems:
                continue
            if dst_sub not in sub_cfg.may_use:
                conf = str(e["confidence"])
                is_type_only = e["kind"] in ("import_type", "use_type")
                sev = "error" if (conf == "确定" and not is_type_only) else "warning"
                key = (src_sub, dst_sub, sev)
                if key in seen_may_use:
                    continue
                seen_may_use.add(key)
                issues.append(
                    CheckIssue(
                        rule="K4",
                        code="may_use_undeclared",
                        severity=sev,
                        src=src_sub,
                        dst=dst_sub,
                        message=f"子系统 {src_sub} 实际依赖 {dst_sub}，但未在 may_use 中声明（{e['path']}:{e['line']}）",
                        path=str(e["path"]),
                        line=int(e["line"]),
                        confidence=conf,
                    )
                )

    # K4 on docstring/TSDoc Dispatches & unregistered Effects objects (works even without may_use)
    declared_dispatches_by_src: dict[str, set[str]] = {}
    for e in edge_rows:
        if e["kind"] == "call" and e["confidence"] == "声明":
            declared_dispatches_by_src.setdefault(str(e["src"]), set()).add(str(e["dst"]))

    for nt in note_rows:
        nid = str(nt["node_id"])
        tag = str(nt["tag"])
        text = str(nt["text"])
        ln = int(nt["line"])
        n_path = nodes[nid].path if nid in nodes else ""
        if tag == "diag:unknown_effect_object":
            issues.append(
                CheckIssue(
                    rule="K4",
                    code="dangling_ref",
                    severity="error",
                    src=nid,
                    dst=text,
                    message=text,
                    path=n_path,
                    line=ln,
                )
            )
        elif tag == "Dispatches" and "->" in text:
            _, rhs = text.split("->", 1)
            for raw_t in rhs.split(","):
                tgt = raw_t.strip()
                if not tgt:
                    continue
                if tgt in nodes or tgt in config.subsystems:
                    continue
                local_id = f"{n_path}::{tgt}" if n_path else ""
                if local_id in nodes:
                    continue
                if any(
                    dst == tgt or dst.endswith((f"::{tgt}", f".{tgt}"))
                    for dst in declared_dispatches_by_src.get(nid, ())
                ):
                    continue
                issues.append(
                    CheckIssue(
                        rule="K4",
                        code="dangling_ref",
                        severity="error",
                        src=nid,
                        dst=tgt,
                        message=f"Dispatches 指向不存在的目标 '{tgt}'",
                        path=n_path,
                        line=ln,
                    )
                )

    # ------------------------------------------------------------------
    # K5: layer_violation (inner -> outer dependency OR forbidden external library)
    # ------------------------------------------------------------------
    if has_yaml and config.layers:
        seen_k5_dir: set[tuple[str, str, str]] = set()
        for e in edge_rows:
            if e["kind"] not in ("call", "import", "import_type", "reexport", "inherit", "implement", "register", "use_type"):
                continue
            src, dst = str(e["src"]), str(e["dst"])
            if src not in levels or dst not in levels:
                continue
            src_sub_id = ancestor_at_level(src, 1, parents, levels) if levels[src] >= 1 else ""
            dst_sub_id = ancestor_at_level(dst, 1, parents, levels) if levels[dst] >= 1 else ""
            if not src_sub_id or not dst_sub_id or src_sub_id == dst_sub_id:
                continue
            src_sub = config.subsystems.get(src_sub_id)
            dst_sub = config.subsystems.get(dst_sub_id)
            if src_sub is None or dst_sub is None:
                continue
            # Composition root is exempt from K5 layer-direction check (Section 7)
            if src_sub.role == "组合根":
                continue
            if src_sub.layer is None or dst_sub.layer is None:
                continue
            if src_sub.layer < dst_sub.layer:
                conf = str(e["confidence"])
                is_type_only = e["kind"] in ("import_type", "use_type")
                sev = "warning" if (is_type_only or conf != "确定") else "error"
                k5_src = str(e["path"]) or src
                k5_dst = dst_sub_id
                dedup = (k5_src, k5_dst, sev)
                if dedup in seen_k5_dir:
                    continue
                seen_k5_dir.add(dedup)
                kind_note = "（仅类型导入，降为警告）" if is_type_only else ""
                issues.append(
                    CheckIssue(
                        rule="K5",
                        code="layer_violation",
                        severity=sev,
                        src=k5_src,
                        dst=k5_dst,
                        message=(
                            f"内层 {src_sub_id}(L{src_sub.layer}) 依赖外层 {dst_sub_id}(L{dst_sub.layer})"
                            f" via {e['kind']} -> {dst}{kind_note}"
                        ),
                        path=str(e["path"]),
                        line=int(e["line"]),
                        confidence=conf,
                    )
                )

        # Forbidden external libraries per layer
        forbidden_by_layer: dict[int, set[str]] = {}
        for lnum, lcfg in config.layers.items():
            pkgs: set[str] = set()
            for grp in lcfg.forbid:
                if grp in config.library_groups:
                    pkgs.update(config.library_groups[grp])
                else:
                    pkgs.add(grp)
            forbidden_by_layer[lnum] = pkgs

        # Track resolved internal import lines so we don't flag repo-internal modules as external libs
        internal_imp_lines: set[tuple[str, int]] = {
            (str(e["path"]), int(e["line"]))
            for e in edge_rows
            if e["kind"] in ("import", "import_type", "reexport")
        }

        seen_k5_lib: set[tuple[str, str, str]] = set()
        for rel_path, (lang, facts) in sorted(facts_by_path.items()):
            sub_id = config.path_to_subsystem(rel_path)
            if sub_id is None or sub_id not in config.subsystems:
                continue
            sub_cfg = config.subsystems[sub_id]
            forbid_pkgs = forbidden_by_layer.get(sub_cfg.layer, set()) if sub_cfg.layer is not None else set()
            if not forbid_pkgs:
                continue

            for imp in facts.get("imports", ()):
                line_no = int(imp.get("line", 0))
                is_type_only = bool(imp.get("is_type_only", False))
                if lang == "python":
                    if int(imp.get("level", 0)) > 0:
                        continue
                    mod = str(imp.get("module") or "")
                    if not mod:
                        continue
                    root_pkg = mod.split(".", 1)[0]
                    if (rel_path, line_no) in internal_imp_lines:
                        continue
                else:
                    mod = str(imp.get("module") or "")
                    if not mod or mod.startswith((".", "/")):
                        continue
                    if (rel_path, line_no) in internal_imp_lines:
                        continue
                    if mod.startswith("@"):
                        parts = mod.split("/")
                        root_pkg = "/".join(parts[:2]) if len(parts) >= 2 else mod
                    else:
                        root_pkg = mod.split("/", 1)[0]

                if root_pkg in forbid_pkgs:
                    sev = "warning" if is_type_only else "error"
                    dst_label = f"ext:{root_pkg}"
                    dkey = (rel_path, dst_label, sev)
                    if dkey in seen_k5_lib:
                        continue
                    seen_k5_lib.add(dkey)
                    note = "（仅类型导入，降为警告）" if is_type_only else ""
                    issues.append(
                        CheckIssue(
                            rule="K5",
                            code="layer_violation",
                            severity=sev,
                            src=rel_path,
                            dst=dst_label,
                            message=(
                                f"子系统 {sub_id}(L{sub_cfg.layer}) 禁止导入外部库 '{root_pkg}'{note}"
                            ),
                            path=rel_path,
                            line=line_no,
                            confidence="确定",
                        )
                    )

    # ------------------------------------------------------------------
    # K6: write_in_read (查询 subsystem reaching 存储 write via 确定 edges)
    # ------------------------------------------------------------------
    if has_yaml:
        query_subs = {sid for sid, s in config.subsystems.items() if s.role == "查询"}
        storage_subs = {sid for sid, s in config.subsystems.items() if s.role == "存储"}

        if query_subs:
            certain_write_sinks: set[str] = set()
            soft_write_sinks: set[str] = set()

            # 1. Explicit `write` edges in index
            for e in edge_rows:
                if e["kind"] == "write":
                    src = str(e["src"])
                    if e["confidence"] == "确定":
                        certain_write_sinks.add(src)
                    else:
                        soft_write_sinks.add(src)

            # 2. Functions/methods inside `存储` subsystems with static AST `write` effect
            for rel_path, (_, facts) in facts_by_path.items():
                sub_id = config.path_to_subsystem(rel_path)
                if sub_id not in storage_subs:
                    continue
                for sym in facts.get("symbols", ()):
                    effs = sym.get("detected_effects", ())
                    if "write" in effs:
                        nid = f"{rel_path}::{sym['qualname']}"
                        if nid in nodes:
                            certain_write_sinks.add(nid)

            # Build adjacency lists for reachability (call / register / write)
            adj_certain: dict[str, list[tuple[str, str, int]]] = {}
            adj_all: dict[str, list[tuple[str, str, int]]] = {}
            for e in edge_rows:
                if e["kind"] not in ("call", "register", "write"):
                    continue
                src, dst = str(e["src"]), str(e["dst"])
                entry = (dst, str(e["path"]), int(e["line"]))
                adj_all.setdefault(src, []).append(entry)
                if e["confidence"] == "确定":
                    adj_certain.setdefault(src, []).append(entry)

            query_nodes = sorted(
                nid
                for nid, n in nodes.items()
                if n.kind in ("function", "method", "file")
                and levels.get(nid, 0) >= 2
                and ancestor_at_level(nid, 1, parents, levels) in query_subs
            )

            def _bfs_find_sink(
                start: str,
                adj: dict[str, list[tuple[str, str, int]]],
                sinks: set[str],
            ) -> tuple[str, list[str]] | None:
                if start in sinks:
                    return start, [start]
                visited = {start}
                q: deque[tuple[str, list[str]]] = deque([(start, [start])])
                while q:
                    cur, trail = q.popleft()
                    for nxt, _, _ in adj.get(cur, ()):
                        if nxt in visited:
                            continue
                        new_trail = [*trail, nxt]
                        if nxt in sinks:
                            return nxt, new_trail
                        visited.add(nxt)
                        q.append((nxt, new_trail))
                return None

            reported_k6_error: set[tuple[str, str]] = set()
            for qn in query_nodes:
                hit = _bfs_find_sink(qn, adj_certain, certain_write_sinks)
                if hit is not None:
                    sink, trail = hit
                    reported_k6_error.add((qn, sink))
                    qnode = nodes[qn]
                    issues.append(
                        CheckIssue(
                            rule="K6",
                            code="write_in_read",
                            severity="error",
                            src=qn,
                            dst=sink,
                            message=f"查询子系统节点 {qn} 沿确定连接可达写操作 {sink}（路径：{' -> '.join(trail[:4])}）",
                            path=qnode.path,
                            line=qnode.line_start,
                            confidence="确定",
                        )
                    )
                    continue
                # Check soft reachability via 推断/声明 edges or declared write sinks -> warning only
                all_sinks = certain_write_sinks | soft_write_sinks
                soft_hit = _bfs_find_sink(qn, adj_all, all_sinks)
                if soft_hit is not None:
                    sink, trail = soft_hit
                    if (qn, sink) not in reported_k6_error:
                        qnode = nodes[qn]
                        issues.append(
                            CheckIssue(
                                rule="K6",
                                code="write_in_read",
                                severity="warning",
                                src=qn,
                                dst=sink,
                                message=(
                                    f"查询子系统节点 {qn} 经推断/声明连接可能到达写操作 {sink}"
                                    f"（路径：{' -> '.join(trail[:4])}）"
                                ),
                                path=qnode.path,
                                line=qnode.line_start,
                                confidence="推断",
                            )
                        )

    # ------------------------------------------------------------------
    # K7: file_cycle (Tarjan SCC >= 2 on top-level runtime imports only)
    # ------------------------------------------------------------------
    file_graph: dict[str, set[str]] = {}
    for e in edge_rows:
        if e["kind"] not in ("import", "reexport") or e["confidence"] != "确定":
            continue
        src = str(e["src"])
        dst = str(e["dst"])
        # Strictly module top-level imports (`src` is a file node; excludes function-local imports)
        if src not in nodes or nodes[src].kind != "file":
            continue
        if dst not in nodes:
            continue
        dst_file = nodes[dst].path
        if not dst_file or dst_file == src or dst_file not in nodes or nodes[dst_file].kind != "file":
            continue
        file_graph.setdefault(src, set()).add(dst_file)

    for scc in _tarjan_sccs(file_graph):
        cycle_label = " -> ".join(scc)
        issues.append(
            CheckIssue(
                rule="K7",
                code="file_cycle",
                severity="error",
                src=scc[0],
                dst=cycle_label,
                message=f"模块顶层运行时导入形成循环（{len(scc)} 个文件）：{cycle_label} -> {scc[0]}",
                path=scc[0],
                line=1,
                confidence="确定",
            )
        )

    # ------------------------------------------------------------------
    # K8: private_import (cross-subsystem import of `_name`, excluding `__dunder__`)
    # ------------------------------------------------------------------
    seen_k8: set[tuple[str, str]] = set()
    for e in edge_rows:
        if e["kind"] not in ("import", "import_type", "reexport"):
            continue
        src, dst = str(e["src"]), str(e["dst"])
        if src not in levels or dst not in levels:
            continue
        src_sub = ancestor_at_level(src, 1, parents, levels) if levels[src] >= 1 else ""
        dst_sub = ancestor_at_level(dst, 1, parents, levels) if levels[dst] >= 1 else ""
        if not src_sub or not dst_sub or src_sub == dst_sub:
            continue
        if "::" in dst:
            sym_name = dst.split("::", 1)[1].rsplit(".", 1)[-1]
            if _is_private_symbol_name(sym_name):
                src_file = str(e["path"]) or src
                key = (src_file, dst)
                if key not in seen_k8:
                    seen_k8.add(key)
                    sev = "error" if e["confidence"] == "确定" else "warning"
                    issues.append(
                        CheckIssue(
                            rule="K8",
                            code="private_import",
                            severity=sev,
                            src=src_file,
                            dst=dst,
                            message=f"跨子系统（{src_sub} -> {dst_sub}）导入私有符号 {dst}",
                            path=src_file,
                            line=int(e["line"]),
                            confidence=str(e["confidence"]),
                        )
                    )

    # Also catch Python `from other_sub.mod import _priv_var` where `_priv_var` fell back to module file edge
    file_imp_target_by_line: dict[tuple[str, int], str] = {
        (str(e["path"]), int(e["line"])): str(e["dst"])
        for e in edge_rows
        if e["kind"] in ("import", "import_type", "reexport")
    }
    for rel_path, (lang, facts) in sorted(facts_by_path.items()):
        if lang != "python":
            continue
        src_sub = ancestor_at_level(rel_path, 1, parents, levels) if rel_path in levels and levels[rel_path] >= 1 else ""
        if not src_sub:
            continue
        for imp in facts.get("imports", ()):
            if not imp.get("is_from"):
                continue
            imp_name = str(imp.get("name") or "")
            if not _is_private_symbol_name(imp_name):
                continue
            ln = int(imp.get("line", 0))
            dst = file_imp_target_by_line.get((rel_path, ln))
            if not dst or dst not in levels:
                continue
            dst_sub = ancestor_at_level(dst, 1, parents, levels) if levels[dst] >= 1 else ""
            if not dst_sub or dst_sub == src_sub:
                continue
            dst_id = dst if "::" in dst else f"{dst}::{imp_name}"
            key = (rel_path, dst_id)
            if key not in seen_k8:
                seen_k8.add(key)
                issues.append(
                    CheckIssue(
                        rule="K8",
                        code="private_import",
                        severity="error",
                        src=rel_path,
                        dst=dst_id,
                        message=f"跨子系统（{src_sub} -> {dst_sub}）导入私有名称 {dst_id}",
                        path=rel_path,
                        line=ln,
                        confidence="确定",
                    )
                )

    # ------------------------------------------------------------------
    # Section 8.1: planned: true Merged-Graph Pre-Flight Checks
    # ------------------------------------------------------------------
    if has_yaml:
        issues.extend(_evaluate_planned_preflight(config, nodes, parents, levels, edge_rows, repo_root, file_paths))

    return issues


def _evaluate_planned_preflight(
    config: CodeKeelConfig,
    nodes: dict[str, NodeRecord],
    parents: dict[str, str | None],
    levels: dict[str, int],
    edge_rows: list[dict[str, Any]],
    repo_root: Path,
    file_paths: list[str],
) -> list[CheckIssue]:
    """Run all 5 Section 8.1 `planned: true` merged-graph pre-flight checks."""
    issues: list[CheckIssue] = []
    cfg_path_label = config.config_path or "codekeel.yaml"
    planned_subs = [s for s in sorted(config.subsystems.values(), key=lambda x: x.id) if s.planned]
    has_any_planned = bool(planned_subs) or any(
        s.planned_uses or s.planned_symbols or s.implements for s in config.subsystems.values()
    )
    if not has_any_planned:
        return issues

    # 1. Run K5 layer-direction check across planned_uses & implements edges
    for sub in sorted(config.subsystems.values(), key=lambda x: x.id):
        if sub.role == "组合根":
            continue
        for ref in (*sub.planned_uses, *sub.implements):
            _, target_sub_id = _resolve_ref_node(ref, nodes, config, parents, levels)
            if target_sub_id is None or target_sub_id == sub.id:
                continue
            target_sub = config.subsystems.get(target_sub_id)
            if target_sub is None:
                continue
            if sub.layer is None or target_sub.layer is None:
                continue
            if sub.layer < target_sub.layer:
                issues.append(
                    CheckIssue(
                        rule="K5",
                        code="planned_layer_violation",
                        severity="error",
                        src=sub.id,
                        dst=ref,
                        message=(
                            f"待建连接违反层级方向：内层 {sub.id}(L{sub.layer}) 计划依赖外层 "
                            f"{target_sub_id}(L{target_sub.layer}) ({ref})"
                        ),
                        path=cfg_path_label,
                        confidence="确定",
                    )
                )

    # 2. Every planned_symbol consumed by planned_uses or real code must have >= 1 implementer
    planned_sym_ids: set[str] = {
        nid for nid, n in nodes.items() if n.is_planned == 1 and n.kind == "planned_symbol"
    }
    consumed_planned_syms: set[str] = set()
    for sub in config.subsystems.values():
        for ref in sub.planned_uses:
            if ref in planned_sym_ids:
                consumed_planned_syms.add(ref)
    for e in edge_rows:
        if str(e["dst"]) in planned_sym_ids:
            consumed_planned_syms.add(str(e["dst"]))

    implemented_targets: set[str] = set()
    for sub in config.subsystems.values():
        for impl_ref in sub.implements:
            implemented_targets.add(impl_ref)
            rid, _ = _resolve_ref_node(impl_ref, nodes, config, parents, levels)
            if rid:
                implemented_targets.add(rid)
    for e in edge_rows:
        if e["kind"] == "implement":
            implemented_targets.add(str(e["dst"]))

    for psym_id in sorted(consumed_planned_syms):
        if psym_id not in implemented_targets:
            issues.append(
                CheckIssue(
                    rule="P2",
                    code="planned_unimplemented_port",
                    severity="error",
                    src=psym_id,
                    dst="implements:missing",
                    message=f"待建端口 {psym_id} 已被计划使用，但没有任何子系统或类声明实现它",
                    path=cfg_path_label,
                    confidence="确定",
                )
            )

    # 3. Every planned subsystem declaring `implements` must declare `wired_by` pointing to `组合根`
    for sub in planned_subs:
        if not sub.implements:
            continue
        if not sub.wired_by:
            issues.append(
                CheckIssue(
                    rule="P3",
                    code="planned_unwired_adapter",
                    severity="error",
                    src=sub.id,
                    dst="wired_by:missing",
                    message=f"待建实现子系统 {sub.id} 声明了 implements，但缺少 wired_by 装配目标",
                    path=cfg_path_label,
                    confidence="确定",
                )
            )
        else:
            wire_sub = config.subsystems.get(sub.wired_by)
            if wire_sub is not None and wire_sub.role != "组合根":
                issues.append(
                    CheckIssue(
                        rule="P3",
                        code="planned_unwired_adapter",
                        severity="error",
                        src=sub.id,
                        dst=sub.wired_by,
                        message=(
                            f"待建实现子系统 {sub.id} 的 wired_by 指向 {sub.wired_by}（角色为 {wire_sub.role}），"
                            "必须指向角色为 组合根 的子系统"
                        ),
                        path=cfg_path_label,
                        confidence="确定",
                    )
                )

    # 4. Planned `home` similarity candidates against existing concepts/aliases (exact dupes already caught by K3)
    existing_concepts: list[tuple[str, str]] = []
    for sub in config.subsystems.values():
        if not sub.planned:
            for h in sub.home:
                existing_concepts.append((sub.id, h))
    for obj_name, obj in config.objects.items():
        for tok in (obj_name, *obj.aliases):
            existing_concepts.append((obj.owner, tok))

    for sub in planned_subs:
        for ph in sub.home:
            similar: list[str] = []
            for esub, eh in existing_concepts:
                if esub == sub.id:
                    continue
                if _are_similar_concepts(ph, eh):
                    similar.append(f"{esub}:{eh}")
            if similar:
                shown = ", ".join(sorted(set(similar))[:5])
                issues.append(
                    CheckIssue(
                        rule="P4",
                        code="planned_similar_home",
                        severity="info",
                        src=sub.id,
                        dst=ph,
                        message=f"待建概念 '{ph}' 与已有概念相似，请人工确认是否重复：{shown}",
                        path=cfg_path_label,
                        confidence="声明",
                    )
                )

    # 5. Planned paths or planned_symbols that already exist in real code -> prompt to remove planned flag
    for sub in planned_subs:
        for p in sub.paths:
            exists_on_disk = (repo_root / p).exists() or any(
                fp == p or fp.startswith(p + "/") for fp in file_paths
            )
            if exists_on_disk:
                issues.append(
                    CheckIssue(
                        rule="P5",
                        code="planned_already_exists",
                        severity="warning",
                        src=sub.id,
                        dst=p,
                        message=f"待建路径 {p} 已在代码中出现，应移除 planned 标记转为正常检查",
                        path=cfg_path_label,
                        confidence="确定",
                    )
                )

    for sub in sorted(config.subsystems.values(), key=lambda x: x.id):
        for psym in sub.planned_symbols:
            real_match = any(
                n.is_planned == 0
                and n.name == psym
                and levels.get(nid, 0) >= 2
                and ancestor_at_level(nid, 1, parents, levels) == sub.id
                for nid, n in nodes.items()
            )
            if real_match:
                issues.append(
                    CheckIssue(
                        rule="P5",
                        code="planned_already_exists",
                        severity="warning",
                        src=sub.id,
                        dst=f"{sub.id}::{psym}",
                        message=f"待建符号 {sub.id}::{psym} 已在代码中出现，应移除 planned 标记转为正常检查",
                        path=cfg_path_label,
                        confidence="确定",
                    )
                )

    return issues
