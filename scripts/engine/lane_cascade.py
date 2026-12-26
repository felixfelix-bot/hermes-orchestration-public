#!/usr/bin/env python3
"""lane_cascade — provider-lane cascade ordering with ollama_cloud priority.

The core problem this module solves: when z.ai keys (``ours``/``friend``) are
exhausted, traffic was falling through directly to PAYGO providers (ppq /
openrouter), burning $2-3/hr on pay-as-you-go tokens while the flat-rate
ollama_cloud lane ($100/mo, $0/token) sat healthy and idle.

This module defines the lane cascade order:
  1. ours       — z.ai own key (free quota, prefer always)
  2. friend     — z.ai friend key (free quota, fallback)
  3. ollama_cloud — flat-rate subscription ($100/mo, $0/token)
  4. ppq        — PAYGO (pay per token)
  5. openrouter — PAYGO (pay per token)

The invariant: **free/flat-rate lanes always precede paid lanes** in the
external cascade. This ensures the market can route through healthy idle
quota lanes before spending PAYGO dollars.

Lane health tracking mirrors the pattern in ``zai_proxy._provider_health``:
a lane is healthy by default, can be marked unhealthy (with a retry_after
timestamp), and automatically recovers once that time passes.

Pure stdlib. No network calls. Importable by ``zai_proxy.py`` and unit-testable
in isolation.

Usage:
  from lane_cascade import LaneHealthTracker, cascade_order, select_external_lanes
"""
from __future__ import annotations

import time
from typing import NamedTuple


# ── Lane names ───────────────────────────────────────────────────────────────

ZAI_LANES = ("ours", "friend")
EXTERNAL_LANE_NAMES = ("ollama_cloud", "ppq", "openrouter")

# Full cascade — z.ai keys first, then free external, then paid external
_CASCADE_ORDER = ("ours", "friend", "ollama_cloud", "ppq", "openrouter")


# ── Lane configurations ──────────────────────────────────────────────────────

LANE_CONFIGS: dict[str, dict] = {
    "ollama_cloud": {
        "base_url": "https://ollama.com/v1",
        "is_free": True,
        "cost_per_1m": 0.0,
        "plan": "Max ($100/mo flat-rate)",
        "concurrency": 10,
    },
    "ppq": {
        "base_url": "https://api.ppq.ai/v1",
        "is_free": False,
        "cost_per_1m": 0.14,  # approximate combined
        "plan": "PAYGO",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "is_free": False,
        "cost_per_1m": 0.09,  # deepseek-v4-flash combined
        "plan": "PAYGO",
    },
}


# ── Ollama-only models ───────────────────────────────────────────────────────
# Models available ONLY on ollama_cloud (not on z.ai). These should be routed
# directly to ollama_cloud, skipping the z.ai cascade entirely.
# See: references/ollama-cloud-integration-plan.md

OLLAMA_ONLY_MODELS: frozenset[str] = frozenset({
    "kimi-k2.7-code",
    "gpt-oss:120b",
    "gemma4:31b",
    "qwen3.5:397b",
})


def is_ollama_only_model(model: str | None) -> bool:
    """Check if a model name is in the ollama-only set.

    Handles None input. Comparison is case-sensitive (model names from
    API requests preserve case; the frozenset uses canonical lowercase).
    """
    if not model:
        return False
    return model in OLLAMA_ONLY_MODELS


# ── Lane health tracker ──────────────────────────────────────────────────────

class _LaneState(NamedTuple):
    healthy: bool
    retry_after: float


class LaneHealthTracker:
    """Tracks health state for provider lanes.

    A lane is healthy by default. When it fails (e.g. 402 out of credits,
    429 rate limited, connection error), it's marked unhealthy with a
    retry_after timestamp. After that time passes, the lane automatically
    recovers.

    Thread-safety: callers should hold their own lock if sharing across
    threads (the proxy already has a global ``lock``).
    """

    def __init__(self) -> None:
        self._states: dict[str, _LaneState] = {}

    def is_healthy(self, lane: str) -> bool:
        """Check if a lane is currently healthy (usable)."""
        st = self._states.get(lane)
        if st is None or st.healthy:
            return True
        # Auto-recover if retry_after has passed
        if time.time() >= st.retry_after:
            return True
        return False

    def mark_unhealthy(self, lane: str, retry_after: float) -> None:
        """Mark a lane as unhealthy until retry_after (unix timestamp)."""
        self._states[lane] = _LaneState(healthy=False, retry_after=retry_after)

    def mark_healthy(self, lane: str) -> None:
        """Explicitly mark a lane as healthy (clears any unhealthy state)."""
        self._states[lane] = _LaneState(healthy=True, retry_after=0.0)

    def state(self, lane: str) -> _LaneState | None:
        """Return raw state for a lane (for debugging/introspection)."""
        return self._states.get(lane)


# ── Cascade ordering ─────────────────────────────────────────────────────────

def cascade_order() -> tuple[str, ...]:
    """Return the full lane cascade order (z.ai + external).

    The invariant: free/flat-rate external lanes (ollama_cloud) always
    precede paid external lanes (ppq, openrouter).
    """
    return _CASCADE_ORDER


def select_external_lanes(health: LaneHealthTracker) -> list[str]:
    """Return the ordered list of healthy external lanes.

    This is the list the proxy iterates when z.ai keys are exhausted.
    Unhealthy lanes are filtered out. The order guarantees ollama_cloud
    is tried before any PAYGO provider.
    """
    return [lane for lane in EXTERNAL_LANE_NAMES if health.is_healthy(lane)]


def select_all_lanes(health: LaneHealthTracker) -> list[str]:
    """Return the full ordered list of healthy lanes (z.ai + external).

    Used for the complete cascade when the proxy needs to try everything.
    """
    return [lane for lane in _CASCADE_ORDER if health.is_healthy(lane)]