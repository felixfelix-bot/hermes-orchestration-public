"""The GATEWAY config must carry the approval timeout too, not just the profile delta.

Measured 2026-11-03: `tools/approval_context.py::_get_approval_config` reads
`hermes_cli.config.load_config_readonly()` — the EFFECTIVE config, which resolves the profile
first and the global second. A change that only touches
`config/desired/profiles/manager.delta.yaml` therefore fixes the manager lane and leaves the
GATEWAY lane at its old value, so a gateway-hosted session still blocks on the 60 s prompt.

These tests pin that BOTH surfaces declare the same value, so the two cannot drift apart and a
future edit cannot quietly fix one lane only.
"""
import pathlib
import sys

import yaml

HERE = pathlib.Path(__file__).resolve()
REPO = HERE.parents[1]
GLOBAL_DESIRED = REPO / "config" / "desired" / "manager" / "config.yaml"
PROFILE_DELTA = REPO / "config" / "desired" / "profiles" / "manager.delta.yaml"


def _timeout(path, label):
    d = yaml.safe_load(path.read_text()) or {}
    assert "approvals" in d, f"{label} declares no approvals block"
    t = d["approvals"].get("timeout")
    assert isinstance(t, int), f"{label} approvals.timeout is not an int: {t!r}"
    return t


def test_global_desired_declares_the_timeout():
    assert _timeout(GLOBAL_DESIRED, "desired/manager/config.yaml (gateway lane)") == 1800


def test_profile_delta_declares_the_timeout():
    assert _timeout(PROFILE_DELTA, "desired/profiles/manager.delta.yaml (profile lane)") == 1800


def test_the_two_lanes_agree():
    """One value, two surfaces. A mismatch means one lane blocks at a different timeout than the
    other, which is exactly the bug this pair of files exists to prevent."""
    g = _timeout(GLOBAL_DESIRED, "gateway")
    p = _timeout(PROFILE_DELTA, "profile")
    assert g == p, f"gateway approvals.timeout={g} but profile approvals.timeout={p}"


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as e:
                fails += 1
                print(f"FAIL {name}: {e}")
    sys.exit(1 if fails else 0)
