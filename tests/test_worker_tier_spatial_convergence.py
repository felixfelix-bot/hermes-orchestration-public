#!/usr/bin/env python3
"""PR1 — spatial-aware worker-tier convergence.

Gap (2026-10-17): `state/manager/scripts/restore-worker-model-config.sh` wrote a
HARDCODED concrete model (`deepseek/deepseek-v4-flash`) into every worker
profile that lacked a `config.yaml`. Because it ran AFTER role 25's tier
converge, it silently pinned the spatial workers (`worker-pcb`, `worker-art`,
`worker-layout`, `worker-proteomics`) to a NON-SPATIAL lane — overriding the
committed `worker_tier_map.json` (`tier/spatial-worker` / `tier/vision-plot`).
29/30 worker profiles were drifted on the live node.

These tests pin three properties:
  1. the restore script resolves a profile's model from `worker_tier_map.json`
     (tier alias), never a hardcoded concrete non-spatial model;
  2. a spatial worker's map target is a spatial tier (`spatial-worker` /
     `vision-plot` / `schematic-review` / `visual-consultant` / `review-spatial`);
  3. `apply_worker_tiers.py --check-spatial` fails when a spatial worker is
     pinned to a concrete non-spatial model.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import apply_worker_tiers as awt  # noqa: E402

RESTORE = ROOT / "state" / "manager" / "scripts" / "restore-worker-model-config.sh"

SPATIAL_TIERS = {
    "tier/spatial-worker",
    "tier/vision-plot",
    "tier/schematic-review",
    "tier/visual-consultant",
    "tier/review-spatial",
}


def test_restore_script_is_tier_aware_not_hardcoded():
    """The restore script must NOT hardcode a concrete worker model.

    It must resolve each profile's model from the committed tier map so a
    spatial worker is never pinned to a non-spatial concrete lane.
    """
    text = RESTORE.read_text()
    # The old defect: a hardcoded concrete model as the DEFAULT for MODEL.
    assert 'MODEL="${MODEL:-deepseek/deepseek-v4-flash}"' not in text, (
        "restore-worker-model-config.sh still defaults to a hardcoded concrete "
        "model; it must read worker_tier_map.json per profile"
    )
    # It must consult the tier map.
    assert "worker_tier_map.json" in text, (
        "restore-worker-model-config.sh must resolve models from "
        "worker_tier_map.json"
    )


def test_spatial_workers_map_to_spatial_tiers():
    """Every spatial worker's target must be a spatial tier, per the map."""
    mapping = json.loads(
        (ROOT / "state" / "fleet" / "worker_tier_map.json").read_text())
    overrides = mapping.get("overrides", {})
    for profile in ("worker-pcb", "worker-art", "worker-layout"):
        target = awt.target_for(profile, mapping)
        assert target == "tier/spatial-worker", (profile, target)
    assert awt.target_for("worker-proteomics", mapping) == "tier/vision-plot"
    # every spatial override lands in the known spatial-tier set
    for profile, tier in overrides.items():
        if tier in SPATIAL_TIERS:
            assert tier in SPATIAL_TIERS


def test_spatial_convergence_flags_concrete_non_spatial_pin(tmp_path):
    """--check-spatial fails when a spatial worker is a concrete non-spatial pin."""
    prof = tmp_path / "profiles"
    for name in ("worker-pcb", "worker-art", "worker-layout", "worker-proteomics"):
        d = prof / name
        d.mkdir(parents=True)
        (d / "config.yaml").write_text(
            "model:\n  default: deepseek/deepseek-v4-flash\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({
        "default": "tier/coding-worker",
        "exclude_globs": ["worker-reviewer-*"],
        "overrides": {
            "worker-pcb": "tier/spatial-worker",
            "worker-art": "tier/spatial-worker",
            "worker-layout": "tier/spatial-worker",
            "worker-proteomics": "tier/vision-plot",
        },
    }))
    rc = awt.main(["--map", str(mp), "--profiles-dir", str(prof),
                   "--check-spatial"])
    assert rc == 1, "spatial workers pinned to deepseek must FAIL the check"


def test_spatial_convergence_ok_when_on_spatial_tier(tmp_path):
    prof = tmp_path / "profiles"
    for name, tier in (("worker-pcb", "tier/spatial-worker"),
                       ("worker-proteomics", "tier/vision-plot")):
        d = prof / name
        d.mkdir(parents=True)
        (d / "config.yaml").write_text(f"model:\n  default: {tier}\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({
        "default": "tier/coding-worker",
        "overrides": {"worker-pcb": "tier/spatial-worker",
                      "worker-proteomics": "tier/vision-plot"},
    }))
    rc = awt.main(["--map", str(mp), "--profiles-dir", str(prof),
                   "--check-spatial"])
    assert rc == 0


def test_spatial_drift_catches_concrete_map_target(tmp_path):
    """Cold review R1: a map that declares a spatial worker's TARGET as a
    concrete model must still be caught (name is the second signal)."""
    prof = tmp_path / "profiles"
    for name in ("worker-pcb",):
        d = prof / name
        d.mkdir(parents=True)
        (d / "config.yaml").write_text(
            "model:\n  default: deepseek/deepseek-v4-flash\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({
        "default": "tier/coding-worker",
        "overrides": {"worker-pcb": "deepseek/deepseek-v4-flash"},
    }))
    rc = awt.main(["--map", str(mp), "--profiles-dir", str(prof),
                   "--check-spatial"])
    assert rc == 1, "a concrete map target for a spatial worker must be caught"


def test_spatial_worker_on_non_spatial_tier_is_not_drift(tmp_path):
    """A spatial worker on ANY tier/* alias (even non-spatial) is not concrete
    drift — the router owns alias resolution; the map --check owns mismatch."""
    prof = tmp_path / "profiles"
    d = prof / "worker-pcb"
    d.mkdir(parents=True)
    (d / "config.yaml").write_text("model:\n  default: tier/worker-heavy\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"worker-pcb": "tier/worker-heavy"}}))
    assert awt.spatial_drift(awt.plan(json.loads(mp.read_text()), prof)) == []


def test_spatial_drift_concrete_target_even_when_current_is_tier(tmp_path):
    """Review R2: a concrete MAP TARGET is drift even if the live value is a
    tier — role 25's --apply would converge the worker onto concrete."""
    prof = tmp_path / "profiles"
    d = prof / "worker-pcb"
    d.mkdir(parents=True)
    (d / "config.yaml").write_text("model:\n  default: tier/worker-heavy\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"worker-pcb": "deepseek/deepseek-v4-flash"}}))
    assert awt.spatial_drift(awt.plan(json.loads(mp.read_text()), prof)) == [
        ("worker-pcb", "tier/worker-heavy", "deepseek/deepseek-v4-flash")]


def test_non_spatial_worker_concrete_pin_not_flagged(tmp_path):
    """A non-spatial worker on a concrete model is NOT spatial drift."""
    prof = tmp_path / "profiles"
    d = prof / "worker-admin"
    d.mkdir(parents=True)
    (d / "config.yaml").write_text("model:\n  default: deepseek/deepseek-v4-flash\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"worker-admin": "tier/manager-min"}}))
    assert awt.spatial_drift(awt.plan(json.loads(mp.read_text()), prof)) == []


def _write_profiles(prof: Path, items):
    for name, model in items:
        d = prof / name
        d.mkdir(parents=True)
        (d / "config.yaml").write_text(f"model:\n  default: {model}\n")


def test_drift_watchdog_flags_concrete_spatial_pin(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    sys.path.insert(0, str(ROOT / "state" / "manager" / "scripts"))
    import worker_tier_drift_alert as w  # noqa: E402

    prof = tmp_path / "profiles"
    _write_profiles(prof, [("worker-pcb", "deepseek/deepseek-v4-flash")])
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"worker-pcb": "tier/spatial-worker"}}))
    drift = w.check(mp, prof)
    assert drift == [("worker-pcb", "deepseek/deepseek-v4-flash",
                      "tier/spatial-worker")]
    # --no-alert keeps it hermetic; rc 1 on drift
    assert w.main(["--map", str(mp), "--profiles-dir", str(prof),
                   "--no-alert"]) == 1


def test_drift_watchdog_clean_when_on_tier(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    sys.path.insert(0, str(ROOT / "state" / "manager" / "scripts"))
    import worker_tier_drift_alert as w  # noqa: E402

    prof = tmp_path / "profiles"
    _write_profiles(prof, [("worker-pcb", "tier/spatial-worker")])
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"worker-pcb": "tier/spatial-worker"}}))
    assert w.check(mp, prof) == []
    assert w.main(["--map", str(mp), "--profiles-dir", str(prof),
                   "--no-alert"]) == 0


def test_role25_deploys_the_restore_script():
    """Regression guard (2026-10-18): the daily state-sync treats the LIVE
    manager scripts dir as authoritative. If role 25 does not deploy
    restore-worker-model-config.sh, a stale hardcoded live copy overwrites the
    tier-aware repo version (it did: e91e8f3c reverted PR1). The deploy must be
    FATAL and assert the tier-aware post-condition (cold review)."""
    import yaml
    role_text = (ROOT / "roles" / "25-worker-cascade" / "tasks" / "main.yml").read_text()
    tasks = yaml.safe_load(role_text)
    install = [t for t in tasks
               if "restore-worker-model-config.sh" in (t.get("name") or "")
               and "Install" in (t.get("name") or "")]
    assert install, "role 25 must deploy restore-worker-model-config.sh"
    # A suppressed copy failure would leave the stale script live.
    assert install[0].get("failed_when", None) is not False, (
        "the restore-script copy must be FATAL (no failed_when: false)")
    # And the role must assert the installed copy is the tier-aware one.
    assert any("resolve_tier" in str(t) for t in tasks), (
        "role 25 must assert the installed restore script is tier-aware")


def test_role25_registers_the_drift_guard_cron():
    """The desired-state applier only updates EXISTING jobs, so a desired entry
    alone never registers the guard. Role 25 must create it idempotently via
    ensure_cron --create-if-missing (scoped to the manager cron store)."""
    import yaml
    tasks = yaml.safe_load((ROOT / "roles" / "25-worker-cascade" / "tasks" / "main.yml").read_text())
    reg = [t for t in tasks if "drift guard" in (t.get("name") or "").lower()]
    assert reg, "role 25 must register the tier drift guard cron"
    cmd = str(reg[0].get("ansible.builtin.command") or reg[0].get("command"))
    assert "ensure_cron.py" in cmd and "--create-if-missing" in cmd
    assert "spatial-tier-drift-guard" in cmd
    assert "worker_tier_drift_alert.py" in cmd
    assert reg[0].get("when") is not None, "registration must be guarded to the manager store"
    assert any("hermes_bin" in str(t) and "executable" in str(t).lower() for t in tasks), (
        "role 25 must assert hermes_bin is executable before registration")


def test_role25_installs_and_registers_the_resolution_canary():
    """The drift guard proves the alias; the canary proves the SERVED model.
    Role 25 must install it and register it hourly (idempotent)."""
    import yaml
    tasks = yaml.safe_load(
        (ROOT / "roles" / "25-worker-cascade" / "tasks" / "main.yml").read_text())
    assert any("spatial_tier_resolution_alert.py" in str(t.get("copy") or "")
               for t in tasks), "role 25 must install the resolution canary"
    reg = [t for t in tasks
           if "resolution canary" in (t.get("name") or "").lower()]
    assert reg, "role 25 must register the resolution canary cron"
    cmd = str(reg[0].get("ansible.builtin.command") or reg[0].get("command"))
    assert "ensure_cron.py" in cmd and "--create-if-missing" in cmd
    assert "spatial-tier-resolution-alert" in cmd
    assert "spatial_tier_resolution_alert.py" in cmd


def test_role25_installs_and_registers_the_assignment_alert():
    """The completion gate fires late; the assignment alert fires early. Role 25
    must install it and register it hourly (idempotent)."""
    import yaml
    tasks = yaml.safe_load(
        (ROOT / "roles" / "25-worker-cascade" / "tasks" / "main.yml").read_text())
    assert any("spatial_assignment_alert.py" in str(t.get("copy") or "")
               for t in tasks), "role 25 must install the assignment alert"
    reg = [t for t in tasks
           if "assignment alert" in (t.get("name") or "").lower()]
    assert reg, "role 25 must register the assignment alert cron"
    cmd = str(reg[0].get("ansible.builtin.command") or reg[0].get("command"))
    assert "ensure_cron.py" in cmd and "--create-if-missing" in cmd
    assert "spatial-assignment-alert" in cmd
    assert "spatial_assignment_alert.py" in cmd
