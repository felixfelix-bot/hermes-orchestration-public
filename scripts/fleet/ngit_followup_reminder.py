#!/usr/bin/env python3
"""ngit_followup_reminder.py — periodic operator reminder (ngit signing + nosigner).

Emits a short status message the Hermes cron delivers to the operator (Signal
DM). It follows up on the items that are blocked on operator action, so they
don't get lost. Content mirrors docs/HANDOVER-ngit-signing-nosigner.md.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

BOT = Path.home() / ".hermes" / "bot"

# Blocked-on-operator items (the reminder's core).
OPERATOR_ACTIONS = [
    "Amber: reveal/export the OLD identity nsec (or an nbunksec) + revoke the stale "
    "Amber session — unblocks the 21 kind-5 retractions (§30/§36).",
    "Provide a bunker:// URI whose signer is npub1x677 (36bdeb23…) for the current "
    "ngit maintainer identity (§30.1) — needed to strip plaintext nsec everywhere.",
]

# Pending fleet tasks (for context).
PENDING = [
    "ngit mirror is behind: grasp `main` vs GitHub `main` — push GitHub→ngit (grasp + relays).",
    "ngit CI: upstream PR OpenTollGate/tollgate-module-basic-go#393 (.ngit/act/workflows/go-ci.yml); "
    "reconcile with the bridge's `.ngit/act/workflows/test.yml`.",
    "gh-ngit-ci-bridge: verify it completes (was `activating`); it signs with the plaintext "
    "`~/.hermes/.ngit-new-key` — migrate to a bunker/nosigner.",
    "Signing hygiene: strip plaintext `nostr.nsec` from repo `.git/config`s.",
    "nosigner: harden + upstream PR OpenTollGate/tollgate-infrastructure-kit#6; operator install "
    "via the curl|bash installer.",
]


def _probe(summary: bool = False) -> dict:
    """Best-effort live facts so the reminder is not stale."""
    facts: dict = {}
    try:
        qc = json.loads((BOT / "quota_clock_state.json").read_text())
        facts["quota_anchors"] = len(qc)
    except Exception:
        pass
    try:
        hk = json.loads((BOT / "health_kalman.json").read_text())
        facts["lanes_tracked"] = len(hk)
    except Exception:
        pass
    return facts


def message() -> str:
    lines = ["📌 ngit signing + nosigner — follow-up (needs your input)", ""]
    lines.append("Blocked on you:")
    lines += [f"  • {a}" for a in OPERATOR_ACTIONS]
    lines.append("")
    lines.append("Pending fleet tasks:")
    lines += [f"  • {p}" for p in PENDING]
    lines.append("")
    lines.append("Reply to this to action any of the above; full detail: "
                 "hermes-orchestration/docs/HANDOVER-ngit-signing-nosigner.md")
    return "\n".join(lines)


if __name__ == "__main__":
    print(message())
