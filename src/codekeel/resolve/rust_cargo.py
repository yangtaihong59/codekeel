"""读取仓内 `Cargo.toml`，列出全部 crate 根文件与仓内依赖关系；不解析源码，也不构建模块树。"""

from __future__ import annotations

import posixpath
import tomllib
from bisect import bisect_left
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

_TARGET_GROUPS: tuple[tuple[str, str, str, str], ...] = (
    ("bin", "bin", "src/bin", "autobins"),
    ("test", "test", "tests", "autotests"),
    ("example", "example", "examples", "autoexamples"),
    ("bench", "bench", "benches", "autobenches"),
)


def join_posix(base: str, *parts: str) -> str:
    """按仓库相对 POSIX 路径拼接并归一化，空路径返回空串而非 `.`。"""
    joined = posixpath.normpath(posixpath.join(base or ".", *parts))
    return "" if joined == "." else joined


def dirname_posix(path: str) -> str:
    return posixpath.dirname(path)


def crate_ident(name: str) -> str:
    return name.replace("-", "_")


def _table(value: object) -> dict:
    """清单里类型不对的部分当作没写。"""
    return value if isinstance(value, dict) else {}


def _text(value: object, default: str) -> str:
    return value if isinstance(value, str) else default


@dataclass(eq=False)
class Crate:
    """单个 Cargo 编译目标（lib/bin/test/example/bench/build）及其可见的仓内与声明依赖。"""

    name: str
    kind: str  # lib | bin | test | example | bench | build
    root_file: str
    edition: str
    externs: dict[str, Crate] = field(default_factory=dict)
    deps: dict[str, str] = field(default_factory=dict)  # 代码里的依赖名 -> 真实包名


@dataclass(frozen=True)
class CrateDep:
    """Cargo 清单里的一条依赖声明，拆开键名、仓内路径目录与 `package` 原名。"""

    key: str
    dep_dir: str | None
    package: str


def find_manifests(repo_root: Path, rust_files: Iterable[str]) -> list[tuple[str, Path]]:
    """`.rs` 文件所在目录及各级父目录里的 `Cargo.toml`：`(目录, 清单路径)`。"""
    seen: set[str] = set()
    out: list[tuple[str, Path]] = []
    for rel in sorted(rust_files):
        cur = dirname_posix(rel)
        while cur not in seen:
            seen.add(cur)
            manifest = repo_root / cur / "Cargo.toml"
            if manifest.is_file():
                out.append((cur, manifest))
            if not cur:
                break
            cur = dirname_posix(cur)
    return out


class CargoWorkspace:
    """读仓内 `Cargo.toml`，列出各个 crate 根文件和它们能用名字引用的仓内 crate。"""

    def __init__(self, repo_root: Path, rust_files: set[str]) -> None:
        self.files = rust_files
        self.sorted_files = sorted(rust_files)
        self.manifests: dict[str, dict] = {}
        for folder, manifest in find_manifests(repo_root, rust_files):
            try:
                self.manifests[folder] = tomllib.loads(manifest.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                pass  # 读不懂的清单当作不存在：它名下的文件按孤立文件处理

    def _workspace_dir(self, package_dir: str) -> str | None:
        """向上找所属 workspace 根目录；显式声明 `package.workspace` 时优先按它走。"""
        explicit = _table(self.manifests[package_dir].get("package")).get("workspace")
        if isinstance(explicit, str):
            return join_posix(package_dir, explicit)
        cur = package_dir
        while True:
            if isinstance(self.manifests.get(cur, {}).get("workspace"), dict):
                return cur
            if not cur:
                return None
            cur = dirname_posix(cur)

    def _workspace_table(self, ws: str | None, key: str) -> dict:
        return _table(_table(self.manifests.get(ws or "", {}).get("workspace")).get(key))

    def _resolve_edition(self, package_dir: str, package: dict) -> str:
        """解析包的 Rust edition，支持 `edition.workspace = true` 继承。"""
        edition = package.get("edition", "2015")
        if isinstance(edition, dict):
            edition = self._workspace_table(self._workspace_dir(package_dir), "package").get("edition", "2015")
        return _text(edition, "2015")

    def _targets(self, package_dir: str) -> list[Crate]:
        """按 Cargo 目标发现规则列出包内全部存在的 crate 根文件。"""
        manifest = self.manifests[package_dir]
        package = manifest.get("package")
        if not isinstance(package, dict) or not isinstance(package.get("name"), str):
            return []
        name = package["name"]
        edition = self._resolve_edition(package_dir, package)
        out: list[Crate] = []
        taken: set[str] = set()

        def _add(kind: str, crate_name: str, rel: str, table: dict | None = None) -> None:
            path = join_posix(package_dir, rel)
            if path in self.files and path not in taken:
                taken.add(path)
                out.append(Crate(crate_ident(crate_name), kind, path, _text((table or {}).get("edition"), edition)))

        lib = _table(manifest.get("lib"))
        _add("lib", _text(lib.get("name"), name), _text(lib.get("path"), "src/lib.rs"), lib)
        for group in _TARGET_GROUPS:
            self._collect_group_targets(package_dir, manifest, package, name, group, _add)
        build = package.get("build", "build.rs")
        if isinstance(build, str):
            _add("build", "build_script_build", build)
        return out

    def _collect_group_targets(
        self, package_dir: str, manifest: dict, package: dict, pkg_name: str,
        group: tuple[str, str, str, str], add_target: Callable[..., None],
    ) -> None:
        """收集一类目标（bin/test/example/bench）：先显式表项，再按 `auto*` 扫描默认目录。"""
        kind, table_name, folder, auto_key = group
        tables = manifest.get(table_name)
        for table in tables if isinstance(tables, list) else []:
            if not isinstance(table, dict):
                continue
            tname = _text(table.get("name"), pkg_name)
            rel = table.get("path") if isinstance(table.get("path"), str) else None
            if rel is None:
                options = [f"{folder}/{tname}.rs", f"{folder}/{tname}/main.rs"]
                if kind == "bin" and tname == pkg_name:
                    options.insert(0, "src/main.rs")
                rel = next((o for o in options if join_posix(package_dir, o) in self.files), None)
            if rel is not None:
                add_target(kind, tname, rel, table)
        if not package.get(auto_key, True):
            return
        if kind == "bin":
            add_target(kind, pkg_name, "src/main.rs")
        prefix = join_posix(package_dir, folder) + "/"
        for path in self.sorted_files[bisect_left(self.sorted_files, prefix) :]:
            if not path.startswith(prefix):
                break
            parts = path[len(prefix) :].split("/")
            if len(parts) == 1:
                add_target(kind, parts[0].removesuffix(".rs"), f"{folder}/{parts[0]}")
            elif len(parts) == 2 and parts[1] == "main.rs":
                add_target(kind, parts[0], f"{folder}/{parts[0]}/main.rs")

    def _dependencies(self, package_dir: str, tables: tuple[str, ...]) -> list[CrateDep]:
        """收集本包及各 `[target.*]` 段里的依赖，必要时展开 `workspace = true`。"""
        manifest = self.manifests[package_dir]
        sections = [manifest.get(t) for t in tables]
        for target in _table(manifest.get("target")).values():
            sections.extend(_table(target).get(t) for t in tables)
        ws = self._workspace_dir(package_dir)
        out: list[CrateDep] = []
        for section in sections:
            for key, spec in _table(section).items():
                base = package_dir
                if isinstance(spec, dict) and spec.get("workspace") is True:
                    spec, base = self._workspace_table(ws, "dependencies").get(key), ws or ""
                if not isinstance(spec, (str, dict)):
                    continue
                spec = _table(spec)
                path = spec.get("path")
                dep_dir = join_posix(base, path) if isinstance(path, str) else None
                out.append(CrateDep(key, dep_dir, _text(spec.get("package"), "")))
        return out

    def crates(self) -> list[Crate]:
        """构建全部 crate 并接好 `deps`（含仓外改名映射）与无歧义的仓内 `externs`。"""
        by_package = {d: self._targets(d) for d in sorted(self.manifests)}
        libs = {d: next((c for c in cs if c.kind == "lib"), None) for d, cs in by_package.items()}
        for package_dir, crates in by_package.items():
            for crate in crates:
                tables: tuple[str, ...] = (
                    ("build-dependencies",) if crate.kind == "build" else ("dependencies", "dev-dependencies")
                )
                found: dict[str, set[Crate]] = {}
                for dep in self._dependencies(package_dir, tables):
                    crate.deps[crate_ident(dep.key)] = crate_ident(dep.package or dep.key)
                    lib = libs.get(dep.dep_dir) if dep.dep_dir is not None else None
                    if lib is not None:
                        found.setdefault(crate_ident(dep.key) if dep.package else lib.name, set()).add(lib)
                crate.externs = {k: next(iter(v)) for k, v in found.items() if len(v) == 1}
                own = libs.get(package_dir)
                if own is not None and crate.kind not in ("lib", "build"):
                    crate.externs[own.name] = own
        return [c for d in sorted(by_package) for c in by_package[d]]
