"""Tests for Stage 4: modular `lessons.yaml` (`codekeel.lessons.v1`) validation & impact-scoped delivery."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codekeel.cli import main as cli_main
from codekeel.index.shared_cache import CACHE_ENV_VAR
from codekeel.service import CodeKeelQueryService

REPO_YAML = """schema: codekeel.v2
thesis: Lessons test repo
layers:
  0: {name: core, forbid: []}
  1: {name: ui, forbid: []}
subsystems:
  backend.core:
    layer: 0
    role: 领域
    paths: [backend/core]
    claim: Core backend math
  frontend.ui_primitives:
    layer: 1
    role: 接口
    paths: [frontend/ui/primitives]
    claim: UI primitives
  frontend.ui_logistics:
    layer: 1
    role: 接口
    paths: [frontend/ui/logistics]
    claim: Logistics table UI
"""


def _write(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "lessons_repo"
    repo.mkdir()
    _write(repo, "codekeel.yaml", REPO_YAML)
    _write(repo, "backend/core/math.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    _write(repo, "frontend/ui/primitives/table.ts", "export const sticky = true;\n")
    _write(repo, "frontend/ui/logistics/panel.ts", "import { sticky } from '../primitives/table';\nexport const p = sticky;\n")
    return repo


def test_missing_lessons_file_is_silent_zero_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    repo = _make_repo(tmp_path)

    assert cli_main(["lessons", "check", "--repo", str(repo), "--json"]) == 0
    chk = json.loads(capsys.readouterr().out)
    assert chk["status"] == "ok"
    assert chk["exists"] is False
    assert chk["issues"] == []

    res_chk, rc_chk = CodeKeelQueryService(repo).check()
    assert rc_chk == 0
    assert res_chk.data["new_errors"] == []

    imp = CodeKeelQueryService(repo).impact(["backend/core/math.py"])
    assert imp.data["lessons"]["exists"] is False
    assert imp.data["lessons"]["count"] == 0


def test_impact_scoped_lesson_delivery_excludes_unrelated_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    repo = _make_repo(tmp_path)
    _write(
        repo,
        "lessons.yaml",
        """schema: codekeel.lessons.v1
lessons:
  - id: L01-sticky-focus
    modules:
      - frontend.ui_primitives
      - frontend.ui_logistics
    symptom: 逆向 Shift+Tab 被吸顶表头遮挡 24px。
    rule: 吸顶表头容器必须声明 scroll-padding-top。
    verify: 实测 Tab/Shift+Tab 遮挡 <= 1px。

  - id: L02-frontend-prefix-rule
    modules:
      - frontend
    symptom: 前端未绑定代次导致旧局回放串台。
    rule: 所有前端异步流必须绑定单调代次。
    verify: 运行乱序取消单测断言旧响应被丢弃。

  - id: L03-backend-pure-math
    modules:
      - backend.core
    symptom: 领域数学函数引入全局可变状态导致并发漂移。
    rule: backend.core 必须保持纯函数零副作用。
    verify: 运行并发重复调用确定性单测。
""",
    )

    # Validation passes cleanly
    assert cli_main(["lessons", "check", "--repo", str(repo), "--json"]) == 0
    val_data = json.loads(capsys.readouterr().out)
    assert val_data["status"] == "ok"
    assert val_data["valid_lessons_count"] == 3

    svc = CodeKeelQueryService(repo)
    _, rc_check = svc.check()
    assert rc_check == 0

    # Impact on frontend logistics panel -> gets L01 (exact) + L02 (prefix `frontend`), NOT L03!
    imp_fe = svc.impact(["frontend/ui/logistics/panel.ts"])
    fe_ids = [item["id"] for item in imp_fe.data["lessons"]["items"]]
    assert fe_ids == ["L01-sticky-focus", "L02-frontend-prefix-rule"]
    assert "L01-sticky-focus" in imp_fe.text
    assert "L03-backend-pure-math" not in imp_fe.text

    # Impact on backend core -> gets ONLY L03, NOT L01 or L02!
    imp_be = svc.impact(["backend/core/math.py"])
    be_ids = [item["id"] for item in imp_be.data["lessons"]["items"]]
    assert be_ids == ["L03-backend-pure-math"]
    assert "L01-sticky-focus" not in imp_be.text


def test_lessons_validation_catches_bad_schema_missing_fields_and_unknown_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    repo = _make_repo(tmp_path)
    _write(
        repo,
        "lessons.yaml",
        """schema: wrong.v0
lessons:
  - id: BAD1
    modules: [nonexistent.module]
    symptom: bad symptom
    rule: ""
    verify: run test
  - id: BAD1
    modules: [backend.core]
    symptom: dup id
    rule: rule
    verify: verify
""",
    )

    rc = cli_main(["lessons", "check", "--repo", str(repo), "--json"])
    assert rc == 1
    data = json.loads(capsys.readouterr().out)
    codes = {i["code"] for i in data["issues"]}
    assert "lessons_schema_invalid" in codes
    assert "unknown_lesson_module" in codes
    assert "lesson_field_missing" in codes
    assert "duplicate_lesson_id" in codes

    # `codekeel check` also surfaces lessons.yaml validation failures!
    chk_res, chk_rc = CodeKeelQueryService(repo).check()
    assert chk_rc == 1
    assert any(e["code"] == "unknown_lesson_module" for e in chk_res.data["new_errors"])


def test_lessons_over_five_per_module_triggers_compaction_and_gate_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CACHE_ENV_VAR, str(tmp_path / "cache"))
    repo = _make_repo(tmp_path)

    entries = "\n".join(
        f"""  - id: L{i:02d}-rule
    modules: [backend.core]
    symptom: symptom {i}
    rule: rule {i}
    verify: verify {i}"""
        for i in range(1, 8)
    )
    _write(repo, "lessons.yaml", f"schema: codekeel.lessons.v1\nlessons:\n{entries}\n")

    svc = CodeKeelQueryService(repo)
    imp = svc.impact(["backend/core/math.py"])
    lessons_block = imp.data["lessons"]
    assert lessons_block["total_matched"] == 7
    assert lessons_block["count"] == 5  # compacted to max 5 per module
    assert len(lessons_block["over_limit_modules"]) == 1
    assert lessons_block["over_limit_modules"][0]["module"] == "backend.core"
    assert lessons_block["over_limit_modules"][0]["active_count"] == 7
    assert "收敛提醒" in imp.text
