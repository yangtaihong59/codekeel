"""登记名只在字符串确实对应仓内可调用目标或类时产生；其余字符串只算常量内容。"""
from __future__ import annotations

from pathlib import Path

import pytest

from codekeel.service import CodeKeelQueryService
from codekeel.view.cards import open_fresh_index

FILES = {
    "pkg/__init__.py": "",
    "pkg/handlers.py": '''"""Handlers."""


class Exporter:
    """Export things."""


def do_sync() -> None:
    """Synchronise."""


def do_clean() -> None:
    """Clean."""


def split() -> str:
    """A function whose name also appears as a local variable elsewhere."""
    return "x"
''',
    "pkg/app.py": '''"""Entry points."""
from pkg import handlers
from pkg.handlers import Exporter, do_clean, do_sync, split

COMMANDS = {"sync-now": do_sync, "export-all": Exporter, "retries": 3}
lower_table = {"clean-lower": do_clean}
PRESETS = {"alpha-preset": ("builds", "beta-member")}


@app.command("decorated-cmd")
def decorated() -> None:
    """Decorated."""


@register_model("decorated-model")
class Model:
    """Registered class."""


def wire(registry, parser) -> None:
    """Wire everything."""
    registry.register("called-reg", handlers.do_sync)
    registry.register("ghost-reg", missing_handler)
    registry.add_command("two-part", split, do_clean)
    clean = parser.add_parser("clean-cmd")
    clean.set_defaults(func=do_clean)
    parser.add_parser("orphan-cmd")


def summarize(split, record) -> dict:
    """Plain result dictionary."""
    status = record.get("fetched-key", do_sync)
    return {"holdout-stop": 1, "status-key": status, "split-key": split}


class Runner:
    """Dispatches to its own methods."""

    @property
    def state(self) -> str:
        """Current state."""
        return "on"

    def _go(self) -> None:
        """Go."""

    def run(self, name: str):
        """Run by name."""
        table = {"go-method": self._go, "state-key": self.state}
        return table[name]
''',
}


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    for rel, content in FILES.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return tmp_path


def _registered(repo: Path) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    with open_fresh_index(repo) as ctx:
        for node_id, text in ctx.conn.execute("SELECT node_id, text FROM notes WHERE tag = 'registered_name'"):
            out.setdefault(text, set()).add(node_id)
    return out


def test_registered_names_point_at_resolved_targets(repo: Path) -> None:
    assert _registered(repo) == {
        "sync-now": {"pkg/handlers.py::do_sync"},
        "export-all": {"pkg/handlers.py::Exporter"},
        "clean-lower": {"pkg/handlers.py::do_clean"},
        "decorated-cmd": {"pkg/app.py::decorated"},
        "decorated-model": {"pkg/app.py::Model"},
        "called-reg": {"pkg/handlers.py::do_sync"},
        "two-part": {"pkg/handlers.py::split", "pkg/handlers.py::do_clean"},
        "clean-cmd": {"pkg/handlers.py::do_clean"},
        "go-method": {"pkg/app.py::Runner._go"},
    }


@pytest.mark.parametrize("name", ["holdout-stop", "status-key", "split-key", "state-key", "fetched-key"])
def test_plain_dictionary_keys_do_not_resolve(repo: Path, name: str) -> None:
    res = CodeKeelQueryService(repo).orient(name)
    assert res.data.get("matched_tier") != 3
    assert "id" not in res.data


@pytest.mark.parametrize(
    ("query", "owner"),
    [
        ("alpha-preset", "pkg/app.py::PRESETS"),
        ("beta-member", "pkg/app.py::PRESETS"),
        ("orphan-cmd", "pkg/app.py::wire"),
        ("ghost-reg", "pkg/app.py::wire"),
    ],
)
def test_constant_content_is_searchable_but_only_as_candidate(repo: Path, query: str, owner: str) -> None:
    svc = CodeKeelQueryService(repo)
    res = svc.orient(query)
    assert res.data["matched_tier"] == 5
    assert res.data["candidates"][0]["id"] == owner
    assert "内容含" in res.text
    card = svc.orient(owner)
    assert "登记名" not in card.text
