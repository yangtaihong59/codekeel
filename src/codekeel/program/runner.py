"""按输入哈希缓存工具版本号与 Program 结果，为索引构建提供延迟执行的 ToolRun。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import operator
import os
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import fields
from pathlib import Path
from typing import Any

from codekeel.program.adapter import Adapter, Request, ToolError
from codekeel.program.process import find_tool
from codekeel.program.program import Blind, Definition, Program, Reference

CACHE_FORMAT_VERSION = 3
_BIN_NAMES = {"pyright": "scip-python"}
_DEF_ROW = operator.attrgetter(*(f.name for f in fields(Definition)))
_REF_ROW = operator.attrgetter(*(f.name for f in fields(Reference)))
_BLIND_ROW = operator.attrgetter(*(f.name for f in fields(Blind)))


def _sha256_path(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()
    except OSError:
        return "MISSING"


def _write_json(target: Path, payload: Any) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    # 并发线程（如 codekeel serve）共享同一 PID，加入线程号避免写同一临时文件。
    tmp = target.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=True, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _cached_version(
    cache_dir: Path, adapter: Adapter, root: Path, opts: Mapping[str, Any], value: str = ""
) -> str | None:
    # 以二进制路径、大小、mtime 缓存版本号，避免每次只读查询都拉起外部进程查 --version。
    raw = opts.get("command")
    if isinstance(raw, (list, tuple)):
        return None  # 命令带参数（如 `node cli.js`）时，单看第一个词判断不出版本变没变
    with contextlib.suppress(ToolError, OSError, ValueError):
        p = find_tool(_BIN_NAMES.get(adapter.name, adapter.name), raw, repo_root=root).resolve()
        st = p.stat()
        sig, key = [str(p), st.st_size, st.st_mtime_ns], f"{adapter.lang}:{adapter.name}"
        vf = cache_dir / "tools" / "versions.json"
        try:
            data = json.loads(vf.read_text("utf-8")) if vf.is_file() else {}
        except (OSError, ValueError):
            data = {}
        if not value:
            ent = data.get(key) if isinstance(data, dict) else None
            return ent[1] if isinstance(ent, list) and len(ent) == 2 and ent[0] == sig else None
        data = data if isinstance(data, dict) else {}
        data[key] = [sig, value]
        _write_json(vf, data)
    return None


def _cache_key(
    root: Path, lang: str, tool: str, ver: str, files: Sequence[str],
    inputs: Sequence[str], opts: Mapping[str, Any],
) -> str:
    h = hashlib.sha256()
    hdr = {"v": CACHE_FORMAT_VERSION, "lang": lang, "tool": tool, "ver": ver, "opts": dict(opts)}
    h.update(json.dumps(hdr, sort_keys=True, ensure_ascii=True, default=str).encode())
    for rel in files:
        h.update(f"\0F:{rel}:{_sha256_path(root / rel)}".encode())
    for raw in inputs:
        p = Path(raw)
        h.update(f"\0I:{raw}:{_sha256_path(p if p.is_absolute() else root / p)}".encode())
    return h.hexdigest()


def _save_program(cache_file: Path, key: str, prog: Program) -> None:
    # 缓存目录在共享仓库下可能被他人写入，只用 JSON 按字段顺序存行数组，不用可执行代码的 pickle。
    _write_json(cache_file, {
        "v": CACHE_FORMAT_VERSION, "key": key, "files": prog.files,
        "definitions": [_DEF_ROW(d) for d in prog.definitions],
        "references": [_REF_ROW(r) for r in prog.references],
        "blind": [_BLIND_ROW(b) for b in prog.blind],
        "uncovered": prog.uncovered, "test_regions": prog.test_regions, "warnings": prog.warnings,
    })


def _load_program(cache_file: Path, key: str) -> Program | None:
    if not cache_file.is_file():
        return None
    try:
        d = json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or d.get("v") != CACHE_FORMAT_VERSION or d.get("key") != key:
            return None
        return Program(
            files=d["files"],
            definitions=[Definition(*r[:4], tuple(r[4]), *r[5:]) for r in d["definitions"]],
            references=[Reference(*r) for r in d["references"]],
            blind=[Blind(*r) for r in d["blind"]],
            uncovered=d["uncovered"],
            test_regions={p: [tuple(s) for s in ss] for p, ss in d["test_regions"].items()},
            warnings=d["warnings"],
        )
    except Exception:  # noqa: BLE001 -- 缓存坏了就当没有，重新分析
        return None


def _err_text(tool: str, exc: BaseException) -> str:
    msg = str(exc) if isinstance(exc, ToolError) else f"{tool} 失败（{type(exc).__name__}）：{exc}"
    return " ".join(msg.split())[:300]


class ToolRun:
    """一种语言选定的工具。先算缓存键判断是否需要重建，真正要数据时再读缓存或运行。"""

    def __init__(
        self, adapter: Adapter, repo_root: Path, files: Sequence[str],
        options: Mapping[str, Any], cache_dir: Path,
    ) -> None:
        self.lang, self.tool, self.files = adapter.lang, adapter.name, tuple(files)
        self._adapter, self._root, self._options, self._cache = adapter, repo_root, options, cache_dir
        self.version, self.error = "", ""
        inputs = self._probe()
        self.key = (
            f"error:{self.error}" if self.error
            else _cache_key(repo_root, self.lang, self.tool, self.version, self.files, inputs, options)
        )

    def _probe(self) -> tuple[str, ...]:
        try:
            with self._request() as req:
                ver = _cached_version(self._cache, self._adapter, self._root, self._options)
                if ver is None:
                    ver = self._adapter.version(req).strip()
                    if ver:
                        _cached_version(self._cache, self._adapter, self._root, self._options, ver)
                self.version = ver
                return tuple(sorted(set(self._adapter.inputs(req))))
        except Exception as exc:  # noqa: BLE001
            self.error = _err_text(self.tool, exc)
            return ()

    @property
    def failed(self) -> bool:
        return self.key.startswith(("error:", "failed:"))

    def program(self) -> Program:
        if self.error:
            return self._failed(self.error)
        cache_file = self._cache / "tools" / f"{self.lang}.json"
        if (prog := _load_program(cache_file, self.key)) is None:
            with self._request() as req:
                try:
                    prog = self._adapter.analyze(req)
                except Exception as exc:  # noqa: BLE001
                    self.key = f"failed:{self.key}"
                    return self._failed(_err_text(self.tool, exc))
            _save_program(cache_file, self.key, prog)
        prog.tool = self.tool
        return prog

    def _failed(self, reason: str) -> Program:
        files = list(self.files)
        return Program(tool=self.tool, files=files, uncovered=dict.fromkeys(files, reason), warnings=[reason])

    @contextlib.contextmanager
    def _request(self) -> Iterator[Request]:
        # 只读仓库下缓存目录不可写，退回系统临时目录以免只读查询误报过期。
        work_root = self._cache / "tools"
        try:
            work_root.mkdir(parents=True, exist_ok=True)
            td = tempfile.TemporaryDirectory(prefix=f"{self.lang}-", dir=work_root)
        except OSError:
            td = tempfile.TemporaryDirectory(prefix=f"codekeel-{self.lang}-")
        with td as work:
            yield Request(self._root, self.files, Path(work), self._options)
