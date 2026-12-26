#!/usr/bin/env python3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_converge_scripts_prefer_canonical_repos_checkout():
    for name in ("run-converge.sh", "converge_drain.sh", "converge_request.sh"):
        s = (ROOT / "scripts" / "fleet" / name).read_text()
        assert "$HOME/repos/hermes-orchestration" in s, name


def test_run_converge_refuses_stale_fetch_failure():
    s = (ROOT / "scripts" / "fleet" / "run-converge.sh").read_text()
    assert "git fetch origin failed" in s
    assert "stale origin/master refused" in s


def test_role29_precheck_requires_fleet_auto_hooks():
    s = (ROOT / "roles" / "29-live-router" / "tasks" / "main.yml").read_text()
    assert "Assert deploy source is Fleet-auto capable" in s
    assert "_AUTO_TIER_PROFILES" in s


def test_guard_remediation_queues_and_respects_cooldown(tmp_path):
    import sys, stat
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    import router_auto_guard as g
    marker = tmp_path / "queued.txt"
    script = tmp_path / "converge_request.sh"
    script.write_text("#!/bin/sh\necho queued >> " + str(marker) + "\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    st = tmp_path / "remediate.json"
    assert g._remediate(tmp_path, str(script), "node-f", 600, now=1000,
                        state_path=st) == "queued"
    assert marker.read_text().strip() == "queued"
    assert g._remediate(tmp_path, str(script), "node-f", 600, now=1100,
                        state_path=st) == "cooldown"
    assert marker.read_text().strip() == "queued"
