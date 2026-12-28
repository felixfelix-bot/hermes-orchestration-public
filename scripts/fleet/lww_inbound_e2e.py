#!/usr/bin/env python3
"""End-to-end check of the inbound apply path with the real envelope tags.

Not a unit test: drives `inbound()` itself with a stubbed relay fetch, so the
ts/src/fts tag parsing, the per-d-tag watermark, and the conflict log are all
exercised together as they are in production.
"""
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "k", REPO / "state" / "manager" / "scripts" / "kanban-nostr-replicate.py")
k = importlib.util.module_from_spec(spec)
spec.loader.exec_module(k)

tmp = Path(tempfile.mkdtemp())
k.STATE_DIR = str(tmp / "state")
(tmp / "state").mkdir()
k.BOARDS_DIR = str(tmp / "boards")

SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT,
    assignee TEXT,
    status TEXT NOT NULL,
    priority INTEGER DEFAULT 0,
    created_by TEXT,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    completed_at INTEGER,
    workspace_kind TEXT NOT NULL DEFAULT 'scratch',
    workspace_path TEXT,
    branch_name TEXT,
    tenant TEXT,
    result TEXT,
    idempotency_key TEXT,
    max_runtime_seconds INTEGER,
    skills TEXT,
    model_override TEXT,
    max_retries INTEGER,
    goal_mode INTEGER,
    goal_max_turns INTEGER,
    session_id TEXT
);
"""
board = "e2e"
db = tmp / "boards" / board / "kanban.db"
db.parent.mkdir(parents=True)
c = sqlite3.connect(str(db))
c.executescript(SCHEMA)
c.execute(
    "INSERT INTO tasks (id,title,body,status,created_at,completed_at,workspace_kind)"
    " VALUES ('t_e2e','local-title','local-body','running',1000,NULL,'scratch')")
c.commit()
c.close()

# Local side wrote title at t=900; body is older (t=200, from a peer).
k.stamp_local_clock(board, "t_e2e", ["title"], 900, machine="alpha")
k.stamp_local_clock(board, "t_e2e", ["body"], 800, machine="alpha")


def ev(dtag, ts, src, content, fts=None):
    tags = [["d", dtag], ["b", board], ["t", "t_e2e"], ["src", src],
            ["op", "task"], ["ts", str(ts)]]
    if fts:
        tags.append(["fts", fts])
    return {"id": "ev" + dtag + str(ts), "pubkey": "peer", "tags": tags,
            "content": json.dumps(content)}


snapshot = {"id": "t_e2e", "title": "local-title", "body": "stale-body",
            "status": "running", "created_at": 1000, "completed_at": None,
            "workspace_kind": "scratch"}


def check(cond, msg):
    """Plain check, NOT `assert`: a bare assert disappears under `python -O`,
    which would make this harness pass vacuously."""
    if not cond:
        print(f"FAIL  {msg}", file=sys.stderr)
        sys.exit(1)


def row_now():
    c = sqlite3.connect(str(db))
    r = c.execute("SELECT title, body FROM tasks WHERE id='t_e2e'").fetchone()
    c.close()
    return r


# 1. A newer whole-snapshot whose `fts` says body is stale (t=500): title is not
#    changed by it, body must NOT be clobbered.
k.nak_fetch = lambda *a, **kw: [
    ev("peer:e2e:t_e2e", 1000, "beta", snapshot,
       fts="title:900,body:500,status:1000"),
]
k.inbound("SECRET", ["wss://x"], dry_run=False)

row = row_now()
check(row[0] == "local-title", f"title changed: {row}")
check(row[1] == "local-body", f"body clobbered: {row}")
print("PASS 1  fts prevented an unrelated-field clobber:", row)

# 2. A genuinely newer body (fts body:2000) IS applied.
k.nak_fetch = lambda *a, **kw: [
    ev("peer:e2e:t_e2e", 2001, "beta", dict(snapshot, body="newer-body"),
       fts="title:900,body:2000,status:1000"),
]
k.inbound("SECRET", ["wss://x"], dry_run=False)
row = row_now()
check(row[1] == "newer-body", f"newer body not applied: {row}")
print("PASS 2  newer per-field change applied:", row)

# 3. An event with NO ts tag is refused, not defaulted to now.
k.nak_fetch = lambda *a, **kw: [{
    "id": "evnots", "pubkey": "peer",
    "tags": [["d", "peer:e2e:t_e2e"], ["b", board], ["t", "t_e2e"],
             ["src", "beta"], ["op", "task"]],
    "content": json.dumps(dict(snapshot, title="HIJACK")),
}]
before = row
k.inbound("SECRET", ["wss://x"], dry_run=False)
row = row_now()
check(row == before, f"a timestamp-less change was applied: {row} != {before}")
print("PASS 3  missing-timestamp event refused:", row)

log = (tmp / "state" / "kanban-nostr-conflicts.jsonl").read_text().splitlines()
recs = [json.loads(x) for x in log if x.strip()]
types = sorted({r["type"] for r in recs})
check("missing_timestamp" in types, f"no missing_timestamp record: {types}")
check(all(set(r) >= {"type", "task_id", "local_ts", "remote_ts",
                     "local_machine", "remote_machine", "winner"}
          for r in recs), f"incomplete record: {recs}")
print(f"PASS 4  {len(recs)} conflict records, types={types}")

# 5. Rule 4 through the real inbound path: a LATER completion must not overwrite
#    the first one. (The unit suite covers this; the harness must too, or a
#    broken DONE_STATUSES would still sail through here.)
c = sqlite3.connect(str(db))
c.execute("UPDATE tasks SET status='done', completed_at=8000 WHERE id='t_e2e'")
c.commit()
c.close()
k.stamp_local_clock(board, "t_e2e", ["status", "completed_at"], 8000,
                    machine="alpha")
k.nak_fetch = lambda *a, **kw: [
    ev("beta:e2e:t_e2e", 9000, "beta", dict(snapshot, status="done",
                                            completed_at=9000),
       fts="status:9000,completed_at:9000"),
]
k.inbound("SECRET", ["wss://x"], dry_run=False)
c = sqlite3.connect(str(db))
done = c.execute("SELECT status, completed_at FROM tasks WHERE id='t_e2e'").fetchone()
c.close()
check(done == ("done", 8000), f"first completion overwritten by a later one: {done}")
print("PASS 5  first completion kept against a later one:", done)
cfw = [r for r in (json.loads(x) for x in
                   (tmp / "state" / "kanban-nostr-conflicts.jsonl").read_text().splitlines()
                   if x.strip()) if r["type"] == "completion_first_wins"]
check(cfw and cfw[-1]["winner"] == "local",
      f"no completion_first_wins(local) record: {cfw}")
print("PASS 6  completion conflict recorded:", json.dumps(cfw[-1]))

# 7. A timestamp-less NEW task is refused too (never inserted).
k.nak_fetch = lambda *a, **kw: [{
    "id": "evnew", "pubkey": "peer",
    "tags": [["d", "peer:e2e:t_new"], ["b", board], ["t", "t_new"],
             ["src", "beta"], ["op", "task"]],
    "content": json.dumps(dict(snapshot, id="t_new")),
}]
k.inbound("SECRET", ["wss://x"], dry_run=False)
c = sqlite3.connect(str(db))
newrow = c.execute("SELECT 1 FROM tasks WHERE id='t_new'").fetchone()
c.close()
check(newrow is None, "a timestamp-less new task was inserted")
print("PASS 7  timestamp-less new task refused (not inserted)")

# 8. Rule 3 through the real inbound path: the conflicts above must also be
#    auditable in `anomaly_events`, not only in the JSONL. Enabled here by
#    pointing the mirror at a scratch DB (the live DB is never touched).
anom_db = tmp / "anomaly.db"
os.environ["KANBAN_NOSTR_ANOMALY_DB"] = str(anom_db)
k.nak_fetch = lambda *a, **kw: [
    ev("beta:e2e:t_e2e", 9500, "beta", dict(snapshot, title="peer-title",
                                            body="peer-body"),
       fts="title:9500,body:9500"),
]
k.inbound("SECRET", ["wss://x"], dry_run=False)
c = sqlite3.connect(str(anom_db))
anoms = c.execute(
    "SELECT severity, category, title, detail, alerted, resolved"
    " FROM anomaly_events").fetchall()
c.close()
check(len(anoms) >= 1, "no kanban conflict mirrored into anomaly_events")
check(all(a[1] == "kanban_conflict" for a in anoms),
      f"unexpected anomaly categories: {[a[1] for a in anoms]}")
check(all(a[4] == 0 and a[5] == 0 for a in anoms),
      "an audit row must not be pre-marked alerted/resolved")
payloads = [json.loads(a[3]) for a in anoms]
check(any(p["task_id"] == "t_e2e" for p in payloads),
      f"no anomaly names the conflicted task: {payloads}")
check(all(p["winner"] in ("local", "remote") for p in payloads),
      f"anomaly payload missing a winner: {payloads}")
print(f"PASS 8  {len(anoms)} conflict(s) auditable in anomaly_events, "
      f"types={sorted({p['type'] for p in payloads})}")

print("\nE2E OK")

