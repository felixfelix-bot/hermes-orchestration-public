#!/usr/bin/env python3
"""off_peak_dispatch — dispatch queued heavy tasks when the PRICE is cheap enough.

No clock logic (2026-10-11, pr/peak-price-dispatch): the router's
``/v1/dispatch_gate`` is the single "is it cheap to run now?" decision — it
compares the market price to the urgency ceiling from
``state/fleet/dispatch_budget.yaml`` (``batch`` = strictest). This tool simply
asks for the ``batch`` verdict and un-blocks deferred heavy tasks only when the
gate says the price clears that ceiling. Peak/off-peak lives in the price, so
there is nothing to schedule here.

Scans kanban boards for deferred tasks (blocked with a ``quota_*`` reason) and
dispatches them when the gate is open.

Usage:
  python3 off_peak_dispatch.py                        # dry-run
  python3 off_peak_dispatch.py --board fips --execute  # actually dispatch
  python3 off_peak_dispatch.py --all-boards --execute
"""

from __future__ import annotations
import json
import subprocess
import sys
import urllib.request

ROUTER = "http://localhost:9099"


def check_dispatch_gate(urgency: str = "batch") -> dict:
    """Ask the router's price-based dispatch gate for the urgency verdict.

    Returns the gate JSON (``can_dispatch`` = market price <= the urgency
    ceiling). Fails CLOSED (defer) when the router is unreachable — this tool
    only un-blocks deferrable work, so an unknown price must not spawn it.
    """
    try:
        req = urllib.request.Request(
            f"{ROUTER}/v1/dispatch_gate?urgency={urgency}")
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read())
        if isinstance(data, dict):
            return data
        return {"can_dispatch": False, "reason": "gate_bad_payload"}
    except Exception as e:
        return {"can_dispatch": False, "reason": f"gate_unreachable:{e}"}


def get_deferred_tasks(board: str) -> list[dict]:
    """Get tasks deferred due to quota on a specific board."""
    try:
        result = subprocess.run(
            f"hermes kanban --board {board} list --status blocked",
            shell=True, capture_output=True, text=True, timeout=30
        )
        tasks = []
        for line in result.stdout.splitlines():
            if "quota_" in line.lower():
                # Parse task ID and title from kanban output
                parts = line.strip().split(None, 2)
                if len(parts) >= 2:
                    tasks.append({"id": parts[0], "title": parts[1] if len(parts) > 2 else ""})
        return tasks
    except Exception:
        return []


def dispatch_task(board: str, task_id: str):
    """Unblock and dispatch a single task."""
    try:
        subprocess.run(
            f"hermes kanban --board {board} unblock {task_id}",
            shell=True, capture_output=True, text=True, timeout=15
        )
        print(f"  Unblocked {task_id} on {board}")
        return True
    except Exception as e:
        print(f"  Failed to unblock {task_id}: {e}")
        return False


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Off-peak heavy task dispatcher")
    parser.add_argument("--board", help="Specific board to scan")
    parser.add_argument("--all-boards", action="store_true", help="Scan all boards")
    parser.add_argument("--execute", action="store_true", help="Actually dispatch (default: dry-run)")
    args = parser.parse_args()
    
    # The router's price-based gate is the only decision: is a deferrable
    # (`batch`) task affordable right now? Peak/off-peak is already in the price.
    gate = check_dispatch_gate("batch")
    can = bool(gate.get("can_dispatch"))
    print(f"dispatch_gate(batch): {'OPEN' if can else 'DEFER'} — {gate.get('reason')}")
    if not can:
        print("Price above the batch ceiling — deferring heavy tasks to a cheaper window")
        sys.exit(0)
    
    # Determine which boards to scan
    boards = [args.board] if args.board else []
    if args.all_boards or not boards:
        # Get all boards
        try:
            result = subprocess.run(
                "ls ~/.hermes/kanban/boards/", shell=True,
                capture_output=True, text=True, timeout=5
            )
            boards = result.stdout.strip().splitlines()
        except Exception:
            boards = ["fips", "infrastructure", "admin", "tollgate"]
    
    if not boards:
        print("No boards found")
        sys.exit(1)
    
    for board in boards:
        tasks = get_deferred_tasks(board)
        if not tasks:
            print(f"No deferred tasks on {board}")
            continue
        
        print(f"\n{board}: {len(tasks)} deferred tasks")
        for t in tasks:
            print(f"  {t['id']}: {t['title']}")
            if args.execute:
                dispatch_task(board, t["id"])
            else:
                print(f"    (dry-run — use --execute to dispatch)")


if __name__ == "__main__":
    main()
