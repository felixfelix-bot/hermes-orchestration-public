#!/usr/bin/env python3
"""zai-quota-gate.py — DEPRECATED shim. Delegates to dispatch-gate.sh.

The gate was consolidated into `dispatch-gate.sh`, which admits dispatch
provider-agnostically from the proxy's /v1/dispatch_gate (it names NO z.ai key).
This shim keeps older callers working and preserves the legacy JSON contract:

    {"allowed": bool, "reason": str, "active_key": "ours"|null}

Exit 0 = allowed, 1 = blocked. The retired z.ai courtesy key is never
referenced; the fleet's own z.ai key is 'ours' (2026-09-21).

Usage:
  python3 zai-quota-gate.py            # JSON verdict on stdout
  python3 zai-quota-gate.py --reason   # same; accepted for compatibility
"""
from __future__ import annotations

import json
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


def check() -> tuple[dict, int]:
    gate = _dispatch_gate()
    if gate is None:
        # Fail-open to match the old "no data = optimistic" behaviour.
        return {"allowed": True, "reason": "dispatch-gate-missing-optimistic",
                "active_key": None}, 0
    try:
        r = subprocess.run([str(gate)], capture_output=True, text=True, timeout=60)
    except Exception as exc:  # noqa: BLE001
        return {"allowed": True, "reason": f"dispatch-gate-error-optimistic: {exc}",
                "active_key": None}, 0
    allowed = r.returncode == 0
    lines = [ln for ln in (r.stderr or r.stdout).strip().splitlines() if ln.strip()]
    reason = lines[-1] if lines else ("allowed" if allowed else "blocked")
    # `ours` is the only z.ai key; surface it when the decision was quota-based.
    active = "ours" if ("z.ai quota" in reason or "quota" in reason.lower()) else None
    return {"allowed": allowed, "reason": reason, "active_key": active}, (0 if allowed else 1)


def main(argv: list[str]) -> int:
    # `--reason` was an old "explain" flag; the JSON verdict always carries the
    # reason, so it is accepted and ignored.
    result, rc = check()
    print(json.dumps(result))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
