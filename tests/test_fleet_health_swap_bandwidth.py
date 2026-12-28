#!/usr/bin/env python3
"""Contract tests for the P2 collector signals added to ``fleet_health.py``.

SPEC AMENDMENT (manager, 2026-10-13): the operator's two hardest asks were NOT
collected by the canonical collector. This file pins BOTH, RED first.

  * **swap THRASH** is a RATE (``pswpin``/``pswpout`` pages/s), not a volume.
    High swap VOLUME with zero page-in/out is *parked* memory, not thrashing —
    the exact confusion that nearly ruled node-e out of the P1 converge on
    2026-10-13 ("swap 2 GB used" while ``vmstat`` showed ``si/so = 0/0``).
  * **metered-internet DRAIN** is the per-cycle GB joined to the
    ``bandwidth.json`` budget — and an UNMETERED node must be labelled
    ``unmetered``, never ``0`` ("zero" and "not applicable" are different
    answers).
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import fleet_health as fh  # noqa: E402

MIB = 1024 * 1024

VMSTAT = """\
nr_free_pages 100
pgpgin 5000
pgpgout 9000
pswpin 120000
pswpout 250000
pgfault 42
"""

NETDEV = """\
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 1000000       10    0    0    0     0          0         0  1000000       10    0    0    0     0       0          0
enp0s31f6: 2000000000  100    0    0    0     0          0         0 500000000  100    0    0    0     0       0          0
wlp58s0: 100000000  50    0    0    0     0          0         0 50000000  50    0    0    0     0       0          0
   eth0: 999999999  99    0    0    0     0          0         0 888888888  99    0    0    0     0       0          0
"""

METERED_CFG = {
    "budget_gb": 350,
    "cycle_day": 1,
    "warn_pct": 70,
    "pause_pct": 80,
    "metered_interfaces": ["enp0s31f6", "wlp58s0"],
}

UNMETERED_CFG = {
    "budget_gb": 350,
    "cycle_day": 1,
    "warn_pct": 70,
    "pause_pct": 80,
    "metered_interfaces": [],
    "include_interfaces": [],
}


# --------------------------------------------------------------------------- #
# swap: RATE, not volume
# --------------------------------------------------------------------------- #
def test_parse_vmstat_reads_the_swap_counters():
    v = fh.parse_vmstat(VMSTAT)
    assert v["pswpin"] == 120000
    assert v["pswpout"] == 250000
    # unrelated counters are still parsed (they are ints)
    assert v["pgpgout"] == 9000


def test_swap_thrash_needs_a_prior_sample():
    cur = fh.parse_vmstat(VMSTAT)
    out = fh.swap_thrash(cur, None, window_s=120)
    assert out["rate_valid"] is False
    assert out["thrashing"] is False
    assert out["in_mb_s"] == 0.0 and out["out_mb_s"] == 0.0


def test_high_swap_VOLUME_with_zero_paging_is_NOT_thrashing():
    """The node-e case: 2 GB swapped out and parked. si/so == 0. NOT thrashing.

    A volume-only metric ("swap_used_mb") calls this busy; the RATE does not.
    """
    prev = {"pswpin": 120000, "pswpout": 250000}
    cur = {"pswpin": 120000, "pswpout": 250000}  # no pages moved since
    out = fh.swap_thrash(cur, prev, window_s=60)
    assert out["rate_valid"] is True
    assert out["in_mb_s"] == 0.0 and out["out_mb_s"] == 0.0
    assert out["thrashing"] is False
    assert out["level"] == "ok"


def test_sustained_paging_is_thrashing_and_the_rate_is_right():
    prev = {"pswpin": 0, "pswpout": 100000}
    cur = {"pswpin": 100000, "pswpout": 200000}
    out = fh.swap_thrash(cur, prev, window_s=60)
    # 100000 pages * 4096 B / MiB / 60 s
    expect = 100000 * 4096 / MIB / 60
    assert abs(out["in_mb_s"] - expect) < 1e-6
    assert abs(out["out_mb_s"] - expect) < 1e-6
    assert out["thrashing"] is True
    assert out["level"] == "critical"          # > 5 MiB/s
    assert out["window_s"] == 60


def test_light_paging_is_warn_not_critical():
    # 4096 pages over 60s = 4096*4096/MiB/60 = 0.2667 MiB/s -> below warn 0.5
    # 8192 pages -> 0.533 MiB/s -> warn
    prev = {"pswpin": 0, "pswpout": 0}
    cur = {"pswpin": 8192, "pswpout": 0}
    out = fh.swap_thrash(cur, prev, window_s=60)
    assert out["level"] == "warn"
    assert out["thrashing"] is True


def test_a_stale_window_invalidates_the_rate():
    """A rate over an unbounded window is meaningless; fail soft, not loud."""
    prev = {"pswpin": 0, "pswpout": 0}
    cur = {"pswpin": 10_000_000, "pswpout": 10_000_000}
    out = fh.swap_thrash(cur, prev, window_s=99999)
    assert out["rate_valid"] is False
    assert out["thrashing"] is False


def test_counter_reset_does_not_produce_a_negative_rate():
    prev = {"pswpin": 500000, "pswpout": 500000}
    cur = {"pswpin": 10, "pswpout": 20}   # rebooted node
    out = fh.swap_thrash(cur, prev, window_s=60)
    assert out["in_mb_s"] >= 0.0 and out["out_mb_s"] >= 0.0
    assert out["thrashing"] is False


# --------------------------------------------------------------------------- #
# metered bandwidth: join the counters to the budget
# --------------------------------------------------------------------------- #
def test_parse_netdev_returns_rx_tx_per_iface():
    d = fh.parse_netdev(NETDEV)
    assert d["enp0s31f6"] == (2000000000, 500000000)
    assert d["wlp58s0"] == (100000000, 50000000)


def test_metered_bandwidth_sums_only_the_metered_interfaces():
    cur = fh.parse_netdev(NETDEV)
    prev = {"enp0s31f6": (2000000000 - 60 * MIB, 500000000 - 30 * MIB),
            "wlp58s0": (100000000 - 30 * MIB, 50000000 - 30 * MIB)}
    out = fh.metered_bandwidth(cur, prev, window_s=60, cfg=METERED_CFG)
    assert out["metered"] is True
    assert out["scope"] == "metered"
    assert out["metered_interfaces"] == ["enp0s31f6", "wlp58s0"]
    # 90 MiB rx over 60 s, 60 MiB tx over 60 s
    assert abs(out["rx_mb_s"] - 90 * MIB / 60 / MIB) < 1e-6
    assert abs(out["tx_mb_s"] - 60 * MIB / 60 / MIB) < 1e-6
    # eth0 is NOT metered and must not be counted
    assert out["window_s"] == 60


def test_metered_bandwidth_joins_the_cycle_budget():
    cur = fh.parse_netdev(NETDEV)
    out = fh.metered_bandwidth(
        cur, None, window_s=60, cfg=METERED_CFG,
        cycle_used_bytes=100 * 1024 ** 3,
        draining={"name": "operator@example.com", "bytes": 40 * 1024 ** 3},
        now=1_700_000_000,
    )
    assert out["budget_gb"] == 350
    assert out["gb_used"] == 100.0
    assert abs(out["pct_of_budget"] - (100 / 350 * 100)) < 0.05
    assert out["budget_state"] == "ok"           # 28.6% < warn 70
    assert out["draining_service"]["name"] == "operator@example.com"
    assert out["draining_service"]["gb"] == 40.0
    assert out["cycle_resets_at"]                  # an ISO timestamp


def test_budget_state_warns_then_pauses():
    cur = fh.parse_netdev(NETDEV)
    warn = fh.metered_bandwidth(cur, None, 60, METERED_CFG,
                                cycle_used_bytes=int(0.75 * 350 * 1024 ** 3),
                                now=1_700_000_000)
    pause = fh.metered_bandwidth(cur, None, 60, METERED_CFG,
                                 cycle_used_bytes=int(0.85 * 350 * 1024 ** 3),
                                 now=1_700_000_000)
    assert warn["budget_state"] == "warn"
    assert pause["budget_state"] == "pause"


def test_unmetered_node_is_marked_unmetered_not_zero():
    """VPS nodes (node-c, node-d) are on unmetered links. "0 GB used"
    and "not applicable" are different answers; the collector must say which."""
    cur = fh.parse_netdev(NETDEV)
    out = fh.metered_bandwidth(cur, None, 60, UNMETERED_CFG,
                               cycle_used_bytes=None, now=1_700_000_000)
    assert out["metered"] is False
    assert out["scope"] == "unmetered"
    assert out["gb_used"] is None          # NOT 0.0
    assert out["pct_of_budget"] is None
    assert out["rx_mb_s"] == 0.0           # no metered iface counted


# --------------------------------------------------------------------------- #
# the sample block the collector persists between runs (delta source)
# --------------------------------------------------------------------------- #
def test_signal_block_persists_a_sample_and_returns_both_signals():
    cfg = dict(METERED_CFG)
    prev = {
        "ts": 1000.0,
        "vmstat": {"pswpin": 0, "pswpout": 0},
        "netdev": {"enp0s31f6": (2000000000 - 60 * MIB, 500000000),
                   "wlp58s0": (100000000, 50000000)},
    }
    block = fh.signal_block(prev, VMSTAT, NETDEV, cfg, now=1060.0)
    assert "swap_thrash" in block
    assert "bandwidth" in block
    # the new sample is the delta source for the NEXT run
    assert block["sample"]["ts"] == 1060.0
    assert block["sample"]["vmstat"]["pswpout"] == 250000
    assert block["sample"]["netdev"]["enp0s31f6"][0] == 2000000000
    # 60 s window: 250000 pages out -> ~16.3 MiB/s -> critical
    assert block["swap_thrash"]["out_mb_s"] > 5
    assert block["swap_thrash"]["thrashing"] is True


def test_signal_block_without_a_prior_sample_is_valid_but_neutral():
    block = fh.signal_block(None, VMSTAT, NETDEV, METERED_CFG, now=1060.0)
    assert block["swap_thrash"]["rate_valid"] is False
    assert block["swap_thrash"]["thrashing"] is False
    assert block["bandwidth"]["metered"] is True

def test_compute_embeds_the_signals():
    """compute() must ship swap_thrash + bandwidth on the health dict — the
    dashboard reads fleet_health.json, and the peer copy carries it too."""
    h = fh.compute()
    assert "swap_thrash" in h and "bandwidth" in h
    assert "thrashing" in h["swap_thrash"]
    assert "metered" in h["bandwidth"]
