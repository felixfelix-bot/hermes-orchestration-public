"""dispatch_gate.py — Kalman-gated kanban dispatch decision (P5.1).

Pure, side-effect-free decision function for the ``/v1/dispatch_gate`` proxy
endpoint.  Implements the three-dimension gate from
``docs/IMPL-SPEC-kalman-dispatch-gate.md`` (v1 quota gate + v2 hardware gate):

    DIMENSION 1 — Hardware availability (binary, checked first)
        Board present?  node-b reachable?  Lock free?
        → NO  : HOLD, re-check next tick.
        → YES : escalate, relax the price gate (scarcity override).

    DIMENSION 2 — Quota sufficiency (predictive, hardware-scaled margin)
        Will either key exhaust within the task budget?
        Safety margin scales with hardware blast radius:
        none=2x, board=4x, dual_board=6x, node-b=3x.
        → enough headroom : proceed.
        → tight           : try flash downgrade (0.3x) before holding.

    DIMENSION 3 — Price optimization (informational)
        Peak-hour 3x multiplier reported; never blocks on its own.
        When hardware is present during peak, ``scarcity_override=True``
        ("a board in hand beats waiting").

This module does NO I/O and holds NO global state — every signal (quota
snapshot, burn-rate predictions, hardware probe result) is passed in as an
argument so the decision is fully deterministic and unit-testable.  The proxy
endpoint (``zai_proxy.py``) gathers live state and calls :func:`evaluate_dispatch`.
"""
from __future__ import annotations

import math
from typing import Any

__all__ = [
    "TASK_PROFILES",
    "HARDWARE_SAFETY_MARGIN",
    "FLASH_BUDGET_FACTOR",
    "FLASH_DOWNGRADE_MODEL",
    "DURATION_MINUTES",
    "QUOTA_USED_HOLD_PCT",
    "DEFAULT_HARDWARE_REQ",
    "DEFAULT_TASK_TYPE",
    "MIN_EFFECTIVE_PRICE",
    "DEFAULT_QUOTA_TOTAL",
    "normalize_task_type",
    "resolve_task_profile",
    "build_hardware_info",
    "concurrent_burn_tokens",
    "model_reachable",
    "MODEL_PROVIDERS",
    "DEFAULT_MODEL_FALLBACKS",
    "DEFAULT_DISPATCH_BUDGET",
    "resolve_price_ceiling",
    "evaluate_dispatch",
]


# ── constants ────────────────────────────────────────────────────────────────

#: Task type → ``{model, budget_mult}``.  The five spec types
#: (mechanical/coding/research/review/docs) are authoritative; the four legacy
#: aliases (reasoning/chat/simple) preserve the pre-P5.1 models so existing
#: callers keep working unchanged.
#:
#: 2026-10-02 (t_a8866a04): re-pointed off the PHANTOM ids ``glm-4.5-flash`` /
#: ``glm-4.5-air`` / ``glm-4.5``. No lane in ``flat_router.PROVIDER_MODELS``
#: declares them, so a request naming one could only ever return a PERMANENT,
#: non-retryable 503. They now name the DECLARED successors directly — the cheap
#: rung ``glm-5.3-flash`` and the mid rung ``glm-5.2`` — rather than relying on
#: the client-facing alias shim. Internal defaults must name canonical declared
#: ids; ``registry-audit.py`` ratchets this.
TASK_PROFILES: dict[str, dict[str, Any]] = {
    # ── spec table (IMPL-SPEC §3) ────────────────────────────────────────────
    "mechanical": {"model": "glm-5.3-flash", "budget_mult": 0.25},
    "coding":     {"model": "glm-5.2",        "budget_mult": 1.0},
    "research":   {"model": "glm-5.2",        "budget_mult": 2.5},
    "review":     {"model": "glm-5.2",        "budget_mult": 0.5},
    "docs":       {"model": "glm-5.3-flash", "budget_mult": 0.5},
    # ── legacy aliases (kept for backward compatibility) ─────────────────────
    "reasoning":  {"model": "glm-5.2",        "budget_mult": 2.0},
    "chat":       {"model": "glm-5.2",        "budget_mult": 0.5},
    "simple":     {"model": "glm-5.3-flash", "budget_mult": 0.25},
}

DEFAULT_TASK_TYPE: str = "coding"

#: Model used by the quota-pressure flash downgrade (§Decision Logic). Hoisted
#: to module scope so ``registry-audit.py`` can ratchet it: the downgrade
#: rewrites the request's model to this literal, so an undeclared value is the
#: same permanent-503 class as any other internal default naming a phantom.
FLASH_DOWNGRADE_MODEL: str = "glm-5.3-flash"

#: Which providers can serve each profile model. The gate's quota check is about
#: the z.ai *subscription* keys; it says nothing about whether the z.ai lane is
#: actually reachable at the router (a key can have quota headroom while every
#: z.ai provider is exhausted/priced out — 2026-09-20). When the caller supplies
#: ``reachable_providers``, a model is only recommendable if one of its
#: providers is in that set.
#:
#: Keys must be DECLARED models (t_a8866a04); the phantom spellings
#: ``glm-4.5`` / ``glm-4.5-flash`` / ``glm-4.5-air`` were re-pointed to their
#: declared successors.
MODEL_PROVIDERS: dict[str, tuple[str, ...]] = {
    "glm-5.2":       ("ours", "friend"),
    "glm-5.3-flash": ("ours", "friend"),
}

#: Ordered reachable alternatives when the preferred model's providers are
#: unreachable. DeepSeek/OpenCode lanes are the fleet's cheap non-z.ai fallback.
#: 2026-09-27 (pr/ds-v41-consolidation): the legacy ``deepseek/deepseek-v4-flash``
#: id was dropped — it is now an ALIAS of the V4.1 canonical, so listing both was
#: a self-referential duplicate rung that could recommend the older spelling.
#: 2026-10-02 (t_a8866a04): the first rung ``glm-4.5-flash`` was re-pointed to
#: its declared successor ``glm-5.3-flash``.
DEFAULT_MODEL_FALLBACKS: tuple[str, ...] = (
    "glm-5.3-flash",
    "deepseek/deepseek-flash",
)


def model_reachable(model: str | None, reachable_providers: frozenset[str] | None) -> bool:
    """True when ``model`` can be served given the reachable provider set.

    Unknown models (no entry in :data:`MODEL_PROVIDERS`) are treated as reachable
    — the caller's provider set already filtered what can serve; we only refuse to
    *recommend* a model whose known providers are all unreachable.
    ``reachable_providers is None`` disables the check (back-compat).
    """
    if model is None or reachable_providers is None:
        return True
    providers = MODEL_PROVIDERS.get(model)
    if providers is None:
        return True
    return any(p in reachable_providers for p in providers)

#: Safety margin per hardware requirement (v2 §Hardware Kalman Margin Logic).
#: Multiplier applied to the task budget to compute required headroom.
HARDWARE_SAFETY_MARGIN: dict[str, float] = {
    "none":       2.0,   # software: 2x budget headroom
    "board":      4.0,   # single board: flash + test takes time
    "dual_board": 6.0,   # two boards: harder to coordinate
    "node-b":       3.0,   # remote: network adds variance
}

DEFAULT_HARDWARE_REQ: str = "none"

#: Flash downgrade uses ~30% of the full task budget (spec §Decision Logic).
FLASH_BUDGET_FACTOR: float = 0.3

#: A key at/above this used-pct is treated as exhausted and skipped entirely.
QUOTA_USED_HOLD_PCT: float = 95.0

#: Estimated wall-clock minutes per hardware sub-task (v2 §Duration Impact).
DURATION_MINUTES: dict[str, int] = {
    "flash":      10,   # pio upload + verify
    "capture":    20,   # serial capture window
    "throughput": 15,   # tx/rx test cycle
    "handshake":  60,   # two-node integration test
}
_DEFAULT_DURATION_MINUTES: int = 15

#: Floor for effective price (ADR-004 — effective price is ALWAYS > 0).
MIN_EFFECTIVE_PRICE: float = 0.001

#: z.ai flat-rate quota per key (tokens / 5h window).
DEFAULT_QUOTA_TOTAL: int = 2_000_000

#: Per-urgency willingness-to-pay ceiling in $/M effective (2026-09-28
#: operator directive: quota is a PRICE signal, not a behaviour gate). The
#: dispatcher dispatches when the market's cheapest reachable lane is at or
#: below the ceiling and requeues otherwise — it never withholds because a
#: z.ai quota window is spent.
#:
#:   urgent/now  -> None  (uncapped: pay a premium to unblock)
#:   soon        -> 0.50  (free/expiring quota and cheap PAYGO pass;
#:                         premium lanes wait for a cheaper window)
#:   defer       -> 0.05  (free/flat-rate lanes only)
#:   batch       -> 0.02  (free/flat-rate only, strictest)
#:
#: "Don't leave quota on the table": the router's sunk-cost + time-decay model
#: prices idle quota near zero, so free capacity always clears the `soon`
#: ceiling and is chosen ahead of PAYGO. This table only bounds *spend*; it
#: never re-introduces a quota veto. Overridable from
#: `state/fleet/dispatch_budget.yaml` (deployed by role 59).
DEFAULT_DISPATCH_BUDGET: dict[str, float | None] = {
    "urgent": None,
    "soon":   0.50,
    "defer":  0.05,
    "batch":  0.02,
}

#: Urgency vocabulary -> budget bucket. Both the fleet's kanban urgency
#: ('now'/'soon'/'defer'/'batch') and the proxy's legacy tour
#: ('urgent'/'standard'/'background') map onto the same four buckets.
_URGENCY_BUCKET: dict[str, str] = {
    "now": "urgent", "urgent": "urgent", "high": "urgent",
    "soon": "soon", "standard": "soon", "normal": "soon", "medium": "soon",
    "defer": "defer", "low": "defer",
    "batch": "batch", "background": "batch",
}


def resolve_price_ceiling(
    urgency: str | None,
    budget: dict[str, float | None] | None = None,
) -> float | None:
    """Return the $/M price ceiling for an urgency, or ``None`` for uncapped.

    *budget* is a ``{urgent, soon, defer, batch}`` mapping (from
    ``state/fleet/dispatch_budget.yaml``); missing/None falls back to
    :data:`DEFAULT_DISPATCH_BUDGET`. Unknown urgencies take the ``soon``
    bucket (the conservative normal-work default), never uncapped.
    """
    table = budget or DEFAULT_DISPATCH_BUDGET
    bucket = _URGENCY_BUCKET.get((urgency or "soon").strip().lower(), "soon")
    value = table.get(bucket, DEFAULT_DISPATCH_BUDGET.get(bucket))
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return DEFAULT_DISPATCH_BUDGET.get(bucket)


# ── helpers ──────────────────────────────────────────────────────────────────


def normalize_task_type(task_type: str | None) -> str:
    """Map a (possibly unknown) task type to a canonical profile key.

    Unknown / empty / ``None`` values fall back to :data:`DEFAULT_TASK_TYPE`
    (``"coding"``) — the conservative default per spec §Safety Properties #4.

    >>> normalize_task_type("research")
    'research'
    >>> normalize_task_type("nonsense")
    'coding'
    >>> normalize_task_type(None)
    'coding'
    """
    if not task_type or task_type not in TASK_PROFILES:
        return DEFAULT_TASK_TYPE
    return task_type


def resolve_task_profile(task_type: str | None) -> dict[str, Any]:
    """Return ``{model, budget_mult}`` for a task type (defaults to coding)."""
    return TASK_PROFILES[normalize_task_type(task_type)]


def _hardware_available(hardware_req: str, state: dict[str, Any] | None) -> bool:
    """Dimension 1: is the required hardware present and free RIGHT NOW?"""
    if hardware_req == "none":
        return True
    hs = state or {}
    lock_free = hs.get("lock_status") == "free"
    if hardware_req == "board":
        return bool(hs.get("board_present")) and lock_free
    if hardware_req == "dual_board":
        return hs.get("board_count", 0) >= 2 and lock_free
    if hardware_req == "node-b":
        return bool(hs.get("node-b_reachable"))
    # Unknown hardware requirement — fail open (treat as software).
    return True


def build_hardware_info(
    hardware_req: str,
    state: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build the ``hardware`` response object from a probe result.

    ``state`` is whatever the proxy gathered from the board watcher, the lock
    monitor JSON, and the node-b reachability check.  Missing signals degrade
    to safe defaults (absent / unknown).
    """
    hs = state or {}
    available = _hardware_available(hardware_req, hs)
    return {
        "required": hardware_req,
        "available": available,
        "board_present": bool(hs.get("board_present", False)),
        "board_id": hs.get("board_id"),
        "lock_status": hs.get("lock_status", "unknown"),
        "queue_depth": int(hs.get("queue_depth", 0)),
        "estimated_wait_minutes": int(hs.get("estimated_wait_minutes", 0)),
    }


def concurrent_burn_tokens(
    hardware_req: str,
    task_subtype: str | None,
    burn_rate_pct_per_hour: dict[str, float],
    quota_total: int,
) -> float:
    """Extra headroom for quota burned by OTHER tasks during a hardware task.

    Hardware tasks run for a known wall-clock duration (flash=10 min, …).
    While the board is busy, the rest of the fleet keeps burning quota, so the
    gate must reserve room for that concurrent burn on top of the task's own
    budget.  Uses the worst-case (max) burn rate of the two keys.

    Software tasks (``hardware_req == "none"``) add nothing.
    """
    if hardware_req == "none":
        return 0.0
    duration_min = DURATION_MINUTES.get(task_subtype or "", _DEFAULT_DURATION_MINUTES)
    duration_hours = duration_min / 60.0
    burn = max(
        burn_rate_pct_per_hour.get("ours", 0.0),
        burn_rate_pct_per_hour.get("friend", 0.0),
        0.0,
    )
    return (burn / 100.0) * quota_total * duration_hours


def _scarcity_factor(quota_used_pct: float) -> float:
    """Deterministic ramp: 1.0 below 50%, → 2.0 at 100% (matches price_kalman)."""
    return 1.0 + max(0.0, (quota_used_pct - 50.0) / 50.0)


def _candidates_with_headroom(
    quota: dict[str, dict[str, Any]],
    required_headroom: float,
) -> list[str]:
    """Keys that are healthy, under the hold threshold, and have headroom."""
    out = []
    for key in ("ours", "friend"):
        kq = quota.get(key, {})
        if not kq.get("healthy", True):
            continue
        if kq.get("used_pct", 0.0) >= QUOTA_USED_HOLD_PCT:
            continue
        if kq.get("remaining", 0.0) >= required_headroom:
            out.append(key)
    return out


# ── main decision ────────────────────────────────────────────────────────────


def evaluate_dispatch(
    *,
    estimated_tokens: int,
    task_type: str,
    hardware_req: str = DEFAULT_HARDWARE_REQ,
    task_subtype: str | None = None,
    quota: dict[str, dict[str, Any]],
    burn_rate_pct_per_hour: dict[str, float],
    converged_rates: dict[str, float],
    is_peak: bool = False,
    peak_mult: float = 1.0,
    quota_total: int = DEFAULT_QUOTA_TOTAL,
    min_effective_price: float = MIN_EFFECTIVE_PRICE,
    hardware_state: dict[str, Any] | None = None,
    reachable_providers: frozenset[str] | None = None,
    model_fallbacks: tuple[str, ...] = DEFAULT_MODEL_FALLBACKS,
    market: dict[str, Any] | None = None,
    price_ceiling_per_m: float | None = None,
    urgency: str | None = None,
    budget: dict[str, float | None] | None = None,
) -> dict[str, Any]:
    """Three-dimension dispatch-gate decision (pure, deterministic).

    Parameters
    ----------
    estimated_tokens:
        Caller's estimate of tokens the task will consume (pre-multiplier).
    task_type:
        One of :data:`TASK_PROFILES`; unknown → coding.
    hardware_req:
        ``none`` / ``board`` / ``dual_board`` / ``node-b``.
    quota:
        ``{"ours": {"used_pct", "remaining", "healthy"}, "friend": {...}}``.
    burn_rate_pct_per_hour:
        ``{"ours": float, "friend": float}`` — from cached Kalman predictions.
    converged_rates:
        ``{"ours": $/M, "friend": $/M}`` — converged PriceKalman base rates.
    hardware_state:
        Probe result from the proxy (board watcher + lock monitor + node-b).

    Returns
    -------
    dict
        Full gate response with every field from impl-spec v1 + v2.
    """
    # ── 0. resolve profile ───────────────────────────────────────────────────
    profile = resolve_task_profile(task_type)
    model: str | None = profile["model"]
    budget_mult = profile["budget_mult"]
    task_budget = estimated_tokens * budget_mult

    # ── 1. hardware gate (Dimension 1 — binary, first) ────────────────────────
    hardware = build_hardware_info(hardware_req, hardware_state)
    hw_available = hardware["available"]

    # ── 2. price gate (Dimension 2, 2026-09-28) ──────────────────────────────
    # The router's price is the decision. When the caller supplies a `market`
    # quote (the proxy's default), quota is already encoded as price: a drained
    # key is priced to +inf and the market routes around it, so a spent z.ai
    # window can never hold the board. Without a quote (rollback / legacy
    # callers) the pre-2026-09-28 quota-headroom path below runs unchanged.
    margin = HARDWARE_SAFETY_MARGIN.get(hardware_req, HARDWARE_SAFETY_MARGIN["none"])
    burn_extra = concurrent_burn_tokens(
        hardware_req, task_subtype, burn_rate_pct_per_hour, quota_total)

    ceiling = (
        price_ceiling_per_m
        if price_ceiling_per_m is not None
        else resolve_price_ceiling(urgency, budget)
    )
    downgraded = False
    can_dispatch = False
    reason = ""
    chosen_lane: str | None = None
    chosen_provider: str | None = None
    market_price: float | None = None
    all_inf = False

    if not hw_available:
        # Dimension 1 fail → hard hold, regardless of price/quota.
        can_dispatch = False
        model = None
        reason = (
            f"hardware_unavailable: {hardware_req} required but not present/free"
        )
    elif market is not None:
        # ── PRICE PATH — the market is the only decision variable ────────────
        try:
            market_price = float(market.get("effective_price_per_m"))
        except (TypeError, ValueError):
            market_price = float("inf")
        all_inf = bool(market.get("all_inf")) or not math.isfinite(market_price)
        chosen_lane = market.get("best_lane")
        chosen_provider = market.get("best_provider")
        best_model = market.get("best_model")
        # Deliverability trust (2026-10-03): the market quote carries an explicit
        # `deliverable` verdict derived by the SAME predicate the executor's
        # candidate walk uses for finite lanes (flat_router.deliverability_of).
        # Default True when the caller supplies no verdict (older quote
        # producers / tests) so the price path never regresses to a hard hold on
        # a quote that predates this field.
        deliverable = bool(market.get("deliverable", True))
        dreason = ""
        try:
            dreason = str((market.get("deliverability") or {}).get("reason") or "")
        except Exception:
            dreason = ""
        if all_inf:
            can_dispatch = False
            model = None
            # A HOLD must never name a lane (2026-10-04, round-1 review finding
            # 2): a caller-supplied quote can carry `best_lane` while pricing
            # everything to +inf, and reporting it would tell the caller to
            # dispatch on a lane that cannot deliver.
            chosen_lane = None
            chosen_provider = None
            reason = (
                "all lanes priced out (+inf): no deliverable lane — requeue "
                "with backoff (no board lock)"
            )
        elif not deliverable:
            # The price ranking cannot be trusted (a single suspiciously-cheap
            # finite lane, the exact phantom-ALLOW shape). HOLD rather than
            # ALLOW a lane the executor would skip.
            can_dispatch = False
            model = None
            # Never name an untrusted lane (2026-10-04, round-1 review finding
            # 2): the acceptance is "an undeliverable lane can never be
            # chosen_lane", and quote_for_models is not the only quote
            # producer. Clear the provider too (round-2 review): naming a
            # provider is naming the lane that serves it.
            chosen_lane = None
            chosen_provider = None
            reason = (
                f"market priced but not deliverable: {dreason or 'thin lane'}"
            )
        elif ceiling is not None and market_price > ceiling:
            can_dispatch = False
            model = None
            reason = (
                f"cheapest lane ${market_price:.4f}/M is above the "
                f"${ceiling:.4f}/M ceiling for urgency="
                f"{(urgency or 'soon')}: wait for a cheaper window"
            )
        else:
            can_dispatch = True
            model = best_model or model
            downgraded = bool(best_model and best_model != profile["model"])
            _ceil = "uncapped" if ceiling is None else f"${ceiling:.4f}/M"
            reason = (
                f"market price ok: {chosen_provider or chosen_lane or 'lane'} "
                f"@ ${market_price:.4f}/M (model={model}, ceiling={_ceil})"
            )
    else:
        # ── LEGACY QUOTA PATH — rollback only (see .disable_price_dispatch_gate)
        required_headroom = task_budget * margin + burn_extra
        candidates = _candidates_with_headroom(quota, required_headroom)
        if candidates:
            can_dispatch = True
            reason = (
                f"sufficient headroom ({candidates[0]} key) "
                f"with {margin:g}x margin"
            )
        else:
            # Flash downgrade before holding (spec §Decision Logic).
            flash_budget = task_budget * FLASH_BUDGET_FACTOR
            flash_required = flash_budget * margin + burn_extra
            flash_candidates = _candidates_with_headroom(quota, flash_required)
            if flash_candidates:
                model = FLASH_DOWNGRADE_MODEL
                downgraded = True
                can_dispatch = True
                task_budget = flash_budget
                reason = (
                    f"downgraded to flash due to quota pressure "
                    f"({flash_candidates[0]} key)"
                )
            else:
                can_dispatch = False
                model = None
                reason = (
                    f"both keys will exhaust within task budget even with "
                    f"flash ({margin:g}x margin)"
                )

    # ── 2b. legacy reachability guard (only when no market quote was given) ──
    # Quota headroom on the z.ai keys does NOT mean the z.ai lane is reachable:
    # the router can price the whole pool to +inf while the subscription still
    # reports remaining budget. In the price path the market quote already
    # encodes reachability (an unreachable lane is +inf / absent), so this
    # guard only applies to the legacy quota path.
    if market is None and can_dispatch and not model_reachable(model, reachable_providers):
        model = None
        for cand in model_fallbacks:
            if model_reachable(cand, reachable_providers):
                model = cand
                downgraded = True
                reason = (
                    f"preferred model unreachable (providers exhausted); "
                    f"downgraded to {cand}"
                )
                break
        if model is None:
            can_dispatch = False
            reason = "no reachable model (all providers for the profile are exhausted)"

    # ── 3. price / scarcity (Dimension 3 — informational + override) ─────────
    scarcity_override = (
        hardware_req != "none"
        and hw_available
        and is_peak
        and can_dispatch
    )
    used_ours = quota.get("ours", {}).get("used_pct", 0.0)
    used_friend = quota.get("friend", {}).get("used_pct", 0.0)
    max_used_pct = max(used_ours, used_friend, 0.0)
    if market_price is not None and math.isfinite(market_price):
        # The market already priced in scarcity/peak/time-decay; report it as-is
        # (floored at the ADR-004 minimum) instead of re-deriving a second price.
        scarcity = 1.0
        effective_price = max(market_price, min_effective_price)
    else:
        scarcity = _scarcity_factor(max_used_pct)
        base_price = converged_rates.get("ours", 0.001)
        effective_price = max(base_price * peak_mult * scarcity, min_effective_price)
    predicted_cost = (
        effective_price * task_budget / 1_000_000 if task_budget else 0.0
    )

    # ── hours-until-exhaustion (from cached burn-rate predictions) ───────────
    hours_until: dict[str, float | None] = {}
    burn_out: dict[str, float] = {}
    for key in ("ours", "friend"):
        burn = burn_rate_pct_per_hour.get(key, 0.0)
        burn_out[key] = round(burn, 1)
        used = quota.get(key, {}).get("used_pct", 0.0)
        hours_until[key] = round((100.0 - used) / burn, 1) if burn > 0 else None

    return {
        "can_dispatch": can_dispatch,
        "reason": reason,
        "recommended_model": model,
        "chosen_lane": chosen_lane,
        "chosen_provider": chosen_provider,
        "all_inf": all_inf,
        # Deliverability verdict (2026-10-03): None on the legacy quota path
        # (no market quote); a bool on the price path so the caller/dashboard
        # can distinguish "priced but untrusted" from "no lane at all".
        "deliverable": (bool(market.get("deliverable", True))
                        if market is not None else None),
        "price_ceiling_per_m": ceiling,
        "effective_price_per_m": round(effective_price, 6),
        "predicted_cost": round(predicted_cost, 6),
        "hours_until_exhaustion": hours_until,
        "quota_used_pct": {
            "ours": round(used_ours, 1),
            "friend": round(used_friend, 1),
        },
        "burn_rate_pct_per_hour": burn_out,
        "is_peak_hour": is_peak,
        "peak_multiplier": peak_mult,
        "scarcity_factor": round(scarcity, 2),
        "downgraded": downgraded,
        "scarcity_override": scarcity_override,
        "hardware": hardware,
        "task_budget": int(task_budget),
        "safety_margin": margin,
    }
