"""Baseline ratchet (.codekeel/baseline.json) and 1-line-per-symbol public lockfile (.codekeel/lock.json)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASELINE_SCHEMA = "codekeel.baseline.v1"
BASELINABLE_RULES: frozenset[str] = frozenset({"K5", "K6", "K7", "K8"})


@dataclass(frozen=True)
class BaselineEntry:
    rule: str
    src: str
    dst: str

    def key(self) -> tuple[str, str, str]:
        return (self.rule, self.src, self.dst)

    def to_dict(self) -> dict[str, str]:
        return {"rule": self.rule, "src": self.src, "dst": self.dst}


@dataclass(frozen=True)
class LockEntry:
    id: str
    kind: str
    signature: str
    sig_sha: str

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "kind": self.kind,
            "sig_sha": self.sig_sha,
            "signature": self.signature,
        }


@dataclass(frozen=True)
class LockDiff:
    lock_exists: bool
    added: tuple[LockEntry, ...]
    removed: tuple[LockEntry, ...]
    changed: tuple[tuple[LockEntry, LockEntry], ...]  # (old, new)

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.removed or self.changed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lock_exists": self.lock_exists,
            "added": [e.to_dict() for e in self.added],
            "removed": [e.to_dict() for e in self.removed],
            "changed": [{"old": o.to_dict(), "new": n.to_dict()} for o, n in self.changed],
        }


def default_baseline_path(repo_root: Path) -> Path:
    return repo_root / ".codekeel" / "baseline.json"


def default_lock_path(repo_root: Path) -> Path:
    return repo_root / ".codekeel" / "lock.json"


def load_baseline(path: Path) -> set[tuple[str, str, str]]:
    """Load `(rule, src, dst)` triples from `.codekeel/baseline.json` (no line numbers)."""
    if not path.is_file():
        return set()
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("entries", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    triples: set[tuple[str, str, str]] = set()
    for item in items:
        if isinstance(item, dict):
            rule = str(item.get("rule", ""))
            src = str(item.get("src", ""))
            dst = str(item.get("dst", ""))
            if rule in BASELINABLE_RULES and src and dst:
                triples.add((rule, src, dst))
    return triples


def write_baseline(path: Path, triples: set[tuple[str, str, str]]) -> tuple[int, int]:
    """Write sorted `(rule, src, dst)` baseline triples.

    Returns `(written_count, pruned_count)` compared to any existing baseline file.
    Only K5..K8 triples are eligible; K1..K4 structural errors are never baselined.
    """
    existing = load_baseline(path)
    filtered = sorted({t for t in triples if t[0] in BASELINABLE_RULES})
    pruned = len(existing - set(filtered))

    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ['{', f'  "schema": "{BASELINE_SCHEMA}",', '  "entries": [']
    for idx, (rule, src, dst) in enumerate(filtered):
        comma = "," if idx + 1 < len(filtered) else ""
        entry_json = json.dumps({"rule": rule, "src": src, "dst": dst}, ensure_ascii=False)
        lines.append(f"    {entry_json}{comma}")
    lines.append("  ]")
    lines.append("}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(filtered), pruned


def ratchet_baseline(
    path: Path,
    current_baselinable_triples: set[tuple[str, str, str]],
) -> tuple[set[tuple[str, str, str]], int]:
    """Auto-prune resolved entries from an existing baseline file (只降不升).

    Does NOT add new triples; only removes entries that no longer occur in the repo.
    Returns `(active_baseline_triples, pruned_count)`.
    """
    if not path.is_file():
        return set(), 0
    existing = load_baseline(path)
    still_present = existing & current_baselinable_triples
    pruned = len(existing - still_present)
    if pruned > 0:
        write_baseline(path, still_present)
    return still_present, pruned


def _sig_sha(kind: str, signature: str) -> str:
    payload = f"{kind}:{signature}".encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def compute_public_lock_entries(conn: sqlite3.Connection) -> tuple[LockEntry, ...]:
    """Extract sorted public symbol signatures from index.db for `.codekeel/lock.json`."""
    rows = conn.execute(
        """
        SELECT id, kind, name, signature
        FROM nodes
        WHERE is_public = 1
          AND is_planned = 0
          AND kind IN ('function', 'method', 'class', 'port', 'type', 'const', 'http')
        ORDER BY id
        """
    ).fetchall()
    entries: list[LockEntry] = []
    for r in rows:
        sig = str(r["signature"] or r["name"] or "")
        entries.append(
            LockEntry(
                id=str(r["id"]),
                kind=str(r["kind"]),
                signature=sig,
                sig_sha=_sig_sha(str(r["kind"]), sig),
            )
        )
    return tuple(entries)


def write_lockfile(path: Path, entries: tuple[LockEntry, ...]) -> int:
    """Write `.codekeel/lock.json` as valid JSON sorted by ID with strictly 1 symbol per line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(entries, key=lambda e: e.id)
    lines = ["["]
    for idx, entry in enumerate(ordered):
        comma = "," if idx + 1 < len(ordered) else ""
        lines.append(json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True) + comma)
    lines.append("]")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(ordered)


def load_lockfile(path: Path) -> dict[str, LockEntry]:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return {}
    out: dict[str, LockEntry] = {}
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            kind = str(item.get("kind") or "")
            sig = str(item.get("signature") or "")
            sha = str(item.get("sig_sha") or _sig_sha(kind, sig))
            out[item["id"]] = LockEntry(id=item["id"], kind=kind, signature=sig, sig_sha=sha)
    return out


def diff_lockfile(path: Path, current_entries: tuple[LockEntry, ...]) -> LockDiff:
    if not path.is_file():
        return LockDiff(lock_exists=False, added=(), removed=(), changed=())
    old_map = load_lockfile(path)
    cur_map = {e.id: e for e in current_entries}

    added = tuple(cur_map[k] for k in sorted(cur_map.keys() - old_map.keys()))
    removed = tuple(old_map[k] for k in sorted(old_map.keys() - cur_map.keys()))
    changed: list[tuple[LockEntry, LockEntry]] = []
    for k in sorted(cur_map.keys() & old_map.keys()):
        if old_map[k].sig_sha != cur_map[k].sig_sha or old_map[k].signature != cur_map[k].signature:
            changed.append((old_map[k], cur_map[k]))
    return LockDiff(
        lock_exists=True,
        added=added,
        removed=removed,
        changed=tuple(changed),
    )
