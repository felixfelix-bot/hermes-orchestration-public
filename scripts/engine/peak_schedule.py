#!/usr/bin/env python3
"""peak_schedule.py — provider time-of-day PRICE factor (peak / off-peak).

The single source of truth for "is this lane expensive right now?". A provider's
peak schedule lives in ``state/fleet/peak_schedule.json`` (deployed to
``~/.hermes/bot/``), with the off-peak public-holiday dates in
``state/fleet/cn_holidays.json``. The router applies this factor to the LANE
PRICE; the dispatch gate then compares that price to its urgency ceiling, so
"dispatch when cheap" needs no clock logic on the dispatch side.

DeepSeek (2026-10-11): peak Mon-Fri 01:00-04:00 & 06:00-10:00 UTC; off-peak
(0.5x) everywhere else, PLUS all weekends and Chinese public holidays (and
adjusted working days, which are weekends -> off-peak by the weekday rule).

Pure + injectable: ``peak_factor(provider, now, schedule=..., holidays=...)`` is
deterministic given its inputs, so it is unit-testable without the clock or disk.
Fail-open: an unknown provider or any load error returns 1.0 (no adjustment) —
the price must never be broken by a bad schedule file.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve()
_BOT = Path(os.path.expanduser("~/.hermes/bot"))

SCHEDULE_NAME = "peak_schedule.json"
HOLIDAY_NAME = "cn_holidays.json"


def _candidates(name: str) -> list[Path]:
    """Search order: env override -> bot dir -> repo state/fleet (module-relative)."""
    env = os.environ.get(f"HERMES_{name.upper().replace('.', '_')}")
    out: list[Path] = []
    if env:
        out.append(Path(env).expanduser())
    out.append(_BOT / name)
    for base in _HERE.parents:
        cand = base / "state" / "fleet" / name
        if cand.parent.is_dir():
            out.append(cand)
            break
    return out


def _load_json(name: str) -> dict:
    for cand in _candidates(name):
        try:
            if cand.is_file():
                data = json.loads(cand.read_text())
                if isinstance(data, dict):
                    return data
        except Exception:
            continue
    return {}


def load_schedule() -> dict:
    """The full schedule document ({providers: {...}}); {} when unavailable."""
    data = _load_json(SCHEDULE_NAME)
    provs = data.get("providers")
    return provs if isinstance(provs, dict) else {}


def load_holidays() -> set[str]:
    """Off-peak calendar dates (YYYY-MM-DD) for the CN calendar; empty on error."""
    data = _load_json(HOLIDAY_NAME)
    dates = data.get("off_peak_dates") or data.get("dates") or []
    return {str(d).strip() for d in dates if str(d).strip()}


def _in_window(hour: int, windows: Any) -> bool:
    """True if ``hour`` falls in any [start, end] window (inclusive end, UTC)."""
    if not isinstance(windows, (list, tuple)):
        return False
    for w in windows:
        try:
            s, e = int(w[0]), int(w[1])
        except (TypeError, ValueError, IndexError):
            continue
        if s <= hour <= e:
            return True
    return False


def peak_factor(
    provider: str,
    now: float | None = None,
    *,
    schedule: dict | None = None,
    holidays: set[str] | None = None,
) -> float:
    """Price multiplier for ``provider`` at ``now`` (epoch seconds; default clock).

    Returns the provider's ``peak_mult`` during a peak window on a peak day (and
    not a public holiday), else ``offpeak_mult``. Unknown providers / missing
    schedule / any error -> 1.0 (no adjustment).
    """
    sched = load_schedule() if schedule is None else schedule
    spec = sched.get(provider) if isinstance(sched, dict) else None
    if not isinstance(spec, dict):
        return 1.0
    try:
        peak_mult = float(spec.get("peak_mult", 1.0))
        offpeak_mult = float(spec.get("offpeak_mult", 1.0))
    except (TypeError, ValueError):
        return 1.0

    ts = time.time() if now is None else float(now)
    dt = datetime.fromtimestamp(ts, timezone.utc)

    # Public holiday -> off-peak (even on a weekday).
    if holidays is None:
        holidays = load_holidays()
    if dt.strftime("%Y-%m-%d") in holidays:
        return offpeak_mult

    days = str(spec.get("days", "mon-sun")).strip().lower()
    if days == "mon-fri" and dt.weekday() >= 5:   # Sat=5, Sun=6 -> off-peak
        return offpeak_mult

    if _in_window(dt.hour, spec.get("peak_windows_utc")):
        return peak_mult
    return offpeak_mult


def is_peak(
    provider: str,
    now: float | None = None,
    *,
    schedule: dict | None = None,
    holidays: set[str] | None = None,
) -> bool:
    """True when ``provider`` is in a billed PEAK window at ``now`` (holiday-aware).

    The single clock predicate for consumers that need the boolean (e.g. the
    z.ai quota peak flag) rather than the multiplier. Unknown provider / error
    -> False.
    """
    sched = load_schedule() if schedule is None else schedule
    spec = sched.get(provider) if isinstance(sched, dict) else None
    if not isinstance(spec, dict):
        return False
    try:
        ts = time.time() if now is None else float(now)
        dt = datetime.fromtimestamp(ts, timezone.utc)
        if holidays is None:
            holidays = load_holidays()
        if dt.strftime("%Y-%m-%d") in holidays:
            return False
        days = str(spec.get("days", "mon-sun")).strip().lower()
        if days == "mon-fri" and dt.weekday() >= 5:
            return False
        return _in_window(dt.hour, spec.get("peak_windows_utc"))
    except Exception:
        return False


def peak_window_and_mult(
    provider: str, *, schedule: dict | None = None
) -> tuple[tuple[int, int] | None, float]:
    """((start, end), peak_mult) for the provider's FIRST peak window.

    (None, 1.0) when the provider has no schedule/window, so a caller can build
    a (peak_hours_utc, peak_mult) pair without hardcoding it.
    """
    sched = load_schedule() if schedule is None else schedule
    spec = sched.get(provider) if isinstance(sched, dict) else None
    if not isinstance(spec, dict):
        return None, 1.0
    wins = spec.get("peak_windows_utc")
    try:
        s, e = int(wins[0][0]), int(wins[0][1])
    except (TypeError, ValueError, IndexError):
        return None, 1.0
    try:
        mult = float(spec.get("peak_mult", 1.0))
    except (TypeError, ValueError):
        mult = 1.0
    return (s, e), mult


def peak_base_rate(provider: str, *, schedule: dict | None = None) -> float | None:
    """The provider's PEAK list rate ($/M) when declared, else None.

    Used so a time-variable lane's price = peak rate x factor (exact), instead of
    discounting a peak/off-peak-blended measured rate (double-count).
    """
    sched = load_schedule() if schedule is None else schedule
    spec = sched.get(provider) if isinstance(sched, dict) else None
    if not isinstance(spec, dict):
        return None
    val = spec.get("base_rate_per_m")
    try:
        return None if val is None else float(val)
    except (TypeError, ValueError):
        return None
