#!/usr/bin/env python3
"""edge_trigger.py — act only on state transitions (ADR-003, §34).

Polling watchers that alert every tick waste CPU and spam the operator. This
helper records the last value per key and returns True only when it **changes**
(edge), with an optional re-arm after a cooldown. Pure stdlib.

Usage:
    from edge_trigger import changed
    if changed("wr632ax-alive", is_up):
        notify("router came online" if is_up else "router went down")
"""
from __future__ import annotations

import json
import time
from pathlib import Path

STATE_PATH = Path.home() / ".hermes" / "bot" / "edge_trigger_state.json"


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _save(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=1))
    except Exception:
        pass


def changed(key: str, value, *, state_path: Path | None = None,
            now: float | None = None, cooldown_s: float = 0.0,
            initial: bool = False) -> bool:
    """True when *value* differs from the stored value for *key*.

    *initial*: whether the **first** observation counts as a change (default
    False — the first observation just seeds state, so a watcher doesn't fire a
    spurious alert on startup). *cooldown_s*: suppress re-firing within the
    window even if the value oscillates.
    """
    now = now if now is not None else time.time()
    p = state_path or STATE_PATH
    state = _load(p)
    rec = state.get(key)
    if rec is None:
        state[key] = {"value": value, "ts": now}
        _save(p, state)
        return bool(initial)
    if rec.get("value") == value:
        return False
    if cooldown_s and (now - float(rec.get("ts", 0))) < cooldown_s:
        return False
    state[key] = {"value": value, "ts": now}
    _save(p, state)
    return True


if __name__ == "__main__":  # pragma: no cover
    import sys
    key = sys.argv[1] if len(sys.argv) > 1 else "test"
    val = sys.argv[2] if len(sys.argv) > 2 else "1"
    print(changed(key, val))
