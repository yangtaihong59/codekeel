"""没有生效的规则必须写明，不能与“没有发现问题”混为一谈。"""

from __future__ import annotations

from pathlib import Path

from codekeel.check.runner import run_check

CONCLUSION = "结论  已生效的规则未发现新增错误"

FULL_YAML = """\
schema: codekeel.v2
layers:
  0: {name: core, forbid: []}
  1: {name: app, forbid: []}
subsystems:
  core.mod: {layer: 0, role: 领域, paths: [src/core]}
  app.query: {layer: 1, role: 查询, paths: [src/app]}
"""

# 显式 null 表示“尚未指定”；漏写字段则是 K1 错误。
UNSPECIFIED = "layer: null, role: null"


def _repo(tmp_path: Path, yaml: str | None = None, **files: str) -> Path:
    contents = {"src/core/a.py": "def fa():\n    return 1\n", "src/app/b.py": "from core.a import fa\n"}
    contents |= {name.replace("__", "/") + ".py": text for name, text in files.items()}
    if yaml is not None:
        contents["codekeel.yaml"] = yaml
    for rel, text in contents.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def _gaps(data: dict) -> dict[str, tuple[str, str]]:
    return {g["rule"]: (g["status"], g["reason"]) for g in data["inactive_rules"]}


def test_without_yaml_lists_every_rule_that_did_not_run(tmp_path: Path) -> None:
    res, code = run_check(_repo(tmp_path))
    assert code == 0
    gaps = _gaps(res.data)
    assert {rule: status for rule, (status, _) in gaps.items()} == {
        "K1": "inactive",
        "K2": "inactive",
        "K3": "inactive",
        "K4": "partial",
        "K5": "inactive",
        "K6": "inactive",
    }
    assert all("没有 codekeel.yaml" in reason for _, reason in gaps.values())
    assert "K1、K2、K3 未生效：没有 codekeel.yaml" in res.text
    assert "K4 部分未生效：" in res.text
    assert "K5 未生效：没有 codekeel.yaml，2 个子系统未指定层号" in res.text
    assert CONCLUSION in res.text
    assert "所有规则检查通过" not in res.text


def test_fully_declared_yaml_reports_no_gap(tmp_path: Path) -> None:
    res, code = run_check(_repo(tmp_path, FULL_YAML))
    assert code == 0
    assert res.data["inactive_rules"] == []
    assert "未生效" not in res.text
    assert CONCLUSION in res.text


def test_missing_layers_and_roles_in_yaml(tmp_path: Path) -> None:
    yaml = FULL_YAML.replace("layer: 0, role: 领域", UNSPECIFIED).replace("layer: 1, role: 查询", UNSPECIFIED)
    res, code = run_check(_repo(tmp_path, yaml))
    assert code == 0
    assert _gaps(res.data) == {
        "K5": ("inactive", "2 个子系统未指定层号"),
        "K6": ("inactive", "2 个子系统未指定角色，且没有角色为“查询”的子系统"),
    }
    assert "K5 未生效：2 个子系统未指定层号" in res.text


def test_partly_declared_yaml_is_reported_as_partial(tmp_path: Path) -> None:
    res, _ = run_check(_repo(tmp_path, FULL_YAML.replace("layer: 0, role: 领域", UNSPECIFIED)))
    assert _gaps(res.data) == {
        "K5": ("partial", "2 个子系统中有 1 个未指定层号"),
        "K6": ("partial", "2 个子系统中有 1 个未指定角色"),
    }
    assert "K5 部分未生效：2 个子系统中有 1 个未指定层号" in res.text


def test_files_outside_every_subsystem_are_not_covered(tmp_path: Path) -> None:
    repo = _repo(tmp_path, FULL_YAML, src__extra__c="X = 1\n")
    res, _ = run_check(repo)
    assert {rule: status for rule, (status, _) in _gaps(res.data).items()} == {
        "K5": "partial",
        "K6": "partial",
        "K8": "partial",
    }
    assert "K5、K6、K8 部分未生效：1 个文件不属于任何子系统" in res.text


def test_gaps_are_still_listed_when_the_check_fails(tmp_path: Path) -> None:
    repo = _repo(tmp_path, src__core__a="def _fa():\n    return 1\n", src__app__b="from core.a import _fa\n")
    res, code = run_check(repo)
    assert code == 1
    assert "K5 未生效：" in res.text
    assert CONCLUSION not in res.text


def test_invalid_yaml_says_the_other_rules_did_not_run(tmp_path: Path) -> None:
    res, code = run_check(_repo(tmp_path, FULL_YAML.replace("layer: 0", "layer: 7")))
    assert code == 1
    assert set(_gaps(res.data)) == {"K2", "K3", "K4", "K5", "K6", "K7", "K8"}
    assert "K2、K3、K4、K5、K6、K7、K8 未生效：K1 未通过，尚未运行" in res.text
