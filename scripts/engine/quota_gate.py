#!/usr/bin/env python3
"""quota_gate.py — DEPRECATED shim. Delegates to dispatch-gate.sh.

The admission decision was consolidated into `dispatch-gate.sh`, which gates
provider-agnostically from the proxy's /v1/dispatch_gate. This shim keeps older
callers working: exit 0 = proceed, exit 1 = skip this tick. It names NO z.ai key
(the retired z.ai courtesy key is gone; the fleet's own key is 'ours').

Usage:
    python3 quota_gate.py                # silent when allowed
    python3 quota_gate.py --verbose      # print the gate reason
    python3 quota_gate.py --min-session N --min-token N   # accepted, ignored
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


def _dispatch_gate() -> Path | None:
    override = os.environ.get("DISPATCH_GATE_BIN")
    if override and Path(override).is_file():
        return Path(override)
    here = Path(__file__).resolve().parent
    candidates = (
        here / "dispatch-gate.sh",
        Path.home() / ".hermes" / "scripts" / "dispatch-gate.sh",
        Path.home() / ".hermes" / "profiles" / "manager" / "scripts" / "dispatch-gate.sh",
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--min-session", type=int, default=None,
                    help="ignored (kept for compatibility)")
    ap.add_argument("--min-token", type=int, default=None,
                    help="ignored (kept for compatibility)")
    ap.add_argument("--verbose", action="store_true")
    args, _unknown = ap.parse_known_args(argv)

    gate = _dispatch_gate()
    if gate is None:
        return 0  # fail-open: no gate available = do not block the cron
    try:
        r = subprocess.run([str(gate)], capture_output=True, text=True, timeout=60)
    except Exception:  # noqa: BLE001
        return 0  # fail-open on gate execution error
    detail = (r.stderr or r.stdout).strip()
    if r.returncode != 0:
        print(detail or "quota gate: blocked", file=sys.stderr)
        return 1
    if args.verbose:
        print(detail or "quota gate: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
