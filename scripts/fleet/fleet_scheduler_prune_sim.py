#!/usr/bin/env python3
"""Demonstrate, in-process and read-only, what the t_a65c116c pruning does to
CobradorWave's *real* pre-restart state file.

Why this exists
---------------
`_prune_state()` is called at the END of `tick()`, and `tick()` returns early
when a freeze marker is present (ESTOP / .fleet_quarantine / .dispatch_frozen).
CobradorWave is currently ESTOP'd, so restarting the unit there reloads the
fixed code and releases the memory, but it does NOT shrink the 4.97 MB state
file — no live tick ever reaches the prune. This script answers the remaining
question without lifting the operator's ESTOP and without touching the real
state: it loads a COPY of the pre-restart file and runs the module's own
`_prune_state` over it.

Nothing is written to the live tree and nothing is published: the module is
imported with HERMES_HOME pointed at a scratch dir, and the only side effect is
in-process mutation of an in-memory dict.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
SRC = Path(sys.argv[2] if len(sys.argv) > 2 else "node-a-state-pre-restart.json").resolve()

os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="prune-sim-")
sys.path.insert(0, str(REPO / "scripts" / "fleet"))
import fleet_scheduler as fs  # type: ignore  # noqa: E402


def counts(state: dict) -> dict:
    claims = state.get("claims") or {}
    return {
        "tasks": len(state.get("tasks") or {}),
        "claims_tids": len(claims),
        "claim_entries": sum(len(v) for v in claims.values() if isinstance(v, list)),
        "advertised": len(state.get("advertised") or {}),
        "running": len(state.get("running") or {}),
        "hold_denied": len(state.get("hold_denied") or {}),
    }


def encoded_bytes(state: dict) -> int:
    # same encoding as fleet_scheduler._write()
    return len(json.dumps(state, indent=1).encode())


state = json.loads(SRC.read_text())
before = counts(state)
before_bytes = encoded_bytes(state)
on_disk = SRC.stat().st_size

# The real call sequence on a live tick: _prune_state() runs `_prune_claims()`
# at its tail and also bounds running/hold_denied.
fs._prune_state(state, time_now := __import__("time").time())
after = counts(state)
after_bytes = encoded_bytes(state)

print("module caps:")
print(f"  _MAX_STATE_TASKS = {fs._MAX_STATE_TASKS}")
print(f"  _MAX_CLAIMS      = {fs._MAX_CLAIMS}   (_CLAIM_TTL {fs._CLAIM_TTL}s, _TASK_TTL {fs._TASK_TTL}s)")
print(f"  FLEET_MAX_CLAIM_ENTRIES = {getattr(fs.fq, 'FLEET_MAX_CLAIM_ENTRIES', '?')}")
print()
print(f"source file: {SRC}")
print(f"  on-disk bytes : {on_disk:>10,}")
print(f"  re-encoded    : {before_bytes:>10,}   {before}")
print(f"after _prune_state(now={time_now:.0f}):")
print(f"  re-encoded    : {after_bytes:>10,}   {after}")
print()
print(f"reduction: {on_disk - after_bytes:,} bytes "
      f"({100 * (on_disk - after_bytes) / on_disk:.1f}% smaller)")
