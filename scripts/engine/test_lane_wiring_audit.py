"""Tests for lane_wiring_audit.py — the routability/configuration-gap auditor.

Runs against the pure functions with mocked HTTP + DB + subprocess. No live
network or kanban board access. These tests document the four finding classes
and the ok→broken transition-dedup behaviour that the hourly cron relies on.
"""
from __future__ import annotations
import importlib.util
import json
import sqlite3
import sys
import tempfile
import time
import urllib.error
from pathlib import Path
from unittest import mock

_REPO_COPY = Path(__file__).resolve().parent / "lane_wiring_audit.py"
_LIVE = Path.home() / ".hermes/bot/scripts/lane_wiring_audit.py"
_SPEC = importlib.util.spec_from_file_location(
    "lane_wiring_audit", _REPO_COPY if _REPO_COPY.exists() else _LIVE)
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules["lane_wiring_audit"] = _MOD
_SPEC.loader.exec_module(_MOD)


# ── helpers ─────────────────────────────────────────────────────────────────

def _quota(*lanes):
    q = {}
    for lane, headroom in lanes:
        if lane in ("ours", "friend"):
            q[lane] = {"windows": [{"name": "weekly", "used_pct": 0 if headroom else 90}]}
        elif lane == "opencode_go":
            q[lane] = {"regime": "included" if headroom else "exhausted",
                       "probe_exhausted": not headroom}
        else:
            q[lane] = {"regime": "included" if headroom else "exhausted",
                       "probe_exhausted": not headroom,
                       "server_used_pct": 0.0 if headroom else 100.0}
    return q


def _health(**lanes):
    d = {}
    for lane, spec in lanes.items():
        d[lane] = {"healthy": spec.get("healthy", 0),
                   "failure_count": spec.get("failure_count", 0),
                   "last_error_type": spec.get("last_error_type"),
                   "backoff_seconds": spec.get("backoff_seconds", 0),
                   "disabled_manually": 0,
                   # epoch seconds the lane stays benched until; 0 = not benched
                   "backoff_until": spec.get("backoff_until", 0.0)}
    return d


# ── quota headroom ──────────────────────────────────────────────────────────

def test_quota_has_headroom_ours_below_60():
    assert _MOD._quota_has_headroom(
        _quota(("ours", True)), "ours") is True


def test_quota_has_headroom_ours_above_60():
    assert _MOD._quota_has_headroom(
        {"ours": {"windows": [{"name": "weekly", "used_pct": 76}]}}, "ours") is False


def test_quota_has_headroom_ollama_exhausted():
    assert _MOD._quota_has_headroom(
        _quota(("ollama_cloud", False)), "ollama_cloud") is False


def test_quota_has_headroom_ollama_ok():
    assert _MOD._quota_has_headroom(
        _quota(("ollama_cloud_4", True)), "ollama_cloud_4") is True


# ── LANE_WIRING_GAP (the empty _OLLAMA_CLOUD_KEYS class) ─────────────────────

def test_wiring_gap_when_paygo_wins_despite_healthy_quota():
    quota = _quota(("ollama_cloud", True), ("ollama_cloud_4", True))
    health = _health(ollama_cloud={"healthy": 1},
                     ollama_cloud_4={"healthy": 1})
    state = {}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="deepseek"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        rc = _MOD.audit(dry_run=True)
    emit.assert_called()
    args = emit.call_args[0]
    assert args[0] == "LANE_WIRING_GAP"
    assert args[1] in ("ollama_cloud", "ollama_cloud_4")


def test_no_wiring_gap_when_quota_lane_already_wins():
    quota = _quota(("ollama_cloud_4", True))
    health = _health(ollama_cloud_4={"healthy": 1})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    emit.assert_not_called()


# ── SUSTAINED_DISPATCH_FAIL ─────────────────────────────────────────────────

def test_sustained_dispatch_fail_when_climbing_and_probe_ok():
    quota = _quota(("ollama_cloud", True))
    health = _health(ollama_cloud={"failure_count": 12, "last_error_type": "dispatch_fail"})
    state = {"failure_counts": {"ollama_cloud": 8}}  # climbing from 8 -> 12
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert any(c[0][0] == "SUSTAINED_DISPATCH_FAIL" for c in emit.call_args_list)


def test_no_sustained_dispatch_fail_for_stale_count():
    # failure_count NOT climbing (stale pre-fix history) → no finding.
    quota = _quota(("ollama_cloud", True))
    health = _health(ollama_cloud={"failure_count": 87, "last_error_type": "dispatch_fail"})
    state = {"failure_counts": {"ollama_cloud": 87}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert not any(c[0][0] == "SUSTAINED_DISPATCH_FAIL" for c in emit.call_args_list)


# ── QUOTA_MODEL_DRIFT ───────────────────────────────────────────────────────

def test_drift_when_probe_limited_but_quota_says_headroom():
    quota = _quota(("opencode_go", True))  # /quota believes headroom
    health = _health(opencode_go={"last_error_type": None})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=429), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert any(c[0][0] == "QUOTA_MODEL_DRIFT" and c[0][1] == "opencode_go"
               for c in emit.call_args_list)


def test_no_drift_when_exhausted_lane_skipped():
    # Lane swap 2026-10-04: ollama_cloud_3 was removed outright (unfunded 403
    # plan) and left QUOTA_LANES, so it can no longer exercise this path at all
    # (the audit would not iterate it and the test would be vacuous). oc4 is the
    # surviving fourth ollama lane.
    quota = _quota(("ollama_cloud_4", False))  # genuinely exhausted
    health = _health(ollama_cloud_4={"last_error_type": "exhausted"})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=429), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT" for c in emit.call_args_list)


# ── QUOTA_MODEL_DRIFT: active-bench discrimination (2026-09-09 oc2 incident) ──
# Live case: oc2 took ONE transient 429 at 09:59:03 (exhausted #1, backoff 2s,
# expired 09:59:05). The proxy's server-truth recovery heuristic cleared the
# breaker at 10:02:53. The audit read the stale mirror at 10:00:39 — 94s after
# the 2s backoff expired — and flagged "stale backoff" for a lane that was
# already back in rotation. The detector must only fire while the breaker is
# STILL ACTIVE (backoff_until in the future); an expired backoff is a
# historical note, not a bench.

def test_no_drift_when_backoff_expired():
    # EXACT oc2 incident shape: mirror says exhausted, probe 200, but the
    # backoff_until is in the PAST — the lane is not benched anymore.
    quota = _quota(("ollama_cloud_2", True))
    health = _health(ollama_cloud_2={"last_error_type": "exhausted",
                                     "backoff_seconds": 2,
                                     "backoff_until": time.time() - 60})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT"
                   and c[0][1] == "ollama_cloud_2" for c in emit.call_args_list)


def test_drift_fires_when_backoff_still_active():
    # Genuine stale bench: mirror says exhausted, probe 200, backoff_until
    # still in the FUTURE (e.g. opencode_go 14-day backoff, 2026-09-04 class).
    quota = _quota(("ollama_cloud_2", True))
    health = _health(ollama_cloud_2={"last_error_type": "exhausted",
                                     "backoff_seconds": 900,
                                     "backoff_until": time.time() + 600})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert any(c[0][0] == "QUOTA_MODEL_DRIFT"
               and c[0][1] == "ollama_cloud_2" for c in emit.call_args_list)


def test_drift_resolved_when_no_longer_stale():
    # Latch-open bug: once a QUOTA_MODEL_DRIFT finding opens, nothing ever
    # resolves it — state latches open forever even after the lane recovers.
    # A healthy mirror + probe 200 must resolve the finding.
    quota = _quota(("ollama_cloud_2", True))
    health = _health(ollama_cloud_2={"healthy": 1,
                                     "last_error_type": None})
    state = {"findings": {"QUOTA_MODEL_DRIFT:ollama_cloud_2": {
        "status": "open", "task_id": "t_b77b3aba", "first_seen": 1}}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_resolve_finding") as resolve, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    resolve.assert_called_once_with("QUOTA_MODEL_DRIFT", "ollama_cloud_2", state,
                                    True)


def test_no_drift_when_backoff_null_legacy_row():
    # Legacy-row edge (kimi cold review 2026-09-09): backoff_until is NULL in
    # rows never benched (or written by older code). float(None or 0) = 0 →
    # NOT benched: must not fire drift, and an open drift finding resolves
    # because the lane provably serves (mirror clean, probe 200, headroom).

    quota = _quota(("ollama_cloud_2", True))
    health = _health(ollama_cloud_2={"last_error_type": "exhausted",
                                     "backoff_seconds": 2,
                                     "backoff_until": None})
    state = {"findings": {"QUOTA_MODEL_DRIFT:ollama_cloud_2": {
        "status": "open", "task_id": "t_x", "first_seen": 1}}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_resolve_finding") as resolve, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT" for c in emit.call_args_list)
    resolve.assert_called_once_with("QUOTA_MODEL_DRIFT", "ollama_cloud_2", state,
                                    True)


# ── QUOTA_MODEL_DRIFT: stale-probe confirmation (2026-09-10 t_cb9de508) ─────
# Live case: the 15:00 probe caught a GENUINE session-limit 429 on
# ollama_cloud. The 5h session window rolled at 16:02 (first 200 dispatch at
# ts 1789038135); 777 successful dispatches followed. The 17:00 audit run then
# compared FRESH /quota headroom (session 29%) against the 2h-stale cached
# 429 (probe cache TTL is 6h — it outlives the 5h window it measures) and
# fired a false QUOTA_MODEL_DRIFT task for a lane that was actively serving.
# The drift arms must CONFIRM a cached-probe contradiction with ONE fresh
# probe before firing (or resolving) — the probe is the only live signal in
# that decision, and everything else (/quota, key_health, spend) is fresh.

def _stale_probe_state(age_s=7200, code=429):
    """State exactly like lane_audit_state.json at 17:00: a cached probe
    taken `age_s` ago whose code contradicts the current fresh /quota."""
    return {"probes": {"ollama_cloud": {"ts": time.time() - age_s,
                                        "code": code, "body": ""}}}


def test_drift_not_fired_when_fresh_probe_recovered_after_cached_429():
    # EXACT t_cb9de508 incident shape: cached 429 (2h old, within the 6h
    # TTL), fresh /quota headroom, live lane. A confirmation re-probe
    # returns 200 → the cached 429 was stale → NO finding, cache refreshed.
    quota = _quota(("ollama_cloud", True))
    health = _health(ollama_cloud={"healthy": 1})
    state = _stale_probe_state()
    env = {"OLLAMA_CLOUD_API_KEY": "k"}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end",
                           return_value="ollama_cloud"), \
         mock.patch.object(_MOD, "_load_env", return_value=env), \
         mock.patch.object(_MOD, "_probe_chat", return_value=(200, "{}")) as pc, \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT"
                   for c in emit.call_args_list), \
        "stale cached 429 + fresh 200 re-probe must not fire drift"
    # the confirmation probe actually ran, bypassing the cache…
    assert pc.call_count == 1
    assert pc.call_args[0][1] == "k"
    # …and the stale 429 entry was refreshed with the live truth
    assert state["probes"]["ollama_cloud"]["code"] == 200


def test_drift_fires_when_fresh_probe_confirms_cached_429():
    # A cached 429 that a fresh probe CONFIRMS is genuine drift (/quota
    # server-truth stale, upstream still limited) → fires, with the cache
    # refreshed so the evidence is provably live.
    quota = _quota(("ollama_cloud", True))
    health = _health(ollama_cloud={"healthy": 1})
    state = _stale_probe_state()
    env = {"OLLAMA_CLOUD_API_KEY": "k"}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end",
                           return_value="ollama_cloud"), \
         mock.patch.object(_MOD, "_load_env", return_value=env), \
         mock.patch.object(_MOD, "_probe_chat", return_value=(429, "{}")), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert any(c[0][0] == "QUOTA_MODEL_DRIFT" and c[0][1] == "ollama_cloud"
               for c in emit.call_args_list), \
        "fresh-confirmed 429 + headroom is genuine drift and must fire"
    assert state["probes"]["ollama_cloud"]["code"] == 429


def test_drift_skipped_when_confirmation_probe_impossible():
    # If the confirmation probe cannot run at all (env key vanished since the
    # cached probe was taken), the cached contradiction is unconfirmable —
    # do NOT schedule a fix task on possibly-stale evidence. The lane's other
    # signals (mirror, /quota server truth, spend) are still audited hourly.
    quota = _quota(("ollama_cloud", True))
    health = _health(ollama_cloud={"healthy": 1})
    state = _stale_probe_state()
    env = {}  # key present at probe time, gone now
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end",
                           return_value="ollama_cloud"), \
         mock.patch.object(_MOD, "_load_env", return_value=env), \
         mock.patch.object(_MOD, "_probe_chat") as pc, \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT"
                   for c in emit.call_args_list), \
        "unconfirmable cached evidence must not fire drift"
    pc.assert_not_called()


def test_stale_backoff_arm_also_requires_fresh_confirmation():
    # Mirror says benched (active backoff) + cached 200 → before firing the
    # "stale backoff" drift arm, confirm with a fresh probe. Here the fresh
    # probe returns 429 → the bench is REAL (upstream limited again): do not
    # fire the stale-backoff arm (and, no headroom change, nothing fires —
    # expected-exhaustion state).
    quota = _quota(("ollama_cloud_2", True))
    health = _health(ollama_cloud_2={"last_error_type": "exhausted",
                                     "backoff_seconds": 900,
                                     "backoff_until": time.time() + 600})
    state = {"probes": {"ollama_cloud_2": {"ts": time.time() - 7200,
                                           "code": 200, "body": ""}}}
    env = {"OLLAMA_CLOUD_API_KEY_2": "k"}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end",
                           return_value="ollama_cloud"), \
         mock.patch.object(_MOD, "_load_env", return_value=env), \
         mock.patch.object(_MOD, "_probe_chat", return_value=(429, "{}")), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert not any(c[0][1] == "ollama_cloud_2" and "stale backoff"
                   in c[0][2] for c in emit.call_args_list), \
        "fresh 429 must not be read as a stale bench"
    # the fresh 429 + headroom IS a genuine drift, though — that arm fires
    assert any(c[0][0] == "QUOTA_MODEL_DRIFT" and c[0][1] == "ollama_cloud_2"
               for c in emit.call_args_list)
    assert state["probes"]["ollama_cloud_2"]["code"] == 429


def test_no_confirmation_probe_when_no_arm_can_consume_it():
    # Cold-review minor #1 (kimi, t_cb9de508): benched + NO headroom — the
    # stale-backoff arm (needs headroom) and the resolve arm (needs headroom)
    # can never consume a re-probe result, so the confirmation guard must NOT
    # spend a probe on this shape either.
    quota = _quota(("ollama_cloud_2", False))  # no headroom
    health = _health(ollama_cloud_2={"last_error_type": "exhausted",
                                     "backoff_seconds": 900,
                                     "backoff_until": time.time() + 600})
    state = {"probes": {"ollama_cloud_2": {"ts": time.time() - 7200,
                                           "code": 200, "body": ""}}}
    env = {"OLLAMA_CLOUD_API_KEY_2": "k"}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end",
                           return_value="ollama_cloud"), \
         mock.patch.object(_MOD, "_load_env", return_value=env), \
         mock.patch.object(_MOD, "_probe_chat") as pc, \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    pc.assert_not_called()
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT"
                   for c in emit.call_args_list)


def test_probe_lane_force_bypasses_cache_and_refreshes():
    # Unit: force=True skips the TTL cache-hit branch and rewrites the
    # cached entry with the fresh result.
    env = {"OLLAMA_CLOUD_API_KEY": "k"}
    state = {"probes": {"ollama_cloud": {"ts": time.time(), "code": 429,
                                         "body": ""}}}
    with mock.patch.object(_MOD, "_probe_chat",
                           return_value=(200, "{}")) as pc:
        assert _MOD.probe_lane("ollama_cloud", env, state, force=True) == 200
    pc.assert_called_once()
    assert state["probes"]["ollama_cloud"]["code"] == 200
    # force=False honours the cache: no probe, cached code returned
    with mock.patch.object(_MOD, "_probe_chat") as pc2:
        assert _MOD.probe_lane("ollama_cloud", env, state) == 200
    pc2.assert_not_called()


def test_no_resolve_when_probe_limited():
    # Negative-resolve (kimi cold review): probe 429 while an open drift
    # finding exists must NOT resolve — the lane is not provably serving.
    quota = _quota(("ollama_cloud_2", True))
    health = _health(ollama_cloud_2={"healthy": 1})
    state = {"findings": {"QUOTA_MODEL_DRIFT:ollama_cloud_2": {
        "status": "open", "task_id": "t_x", "first_seen": 1}}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=429), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_resolve_finding") as resolve, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    resolve.assert_not_called()
    # probe 429 + headroom is itself drift — fires (deduped silently: already open)
    assert any(c[0][0] == "QUOTA_MODEL_DRIFT" for c in emit.call_args_list)


def test_no_resolve_when_no_headroom():
    # UPDATED CONTRACT (2026-10-07, ollama_cloud_4 billing-past-due incident):
    # an open drift finding whose PREMISE — "/quota claims headroom while the
    # probe is limited" — no longer holds must RESOLVE, even if the probe now
    # answers 200. Old behaviour (stay open while no headroom) latched the
    # finding open forever on lanes that can never satisfy the probe-200 +
    # headroom resolve path (a billing-dead lane stays no-headroom for good),
    # posting hourly "still broken" recurrence comments on a task whose
    # condition had cleared. Resolution is idempotent per transition; if drift
    # genuinely recurs later, ok→broken dedup opens a FRESH task.
    quota = _quota(("ollama_cloud_2", False))
    health = _health(ollama_cloud_2={"healthy": 1})
    state = {"findings": {"QUOTA_MODEL_DRIFT:ollama_cloud_2": {
        "status": "open", "task_id": "t_x", "first_seen": 1}}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_resolve_finding") as resolve, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    resolve.assert_any_call("QUOTA_MODEL_DRIFT", "ollama_cloud_2",
                            mock.ANY, True)
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT" for c in emit.call_args_list)


def test_no_resolve_without_open_finding():
    # Negative-resolve: nothing latched open → resolve must not be called
    # (recurrence detection re-arms cleanly without spurious resolutions).
    quota = _quota(("ollama_cloud_2", True))
    health = _health(ollama_cloud_2={"healthy": 1})
    state = {"findings": {}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_resolve_finding") as resolve, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    resolve.assert_not_called()
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT" for c in emit.call_args_list)


# ── COST_LEAK ───────────────────────────────────────────────────────────────

def test_cost_leak_when_paygo_spends_while_quota_idle():
    # t_5bb4fe41: this fixture previously idled ollama_cloud_4 and relied on the
    # LIVE api_calls table for the per-model burn — passing only because oc4's
    # registry then (wrongly) declared deepseek/deepseek-flash. oc4's account is
    # FREE-plan and cannot serve any deepseek id, so blaming it for a deepseek
    # burn is exactly the false attribution t_a3cc9122 removed. The idle lane is
    # now ollama_cloud (key1, full catalog) and the per-model burn is MOCKED so
    # the assertion no longer depends on whatever the box happened to route in
    # the last hour.
    quota = _quota(("ollama_cloud", True))
    health = _health(ollama_cloud={"healthy": 1})
    spend = {"deepseek": {"tokens": 5_000_000, "cost": 2.0, "calls": 100},
             "ollama_cloud": {"tokens": 0, "cost": 0, "calls": 0}}
    burn_by_model = {"deepseek": {"deepseek/deepseek-flash": 5_000_000}}
    # The end-to-end arm (LANE_WIRING_GAP) is out of scope for this fixture: it
    # only fires when xprov lands on a PAYGO lane, so "none" keeps it inert.
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value=spend), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="none"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert any(c[0][0] == "COST_LEAK" for c in emit.call_args_list)


def test_no_cost_leak_when_quota_lane_serving():
    quota = _quota(("ollama_cloud_4", True))
    health = _health(ollama_cloud_4={"healthy": 1})
    spend = {"deepseek": {"tokens": 100_000, "cost": 0.1, "calls": 5},
             "ollama_cloud_4": {"tokens": 6_000_000, "cost": 0, "calls": 500}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value=spend), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert not any(c[0][0] == "COST_LEAK" for c in emit.call_args_list)


def test_cost_leak_resolved_when_paygo_spend_clears():
    # Latch-open bug: a COST_LEAK finding never resolves after the leak stops.
    # When PAYGO spend drops below threshold, open COST_LEAK findings resolve.
    quota = _quota(("ollama_cloud_4", True))
    health = _health(ollama_cloud_4={"healthy": 1})
    spend = {"ollama_cloud_4": {"tokens": 6_000_000, "cost": 0, "calls": 500}}
    state = {"findings": {"COST_LEAK:ollama_cloud_2": {
        "status": "open", "task_id": "t_efc68b73", "first_seen": 1}}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value=spend), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_resolve_finding") as resolve, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert not any(c[0][0] == "COST_LEAK" for c in emit.call_args_list)
    resolve.assert_called_once_with("COST_LEAK", "ollama_cloud_2", state, True)


def test_resolve_finding_comments_on_open_task():
    state = {"findings": {"COST_LEAK:ollama_cloud_2": {
        "status": "open", "task_id": "t_efc68b73", "first_seen": 1}}}
    with mock.patch.object(_MOD, "_save_state"), \
         mock.patch.object(_MOD, "subprocess") as sp:
        _MOD._resolve_finding("COST_LEAK", "ollama_cloud_2", state,
                              dry_run=False)
    assert state["findings"]["COST_LEAK:ollama_cloud_2"]["status"] == "resolved"
    # comment on the task (kanban comment <id> <text>)
    assert sp.run.called
    assert "t_efc68b73" in sp.run.call_args[0][0]


def test_resolve_finding_dry_run_skips_kanban_comment():
    # Dry-run side-effect leak (t_efc68b73 incident): _resolve_finding fired
    # the `hermes kanban comment` subprocess even under dry_run, while
    # _save_state no-ops. Every pytest run (audit(dry_run=True) with no state=
    # reloads the REAL state file where the finding was still open) posted a
    # live "condition cleared" comment on the board — ~40 duplicates in an
    # hour. Dry-run resolve must be fully inert: no kanban subprocess.
    state = {"findings": {"COST_LEAK:ollama_cloud_2": {
        "status": "open", "task_id": "t_efc68b73", "first_seen": 1}}}
    with mock.patch.object(_MOD, "_save_state") as save, \
         mock.patch.object(_MOD, "subprocess") as sp:
        _MOD._resolve_finding("COST_LEAK", "ollama_cloud_2", state,
                              dry_run=True)
    # The in-memory state transition is still fine (callers inspect it), but
    # NO board write may happen while dry-running.
    assert not sp.run.called
    save.assert_not_called()


def test_audit_resolves_cost_leak_dry_run_without_comment():
    # End-to-end arm: audit(dry_run=True) reaching the COST_LEAK resolve
    # branch must not touch the board. Regression guard for the exact leak:
    # bare audit(dry_run=True) loads the live state file, so an unguarded
    # subprocess posted real comments from inside the test suite.
    quota = _quota(("ollama_cloud_4", True))
    health = _health(ollama_cloud_4={"healthy": 1})
    spend = {"ollama_cloud_4": {"tokens": 6_000_000, "cost": 0, "calls": 500}}
    state = {"findings": {"COST_LEAK:ollama_cloud_2": {
        "status": "open", "task_id": "t_efc68b73", "first_seen": 1}}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value=spend), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding"), \
         mock.patch.object(_MOD, "subprocess") as sp, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert not sp.run.called
    assert state["findings"]["COST_LEAK:ollama_cloud_2"]["status"] == "resolved"


# ── operator flags respected ────────────────────────────────────────────────

def test_operator_disabled_lane_is_skipped():
    quota = _quota(("ollama_cloud", True), ("ollama_cloud_4", True))
    health = _health(ollama_cloud={"healthy": 1},
                     ollama_cloud_4={"healthy": 1})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value={"ollama_cloud"}), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="deepseek"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    # ollama_cloud is operator-disabled → must NOT be blamed; but oc4 (healthy,
    # not flagged) still can be. Assert ollama_cloud is never the culprit.
    for c in emit.call_args_list:
        if c[0][0] == "LANE_WIRING_GAP":
            assert c[0][1] != "ollama_cloud"


# ── transition dedup ────────────────────────────────────────────────────────

def test_emit_finding_creates_only_on_transition():
    state = {"findings": {}}
    with mock.patch.object(_MOD, "_save_state"), \
         mock.patch.object(_MOD, "_db_conn"), \
         mock.patch.object(_MOD, "subprocess"), \
         mock.patch.object(_MOD, "_create_fix_task", return_value="t_deadbeef") as create:
        _MOD._emit_finding("COST_LEAK", "ollama_cloud", "t", "d", state, dry_run=False)
        # second call with same key → status open → should NOT create again
        _MOD._emit_finding("COST_LEAK", "ollama_cloud", "t", "d", state, dry_run=False)
    assert create.call_count == 1


def test_resolve_finding_marks_resolved():
    state = {"findings": {"COST_LEAK:ollama_cloud": {"status": "open", "task_id": "t_x"}}}
    with mock.patch.object(_MOD, "_save_state") as save, \
         mock.patch.object(_MOD, "subprocess") as sp:
        _MOD._resolve_finding("COST_LEAK", "ollama_cloud", state,
                              dry_run=True)
    assert state["findings"]["COST_LEAK:ollama_cloud"]["status"] == "resolved"
    # dry-run resolve is inert: no persist, no board comment
    save.assert_not_called()
    assert not sp.run.called


# ── backoff (novelty-reset binary exponential, 24h cap) ──────────────────────

def test_backoff_interval_ladder():
    assert _MOD._backoff_interval(0) == 3600
    assert _MOD._backoff_interval(1) == 7200
    assert _MOD._backoff_interval(2) == 14400
    assert _MOD._backoff_interval(3) == 28800
    assert _MOD._backoff_interval(4) == 57600


def test_backoff_interval_caps_at_24h():
    assert _MOD._backoff_interval(5) == 86400
    assert _MOD._backoff_interval(100) == 86400


def test_update_backoff_advances_on_clean_same_signature():
    state = {"backoff": {"clean_streak": 1, "last_signature": "sigA"}}
    with mock.patch.object(_MOD, "_save_state"):
        _MOD._update_backoff(state, "sigA", found=0)
    b = state["backoff"]
    assert b["clean_streak"] == 2
    assert b["next_run_at"] > b["last_run_at"]
    assert b["last_signature"] == "sigA"


def test_update_backoff_resets_on_finding():
    state = {"backoff": {"clean_streak": 3, "last_signature": "sigA"}}
    with mock.patch.object(_MOD, "_save_state"):
        _MOD._update_backoff(state, "sigA", found=1)
    assert state["backoff"]["clean_streak"] == 0


def test_update_backoff_resets_on_signature_change():
    state = {"backoff": {"clean_streak": 3, "last_signature": "sigA"}}
    with mock.patch.object(_MOD, "_save_state"):
        _MOD._update_backoff(state, "sigB", found=0)
    assert state["backoff"]["clean_streak"] == 0


def test_update_backoff_holds_on_open_finding():
    state = {"backoff": {"clean_streak": 3, "last_signature": "sigA"},
             "findings": {"QUOTA_MODEL_DRIFT:opencode_go": {"status": "open"}}}
    with mock.patch.object(_MOD, "_save_state"):
        _MOD._update_backoff(state, "sigA", found=0)
    assert state["backoff"]["clean_streak"] == 0


def test_should_run_now():
    assert _MOD._should_run_now({"backoff": {"next_run_at": 0}}) is True
    assert _MOD._should_run_now({"backoff": {"next_run_at": time.time() + 10000}}) is False
    assert _MOD._should_run_now({"backoff": {"next_run_at": time.time() + 10000}}, force=True) is True


def test_state_signature_changes_with_failure_count():
    quota = _quota(("ollama_cloud", True))
    h1 = _health(ollama_cloud={"failure_count": 0, "healthy": 1})
    h2 = _health(ollama_cloud={"failure_count": 5, "last_error_type": "dispatch_fail"})
    assert _MOD._state_signature(quota, h1) != _MOD._state_signature(quota, h2)


def test_state_signature_stable_for_same_state():
    quota = _quota(("ollama_cloud_4", True))
    h = _health(ollama_cloud_4={"healthy": 1})
    assert _MOD._state_signature(quota, h) == _MOD._state_signature(quota, h)


# ── IO helpers (mocked boundaries — no live network/DB/filesystem) ──────────

def test_load_env_parses_quotes_comments_and_export():
    # _load_env walks HOME env files first (real paths, read-only), then
    # BOT_DIR/.env — synthetic keys cannot collide with real ones, and the
    # first-definition-wins rule is asserted via the dup KEY_A line.
    with tempfile.TemporaryDirectory() as td:
        bot = Path(td) / ".hermes" / "bot"
        bot.mkdir(parents=True)
        (bot / ".env").write_text(
            'export KEY_A="quoted value"\n'
            'KEY_B=bare # stripped\n'
            'EMPTY=\n'
            'KEY_A=ignored-dup\n')
        with mock.patch.object(_MOD, "BOT_DIR", bot):
            vals = _MOD._load_env()
        assert vals["KEY_A"] == "quoted value"   # first wins, quotes stripped
        assert vals["KEY_B"] == "bare"          # trailing comment stripped
        assert "EMPTY" not in vals              # empty value dropped


def test_load_state_and_save_roundtrip():
    with tempfile.TemporaryDirectory() as td:
        state_path = Path(td) / "state.json"
        # _DRY_RUN is a module global set by audit() and never restored —
        # earlier dry-run tests leak True into this test. Pin the real-run
        # value explicitly so the roundtrip is deterministic.
        prev_dry = _MOD._DRY_RUN
        _MOD._DRY_RUN = False
        try:
            with mock.patch.object(_MOD, "STATE_PATH", state_path):
                assert _MOD._load_state() == {}      # missing file → empty dict
                st = {"findings": {"X:y": {"status": "open"}}}
                _MOD._save_state(st)
                assert _MOD._load_state() == st
        finally:
            _MOD._DRY_RUN = prev_dry


def test_save_state_dry_run_never_writes():
    with tempfile.TemporaryDirectory() as td:
        state_path = Path(td) / "state.json"
        with mock.patch.object(_MOD, "STATE_PATH", state_path):
            _MOD._DRY_RUN = True
            try:
                _MOD._save_state({"a": 1})
            finally:
                _MOD._DRY_RUN = False
        assert not state_path.exists()           # dry-run writes nothing


def test_fetch_quota_error_returns_empty():
    with mock.patch.object(_MOD.urllib.request, "urlopen",
                           side_effect=RuntimeError("boom")):
        assert _MOD.fetch_quota() == {}


def test_read_1h_spend_groups_by_key():
    class _FakeExec:
        def __init__(self, results):
            self.results = results
        def __call__(self, *a, **k):
            return iter(self.results)
        def close(self):
            pass

    conn = mock.MagicMock()
    conn.execute = _FakeExec([("deepseek", 5, 1.5, 2), (None, 3, 0.0, 1)])
    with mock.patch.object(_MOD, "_db_conn", return_value=conn):
        out = _MOD.read_1h_spend()
    assert out["deepseek"] == {"tokens": 5, "cost": 1.5, "calls": 2}
    assert out[""]["tokens"] == 3                 # None key coerced to ""


def test_read_1h_spend_db_error_returns_empty():
    with mock.patch.object(_MOD, "_db_conn",
                          side_effect=sqlite3.OperationalError("locked")):
        assert _MOD.read_1h_spend() == {}


def test_probe_chat_http_error_and_timeout():
    class _Err(urllib.error.HTTPError):
        def __init__(self, code):
            super().__init__("http://x", code, "msg", None, None)
            self._body = b"payload"
        def read(self, n=-1):
            return self._body

    with mock.patch.object(_MOD.urllib.request, "urlopen",
                           side_effect=_Err(429)):
        code, body = _MOD._probe_chat("https://x/v1", "k")
    assert (code, body) == (429, "payload")
    with mock.patch.object(_MOD.urllib.request, "urlopen",
                           side_effect=OSError("timeout")):
        assert _MOD._probe_chat("https://x/v1", "k") == (0, "")


def test_probe_lane_skips_missing_key_and_uncached_lanes():
    env = {}
    state = {"probes": {}}
    assert _MOD.probe_lane("deepseek", env, state) is None   # not in PROBE_KEYS
    assert _MOD.probe_lane("ollama_cloud", env, state) is None  # empty key
    # cached probe within 6h window returns cached code without re-probing
    state = {"probes": {"ollama_cloud": {"ts": time.time(), "code": 200}}}
    with mock.patch.object(_MOD, "_probe_chat") as pc:
        assert _MOD.probe_lane("ollama_cloud", {"OLLAMA_CLOUD_API_KEY": "k"},
                              state) == 200
    pc.assert_not_called()


def test_probe_end_to_end_returns_provider_header():
    class _Resp:
        headers = {"X-Provider": "ollama_cloud_4"}
        def read(self):
            return b"{}"
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
    with mock.patch.object(_MOD.urllib.request, "urlopen",
                           return_value=_Resp()):
        assert _MOD.probe_end_to_end() == "ollama_cloud_4"
    # HTTP error still extracts the header (e2e result is provider-or-None)
    class _HErr(urllib.error.HTTPError):
        def __init__(self):
            super().__init__("http://x", 503, "msg", None, None)
            # instance attr — HTTPError.__init__ overwrites any class attr
            self.headers = {"X-Provider": "deepseek"}
        def read(self, n=-1):
            return b""
    with mock.patch.object(_MOD.urllib.request, "urlopen", side_effect=_HErr()):
        assert _MOD.probe_end_to_end() == "deepseek"
    with mock.patch.object(_MOD.urllib.request, "urlopen",
                           side_effect=OSError("net")):
        assert _MOD.probe_end_to_end() is None


def test_emit_finding_recurrence_comments_on_open_task():
    # Recurrence path (prev status open): comment on the existing task,
    # no second anomaly/task creation.
    state = {"findings": {"COST_LEAK:ollama_cloud_2": {
        "status": "open", "task_id": "t_efc68b73", "first_seen": 1}}}
    with mock.patch.object(_MOD, "_save_state"), \
         mock.patch.object(_MOD, "subprocess") as sp, \
         mock.patch.object(_MOD, "_create_fix_task") as create:
        _MOD._emit_finding("COST_LEAK", "ollama_cloud_2", "t", "d", state,
                           dry_run=False)
    create.assert_not_called()
    assert sp.run.called
    assert "still broken" in sp.run.call_args[0][0][6]


def test_sustained_dispatch_fail_resolves_with_dry_run_threaded():
    # Mirror of the QUOTA_MODEL_DRIFT/COST_LEAK resolve-arg tests: if someone
    # drops the dry_run arg at the SUSTAINED_DISPATCH_FAIL call site, the
    # resolve mock sees the old 3-arg signature and this goes red.
    quota = _quota(("ollama_cloud_2", True))
    open_finding = {"SUSTAINED_DISPATCH_FAIL:ollama_cloud_2": {
        "status": "open", "task_id": "t_efc68b73", "first_seen": 1}}
    # failure_count NOT climbing (fc_prev seeded from state) → emit's climbing
    # guard fails → falls to the resolve elif, which resolves the open finding
    # with dry_run threaded (True) — this is the branch whose args no test
    # previously asserted.
    state = {"findings": dict(open_finding), "failure_counts": {"ollama_cloud_2": 9}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health",
                           return_value=_health(ollama_cloud_2={
                               "failure_count": 9,
                               "last_error_type": "dispatch_fail"})), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value=None), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_resolve_finding") as resolve, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    emit.assert_not_called()
    resolve.assert_called_once_with("SUSTAINED_DISPATCH_FAIL", "ollama_cloud_2",
                                    state, True)
    # failure_count >= threshold AND climbing (fc_prev < fc_now) → emit fires,
    # resolve does not (the if-branch wins the elif)
    state2 = {"findings": dict(open_finding),
              "failure_counts": {"ollama_cloud_2": 29}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health",
                           return_value=_health(ollama_cloud_2={
                               "failure_count": 30,
                               "last_error_type": "dispatch_fail"})), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value=None), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_resolve_finding") as resolve, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state2)
    emit.assert_called_once()
    resolve.assert_not_called()


def test_emit_finding_dry_run_no_persist_no_task():
    state = {"findings": {}}
    with mock.patch.object(_MOD, "_save_state") as save, \
         mock.patch.object(_MOD, "_create_fix_task") as create:
        _MOD._emit_finding("COST_LEAK", "ollama_cloud_2", "t", "d", state,
                           dry_run=True)
    create.assert_not_called()
    save.assert_not_called()
    # in-memory record still opened (dry-run callers inspect state)
    assert state["findings"]["COST_LEAK:ollama_cloud_2"]["status"] == "open"


def test_should_run_now_backoff_and_force():
    assert _MOD._should_run_now({"backoff": {"next_run_at": 0}}) is True
    assert _MOD._should_run_now(
        {"backoff": {"next_run_at": time.time() + 10000}}) is False
    assert _MOD._should_run_now(
        {"backoff": {"next_run_at": time.time() + 10000}}, force=True) is True


# ── COST_LEAK: model-overlap attribution (2026-10-07 t_a3cc9122 incident) ────
# Live case: 10h window where PAYGO deepseek carried 775M tokens of
# deepseek/deepseek-flash while `ours` (z.ai, glm-only PROVIDER_MODELS) carried
# ALL glm demand at its price point. The COST_LEAK arm blamed `ours` because it
# only checks "healthy quota lane idle" — never whether the lane can serve the
# models the PAYGO burn was actually ON. A quota lane that cannot serve any of
# the burned models is not an alternative the market failed to pick; blaming it
# schedules a fix task for wiring that is not broken (6 duplicate "still broken"
# comments on t_a3cc9122 before the demand mix simply changed).

def _overlap_spend():
    return {"deepseek": {"tokens": 5_000_000, "cost": 2.0, "calls": 100},
            "ours": {"tokens": 100_000, "cost": 0.0, "calls": 30}}


def test_cost_leak_not_fired_when_no_model_overlap():
    # EXACT t_a3cc9122 shape: `ours` is healthy, has headroom, carried <5% of
    # PAYGO volume — but every burned model is deepseek-family and `ours` only
    # serves glm ids. Blaming `ours` is a false attribution.
    quota = _quota(("ours", True))
    health = _health(ours={"healthy": 1})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value=_overlap_spend()), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={
             "deepseek": {"deepseek/deepseek-flash": 5_000_000}}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ours"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_lane_models", return_value=frozenset(
             {"glm-5.2", "glm-5.3"})), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert not any(c[0][0] == "COST_LEAK" for c in emit.call_args_list), \
        "healthy glm-only lane must not be blamed for deepseek-flash PAYGO burn"


def test_cost_leak_fires_when_model_overlap_exists():
    # Positive control: same shape, but the idle lane DOES serve one of the
    # burned models → genuine leak, finding still fires.
    quota = _quota(("ollama_cloud_4", True))
    health = _health(ollama_cloud_4={"healthy": 1})
    spend = {"deepseek": {"tokens": 5_000_000, "cost": 2.0, "calls": 100},
             "ollama_cloud_4": {"tokens": 0, "cost": 0, "calls": 0}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value=spend), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_lane_models", side_effect=lambda lane: {
             "deepseek": frozenset({"deepseek/deepseek-flash"}),
             "ollama_cloud_4": frozenset(
                 {"glm-5.2", "deepseek/deepseek-flash"}),
         }.get(lane, frozenset())), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert any(c[0][0] == "COST_LEAK" and c[0][1] == "ollama_cloud_4"
               for c in emit.call_args_list), \
        "idle lane serving a burned model is a genuine leak and must fire"


def test_cost_leak_spend_breakdown_threaded_into_emitted_detail():
    # The finding detail must carry the model-level breakdown so the scheduled
    # fix task (and the human reading it) sees WHICH models burned and can
    # judge overlap without re-querying the DB.
    quota = _quota(("ollama_cloud_4", True))
    health = _health(ollama_cloud_4={"healthy": 1})
    spend = {"deepseek": {"tokens": 5_000_000, "cost": 2.0, "calls": 100},
             "ollama_cloud_4": {"tokens": 0, "cost": 0, "calls": 0}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value=spend), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={
             "deepseek": {"deepseek/deepseek-flash": 5_000_000}}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud_4"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_lane_models", side_effect=lambda lane: {
             "deepseek": frozenset({"deepseek/deepseek-flash"}),
             "ollama_cloud_4": frozenset(
                 {"glm-5.2", "deepseek/deepseek-flash"}),
         }.get(lane, frozenset())), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    detail = next(c[0][3] for c in emit.call_args_list
                  if c[0][0] == "COST_LEAK")
    assert "deepseek/deepseek-flash" in detail, \
        "finding detail must name the burned models"


def test_cost_leak_overlap_check_skips_lanes_without_registry_entry():
    # A quota lane with no PROVIDER_MODELS entry (registry unavailable, or a
    # lane known only to /quota) must be fail-OPEN for attribution: keep the
    # pre-fix behaviour (it can be blamed) — we must not silently drop the
    # watchdog for registry-less lanes.
    quota = _quota(("ollama_cloud_4", True))
    health = _health(ollama_cloud_4={"healthy": 1})
    spend = {"deepseek": {"tokens": 5_000_000, "cost": 2.0, "calls": 100},
             "ollama_cloud_4": {"tokens": 0, "cost": 0, "calls": 0}}
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value=spend), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama cloud"), \
         mock.patch.object(_MOD, "probe_lane", return_value=200), \
         mock.patch.object(_MOD, "_lane_models",
                           return_value=None), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert any(c[0][0] == "COST_LEAK" for c in emit.call_args_list), \
        "registry-less lane must remain blamable (fail-open, no silent watchdog loss)"


# ── QUOTA_MODEL_DRIFT: ollama 402 paywall is a first-class signal ────────────
# Live case (2026-10-07): ollama.com answers 402 Payment Required with
# "this model is not included in your free usage" when the plan's included set
# no longer covers the model. /quota (regime=included) and key_health stay
# clean, so the audit's only live signal is the probe — and the drift arm only
# reacted to 429/403. The lane is genuinely unusable while the proxy believes
# it usable: that is exactly the QUOTA_MODEL_DRIFT contract.

def test_drift_fires_on_402_paywall_with_quota_headroom():
    quota = _quota(("ollama_cloud_2", True))  # /quota believes headroom
    health = _health(ollama_cloud_2={"healthy": 1})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud"), \
         mock.patch.object(_MOD, "probe_lane", return_value=402), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert any(c[0][0] == "QUOTA_MODEL_DRIFT" and c[0][1] == "ollama_cloud_2"
               for c in emit.call_args_list), \
        "402 paywall + /quota headroom is genuine drift and must fire"


def test_no_drift_on_402_when_no_quota_headroom():
    # 402 with a genuinely-exhausted /quota readout is expected state (the
    # proxy already knows), never a finding.
    quota = _quota(("ollama_cloud_2", False))
    health = _health(ollama_cloud_2={"healthy": 1})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value="ollama_cloud"), \
         mock.patch.object(_MOD, "probe_lane", return_value=402), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT"
                   for c in emit.call_args_list), \
        "402 + no headroom is expected exhaustion, not drift"


def test_no_drift_when_quota_and_probe_agree_lane_is_paywalled():
    # Live case (2026-10-07, ollama_cloud_4 billing-past-due): /quota reports
    # regime="paywalled", used_pct=100, remaining=0 — the lane is NOT
    # available — and the probe answers 403. The two sources AGREE the lane
    # is dead; there is no drift. _quota_has_headroom treated "paywalled" as
    # headroom (only "exhausted"/probe_exhausted/server_used_pct were
    # checked), so the audit fired a false QUOTA_MODEL_DRIFT every hour and
    # auto-scheduled a fix task for a lane whose only defect is an unpaid
    # bill — expected state per the module contract ("legitimate exhaustion
    # ... is EXPECTED state — never a finding").
    quota = {"ollama_cloud_4": {"used_pct": 100.0, "remaining": 0.0,
                                "regime": "paywalled",
                                "probe_exhausted": False,
                                "server_used_pct": None}}
    health = _health(ollama_cloud_4={"healthy": 0})
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value=None), \
         mock.patch.object(_MOD, "probe_lane", return_value=403), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True)
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT" and c[0][1] == "ollama_cloud_4"
                   for c in emit.call_args_list), \
        "paywalled regime + 403 probe agree the lane is dead — no drift"


def test_open_drift_finding_resolves_when_headroom_disappears():
    # The complement: a drift finding that fired while /quota (wrongly)
    # reported headroom must RESOLVE once /quota stops claiming headroom —
    # probe and /quota now agree, so drift no longer holds. Without this,
    # the finding latches open forever (resolution previously required
    # probe==200, impossible for a billing-dead lane) and the open task gets
    # a "still broken" recurrence comment every hour.
    quota = {"ollama_cloud_4": {"used_pct": 100.0, "remaining": 0.0,
                                "regime": "paywalled",
                                "probe_exhausted": False,
                                "server_used_pct": None}}
    health = _health(ollama_cloud_4={"healthy": 0})
    state = {
        "probes": {"ollama_cloud_4": {"ts": 0, "code": 403, "body": "x",
                                      "model": "deepseek/deepseek-flash"}},
        "findings": {"QUOTA_MODEL_DRIFT:ollama_cloud_4":
                     {"status": "open", "task_id": "t_7bb51f6c",
                      "first_seen": 1.0}},
        "failure_counts": {},
    }
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value=None), \
         mock.patch.object(_MOD, "probe_lane", return_value=403), \
         mock.patch.object(_MOD, "_emit_finding") as emit, \
         mock.patch.object(_MOD, "_save_state"):
        _MOD.audit(dry_run=True, state=state)
    assert not any(c[0][0] == "QUOTA_MODEL_DRIFT"
                   for c in emit.call_args_list), \
        "no drift finding while /quota reports no headroom"
    assert state["findings"]["QUOTA_MODEL_DRIFT:ollama_cloud_4"]["status"] \
        == "resolved", \
        "open drift finding must resolve once /quota stops claiming headroom"


# ── more IO helpers (read_key_health / disabled_flags / _create_fix_task) ────

def test_load_state_corrupt_file_returns_empty():
    with tempfile.TemporaryDirectory() as td:
        state_path = Path(td) / "state.json"
        state_path.write_text("{not json")
        with mock.patch.object(_MOD, "STATE_PATH", state_path):
            assert _MOD._load_state() == {}


def test_read_key_health_maps_rows_and_swallows_db_errors():
    class _FakeExec:
        def __init__(self, results):
            self.results = results
        def __call__(self, *a, **k):
            return iter(self.results)
        def close(self):
            pass

    conn = mock.MagicMock()
    conn.execute = _FakeExec([
        ("ollama_cloud_2", 1, 3, None, 0, 0, 1788950000.0),
        ("neuralwatt", 0, 817, "dispatch_fail", 30, 1, None),
    ])
    with mock.patch.object(_MOD, "_db_conn", return_value=conn):
        out = _MOD.read_key_health()
    assert out["ollama_cloud_2"] == {
        "healthy": 1, "failure_count": 3, "last_error_type": None,
        "backoff_seconds": 0, "disabled_manually": 0,
        "backoff_until": 1788950000.0}
    assert out["neuralwatt"]["healthy"] == 0
    assert out["neuralwatt"]["backoff_until"] is None
    # DB failure → empty dict, never raises
    with mock.patch.object(_MOD, "_db_conn",
                           side_effect=sqlite3.OperationalError("busy")):
        assert _MOD.read_key_health() == {}


def test_disabled_flags_reads_key_disabled_marker_files():
    with tempfile.TemporaryDirectory() as td:
        bot = Path(td)
        (bot / ".key_disabled_ollama_cloud_2").touch()
        (bot / ".key_disabled_telnyx").touch()
        with mock.patch.object(_MOD, "BOT_DIR", bot):
            flags = _MOD.disabled_flags()
        assert "ollama_cloud_2" in flags and "telnyx" in flags
        assert "ollama_cloud" not in flags      # prefix must match exactly


def test_create_fix_task_parses_json_and_unblocks():
    # Successful creation: hermes kanban create returns {"id": "t_new"};
    # the helper then unblocks the task. Returns the task id.
    r_ok = mock.MagicMock(returncode=0, stdout='{"id": "t_new"}')
    with mock.patch.object(_MOD.subprocess, "run",
                           side_effect=[r_ok, mock.MagicMock()]) as run:
        tid = _MOD._create_fix_task("COST_LEAK", "ollama_cloud_2",
                                    "title", "detail")
    assert tid == "t_new"
    argv0 = run.call_args_list[0][0][0]
    assert argv0[:3] == ["hermes", "kanban", "--board"]
    assert argv0[3] == "llm-routing"
    # idempotency key is week-scoped per category+lane
    assert any("lane-audit-COST_LEAK-ollama_cloud_2" in str(a) for a in argv0)
    # second call = the unblock
    argv1 = run.call_args_list[1][0][0]
    assert "unblock" in argv1 and "t_new" in argv1


def test_create_fix_task_failure_returns_none():
    r_bad = mock.MagicMock(returncode=1, stdout="")
    with mock.patch.object(_MOD.subprocess, "run", return_value=r_bad):
        assert _MOD._create_fix_task("COST_LEAK", "x", "t", "d") is None
    # subprocess exception → None, never raises
    with mock.patch.object(_MOD.subprocess, "run",
                           side_effect=OSError("no hermes")):
        assert _MOD._create_fix_task("COST_LEAK", "x", "t", "d") is None
    # returncode 0 but non-JSON stdout → None
    r_weird = mock.MagicMock(returncode=0, stdout="not json")
    with mock.patch.object(_MOD.subprocess, "run", return_value=r_weird):
        assert _MOD._create_fix_task("COST_LEAK", "x", "t", "d") is None


# ── t_b0bb572e: AST extractor must parse AnnAssign registries ───────────────
# Live incident (2026-10-07): flat_router.py declares
# `PROVIDER_MODELS: dict[str, set[str]] = {...}` — an ast.AnnAssign, not an
# ast.Assign. The extractor only matched Assign, so _lane_models() silently
# returned None for EVERY lane → COST_LEAK attribution degraded to
# fail-open ("registry:unavailable") and the probe-model helper had no
# registry to consult.

def test_extract_registry_handles_annotated_assignment():
    import ast as _ast
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "flat_router.py"
        p.write_text(
            "PROVIDER_MODELS: dict[str, set[str]] = {\n"
            "    \"ollama_cloud_2\": {\"gpt-oss:20b\", \"gemma4:31b\"},\n"
            "}\n")
        got = _MOD._extract_provider_models_ast(p)
    assert got == {"ollama_cloud_2": frozenset({"gpt-oss:20b", "gemma4:31b"})}


def test_extract_registry_still_handles_plain_assignment():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "flat_router.py"
        p.write_text(
            "PROVIDER_MODELS = {\n"
            "    \"ours\": {\"glm-5.2\"},\n"
            "}\n")
        got = _MOD._extract_provider_models_ast(p)
    assert got == {"ours": frozenset({"glm-5.2"})}


def test_lane_models_reads_real_engine_registry():
    # The REAL engine registry (repo copy) must parse. This is the regression
    # test for the silent-None: before the fix this returned None because the
    # live flat_router.py uses an annotated assignment.
    got = _MOD._lane_models("ollama_cloud_2")
    assert got is not None, "registry extraction returned None — AST extractor broken"
    assert isinstance(got, frozenset)
    assert got, "registry entry for ollama_cloud_2 is empty"


# ── t_b0bb572e: registry-driven probe model ─────────────────────────────────
# The drift arm's live probe hardcoded model="glm-5.2". On a lane whose
# entitlement excludes glm-5.2 (oc2 2026-10-07: 402 "not included in your free
# usage" on every premium id) the probe conflated per-MODEL paywall with
# lane-level drift and fired QUOTA_MODEL_DRIFT every hour. The probe model must
# come from the lane's own registry entry — a model this deployment actually
# declares for that lane.

def test_probe_model_registry_driven_with_fallback():
    # Registry available → first (deterministic, sorted) registry model is
    # used. Ids chosen so the sorted-first is unambiguous.
    with mock.patch.object(_MOD, "_lane_models",
                           return_value=frozenset({"zz-last", "aaa-first"})):
        assert _MOD._probe_model_for_lane("ollama_cloud_2") == "aaa-first"
    # Registry unavailable → legacy default, never None/empty.
    with mock.patch.object(_MOD, "_lane_models", return_value=None):
        assert _MOD._probe_model_for_lane("ollama_cloud_2") == "glm-5.2"
    # Empty registry entry → legacy default.
    with mock.patch.object(_MOD, "_lane_models", return_value=frozenset()):
        assert _MOD._probe_model_for_lane("ollama_cloud_2") == "glm-5.2"


def test_probe_model_deterministic_across_calls():
    # frozenset iteration order varies with hash seed — the helper must be
    # stable within a process AND across processes (the cron's cached probe
    # body names the model; flapping model choice would churn the cache).
    with mock.patch.object(_MOD, "_lane_models",
                           return_value=frozenset({"m-b", "m-a", "m-c"})):
        first = _MOD._probe_model_for_lane("ollama_cloud_2")
        vals = {_MOD._probe_model_for_lane("ollama_cloud_2") for _ in range(20)}
    assert first == "m-a"
    assert len(vals) == 1


def test_probe_lane_translates_canonical_to_native():
    # The registry stores CANONICAL ids (deepseek/deepseek-flash); the probe
    # must send the provider-native spelling (deepseek-v4.1-flash) exactly
    # like dispatch does, else it 400s on a healthy lane.
    seen: dict = {}
    def _fake_urlopen(req, timeout=None):
        class _R:
            status = 200
            def read(self, n=-1): return b"{}"
            def __enter__(self): return self
            def __exit__(self, *a): return False
        seen["model"] = json.loads(req.data.decode())["model"]
        return _R()
    env = {"OLLAMA_CLOUD_API_KEY_2": "k"}
    state: dict = {"probes": {}}
    with mock.patch.object(_MOD, "_lane_models",
                           return_value=frozenset({"deepseek/deepseek-flash"})), \
         mock.patch.object(_MOD, "_lane_native_model",
                           side_effect=lambda lane, canon:
                               {"deepseek/deepseek-flash": "deepseek-v4.1-flash"}
                               .get(canon, canon)), \
         mock.patch.object(_MOD.urllib.request, "urlopen", _fake_urlopen):
        code = _MOD.probe_lane("ollama_cloud_2", env, state, force=True)
    assert code == 200
    assert seen["model"] == "deepseek-v4.1-flash"


def test_probe_lane_uses_registry_model_not_hardcoded_glm():
    # probe_lane must pass the registry-derived model to _probe_chat (it
    # "probes the lane", not "probes glm-5.2 on the lane").
    seen: dict = {}
    import urllib.error as _ue
    def _fake_urlopen(req, timeout=None):
        class _R:
            status = 200
            def read(self, n=-1): return b"{}"
            def __enter__(self): return self
            def __exit__(self, *a): return False
        seen["model"] = json.loads(req.data.decode())["model"]
        return _R()
    env = {"OLLAMA_CLOUD_API_KEY_2": "k"}
    state: dict = {"probes": {}}
    with mock.patch.object(_MOD, "_lane_models",
                           return_value=frozenset({"gpt-oss:20b"})), \
         mock.patch.object(_MOD.urllib.request, "urlopen", _fake_urlopen):
        code = _MOD.probe_lane("ollama_cloud_2", env, state, force=True)
    assert code == 200
    assert seen["model"] == "gpt-oss:20b", \
        "probe_lane must probe a registry-declared model, not hardcoded glm-5.2"


def test_drift_arm_resolves_when_probe_model_included_again():
    # End-to-end shape of the incident fix: oc2's registry entry shrank to the
    # included set (C2); the drift arm probes gpt-oss:20b → 200; the open
    # QUOTA_MODEL_DRIFT finding must RESOLVE (broken→ok transition) instead of
    # refiring hourly.
    quota = _quota(("ollama_cloud_2", True))
    health = _health(ollama_cloud_2={"healthy": 1})
    state = {
        "probes": {"ollama_cloud_2": {"ts": 0, "code": 402, "body": "x"}},
        "findings": {"QUOTA_MODEL_DRIFT:ollama_cloud_2":
                     {"status": "open", "task_id": "t_b0bb572e",
                      "first_seen": 1.0}},
        "failure_counts": {},
    }
    with mock.patch.object(_MOD, "fetch_quota", return_value=quota), \
         mock.patch.object(_MOD, "read_key_health", return_value=health), \
         mock.patch.object(_MOD, "read_1h_spend", return_value={}), \
         mock.patch.object(_MOD, "read_1h_spend_by_model", return_value={}), \
         mock.patch.object(_MOD, "disabled_flags", return_value=set()), \
         mock.patch.object(_MOD, "probe_end_to_end", return_value=None), \
         mock.patch.object(_MOD, "_lane_models",
                           return_value=frozenset({"gpt-oss:20b"})), \
         mock.patch.object(_MOD, "probe_lane", return_value=200):
        rc = _MOD.audit(dry_run=True, state=state)
    assert state["findings"]["QUOTA_MODEL_DRIFT:ollama_cloud_2"]["status"] \
        == "resolved"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))


def test_probe_dead_lanes_reads_probe_state(tmp_path):
    probe = tmp_path / "provider_probe.json"
    probe.write_text(json.dumps({"a": {"gen_dead": True},
                                 "b": {"gen_dead": False}, "c": {}}))
    with mock.patch.dict("os.environ", {"PROVIDER_PROBE_STATE": str(probe)}):
        assert _MOD._probe_dead_lanes() == {"a"}
    missing = tmp_path / "nope.json"
    with mock.patch.dict("os.environ", {"PROVIDER_PROBE_STATE": str(missing)}):
        assert _MOD._probe_dead_lanes() == set()


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_probe_state(tmp_path, monkeypatch):
    """Keep the audit's probe cross-check hermetic: point at an absent probe
    file unless a test overrides PROVIDER_PROBE_STATE itself."""
    monkeypatch.setenv("PROVIDER_PROBE_STATE", str(tmp_path / "absent_probe.json"))
