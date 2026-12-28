#!/usr/bin/env python3
"""Tests for the session-auto-reset desired state (config-as-code).

Why this file exists
--------------------
Auto-reset was configured IMPERATIVELY and duplicated: 61 live profile configs
each carried a hand-copied ``session_reset: {mode: both, idle_minutes: 1440,
at_hour: 4}`` block plus the same block in ``~/.hermes/config.yaml``. Nothing
versioned it, so nothing could detect a regression: the next profile seeded from
live would inherit the reset, and a re-enable anywhere else would silently bring
it back. Measured cost of that setting (2026-10-08): 50 sessions reset in 7 days
across 17 chats, ~1.31B cache-read + ~49M input tokens discarded, median
mid-task size 158 messages.

The invariant these tests pin: the REPO desired state disables gateway
auto-reset (``mode: none``) and the keys are MANAGED, so configctl drift-detect
covers them for every profile. Context then persists until the compaction valve
(``compression.*``, already managed) fires.

Run: /usr/bin/python3 -m pytest scripts/governance/test_configctl_session_reset.py -v
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CONFIGCTL = HERE / "configctl.py"
MANAGED_JSON = REPO / "config" / "policy" / "managed.json"
BASE_YAML = REPO / "config" / "desired" / "base" / "config.yaml"
MANAGER_DELTA = REPO / "config" / "desired" / "profiles" / "manager.delta.yaml"

# Every session_reset key the gateway's SessionResetPolicy reads
# (gateway/config.py::SessionResetPolicy). `mode` is the lever; the rest are the
# values that must not survive a re-enable with the OLD 4am/idle-24h shape.
RESET_KEYS = [
    "session_reset.mode",
    "session_reset.at_hour",
    "session_reset.idle_minutes",
    "session_reset.notify",
    "session_reset.bg_process_max_age_hours",
]


def _load_configctl():
    spec = importlib.util.spec_from_file_location("configctl_session_reset_mod", CONFIGCTL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cc = _load_configctl()
managed = json.loads(MANAGED_JSON.read_text())
base = cc.read_doc(BASE_YAML, "yaml") or {}


# ── the desired state itself ────────────────────────────────────────────────
def test_base_desired_state_disables_auto_reset():
    """The shared profile BASE must disable gateway auto-reset.

    This is the single home for the value, so no profile can re-introduce the
    reset by omission.
    """
    assert "session_reset" in base, (
        "config/desired/base/config.yaml no longer declares session_reset — "
        "auto-reset would fall back to the upstream default and silently "
        "re-enable (mode defaults to 'none' upstream, but a live 4am block "
        "would stop being drift-detected)"
    )
    assert base["session_reset"]["mode"] == "none", (
        f"auto-reset must be disabled in desired state, got "
        f"{base['session_reset']['mode']!r}"
    )


def test_desired_state_does_not_pin_the_old_reset_schedule():
    """A re-enable must be a deliberate act, not a leftover 4am/idle-24h default."""
    sr = base["session_reset"]
    assert sr.get("at_hour", 4) == 4, "at_hour is inert under mode:none"
    assert sr.get("idle_minutes", 1440) == 1440, "idle_minutes is inert under mode:none"
    assert "notify" not in sr or sr["notify"] is True


# ── the keys must be configctl-managed, or drift is invisible ───────────────
def test_reset_keys_are_managed_for_every_profile():
    mkeys = (managed.get("profile_config") or {}).get("managed_keys") or []
    missing = [k for k in RESET_KEYS if not cc.key_is_managed(mkeys, k)]
    assert not missing, (
        "session_reset keys are not covered by profile_config.managed_keys, so "
        f"configctl cannot drift-detect a re-enabled reset: {missing}"
    )


def test_reset_keys_are_managed_for_the_gateway_config():
    """~/.hermes/config.yaml is what the gateway actually reads."""
    mkeys = (managed.get("managed_keys") or {}).get("manager.config") or []
    missing = [k for k in RESET_KEYS if not cc.key_is_managed(mkeys, k)]
    assert not missing, (
        "session_reset keys are not covered by manager.config managed_keys: "
        f"{missing}"
    )


def test_notify_is_managed_because_it_is_a_separate_reset_side_effect():
    """`notify` gates the operator-visible reset message; unmanaged = unsilenceable."""
    for lane in ("profile_config", "manager.config"):
        mkeys = (managed.get("profile_config") or {}).get("managed_keys") or [] \
            if lane == "profile_config" else \
            (managed.get("managed_keys") or {}).get("manager.config") or []
        assert cc.key_is_managed(mkeys, "session_reset.notify"), lane


# ── the render path that actually writes live ───────────────────────────────
def test_rendered_manager_profile_disables_auto_reset():
    """base ⊕ manager.delta is what configctl writes to the live profile."""
    delta = cc.read_doc(MANAGER_DELTA, "yaml") or {}
    delta.pop("profile", None)
    rendered = cc.deep_merge(base, delta)
    assert rendered["session_reset"]["mode"] == "none", (
        "the rendered manager profile would re-enable auto-reset"
    )


def test_no_managed_profile_delta_re_enables_auto_reset():
    """No per-profile delta may override the base back to an active mode."""
    ddir = REPO / "config" / "desired" / "profiles"
    offenders = []
    for f in sorted(ddir.glob("*.delta.yaml")):
        delta = cc.read_doc(f, "yaml") or {}
        sr = delta.get("session_reset")
        if isinstance(sr, dict) and sr.get("mode") not in (None, "none"):
            offenders.append((f.name, sr.get("mode")))
    assert not offenders, f"profile deltas re-enable auto-reset: {offenders}"
