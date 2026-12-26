#!/usr/bin/env python3
"""breview_evidence_apply.py — re-assert ACCURATE `consolidated:` evidence on the
`B_review` cards whose PR is verifiably MERGED.

The 26 merged-PR B_review cards are blocked partly on `consolidated` even though
their work landed. Posting `consolidated: pr <url> — MERGED <sha>` is honest (the
PR IS merged, per live GitHub) and is the exact recovery `fleet-gate-unblock-drift.md`
prescribes — unlike fabricating a review or CI line, which this tool never does.

It clears only gates that are genuinely satisfiable from the merge fact; review
gates (`cold_cross_family_review`, `review_published`, `review_artifact`) are
left to a real reviewer. Dry-run prints the exact comment; `--apply` posts it.

Usage:
  breview_evidence_apply.py [--board B ...] [--apply] [--artifact PATH] [--json]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "governance"))
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore
import waiver_candidates as wc  # type: ignore

REPO = HERE.parents[1]
RE_PR = re.compile(r"https?://github\.com/[^\s)\]\"']+/pull/\d+")


def evidence_comment(url, merge_sha, merge_date=None):
    """The accurate evidence line for a merged PR (nothing fabricated)."""
    line = f"consolidated: pr {url} — MERGED {merge_sha}"
    if merge_date:
        line += f" ({merge_date})"
    return line


def gh_state(url):
    """(state, merge_sha, merge_date) from `gh pr view`; ('?', None, None) on error."""
    try:
        r = subprocess.run(["gh", "pr", "view", url, "--json",
                            "state,mergedAt,mergeCommit"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return "?", None, None
        d = json.loads(r.stdout)
        mc = d.get("mergeCommit") or {}
        return d.get("state"), (mc.get("oid") if isinstance(mc, dict) else None), \
            d.get("mergedAt")
    except Exception:  # noqa: BLE001
        return "?", None, None


def _evidence(board, tid):
    db = ge.BOARDS / board / "kanban.db"
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = c.execute("select coalesce(result,'') from tasks where id=?",
                            (tid,)).fetchone()
            return ge.evidence_text(c, tid, row[0] if row else "")
        finally:
            c.close()
    except sqlite3.Error:
        return ""


def plan(rows, evidence_fn=None, gh_fn=None):
    evidence_fn = evidence_fn or _evidence
    gh_fn = gh_fn or gh_state
    items = []
    for r in rows:
        if r.get("bucket") != "B_review":
            continue
        text = evidence_fn(r["board"], r["id"])
        urls = list(dict.fromkeys(RE_PR.findall(text or "")))
        if not urls:
            continue
        state, sha, date = gh_fn(urls[0])
        if state == "MERGED" and sha:
            items.append({"board": r["board"], "id": r["id"], "url": urls[0],
                          "merge_sha": sha,
                          "comment": evidence_comment(urls[0], sha, date)})
    return items


def _comment(board, tid, text):
    try:
        r = subprocess.run([os.environ.get("HERMES_BIN") or "hermes", "kanban",
                            "--board", board, "comment", tid, text],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0, (r.stdout + r.stderr).strip()[:120]
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:120]


def apply(items, apply=False, comment_fn=None):
    comment_fn = comment_fn or _comment
    out = []
    for it in items:
        if not apply:
            out.append(dict(it, applied=False))
            continue
        ok, msg = comment_fn(it["board"], it["id"], it["comment"])
        out.append(dict(it, applied=ok, result=msg))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--artifact")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rows = wc.analyze(args.boards, ge.load_gates())
    items = plan(rows)
    res = apply(items, apply=args.apply)
    result = {"generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                  timespec="seconds"), "merged_candidates": len(items),
              "apply": args.apply, "rows": res}
    if args.json:
        print(json.dumps(result, indent=1))
    else:
        mode = "APPLIED" if args.apply else "DRY-RUN"
        print(f"[breview-apply] {mode} merged candidates={len(items)}")
        for r in res:
            print(f"  {r['board']}/{r['id']}  {r['comment']}")
    art = (Path(args.artifact) if args.artifact else
           REPO / "state" / "reports" /
           f"breview-evidence-apply-{_dt.date.today().isoformat()}.json")
    try:
        art.parent.mkdir(parents=True, exist_ok=True)
        art.write_text(json.dumps(result, indent=1))
        print(f"[breview-apply] wrote {art}")
    except OSError as e:
        print(f"[breview-apply] artifact write skipped: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
