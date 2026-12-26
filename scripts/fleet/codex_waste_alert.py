#!/usr/bin/env python3
"""codex_waste_alert — the OPPOSITE of a burn alert.

Fires (non-zero exit => a no_agent cron alarm to the operator) when the OpenAI /
Codex weekly window is about to reset with most of its capacity UNUSED — i.e. we
are paying for a reservation (spatial/vision/cross-family review) that is about
to expire wasted. Silent while the window is healthy, exhausted, or far from
reset.

Policy knobs live in ~/.hermes/bot/codex_waste_policy.json (config-as-code):
  { "enabled": true, "within_hours": 6.0, "used_pct_below": 60.0 }
Kill switch: ~/.hermes/bot/.disable_codex_waste_alert
"""
from __future__ import annotations

import json
import os
import sys
import time

BOT = os.path.expanduser("~/.hermes/bot")
QUOTA = os.path.join(BOT, "codex_quota.json")
POLICY = os.path.join(BOT, "codex_waste_policy.json")
KILL = os.path.join(BOT, ".disable_codex_waste_alert")
DEFAULTS = {"enabled": True, "within_hours": 6.0, "used_pct_below": 60.0}


def load_policy(path: str = POLICY) -> dict:
    p = dict(DEFAULTS)
    try:
        p.update(json.load(open(path)))
    except Exception:
        pass
    return p


def load_quota(path: str = QUOTA) -> dict | None:
    try:
        return json.load(open(path))
    except Exception:
        return None


def evaluate(quota: dict | None, policy: dict, now: float) -> tuple[bool, str]:
    """(is_waste, message). Pure and testable."""
    if not policy.get("enabled", True):
        return False, ""
    if not quota:
        return False, ""
    reset_at = float(quota.get("reset_at") or 0)
    used = float(quota.get("used_pct") or 0)
    if reset_at <= 0:
        return False, ""
    hours_left = (reset_at - now) / 3600.0
    if hours_left < 0 or hours_left > float(policy["within_hours"]):
        return False, ""
    if used >= float(policy["used_pct_below"]):
        return False, ""
    wasted = max(0.0, 100.0 - used)
    return True, (f"OpenAI/Codex weekly window resets in {hours_left:.1f}h with only "
                  f"{used:.0f}% used ({wasted:.0f}% about to be WASTED). Spend it on "
                  f"spatial/vision/review work, or reconsider the reservation.")


def main(argv: list[str] | None = None) -> int:
    if os.path.exists(KILL):
        return 0
    ok, msg = evaluate(load_quota(), load_policy(), time.time())
    if ok:
        print(msg)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
