#!/usr/bin/env python3
"""provision_decisions_channel.py — idempotently create/adopt the D-128
`operator-decisions` OrangeSync NIP-29 channel and record its id.

Creates the group with the bridge key (owner), adds the operator + agent
identities, and writes ~/.hermes/bot/operator_channel.json:
    {"name": "operator-decisions", "orange_group": "<uuid>", "relay": "..."}

Usage:
  provision_decisions_channel.py [--name operator-decisions] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path

HOME = Path.home()
BOT = HOME / ".hermes" / "bot"
OPS_CFG = BOT / "hermes_ops.json"
OUT = BOT / "operator_channel.json"
ORANGE = "wss://relay.orangesync.tech"
NAK = next((c for c in [os.path.expanduser("~/.local/bin/nak"),
                        "/usr/local/bin/nak", "/usr/bin/nak"]
            if Path(c).exists()), "nak")

OPERATOR_PUB = "1a31189f46e89d327e6a4fa26376ba5fa81caaec453fab13b1c2f8245e42ba9d"


def log(*p) -> None:
    print("[provision-decisions]", *p, flush=True)


def sh(args: list[str], timeout: int = 60) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout).stdout
    except Exception:
        return ""


def bridge_nsec() -> str:
    cfg = {}
    try:
        cfg = json.loads(OPS_CFG.read_text())
    except Exception:
        pass
    p = Path(os.path.expanduser(
        cfg.get("node_nsec", "~/.hermes/keys/hermes-ops/node-a.nsec")))
    return p.read_text().strip()


def group_map(nsec: str) -> dict[str, str]:
    # nak req with a stdin filter (matches provision_board_groups.py)
    try:
        r = subprocess.run([NAK, "req", "--auth", "--sec", nsec, ORANGE],
                           input=json.dumps({"kinds": [39000]}) + "\n",
                           capture_output=True, text=True, timeout=60)
        raw = r.stdout
    except Exception:
        raw = ""
    out: dict[str, str] = {}
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        tags = {t[0]: t[1] for t in ev.get("tags", []) if len(t) > 1}
        if tags.get("name") and tags.get("d"):
            out.setdefault(tags["name"], tags["d"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="operator-decisions")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    nsec = bridge_nsec()
    bridge_pub = sh([NAK, "key", "public", nsec]).strip()

    existing = group_map(nsec)
    gid = existing.get(args.name)

    if gid:
        log(f"channel '{args.name}' already exists: {gid}")
    elif args.dry_run:
        log(f"would create channel '{args.name}'")
        return 0
    else:
        log(f"creating channel '{args.name}'")
        sh([NAK, "event", "-k", "9007", "-t", f"name={args.name}",
            "--auth", "--sec", nsec, ORANGE])
        time.sleep(3)
        gid = group_map(nsec).get(args.name)
        if not gid:
            log("FATAL: could not resolve new group id")
            return 1
        log(f"created: {gid}")

    if args.dry_run:
        return 0

    members = [OPERATOR_PUB]
    for p in (HOME / ".hermes/profiles/manager/keys/nostr_nsec.txt",
              HOME / ".hermes/keys/hermes-ops/node-a.nsec"):
        pub = sh([NAK, "key", "public", p.read_text().strip()]).strip()
        if pub and pub not in members:
            members.append(pub)
    if bridge_pub and bridge_pub not in members:
        members.append(bridge_pub)

    for pub in members:
        r = subprocess.run([NAK, "event", "-k", "9000", "-t", f"h={gid}", "-p", pub,
                            "--auth", "--sec", nsec, ORANGE],
                           capture_output=True, text=True, timeout=45)
        log(f"  add {pub[:12]}…: {'ok' if 'success' in (r.stdout + r.stderr) else 'FAILED'}")

    OUT.write_text(json.dumps(
        {"name": args.name, "orange_group": gid, "relay": ORANGE,
         "members": members}, indent=1))
    log(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
