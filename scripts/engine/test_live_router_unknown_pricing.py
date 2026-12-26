"""Uncertain upstream quota must not price ollama_cloud as confirmed-included.

Regression for review finding on PR #1289 (live_router.py:1225-1241): the
pricing regime was computed BEFORE quota_regime was degraded to "unknown", so a
failed/stale observation still priced ollama_cloud at the included rate. The
router then treated unknown upstream quota as confirmed free capacity.

Semantics under test:
  * fresh observation                 -> included / extra / exhausted from it
  * known exhaustion (any stale data) -> exhausted (survives a failed refresh)
  * unfresh, not known-exhausted      -> never "included" (that is a claim of
                                         confirmed free capacity)
  * kill switch off                   -> "included" (legacy path preserved)
"""
import pytest

from src import live_router as lr


@pytest.mark.parametrize("status", ["stale", "unknown"])
def test_unfresh_observation_is_not_priced_as_confirmed_included(status):
    pricing, _ = lr._resolve_price_regime(
        quota_regime="included",          # local estimate said included
        observation_status=status,        # upstream truth unavailable
        extra_usage_status=None,
        extra_usage_enabled=True,
        known_exhausted=False,
    )
    assert pricing != "included", "unknown upstream quota priced as confirmed included capacity"


def test_fresh_observation_uses_server_truth():
    pricing, regime = lr._resolve_price_regime(
        quota_regime="extra",
        observation_status="fresh",
        extra_usage_status=None,
        extra_usage_enabled=True,
        known_exhausted=False,
    )
    assert (pricing, regime) == ("extra", "extra")


def test_known_exhaustion_survives_a_failed_refresh():
    pricing, regime = lr._resolve_price_regime(
        quota_regime="included",
        observation_status="stale",
        extra_usage_status=None,
        extra_usage_enabled=True,
        known_exhausted=True,
    )
    assert pricing == "exhausted"
    assert regime == "unknown"  # stale evidence still cannot claim a fresh regime


def test_kill_switch_off_preserves_legacy_included_pricing():
    pricing, _ = lr._resolve_price_regime(
        quota_regime="included",
        observation_status="unknown",
        extra_usage_status=None,
        extra_usage_enabled=False,
        known_exhausted=False,
    )
    assert pricing == "included"
