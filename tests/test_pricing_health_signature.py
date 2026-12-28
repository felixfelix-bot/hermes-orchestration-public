"""Guard: a *changing count* must not look like a *new failure*.

`pricing-health-check.py` suppresses a still-failing condition by hashing the set
of [FAIL]/[WARN] lines: same signature -> exit 0 (silent), different -> exit 1
(re-alert). Its own docstring claims the signature is "stable across ticks (no
clock)", but the 429 line embeds a live count:

    [WARN] 30 429 responses in last 5 min (threshold: 5)

Hashed raw, 30 -> 31 changes the signature, so a single sustained burst re-alerts
on every tick whose count moved. For a no_agent job delivering to a chat that is
also a quota-burning delivery each time.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).resolve().parents[1]
          / "state" / "manager" / "scripts" / "pricing-health-check.py")

spec = importlib.util.spec_from_file_location("pricing_health_check", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_module_exposes_the_signature_helper() -> None:
    assert callable(getattr(mod, "failure_signature", None)), (
        "pricing-health-check.py must expose a pure failure_signature(lines) so "
        "the dedup rule is testable rather than buried in main()"
    )


def test_volatile_count_does_not_change_the_signature() -> None:
    a = mod.failure_signature(["[WARN] 30 429 responses in last 5 min (threshold: 5)"])
    b = mod.failure_signature(["[WARN] 31 429 responses in last 5 min (threshold: 5)"])
    c = mod.failure_signature(["[WARN] 28 429 responses in last 5 min (threshold: 5)"])
    assert a == b == c, (
        "a sustained 429 burst whose count drifts must keep ONE signature, "
        "otherwise every tick counts as a brand-new failure and re-alerts"
    )


def test_a_genuinely_different_failure_gets_a_different_signature() -> None:
    burst = mod.failure_signature(["[WARN] 30 429 responses in last 5 min (threshold: 5)"])
    unreachable = mod.failure_signature(["[FAIL] Proxy unreachable: curl exit 7"])
    assert burst != unreachable, "a different failure must still re-alert"


def test_signature_is_deterministic_and_order_sensitive() -> None:
    lines = ["[FAIL] a", "[WARN] b"]
    assert mod.failure_signature(lines) == mod.failure_signature(list(lines))
    assert mod.failure_signature(lines) != mod.failure_signature(list(reversed(lines)))


def test_empty_failure_set_is_stable() -> None:
    assert mod.failure_signature([]) == mod.failure_signature([])
