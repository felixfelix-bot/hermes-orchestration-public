#!/usr/bin/env python3
"""Wiring/coverage tests for ``fleet_health.py``.

The P2 additions (``swap_thrash``/``metered_bandwidth``) are contract-tested in
``test_fleet_health_swap_bandwidth.py``. This file covers the CROSS-RUN wiring
they depend on — the sample file round-trip, the ``bandwidth.db`` cycle join,
and the collector's I/O helpers — so the change is not carried by untested glue.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import fleet_health as fh  # noqa: E402

MIB = 1024 * 1024


# --------------------------------------------------------------------------- #
# I/O helpers
# --------------------------------------------------------------------------- #
def test_read_json_returns_the_default_on_a_bad_file(tmp_path):
    bad = tmp_path / "x.json"
    bad.write_text("{not json")
    assert fh._read_json(bad, {"d": 1}) == {"d": 1}
    assert fh._read_json(tmp_path / "missing.json", []) == []


def test_write_json_atomic_round_trips(tmp_path):
    p = tmp_path / "sub" / "out.json"
    fh._write_json_atomic(p, {"a": 1})
    assert json.loads(p.read_text()) == {"a": 1}


def test_read_text_returns_empty_when_missing(tmp_path):
    assert fh._read_text(tmp_path / "nope") == ""
    f = tmp_path / "f"
    f.write_text("hi")
    assert fh._read_text(f) == "hi"


def test_parsers_ignore_malformed_lines():
    assert fh.parse_vmstat("pswpin 5\nbogus\nnope x\npswpout 7\n") == {
        "pswpin": 5, "pswpout": 7}
    assert fh.parse_netdev("head: a b\nlo: 1 2 3\n") == {}


def test_swap_thrash_tolerates_a_non_numeric_window():
    out = fh.swap_thrash({"pswpin": 1, "pswpout": 1}, {"pswpin": 0, "pswpout": 0},
                         "not-a-number")
    assert out["rate_valid"] is False and out["thrashing"] is False


def test_metered_bandwidth_tolerates_a_bad_budget():
    cfg = {"metered_interfaces": ["eth0"], "budget_gb": "not-a-number"}
    out = fh.metered_bandwidth({"eth0": (10, 10)}, None, 60, cfg,
                               cycle_used_bytes=1024, now=1_700_000_000)
    assert out["metered"] is True
    assert out["gb_used"] is not None      # used bytes still reported
    assert out["pct_of_budget"] is None    # ... but no budget to join to
    assert out["budget_state"] is None


def test_cycle_start_and_reset_are_consistent():
    now = datetime(2026, 10, 13, 12, 0).timestamp()
    start = fh.cycle_start_ts(now, 1)
    assert datetime.fromtimestamp(start).day == 1
    assert datetime.fromtimestamp(start).month == 10
    resets = fh._cycle_resets_at(now, 1)
    assert resets.startswith("2026-11-01")


def test_cycle_start_rolls_back_a_month_before_the_cycle_day():
    early = datetime(2026, 10, 1, 0, 30).timestamp()   # day < cycle_day 1? no
    # cycle_day 15 on Oct 1 -> the previous 15th (September)
    start = fh.cycle_start_ts(early, 15)
    assert datetime.fromtimestamp(start).month == 9
    assert datetime.fromtimestamp(start).day == 15


# --------------------------------------------------------------------------- #
# the bandwidth.db cycle join (reuses the existing meter's samples)
# --------------------------------------------------------------------------- #
def _meter_db(p: Path, ts: float):
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE IF NOT EXISTS samples "
                    "(ts REAL, host TEXT, scope TEXT, name TEXT, rx INT, tx INT);")
    c.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)",
              (ts, "n", "iface", "enp0s31f6", 100 * MIB, 50 * MIB))
    c.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)",
              (ts, "n", "iface", "eth0", 999 * MIB, 999 * MIB))   # not metered
    c.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)",
              (ts, "n", "service", "operator@example.com", 40 * MIB, 10 * MIB))
    c.commit()
    c.close()


def test_cycle_drain_reads_iface_and_service_rollups(tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "HERMES", tmp_path)
    _meter_db(tmp_path / "state" / "bandwidth.db", datetime.now().timestamp())
    cfg = {"metered_interfaces": ["enp0s31f6"], "cycle_day": 1}
    used, draining = fh._cycle_drain(cfg)
    assert used == 150 * MIB                       # eth0 excluded
    assert draining["name"] == "operator@example.com"
    assert draining["bytes"] == 50 * MIB


def test_cycle_drain_is_none_for_unmetered_or_missing_db(tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "HERMES", tmp_path)
    assert fh._cycle_drain({}) == (None, None)                       # unmetered
    assert fh._cycle_drain({"metered_interfaces": ["eth0"]}) == (None, None)  # no db


# --------------------------------------------------------------------------- #
# the sample round-trip `_signals` owns
# --------------------------------------------------------------------------- #
VMSTAT_A = "pswpin 0\npswpout 0\n"
VMSTAT_B = "pswpin 100000\npswpout 200000\n"


def _ndline(iface: str, rx: int, tx: int) -> str:
    """A realistic /proc/net/dev row (16 fields — a short row is ignored)."""
    return f"{iface}: {rx} 100 0 0 0 0 0 0 {tx} 100 0 0 0 0 0 0\n"


NETDEV_A = _ndline("enp0s31f6", 100000000, 50000000)
NETDEV_B = _ndline("enp0s31f6", 100000000 + 60 * MIB, 50000000 + 60 * MIB)


def test_signals_persists_a_sample_then_reports_a_rate(tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "HERMES", tmp_path)
    monkeypatch.setattr(fh, "BOT", tmp_path / "bot")
    monkeypatch.setattr(fh, "BW_CFG", tmp_path / "bandwidth.json")
    monkeypatch.setattr(fh, "SIGNAL_SAMPLES", tmp_path / "bot" / "sig.json")
    monkeypatch.setattr(fh, "VMSTAT", tmp_path / "vmstat")
    monkeypatch.setattr(fh, "NETDEV", tmp_path / "netdev")
    (tmp_path / "bandwidth.json").write_text(json.dumps(
        {"budget_gb": 350, "cycle_day": 1, "metered_interfaces": ["enp0s31f6"]}))
    (tmp_path / "vmstat").write_text(VMSTAT_A)
    (tmp_path / "netdev").write_text(NETDEV_A)

    first = fh._signals(1000)
    assert first["swap_thrash"]["rate_valid"] is False     # no prior sample yet
    assert first["bandwidth"]["metered"] is True
    assert (tmp_path / "bot" / "sig.json").exists()        # sample persisted

    (tmp_path / "vmstat").write_text(VMSTAT_B)
    (tmp_path / "netdev").write_text(NETDEV_B)
    second = fh._signals(1120)                             # 120 s later
    assert second["swap_thrash"]["rate_valid"] is True
    assert second["swap_thrash"]["thrashing"] is True       # 200k pages/120 s
    assert abs(second["bandwidth"]["rx_mb_s"] - 0.5) < 1e-6  # 60 MiB / 120 s


def test_a_concurrent_collector_run_does_not_destroy_the_rate(tmp_path, monkeypatch):
    """Executed finding (node-e, 2026-10-13).

    ``fleet_health.py`` runs from TWO places — the ``fleet-health.timer`` and
    role 92's ``ExecStartPre``. When both fire inside the same second the second
    run used to OVERWRITE the baseline sample, so the next real tick (120 s
    later) measured its delta against a 1 s-old sample -> below
    ``SWAP_MIN_WINDOW_S`` -> ``rate_valid=False``: the operator's thrash signal
    silently disappears. A too-short window must NOT advance the baseline.
    """
    monkeypatch.setattr(fh, "HERMES", tmp_path)
    monkeypatch.setattr(fh, "BOT", tmp_path / "bot")
    monkeypatch.setattr(fh, "BW_CFG", tmp_path / "bandwidth.json")
    monkeypatch.setattr(fh, "SIGNAL_SAMPLES", tmp_path / "bot" / "sig.json")
    monkeypatch.setattr(fh, "VMSTAT", tmp_path / "vmstat")
    monkeypatch.setattr(fh, "NETDEV", tmp_path / "netdev")
    (tmp_path / "bandwidth.json").write_text(json.dumps(
        {"budget_gb": 350, "cycle_day": 1, "metered_interfaces": ["enp0s31f6"]}))
    (tmp_path / "vmstat").write_text(VMSTAT_A)
    (tmp_path / "netdev").write_text(NETDEV_A)
    fh._signals(1000)                      # establishes the baseline (counters A)

    # a second invocation 1 s later (the racing timer). 1 s apart the counters
    # have barely moved, so it reads the same A values — and it must NOT replace
    # the usable baseline.
    fh._signals(1001)
    state = json.loads((tmp_path / "bot" / "sig.json").read_text())
    kept = state["samples"] if isinstance(state, dict) and "samples" in state else [state]
    assert any(s["ts"] == 1000.0 for s in kept)

    (tmp_path / "vmstat").write_text(VMSTAT_B)
    (tmp_path / "netdev").write_text(NETDEV_B)
    # the next real tick still measures a FULL window (>= SWAP_MIN_WINDOW_S)
    # against whichever usable sample history offers, so the rate does not
    # flicker the way it did before the fix.
    later = fh._signals(1120)
    assert later["swap_thrash"]["rate_valid"] is True
    assert later["swap_thrash"]["window_s"] >= fh.SWAP_MIN_WINDOW_S
    assert later["swap_thrash"]["thrashing"] is True        # 200k pages burned
    assert abs(later["bandwidth"]["rx_mb_s"] - 0.5) < 0.01   # 60 MiB over ~120 s


def test_a_usable_baseline_is_picked_from_history_not_just_the_last_sample(tmp_path, monkeypatch):
    """Executed finding (node-e, 2026-10-13) — the sharper version.

    TWO collectors sample this node: ``fleet-health.timer`` and role 92's
    ``ExecStartPre``, on 120 s schedules OFFSET by ~16 s. Whichever runs second
    sees a ~16 s-old previous sample — below ``SWAP_MIN_WINDOW_S`` (20 s) — so
    "compare against the immediately previous sample" makes the rate flicker
    true/false on alternating ticks. The rate must instead be computed against
    the newest sample whose age is a USABLE window, taken from a short history.
    """
    monkeypatch.setattr(fh, "HERMES", tmp_path)
    monkeypatch.setattr(fh, "BOT", tmp_path / "bot")
    monkeypatch.setattr(fh, "BW_CFG", tmp_path / "bandwidth.json")
    monkeypatch.setattr(fh, "SIGNAL_SAMPLES", tmp_path / "bot" / "sig.json")
    monkeypatch.setattr(fh, "VMSTAT", tmp_path / "vmstat")
    monkeypatch.setattr(fh, "NETDEV", tmp_path / "netdev")
    (tmp_path / "bandwidth.json").write_text(json.dumps(
        {"budget_gb": 350, "cycle_day": 1, "metered_interfaces": ["enp0s31f6"]}))
    (tmp_path / "bandwidth.json").exists()
    (tmp_path / "vmstat").write_text(VMSTAT_A)
    (tmp_path / "netdev").write_text(NETDEV_A)
    (tmp_path / "bot").mkdir(exist_ok=True)
    # 900 = a genuine baseline; 1000 = a racing run 10 s ago (too short to use)
    (tmp_path / "bot" / "sig.json").write_text(json.dumps({"samples": [
        {"ts": 900.0, "vmstat": fh.parse_vmstat(VMSTAT_A),
         "netdev": fh.parse_netdev(NETDEV_A)},
        {"ts": 1000.0, "vmstat": fh.parse_vmstat(VMSTAT_A),
         "netdev": fh.parse_netdev(NETDEV_A)},
    ]}))
    (tmp_path / "vmstat").write_text(VMSTAT_B)
    (tmp_path / "netdev").write_text(NETDEV_B)

    out = fh._signals(1010)
    assert out["swap_thrash"]["rate_valid"] is True, "must fall back to ts=900"
    assert out["swap_thrash"]["window_s"] == 110.0
    assert abs(out["bandwidth"]["rx_mb_s"] - 60 / 110) < 1e-6   # MiB/s


def test_legacy_flat_sample_file_is_still_honoured(tmp_path, monkeypatch):
    """The file is already deployed on live nodes in the OLD flat shape
    ``{ts, vmstat, netdev}`` — reading it must not lose the baseline."""
    monkeypatch.setattr(fh, "HERMES", tmp_path)
    monkeypatch.setattr(fh, "BOT", tmp_path / "bot")
    monkeypatch.setattr(fh, "BW_CFG", tmp_path / "bandwidth.json")
    monkeypatch.setattr(fh, "SIGNAL_SAMPLES", tmp_path / "bot" / "sig.json")
    monkeypatch.setattr(fh, "VMSTAT", tmp_path / "vmstat")
    monkeypatch.setattr(fh, "NETDEV", tmp_path / "netdev")
    (tmp_path / "bandwidth.json").write_text(json.dumps(
        {"budget_gb": 350, "cycle_day": 1, "metered_interfaces": ["enp0s31f6"]}))
    (tmp_path / "bot").mkdir(exist_ok=True)
    (tmp_path / "bot" / "sig.json").write_text(json.dumps(
        {"ts": 900.0, "vmstat": fh.parse_vmstat(VMSTAT_A),
         "netdev": fh.parse_netdev(NETDEV_A)}))
    (tmp_path / "vmstat").write_text(VMSTAT_B)
    (tmp_path / "netdev").write_text(NETDEV_B)
    out = fh._signals(1010)
    assert out["swap_thrash"]["rate_valid"] is True
    assert out["swap_thrash"]["window_s"] == 110.0


def test_the_sample_history_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "HERMES", tmp_path)
    monkeypatch.setattr(fh, "BOT", tmp_path / "bot")
    monkeypatch.setattr(fh, "BW_CFG", tmp_path / "bandwidth.json")
    monkeypatch.setattr(fh, "SIGNAL_SAMPLES", tmp_path / "bot" / "sig.json")
    monkeypatch.setattr(fh, "VMSTAT", tmp_path / "vmstat")
    monkeypatch.setattr(fh, "NETDEV", tmp_path / "netdev")
    (tmp_path / "bandwidth.json").write_text(json.dumps({"budget_gb": 350}))
    (tmp_path / "vmstat").write_text(VMSTAT_A)
    (tmp_path / "netdev").write_text(NETDEV_A)
    for i in range(fh.SIGNAL_HISTORY_MAX + 5):
        fh._signals(1000 + i * 120)
    kept = json.loads((tmp_path / "bot" / "sig.json").read_text())["samples"]
    assert len(kept) == fh.SIGNAL_HISTORY_MAX
    assert kept[-1]["ts"] == 1000 + (fh.SIGNAL_HISTORY_MAX + 4) * 120


def test_signals_falls_back_when_the_sample_file_is_unreadable(tmp_path, monkeypatch):
    # a directory where the sample FILE belongs -> the write raises -> fallback
    monkeypatch.setattr(fh, "SIGNAL_SAMPLES", tmp_path)
    out = fh._signals(1000)
    assert out["swap_thrash"]["thrashing"] is False
    assert out["bandwidth"]["scope"] == "unmetered"


# --------------------------------------------------------------------------- #
# the pre-existing collectors `_signals` sits beside
# --------------------------------------------------------------------------- #
def test_system_counts_live_worker_slots(tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "HERMES", tmp_path)
    monkeypatch.setattr(fh, "BOT", tmp_path / "bot")
    slots = tmp_path / "bot" / ".fleet_slots"
    slots.mkdir(parents=True)
    import os
    (slots / f"{os.getpid()}.slot").write_text("")        # live
    (slots / "999999999.slot").write_text("")             # dead
    out = fh._system()
    assert out["hermes_workers"] == 1
    assert out["nproc"] >= 1


def test_spend_reads_the_usage_db(tmp_path, monkeypatch):
    db = tmp_path / "zai_usage.db"
    c = sqlite3.connect(db)
    c.executescript("CREATE TABLE api_calls (ts REAL, cost_usd REAL, total_tokens INT);")
    import time
    now = time.time()
    c.execute("INSERT INTO api_calls VALUES (?,?,?)", (now - 10, 1.5, 100))
    c.commit()
    c.close()
    monkeypatch.setattr(fh, "USAGE_DB", db)
    out = fh._spend(window_s=3600)
    assert out["spend"] == 1.5 and out["tokens"] == 100 and out["calls"] == 1
    assert fh._spend(window_s=1)["calls"] == 0     # the call is 10 s old


def test_completions_counts_done_tasks(tmp_path, monkeypatch):
    board = tmp_path / "boards" / "b" / "kanban.db"
    board.parent.mkdir(parents=True)
    c = sqlite3.connect(board)
    c.executescript("CREATE TABLE tasks (id TEXT, status TEXT, completed_at REAL);")
    c.execute("INSERT INTO tasks VALUES ('1','done',1e12)")
    c.execute("INSERT INTO tasks VALUES ('2','todo',1e12)")
    c.commit()
    c.close()
    monkeypatch.setattr(fh, "BOARDS_GLOB", str(tmp_path / "boards" / "*" / "kanban.db"))
    import time
    assert fh._completions(window_s=time.time()) == 1


def test_merges_reads_outcomes(tmp_path, monkeypatch):
    p = tmp_path / "fleet_outcomes.json"
    p.write_text(json.dumps({"merges_last_hour": 3}))
    monkeypatch.setattr(fh, "OUTCOMES", p)
    assert fh._merges() == 3
    monkeypatch.setattr(fh, "OUTCOMES", tmp_path / "missing.json")
    assert fh._merges() == 0


def test_waste_ratio_with_units_and_without(tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "HISTORY", tmp_path / "h.json")
    ratio, reason, cpu = fh._waste_ratio(2.0, 4)          # 2.0 / 4 units
    assert cpu == 0.5 and ratio >= 1.0 and "unit" in reason
    r0, reason0, cpu0 = fh._waste_ratio(0.0, 0)           # idle, no output
    assert r0 == 0.0 and cpu0 == 0.0 and "idle" in reason0
    r1, reason1, _ = fh._waste_ratio(5.0, 0)              # spend, no output
    assert r1 > 0 and "0 units" in reason1


def test_fleet_cap_reads_the_override_file(tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "BOT", tmp_path)
    (tmp_path / ".fleet_cap").write_text(json.dumps({"cap": 2}))
    assert fh._fleet_cap() == 2


# --------------------------------------------------------------------------- #
# the legacy buzz publish + peer copy (wired into main() --push)
# --------------------------------------------------------------------------- #
def _health_stub():
    return {"node": "x", "role": "worker", "ts": 1, "load1_per_cpu": 0.1,
            "mem_available_mb": 100, "hermes_workers": 0, "spend_1h": 0.0,
            "units_1h": 0, "waste_ratio": 0.0, "waste_reason": "idle",
            "swap_thrash": {"thrashing": True, "in_mb_s": 1.0},
            "bandwidth": {"metered": False, "gb_used": None}}


def test_publish_requires_a_group_and_a_key(tmp_path, monkeypatch):
    monkeypatch.setattr(fh, "OPS_CFG", tmp_path / "ops.json")
    (tmp_path / "ops.json").write_text("{}")            # no orange_group
    assert fh._publish(_health_stub()) is False


def test_publish_invokes_nak_and_reports_success(tmp_path, monkeypatch):
    key = tmp_path / "n.nsec"; key.write_text("nsec1fake")
    ops = tmp_path / "ops.json"
    ops.write_text(json.dumps({"orange_group": "g", "node_nsec": str(key),
                               "orange_relay": "wss://x"}))
    nak = tmp_path / "nak"
    nak.write_text("#!/bin/sh\necho success\n")
    nak.chmod(0o755)
    monkeypatch.setattr(fh, "OPS_CFG", ops)
    monkeypatch.setattr(fh, "_nak_path", lambda: str(nak))
    assert fh._publish(_health_stub()) is True


def test_push_peers_reports_hostless_peers_as_not_ok(tmp_path, monkeypatch):
    cfg = tmp_path / "fleet.json"
    cfg.write_text(json.dumps({"peers": [{"name": "p1", "hosts": []}]}))
    monkeypatch.setattr(fh, "FLEET_CFG", cfg)
    assert fh._push_peers({"node": "x"}) == {"p1": False}


def test_nak_path_returns_a_candidate():
    assert isinstance(fh._nak_path(), str) and fh._nak_path()


def test_main_writes_out_and_reports_push(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fh, "compute", lambda: _health_stub())
    monkeypatch.setattr(fh, "OUT", tmp_path / "fleet_health.json")
    monkeypatch.setattr(fh, "_publish", lambda h: True)
    monkeypatch.setattr(fh, "_push_peers", lambda h: {"p": True})
    assert fh.main(["--json", "--push"]) == 0
    assert json.loads((tmp_path / "fleet_health.json").read_text())["node"] == "x"
    err = capsys.readouterr().err
    assert "fleet-health" in err and "buzz=True" in err


def test_read_only_does_not_append_to_the_shared_sample_ring(tmp_path, monkeypatch):
    """MEDIUM (PR #811 review): the agent's ExecStartPre refresh must compute a
    reading WITHOUT mutating the ring that fleet-health.timer owns."""
    ring = tmp_path / "fleet_signal_samples.json"
    ring.write_text('{"samples": []}')
    monkeypatch.setattr(fh, "SIGNAL_SAMPLES", ring)

    called = []
    monkeypatch.setattr(fh, "_write_json_atomic",
                        lambda p, payload: called.append(str(p)))

    fh._signals(1000, record=False)          # the read-only path
    assert not any(str(ring) == c for c in called), \
        f"read-only sampling wrote the shared ring: {called}"

    fh._signals(1000, record=True)           # the recording path still writes
    assert any(str(ring) == c for c in called), "recording sampling did not write"
