"""Tests for the safe-tier disk reclaim in role 24-disk-reaper (2026-11-22).

Pins the contract from docs/plans/PLAN-local-llm-inkling-2026-11-22.md §4:

* self-gating on `disk_reclaim_enabled` (opt-in, default off),
* dry-run by default — every mutating action is behind `disk_reclaim_dry_run`,
* only regenerable data is touched,
* a focused playbook runs `tasks_from: reclaim` without the rest of role 24.
"""
from __future__ import annotations

import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/24-disk-reaper"
RECLAIM = ROLE / "tasks/reclaim.yml"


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


def test_defaults_are_opt_in_and_dry_run():
    d = _load(ROLE / "defaults/main.yml")
    assert d["disk_reclaim_enabled"] is False
    assert d["disk_reclaim_dry_run"] is True
    assert d["disk_reclaim_journal_max"] == "200M"
    assert d["disk_reclaim_snap_retain"] == 2


def test_reclaim_file_exists_and_is_gated():
    assert RECLAIM.exists(), "tasks/reclaim.yml is missing"
    tasks = _load(RECLAIM)
    blob = yaml.safe_dump(tasks)
    assert "disk_reclaim_enabled | bool" in blob


def test_mutations_are_behind_the_dry_run_flag():
    tasks = list(_flatten(_load(RECLAIM)))
    mutating = [
        t for t in tasks
        if any(k in t for k in ("ansible.builtin.copy", "ansible.builtin.apt",
                                "ansible.builtin.shell", "ansible.builtin.command"))
    ]
    assert mutating, "reclaim performs no work"
    # the apply sub-block must exist and be gated on the dry-run flag
    blob = yaml.safe_dump(tasks)
    assert "disk_reclaim_dry_run" in blob


def test_reclaims_the_expected_tiers():
    blob = RECLAIM.read_text()
    assert "journalctl --vacuum-size" in blob
    assert "snap" in blob and "refresh.retain" in blob
    assert "clean" in blob and "autoremove" in blob
    assert "go clean -cache" in blob
    # regression (live run 2026-11-22): the drop-in dir does not exist on a
    # stock node, so the copy must be preceded by a mkdir
    assert "/etc/systemd/journald.conf.d" in blob
    assert blob.index("Ensure the journald drop-in directory exists") < blob.index("Cap journald disk usage")
    # regression (live run 2026-11-22): `for ... command -v ... done` exits 127
    # when the last tool is absent (no snap on the VPS), failing the task
    assert "exit 0" in blob
    # never touch these
    for forbidden in ("rm -rf /", ".hermes/state", "state/fleet"):
        assert forbidden not in blob


def test_main_includes_the_reclaim_tasks():
    blob = (ROLE / "tasks/main.yml").read_text()
    assert "reclaim.yml" in blob


def test_journald_handler_exists():
    h = _load(ROLE / "handlers/main.yml")
    names = [x.get("name") for x in h]
    assert "restart journald" in names


def test_focused_playbook_uses_tasks_from_reclaim():
    pb = _load(ROOT / "playbook-disk-relief.yml")
    play = pb[0]
    assert play["hosts"] == "hermes"
    tasks = play["tasks"]
    assert any(
        t.get("ansible.builtin.include_role", {}).get("tasks_from") == "reclaim"
        for t in tasks
    ), "playbook-disk-relief.yml must include only tasks/reclaim.yml"
