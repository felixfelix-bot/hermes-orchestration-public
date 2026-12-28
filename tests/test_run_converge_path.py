#!/usr/bin/env python3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_converge_scripts_prefer_canonical_repos_checkout():
    for name in ("run-converge.sh", "converge_drain.sh", "converge_request.sh"):
        s = (ROOT / "scripts" / "fleet" / name).read_text()
        assert "$HOME/repos/hermes-orchestration" in s, name


def test_converge_timer_rearms_after_each_drain():
    """A long oneshot drain must schedule a later tick. OnUnitActiveSec left
    node-f's timer at infinity after a long run, stranding queue entries."""
    s = (ROOT / "systemd" / "converge-queue.timer").read_text()
    assert "OnUnitInactiveSec=60s" in s
    assert "OnUnitActiveSec=" not in s


def test_run_converge_refuses_stale_fetch_failure():
    s = (ROOT / "scripts" / "fleet" / "run-converge.sh").read_text()
    assert "git fetch origin failed" in s
    assert "stale origin/master refused" in s


def test_role29_precheck_requires_fleet_auto_hooks():
    s = (ROOT / "roles" / "29-live-router" / "tasks" / "main.yml").read_text()
    assert "Assert deploy source is Fleet-auto capable" in s
    assert "_AUTO_TIER_PROFILES" in s


def test_role29_stale_source_guard_requires_fleet_tier_registry():
    """2026-12-27 incident: an out-of-date deploy source overwrote the live
    model_tiers.yaml with a registry lacking tier/fleet-*, so every tier
    request 503ed "no lane declares this model" for a day. The deploy must
    fail closed before reload when the SOURCE lacks the tier registry, the
    tier resolver, or the response-cost module — on any node, whatever clone
    or worktree drifted."""
    s = (ROOT / "roles" / "29-live-router" / "tasks" / "main.yml").read_text()
    assert "Assert deploy source ships the fleet tier registry" in s
    for alias in ("tier/fleet-1:", "tier/fleet-3:", "tier/fleet-5:"):
        assert alias in s, alias
    assert "def resolve_tier" in s
    assert "def attach_cost" in s
    assert "src/response_cost.py" in s


def test_role29_drift_guard_reads_back_new_router_modules():
    """The post-deploy stat/assert read-back must cover the new src/ modules;
    the bundle deploys the whole src/ dir but the drift guard only verifies
    what is listed."""
    s = (ROOT / "roles" / "29-live-router" / "tasks" / "main.yml").read_text()
    for repo, live in (
        ("scripts/engine/src/response_cost.py", "src/response_cost.py"),
        ("scripts/engine/src/ollama_lanes.py", "src/ollama_lanes.py"),
        ("scripts/engine/src/ollama_quota_tracker.py", "src/ollama_quota_tracker.py"),
    ):
        assert "{repo: %s, live: %s}" % (repo, live) in s, repo


def test_role29_probes_deployed_tier_registry_after_deploy():
    """Fail the converge when the DEPLOYED registry cannot resolve the fleet
    tiers — the exact user-visible outage of 2026-12-27 must never be able to
    report deploy success again."""
    s = (ROOT / "roles" / "29-live-router" / "tasks" / "main.yml").read_text()
    assert "Probe the deployed tier registry" in s
    assert "resolve_tier" in s
    assert "unknown_tier" in s
    assert "not ansible_check_mode" in s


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
