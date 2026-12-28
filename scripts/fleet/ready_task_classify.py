#!/usr/bin/env python3
"""ready_task_classify.py — deterministic classifier over every `ready` task.

The bounded ready-set hygiene lane (NOT the blocked bin — see
`blocked_bin_classify.py`). Emits a committed artifact grouping every `ready`
card as DEAD / REVIEW / ACTIVE, so an operator can make keep/kill calls in bulk
instead of 829 pings.

Rules (deterministic, evidence-first):

  DEAD    merged/closed PR in the card's evidence, OR a duplicate
          `idempotency[_ ]key`, OR a duplicate normalised title (all but the
          earliest-created copy per board)
  REVIEW  a linked parent is terminal (done/archived); failure count at/over the
          limit; OR >`--max-age-days` with no PR reference and no linked parent
  ACTIVE  everything else

Duplicate rows carry `dup_of` = the surviving (earliest) card id.

Read-only by default. `--apply-dead` archives ONLY the unambiguous DEAD set,
citing its evidence in a comment; `--apply-supersede` archives ONLY the
duplicate DEAD set, linking each copy to its survivor. Both never touch a card
with a live `worker_pid`, and never archive a card carrying children it has not
linked off. The census alert fires only for a material total/class delta or
class appearance/disappearance, so small live-board drift stays silent.

`--statuses` widens the scan beyond `ready` (default). Duplicate collapsing is
status-agnostic, so `--statuses ready,todo,triage,blocked,scheduled
--apply-supersede` collapses duplicates parked outside the ready column too;
the worker/children guards still apply.

Usage:
  ready_task_classify.py [--board B ...] [--max-age-days 30] [--failure-limit 3]
                         [--statuses ready,todo,triage,...]
                         [--artifact PATH] [--json] [--no-write]
                         [--apply-dead] [--apply-supersede]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "governance"))
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore

REPO = HERE.parents[1]
RE_PR = re.compile(r"https?://github\.com/[^\s/]+/[^\s/]+/pull/\d+")
RE_IDEM = re.compile(r"idempotency[_ ]?key[ \t]*[:=][ \t]*([A-Za-z0-9._:\-]+)", re.I)
RE_TID = re.compile(r"t_[0-9a-fA-F]+")
TERMINAL = ("done", "archived")
FAIL_KINDS = ("failed", "failure", "gave_up", "circuit_break")
SIGNATURE_FILE = REPO / "state" / "reports" / "ready-classification-signature.json"
# Alert on class appearance/disappearance or a material total/class delta; exact
# equality is wrong because the live board drifts by a few cards every few minutes.
MIN_DELTA = int(os.environ.get("CENSUS_MIN_DELTA", "10"))


def census_message(result, previous=None, explicit=False):
    """Alert only on material changes versus the last alerted signature."""
    signature = {"total": int(result["total_ready"]),
                 **{k: int(result["summary"].get(k, 0)) for k in ("DEAD", "REVIEW", "ACTIVE")}}
    alerted_at = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    classes = ("DEAD", "REVIEW", "ACTIVE")
    if previous:
        deltas = {k: signature[k] - int(previous.get(k, 0))
                  for k in ("total", *classes)}
        appeared_or_disappeared = any(
            (int(previous.get(k, 0)) == 0) != (signature[k] == 0)
            for k in classes)
        material = (appeared_or_disappeared
                    or abs(deltas["total"]) >= MIN_DELTA
                    or any(abs(deltas[k]) >= MIN_DELTA for k in classes))
        if not material:
            return None, signature
    signature["alerted_at"] = alerted_at
    total_delta = (f" ({signature['total'] - int(previous.get('total', 0)):+d})"
                   if previous and signature['total'] != previous.get('total') else "")
    parts = [f"total={signature['total']}{total_delta}"]
    for key in ("DEAD", "REVIEW", "ACTIVE"):
        value = signature[key]
        old = previous.get(key, 0) if previous else None
        delta = f" ({value - old:+d})" if old is not None and value != old else ""
        parts.append(f"{key}={value}{delta}")
    return "[ready-classify] " + " ".join(parts), signature


# Titles shorter than this are too generic to dedupe by text alone (they still
# dedupe by idempotency key).  Prevents false-positive collisions on titles like
# "t" or "review".
MIN_DUP_TITLE_LEN = 12


def _norm_title(title):
    """Normalise a title for duplicate grouping (case/punctuation-insensitive)."""
    return re.sub(r"\W+", " ", (title or "").lower()).strip()


def _to_epoch(v):
    """Coerce a `created_at` (epoch int/float, or ISO-8601 string) to epoch secs.

    Some boards store `created_at` as an ISO-8601 string rather than an epoch
    int; the widened `--statuses` scan surfaces those, so parse leniently.
    """
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    try:
        return _dt.datetime.fromisoformat(
            str(v).strip().replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _boards(slugs):
    if slugs:
        return [ge.BOARDS / s for s in slugs]
    return sorted(p.parent for p in ge.BOARDS.glob("*/kanban.db"))


def _cols(conn):
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    except sqlite3.Error:
        return set()


def _has_table(conn, name):
    try:
        return conn.execute(
            "select 1 from sqlite_master where type='table' and name=?",
            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _text(conn, tid, result):
    parts = [result or ""]
    if _has_table(conn, "task_comments"):
        try:
            for (b,) in conn.execute(
                    "select coalesce(body,'') from task_comments where task_id=? "
                    "order by created_at desc limit 30", (tid,)):
                parts.append(b or "")
        except sqlite3.Error:
            pass
    return "\n".join(parts)


def _linked_parents(conn, tid):
    if not _has_table(conn, "task_events"):
        return []
    ids: list[str] = []
    try:
        for (payload,) in conn.execute(
                "select coalesce(payload,'') from task_events where task_id=? "
                "and kind='linked'", (tid,)):
            try:
                d = json.loads(payload or "{}")
                if isinstance(d, dict):
                    for k in ("parent", "parent_id", "id", "other"):
                        v = d.get(k)
                        if isinstance(v, str) and v.startswith("t_"):
                            ids.append(v)
            except (ValueError, TypeError):
                ids.extend(RE_TID.findall(payload or ""))
    except sqlite3.Error:
        return []
    return list(dict.fromkeys(ids))


def _has_open_children(conn, tid):
    """True if `tid` is the parent of any non-terminal child (via task_links).

    A card carrying unfinished children must never be archived/superseded — the
    children would be orphaned.
    """
    if not _has_table(conn, "task_links"):
        return False
    try:
        rows = conn.execute(
            "select child_id from task_links where parent_id=?", (tid,)
        ).fetchall()
    except sqlite3.Error:
        return False
    for (child,) in rows:
        try:
            st = conn.execute("select status from tasks where id=?",
                              (child,)).fetchone()
        except sqlite3.Error:
            continue
        if st and st[0] not in TERMINAL:
            return True
    return False


def _failure_count(conn, tid, cols):
    for c in ("consecutive_failures", "failure_count"):
        if c in cols:
            try:
                v = conn.execute(
                    f"select {c} from tasks where id=?", (tid,)).fetchone()
                if v and v[0]:
                    return int(v[0])
            except (sqlite3.Error, ValueError, TypeError):
                pass
    if _has_table(conn, "task_events"):
        try:
            marks = ",".join("?" for _ in FAIL_KINDS)
            row = conn.execute(
                f"select count(*) from task_events where task_id=? "
                f"and kind in ({marks})", (tid, *FAIL_KINDS)).fetchone()
            return int(row[0] or 0) if row else 0
        except sqlite3.Error:
            return 0
    return 0


def _parent_status(conn, parent):
    try:
        row = conn.execute("select status from tasks where id=?",
                           (parent,)).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def _dead_reason(text):
    if RE_PR.search(text) and re.search(r"\b(merged|closed)\b", text, re.I):
        return "merged/closed PR"
    return None


def classify_board(board, bdir, now, max_age_days, failure_limit,
                   statuses=("ready",)):
    db = bdir / "kanban.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(str(db))
    rows_out = []
    try:
        cols = _cols(conn)
        if not cols:
            return []
        have_ca = "completed_at" in cols
        have_cr = "created_at" in cols
        have_wp = "worker_pid" in cols
        sel = "id, coalesce(title,''), coalesce(result,'')"
        sel += ", created_at" if have_cr else ", NULL"
        sel += ", worker_pid" if have_wp else ", NULL"
        sel += ", coalesce(urgency,'')" if "urgency" in cols else ", ''"
        marks = ",".join("?" for _ in statuses)
        try:
            tasks = conn.execute(
                f"select {sel} from tasks where status in ({marks}) order by "
                "created_at asc", tuple(statuses)).fetchall()
        except sqlite3.Error:
            return []
        # Duplicate detection (per board): a duplicate idempotency key OR a
        # duplicate normalised title. All but the earliest-created copy are
        # DEAD; the earliest survives and is recorded as the `dup_of` target.
        seen_idem: dict[str, str] = {}
        seen_title: dict[str, str] = {}
        dup_ids: dict[str, str] = {}
        dup_of: dict[str, str] = {}
        for tid, title, result, _c, _w, _u in tasks:
            text = _text(conn, tid, result)
            m = RE_IDEM.search(text)
            if m:
                key = m.group(1).lower()
                if key in seen_idem:
                    dup_ids[tid] = f"duplicate idempotency key '{key}' " \
                                   f"(of {seen_idem[key]})"
                    dup_of[tid] = seen_idem[key]
                else:
                    seen_idem[key] = tid
            nkey = _norm_title(title)
            if len(nkey) >= MIN_DUP_TITLE_LEN and tid not in dup_ids:
                if nkey in seen_title:
                    dup_ids[tid] = f"duplicate title '{title[:60]}' " \
                                   f"(of {seen_title[nkey]})"
                    dup_of[tid] = seen_title[nkey]
                else:
                    seen_title[nkey] = tid

        for tid, title, result, created_at, worker_pid, urgency in tasks:
            text = _text(conn, tid, result)
            created_ts = _to_epoch(created_at)
            age_d = (((now - created_ts) / 86400.0)
                     if created_ts is not None else None)
            parents = _linked_parents(conn, tid)
            terminal_parent = next(
                (p for p in parents if _parent_status(conn, p) in TERMINAL), None)
            fails = _failure_count(conn, tid, cols)
            klass, reason = "ACTIVE", ""
            if tid in dup_ids:
                klass, reason = "DEAD", dup_ids[tid]
            else:
                dead = _dead_reason(text)
                if dead:
                    klass, reason = "DEAD", dead
                elif terminal_parent:
                    klass, reason = "REVIEW", f"terminal parent {terminal_parent}"
                elif fails >= failure_limit:
                    klass, reason = "REVIEW", f"failure count {fails}"
                elif (age_d is not None and age_d > max_age_days
                      and not RE_PR.search(text) and not parents):
                    klass, reason = "REVIEW", f"stale {age_d:.0f}d, no PR/parent"
            rows_out.append({"board": board, "id": tid, "title": title[:120],
                             "klass": klass, "reason": reason,
                             "age_days": round(age_d, 1) if age_d is not None else None,
                             "urgency": urgency or None,
                             "worker_pid": worker_pid,
                             "dup_of": dup_of.get(tid)})
    finally:
        conn.close()
    return rows_out


def classify(slugs, now=None, max_age_days=30, failure_limit=3,
             statuses=("ready",)):
    now = int(now if now is not None else time.time())
    rows = []
    for bdir in _boards(slugs):
        rows.extend(classify_board(bdir.name, bdir, now, max_age_days,
                                   failure_limit, statuses))
    summary = {"DEAD": 0, "REVIEW": 0, "ACTIVE": 0}
    by_board: dict[str, dict[str, int]] = {}
    for r in rows:
        summary[r["klass"]] = summary.get(r["klass"], 0) + 1
        by_board.setdefault(r["board"], {}).setdefault(r["klass"], 0)
        by_board[r["board"]][r["klass"]] += 1
    return {"generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                timespec="seconds"),
            "total_ready": len(rows), "summary": summary,
            "by_board": by_board, "rows": rows}


def apply_dead(result, now=None):
    """Archive only the unambiguous DEAD set, citing evidence. Guarded.

    Never touches a card with a live `worker_pid`, nor one carrying unlinked
    (non-terminal) children.
    """
    now = int(now if now is not None else time.time())
    archived = []
    for r in result["rows"]:
        if r["klass"] != "DEAD" or r.get("worker_pid"):
            continue
        db = ge.BOARDS / r["board"] / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            if _has_open_children(conn, r["id"]):
                continue
            conn.execute(
                "insert into task_comments (task_id, author, body, created_at) "
                "values (?,?,?,?)",
                (r["id"], "ready-classify",
                 f"ready-classify: DEAD — {r['reason']}. Archived "
                 f"(evidence-cited).", now))
            conn.execute("update tasks set status='archived', completed_at="
                         "coalesce(completed_at,?) where id=?", (now, r["id"]))
            conn.commit()
            archived.append({"board": r["board"], "id": r["id"],
                             "reason": r["reason"]})
        finally:
            conn.close()
    return archived


def apply_supersede(result, now=None):
    """Archive only the duplicate DEAD set, linking each to its survivor.

    Unlike `apply_dead`, this is scoped to cards whose DEAD reason is a
    *duplicate* (``dup_of`` is set): the earliest copy survives, every later
    copy gets a `supersedes` link event + an evidence comment, then is archived.
    Guarded against live workers and unlinked children.
    """
    now = int(now if now is not None else time.time())
    superseded = []
    for r in result["rows"]:
        if (r["klass"] != "DEAD" or not r.get("dup_of")
                or r.get("worker_pid")):
            continue
        db = ge.BOARDS / r["board"] / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            if _has_open_children(conn, r["id"]):
                continue
            conn.execute(
                "insert into task_comments (task_id, author, body, created_at) "
                "values (?,?,?,?)",
                (r["id"], "ready-classify",
                 f"ready-classify: SUPERSEDE — duplicate of {r['dup_of']}: "
                 f"{r['reason']}. Archived (evidence-cited).", now))
            if _has_table(conn, "task_events"):
                conn.execute(
                    "insert into task_events (task_id, kind, payload, "
                    "created_at) values (?,?,?,?)",
                    (r["id"], "linked",
                     json.dumps({"supersedes": r["dup_of"]}), now))
            conn.execute("update tasks set status='archived', completed_at="
                         "coalesce(completed_at,?) where id=?", (now, r["id"]))
            conn.commit()
            superseded.append({"board": r["board"], "id": r["id"],
                               "supersedes": r["dup_of"],
                               "reason": r["reason"]})
        finally:
            conn.close()
    return superseded


def default_path():
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    return REPO / "state" / "reports" / f"ready-classification-{stamp}.json"


def render_digest(result):
    lines = ["# ready-set classification", "",
             f"generated: {result['generated_at']}",
             f"total ready: {result['total_ready']}", "",
             "## counts", ""]
    for k in ("DEAD", "REVIEW", "ACTIVE"):
        lines.append(f"- {k}: {result['summary'].get(k, 0)}")
    lines += ["", "## REVIEW (keep/kill in bulk)", ""]
    for r in result["rows"]:
        if r["klass"] == "REVIEW":
            lines.append(f"- {r['board']}/{r['id']} urgency={r['urgency']} "
                         f"age={r['age_days']}d — {r['reason']}")
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--max-age-days", type=int, default=30)
    ap.add_argument("--failure-limit", type=int, default=3)
    ap.add_argument("--statuses", default="ready",
                    help="comma-separated task statuses to scan "
                         "(default: ready)")
    ap.add_argument("--artifact")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--apply-dead", action="store_true")
    ap.add_argument("--apply-supersede", action="store_true")
    args = ap.parse_args(argv)
    statuses = tuple(s.strip() for s in args.statuses.split(",") if s.strip())
    result = classify(args.boards, max_age_days=args.max_age_days,
                      failure_limit=args.failure_limit, statuses=statuses)
    previous = None
    try:
        previous = json.loads(SIGNATURE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        pass
    message, signature = census_message(
        result, previous,
        explicit=args.json or args.apply_dead or args.apply_supersede)
    if message:
        SIGNATURE_FILE.parent.mkdir(parents=True, exist_ok=True)
        SIGNATURE_FILE.write_text(json.dumps(signature, indent=2) + "\n")
    if args.json:
        print(json.dumps(result, indent=1))
    elif message:
        print(message)
    if args.apply_dead:
        arch = apply_dead(result)
        if message:
            print(f"[ready-classify] archived {len(arch)} DEAD card(s)")
    if args.apply_supersede:
        sup = apply_supersede(result)
        if message:
            print(f"[ready-classify] superseded {len(sup)} duplicate card(s)")
    if not args.no_write:
        art = Path(args.artifact) if args.artifact else default_path()
        try:
            art.parent.mkdir(parents=True, exist_ok=True)
            art.write_text(json.dumps(result, indent=1))
            art.with_suffix(".md").write_text(render_digest(result))
            # Point at the digest only when this run actually alerted; on the
            # silent path any stdout is delivered straight to the operator.
            if message and not args.json:
                print(f"[ready-classify] full digest: {art.with_suffix('.md')}")
        except OSError as e:
            print(f"[ready-classify] artifact write skipped: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
