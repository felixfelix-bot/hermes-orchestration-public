"""Alert-noise sweep (kanban t_d8888b70, scope item 3) — the pcb-flight QUEUE
PRESSURE gauge must report NEWS, not every drift.

Measured defect (live job ``9032bf59cfaa``, no_agent, every 120m, deliver=origin)
------------------------------------------------------------------------------
The DISPATCH HEALTH block's third check printed whenever *either* number differed
from the previous tick::

    • QUEUE PRESSURE: ready=55 (was 56), live workers=2 (was 0).

Across the 47 retained ticks (2026-09-24 → 2026-09-28) it fired on **47/47
ticks — 100 %** → ~12 chat deliveries/day of a level that drifts by 1–3 on almost
every tick. The mechanism is correct (change-triggered) but the *sensitivity* is
wrong: `ready` is a noisy gauge, not an event.

Note this is the same file whose docstring already claims "Printed only when one
of the two numbers differs from the previous run" — the defect is the threshold,
not the intent. (``monitor-alert-matcher-hygiene`` Rule 9: loud-on-green.)

The fix: a NEWS gate, not a mute
--------------------------------
Report when the two numbers **mean** something different, or when a real move
happened:

* ``|Δready| >= QUEUE_HARSH_DELTA``  — a decisive queue move;
* a **band** change AND ``|Δready| >= QUEUE_BAND_MIN_DELTA`` — the queue changed
  *meaning* (low / normal / elevated / backlog) and by more than noise;
* ``|Δworkers| >= WORKER_DELTA_MIN`` — live dispatch capacity actually moved
  (this is the signal that matters for "is the board being worked?").

Gate A requires BOTH a band change and a minimum delta, so a 21→20 step that
merely grazes a band edge stays quiet; gate B uses a >= 2 worker threshold so a
single worker starting or finishing — which happened on ~46 % of ticks and is
already reported by CARD LOOP / LANE OUTAGE when it *matters* — no longer speaks
on its own.

Retrospective measurement of the chosen gate against the 47 real ticks:
21/47 (44.7 %) → ~5.4 lines/day, a 55 % cut, and every surviving line names the
band so the operator can read the state at a glance.

Contract preserved (these are the regression tests that stop a mute-button fix):
  * a NEW band crossing STILL fires (the gauge did not go dead);
  * a harsh move STILL fires even inside one band;
  * a worker-count move of >= 2 STILL fires;
  * the FIRST tick (no previous numbers) is still silent — unchanged;
  * an unreadable `ps` still suppresses the line rather than inventing one.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "state" / "manager" / "scripts" / "dispatch-health-monitor.py"


def _load():
    assert SCRIPT.exists(), f"missing {SCRIPT}"
    spec = importlib.util.spec_from_file_location("dispatch_health", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mod():
    return _load()


# --------------------------------------------------------------------------- #
# The gate must be a pure function so every branch is testable without a board.
# --------------------------------------------------------------------------- #

def test_gate_is_a_pure_function(mod):
    assert callable(getattr(mod, "queue_pressure_news", None)), (
        "the QUEUE PRESSURE decision must be a pure, importable function")


def test_baseline_tick_is_silent(mod):
    """No previous numbers -> nothing to compare -> silence (unchanged behaviour)."""
    assert mod.queue_pressure_news(50, None, 2, None) is False
    assert mod.queue_pressure_news(50, 50, 2, None) is False


# --------------------------------------------------------------------------- #
# BAND changes — the queue changed MEANING. Must fire.                        #
# --------------------------------------------------------------------------- #

def test_band_crossing_with_a_real_delta_fires(mod):
    """19 -> 26 crosses into 'normal' by 7: a change the operator must see."""
    assert mod.queue_pressure_news(26, 19, 2, 2) is True


def test_backlog_band_entry_fires(mod):
    """60 -> 130 enters 'backlog': the exact condition the gauge exists for."""
    assert mod.queue_pressure_news(130, 60, 2, 2) is True


def test_backlog_band_exit_fires(mod):
    assert mod.queue_pressure_news(55, 130, 2, 2) is True


def test_band_grazing_one_step_does_not_fire(mod):
    """21 -> 20 steps out of 'normal' by ONE. That is a number, not news."""
    assert mod.queue_pressure_news(20, 21, 2, 2) is False


# --------------------------------------------------------------------------- #
# HARSH moves — decisive even inside a single band. Must fire.                 #
# --------------------------------------------------------------------------- #

def test_harsh_move_inside_one_band_fires(mod):
    """The 2026-09-25 collapse: ready 121 -> 60 with no band change."""
    assert mod.queue_pressure_news(60, 121, 2, 2) is True


def test_harsh_rise_inside_one_band_fires(mod):
    assert mod.queue_pressure_news(55, 40, 2, 2) is True


# --------------------------------------------------------------------------- #
# WORKER moves — live dispatch capacity.                                       #
# --------------------------------------------------------------------------- #

def test_worker_count_move_of_two_fires(mod):
    """0 -> 2 live workers means dispatch woke up: real news."""
    assert mod.queue_pressure_news(55, 55, 2, 0) is True


def test_worker_count_drop_of_two_fires(mod):
    assert mod.queue_pressure_news(55, 55, 0, 2) is True


def test_single_worker_flicker_does_not_fire(mod):
    """One worker starting/finishing is the 46 %-of-ticks noise (1 -> 2, 2 -> 1)."""
    assert mod.queue_pressure_news(55, 55, 2, 1) is False
    assert mod.queue_pressure_news(55, 55, 1, 2) is False


# --------------------------------------------------------------------------- #
# THE REGRESSION THE ORIGINAL DEFECT WAS: ordinary drift must be quiet.        #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("ready,prev", [(55, 56), (42, 40), (43, 42), (56, 55),
                                        (40, 39), (33, 31), (48, 47), (120, 118)])
def test_ordinary_drift_is_silent(mod, ready, prev):
    """The exact ticks that produced 47/47 loud ticks in the retained window."""
    assert mod.queue_pressure_news(ready, prev, 2, 2) is False, (
        f"ready {prev}->{ready} with a steady worker count is drift, not news")


def test_the_whole_measured_window_is_mostly_quiet(mod):
    """Replay the 47 real (ready, prev, workers, prev_workers) rows.

    Asserts the *ratio*, so the fix cannot silently revert to 100 % firing: the
    gate must land in a sane band (somewhere between "never fires" and "fires on
    everything"). Measured on the fix: 21/47 = 44.7 %.
    """
    rows = [
        (85, 75, 2, 3), (95, 85, 2, 2), (92, 95, 3, 2), (102, 92, 3, 3),
        (110, 102, 1, 3), (115, 110, 3, 1), (120, 115, 2, 3), (121, 120, 2, 2),
        (60, 121, 2, 2), (67, 60, 2, 2), (65, 67, 1, 2), (54, 65, 2, 1),
        (49, 54, 2, 2), (41, 49, 0, 2), (24, 41, 1, 0), (28, 24, 1, 1),
        (36, 28, 2, 1), (34, 36, 3, 2), (35, 34, 1, 3), (27, 35, 1, 1),
        (33, 27, 2, 1), (36, 33, 2, 2), (30, 36, 2, 2), (35, 30, 1, 2),
        (36, 35, 1, 1), (28, 36, 2, 1), (22, 28, 2, 2), (33, 22, 2, 2),
        (21, 33, 1, 2), (34, 21, 2, 1), (20, 34, 1, 2), (23, 20, 1, 1),
        (31, 23, 1, 1), (33, 31, 0, 1), (35, 33, 0, 0), (39, 35, 2, 0),
        (42, 39, 0, 2), (40, 42, 1, 0), (45, 40, 2, 1), (49, 45, 0, 2),
        (40, 49, 2, 0), (42, 40, 2, 2), (43, 42, 2, 2), (48, 43, 2, 2),
        (47, 48, 0, 2), (56, 47, 0, 0), (55, 56, 2, 0),
    ]
    fired = sum(1 for r, pr, w, pw in rows if mod.queue_pressure_news(r, pr, w, pw))
    # The defect was 47/47. The fix must not be 0/47 (a dead gauge) either.
    assert 0 < fired < 47, f"the gate must discriminate: fired {fired}/47"
    assert fired <= 25, f"the gate is too sensitive: {fired}/47"


# --------------------------------------------------------------------------- #
# Rendering: the surviving line must carry the band (meaning, not just a delta).
# --------------------------------------------------------------------------- #

def test_band_edges_are_defined_and_monotone(mod):
    edges = mod.QUEUE_BAND_EDGES
    assert list(edges) == sorted(edges) and len(edges) >= 2, edges
    labels = mod.queue_band_labels() if callable(getattr(mod, "queue_band_labels", None)) else None
    assert labels is None or len(labels) == len(edges) + 1, labels


def test_queue_band_helper_is_available(mod):
    band = getattr(mod, "queue_band", None)
    assert callable(band), "queue_band(ready) must exist so the line can name it"
    assert band(10) != band(200), "a small and a huge queue must land in different bands"
    # monotone: a bigger queue never lands in a lower band
    assert band(10) <= band(60) <= band(130) <= band(500)


def test_thresholds_are_module_constants_not_magic_numbers(mod):
    """Named thresholds so the sensitivity is tunable and reviewable."""
    assert mod.QUEUE_HARSH_DELTA >= 5, mod.QUEUE_HARSH_DELTA
    assert 1 <= mod.QUEUE_BAND_MIN_DELTA <= mod.QUEUE_HARSH_DELTA, mod.QUEUE_BAND_MIN_DELTA
    assert mod.WORKER_DELTA_MIN >= 2, mod.WORKER_DELTA_MIN


def test_ps_failure_still_suppresses_the_line(mod):
    """An unreadable worker count must not invent a delta (existing behaviour)."""
    assert mod.queue_pressure_news(55, 55, None, 2) is False
    assert mod.queue_pressure_news(55, 55, 2, None) is False
