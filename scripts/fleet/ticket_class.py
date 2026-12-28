#!/usr/bin/env python3
"""ticket_class.py — ticket classes = dependency chains (ADR-001) + card schema (ADR-002).

A **ticket class** is a dependency chain's identity. The scheduler names the
class at decomposition (derived from the root card) and applies it to every
member — including **setup and teardown**. The class carries an aggregate
**resource envelope** (max/sum of predicted pressures); a node must satisfy the
envelope to accept *any* member, so it can host the whole chain.

Card schema (ADR-002): every card carries ``urgency``, ``predicted_duration``,
and predicted cpu/memory/disk/gateway/llm pressures (+ ``class``). Fields are
**warned** on, never blocking — the dispatcher decides. Pure stdlib.
"""
from __future__ import annotations

import hashlib
import re

PRESSURE_FIELDS = (
    "predicted_cpu_pressure",
    "predicted_memory_pressure",
    "predicted_disk_pressure",
    "predicted_gateway_pressure",
    "predicted_llm_endpoint_pressure",
)
REQUIRED_FIELDS = ("urgency", "predicted_duration", "class") + PRESSURE_FIELDS

URGENCY_VALUES = ("now", "soon", "scheduled", "later", "unknown")


def class_name(root_title: str, salt: str = "") -> str:
    """Deterministic class id for a dependency chain rooted at *root_title*."""
    slug = re.sub(r"[^a-z0-9]+", "-", (root_title or "chain").lower()).strip("-")[:32] or "chain"
    h = hashlib.sha1(f"{root_title}|{salt}".encode()).hexdigest()[:6]
    return f"class:{slug}-{h}"


def _num(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def envelope(cards: list[dict]) -> dict:
    """Aggregate a chain's resource envelope.

    cpu/mem/disk/gateway/llm pressures are summed (the chain may run them
    concurrently or in sequence — summing is the conservative upper bound);
    duration is summed for wall-clock planning.
    """
    env = {f: 0.0 for f in PRESSURE_FIELDS}
    env["predicted_duration"] = 0.0
    env["members"] = len(cards)
    for c in cards or []:
        for f in PRESSURE_FIELDS:
            env[f] += _num(c.get(f))
        env["predicted_duration"] += _num(c.get("predicted_duration"))
    return env


def fits(envelope_: dict, capacity: dict, *, scale: float = 0.9) -> bool:
    """Whether a node's *capacity* can satisfy *envelope_* (with headroom).

    *capacity* provides per-resource headroom (same keys). Missing capacity keys
    are treated as unlimited (Unknown → optimistic, but the dispatcher may warn).
    """
    for f in PRESSURE_FIELDS + ("predicted_duration",):
        cap = capacity.get(f)
        if cap is None:
            continue
        if _num(envelope_.get(f)) > _num(cap) * scale:
            return False
    return True


def validate_card(card: dict) -> list[str]:
    """Return warnings for missing/invalid required fields (never blocks)."""
    warns: list[str] = []
    for f in REQUIRED_FIELDS:
        if card.get(f) in (None, ""):
            warns.append(f"missing {f}")
    u = card.get("urgency")
    if u is not None and u not in URGENCY_VALUES:
        warns.append(f"urgency '{u}' not in {URGENCY_VALUES}")
    return warns


def needs_operator_urgency(card: dict) -> bool:
    """True when the scheduler should ask the operator for urgency."""
    return card.get("urgency") in (None, "", "unknown")
