"""调用方与盲区：生产代码在前、测试合并计数、无法判定的调用给出位置。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from codekeel.output import LEVEL_BUDGETS, utf8_len
from codekeel.service import CodeKeelQueryService
from codekeel.view.impact import is_test_file

CONFIG = """schema: codekeel.v2
subsystems:
  core: {paths: [core], role: 领域, layer: 1, claim: 计算}
  app: {paths: [app], role: 用例, layer: 2, claim: 入口}
  zeta: {paths: [zeta], role: 用例, layer: 2, claim: 批处理}
"""

ENGINE = '''"""引擎。"""


def run(x: int) -> int:
    """推进一步。"""
    return x


def helper_only_tested(x: int) -> int:
    """只有测试在用。"""
    return x


def quiet(x: int) -> int:
    """没有任何调用。"""
    return x


def solo(x: int) -> int:
    """只有生产代码在用。"""
    return x


class Store:
    """存储。"""

    def put_mark(self, key: str) -> None:
        """写入标记。"""

    def drop_mark(self, key: str) -> None:
        """删除标记。"""
'''


def _write(root: Path, files: dict[str, str]) -> CodeKeelQueryService:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return CodeKeelQueryService(root)


def _test_module(n: int) -> str:
    body = "\n\n".join(
        f"def test_case_{n}_{i}():\n    assert run({i}) == {i}\n    helper_only_tested({i})" for i in range(6)
    )
    return f"from core.engine import helper_only_tested, run\n\n\n{body}\n"


def _marks(count: int, method: str) -> str:
    return "\n\n".join(f"def mark_{i}(store):\n    store.{method}('{i}')" for i in range(count)) + "\n"


@pytest.fixture(scope="module")
def svc(tmp_path_factory: pytest.TempPathFactory) -> CodeKeelQueryService:
    files = {
        "codekeel.yaml": CONFIG,
        "core/__init__.py": "",
        "core/engine.py": ENGINE,
        "core/again.py": "from core.engine import run, solo\n\n\ndef near() -> int:\n    return run(1) + solo(1)\n",
        "app/__init__.py": "",
        "app/marks.py": _marks(4, "put_mark") + "\nstore = make()\nstore.put_mark('top')\n",
        "zeta/__init__.py": "",
        "zeta/batch.py": "from core.engine import run\n\n\ndef far() -> int:\n    return run(2)\n",
        # 按路径排在生产代码之前，用来确认顺序不是碰巧由路径决定的。
        "app/tests/test_marks.py": _marks(5, "put_mark") + "\n\ndef test_drop(store):\n    store.drop_mark('a')\n",
    }
    files |= {f"app/tests/test_run_{n}.py": _test_module(n) for n in range(3)}
    return _write(tmp_path_factory.mktemp("callers"), files)


def _section(text: str, start: str, end: str) -> list[str]:
    lines = text.splitlines()
    first = next(i for i, line in enumerate(lines) if line.startswith(start))
    last = next(i for i in range(first + 1, len(lines)) if lines[i].startswith(end))
    return lines[first:last]


# ---- 调用方 ----


def test_production_callers_come_first_and_tests_are_one_count(svc: CodeKeelQueryService) -> None:
    card = svc.zoom("core/engine.py::run")
    block = _section(card.text, "调用方", "调用 ")
    assert block[0] == "调用方 20（生产 2 处；测试 18 处，3 个文件）"
    # 跨子系统的 zeta 在同子系统的 core 之前。
    assert [line.split()[0] for line in block[1:]] == ["zeta/batch.py:5", "core/again.py:5"]
    assert card.data["callers_total"] == 20
    assert card.data["test_callers"] == {"count": 18, "file_count": 3}
    assert [c["path"] for c in card.data["callers"][:2]] == ["zeta/batch.py", "core/again.py"]


def test_only_tested_function_says_there_is_no_production_caller(svc: CodeKeelQueryService) -> None:
    card = svc.zoom("core/engine.py::helper_only_tested")
    block = _section(card.text, "调用方", "调用 ")
    assert block[0] == "调用方 18（生产 0 处；测试 18 处，3 个文件）"
    assert len(block) == 2
    assert "无生产调用方" in block[1]
    assert "codekeel trace core/engine.py::helper_only_tested --in" in block[1]


def test_header_stays_plain_without_test_callers(svc: CodeKeelQueryService) -> None:
    assert _section(svc.zoom("core/engine.py::solo").text, "调用方", "调用 ")[0] == "调用方 1"
    assert _section(svc.zoom("core/engine.py::quiet").text, "调用方", "调用 ") == ["调用方 0", "  无"]


def test_callers_of_a_test_helper_are_listed(tmp_path: Path) -> None:
    svc = _write(
        tmp_path,
        {
            "codekeel.yaml": CONFIG,
            "core/__init__.py": "",
            "tests/helpers.py": "def build() -> int:\n    return 1\n",
            "tests/test_x.py": "from tests.helpers import build\n\n\ndef test_x():\n    assert build() == 1\n",
        },
    )
    block = _section(svc.zoom("tests/helpers.py::build").text, "调用方", "调用 ")
    assert block[0] == "调用方 1"
    assert block[1].split()[:2] == ["tests/test_x.py:5", "test_x"]


def test_trace_in_uses_the_same_order(svc: CodeKeelQueryService) -> None:
    hops = svc.trace("core/engine.py::run", direction="in", depth=1).data["in_hops"]
    assert len(hops) == 20
    assert [h["path"] for h in hops[:2]] == ["zeta/batch.py", "core/again.py"]
    assert all(is_test_file(h["path"]) for h in hops[2:])


def test_signature_change_counts_production_and_test_files_apart(svc: CodeKeelQueryService) -> None:
    card = svc.zoom("core/engine.py::run")
    change = card.data["impact"]["signature_change"]
    assert (change["file_count"], change["production_file_count"], change["test_file_count"]) == (5, 2, 3)
    assert "5 个文件（生产 2，测试 3）" in card.text
    affected = next(line for line in card.text.splitlines() if "受影响文件" in line)
    assert affected.split()[1:3] == ["core/again.py,", "zeta/batch.py,"]
    preview = "\n".join(svc.orient("core/engine.py::run").text.splitlines())
    assert "5 个文件（生产 2，测试 3）" in preview


def test_severity_still_uses_all_files(tmp_path: Path) -> None:
    """测试文件单列只是展示：11 个测试文件仍按原判据评为“大”。"""
    files = {"codekeel.yaml": CONFIG, "core/__init__.py": "", "core/engine.py": ENGINE}
    files |= {f"tests/test_run_{n}.py": _test_module(n) for n in range(11)}
    card = _write(tmp_path, files).zoom("core/engine.py::run")
    assert card.data["impact"]["severity"] == "大"
    assert "（生产 0，测试 11）" in card.text


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("frontend/src/Panel.test.tsx", True),
        ("frontend/src/scene.spec.ts", True),
        ("frontend/__tests__/panel.ts", True),
        ("frontend/src/latest.ts", False),
        ("frontend/src/spec.ts", False),
        ("core/contest.py", False),
    ],
)
def test_frontend_test_files_are_recognised(path: str, expected: bool) -> None:
    assert is_test_file(path) is expected


# ---- 盲区位置 ----


def test_blind_spots_give_location_function_and_call_text(svc: CodeKeelQueryService) -> None:
    card = svc.zoom("core/engine.py::Store.put_mark")
    block = _section(card.text, "  无法判定的同名调用", "下一步")
    assert "10 处" in block[0]
    assert "生产 5" in block[0] and "测试 5" in block[0]
    # 生产 5 处在前，最多 6 条。
    assert [line.split() for line in block[1:7]] == [
        ["app/marks.py:2", "mark_0", "store.put_mark"],
        ["app/marks.py:5", "mark_1", "store.put_mark"],
        ["app/marks.py:8", "mark_2", "store.put_mark"],
        ["app/marks.py:11", "mark_3", "store.put_mark"],
        ["app/marks.py:14", "模块顶层", "store.put_mark"],
        ["app/tests/test_marks.py:2", "mark_0", "store.put_mark"],
    ]
    assert "省略 4 处" in block[7]
    assert "codekeel trace core/engine.py::Store.put_mark --in --depth 1 --json" in block[7]
    assert len(block) == 8
    lines = card.text.splitlines()
    assert lines.index("影响面") < lines.index(block[0])


def test_the_suggested_command_really_lists_every_blind_spot(svc: CodeKeelQueryService) -> None:
    node_id = "core/engine.py::Store.put_mark"
    listed = svc.trace(node_id, direction="in", depth=1).data["blind_spots"]
    impact = svc.zoom(node_id).data["impact"]["unresolved"]
    assert listed["unresolved_count"] == impact["count"] == 10
    assert listed["unresolved"] == impact["locations"]
    assert [is_test_file(u["path"]) for u in listed["unresolved"]] == [False] * 5 + [True] * 5


def test_blind_spots_of_production_code_precede_earlier_test_paths(tmp_path: Path) -> None:
    svc = _write(
        tmp_path,
        {
            "codekeel.yaml": CONFIG,
            "core/__init__.py": "",
            "core/engine.py": ENGINE,
            "app/tests/test_a.py": _marks(8, "put_mark"),
            "zeta/__init__.py": "",
            "zeta/b.py": _marks(1, "put_mark"),
        },
    )
    block = _section(svc.zoom("core/engine.py::Store.put_mark").text, "  无法判定的同名调用", "下一步")
    assert block[1].split()[0] == "zeta/b.py:2"
    assert sum(line.startswith("    ") for line in block[1:]) == 6


def test_few_blind_spots_need_no_command_and_none_need_no_section(svc: CodeKeelQueryService) -> None:
    few = svc.zoom("core/engine.py::Store.drop_mark").text
    block = _section(few, "  无法判定的同名调用", "下一步")
    assert len(block) == 2
    assert block[1].split() == ["app/tests/test_marks.py:18", "test_drop", "store.drop_mark"]
    assert "无法判定的同名调用" not in svc.zoom("core/engine.py::run").text


def test_blind_spots_of_a_direct_caller_are_not_mixed_in_at_depth_one(tmp_path: Path) -> None:
    """只查一层时，调用方自己的同名盲区与目标无关。"""
    svc = _write(
        tmp_path,
        {
            "codekeel.yaml": CONFIG,
            "core/__init__.py": "",
            "core/engine.py": ENGINE,
            "app/__init__.py": "",
            "app/flow.py": "from core.engine import run\n\n\nclass Flow:\n    def advance_flow(self):\n        return run(1)\n",
            "app/use.py": "def go(flow):\n    flow.advance_flow()\n",
        },
    )
    at = {
        d: svc.trace("core/engine.py::run", direction="in", depth=d).data["blind_spots"]["unresolved_count"]
        for d in (1, 2)
    }
    assert at == {1: 0, 2: 1}


def test_budget_drops_callees_before_blind_spots(tmp_path: Path) -> None:
    names = [f"a_rather_long_callee_name_for_the_budget_{i:02d}" for i in range(60)]
    big = "\n\n".join(f"def {n}() -> None:\n    pass" for n in names)
    calls = "\n".join(f"        {n}()" for n in names)
    svc = _write(
        tmp_path,
        {
            "codekeel.yaml": CONFIG,
            "core/__init__.py": "",
            "core/big.py": f"{big}\n\n\nclass Hub:\n    def fire_all(self) -> None:\n{calls}\n",
            "app/__init__.py": "",
            "app/use.py": _marks(6, "fire_all"),
        },
    )
    card = svc.zoom("core/big.py::Hub.fire_all")
    assert utf8_len(card.text) <= LEVEL_BUDGETS["L4"]
    assert card.data["omitted"].get("callees", 0) > 0
    assert "blind_spots" not in card.data["omitted"]
    assert card.text.count("store.fire_all") == 6
    json.dumps(card.data, ensure_ascii=False)
