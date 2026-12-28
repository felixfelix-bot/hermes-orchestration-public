"""Flap regression for fleet_visibility_check.py (2026-10-09).

The operator was paged repeatedly by a node whose heartbeat oscillated across
the 300s staleness threshold. Root cause was NOT the threshold: a healthy run
DELETED the alert-state file, so the next dip looked like a brand-new problem
and paged again. Raw ledger evidence (~15 min apart):

    silent, silent, FAILED, silent, silent, FAILED

Rule now: a healthy run keeps the last alert record.
"""

import json
import os
import subprocess
import sys
import time

SCRIPT = (__import__("pathlib").Path(__file__).resolve().parent.parent
          / "scripts" / "fleet" / "fleet_visibility_check.py")


def _write(bot, self_age, peer_ages):
    now = time.time()
    (bot / "fleet.json").write_text(json.dumps(
        {"node": "self", "peers": [{"name": n} for n in peer_ages]}))
    (bot / "fleet_heartbeat.json").write_text(
        json.dumps({"node": "self", "ts": now - self_age}))
    for name, age in peer_ages.items():
        (bot / "peers" / f"{name}.json").write_text(
            json.dumps({"node": name, "ts": now - age}))


def _bot(tmp_path):
    bot = tmp_path / "bot"
    (bot / "peers").mkdir(parents=True)
    _write(bot, 1, {"p1": 5, "p2": 5})   # healthy
    return bot


def _run(bot, *args):
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True,
                          env={**os.environ, "FLEET_BOT_DIR": str(bot)})


def test_oscillating_node_pages_once_not_on_every_dip(tmp_path):
    bot = _bot(tmp_path)
    # dip 1: p3 goes stale -> first report pages (that part is correct)
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 900})
    assert _run(bot).returncode == 1
    # recovers
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 5})
    assert _run(bot).returncode == 0
    # dips again with the SAME problem inside the re-alert window -> SILENT
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 900})
    r = _run(bot)
    assert r.returncode == 0, f"flap re-paged: {r.stdout!r}"
    assert r.stdout == ""
    # and again
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 5})
    _run(bot)
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 900})
    r = _run(bot)
    assert r.returncode == 0 and r.stdout == ""


def test_a_genuinely_different_problem_still_pages(tmp_path):
    """Suppression is per problem-set, so new information is never hidden."""
    bot = _bot(tmp_path)
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 900})
    assert _run(bot).returncode == 1
    # a DIFFERENT node goes stale: different signature -> page
    _write(bot, 1, {"p1": 5, "p2": 900, "p3": 900})
    r = _run(bot)
    assert r.returncode == 1
    assert "p2" in r.stdout


def test_realert_window_still_repages_the_same_problem(tmp_path):
    bot = _bot(tmp_path)
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 900})
    assert _run(bot).returncode == 1
    r = _run(bot, "--re-alert-s", "0")
    assert r.returncode == 1 and r.stdout


def test_old_format_stored_signature_does_not_repage(tmp_path):
    """A state file written by an older build must not cause one more page.

    Regression for 2026-10-09 16:52: the stored signature still held the
    pre-bucketing form ("...stale 548s") while the new build computed
    "...stale Ns" -> mismatch -> a spurious extra page for the SAME problem.
    """
    bot = _bot(tmp_path)
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 900})
    assert _run(bot).returncode == 1
    # rewrite the state in the OLD format, as a previous build would have left it
    state_path = bot / "fleet_visibility_state.json"
    state = json.loads(state_path.read_text())
    state["signature"] = "p3: heartbeat stale 548s"      # un-bucketed
    state["ts"] = time.time()                            # inside the window
    state_path.write_text(json.dumps(state))
    r = _run(bot)
    assert r.returncode == 0, f"format drift re-paged: {r.stdout!r}"
    assert r.stdout == ""


def test_persistently_stale_node_keeps_one_signature(tmp_path):
    """A node that STAYS stale must not re-page just because the age grew.

    The message embeds the live age ("heartbeat stale 548s"), which increases
    every run. Using the raw text as the signature gave a brand-new signature
    each tick, so suppression never engaged and a permanently stale node paged
    forever. The signature buckets the age.
    """
    bot = _bot(tmp_path)
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 900})
    assert _run(bot).returncode == 1
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 4000})   # same node, still stale
    r = _run(bot)
    assert r.returncode == 0, f"re-paged on a growing age: {r.stdout!r}"
    assert r.stdout == ""
    _write(bot, 1, {"p1": 5, "p2": 5, "p3": 9999})
    r = _run(bot)
    assert r.returncode == 0 and r.stdout == ""
