"""从 Git 历史读出每个文件被哪些提交改过；A3、A4 两条建议的唯一数据来源。"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT_COMMITS = 500
# 格式化、批量改名之类的提交会把无关文件连在一起，不能说明它们因同一个原因而变。
BULK_COMMIT_FILES = 20


@dataclass(frozen=True)
class ChangeHistory:
    """最近若干次提交里各文件的改动；路径已换成文件现在的名字。"""

    commits_read: int
    bulk_commits: int
    commits_by_file: dict[str, frozenset[int]]
    commit_shas: tuple[str, ...] = ()
    window_head: str = "HEAD"

    @property
    def newest_commit(self) -> str:
        return self.commit_shas[0] if self.commit_shas else ""

    @property
    def oldest_commit(self) -> str:
        return self.commit_shas[-1] if self.commit_shas else ""

    def changes(self, path: str) -> int:
        return len(self.commits_by_file.get(path, ()))

    def together(self, a: str, b: str) -> int:
        return len(self.commits_by_file.get(a, frozenset()) & self.commits_by_file.get(b, frozenset()))

    def together_shas(self, a: str, b: str) -> list[str]:
        if not self.commit_shas:
            return []
        shared = sorted(self.commits_by_file.get(a, frozenset()) & self.commits_by_file.get(b, frozenset()))
        return [self.commit_shas[idx] for idx in shared if 0 <= idx < len(self.commit_shas)]


def read_change_history(
    repo_root: Path,
    files: set[str],
    commits: int = DEFAULT_COMMITS,
    *,
    rev: str = "HEAD",
) -> ChangeHistory | None:
    """读取 `rev` 之前改动过 `files` 的最近 `commits` 次非合并提交；不在 Git 仓库里或没有提交时返回 None。"""
    command = ["git", "-C", str(repo_root), "log", rev, f"--max-count={commits}", "--no-merges", "--relative"]
    command += ["-M", "--name-status", "-z", "--format=%x01%H%x00", "--", "."]
    try:
        done = subprocess.run(command, capture_output=True, check=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    batches = done.stdout.decode("utf-8", errors="surrogateescape").split("\x01")[1:]
    if not batches:
        return None

    current_name: dict[str, str] = {}  # 旧路径 -> 现在的路径；从新到旧读，所以改名总是先于旧名字出现
    found: dict[str, set[int]] = {}
    commit_shas: list[str] = []
    bulk = 0
    for number, batch in enumerate(batches):
        sha_part, _, rest = batch.partition("\0")
        commit_shas.append(sha_part.strip())
        touched = {current_name.get(p, p) for p in _changed_paths(rest, current_name)} & files
        if len(touched) > BULK_COMMIT_FILES:
            bulk += 1
            continue
        for path in touched:
            found.setdefault(path, set()).add(number)
    return ChangeHistory(
        len(batches),
        bulk,
        {path: frozenset(numbers) for path, numbers in found.items()},
        commit_shas=tuple(commit_shas),
        window_head=rev,
    )


def _changed_paths(batch: str, current_name: dict[str, str]) -> list[str]:
    """一次提交改动的路径；遇到改名时在 `current_name` 里记下旧名字的去向。"""
    fields = iter(batch.strip("\0\n").split("\0"))
    paths: list[str] = []
    for status in fields:
        status = status.strip()
        if not status:
            continue
        path = next(fields, "")
        if status[0] in "RC":
            old, path = path, next(fields, "")
            if status[0] == "R":
                current_name[old] = current_name.get(path, path)
        paths.append(path)
    return paths
