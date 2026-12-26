"""quota_clock reset detection must accept a real window reset and reject a glitch.

Why this file exists: quota_clock learned a *single transient near-zero sample*
as a genuine window reset. The old rule was

    used < prev * (1 - drop_frac)          # "it went down"

One glitch reading of 1.2e-08 was written to quota_clock_state.json as
`anchor_source: observed_reset`, setting weekly_anchor_ts = now + 7d. From then
on `window_start()` believed the weekly window had begun 0.1 h ago, every count
returned a few dozen tokens, and ollama_cloud reported `included` at 0% used
while its real weekly pool sat at 60% and the monthly at 142%.

That lied in the expensive direction (it would spend an exhausted pool), and it
also broke the reset it was trying to detect: with a bogus anchor the genuine
rollover could never be recognised.

The rule now requires BOTH:
  * used <= reset_floor (default 15%) — a reset lands at the bottom, not merely
    lower than before;
  * confirmation — a second low reading, or a hard zero. A glitch is one-off.

These tests pin both halves and the "don't lose the high-water mark" property.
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
    """Isolate quota_clock's on-disk state per test.

    _STATE_PATH must be a pathlib.Path: _save_state() calls `.parent` and
    `.write_text()` on it, and its `except OSError` swallows the AttributeError
    that a str raises — so a str here makes every write fail silently and the
    tests would "pass" while measuring nothing.
    """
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


def test_single_glitch_sample_does_not_register_reset(state_file):
    """THE regression: one near-zero reading is not a reset."""
    write, read = state_file
    write({PROVIDER: {f"{KIND}_last_used": 0.60}})

    # 1.2e-08 — exactly the value that corrupted ollama_cloud.
    assert qc.observe_usage(PROVIDER, KIND, 1.2e-08, ts=1000.0) is False
    assert _anchor(read()) is None, "a one-off glitch must not write an anchor"


def test_confirmed_low_reading_registers_reset(state_file):
    """A low reading followed by another low reading IS a reset."""
    write, read = state_file
    write({PROVIDER: {f"{KIND}_last_used": 0.60}})

    assert qc.observe_usage(PROVIDER, KIND, 0.02, ts=1000.0) is False
    assert qc.observe_usage(PROVIDER, KIND, 0.01, ts=1010.0) is True
    anchor = _anchor(read())
    assert anchor is not None, "a persistent drop must register a reset"
    # Anchor is ts+duration from the FIRST low observation (1000), not 1010.
    assert anchor == 1000.0 + qc._WINDOW_DURATIONS_S[KIND]


def test_hard_zero_alone_does_not_register(state_file):
    """A hard zero needs confirmation too.

    2026-11-13: this test previously asserted the opposite ("cannot be rounding,
    so register immediately"). That reasoning missed that a BOGUS ANCHOR is
    itself a zero generator, so zero-confirms-zero is a fixed point. Live proof:
    weekly_last_used=0.0, anchor=now+7d, /quota=0.05% while the DB held 2.1B
    tokens. Confirmation now always requires two low reads.
    """
    write, read = state_file
    write({PROVIDER: {f"{KIND}_last_used": 0.60}})

    assert qc.observe_usage(PROVIDER, KIND, 0.0, ts=1000.0) is False
    assert _anchor(read()) is None
    # Persistence still confirms it.
    assert qc.observe_usage(PROVIDER, KIND, 0.0, ts=1010.0) is True
    assert _anchor(read()) is not None


def test_partial_dip_above_floor_is_not_a_reset(state_file):
    """Going DOWN by a lot is not enough; it must land at the bottom."""
    write, read = state_file
    write({PROVIDER: {f"{KIND}_last_used": 0.90}})

    # 0.40 is a big relative drop but well above the 15% floor.
    assert qc.observe_usage(PROVIDER, KIND, 0.40, ts=1000.0) is False
    assert qc.observe_usage(PROVIDER, KIND, 0.40, ts=1010.0) is False
    assert _anchor(read()) is None


def test_glitch_holds_high_water_mark(state_file):
    """One noisy sample must not erase the real usage reading."""
    write, read = state_file
    write({PROVIDER: {f"{KIND}_last_used": 0.60}})

    qc.observe_usage(PROVIDER, KIND, 1.2e-08, ts=1000.0)
    entry = read()[PROVIDER]
    assert entry[f"{KIND}_last_used"] == pytest.approx(0.60), (
        "high-water mark must survive a glitch; otherwise the next genuine "
        "reading looks like a rise from zero"
    )


def test_rise_after_glitch_does_not_register(state_file):
    """Recovery from a glitch is not a reset either."""
    write, read = state_file
    write({PROVIDER: {f"{KIND}_last_used": 0.60}})

    qc.observe_usage(PROVIDER, KIND, 1.2e-08, ts=1000.0)
    assert qc.observe_usage(PROVIDER, KIND, 0.61, ts=1010.0) is False
    assert _anchor(read()) is None


def test_stale_pending_marker_expires(state_file):
    """A pending low sample older than one window must not confirm a reset."""
    write, read = state_file
    write({PROVIDER: {f"{KIND}_last_used": 0.60}})

    qc.observe_usage(PROVIDER, KIND, 0.02, ts=1000.0)          # pending
    duration = qc._WINDOW_DURATIONS_S[KIND]
    far_future = 1000.0 + duration + 60.0                       # past one window
    assert qc.observe_usage(PROVIDER, KIND, 0.01, ts=far_future) is False
    assert _anchor(read()) is None, "an expired pending marker must not confirm"
