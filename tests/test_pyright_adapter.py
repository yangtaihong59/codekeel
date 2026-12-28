"""Offline tests for `codekeel.program.pyright` (no external scip-python required)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from codekeel.program.adapter import Request, ToolError
from codekeel.program.pyright import PyrightAdapter, PythonLanguage
from codekeel.program.scip import read_scip


def _enc_varint(val: int) -> bytes:
    if val < 0:
        val += 1 << 64
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        out.append(b | 0x80 if val else b)
        if not val:
            return bytes(out)


def _pb_varint(fnum: int, val: int) -> bytes:
    return _enc_varint((fnum << 3) | 0) + _enc_varint(val)


def _pb_bytes(fnum: int, payload: bytes) -> bytes:
    return _enc_varint((fnum << 3) | 2) + _enc_varint(len(payload)) + payload


def _occ(rng: list[int], sym: str, roles: int = 8, encl: list[int] | None = None) -> dict[str, Any]:
    d: dict[str, Any] = {"range": rng, "symbol": sym, "roles": roles}
    if encl:
        d["enclosing_range"] = encl
    return d


def _build_scip(documents: list[dict[str, Any]]) -> bytes:
    chunks: list[bytes] = []
    for doc in documents:
        dp = [_pb_bytes(1, doc["relative_path"].encode("utf-8"))]
        for occ in doc.get("occurrences", ()):
            op = [_pb_bytes(1, b"".join(_enc_varint(x) for x in occ["range"])),
                  _pb_bytes(2, occ["symbol"].encode("utf-8"))]
            if occ.get("roles"):
                op.append(_pb_varint(3, occ["roles"]))
            if occ.get("enclosing_range"):
                op.append(_pb_bytes(7, b"".join(_enc_varint(x) for x in occ["enclosing_range"])))
            dp.append(_pb_bytes(2, b"".join(op)))
        for sym in doc.get("symbols", ()):
            sp = [_pb_bytes(1, sym["symbol"].encode("utf-8"))]
            for doc_s in sym.get("documentation", ()):
                sp.append(_pb_bytes(3, doc_s.encode("utf-8")))
            for rel_sym, is_impl in sym.get("relationships", ()):
                rp = [_pb_bytes(1, rel_sym.encode("utf-8"))]
                if is_impl:
                    rp.append(_pb_varint(3, 1))
                sp.append(_pb_bytes(4, b"".join(rp)))
            dp.append(_pb_bytes(3, b"".join(sp)))
        chunks.append(_pb_bytes(2, b"".join(dp)))
    return b"".join(chunks)


def _read_py(scip_file: Path, repo: Path, files: tuple[str, ...]):
    return read_scip(scip_file, repo, PythonLanguage(), files=files)


def test_read_scip_python_definitions_roles_and_blind(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "src/pkg/app.py").write_text(
        "from typing import Protocol\nfrom enum import Enum\nfrom . import helper\nimport missing_ext\n\n"
        "LIMIT: int = 10\n\n"
        "class Runner(Protocol):\n    def run(self) -> int: ...\n\n"
        "class Mode(Enum):\n    FAST = 1\n\n"
        "class Worker(Runner):\n    def run(self) -> int:\n        def inner() -> int:\n"
        "            return helper.work(LIMIT)\n        return inner()\n\n"
        "def caller(x, fn):\n    x.silent_call()\n    fn()\n    missing_ext.go()\n    [fn][0]()\n",
        encoding="utf-8",
    )
    (repo / "src/pkg/helper.py").write_text(
        "def work(n: int) -> int:\n    return n + 1\n", encoding="utf-8",
    )
    (repo / "src/pkg/skipped.py").write_text("x = 1\n", encoding="utf-8")

    p = "scip-python python pkg 1.0 "
    app, hlp = f"{p}`src.pkg.app`/", f"{p}`src.pkg.helper`/"
    std = "scip-python python python-stdlib 3.12 "
    sf = tmp_path / "index.scip"
    sf.write_bytes(_build_scip([
        {
            "relative_path": "src/pkg/app.py",
            "occurrences": [
                _occ([0, 0, 0], f"{app}__init__:", 1),
                _occ([2, 14, 20], f"{p}helper/__init__:"),
                _occ([3, 7, 18], f"{p}missing_ext/__init__:"),
                _occ([5, 0, 5], f"{app}LIMIT.LIMIT.", 1),
                _occ([7, 6, 12], f"{app}Runner#", 1, [7, 0, 8, 29]),
                _occ([8, 8, 11], f"{app}Runner#run().", 1, [8, 4, 29]),
                _occ([10, 6, 10], f"{app}Mode#", 1, [10, 0, 11, 12]),
                _occ([13, 6, 12], f"{app}Worker#", 1, [13, 0, 17, 22]),
                _occ([13, 13, 19], f"{app}Runner#"),
                _occ([14, 8, 11], f"{app}Worker#run().", 1, [14, 4, 17, 22]),
                _occ([15, 12, 17], f"{app}Worker#run().inner().", 1, [15, 8, 16, 37]),
                _occ([16, 26, 30], f"{hlp}work()."),
                _occ([16, 31, 36], f"{app}LIMIT.LIMIT."),
                _occ([17, 15, 20], f"{app}Worker#run().inner()."),
                _occ([19, 4, 10], f"{app}caller().", 1, [19, 0, 23, 13]),
                _occ([19, 14, 16], f"{app}caller().(fn)", 1),
                _occ([21, 4, 6], f"{app}caller().(fn)"),
            ],
            "symbols": [
                {"symbol": f"{app}Runner#",
                 "documentation": ["```python\nclass Runner(Protocol):\n```", "Runner port."],
                 "relationships": [(f"{std}typing/Protocol#", True)]},
                {"symbol": f"{app}Mode#",
                 "documentation": ["```python\nclass Mode(Enum):\n```"],
                 "relationships": [(f"{std}enum/Enum#", True)]},
                {"symbol": f"{app}Worker#",
                 "documentation": ["```python\nclass Worker(Runner):\n```"],
                 "relationships": [(f"{app}Runner#", True)]},
                {"symbol": f"{app}Worker#run().",
                 "documentation": ["```python\ndef run(self) -> int:\n```"],
                 "relationships": [(f"{app}Runner#run().", True)]},
            ],
        },
        {
            "relative_path": "src/pkg/helper.py",
            "occurrences": [
                _occ([0, 0, 0], f"{hlp}__init__:", 1),
                _occ([0, 4, 8], f"{hlp}work().", 1, [0, 0, 1, 16]),
            ],
            "symbols": [{"symbol": f"{hlp}work().",
                         "documentation": ["```python\ndef work(n: int) -> int:\n```", "Increment n."]}],
        },
    ]))

    prog = _read_py(sf, repo, ("src/pkg/app.py", "src/pkg/helper.py", "src/pkg/skipped.py"))
    by_name = {(d.path, d.owner, d.name): d for d in prog.definitions}
    assert by_name[("src/pkg/app.py", "", "LIMIT")].kind == "const"
    assert by_name[("src/pkg/app.py", "", "Runner")].kind == "port"
    assert by_name[("src/pkg/app.py", "", "Runner")].doc == "Runner port."
    assert by_name[("src/pkg/app.py", "", "Mode")].kind == "type"
    assert by_name[("src/pkg/app.py", "", "Worker")].kind == "class"
    assert by_name[("src/pkg/app.py", "Worker", "run")].kind == "method"
    assert by_name[("src/pkg/app.py", "Worker.run", "inner")].kind == "function"
    assert by_name[("src/pkg/helper.py", "", "work")].signature == "def work(n: int) -> int:"

    imports = {(r.path, r.line, r.target, r.external) for r in prog.references if r.role == "import"}
    assert ("src/pkg/app.py", 3, "src/pkg/helper.py", "") in imports
    assert ("src/pkg/app.py", 4, "", "missing_ext") in imports
    calls = {(r.line, r.target) for r in prog.references if r.role == "call"}
    assert (17, f"{hlp}work().") in calls
    assert (18, f"{app}Worker#run().inner().") in calls
    impls = {(r.line, r.target) for r in prog.references if r.role == "implement"}
    assert (14, f"{app}Runner#") in impls
    assert (15, f"{app}Runner#run().") in impls

    blinds = {(b.line, b.name, b.reason) for b in prog.blind}
    assert (21, "silent_call", "pyright silent") in blinds
    assert (22, "fn", "indirect callable") in blinds
    assert (23, "go", "pyright silent") in blinds
    assert (24, "<dynamic>", "dynamic call expression") in blinds
    assert "src/pkg/skipped.py" in prog.uncovered


def test_utf16_to_utf8_column_conversion(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "u.py").write_text(
        'def 龙骨(x: int) -> int:\n    s = "中文" + str(x)\n    return len(s)\n', encoding="utf-8",
    )
    sf = tmp_path / "u.scip"
    sf.write_bytes(_build_scip([{
        "relative_path": "u.py",
        "occurrences": [
            _occ([0, 4, 6], "scip-python python u 0.1 u/`龙骨`().", 1, [0, 0, 2, 17]),
            _occ([1, 15, 18], "scip-python python python-stdlib 3.12 builtins/str#"),
        ],
    }]))
    prog = _read_py(sf, repo, ("u.py",))
    assert prog.definitions[0].name == "龙骨" and prog.definitions[0].span == (1, 0, 3, 17)
    str_refs = [r for r in prog.references if r.external == "builtins.str"]
    assert len(str_refs) == 1
    assert (str_refs[0].line, str_refs[0].col, str_refs[0].role) == (2, 19, "call")


def test_adapter_inputs_src_pythonpath_and_missing_binary(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (repo / "src/a.py").write_text("def f() -> int:\n    return 1\n", encoding="utf-8")
    scip_file = tmp_path / "pre.scip"
    scip_file.write_bytes(_build_scip([{
        "relative_path": "src/a.py",
        "occurrences": [_occ([0, 4, 5], "scip-python python demo 0.1 a/f().", 1, [0, 0, 1, 12])],
    }]))
    recorded_pypath = tmp_path / "pypath.txt"
    fake_bin = tmp_path / "fake-scip-python"
    fake_bin.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "0.6.8-test"; exit 0; fi\n'
        f'printf "%s" "$PYTHONPATH" > "{recorded_pypath}"\n'
        'while [ $# -gt 0 ]; do\n'
        '  if [ "$1" = "--output" ]; then out="$2"; shift 2; else shift; fi\n'
        'done\n'
        f'cp "{scip_file}" "$out"\n',
        encoding="utf-8",
    )
    fake_bin.chmod(0o755)
    adapter = PyrightAdapter()
    req = Request(
        repo_root=repo, files=("src/a.py",), work_dir=tmp_path / "work",
        options={"command": str(fake_bin)},
    )
    assert tuple(adapter.inputs(req)) == ("pyproject.toml",)
    assert adapter.version(req) == "scip-python 0.6.8-test"
    prog = adapter.analyze(req)
    assert [d.name for d in prog.definitions] == ["f"]
    assert str(repo / "src") in recorded_pypath.read_text(encoding="utf-8").split(":")
    assert sorted(p.name for p in repo.iterdir()) == ["pyproject.toml", "src"]

    with pytest.raises(ToolError, match="不可执行"):
        adapter.version(Request(repo, (), tmp_path / "w2", {"command": str(tmp_path / "missing")}))


def test_python_type_checking_overload_property_and_test_regions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    for d in ("pkg", "tests", "cache_dir"):
        (repo / d).mkdir(parents=True)
    (repo / "cache_dir/CACHEDIR.TAG").write_text(
        "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8",
    )
    (repo / "pkg/types.py").write_text("class Spec:\n    pass\n", encoding="utf-8")
    (repo / "pkg/runtime_mod.py").write_text("def make() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "pkg/core.py").write_text(
        "from typing import TYPE_CHECKING, overload\n"
        "if TYPE_CHECKING:\n    from .types import Spec\nelse:\n    from .runtime_mod import make\n\n"
        "@overload\ndef parse(x: int) -> int: ...\n@overload\ndef parse(x: str) -> str: ...\n"
        "def parse(x):\n    return make()\n\n"
        "class Box:\n    @property\n    def value(self) -> int:\n        return 1\n"
        "    @value.setter\n    def value(self, v: int) -> None:\n        make()\n",
        encoding="utf-8",
    )
    (repo / "tests/test_core.py").write_text("def test_ok() -> None:\n    pass\n", encoding="utf-8")
    (repo / "cache_dir/ignored.py").write_text("x = 1\n", encoding="utf-8")

    p = "scip-python python pkg 1.0 "
    tp, rm, cr, tc = (f"{p}`pkg.types`/", f"{p}`pkg.runtime_mod`/",
                      f"{p}`pkg.core`/", f"{p}`tests.test_core`/")
    sf = tmp_path / "idx.scip"
    sf.write_bytes(_build_scip([
        {"relative_path": "pkg/types.py", "occurrences": [
            _occ([0, 0, 0], f"{tp}__init__:", 1),
            _occ([0, 6, 10], f"{tp}Spec#", 1, [0, 0, 1, 8]),
        ]},
        {"relative_path": "pkg/runtime_mod.py", "occurrences": [
            _occ([0, 0, 0], f"{rm}__init__:", 1),
            _occ([0, 4, 8], f"{rm}make().", 1, [0, 0, 1, 12]),
        ]},
        {"relative_path": "pkg/core.py", "occurrences": [
            _occ([0, 0, 0], f"{cr}__init__:", 1),
            _occ([2, 10, 15], f"{p}types/__init__:"),
            _occ([2, 23, 27], f"{tp}Spec#"),
            _occ([4, 10, 21], f"{p}runtime_mod/__init__:"),
            _occ([4, 29, 33], f"{rm}make()."),
            _occ([7, 4, 9], f"{cr}parse().", 1, [6, 0, 7, 29]),
            _occ([9, 4, 9], f"{cr}parse()."),
            _occ([10, 4, 9], f"{cr}parse()."),
            _occ([11, 11, 15], f"{rm}make()."),
            _occ([13, 6, 9], f"{cr}Box#", 1, [13, 0, 19, 14]),
            _occ([15, 8, 13], f"{cr}Box#value().", 1, [14, 4, 16, 16]),
            _occ([18, 8, 13], f"{cr}Box#value()."),
            _occ([19, 8, 12], f"{rm}make()."),
        ]},
        {"relative_path": "tests/test_core.py", "occurrences": [
            _occ([0, 0, 0], f"{tc}__init__:", 1),
            _occ([0, 4, 11], f"{tc}test_ok().", 1, [0, 0, 1, 8]),
        ]},
    ]))
    files = ("pkg/core.py", "pkg/types.py", "pkg/runtime_mod.py",
             "tests/test_core.py", "cache_dir/ignored.py")
    prog = _read_py(sf, repo, files)
    core_imports = {
        (r.line, r.role, r.target)
        for r in prog.references if r.path == "pkg/core.py" and r.role in ("import", "import_type")
    }
    # `from .types import Spec` 用到的是 Spec；路过的 pkg/types.py 不另记一条
    assert core_imports == {(3, "import_type", f"{tp}Spec#"), (5, "import", f"{rm}make().")}

    parse_defs = [d for d in prog.definitions if d.name == "parse"]
    assert len(parse_defs) == 1 and (parse_defs[0].span[0], parse_defs[0].span[2]) == (11, 12)
    assert not any(r.line in (10, 11) and r.target == parse_defs[0].key for r in prog.references)

    val_defs = sorted((d for d in prog.definitions if d.name == "value"), key=lambda d: d.span[0])
    assert len(val_defs) == 2 and val_defs[0].span[0] == 15
    assert (val_defs[1].span[0], val_defs[1].span[2]) == (18, 20)
    assert prog.test_regions == {"tests/test_core.py": [(1, 2)]}
    assert "cache_dir/ignored.py" not in prog.files and "cache_dir/ignored.py" not in prog.uncovered


def test_standard_library_module_is_not_a_repo_file_of_the_same_name(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/json.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pkg/use.py").write_text("import json\nfrom . import json as own\n", encoding="utf-8")
    ours, std = "scip-python python pkg 0.0.0 ", "scip-python python python-stdlib 3.11 "
    (sf := tmp_path / "i.scip").write_bytes(_build_scip([
        {"relative_path": "pkg/json.py", "occurrences": [_occ([0, 0, 0], f"{ours}`pkg.json`/__init__:", 1)]},
        {"relative_path": "pkg/use.py", "occurrences": [
            _occ([0, 0, 0], f"{ours}`pkg.use`/__init__:", 1), _occ([0, 7, 11], f"{std}json/__init__:"),
            _occ([1, 14, 18], f"{ours}json/__init__:"),
        ]},
    ]))
    refs = _read_py(sf, tmp_path, ("pkg/json.py", "pkg/use.py")).references
    assert [(r.line, r.target, r.external) for r in refs] == [(1, "", "json"), (2, "pkg/json.py", "")]
