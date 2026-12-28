#!/usr/bin/env python3
"""provision_board_groups.py — one Buzz chat box per kanban board.

For each in-scope board, create (idempotently):
  * an OrangeSync NIP-29 group  `board-<slug>`   (kind 9007; bridge key owner)
  * a matching local strfry group `board-<slug>` (created with the manager key
    so the manager is admin), add members, and record both in
    ~/.hermes/bot/board_groups.json.

It can also rewrite the bridge config (`hermes_ops.json` pairs) and append the
local groups to `~/.hermes/config.yaml` `nostr.groups`.

Usage (on the node running the bridge):
  provision_board_groups.py --list
  provision_board_groups.py --active --apply [--max N] [--write-config]

See docs/PLAN-operator-channel.md §10.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
BOT = HOME / ".hermes" / "bot"
BOARDS = HOME / ".hermes" / "kanban" / "boards"
CONFIG = BOT / "hermes_ops.json"
INVENTORY = BOT / "board_groups.json"
NAK = next((c for c in [os.path.expanduser("~/.local/bin/nak"), "/usr/local/bin/nak",
                        "/usr/bin/nak"] if Path(c).exists()), "nak")
ORANGE = "wss://relay.orangesync.tech"
ACTIVE_STATUSES = {"todo", "ready", "running", "blocked", "review", "scheduled"}


def sh(args: list[str], timeout: int = 45) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def save_json(p: Path, obj) -> None:
    p.write_text(json.dumps(obj, indent=1))


def nsec_path(name: str) -> str:
    return os.path.expanduser(f"~/.hermes/keys/hermes-ops/{name}.nsec")


def active_boards() -> list[str]:
    out = []
    for db in sorted(BOARDS.glob("*/kanban.db")):
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            ph = ",".join("?" for _ in ACTIVE_STATUSES)
            n = conn.execute(
                f"select count(*) from tasks where status in ({ph})",
                tuple(ACTIVE_STATUSES)).fetchone()[0]
            conn.close()
            if n:
                out.append(db.parent.name)
        except sqlite3.Error:
            continue
    return out


def orange_create_event(name: str, bridge_nsec: str) -> None:
    sh([NAK, "event", "-k", "9007", "-t", f"name={name}", "--auth",
        "--sec", bridge_nsec, ORANGE])


def fetch_orange_groups(bridge_nsec: str) -> dict[str, str]:
    """Return {group name: group id} for all OrangeSync groups in one query."""
    raw = subprocess.run(
        [NAK, "req", "--auth", "--sec", bridge_nsec, ORANGE],
        input=json.dumps({"kinds": [39000]}) + "\n",
        capture_output=True, text=True, timeout=60).stdout
    mapping: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        tags = {t[0]: t[1] for t in ev.get("tags", []) if len(t) > 1}
        if tags.get("name") and tags.get("d"):
            mapping.setdefault(tags["name"], tags["d"])
    return mapping


def orange_add_member(group: str, pub: str, bridge_nsec: str) -> None:
    sh([NAK, "event", "-k", "9000", "-t", f"h={group}", "-p", pub, "--auth",
        "--sec", bridge_nsec, ORANGE])


def local_create(slug: str, manager_nsec: str, local_relay: str) -> None:
    sh([NAK, "event", "-k", "9007", "-t", f"h={slug}", "-t", f"name={slug}",
        "--sec", manager_nsec, local_relay])


def local_add_member(slug: str, pub: str, manager_nsec: str, local_relay: str) -> None:
    sh([NAK, "event", "-k", "9000", "-t", f"h={slug}", "-p", pub, "--sec",
        manager_nsec, local_relay])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--boards", nargs="*")
    ap.add_argument("--active", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--write-config", action="store_true")
    args = ap.parse_args()

    cfg = load_json(CONFIG, {})
    inv = load_json(INVENTORY, {"boards": {}})
    bridge_nsec = Path(os.path.expanduser(cfg.get("node_nsec", nsec_path("node-a")))).read_text().strip()
    bridge_pub = sh([NAK, "key", "public", bridge_nsec]).strip()
    manager_nsec = (HOME / ".hermes/profiles/manager/keys/nostr_nsec.txt").read_text().strip()
    manager_pub = sh([NAK, "key", "public", manager_nsec]).strip()
    local_relay = cfg.get("local_relay", "ws://192.0.2.2.43:7780")

    boards = args.boards or (active_boards() if args.active else [])
    if args.max:
        boards = boards[: args.max]

    if not args.apply:
        for b in boards:
            done = "provisioned" if b in inv["boards"] else "pending"
            print(f"{b}: {done}")
        print(f"total {len(boards)} (dry-run; pass --apply)")
        return 0

    pairs = cfg.get("pairs", [])
    existing_names = {p.get("name") for p in pairs}
    missing = [b for b in boards if b not in inv["boards"]]

    # Phase 1: create all OrangeSync groups (fast; no per-group query).
    print(f"creating {len(missing)} OrangeSync groups…")
    for slug in missing:
        orange_create_event(f"board-{slug}", bridge_nsec)
        time.sleep(0.3)
    time.sleep(3)

    # Phase 2: resolve every group id in one query.
    name_to_id = fetch_orange_groups(bridge_nsec)

    # Phase 3: add members, create local groups, record inventory.
    for slug in missing:
        orange_name = f"board-{slug}"
        gid = name_to_id.get(orange_name)
        if not gid:
            print(f"  FAILED to locate OrangeSync group {orange_name}")
            continue
        orange_add_member(gid, bridge_pub, bridge_nsec)
        orange_add_member(gid, manager_pub, bridge_nsec)
        local_name = orange_name
        local_create(local_name, manager_nsec, local_relay)
        local_add_member(local_name, manager_pub, manager_nsec, local_relay)
        local_add_member(local_name, bridge_pub, manager_nsec, local_relay)
        inv["boards"][slug] = {
            "orange_group": gid, "local_group": local_name, "name": orange_name,
            "created_at": int(time.time()),
        }
        save_json(INVENTORY, inv)
        if orange_name not in existing_names:
            pairs.append({"name": orange_name, "orange_group": gid, "local_group": local_name})
            existing_names.add(orange_name)
        print(f"  {orange_name} -> {gid}")

    if args.write_config:
        cfg["pairs"] = pairs
        save_json(CONFIG, cfg)
        # append local groups to nostr.groups in config.yaml
        cpath = HOME / ".hermes" / "config.yaml"
        text = cpath.read_text()
        for info in inv["boards"].values():
            line = f"    - {info['local_group']}\n"
            if line not in text:
                text = text.replace("    - hermes-mgr\n", "    - hermes-mgr\n" + line, 1)
        cpath.write_text(text)
        print(f"wrote {len(pairs)} pairs to hermes_ops.json and updated nostr.groups")

    save_json(INVENTORY, inv)
    print(f"provisioned {len(inv['boards'])} board groups total")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
