#!/usr/bin/env python3
"""router_queue.py — bounded request queue + congestion pricing for the router.

2026-10-11 (pr/dispatch-offload-queue): when the market is momentarily unable to
serve (every lane priced +inf / dialing last-resort), the proxy should HOLD the
request and retry at a sustainable rate instead of returning 503 immediately.
This module owns that queue and the congestion signal it produces:

  * ``depth()``            — waiters currently queued.
  * ``try_acquire()`` / ``release()`` — bounded admission (max_queue_depth).
  * ``wait_for_deliverable(select_fn, ...)`` — poll ``select_fn`` for a
    deliverable candidate with backoff up to ``max_wait_s``; returns the
    candidate list on success or ``None`` on timeout.
  * ``congestion_mult()``  — 1.0 → ceiling as the queue fills, so the router's
    reported price RISES with load and FALLS as it empties. ``flat_router``
    multiplies a lane's effective price by it, so the dispatch gate naturally
    sheds at high congestion.

Config: ``state/fleet/router_queue.json`` (deployed to ``~/.hermes/bot/``).
Fail-open: any error → disabled (depth 0, mult 1.0), never raise into routing.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

_BOT = Path(os.path.expanduser("~/.hermes/bot"))
_CFG_NAME = "router_queue.json"

DEFAULTS = {
    "enabled": True,
    "max_queue_depth": 50,
    "max_wait_s": 30.0,
    "backoff_s": 1.5,
    "apply_to_caller_class": ["internal"],
    "congestion": {"enabled": True, "gain": 2.0, "ceiling": 8.0},
}


def _load() -> dict:
    for cand in (_BOT / _CFG_NAME, *_repo_candidates()):
        try:
            if cand.is_file():
                d = json.loads(cand.read_text())
                if isinstance(d, dict):
                    merged = dict(DEFAULTS)
                    merged.update(d)
                    return merged
        except Exception:
            continue
    return dict(DEFAULTS)


def _repo_candidates():
    for base in Path(__file__).resolve().parents:
        cand = base / "state" / "fleet" / _CFG_NAME
        if cand.parent.is_dir():
            yield cand
            break


_lock = threading.Lock()
_depth = 0

# Cache the config for a short window so a per-request read isn't on the hot path.
_CFG: dict | None = None
_CFG_TS = 0.0
_CFG_TTL = 30.0


def _cfg() -> dict:
    global _CFG, _CFG_TS
    now = time.time()
    if _CFG is None or now - _CFG_TS > _CFG_TTL:
        _CFG = _load()
        _CFG_TS = now
    return _CFG


def depth() -> int:
    return _depth


def enabled() -> bool:
    try:
        return bool(_cfg().get("enabled", True))
    except Exception:
        return False


def try_acquire() -> bool:
    """Reserve a queue slot. False when the queue is full (caller serves direct)."""
    global _depth
    try:
        cfg = _cfg()
        if not cfg.get("enabled", True):
            return False
        if _depth >= int(cfg.get("max_queue_depth", 50)):
            return False
    except Exception:
        return False
    with _lock:
        _depth += 1
    return True


def release() -> None:
    global _depth
    with _lock:
        if _depth > 0:
            _depth -= 1


def congestion_mult() -> float:
    """1.0 → ceiling as the queue fills; 1.0 when disabled or empty."""
    try:
        cong = _cfg().get("congestion") or {}
        if not cong.get("enabled", True):
            return 1.0
        maxd = max(1, int(_cfg().get("max_queue_depth", 50)))
        frac = min(1.0, _depth / maxd)
        mult = 1.0 + float(cong.get("gain", 2.0)) * frac
        return min(mult, float(cong.get("ceiling", 8.0)))
    except Exception:
        return 1.0


def _is_deliverable(cands) -> bool:
    import math
    for c in cands or ():
        if getattr(c, "name", None) == "fallback":
            continue
        try:
            if math.isfinite(float(getattr(c, "effective_cost", float("inf")))):
                return True
        except (TypeError, ValueError):
            continue
    return False


def wait_for_deliverable(
    select_fn: Callable[..., Any],
    *,
    model: str,
    caller_class: str = "internal",
    deadline: float | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
):
    """Poll ``select_fn(model=..., caller_class=...)`` until a deliverable
    candidate appears or the wait budget expires. Returns the candidate list, or
    ``None`` on timeout / when the caller class is not queued.

    Bounds the wait with the queue depth so a burst cannot spawn unbounded
    waiters (over the cap the caller is served directly by the existing path).
    """
    cfg = _cfg()
    classes = cfg.get("apply_to_caller_class") or ["internal"]
    if caller_class not in classes:
        return None
    if deadline is None:
        deadline = now_fn() + float(cfg.get("max_wait_s", 30.0))
    backoff = float(cfg.get("backoff_s", 1.5))
    if not try_acquire():
        return None  # queue full → serve direct (never 503 on congestion)
    try:
        while True:
            try:
                cands = select_fn(model=model, caller_class=caller_class)
            except Exception:
                cands = None
            if _is_deliverable(cands):
                return cands
            if now_fn() >= deadline:
                return None
            sleep_fn(backoff)
            backoff = min(backoff * 2.0, 8.0)
    finally:
        release()
