"""Mount Slot B2: External single-language boundary linter adapters (`Tach` & `dependency-cruiser`).

Instead of reinventing single-language import linters, CodeKeel mounts `tach` (Python) and
`dependency-cruiser` (TypeScript/JavaScript) when configured via `adapters:` or present in the
repository (`tach.toml`, `.dependency-cruiser.{js,cjs,mjs,json}`) and normalizes their output
into unified `CheckIssue` entries alongside CodeKeel's cross-language & business architecture rules.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from codekeel.config import CodeKeelConfig, normalize_rel_path

DEPCRUISE_DEFAULT_CONFIGS: tuple[str, ...] = (
    ".dependency-cruiser.js",
    ".dependency-cruiser.cjs",
    ".dependency-cruiser.mjs",
    ".dependency-cruiser.json",
)

# Common `tach check` textual error patterns (both classic and v0.18+ output)
_TACH_LINE_RE = re.compile(
    r"(?P<path>[\w./\\-]+\.py)(?::(?P<line>\d+))?.*?(?:cannot depend on|forbidden|undeclared dependency|import(?:s|ing)?)\s+['\"]?(?P<dst>[\w./-]+)['\"]?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExternalGateFinding:
    rule: str
    code: str
    severity: str
    src: str
    dst: str
    message: str
    path: str = ""
    line: int = 0
    confidence: str = "确定"


@dataclass(frozen=True)
class ExternalGateGap:
    rule: str
    status: str
    reason: str


@dataclass(frozen=True)
class ExternalGatesResult:
    issues: tuple[ExternalGateFinding, ...]
    gaps: tuple[ExternalGateGap, ...]
    gates_run: tuple[str, ...]


def parse_tach_output(stdout: str, stderr: str, returncode: int) -> list[ExternalGateFinding]:
    """Parse `tach check` output (JSON or plain text) into normalized `CheckIssue` records."""
    combined = (stdout or "").strip()
    if combined.startswith(("{", "[")):
        try:
            payload = json.loads(combined)
            return _parse_tach_json(payload)
        except json.JSONDecodeError:
            pass

    text = "\n".join(part for part in (stdout, stderr) if part).strip()
    issues: list[ExternalGateFinding] = []
    seen: set[tuple[str, str, int]] = set()
    for raw_line in text.splitlines():
        line_str = raw_line.strip()
        if not line_str:
            continue
        m = _TACH_LINE_RE.search(line_str)
        if m:
            src = normalize_rel_path(m.group("path"))
            ln = int(m.group("line") or 0)
            dst = m.group("dst").strip()
            key = (src, dst, ln)
            if key in seen:
                continue
            seen.add(key)
            issues.append(
                ExternalGateFinding(
                    rule="EXT:tach",
                    code="external_boundary",
                    severity="error",
                    src=src,
                    dst=dst,
                    message=f"[Tach] {line_str}",
                    path=src,
                    line=ln,
                    confidence="确定",
                )
            )
    if returncode != 0 and not issues and text:
        first = text.splitlines()[0][:200]
        issues.append(
            ExternalGateFinding(
                rule="EXT:tach",
                code="external_boundary",
                severity="error",
                src="tach.toml",
                dst="tach",
                message=f"[Tach] {first}",
                path="tach.toml",
                line=0,
                confidence="确定",
            )
        )
    return issues


def _parse_tach_json(payload: object) -> list[ExternalGateFinding]:
    raw_items: list[dict] = []
    if isinstance(payload, list):
        raw_items = [x for x in payload if isinstance(x, dict)]
    elif isinstance(payload, dict):
        for key in ("errors", "violations", "deprecated_warnings", "issues"):
            val = payload.get(key)
            if isinstance(val, list):
                raw_items.extend(x for x in val if isinstance(x, dict))
    issues: list[ExternalGateFinding] = []
    for item in raw_items:
        src = normalize_rel_path(str(item.get("file_path") or item.get("source") or item.get("from") or "tach.toml"))
        dst = str(item.get("imported_module") or item.get("target") or item.get("to") or item.get("dependency") or "unknown")
        ln = int(item.get("line_number") or item.get("line") or 0)
        sev_raw = str(item.get("severity") or "error").lower()
        sev = "warning" if sev_raw in ("warn", "warning") else "error"
        msg = str(item.get("message") or item.get("error_info") or f"{src} -> {dst} violates tach.toml boundary")
        issues.append(
            ExternalGateFinding(
                rule="EXT:tach",
                code="external_boundary",
                severity=sev,
                src=src,
                dst=dst,
                message=f"[Tach] {msg}",
                path=src,
                line=ln,
                confidence="确定",
            )
        )
    return issues


def parse_depcruise_json(stdout: str) -> list[ExternalGateFinding]:
    """Parse `dependency-cruiser --output-type json` output into normalized findings."""
    text = (stdout or "").strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, dict):
        return []
    summary = payload.get("summary") or {}
    violations = summary.get("violations") or payload.get("violations") or []
    issues: list[ExternalGateFinding] = []
    for v in violations:
        if not isinstance(v, dict):
            continue
        rule_obj = v.get("rule") or {}
        rname = str(rule_obj.get("name") or "rule")
        rsev = str(rule_obj.get("severity") or "error").lower()
        sev = "error" if rsev == "error" else ("info" if rsev == "info" else "warning")
        src = normalize_rel_path(str(v.get("from") or ""))
        dst = normalize_rel_path(str(v.get("to") or ""))
        comment = str(v.get("comment") or f"violates rule '{rname}'")
        issues.append(
            ExternalGateFinding(
                rule="EXT:depcruise",
                code=rname,
                severity=sev,
                src=src,
                dst=dst,
                message=f"[dependency-cruiser:{rname}] {src} -> {dst} ({comment})",
                path=src,
                line=0,
                confidence="确定",
            )
        )
    return issues


def _find_depcruise_config(repo_root: Path, configured: str | None) -> Path | None:
    if configured:
        p = Path(configured)
        if not p.is_absolute():
            p = repo_root / p
        return p if p.is_file() else None
    for name in DEPCRUISE_DEFAULT_CONFIGS:
        p = repo_root / name
        if p.is_file():
            return p
    return None


def run_external_gates(
    repo_root: Path,
    config: CodeKeelConfig,
    *,
    timeout_s: int = 60,
) -> ExternalGatesResult:
    """Run configured or auto-detected `tach` and `dependency-cruiser` checks read-only."""
    issues: list[ExternalGateFinding] = []
    gaps: list[ExternalGateGap] = []
    gates_run: list[str] = []

    # 1. Tach (Python single-language module boundary linter)
    tach_cfg = Path(config.adapters.tach_config) if config.adapters.tach_config else (repo_root / "tach.toml")
    if not tach_cfg.is_absolute():
        tach_cfg = repo_root / tach_cfg
    if config.adapters.tach or tach_cfg.is_file():
        tach_bin = shutil.which("tach")
        if tach_bin is None:
            gaps.append(
                ExternalGateGap(
                    rule="EXT:tach",
                    status="inactive",
                    reason="检测到 tach 配置，但当前 PATH 未安装 `tach` 可执行文件",
                )
            )
        else:
            gates_run.append("tach")
            try:
                proc = subprocess.run(
                    [tach_bin, "check"],
                    cwd=repo_root,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                issues.extend(parse_tach_output(proc.stdout, proc.stderr, proc.returncode))
            except (OSError, subprocess.SubprocessError) as exc:
                gaps.append(ExternalGateGap(rule="EXT:tach", status="inactive", reason=f"运行 tach 失败：{exc}"))

    # 2. dependency-cruiser (TypeScript/JavaScript single-language boundary linter)
    dc_cfg = _find_depcruise_config(repo_root, config.adapters.dependency_cruiser_config)
    if config.adapters.dependency_cruiser or dc_cfg is not None:
        dc_bin = shutil.which("depcruise") or shutil.which("dependency-cruiser")
        if dc_bin is None:
            gaps.append(
                ExternalGateGap(
                    rule="EXT:depcruise",
                    status="inactive",
                    reason="检测到 dependency-cruiser 配置，但当前 PATH 未安装 `depcruise` 可执行文件",
                )
            )
        else:
            gates_run.append("dependency-cruiser")
            cmd = [dc_bin, "--output-type", "json"]
            if dc_cfg is not None:
                cmd.extend(["--config", str(dc_cfg)])
            cmd.append(".")
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=repo_root,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                issues.extend(parse_depcruise_json(proc.stdout))
            except (OSError, subprocess.SubprocessError) as exc:
                gaps.append(
                    ExternalGateGap(rule="EXT:depcruise", status="inactive", reason=f"运行 dependency-cruiser 失败：{exc}")
                )

    return ExternalGatesResult(
        issues=tuple(issues),
        gaps=tuple(gaps),
        gates_run=tuple(gates_run),
    )
