#!/usr/bin/env python3
"""fleet_store_policy.py — fail-closed secret denylist for the cold-storage
index (§16.5, §17.3).

The v1 prose globs (only `*token*`/`*secret*`) missed ≥15 real secret paths on
this box (e.g. `~/.hermes/.ngit-new-key`, per-profile `.blossom-key`,
`~/.config/gh/hosts.yml`, `~/.local/share/keyrings`). Nothing may be moved,
indexed, or published if ANY path in its tree matches this matcher — and a
match is a hard refusal, never a warning.

CLI: fleet_store_policy.py <path>...   # prints denied paths; exit 1 if any
"""
from __future__ import annotations

import fnmatch
import os
import sys
from pathlib import Path

# basename glob classes (case-insensitive)
DENY_BASENAME_GLOBS = (
    "*nsec*", "*-nsec*", "*.kdbx", "*.key", "*key*", "*token*", "*secret*",
    ".env*", "auth.json", "hosts.yml", "credentials*", "*.pem", "*.p12",
    "id_*", "key4.db", "cert9.db", "cookies.sqlite", "logins.json",
    ".blossom-key", ".ngit-new-key",
)
# path prefixes that are always denied (under $HOME)
DENY_PATH_PREFIXES = (
    "~/.ssh/", "~/.hermes/keys/", "~/.local/share/keyrings/", "~/.config/nak/",
)


def _norm(p: str | Path) -> Path:
    return Path(os.path.expanduser(str(p)))


def is_denied(path: str | Path) -> bool:
    """Fail-closed: True if this path is (or is under) a denylisted location."""
    p = _norm(path)
    name = p.name.lower()
    for g in DENY_BASENAME_GLOBS:
        if fnmatch.fnmatchcase(name, g.lower()):
            return True
    full = str(p)
    for pref in DENY_PATH_PREFIXES:
        if full.startswith(os.path.expanduser(pref)):
            return True
    return False


def tree_denied(root: str | Path) -> list[str]:
    """All denylisted paths inside (and including) root — fail-closed.

    Refuses (with reasons) on unreadable/odd entries rather than skipping them.
    """
    root = _norm(root)
    out: list[str] = []
    if not root.exists():
        return out
    if is_denied(root):
        out.append(str(root))
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in list(dirnames) + list(filenames):
            full = Path(dirpath) / name
            if is_denied(full):
                out.append(str(full))
            elif full.is_symlink():
                # a symlink cannot be faithfully represented -> refuse
                out.append(f"{full} (symlink)")
        for name in list(dirnames):
            full = Path(dirpath) / name
            if not os.access(full, os.R_OK):
                out.append(f"{full} (unreadable)")
    return out


def assert_safe(root: str | Path) -> None:
    denied = tree_denied(root)
    if denied:
        raise ValueError("denylisted paths present (refusing): "
                         + ", ".join(denied[:10]))


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: fleet_store_policy.py <path>...", file=sys.stderr)
        return 2
    total = 0
    for p in argv:
        hits = tree_denied(p)
        for h in hits:
            print(h)
        total += len(hits)
    return 1 if total else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
