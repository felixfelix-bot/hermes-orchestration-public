#!/usr/bin/env python3
"""state_db_cred_scan.py — CRED-H6 regression scan/scrub for profile state DBs.

Hermes keeps one SQLite ``state.db`` per profile (sessions, messages, memories,
cron state). A rotated credential that an agent once echoed into a session is
still *on disk* in those rows, so it can leak on backup/mirror and is what the
H14 watchdog looks for. This tool scans every profile DB for the rotated
credential literal set and, with ``--apply``, replaces each literal with
``RETRIEVE_FROM_VAULT`` in place.

Safety rules (deliberate, from the CRED-H6 DoD):
  * ``PRAGMA busy_timeout=60000`` on every connection (``--busy-timeout``) - a
    running gateway holds the DB, so the scan backs off instead of failing. The
    60 s default is the CRED-H6 DoD value: both live-held DBs (the gateway's and
    the worker's) are mutated in place, and a scan that gives up early is worse
    than a slow one because it leaves residue while reporting success.
  * ``PRAGMA secure_delete=ON`` before any UPDATE, so SQLite zeroes the old cell
    content instead of leaving it in a freed page.
  * **No VACUUM on a live gateway DB.** ``--vacuum auto`` (default) vacuums only
    DBs that no process currently has open and that are under
    ``--vacuum-max-mb``; the live gateway DB is therefore never compacted.
  * WAL truncation (``wal_checkpoint(TRUNCATE)``) also only happens for DBs that
    are not currently open.
  * ``--fts-rebuild`` swaps fts5 'optimize' for 'rebuild' so the old token
    blobs leave the file bytes; it too is skipped while the DB is open.
  * **fts5 shadow tables are never written directly.** fts5 index consistency is
    checked afterwards with the documented ``integrity-check`` command; a
    content-owning fts5 index is maintained through the virtual table only, an
    external-content index is read through its content table.
  * **Only the real fts5 shadow suffixes are skipped** (``_data``, ``_idx``,
    ``_docsize``, ``_config``, ``_content``) - never a bare ``<root>_`` prefix.
    A sibling index (``messages_fts_trigram``) and its content table
    (``messages_fts_trigram_src``) both start with ``messages_fts_`` and used to
    be skipped as shadows of ``messages_fts``, so a literal copied into the
    trigram content table was never scanned and survived every clean report.
  * Rules may carry ``"db_scan": false`` (documentation / e2e fixtures that are
    published on purpose). Those literals stay in the rule set - the publish and
    mirror paths still redact them - but this scanner skips them and prints the
    skipped ids, so the scan stops flagging a repo's own published fixtures
    while still refusing to publish a *credential*. ``--include-all-scopes``
    runs them anyway.
  * Literal values and matched text are never printed - rule ids, lengths and
    counts only.

Usage:
  state_db_cred_scan.py                        # report (all profile DBs)
  state_db_cred_scan.py --apply                # scrub in place, then re-scan
  state_db_cred_scan.py --apply --json out.json
  state_db_cred_scan.py --db ~/.hermes/profiles/manager/state.db --apply
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from state_sync import literal_hits, load_credential_rules  # noqa: E402

DEFAULT_GLOBS = ["~/.hermes/state.db", "~/.hermes/profiles/*/state.db"]
TEXT_TYPES = re.compile(r"text|char|clob|json", re.IGNORECASE)
VACUUM_MODE = ["auto"]
VACUUM_MAX_MB = [200]
FTS_REBUILD = [False]
# Rebuild fts indexes even on a DB a process holds open. Off by default (a
# rebuild rewrites the whole index); the CRED-H6 residue class is exactly the
# fts5 segment blobs, so the live-held DBs are scrubbed with this on, one at a
# time, with the gateway checked afterwards. Still never VACUUM on a live DB.
FTS_REBUILD_LIVE = [False]
# Rebuild every fts index of a DB that is being scrubbed, whatever this pass
# found. Needed to clear residue left by an earlier run (or a lost declaration)
# where the logical scan is already clean but the index bytes are not.
REBUILD_ALL_FTS = [False]
BUSY_TIMEOUT = [60000]
# The only table names fts5 creates beside a virtual table. Match these exactly:
# a bare ``root + "_"`` prefix also matches a *sibling* virtual table
# (``messages_fts_trigram``) and its content table
# (``messages_fts_trigram_src``), which hid real literals from the scan.
FTS_SHADOW_SUFFIXES = ("_data", "_idx", "_docsize", "_config", "_content")


def expand(pattern: str) -> list[str]:
    return sorted(glob.glob(os.path.expanduser(pattern)))


def is_open(path: str) -> bool:
    """True if some live process has ``path`` open (best effort, same user)."""
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            fddir = f"/proc/{pid}/fd"
            try:
                for fd in os.listdir(fddir):
                    try:
                        if os.readlink(f"{fddir}/{fd}") == path:
                            return True
                    except OSError:
                        continue
            except OSError:
                continue
    except OSError:
        pass
    return False


def _safe_text(raw: bytes):
    """Decode TEXT values; hand back undecodable blobs as bytes (skipped)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def connect(path: str, apply_: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=rw", uri=True,
                           timeout=BUSY_TIMEOUT[0] / 1000)
    conn.text_factory = _safe_text
    cur = conn.cursor()
    cur.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT[0]}")
    if apply_:
        cur.execute("PRAGMA secure_delete=ON")
    return conn


def text_columns(cur, table: str) -> list[str]:
    cols = []
    for row in cur.execute(f'PRAGMA table_info("{table}")'):
        ctype = (row[2] or "")
        if not ctype or TEXT_TYPES.search(ctype):
            cols.append(row[1])
    return cols


def without_rowid(cur, table: str) -> bool:
    row = cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                      (table,)).fetchone()
    return bool(row and row[0] and "WITHOUT ROWID" in row[0].upper())


def fts_roots(cur) -> dict[str, str]:
    """{name: sql} for every fts5 virtual table in the DB."""
    return {r[0]: r[1] or "" for r in cur.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND "
        "sql LIKE '%USING fts5%'")}


def is_fts_shadow(name: str, roots: dict, missing: tuple = ()) -> bool:
    """True only for the shadow tables fts5 itself creates for a virtual table.

    Matches the documented suffixes exactly - never a bare ``root + "_"``
    prefix. ``messages_fts_trigram`` is a *sibling* virtual table and
    ``messages_fts_trigram_src`` is its (ordinary) content table; both begin with
    ``messages_fts_``, so a prefix test classified them as shadows of
    ``messages_fts`` and skipped them entirely. Every literal copied into the
    trigram content table was therefore invisible to the scan and survived a
    "clean" report (fixed 2026-09-22, CRED-H6).
    """
    for root in tuple(roots) + tuple(missing):
        if name == root:
            continue
        if any(name == root + suffix for suffix in FTS_SHADOW_SUFFIXES):
            return True
    return False


def fts_content_table(ddl: str | None) -> str | None:
    """The ``content=`` table an external-content fts5 index reads through.

    Returns None for a content-owning index (no ``content=``): those own their
    text in a ``<root>_content`` shadow table, and their rows are maintained
    through the virtual table only.
    """
    m = re.search(r"\bcontent\s*=\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?",
                  ddl or "")
    return m.group(1) if m else None


def missing_fts_roots(cur) -> list[str]:
    """Virtual-table names whose shadow tables survive but whose DDL does not.

    ``sqlite3 .recover`` (the corruption-recovery path Hermes uses, which leaves
    a ``lost_and_found`` table behind) cannot recreate virtual tables. The DB
    keeps ``<root>_data/_idx/_docsize/_config`` and the triggers referencing
    ``<root>``, but the ``CREATE VIRTUAL TABLE`` row is gone - so every UPDATE of
    the indexed columns fails with "no such table: <root>". Detected from the
    shadow tables, which are the part that survives.
    """
    tables = {r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    declared = set(fts_roots(cur))
    return sorted({t[:-len("_data")] for t in tables
                   if t.endswith("_data") and t[:-len("_data")] not in declared})


def orphan_fts_triggers(cur, missing: list[str]) -> dict[str, str]:
    """{trigger_name: sql} for triggers that reference a missing fts root."""
    if not missing:
        return {}
    out: dict[str, str] = {}
    for name, sql in cur.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger'"):
        if not sql:
            continue
        if any(re.search(r"\b" + re.escape(m) + r"\b", sql) for m in missing):
            out[name] = sql
    return out


def purge_dead_fts_index(cur, missing: list[str], report: dict) -> None:
    """Empty the shadow index of a virtual table that no longer exists.

    The index is unreachable (nothing can query it without its declaration) but
    it still holds tokenised copies of the text we just redacted, which is
    exactly what a raw-byte credential scan finds. Dropping rows from an
    already-unreachable index loses no queryable data; a future repair that
    recreates the virtual table would repopulate it with a ``rebuild``.
    """
    report["dead_fts_purged"] = {}
    for root in missing:
        # `_content` is the fts5 shadow table that holds the *values* of a
        # content-owning index; `_data`/`_idx`/`_docsize` hold the tokenised
        # form. All three are unreachable once the declaration is gone, so all
        # three must go or the literal survives in the raw file bytes.
        for suffix in ("_content", "_data", "_idx", "_docsize"):
            tbl = root + suffix
            try:
                n = cur.execute(f'SELECT count(*) FROM "{tbl}"').fetchone()[0]
                cur.execute(f'DELETE FROM "{tbl}"')
                report["dead_fts_purged"][tbl] = n
            except sqlite3.Error as exc:
                report["errors"].append(f"purge {tbl}: {exc}")


def fts_is_content_owning(cur, root: str) -> bool:
    """True when the index owns its text (has a <root>_content shadow table)."""
    return cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (root + "_content",)).fetchone() is not None


def str_hits(value: str, rules: list[dict]) -> dict[str, int]:
    hits: dict[str, int] = {}
    for r in rules:
        n = value.count(r["literal"])
        if n:
            hits[r["id"]] = hits.get(r["id"], 0) + n
    return hits


def _record(report: dict, loc: str, hits: dict[str, int]) -> None:
    n = sum(hits.values())
    report["rows_with_hits"] += 1
    report["occurrences"] += n
    report["per_location"][loc] = report["per_location"].get(loc, 0) + n
    for rid, c in hits.items():
        report["per_rule"][rid] = report["per_rule"].get(rid, 0) + c


def scan_pass(path: str, rules: list[dict], apply_: bool, report: dict) -> None:
    conn = connect(path, apply_)
    try:
        cur = conn.cursor()
        # External-content fts indexes whose content table still holds a literal
        # are rebuilt at the END of this pass: the content table may be scanned
        # later in the same table loop (messages_fts_trigram reads
        # messages_fts_trigram_src), and a rebuild issued first would re-index
        # the text that is about to be redacted.
        pending_rebuilds: list[str] = []
        report["journal_mode"] = cur.execute("PRAGMA journal_mode").fetchone()[0]
        roots = fts_roots(cur)
        missing = missing_fts_roots(cur)
        report["fts_tables"] = sorted(roots)
        report["orphan_fts_roots"] = missing
        orphans = orphan_fts_triggers(cur, missing) if apply_ else {}
        report["orphan_fts_triggers"] = sorted(orphans)
        tables = [r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if orphans:
            # An orphaned fts trigger makes every UPDATE of the indexed columns
            # fail ("no such table: <root>"), which used to abort the whole pass
            # and roll the transaction back. Suspend them for the duration of
            # this transaction and recreate them verbatim afterwards.
            for name in orphans:
                try:
                    cur.execute(f'DROP TRIGGER "{name}"')
                except sqlite3.Error as exc:
                    report["errors"].append(f"drop trigger {name}: {exc}")
        for tbl in tables:
            if is_fts_shadow(tbl, roots, tuple(missing)):
                report["skipped_tables"].append(f"{tbl} (fts5 shadow - never written directly)")
                continue
            if tbl in roots:
                try:
                    scan_fts(cur, tbl, rules, apply_, report, pending_rebuilds)
                except sqlite3.Error as exc:
                    report["errors"].append(f"{tbl}: {exc}")
                continue
            if without_rowid(cur, tbl):
                report["skipped_tables"].append(f"{tbl} (WITHOUT ROWID)")
                continue
            # One broken table must never roll back the whole database pass.
            try:
                cols = text_columns(cur, tbl)
            except sqlite3.Error as exc:
                report["errors"].append(f"{tbl}: {exc}")
                continue
            for col in cols:
                try:
                    rows = cur.execute(
                        f'SELECT rowid, "{col}" FROM "{tbl}" WHERE "{col}" IS NOT NULL'
                    ).fetchall()
                except sqlite3.Error as exc:
                    report["errors"].append(f"{tbl}.{col}: {exc}")
                    continue
                for rowid, value in rows:
                    if not isinstance(value, str):
                        continue
                    hits = str_hits(value, rules)
                    if not hits:
                        continue
                    _record(report, f"{tbl}.{col}", hits)
                    if apply_:
                        new = value
                        for r in rules:
                            if r["literal"] in new:
                                new = new.replace(r["literal"], r["replacement"])
                        try:
                            cur.execute(f'UPDATE "{tbl}" SET "{col}"=? WHERE rowid=?',
                                        (new, rowid))
                        except sqlite3.Error as exc:
                            report["errors"].append(f"update {tbl}.{col}: {exc}")
        if apply_:
            # Decide the rebuilds from the CONTENT table, not from what the
            # virtual table returns. An external-content index reads through its
            # content table (messages -> messages_fts, messages_fts_trigram_src
            # -> messages_fts_trigram); whichever of the two is scanned first, by
            # the time the virtual table is read the other one may already be
            # scrubbed, so the index reads clean and would never be rebuilt -
            # leaving the pre-scrub token blobs recoverable from the segment
            # bytes. A rebuild is the only command that drops them.
            touched = {loc.split(".")[0] for loc in report["per_location"]}
            redacted = report["occurrences"] > 0
            for root, ddl in roots.items():
                ct = fts_content_table(ddl)
                # Rebuild when the index's own text was redacted, when the table
                # it reads through was redacted, or - for an external-content
                # index - whenever this pass redacted anything at all: the
                # content= target can be a VIEW over the redacted table (the real
                # fleet shape is messages_fts_trigram over the view
                # messages_fts_trigram_src), and a view is not scanned, so
                # `ct in touched` cannot see it and the stale token blobs would
                # survive a report that says post_scan_hits == 0.
                if (root in touched or (ct and (ct in touched or redacted))
                        or REBUILD_ALL_FTS[0]):
                    if root not in pending_rebuilds:
                        pending_rebuilds.append(root)
            rebuilt, deferred = [], []
            for root in pending_rebuilds:
                if report["open_by_process"] and not FTS_REBUILD_LIVE[0]:
                    # A rebuild rewrites the whole index: not a heavy write on a
                    # DB a live gateway/worker holds open unless explicitly asked
                    # (--fts-rebuild-live). Deferred and reported, so "no rebuild"
                    # is distinguishable from "clean".
                    deferred.append(root)
                    continue
                try:
                    cur.execute(f'INSERT INTO "{root}"("{root}") VALUES(\'rebuild\')')
                    rebuilt.append(root)
                except sqlite3.Error as exc:
                    report["errors"].append(f"fts rebuild {root}: {exc}")
            report["fts_rebuilt_in_pass"] = rebuilt
            report["fts_rebuild_deferred_open"] = deferred
            purge_dead_fts_index(cur, missing, report)
        report["orphan_fts_triggers_restored"] = []
        if orphans:
            for name, sql in orphans.items():
                try:
                    cur.execute(sql)
                    report["orphan_fts_triggers_restored"].append(name)
                except sqlite3.Error as exc:
                    report["errors"].append(f"restore trigger {name}: {exc}")
        if apply_:
            conn.commit()
    except sqlite3.Error as exc:
        report["errors"].append(f"scan failed: {exc}")
    finally:
        conn.close()


def scan_fts(cur, root: str, rules: list[dict], apply_: bool, report: dict,
             pending_rebuilds: list[str] | None = None) -> None:
    """Report (and, for content-owning indexes, fix) residue in an fts5 index."""
    if pending_rebuilds is None:
        pending_rebuilds = []
    owning = fts_is_content_owning(cur, root)
    report.setdefault("fts_mode", {})[root] = "content-owning" if owning else "external-content"
    cols = text_columns(cur, root)
    for col in cols:
        try:
            rows = cur.execute(
                f'SELECT rowid, "{col}" FROM "{root}" WHERE "{col}" IS NOT NULL'
            ).fetchall()
        except sqlite3.Error as exc:
            report["errors"].append(f"{root}.{col}: {exc}")
            continue
        for rowid, value in rows:
            if not isinstance(value, str):
                continue
            hits = str_hits(value, rules)
            if not hits:
                continue
            _record(report, f"{root}.{col}", hits)
            if not apply_:
                continue
            if not owning:
                # External-content index: it reads from the content table, so
                # the fix is the content-table UPDATE (done) + a rebuild below.
                report["fts_external_residue"] = report.get("fts_external_residue", 0) + 1
                continue
            new = value
            for r in rules:
                if r["literal"] in new:
                    new = new.replace(r["literal"], r["replacement"])
            try:
                cur.execute(f'UPDATE "{root}" SET "{col}"=? WHERE rowid=?', (new, rowid))
                report["fts_updated"] = report.get("fts_updated", 0) + 1
            except sqlite3.Error as exc:
                report["errors"].append(f"fts update {root}.{col}: {exc}")
    if apply_ and report.get("fts_external_residue"):
        # An external-content index reads its text from the content table, so the
        # fix is the content-table UPDATE (done above) plus a rebuild - deferred
        # to the end of the pass in case that content table is scanned later.
        if root not in pending_rebuilds:
            pending_rebuilds.append(root)
        report["fts_external_residue"] = 0


def fts_integrity(path: str) -> dict:
    """Run the documented fts5 integrity-check command on every index.

    Needs a writable connection (fts5 opens its shadow tables), but the command
    itself changes no data, so the transaction is rolled back.
    """
    out = {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=rw", uri=True, timeout=30)
        cur = conn.cursor()
        cur.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT[0]}")
        for root in fts_roots(cur):
            try:
                cur.execute(f'INSERT INTO "{root}"("{root}") VALUES(\'integrity-check\')')
                out[root] = "ok"
            except sqlite3.Error as exc:
                out[root] = f"FAILED: {exc}"
        conn.rollback()
        conn.close()
    except sqlite3.Error as exc:
        out["_connect"] = f"FAILED: {exc}"
    return out


def raw_byte_hits(path: str, rules: list[dict]) -> dict:
    """Occurrences of any literal in the raw DB file bytes (incl. -wal)."""
    total = 0
    per = {}
    for suffix in ("", "-wal"):
        p = path + suffix
        if not os.path.exists(p):
            continue
        with open(p, "rb") as fh:
            data = fh.read()
        h = literal_hits(data, rules)
        if h:
            for k, v in h.items():
                per[f"{suffix or 'main'}:{k}"] = v
            total += sum(h.values())
    return {"total": total, "per": per}


def scan_db(path: str, rules: list[dict], apply_: bool) -> dict:
    report: dict = {"db": path, "open_by_process": is_open(path),
                    "rows_with_hits": 0, "occurrences": 0, "per_rule": {},
                    "per_location": {}, "journal_mode": None, "size_mb": None,
                    "vacuumed": False, "wal_truncated": False,
                    "skipped_tables": [], "errors": [], "post_scan_hits": None,
                    "fts_integrity": None, "raw_before": None, "raw_after": None,
                    "orphan_fts_roots": None, "orphan_fts_triggers": None,
                    "dead_fts_purged": None, "orphan_fts_triggers_restored": None}
    report["fts_rebuilt_in_pass"] = None
    report["fts_rebuild_deferred_open"] = None
    if not os.path.exists(path):
        report["errors"].append("missing")
        return report
    report["size_mb"] = round(os.path.getsize(path) / (1024 * 1024), 1)
    if apply_:
        report["raw_before"] = raw_byte_hits(path, rules)
    scan_pass(path, rules, apply_, report)

    if apply_:
        post: dict = {"rows_with_hits": 0, "occurrences": 0, "per_rule": {},
                      "per_location": {}, "errors": [], "skipped_tables": [],
                      "fts_external_residue": 0, "fts_rebuilt_in_pass": None}
        scan_pass(path, rules, apply_=False, report=post)
        report["post_scan_hits"] = post["occurrences"]
        report["post_per_location"] = post["per_location"]
        report["fts_integrity"] = fts_integrity(path)
        # fts5 keeps the *old* token text in its segment blobs after a row is
        # rewritten, so the logical scrub alone leaves the literal recoverable
        # from the index bytes. The documented 'optimize' command merges the
        # segments and drops that residue. It is a heavy write, so it is only
        # run when no process has the DB open - never on the live gateway DB.
        roots_with_hits = sorted({loc.split(".")[0] for loc in report["per_location"]
                                  if loc.split(".")[0] in report["fts_tables"]})
        report["fts_roots_with_hits"] = roots_with_hits
        report["fts_optimized"] = []
        report["fts_rebuilt"] = []
        if roots_with_hits and not report["open_by_process"]:
            # 'optimize' merges segments (cheap-ish); 'rebuild' re-derives the
            # whole index from the content table and is the only command that
            # removes the old token blobs from the file. --fts-rebuild selects it.
            command = "rebuild" if FTS_REBUILD[0] else "optimize"
            try:
                conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT[0] / 1000)
                cur = conn.cursor()
                cur.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT[0]}")
                for root in roots_with_hits:
                    cur.execute(f'INSERT INTO "{root}"("{root}") VALUES(\'{command}\')')
                    if command == "rebuild":
                        report["fts_rebuilt"].append(root)
                    else:
                        report["fts_optimized"].append(root)
                conn.commit()
                conn.close()
            except sqlite3.Error as exc:
                report["errors"].append(f"fts {command}: {exc}")
        # Compaction: never on a DB a process still holds open.
        if not report["open_by_process"]:
            try:
                conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT[0] / 1000)
                cur = conn.cursor()
                cur.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT[0]}")
                if VACUUM_MODE[0] != "never" and (VACUUM_MODE[0] == "always"
                                                  or report["size_mb"] <= VACUUM_MAX_MB[0]):
                    cur.execute("VACUUM")
                    report["vacuumed"] = True
                if (report["journal_mode"] or "").lower() == "wal":
                    cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    report["wal_truncated"] = True
                conn.close()
            except sqlite3.Error as exc:
                report["errors"].append(f"vacuum/checkpoint: {exc}")
        report["raw_after"] = raw_byte_hits(path, rules)
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="state_db_cred_scan.py")
    p.add_argument("--rules", default=None,
                   help="credential rule file (default $HERMES_CRED_RULES or "
                        "~/secrets/cred-scan-rules.json)")
    p.add_argument("--db", action="append", default=[],
                   help="explicit DB path/glob (repeatable); default: all profile DBs")
    p.add_argument("--apply", action="store_true", help="scrub in place")
    p.add_argument("--vacuum", choices=["auto", "never", "always"], default="auto")
    p.add_argument("--fts-rebuild", action="store_true",
                   help="rebuild (not merge) fts indexes that held a literal, so the "
                        "old tokens leave the file bytes; skipped while a process "
                        "holds the DB open")
    p.add_argument("--fts-rebuild-live", action="store_true",
                   help="with --fts-rebuild, ALSO rebuild the fts indexes of a DB a "
                        "process holds open (the live-held gateway/worker DBs), where "
                        "the residue class is the fts5 segment blobs. Still never "
                        "VACUUMs a live DB; use on one DB at a time.")
    p.add_argument("--rebuild-all-fts", action="store_true",
                   help="with --apply, rebuild EVERY fts5 index of each DB being "
                        "scrubbed, regardless of what this pass found. Use to clear "
                        "index-blob residue left by an earlier run (or a recovered "
                        "DB) where the logical scan is already clean. Still never "
                        "VACUUMs a DB a process holds open.")
    p.add_argument("--vacuum-max-mb", type=int, default=200)
    p.add_argument("--busy-timeout", type=int, default=60000,
                   help="PRAGMA busy_timeout in ms for every connection "
                        "(default 60000: the DBs may be held open by a running "
                        "gateway or worker, so a scan must back off, not abort)")
    p.add_argument("--include-all-scopes", action="store_true",
                   help="also scan literals whose rule is scoped to the publish "
                        "path (db_scan=false); the default skips them and prints "
                        "the skipped ids")
    p.add_argument("--json", default=None, help="write the report as JSON to this path")
    args = p.parse_args(argv)

    all_rules = load_credential_rules(args.rules)
    if not all_rules:
        print("ERROR: no credential rules loaded - refusing to run a scan that "
              "cannot see the literals.", file=sys.stderr)
        return 2
    # Rule scoping (CRED-H6 DoD item 5): a documentation / e2e fixture that is
    # published on purpose stays in the rule set for the publish + mirror paths
    # but is out of scope for a state-db scrub - redacting it would only destroy
    # transcript fidelity and keep flagging a repo's own fixtures forever.
    publish_only = sorted(r["id"] for r in all_rules
                          if not r.get("db_scan", True))
    rules = ([r for r in all_rules if r.get("db_scan", True)]
             if not args.include_all_scopes else list(all_rules))
    if not rules:
        print("ERROR: every rule is out of state-db scope - refusing to run a "
              "scan with an empty literal set.", file=sys.stderr)
        return 2
    VACUUM_MODE[0] = args.vacuum
    VACUUM_MAX_MB[0] = args.vacuum_max_mb
    FTS_REBUILD[0] = args.fts_rebuild
    FTS_REBUILD_LIVE[0] = args.fts_rebuild_live
    REBUILD_ALL_FTS[0] = args.rebuild_all_fts
    BUSY_TIMEOUT[0] = args.busy_timeout

    dbs: list[str] = []
    for pat in (args.db or DEFAULT_GLOBS):
        found = expand(pat)
        if not found and not any(ch in pat for ch in "*?["):
            print(f"WARNING: no DB matched {pat}", file=sys.stderr)
        dbs.extend(found)
    dbs = sorted(set(dbs))

    print(f"# state_db_cred_scan: {len(dbs)} db(s), rules={len(rules)} "
          f"(of {len(all_rules)}; publish-only skipped={len(publish_only)}), "
          f"apply={args.apply}, vacuum={args.vacuum}, "
          f"busy_timeout={BUSY_TIMEOUT[0]}, fts_rebuild={FTS_REBUILD[0]}, "
          f"fts_rebuild_live={FTS_REBUILD_LIVE[0]}")
    if publish_only:
        print(f"# rules skipped as publish-only (db_scan=false): {publish_only}")
    reports = []
    total_rows = total_occ = 0
    for db in dbs:
        r = scan_db(db, rules, apply_=args.apply)
        reports.append(r)
        total_rows += r["rows_with_hits"]
        total_occ += r["occurrences"]
        flag = "LIVE" if r["open_by_process"] else "    "
        raw = ""
        if args.apply:
            raw = (f" raw_before={r['raw_before']['total']}"
                   f" raw_after={r['raw_after']['total']}")
        print(f"{flag} {db}: rows={r['rows_with_hits']} occ={r['occurrences']} "
              f"journal={r['journal_mode']} vacuumed={r['vacuumed']} "
              f"wal_truncated={r['wal_truncated']} "
              f"post_scan_hits={r['post_scan_hits']}{raw} rules={r['per_rule']}")
        if r["orphan_fts_roots"]:
            print(f"       orphan_fts_roots={r['orphan_fts_roots']} "
                  f"triggers_suspended={r['orphan_fts_triggers']} "
                  f"triggers_restored={r['orphan_fts_triggers_restored']} "
                  f"dead_index_purged={r['dead_fts_purged']}")
        if r["fts_integrity"]:
            print(f"       fts_integrity={r['fts_integrity']}")
        if r.get("post_per_location"):
            print(f"       post_residue={r['post_per_location']}")
        if r.get("fts_rebuilt_in_pass"):
            print(f"       fts_rebuilt_in_pass={r['fts_rebuilt_in_pass']}")
        if r.get("fts_rebuild_deferred_open"):
            print(f"       fts_rebuild_deferred_open={r['fts_rebuild_deferred_open']} "
                  f"(heavy index write skipped while a process holds the DB open)")
        for e in r["errors"]:
            print(f"       ERROR {e}")
    print(f"# TOTAL rows_with_hits={total_rows} occurrences={total_occ} over {len(dbs)} db(s)")

    if args.json:
        Path(args.json).write_text(json.dumps(
            {"apply": args.apply, "rules": len(rules), "vacuum": args.vacuum,
             "rules_total": len(all_rules),
             "rules_publish_only_skipped": publish_only,
             "busy_timeout": BUSY_TIMEOUT[0],
             "fts_rebuild": FTS_REBUILD[0],
             "fts_rebuild_live": FTS_REBUILD_LIVE[0],
             "total_rows_with_hits": total_rows, "total_occurrences": total_occ,
             "dbs": reports}, indent=1), encoding="utf-8")
        print(f"# report written to {args.json}")

    if args.apply:
        bad = [r["db"] for r in reports if r["post_scan_hits"]]
        if bad:
            print(f"# FAIL: post-scan hits remain in {bad}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
