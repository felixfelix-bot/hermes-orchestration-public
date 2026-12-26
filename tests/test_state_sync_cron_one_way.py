"""The cron stores must be BACKUP-ONLY in state_sync --restore (one_way).

2026-10-09: state_sync's repo->live restore is allowed for ``sanitize-json``
mappings (only ``sanitize-yaml`` was in _ONE_WAY). That let the repo snapshot of
the cron store be restored over the live one, silently reverting field values
the desired-state applier is entitled to mutate at runtime. Observed: the
"Pricing health monitor" reverted ``deliver: local`` -> ``origin`` (the
documented no_agent quota-on-delivery bug, which delivers
"provider quota limit. Fallback chain was exhausted" INSTEAD of the real
finding) because the committed snapshot predated the change.

The cron store is runtime state + history (last_status, next_run_at), not
config. It must be snapshotted forward, never restored back.

Run: python3 -m pytest tests/test_state_sync_cron_one_way.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts" / "sync"))

import state_sync  # noqa: E402

CRON_MAPPINGS = {"manager-cron", "default-home-cron"}
CRON_DSTS = {"state/manager/cron/jobs.json", "state/hermes/cron/jobs.json"}


def _restore_actions(tmp_path, monkeypatch):
    sync = state_sync.StateSync(repo_root=tmp_path, live_root=tmp_path, cred_rules=[])
    captured = {}
    monkeypatch.setattr(
        state_sync.StateSync,
        "_print_plan",
        staticmethod(lambda actions, reverse=False: captured.update(actions=actions)),
    )
    sync.run_restore()
    return captured.get("actions", [])


def test_cron_stores_are_declared_one_way():
    by_name = {m["name"]: m for m in state_sync.default_mappings()}
    for name in CRON_MAPPINGS:
        assert by_name[name].get("one_way") is True, (
            f"{name} must be one_way: the cron store is runtime state, and "
            "restoring it reverts runtime-set deliver/enabled"
        )


def test_restore_skips_cron_stores(tmp_path, monkeypatch):
    actions = _restore_actions(tmp_path, monkeypatch)
    skipped = {a["src"] for a in actions if a["action"] == "skip-one-way"}
    assert CRON_DSTS <= skipped, f"restore did not skip {CRON_DSTS - skipped}"


def test_restore_never_writes_a_cron_store(tmp_path, monkeypatch):
    actions = _restore_actions(tmp_path, monkeypatch)
    offenders = [
        a for a in actions
        if a.get("action") != "skip-one-way"
        and "cron/jobs.json" in str(a.get("dst", ""))
    ]
    assert not offenders, f"restore would write a cron store: {offenders}"
