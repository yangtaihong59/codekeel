"""`codekeel advise` 的四条建议：该提醒时给出证据，不该提醒时安静，并说明哪些没有运行。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from codekeel.check.git_log import BULK_COMMIT_FILES, read_change_history
from codekeel.cli import main
from codekeel.config import ConfigError, parse_config_dict
from codekeel.mcp_server import CodeKeelMCPServer
from codekeel.service import CodeKeelQueryService

LAYERED = """
schema: codekeel.v2
layers: {0: {name: all}}
subsystems:
  low: {layer: 0, role: 领域, paths: [low]}
  high: {layer: 0, role: %s, paths: [high]}
"""


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()

    def write(self, **files: str) -> None:
        """`low__a="..."` 写入 `low/a.py`。"""
        for name, text in files.items():
            path = self.root / f"{name.replace('__', '/')}.py"
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def git(self, *args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(self.root), *identity, *args], check=True, capture_output=True)

    def commit(self, **files: str) -> None:
        self.write(**files)
        self.git("add", "-A")
        self.git("commit", "-qm", "change")

    def advise(self, subsystem: str | None = None) -> dict:
        return CodeKeelQueryService(self.root, db_path=self.root.parent / "i.db").advise(subsystem=subsystem).data

    def about(self, rule: str) -> list[list[str]]:
        return [a["about"] for a in self.advise()["advice"] if a["rule"] == rule]


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


@pytest.fixture
def git_repo(repo: Repo) -> Repo:
    repo.git("init", "-q")
    return repo


def test_shallow_module_unless_its_role_is_to_forward(repo: Repo) -> None:
    names = ["a", "b", "c"]
    repo.write(
        low__impl="".join(f"def {n}(x):\n    return x + 1\n" for n in names),
        high__api="from low import impl\n" + "".join(f"def {n}(x):\n    return impl.{n}(x)\n" for n in names),
    )
    (repo.root / "codekeel.yaml").write_text(LAYERED % "用例", encoding="utf-8")
    advice = [a for a in repo.advise()["advice"] if a["rule"] == "A1"]
    assert [a["about"] for a in advice] == [["high/api.py"]]
    assert advice[0]["facts"][:2] == ["3 个公开函数中有 3 个只把参数原样转交给下一层", "  第 2 行  a"]
    (repo.root / "codekeel.yaml").write_text(LAYERED % "适配", encoding="utf-8")
    assert repo.about("A1") == []


def test_mutual_dependency_points_at_the_narrowest_direction(repo: Repo) -> None:
    repo.write(
        low__a="from high.b import back\ndef one(): pass\ndef two(): pass\n",
        high__b="from low.a import one, two\ndef back(): pass\n",
    )
    (advice,) = [a for a in repo.advise()["advice"] if a["rule"] == "A2"]
    assert advice["about"] == ["high", "low"]
    assert advice["facts"] == [
        "例如 low -> high -> low，各段依次 1、2 处",
        "全部方向里最窄的是 low -> high，共 1 处：",
        "  low/a.py:1  用到 back",
    ]


def test_dependency_from_tests_does_not_close_a_cycle(repo: Repo) -> None:
    repo.write(low__a="def one(): pass\n", high__b="from low.a import one\ndef back(): pass\n")
    repo.write(low__test_a="from high.b import back\n")
    assert repo.about("A2") == []


@pytest.mark.parametrize(("together", "expected"), [(5, [["high", "low"]]), (4, [])])
def test_files_that_change_together(git_repo: Repo, together: int, expected: list) -> None:
    for i in range(together):
        git_repo.commit(low__a=f"A = {i}\n", high__b=f"B = {i}\n")
    git_repo.commit(low__c="C = 1\n")
    assert git_repo.about("A3") == expected


def test_file_that_mostly_changes_alone_is_not_scattered(git_repo: Repo) -> None:
    for i in range(5):
        git_repo.commit(low__a=f"A = {i}\n", high__b=f"B = {i}\n")
    for i in range(6):
        git_repo.commit(low__a=f"A = {i}\nALONE = True\n")
    assert git_repo.about("A3") == []


def test_widely_used_file_that_keeps_changing(git_repo: Repo) -> None:
    git_repo.write(**{f"high__u{i}": "from low.a import one\none()\n" for i in range(10)})
    for i in range(10):
        git_repo.commit(low__a=f"def one():\n    return {i}\n")
    (advice,) = [a for a in git_repo.advise()["advice"] if a["rule"] == "A4"]
    assert advice["about"] == ["low/a.py"]
    assert advice["facts"] == ["10 个生产文件依赖它；最近 10 次提交里改了 10 次"]


def test_history_follows_renames_and_skips_bulk_commits(git_repo: Repo) -> None:
    body = "".join(f"V{i} = {i}\n" for i in range(20))
    git_repo.commit(low__old=body)
    git_repo.commit(low__old=body + "NEW = 1\n")
    git_repo.git("mv", "low/old.py", "low/mid.py")
    git_repo.commit()
    git_repo.git("mv", "low/mid.py", "low/名字.py")
    git_repo.commit()
    git_repo.commit(low__名字=body, **{f"low__f{i}": "" for i in range(BULK_COMMIT_FILES)})
    files = {p.relative_to(git_repo.root).as_posix() for p in git_repo.root.rglob("*.py")}
    history = read_change_history(git_repo.root, files)
    assert history is not None
    assert (history.commits_read, history.bulk_commits, history.changes("low/名字.py")) == (5, 1, 4)
    # 分析的目录可以只是 Git 仓库的一部分
    inner = read_change_history(git_repo.root / "low", {"名字.py"})
    assert inner is not None
    assert inner.changes("名字.py") == 5


def test_missing_history_is_reported_not_hidden(repo: Repo) -> None:
    repo.write(low__a="A = 1\n")
    data = repo.advise()
    assert data["advice"] == []
    assert "A3、A4 没有运行：这里读不到 Git 历史" in data["limits"]


def test_accepted_advice_is_listed_separately_until_it_no_longer_applies(git_repo: Repo) -> None:
    accepted = "accepted_advice:\n  - {rule: A2, about: [low, high], why: 同一个概念的两半}\n"
    (git_repo.root / "codekeel.yaml").write_text(LAYERED % "用例" + accepted, encoding="utf-8")
    git_repo.commit(low__a="from high.b import back\ndef one(): pass\n", high__b="from low.a import one\ndef back(): pass\n")
    data = git_repo.advise()
    assert data["advice"] == []
    assert [a["why"] for a in data["accepted"]] == ["同一个概念的两半"]
    git_repo.write(low__a="def one(): pass\n")
    data = git_repo.advise()
    assert data["accepted"] == []
    assert [a["rule"] for a in data["accepted_outdated"]] == ["A2"]
    assert git_repo.advise(subsystem="low")["accepted_outdated"] == []


@pytest.mark.parametrize(
    "entry", [{"rule": "A2", "about": ["low"]}, {"rule": "A9", "about": ["low"], "why": "x"}, {"rule": "A2", "why": "x"}]
)
def test_accepted_advice_needs_a_known_rule_a_target_and_a_reason(entry: dict) -> None:
    with pytest.raises(ConfigError, match="accepted_advice"):
        parse_config_dict({"schema": "codekeel.v2", "accepted_advice": [entry]})


def test_command_line_and_mcp_give_the_same_advice(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.write(low__a="from high.b import back\ndef one(): pass\n", high__b="from low.a import one\ndef back(): pass\n")
    db = str(repo.root.parent / "i.db")
    assert main(["--repo", str(repo.root), "--db-path", db, "advise"]) == 0
    text = capsys.readouterr().out
    assert "A2 子系统互相依赖（1 条" in text
    assert main(["--repo", str(repo.root), "--db-path", db, "--json", "advise", "--subsystem", "low"]) == 0
    from_cli = json.loads(capsys.readouterr().out)
    call = {"name": "codekeel_advise", "arguments": {"subsystem": "low"}}
    reply = CodeKeelMCPServer(repo.root, db_path=db).handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    )
    assert reply is not None
    assert reply["result"]["structuredContent"] == from_cli
    assert main(["--repo", str(repo.root), "--db-path", db, "advise", "--subsystem", "nope"]) == 2
