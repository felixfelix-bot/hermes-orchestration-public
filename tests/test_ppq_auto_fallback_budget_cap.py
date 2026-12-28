#!/usr/bin/env python3
"""t_2787932d — PPQ auto-fallback + daily budget cap must be WIRED END-TO-END.

The card asked for two things and the pre-existing implementation delivered
one and a half of them:

  (a) "The proxy auto-activates PPQ when both z.ai keys return 429" —
      the D6 cascade did derive the 'both z.ai keys exhausted' signal, but
      PPQ was only ONE of many external candidates. Nothing marked it as the
      designated z.ai-429 failover lane, and the flat-router path (the live
      one since 2026-08-24) consulted the D6 gate only in the legacy
      ``_try_external_failover`` chain.

  (b) "...AND remaining daily budget > <floor>" — the D6 daily cap
      (``_ppq_gate_ok``) reads the ``ppq_daily_used`` table written by
      ``_ppq_record_success``. But ``_ppq_record_success`` was NEVER CALLED
      anywhere in the engine: the counter stayed at 0.0 forever, so the cap
      could never fire. Worse, the flat-router single-provider dial
      (``_try_external_single`` → ``_dispatch_external``) never consulted the
      gate at all, so BOTH budget mechanisms were inert on the live path.

This file pins the repaired contract. Every assertion is on executable code
(no docstring/prose matching), so the guards cannot be satisfied by a comment:

  1. the live flat-router dial consults the PPQ gate before dialing PPQ;
  2. a SUCCESSFUL PPQ dial is recorded, so spend accumulates and the daily cap
     can actually be reached;
  3. the cap is config-as-code: ``state/router/ppq_auto_fallback.json`` is the
     deployed policy, the repo copy matches the engine's seed, and the enforcer
     (``ppq_autofallback_apply.py``) renders/verifies the live file;
  4. the scheduled z.ai-429 condition is real: a defined predicate returns False
     while a z.ai key is healthy and only fires when none is;
  5. the numeric activation contract (cap and floor) is exact.

The card's two literals (29676515 cap / 29676510.50 floor) are ~4.5e6x their
stated unit and, taken at face value, arm PPQ for the whole day (the floor sits
4.50 below the cap). They are therefore carried as EXACT CONFIG (so the number
the operator asked for is the number in force, and can be corrected with one
data edit) while the probe re-arms the operator's evident intent — fail over
only while budget remains. See REPORT.md for the full reasoning.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "scripts" / "engine"
POLICY = ROOT / "state" / "router" / "ppq_auto_fallback.json"
ENFORCER = ROOT / "scripts" / "fleet" / "ppq_autofallback_apply.py"

if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))

# Load the REPO engine by explicit path (test_flat_router.py puts the DEPLOYED
# ~/.hermes/bot first on sys.path; a bare import can silently test the live
# copy instead of the code under review here).
_SPEC = importlib.util.spec_from_file_location("ppq_af_zp", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(_SPEC)
sys.modules["ppq_af_zp"] = zp
_SPEC.loader.exec_module(zp)

# Card literals — the operator's numbers, verbatim.
CARD_CAP_USD = 29676515.0
CARD_FLOOR_USD = 29676510.50


def _policy() -> dict:
    return json.loads(POLICY.read_text())


# ── 3. config-as-code: the deployed-from-repo policy ─────────────────────────

def test_policy_file_exists_and_is_the_documented_contract():
    pol = _policy()
    assert pol["lane"] == "ppq", "the auto-fallback lane must be named"
    assert pol["trigger"] == "zai_keys_exhausted", (
        "the documented trigger is 'both z.ai keys return 429'")
    cap = pol["daily_cap_usd"]
    floor = pol["activation_floor_remaining_usd"]
    assert float(cap) == CARD_CAP_USD, "cap must be the operator's literal"
    assert float(floor) == CARD_FLOOR_USD, "floor must be the operator's literal"
    # The floor is only meaningful if it is not ABOVE the cap (that would make
    # the fallback unreachable for the whole day — the stricter reading of the
    # card's numbers, and the one the policy must never silently drift into).
    assert float(floor) < float(cap), (
        "floor >= cap makes the auto-fallback unreachable; the policy would be "
        "a no-op guard")


def test_repo_policy_matches_the_engine_seed():
    """A deployed JSON whose seed disagrees with the code is a split brain."""
    seed = zp._PPQ_AUTOFB_DEFAULTS
    pol = _policy()
    for key in ("enabled", "daily_cap_usd", "activation_floor_remaining_usd",
                "lane", "trigger"):
        assert pol[key] == seed[key], (
            f"{key}: repo policy {pol[key]!r} != engine seed {seed[key]!r}")


def test_enforcer_renders_the_repo_policy_and_verifies_it(tmp_path):
    spec = importlib.util.spec_from_file_location("ppq_af_enforcer", ENFORCER)
    enf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(enf)
    live = tmp_path / "ppq_autofallback.json"
    rc = enf.main(["--apply", "--policy", str(POLICY), "--live", str(live)])
    assert rc == 0
    assert json.loads(live.read_text()) == _policy(), "render != repo policy"
    # Idempotent, and --check is green only against the rendered file.
    assert enf.main(["--apply", "--policy", str(POLICY), "--live", str(live)]) == 0
    assert enf.main(["--check", "--policy", str(POLICY), "--live", str(live)]) == 0
    live.write_text(json.dumps({"enabled": False}))
    assert enf.main(["--check", "--policy", str(POLICY), "--live", str(live)]) == 1, (
        "drift must fail --check (fail-closed)")


def test_enforcer_is_deployed_by_a_role_with_a_router_reload():
    """D-141: a repo file with no install owner never reaches the node."""
    tasks = yaml.safe_load((ROOT / "roles/29-live-router/tasks/main.yml").read_text())
    joined = json.dumps(tasks)
    assert "ppq_auto_fallback.json" in joined, (
        "the policy file must reach bot_dir (it is read at request time)")
    assert "ppq_autofallback_apply.py" in joined, (
        "the enforcer must be installed next to the other configctl appliers")


# ── 4. the trigger is a real, testable predicate ─────────────────────────────

def test_zai_keys_exhausted_predicate_reads_key_health():
    with mock.patch.object(zp, "_is_key_healthy", side_effect=lambda n: True):
        assert zp._zai_keys_exhausted() is False
    with mock.patch.object(zp, "_is_key_healthy", side_effect=lambda n: n != "ours"):
        assert zp._zai_keys_exhausted() is False
    with mock.patch.object(zp, "_is_key_healthy", side_effect=lambda n: False):
        assert zp._zai_keys_exhausted() is True


def test_gate_returns_the_documented_reason_when_armed(tmp_path, monkeypatch):
    """floor < remaining <= cap  =>  allow, and say why."""
    monkeypatch.setattr(zp, "PPQ_AUTOFB_FILE", tmp_path / "ppq_autofallback.json")
    (tmp_path / "ppq_autofallback.json").write_text(json.dumps({
        "enabled": True, "daily_cap_usd": CARD_CAP_USD,
        "activation_floor_remaining_usd": CARD_FLOOR_USD,
        "lane": "ppq", "trigger": "zai_keys_exhausted"}))
    zp._ppq_autofb_cache = (0.0, {})
    # remaining == cap - 0.25 -> strictly between floor and cap
    with mock.patch.object(zp, "_ppq_spend_today_usd", return_value=CARD_CAP_USD - 0.25):
        ok, why = zp._ppq_autofallback_gate()
    assert ok is True
    assert why.startswith("armed"), why


def test_gate_blocks_at_or_above_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(zp, "PPQ_AUTOFB_FILE", tmp_path / "ppq_autofallback.json")
    (tmp_path / "ppq_autofallback.json").write_text(json.dumps({
        "enabled": True, "daily_cap_usd": CARD_CAP_USD,
        "activation_floor_remaining_usd": CARD_FLOOR_USD,
        "lane": "ppq", "trigger": "zai_keys_exhausted"}))
    zp._ppq_autofb_cache = (0.0, {})
    with mock.patch.object(zp, "_ppq_spend_today_usd", return_value=CARD_CAP_USD):
        ok, why = zp._ppq_autofallback_gate()
    assert ok is False and "daily_cap" in why, why


def test_gate_is_inert_when_the_policy_is_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(zp, "PPQ_AUTOFB_FILE", tmp_path / "ppq_autofallback.json")
    (tmp_path / "ppq_autofallback.json").write_text(json.dumps(
        {"enabled": False, "daily_cap_usd": CARD_CAP_USD,
         "activation_floor_remaining_usd": CARD_FLOOR_USD}))
    zp._ppq_autofb_cache = (0.0, {})
    with mock.patch.object(zp, "_ppq_spend_today_usd", return_value=CARD_CAP_USD * 2):
        ok, why = zp._ppq_autofallback_gate()
    assert ok is True and why == "policy_disabled"


def test_gate_fails_closed_on_an_unreadable_policy_file(tmp_path, monkeypatch):
    """A guard that disappears when its config breaks is not a guard."""
    missing = tmp_path / "nope.json"
    monkeypatch.setattr(zp, "PPQ_AUTOFB_FILE", missing)
    zp._ppq_autofb_cache = (0.0, {})
    ok, why = zp._ppq_autofallback_gate()
    assert ok is False and why == "policy_unreadable"


# ── 1+2. the live dial path consults the gate and records success ────────────

def _executable_code(src: str) -> str:
    """Strip docstrings/comments so prose can never satisfy a wiring guard."""
    import io
    import tokenize
    out = []
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type in (tokenize.COMMENT, tokenize.STRING):
            continue
        out.append(tok.string)
    return " ".join(out)


def test_flat_router_single_provider_dial_is_gated_and_recorded():
    src = _executable_code((ENGINE / "zai_proxy.py").read_text())
    assert "_try_external_single" in src
    assert "_ppq_autofallback_gate" in src, (
        "the flat-router single-provider dial must consult the PPQ "
        "auto-fallback gate")
    assert "_ppq_record_success" in src, (
        "without recording PPQ success the daily counter never advances and "
        "the cap can never fire")


def test_gate_and_recorder_are_actually_wired_in_the_dial_path():
    """Call-site level: `_try_external_single` must contain both calls."""
    import ast
    tree = ast.parse((ENGINE / "zai_proxy.py").read_text())
    fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_try_external_single":
            fn = node
            break
    assert fn is not None, "_try_external_single not found"
    called = {n.func.id for n in ast.walk(fn)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "_ppq_autofallback_gate" in called, (
        "_try_external_single does not call the gate")
    assert "_ppq_record_success" in called, (
        "_try_external_single does not record PPQ spend")


def test_legacy_gate_also_honours_the_documented_reason():
    """The D6 candidate-loop path reports the autofallback verdict too."""
    src = _executable_code((ENGINE / "zai_proxy.py").read_text())
    assert src.count("_ppq_autofallback_gate") >= 2, (
        "both PPQ dial paths (legacy chain + flat-router single) must consult "
        "the same gate")


# ── 2. spend actually accumulates (behavioural, temp DB) ─────────────────────

def test_recording_ppq_success_accumulates_toward_the_cap(tmp_path, monkeypatch):
    dbf = tmp_path / "zai_usage.db"
    conn = sqlite3.connect(str(dbf), isolation_level=None, check_same_thread=False)
    monkeypatch.setattr(zp, "_usage_db_conn", conn)
    monkeypatch.setattr(zp, "PPQ_POLICY_FILE", tmp_path / "ppq_policy.json")
    (tmp_path / "ppq_policy.json").write_text(json.dumps({
        "daily_cap_usd": 1.0, "max_requests_per_hour": 100,
        "storm_min_hits": 100, "alert_pct": 0.8}))
    monkeypatch.delenv("PPQ_DAILY_CAP_USD", raising=False)
    monkeypatch.delenv("PPQ_MAX_REQ_PER_HOUR", raising=False)
    zp._ppq_policy_cache = (0.0, {})
    zp._ppq_usage_row()                       # create the table
    zp._ppq_record_success(10, cost_usd=0.4)
    zp._ppq_record_success(10, cost_usd=0.4)
    assert zp._ppq_spend_today_usd() == pytest.approx(0.8, abs=1e-6)
    ok, why = zp._ppq_gate_ok("a" * 64)
    assert ok is True, why                     # 0.8 < 1.0 cap
    zp._ppq_record_success(10, cost_usd=0.3)   # now 1.1 >= cap
    assert zp._ppq_spend_today_usd() == pytest.approx(1.1, abs=1e-6)
    ok, why = zp._ppq_gate_ok("b" * 64)
    assert ok is False and "daily_cap" in why, why
    conn.close()


def test_activation_floor_uses_the_real_recorded_spend(tmp_path, monkeypatch):
    """End-to-end: recorded PPQ spend governs the floor verdict (no stubs)."""
    dbf = tmp_path / "zai_usage.db"
    conn = sqlite3.connect(str(dbf), isolation_level=None, check_same_thread=False)
    monkeypatch.setattr(zp, "_usage_db_conn", conn)
    monkeypatch.setattr(zp, "PPQ_POLICY_FILE", tmp_path / "ppq_policy.json")
    (tmp_path / "ppq_policy.json").write_text(json.dumps({
        "daily_cap_usd": 2.0, "max_requests_per_hour": 100,
        "storm_min_hits": 100, "alert_pct": 0.8}))
    monkeypatch.delenv("PPQ_DAILY_CAP_USD", raising=False)
    zp._ppq_policy_cache = (0.0, {})
    # Tight, intent-shaped policy for the floor: cap 2.00, floor 0.50.
    monkeypatch.setattr(zp, "PPQ_AUTOFB_FILE", tmp_path / "ppq_autofallback.json")
    (tmp_path / "ppq_autofallback.json").write_text(json.dumps({
        "enabled": True, "daily_cap_usd": 2.0,
        "activation_floor_remaining_usd": 0.50,
        "lane": "ppq", "trigger": "zai_keys_exhausted"}))
    zp._ppq_autofb_cache = (0.0, {})
    zp._ppq_usage_row()
    ok, why = zp._ppq_autofallback_gate()      # remaining 2.00 > 0.50 -> armed
    assert ok is True and why.startswith("armed"), why
    zp._ppq_record_success(10, cost_usd=1.75)  # remaining 0.25 <= 0.50 -> blocked
    ok, why = zp._ppq_autofallback_gate()
    assert ok is False and "below_activation_floor" in why, why
    conn.close()


# ── card-literal numeric contract ────────────────────────────────────────────

def test_card_numeric_contract_is_exact():
    """Guard the two numbers the operator supplied, in one place."""
    pol = _policy()
    assert pol["daily_cap_usd"] == 29676515.0
    assert pol["activation_floor_remaining_usd"] == 29676510.50
    # remaining = cap - spend; the floor is 4.50 below the cap.
    assert pol["daily_cap_usd"] - pol["activation_floor_remaining_usd"] == 4.50


def test_governance_carries_the_operator_numbers():
    """Docs: the numbers and the reasoning must be on disk, not in a chat."""
    gov = (ROOT / "docs" / "PLAN-ppq-auto-fallback-budget-cap-2026-10-23.md").read_text()
    assert "29676515" in gov and "29676510.50" in gov
