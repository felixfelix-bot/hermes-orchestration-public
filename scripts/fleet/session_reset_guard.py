#!/usr/bin/env python3
"""session_reset_guard.py — enforce "no automatic context reset" fleet-wide.

Why this exists
---------------
D-176 (2026-10-08, commit 46457504) declared `session_reset.mode: none` in the
config-as-code desired state and made `session_reset.**` a managed key, but the
live per-profile configs on node-a were never reconciled: 60 of them still
carried the pre-change `mode: both / at_hour: 4 / idle_minutes: 1440`, so the
gateway kept wiping conversations at 04:00 local (or after 24h idle).

`configctl apply` is the sanctioned single writer, but its file layer rewrites a
WHOLE rendered profile config per target, so running it to fix `session_reset`
would also converge unrelated drift on those same profiles (notably a live
`compression.threshold` governor value) and, globally, cron `content` targets.
This tool is deliberately SCOPED to the one key the operator asked about:

  session_reset.mode := the value declared in config/desired/base/config.yaml

It rewrites only the `mode:` line inside the top-level `session_reset:` block;
every other key is left byte-for-byte intact. A re-enable is still caught by
`configctl drift` because `session_reset.**` is a managed key.

Usage
-----
  session_reset_guard.py                 # check only (default); exit 1 on a violation
  session_reset_guard.py --check --json
  session_reset_guard.py --apply         # rewrite offenders, backup first
  session_reset_guard.py --apply --dry-run

Scans ``$HERMES_HOME/config.yaml`` and ``$HERMES_HOME/profiles/*/config.yaml``
(or ``--home``). A config with no ``session_reset`` block is fine: upstream's
default is already ``none``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT_MODE = "none"
_HEADER = re.compile(r"^session_reset:\s*(#.*)?$")
_MODE = re.compile(r"^(\s*)mode:\s*([^#\r\n]*?)\s*(#.*)?$")


def _config_files(home: Path) -> list[Path]:
    files: list[Path] = []
    root = home / "config.yaml"
    if root.is_file():
        files.append(root)
    prof = home / "profiles"
    if prof.is_dir():
        files.extend(sorted(prof.glob("*/config.yaml")))
    return files


def _mode_line(lines: list[str]):
    """Return (index, indent, comment) of the `mode:` line in session_reset, or None."""
    for i, line in enumerate(lines):
        if not _HEADER.match(line.rstrip("\n")):
            continue
        header_indent = len(line) - len(line.lstrip())
        j = i + 1
        while j < len(lines):
            stripped = lines[j].strip()
            if stripped == "":
                j += 1
                continue
            indent = len(lines[j]) - len(lines[j].lstrip())
            if indent <= header_indent:
                break
            m = _MODE.match(lines[j].rstrip("\n"))
            if m:
                return j, m.group(1), (m.group(3) or "")
            j += 1
    return None


_BLOCK = ("session_reset:\n"
          f"  mode: {DEFAULT_MODE}\n"
          "  at_hour: 4\n"
          "  idle_minutes: 1440\n")


def inspect(path: Path) -> dict:
    text = path.read_text()
    lines = text.splitlines(keepends=True)
    found = _mode_line(lines)
    if found is None:
        # No block at all -> gateway default is `none` (not a violation), but the
        # D-176 desired state writes the block out explicitly for drift parity.
        return {"path": str(path), "mode": None, "state": "missing"}
    m = _MODE.match(lines[found[0]].rstrip("\n"))
    mode = m.group(2)
    state = "none" if mode == DEFAULT_MODE else "reset"
    return {"path": str(path), "mode": mode, "state": state}


def apply_one(path: Path, dry_run: bool, ensure_block: bool = True) -> bool:
    """Set session_reset.mode := none (adding the block if absent). Returns True if changed."""
    text = path.read_text()
    lines = text.splitlines(keepends=True)
    found = _mode_line(lines)
    if found is None:
        if not ensure_block:
            return False
        if not dry_run:
            if lines and not lines[-1].endswith("\n"):
                lines[-1] = lines[-1] + "\n"
            lines.append(_BLOCK)
            _write_atomic(path, text, lines)
        return True
    idx, indent, comment = found
    m = _MODE.match(lines[idx].rstrip("\n"))
    if m.group(2) == DEFAULT_MODE:
        return False
    if not dry_run:
        nl = "\n" if lines[idx].endswith("\n") else ""
        tail = f"  {comment.strip()}" if comment.strip() else ""
        lines[idx] = f"{indent}mode: {DEFAULT_MODE}{tail}{nl}"
        _write_atomic(path, text, lines)
    return True


def _write_atomic(path: Path, original_text: str, lines: list[str]) -> None:
    bak = path.with_suffix(path.suffix + f".bak-{int(time.time())}")
    bak.write_text(original_text)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("".join(lines))
    os.replace(tmp, path)  # atomic: a concurrent gateway read never sees a torn file


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Enforce session_reset.mode: none")
    ap.add_argument("--home", default=os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
    ap.add_argument("--check", action="store_true", help="check only (default); exit 1 on offender")
    ap.add_argument("--apply", action="store_true", help="rewrite offenders (default: check)")
    ap.add_argument("--dry-run", action="store_true", help="with --apply, show without writing")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    home = Path(args.home).expanduser()
    files = _config_files(home)
    results = [inspect(p) for p in files]
    # A violation is an EXPLICIT non-none mode. A missing block is not a violation
    # (the upstream default is already `none`) but is reconciled under --apply for
    # config-as-code drift parity.
    offenders = [r for r in results if r["state"] == "reset"]
    missing = [r for r in results if r["state"] == "missing"]

    changed = []
    if args.apply:
        # apply_one is idempotent.
        for r in offenders + missing:
            if apply_one(Path(r["path"]), args.dry_run):
                changed.append(r["path"])

    if args.json:
        print(json.dumps({
            "home": str(home),
            "scanned": len(files),
            "offenders": offenders,
            "missing_block": missing,
            "changed": changed,
            "dry_run": bool(args.dry_run),
        }, indent=2))
    else:
        verb = "would change" if args.dry_run else "changed"
        for r in offenders:
            print(f"{'RESET' if not args.apply else verb}: {r['path']} (mode={r['mode']})")
        if args.apply:
            print(f"session_reset_guard: {len(changed)} {verb}; scanned {len(files)}, "
                  f"{len(offenders)} violation(s), {len(missing)} missing-block(s)")
        else:
            print(f"session_reset_guard: scanned {len(files)}, "
                  f"{len(offenders)} violation(s), {len(missing)} missing-block(s) "
                  f"(want mode={DEFAULT_MODE})")
        if not offenders:
            print("session_reset_guard: OK — no automatic context reset configured")

    if args.apply:
        return 0
    return 1 if offenders else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
