"""Role 18-fleet-balance must converge its crons through ensure_cron.py.

Regression (2026-10-09, operator paged 4x): `hermes cron create` APPENDS a new
job whenever the role's absence check misses an existing one. Role 18 hand-rolled
that check as `have=$(hermes cron list) ; grep -q '<name>'` — a fragile
text-scraping check whose failure mode is SILENT (it re-creates, never errors).

Measured on node-a 2026-10-09: 251 cron jobs, 6 names duplicated across 17
live entries (alert-research x6, freeze-guard x5, operator-decisions-digest x4,
fleet-load-imbalance x4, pr-rereview-request x2, fleet-visibility x2), created in
bursts on every converge run (12:33, 15:24, 17:59, 18:22).

Worse, the failure-breaker pauses a looping job by DISABLING it (keyed by job
id); a disabled job is invisible to `cron list` (needs --all), so the next
converge re-created it under a NEW id, orphaning the breaker's state and paging
the operator again.

`scripts/governance/ensure_cron.py` already solves this: it reads jobs.json
directly (no CLI text parsing), matches by NAME, keeps the best of >1 and removes
the rest by id, and converges schedule/script/no_agent in place. Roles 06-graphify
and 29-live-router already use it. Role 18 must too.
"""
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TASKS = REPO / "roles" / "18-fleet-balance" / "tasks" / "main.yml"

# The jobs role 18 owns (name -> script). Every one must go through ensure_cron.
OWNED = [
    "fleet-load-imbalance",
    "operator-decisions-digest",
    "freeze-guard",
    "alert-research",
    "pr-rereview-request",
    "fleet-visibility",
    "home-repo-guard",
    "fleet-scheduler-liveness",
]


@pytest.fixture(scope="module")
def text() -> str:
    assert TASKS.exists(), f"missing {TASKS}"
    return TASKS.read_text()


def test_role_uses_ensure_cron(text):
    """The role must converge via the idempotent tool, not raw cron create."""
    assert "ensure_cron.py" in text, (
        "role 18 must register its crons through scripts/governance/ensure_cron.py "
        "(dedupes by name, removes extras by id) — see card t_75227fa9"
    )


def test_role_does_not_scrape_cron_list(text):
    """No hand-rolled `cron list` + grep absence check (the duplicate source)."""
    assert not re.search(r"cron\s+list", text), (
        "role 18 must not scrape `hermes cron list` output: disabled jobs are "
        "absent from the default listing, so a breaker-paused job looks missing "
        "and gets re-created with a new id"
    )


def test_role_does_not_call_bare_cron_create(text):
    """`cron create` outside ensure_cron is the append-on-every-run bug."""
    assert not re.search(r"cron\s+create", text), (
        "raw `hermes cron create` appends a duplicate on every converge; "
        "ensure_cron.py owns creation now"
    )


def test_every_owned_job_is_converged(text):
    missing = [n for n in OWNED if n not in text]
    assert not missing, f"jobs no longer registered by the role: {missing}"


def test_ensure_cron_pinned_to_the_cron_home(text):
    """Must pass --hermes-home, or it converges the wrong profile's store."""
    for flag in ("--hermes-home", "--hermes-bin", "--create-if-missing"):
        assert flag in text, f"ensure_cron invocation missing {flag}"
