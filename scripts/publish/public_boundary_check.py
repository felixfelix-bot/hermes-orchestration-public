#!/usr/bin/env python3
"""Verify the checked-out public reference has no obvious private-boundary leak."""
from __future__ import annotations

import re
import sys
from pathlib import Path

PATTERNS = (
    r"npub1[a-z0-9]{20,}", r"nsec1[a-z0-9]{20,}",
    r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY",
)
IGNORED_PARTS = {".git", ".pytest_cache", "__pycache__"}
SELF_IGNORED = {Path("scripts/publish/public_boundary_check.py")}
FORBIDDEN_PATHS = ("state", "inventory.ini")


def main(root: Path) -> int:
    # The source repository intentionally contains private data; this checker is
    # for the emitted public tree, which intentionally omits export policy state.
    if (root / "state" / "publish" / "public_export.json").exists():
        print("refusing to scan private source checkout; run this on the emitted public tree", file=sys.stderr)
        return 2
    failures: list[str] = []
    for name in FORBIDDEN_PATHS:
        if (root / name).exists():
            failures.append(f"forbidden public path: {name}")
    compiled = [re.compile(pattern, re.IGNORECASE) for pattern in PATTERNS]
    for path in root.rglob("*"):
        if not path.is_file() or any(part in IGNORED_PARTS for part in path.parts):
            continue
        if path.relative_to(root) in SELF_IGNORED:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pattern in compiled:
            if pattern.search(text):
                failures.append(f"identifier pattern {pattern.pattern!r}: {path.relative_to(root)}")
    if failures:
        print("public boundary check failed:", *failures, sep="\n- ", file=sys.stderr)
        return 1
    print("public boundary check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()))
