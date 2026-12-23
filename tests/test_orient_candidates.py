"""关键词检索只给候选：互通命名风格、可部分匹配、证据弱时明说没找到。"""
from __future__ import annotations

import pytest

from codekeel.service import CodeKeelQueryService

FILES = {
    "app/__init__.py": "",
    "app/contract.py": '''"""训练停止规则。"""


class HoldoutStopContract:
    """按留出指标判停的合同。"""


def assess_holdout_stop(history: list) -> bool:
    """判断是否停止。"""
    return bool(history)


def quiet_reader() -> bool:
    """说明里提到 holdout_stop，但名字不含它。"""
    return False
''',
    "app/digest.py": '''"""校验摘要。"""


def finalize_digests(rows: list) -> int:
    """逐窗口累计 SHA-256，处理完一个窗口立即释放内存。"""
    return len(rows)


def render_chart() -> None:
    """绘制折线图。"""


def store_rows(rows: list) -> int:
    """保存结果。"""
    return finalize_digests(rows)
''',
    "app/main.py": '''"""入口。"""
from app.contract import assess_holdout_stop
from app.digest import finalize_digests, store_rows


def run_main() -> None:
    """执行训练。"""
    assess_holdout_stop([])
    finalize_digests([])
    store_rows([])


def rotate_keys() -> None:
    """轮换密钥。"""


def rotate_keys_dry_run() -> None:
    """只演练。"""
''',
    "tests/test_contract.py": '''"""合同测试。"""
from app.contract import assess_holdout_stop


def test_holdout_stop() -> None:
    assert not assess_holdout_stop([])


def test_holdout_stop_twice() -> None:
    assert not assess_holdout_stop([])
''',
}


@pytest.fixture(scope="module")
def svc(tmp_path_factory: pytest.TempPathFactory) -> CodeKeelQueryService:
    root = tmp_path_factory.mktemp("candidates")
    for rel, text in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    # Rarity needs a corpus: a word is only "common" relative to the rest of the repository.
    filler = "\n\n".join(f'def helper_{i}() -> None:\n    """处理结果 {i}。"""' for i in range(40))
    (root / "app/filler.py").write_text(f'"""辅助函数。"""\n\n\n{filler}\n', encoding="utf-8")
    return CodeKeelQueryService(root)


def _ids(result) -> list[str]:
    return [c["id"] for c in result.data["candidates"]]


def test_snake_query_finds_camel_name_and_ranks_names_first(svc: CodeKeelQueryService) -> None:
    result = svc.orient("holdout_stop")
    ids = _ids(result)
    assert set(ids[:2]) == {
        "app/contract.py::HoldoutStopContract",
        "app/contract.py::assess_holdout_stop",
    }
    # Docstring mention ranks below name matches, tests below all production code.
    assert ids[2] == "app/contract.py::quiet_reader"
    assert all(i.startswith("tests/") for i in ids[3:]) and ids[3:]


def test_camel_query_finds_snake_name(svc: CodeKeelQueryService) -> None:
    assert set(_ids(svc.orient("HoldoutStop"))[:2]) == set(_ids(svc.orient("holdout_stop"))[:2])


def test_candidates_show_production_uses(svc: CodeKeelQueryService) -> None:
    result = svc.orient("holdout_stop")
    uses = {c["id"]: c["production_uses"] for c in result.data["candidates"]}
    # One production caller; the two test callers do not count.
    assert uses["app/contract.py::assess_holdout_stop"] == 1
    assert uses["app/contract.py::HoldoutStopContract"] == 0
    assert "使用 1 处" in result.text


@pytest.mark.parametrize("command", ["orient", "trace"])
def test_single_keyword_hit_is_still_a_candidate(svc: CodeKeelQueryService, command: str) -> None:
    result = getattr(svc, command)("绘制折线图")
    assert result.status == "ambiguous"
    assert _ids(result) == ["app/digest.py::render_chart"]


def test_exact_name_still_returns_card(svc: CodeKeelQueryService) -> None:
    result = svc.orient("assess_holdout_stop")
    assert (result.status, result.level) == ("ok", "L4")


@pytest.mark.parametrize("query", ["修复SHA窗口的内存泄漏", "SHA 窗口处理完没有释放内存"])
def test_task_sentence_matches_by_parts(svc: CodeKeelQueryService, query: str) -> None:
    result = svc.orient(query)
    assert result.status == "ambiguous"
    assert _ids(result)[0] == "app/digest.py::finalize_digests"
    matched = result.data["candidates"][0]["matched_terms"]
    assert {"sha", "窗口", "内存"} <= set(matched)
    assert "命中 " in result.text and "内存" in result.text


@pytest.mark.parametrize(
    "query",
    [
        "支付回调处理超时重试",  # shares only 处理, which 40 functions contain
        "kubernetes ingress 证书",
    ],
)
def test_weak_overlap_is_reported_as_not_found(svc: CodeKeelQueryService, query: str) -> None:
    result = svc.orient(query)
    assert result.status == "not_found"
    assert "没有出现" in result.text


def test_not_found_names_terms_that_were_too_common(svc: CodeKeelQueryService) -> None:
    result = svc.orient("支付回调处理超时重试")
    assert "处理（" in result.text
    assert result.data["term_counts"]["处理"] >= 40
    assert result.data["term_counts"]["支付"] == 0


def test_unique_prefix_does_not_hide_other_names_with_the_fragment(svc: CodeKeelQueryService) -> None:
    # `finalize` prefixes one function and appears in no other name.
    assert svc.orient("finalize").status == "ok"
    # `holdout` prefixes only the class, yet the function's name contains it as well.
    result = svc.orient("Holdout")
    assert result.status == "ambiguous"
    assert {
        "app/contract.py::HoldoutStopContract",
        "app/contract.py::assess_holdout_stop",
    } <= set(_ids(result))
