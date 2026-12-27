"""Rust 的禁用库检查（K5）：依据解析器认定指到仓外的路径，而不是单条导入语句。"""

from __future__ import annotations

from collections.abc import Iterator

from codekeel.check.model import RUST_TEST_NOTE, CheckIssue, RuleContext


def _segments(path: str) -> list[str]:
    segs = path.removeprefix("::").split("::")
    return [segs[0].replace("-", "_"), *segs[1:]]


def check_rust_forbidden_libraries(ctx: RuleContext) -> Iterator[CheckIssue]:
    """K5：Rust 各层不得引用本层禁用的外部库；按路径段比较，`std::process` 命中 `std::process::Command`。"""
    hits: dict[str, list[tuple[bool, int, str, bool]]] = {}
    for rel_path, line, path, inferred, is_test in ctx.rust_external_refs:
        sub = ctx.config.subsystems.get(ctx.config.path_to_subsystem(rel_path) or "")
        forbidden = ctx.forbidden_libraries.get(sub.layer, set()) if sub and sub.layer is not None else set()
        # 更具体的条目排在前面。
        entries = sorted(((_segments(e), e) for e in forbidden), key=lambda x: (-len(x[0]), x[1]))
        segs = _segments(path)
        entry = next((e for want, e in entries if segs[: len(want)] == want), None)
        if entry is not None:
            is_test = is_test or ctx.is_rust_test(rel_path, line=line)
            hits.setdefault(rel_path, []).append((inferred, line, entry, is_test))

    for rel_path, found in sorted(hits.items()):
        sub_id = ctx.config.path_to_subsystem(rel_path)
        layer = ctx.config.subsystems[sub_id].layer
        seen: set[tuple[str, bool]] = set()
        # 确定的写法排在前面：同一依赖两处都有时只报确定的那处。
        for inferred, line, entry, is_test in sorted(found):
            if (entry, is_test) in seen:
                continue
            seen.add((entry, is_test))
            yield CheckIssue(
                rule="K5",
                code="layer_violation",
                severity="info" if is_test else "warning" if inferred else "error",
                src=rel_path,
                dst=f"ext:{entry}",
                message=f"子系统 {sub_id}(L{layer}) 禁止导入外部库 '{entry}'{RUST_TEST_NOTE if is_test else ''}",
                path=rel_path,
                line=line,
                confidence="推断" if inferred else "确定",
            )
