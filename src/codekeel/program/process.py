"""运行外部工具并查找可执行文件，把缺失、超时或失败整理为单行提示。"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import tempfile
from collections import namedtuple
from collections.abc import Mapping, Sequence
from pathlib import Path

from codekeel.program.adapter import ToolError

DEFAULT_TIMEOUT_S = 120.0
CommandResult = namedtuple("CommandResult", ("stdout", "stderr"))


def _last_line(*streams: str) -> str:
    line = next((ln.strip() for s in streams for ln in reversed(s.splitlines()) if ln.strip()), "")
    return " ".join(line.split())[:180] if line else "无输出"


def run_command(
    argv: Sequence[str | os.PathLike[str]],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str | None] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    tool_name: str = "",
    install_hint: str = "",
) -> CommandResult:
    """独立进程组运行外部命令，输出写临时文件，超时清理整组，失败抛 ToolError。"""
    cmd = [os.fspath(a) for a in argv]
    tool = tool_name or Path(cmd[0]).name
    hint = install_hint or f"请安装 {tool} 或在 codekeel.yaml 中指定路径。"
    proc_env = {k: v for k, v in {**os.environ, **env}.items() if v is not None} if env else None
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        popen_kw: dict[str, object] = (
            {"start_new_session": True}
            if os.name == "posix"
            else {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        )
        try:
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=proc_env, stdin=subprocess.DEVNULL,
                stdout=out_f, stderr=err_f, **popen_kw,
            )
        except OSError as exc:
            raise ToolError(f"{tool} 失败（{type(exc).__name__}）：{_last_line(str(exc))}；{hint}") from exc
        timed_out = False
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            with contextlib.suppress(OSError):
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read().decode("utf-8", errors="replace")
        stderr = err_f.read().decode("utf-8", errors="replace")
    if timed_out or proc.returncode != 0:
        reason = f"超时（{timeout_s:.1f}s）" if timed_out else f"退出码 {proc.returncode}"
        raise ToolError(f"{tool} 失败（{reason}）：{_last_line(stderr, stdout)}；{hint}")
    return CommandResult(stdout, stderr)


def find_tool(
    name: str, configured: str | Path | None = None, *,
    repo_root: Path | None = None, install_hint: str = "",
) -> Path:
    """按配置路径、PATH、~/.cargo/bin、node_modules/.bin 查找可执行文件。"""
    if configured is not None and (raw := str(configured).strip()):
        cand = Path(raw).expanduser()
        if not cand.is_absolute():
            if "/" not in raw and "\\" not in raw and (found := shutil.which(raw)):
                return Path(found)
            cand = (repo_root / cand) if repo_root else cand.resolve()
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
        raise ToolError(f"指定的 {name} 路径不存在或不可执行：{raw}；请检查 codekeel.yaml 配置。")
    if found := shutil.which(name):
        return Path(found)
    base = repo_root or Path.cwd()
    names = (name, f"{name}.exe", f"{name}.cmd") if os.name == "nt" and not Path(name).suffix else (name,)
    cands = [
        *(Path.home() / ".cargo/bin" / n for n in names),
        *(base / "node_modules/.bin" / n for n in names),
    ]
    for cand in cands:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise ToolError(f"未找到 {name}：{install_hint or f'请安装 {name} 或在 codekeel.yaml 中指定路径。'}")
