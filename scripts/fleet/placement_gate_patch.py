#!/usr/bin/env python3
"""placement_gate_patch.py — idempotently apply the gateway placement-gate patch.

Role 73 converges `~/.hermes/hermes-agent` every run, so applying the patch must
be idempotent. Uses `git apply --reverse --check` to detect an already-applied
patch (clean no-op) and `git apply --check` to test appliability before touching
the tree. Never rebases, never force-resets, never leaves a half-applied diff.

Usage:
  placement_gate_patch.py --dir ~/.hermes/hermes-agent --patch <patch.diff>
  placement_gate_patch.py --dir ... --patch ... --status   # appliable|applied|unknown|missing
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def _git(target: Path, *args: str) -> int:
    return subprocess.run(
        ["git", "-C", str(target), "apply", *args],
        capture_output=True, text=True).returncode


def patch_status(target: str | Path, patch: str | Path) -> str:
    """'missing' | 'applied' | 'appliable' | 'unknown'."""
    target, patch = Path(target), Path(patch)
    if not patch.is_file():
        return "missing"
    if _git(target, "--reverse", "--check", str(patch)) == 0:
        return "applied"
    if _git(target, "--check", str(patch)) == 0:
        return "appliable"
    return "unknown"


def apply_patch(target: str | Path, patch: str | Path) -> str:
    """'missing' | 'already' | 'applied' | 'failed'."""
    st = patch_status(target, patch)
    if st == "missing":
        return "missing"
    if st == "applied":
        return "already"
    if st != "appliable":
        return "failed"
    if _git(target, str(patch)) == 0:
        return "applied"
    return "failed"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", default=str(Path.home() / ".hermes" / "hermes-agent"))
    ap.add_argument("--patch", required=True)
    ap.add_argument("--status", action="store_true",
                    help="report status only; change nothing")
    args = ap.parse_args(argv)

    if args.status:
        st = patch_status(args.dir, args.patch)
        print(st)
        return 0
    res = apply_patch(args.dir, args.patch)
    print(res)
    # 'failed' is a real failure; 'missing'/'already' are clean.
    return 1 if res == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
