#!/usr/bin/env python3
"""Contract — compression governors (2026-10-13).

Two fixes:
 1. The governor cron wrappers ran system ``python3`` (no ``ruamel``) and looked
    for ``configctl`` at ``~/hermes-orchestration`` (absent on node-f) -> the
    dynamic-context governor cron errored with ``configctl not found``. They now
    use the fork venv and resolve the configctl clone.
 2. ``dynamic-context-length-governor`` fought config-as-code: its tier-resolved
    model detection pinned the manager ``context_length`` to 262144 vs the
    desired 1048576. It is disabled; the Kalman growth (threshold) governor
    remains.

Run: python3 -m pytest tests/test_compression_governor.py -q
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "state" / "manager" / "scripts"
WRAP = (SCRIPTS / "compression-growth-governor.sh").read_text()
WRAP_DYN = (SCRIPTS / "dynamic-context-length-governor.sh").read_text()
CRON = json.loads((ROOT / "state" / "fleet" / "cron_desired_state.json").read_text())
ROLE46 = (ROOT / "roles" / "46-cron-dispatcher" / "tasks" / "main.yml").read_text()


def test_wrappers_use_the_fork_venv_python():
    for w in (WRAP, WRAP_DYN):
        assert "hermes-agent/venv/bin/python" in w
        assert "exec python3 " not in w


def test_wrappers_resolve_configctl_repo():
    for w in (WRAP, WRAP_DYN):
        assert "CONFIGCTL_REPO" in w


def _gov_jobs() -> dict:
    def find(d):
        if isinstance(d, dict):
            if "4fbae8ad882c" in d:
                return d
            for v in d.values():
                r = find(v)
                if r:
                    return r
        return None
    return find(CRON) or {}


def test_dynamic_context_governor_disabled():
    assert _gov_jobs().get("4fbae8ad882c", {}).get("enabled") is False


def test_threshold_governor_still_enabled():
    assert _gov_jobs().get("69648c5fb509", {}).get("enabled") is True


def test_role46_does_not_reenable_the_disabled_governor():
    assert "4fbae8ad882c:dynamic-context-length-governor.sh" not in ROLE46
    assert "69648c5fb509:compression-growth-governor.sh" in ROLE46
