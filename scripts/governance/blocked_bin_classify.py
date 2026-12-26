#!/usr/bin/env python3
"""blocked_bin_classify.py — classify every `blocked` card, emit an artifact.

READ-ONLY. Deterministic. Never mutates a board.

`blocked` outrunning `ready` (1189 > 829, 2026-10-08) is not a backlog — it is a
bin with no terminal exit. `gate_tick.py` parks done-but-ungated cards as
`blocked` + `block_kind='completion'`; `blocked_recheck.py` releases them only
when the gate now PASSES, so a structurally unsatisfiable gate (no ngit-CI watch
entry, tier misclassification) freezes the card forever. Cards blocked with a
NULL/other `block_kind` are never rechecked at all.

This tool sorts the bin into actionable classes so a human can make keep/kill
calls in bulk instead of 1189 pings:

  skip_live_worker          worker_pid set — hands off, a worker owns it
  fleet_offload_handshake   reason `fleet-offload:<node>` — never unblock (§3)
  releaseable_completion    completion-shaped + evaluate_task verdict is
                            pass/waived/grandfathered -> safe to release to done
  tier_misclassified        carries a `gate-tick: BLOCKED` comment and no later
                            real block event -> pre-D-165 tier drift; repair
  completion_unsatisfiable  completion-shaped + verdict still block -> digest
  operator_gated            never completed (completed_at NULL) and not the
                            above -> genuine dependency/operator block
  legacy_unclassified       anything left

Guarded by `worker_pid`, so it can run alongside a live dispatcher. Emits a
JSON artifact plus a grouped markdown digest; it performs NO writes to any board.
The census alert fires only for a material total/class delta or class
appearance/disappearance, so small live-board drift stays silent.

Usage:
  blocked_bin_classify.py [--board B ...] [--max-age-days N]
                          [--artifact PATH] [--digest PATH] [--json] [--no-write]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import os
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore

REPO = HERE.parents[1]
RELEASABLE = ("pass", "waived", "grandfathered")
CLASSES = ("skip_live_worker", "fleet_offload_handshake", "releaseable_completion",
           "tier_misclassified", "completion_unsatisfiable", "operator_gated",
           "legacy_unclassified")
SIGNATURE_FILE = REPO / "state" / "reports" / "blocked-bin-signature.json"
# Alert on class appearance/disappearance or a material total/class delta; exact
# equality is wrong because the live board drifts by a few cards every few minutes.
MIN_DELTA = int(os.environ.get("CENSUS_MIN_DELTA", "10"))


def census_message(result, previous=None, explicit=False):
    """Alert only on material changes versus the last alerted signature."""
    signature = {"total": int(result["total_blocked"]),
                 **{k: int(result["summary"].get(k, 0)) for k in CLASSES}}
    alerted_at = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    if previous:
        deltas = {k: signature[k] - int(previous.get(k, 0))
                  for k in ("total", *CLASSES)}
        appeared_or_disappeared = any(
            (int(previous.get(k, 0)) == 0) != (signature[k] == 0)
            for k in CLASSES)
        material = (appeared_or_disappeared
                    or abs(deltas["total"]) >= MIN_DELTA
                    or any(abs(deltas[k]) >= MIN_DELTA for k in CLASSES))
        if not material:
            return None, signature
    signature["alerted_at"] = alerted_at
    total_delta = (f" ({signature['total'] - int(previous.get('total', 0)):+d})"
                   if previous and signature['total'] != previous.get('total') else "")
    parts = [f"total={signature['total']}{total_delta}"]
    for key in CLASSES:
        value = signature[key]
        if value or (previous and previous.get(key, 0)):
            old = previous.get(key, 0) if previous else None
            delta = f" ({value - old:+d})" if old is not None and value != old else ""
            parts.append(f"{key}={value}{delta}")
    return "[blocked-bin] " + " ".join(parts), signature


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


def _newest_block_reason(conn, tid):
    """Newest `blocked` task_event payload (text), or ''."""
    if not _has_table(conn, "task_events"):
        return ""
    try:
        row = conn.execute(
            "select coalesce(payload,'') from task_events where task_id=? "
            "and kind='blocked' order by id desc limit 1", (tid,)).fetchone()
        return (row[0] if row else "") or ""
    except sqlite3.Error:
        return ""


def _newest_comment(conn, tid):
    if not _has_table(conn, "task_comments"):
        return ""
    try:
        row = conn.execute(
            "select coalesce(body,'') from task_comments where task_id=? "
            "order by created_at desc limit 1", (tid,)).fetchone()
        return (row[0] if row else "") or ""
    except sqlite3.Error:
        return ""


def _gate_tick_comment_ts(conn, tid):
    if not _has_table(conn, "task_comments"):
        return 0
    try:
        row = conn.execute(
            "select max(created_at) from task_comments where task_id=? "
            "and author='gate-tick' and body like 'gate-tick: BLOCKED%'",
            (tid,)).fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return 0


def _newest_block_event_ts(conn, tid):
    if not _has_table(conn, "task_events"):
        return 0
    try:
        row = conn.execute(
            "select max(created_at) from task_events where task_id=? "
            "and kind='blocked'", (tid,)).fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return 0




def _age_days(completed_at, now):
    """Age in days for a completed_at value, tolerating EVERY format in the fleet.

    `completed_at` is NOT a type-stable column. Measured 2026-10-15 across 186
    boards: 193 rows are integer epoch seconds, 1 is a float, and several are
    datetime STRINGS in at least three shapes:
        '2026-08-19 19:42:40'                (auditable-voting)
        '2026-08-18T16:30Z'                  (plebeian-my-prs, minute precision)
        '2026-09-11T15:10:08.840107+00:00'   (ISO with micros + offset)
    The old `int(completed_at)` crashed on the first string, and because it ran
    inside the per-board loop ONE bad row took down the classification for every
    board (the cron reported it as "Script exited with code 1").

    Returns None — never raises — when the value is genuinely unparseable, so an
    unrecognised future format degrades to "unknown age" instead of killing the
    run. A crash here is silent data loss for the entire fleet.
    """
    if completed_at is None or completed_at == "":
        return None
    # `bool` is an int SUBCLASS, so True/False would otherwise be read as epoch
    # 1 / epoch 0 and render as a ~20,000-day-old completion. Garbage must look
    # like garbage, not like plausible history (review HIGH).
    if isinstance(completed_at, bool):
        return None
    if isinstance(completed_at, (int, float)):
        val = float(completed_at)
        if not math.isfinite(val):
            return None
        return (now - val) / 86400.0
    txt = str(completed_at).strip()
    try:
        val = float(txt)
    except ValueError:
        val = None
    if val is not None:
        # 'nan' / 'inf' parse as floats but are not timestamps. Left unchecked
        # they propagate into age_days and corrupt any downstream sorting or
        # formatting (review MEDIUM).
        if not math.isfinite(val):
            return None
        return (now - val) / 86400.0
    iso = txt.replace("Z", "+00:00")
    for parse in (_dt.datetime.fromisoformat,
                  lambda t: _dt.datetime.strptime(t, "%Y-%m-%d %H:%M:%S")):
        try:
            dt = parse(iso)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return (now - dt.timestamp()) / 86400.0
    return None

def _is_completion_shaped(block_kind, completed_at):
    return (str(block_kind or "").lower() == "completion"
            or completed_at is not None)


def _load_gate_tick_state():
    """gate_tick_state.json, for the first-block timestamp of a frozen card."""
    try:
        return json.loads((ge.HERMES / "bot" / "gate_tick_state.json").read_text())
    except Exception:  # noqa: BLE001 - absent/unreadable state is fine
        return {}


def classify_board(board, bdir, gates, max_age_days, now=None, gts=None):
    """Classify every blocked card on one board. Returns a list of row dicts."""
    now = int(now if now is not None else time.time())
    gts = gts or {}
    db = bdir / "kanban.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(str(db))
    rows_out = []
    try:
        cols = _cols(conn)
        if not cols:
            return []
        have_bk = "block_kind" in cols
        have_wp = "worker_pid" in cols
        have_ca = "completed_at" in cols
        sel = "id, coalesce(title,'')"
        sel += ", coalesce(block_kind,'')" if have_bk else ", ''"
        sel += ", worker_pid" if have_wp else ", NULL"
        sel += ", completed_at" if have_ca else ", NULL"
        try:
            tasks = conn.execute(f"select {sel} from tasks where status='blocked'").fetchall()
        except sqlite3.Error:
            return []
        for tid, title, block_kind, worker_pid, completed_at in tasks:
            reason = _newest_block_reason(conn, tid)
            comment = _newest_comment(conn, tid)
            blob = f"{reason}\n{comment}".lower()
            row = {"board": board, "id": tid, "title": (title or "")[:120],
                   "block_kind": block_kind or None, "worker_pid": worker_pid,
                   "completed_at": completed_at, "reason": (reason or comment or "")[:300]}
            age_d = _age_days(completed_at, now)
            row["age_days"] = round(age_d, 1) if age_d is not None else None
            st = gts.get(f"{board}:{tid}") or {}
            if isinstance(st, dict) and st.get("first_completion_block_at"):
                row["first_completion_block_at"] = st["first_completion_block_at"]
            if worker_pid:
                row["klass"] = "skip_live_worker"; rows_out.append(row); continue
            if "fleet-offload:" in blob:
                row["klass"] = "fleet_offload_handshake"; rows_out.append(row); continue
            completion_shaped = _is_completion_shaped(block_kind, completed_at)
            verdict = res_missing = tier = None
            if completion_shaped:
                try:
                    res = ge.evaluate_task(board, tid, gates)
                    verdict, res_missing, tier = res.get("verdict"), res.get("missing"), res.get("tier")
                except Exception as e:  # noqa: BLE001
                    row["eval_error"] = str(e)[:200]
            row["verdict"], row["missing"], row["tier"] = verdict, res_missing, tier
            gt_comment = _gate_tick_comment_ts(conn, tid)
            gate_tick_origin = bool(gt_comment) and _newest_block_event_ts(conn, tid) <= gt_comment
            if gate_tick_origin: row["gate_tick_origin"] = True
            if completion_shaped and verdict in RELEASABLE:
                row["klass"] = "releaseable_completion"
            elif gate_tick_origin and verdict in ("pass", "warn"):
                row["klass"] = "tier_misclassified"
            elif completion_shaped:
                row["klass"] = "completion_unsatisfiable"
            elif completed_at is None:
                row["klass"] = "operator_gated"
            else:
                row["klass"] = "legacy_unclassified"
            rows_out.append(row)
    finally:
        conn.close()
    return rows_out


def classify(slugs, gates, max_age_days=30, now=None):
    rows = []
    gts = _load_gate_tick_state()
    for bdir in _boards(slugs):
        rows.extend(classify_board(bdir.name, bdir, gates, max_age_days, now=now, gts=gts))
    summary: dict[str, int] = {k: 0 for k in CLASSES}
    by_board: dict[str, dict[str, int]] = {}
    digest: dict[str, list[dict]] = {}
    for r in rows:
        summary[r["klass"]] = summary.get(r["klass"], 0) + 1
        by_board.setdefault(r["board"], {}).setdefault(r["klass"], 0)
        by_board[r["board"]][r["klass"]] += 1
        if r["klass"] in ("completion_unsatisfiable", "tier_misclassified", "legacy_unclassified"):
            digest.setdefault(r["klass"], []).append({"board": r["board"], "id": r["id"], "age_days": r["age_days"], "missing": r.get("missing"), "reason": r.get("reason")})
    return {"generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), "total_blocked": len(rows), "summary": summary, "by_board": by_board, "rows": rows, "digest": digest}


def render_digest(result):
    import collections
    rows = result.get("rows") or []
    lines = ["# blocked-bin digest", "", f"generated: {result['generated_at']}", f"total blocked: {result['total_blocked']}", "", "## counts", ""]
    for k in CLASSES: lines.append(f"- {k}: {result['summary'].get(k, 0)}")
    for klass in ("completion_unsatisfiable", "tier_misclassified", "legacy_unclassified"):
        items = [r for r in rows if r.get("klass") == klass]
        if not items: continue
        by_board = collections.defaultdict(list); freq = collections.Counter()
        for r in items:
            by_board[r["board"]].append(r)
            for m in (r.get("missing") or ["<none>"]): freq[m] += 1
        lines += ["", f"## {klass} ({len(items)})", "", "missing-gate frequency: " + ", ".join(f"{m}={n}" for m, n in freq.most_common()), ""]
        for board in sorted(by_board, key=lambda b: -len(by_board[b])):
            grp = by_board[board]; lines.append(f"### {board} ({len(grp)})")
            for r in sorted(grp, key=lambda x: -(x.get("age_days") or 0)):
                miss = ", ".join(r.get("missing") or []) or "-"; tag = " [gate-tick]" if r.get("gate_tick_origin") else ""
                lines.append(f"- {r['id']} age={r.get('age_days')}d tier={r.get('tier')}{tag} missing={miss}")
            lines.append("")
    og = collections.Counter(r["board"] for r in rows if r.get("klass") == "operator_gated")
    if og: lines += ["", f"## operator_gated ({sum(og.values())}) — leave, count by board", "", ", ".join(f"{b}={n}" for b, n in og.most_common())]
    return "\n".join(lines) + "\n"


def default_paths():
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    base = REPO / "state" / "reports" / f"blocked-bin-{stamp}"
    return base.with_suffix(".json"), base.with_suffix(".md")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards"); ap.add_argument("--max-age-days", type=int, default=30)
    ap.add_argument("--artifact"); ap.add_argument("--digest"); ap.add_argument("--json", action="store_true"); ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args(argv); gates = ge.load_gates(); result = classify(args.boards, gates, args.max_age_days)
    previous = None
    try: previous = json.loads(SIGNATURE_FILE.read_text())
    except (OSError, json.JSONDecodeError): pass
    message, signature = census_message(result, previous, explicit=args.json)
    if message:
        SIGNATURE_FILE.parent.mkdir(parents=True, exist_ok=True); SIGNATURE_FILE.write_text(json.dumps(signature, indent=2) + "\n")
    if args.json: print(json.dumps(result, indent=1))
    elif message: print(message)
    if not args.no_write:
        art, dig = ((Path(args.artifact), Path(args.digest))
                    if args.artifact and args.digest else default_paths())
        try:
            art.parent.mkdir(parents=True, exist_ok=True)
            art.write_text(json.dumps(result, indent=1))
            dig.write_text(render_digest(result))
            # Point at the digest only when this run actually alerted; on the
            # silent path any stdout is delivered straight to the operator.
            if message and not args.json:
                print(f"[blocked-bin] full digest: {dig}")
        except OSError as e:
            # Never fail the cron on an unwritable artifact dir; stdout is the
            # operator surface.
            print(f"[blocked-bin] artifact write skipped: {e}")
    return 0


if __name__ == "__main__": raise SystemExit(main())
