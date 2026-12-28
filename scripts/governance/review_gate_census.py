#!/usr/bin/env python3
"""Blast-radius census for the review-gate hardening (t_daf12443).

Two code-tier gates were credited by a MENTION instead of an assertion:

  `review_published`  reduced to `bool(RE_GH_PR_URL.search(blob))` over
                      result + comments + attachments + `~/reports/reviews`, so
                      merely LINKING the PR credited "the review was published".
                      Live proof: hermes-for-friends:t_d94839f1 reported
                      `review_published` = True although no review was ever
                      posted — the credit came from a comment citing
                      `…/hermes-orchestration/pull/134` as the MERGE record.
  `review_artifact`   credited ANY `.md`/`.txt`/`.json` >= 100 bytes in the
                      attachment dir, ANY `~/reports/reviews/*<task>*` file, or a
                      bare `FULL_REVIEW:` mention anywhere in the prose (defect 3:
                      t_d94839f1 comment 199 credited it *while describing that
                      the gate is weak*, with an empty attachment dir).

This script re-checks every card on every board with the hardened engine and
frozen copies of the two old rules side by side:

  credited_old     the pre-t_daf12443 rule matched
  credited_new     gate_engine.<gate>() (hardened) is True
  flip             credited_old and not credited_new -> must be a mention

It is READ-ONLY (SQLite opened with mode=ro, nothing on a board is touched) and
idempotent. Run it after any change to review_published_present() /
review_artifact_present():

  python3 scripts/governance/review_gate_census.py --json ~/reports/review_census.json

Every flip is printed with the offending line/file and the rule that rejected it,
so the reviewer can confirm that a flip is a mention (a PR reference, a merge
record, a build log, a census JSON, a marker named in prose) and not a review.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_engine as ge  # type: ignore  # noqa: E402

BOARD_ROOT = Path(os.path.expanduser("~/.hermes/kanban/boards"))
REVIEWS_DIR = Path(os.path.expanduser("~/reports/reviews"))

# Frozen copy of the rule replaced by t_daf12443 — the "before" side of the
# census. Do NOT widen it; it exists to measure what the loose rule credited.
OLD_RE_GH_PR_URL = re.compile(
    r"github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/\d+(?:#[\w-]+)?", re.I)


def boards() -> list[Path]:
    out = [p for p in sorted(BOARD_ROOT.glob("*/kanban.db"))]
    d = Path(os.path.expanduser("~/.hermes/kanban.db"))
    if d.is_file():
        out.append(d)
    return out


def _review_blob(board: str, task_id: str, text: str) -> str:
    """The blob the OLD review_published rule searched (attachments + reviews)."""
    blob = text or ""
    adir = BOARD_ROOT / board / "attachments" / task_id
    if adir.is_dir():
        for f in sorted(adir.iterdir()):
            if f.is_file() and f.suffix.lower() in (".md", ".txt", ".json"):
                try:
                    blob += "\n" + f.read_text(errors="replace")
                except OSError:
                    continue
    try:
        for f in (list(REVIEWS_DIR.glob(f"{board}-{task_id}*"))
                  + list(REVIEWS_DIR.glob(f"*{task_id}*"))):
            try:
                blob += "\n" + f.read_text(errors="replace")
            except OSError:
                continue
    except OSError:
        pass
    return blob


def old_review_published(board: str, task_id: str, text: str) -> bool:
    return bool(OLD_RE_GH_PR_URL.search(_review_blob(board, task_id, text)))


def old_review_artifact(board: str, task_id: str, text: str) -> bool:
    adir = BOARD_ROOT / board / "attachments" / task_id
    if adir.is_dir():
        try:
            for f in adir.iterdir():
                if f.is_file() and f.suffix.lower() in (".md", ".txt", ".json"):
                    if f.stat().st_size >= 100:
                        return True
        except OSError:
            pass
    if (list(REVIEWS_DIR.glob(f"{board}-{task_id}*"))
            or list(REVIEWS_DIR.glob(f"*{task_id}*"))):
        return True
    return bool(ge.RE_FULL_REVIEW.search(text or ""))


def _rp_line_reason(line: str) -> str:
    """Why the hardened rule refuses an OLD-credited line (human-readable)."""
    if ge.RE_GH_REVIEW_URL.search(line):
        return "illustrative-anchor"
    if ge.RE_REVIEW_PUBLISHED_KEY.search(line):
        return "assertion-not-line-initial/placeholder"
    return "bare-pr-link"


def _artifact_reason(board: str, task_id: str, text: str) -> list[dict]:
    """What the OLD review_artifact rule credited here, and why it no longer does."""
    out: list[dict] = []
    adir = BOARD_ROOT / board / "attachments" / task_id
    if adir.is_dir():
        for f in sorted(adir.iterdir()):
            if not (f.is_file() and f.suffix.lower() in (".md", ".txt", ".json")):
                continue
            try:
                size = f.stat().st_size
            except OSError:
                continue
            if size < 100:
                continue
            try:
                body = f.read_text(errors="replace")
            except OSError:
                body = ""
            if not ge._review_artifact_file(f.name, body):
                out.append({"kind": "attachment", "name": f.name, "size": size,
                            "reason": "not-a-review-file",
                            "verdict": bool(ge.RE_REVIEW_VERDICT.search(body)),
                            "identity": bool(ge.RE_REVIEWER_MODEL.search(body)
                                             or ge.RE_FULL_REVIEW.search(body))})
    for f in (list(REVIEWS_DIR.glob(f"{board}-{task_id}*"))
              + list(REVIEWS_DIR.glob(f"*{task_id}*"))):
        if f.is_file():
            out.append({"kind": "reviews-dir", "name": f.name, "reason": "credited"})
    for line in (text or "").splitlines():
        if not ge.RE_FULL_REVIEW.search(line):
            continue
        ok = any(str(p) in line for p in ge._review_marker_paths(text or ""))
        out.append({"kind": "marker", "line": line.strip()[:200],
                    "reason": "asserted" if ok else "mention-or-missing-file"})
    return out[:4]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop after N boards (debugging)")
    a = ap.parse_args(argv)

    gates = ge.load_gates()
    n_boards = n_tasks = 0
    summary = {"rp_old": 0, "rp_new": 0, "ra_old": 0, "ra_new": 0}
    rp_flips: list[dict] = []
    ra_flips: list[dict] = []
    for db in boards():
        if a.limit and n_boards >= a.limit:
            break
        board = db.parent.name if db.name == "kanban.db" else "default"
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            continue
        try:
            n_boards += 1
            try:
                rows = list(conn.execute("select id, title, result from tasks"))
            except sqlite3.Error:
                continue
            for tid, title, result in rows:
                n_tasks += 1
                text = ge.evidence_text(conn, tid, result)
                if not text:
                    continue
                try:
                    tier = ge.classify_tier(board, ge.board_tags(conn, tid), gates)
                except Exception:
                    tier = gates.get("default_tier", "code")
                if tier != "code":
                    continue
                o_rp = old_review_published(board, tid, text)
                n_rp = ge.review_published_present(board, tid, text)
                o_ra = old_review_artifact(board, tid, text)
                n_ra = ge.review_artifact_present(board, tid, text)
                summary["rp_old"] += 1 if o_rp else 0
                summary["rp_new"] += 1 if n_rp else 0
                summary["ra_old"] += 1 if o_ra else 0
                summary["ra_new"] += 1 if n_ra else 0
                if o_rp and not n_rp:
                    lines = [ln.strip()[:180] for ln in text.splitlines()
                             if OLD_RE_GH_PR_URL.search(ln)][:3]
                    rp_flips.append({
                        "board": board, "id": tid, "title": (title or "")[:80],
                        "tier": tier,
                        "reason": _rp_line_reason(lines[0]) if lines else "no-url",
                        "lines": lines})
                if o_ra and not n_ra:
                    ra_flips.append({
                        "board": board, "id": tid, "title": (title or "")[:80],
                        "tier": tier,
                        "evidence": _artifact_reason(board, tid, text)})
        finally:
            conn.close()

    res = {"boards_scanned": n_boards, "code_tier_tasks": n_tasks,
           "review_published": {"credited_old": summary["rp_old"],
                                "credited_new": summary["rp_new"],
                                "flips": len(rp_flips)},
           "review_artifact": {"credited_old": summary["ra_old"],
                               "credited_new": summary["ra_new"],
                               "flips": len(ra_flips)},
           "engine": ge.__file__}
    print(json.dumps(res, indent=1))
    for name, flips in (("review_published", rp_flips), ("review_artifact", ra_flips)):
        print(f"--- {name}: flips (old PASS -> hardened MISSING) ---")
        for f in flips:
            print(f"{f['board']}/{f['id']} [{f['tier']}] {f['title']}")
            if name == "review_published":
                for ln in f["lines"]:
                    print(f"    bare-pr-link           {ln}")
            else:
                for e in f["evidence"]:
                    if e["kind"] == "marker":
                        print(f"    marker/{e['reason']:<24} {e['line']}")
                    elif e["kind"] == "attachment":
                        print(f"    attachment             {e['name']} "
                              f"({e['size']} B, verdict={e['verdict']}, "
                              f"identity={e['identity']})")
                    else:
                        print(f"    reviews-dir            {e['name']}")
    if a.json:
        Path(os.path.expanduser(a.json)).write_text(json.dumps(
            {"summary": res, "review_published_flips": rp_flips,
             "review_artifact_flips": ra_flips}, indent=1))
        print(f"wrote {a.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
