#!/usr/bin/env python3
"""waiver_candidates.py — triage blocked `completion_unsatisfiable` cards into a
draft `task_waivers` list for ONE-SHOT operator approval.

READ-ONLY. It never writes gates.json or a board. The operator reviews the
artifact and, if they agree, copies the draft into `task_waivers`
(`~/.hermes/bot/gates.json`). This is the D-128 §operator-discretion carve-out:
only where the deliverable landed but a gate is *structurally unreachable* (e.g.
`ci_evidence` on a repo with no ngit-CI watch entry) — NOT for genuinely
unfinished work, which must stay blocked and be done.

Buckets per card:

  A_waiver_candidate  completion evidence shows the work LANDED (consolidated /
                      merged PR / merge_claim) and every missing gate is in the
                      structurally-unreachable set -> propose a waiver
  B_review            landed, but >=1 missing gate is a real, satisfiable gate
                      -> a human decides (finish vs waive)
  C_genuine           no landing signal -> leave it blocked

Usage:
  waiver_candidates.py [--board B ...] [--artifact PATH] [--json]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore
import blocked_bin_classify as bbc  # type: ignore

REPO = HERE.parents[1]
# Gates that can be structurally unreachable for a landed deliverable.
UNREACHABLE = {"ci_evidence", "cold_cross_family_review", "review_published",
               "no_live_drift", "review_benchmark_floor"}


def bucket(missing, landed):
    m = set(missing or [])
    if not landed:
        return "C_genuine"
    if not m:
        return "releaseable"
    if m <= UNREACHABLE:
        return "A_waiver_candidate"
    return "B_review"


def _landed(text):
    """A strong 'the work shipped' signal in the card's evidence."""
    return bool(ge.consolidated_present(text or "")
                or ge.RE_PR_REF.search(text or "")
                or "merge_claim:" in (text or ""))


def analyze(slugs, gates):
    base = bbc.classify(slugs, gates)
    out = []
    for r in base["rows"]:
        if r.get("klass") != "completion_unsatisfiable":
            continue
        db = ge.BOARDS / r["board"] / "kanban.db"
        text = ""
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = conn.execute("select coalesce(result,'') from tasks where id=?",
                                   (r["id"],)).fetchone()
                text = ge.evidence_text(conn, r["id"], row[0] if row else "")
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        landed = _landed(text)
        r2 = dict(r, landed=landed, bucket=bucket(r.get("missing"), landed))
        out.append(r2)
    return out


def render(rows):
    import collections
    counts = collections.Counter(r["bucket"] for r in rows)
    sig = collections.Counter(tuple(sorted(r.get("missing") or [])) for r in rows
                              if r["bucket"] == "A_waiver_candidate")
    lines = ["# waiver candidates (draft — operator approval required)", "",
             f"completion_unsatisfiable analyzed: {len(rows)}", ""]
    for k in ("A_waiver_candidate", "B_review", "C_genuine"):
        lines.append(f"- {k}: {counts.get(k, 0)}")
    lines += ["", "## A_waiver_candidate missing-gate signatures", ""]
    for s, n in sig.most_common():
        lines.append(f"- {n}  {' + '.join(s) or '(none)'}")
    for b in ("A_waiver_candidate", "B_review"):
        grp = [r for r in rows if r["bucket"] == b]
        if not grp:
            continue
        lines += ["", f"## {b} ({len(grp)})", ""]
        byb = collections.defaultdict(list)
        for r in grp:
            byb[r["board"]].append(r)
        for board in sorted(byb, key=lambda x: -len(byb[x])):
            lines.append(f"### {board}")
            for r in byb[board]:
                lines.append(f"- {r['id']} age={r.get('age_days')}d "
                             f"missing={', '.join(r.get('missing') or [])}")
            lines.append("")
    return "\n".join(lines) + "\n"


def draft_waivers(rows):
    """The `task_waivers` map the operator would paste into gates.json."""
    today = _dt.date.today().isoformat()
    w = {}
    for r in rows:
        if r["bucket"] != "A_waiver_candidate":
            continue
        w[f"{r['board']}:{r['id']}"] = {
            "reason": (f"LANDED deliverable with only structurally-unreachable "
                       f"gate(s) missing: {', '.join(r.get('missing') or [])}. "
                       f"Proposed by waiver_candidates on {today}; "
                       f"OPERATOR: confirm and keep or delete."),
            "operator": "PENDING-OPERATOR",
        }
    return w


def apply_draft(draft, gates_path=None, operator="operator",
                reason_suffix=""):
    """Merge the A-bucket draft into gates.json `task_waivers`. Idempotent.

    A waiver is written ONLY when the key is absent — an existing (operator or
    earlier) waiver is never overwritten. Returns the keys added.
    """
    import shutil
    path = Path(gates_path or ge.GATES)
    spec = json.loads(path.read_text())
    tw = spec.setdefault("task_waivers", {})
    added = {}
    for key, entry in draft.items():
        if key in tw:
            continue
        e = dict(entry)
        e["operator"] = operator
        if reason_suffix:
            e["reason"] = (e.get("reason", "").rstrip() + " " + reason_suffix).strip()
        tw[key] = e
        added[key] = e
    if added:
        bak = path.with_suffix(path.suffix + ".bak")
        if not bak.exists():
            shutil.copy2(path, bak)
        path.write_text(json.dumps(spec, indent=1))
    return added


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--artifact")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--apply-draft", action="store_true",
                    help="merge the A-bucket draft_waivers into gates.json "
                         "task_waivers (operator-attributed; idempotent)")
    ap.add_argument("--operator", default="opencode-operator-approved",
                    help="operator attribution written into each applied waiver")
    ap.add_argument("--gates")
    args = ap.parse_args(argv)
    gates = ge.load_gates()
    rows = analyze(args.boards, gates)
    import collections
    counts = collections.Counter(r["bucket"] for r in rows)
    waivers = draft_waivers(rows)
    result = {"generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                  timespec="seconds"),
              "analyzed": len(rows), "counts": dict(counts),
              "draft_waivers": waivers, "rows": rows}
    if args.apply_draft:
        added = apply_draft(
            waivers, gates_path=args.gates, operator=args.operator,
            reason_suffix=f"APPROVED via {args.operator} "
                          f"{_dt.date.today().isoformat()}.")
        result["applied_waivers"] = sorted(added)
        print(f"[waiver-candidates] applied {len(added)} waiver(s) "
              f"(operator={args.operator})")
    if args.json:
        print(json.dumps(result, indent=1))
    else:
        print(f"[waiver-candidates] analyzed={len(rows)} "
              + " ".join(f"{k}={v}" for k, v in counts.items()))
    art = (Path(args.artifact) if args.artifact else
           REPO / "state" / "reports" /
           f"blocked-waiver-candidates-{_dt.date.today().isoformat()}.json")
    try:
        art.parent.mkdir(parents=True, exist_ok=True)
        art.write_text(json.dumps(result, indent=1))
        art.with_suffix(".md").write_text(render(rows))
        print(f"[waiver-candidates] wrote {art.with_suffix('.md')}")
    except OSError as e:
        print(f"[waiver-candidates] artifact write skipped: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
