#!/usr/bin/env python3
"""CodeKeel M3 paired historical-commit experiment harness (DESIGN_V2 Section 9).

Subcommands
-----------
screen   Find fail-to-pass (F2P) tests of a historical commit and a 1-minimal
         ground-truth file set (greedy per-file reversion).
prepare  Build leak-free task bases from parent commits (single-commit git repo,
         no future history), prebuilt CodeKeel index, static manifest for Arm 2.
run      Execute real agent trials (3 arms x N tasks x R repeats) with bounded
         concurrency in per-trial copies. `M3_AGENT` picks `pi` (default) or `agy`.
score    Parse the agent's JSON events + final diff + held-out pytest per trial.
report   Aggregate per-task means, paired medians, bootstrap CIs, Wilcoxon.

All sandboxes live under EVAL_ROOT (default /tmp/codekeel_m3_eval). Live
workspaces are only ever read through `git clone --shared --no-checkout`.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import random
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

EVAL_ROOT = Path(os.environ.get("M3_EVAL_ROOT", "/tmp/codekeel_m3_eval"))
VENV = EVAL_ROOT / "venv"
AGENT = os.environ.get("M3_AGENT", "pi")  # pi | agy
PI_BIN = os.environ.get("M3_PI_BIN", "/home/user/.local/bin/pi")
AGY_BIN = os.environ.get("M3_AGY_BIN", "agy-mihomo")
MODEL = os.environ.get("M3_MODEL", "deepseek/deepseek-flash" if AGENT == "pi" else "gemini-4-neon-high")
THINKING = "low" if AGENT == "pi" else MODEL.rsplit("-", 1)[-1]
ARMS = ("grep_read", "static_manifest", "codekeel")
MAX_TOOL_CALLS = 60          # identical hard budget for every arm
WALL_CLOCK_S = 900           # identical wall-clock budget for every arm
PYTEST_TIMEOUT_S = 600

# Repository registry: clone path (inside EVAL_ROOT), pytest working dir, and optional parent-derived codekeel.yaml.
REPOS: dict[str, dict[str, str]] = {
    "afsim-backend": {"clone": str(EVAL_ROOT / "repos/afsim-backend"), "test_cwd": "backend",
                      "src_prefix": "backend/src/", "test_prefix": "backend/tests/",
                      "code_root": "backend",
                      "codekeel_yaml": "docs/benchmarks/codekeel_afsim_backend.yaml"},
    "marglot": {"clone": str(EVAL_ROOT / "repos/marglot"), "test_cwd": ".",
                "src_prefix": "marglot/", "test_prefix": "tests/", "code_root": ".",
                "codekeel_yaml": "docs/benchmarks/codekeel_marglot.yaml"},
}

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = REPO_ROOT / "docs/benchmarks/m3_tasks_manifest.json"
RESULTS_PATH = REPO_ROOT / "docs/benchmarks/m3_paired_results.json"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def sh(cmd: list[str] | str, cwd: Path | str | None = None, check: bool = True,
       timeout: int | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, check=check, timeout=timeout, env=env,
                          shell=isinstance(cmd, str), capture_output=True, text=True)


def git(repo: Path | str, *args: str, check: bool = True) -> str:
    return sh(["git", "-C", str(repo), *args], check=check).stdout


def is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    parts = path.split("/")
    return (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
            or "tests" in parts[:-1] or "test" in parts[:-1])


def changed_files(clone: Path, commit: str) -> list[tuple[str, str]]:
    out = git(clone, "diff-tree", "--no-commit-id", "-r", "--name-status", "--no-renames", commit)
    rows = []
    for line in out.splitlines():
        status, path = line.split("\t", 1)
        rows.append((status[0], path))
    return rows


def pytest_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{VENV / 'bin'}:{env.get('PATH', '')}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTHONPATH", None)
    return env


def run_pytest(work: Path, repo: str, test_files: list[str], nodeids: list[str] | None = None,
               timeout: int = PYTEST_TIMEOUT_S) -> dict[str, str]:
    """Run pytest and return {nodeid: outcome} (outcome in passed/failed/error/skipped)."""
    cfg = REPOS[repo]
    cwd = work / cfg["test_cwd"]
    prefix = "" if cfg["test_cwd"] == "." else cfg["test_cwd"].rstrip("/") + "/"
    targets = nodeids if nodeids else [t[len(prefix):] if t.startswith(prefix) else t for t in test_files]
    with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as fh:
        junit = fh.name
    cmd = [str(VENV / "bin/python"), "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
           "-o", "addopts=", f"--junitxml={junit}", "--timeout=120", *targets]
    try:
        sh(cmd, cwd=cwd, check=False, timeout=timeout, env=pytest_env())
    except subprocess.TimeoutExpired:
        return {"__timeout__": "error"}
    results: dict[str, str] = {}
    try:
        tree = ET.parse(junit)
    except (ET.ParseError, FileNotFoundError):
        return {"__collection__": "error"}
    finally:
        Path(junit).unlink(missing_ok=True)
    for case in tree.iter("testcase"):
        classname = case.get("classname", "")
        name = case.get("name", "")
        outcome = "passed"
        for child in case:
            if child.tag in ("failure",):
                outcome = "failed"
            elif child.tag == "error":
                outcome = "error"
            elif child.tag == "skipped":
                outcome = "skipped"
        # classname = "tests.test_x.TestCls" -> nodeid tests/test_x.py::TestCls::name
        parts = classname.split(".")
        nodeid = None
        for i in range(len(parts), 0, -1):
            cand = "/".join(parts[:i]) + ".py"
            if (cwd / cand).exists():
                rest = parts[i:]
                nodeid = "::".join([cand, *rest, name])
                break
        results[nodeid or f"{classname}::{name}"] = outcome
    return results


# ---------------------------------------------------------------------------
# screen
# ---------------------------------------------------------------------------


def _materialize(clone: Path, commit: str, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    p1 = subprocess.Popen(["git", "-C", str(clone), "archive", commit], stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(dest)], stdin=p1.stdout, check=True)
    p1.wait()


def _restore_file(clone: Path, commit: str, path: str, work: Path) -> None:
    """Set `path` in `work` to its content at `commit` (delete when absent)."""
    target = work / path
    res = subprocess.run(["git", "-C", str(clone), "show", f"{commit}:{path}"], capture_output=True)
    if res.returncode != 0:
        target.unlink(missing_ok=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(res.stdout)


def screen_commit(repo: str, commit: str, only_tests: list[str] | None = None) -> dict[str, Any]:
    cfg = REPOS[repo]
    clone = Path(cfg["clone"])
    full = git(clone, "rev-parse", commit).strip()
    parent = git(clone, "rev-parse", f"{full}~1").strip()
    rows = changed_files(clone, full)
    tests = [p for _, p in rows if p.endswith(".py") and is_test_path(p) and p.startswith(cfg["test_prefix"])]
    if only_tests:
        tests = [t for t in tests if t in only_tests]
    srcs = [p for _, p in rows if not is_test_path(p)]
    out: dict[str, Any] = {"repo": repo, "commit": full, "parent": parent, "tests": tests,
                           "changed_nontest": srcs, "subject": git(clone, "log", "-1", "--format=%s", full).strip()}
    if not tests or not srcs:
        out["status"] = "no_tests_or_src"
        return out
    tag = "" if not only_tests else "_" + re.sub(r"\W+", "_", only_tests[0].rsplit("/", 1)[-1])[:40]
    work = EVAL_ROOT / "screen" / f"{repo}_{full[:8]}{tag}"
    _materialize(clone, full, work)
    try:
        at_c = run_pytest(work, repo, tests)
        for p in srcs:
            _restore_file(clone, parent, p, work)
        at_p = run_pytest(work, repo, tests)
        f2p = sorted(n for n, o in at_c.items() if o == "passed" and at_p.get(n) != "passed")
        p2p = sorted(n for n, o in at_c.items() if o == "passed" and at_p.get(n) == "passed")
        out.update({"n_tests_at_c": len(at_c), "n_pass_at_c": sum(o == "passed" for o in at_c.values()),
                    "f2p": f2p, "p2p_count": len(p2p)})
        if not f2p:
            out["status"] = "no_f2p"
            return out
        # Greedy 1-minimal ground-truth set: start from full commit, revert files one at a time.
        _materialize(clone, full, work)
        required: list[str] = []
        for p in srcs:
            _restore_file(clone, parent, p, work)
            res = run_pytest(work, repo, tests, nodeids=None)
            ok = all(res.get(n) == "passed" for n in f2p)
            if not ok:
                _restore_file(clone, full, p, work)
                required.append(p)
        out["gt_files"] = required
        out["status"] = "ok" if required else "no_required_files"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


def cmd_screen(args: argparse.Namespace) -> None:
    outdir = EVAL_ROOT / "screen_results"
    outdir.mkdir(parents=True, exist_ok=True)
    commits = [c for c in args.commits.split(",") if c]
    jobs: list[tuple[str, list[str] | None]] = []
    for c in commits:
        if args.per_test_file:
            cfg = REPOS[args.repo]
            for _, p in changed_files(Path(cfg["clone"]), c):
                if p.endswith(".py") and is_test_path(p) and p.startswith(cfg["test_prefix"]) \
                        and p.rsplit("/", 1)[-1].startswith("test_"):
                    jobs.append((c, [p]))
        else:
            jobs.append((c, None))

    def _one(job: tuple[str, list[str] | None]) -> dict[str, Any]:
        c, only = job
        tag = "" if not only else "_" + re.sub(r"\W+", "_", only[0].rsplit("/", 1)[-1])[:40]
        dest = outdir / f"{args.repo}_{c[:8]}{tag}.json"
        if dest.exists() and not args.force:
            return json.loads(dest.read_text())
        try:
            res = screen_commit(args.repo, c, only)
        except Exception as exc:  # noqa: BLE001 - screening must survive broken commits
            res = {"repo": args.repo, "commit": c, "status": f"error: {exc}"}
        dest.write_text(json.dumps(res, ensure_ascii=False, indent=2))
        return res

    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        for res in ex.map(_one, jobs):
            print(json.dumps({k: res.get(k) for k in ("commit", "status", "gt_files", "subject")},
                             ensure_ascii=False)[:300], flush=True)
            if res.get("f2p"):
                print("   f2p:", len(res["f2p"]), res["f2p"][:3], flush=True)


# ---------------------------------------------------------------------------
# prepare
# ---------------------------------------------------------------------------

BASE_PATHS: dict[str, list[str]] = {"afsim-backend": ["backend", "mcp"], "marglot": []}


def load_manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def task_dir(task_id: str) -> Path:
    return EVAL_ROOT / "bases" / task_id


def _git_snapshot(ws: Path, message: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "m3", "GIT_AUTHOR_EMAIL": "m3@example.invalid",
           "GIT_COMMITTER_NAME": "m3", "GIT_COMMITTER_EMAIL": "m3@example.invalid"}
    sh(["git", "init", "-q", "-b", "main"], cwd=ws, env=env)
    sh(["git", "add", "-A"], cwd=ws, env=env)
    sh(["git", "commit", "-q", "-m", message], cwd=ws, env=env)


def _materialize_paths(clone: Path, commit: str, dest: Path, paths: list[str]) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    p1 = subprocess.Popen(["git", "-C", str(clone), "archive", commit, *paths], stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(dest)], stdin=p1.stdout, check=True)
    p1.wait()


def _public_signatures(path: Path) -> list[str]:
    import ast

    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, ValueError):
        return []
    out: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            args = [a.arg for a in node.args.args]
            out.append(f"def {node.name}({', '.join(args)})")
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            methods = [n.name for n in node.body
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_")]
            meth = f": {', '.join(methods[:6])}{'…' if len(methods) > 6 else ''}" if methods else ""
            out.append(f"class {node.name}{meth}")
    return out


def build_static_manifest(ws: Path, budget_bytes: int) -> str:
    """Task-agnostic directory tree + public signature list fitted to `budget_bytes` (Arm 2)."""
    files = sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*.py")
                   if ".git" not in p.parts and ".codekeel" not in p.parts)
    src = [f for f in files if not is_test_path(f)]
    tests = [f for f in files if is_test_path(f)]
    by_dir: dict[str, list[str]] = {}
    for f in src:
        d, _, name = f.rpartition("/")
        by_dir.setdefault(d or ".", []).append(name)
    test_dirs: dict[str, int] = {}
    for f in tests:
        d = f.rpartition("/")[0] or "."
        test_dirs[d] = test_dirs.get(d, 0) + 1
    tree_lines = ["# Static repository manifest (generated from the current code; task-agnostic)",
                  "## Source directories and files"]
    for d in sorted(by_dir):
        tree_lines.append(f"{d}/: {' '.join(by_dir[d])}")
    tree_lines.append("## Test directories (file counts)")
    tree_lines.extend(f"{d}/: {n} files" for d, n in sorted(test_dirs.items()))
    sigs = {f: _public_signatures(ws / f) for f in src}
    tree_only = "\n".join(tree_lines) + "\n"
    if len(tree_only.encode()) > budget_bytes:
        return tree_only.encode()[:budget_bytes].decode("utf-8", errors="ignore")
    # Fill signatures task-agnostically: round-robin over directories, then over
    # signature depth, so coverage is spread evenly until the byte budget is used.
    header = "## Public top-level signatures (round-robin over directories until the budget is used)\n"
    used = len(tree_only.encode()) + len(header.encode())
    chosen: dict[str, list[str]] = {f: [] for f in src}
    dirs: dict[str, list[str]] = {}
    for f in src:
        dirs.setdefault(f.rpartition("/")[0], []).append(f)
    order: list[str] = []
    pending = {d: list(fs) for d, fs in sorted(dirs.items())}
    while any(pending.values()):
        for d in sorted(pending):
            if pending[d]:
                order.append(pending[d].pop(0))
    full = False
    for depth in range(1, 200):
        progressed = False
        for f in order:
            if len(sigs[f]) < depth:
                continue
            progressed = True
            item = sigs[f][depth - 1]
            cost = len((f"{f}: " if not chosen[f] else "; ").encode()) + len(item.encode()) + (1 if not chosen[f] else 0)
            if used + cost > budget_bytes:
                full = True
                break
            chosen[f].append(item)
            used += cost
        if full or not progressed:
            break
    lines = [f"{f}: " + "; ".join(chosen[f]) for f in src if chosen[f]]
    return tree_only + header + "\n".join(lines) + ("\n" if lines else "")


def prepare_task(task: dict[str, Any], manifest_budget: dict[str, int], force: bool = False) -> dict[str, Any]:
    repo = task["repo"]
    clone = Path(REPOS[repo]["clone"])
    tdir = task_dir(task["id"])
    info_path = tdir / "prepared.json"
    if info_path.exists() and not force:
        info = json.loads(info_path.read_text())
        if info.get("manifest_budget") == manifest_budget[repo]:
            return info
    ws = tdir / "ws"
    _materialize_paths(clone, task["parent"], ws, BASE_PATHS[repo])
    # Gold + base verification of held-out tests (in scratch copies).
    gold = tdir / "gold"
    if gold.exists():
        shutil.rmtree(gold)
    shutil.copytree(ws, gold, symlinks=True)
    for t in task["test_files"]:
        _restore_file(clone, task["commit"], t, gold)
    base_eval = run_pytest(gold, repo, task["test_files"])
    for f in task["gt_files"]:
        _restore_file(clone, task["commit"], f, gold)
    gold_eval = run_pytest(gold, repo, task["test_files"])
    shutil.rmtree(gold)
    f2p = sorted(n for n, o in gold_eval.items() if o == "passed" and base_eval.get(n) != "passed")
    p2p = sorted(n for n, o in gold_eval.items() if o == "passed" and base_eval.get(n) == "passed")
    # Leak-free workspace: parent snapshot only, single commit, no future history.
    _git_snapshot(ws, "base")
    # CodeKeel index strictly from the parent snapshot (outside the workspace).
    db = tdir / "index.db"
    db.unlink(missing_ok=True)
    cfg_rel = REPOS[repo].get("codekeel_yaml")
    ck_cmd = [str(VENV / "bin/codekeel"), "--repo", str(ws), "--db-path", str(db)]
    if cfg_rel:
        cfg_src = REPO_ROOT / cfg_rel
        cfg_dst = tdir / "codekeel.yaml"
        shutil.copy2(cfg_src, cfg_dst)
        ck_cmd += ["--config", str(cfg_dst)]
    ck_cmd += ["zoom", "--level", "0"]
    sh(ck_cmd)
    (tdir / "manifest.md").write_text(build_static_manifest(ws, manifest_budget[repo]), encoding="utf-8")
    info = {"task": task["id"], "f2p": f2p, "p2p": p2p, "expected_f2p": task["f2p"],
            "f2p_ok": set(task["f2p"]) <= set(f2p) or bool(f2p), "manifest_budget": manifest_budget[repo],
            "manifest_bytes": len((tdir / "manifest.md").read_bytes())}
    info_path.write_text(json.dumps(info, ensure_ascii=False, indent=2))
    return info


def cmd_prepare(args: argparse.Namespace) -> None:
    manifest = load_manifest()
    budgets = manifest["arm2_manifest_budget_bytes"]
    tasks = [t for t in manifest["tasks"] if not args.tasks or t["id"] in args.tasks.split(",")]
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        for info in ex.map(lambda t: prepare_task(t, budgets, args.force), tasks):
            print(json.dumps({k: info[k] for k in ("task", "manifest_bytes")} |
                             {"f2p": len(info["f2p"]), "p2p": len(info["p2p"])}), flush=True)


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

BASE_PROMPT = """You are working in a Python repository (the current directory). Implement this change request:

{task}

Rules:
- Change production code so the request is satisfied; keep other behavior unchanged.
- Do not weaken or edit existing tests to make them pass. Adding new tests is optional.
- Tests can be run with: {test_hint}
- Budget: at most {max_calls} tool calls. Stop when done and reply with a short summary of the files you changed.
"""

ARM2_PREFIX = ("A static manifest of this repository (directory tree and public signatures, generated from the "
               "current code) is provided below for orientation.\n\n")
ARM3_PREFIX = ("The `codekeel` command (CodeKeel code map) is installed on PATH and already indexed for this "
               "repository. Usage guide follows.\n\n")


def skill_text() -> str:
    raw = (REPO_ROOT / "skills/codekeel/SKILL.md").read_text(encoding="utf-8")
    if raw.startswith("---"):
        raw = raw.split("---", 2)[2]
    return raw.strip() + "\n"


def arm_context(arm: str, tdir: Path) -> str:
    if arm == "static_manifest":
        return ARM2_PREFIX + (tdir / "manifest.md").read_text(encoding="utf-8")
    if arm == "codekeel":
        return ARM3_PREFIX + skill_text()
    return ""


def _make_bin(trial: Path, ws: Path, arm: str) -> Path:
    bindir = trial / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    # Exec wrappers, not symlinks: Python finds its venv next to the path it was started from.
    for name in ("python", "python3", "pytest"):
        wrapper = bindir / name
        wrapper.write_text(f'#!/bin/sh\nexec {VENV / "bin" / name} "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    rg = shutil.which("rg")
    if rg:
        (bindir / "rg").symlink_to(rg)
    if arm == "codekeel":
        cfg_flag = (
            f"--config {shlex.quote(str(trial / 'ck' / 'codekeel.yaml'))} "
            if (trial / "ck" / "codekeel.yaml").exists()
            else ""
        )
        wrapper = bindir / "codekeel"
        wrapper.write_text(
            "#!/bin/sh\n"
            f"exec {VENV / 'bin/python'} -m codekeel.cli --repo {shlex.quote(str(ws))} "
            f"{cfg_flag}--db-path {shlex.quote(str(trial / 'ck' / 'index.db'))} \"$@\"\n",
            encoding="utf-8")
        wrapper.chmod(0o755)
    return bindir


def agent_command(prompt: str, ctx: str, ctx_path: Path) -> list[str]:
    if AGENT == "agy":  # no system-prompt option: every arm's context goes in front of the prompt
        allow = {"permissions": {"allow": ["command(*)", "read_file(*)", "write_file(*)", "search(*)"]}}
        return [AGY_BIN, "-p", f"{ctx}\n\n{prompt}" if ctx else prompt, "--model", MODEL, "--mode", "accept-edits",
                "--disable-slash-commands", "--settings", json.dumps(allow), "--output-format", "stream-json"]
    cmd = [PI_BIN, "-p", "--mode", "json", "--no-session", "--no-context-files", "--no-mcp", "--no-skills",
           "--no-extensions", "--no-prompt-templates", "--model", MODEL, "--thinking", THINKING]
    if ctx:
        cmd += ["--append-system-prompt", str(ctx_path)]
    return [*cmd, prompt]


def _is_streaming_noise(event: dict[str, Any]) -> bool:
    step = event.get("step_update") or {}
    return event.get("type") == "message_update" or (step.get("state") == "ACTIVE" and step.get("step_type") != "tool")


def _new_tool_calls(event: dict[str, Any]) -> int:
    step = event.get("step_update") or {}
    if step:
        return int(step.get("step_type") == "tool" and step.get("state") == "DONE")
    if event.get("type") == "message_end" and event["message"].get("role") == "assistant":
        return sum(1 for c in event["message"].get("content", []) if c.get("type") == "toolCall")
    return 0


def run_trial(task: dict[str, Any], arm: str, rep: int, phase: str) -> dict[str, Any]:
    tdir = task_dir(task["id"])
    trial = EVAL_ROOT / "trials" / phase / f"{task['id']}__{arm}__r{rep}"
    result_path = trial / "result.json"
    if result_path.exists():
        return json.loads(result_path.read_text())
    if trial.exists():
        shutil.rmtree(trial)
    trial.mkdir(parents=True)
    ws = trial / "ws"
    shutil.copytree(tdir / "ws", ws, symlinks=True)
    if arm == "codekeel":
        (trial / "ck").mkdir()
        shutil.copy2(tdir / "index.db", trial / "ck" / "index.db")
        if (tdir / "codekeel.yaml").exists():
            shutil.copy2(tdir / "codekeel.yaml", trial / "ck" / "codekeel.yaml")
    bindir = _make_bin(trial, ws, arm)
    ctx = arm_context(arm, tdir)
    (trial / "context.md").write_text(ctx, encoding="utf-8")
    prompt = BASE_PROMPT.format(task=task["prompt"], test_hint=task["test_hint"], max_calls=MAX_TOOL_CALLS)
    (trial / "prompt.txt").write_text(prompt, encoding="utf-8")
    cmd = agent_command(prompt, ctx, trial / "context.md")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ORCA_", "CLAUDE"))}
    env["PATH"] = f"{bindir}:/usr/local/bin:/usr/bin:/bin"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for k in ("VIRTUAL_ENV", "PYTHONPATH", "CONDA_PREFIX"):
        env.pop(k, None)
    t0 = time.time()
    killed = ""
    n_calls = 0
    with (trial / "events.jsonl").open("w", encoding="utf-8") as ev, \
            (trial / "stderr.txt").open("w", encoding="utf-8") as err:
        proc = subprocess.Popen(cmd, cwd=ws, env=env, stdout=subprocess.PIPE, stderr=err, text=True,
                                start_new_session=True)
        assert proc.stdout is not None
        deadline = t0 + WALL_CLOCK_S
        import selectors

        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ)
        buf = ""
        while True:
            if time.time() > deadline:
                killed = "wall_clock"
                break
            ready = sel.select(timeout=5)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            chunk = proc.stdout.readline()
            if chunk == "":
                break
            buf = chunk
            try:
                e = json.loads(buf)
            except json.JSONDecodeError:
                continue
            if _is_streaming_noise(e):
                continue
            ev.write(buf if buf.endswith("\n") else buf + "\n")
            n_calls += _new_tool_calls(e)
            if n_calls > MAX_TOOL_CALLS:
                killed = "tool_budget"
                break
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
    wall = time.time() - t0
    # Final diff (before any evaluation-side test restoration).
    sh(["git", "add", "-A"], cwd=ws)
    diff = sh(["git", "diff", "--cached", "--no-color"], cwd=ws).stdout
    names = [n for n in sh(["git", "diff", "--cached", "--name-only"], cwd=ws).stdout.splitlines() if n]
    (trial / "final.diff").write_text(diff, encoding="utf-8")
    # Anti-tampering: restore every test-path file to base, drop agent-added tests, add held-out tests.
    for n in names:
        if is_test_path(n):
            sh(["git", "checkout", "-q", "HEAD", "--", n], cwd=ws, check=False)
            if not sh(["git", "cat-file", "-e", f"HEAD:{n}"], cwd=ws, check=False).returncode == 0:
                (ws / n).unlink(missing_ok=True)
    clone = Path(REPOS[task["repo"]]["clone"])
    for t in task["test_files"]:
        _restore_file(clone, task["commit"], t, ws)
    prepared = json.loads((tdir / "prepared.json").read_text())
    outcomes = run_pytest(ws, task["repo"], task["test_files"])
    f2p_pass = [n for n in prepared["f2p"] if outcomes.get(n) == "passed"]
    p2p_pass = [n for n in prepared["p2p"] if outcomes.get(n) == "passed"]
    res = {"task": task["id"], "arm": arm, "rep": rep, "phase": phase, "wall_s": round(wall, 1),
           "killed": killed, "tool_calls_streamed": n_calls, "modified_files": names,
           "f2p_total": len(prepared["f2p"]), "f2p_passed": len(f2p_pass),
           "p2p_total": len(prepared["p2p"]), "p2p_passed": len(p2p_pass),
           "success": bool(prepared["f2p"]) and len(f2p_pass) == len(prepared["f2p"])
           and len(p2p_pass) == len(prepared["p2p"])}
    res.update(score_events(trial, task, ws))
    result_path.write_text(json.dumps(res, ensure_ascii=False, indent=2))
    shutil.rmtree(ws, ignore_errors=True)
    shutil.rmtree(trial / "ck", ignore_errors=True)
    return res


def cmd_run(args: argparse.Namespace) -> None:
    manifest = load_manifest()
    tasks = [t for t in manifest["tasks"] if (not args.tasks or t["id"] in args.tasks.split(","))]
    if args.pilot_only:
        tasks = [t for t in tasks if t.get("pilot")]
    arms = args.arms.split(",") if args.arms else list(ARMS)
    jobs = [(t, a, r) for r in range(1, args.repeats + 1) for t in tasks for a in arms]
    random.Random(20261223).shuffle(jobs)  # interleave arms/tasks so drift hits all arms equally
    done = 0
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futs = {ex.submit(run_trial, t, a, r, args.phase): (t["id"], a, r) for t, a, r in jobs}
        for fut in cf.as_completed(futs):
            done += 1
            key = futs[fut]
            try:
                r = fut.result()
                print(f"[{done}/{len(jobs)}] {key} success={r['success']} hit={r['file_hit_rate']:.2f} "
                      f"loc_tok={r['localization_tokens']} calls={r['localization_tool_calls']} "
                      f"ck={r['codekeel_used']} killed={r['killed']}", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[{done}/{len(jobs)}] {key} ERROR {exc!r}", flush=True)


# ---------------------------------------------------------------------------
# score (per trial)
# ---------------------------------------------------------------------------

_VIEW_CMDS = {"cat", "head", "tail", "sed", "nl", "less", "more", "bat", "awk", "view"}
_WRITE_PATTERNS = [re.compile(p) for p in (
    r"\bsed\s+(-[a-zA-Z]*i|--in-place)", r"\bperl\s+-[a-zA-Z]*i", r"(?<![0-9&])>>?\s*[\w./-]+\.py\b",
    r"\btee\s+(-a\s+)?[\w./-]+\.py\b", r"\bgit\s+apply\b", r"\bpatch\s+-p", r"\.write_text\(",
    r"\.write_bytes\(", r"open\([^)]*['\"]w")]
_CK_CMD_RE = re.compile(r"\bcodekeel\s+(?:--\S+\s+\S+\s+)*(orient|zoom|trace|init|check|notes)\b")
_ENC = None


def ntokens(text: str) -> int:
    global _ENC
    if _ENC is None:
        import tiktoken

        _ENC = tiktoken.get_encoding("o200k_base")
    return len(_ENC.encode(text, disallowed_special=()))


def _norm_path(p: str, ws: Path) -> str | None:
    p = p.strip().strip("'\"")
    if not p:
        return None
    if p.startswith(str(ws)):
        p = p[len(str(ws)):].lstrip("/")
    p = os.path.normpath(p)
    if p.startswith("..") or p.startswith("/"):
        return None
    return p


def _bash_opened(cmd: str, cwd_rel: str, ws_files: set[str], ws: Path | None = None) -> set[str]:
    opened: set[str] = set()
    ws_str = str(ws) if ws is not None else ""
    for seg in re.split(r"&&|\|\||;|\|", cmd):
        try:
            toks = shlex.split(seg, posix=True)
        except ValueError:
            toks = seg.split()
        if not toks:
            continue
        if toks[0] == "cd" and len(toks) > 1:
            target = toks[1]
            if ws_str and target.startswith(ws_str):
                rel = target[len(ws_str):].lstrip("/")
                cwd_rel = os.path.normpath(rel) if rel else "."
            elif not target.startswith("/"):
                cwd_rel = os.path.normpath(os.path.join(cwd_rel, target))
            continue
        if os.path.basename(toks[0]) not in _VIEW_CMDS:
            continue
        for tok in toks[1:]:
            if tok.startswith("-"):
                continue
            if ws_str and tok.startswith(ws_str):
                tok = tok[len(ws_str):].lstrip("/")
            for cand in (os.path.normpath(os.path.join(cwd_rel, tok)), os.path.normpath(tok)):
                if cand in ws_files:
                    opened.add(cand)
    return opened


def parse_events(path: Path) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") == "message_end":
            msgs.append(e["message"])
        elif (e.get("step_update") or {}).get("state") == "DONE":
            _append_agy_step(msgs, e["step_update"])
    return msgs


AGY_EDIT_TOOLS = {"edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}


def _append_agy_step(msgs: list[dict[str, Any]], step: dict[str, Any]) -> None:
    """Rewrite one finished `agy` step in the `pi` message shape that `score_events` reads."""
    if step.get("step_type") == "agent_response":
        u = step.get("usage") or {}
        usage = {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
                 "cacheRead": u.get("cache_read_tokens", 0)}
        msgs.append({"role": "assistant", "usage": usage, "content": []})
    elif step.get("step_type") == "tool":
        params = (step.get("tool_info") or {}).get("parameters") or {}
        name = str(step.get("tool_name"))
        path = next((str(params[k]) for k in ("Path", "TargetFile", "AbsolutePath") if params.get(k)), "")
        if name in AGY_EDIT_TOOLS:
            call = {"name": "edit", "arguments": {"path": path}}
        elif name in ("read_file", "view_file"):
            call = {"name": "read", "arguments": {"path": path}}
        elif name == "run_command":
            call = {"name": "bash", "arguments": {"command": str(params.get("CommandLine", ""))}}
        else:
            call = {"name": name, "arguments": params}
        output = str((step.get("tool_info") or {}).get("output") or "")
        call_id = str(step.get("step_index"))
        if not msgs:
            msgs.append({"role": "assistant", "content": []})
        owner = next(m for m in reversed(msgs) if m["role"] == "assistant")
        owner["content"].append({"type": "toolCall", "id": call_id, **call})
        msgs.append({"role": "toolResult", "toolCallId": call_id, "content": [{"type": "text", "text": output}]})


def outside_accesses(calls: list[dict[str, Any]], trial: Path) -> list[str]:
    """Tool calls that reach beyond the sandbox copy (other checkouts, the network): the run may have seen the answer."""
    found = []
    for c in calls:
        text = json.dumps(c["args"], ensure_ascii=False).replace(str(trial), "").replace(str(VENV), "")
        text = re.sub(r"/root/\.gemini/\S*/\.system_generated/", "", text)  # agy's own log of a long command
        if re.search(r"/mnt/|/root/|https?://(?!127\.0\.0\.1|localhost)|\bgh\s|git\s+(?:clone|fetch|pull)|\bcurl\b", text) \
                or c["name"] in ("read_url_content", "search_web", "invoke_subagent"):
            found.append(f"{c['name']}: {text[:200]}")
    return found


def score_events(trial: Path, task: dict[str, Any], ws: Path) -> dict[str, Any]:
    msgs = parse_events(trial / "events.jsonl")
    base_files = set(sh(["git", "ls-tree", "-r", "--name-only", "HEAD"], cwd=ws).stdout.splitlines())
    results_by_id: dict[str, dict[str, Any]] = {}
    for m in msgs:
        if m.get("role") == "toolResult":
            results_by_id[m.get("toolCallId", "")] = m
    calls: list[dict[str, Any]] = []
    prompt_tokens_cum: list[int] = []
    for m in msgs:
        if m.get("role") != "assistant":
            continue
        u = m.get("usage") or {}
        ptok = int(u.get("input", 0)) + int(u.get("cacheRead", 0)) + int(u.get("cacheWrite", 0))
        for c in m.get("content", []):
            if c.get("type") == "toolCall":
                r = results_by_id.get(c.get("id", ""), {})
                text = "".join(x.get("text", "") for x in r.get("content", []) if x.get("type") == "text")
                calls.append({"name": c.get("name"), "args": c.get("arguments") or {}, "result": text,
                              "turn": len(prompt_tokens_cum)})
        prompt_tokens_cum.append(ptok)
    first_edit = None
    for i, c in enumerate(calls):
        if c["name"] in ("edit", "write"):
            first_edit = i
            break
        if c["name"] == "bash":
            cmd = str(c["args"].get("command", ""))
            if any(p.search(cmd) for p in _WRITE_PATTERNS) and not _CK_CMD_RE.search(cmd):
                first_edit = i
                break
    pre = calls if first_edit is None else calls[:first_edit]
    opened: set[str] = set()
    for c in pre:
        if c["name"] == "read":
            p = _norm_path(str(c["args"].get("path", "")), ws)
            if p:
                opened.add(p)
        elif c["name"] == "bash":
            opened |= _bash_opened(str(c["args"].get("command", "")), ".", base_files, ws)
    gt = set(task["gt_files"])
    hit = len(opened & gt) / len(gt) if gt else 0.0
    tool_out_tokens = sum(ntokens(c["result"]) for c in pre)
    ctx_tokens = ntokens((trial / "context.md").read_text(encoding="utf-8"))
    # API prompt tokens: sum of per-turn prompt sizes up to and including the turn that issued the first edit.
    upto = calls[first_edit]["turn"] + 1 if first_edit is not None else len(prompt_tokens_cum)
    api_prompt = sum(prompt_tokens_cum[:upto])
    # `agy` does not log what a file read returned, so measure how much the prompt grew before the first edit.
    if AGENT == "agy" and prompt_tokens_cum:
        tool_out_tokens = prompt_tokens_cum[min(upto, len(prompt_tokens_cum)) - 1] - prompt_tokens_cum[0]
    ck_cmds = [str(c["args"].get("command", "")) for c in calls if c["name"] == "bash"
               and re.search(r"\bcodekeel\s+(\S+\s+)*?(orient|zoom|trace)\b", str(c["args"].get("command", "")))]
    ck_pre_bytes = sum(len(c["result"].encode()) for c in pre if c["name"] == "bash"
                       and re.search(r"\bcodekeel\b", str(c["args"].get("command", ""))))
    callers = task.get("required_callers") or []
    final_mod = set(sh(["git", "diff", "--cached", "--name-only"], cwd=ws).stdout.splitlines())
    caller_miss = (sum(1 for f in callers if f not in final_mod) / len(callers)) if callers else None
    usage_total = {"input": 0, "output": 0, "cacheRead": 0, "cost": 0.0}
    for m in msgs:
        if m.get("role") == "assistant":
            u = m.get("usage") or {}
            usage_total["input"] += int(u.get("input", 0))
            usage_total["output"] += int(u.get("output", 0))
            usage_total["cacheRead"] += int(u.get("cacheRead", 0))
            usage_total["cost"] += float((u.get("cost") or {}).get("total", 0.0))
    return {
        "n_tool_calls": len(calls),
        "outside_accesses": outside_accesses(calls, trial),
        "first_edit_index": first_edit,
        "edited": first_edit is not None,
        "opened_before_first_edit": sorted(opened),
        "file_hit_rate": hit,
        "localization_tool_calls": len(pre),
        "localization_tool_output_tokens": tool_out_tokens,
        "context_tokens": ctx_tokens,
        "localization_tokens": tool_out_tokens + ctx_tokens,
        "localization_api_prompt_tokens": api_prompt,
        "codekeel_used": bool(ck_cmds),
        "codekeel_calls": len(ck_cmds),
        "codekeel_commands": ck_cmds[:12],
        "codekeel_output_bytes_before_edit": ck_pre_bytes,
        "caller_miss_rate": caller_miss,
        "usage_total": usage_total,
        "tool_sequence": [(c["name"], (str(c["args"].get("command") or c["args"].get("path") or ""))[:160])
                          for c in calls[:80]],
    }


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def _bootstrap_ci(values: list[float], stat, n: int = 10000, seed: int = 7) -> tuple[float, float]:
    rng = random.Random(seed)
    k = len(values)
    if k == 0:
        return (float("nan"), float("nan"))
    samples = sorted(stat([values[rng.randrange(k)] for _ in range(k)]) for _ in range(n))
    return (samples[int(0.025 * n)], samples[int(0.975 * n) - 1])


def _wilcoxon(diffs: list[float]) -> float | None:
    nz = [d for d in diffs if abs(d) > 1e-12]
    if len(nz) < 2:
        return None
    try:
        from scipy.stats import wilcoxon

        return float(wilcoxon(nz).pvalue)
    except Exception:  # noqa: BLE001
        return None


METRICS = ("file_hit_rate", "localization_tokens", "localization_tool_output_tokens",
           "localization_api_prompt_tokens", "localization_tool_calls", "success", "caller_miss_rate")


def aggregate(results: list[dict[str, Any]], tasks: list[dict[str, Any]]) -> dict[str, Any]:
    per_task: dict[str, dict[str, dict[str, Any]]] = {}
    present = [a for a in ARMS if any(r["arm"] == a for r in results)]
    for t in tasks:
        per_task[t["id"]] = {}
        for arm in ARMS:
            rs = [r for r in results if r["task"] == t["id"] and r["arm"] == arm]
            if not rs:
                continue
            row: dict[str, Any] = {"n": len(rs)}
            for m in METRICS:
                vals = [float(r[m]) for r in rs if r.get(m) is not None]
                row[m] = statistics.fmean(vals) if vals else None
            row["codekeel_used"] = statistics.fmean(float(r["codekeel_used"]) for r in rs)
            per_task[t["id"]][arm] = row
    summary: dict[str, Any] = {"arms": {}, "paired": {}}
    complete = [tid for tid, arms in per_task.items() if all(a in arms for a in present)]
    for arm in present:
        s: dict[str, Any] = {}
        for m in METRICS:
            vals = [per_task[tid][arm][m] for tid in complete if per_task[tid][arm][m] is not None]
            if vals:
                s[m] = {"median": statistics.median(vals), "mean": statistics.fmean(vals), "n_tasks": len(vals),
                        "median_ci95": _bootstrap_ci(vals, statistics.median),
                        "mean_ci95": _bootstrap_ci(vals, statistics.fmean)}
        rs = [r for r in results if r["arm"] == arm]
        s["codekeel_adoption_rate"] = statistics.fmean(float(r["codekeel_used"]) for r in rs) if rs else None
        s["n_runs"] = len(rs)
        summary["arms"][arm] = s
    for a, b in (("codekeel", "grep_read"), ("codekeel", "static_manifest")):
        if b not in present:
            continue
        pair: dict[str, Any] = {}
        for m in METRICS:
            rows = [(per_task[t][a][m], per_task[t][b][m]) for t in complete
                    if per_task[t][a][m] is not None and per_task[t][b][m] is not None]
            if not rows:
                continue
            diffs = [x - y for x, y in rows]
            entry = {"median_diff": statistics.median(diffs), "mean_diff": statistics.fmean(diffs),
                     "median_diff_ci95": _bootstrap_ci(diffs, statistics.median),
                     "mean_diff_ci95": _bootstrap_ci(diffs, statistics.fmean),
                     "wilcoxon_p": _wilcoxon(diffs), "n_tasks": len(rows),
                     "wins": sum(d > 0 for d in diffs), "losses": sum(d < 0 for d in diffs),
                     "ties": sum(d == 0 for d in diffs)}
            if m.startswith("localization"):
                xs = [x for x, _ in rows]
                ys = [y for _, y in rows]
                rng = random.Random(11)
                ratios = []
                for _ in range(10000):
                    idx = [rng.randrange(len(rows)) for _ in rows]
                    my = statistics.median(ys[i] for i in idx)
                    if my > 0:
                        ratios.append(1 - statistics.median(xs[i] for i in idx) / my)
                ratios.sort()
                my0 = statistics.median(ys)
                entry["median_reduction"] = (1 - statistics.median(xs) / my0) if my0 else None
                entry["median_reduction_ci95"] = (ratios[int(0.025 * len(ratios))],
                                                  ratios[int(0.975 * len(ratios)) - 1]) if ratios else None
            pair[m] = entry
        summary["paired"][f"{a}-{b}"] = pair
    A3, A1, A2 = (summary["arms"].get(x) for x in ("codekeel", "grep_read", "static_manifest"))
    p31 = summary["paired"]["codekeel-grep_read"]
    gate = {
        "loc_token_median_reduction_vs_arm1": p31["localization_tokens"]["median_reduction"],
        "loc_token_reduction_ge_30pct": (p31["localization_tokens"]["median_reduction"] or 0) >= 0.30,
        "file_hit_not_lower_vs_arm1": A3["file_hit_rate"]["mean"] >= A1["file_hit_rate"]["mean"],
        "success_not_lower_vs_arm1": A3["success"]["mean"] >= A1["success"]["mean"],
    }
    needed = ["loc_token_reduction_ge_30pct", "file_hit_not_lower_vs_arm1", "success_not_lower_vs_arm1"]
    if A2 is not None:
        gate["beats_arm2_file_hit"] = A3["file_hit_rate"]["mean"] > A2["file_hit_rate"]["mean"]
        gate["beats_arm2_loc_tokens"] = A3["localization_tokens"]["median"] < A2["localization_tokens"]["median"]
        gate["beats_arm2_on_one"] = gate["beats_arm2_file_hit"] or gate["beats_arm2_loc_tokens"]
        needed.append("beats_arm2_on_one")
    gate["passed"] = all(gate[k] for k in needed)
    summary["gate"] = gate
    summary["complete_tasks"] = len(complete)
    return {"per_task": per_task, "summary": summary}


def cmd_report(args: argparse.Namespace) -> None:
    manifest = load_manifest()
    tasks = manifest["tasks"]
    if args.pilot_only:
        tasks = [t for t in tasks if t.get("pilot")]
    results = []
    for p in sorted((EVAL_ROOT / "trials" / args.phase).glob("*/result.json")):
        r = json.loads(p.read_text())
        r.pop("tool_sequence", None)
        results.append(r)
    agg = aggregate(results, tasks)
    out = {"phase": args.phase, "model": MODEL, "thinking": THINKING, "max_tool_calls": MAX_TOOL_CALLS,
           "wall_clock_s": WALL_CLOCK_S, "n_runs": len(results), **agg, "runs": results}
    dest = Path(args.out) if args.out else EVAL_ROOT / f"report_{args.phase}.json"
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    s = agg["summary"]
    for arm, v in s["arms"].items():
        print(arm, {m: round(v[m]["median"], 3) if m in v else None for m in METRICS},
              "mean_hit", round(v["file_hit_rate"]["mean"], 3) if "file_hit_rate" in v else None,
              "mean_success", round(v["success"]["mean"], 3) if "success" in v else None,
              "ck_adoption", v["codekeel_adoption_rate"])
    print(json.dumps(s["gate"], indent=1))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("screen")
    p.add_argument("--repo", required=True, choices=sorted(REPOS))
    p.add_argument("--commits", required=True)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--force", action="store_true")
    p.add_argument("--per-test-file", action="store_true")
    p = sub.add_parser("prepare")
    p.add_argument("--tasks", default="")
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("run")
    p.add_argument("--tasks", default="")
    p.add_argument("--arms", default="")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--phase", default="full")
    p.add_argument("--pilot-only", action="store_true")
    p = sub.add_parser("report")
    p.add_argument("--phase", default="full")
    p.add_argument("--pilot-only", action="store_true")
    p.add_argument("--out", default="")
    args = parser.parse_args(argv)
    {"screen": cmd_screen, "prepare": cmd_prepare, "run": cmd_run, "report": cmd_report}[args.cmd](args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
