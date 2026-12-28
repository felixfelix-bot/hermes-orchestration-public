#!/usr/bin/env python3
"""lane-capacity-staleness — alert when capacity evidence is stale/implausible.

Two sources, freshest wins:
  * `lane_capacity_live.json` — the live overlay written every 15m from the
    router /quota (lane_capacity_refresh.py). When fresh, it IS the current
    evidence and the static seed's age is irrelevant.
  * `lane_capacity.json` — the static seed. Only its age matters when no fresh
    live overlay exists.

Alerts when the effective evidence is older than MAX_AGE_H, or every included
pool in it reads remaining=0. Zero-token, no-agent. Silent when healthy.
State: ~/.hermes/bot/lane_capacity_health.json.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

BOT = Path(os.path.expanduser("~/.hermes/bot"))
_PATH_ENV = os.environ.get("LANE_CAPACITY_PATH")
CANDIDATES = (
    [Path(_PATH_ENV)] if _PATH_ENV else [
        BOT / "lane_capacity.json",
        Path(__file__).resolve().parents[2] / "state" / "fleet" / "lane_capacity.json",
    ]
)
LIVE = Path(os.environ.get("LANE_CAPACITY_LIVE", str(BOT / "lane_capacity_live.json")))
STATE = Path(os.environ.get("LANE_CAPACITY_STATE", str(BOT / "lane_capacity_health.json")))
MAX_AGE_H = float(os.environ.get("LANE_CAPACITY_MAX_AGE_H", "72"))


def _age_h(path: Path | None, now: float) -> float | None:
    if path is None or not path.is_file():
        return None
    return (now - path.stat().st_mtime) / 3600.0


def _pools(path: Path | None) -> tuple:
    """(included_names, zero_remaining_names) for a capacity file; (None, None) if unreadable."""
    if path is None or not path.is_file():
        return None, None
    try:
        lanes = json.loads(path.read_text()).get("lanes") or {}
    except Exception:
        return None, None
    incl = [n for n, d in lanes.items()
            if isinstance(d, dict) and d.get("kind") == "subscription"]
    zero = [n for n in incl if lanes[n].get("remaining") in (0, 0.0)]
    return incl, zero


def check(path: Path | None, max_age_h: float, live_path: Path | None = None,
          now: float | None = None) -> tuple:
    """(age_hours, live_age_hours, issues). Pure/testable.

    A live overlay younger than max_age_h (and non-empty) suppresses the
    static-age alarm and supplies the plausibility evidence.
    """
    now = time.time() if now is None else now
    age = _age_h(path, now)
    live_age = _age_h(live_path, now)
    lincl, lzero = _pools(live_path)
    fresh_live = bool(lincl) and live_age is not None and live_age <= max_age_h

    issues: list[str] = []
    if fresh_live:
        incl, zero = lincl, lzero
        src = f"live overlay ({live_age:.1f}h)"
    else:
        if path is None or not path.is_file():
            issues.append("lane_capacity.json not found")
        elif age is not None and age > max_age_h:
            issues.append(
                f"lane_capacity.json is {age:.1f}h old (> {max_age_h:.0f}h) and "
                f"no fresh live overlay — run lane_capacity_refresh.py")
        incl, zero = _pools(path)
        src = f"static seed ({age:.1f}h)" if age is not None else "static seed"

    if incl and zero and len(zero) == len(incl):
        issues.append(
            f"all {len(incl)} included lanes in {src} show remaining=0 "
            f"({', '.join(sorted(zero))}) — likely stale")
    return age, live_age, issues


def main() -> int:
    path = next((p for p in CANDIDATES if p.is_file()), None)
    age, live_age, issues = check(path, MAX_AGE_H, LIVE)
    ok = not issues
    try:
        STATE.write_text(json.dumps(
            {"ts": int(time.time()), "ok": ok, "age_hours": age,
             "live_age_hours": live_age, "issues": issues}, indent=2))
    except Exception:
        pass
    if ok:
        return 0
    print("LANE-CAPACITY STALENESS: " + "; ".join(issues))
    return 1


if __name__ == "__main__":
    sys.exit(main())
