#!/usr/bin/env python3
"""zai_ours_recovery_guard.py — alert if the z.ai 'ours' key fails to recover
after its quota window resets (Phase M3).

`key_health` backoff only clears on the next SUCCESS, so a lane can stay
`exhausted` past its reset silently. This guard flags the "should have
recovered but didn't" state: `ours` unhealthy AND weekly usage below the lock
threshold AND not actively backing off.

Usage: zai_ours_recovery_guard.py [--strict]   (exit 1 on alert with --strict)
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

HOME = Path.home()
STATE = HOME / ".hermes/bot/zai_state.json"
USAGE = HOME / ".hermes/bot/zai_usage.db"
WEEKLY_LOCK_PCT = 60  # matches _WINDOW_THRESHOLDS["weekly"]["ours"]


def should_alert(healthy: bool, weekly_pct: float, backoff_until: float, now: float) -> bool:
    """True when the key is down but should be serving (post-reset)."""
    if healthy:
        return False
    if weekly_pct >= WEEKLY_LOCK_PCT:
        return False          # legitimately capped; wait for the window reset
    if backoff_until and backoff_until > now:
        return False          # actively retrying
    return True               # below threshold, not backing off -> should be healthy


def read_state() -> dict:
    st: dict = {}
    try:
        st = json.loads(STATE.read_text())
    except Exception:
        pass
    healthy, backoff = True, 0.0
    try:
        c = sqlite3.connect(f"file:{USAGE}?mode=ro", uri=True)
        row = c.execute(
            "SELECT healthy, backoff_until FROM key_health WHERE key_name='ours'"
        ).fetchone()
        if row:
            healthy = bool(row[0])
            backoff = float(row[1] or 0)
    except Exception:
        pass
    weekly = 0.0
    for k in ("weekly_used_pct", "ours_weekly_pct", "token_pct"):
        if st.get(k) is not None:
            weekly = float(st.get(k) or 0)
            break
    return {"healthy": healthy, "weekly_pct": weekly, "backoff_until": backoff}


def main(argv: list[str]) -> int:
    now = time.time()
    d = read_state()
    alert = should_alert(d["healthy"], d["weekly_pct"], d["backoff_until"], now)
    if alert:
        print(f"zai-ours-recovery: ALERT — 'ours' unhealthy but weekly="
              f"{d['weekly_pct']:.0f}% < {WEEKLY_LOCK_PCT}% and not backing off "
              f"(should have recovered)")
    else:
        print(f"zai-ours-recovery: ok (healthy={d['healthy']} "
              f"weekly={d['weekly_pct']:.0f}%)")
    return 1 if (alert and "--strict" in argv) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
