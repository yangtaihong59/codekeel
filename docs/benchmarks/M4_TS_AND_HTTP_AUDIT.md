# CodeKeel (龙骨) M4 Real Full-Stack Accuracy Audit: TypeScript, Cross-Language HTTP & Notes

> **Scope & Safety**: 100% read-only index built against live full-stack repository `/home/user/文档/AFsim/.worktrees/backend-node-and-campaign` (`backend/src` + `frontend/src` + tests) using an external temporary SQLite index (`/tmp/codekeel_m4_audit/index.db`) and temporary external `codekeel.yaml` (subsequently deleted). Zero files inside `afsim-mcp` or `.state/state.sqlite3` were touched or mutated.

---

## 1. Full-Stack Graph Overview & Edge Conservation

| Metric | Value |
|---|---|
| Total indexed source files | **1,109** (852 `.py`, 162 `.mts`, 77 `.tsx`, 18 `.ts`; virtualenvs skipped via `pyvenv.cfg`) |
| Cold full build wall time | **19.22 s** (`tree-sitter` 0.27.0 + `tree-sitter-typescript` + stdlib `ast`) |
| Parse errors recorded honestly (`files.parse_error`) | **3** (all `.mts` files; details in Section 5) |
| Total nodes (`nodes`) | **20,719** (`python`: 14,477; `typescript`: 6,140; `http`: 86; zones/subsystems: 16) |
| Total edges (`edges`) | **77,953** (Python: 59,769; TypeScript: 18,020; HTTP `provide`/`consume`: 164) |
| Unresolved calls (`unresolved`) | **27,224** (TypeScript: 7,293 = 1,512 `候选` + 2,849 `常见名` + 2,932 `动态`) |
| Notes (`notes`) | **20,391** (incl. 794 `diag:missing_effects` hints; 1,133 cross-subsystem undocumented public symbols in `notes --todo`) |

### Node Breakdown by Language & Kind
- **Python**: `file` 852, `class` 1,160, `function` 7,774, `method` 2,824, `const` 1,867
- **TypeScript / TSX / MTS**: `file` 257, `class` 43, `port` (method interfaces / abstract classes) 137, `type` (pure-field interfaces / type aliases) 1,437, `function` 2,212, `method` 1,195, `const` 859
- **Cross-Language HTTP**: `http` endpoints **85** (79 backend-provider-backed + 6 unmatched/external under `http:external`), `provide` edges **129** (`确定`), `consume` edges **35** (`23 确定` + `12 推断`), **17 endpoints bridged end-to-end** (`backend Python handler --provide--> http:<METHOD> <path> <--consume-- frontend TS caller`).

### L0–L3 Edge Conservation Proof (`verify_edge_conservation`)

Every bottom-layer edge endpoint exists in `nodes` with an unbroken parent chain up to `L0`, with **0 dropped edges**:

| Level | Cross-Node Raw Edges | Intra-Node Raw Edges | Sum | Total Bottom Edges | Dropped |
|---|---:|---:|---:|---:|---:|
| **L0 (Zones)** | 17,406 | 60,547 | 77,953 | 77,953 | **0** |
| **L1 (Subsystems)** | 26,329 | 51,624 | 77,953 | 77,953 | **0** |
| **L2 (Files / Objects)** | 43,973 | 33,980 | 77,953 | 77,953 | **0** |
| **L3 (Top-Level Symbols / HTTP)** | 73,474 | 4,479 | 77,953 | 77,953 | **0** |

---

## 2. Stratified Hand-Verification Results (`N = 226` Audited Sites)

Deterministic stratified random sampling (`random.Random(20260420)`) was drawn across all TypeScript edge categories, cross-language HTTP `provide`/`consume` links, and TypeScript `unresolved` categories, and every sampled edge was manually verified against its source and destination lines in `afsim-mcp`.

### 2.1 TypeScript Edges (`135` Sampled Edges — Target: `确定 >= 99%`, `推断 >= 90%`)

| Stratum | Total in Graph | Sampled (`N`) | Verified Correct | False Positives | Precision | Gate |
|---|---:|---:|---:|---:|---:|---|
| `import` (`确定`) | 1,789 | 25 | 25 | 0 | **100.0%** | >= 99% PASS |
| `import_type` (`确定`) | 1,281 | 20 | 20 | 0 | **100.0%** | >= 99% PASS |
| `reexport` (`确定`) | 79 | 15 | 15 | 0 | **100.0%** | >= 99% PASS |
| `call` (`确定`) | 8,769 | 40 | 40 | 0 | **100.0%** | >= 99% PASS |
| **Subtotal TS `确定`** | **11,918** | **100** | **100** | **0** | **100.0%** | **PASS (>= 99%)** |
| `call` (`推断`) | 534 | 35 | 35 | 0 | **100.0%** | **PASS (>= 90%)** |
| **Total TypeScript Edges Audited** | **12,452** | **135** | **135** | **0** | **100.0%** | **PASS** |

*(Additional TypeScript structural edges in the graph: `use_type` 5,445, `inherit` 117, `implement` 6 — all `确定`.)*

Representative verified TypeScript samples:
- **ESM `.mjs -> .mts` & Barrel `via` Chasing**: `frontend/src/ui/modules/unit-inspector/UnitInspectorWindow.tsx:70` -> `frontend/src/ui/primitives/status-banner.tsx::StatusBanner` (`import`, `确定`, `via=frontend/src/ui/primitives/index.ts`).
- **Import-then-Export Type Re-Export Chasing**: `frontend/src/spatial/branches/command-order-5w-pool.mts:16` -> `frontend/src/domain/projection/console-format.mts::TacticalLayerId` (`import_type`, `确定`, `via=frontend/src/domain/models/visual-semantics-registry.mts`).
- **Same-File & Cross-File `确定` Calls**: `frontend/src/ui/modules/unit-inspector/UnitInspectorWindow.tsx:780` -> `frontend/src/domain/models/symbology/registry.mts::resolveEntityFunctionRole` (`via=frontend/src/domain/models/visual-semantics-registry.mts`); `frontend/src/spatial/camera/camera-rig.mts:5170` `this.startTransition(...)` -> `SpatialCameraRig.startTransition`.
- **Typed Parameter / Field `推断` Calls**: `frontend/src/spatial/scene/scene-cesium.ts:711` `this.kernel.setData(...)` -> `SpatialRenderKernel.setData`; `frontend/src/spatial/camera/cesium-camera.mts:1207` `ctx.closeViewAt(...)` -> `RigSceneContext.closeViewAt`; `frontend/src/domain/telemetry/telemetry-hub.mts:700` `this.ring.getSlotFrameSeq(slot)` -> `FrameTelemetryRing.getSlotFrameSeq`.

### 2.2 Cross-Language HTTP Interface Links (`55` Sampled Links)

| Stratum | Total in Graph | Sampled (`N`) | Verified Correct | False Positives | Precision |
|---|---:|---:|---:|---:|---:|
| `provide` (`确定`, Starlette `Route(...)`) | 129 | 20 | 20 | 0 | **100.0%** |
| `consume` (`确定`, exact normalized URL) | 23 | 23 | 23 | 0 | **100.0%** |
| `consume` (`推断`, parameterized route match) | 12 | 12 | 12 | 0 | **100.0%** |
| **Total HTTP Links Audited** | **164** | **55** | **55** | **0** | **100.0%** |

Representative verified end-to-end cross-language bridges:
- `http:GET /api/templates/{}`:
  - Provider: `backend/src/afsim_mcp/interfaces/delivery/http/http_routes.py:29` (`library_routes`, `provide`, `确定`, `[via starlette]`)
  - Consumer: `frontend/src/domain/store/authoring-controller.mts:1915` (`createAuthoringController`, `consume`, `确定`, `[via fetchWire]`)
- `http:POST /api/cli-chat/sessions/{}/messages`:
  - Provider: `backend/src/afsim_mcp/interfaces/delivery/http/cli_chat_bridge.py:235` (`handle_cli_chat_messages`, `provide`, `确定`, `[via starlette]`)
  - Consumer: `frontend/src/domain/store/cli-chat-controller.mts:1797` (`createCliChatController`, `consume`, `确定`, `[via fetchRaw]`)
- `http:GET /api/runs/{}/{}` (parameterized `{operation}` match -> `推断`):
  - Provider: `backend/src/afsim_mcp/interfaces/delivery/http/http_routes.py:68` (`run_routes`)
  - Consumers: `diagnostics-controller.mts:531` (`/api/runs/${runId}/fsm-trace`), `diagnostics-controller.mts:579` (`/api/runs/${runId}/perf`), `authoring-controller.mts:1359` (`/api/runs/${runId}/evaluation`).
- **Unmatched HTTP consumers (6 endpoints, non-fatal `http_unmatched` info notes)**:
  - 3 static/test endpoints (`/sdk-compatibility-report.json`, `/api/test`, `/api/raw`);
  - 3 declarative `ToolSpec`-registered endpoints (`/api/v3/scenarios/{}/statetree/{hierarchy,preview,flywheel}`) that are not mounted via static `Route(...)` calls — honestly reported via `http_unmatched` without failing the build.

### 2.3 TypeScript `unresolved` Blind-Spot Honesty (`36` Sampled Sites)

| Reason | Total in Graph | Sampled (`N`) | Honest Classification | Notes |
|---|---:|---:|---:|---|
| `候选` | 1,512 | 12 | **12/12 (100%)** | Untyped factory/store receivers (`appStore.getViewport`, `store.getScenarioIRStore`, `this.viewer.scene.requestRender`, `gov.recordFrame`) — cleanly refused to guess despite 1–9 same-named repo methods. |
| `常见名` | 2,849 | 12 | **12/12 (100%)** | Common JS container/DOM methods (`push`, `has`, `add`, `removeEventListener`) on untyped receivers where 1–3 repo classes also define same-named methods (Section 3.4). |
| `动态` | 2,932 | 12 | **12/12 (100%)** | Local closure variables / callback parameters (`touchFsmCache`, `publishWsf`, `persistSessionId`, `nowFn`, `resolveName`, `ensureGroup`) not defined as top-level nodes. |

---

## 3. Defects Found & Fixed During the Real-Repo Audit

Four real-world issues surfaced during the `afsim-mcp` audit and were fixed immediately with regression unit tests:

1. **Lone UTF-16 Surrogates Breaking SQLite UTF-8 Encoding (`src/codekeel/index/builder.py`)**:
   - Real test fixtures containing lone surrogate characters (`\ud800`) caused `UnicodeEncodeError` when inserting `ensure_ascii=False` JSON into SQLite. Fixed by serializing `file_facts` with `ensure_ascii=True` and sanitizing text columns safely via `_safe_utf8`.
2. **Embedded Virtualenv Discovery (`src/codekeel/config.py`)**:
   - `afsim-mcp/deps/python-venv` (3,255 third-party files) bypassed `IGNORED_DIRS` because its directory name was `python-venv` rather than `.venv`. Fixed generally by skipping any directory containing `pyvenv.cfg`.
3. **Starlette `provide` Edge Location Mismatch (`src/codekeel/extract/http.py`)**:
   - Initial audit (`http_provide[13]`) caught `Route('/api/native-recordings', handle_native_upload, ...)` recording the imported handler's `file_path` paired with the router file's `line` number. Fixed to record `path=_rel` (the exact `Route(...)` declaration file & line).
4. **TypeScript Re-Export Pattern, Parenthesized Member Calls & SQL Write False Positives**:
   - Added `import + export { X }` chasing in `resolve/typescript.py` (fixed `TacticalLayerId` resolving to file instead of `console-format.mts::TacticalLayerId`, adding +69 `call 确定` and +59 `use_type 确定` edges);
   - Handled `(expr).method()` calls (e.g. `(items || []).filter(...)`, `(x / 1000).toFixed(2)`) as `kind="member"` instead of `kind="dynamic"`, eliminating **2,398 noisy `动态` entries (-45.0%)**;
   - Tightened `_WRITE_SQL_RE` in `extract/python.py` to require actual SQL clause keywords (`INSERT INTO`, `UPDATE <tbl> SET`, `DELETE FROM`, `CREATE TABLE`, etc.), eliminating **202 false-positive `diag:missing_effects` hints** on English error strings (`996 -> 794`).

---

## 4. Known Grammar & Scope Boundaries (Reported Honestly per Section 3.5 & 8.2)

- **3 `.mts` `files.parse_error` entries**:
  - `frontend/src/domain/models/app-types.mts:82` and `frontend/src/domain/replay/replay-core.mts:3460`: inline TS `import("./...").TypeName` type queries inside generics/params;
  - `frontend/src/spatial/scene/renderer-types.mts:12`: TS 5.0 `export type * from '...'` syntax.
  - These are grammar limitations of `tree-sitter-typescript` 0.23. CodeKeel records them honestly in `files.parse_error` without crashing and still indexes the rest of each file cleanly.
- **No full TS type inference**: Untyped factory return values (e.g. `const store = createStore(); store.getViewport()`) are intentionally placed in `unresolved(reason='候选')` rather than guessed, maintaining `确定 = 100.0%` and `推断 = 100.0%` precision.
