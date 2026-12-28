#!/usr/bin/env python3
"""fleet_handshake_release.py — release orphaned/stale `fleet-offload` blocks.

The fleet offload layer parks a locally-ready card as `blocked` with reason
`fleet-offload:<node>` while a peer holds it (`fleet_scheduler.hold_advertised`).
`advertised[board:task].held` records the holder. A block whose `held` was
cleared without the card being unblocked (e.g. the card was already in a
non-holdable status when it was re-advertised) is **orphaned**: it stays
`blocked` forever while NO peer holds it.

Measured 2026-10-08 on CobradorWave: all 394 `fleet-offload:<node>` blocks had
`advertised[key].held == null`, no claim within the hold TTL, and `running` was
empty — a defect, not in-flight work.

A card is released ONLY when ALL hold:
  * its newest block reason is `fleet-offload:<node>`
  * `status` is currently `blocked`
  * no live `worker_pid` on the row
  * no live `fleet-running` heartbeat for the card (fleet_queue_state.running)
  * no claim by a node within the hold TTL (fleet_queue_state.claims)
  * the advertised holder is empty/mismatched OR the named winner is not live

It NEVER touches a card a live peer holds, a card with local work in flight, or
a non-handshake block. Default is DRY-RUN; `--apply` runs the CLI `unblock` and
records `hold_denied[task][winner]` so the next advertise tick cannot re-block
what we just freed. Emits a JSON artifact.

Usage:
  fleet_handshake_release.py [--board B ...] [--max N] [--apply]
                             [--artifact PATH] [--json]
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
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
REPO = Path(__file__).resolve().parents[2]
BOARDS = HERMES / "kanban" / "boards"
STATE = HERMES / "bot" / "fleet_queue_state.json"
RE_REASON = re.compile(r"fleet-offload:([A-Za-z0-9._-]+)")
DEFAULT_TTL = int(os.environ.get("FLEET_HOLD_TTL", "1800"))


def _hermes() -> str:
    return os.environ.get("HERMES_BIN") or "hermes"


def _boards(slugs):
    if slugs:
        return [BOARDS / s for s in slugs]
    return sorted(p.parent for p in BOARDS.glob("*/kanban.db"))


def _has_table(conn, name):
    try:
        return conn.execute(
            "select 1 from sqlite_master where type='table' and name=?",
            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _beat_reason(conn, tid):
    """Newest `blocked` event payload + newest comment (holds the reason)."""
    parts = []
    if _has_table(conn, "task_events"):
        try:
            r = conn.execute(
                "select coalesce(payload,'') from task_events where task_id=? "
                "and kind='blocked' order by id desc limit 1", (tid,)).fetchone()
            if r:
                parts.append(r[0] or "")
        except sqlite3.Error:
            pass
    if _has_table(conn, "task_comments"):
        try:
            r = conn.execute(
                "select coalesce(body,'') from task_comments where task_id=? "
                "order by created_at desc limit 1", (tid,)).fetchone()
            if r:
                parts.append(r[0] or "")
        except sqlite3.Error:
            pass
    return "\n".join(parts)


def _cols(conn):
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    except sqlite3.Error:
        return set()


def find_stale(state, now, ttl, slugs=None):
    """Return rows for provably-stale fleet-offload handshake blocks."""
    running = state.get("running") or {}
    claims = state.get("claims") or {}
    advertised = state.get("advertised") or {}
    out = []
    for bdir in _boards(slugs):
        db = bdir / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            cols = _cols(conn)
            if not cols:
                continue
            has_wp = "worker_pid" in cols
            sel = "id" + (", worker_pid" if has_wp else ", NULL")
            try:
                rows = conn.execute(
                    f"select {sel} from tasks where status='blocked'").fetchall()
            except sqlite3.Error:
                continue
            for tid, worker_pid in rows:
                reason = _beat_reason(conn, tid)
                m = RE_REASON.search(reason)
                if not m:
                    continue
                winner = m.group(1)
                key = f"{bdir.name}:{tid}"
                if worker_pid:
                    continue
                # A live fleet-running heartbeat for this card is a hard stop.
                beat = running.get(key) or running.get(tid) or {}
                if (beat.get("node") == winner
                        and now - float(beat.get("ts", 0) or 0) <= ttl):
                    continue
                cl = claims.get(key) or []
                if any(isinstance(x, dict)
                       and now - float(x.get("ts", 0) or 0) <= ttl for x in cl):
                    continue
                adv = advertised.get(key) if isinstance(advertised.get(key), dict) else None
                held = (adv or {}).get("held")
                # Held by this winner AND the winner is live -> leave it. We
                # already ruled out a live heartbeat above, so an `held` value is
                # stale and releaseable; a null/mismatched `held` is orphaned.
                out.append({"board": bdir.name, "id": tid, "winner": winner,
                            "advertised_held": held,
                            "orphan": not held or held != winner,
                            "reason": reason.strip()[:200]})
        finally:
            conn.close()
    return out


def _unblock(board, tid):
    try:
        r = subprocess.run([_hermes(), "kanban", "--board", board, "unblock", tid],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0, (r.stdout + r.stderr).strip()[:200]
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:200]


def release(rows, state, apply=False, ttl=DEFAULT_TTL, now=None, unblock_fn=None):
    now = int(now if now is not None else time.time())
    unblock_fn = unblock_fn or _unblock
    denied = state.setdefault("hold_denied", {})
    advertised = state.get("advertised") or {}
    released = []
    for r in rows:
        if not apply:
            released.append(dict(r, applied=False))
            continue
        ok, msg = unblock_fn(r["board"], r["id"])
        r["applied"] = ok
        r["result"] = msg
        if ok:
            key = f"{r['board']}:{r['id']}"
            adv = advertised.get(key)
            if isinstance(adv, dict):
                adv["held"] = None
                adv.pop("held_ts", None)
                adv.pop("held_at", None)
            denied.setdefault(r["id"], {})[r["winner"]] = now + ttl
        released.append(r)
    return released


def _save_state(state):
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--max", type=int, default=400)
    ap.add_argument("--ttl", type=int, default=DEFAULT_TTL)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--artifact")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-artifact", action="store_true",
                    help="skip the JSON artifact (for a frequent cron sweep)")
    args = ap.parse_args(argv)

    try:
        state = json.loads(STATE.read_text())
    except Exception:  # noqa: BLE001
        state = {}
    rows = find_stale(state, int(time.time()), args.ttl, args.boards)[:args.max]
    released = release(rows, state, apply=args.apply, ttl=args.ttl)
    applied = [r for r in released if r.get("applied")]
    if args.apply and applied:
        _save_state(state)

    result = {"generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                  timespec="seconds"),
              "apply": args.apply, "ttl": args.ttl,
              "stale_total": len(rows), "released": len(applied),
              "rows": released}

    # SILENT WHEN IDLE (2026-10-09). This job is ``no_agent`` with
    # ``deliver=signal:group:...``, so ANY stdout is delivered verbatim to the
    # operator. It used to print the summary line AND the artifact path
    # unconditionally, so once the orphaned-block backlog was cleared (stale=0
    # forever) it still pinged the channel every single day at 07:20 with
    # ``DRY-RUN stale=0 released=0``. A no-op must now produce EMPTY stdout —
    # the scheduler records that as "silent (empty output)" and sends nothing.
    # The artifact is likewise written only when there is something to record;
    # an explicit ``--artifact`` (or ``--json``) still forces both.
    verbose = bool(args.json or args.artifact or rows or args.apply)

    if args.json:
        print(json.dumps(result, indent=1))
    elif rows or args.apply:
        import collections
        by_winner = collections.Counter(r["winner"] for r in rows)
        by_board = collections.Counter(r["board"] for r in rows)
        mode = "APPLIED" if args.apply else "DRY-RUN"
        print(f"[handshake-release] {mode} stale={len(rows)} released={len(applied)}")
        if rows:
            print("  by winner: " + ", ".join(
                f"{w}={n}" for w, n in by_winner.most_common()))
            print("  by board:  " + ", ".join(
                f"{b}={n}" for b, n in by_board.most_common(10)))
            print("  (approve release: fleet_handshake_release.py --apply)")

    if verbose and not args.no_artifact:
        art = (Path(args.artifact) if args.artifact else
               REPO / "state" / "reports" /
               f"fleet-handshake-release-{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        try:
            art.parent.mkdir(parents=True, exist_ok=True)
            art.write_text(json.dumps(result, indent=1))
            print(f"[handshake-release] wrote {art}")
        except OSError as e:
            # Never fail the cron on an unwritable artifact dir; the digest on
            # stdout is the operator surface.
            print(f"[handshake-release] artifact write skipped: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
