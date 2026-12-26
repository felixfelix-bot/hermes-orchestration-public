"""Every cron script a role registers must be installed where the cron resolves it.

Regression (2026-10-09, job 5a6db18662a5 paging the operator every 10 minutes):
role 18 registered a cron for `fleet_scheduler_liveness.py` but the script was
never added to the task that installs fleet scripts into the PROFILE scripts dir.
All 219 cron jobs in this fleet use RELATIVE script names, and the runner resolves
a relative name against `{{ hermes_home }}/profiles/manager/scripts/`. So every
tick failed with:

    Script not found: .../profiles/manager/scripts/fleet_scheduler_liveness.py

A no_agent job that exits non-zero is delivered as a failure alert — hence the
operator was paged every 10 minutes, forever.

Invariant this test locks in: for every script basename a role hands to a cron
registration, the same role must also install that basename into the profile
scripts dir. Registering without installing ships a job that is born broken.
"""
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "18-fleet-balance" / "tasks" / "main.yml"

# Scripts legitimately resolved from an absolute path or another profile.
EXEMPT: set[str] = set()

# --- parsers -----------------------------------------------------------------

_TASK_SPLIT = re.compile(r"\n- name:")
_SCRIPT_ITEM = re.compile(r"script:\s*([A-Za-z0-9_.\-]+\.(?:py|sh))")
_LOOP_FILE = re.compile(r"^\s*-\s+([A-Za-z0-9_.\-]+\.(?:py|sh))\s*$", re.M)


def _tasks(text: str) -> list[str]:
    return _TASK_SPLIT.split(text)[1:]


def _registered_scripts(text: str) -> set[str]:
    """Basenames registered by a cron-registration task (ensure_cron / cron create)."""
    found: set[str] = set()
    for block in _tasks(text):
        if not re.search(r"ensure_cron\.py|cron\s+(?:create|add)\b", block):
            continue
        for m in _SCRIPT_ITEM.finditer(block):
            found.add(Path(m.group(1)).name)
    return found


def _installed_to_profile(text: str) -> set[str]:
    """Basenames installed by a copy task whose dest is the profile scripts dir."""
    installed: set[str] = set()
    for block in _tasks(text):
        if "copy:" not in block:
            continue
        if "profiles/manager/scripts" not in block:
            continue
        # Loop form: bare `- file.py` items.
        installed.update(_LOOP_FILE.findall(block))
        # Direct form: dest names the file outright.
        for m in re.finditer(r"dest:\s*[^\n]*profiles/manager/scripts/([A-Za-z0-9_.\-]+\.(?:py|sh))", block):
            installed.add(m.group(1))
    return installed


# --- tests -------------------------------------------------------------------

@pytest.fixture(scope="module")
def role_text() -> str:
    assert ROLE.is_file(), f"role not found: {ROLE}"
    return ROLE.read_text()


def test_parsers_find_something(role_text):
    """Guard the guard: stale regexes must fail loudly, never pass vacuously."""
    assert _registered_scripts(role_text), "no cron registrations parsed — regex is stale"
    assert _installed_to_profile(role_text), "no profile-dir installs parsed — regex is stale"


def test_registered_cron_scripts_are_installed_to_profile_dir(role_text):
    registered = _registered_scripts(role_text) - EXEMPT
    installed = _installed_to_profile(role_text)
    missing = sorted(registered - installed)
    assert not missing, (
        "role registers these cron scripts but never installs them into the profile "
        f"scripts dir, so each job fails with 'Script not found': {missing}\n"
        f"  registered: {sorted(registered)}\n"
        f"  installed to profile: {sorted(installed)}"
    )
