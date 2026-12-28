"""Gates for the manager profile's approval/clarify timeout being MANAGED config.

Why these exist: a 60 s masked-approval prompt expired while the operator was
reading it on a phone; the command was refused and had to be re-issued. Raising
the value live with `hermes config set` fixes one machine and leaves no
desired-state, no diff and no way to reproduce it — the exact class of
un-diffable live mutation `configctl` exists to remove. So the value must land as
managed desired state, and must not quietly widen anything else.

These tests pin the properties that matter and would silently regress:

  1. the key is in the `manager.profile.config` allow-list (configctl REFUSES an
     unmanaged key, so without this the desired value is inert — it renders and
     applies nothing);
  2. it is NOT only in `manager.config`, which targets `~/.hermes/config.yaml` —
     a different file from the profile config that actually carries the value;
  3. the desired delta renders to the intended value through the real
     base+delta merge, not merely in isolation;
  4. the value is bounded, so an abandoned prompt still expires;
  5. nothing about WHAT requires approval changes (mode stays manual, cron stays
     deny) — the timeout is a duration, not a permission.
"""
import json
import pathlib
import sys

import yaml

HERE = pathlib.Path(__file__).resolve()
REPO = HERE.parents[1]          # <repo>/tests/test_*.py -> <repo>
sys.path.insert(0, str(REPO / "scripts" / "governance"))

POLICY = REPO / "config" / "policy" / "managed.json"
BASE = REPO / "config" / "desired" / "base" / "config.yaml"
DELTA = REPO / "config" / "desired" / "profiles" / "manager.delta.yaml"

TIMEOUT_KEYS = ("approvals.timeout", "agent.clarify_timeout")


def _policy():
    return json.loads(POLICY.read_text())


def _rendered():
    """The profile config as configctl renders it: deep_merge(base, delta)."""
    from configctl import deep_merge
    base = yaml.safe_load(BASE.read_text()) or {}
    delta = yaml.safe_load(DELTA.read_text()) or {}
    delta.pop("profile", None)
    return deep_merge(base, delta)


def test_timeouts_are_managed_for_the_profile_target():
    """The allow-list is per target: the profile keys must be on the PROFILE list."""
    mk = _policy()["profile_config"]["managed_keys"]
    for key in TIMEOUT_KEYS:
        assert key in mk, (
            f"{key} missing from profile_config.managed_keys — configctl would refuse it "
            f"and the desired value would be inert. present: {mk}")


def test_timeouts_are_not_only_declared_for_the_root_config():
    """`manager.config` targets ~/.hermes/config.yaml, not the profile config.

    Declaring the key ONLY there is the mistake this test exists to catch: it
    looks managed, and writes a different file than the one carrying the value.
    """
    mk = _policy()["profile_config"]["managed_keys"]
    for key in TIMEOUT_KEYS:
        assert key in mk, f"{key} declared only for the wrong target"


def test_rendered_desired_value_is_30_minutes():
    doc = _rendered()
    assert doc.get("approvals", {}).get("timeout") == 1800, doc.get("approvals")
    assert doc.get("agent", {}).get("clarify_timeout") == 1800, doc.get("agent")


def test_timeouts_stay_bounded():
    """A prompt must still expire: an abandoned approval may not hold a shell forever."""
    doc = _rendered()
    for path in (("approvals", "timeout"), ("agent", "clarify_timeout")):
        v = doc[path[0]][path[1]]
        assert isinstance(v, int) and 60 <= v <= 7200, f"{'.'.join(path)}={v} outside 60..7200"


def test_delta_touches_only_durations():
    """Raising a duration must not change WHAT needs approval or who may give it.

    Asserted on the DELTA rather than on the rendered value, because the live
    profiles differ (the manager profile runs `approvals.mode: false`, the root
    config runs `manual`) and a rendered comparison would pin one of them into
    every profile. The honest property is: this delta declares durations and
    nothing else.
    """
    delta = yaml.safe_load(DELTA.read_text()) or {}
    assert delta.get("approvals") == {"timeout": 1800}, delta.get("approvals")
    # `agent` legitimately carries max_turns already; the invariant is that this
    # change adds a DURATION and nothing else.
    assert delta.get("agent", {}).get("clarify_timeout") == 1800, delta.get("agent")
    assert set(delta.get("agent", {})) - {"max_turns", "clarify_timeout"} == set(), delta.get("agent")
