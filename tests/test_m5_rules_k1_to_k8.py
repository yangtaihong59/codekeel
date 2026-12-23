"""M5 tests: Positive, negative, and boundary tests for every deterministic rule K1-K8."""

from __future__ import annotations

from pathlib import Path

from codekeel.check.runner import run_check


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# K1: schema_invalid
# ---------------------------------------------------------------------------


def test_k1_schema_invalid_positive_negative_and_boundary(tmp_path: Path) -> None:
    # Positive: valid v2 YAML passes
    good = tmp_path / "good"
    _write(
        good,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
subsystems:
  core.mod:
    layer: 0
    role: 领域
    paths: [src/core]
""",
    )
    _write(good, "src/core/a.py", "def ok() -> int:\n    return 1\n")
    res, code = run_check(good)
    assert code == 0
    assert res.data["new_errors"] == []

    # Negative: bad schema, invalid role, undefined layer
    bad = tmp_path / "bad"
    _write(
        bad,
        "codekeel.yaml",
        """\
schema: codekeel.v1
layers:
  0: {name: core, forbid: []}
subsystems:
  core.mod:
    layer: 9
    role: 评估
    paths: [src/core]
""",
    )
    _write(bad, "src/core/a.py", "def ok() -> int:\n    return 1\n")
    res_bad, code_bad = run_check(bad)
    assert code_bad == 1
    k1_errs = [e for e in res_bad.data["new_errors"] if e["rule"] == "K1"]
    assert len(k1_errs) >= 3  # schema + role + layer

    # Boundary: repo without codekeel.yaml (auto-partition) does NOT emit K1
    auto_repo = tmp_path / "auto"
    _write(auto_repo, "pkg/a.py", "def ok() -> int:\n    return 1\n")
    res_auto, code_auto = run_check(auto_repo)
    assert code_auto == 0
    assert not any(e["rule"] == "K1" for e in res_auto.data["new_errors"])


# ---------------------------------------------------------------------------
# K2: unknown_path & duplicate file ownership
# ---------------------------------------------------------------------------


def test_k2_unknown_path_positive_negative_and_boundary(tmp_path: Path) -> None:
    # Positive + Boundary: hierarchical longest-prefix child + planned:true missing path are VALID
    good = tmp_path / "good"
    _write(
        good,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: storage, forbid: []}
subsystems:
  pers.root:
    layer: 1
    role: 存储
    paths: [src/pers]
  pers.sub:
    layer: 1
    role: 存储
    paths: [src/pers/sub]
  pers.future:
    planned: true
    layer: 1
    role: 存储
    paths: [src/pers/future.py]
""",
    )
    _write(good, "src/pers/common.py", "X = 1\n")
    _write(good, "src/pers/sub/writer.py", "Y = 2\n")
    res, code = run_check(good)
    assert code == 0, res.data["new_errors"]

    # Negative: missing path on non-planned subsystem + duplicate equal-prefix ownership
    bad = tmp_path / "bad"
    _write(
        bad,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
subsystems:
  core.a:
    layer: 0
    role: 领域
    paths: [src/shared]
  core.b:
    layer: 0
    role: 领域
    paths: [src/shared]
  core.ghost:
    layer: 0
    role: 领域
    paths: [src/does_not_exist]
""",
    )
    _write(bad, "src/shared/file.py", "Z = 3\n")
    res_bad, code_bad = run_check(bad)
    assert code_bad == 1
    k2_errs = [e for e in res_bad.data["new_errors"] if e["rule"] == "K2"]
    assert any(e["src"] == "core.ghost" and e["dst"] == "src/does_not_exist" for e in k2_errs)
    assert any(e["src"] == "src/shared/file.py" and "core.a" in e["dst"] and "core.b" in e["dst"] for e in k2_errs)


# ---------------------------------------------------------------------------
# K3: duplicate_home
# ---------------------------------------------------------------------------


def test_k3_duplicate_home_positive_negative_and_boundary(tmp_path: Path) -> None:
    # Positive + Boundary: same subsystem owning object & listing it in home is NOT duplicate
    good = tmp_path / "good"
    _write(
        good,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
objects:
  state-db:
    kind: store
    owner: core.storage
    aliases: [state.sqlite3]
subsystems:
  core.storage:
    layer: 0
    role: 存储
    paths: [src/storage]
    home: [state-db, batch_commit]
  core.query:
    layer: 0
    role: 查询
    paths: [src/query]
    home: [run_summary]
""",
    )
    _write(good, "src/storage/s.py", "A = 1\n")
    _write(good, "src/query/q.py", "B = 2\n")
    res, code = run_check(good)
    assert code == 0, res.data["new_errors"]

    # Negative: concept in two homes + alias colliding with another subsystem's home
    bad = tmp_path / "bad"
    _write(
        bad,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
objects:
  state-db:
    kind: store
    owner: core.storage
    aliases: [state.sqlite3]
subsystems:
  core.storage:
    layer: 0
    role: 存储
    paths: [src/storage]
    home: [batch_commit]
  core.query:
    layer: 0
    role: 查询
    paths: [src/query]
    home: [batch_commit, state.sqlite3]
""",
    )
    _write(bad, "src/storage/s.py", "A = 1\n")
    _write(bad, "src/query/q.py", "B = 2\n")
    res_bad, code_bad = run_check(bad)
    assert code_bad == 1
    k3_srcs = {e["src"] for e in res_bad.data["new_errors"] if e["rule"] == "K3"}
    assert "batch_commit" in k3_srcs
    assert "state.sqlite3" in k3_srcs


# ---------------------------------------------------------------------------
# K4: dangling_ref & opt-in may_use
# ---------------------------------------------------------------------------


def test_k4_dangling_ref_and_opt_in_may_use(tmp_path: Path) -> None:
    repo = tmp_path / "k4_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
objects:
  orphan-db:
    kind: store
    owner: ghost.sub
subsystems:
  core.a:
    layer: 0
    role: 领域
    paths: [src/core_a]
  core.b:
    layer: 0
    role: 领域
    paths: [src/core_b]
  app.strict:
    layer: 1
    role: 用例
    paths: [src/app_strict]
    may_use: [core.a, ghost.may_use]
  app.unrestricted:
    layer: 1
    role: 用例
    paths: [src/app_free]
flows:
  F1:
    title: Main flow
    steps:
      - src/app_strict/run.py::run_strict
      - src/does_not_exist.py::missing_step
""",
    )
    _write(repo, "src/core_a/__init__.py", "")
    _write(repo, "src/core_a/mod.py", "def fa() -> int:\n    return 1\n")
    _write(repo, "src/core_b/__init__.py", "")
    _write(repo, "src/core_b/mod.py", "def fb() -> int:\n    return 2\n")
    _write(repo, "src/app_strict/__init__.py", "")
    _write(
        repo,
        "src/app_strict/run.py",
        '''\
from core_a.mod import fa
from core_b.mod import fb


def run_strict() -> int:
    """Run strict flow.

    Effects:
        write nonexistent-store

    Dispatches:
        registry -> missing_handler
    """
    return fa() + fb()
''',
    )
    # Boundary: app.unrestricted omits may_use -> allowed to import core_a and core_b freely
    _write(repo, "src/app_free/__init__.py", "")
    _write(
        repo,
        "src/app_free/run.py",
        "from core_a.mod import fa\nfrom core_b.mod import fb\n\ndef free() -> int:\n    return fa() + fb()\n",
    )

    res, code = run_check(repo)
    assert code == 1
    k4_errs = [e for e in res.data["new_errors"] if e["rule"] == "K4"]
    codes_and_dsts = {(e["code"], e["src"], e["dst"]) for e in k4_errs}

    # Dangling owner, flow step, may_use target, Dispatches target, Effects object, and undeclared may_use dep
    assert ("dangling_ref", "object:orphan-db", "ghost.sub") in codes_and_dsts
    assert ("dangling_ref", "flow:F1", "src/does_not_exist.py::missing_step") in codes_and_dsts
    assert ("dangling_ref", "app.strict", "ghost.may_use") in codes_and_dsts
    assert ("dangling_ref", "src/app_strict/run.py::run_strict", "missing_handler") in codes_and_dsts
    assert any(e["src"] == "src/app_strict/run.py::run_strict" and "nonexistent-store" in e["message"] for e in k4_errs)
    assert ("may_use_undeclared", "app.strict", "core.b") in codes_and_dsts
    # Boundary: app.unrestricted must NOT have any may_use error
    assert not any(e["src"] == "app.unrestricted" for e in k4_errs)


# ---------------------------------------------------------------------------
# K5: layer_violation (direction, forbid libs, 组合根 exemption, import_type downgrade)
# ---------------------------------------------------------------------------


def test_k5_layer_violation_direction_forbid_composition_root_and_import_type(tmp_path: Path) -> None:
    repo = tmp_path / "k5_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
library_groups:
  web: [fastapi, starlette]
  db: [sqlite3]
layers:
  0: {name: domain, forbid: [web, db]}
  1: {name: adapter, forbid: [web]}
  2: {name: interfaces, forbid: []}
subsystems:
  domain.core:
    layer: 0
    role: 领域
    paths: [src/domain]
  adapter.io:
    layer: 1
    role: 适配
    paths: [src/adapter]
  app.bootstrap:
    layer: 0
    role: 组合根
    paths: [src/bootstrap]
  web.ui:
    layer: 0
    role: 领域
    paths: [web/domain]
  web.adapter:
    layer: 1
    role: 适配
    paths: [web/adapter]
""",
    )
    _write(repo, "src/adapter/__init__.py", "")
    _write(repo, "src/adapter/client.py", "class AdapterClient:\n    def send(self) -> None:\n        pass\n")
    _write(repo, "src/domain/__init__.py", "")
    # Inner (L0) runtime import of outer (L1) + forbidden sqlite3 -> K5 ERROR
    _write(
        repo,
        "src/domain/bad.py",
        "import sqlite3\nfrom adapter.client import AdapterClient\n\ndef bad() -> AdapterClient:\n    return AdapterClient()\n",
    )
    # Boundary: Inner (L0) TYPE_CHECKING import of outer (L1) + TYPE_CHECKING sqlite3 -> WARNING ONLY!
    _write(
        repo,
        "src/domain/type_only.py",
        """\
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import fastapi
    from adapter.client import AdapterClient

def ok(x: "AdapterClient | None" = None) -> None:
    pass
""",
    )
    # Boundary: Composition root (`组合根`) at layer 0 depending on layer 1 -> EXEMPT from direction!
    _write(repo, "src/bootstrap/__init__.py", "")
    _write(
        repo,
        "src/bootstrap/wire.py",
        "from adapter.client import AdapterClient\n\ndef wire() -> AdapterClient:\n    return AdapterClient()\n",
    )
    # TypeScript: `import type` crossing upward -> WARNING ONLY (not error)
    _write(repo, "web/adapter/dto.ts", "export interface OuterDto { id: string; }\n")
    _write(
        repo,
        "web/domain/model.ts",
        'import type { OuterDto } from "../adapter/dto.js";\nexport function idOf(d: OuterDto): string { return d.id; }\n',
    )

    res, code = run_check(repo)
    assert code == 1
    k5_errs = [e for e in res.data["new_errors"] if e["rule"] == "K5"]
    k5_warns = [w for w in res.data["warnings"] if w["rule"] == "K5"]

    # Errors: bad.py -> adapter.io AND bad.py -> ext:sqlite3
    assert any(e["src"] == "src/domain/bad.py" and e["dst"] == "adapter.io" for e in k5_errs)
    assert any(e["src"] == "src/domain/bad.py" and e["dst"] == "ext:sqlite3" for e in k5_errs)

    # Boundary 1: bootstrap (`组合根`) must NOT trigger K5 layer-direction error
    assert not any(e["src"] == "src/bootstrap/wire.py" for e in k5_errs)

    # Boundary 2: TYPE_CHECKING / TS `import type` downgraded to WARNING (not in new_errors!)
    assert not any(e["src"] == "src/domain/type_only.py" for e in k5_errs)
    assert not any(e["src"] == "web/domain/model.ts" for e in k5_errs)
    assert any(w["src"] == "src/domain/type_only.py" and w["dst"] == "adapter.io" for w in k5_warns)
    assert any(w["src"] == "src/domain/type_only.py" and w["dst"] == "ext:fastapi" for w in k5_warns)
    assert any(w["src"] == "web/domain/model.ts" and w["dst"] == "web.adapter" for w in k5_warns)


# ---------------------------------------------------------------------------
# K6: write_in_read (transitive 确定 error vs 推断 warning vs clean read)
# ---------------------------------------------------------------------------


def test_k6_write_in_read_positive_negative_and_inferred_boundary(tmp_path: Path) -> None:
    repo = tmp_path / "k6_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: storage, forbid: []}
  1: {name: app, forbid: []}
objects:
  main-db:
    kind: store
    owner: pers.storage
    aliases: [main.sqlite3]
subsystems:
  pers.storage:
    layer: 0
    role: 存储
    paths: [src/storage]
  app.query:
    layer: 1
    role: 查询
    paths: [src/query]
""",
    )
    _write(repo, "src/storage/__init__.py", "")
    _write(
        repo,
        "src/storage/repo.py",
        '''\
class Store:
    def read_only(self) -> int:
        return 1

    def write_row(self, conn) -> None:
        conn.execute("INSERT INTO runs VALUES (1)")


def persist_entry(conn) -> None:
    conn.execute("INSERT INTO runs VALUES (2)")


def mid_helper(conn) -> None:
    persist_entry(conn)


def read_summary() -> int:
    return 42
''',
    )
    _write(repo, "src/query/__init__.py", "")
    _write(
        repo,
        "src/query/views.py",
        """\
from storage.repo import Store, mid_helper, read_summary


def clean_query() -> int:
    return read_summary()


def bad_transitive_query(conn) -> None:
    mid_helper(conn)


def inferred_write_query(store: Store, conn) -> None:
    store.write_row(conn)
""",
    )

    res, code = run_check(repo)
    assert code == 1
    k6_errs = [e for e in res.data["new_errors"] if e["rule"] == "K6"]
    k6_warns = [w for w in res.data["warnings"] if w["rule"] == "K6"]

    # Negative: transitive 确定 path query -> mid_helper -> persist_entry triggers K6 error
    assert any(
        e["src"] == "src/query/views.py::bad_transitive_query"
        and e["dst"] == "src/storage/repo.py::persist_entry"
        for e in k6_errs
    )
    # Positive: clean_query triggers neither error nor warning
    assert not any("clean_query" in e["src"] for e in k6_errs + k6_warns)
    # Boundary: inferred call `store.write_row` produces WARNING only (not error!)
    assert not any("inferred_write_query" in e["src"] for e in k6_errs)
    assert any("inferred_write_query" in w["src"] for w in k6_warns)


# ---------------------------------------------------------------------------
# K7: file_cycle (Tarjan SCC; excludes import_type & function-local imports)
# ---------------------------------------------------------------------------


def test_k7_file_cycle_positive_negative_and_boundaries(tmp_path: Path) -> None:
    # Negative: 2-file runtime import cycle -> K7 error
    cyc = tmp_path / "cyc"
    _write(cyc, "pkg/__init__.py", "")
    _write(cyc, "pkg/a.py", "from pkg.b import fb\n\ndef fa() -> int:\n    return fb()\n")
    _write(cyc, "pkg/b.py", "from pkg.a import fa\n\ndef fb() -> int:\n    return fa()\n")
    res_cyc, code_cyc = run_check(cyc)
    assert code_cyc == 1
    k7_errs = [e for e in res_cyc.data["new_errors"] if e["rule"] == "K7"]
    assert len(k7_errs) == 1
    assert "pkg/a.py" in k7_errs[0]["dst"] and "pkg/b.py" in k7_errs[0]["dst"]

    # Boundary 1: TYPE_CHECKING cycle -> NOT a K7 error
    tc = tmp_path / "tc"
    _write(tc, "pkg/__init__.py", "")
    _write(
        tc,
        "pkg/a.py",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from pkg.b import B\nclass A:\n    pass\n",
    )
    _write(tc, "pkg/b.py", "from pkg.a import A\nclass B:\n    pass\n")
    res_tc, code_tc = run_check(tc)
    assert code_tc == 0
    assert not any(e["rule"] == "K7" for e in res_tc.data["new_errors"])

    # Boundary 2: Function-local import cycle -> NOT a K7 error
    loc = tmp_path / "loc"
    _write(loc, "pkg/__init__.py", "")
    _write(loc, "pkg/a.py", "from pkg.b import fb\ndef fa() -> int:\n    return 1\n")
    _write(loc, "pkg/b.py", "def fb() -> int:\n    from pkg.a import fa\n    return fa()\n")
    res_loc, code_loc = run_check(loc)
    assert code_loc == 0
    assert not any(e["rule"] == "K7" for e in res_loc.data["new_errors"])

    # Boundary 3: TypeScript `import type` cycle -> NOT a K7 error
    ts_tc = tmp_path / "ts_tc"
    _write(ts_tc, "web/a.ts", 'import type { B } from "./b.js";\nexport interface A { b?: B; }\n')
    _write(ts_tc, "web/b.ts", 'import { type A } from "./a.js";\nexport interface B { a?: A; }\n')
    res_ts, code_ts = run_check(ts_tc)
    assert code_ts == 0
    assert not any(e["rule"] == "K7" for e in res_ts.data["new_errors"])


# ---------------------------------------------------------------------------
# K8: private_import (cross-subsystem `_name`; excludes same-sub & `__dunder__`)
# ---------------------------------------------------------------------------


def test_k8_private_import_positive_negative_and_boundaries(tmp_path: Path) -> None:
    repo = tmp_path / "k8_repo"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core.mod:
    layer: 0
    role: 领域
    paths: [src/core]
  app.mod:
    layer: 1
    role: 用例
    paths: [src/app]
""",
    )
    _write(repo, "src/core/__init__.py", "")
    _write(
        repo,
        "src/core/impl.py",
        '__version__ = "1.0"\n_secret_var = 99\n\ndef _private_fn() -> int:\n    return 1\n\ndef public_fn() -> int:\n    return _private_fn()\n',
    )
    # Positive / Boundary 1: Same-subsystem private import is ALLOWED
    _write(repo, "src/core/peer.py", "from core.impl import _private_fn\ndef peer() -> int:\n    return _private_fn()\n")
    # Boundary 2: Cross-subsystem dunder import `__version__` is ALLOWED
    _write(repo, "src/app/__init__.py", "")
    _write(repo, "src/app/good.py", "from core.impl import __version__, public_fn\nV = __version__\n")
    # Negative: Cross-subsystem import of `_private_fn` and `_secret_var` -> K8 ERROR
    _write(
        repo,
        "src/app/bad.py",
        "from core.impl import _private_fn\nfrom core.impl import _secret_var\ndef bad() -> int:\n    return _private_fn() + _secret_var\n",
    )

    res, code = run_check(repo)
    assert code == 1
    k8_errs = [e for e in res.data["new_errors"] if e["rule"] == "K8"]
    assert any(e["src"] == "src/app/bad.py" and "_private_fn" in e["dst"] for e in k8_errs)
    assert any(e["src"] == "src/app/bad.py" and "_secret_var" in e["dst"] for e in k8_errs)
    assert not any(e["src"] == "src/core/peer.py" for e in k8_errs)
    assert not any(e["src"] == "src/app/good.py" for e in k8_errs)


def test_k8_tests_and_tools_are_hints_but_production_stays_an_error(tmp_path: Path) -> None:
    repo = tmp_path / "k8_tools"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core.mod: {layer: 0, role: 领域, paths: [src/core]}
  app.mod: {layer: 1, role: 用例, paths: [src/app]}
  ops.jobs: {layer: 1, role: 工具, paths: [ops]}
""",
    )
    # `_fn` 走符号连接，`_var` 走导入语句：两条判定路径都要降级。
    use_core = "from core.impl import _fn\nfrom core.impl import _var\n"
    _write(repo, "src/core/impl.py", "_var = 1\n\ndef _fn():\n    return 1\n")
    _write(repo, "ops/job.py", use_core + "\ndef _step():\n    return 1\n")
    _write(repo, "src/app/test_api.py", use_core)
    _write(repo, "src/app/api.py", use_core + "from ops.job import _step\n")

    res, code = run_check(repo)
    assert code == 1

    def k8(key: str) -> set[tuple[str, str]]:
        return {(i["src"], i["dst"].split("::")[1]) for i in res.data[key] if i["rule"] == "K8"}

    # 降级只看导入方：生产代码反过来依赖工具的私有符号，仍是错误。
    assert k8("new_errors") == {("src/app/api.py", n) for n in ("_fn", "_var", "_step")}
    assert k8("infos") == {(src, n) for src in ("ops/job.py", "src/app/test_api.py") for n in ("_fn", "_var")}
    assert k8("warnings") == set()
    messages = {i["src"]: i["message"] for i in res.data["infos"]}
    assert "工具子系统，降为提示" in messages["ops/job.py"]
    assert "测试文件，降为提示" in messages["src/app/test_api.py"]


def test_k8_importer_outside_every_subsystem_stays_an_error(tmp_path: Path) -> None:
    repo = tmp_path / "k8_unowned"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
subsystems:
  core.mod: {layer: 0, role: 领域, paths: [src/core]}
""",
    )
    _write(repo, "src/core/impl.py", "_var = 1\n\ndef _fn():\n    return 1\n")
    _write(repo, "scripts/job.py", "from core.impl import _fn\nfrom core.impl import _var\n")

    # 不属于任何子系统就没有角色可依，不能猜它是工具。
    res, code = run_check(repo)
    assert code == 1
    k8 = {(i["src"], i["dst"].split("::")[1]) for i in res.data["new_errors"] if i["rule"] == "K8"}
    assert k8 == {("scripts/job.py", "_fn"), ("scripts/job.py", "_var")}


def test_k8_blames_the_imported_name_in_the_module_it_is_imported_from(tmp_path: Path) -> None:
    repo = tmp_path / "k8_targets"
    _write(
        repo,
        "codekeel.yaml",
        """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core.mod: {layer: 0, role: 领域, paths: [src/core]}
  app.mod: {layer: 1, role: 用例, paths: [src/app]}
""",
    )
    _write(
        repo,
        "src/core/__init__.py",
        "from .impl import _fn\nfrom .impl import _fn as shown\nfrom .impl import public as _alias\n_pkg_var = 1\n",
    )
    _write(
        repo,
        "src/core/impl.py",
        "_var = 1\n\ndef _fn():\n    return 1\n\ndef public():\n    return 1\n\ndef zeta():\n    return 1\n",
    )
    _write(repo, "src/core/sub.py", "X = 1\n")
    _write(repo, "src/core/_hidden.py", "X = 1\n")
    # 同一条语句里的其他名称（zeta、sub）排在后面，不能替私有名称顶罪。
    _write(repo, "src/app/mixed.py", "from core.impl import _fn, _var, zeta\n")
    _write(repo, "src/app/package.py", "from core import _alias, _fn, _hidden, _pkg_var, sub\n")
    # core 用公开名称 shown 对外提供 `_fn`，按公开名称导入不算越界。
    _write(repo, "src/app/facade.py", "from core import shown\n")

    res, code = run_check(repo)
    assert code == 1
    k8 = sorted((i["src"], i["dst"]) for i in res.data["new_errors"] if i["rule"] == "K8")
    assert k8 == [
        ("src/app/mixed.py", "src/core/impl.py::_fn"),
        ("src/app/mixed.py", "src/core/impl.py::_var"),
        ("src/app/package.py", "src/core/__init__.py::_alias"),
        ("src/app/package.py", "src/core/__init__.py::_pkg_var"),
        ("src/app/package.py", "src/core/_hidden.py::_hidden"),
        ("src/app/package.py", "src/core/impl.py::_fn"),
    ]
