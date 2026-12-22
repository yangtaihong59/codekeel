"""M4 tests: tree-sitter TypeScript/TSX extractor, tsconfig/ESM resolver, and confidence honesty."""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import pytest

from codekeel.index import builder as builder_mod
from codekeel.index.builder import IndexBuilder
from codekeel.index.rollup import verify_edge_conservation
from codekeel.index.schema import open_index_db


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_tsconfig_jsonc_extends_paths_esm_remap_barrels_and_export_star_ambiguity(tmp_path: Path) -> None:
    repo = tmp_path / "ts_repo"
    # Base tsconfig with JSONC comments and trailing commas
    _write(
        repo,
        "frontend/tsconfig.base.json",
        """\
{
  // Base compiler options
  "compilerOptions": {
    "baseUrl": ".",
    "paths": {
      "@domain/*": ["src/domain/*",],
    },
  },
}
""",
    )
    # Child tsconfig extending base and adding @shared/*
    _write(
        repo,
        "frontend/tsconfig.json",
        """\
{
  /* Extend base tsconfig */
  "extends": "./tsconfig.base.json",
  "compilerOptions": {
    "paths": {
      "@domain/*": ["src/domain/*"],
      "@shared/*": ["src/shared/*"],
    },
  },
}
""",
    )
    # Domain types & ports (pure data interface vs method-declaring interface)
    _write(
        repo,
        "frontend/src/domain/contracts.mts",
        """\
export interface RunPayload {
  id: string;
  title: string;
}

export type RunId = string;

export interface RunRepository {
  load(id: RunId): Promise<RunPayload>;
  save(payload: RunPayload): Promise<void>;
}

export abstract class BaseRunner {
  abstract execute(id: RunId): void;
}
""",
    )
    # Implementation class with `implements` and `extends`
    _write(
        repo,
        "frontend/src/domain/service.mts",
        """\
import type { RunId, RunPayload, RunRepository } from "./contracts.mjs";
import { BaseRunner } from "./contracts.mjs";

export class HttpRunRepository implements RunRepository {
  async load(id: RunId): Promise<RunPayload> {
    return this.buildEmpty(id);
  }

  async save(_payload: RunPayload): Promise<void> {
    return;
  }

  private buildEmpty(id: RunId): RunPayload {
    return { id, title: "" };
  }
}

export class LocalRunner extends BaseRunner {
  execute(_id: RunId): void {
    return;
  }
}
""",
    )
    # Barrel re-export `index.mts` (direct re-export + import-then-export pattern)
    _write(
        repo,
        "frontend/src/domain/index.mts",
        """\
import type { RunId } from "./contracts.mjs";
export type { RunId };
export { HttpRunRepository, LocalRunner as DefaultRunner } from "./service.mjs";
export type { RunPayload, RunRepository } from "./contracts.mjs";
""",
    )
    # Two files exporting the same name `collide` via `export *` barrel
    _write(repo, "frontend/src/shared/a.ts", "export function collide(): number { return 1; }\n")
    _write(repo, "frontend/src/shared/b.ts", "export function collide(): number { return 2; }\n")
    _write(
        repo,
        "frontend/src/shared/ambiguous.ts",
        """\
export * from "./a.js";
export * from "./b.js";
""",
    )
    # Consumer using tsconfig `@domain/*`, `@shared/*`, inline type import, typed param, unannotated param, and TSX
    _write(
        repo,
        "frontend/src/ui/Panel.tsx",
        """\
import { type RunId, type RunPayload, DefaultRunner, HttpRunRepository } from "@domain/index";
import { collide } from "@shared/ambiguous";

export class PanelController {
  private readonly repo: HttpRunRepository;

  constructor(repo: HttpRunRepository) {
    this.repo = repo;
  }

  async refresh(id: RunId, runner: DefaultRunner, unknownObj: any, tags?: string[]): Promise<RunPayload> {
    const _clean = (tags || []).filter((t) => t.length > 0);
    const fresh = new HttpRunRepository();
    runner.execute(id);
    unknownObj.load(id);
    collide();
    const res = await this.repo.load(id);
    await fresh.save(res);
    return res;
  }
}

export function Panel(): null {
  return null;
}
""",
    )

    builder = IndexBuilder(repo)
    res = builder.build()
    assert res.parse_errors == 0

    conn = open_index_db(builder.db_path, create=False)
    try:
        # 1. Edge conservation across L0..L3 holds with 0 dropped edges
        conservation = verify_edge_conservation(conn)
        assert set(conservation) == {0, 1, 2, 3}

        # 2. Pure-data interface/type -> kind='type', method interface & abstract class -> kind='port'
        nodes = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM nodes").fetchall()}
        assert nodes["frontend/src/domain/contracts.mts::RunPayload"]["kind"] == "type"
        assert nodes["frontend/src/domain/contracts.mts::RunId"]["kind"] == "type"
        assert nodes["frontend/src/domain/contracts.mts::RunRepository"]["kind"] == "port"
        assert nodes["frontend/src/domain/contracts.mts::BaseRunner"]["kind"] == "port"
        assert nodes["frontend/src/domain/service.mts::HttpRunRepository"]["kind"] == "class"

        edges = [dict(r) for r in conn.execute("SELECT * FROM edges").fetchall()]

        def _has_edge(src: str, dst: str, kind: str, conf: str | None = None, via_sub: str | None = None) -> bool:
            for e in edges:
                if e["src"] == src and e["dst"] == dst and e["kind"] == kind:
                    if conf is not None and e["confidence"] != conf:
                        continue
                    if via_sub is not None and via_sub not in e["via"]:
                        continue
                    return True
            return False

        # 3. import type vs runtime import + ESM .mjs -> .mts + tsconfig @domain/* + barrel via
        assert _has_edge(
            "frontend/src/domain/service.mts",
            "frontend/src/domain/contracts.mts::RunPayload",
            "import_type",
            "确定",
        )
        assert _has_edge(
            "frontend/src/domain/service.mts",
            "frontend/src/domain/contracts.mts::BaseRunner",
            "import",
            "确定",
        )
        assert _has_edge(
            "frontend/src/ui/Panel.tsx",
            "frontend/src/domain/contracts.mts::RunId",
            "import_type",
            "确定",
            via_sub="frontend/src/domain/index.mts",
        )
        assert _has_edge(
            "frontend/src/ui/Panel.tsx",
            "frontend/src/domain/contracts.mts::RunPayload",
            "import_type",
            "确定",
            via_sub="frontend/src/domain/index.mts",
        )
        assert _has_edge(
            "frontend/src/ui/Panel.tsx",
            "frontend/src/domain/service.mts::LocalRunner",
            "import",
            "确定",
            via_sub="frontend/src/domain/index.mts",
        )
        assert _has_edge(
            "frontend/src/domain/index.mts",
            "frontend/src/domain/service.mts::HttpRunRepository",
            "reexport",
            "确定",
        )

        # 4. implement / inherit / use_type edges
        assert _has_edge(
            "frontend/src/domain/service.mts::HttpRunRepository",
            "frontend/src/domain/contracts.mts::RunRepository",
            "implement",
            "确定",
        )
        assert _has_edge(
            "frontend/src/domain/service.mts::LocalRunner",
            "frontend/src/domain/contracts.mts::BaseRunner",
            "inherit",
            "确定",
        )
        assert _has_edge(
            "frontend/src/ui/Panel.tsx::PanelController.refresh",
            "frontend/src/domain/contracts.mts::RunPayload",
            "use_type",
            "确定",
        )

        # 5. Call confidence honesty:
        # - this.buildEmpty(id) -> 确定
        assert _has_edge(
            "frontend/src/domain/service.mts::HttpRunRepository.load",
            "frontend/src/domain/service.mts::HttpRunRepository.buildEmpty",
            "call",
            "确定",
        )
        # - new HttpRunRepository() -> 确定
        assert _has_edge(
            "frontend/src/ui/Panel.tsx::PanelController.refresh",
            "frontend/src/domain/service.mts::HttpRunRepository",
            "call",
            "确定",
            via_sub="frontend/src/domain/index.mts",
        )
        # - typed param `runner.execute(id)` -> 推断
        assert _has_edge(
            "frontend/src/ui/Panel.tsx::PanelController.refresh",
            "frontend/src/domain/service.mts::LocalRunner.execute",
            "call",
            "推断",
        )
        # - typed class field `this.repo.load(id)` -> 推断
        assert _has_edge(
            "frontend/src/ui/Panel.tsx::PanelController.refresh",
            "frontend/src/domain/service.mts::HttpRunRepository.load",
            "call",
            "推断",
        )
        # - local const `const fresh = new HttpRunRepository(); fresh.save(res)` -> 推断
        assert _has_edge(
            "frontend/src/ui/Panel.tsx::PanelController.refresh",
            "frontend/src/domain/service.mts::HttpRunRepository.save",
            "call",
            "推断",
        )

        # 6. Ambiguous `export *` (`collide`) AND untyped `unknownObj.load(id)` -> unresolved, never guessed!
        unresolved = [dict(r) for r in conn.execute("SELECT * FROM unresolved").fetchall()]
        collide_unres = [u for u in unresolved if u["called_name"] == "collide"]
        assert collide_unres, unresolved
        assert collide_unres[0]["reason"] == "候选"
        cands = json.loads(collide_unres[0]["candidates"])
        assert set(cands) == {
            "frontend/src/shared/a.ts::collide",
            "frontend/src/shared/b.ts::collide",
        }
        # Must NOT have a guessed call edge to either a.ts::collide or b.ts::collide
        assert not any(
            e["dst"] in {"frontend/src/shared/a.ts::collide", "frontend/src/shared/b.ts::collide"}
            and e["kind"] == "call"
            for e in edges
        )

        unknown_load = [u for u in unresolved if u["called_name"] == "unknownObj.load"]
        assert unknown_load and unknown_load[0]["reason"] == "候选"
        # Parenthesized array `.filter(...)` must NOT create noisy `动态` unresolved entry
        assert not any(u["reason"] == "动态" and "filter" in u["called_name"] for u in unresolved)
    finally:
        conn.close()


def test_ts_syntax_error_recorded_honestly_and_missing_tree_sitter_warns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "broken_ts"
    _write(repo, "web/bad.ts", "export function broken( { return 1;\n")
    _write(repo, "web/good.ts", "export function ok(): number { return 42; }\n")

    builder = IndexBuilder(repo)
    res = builder.build()
    assert res.parse_errors == 1

    conn = open_index_db(builder.db_path, create=False)
    try:
        rows = {r["path"]: r["parse_error"] for r in conn.execute("SELECT path, parse_error FROM files").fetchall()}
        assert rows["web/bad.ts"] is not None
        assert rows["web/good.ts"] is None
    finally:
        conn.close()

    # Simulate missing optional `tree-sitter` dependency -> explicit non-silent warning
    monkeypatch.setattr(builder_mod, "HAS_TREE_SITTER", False)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        builder.build(force=True)
    assert any("tree-sitter" in str(w.message) for w in caught)
