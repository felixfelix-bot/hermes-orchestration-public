#!/usr/bin/env python3
"""goal_loop_health.py — list the ralph/goal loops and their status, and
re-seed stalled ones (2026-10-13, pr/fleet-recovery-routing).

A "ralph loop" is a persistent /goal session bound to a Signal group. The
gateway keeps each loop alive by enqueuing a continuation turn after every
turn. When the underlying model calls fail (e.g. the deepseek thinking-mode
400) or a loop's first turn was never seeded, the chain goes dormant and the
group goes silent.

This tool:
  * reports every goal session, its group, turns/verdict, and staleness;
  * flags STALLED loops (0 turns, or no turn in --stale-mins);
  * `--reseed` marks a stalled loop's gateway routing rows `resume_pending`
    with a fresh marker so the NEXT gateway restart auto-resumes (seeds) it.

Read-only unless `--reseed` is given. Never mutates goal state.

Usage:
  goal_loop_health.py [--profile manager] [--stale-mins 60] [--json] [--reseed]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3
import subprocess
import sys
import time
import urllib.request

SIGNAL_RPC = "http://127.0.0.1:8080/api/v1/rpc"
SIGNAL_ACCOUNT = "+18102940908"
AUTO_RESUME_REASONS = ("restart_timeout", "shutdown_timeout", "restart_interrupted")


def _home(profile: str) -> pathlib.Path:
    return pathlib.Path.home() / ".hermes" / "profiles" / profile


def _id2name(account: str = SIGNAL_ACCOUNT) -> dict[str, str]:
    body = json.dumps({"jsonrpc": "2.0", "method": "listGroups", "id": 1,
                       "params": {"account": account}}).encode()
    req = urllib.request.Request(SIGNAL_RPC, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        data = json.loads(urllib.request.urlopen(req, timeout=20).read())
    except Exception:
        return {}
    return {g["id"]: g.get("name") for g in (data.get("result") or [])}


def collect(profile: str = "manager", stale_mins: float = 60.0) -> list[dict]:
    """Return one dict per goal session (no mutation)."""
    db = sqlite3.connect(f"file:{_home(profile) / 'state.db'}?mode=ro", uri=True)
    names = _id2name()
    now = time.time()
    out = []
    for key, value in db.execute(
            "SELECT key,value FROM state_meta WHERE key LIKE 'goal:%'"):
        sid = key.split(":", 1)[1]
        try:
            st = json.loads(value)
        except Exception:
            continue
        row = db.execute("SELECT chat_id FROM sessions WHERE id=?", (sid,)).fetchone()
        cid = row[0][6:] if row and row[0] else None  # strip "group:"
        last = st.get("last_turn_at") or 0
        idle_min = (now - last) / 60 if last else None
        turns = int(st.get("turns_used") or 0)
        stalled = (st.get("status") == "active"
                   and (turns == 0 or (idle_min is not None and idle_min > stale_mins)))
        out.append({
            "group": names.get(cid, cid[:20] if cid else "?"),
            "session_id": sid,
            "chat_id": cid,
            "status": st.get("status"),
            "turns": turns,
            "max_turns": st.get("max_turns"),
            "verdict": st.get("last_verdict"),
            "idle_min": round(idle_min, 1) if idle_min is not None else None,
            "stalled": stalled,
        })
    out.sort(key=lambda r: (not r["stalled"], r["group"] or ""))
    return out


def reseed(profile: str, rows: list[dict]) -> int:
    """Mark stalled loops' gateway routing rows resume_pending (fresh)."""
    import datetime
    now = datetime.datetime.now().isoformat()
    db = sqlite3.connect(str(_home(profile) / "state.db"))
    marked = 0
    for r in rows:
        if not r["stalled"] or not r["chat_id"]:
            continue
        key = "group:" + r["chat_id"]
        for rid, ej in db.execute(
                "SELECT rowid,entry_json FROM gateway_routing WHERE session_key LIKE ?",
                ("%" + key + "%",)).fetchall():
            try:
                d = json.loads(ej)
            except Exception:
                continue
            if d.get("status") == "done":
                continue
            d["resume_pending"] = True
            d["resume_reason"] = "restart_interrupted"
            d["last_resume_marked_at"] = now
            d["updated_at"] = now
            db.execute("UPDATE gateway_routing SET entry_json=?, updated_at=? WHERE rowid=?",
                       (json.dumps(d), now, rid))
            marked += 1
    db.commit()
    return marked


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="manager")
    ap.add_argument("--stale-mins", type=float, default=60.0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--reseed", action="store_true")
    args = ap.parse_args(argv)

    rows = collect(args.profile, args.stale_mins)
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print(f"{'GROUP':30s} {'STATUS':8s} {'TURNS':7s} {'VERDICT':9s} {'IDLE(min)':9s} FLAG")
        for r in rows:
            print(f"{(r['group'] or '?')[:30]:30s} {(r['status'] or '?'):8s} "
                  f"{('%s/%s' % (r['turns'], r['max_turns'])):7s} "
                  f"{str(r['verdict']):9s} {str(r['idle_min']):9s} "
                  f"{'STALLED' if r['stalled'] else ''}")
        n = sum(1 for r in rows if r["stalled"])
        print(f"\n{len(rows)} loops, {n} stalled")

    if args.reseed:
        marked = reseed(args.profile, rows)
        print(f"reseed: marked {marked} routing row(s). "
              f"Restart hermes-gateway to auto-resume the seeded loops.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
