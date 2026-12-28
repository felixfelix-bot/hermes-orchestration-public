#!/usr/bin/env python3
"""legacy_verification.py — non-blocking audit of grandfathered cards (D-132 12.5).

Grandfathering (enforce_since_ts) exempts pre-activation `done` cards from every
gate. That is deliberate, but it must not *hide* missing evidence. This report
surfaces it without blocking anything:

  * counts grandfathered cards,
  * how many would fail the non-CI gates (tests/review/push) if judged today,
  * how many carry a `ci_evidence` line.

Always exits 0 (advisory). Usage:
  legacy_verification.py [--json] [--limit N]
"""
from __future__ import annotations

import argparse
import copy
import glob
import json
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _cand in (HERE,
              Path(os.path.expanduser("~/.hermes/bot/governance")),
              Path(os.path.expanduser("~/.hermes/scripts"))):
    if (_cand / "gate_engine.py").exists():
        sys.path.insert(0, str(_cand))
        break
import gate_engine as ge  # type: ignore


def _gates_for_audit() -> dict:
    """Gate spec with the cutoff disabled and CI not required (no network)."""
    g = copy.deepcopy(ge.load_gates())
    g["enforce_since_ts"] = 0
    try:
        req = g["tiers"]["code"]["require"]
        g["tiers"]["code"]["require"] = [x for x in req if x != "ci_evidence"]
    except (KeyError, TypeError):
        pass
    return g


def audit(limit: int = 0) -> dict:
    g = _gates_for_audit()
    since = ge.enforce_since_ts(ge.load_gates())
    total = grand = would_fail = have_ci = 0
    missing = Counter()
    worst = []
    for db in sorted(glob.glob(str(ge.BOARDS / "*" / "kanban.db"))):
        board = Path(db).parent.name
        conn = sqlite3.connect(db)
        try:
            try:
                rows = conn.execute(
                    "select id, completed_at, created_at from tasks where status='done'"
                ).fetchall()
            except sqlite3.OperationalError:
                continue
            for tid, ca, cr in rows:
                total += 1
                eff = ge._to_epoch(ca) or ge._to_epoch(cr)
                if not (since and eff and eff < since):
                    continue
                grand += 1
                r = ge.evaluate_task(board, tid, g)
                if r.get("verdict") in ("block", "warn"):
                    would_fail += 1
                    for m in r.get("missing", []):
                        missing[m] += 1
                    if limit and len(worst) < limit:
                        worst.append({"board": board, "id": tid,
                                      "missing": r.get("missing", [])})
                ev = ge.parse_ci_evidence(ge.evidence_text(
                    conn, tid, conn.execute(
                        "select coalesce(result,'') from tasks where id=?",
                        (tid,)).fetchone()[0] or ""))
                if ev:
                    have_ci += 1
        finally:
            conn.close()
    return {"enforce_since_ts": since, "done": total, "grandfathered": grand,
            "would_fail_non_ci": would_fail, "have_ci_evidence": have_ci,
            "missing": dict(missing.most_common()), "samples": worst}


def main(argv) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)
    r = audit(args.limit)
    if args.json:
        print(json.dumps(r, indent=1))
        return 0
    print(f"Legacy verification (grandfather cutoff={r['enforce_since_ts']})")
    print(f"  done cards: {r['done']} | grandfathered: {r['grandfathered']}")
    print(f"  would fail non-CI gates if judged today: {r['would_fail_non_ci']}")
    print(f"  carry a ci_evidence line: {r['have_ci_evidence']}")
    if r["missing"]:
        print("  missing (advisory): " + ", ".join(
            f"{k}={v}" for k, v in r["missing"].items()))
    for s in r["samples"]:
        print(f"    - {s['board']}/{s['id']}: {', '.join(s['missing'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
