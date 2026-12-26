"""Layer 1 (PLAN-router-monitor-integrity-2026-09-27 F7) — regression tests for the
``kalman-retune.sh`` wrapper.

RED-first: written while the wrapper still reported the benign "nothing to tune"
no-op as a hard FAILURE.

Measured pre-fix (real): 3 recorded runs, 0 completed, last_status=error —
    "⚠️ kalman-retune FAILED: No keys had enough data to tune — not writing a tuning file."
That message is the retuner *working correctly*: there is not yet enough sample
history for any key. With ``deliver=local`` the false failure reached nobody, so
the monitor's whole history read dark (invariant (d) all-failed).

Updated 2026-09-29 (alert-noise sweep, kanban t_d8888b70, scope item 1)
----------------------------------------------------------------------
The 2026-09-27 repair fixed the *exit code* but left the no-op PRINTING one line,
and role 52 had repointed delivery `local` → `origin`. Measured on the live job
``39432640cb88`` (no_agent, every 60m, deliver=origin): the identical line

    kalman-retune: nothing to tune — No keys had enough data to tune — not writing a tuning file.

was delivered **24 times a day** — 17 loud ticks in the retained window on
2026-09-28 alone. The retuner has never had enough history to tune anything
(``history_buckets=0`` for both keys since 2026-09-26), so the line is pure
repetition of a standing state: the loud-on-green defect of ``monitor-alert-
matcher-hygiene`` Rule 9, arriving as the *side effect* of the darkness repair.

The fix must NOT be a mute button. Two failure modes have to stay impossible:

  * **permanent silence on an open finding** — "the retuner has had nothing to
    do for a week" is itself a finding, so the no-op is edge-triggered with a
    BOUNDED reminder (NOOP_REMINDER_S), not silenced for ever;
  * **a silenced failure** — a real retune error must still print AND still exit
    non-zero, because ``monitor_hygiene_check.py`` reads executions.db *status*,
    so a swallowed exit code would re-create invariant (d) all-failed.

Because the alarm is the RETURN CODE, the contract is pinned from OUTSIDE the
process as well as in-process: see ``test_rc_contract_through_subprocess`` and
``test_silent_noop_still_exits_zero_from_outside`` (an in-process ``main()`` test
cannot see the ``sys.exit`` / ``exit`` tail at all).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WRAPPER = ROOT / "state" / "manager" / "scripts" / "kalman-retune.sh"

INSUFFICIENT = ("No keys had enough data to tune — not writing a tuning file.\n"
                "[ours] insufficient data (kalman_samples=5244, history_buckets=0, need 5)\n")

# A second real observation (live, 2026-09-28 00:36): both keys, same first line.
INSUFFICIENT_TWO_KEYS = (
    "No keys had enough data to tune — not writing a tuning file.\n"
    "[ours] insufficient data (kalman_samples=5282, history_buckets=0, need 5)\n"
    "[friend] insufficient data (kalman_samples=939, history_buckets=0, need 5)\n")


def run_wrapper(tmp_path, retuner_body: str, retuner_rc: int, *, env_extra=None,
                state: Path | None = None):
    """Run the wrapper with a stubbed $HOME/.hermes/bot/kalman_retune.py.

    The no-op edge-trigger state is pinned to the tmp tree (never the operator's
    real state file) via the KALMAN_RETUNE_NOOP_STATE seam; tests that care about
    the edge trigger pass an explicit path.
    """
    bot = tmp_path / ".hermes" / "bot"
    bot.mkdir(parents=True, exist_ok=True)
    stub = bot / "kalman_retune.py"
    stub.write_text(f"import sys\nprint({retuner_body!r})\nsys.exit({retuner_rc})\n")
    env = dict(os.environ, HOME=str(tmp_path))
    env["KALMAN_RETUNE_NOOP_STATE"] = str(state or (tmp_path / "noop-state.json"))
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["bash", str(WRAPPER)], capture_output=True, text=True, env=env)


def noop_signature_upgraded_first_run(tmp_path, body=INSUFFICIENT):
    """First-ever run after the change: no prior state -> announce (baseline)."""
    return run_wrapper(tmp_path, body, 1)


# --------------------------------------------------------------------------- #
# The 2026-09-27 contract: the no-op is not a failure.                        #
# --------------------------------------------------------------------------- #

def test_insufficient_data_is_not_a_failure(tmp_path):
    """rc=1 + the documented no-op message => the wrapper must exit 0."""
    p = run_wrapper(tmp_path, INSUFFICIENT, 1)
    assert p.returncode == 0, f"a benign no-op must not fail the monitor: {p.stdout}{p.stderr}"


def test_insufficient_data_is_loud_enough_to_be_recorded(tmp_path):
    """The FIRST no-op run must still record a completed execution with evidence.

    Baseline discipline (the reporter rules): a missing state file means "set it
    now and announce once", never "stay silent" — otherwise the operator never
    learns the retuner is idle.
    """
    p = run_wrapper(tmp_path, INSUFFICIENT, 1)
    assert p.stdout.strip() != "", "the first no-op still needs one line of evidence"
    assert len(p.stdout.strip().splitlines()) == 1, p.stdout
    assert "nothing to tune" in p.stdout, p.stdout


def test_real_error_still_alerts(tmp_path):
    p = run_wrapper(tmp_path, "boom: bad tuning file", 1)
    assert p.returncode == 1, p.stdout
    assert "FAILED" in p.stdout and "boom" in p.stdout, p.stdout


def test_successful_write_is_reported(tmp_path):
    p = run_wrapper(tmp_path, "Wrote ~/.hermes/bot/kalman_tuning.json", 0)
    assert p.returncode == 0
    assert "Wrote" in p.stdout


def test_silent_success_stays_silent(tmp_path):
    p = run_wrapper(tmp_path, "", 0)
    assert p.returncode == 0
    assert p.stdout.strip() == "", "a quiet success stays quiet"


# --------------------------------------------------------------------------- #
# The 2026-09-29 contract: the STANDING no-op is silent, but not for ever.    #
# --------------------------------------------------------------------------- #

def test_standing_noop_is_silent_on_the_second_tick(tmp_path):
    """The noise fix, stated as the operator sees it.

    Two consecutive clean no-op ticks with the SAME payload: the first is the
    baseline announcement, the second must deliver NOTHING (empty stdout == no
    chat delivery for a no_agent deliver=origin job).
    """
    first = noop_signature_upgraded_first_run(tmp_path)
    assert "nothing to tune" in first.stdout, first.stdout

    second = run_wrapper(tmp_path, INSUFFICIENT, 1)
    assert second.returncode == 0, second.stdout
    assert second.stdout.strip() == "", (
        f"a repeated identical no-op must not be delivered again: {second.stdout!r}")


def test_standing_noop_stays_silent_across_many_ticks(tmp_path):
    """24 identical ticks is one day of the old behaviour -> at most one delivery."""
    outs = [run_wrapper(tmp_path, INSUFFICIENT, 1).stdout for _ in range(24)]
    loud = [o for o in outs if o.strip()]
    assert len(loud) == 1, f"expected a single baseline delivery in 24 ticks, got {len(loud)}"


def test_bounded_reminder_reannounces_a_standing_state(tmp_path):
    """Never permanent silence on an open finding.

    After NOOP_REMINDER_S the standing state is announced again, so a retuner that
    has been idle for a week is visible again without a per-tick reminder.
    """
    p0 = run_wrapper(tmp_path, INSUFFICIENT, 1, env_extra={"KALMAN_RETUNE_NOOP_REMINDER_S": "0"})
    p1 = run_wrapper(tmp_path, INSUFFICIENT, 1, env_extra={"KALMAN_RETUNE_NOOP_REMINDER_S": "0"})
    assert "nothing to tune" in p0.stdout, p0.stdout
    assert "nothing to tune" in p1.stdout, (
        "a zero reminder window is an explicit 'announce every tick' request")


def test_reminder_window_boundary_is_observed(tmp_path, monkeypatch):
    """The window is consulted, not ignored.

    Backdate the state file's announced_at past the window and prove it re-announces;
    leave it inside the window and prove it does not. This tests the seam that
    decides the difference between a bounded reminder and a spammer.
    """
    state = tmp_path / "noop-state.json"
    run_wrapper(tmp_path, INSUFFICIENT, 1, state=state)
    before = json.loads(state.read_text())

    # inside the window -> silent
    inside = run_wrapper(tmp_path, INSUFFICIENT, 1, state=state,
                         env_extra={"KALMAN_RETUNE_NOOP_REMINDER_S": "604800"})
    assert inside.stdout.strip() == "", inside.stdout

    # backdate past the window -> announce again
    state.write_text(json.dumps({**before, "announced_at": time.time() - 8 * 86400}))
    outside = run_wrapper(tmp_path, INSUFFICIENT, 1, state=state,
                          env_extra={"KALMAN_RETUNE_NOOP_REMINDER_S": "604800"})
    assert "nothing to tune" in outside.stdout, outside.stdout
    assert json.loads(state.read_text())["announced_at"] > before["announced_at"]


def test_changed_noop_payload_announces_immediately(tmp_path):
    """A CHANGE in the no-op detail is news and must not wait for the reminder.

    The signature is the retuner's first line with volatile counters digit-
    normalised. A different standing statement (here: the wording changes because
    a key finally began producing history buckets) re-announces at once.
    """
    run_wrapper(tmp_path, INSUFFICIENT, 1)
    spoken = run_wrapper(
        tmp_path, "No keys had enough data to tune — a different standing reason.\n", 1)
    assert "nothing to tune" in spoken.stdout, (
        f"a changed no-op payload is a change and must speak: {spoken.stdout!r}")


def test_volatile_counters_do_not_defeat_the_signature(tmp_path):
    """The live counters climb every hour; they must not make every tick 'new'."""
    run_wrapper(tmp_path, "No keys had enough data to tune.\n"
                          "[ours] insufficient data (kalman_samples=100, history_buckets=0, need 5)\n", 1)
    for n in (101, 102, 103, 104):
        p = run_wrapper(tmp_path, "No keys had enough data to tune.\n"
                                  f"[ours] insufficient data (kalman_samples={n}, "
                                  "history_buckets=0, need 5)\n", 1)
        assert p.stdout.strip() == "", (
            f"a climbing sample counter must not re-announce (tick {n}): {p.stdout!r}")


def test_unwritable_state_degrades_loud_never_silent(tmp_path):
    """A broken state dir must not manufacture silence.

    Losing the state file cannot be allowed to hide a standing finding for ever;
    it degrades to the pre-fix behaviour (announce) which is *visible*.
    """
    bad = tmp_path / "no-such-dir" / "deeper" / "state.json"
    p = run_wrapper(tmp_path, INSUFFICIENT, 1, state=bad,
                    env_extra={"KALMAN_RETUNE_NOOP_REMINDER_S": "604800"})
    assert p.returncode == 0, p.stdout
    assert "nothing to tune" in p.stdout, (
        f"an unusable state path must announce, not go quiet: {p.stdout!r}")


def test_state_file_is_never_the_operators_real_path(tmp_path):
    """The default state path is a documented, non-secret location under ~/.hermes/state."""
    text = WRAPPER.read_text()
    assert ".hermes/state/kalman-retune-noop.json" in text, text


# --------------------------------------------------------------------------- #
# The exit code IS the alarm: pin it from OUTSIDE the process.                 #
# --------------------------------------------------------------------------- #

def test_silent_noop_still_exits_zero_from_outside(tmp_path):
    """executions.db status comes from the exit code, so a silent tick must be rc 0.

    Run twice: the second (silent) tick is the one that would previously have been
    a `failed` row if the silence refactor had swallowed the code.
    """
    run_wrapper(tmp_path, INSUFFICIENT, 1)
    p = run_wrapper(tmp_path, INSUFFICIENT, 1)
    assert p.stdout.strip() == ""
    assert p.returncode == 0, f"a silent healthy tick must still exit 0: {p.returncode}"


def test_rc_contract_through_subprocess(tmp_path):
    """The full matrix, asserted on real process return codes."""
    cases = [
        (INSUFFICIENT, 1, 0, None),          # documented no-op -> rc 0
        ("Wrote /tmp/x.json", 0, 0, "Wrote"),  # real tuning written -> rc 0, reported
        ("", 0, 0, None),                     # quiet success -> rc 0, silent
        ("boom", 1, 1, "FAILED"),             # real error -> rc 1, loud
    ]
    for body, retuner_rc, want_rc, want_sub in cases:
        p = run_wrapper(tmp_path, body, retuner_rc)
        assert p.returncode == want_rc, (
            f"body={body!r} retuner_rc={retuner_rc}: rc={p.returncode} wanted {want_rc}\n"
            f"{p.stdout}{p.stderr}")
        if want_sub:
            assert want_sub in p.stdout, p.stdout


def test_wrapper_uses_pipefail_or_pipestatus():
    """F6-adjacent: the wrapper must not capture a pipeline's tail as its status."""
    text = WRAPPER.read_text()
    assert "set -euo pipefail" in text or "set -o pipefail" in text, text


def test_no_bare_trailing_conditional_sets_the_exit_status():
    """The exit status must not depend on whether work happened (pitfall 1)."""
    text = WRAPPER.read_text()
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    assert lines[-1] not in ("fi", "done", "esac"), (
        "the last executable line must be an explicit exit, not a conditional tail:\n"
        + lines[-1])
