#!/usr/bin/env python3
"""router_state.py — single source of truth for flat-router runtime state.

Why this module exists
----------------------
`zai_proxy.py` is executed as ``__main__`` (systemd ``ExecStart … python
zai_proxy.py``), while ``flat_router`` reaches into it with ``import zai_proxy``
(``_resolve``). With no ``sys.modules`` alias those are **two distinct module
objects**: the request handlers mutate ``__main__._provider_health`` /
``_zai_key_health`` / ``_delivery_events``, but the price gate reads the
imported module's copies. The result was a split-brain where a 402 did not price
a lane out, and D-140/D-140+ "cleared/re-admitted" recovery had no effect.

This module owns the mutable routing state and the pure accessors over it. Both
``zai_proxy`` and ``flat_router`` import the *same* objects, so a signal written
anywhere is visible everywhere in the process.

D-138 invariant: funding/health are **price** signals, not delist gates. A
lane that cannot deliver is priced to +inf and routed around; it is never
permanently removed. Recovery here only *re-opens* a lane to the market (bounded
and rate-limited); the market re-benches it on the next failure.

No imports from ``zai_proxy`` (avoids a cycle). Callers that need zai_proxy-only
predicates (e.g. the ollama paywall check) pass them in as callables.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

# ── shared mutable state ────────────────────────────────────────────────────
# provider funding: {name: {"funded": bool, "last_402": ts, ...}}
provider_health: dict[str, dict] = {}
# decayed delivery outcomes: {name: [(ts, ok), ...]}
delivery_events: dict[str, list[tuple[float, bool]]] = {}
# z.ai / per-key circuit breaker + backoff: {name: {...}}
zai_key_health: dict[str, dict] = {}
# when a key transitioned available -> unavailable
key_down_since: dict[str, float] = {}

# Fast outage penalty (D-140++): a failure jumps a lane's price for a short
# window so the router routes around a sudden outage immediately — independent
# of the slower HealthKalman. Fast rise, linear decay.
outage_until: dict[str, float] = {}
outage_factor: dict[str, float] = {}
# Hysteresis: the last provider that successfully served each model, so
# near-equal lanes do not flip-flop.
last_good_provider: dict[str, str] = {}

# Admission control (D-140++): cap concurrent upstream dispatches so a burst
# (cron + gateway + subagents) cannot hammer providers into 429s and bench the
# whole pool. Env-tunable.
MAX_INFLIGHT_TOTAL = int(os.environ.get("ROUTER_MAX_INFLIGHT", "8"))
MAX_INFLIGHT_PER_LANE = int(os.environ.get("ROUTER_MAX_INFLIGHT_PER_LANE", "2"))
_inflight_lock = threading.Lock()
_inflight: dict[str, int] = {}
_inflight_total = 0


def inflight(name: str) -> int:
    return _inflight.get(name, 0)


def admit(name: str, force: bool = False) -> bool:
    """Reserve a dispatch slot for *name*. False when a cap is reached.

    ``force=True`` always reserves (still incrementing the counters so the
    matching :func:`release` stays balanced). Used to exceed the *soft*
    concurrency cap rather than fail a request: the cap smooths bursts, it
    must not turn them into 503s.
    """
    global _inflight_total
    with _inflight_lock:
        if not force:
            if _inflight_total >= MAX_INFLIGHT_TOTAL:
                return False
            if _inflight.get(name, 0) >= MAX_INFLIGHT_PER_LANE:
                return False
        _inflight[name] = _inflight.get(name, 0) + 1
        _inflight_total += 1
        return True


def release(name: str) -> None:
    """Release a dispatch slot reserved by :func:`admit`."""
    global _inflight_total
    with _inflight_lock:
        n = _inflight.get(name, 0)
        if n <= 1:
            _inflight.pop(name, None)
        else:
            _inflight[name] = n - 1
        if _inflight_total > 0:
            _inflight_total -= 1


def reset_inflight() -> None:
    """Clear admission state (tests / shutdown)."""
    global _inflight_total
    with _inflight_lock:
        _inflight.clear()
        _inflight_total = 0

# rate-limit counters (module-level mutable)
last_latch_reset: float = 0.0
last_key_readmit: float = 0.0

# ── tunables (env-overridable) ──────────────────────────────────────────────
DELIVERY_WINDOW_S = float(os.environ.get("ROUTER_DELIVERY_WINDOW_S", "900"))
DELIVERY_HALFLIFE_S = float(os.environ.get("ROUTER_DELIVERY_HALFLIFE_S", "300"))
# Fast outage bump: on a failure, multiply the lane price by OUTAGE_FACTOR for
# OUTAGE_WINDOW_S seconds (linear decay). Env-tunable.
OUTAGE_FACTOR = float(os.environ.get("ROUTER_OUTAGE_FACTOR", "10"))
OUTAGE_WINDOW_S = float(os.environ.get("ROUTER_OUTAGE_WINDOW_S", "30"))
# Hysteresis dead-band: prefer the last-good provider unless another lane is
# cheaper by more than this fraction.
HYSTERESIS_BAND = float(os.environ.get("ROUTER_HYSTERESIS_BAND", "0.15"))
LATCH_RESET_MIN_INTERVAL_S = float(
    os.environ.get("ROUTER_LATCH_RESET_INTERVAL_S", "30"))

# ── empty-200 paid-lane amplifier guard (t_0b25ccf3 D4) ─────────────────────
# An empty 200 from a paid lane is a REAL paid call that produced no content.
# The old handler marked the lane FUNDED+HEALTHY and returned False, so the
# next request re-dialed the same paid lane ("<lane> returned empty 200 —
# retrying next candidate" multiplied paid calls). Record a short per
# (lane, model) backoff and price the pair up so the market routes around it.
EMPTY200_TTL_S = float(os.environ.get("ROUTER_EMPTY200_TTL_S", "300"))
EMPTY200_FACTOR = float(os.environ.get("ROUTER_EMPTY200_FACTOR", "10"))
_empty200: dict[tuple[str, str], float] = {}
KEY_READMIT_MIN_INTERVAL_S = float(
    os.environ.get("ROUTER_KEY_READMIT_INTERVAL_S", "30"))
# A 402'd lane is re-opened to the market only after this cool-down so a
# genuinely unfunded provider (e.g. chutes returning 402 while its shallow
# /models probe still answers 200) is retried at most once per window, not on
# every request.
FUNDING_READMIT_MIN_AGE_S = float(
    os.environ.get("ROUTER_FUNDING_READMIT_MIN_AGE_S", "300"))

PROBE_HEALTH_PATH = os.path.expanduser("~/.hermes/bot/provider_probe.json")
FUNDING_EVENTS = os.path.expanduser("~/.hermes/bot/funding_events.jsonl")


def disabled_flag_path(name: str) -> Path:
    """Filesystem flag path used to manually disable key *name*."""
    return Path.home() / ".hermes" / "bot" / f".key_disabled_{name}"


# ── P2 (t_a653c1b3) auto-flag expiry hook ───────────────────────────────────
# The auto-vs-operator guard and the time bound live with the
# ``.key_disabled_<name>.meta`` sidecar in zai_proxy. Installing just the CLEAR
# here (rather than a second copy of the policy) keeps ONE implementation while
# making this shared gate expiry-aware — flat_router delegates here too, so an
# auto-placed flag past its bound stops gating every consumer. Unset ⇒ the flag
# stays authoritative (conservative for any process that never imported
# zai_proxy).
_expiry_clear_hook = None


def set_expiry_clear_hook(fn) -> None:
    """Install zai_proxy's AUTO-flag expiry clear into the shared gate."""
    global _expiry_clear_hook
    _expiry_clear_hook = fn


def is_manually_disabled(name: str) -> bool:
    """True iff ``.key_disabled_<name>`` is in force. Fails open.

    P2 (t_a653c1b3): an AUTO-placed flag past its time bound is cleared (see
    ``set_expiry_clear_hook``) before the gate answers. An error inside that
    check leaves the answer unchanged — the flag stays authoritative.
    """
    try:
        if not disabled_flag_path(name).exists():
            return False
    except Exception:
        return False
    hook = _expiry_clear_hook
    if hook is not None:
        try:
            if hook(name):
                return False
        except Exception:
            pass
    return True


# ── funding ─────────────────────────────────────────────────────────────────
def is_provider_funded(name: str) -> bool:
    """True if the provider has credits (or is unpriced/unknown → optimistic)."""
    h = provider_health.get(name)
    if not h:
        return True
    return bool(h.get("funded", True))


def mark_unfunded(name: str) -> None:
    """Mark a provider out of credits (402). Prices it +inf until funded again.

    Idempotent: a lane that is already benched does not append another funding
    event (repeated 402s/failed probes would otherwise grow the ledger without
    bound).
    """
    prev = provider_health.get(name) or {}
    provider_health[name] = {"funded": False, "last_402": time.time()}
    record_delivery(name, False)
    if prev.get("funded") is False:
        return
    try:
        with open(FUNDING_EVENTS, "a") as fh:
            fh.write(json.dumps({"ts": time.time(), "provider": name}) + "\n")
    except Exception:
        pass


def mark_funded(name: str) -> None:
    """Mark a provider funded again (successful response)."""
    provider_health[name] = {"funded": True}


# ── decayed delivery health (D-138 price-only signal) ───────────────────────
def record_delivery(name: str, ok: bool) -> None:
    ev = delivery_events.setdefault(name, [])
    ev.append((time.time(), bool(ok)))
    if len(ev) > 256:
        del ev[:-256]
    # Fast outage penalty: a failure prices the lane up immediately; a success
    # clears it. (The HealthKalman handles the slower trend.)
    now = time.time()
    if ok:
        outage_until.pop(name, None)
        outage_factor.pop(name, None)
    else:
        outage_until[name] = now + OUTAGE_WINDOW_S
        outage_factor[name] = OUTAGE_FACTOR


def outage_multiplier(name: str, now: float | None = None) -> float:
    """Fast price multiplier after a failure (1.0 when healthy).

    Linear decay from OUTAGE_FACTOR to 1.0 across OUTAGE_WINDOW_S. Applied on
    top of the graduated `health_pricing_factor` and HealthKalman so a sudden
    outage sheds load within one request instead of waiting for a Kalman.
    """
    now = now if now is not None else time.time()
    u = outage_until.get(name, 0.0)
    if now >= u or OUTAGE_WINDOW_S <= 0:
        return 1.0
    f = outage_factor.get(name, OUTAGE_FACTOR)
    frac = max(0.0, min(1.0, (u - now) / OUTAGE_WINDOW_S))
    return 1.0 + (f - 1.0) * frac


def delivery_stats(name: str) -> tuple[float, int]:
    """Return (decayed_error_rate 0..1, sample_count) for a provider."""
    ev = delivery_events.get(name)
    if not ev:
        return (0.0, 0)
    now = time.time()
    num = den = 0.0
    n = 0
    for ts, ok in ev:
        age = now - ts
        if age > DELIVERY_WINDOW_S:
            continue
        w = 0.5 ** (age / DELIVERY_HALFLIFE_S) if DELIVERY_HALFLIFE_S > 0 else 1.0
        den += w
        if not ok:
            num += w
        n += 1
    if den <= 0.0 or n < 1:
        return (0.0, 0)
    return (num / den, n)


# ── recovery ────────────────────────────────────────────────────────────────
def reset_delivery_latches(reason: str = "") -> bool:
    """Clear decayed delivery latches (rate-limited). Breaks the all-∞ deadlock."""
    global last_latch_reset
    now = time.time()
    if now - last_latch_reset < LATCH_RESET_MIN_INTERVAL_S:
        return False
    last_latch_reset = now
    delivery_events.clear()
    print("[flat-router] cleared delivery latches for recovery "
          f"({reason}) [D-140]", flush=True)
    return True


def probe_healthy_names(max_age_s: float = 900.0, now: float | None = None,
                        require_generation: bool = False) -> set:
    """Provider names whose last fresh probe returned ok. Never raises.

    ``require_generation`` (t_0b25ccf3 D2) additionally demands that the row
    carries ``gen_ok is True`` — i.e. a real tiny GENERATION succeeded, not just
    a cheap ``/models`` 200. A lane whose real dials return 402 (neuralwatt /
    ppq / chutes / openrouter) still answers 200 on ``/models``; a funding
    re-admit must never be granted on that evidence.
    """
    try:
        raw = json.load(open(PROBE_HEALTH_PATH))
        now = now if now is not None else time.time()
        out = set()
        for k, v in raw.items():
            if not isinstance(v, dict):
                continue
            if (now - float(v.get("ts", 0) or 0)) > max_age_s:
                continue
            if not v.get("ok"):
                continue
            if require_generation and v.get("gen_ok") is not True:
                continue
            out.add(k)
        return out
    except Exception:
        return set()


def readmit_stale_funding(min_age_s: float | None = None,
                          probe_healthy=None,
                          now: float | None = None) -> int:
    """Re-open a lane that was benched by a 402 — on GENERATION evidence only.

    D-138 forbids delisting, but a lane priced +inf is never dialed, so it can
    never record the success that would clear the bench — the deadlock. This
    re-admits a `funded=False` lane to the market after a cool-down, but ONLY
    when its proactive probe shows a fresh REAL GENERATION success.

    t_0b25ccf3 D2: the old gate accepted any ``ok`` probe row, and the probe's
    cheap ``/models`` tick answers 200 on a lane whose real dials are 402
    (neuralwatt / ppq / chutes / openrouter). So ``periodic_readmit`` resurrected
    a dead lane every cool-down and burned the candidate budget. When
    ``probe_healthy`` is passed explicitly (tests / callers that already applied
    their own gate) it is honoured verbatim; otherwise the generation-verified
    set is required, and an empty set re-admits NOTHING (fail-closed).
    """
    if min_age_s is None:
        min_age_s = FUNDING_READMIT_MIN_AGE_S
    now = now if now is not None else time.time()
    if probe_healthy is None:
        healthy = probe_healthy_names(now=now, require_generation=True)
    else:
        healthy = set(probe_healthy)
    n = 0
    for name, h in list(provider_health.items()):
        try:
            if h.get("funded", True):
                continue
            if now - float(h.get("last_402", 0) or 0) < min_age_s:
                continue
            if name not in healthy:
                continue
            if is_manually_disabled(name):
                continue
            h["funded"] = True
            h["readmitted_ts"] = now
            n += 1
        except Exception:
            continue
    if n:
        print(f"[flat-router] re-admitted {n} stale probe-healthy funded "
              f"lane(s) [D-140++]", flush=True)
    return n


def readmit_probe_healthy_backoff(paywall_active=None,
                                  probe_healthy=None,
                                  now: float | None = None) -> int:
    """D-140+: re-admit probe-healthy keys whose in-memory backoff is set.

    Preserves manual disables and (when ``paywall_active`` is supplied) the
    ollama paywall flags. Rate-limited.
    """
    global last_key_readmit
    now = now if now is not None else time.time()
    if now - last_key_readmit < KEY_READMIT_MIN_INTERVAL_S:
        return 0
    last_key_readmit = now
    healthy = probe_healthy if probe_healthy is not None else probe_healthy_names(now=now)
    n = 0
    readmitted: list[str] = []
    for name in list(zai_key_health.keys()):
        try:
            if healthy and name not in healthy:
                continue
            if is_manually_disabled(name):
                continue
            if paywall_active is not None and paywall_active(name):
                continue
            h = zai_key_health.get(name)
            if h and not h.get("healthy", True):
                h["healthy"] = True
                h["retry_after"] = 0
                h["consecutive_failures"] = 0
                zai_key_health[name] = h
                readmitted.append(name)
                n += 1
        except Exception:
            continue
    try:
        key_down_since.clear()
    except Exception:
        pass
    if n:
        # t_ec4ad19d: name the lanes. The bare count made the every-30s
        # re-admit churn unattributable — you could see "2 keys" but not WHICH
        # lane came back, or on what evidence. z.ai keys are only eligible at
        # all once provider_probe.py writes them a fresh probe-healthy row
        # (added in the same change); without the names that hand-off was
        # invisible from the journal.
        print(f"[flat-router] re-admitted {n} probe-healthy latched key(s) "
              f"[D-140+]: {', '.join(sorted(readmitted))}", flush=True)
    return n


def recover_all(reason: str = "", paywall_active=None) -> bool:
    """Full all-exhausted recovery: delivery latches + key backoff + funding."""
    cleared = reset_delivery_latches(reason)
    n_keys = readmit_probe_healthy_backoff(paywall_active=paywall_active)
    n_fund = readmit_stale_funding()
    return cleared or n_keys > 0 or n_fund > 0


# Backward-compatible alias for call sites that used the D-140+ name.
reset_all_latches = recover_all


def record_empty_200(name: str, model: str, now: float | None = None) -> None:
    """Note that *name* delivered an empty 200 for *model* (t_0b25ccf3 D4).

    The call was PAID and produced no content; retrying the same pair multiplies
    paid calls. Price the (lane, model) up for a short window so the next
    request routes around it instead of re-dialing it.
    """
    now = now if now is not None else time.time()
    _empty200[(str(name), str(model or ""))] = now + EMPTY200_TTL_S
    record_delivery(name, False)


def empty200_penalty(name: str, model: str, now: float | None = None) -> float:
    """Price multiplier for a (lane, model) that recently returned empty-200.

    1.0 when clean; rises to ``EMPTY200_FACTOR`` immediately after the miss and
    decays linearly to 1.0 over ``EMPTY200_TTL_S``. Never raises.
    """
    try:
        now = now if now is not None else time.time()
        until = _empty200.get((str(name), str(model or "")), 0.0)
        if now >= until or EMPTY200_TTL_S <= 0:
            return 1.0
        frac = max(0.0, min(1.0, (until - now) / EMPTY200_TTL_S))
        return 1.0 + (EMPTY200_FACTOR - 1.0) * frac
    except Exception:
        return 1.0


def empty200_backoffed(name: str, model: str, now: float | None = None) -> bool:
    """True while the (lane, model) pair is in its empty-200 backoff window."""
    try:
        now = now if now is not None else time.time()
        return now < _empty200.get((str(name), str(model or "")), 0.0)
    except Exception:
        return False


def reset_empty200() -> None:
    """Clear the empty-200 backoff state (tests / shutdown)."""
    _empty200.clear()


def periodic_readmit() -> None:
    """Opportunistic self-heal, safe to call on every request.

    Re-admits probe-healthy key backoff and stale probe-healthy funding. Both
    are individually rate-limited, and (unlike ``recover_all``) this does NOT
    clear the decayed delivery latches, so the error-rate signal survives. This
    lets a benched lane return without a proxy restart.
    """
    try:
        readmit_probe_healthy_backoff()
    except Exception:
        pass
    try:
        readmit_stale_funding()
    except Exception:
        pass
