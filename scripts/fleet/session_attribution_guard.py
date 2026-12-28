#!/usr/bin/env python3
"""session_attribution_guard.py — fail-closed share guard for api_calls.session_id.

WHY THIS EXISTS (2026-10-13)
----------------------------
The consult of 2026-10-09 verified that the hub `api_calls` table held 533,430
rows, of which 267,293 (~50%) had `session_id IS NULL`. Unattributed rows are
invisible to per-session accounting and force the Kalman endpoint models to be
derived on incomplete data, so the operator requirement ("a common proxy so the
Kalman filters record usage correctly and model the endpoints correctly") was
not met.

The router now guarantees a value (see zai_proxy._resolve_session_id): when the
client sends no `X-Hermes-Session` header it stamps a deterministic
`auto:`-namespaced best-effort bucket. That removes the literal NULL, but it is
NOT the same as true per-session attribution, so this guard counts BOTH as
unattributed and never reports a vacuous green:

    unattributed = session_id IS NULL OR session_id LIKE 'auto:%'

It is deliberately a *share ratchet*: it fails when the unattributed share of a
recent window exceeds `--threshold`. The NULL share and the synthetic
(best-effort) share are reported separately so the operator can see how much of
the gap is a live writer regression (NULL) versus clients still not sending the
header (synthetic).

Verdicts / exit codes
---------------------
  0  ok         unattributed share <= threshold, window non-empty
  2  void       window has zero rows — cannot measure; NOT green (fail closed)
  3  fail       unattributed share > threshold, or the DB is unreadable

Usage
-----
    python3 session_attribution_guard.py                       # last 1h, 10%
    python3 session_attribution_guard.py --window-hours 24 --threshold 0.05
    python3 session_attribution_guard.py --json --quiet
    python3 session_attribution_guard.py --allow-empty         # void -> ok
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time

DEFAULT_DB = os.path.expanduser("~/.hermes/bot/zai_usage.db")

# The reserved prefix stamped by zai_proxy._resolve_session_id for requests that
# carried no X-Hermes-Session header. Keep in sync with
# zai_proxy.ATTRIB_SYNTHETIC_PREFIX.
SYNTHETIC_PREFIX = "auto:"

OK, VOID, FAIL = "ok", "void", "fail"


def evaluate(db: str, *, window_hours: float = 1.0, threshold: float = 0.10,
             now: float | None = None, allow_empty: bool = False) -> dict:
    """Measure the unattributed share of a recent window. Never raises.

    Returns a dict: status (ok|void|fail), total, null/true/synthetic/
    unattributed counts and shares, threshold, window bounds. A DB error
    degrades to status=fail with ``error`` set (fail closed, never green).
    """
    if now is None:
        now = time.time()
    since = now - window_hours * 3600.0
    rep: dict = {
        "status": OK,
        "db": db,
        "window_hours": window_hours,
        "since": since,
        "until": now,
        "threshold": threshold,
        "total": 0,
        "null": 0,
        "synthetic": 0,
        "true": 0,
        "null_share": 0.0,
        "synthetic_share": 0.0,
        "true_share": 0.0,
        "unattributed_share": 0.0,
        "error": None,
    }
    if not os.path.exists(db):
        rep.update(status=FAIL, error="db_missing")
        return rep
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            cur = con.execute(
                "SELECT COUNT(*), "
                "SUM(CASE WHEN session_id IS NULL THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN session_id LIKE ? THEN 1 ELSE 0 END) "
                "FROM api_calls WHERE ts >= ?",
                (f"{SYNTHETIC_PREFIX}%", since))
            row = cur.fetchone()
        finally:
            con.close()
    except Exception as exc:  # unreadable/corrupt/missing table -> fail closed
        rep.update(status=FAIL, error=f"db_unreadable: {exc}")
        return rep

    total = int(row[0] or 0)
    null_n = int(row[1] or 0)
    synth_n = int(row[2] or 0)
    rep["total"] = total
    rep["null"] = null_n
    rep["synthetic"] = synth_n
    rep["true"] = max(total - null_n - synth_n, 0)

    if total == 0:
        rep["status"] = OK if allow_empty else VOID
        return rep

    rep["null_share"] = null_n / total
    rep["synthetic_share"] = synth_n / total
    rep["true_share"] = rep["true"] / total
    rep["unattributed_share"] = (null_n + synth_n) / total
    rep["status"] = FAIL if rep["unattributed_share"] > threshold else OK
    return rep


def _fmt(report: dict) -> str:
    if report["status"] == FAIL and report.get("error"):
        return f"FAIL  session-attribution guard: {report['error']} ({report['db']})"
    if report["status"] == VOID:
        return (f"VOID  session-attribution guard: no api_calls rows in the last "
                f"{report['window_hours']}h ({report['db']}) — cannot measure")
    tag = "FAIL" if report["status"] == FAIL else "OK"
    return (
        f"{tag}  session-attribution guard: unattributed "
        f"{report['unattributed_share']*100:.1f}% "
        f"(null {report['null_share']*100:.1f}%, "
        f"synthetic {report['synthetic_share']*100:.1f}%) "
        f"of {report['total']} calls in {report['window_hours']}h "
        f"vs threshold {report['threshold']*100:.1f}%")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--window-hours", type=float, default=1.0)
    ap.add_argument("--threshold", type=float, default=0.10,
                    help="max unattributed share (null OR synthetic); default 0.10")
    ap.add_argument("--now", type=float, default=None,
                    help="override clock (testing)")
    ap.add_argument("--allow-empty", action="store_true",
                    help="treat an empty window as ok instead of void")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    rep = evaluate(args.db, window_hours=args.window_hours,
                   threshold=args.threshold, now=args.now,
                   allow_empty=args.allow_empty)
    if args.json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    elif not args.quiet:
        print(_fmt(rep))
    else:
        # quiet still surfaces failures on stdout, never swallowed
        if rep["status"] != OK:
            print(_fmt(rep))
    return {OK: 0, VOID: 2, FAIL: 3}[rep["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
