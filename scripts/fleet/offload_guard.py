#!/usr/bin/env python3
"""offload_guard.py — refuse to offload project/build dirs, dev envs, and state.

The 2026-09-23 incident: a home→node-b offload moved project/build dirs and dev
envs that were in active use (``.venv``, ``toolchains``, project repos), and
ended each move with ``rm -rf`` of the local copy — so a bad move meant a
single-node-only project dir and broken in-flight builds. Only *cold,
regenerable* data (archives, caches, downloads) may be offloaded.

This guard classifies a path and exits non-zero when it is protected. Wire it
as a pre-check in any offload workflow.

Usage:
  offload_guard.py --check ~/market ~/toolchains   # exit 2 if any protected
  offload_guard.py --json ~/media                  # machine-readable verdict
"""
from __future__ import annotations

import argparse
import json
import os
import sys

# Directory basenames that are a project/build working set or runtime state.
# NOTE: `.hermes` / `fleet_lkg` are service-written state (e.g. the proxy's
# ExecStartPost snapshot) — offloading them to a network mount makes service
# start time out (2026-09-24 fleet_lkg incident). Never offload service state.
PROTECTED_BASENAMES = frozenset({
    "worktrees", ".worktrees", "repos", ".hermes", ".local", ".config",
    ".ssh", "node_modules", "site-packages", "toolchains", "android-sdk",
    ".venv", "venv", "target", "dist", "build", "fleet_lkg",
})

# Prefixes: build trees / dev caches that must never leave the local disk.
PROTECTED_PREFIXES = (
    "esp", ".platformio", ".gocache", ".gotmp", ".cargo-build",
    "esp32", "esp-miner", "jdk",
)

# Suffixes: common build/artifact trees.
PROTECTED_SUFFIXES = ("-build", "-sdk", "-node_modules")


def _parts(path: str) -> list[str]:
    p = os.path.expanduser(path).rstrip("/")
    return [x for x in p.split(os.sep) if x and x != "."]


def classify(path: str, allow_profile: str | None = None) -> list[str]:
    """Return the reasons *path* is protected ([] means safe to offload).

    ``allow_profile`` is the reviewed-safe exception (Phase B): a path that is
    exactly ``…/.hermes/profiles/<allow_profile>`` is allowed, because the caller
    (profile_offload.py) has already proven the profile is inactive (idle, no
    live cwd, not the manager). Everything else about ``.hermes`` stays protected.
    """
    reasons: list[str] = []
    parts = _parts(path)
    if not parts:
        return ["empty path"]
    if (allow_profile and len(parts) >= 3 and parts[-1] == allow_profile
            and parts[-3] == ".hermes" and parts[-2] == "profiles"):
        return []
    base = parts[-1]
    if base in PROTECTED_BASENAMES:
        reasons.append(f"protected directory name: {base}")
    for pre in PROTECTED_PREFIXES:
        if base.startswith(pre):
            reasons.append(f"protected build/dev prefix: {pre}*")
            break
    for suf in PROTECTED_SUFFIXES:
        if base.endswith(suf):
            reasons.append(f"protected build suffix: *{suf}")
            break
    # Anything that lives inside a protected root is protected too.
    for seg in parts[:-1]:
        if seg in PROTECTED_BASENAMES:
            reasons.append(f"inside protected root: {seg}/")
            break
    return reasons


def is_protected(path: str, allow_profile: str | None = None) -> bool:
    return bool(classify(path, allow_profile))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--check", action="store_true",
                    help="exit 2 if any path is protected (default behaviour)")
    ap.add_argument("--allow-profile", default=None,
                    help="reviewed-safe: allow …/.hermes/profiles/<name>")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    results = [{"path": p, "protected": is_protected(p, args.allow_profile),
                "reasons": classify(p, args.allow_profile)} for p in args.paths]
    if args.json:
        print(json.dumps(results, indent=1))
    else:
        for r in results:
            print(f"{'PROTECTED' if r['protected'] else 'ok':10} {r['path']}"
                  + (f"  ({'; '.join(r['reasons'])})" if r["reasons"] else ""))
    return 2 if any(r["protected"] for r in results) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
