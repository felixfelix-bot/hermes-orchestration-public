"""A monitor's alert path must not depend on which copy of the script runs.

2026-10-20: `spatial_tier_resolution_alert.py` failed in the cron with
`operator_alert unavailable: No module named 'operator_alert'` — but only on the runs
where a tier GENUINELY failed. The script inserts its own directory into sys.path and
imports `operator_alert` from there; the bare-home copy (~/.hermes/scripts) had the
module beside it, the manager-PROFILE copy did not, and the profile copy is what the
scheduler executes for this job. Result: healthy runs exited 0 (import never reached),
failing runs exited 1 with the alert silently unposted — a monitor that goes mute
exactly when it should be loud.

The fix ships operator_alert.py to BOTH homes (role 11). These tests pin the invariant
for every repo alert script that imports a sibling module.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALERT_DIR = ROOT / "scripts" / "fleet"


def _imported_siblings(path: Path) -> set[str]:
    """Sibling module names a script imports relative to its own directory."""
    src = path.read_text()
    names = set()
    # Only scripts that pin imports to their OWN directory (a bare
    # sys.path.insert(<dir of __file__>) with no fallback search) depend on siblings.
    # Scripts with a multi-dir loader (spatial_assignment_alert._load_modules) resolve
    # from fallback dirs and are not flagged.
    if re.search(r"sys\.path\.insert\(0[^)]*__file__[^)]*\)", src) and \
            "def _load_modules" not in src:
        for m in re.finditer(r"^\s*import (\w+)|^\s*from (\w+) import", src, re.M):
            names.add(m.group(1) or m.group(2))
    return names


def test_every_alert_scripts_sibling_imports_resolve():
    """Any module an alert script imports from its own dir must exist there."""
    missing = []
    for f in ALERT_DIR.glob("*alert*.py"):
        for name in sorted(_imported_siblings(f)):
            # only modules that are NEITHER stdlib NOR present as siblings are problems
            import importlib.util
            spec = importlib.util.find_spec(name)
            if spec is not None and "site-packages" not in (spec.origin or "") \
                    and (ALERT_DIR / f"{name}.py").exists() is False \
                    and "hermes" not in (spec.origin or ""):
                continue                     # stdlib: resolves everywhere
            if (ALERT_DIR / f"{name}.py").exists():
                continue                     # sibling present: fine
            if spec is not None and "hermes" not in (spec.origin or ""):
                continue                     # third-party/site: assumed present
            missing.append(f"{f.name} -> {name}")
            if not (ALERT_DIR / f"{name}.py").exists():
                missing.append(f"{f.name} -> {name}")
    assert not missing, (
        "alert scripts import siblings that are NOT shipped beside them "
        "(the alert path breaks when the copy without the sibling runs): "
        + "; ".join(missing))


def test_operator_alert_ships_with_the_alert_scripts():
    assert (ALERT_DIR / "operator_alert.py").exists(), (
        "operator_alert.py vanished from scripts/fleet — spatial_*_alert.py go mute")


def test_role_installs_operator_alert_into_both_homes():
    role = ROOT / "roles" / "11-alert-integrity" / "tasks" / "main.yml"
    body = role.read_text()
    assert "operator_alert.py" in body, (
        "role 11 no longer installs operator_alert.py; the profile-home copy of the "
        "alert scripts loses its sibling import again")
    assert "{{ hermes_home }}/profiles/manager/scripts" in body
    assert "{{ cron_hermes_home }}/scripts" in body