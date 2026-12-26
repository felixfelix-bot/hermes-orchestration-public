"""Wiring tests for the fleet-hygiene fixes (2026-10-30).

These are config-as-code assertions: the state pipeline must be enabled by the
role that installs its units, and the governor wrappers must be deployed from
one canonical source to every path a caller can resolve.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text()


def test_state_merge_units_are_desired_state() -> None:
    service = ROOT / "config/desired/systemd/hermes-state-merge.service"
    timer = ROOT / "config/desired/systemd/hermes-state-merge.timer"
    assert service.is_file()
    assert timer.is_file()
    assert "state_merge.sh" in service.read_text()
    timer_text = timer.read_text()
    assert "[Timer]" in timer_text
    assert "OnUnitActiveSec" in timer_text


def test_role23_enables_the_state_pipeline_timers() -> None:
    tasks = _read("roles/23-state-sync/tasks/main.yml")
    assert "systemctl --user enable --now" in tasks
    for timer in (
        "hermes-state-sync.timer",
        "hermes-state-merge.timer",
        "hermes-primary-reconcile.timer",
    ):
        assert timer in tasks, f"role 23 must enable {timer}"


def test_role46_installs_governor_wrappers_to_both_paths() -> None:
    tasks = _read("roles/46-cron-dispatcher/tasks/main.yml")
    assert "profiles/manager/scripts" in tasks
    assert "{{ hermes_home }}/scripts/{{ item }}" in tasks, (
        "the shared scripts copy must come from the same canonical source"
    )
    for name in ("compression-growth-governor.sh",
                 "dynamic-context-length-governor.sh"):
        assert name in tasks


def test_governor_wrappers_guard_the_state_branch() -> None:
    for rel in ("state/manager/scripts/compression-growth-governor.sh",
                "state/manager/scripts/dynamic-context-length-governor.sh"):
        text = _read(rel)
        assert "CONFIGCTL_REPO" in text
        assert "not state/<node>" in text, (
            f"{rel} must refuse a worktree that is not on state/<node>"
        )
