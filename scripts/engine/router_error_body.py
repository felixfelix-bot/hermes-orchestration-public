#!/usr/bin/env python3
"""Flat-router 503 body construction — pure, so it can be unit-tested.

Why this is its own module: the body used to be assembled inline in
`zai_proxy.py`'s request handler, where it could only be observed by driving a
live HTTP request. The distinction it encodes is load-bearing and was
mis-read once already, so it needs a test rather than a review.

THE DISTINCTION (measured 2026-09-28, tollgate-module-basic-go):
An EMPTY `candidates_considered` list is **not** exhaustion. It means no provider
declares the requested model — a configuration fact. The old body reported that
state with the string `all providers exhausted (flat router)`, so workers
concluded the lanes were out of budget and asked the operator for cross-family
review waivers, permanently excusing the mandatory D-128 §4 gate.
`no_candidate_lane` now makes the two states distinguishable in the body itself.

`capacity_exhausted` is deliberately UNCHANGED: callers (K4) use it as the
"non-retryable" signal, and turning a real exhaustion into a retryable error
would be a behaviour change with its own blast radius.
"""
from __future__ import annotations

#: Emitted when every declared lane was dialled and none could serve.
EXHAUSTED = "all providers exhausted (flat router)"
#: Emitted when NO provider declares the requested model at all.
NO_CANDIDATE_LANE = "no lane declares this model (flat router)"
#: Emitted when the egress path itself looks degraded (owned by role 42).
EGRESS_DEGRADED = "egress degraded (all providers unreachable)"


def exhausted_error_body(model, candidates_tried, candidates_considered,
                         candidates_skipped_undeliverable,
                         egress_hint: str | None = None,
                         candidates_last_resort=None) -> dict:
    """Build the flat-router 503 JSON body.

    `egress_hint` wins over both other states (an unreachable egress is a
    different fault). Otherwise an empty considered-list means "no lane declares
    this model"; anything else means every declared lane failed.
    """
    no_candidate_lane = not candidates_considered
    body = {
        "error": (EGRESS_DEGRADED if egress_hint
                  else (NO_CANDIDATE_LANE if no_candidate_lane else EXHAUSTED)),
        # K4: lets the agent treat this as non-retryable. UNCHANGED semantics.
        "capacity_exhausted": not bool(egress_hint),
        "model": model,
        # Actually-dialed lanes (backward-compatible key name).
        "candidates_tried": candidates_tried,
        # Full considered list + the lanes skipped as +inf, so a 503
        # self-explains that the pool was priced out rather than all dialed
        # and failing.
        "candidates_considered": candidates_considered,
        "candidates_skipped_undeliverable": candidates_skipped_undeliverable,
        # True = no provider declares this model (configuration), as opposed to
        # every declared lane being busy/drained (capacity).
        "no_candidate_lane": bool(no_candidate_lane),
    }
    if candidates_last_resort:
        body["candidates_last_resort"] = candidates_last_resort
    if egress_hint:
        body["hint"] = egress_hint
    return body
