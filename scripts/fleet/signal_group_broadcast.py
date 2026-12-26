#!/usr/bin/env python3
"""signal_group_broadcast.py — send a one-off message to EVERY Signal group the
bot is a member of (2026-10-13, pr/fleet-recovery-routing).

The migration handover only reached the 22 targets `hermes send --list signal`
knew about, but signal-cli sees ~59 member groups (incl. RNA, CRAC, Protein).
This enumerates membership from the running signal-cli daemon and fans the
message out to all of them, tracking sent group IDs in a marker file so re-runs
are idempotent.

Usage:
  signal_group_broadcast.py --marker ~/.hermes/bot/.handover_20261013.done \
      --message-file ~/.hermes/bot/handover.txt [--dry-run] [--account +1...]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import urllib.request

RPC_URL = "http://127.0.0.1:8080/api/v1/rpc"
DEFAULT_ACCOUNT = "+18102940908"


def list_member_groups(account: str, rpc_url: str = RPC_URL, timeout: int = 30) -> list[dict]:
    """Return deduped {id, name} for groups the account is a member of."""
    body = json.dumps({
        "jsonrpc": "2.0", "method": "listGroups", "id": 1,
        "params": {"account": account, "detailed": False},
    }).encode()
    req = urllib.request.Request(rpc_url, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    groups = (data.get("result") or [])
    seen, out = set(), []
    for g in groups:
        if not g.get("isMember"):
            continue
        gid = g.get("id")
        if not gid or gid in seen:
            continue
        seen.add(gid)
        out.append({"id": gid, "name": g.get("name") or gid[:12]})
    return out


def load_marker(path: pathlib.Path) -> set[str]:
    try:
        return {ln.strip() for ln in path.read_text().splitlines() if ln.strip()}
    except FileNotFoundError:
        return set()


def save_marker(path: pathlib.Path, sent: set[str]) -> None:
    path.write_text("\n".join(sorted(sent)) + ("\n" if sent else ""))


def send_signal(target_id: str, message: str, timeout: int = 60) -> bool:
    """Send via `hermes send -t signal:group:<id> -f -` (group base64 id)
    reading the body from stdin. NOTE: `group:` prefix is required (a bare
    `signal:<id>` fails to resolve) and the body MUST come via `-f -` — a bare
    positional `-` is sent as the literal text "-"."""
    p = subprocess.run(
        ["hermes", "send", "-t", f"signal:group:{target_id}", "-f", "-", "-q"],
        input=message.encode(), capture_output=True, timeout=timeout)
    if p.returncode != 0:
        sys.stderr.write(f"[broadcast] FAIL {target_id}: "
                         f"{p.stderr.decode('utf-8', 'ignore')[:160]}\n")
    return p.returncode == 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", default=DEFAULT_ACCOUNT)
    ap.add_argument("--marker", type=pathlib.Path, required=True)
    ap.add_argument("--message-file", type=pathlib.Path, required=True)
    ap.add_argument("--rpc-url", default=RPC_URL)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    message = args.message_file.read_text().strip()
    groups = list_member_groups(args.account, args.rpc_url)
    sent = load_marker(args.marker)
    todo = [g for g in groups if g["id"] not in sent]
    if args.limit:
        todo = todo[: args.limit]

    print(f"[broadcast] {len(groups)} member groups, {len(sent)} already sent, "
          f"{len(todo)} to send{' (dry-run)' if args.dry_run else ''}")
    ok = 0
    for g in todo:
        if args.dry_run:
            print(f"  would send -> {g['name']}")
            continue
        if send_signal(g["id"], message):
            sent.add(g["id"])
            save_marker(args.marker, sent)
            ok += 1
            print(f"  sent -> {g['name']}")
    print(f"[broadcast] done: {ok} sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
