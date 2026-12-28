#!/usr/bin/env python3
"""Draft-PR policy: draft only in repos we do NOT control.

Operator policy (2026-12-05): a draft PR is a signal of deference, reserved for
upstream repos someone else controls. In a repo we maintain — anything mergeable
by fleet or example-user — a finished + tested PR should be **ready**, not a
draft. The bug was that `consolidation_surface.DEFAULTS["draft"]` was a hardcoded
`True` and `is_maintainer()` (already computed!) was used only to decide
fork-vs-direct, never the draft flag. Result: every consolidation PR opened as a
draft, including in our own repos, where drafts then sat unmerged.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "consolidation_surface", ROOT / "scripts" / "fleet" / "consolidation_surface.py"
)
cs = importlib.util.module_from_spec(_spec)
sys.modules["consolidation_surface"] = cs
_spec.loader.exec_module(cs)

resolve_draft = cs.resolve_draft


# ── the policy that matters: "auto" ─────────────────────────────────────────

def test_auto_is_ready_in_a_repo_we_maintain():
    assert resolve_draft("auto", own_repo=True) is False


def test_auto_is_draft_in_a_repo_we_do_not_control():
    assert resolve_draft("auto", own_repo=False) is True


def test_default_config_is_auto_not_true():
    """Regression guard: the hardcoded `True` is what caused the flood."""
    assert cs.DEFAULTS["draft"] == "auto"


# ── explicit operator overrides are honoured verbatim ───────────────────────

def test_explicit_true_forces_draft_even_in_our_own_repo():
    for value in (True, "true", "TRUE", "yes", "on", "1"):
        assert resolve_draft(value, own_repo=True) is True, value


def test_explicit_false_never_drafts():
    for value in (False, "false", "FALSE", "no", "off", "0"):
        assert resolve_draft(value, own_repo=False) is False, value


def test_unknown_string_falls_back_to_the_safe_policy():
    """An unparseable config value must not silently make us assertive."""
    assert resolve_draft("banana", own_repo=False) is True
    assert resolve_draft("banana", own_repo=True) is False


def test_none_still_resolves_to_the_safe_policy():
    assert resolve_draft(None, own_repo=False) is True
    assert resolve_draft(None, own_repo=True) is False


# ── the call site must actually pass the flag through ───────────────────────

def test_pr_creation_receives_the_resolved_flag_not_the_raw_policy():
    src = (ROOT / "scripts" / "fleet" / "consolidation_surface.py").read_text()
    assert "pr_draft = resolve_draft(draft, own_repo)" in src
    assert "draft=pr_draft" in src
    # the old raw passthrough must be gone
    assert "labels, draft=draft)" not in src


def test_ownership_is_derived_from_is_own_repo_and_from_our_fork():
    src = (ROOT / "scripts" / "fleet" / "consolidation_surface.py").read_text()
    assert "own_repo = is_own_repo(info)" in src
    # a branch pushed to OUR fork is ours to manage -> ready PR
    assert "own_repo = True" in src


def test_result_row_records_the_draft_decision():
    """So a run report can be audited without re-querying GitHub."""
    src = (ROOT / "scripts" / "fleet" / "consolidation_surface.py").read_text()
    assert '"draft": pr_draft' in src


# ── ownership: the operator's rule ──────────────────────────────────────────

def test_own_handles_are_the_two_operator_accounts():
    assert cs.OWN_HANDLES == {"fleet", "example-user"}


def test_repo_owned_by_either_handle_is_ours():
    """Ownership must not depend on which token is currently active.

    Measured: `fleet/tollgate` returns `.permissions.maintain=false` when the
    running credential is example-user, so a permissions-only check classified
    one of our own repos as a guest repo and would have opened a draft PR there.
    """
    for owner in ("fleet", "example-user"):
        info = {"owner": {"login": owner}, "permissions": {"push": True}}
        assert cs.is_own_repo(info) is True, owner
        assert resolve_draft("auto", cs.is_own_repo(info)) is False, owner


def test_repo_we_maintain_but_do_not_own_is_ours():
    info = {"owner": {"login": "some-org"}, "permissions": {"maintain": True}}
    assert cs.is_own_repo(info) is True


def test_third_party_repo_is_a_guest_and_gets_a_draft():
    info = {"owner": {"login": "jmcorgan"}, "permissions": {"pull": True}}
    assert cs.is_own_repo(info) is False
    assert resolve_draft("auto", cs.is_own_repo(info)) is True


def test_full_name_fallback_when_owner_is_absent():
    assert cs.is_own_repo({"full_name": "example-user/thing"}) is True
    assert cs.is_own_repo({"full_name": "someone/thing"}) is False
    assert cs.is_own_repo({}) is False
