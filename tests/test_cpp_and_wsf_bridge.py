"""Tests for C++ (tree-sitter-cpp) extractor/resolver and AFSIM WSF/UtScript bridge."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codekeel.extract.cpp import HAS_TREE_SITTER_CPP
from codekeel.index.builder import IndexBuilder
from codekeel.index.rollup import verify_edge_conservation
from codekeel.index.schema import open_index_db
from codekeel.service import CodeKeelQueryService

pytestmark = pytest.mark.skipif(not HAS_TREE_SITTER_CPP, reason="tree-sitter-cpp not installed")


def _write(base: Path, rel: str, content: str) -> None:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _build_afsim_mini_repo(tmp_path: Path) -> Path:
    """Create a realistic mini C++ + Python cross-framework AFSIM repository."""
    _write(
        tmp_path,
        "codekeel.yaml",
        """
schema: codekeel.v2
thesis: Mini AFSIM + Compiler cross-framework test repo.
layers:
  0:
    name: Core C++
  1:
    name: Mil Extension
  2:
    name: Python Compiler
subsystems:
  kernel.wsf:
    layer: 0
    role: 领域
    paths: ["core/wsf"]
  plugins.wsf_mil:
    layer: 1
    role: 领域
    paths: ["core/wsf_mil"]
  compiler.py:
    layer: 2
    role: 接口
    paths: ["compiler"]
""",
    )

    # Core headers
    _write(
        tmp_path,
        "core/wsf/source/WsfPlatform.hpp",
        """
#ifndef WSFPLATFORM_HPP
#define WSFPLATFORM_HPP
#include <string>

//! Platform host for simulation components.
class WSF_EXPORT WsfPlatform
{
public:
   double GetDamageFactor() const { return mDamageFactor; }
   std::string GetName() const { return mName; }
private:
   double mDamageFactor = 0.0;
   std::string mName;
};
#endif
""",
    )

    _write(
        tmp_path,
        "core/wsf/source/mover/WsfMover.hpp",
        """
#ifndef WSFMOVER_HPP
#define WSFMOVER_HPP
#include "WsfPlatform.hpp"

class WSF_EXPORT WsfMover
{
public:
   virtual ~WsfMover() = default;
   virtual bool Initialize(double aSimTime) = 0;
   virtual void Update(double aSimTime);
   WsfPlatform* GetPlatform() const { return mPlatformPtr; }
protected:
   WsfPlatform* mPlatformPtr = nullptr;
};
#endif
""",
    )

    _write(
        tmp_path,
        "core/wsf/source/mover/WsfMover.cpp",
        """
#include "WsfMover.hpp"

void WsfMover::Update(double aSimTime)
{
   // Virtual self-call on base class with multiple subclasses -> polymorphic unresolved
   this->Initialize(aSimTime);
}
""",
    )

    _write(
        tmp_path,
        "core/wsf/source/mover/WsfGroundMover.hpp",
        """
#ifndef WSFGROUNDMOVER_HPP
#define WSFGROUNDMOVER_HPP
#include "WsfMover.hpp"

//! Ground vehicle kinematic mover.
class WSF_EXPORT WsfGroundMover : public WsfMover
{
public:
   bool Initialize(double aSimTime) override;
   double GetMaxSpeed() const { return mMaxSpeed; }
private:
   double mMaxSpeed = 20.0;
};
#endif
""",
    )

    _write(
        tmp_path,
        "core/wsf/source/mover/WsfGroundMover.cpp",
        """
#include "WsfGroundMover.hpp"

bool WsfGroundMover::Initialize(double aSimTime)
{
   return aSimTime >= 0.0;
}
""",
    )

    _write(
        tmp_path,
        "core/wsf/source/mover/WsfRoadMover.hpp",
        """
#ifndef WSFROADMOVER_HPP
#define WSFROADMOVER_HPP
#include <vector>
#include "WsfGroundMover.hpp"

//! Road-constrained ground mover.
class WSF_EXPORT WsfRoadMover : public WsfGroundMover
{
public:
   WsfRoadMover() = delete;
   //! Initialize road mover state.
   //! Why: Snap initial start/end coordinates onto the road network.
   //! Invariant: mSpeed >= 0.0
   bool Initialize(double aSimTime) override;
   double GetSpeed() const { return mSpeed; }
protected:
   void RecomputeSegment();
private:
   void AppendSegment();
   double mSpeed = 10.0;
   WsfPlatform* mEscortPtr = nullptr;
};

namespace wsf_math {
//! Compute clamped speed in m/s.
double ClampSpeed(double v);
}
#endif
""",
    )

    _write(
        tmp_path,
        "core/wsf/source/mover/WsfRoadMover.cpp",
        """
#include "WsfRoadMover.hpp"
#include <vector>

namespace {
double AnonHelper(double x) { return x * 0.5; }
}

static double StaticLocalHelper(double x) { return x + 1.0; }

namespace wsf_math {
double ClampSpeed(double v) { return v < 0.0 ? 0.0 : v; }
}

bool WsfRoadMover::Initialize(double aSimTime)
{
   // Qualified non-virtual base dispatch -> 确定
   WsfGroundMover::Initialize(aSimTime);
   // Leaf-class this/unqualified member calls -> 确定
   double spd = this->GetSpeed();
   AppendSegment();
   // Qualified namespace free function -> 确定
   spd = wsf_math::ClampSpeed(spd);
   // Local TU helpers -> 确定
   spd = AnonHelper(spd) + StaticLocalHelper(spd);
   // Member field pointer -> 推断
   double dmg = mEscortPtr->GetDamageFactor();
   // Chained return-type call -> 推断
   auto nm = GetPlatform()->GetName();
   // auto make_unique -> 推断
   auto gm = std::make_unique<WsfGroundMover>();
   double ms = gm->GetMaxSpeed();
   // Common container methods -> unresolved (常见名)
   std::vector<int> pts;
   pts.push_back(1);
   auto n = pts.size();
   // Virtual dispatch on polymorphic base pointer -> unresolved (候选 with candidates!)
   WsfMover* basePtr = this;
   basePtr->Initialize(aSimTime);
   // Dynamic function pointer callback -> unresolved (动态)
   void (*cb)(int) = nullptr;
   (*cb)(static_cast<int>(n + dmg + ms + spd + nm.size()));
   return true;
}

void WsfRoadMover::RecomputeSegment()
{
   AppendSegment();
}

void WsfRoadMover::AppendSegment()
{
}
""",
    )

    _write(
        tmp_path,
        "core/wsf/source/mover/WsfMoverTypes.cpp",
        """
#include "WsfGroundMover.hpp"
#include "WsfRoadMover.hpp"

class WsfMoverTypes
{
public:
   WsfMoverTypes();
   void Add(const char* name, void* ptr) {}
};

WsfMoverTypes::WsfMoverTypes()
{
   Add("WSF_GROUND_MOVER", ut::make_unique<WsfGroundMover>());
   Add("WSF_ROAD_MOVER", ut::make_unique<WsfRoadMover>());
}
""",
    )

    _write(
        tmp_path,
        "core/wsf/source/script/WsfScriptPlatformClass.cpp",
        """
#include "WsfPlatform.hpp"

class WsfScriptPlatformClass
{
public:
   WsfScriptPlatformClass();
};

WsfScriptPlatformClass::WsfScriptPlatformClass()
{
   SetClassName("WsfPlatform");
   AddMethod(ut::make_unique<DamageFactor>());
   AddMethod(ut::make_unique<Commander_1>("Commander"));
}

UT_DEFINE_SCRIPT_METHOD(WsfScriptPlatformClass, WsfPlatform, DamageFactor, 0, "double", "")
{
   aReturnVal.SetDouble(aObjectPtr->GetDamageFactor());
}

UT_DEFINE_SCRIPT_METHOD(WsfScriptPlatformClass, WsfPlatform, Commander_1, 0, "WsfPlatform", "")
{
   aReturnVal.SetPointer(aObjectPtr);
}
""",
    )

    _write(
        tmp_path,
        "core/wsf_mil/source/weapon/WsfGraduatedLethality.hpp",
        """
#ifndef WSFGRADUATEDLETHALITY_HPP
#define WSFGRADUATEDLETHALITY_HPP
class WSF_EXPORT WsfGraduatedLethality
{
public:
   double ComputePk(double missDist) const { return missDist < 10.0 ? 0.9 : 0.0; }
};
#endif
""",
    )

    _write(
        tmp_path,
        "core/wsf_mil/source/weapon/WsfWeaponEffectsTypes.cpp",
        """
#include "WsfGraduatedLethality.hpp"

class WsfWeaponEffectsTypes
{
public:
   WsfWeaponEffectsTypes();
   void AddCoreType(const char* name, void* ptr) {}
};

WsfWeaponEffectsTypes::WsfWeaponEffectsTypes()
{
   AddCoreType("WSF_GRADUATED_LETHALITY", ut::make_unique<WsfGraduatedLethality>());
}
""",
    )

    # Python compiler consuming WSF types & UtScript methods
    _write(
        tmp_path,
        "compiler/emit_wsf.py",
        '''"""Emit WSF scenario definitions."""

def emit_convoy_mover() -> str:
    mover_type = "WSF_ROAD_MOVER"
    lethality = "WSF_GRADUATED_LETHALITY"
    script_block = """
    script bool IsDamaged(WsfPlatform aTgt)
       if (aTgt.DamageFactor() >= 1.0) { return true; }
       if (PLATFORM.DamageFactor() > 0.5) { return true; }
       return false;
    end_script
    """
    return f"{mover_type} {lethality} {script_block}"
''',
    )

    return tmp_path


def test_cpp_extraction_unification_resolution_and_wsf_bridge(tmp_path: Path) -> None:
    repo = _build_afsim_mini_repo(tmp_path)
    res = IndexBuilder(repo).build(force=True)
    assert res.parse_errors == 0

    conn = open_index_db(res.db_path, create=False)
    try:
        # 1. Verify lossless 5-level rollup conservation across L0-L3
        conservation = verify_edge_conservation(conn)
        for lvl in (0, 1, 2, 3):
            cross, intra, total = conservation[lvl]
            assert cross + intra == total
            assert total > 0

        nodes = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM nodes").fetchall()}
        edges = [dict(r) for r in conn.execute("SELECT * FROM edges").fetchall()]
        unresolved = [dict(r) for r in conn.execute("SELECT * FROM unresolved").fetchall()]
        notes = [dict(r) for r in conn.execute("SELECT * FROM notes").fetchall()]

        # 2. Header + .cpp unification (canonical method anchored on .cpp, NO duplicate ghost node on .hpp)
        init_id = "core/wsf/source/mover/WsfRoadMover.cpp::WsfRoadMover.Initialize"
        assert init_id in nodes
        assert "core/wsf/source/mover/WsfRoadMover.hpp::WsfRoadMover.Initialize" not in nodes
        assert nodes[init_id]["path"] == "core/wsf/source/mover/WsfRoadMover.cpp"
        assert nodes[init_id]["is_public"] == 1
        assert nodes[init_id]["parent"] == "core/wsf/source/mover/WsfRoadMover.hpp::WsfRoadMover"
        assert "Initialize road mover state" in nodes[init_id]["summary"]

        # Inline method & pure virtual stay on header
        assert "core/wsf/source/mover/WsfRoadMover.hpp::WsfRoadMover.GetSpeed" in nodes
        assert "core/wsf/source/mover/WsfMover.hpp::WsfMover.Initialize" in nodes

        # Visibility: private member, protected member, anon-ns helper, static helper -> is_public=0;
        # header-declared free function -> is_public=1
        assert nodes["core/wsf/source/mover/WsfRoadMover.cpp::WsfRoadMover.AppendSegment"]["is_public"] == 0
        assert nodes["core/wsf/source/mover/WsfRoadMover.cpp::WsfRoadMover.RecomputeSegment"]["is_public"] == 0
        assert nodes["core/wsf/source/mover/WsfRoadMover.cpp::AnonHelper"]["is_public"] == 0
        assert nodes["core/wsf/source/mover/WsfRoadMover.cpp::StaticLocalHelper"]["is_public"] == 0
        clamp_id = "core/wsf/source/mover/WsfRoadMover.cpp::wsf_math::ClampSpeed"
        assert clamp_id in nodes
        assert nodes[clamp_id]["is_public"] == 1

        # 4-tag notes inherited from header onto canonical .cpp method
        init_note_tags = {nt["tag"] for nt in notes if nt["node_id"] == init_id}
        assert {"Why", "Invariant"}.issubset(init_note_tags)

        # 3. #include import edges & inherit edges
        assert any(
            e["kind"] == "import"
            and e["src"] == "core/wsf/source/mover/WsfRoadMover.hpp"
            and e["dst"] == "core/wsf/source/mover/WsfGroundMover.hpp"
            and e["confidence"] == "确定"
            for e in edges
        )
        assert any(
            e["kind"] == "inherit"
            and e["src"] == "core/wsf/source/mover/WsfRoadMover.hpp::WsfRoadMover"
            and e["dst"] == "core/wsf/source/mover/WsfGroundMover.hpp::WsfGroundMover"
            and e["confidence"] == "确定"
            for e in edges
        )

        # 4. Call resolution 3-tier discipline
        def _has_call(src: str, dst: str, conf: str) -> bool:
            return any(
                e["kind"] == "call" and e["src"] == src and e["dst"] == dst and e["confidence"] == conf
                for e in edges
            )

        # 确定: qualified base call, leaf-class this/unqualified call, ns free func, TU helpers
        assert _has_call(init_id, "core/wsf/source/mover/WsfGroundMover.cpp::WsfGroundMover.Initialize", "确定")
        assert _has_call(init_id, "core/wsf/source/mover/WsfRoadMover.hpp::WsfRoadMover.GetSpeed", "确定")
        assert _has_call(init_id, "core/wsf/source/mover/WsfRoadMover.cpp::WsfRoadMover.AppendSegment", "确定")
        assert _has_call(init_id, clamp_id, "确定")
        assert _has_call(init_id, "core/wsf/source/mover/WsfRoadMover.cpp::AnonHelper", "确定")
        assert _has_call(init_id, "core/wsf/source/mover/WsfRoadMover.cpp::StaticLocalHelper", "确定")

        # 推断: member field pointer, chained return-type call, auto make_unique
        assert _has_call(init_id, "core/wsf/source/WsfPlatform.hpp::WsfPlatform.GetDamageFactor", "推断")
        assert _has_call(init_id, "core/wsf/source/WsfPlatform.hpp::WsfPlatform.GetName", "推断")
        assert _has_call(init_id, "core/wsf/source/mover/WsfGroundMover.hpp::WsfGroundMover.GetMaxSpeed", "推断")

        # Unresolved: polymorphic virtual dispatch (basePtr->Initialize & WsfMover::Update's this->Initialize)
        poly_rows = [
            u
            for u in unresolved
            if u["src"] == init_id and u["called_name"] == "basePtr.Initialize" and u["reason"] == "候选"
        ]
        assert len(poly_rows) == 1
        poly_cands = set(json.loads(poly_rows[0]["candidates"]))
        assert "core/wsf/source/mover/WsfMover.hpp::WsfMover.Initialize" in poly_cands
        assert "core/wsf/source/mover/WsfGroundMover.cpp::WsfGroundMover.Initialize" in poly_cands
        assert init_id in poly_cands

        mover_update_poly = [
            u
            for u in unresolved
            if u["src"] == "core/wsf/source/mover/WsfMover.cpp::WsfMover.Update"
            and u["called_name"] == "this->Initialize"
            and u["reason"] == "候选"
        ]
        assert len(mover_update_poly) == 1

        # Unresolved: common container methods (`push_back`, `size`) -> 常见名
        common_names = {u["called_name"] for u in unresolved if u["src"] == init_id and u["reason"] == "常见名"}
        assert "pts.push_back" in common_names
        assert "pts.size" in common_names

        # Unresolved: function-pointer call -> 动态
        dyn_rows = [u for u in unresolved if u["src"] == init_id and u["reason"] == "动态"]
        assert len(dyn_rows) >= 1

        # 5. AFSIM WSF Type & UtScript Bridge nodes & end-to-end provide/consume edges
        assert "wsf_type:WSF_ROAD_MOVER" in nodes
        assert "wsf_type:WSF_GRADUATED_LETHALITY" in nodes
        assert "wsf_script:WsfPlatform.DamageFactor" in nodes
        assert "wsf_script:WsfPlatform.Commander" in nodes

        # C++ provide -> wsf_type / wsf_script
        assert any(
            e["kind"] == "provide"
            and e["dst"] == "wsf_type:WSF_ROAD_MOVER"
            and e["src"] == "core/wsf/source/mover/WsfRoadMover.hpp::WsfRoadMover"
            and e["confidence"] == "确定"
            for e in edges
        )
        assert any(
            e["kind"] == "provide"
            and e["dst"] == "wsf_type:WSF_GRADUATED_LETHALITY"
            and e["src"] == "core/wsf_mil/source/weapon/WsfGraduatedLethality.hpp::WsfGraduatedLethality"
            and e["confidence"] == "确定"
            for e in edges
        )
        script_fn_id = "core/wsf/source/script/WsfScriptPlatformClass.cpp::WsfScriptPlatformClass::DamageFactor"
        assert script_fn_id in nodes
        assert any(
            e["kind"] == "provide"
            and e["src"] == script_fn_id
            and e["dst"] == "wsf_script:WsfPlatform.DamageFactor"
            and e["confidence"] == "确定"
            for e in edges
        )
        # UtScript macro body calls WsfPlatform::GetDamageFactor via aObjectPtr -> 推断!
        assert _has_call(script_fn_id, "core/wsf/source/WsfPlatform.hpp::WsfPlatform.GetDamageFactor", "推断")

        # Python consume -> wsf_type & wsf_script
        py_fn = "compiler/emit_wsf.py::emit_convoy_mover"
        assert any(
            e["kind"] == "consume" and e["src"] == py_fn and e["dst"] == "wsf_type:WSF_ROAD_MOVER" and e["confidence"] == "确定"
            for e in edges
        )
        assert any(
            e["kind"] == "consume"
            and e["src"] == py_fn
            and e["dst"] == "wsf_type:WSF_GRADUATED_LETHALITY"
            and e["confidence"] == "确定"
            for e in edges
        )
        assert any(
            e["kind"] == "consume"
            and e["src"] == py_fn
            and e["dst"] == "wsf_script:WsfPlatform.DamageFactor"
            and e["confidence"] == "确定"
            for e in edges
        )
    finally:
        conn.close()

    # 6. Verify orient & impact across C++ symbols and WSF/UtScript bridge nodes
    svc = CodeKeelQueryService(repo, db_path=res.db_path)
    o_init = svc.orient("WsfRoadMover::Initialize")
    assert o_init.status == "ok"
    assert "WsfRoadMover.cpp" in o_init.text

    o_script = svc.orient("wsf_script:WsfPlatform.DamageFactor")
    assert o_script.status == "ok"
    assert "provide" in o_script.text
    assert "consume" in o_script.text

    o_wsf = svc.orient("wsf_type:WSF_ROAD_MOVER")
    assert o_wsf.status == "ok"
    assert "emit_wsf.py" in o_wsf.text
    assert "WsfRoadMover" in o_wsf.text

    o_cls = svc.orient("WsfRoadMover")
    assert o_cls.status == "ok"
    assert "Initialize" in o_cls.text
    assert "wsf_type:WSF_ROAD_MOVER" in o_cls.text


def test_non_afsim_python_repo_emits_zero_wsf_bridge_noise(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "app/service.py",
        '''"""Regular Python web app with no AFSIM."""

def greet(user_name: str) -> str:
    msg = "Hello, world! Call obj.Update() later."
    return f"{msg} {user_name}"
''',
    )
    res = IndexBuilder(tmp_path).build(force=True)
    conn = open_index_db(res.db_path, create=False)
    try:
        wsf_nodes = conn.execute(
            "SELECT id FROM nodes WHERE kind IN ('wsf_type', 'wsf_script')"
        ).fetchall()
        assert wsf_nodes == []
    finally:
        conn.close()


def test_cpp_template_params_and_declare_macros_do_not_create_false_layer_edges(tmp_path: Path) -> None:
    """Template type parameters and UT_DECLARE_SCRIPT_METHOD macros must not bind to unincluded classes."""
    _write(
        tmp_path,
        "tools/util/Visitor.hpp",
        """
#ifndef VISITOR_HPP
#define VISITOR_HPP
template<typename NodeType>
class Visitor {
public:
   void Visit(NodeType& node) {}
   UT_DECLARE_SCRIPT_METHOD(Sensor);
};
#endif
""",
    )
    _write(
        tmp_path,
        "apps/gui/GuiTypes.hpp",
        """
#ifndef GUITYPES_HPP
#define GUITYPES_HPP
namespace gui {
class NodeType {};
class Sensor {};
}
#endif
""",
    )
    res = IndexBuilder(tmp_path).build(force=True)
    conn = open_index_db(res.db_path, create=False)
    try:
        bad_edges = conn.execute(
            "SELECT * FROM edges WHERE src LIKE 'tools/util/%' AND dst LIKE 'apps/gui/%'"
        ).fetchall()
        assert bad_edges == []
        macro_nodes = conn.execute(
            "SELECT id FROM nodes WHERE name LIKE 'UT_DECLARE_%'"
        ).fetchall()
        assert macro_nodes == []
    finally:
        conn.close()
