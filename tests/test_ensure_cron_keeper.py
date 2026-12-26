"""ensure_cron's keeper choice must never keep a DISABLED job.

Regression (2026-10-09, card t_75227fa9): when >1 job shares a name, ensure_cron
keeps the best-scoring one and removes the rest BY ID. The original score was
``(schedule_match, last_status_ok)`` — it did not consider ``enabled``. With 17
duplicate live crons on node-a, a disabled copy (e.g. one paused by the
cron-failure-breaker) could tie on both components and win on file order, so a
converge could DELETE the live monitor and KEEP the paused one — silently
switching a monitor off forever.

Fix: prefer an enabled job as keeper. A duplicated name must always converge to
the *running* copy; the paused one is the stale artifact to remove.
"""
import importlib.util
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPEC = REPO / "scripts" / "governance" / "ensure_cron.py"


def _load():
    spec = importlib.util.spec_from_file_location("ensure_cron_under_test", SPEC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _score_fn(mod, schedule):
    """Reproduce main()'s keeper score without invoking the CLI."""
    src = SPEC.read_text()
    # The score is defined inline in main(); assert its shape here and evaluate it.
    ns = {"sched_of": mod.sched_of, "schedule": schedule}
    # Extract the score body from source so the test fails loudly if it changes.
    start = src.index("    def score(j):")
    end = src.index("    actions = []", start)
    body = textwrap.dedent(src[start:end])
    exec(compile(body, str(SPEC), "exec"), ns)
    return ns["score"]


def test_enabled_job_beats_disabled_job():
    mod = _load()
    score = _score_fn(mod, "*/15 * * * *")
    disabled = {"schedule": {"display": "*/15 * * * *"}, "enabled": False,
                "last_status": "error"}
    enabled = {"schedule": {"display": "*/15 * * * *"}, "enabled": True,
               "last_status": "error"}
    assert score(enabled) < score(disabled), (
        "an ENABLED job must outrank a DISABLED one as keeper, else a converge "
        "can delete the live monitor and keep the paused copy"
    )


def test_enabled_wins_even_with_worse_last_status():
    """last_status is history; enabled is live state — enabled dominates."""
    mod = _load()
    score = _score_fn(mod, "*/15 * * * *")
    disabled_ok = {"schedule": {"display": "*/15 * * * *"}, "enabled": False,
                   "last_status": "ok"}
    enabled_err = {"schedule": {"display": "*/15 * * * *"}, "enabled": True,
                   "last_status": "error"}
    assert score(enabled_err) < score(disabled_ok)


def test_schedule_match_still_dominates():
    mod = _load()
    score = _score_fn(mod, "*/15 * * * *")
    right = {"schedule": {"display": "*/15 * * * *"}, "enabled": False,
             "last_status": "error"}
    wrong = {"schedule": {"display": "*/5 * * * *"}, "enabled": True,
             "last_status": "ok"}
    assert score(right) < score(wrong), "schedule match is the primary key"
