"""Check-mode contract for role 86-cron-stagger."""
from __future__ import annotations

import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
TASKS = ROOT / "roles/86-cron-stagger/tasks/main.yml"


def _load(path: pathlib.Path):
    return yaml.safe_load(path.read_text())


def _flatten(tasks):
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        yield task
        for key in ("block", "rescue", "always"):
            if key in task:
                yield from _flatten(task[key])


def test_check_mode_runs_readonly_queries_but_skips_apply_assertion():
    """A dry run must not fail on readbacks that an apply run populates."""
    tasks = {t.get("name"): t for t in _flatten(_load(TASKS))}
    readback = tasks["Read back the phased entries from the live crontab"]
    shim = tasks["Read back any leftover iteration-1 shim wrappers"]
    apply = tasks["Reconcile crontab fire times (idempotent projection)"]
    assertion = tasks["Assert the live crontab carries phased entries and no shim wrappers"]

    assert readback.get("check_mode") is False
    assert shim.get("check_mode") is False
    assert apply.get("check_mode") is not False
    assert assertion.get("when") == "cron_stagger_enabled | bool and not ansible_check_mode"
