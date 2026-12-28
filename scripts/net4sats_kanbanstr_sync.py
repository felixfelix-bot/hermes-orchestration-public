#!/usr/bin/env python3
"""
net4sats_kanbanstr_sync.py — Full bidirectional sync between local Hermes kanban
and Nostr kanbanstr board.

OUTBOUND (local → Nostr):
  - Read ALL tasks from a board (or all non-empty boards with --all)
  - Map Hermes status → kanbanstr column ID
  - Publish each task as kind 30302 card (replaceable via d-tag)
  - Only re-publish if status or title changed since last sync

INBOUND (Nostr → local):
  - Query kind 30302 events from external maintainers (not our pubkey)
  - Detect status changes and new cards
  - Update local task status if the card moved columns
  - Create shadow tasks for new external cards

Column mapping:
  Hermes todo    → kanbanstr backlog
  Hermes ready   → kanbanstr backlog
  Hermes running → kanbanstr inprogress
  Hermes blocked → kanbanstr blocked (or humanreview if human-gate)
  Hermes done    → kanbanstr done

Usage:
  python3 net4sats_kanbanstr_sync.py [--dry-run] [--board SLUG] [--all]
"""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
BOARDS_DIR = HOME / ".hermes" / "kanban" / "boards"
STATE_DIR = HOME / ".hermes" / "state"
DEFAULT_BOARD_SLUG = "net4sats-mvp"
RELAYS = ["wss://relay.damus.io", "wss://nos.lol", "wss://relay.ngit.dev"]
NAK = str(HOME / ".local" / "bin" / "nak")

# ── Read-only mirror gate (D-121 Phase 2 item 2.4) ──────────────────────────
# The kind-30301 kanbanstr mirror is a READ-ONLY visibility surface. Inbound
# events used to be written straight back into the local kanban.db
# (`UPDATE tasks SET status = ?`), which made Nostr a second writer to a board
# that already has exactly one (the row's owner / the board authority). Two
# writers, one SQLite file, no locking between them — the same class of bug the
# retired kanban.db rsync had.
#
# Inbound writes are now OFF by default and require a deliberate, visible
# opt-in: the `--inbound-writes` flag or KANBANSTR_INBOUND_WRITES=1. Read-only
# is the default because the failure mode of getting this wrong (silently
# reverting a worker's task to `todo` from a stale relay event) is worse than
# the failure mode of getting it right (nothing happens).
INBOUND_WRITES_ENV = "KANBANSTR_INBOUND_WRITES"


def inbound_writes_enabled(cli_flag: bool = False) -> bool:
    """True only with an explicit opt-in (CLI flag or env var)."""
    if cli_flag:
        return True
    return os.environ.get(INBOUND_WRITES_ENV, "").strip().lower() in ("1", "true", "yes", "on")


# Set by main() from the CLI flag so the module-level helper stays pure.
_INBOUND_WRITES_CLI = False

# Status mapping: Hermes → kanbanstr column ID
STATUS_MAP = {
    "todo": "backlog",
    "ready": "backlog",
    "running": "inprogress",
    "blocked": "blocked",
    "done": "done",
    "archived": "done",
}

# Reverse mapping: kanbanstr column ID → Hermes status
REVERSE_STATUS_MAP = {
    "backlog": "todo",
    "inprogress": "running",
    "humanreview": "blocked",
    "blocked": "blocked",
    "done": "done",
}


def get_secret_key():
    env_file = HOME / "nostr-glasses" / "secrets" / ".env"
    try:
        with open(env_file) as f:
            for line in f:
                if "NOSTR_SECRET_KEY" in line and "=" in line:
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if val:
                        return val
    except Exception:
        pass
    return None


def get_my_pubkey(secret_key):
    r = subprocess.run([NAK, "key", "public", secret_key], capture_output=True, text=True, timeout=10)
    return r.stdout.strip()


def list_nonempty_boards():
    """Return all board slugs that have a kanban.db with at least one non-archived task."""
    boards = []
    if not BOARDS_DIR.is_dir():
        return boards
    for name in sorted(os.listdir(str(BOARDS_DIR))):
        db_path = BOARDS_DIR / name / "kanban.db"
        if not db_path.exists():
            continue
        try:
            conn = sqlite3.connect(str(db_path))
            count = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status != 'archived'"
            ).fetchone()[0]
            conn.close()
            if count > 0:
                boards.append(name)
        except sqlite3.Error:
            continue
    return boards


def read_board_tasks(board_slug):
    """Read all tasks from a local board."""
    db_path = BOARDS_DIR / board_slug / "kanban.db"
    if not db_path.exists():
        return []

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, title, body, status, assignee, created_at FROM tasks WHERE status != 'archived' ORDER BY created_at"
    ).fetchall()
    conn.close()

    tasks = []
    for r in rows:
        # Determine if this is a human-gate blocked task
        is_human_gate = False
        if r["status"] == "blocked" and r["body"]:
            is_human_gate = "human-gate" in r["body"].lower() or "review" in r["body"].lower()

        kanbanstr_status = STATUS_MAP.get(r["status"], "backlog")
        if is_human_gate:
            kanbanstr_status = "humanreview"

        tasks.append({
            "id": r["id"],
            "title": r["title"] or "Untitled",
            "status": r["status"],
            "assignee": r["assignee"] or "(unassigned)",
            "kanbanstr_status": kanbanstr_status,
            "body": (r["body"] or "")[:200],
        })
    return tasks


def load_sync_state():
    """Load the last-synced state."""
    state_file = STATE_DIR / "kanbanstr_sync_state.json"
    if state_file.exists():
        try:
            return json.loads(state_file.read_text())
        except (json.JSONDecodeError, IOError):
            pass
    return {}


def save_sync_state(state):
    """Save sync state."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_file = STATE_DIR / "kanbanstr_sync_state.json"
    state_file.write_text(json.dumps(state, indent=2))


def derive_board_id(board_slug):
    """Derive the kanbanstr board ID from the board slug."""
    return f"{board_slug}-board"


def publish_card(secret_key, board_pubkey, board_id, board_slug, task, dry_run=False):
    """Publish or update a task as a kanbanstr 30302 card."""
    d_tag = f"n4s-{task['id']}"

    # Truncate title for Nostr (keep it readable)
    title = task["title"][:120]
    desc = f"Source: {board_slug}/{task['id']}\nStatus: {task['status']}\nAssignee: {task['assignee']}"

    cmd = [
        NAK, "event", "--sec", secret_key,
        "-k", "30302",
        "-d", d_tag,
        "-t", f"title={title}",
        "-t", f"description={desc}",
        "-t", f"a=30301:{board_pubkey}:{board_id}",
        "-t", f"s={task['kanbanstr_status']}",
        "-t", f"rank=0",
    ] + RELAYS

    if dry_run:
        print(f"    [DRY RUN] Would publish: s={task['kanbanstr_status']:12s} {title[:60]}")
        return True

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        combined = (r.stdout + r.stderr).lower()
        return r.returncode == 0 and "success" in combined
    except Exception:
        return False


def publish_board(secret_key, board_pubkey, board_id, board_slug, dry_run=False):
    """Publish the board event (kind 30301) with correct columns.

    nak -t supports multi-element tags via semicolons:
    -t 'col=backlog;Backlog;1' → ['col', 'backlog', 'Backlog', '1']
    """
    # Human-readable title from slug
    display_title = board_slug.replace("-", " ").replace("_", " ").title()
    if not display_title:
        display_title = board_slug

    cmd = [
        NAK, "event", "--sec", secret_key,
        "-k", "30301",
        "-d", board_id,
        "-t", f"title={display_title} Board",
        "-t", f"description=Hermes kanban mirror for {board_slug}. Changes sync both ways.",
        "-t", "col=backlog;Backlog;1",
        "-t", "col=inprogress;In Progress;2",
        "-t", "col=humanreview;Human Review;3",
        "-t", "col=blocked;Blocked;4",
        "-t", "col=done;Done;5",
        "-t", f"p={board_pubkey}",
    ] + RELAYS

    if dry_run:
        print(f"    [DRY RUN] Would publish board event: {board_id}")
        return True

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        combined = (r.stdout + r.stderr).lower()
        return r.returncode == 0 and "success" in combined
    except Exception:
        return False


def query_external_cards(board_pubkey, board_id, my_pubkey):
    """Query Nostr for cards from external maintainers (not our pubkey)."""
    a_tag = f"30301:{board_pubkey}:{board_id}"
    cmd = [NAK, "req", "-k", "30302", "-t", f"a={a_tag}"] + RELAYS

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except Exception:
        return []

    cards = []
    for line in r.stdout.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
            if ev.get("pubkey") == my_pubkey:
                continue  # Skip our own cards

            title = desc = status = dtag = ""
            for tag in ev.get("tags", []):
                if len(tag) >= 2:
                    if tag[0] == "title": title = tag[1]
                    elif tag[0] == "description": desc = tag[1]
                    elif tag[0] == "s": status = tag[1]
                    elif tag[0] == "d": dtag = tag[1]

            cards.append({
                "event_id": ev.get("id", ""),
                "pubkey": ev.get("pubkey", ""),
                "dtag": dtag,
                "title": title or "Untitled",
                "status": status,
                "description": desc,
            })
        except json.JSONDecodeError:
            continue

    return cards


def update_local_task_status(board_slug, dtag, new_kanbanstr_status, allow_writes=None):
    """Update a local task's status based on a kanbanstr column change.

    REFUSES by default: the mirror is read-only (see the gate at the top of this
    file). With no opt-in this logs what it *would* have written and returns
    False without opening the DB for writing.
    """
    if allow_writes is None:
        allow_writes = inbound_writes_enabled(_INBOUND_WRITES_CLI)
    # Parse task ID from d-tag (format: n4s-t_xxxxx)
    if not dtag.startswith("n4s-"):
        return False

    task_id = dtag[4:]
    hermes_status = REVERSE_STATUS_MAP.get(new_kanbanstr_status)
    if not hermes_status:
        return False

    db_path = BOARDS_DIR / board_slug / "kanban.db"
    if not db_path.exists():
        return False

    if not allow_writes:
        row = None
        try:
            ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            row = ro.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            ro.close()
        except Exception:
            pass
        cur = row[0] if row else "?"
        if row and cur != hermes_status:
            print(f"    🔒 READ-ONLY: NOT applying Nostr {new_kanbanstr_status!r} to "
                  f"{task_id} (would be {cur} → {hermes_status}); set "
                  f"{INBOUND_WRITES_ENV}=1 or --inbound-writes to opt in")
        return False

    try:
        conn = sqlite3.connect(str(db_path))
        # Check current status
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            conn.close()
            return False

        if row[0] != hermes_status:
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (hermes_status, task_id))
            conn.commit()
            conn.close()
            print(f"    📥 Updated {task_id}: {row[0]} → {hermes_status} (from Nostr)")
            return True
        conn.close()
    except Exception:
        pass
    return False


def outbound_sync(secret_key, board_pubkey, board_id, board_slug, tasks, state, dry_run=False):
    """Publish all local tasks to Nostr. Only re-publish changed items."""
    board_state = state.setdefault(board_slug, {"outbound": {}, "inbound": {}})
    prev = board_state.get("outbound", {})
    published = 0
    unchanged = 0

    for task in tasks:
        key = task["id"]
        current_sig = f"{task['kanbanstr_status']}|{task['title']}"
        prev_sig = prev.get(key, {}).get("sig", "")

        if current_sig == prev_sig:
            unchanged += 1
            continue

        if publish_card(secret_key, board_pubkey, board_id, board_slug, task, dry_run):
            prev[key] = {"sig": current_sig, "status": task["kanbanstr_status"]}
            published += 1

    board_state["outbound"] = prev
    return published, unchanged


def inbound_sync(board_pubkey, board_id, board_slug, my_pubkey, state, dry_run=False):
    """Check for external changes and apply them locally.

    board_pubkey:       pubkey of the board CREATOR (used in the a-tag query).
                        For boards we own, this equals my_pubkey. For boards
                        created by an external maintainer, this is THEIR pubkey.
    my_pubkey:          our own pubkey (used to filter out self-published cards).
    """
    if dry_run:
        # Dry-run must not make live relay queries — they are slow and would
        # make `--all --dry-run` take 8+ minutes for 47 boards.
        return 0
    external_cards = query_external_cards(board_pubkey, board_id, my_pubkey)
    if not external_cards:
        return 0

    board_state = state.setdefault(board_slug, {"outbound": {}, "inbound": {}})
    prev_inbound = board_state.get("inbound", {})
    updated = 0
    new_external = 0

    for card in external_cards:
        key = card["dtag"] or card["event_id"]
        prev_status = prev_inbound.get(key, {}).get("status", "")

        if card["status"] != prev_status:
            # Status changed externally
            if key.startswith("n4s-") and not dry_run:
                if update_local_task_status(board_slug, key, card["status"]):
                    updated += 1
            elif not prev_status:
                # New external card
                new_external += 1
                print(f"    📥 New external card: [{card['status']}] {card['title'][:60]}")
                print(f"       From: {card['pubkey'][:16]}...")
                print(f"       Desc: {card['description'][:80]}")

        prev_inbound[key] = {"status": card["status"], "title": card["title"]}

    board_state["inbound"] = prev_inbound
    return updated + new_external


def sync_board(secret_key, my_pubkey, board_slug, board_id, state, dry_run=False):
    """Run a full sync cycle for a single board.

    We publish every board ourselves, so the board creator's pubkey is always
    our own pubkey. We pass it as a DISTINCT variable (board_creator_pubkey)
    so the inbound path's two roles stay clear:
      - board_creator_pubkey: whose a-tag cards live under (the board owner)
      - my_pubkey:            whose cards to filter out (ours, to avoid echoes)
    Keeping them as separate variables makes the intent explicit and lets a
    future caller override the creator (e.g. mirroring a board we didn't make)
    without touching inbound_sync's signature.
    """
    print(f"\n{'═' * 50}")
    print(f"Board: {board_slug}  (kanbanstr id: {board_id})")
    print(f"{'═' * 50}")

    total_published = 0
    total_inbound = 0

    # We are the board creator for every board we publish.
    board_creator_pubkey = my_pubkey

    # Step 1: Publish board event (ensure columns exist)
    print("  ── Publishing board event ──")
    if publish_board(secret_key, board_creator_pubkey, board_id, board_slug, dry_run):
        print(f"  ✅ Board event published ({board_id})")
    else:
        print(f"  ⚠️  Board event publish failed (may already exist)")

    # Step 2: Read local tasks
    tasks = read_board_tasks(board_slug)
    print(f"\n  ── Local tasks: {len(tasks)} ──")
    by_status = {}
    for t in tasks:
        by_status.setdefault(t["kanbanstr_status"], []).append(t)
    for status, items in sorted(by_status.items()):
        print(f"    {status:15s}: {len(items)}")

    if not tasks:
        print("  (empty board — skipping card sync)")
        return 0, 0

    # Step 3: Outbound sync (cards carry a-tag pointing at board_creator_pubkey)
    print(f"\n  ── Outbound sync ──")
    published, unchanged = outbound_sync(
        secret_key, board_creator_pubkey, board_id, board_slug, tasks, state, dry_run
    )
    print(f"    Published/updated: {published}")
    print(f"    Unchanged: {unchanged}")
    total_published += published
    # Step 4: Inbound sync
    # board_creator_pubkey (defined above, line ~396) is the pubkey that
    # published the board event — the a-tag references 30301:<creator_pubkey>:<board_id>.
    # For boards we own it equals my_pubkey; kept as a distinct variable so
    # future external-creator boards can override it without touching this call.
    print(f"\n  ── Inbound sync ──")
    inbound_count = inbound_sync(
        board_creator_pubkey, board_id, board_slug, my_pubkey, state, dry_run
    )
    print(f"    External changes: {inbound_count}")
    total_inbound += inbound_count

    return total_published, total_inbound


def main():
    parser = argparse.ArgumentParser(
        description="Sync Hermes kanban boards to Nostr kanbanstr"
    )
    parser.add_argument(
        "--board", default=DEFAULT_BOARD_SLUG,
        help=f"Board slug to sync (default: {DEFAULT_BOARD_SLUG})"
    )
    parser.add_argument(
        "--board-id", default=None,
        help="Kanbanstr board ID (default: derived from slug as '{slug}-board')"
    )
    parser.add_argument(
        "--all", action="store_true",
        help="Sync all non-empty boards (overrides --board)"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what would be published without actually publishing"
    )
    parser.add_argument(
        "--inbound-writes", action="store_true",
        help="DANGER: allow inbound Nostr events to write back into the local "
             "kanban.db (makes Nostr a second writer). Off by default — the "
             "mirror is read-only."
    )
    args = parser.parse_args()

    global _INBOUND_WRITES_CLI
    _INBOUND_WRITES_CLI = bool(args.inbound_writes)

    secret_key = get_secret_key()
    if not secret_key:
        print("ERROR: No NOSTR_SECRET_KEY found in ~/nostr-glasses/secrets/.env")
        sys.exit(1)

    my_pubkey = get_my_pubkey(secret_key)
    if not my_pubkey:
        print("ERROR: Could not derive pubkey from secret key")
        sys.exit(1)

    print(f"Pubkey: {my_pubkey}")
    print(f"Relays: {', '.join(RELAYS)}")
    if args.dry_run:
        print("MODE: DRY RUN (no events will be published)")
    if _INBOUND_WRITES_CLI or inbound_writes_enabled():
        print("MODE: INBOUND WRITES ENABLED — Nostr events will mutate the local "
              "kanban.db (second writer; D-121 P2 read-only invariant broken)")
    else:
        print("MODE: READ-ONLY mirror (inbound Nostr→kanban.db writes disabled)")

    # Determine which boards to sync
    if args.all:
        boards = list_nonempty_boards()
        if not boards:
            print("No non-empty boards found. Nothing to sync.")
            return
        print(f"\nSyncing {len(boards)} non-empty board(s): {', '.join(boards)}")
        board_list = [(slug, derive_board_id(slug)) for slug in boards]
    else:
        board_id = args.board_id or derive_board_id(args.board)
        board_list = [(args.board, board_id)]

    # Load shared state (keyed by board slug)
    state = load_sync_state()

    grand_published = 0
    grand_inbound = 0

    for board_slug, board_id in board_list:
        published, inbound = sync_board(
            secret_key, my_pubkey, board_slug, board_id, state, args.dry_run
        )
        grand_published += published
        grand_inbound += inbound

    # Save state
    if not args.dry_run:
        save_sync_state(state)

    # Summary
    print(f"\n{'═' * 50}")
    print(f"SUMMARY: {len(board_list)} board(s) processed")
    if grand_published > 0 or grand_inbound > 0:
        print(f"✅ Synced: {grand_published} outbound, {grand_inbound} inbound")
    else:
        print("✅ All in sync — no changes")


if __name__ == "__main__":
    main()
