#!/usr/bin/env python3
"""apply_soul_deathproof.py — propagate the death-proofing block into profile SOULs.

Worker profiles each carry their own ``SOUL.md`` (cloned at creation, then often
diverging), so editing only the ``worker-base`` template never reaches existing
workers. This extracts the canonical block (delimited by
``<!-- fleet:deathproof:start/end -->``) from the worker-base SOUL and appends it
to every managed profile's SOUL that lacks it. Idempotent; ``--check`` reports
drift. Config-as-code: the source of truth is ``state/worker-base/SOUL.md``.

Usage:
  apply_soul_deathproof.py --source <worker-base/SOUL.md> [--profiles-dir DIR]
                           [--map worker_caps.json] [--apply|--check] [--json]
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import sys
from pathlib import Path

START = "<!-- fleet:deathproof:start -->"
END = "<!-- fleet:deathproof:end -->"
DEFAULT_GLOBS = ["worker-*", "manager"]
DEFAULT_EXCLUDE = ["worker-reviewer-*", "worker-pr-reviewer"]


def extract_block(text: str) -> str | None:
    """Return the delimited block (inclusive), or None if markers are absent."""
    i = text.find(START)
    if i < 0:
        return None
    j = text.find(END, i)
    if j < 0:
        return None
    return text[i:j + len(END)]


def has_block(text: str) -> bool:
    return START in text


def managed_souls(profiles_dir: Path, globs, exclude_globs) -> list[Path]:
    seen: dict[str, Path] = {}
    for g in globs:
        for soul in profiles_dir.glob(f"{g}/SOUL.md"):
            name = soul.parent.name
            if any(fnmatch.fnmatch(name, pat) for pat in exclude_globs):
                continue
            seen[name] = soul
    return [seen[k] for k in sorted(seen)]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", required=True,
                    help="worker-base SOUL.md holding the delimited block")
    ap.add_argument("--profiles-dir", default=str(Path.home() / ".hermes/profiles"))
    ap.add_argument("--map", help="worker_caps.json for managed/exclude globs")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    globs, exclude = DEFAULT_GLOBS, DEFAULT_EXCLUDE
    if args.map:
        try:
            m = json.loads(Path(args.map).read_text())
            globs = m.get("managed_globs", globs)
            exclude = m.get("exclude_globs", exclude)
        except Exception:
            pass

    source = Path(args.source).expanduser()
    block = extract_block(source.read_text()) if source.exists() else None
    if not block:
        print(f"apply_soul_deathproof: no death-proof block in {source}",
              file=sys.stderr)
        return 2

    profiles_dir = Path(args.profiles_dir).expanduser()
    missing, present = [], []
    for soul in managed_souls(profiles_dir, globs, exclude):
        (present if has_block(soul.read_text()) else missing).append(soul)

    changed = []
    if args.apply:
        for soul in missing:
            text = soul.read_text()
            if not text.endswith("\n"):
                text += "\n"
            soul.write_text(f"{text}\n{block}\n")
            changed.append(soul.parent.name)

    if args.json:
        print(json.dumps({"managed": len(missing) + len(present),
                          "missing": [s.parent.name for s in missing],
                          "applied": changed}))
    else:
        print(f"death-proof: {len(missing)+len(present)} managed, "
              f"{len(missing)} missing"
              + (f", {len(changed)} applied" if args.apply else ""))
        for s in missing:
            print(f"  {s.parent.name}")

    if args.check and missing:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
