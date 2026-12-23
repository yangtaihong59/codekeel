"""未声明的层号和角色必须显示为“未指定”，不能用默认值冒充架构事实。"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from codekeel.check.rules import validate_yaml_k1
from codekeel.cli import _build_starter_yaml_dict
from codekeel.config import ConfigError, format_position, load_config, parse_config_dict
from codekeel.service import CodeKeelQueryService


def _config(**sub: object) -> dict:
    return {
        "schema": "codekeel.v2",
        "thesis": "t",
        "layers": {0: {"name": "contracts"}, 3: {"name": "adapters"}},
        "subsystems": {"a.b": {"paths": ["a"], "claim": "c", **sub}},
    }


def test_format_position_covers_all_four_cases() -> None:
    assert format_position("存储", 3) == "存储，第 3 层"
    assert format_position("工具", None) == "工具，层未指定"
    assert format_position("", 0) == "角色未指定，第 0 层"
    assert format_position("", None) == "角色与层未指定"


def test_explicit_null_is_unspecified_but_missing_field_is_an_error(tmp_path: Path) -> None:
    sub = parse_config_dict(_config(layer=None, role=None)).subsystems["a.b"]
    assert (sub.layer, sub.role) == (None, "")
    for broken in ({"layer": 0}, {"role": "领域"}):
        with pytest.raises(ConfigError):
            parse_config_dict(_config(**broken))

    target = tmp_path / "codekeel.yaml"
    target.write_text(yaml.safe_dump(_config(layer=None, role=None), allow_unicode=True), encoding="utf-8")
    assert validate_yaml_k1(target) == []


def test_auto_partition_and_starter_yaml_never_invent_a_layer(tmp_path: Path) -> None:
    for rel in ("app/core.py", "tests/test_core.py"):
        (tmp_path / rel).parent.mkdir(exist_ok=True)
        (tmp_path / rel).write_text("def f() -> int:\n    return 1\n", encoding="utf-8")

    config = load_config(tmp_path)
    assert {s.id: (s.role, s.layer) for s in config.subsystems.values()} == {
        "app": ("", None),
        "tests": ("工具", None),
    }
    card = CodeKeelQueryService(tmp_path).orient("app/core.py::f").text
    assert "角色与层未指定" in card
    assert "第 0 层" not in card

    starter = _build_starter_yaml_dict(tmp_path)
    assert starter["subsystems"]["app"]["layer"] is None
    assert starter["subsystems"]["app"]["role"] is None
