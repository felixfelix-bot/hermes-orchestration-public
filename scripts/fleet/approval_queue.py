#!/usr/bin/env python3
"""approval_queue.py — durable, fleet-local spool for root-side approvals.

Why this exists
---------------
`broker_request.py` is fire-and-forget: it opens one socket to the root's
approval broker, sends one request, prints the reply. That is correct for a
broker that is *up*, and useless for one that is *away* — a powered-off T14, a
de-routed mesh address, or a node that simply cannot reach `fd79:...:8090`.

The result, measured 2026-11-27: an ngit publication that could not be signed
by this node had nowhere to go. The request lived in a chat message and a
Markdown file, and would have been lost on the next reboot.

This module is the missing half. `enqueue` records the request on disk with a
stable id; a timer drains the spool whenever the broker is reachable and
records each outcome. The spool survives reboot, is idempotent by id, and never
drops a request because the transport failed.

Invariants
----------
* One JSON file per request, named by its id, written atomically. A half-written
  file is never observable.
* `enqueue` is idempotent: re-enqueuing the same id does not create a second
  copy or reset its attempt count.
* A request that the broker answered definitively (approved/denied) is terminal
  and is not retried. A transport failure is NOT terminal: the request stays
  queued and its `attempts` counter advances.
* Nothing is deleted by the drain. Terminal items move to `done/`, so the
  audit trail of what was asked and what was decided survives.

State layout (under the spool root, default ~/.hermes/state/approval-queue):
    pending/<id>.json    waiting for a broker answer, or retryable
    done/<id>.json       terminal: approved, denied, or rejected by the broker
    dead/<id>.json       abandoned by the operator (never auto-created)

CLI:
    approval_queue.py enqueue --class CLASS --target TARGET [--meta JSON]
                              [--requester R] [--id ID]
    approval_queue.py pending
    approval_queue.py drain --addr ADDR [--timeout S]
    approval_queue.py status
    approval_queue.py drop --id ID [--reason TEXT]
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import uuid
from pathlib import Path

TERMINAL = frozenset({"approved", "denied", "rejected"})
DEFAULT_ROOT = Path(
    os.environ.get(
        "APPROVAL_QUEUE_ROOT",
        os.path.expanduser("~/.hermes/state/approval-queue"),
    )
)


def new_id() -> str:
    """A stable, sortable-enough id: time prefix then randomness."""
    return f"{int(time.time()):x}-{uuid.uuid4().hex[:12]}"


def _atomic_write(path: Path, payload: dict) -> None:
    """Write via a sibling temp file then rename, so readers never see a partial."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load(path: Path) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def enqueue(root: Path, *, klass: str, target: str, requester: str = "",
            meta: dict | None = None, req_id: str | None = None) -> dict:
    """Record a request. Re-enqueuing an existing id returns the stored record."""
    if not klass:
        raise ValueError("class is required")
    if not target:
        raise ValueError("target is required")
    rid = req_id or new_id()
    pending = root / "pending" / f"{rid}.json"
    existing = load(pending)
    if existing is not None:
        return existing
    # An id that already reached a terminal state is not resurrected: the
    # answer was about that exact request, and re-asking would be a second
    # irreversible action under a stale id. Checked BEFORE writing, or the
    # write below would shadow the terminal record and quietly re-ask.
    for sub in ("done", "dead"):
        terminal = load(root / sub / f"{rid}.json")
        if terminal is not None:
            return terminal
    rec = {
        "id": rid,
        "class": klass,
        "target": target,
        "requester": requester,
        "meta": meta or {},
        "created_at": time.time(),
        "attempts": 0,
        "last_error": "",
        "last_attempt_at": None,
        "status": "pending",
    }
    _atomic_write(pending, rec)
    return rec


def pending_items(root: Path) -> list[dict]:
    d = root / "pending"
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.json")):
        rec = load(p)
        if rec is not None:
            out.append(rec)
    return out


def send(addr: str, msg: dict, timeout: float = 8.0) -> dict:
    """One newline-delimited JSON round-trip with the approval broker."""
    if "/" in addr:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(addr)
    else:
        host, _, port = addr.rpartition(":")
        s = socket.create_connection((host.strip("[]"), int(port)),
                                     timeout=timeout)
    try:
        s.sendall((json.dumps(msg) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    return json.loads(buf or b"{}")


def classify_reply(reply: dict) -> str:
    """Map a broker reply onto a queue status.

    Anything that is a real decision is terminal. Anything else — including an
    empty reply, a transport-shaped dict, or a broker that predates this queue —
    is retryable, because treating 'unknown' as 'failed' would silently discard
    a request the operator may already have acted on.
    """
    decision = str(reply.get("status") or reply.get("decision") or "").lower()
    if decision in TERMINAL:
        return decision
    if reply.get("error"):
        return "pending"
    return "pending"


def _finish(root: Path, rec: dict, status: str, reply: dict) -> dict:
    rec = dict(rec)
    rec["status"] = status
    rec["decided_at"] = time.time()
    rec["reply"] = reply
    if status in TERMINAL:
        dest = root / "done"
        ok = True
    else:
        dest = root / "pending"
        ok = False
    _atomic_write(dest / f"{rec['id']}.json", rec)
    if ok:
        try:
            (root / "pending" / f"{rec['id']}.json").unlink()
        except OSError:
            pass
    return rec


def drain(root: Path, addr: str, timeout: float = 8.0,
          limit: int | None = None) -> dict:
    """Try to submit every pending item once. Returns a summary.

    A transport error aborts the sweep early: if the broker is unreachable, the
    next item will fail the same way, and hammering it would only inflate every
    item's attempt counter. Per-item errors (a broker that answered 'no') do not
    abort.
    """
    items = pending_items(root)
    if limit is not None:
        items = items[:limit]
    submitted = decided = 0
    error = ""
    for rec in items:
        msg = {
            "op": "submit",
            "class": rec["class"],
            "target": rec["target"],
        }
        if rec.get("requester"):
            msg["requester"] = rec["requester"]
        if rec.get("meta"):
            msg["meta"] = rec["meta"]
        try:
            reply = send(addr, msg, timeout=timeout)
        except OSError as exc:
            error = str(exc)
            rec = dict(rec)
            rec["attempts"] = int(rec.get("attempts", 0)) + 1
            rec["last_error"] = error
            rec["last_attempt_at"] = time.time()
            _atomic_write(root / "pending" / f"{rec['id']}.json", rec)
            break
        status = classify_reply(reply)
        _finish(root, rec, status, reply)
        submitted += 1
        if status in TERMINAL:
            decided += 1
    return {
        "considered": len(items),
        "submitted": submitted,
        "decided": decided,
        "error": error,
        "remaining": len(pending_items(root)),
    }


def drop(root: Path, req_id: str, reason: str = "") -> bool:
    """Operator abandons a request. Moves it to dead/ — never deletes."""
    src = root / "pending" / f"{req_id}.json"
    rec = load(src)
    if rec is None:
        return False
    rec = dict(rec)
    rec["status"] = "dropped"
    rec["dropped_at"] = time.time()
    rec["drop_reason"] = reason
    _atomic_write(root / "dead" / f"{req_id}.json", rec)
    try:
        src.unlink()
    except OSError:
        pass
    return True


def status(root: Path) -> dict:
    counts = {}
    for sub in ("pending", "done", "dead"):
        d = root / sub
        counts[sub] = len(list(d.glob("*.json"))) if d.is_dir() else 0
    return counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    sub = ap.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("enqueue")
    e.add_argument("--class", dest="klass", required=True)
    e.add_argument("--target", required=True)
    e.add_argument("--requester", default="")
    e.add_argument("--meta", default="")
    e.add_argument("--id", default="")

    sub.add_parser("pending")
    sub.add_parser("status")

    d = sub.add_parser("drain")
    d.add_argument("--addr", required=True)
    d.add_argument("--timeout", type=float, default=8.0)
    d.add_argument("--limit", type=int, default=None)

    dr = sub.add_parser("drop")
    dr.add_argument("--id", required=True)
    dr.add_argument("--reason", default="")

    args = ap.parse_args(argv)
    root = Path(args.root)

    if args.cmd == "enqueue":
        meta = json.loads(args.meta) if args.meta else {}
        rec = enqueue(root, klass=args.klass, target=args.target,
                      requester=args.requester, meta=meta,
                      req_id=args.id or None)
        print(json.dumps(rec, indent=1))
        return 0
    if args.cmd == "pending":
        print(json.dumps(pending_items(root), indent=1))
        return 0
    if args.cmd == "status":
        print(json.dumps(status(root), indent=1))
        return 0
    if args.cmd == "drain":
        res = drain(root, args.addr, timeout=args.timeout, limit=args.limit)
        print(json.dumps(res, indent=1))
        # A transport error is not a green run: the timer must see it so the
        # failure surfaces instead of looking like "nothing to do".
        return 1 if res["error"] else 0
    if args.cmd == "drop":
        ok = drop(root, args.id, args.reason)
        print(json.dumps({"dropped": ok, "id": args.id}, indent=1))
        return 0 if ok else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
