"""Price-model tests for urgency_gate.py (task t_c7d652b3).

Live symptom (2026-10-11): 16 `soon` cards parked with

    price-hold: urgency=soon not eligible at tier=expensive (weekly=100% 5h=0%)

while the market router was 5x UNDER its ceiling —
`GET /v1/dispatch_gate?estimated_tokens=200000&task_type=coding` answered
`can_dispatch: true`, `chosen_lane: deepseek`, `effective_price_per_m: 0.4994`
against `price_ceiling_per_m: 0.5`, and the headroom governor said
`llm: market price ok`. The gate could not see the market lane at all: it only
read the oxalpha free lane and `/quota`'s `ours`/`friend` windows, and it
dropped the `locked`/`locked_window` facts that `/quota` returns.

These tests pin BOTH halves of the contract:
  * a cheap market => the tier is NOT `expensive` (so `soon` is eligible), and
  * a genuinely expensive market / a spent key => the tier IS `expensive`
    (the gate is a real spend control and must keep holding).

Everything is hermetic: HOME is redirected into tmp_path, so no live
`~/.hermes/**` file (zai_state.json, rate_limit_gate.json, api_burn.db,
/tmp/urgency_tier.json) can leak into a result.

Set UG_PATH to test a different revision of the module — that is how the suite
is proven RED against the pre-fix file:

    UG_PATH=~/.hermes/scripts/urgency_gate.py pytest tests/test_urgency_gate_market_tier.py
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UG_PATH = Path(os.environ.get(
    "UG_PATH", ROOT / "scripts" / "fleet" / "urgency_gate.py"))

_spec = importlib.util.spec_from_file_location("urgency_gate_under_test", UG_PATH)
ug = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ug
_spec.loader.exec_module(ug)


# --- fixtures ----------------------------------------------------------------
# Real payload shapes, copied from the live router on 2026-10-11.
MARKET_UNDER_CEILING = {
    "can_dispatch": True, "deliverable": True, "chosen_lane": "deepseek",
    "chosen_provider": "deepseek", "recommended_model": "deepseek/deepseek-flash",
    "effective_price_per_m": 0.499386, "price_ceiling_per_m": 0.5,
    "reason": "market price ok: deepseek @ $0.4994/M (ceiling=$0.5000/M)",
}
MARKET_HALF_CEILING = dict(MARKET_UNDER_CEILING, effective_price_per_m=0.2)
MARKET_OVER_CEILING = dict(MARKET_UNDER_CEILING, effective_price_per_m=0.75,
                           can_dispatch=True, deliverable=True,
                           reason="all lanes over ceiling")
MARKET_CANNOT_DISPATCH = {
    "can_dispatch": False, "deliverable": False, "chosen_lane": None,
    "effective_price_per_m": None, "price_ceiling_per_m": 0.5,
    "reason": "no lane under ceiling: cheapest deepseek @ $0.9/M",
}
# Live /quota for `ours`: fresh 5-hour window, weekly spent, LOCKED on weekly.
QUOTA_OURS_LOCKED_WEEKLY = {
    "ours": {
        "windows": [
            {"name": "5-hour", "type": "CREDIT_LIMIT", "used_pct": 0,
             "resets_at": 0, "window_hours": 5},
            {"name": "weekly", "type": "CREDIT_LIMIT", "used_pct": 100,
             "resets_at": 1791890525, "window_hours": 168},
        ],
        "locked": True, "locked_window": "weekly", "locked_pct": 100,
        "locked_threshold": 60, "max_pct": 100, "age_s": 299,
    },
    "active": "friend",
}
QUOTA_OURS_FRESH = {
    "ours": {
        "windows": [
            {"name": "5-hour", "used_pct": 0},
            {"name": "weekly", "used_pct": 5},
        ],
        "locked": False, "max_pct": 5,
    },
}


def wire(monkeypatch, tmp_path, *, market=None, quota=None, models=None,
         zai_state=None, gate=None, home=False):
    """Point HOME at tmp_path and serve the router endpoints from dicts."""
    monkeypatch.setattr(ug, "HOME", str(tmp_path))
    monkeypatch.setattr(ug, "TIER_CACHE", str(tmp_path / "urgency_tier.json"))
    if zai_state is not None:
        p = tmp_path / ".hermes" / "bot" / "zai_state.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(zai_state))
    if gate is not None:
        p = tmp_path / ".hermes" / "state" / "rate_limit_gate.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(gate))

    def fake_http(url, timeout=5):
        if url.endswith("/v1/models"):
            return models
        if url.endswith("/quota"):
            return quota
        if "dispatch_gate" in url:
            return market
        return None

    monkeypatch.setattr(ug, "_http_json", fake_http)


def evidence(t):
    return "; ".join(t["evidence"])


# --- the false hold: a cheap market must not read as `expensive` -------------
def test_under_ceiling_market_is_not_expensive(monkeypatch, tmp_path):
    """The exact live state: market 5x... well, just under ceiling + a key
    locked on weekly => `soon` must be eligible."""
    wire(monkeypatch, tmp_path, market=MARKET_UNDER_CEILING,
         quota=QUOTA_OURS_LOCKED_WEEKLY)
    t = ug.price_tier()
    assert t["tier"] in ("cheap", "medium"), t
    assert ug.eligible("soon", t["tier"]) is True
    assert "market" in evidence(t)


def test_half_ceiling_market_is_cheap(monkeypatch, tmp_path):
    wire(monkeypatch, tmp_path, market=MARKET_HALF_CEILING, quota={})
    t = ug.price_tier()
    assert t["tier"] == "cheap", t
    assert ug.eligible("soon", t["tier"]) is True
    assert ug.eligible("defer", t["tier"]) is True


def test_locked_weekly_key_alone_still_holds(monkeypatch, tmp_path):
    """No market signal + a key locked on weekly => expensive, and the evidence
    names the locked window instead of the bogus `weekly=100% 5h=0%` pairing."""
    wire(monkeypatch, tmp_path, market=None, quota=QUOTA_OURS_LOCKED_WEEKLY)
    t = ug.price_tier()
    assert t["tier"] == "expensive", t
    assert ug.eligible("soon", t["tier"]) is False
    assert "locked on weekly" in evidence(t)
    assert "weekly=100% 5h=0%" not in evidence(t)


def test_market_unreachable_does_not_pin_expensive(monkeypatch, tmp_path):
    """A dead router is a MISSING signal, never a synthetic worst case."""
    wire(monkeypatch, tmp_path, market=None, quota=QUOTA_OURS_FRESH)
    t = ug.price_tier()
    assert t["tier"] == "cheap", t


# --- the gate must still hold when the market really is expensive ------------
def test_over_ceiling_market_is_expensive(monkeypatch, tmp_path):
    wire(monkeypatch, tmp_path, market=MARKET_OVER_CEILING,
         quota=QUOTA_OURS_LOCKED_WEEKLY)
    t = ug.price_tier()
    assert t["tier"] == "expensive", t
    assert ug.eligible("soon", t["tier"]) is False


def test_cannot_dispatch_is_expensive(monkeypatch, tmp_path):
    wire(monkeypatch, tmp_path, market=MARKET_CANNOT_DISPATCH, quota={})
    t = ug.price_tier()
    assert t["tier"] == "expensive", t
    assert ug.eligible("soon", t["tier"]) is False


def test_no_signal_at_all_is_medium(monkeypatch, tmp_path):
    wire(monkeypatch, tmp_path, market=None, quota={})
    t = ug.price_tier()
    assert t["tier"] == "medium", t
    assert ug.eligible("soon", t["tier"]) is True


def test_paid_burn_override_still_forces_expensive(monkeypatch, tmp_path):
    wire(monkeypatch, tmp_path, market=MARKET_HALF_CEILING, quota={})
    monkeypatch.setattr(ug, "_paid_burn_1h", lambda: 12.0, raising=False)
    t = ug.price_tier()
    assert t["tier"] == "expensive", t


def test_hard_gate_pause_still_forces_expensive(monkeypatch, tmp_path):
    wire(monkeypatch, tmp_path, market=MARKET_HALF_CEILING, quota={},
         gate={"paused": True, "reason": "429 storm"})
    t = ug.price_tier()
    assert t["tier"] == "expensive", t


# --- policy boundary: `soon` vs `defer` ------------------------------------
def test_policy_boundary_unchanged():
    assert ug.eligible("now", "expensive") is True
    assert ug.eligible("soon", "medium") is True
    assert ug.eligible("soon", "expensive") is False
    assert ug.eligible("defer", "cheap") is True
    assert ug.eligible("defer", "medium") is False


# --- the two specific `_quota_pcts` defects ---------------------------------
def test_quota_keys_never_mix_windows_across_keys():
    """Old code took weekly from one key and 5h from the first key reporting
    one: `friend` weekly=10 + `ours` 5h=5 rendered as `weekly=10% 5h=5%` =>
    `cheap`, a combination neither lane had."""
    q = {"friend": {"windows": [{"name": "weekly", "used_pct": 10}]},
         "ours": {"windows": [{"name": "5-hour", "used_pct": 5}]}}
    keys = ug.quota_keys(q)
    assert {(k["key"], k["weekly"], k["five_hour"]) for k in keys} == {
        ("ours", None, 5), ("friend", 10, None)}


def test_partial_windows_do_not_synthesise_cheap(monkeypatch, tmp_path):
    q = {"friend": {"windows": [{"name": "weekly", "used_pct": 10}]},
         "ours": {"windows": [{"name": "5-hour", "used_pct": 5}]}}
    wire(monkeypatch, tmp_path, market=None, quota=q)
    t = ug.price_tier()
    assert t["tier"] == "medium", t


def test_zai_state_zero_is_not_a_spent_signal(monkeypatch, tmp_path):
    """`friend_token_pct` is a USED pct (zai_monitor writes the TOKENS_LIMIT
    percentage); the old `100 - friend_token_pct` read it as REMAINING, so a
    fresh key (live value 0) fabricated 100% used and pinned the market."""
    wire(monkeypatch, tmp_path, market=None, quota={},
         zai_state={"friend_token_pct": 0, "friend_available": True})
    if hasattr(ug, "zai_state_tier"):
        assert ug.zai_state_tier()[0] is None
    t = ug.price_tier()
    assert t["tier"] == "medium", t
    assert ug.eligible("soon", t["tier"]) is True


def test_zai_state_high_used_is_expensive(monkeypatch, tmp_path):
    wire(monkeypatch, tmp_path, market=None, quota={},
         zai_state={"friend_token_pct": 95})
    t = ug.price_tier()
    assert t["tier"] == "expensive", t


# --- unreadable market price is a MISSING signal, not a `medium` input ------
# Cold-review findings (Qwen3.5-397B-A17B-TEE, 2026-10-11) on PR #525: the two
# `return "medium"` fallbacks inside market_tier() are not the documented SKIP.
# They happen to be inert (price_tier() folds with min(), and `medium` is the
# fold's identity, so adding it can never RAISE a tier) - but invariant 4 says a
# missing signal skips *its input*, so pin the strict form and guard the
# inertness separately.
UNREADABLE_PRICE_MARKET = dict(MARKET_UNDER_CEILING,
                               effective_price_per_m="not-a-number")
ZERO_CEILING_MARKET = dict(MARKET_UNDER_CEILING, effective_price_per_m=5.0,
                           price_ceiling_per_m=0)


def test_unreadable_market_price_is_skipped():
    """A price the reader cannot parse is a missing sub-signal: SKIP it."""
    tier, why = ug.market_tier(UNREADABLE_PRICE_MARKET)
    assert tier is None, (tier, why)
    assert "market" in why


def test_zero_ceiling_market_is_skipped():
    """ceiling<=0 is not a usable ceiling; do not invent a `medium` from it."""
    tier, why = ug.market_tier(ZERO_CEILING_MARKET)
    assert tier is None, (tier, why)


def test_skipped_market_still_fails_open_to_medium(monkeypatch, tmp_path):
    """...but a skipped market must not become a synthetic worst case either:
    with no other signal the tier stays the documented default, `medium`."""
    wire(monkeypatch, tmp_path, market=UNREADABLE_PRICE_MARKET, quota={})
    assert ug.price_tier()["tier"] == "medium"


def test_skipped_market_cannot_raise_a_cheaper_tier(monkeypatch, tmp_path):
    """The regression guard for the inertness argument above: an unreadable
    market alongside a genuinely cheap key must still read `cheap`."""
    wire(monkeypatch, tmp_path, market=UNREADABLE_PRICE_MARKET,
         quota=QUOTA_OURS_FRESH)
    assert ug.price_tier()["tier"] == "cheap"


# --- the oxalpha free lane must stay detected (do NOT disable) --------------
def test_free_lane_still_detected(monkeypatch, tmp_path):
    wire(monkeypatch, tmp_path, models={"data": [{"id": "oxalpha/ox-alpha"}]},
         quota={})
    monkeypatch.setattr(ug, "_ox_key_ready", lambda: True, raising=False)
    t = ug.price_tier()
    assert t["tier"] == "free", t
    assert ug.eligible("defer", "free") is True
    assert ug.eligible("defer", "medium") is False


def test_free_lane_listed_but_key_not_ready_is_skipped(monkeypatch, tmp_path):
    """The oxalpha model is listed but its key is absent: that is a MISSING
    signal (skip), not a `free` tier -- otherwise the gate would hand paid work
    to a lane it cannot authenticate to. Second cold-review round, PR #525."""
    wire(monkeypatch, tmp_path, models={"data": [{"id": "oxalpha/ox-alpha"}]},
         quota={})
    monkeypatch.setattr(ug, "_ox_key_ready", lambda: False, raising=False)
    tier, why = ug.free_lane_tier()
    assert tier is None, (tier, why)
    assert "not ready" in why
    assert ug.price_tier()["tier"] == "medium"


def test_can_dispatch_but_no_deliverable_lane_is_expensive(monkeypatch, tmp_path):
    """`deliverable: false` with `can_dispatch: true` must still read expensive:
    the router can route but has no lane that can serve the card. Second
    cold-review round, PR #525."""
    m = dict(MARKET_UNDER_CEILING, can_dispatch=True, deliverable=False)
    tier, why = ug.market_tier(m)
    assert tier == "expensive", (tier, why)
    assert "no deliverable" in why
    wire(monkeypatch, tmp_path, market=m, quota={})
    t = ug.price_tier()
    assert t["tier"] == "expensive", t
    assert ug.eligible("soon", t["tier"]) is False


# --- round-2 minors: the `now=0` fallback and a hardcoded lane list ---------
def test_batch_is_price_only_and_ignores_the_clock():
    """2026-10-11 (pr/peak-price-dispatch): peak/off-peak moved into the router
    PRICE, so `batch` eligibility no longer reads the clock — it runs whenever a
    free or cheap lane can serve, at any hour. `now` is accepted for backward
    compatibility and ignored."""
    assert ug.eligible("batch", "free") is True
    assert ug.eligible("batch", "cheap") is True        # cheap == <=1/2 ceiling
    assert ug.eligible("batch", "medium") is False
    assert ug.eligible("batch", "expensive") is False
    assert ug.eligible("batch", "cheap", now=12) is True   # clock ignored
    assert ug.eligible("batch", "medium", now=0) is False
    assert not hasattr(ug, "OFFPEAK")                    # the hour set is gone


def test_quota_keys_covers_every_windowed_lane():
    """The reader must not hardcode ours/friend: any lane that reports the z.ai
    window schema counts, and lanes with a different schema (ollama_cloud,
    neuralwatt, proactive_cooldown) are not modelled and must be ignored rather
    than misread. Third cold-review round, PR #525."""
    q = {"ours": {"windows": [{"name": "weekly", "used_pct": 10},
                              {"name": "5-hour", "used_pct": 5}]},
         "spare": {"windows": [{"name": "weekly", "used_pct": 90}]},
         "ollama_cloud": {"used_pct": 88, "remaining": 12},
         "proactive_cooldown": {"switched_to": "friend", "active": True}}
    keys = {k["key"]: k for k in ug.quota_keys(q)}
    assert set(keys) == {"ours", "spare"}, keys
    assert keys["spare"]["weekly"] == 90
    assert keys["ours"]["five_hour"] == 5
    # order stays deterministic: the historical lanes first. This pins OUR
    # ordering choice, not the upstream JSON key order, so it is not brittle
    # against a reordering of the router's response.
    assert [k["key"] for k in ug.quota_keys(q)][:2] == ["ours", "spare"]


# --- round-3 findings: path traversal + two robustness gaps -----------------
def test_board_db_rejects_a_traversing_board_name():
    """`board_db` interpolated the board name straight into a path, so
    `--board ../../x` (or HERMES_KANBAN_BOARD) escaped the boards root. Third
    cold-review round, PR #525."""
    import pytest

    assert ug.board_db("hermes-orchestration").endswith(
        "/.hermes/kanban/boards/hermes-orchestration/kanban.db")
    for bad in ("../../etc", "..", ".", "a/b", "", None, "x\x00y", "a\\b"):
        with pytest.raises(ValueError):
            ug.board_db(bad)


def test_resolve_board_rejects_traversal_from_argv_and_env(monkeypatch):
    """A rejected name must fall back to `default` rather than disable the gate
    (sql() swallows exceptions and returns None). Third cold-review round."""
    monkeypatch.setattr(ug, "log", lambda *a, **k: None)
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "../../etc")
    assert ug.resolve_board([]) == "default"
    assert ug.resolve_board(["--board", "../../etc"]) == "default"
    assert ug.resolve_board(["--board"]) == "default"      # dangling flag
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "fips")
    assert ug.resolve_board([]) == "fips"
    assert ug.resolve_board(["--board", "balloon"]) == "balloon"


def test_price_tier_ignores_a_cache_entry_without_a_tier(monkeypatch, tmp_path):
    """A stale/half-written cache made callers raise KeyError on `tier`."""
    wire(monkeypatch, tmp_path, market=None, quota={})
    ug.TIER_CACHE  # noqa: B018 - attribute exists on the module under test
    cache = tmp_path / "urgency_tier.json"
    monkeypatch.setattr(ug, "TIER_CACHE", str(cache))
    cache.write_text(json.dumps({"ts": 9e9}))              # no "tier" key
    t = ug.price_tier()
    assert t["tier"] in ug.RANK


def test_alert_survives_a_missing_logger_binary(monkeypatch, tmp_path):
    """`alert` called `subprocess.run([\"logger\", ...])` unguarded while `log`
    swallowed its own OSError; on a host without `logger` the gate traced back
    instead of warning. Third cold-review round, PR #525."""
    wire(monkeypatch, tmp_path, market=None, quota={})

    def boom(*a, **k):
        raise FileNotFoundError("logger")

    monkeypatch.setattr(ug.subprocess, "run", boom)
    monkeypatch.setattr(ug, "LOG", str(tmp_path / "urgency-gate.log"))
    ug.alert("test message")                              # must not raise


# --- round-4 findings: the two override exemptions --------------------------
def test_free_lane_is_exempt_from_the_burn_and_pause_overrides(monkeypatch, tmp_path):
    """DELIBERATE exemption, now pinned. The paid-burn (>= $0.50/1h) and
    hard-gate (paused) overrides exist to stop *paid* spend and to respect a
    paused z.ai quota; neither applies to the oxalpha free lane. Exempting
    `free` is what makes "use the free lane" (inv 5) compatible with "the
    overrides still force expensive" (inv 6) instead of contradicting it.

    The companion direction - that both overrides DO fire when the cheapest
    candidate is not free - is test_paid_burn_override_still_forces_expensive
    and test_hard_gate_pause_still_forces_expensive above. Round-4 cold review
    named this half as an untested coverage gap."""
    wire(monkeypatch, tmp_path, models={"data": [{"id": "oxalpha/ox-alpha"}]},
         quota={}, gate={"paused": True, "reason": "429 storm"})
    monkeypatch.setattr(ug, "_ox_key_ready", lambda: True, raising=False)
    monkeypatch.setattr(ug, "_paid_burn_1h", lambda: 12.0, raising=False)
    t = ug.price_tier()
    assert t["tier"] == "free", t
    assert ug.eligible("batch", "free", now=12) is True


def test_zai_state_fallback_is_scoped_to_a_mute_quota(monkeypatch, tmp_path):
    """`zai_state.json` is a LEGACY fallback consulted only when /quota carries
    no per-key windows, so a stale legacy file can never second-guess a live
    per-key reading. Pins the `if not keys:` guard (round-4 cold review)."""
    wire(monkeypatch, tmp_path, market=None, quota=QUOTA_OURS_FRESH,
         zai_state={"friend_token_pct": 95})
    assert ug.price_tier()["tier"] == "cheap"             # live keys win
    (tmp_path / "urgency_tier.json").unlink()             # drop the 60 s cache
    wire(monkeypatch, tmp_path, market=None, quota={},
         zai_state={"friend_token_pct": 95})
    assert ug.price_tier()["tier"] == "expensive"         # only now consulted
