#!/usr/bin/env python3
"""Flat-router 503 body construction — pure, so it can be unit-tested."""
from __future__ import annotations

#: Emitted when every declared lane was dialled and none could serve.
EXHAUSTED = "all providers exhausted (flat router)"
#: Emitted when NO provider declares the requested model at all.
NO_CANDIDATE_LANE = "no lane declares this model (flat router)"
#: Emitted when the egress path itself looks degraded (owned by role 42).
EGRESS_DEGRADED = "egress degraded (all providers unreachable)"
#: Emitted when a tier's benchmark-qualified pool is intentionally empty.
QUALIFIED_TIER_POOL_UNAVAILABLE = "qualified tier pool unavailable (flat router)"


def exhausted_error_body(model, candidates_tried, candidates_considered,
                         candidates_skipped_undeliverable,
                         egress_hint: str | None = None,
                         candidates_last_resort=None,
                         qualified_tier_pool_unavailable: bool = False) -> dict:
    """Build the flat-router 503 JSON body without disguising tier failure.

    An alias can be intentionally fail-closed even when no concrete provider
    declares the alias itself. Mark that state separately from an ordinary
    unknown model so callers see a qualified-pool outage, not a configuration
    typo or generic provider exhaustion.
    """
    no_candidate_lane = not candidates_considered
    error = (EGRESS_DEGRADED if egress_hint else
             QUALIFIED_TIER_POOL_UNAVAILABLE if qualified_tier_pool_unavailable else
             NO_CANDIDATE_LANE if no_candidate_lane else EXHAUSTED)
    body = {
        "error": error,
        "capacity_exhausted": not bool(egress_hint),
        "model": model,
        "candidates_tried": candidates_tried,
        "candidates_considered": candidates_considered,
        "candidates_skipped_undeliverable": candidates_skipped_undeliverable,
        "no_candidate_lane": bool(no_candidate_lane),
        "qualified_tier_pool_unavailable": bool(qualified_tier_pool_unavailable),
    }
    if candidates_last_resort:
        body["candidates_last_resort"] = candidates_last_resort
    if egress_hint:
        body["hint"] = egress_hint
    return body
