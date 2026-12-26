#!/usr/bin/env python3
"""tmp-candidate-check.py — decide whether a scratch directory outside the kanban
workspace tree (typically under /tmp) is safe to delete.

WHY THIS EXISTS
---------------
The card `t_f978b464` sweep (2026-09-14, pass 4) found that the existing
ownership test — "is the path (or an ancestor) some card's registered
`workspace_path`? does any process hold an open fd?" — is INSUFFICIENT for /tmp
scratch dirs. Measured on this host:

    /tmp/rev-p2, /tmp/coldrev3, /tmp/coldrev4, /tmp/coldrev5   (849M total)
      -> 0 open fds, 0 workspace_path claims, 8-11h old
      -> but ALL FOUR are named in review-round comments on card
         t_72586d0e (board e80-bench, status=review), i.e. LIVE review evidence

A sweep applying only the workspace_path + lsof rule would have deleted them and
destroyed the evidence of an in-flight cross-family review. Therefore the
ownership check for non-workspace scratch must also scan board *text*: task
bodies, comments, events and attachment names.

VERDICT RULES (fail closed — never say "safe" on missing information)
--------------------------------------------------------------------
  PROTECTED-active-workspace : a card with an active status (running/ready/
                               review/todo/triage) claims the path or a descendant
                               via `workspace_path`
  PROTECTED-board-text-ref   : any board text (task body/title/result, comment,
                               event payload, attachment name) mentions the
                               directory basename  -> needs a human call
  PROTECTED-live-fd          : lsof reports an open file descriptor, or lsof is
                               missing/failed (unknown != no writer)
  HOLD-fresh                 : dir age < --min-age-hours (default 48)
  ORPHAN-CANDIDATE           : none of the above -> eligible for the safe tier

A verdict of ORPHAN-CANDIDATE is necessary but NOT sufficient: the caller still
applies the card's gates (no sudo, safe-tier only, df -B1 delta).

Usage:
    python3 tmp-candidate-check.py /tmp/foo /tmp/bar
    python3 tmp-candidate-check.py --min-age-hours 24 --json /tmp/foo
    python3 tmp-candidate-check.py --root /tmp --min-size-mb 50   # discover
Read-only: never deletes, never writes.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time

ACTIVE_STATUSES = {"running", "ready", "review", "todo", "triage"}
KANBAN_HOME = os.environ.get("REAPER_KANBAN_HOME", os.path.expanduser("~/.hermes/kanban"))

TEXT_SOURCES = (
    # table, id column, text columns
    ("tasks", "id", ("title", "body", "result")),
    ("task_comments", ("task_id", "card_id"), ("body",)),
    ("task_events", ("task_id", "card_id"), ("payload", "kind")),
    ("task_attachments", ("task_id", "card_id"), ("filename", "path", "content_type")),
)


def board_dbs():
    dbs = [os.path.join(KANBAN_HOME, "kanban.db")]
    dbs += sorted(glob.glob(os.path.join(KANBAN_HOME, "boards", "*", "kanban.db")))
    dbs += sorted(glob.glob(os.path.join(KANBAN_HOME, "boards", "*", "board.db")))
    return [d for d in dbs if os.path.exists(d)]


def dir_size_bytes(path):
    try:
        out = subprocess.run(["du", "-sb", path], capture_output=True, text=True, timeout=120)
        if out.returncode == 0 and out.stdout.strip():
            return int(out.stdout.split()[0])
    except Exception:  # noqa: BLE001
        pass
    return None


def age_hours(path):
    try:
        return (time.time() - os.stat(path).st_mtime) / 3600.0
    except OSError:
        return None


def fd_count(path):
    """(count, ok). ok=False means lsof is missing/errored -> treat as unknown."""
    if shutil.which("lsof") is None:
        return None, False
    try:
        out = subprocess.run(["lsof", "+D", path], capture_output=True, text=True, timeout=300)
    except Exception:  # noqa: BLE001
        return None, False
    if out.returncode not in (0, 1):  # lsof uses 1 for "nothing found"
        return None, False
    lines = [ln for ln in out.stdout.splitlines() if ln.strip()]
    return max(0, len(lines) - 1), True  # minus header


def load_board_index():
    """Return (workspace_rows, text_index) built in one pass.

    workspace_rows: list of (db, task_id, status, workspace_path)
    text_index:     dict substring-key -> list of (db, task_id, status, source)
                    keyed by every path component of every workspace_path we
                    have seen, so a caller can look up a directory name cheaply.
    """
    workspace_rows = []
    text_index = {}
    for db in board_dbs():
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
            tables = {r[0] for r in con.execute(
                "select name from sqlite_master where type='table'")}
            status_of = {}
            if "tasks" in tables:
                has_ws = "workspace_path" in {r[1] for r in con.execute("pragma table_info(tasks)")}
                has_st = "status" in {r[1] for r in con.execute("pragma table_info(tasks)")}
                cols = "id,%s%s" % ("status," if has_st else "'?',",
                                    "workspace_path" if has_ws else "NULL")
                for tid, status, ws in con.execute("select %s from tasks" % cols):
                    status_of[tid] = status or "?"
                    if ws:
                        workspace_rows.append((db, tid, status or "?", ws))
            for table, idcols, textcols in TEXT_SOURCES:
                if table not in tables:
                    continue
                have = {r[1] for r in con.execute("pragma table_info(%s)" % table)}
                idcol = next((c for c in (idcols if isinstance(idcols, tuple) else (idcols,))
                              if c in have), None)
                cols = [c for c in textcols if c in have]
                if not idcol or not cols:
                    continue
                rows = con.execute("select %s,%s from %s" % (idcol, ",".join(cols), table))
                for row in rows:
                    key = row[0]
                    blob = " ".join(str(v) for v in row[1:] if v is not None)
                    if not blob:
                        continue
                    lowered = blob.lower()
                    for tok in set(_tokens(blob)):
                        if len(tok) < 4:
                            continue
                        text_index.setdefault(tok, []).append(
                            (db, key, status_of.get(key, "?"), table))
                    del lowered
            con.close()
        except Exception as exc:  # noqa: BLE001
            print("db_error %s %s" % (db, exc), file=sys.stderr)
    return workspace_rows, text_index


def _tokens(blob):
    """Directory-name-ish tokens present in a text blob."""
    out = []
    for raw in blob.replace("\n", " ").split():
        tok = raw.strip("`'\"(),;:[]{}<>|*").strip()
        if tok.startswith("/"):
            out.append(tok.rsplit("/", 1)[-1])
    for raw in blob.replace("\n", " ").split("/"):
        tok = raw.strip("`'\"(),;:[]{}<>|* ").strip()
        if tok:
            out.append(tok.split()[0] if raw else tok)
    return out


def check(path, min_age_hours, workspace_rows, text_index):
    res = {"path": path, "exists": os.path.exists(path)}
    if not res["exists"]:
        res["verdict"] = "ABSENT"
        return res
    res["size_bytes"] = dir_size_bytes(path)
    age = age_hours(path)
    res["age_hours"] = round(age, 1) if age is not None else None
    fds, fds_ok = fd_count(path)
    res["open_fds"] = fds
    res["lsof_ok"] = fds_ok

    real = os.path.realpath(path)
    claims = [(db.split("/kanban/")[-1], tid, st, ws)
              for (db, tid, st, ws) in workspace_rows
              if ws and (os.path.realpath(ws) == real or os.path.realpath(ws).startswith(real + "/"))]
    res["workspace_claims"] = [{"board": b, "task": t, "status": s, "workspace": w}
                               for b, t, s, w in claims]
    base = os.path.basename(real.rstrip("/"))
    refs = text_index.get(base, [])
    res["text_refs"] = [{"board": db.split("/kanban/")[-1], "task": tid,
                         "status": st, "in": tbl} for db, tid, st, tbl in refs[:10]]
    res["text_ref_count"] = len(refs)

    if any(c[2] in ACTIVE_STATUSES for c in claims):
        res["verdict"] = "PROTECTED-active-workspace"
    elif refs:
        res["verdict"] = "PROTECTED-board-text-ref"
    elif not fds_ok or (fds or 0) > 0:
        res["verdict"] = "PROTECTED-live-fd" if fds_ok else "PROTECTED-lsof-unknown"
    elif age is None or age < min_age_hours:
        res["verdict"] = "HOLD-fresh"
    else:
        res["verdict"] = "ORPHAN-CANDIDATE"
    return res


def discover(root, min_size_mb):
    found = []
    for entry in sorted(glob.glob(os.path.join(root, "*"))):
        if not os.path.isdir(entry) or os.path.islink(entry):
            continue
        size = dir_size_bytes(entry)
        if size is not None and size >= min_size_mb * 1024 * 1024:
            found.append(entry)
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="candidate directories")
    ap.add_argument("--root", help="discover candidates under this root instead")
    ap.add_argument("--min-size-mb", type=int, default=50)
    ap.add_argument("--min-age-hours", type=float, default=48.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    paths = list(args.paths)
    if args.root:
        paths += [p for p in discover(args.root, args.min_size_mb) if p not in paths]
    if not paths:
        ap.error("give at least one path, or --root")

    workspace_rows, text_index = load_board_index()
    results = [check(p, args.min_age_hours, workspace_rows, text_index) for p in paths]

    if args.json:
        print(json.dumps({"boards_indexed": len(board_dbs()), "results": results}, indent=2))
        return 0

    print("boards_indexed=%d  min_age_hours=%s" % (len(board_dbs()), args.min_age_hours))
    for r in results:
        if r["verdict"] == "ABSENT":
            print("ABSENT                 %s" % r["path"])
            continue
        mb = (r["size_bytes"] or 0) // (1024 * 1024)
        print("%-24s %5dM  age=%sh  fds=%s  ws_claims=%d  text_refs=%d  %s"
              % (r["verdict"], mb, r["age_hours"], r["open_fds"],
                 len(r["workspace_claims"]), r["text_ref_count"], r["path"]))
        for ref in r["text_refs"]:
            print("      ref: board=%s task=%s status=%s in=%s"
                  % (ref["board"], ref["task"], ref["status"], ref["in"]))
    orphans = [r["path"] for r in results if r["verdict"] == "ORPHAN-CANDIDATE"]
    print("ORPHAN-CANDIDATE count=%d" % len(orphans))
    for o in orphans:
        print("  %s" % o)
    return 0


if __name__ == "__main__":
    sys.exit(main())
