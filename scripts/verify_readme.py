"""Verify README.md and docs/REFERENCE.md links, anchors, line count, and style rules."""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
README_PATH = REPO_ROOT / "README.md"
DOCS_TO_CHECK = [README_PATH, REPO_ROOT / "docs/REFERENCE.md", REPO_ROOT / "docs/ADAPTERS.md"]

MIN_README_LINES = 150
MAX_README_LINES = 195

DASH_CHARS = ("\u2014", "\u2013", "\u2015", "\u2e3a", "\u2e3b")
EMOJI_RE = re.compile(
    "["
    "\U0001f300-\U0001f9ff"
    "\U0001fa00-\U0001faff"
    "\u2600-\u27bf"
    "\ufe0f"
    "]+"
)
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
HTML_ATTR_RE = re.compile(r"""(?:src|srcset|href)=["']([^"']+)["']""")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
ANCHOR_TAG_RE = re.compile(r"""<a\s+[^>]*id=["']([^"']+)["']""")


def _github_slug(heading: str) -> str:
    text = heading.strip().lower()
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    out: list[str] = []
    for ch in text:
        if ch.isalnum() or ch in ("-", "_", " ") or ord(ch) > 127:
            if ch == " ":
                out.append("-")
            elif ch not in ("。", "，", "、", "：", "；", "（", "）", "《", "》", "！", "？"):
                out.append(ch)
    return "".join(out)


def _collect_anchors(md_path: Path) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    for line in md_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in ANCHOR_TAG_RE.finditer(line):
            anchors.add(m.group(1))
        hm = HEADING_RE.match(line)
        if hm:
            base = _github_slug(hm.group(2))
            idx = counts.get(base, 0)
            counts[base] = idx + 1
            anchors.add(base if idx == 0 else f"{base}-{idx}")
    return anchors


def _extract_targets(md_text: str) -> list[tuple[int, str]]:
    targets: list[tuple[int, str]] = []
    in_fence = False
    for lineno, line in enumerate(md_text.splitlines(), start=1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in MD_LINK_RE.finditer(line):
            targets.append((lineno, m.group(1)))
        for m in HTML_ATTR_RE.finditer(line):
            for part in m.group(1).split(","):
                url = part.strip().split()[0]
                targets.append((lineno, url))
    return targets


def _check_doc(doc_path: Path) -> tuple[list[str], int, int]:
    errors: list[str] = []
    text = doc_path.read_text(encoding="utf-8")
    lines = text.splitlines()

    for lineno, line in enumerate(lines, start=1):
        for dash in DASH_CHARS:
            if dash in line:
                errors.append(f"{doc_path.relative_to(REPO_ROOT)}:{lineno}: forbidden dash U+{ord(dash):04X}")
        if EMOJI_RE.search(line):
            errors.append(f"{doc_path.relative_to(REPO_ROOT)}:{lineno}: forbidden emoji found")

    if doc_path == README_PATH:
        if not (MIN_README_LINES <= len(lines) <= MAX_README_LINES):
            errors.append(
                f"README.md line count {len(lines)} outside required range [{MIN_README_LINES}, {MAX_README_LINES}]"
            )
        if "<details" in text.lower():
            errors.append("README.md contains forbidden <details> drawer")
        if "<table" in text.lower():
            errors.append("README.md contains forbidden HTML <table> grid")

    targets = _extract_targets(text)
    checked_links = 0
    for lineno, raw_target in targets:
        if raw_target.startswith(("http://", "https://", "mailto:")):
            continue
        checked_links += 1
        rel_part, _, frag = raw_target.partition("#")
        target_path = doc_path if not rel_part else (doc_path.parent / rel_part).resolve()
        if not target_path.exists():
            errors.append(f"{doc_path.relative_to(REPO_ROOT)}:{lineno}: missing target {raw_target}")
            continue
        if frag and target_path.suffix.lower() == ".md":
            anchors = _collect_anchors(target_path)
            if frag not in anchors:
                errors.append(f"{doc_path.relative_to(REPO_ROOT)}:{lineno}: missing anchor #{frag} in {target_path.name}")

    return errors, len(lines), checked_links


def _check_assets() -> list[str]:
    errors: list[str] = []
    for badge in ("python.svg", "tests.svg", "license.svg"):
        badge_path = REPO_ROOT / "docs/assets/badges" / badge
        if not badge_path.is_file():
            errors.append(f"Missing badge SVG: {badge_path}")
            continue
        try:
            ET.fromstring(badge_path.read_text(encoding="utf-8"))
        except ET.ParseError as exc:
            errors.append(f"Invalid SVG XML in {badge}: {exc}")

    for focal in ("focal-ui-dark.png", "focal-ui-light.png"):
        focal_path = REPO_ROOT / "docs/assets" / focal
        if not focal_path.is_file():
            errors.append(f"Missing focal image: {focal_path}")
            continue
        with Image.open(focal_path) as im:
            w, h = im.size
            if w < 1200 or h < 500:
                errors.append(f"Focal image {focal} too small for 2x display: {w}x{h}")
    return errors


def main() -> int:
    all_errors: list[str] = []
    for doc in DOCS_TO_CHECK:
        errs, line_count, link_count = _check_doc(doc)
        all_errors.extend(errs)
        print(f"[check] {doc.relative_to(REPO_ROOT)}: {line_count} lines, {link_count} local links/assets checked")

    asset_errs = _check_assets()
    all_errors.extend(asset_errs)
    print(f"[check] assets (3 badges + 2 focal PNGs): {'OK' if not asset_errs else f'{len(asset_errs)} errors'}")

    if all_errors:
        print("\nFAILURES:", file=sys.stderr)
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print("ALL README & DOCS CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
