#!/usr/bin/env python3
"""kalman_state.py — durable snapshot/restore for the in-memory Kalman filters.

The router's ``PriceKalman`` / ``ConsumptionKalman`` / ``DemandKalman`` state
normally lives only in process memory. A restart or proxy switch therefore
resets ``base_rate``/``velocity``/covariance to the seed values. This module
serializes that state to an atomic JSON file and restores it on startup.

It is not the history store: ``zai_usage.db`` (``api_calls`` +
``kalman_samples``) remains the append-only source of truth. This file is the
small, fast state vector snapshot that makes a restart/failover continuous.

WS2A. Never raises on read; a broken snapshot must not block startup.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

DEFAULT_PATH = Path(os.environ.get(
    "HERMES_KALMAN_STATE", Path.home() / ".hermes" / "bot" / "kalman_state.json"))

_PRICE = "price_kalman"
_CONSUMPTION = "consumption_kalman"


def leader_epoch() -> int:
    """Current lease epoch (set by the router lease/root watcher)."""
    try:
        return int(os.environ.get("HERMES_LEADER_EPOCH", "0"))
    except (TypeError, ValueError):
        return 0


def snapshot(providers: dict, epoch: int | None = None) -> dict:
    """Return a JSON-safe snapshot of every provider's filter state.

    ``providers`` is the router registry shape:
    ``{name: {"price_kalman": PriceKalman, "consumption_kalman": ...}}``.
    """
    out = {
        "version": 1,
        "ts": int(time.time()),
        "leader_epoch": int(epoch if epoch is not None else leader_epoch()),
        "providers": {},
    }
    for name, prov in (providers or {}).items():
        if not isinstance(prov, dict):
            continue
        entry: dict = {}
        for key in (_PRICE, _CONSUMPTION):
            obj = prov.get(key)
            to_state = getattr(obj, "to_state", None)
            if callable(to_state):
                try:
                    entry[key] = to_state()
                except Exception:
                    continue
        if entry:
            out["providers"][str(name)] = entry
    return out


def write_state(providers: dict, path: str | os.PathLike | None = None,
                epoch: int | None = None) -> dict:
    """Atomically write a snapshot. Returns the snapshot that was written."""
    p = Path(path or DEFAULT_PATH).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    state = snapshot(providers, epoch=epoch)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(p)
    return state


def read_state(path: str | os.PathLike | None = None) -> dict | None:
    """Read a snapshot; return None when missing/corrupt (never raises)."""
    p = Path(path or DEFAULT_PATH).expanduser()
    try:
        data = json.loads(p.read_text())
        if isinstance(data, dict) and isinstance(data.get("providers"), dict):
            return data
    except Exception:
        pass
    return None


def state_age_s(state: dict | None, now: float | None = None) -> float | None:
    if not isinstance(state, dict):
        return None
    try:
        return max(0.0, float(now if now is not None else time.time())
                   - float(state.get("ts") or 0))
    except (TypeError, ValueError):
        return None


def apply_state(providers: dict, state: dict | None) -> dict:
    """Restore filter objects from a snapshot into ``providers``.

    Creates the registry entry when absent. Broken per-provider state is
    skipped so one bad row cannot block startup.
    """
    if not isinstance(state, dict):
        return providers
    from consumption_kalman import ConsumptionKalman
    from price_kalman import PriceKalman

    for name, entry in (state.get("providers") or {}).items():
        if not isinstance(entry, dict):
            continue
        target = providers.setdefault(str(name), {})
        price = entry.get(_PRICE)
        if isinstance(price, dict):
            try:
                target[_PRICE] = PriceKalman.from_state(price)
            except Exception:
                pass
        consumption = entry.get(_CONSUMPTION)
        if isinstance(consumption, dict):
            try:
                target[_CONSUMPTION] = ConsumptionKalman.from_state(consumption)
            except Exception:
                pass
    return providers
