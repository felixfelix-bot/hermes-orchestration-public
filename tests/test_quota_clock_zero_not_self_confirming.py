"""A hard zero must not confirm a reset on its own — that hole is self-perpetuating.

THE BUG THIS PINS (found live 2026-11-13, after the first guard landed)
-----------------------------------------------------------------------
`observe_usage` accepted `float(used) <= 0.0` as self-confirming, on the theory
that a rounding glitch cannot produce an exact zero. Sound reasoning, wrong
conclusion: a HARD ZERO is also what a *bogus anchor* produces.

Once `weekly_anchor_ts` is wrongly set to now+7d, `window_start()` believes the
window began moments ago, so `query_cumulative_tokens` returns ~0 on every
subsequent read. That 0 hits the `float(used) <= 0.0` branch, re-registers the
reset, and pushes the anchor forward again. The state is a fixed point: the lane
reports 0% used forever while its real weekly pool is 60% spent.

Observed live, three times in one session:

    weekly_last_used    = 0.0
    weekly_anchor_ts    = 2026-11-20   (now + 7d)
    weekly_anchor_source= observed_reset
    proxy /quota        = 0.05% used
    DB truth            = 2,116,618,348 tokens in 7d  (~60%)

The fix is that NO single observation may confirm a reset — not a near-zero and
not an exact zero. Only the SECOND low observation does, which requires the low
state to persist across two reads. A persistent zero still confirms on the
second sample, so genuine resets are still learned (see the paired test).

This is the difference between "the counter looks reset" and "the counter stays
reset", and only the latter is evidence.
"""

import json
import sys
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))

from src import quota_clock as qc  # noqa: E402

PROVIDER = "testprov"
KIND = "weekly"


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    """Isolate quota_clock state. _STATE_PATH must be a Path, not a str:
    _save_state() calls .parent/.write_text() and swallows OSError."""
    p = tmp_path / "quota_clock_state.json"
    monkeypatch.setattr(qc, "_STATE_PATH", p)
    monkeypatch.setattr(qc, "_ENABLED", True)
    monkeypatch.setenv("QUOTA_CLOCK_RESET_FLOOR", "0.15")

    def _write(state):
        p.write_text(json.dumps(state))

    def _read():
        return json.loads(p.read_text())

    return _write, _read


def _anchor(state, *, kind=KIND, provider=PROVIDER):
    return state.get(provider, {}).get(f"{kind}_anchor_ts")


def test_bare_zero_does_not_confirm_reset(state_file):
    """THE regression: one exact zero must not set an anchor."""
    write, read = state_file
    write({PROVIDER: {f"{KIND}_last_used": 0.60}})

    assert qc.observe_usage(PROVIDER, KIND, 0.0, ts=1000.0) is False
    assert _anchor(read()) is None, (
        "an exact zero alone must not register: a bogus anchor produces zeros, "
        "so self-confirmation makes the bad state permanent"
    )


def test_persistent_zero_still_confirms_a_real_reset(state_file):
    """The genuine reset case must still be learned — on the second zero."""
    write, read = state_file
    write({PROVIDER: {f"{KIND}_last_used": 0.60}})

    assert qc.observe_usage(PROVIDER, KIND, 0.0, ts=1000.0) is False
    assert qc.observe_usage(PROVIDER, KIND, 0.0, ts=1010.0) is True
    assert _anchor(read()) == 1000.0 + qc._WINDOW_DURATIONS_S[KIND]


def test_bogus_state_cannot_self_perpetuate(state_file):
    """Simulate the live fixed point: anchor already wrong, reads all ~0.

    First read after the bogus anchor must not re-register; the lane's reading
    must be allowed to recover instead of being pinned at 0 forever.
    """
    write, read = state_file
    duration = qc._WINDOW_DURATIONS_S[KIND]
    # A corrupt entry: high-water mark recorded as 0 with an anchor at now+dur.
    write({PROVIDER: {
        f"{KIND}_last_used": 0.0,
        f"{KIND}_anchor_ts": 5000.0 + duration,
        f"{KIND}_anchor_source": "observed_reset",
    }})

    # Reads keep coming back 0 because window_start() is wrong.
    assert qc.observe_usage(PROVIDER, KIND, 0.0, ts=5000.0) is False
    assert _anchor(read()) == 5000.0 + duration, "anchor must not advance"
