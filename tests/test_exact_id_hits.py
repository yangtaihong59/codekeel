"""传入完整节点 ID 时直接命中该节点，同名符号只作提示。"""
from __future__ import annotations

import pytest

from codekeel.service import CodeKeelQueryService

CONFIG = """schema: codekeel.v2
subsystems:
  notes: {paths: [notes], role: 存储, layer: 1, claim: 保存批注}
  tools: {paths: [tools], role: 工具, layer: 1, claim: 命令}
"""


@pytest.fixture(scope="module")
def svc(tmp_path_factory: pytest.TempPathFactory) -> CodeKeelQueryService:
    root = tmp_path_factory.mktemp("exact-id")
    files = {
        "codekeel.yaml": CONFIG,
        "notes/__init__.py": "",
        "notes/store.py": '"""批注存储。"""\n\n\ndef save() -> None:\n    """保存。"""\n',
        "tools/__init__.py": "",
        "tools/audit.py": '"""审计。"""\n\n\ndef notes() -> None:\n    """列出批注。"""\n\n\ndef twice() -> None:\n    """甲。"""\n',
        "tools/other.py": '"""其他。"""\n\n\ndef twice() -> None:\n    """乙。"""\n',
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return CodeKeelQueryService(root)


def test_subsystem_id_wins_over_a_function_of_the_same_name(svc: CodeKeelQueryService) -> None:
    zoomed = svc.zoom("notes")
    assert zoomed.status == "ok"
    assert (zoomed.level, zoomed.data["id"]) == ("L2", "notes")

    result = svc.orient("notes")
    assert result.status == "ok"
    assert result.data["matched_tier"] == 1
    assert result.data["namesakes"] == ["tools/audit.py::notes"]
    assert "另有同名符号" in result.text
    assert "tools/audit.py::notes" in result.text


def test_no_namesake_line_without_a_namesake(svc: CodeKeelQueryService) -> None:
    result = svc.orient("tools")
    assert result.status == "ok"
    assert "另有同名符号" not in result.text


def test_function_stays_reachable_and_shared_names_stay_ambiguous(svc: CodeKeelQueryService) -> None:
    assert svc.orient("tools/audit.py::notes").data["id"] == "tools/audit.py::notes"
    assert svc.orient("./tools/audit.py::notes").data["id"] == "tools/audit.py::notes"
    # `twice` 只是名字、不是任何节点的完整 ID，仍须交给代理选择。
    assert svc.orient("twice").status == "ambiguous"
    assert svc.zoom("twice").status == "ambiguous"


def test_trace_of_a_subsystem_id_follows_symbols_or_says_why_it_is_empty(svc: CodeKeelQueryService) -> None:
    # 只有符号之间才有调用链，这里的 `notes` 只可能指那个函数。
    assert svc.trace("notes").data["target_id"] == "tools/audit.py::notes"
    assert "子系统本身没有调用链" in svc.trace("tools").text
    assert "子系统本身没有调用链" not in svc.trace("save").text
