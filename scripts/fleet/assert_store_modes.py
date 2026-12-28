#!/usr/bin/env python3
"""assert_store_modes.py — fail a backup/offload run that left a transcript store exposed.

CRED-H6 gate (t_6ff68504). Every producer of a ``state.db``-shaped file (per-profile
``state.db``, ``state.db.snap-*``, ``*.sqlite3-backup``, ``*.raw``) must land it 0600,
because the mode has to be a property of the FILE: a 0700 parent is a property of
where the file happens to be, and that containment is exactly what failed on
CobradorWave (11.62 GB of 0644 stores; two 0775 parents; readable as fleet-admin).

Measured exposure, not mode bits alone: a 0644 file under a 0700 parent is NOT
exposed, and ``stat`` cannot tell the difference. With ``--read-as UID`` this walks
the real traversal+read path (os.access as the other account via sudo) and reports
which stores a second local account can actually open.

Usage:
  assert_store_modes.py --path /mnt/cw-store/cw-offload/sqlite-backups-20261008
  assert_store_modes.py --path <dir> --since <epoch> --read-as 30033
  assert_store_modes.py --path <dir> --json

Exit: 0 all matched stores are 0600 (and, with --read-as, unreadable to that uid);
      1 at least one store is not private; 2 usage/IO error.

``--since <epoch>`` scopes the gate to the files a run actually produced, so a gate
can be wired as: run the backup, then assert only the new files -- which is how the
card specifies it.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

# Names that identify a transcript store rather than an ordinary file.
STORE_GLOBS = ("state.db*", "*.sqlite3-backup", "*.raw")
# A transcript store is a sqlite db with a `messages` table; these suffixes are
# sqlite's own sidecars and inherit the main file's protection concern.
DEFAULT_PRIVATE_MODE = 0o600


def _is_store(p: Path) -> bool:
    name = p.name
    if name.startswith("state.db"):
        return True
    return name.endswith(".sqlite3-backup") or name.endswith(".raw")


def find_stores(root: Path, since: float | None = None) -> list[Path]:
    """Every transcript-store-shaped regular file under *root* (non-recursive if a file)."""
    if root.is_file():
        return [root] if _is_store(root) else []
    out: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            p = Path(dirpath) / fn
            if not _is_store(p):
                continue
            try:
                st = p.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if since is not None and st.st_mtime < since:
                continue
            out.append(p)
    return sorted(out)


def _readable_as_uid(path: Path, uid: int) -> bool | None:
    """Real second-account read test. None when the test is unavailable.

    ``sudo -n -u #<uid> test -r`` is the only honest check: mode bits alone cannot
    distinguish a 0644 file under a 0700 parent (not exposed) from one under 0775
    (exposed). Returns None if sudo is unavailable, so callers never read a
    failed probe as "safe".
    """
    try:
        proc = subprocess.run(
            ["sudo", "-n", "-u", f"#{uid}", "test", "-r", str(path)],
            capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        return True
    # sudo itself failing (not the test) must not be read as "not readable".
    if b"sudo:" in (proc.stderr or b"") and proc.returncode != 1:
        return None
    return False


def _parent_reachable_as_uid(path: Path, uid: int) -> bool | None:
    try:
        proc = subprocess.run(
            ["sudo", "-n", "-u", f"#{uid}", "test", "-x", str(path.parent)],
            capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        return True
    if b"sudo:" in (proc.stderr or b"") and proc.returncode != 1:
        return None
    return False


def check(paths: list[Path], read_as: int | None = None) -> dict:
    rows = []
    for p in paths:
        try:
            st = p.stat()
        except OSError as exc:
            rows.append({"path": str(p), "error": str(exc)})
            continue
        mode = stat.S_IMODE(st.st_mode)
        row = {
            "path": str(p),
            "mode": f"{mode:04o}",
            "bytes": st.st_size,
            "private": mode == DEFAULT_PRIVATE_MODE,
        }
        if read_as is not None:
            row["parent_traversable"] = _parent_reachable_as_uid(p, read_as)
            row["readable"] = _readable_as_uid(p, read_as)
            row["exposed"] = bool(row["readable"]) and bool(row["parent_traversable"])
        rows.append(row)
    return {
        "checked": len(rows),
        "not_private": [r for r in rows if not r.get("private", False)],
        "exposed": [r for r in rows if r.get("exposed")],
        "unverifiable_read": [r for r in rows if read_as is not None and r.get("readable") is None],
        "rows": rows,
        "read_as": read_as,
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--path", required=True, action="append",
                    help="file or directory to check (repeatable)")
    ap.add_argument("--since", type=float, default=None,
                    help="only files with mtime >= this epoch (scope to one run's output)")
    ap.add_argument("--read-as", type=int, default=None,
                    help="uid of a second local account to prove exposure with")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    roots = [Path(p) for p in args.path]
    missing = [str(r) for r in roots if not r.exists()]
    if missing:
        print(f"assert_store_modes: missing path(s): {', '.join(missing)}", file=sys.stderr)
        return 2

    paths: list[Path] = []
    for r in roots:
        paths.extend(find_stores(r, since=args.since))

    result = check(paths, read_as=args.read_as)
    if args.json:
        print(json.dumps(result, indent=1))
    else:
        for row in result["rows"]:
            if "error" in row:
                print(f"ERROR   {row['path']}: {row['error']}")
                continue
            flags = []
            if not row["private"]:
                flags.append(f"NOT-PRIVATE mode={row['mode']}")
            if row.get("exposed"):
                flags.append("EXPOSED(readable by uid %d)" % args.read_as)
            print(f"{'FAIL' if flags else 'ok  '}  {row['mode']}  "
                  f"{row['bytes']:>12,}  {row['path']}"
                  + (f"   {'; '.join(flags)}" if flags else ""))
        print(f"\nchecked={result['checked']} not_private={len(result['not_private'])} "
              f"exposed={len(result['exposed'])}")

    if result["not_private"] or result["exposed"] or result["unverifiable_read"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
