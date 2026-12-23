# CodeKeel (龙骨) M7 Real C++ & AFSIM 2.9 Precision Audit

> **Scope & Safety**: 100% static read-only index built against the staged native **AFSIM 2.9** C++ source tree (`/home/user/文档/AFsim/shared-data/afsim-290-src`, 17,200 C/C++ files, 3,863,475 LOC) using `tree-sitter` 0.27.0 + `tree-sitter-cpp` 0.23.4. Zero files inside `afsim-mcp` or live service state were touched.

---

## 1. Full AFSIM 2.9 C++ Graph Overview & Edge Conservation

| Metric | Value |
|---|---|
| Total indexed C/C++ source & header files | **17,200** (0 unassigned across 17 configured subsystems in `codekeel.yaml`) |
| Total indexed C/C++ LOC | **3,863,475** |
| Cold full build wall time | **32.53 s** (`IndexBuilder.build(force=True)`, SQLite DB `760.9 MB`) |
| Crashes / unhandled exceptions | **0** |
| Parse errors recorded honestly (`files.parse_error`) | **4,958** (`3,885` in auto-generated `wsf_oms_uci` XML/C++ schema headers, ~`324` in Qt `signals:`/`slots:` GUI headers; `core/wsf` 91.2% zero-error, `core/wsf_mil` 92.8% zero-error) |
| Total nodes (`nodes`) | **204,826** |
| Total edges (`edges`) | **422,117** |
| Unresolved calls (`unresolved`) | **141,610** (`80,938 候选` + `58,744 常见名` + `1,928 动态`) |

### Node Breakdown by Kind
- `method`: **157,418** (header declarations unified onto canonical `.cpp` definitions where implemented; inline & pure-virtual declarations anchored on `.hpp`)
- `file`: **17,200**
- `class`: **13,358**
- `function`: **10,875** (including synthesized `UT_DEFINE_SCRIPT_METHOD*` implementation anchors)
- `wsf_script`: **4,610** virtual UtScript contract nodes (`wsf_script:<ScriptClass>.<MethodName>`)
- `type`: **1,130** (`enum` / `using` type aliases)
- `wsf_type`: **209** virtual WSF component type nodes (`wsf_type:WSF_*`)
- `subsystem`: **17**, `object`: **5**, `zone`: **4**

### Edge Breakdown by Kind & Confidence
- `use_type` (`确定`): **119,120**
- `call` (`确定`): **114,625**
- `call` (`推断`): **110,848**
- `import` (`确定`, intra-repo `#include`): **62,396**
- `inherit` (`确定`): **9,635**
- `provide` (`确定`, `wsf_type:` + `wsf_script:`): **5,493** (`414 wsf_type` + `5,079 wsf_script`)

### L0–L3 Edge Conservation Proof (`verify_edge_conservation`)

Every bottom-layer edge endpoint exists in `nodes` with an unbroken parent chain up to `L0`, with **0 dropped edges**:

| Level | Cross-Node Raw Edges | Intra-Node Raw Edges | Sum | Total Bottom Edges | Dropped |
|---|---:|---:|---:|---:|---:|
| **L0 (Zones)** | 110,896 | 311,221 | 422,117 | 422,117 | **0** |
| **L1 (Subsystems)** | 116,352 | 305,765 | 422,117 | 422,117 | **0** |
| **L2 (Files / Objects)** | 316,993 | 105,124 | 422,117 | 422,117 | **0** |
| **L3 (Top-Level Symbols / Bridges)** | 342,186 | 79,931 | 422,117 | 422,117 | **0** |

---

## 2. `codekeel orient` Query Latency Benchmark (`< 1 s` Gate)

Measured against the live 204,826-node / 422,117-edge SQLite index using indexed Tier 1/2 SQL lookups, SQL-backed `render_l4`, and SQL-backed `compute_impact`:

| Query | Status | Wall Time | Resolved Target |
|---|---|---:|---|
| `WsfSimulation` | `ok` | **0.562 s** | `core/wsf/source/WsfSimulation.hpp::WsfSimulation` (L108-691, 2,107 callers) |
| `WsfPlatform` | `ok` | **0.569 s** | `core/wsf/source/WsfPlatform.hpp::WsfPlatform` (L108-695, 6 base classes) |
| `WsfRoadMover` | `ok` | **0.510 s** | `core/wsf/source/mover/WsfRoadMover.hpp::WsfRoadMover` (L31-134, inherits `WsfGroundMover`) |
| `WsfGroundMover` | `ok` | **0.519 s** | `core/wsf/source/mover/WsfGroundMover.hpp::WsfGroundMover` (L24-38, inherits `WsfWaypointMover`) |
| `WsfGraduatedLethality` | `ok` | **0.509 s** | `core/wsf_mil/source/weapon/WsfGraduatedLethality.hpp::WsfGraduatedLethality` (L35-130) |
| `WsfGuidanceProgram` | `ok` | **0.500 s** | `core/wsf_mil/source/processor/WsfGuidanceProgram.hpp::WsfGuidanceProgram` (L50-129) |
| `wsf_script:WsfPlatform.DamageFactor` | `ok` | **0.488 s** | `core/wsf/source/script/WsfScriptPlatformClass.cpp:1500` (`double WsfPlatform.DamageFactor()`) |
| `WsfRoadMover::Initialize` | `ok` | **0.502 s** | `core/wsf/source/mover/WsfRoadMover.cpp:565-627` (canonical `.cpp` implementation!) |

All 8 targets pass `< 1 s` (`0.488–0.569 s`) with `status=ok`.

---

## 3. Stratified Manual Precision Audit (`N = 100` Resolved Edges + `15` Unresolved Sites)

Deterministic stratified random sampling (`random.Random(20261224)`) was drawn across all C++ edge strata and AFSIM WSF/UtScript bridge `provide` edges. Every sampled edge was manually verified against both its exact source line and target definition line in `/home/user/文档/AFsim/shared-data/afsim-290-src`.

### 3.1 Resolved Edges (`N = 100` Audited Sites)

| Stratum | Total in Graph | Sampled (`N`) | Verified Correct | False Positives | Precision | Gate |
|---|---:|---:|---:|---:|---:|---|
| `import` (`确定`, `#include`) | 62,396 | 15 | 15 | 0 | **100.0%** | >= 99% PASS |
| `inherit` (`确定`) | 9,635 | 15 | 15 | 0 | **100.0%** | >= 99% PASS |
| `use_type` (`确定`) | 119,120 | 10 | 10 | 0 | **100.0%** | >= 99% PASS |
| `call` (`确定`) | 114,625 | 20 | 20 | 0 | **100.0%** | >= 99% PASS |
| **Subtotal C++ `确定`** | **305,776** | **60** | **60** | **0** | **100.0%** | **PASS (>= 99%)** |
| `call` (`推断`) | 110,848 | 20 | 20 | 0 | **100.0%** | **PASS (>= 90%)** |
| `provide` (`wsf_type:`, `确定`) | 414 | 10 | 10 | 0 | **100.0%** | **PASS (100%)** |
| `provide` (`wsf_script:`, `确定`) | 5,079 | 10 | 10 | 0 | **100.0%** | **PASS (100%)** |
| **Total Audited Resolved Edges** | **422,117** | **100** | **100** | **0** | **100.0%** | **PASS** |

Representative verified samples:
- **Intra-repo `#include` (`确定`)**: `warlock/plugins/Orbit/source/OrbitSimEvents.cpp:19` (`#include "orbit/WkfAttachmentOrbit.hpp"`) -> `tools/wkf/common/source/orbit/WkfAttachmentOrbit.hpp`; `wsf_plugins/wsf_iads_c2_lib/source/WsfBMAssessEngagements.hpp:17` (`#include <UtInputBlock.hpp>`) -> `tools/util/source/UtInputBlock.hpp`.
- **Inheritance (`确定`)**: `core/wsf_mil/source/WsfESA_AntennaPattern.hpp:66` (`ESA_Data : public WsfAntennaPattern::BaseData`) -> `core/wsf/source/WsfAntennaPattern.hpp::WsfAntennaPattern::BaseData`; `tools/wkf/common/source/visual_effect/WkfVisualEffectsPrefObject.hpp:28` (`VisualEffectsPrefObject : public wkf::PrefObjectT<...>`) -> `tools/wkf/core/source/WkfPrefObject.hpp::wkf::PrefObjectT`.
- **Static / Non-Virtual Calls (`确定`)**: `tools/tracking_filters/source/OrbitDeterminationKalmanFilter.cpp:488` (`KalmanFilter::ComputePredictedStateCovariance(aDt)`) -> `tools/tracking_filters/source/KalmanFilter.cpp:930`; `core/wsf_mil/source/sensor/WsfBeamDirector.cpp:238` (`ComputeAspect(targetVecWCS, az, el)`) -> `tools/util/source/UtEntityPart.cpp:314`; `core/wsf/source/WsfZoneDefinition.cpp:2489` (`WithinRadialBounds(...)`) -> `core/wsf/source/WsfZoneDefinition.cpp:2291`.
- **Typed Member / Chained Return-Type Calls (`推断`)**: `core/wsf_mil/source/processor/WsfFusionCenter.cpp:691` (`GetPlatform()->GetTrackManager()`) -> `core/wsf/source/WsfPlatform.cpp:1443` (`via=GetPlatform()->WsfPlatform`); `core/wsf_mil/source/WsfMilCommTypes.cpp:34` (`wsf::comm::Types::Get(aScenario).AddCoreType(...)`) -> `core/wsf/source/WsfObjectTypeList.hpp:102`; `core/wsf/source/event_pipe/WsfEventPipeInterface.cpp:3602` (`aMoverPtr->GetPlatform()`) -> `core/wsf/source/WsfPlatformPart.hpp:107`; `wsf_plugins/wsf_iads_c2_lib/source/WsfScriptAssetManagerClass.cpp:337` (`IADSC2SimulationExtension::Find(...)->GetLogger()`) -> `wsf_plugins/wsf_iads_c2_lib/source/WsfBMMOELogger.cpp:674`.
- **WSF Type `provide` (`确定`)**: `core/wsf_mil/source/WsfMil.cpp:913` (`WsfMoverTypes::Get(scenario).AddCoreType("WSF_SUBSURFACE_MOVER", ut::make_unique<WsfSubsurfaceMover>(scenario))`) -> `wsf_type:WSF_SUBSURFACE_MOVER`; `core/wsf/source/sensor/WsfSensorTypes.cpp:84` (`AddCoreType("WSF_PASSIVE_SENSOR", ut::make_unique<WsfPassiveSensor>(aScenario))`) -> `wsf_type:WSF_PASSIVE_SENSOR`.
- **UtScript `provide` with `AddMethod` Alias Unification (`确定`)**: `core/wsf/source/script/WsfScriptPlatformClass.cpp:2682` (`UT_DEFINE_SCRIPT_METHOD(WsfScriptPlatformClass, WsfPlatform, GoToPoint_2, ...)`) -> `wsf_script:WsfPlatform.GoToPoint`; `core/wsf/source/WsfImage.cpp:429` (`ObjectCount`) -> `wsf_script:WsfImage.Count`; `core/wsf_mil/source/script/WsfScriptGuidanceComputerClass.cpp:567` (`SetProportionalNavigationLimitAngle_2`) -> `wsf_script:WsfGuidanceComputer.SetProportionalNavigationLimitAngle`.

### 3.2 Unresolved Blind-Spot Honesty (`N = 15` Sampled Sites)

| Reason | Total in Graph | Sampled (`N`) | Honest Classification | Representative Sites |
|---|---:|---:|---:|---|
| `候选` | 80,938 | 5 | **5/5 (100%)** | Multi-hop chains (`aPlatformPtr->GetSimulation()->GetSimTime()`, `GetScenario().GetScriptTypes()->Register(...)`, `aVarArgs[0].GetPointer()->GetAppObject<UtVec3d>()`), Qt UI widgets (`mUi.surfaceImageSelector->GetText()`). |
| `常见名` | 58,744 | 5 | **5/5 (100%)** | STL container methods (`mCurrentSequenceStack.resize`, `mHdds.find`, `mMetaDataStrings.push_back`, `mUpdatedTracks.front`, `aObjectPtr->size`). |
| `动态` | 1,928 | 5 | **5/5 (100%)** | Matrix/functor `operator()` calls (`distlf(0,0)`, `Z(1,2)`, `d(i)`) and callback map dispatch (`VaObserver::RedrawWindow["frame_update"]()`). |

---

## 4. Defects Found & Fixed During the Real AFSIM 2.9 Audit

Four critical real-world C++ defects were discovered directly by auditing the 17,200-file AFSIM 2.9 graph and fixed immediately with regression tests:

1. **DLL Export / Deprecated Attribute Macros Breaking `tree-sitter-cpp` Class Parsing (`extract/cpp.py`)**:
   - `class WSF_EXPORT WsfRoadMover : public WsfGroundMover` caused `tree-sitter-cpp` to misparse 665/1,132 `core/wsf` headers as `function_definition` error nodes. Fixed by replacing `*_EXPORT`, `*_DEPRECATED`, and `Q_OBJECT`/`Q_SLOTS`/`Q_SIGNALS`/`Q_EMIT` with equal-length ASCII spaces prior to parsing (100% line-number & byte-offset preserving), dropping `core/wsf` errors from 665 to 100.
2. **Template Parameters & Local Typedefs Creating Spurious Reverse-Layer `use_type` Edges (`resolve/cpp.py`)**:
   - Unqualified fallback on `class_by_short` caused `template<typename NodeType>` in `tools/util/source/UtReflectConstVisitor.hpp` to link to `mystic/.../RvBAT::NodeType`, creating 39 noisy L1 bidirectional subsystem cycles. Fixed by enforcing C++ include-closure + forward-declaration visibility rules (`_transitive_includes` + `forward_decls`), collapsing L1 cycles from **39 down to 3** (leaving only genuine AFSIM cross-module dependencies such as `WsfWeaponServer -> wsf_l16` and `DisEntityId -> UtScriptAccessible`).
3. **`UT_DECLARE_SCRIPT_METHOD(...)` Misparsed as Member Prototypes (`extract/cpp.py`)**:
   - `UT_DECLARE_SCRIPT_METHOD(Sensor);` inside `WsfScriptPlatformClass.hpp` was parsed as a method taking parameter type `Sensor`, linking `kernel.wsf` to `core/sensor_plot_lib/source/Sensor.hpp`. Fixed by filtering `UT_DECLARE_*` / `WSF_DECLARE_*` / `Q_DECLARE_*` declaration macros, eliminating 5,172 ghost nodes.
4. **C++ Constructor Shadowing & L4 Query Latency on 200k+ Node Graphs (`view/orient.py`, `view/cards.py`, `view/impact.py`)**:
   - Querying `orient WsfPlatform` previously returned `ambiguous` (class vs constructor `WsfPlatform::WsfPlatform`) and took ~4.0 s due to full-table scans. Fixed constructor shadowing in Tier 2 and replaced full-table scans in Tier 1/2, `render_l4`, and `compute_impact` with SQLite-indexed queries, bringing all 8 target `orient` queries to `status=ok` in **0.49–0.57 s**.
