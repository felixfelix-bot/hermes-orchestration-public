#!/usr/bin/env python3
"""Tests for scripts/fleet/bandwidth_meter.py."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import bandwidth_meter as bm  # noqa: E402

PROC_NET_DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 1000 10 0 0 0 0 0 0 1000 10 0 0 0 0 0 0
wlp58s0: 5000 50 0 0 0 0 0 0 9000 90 0 0 0 0 0 0
docker0: 11 1 0 0 0 0 0 0 22 2 0 0 0 0 0 0
"""


def test_parse_proc_net_dev():
    d = bm.parse_proc_net_dev(PROC_NET_DEV)
    assert d["lo"] == (1000, 1000)
    assert d["wlp58s0"] == (5000, 9000)
    assert d["docker0"] == (11, 22)


def test_is_physical_iface(tmp_path):
    sysfs = tmp_path / "sys" / "net"
    (sysfs / "eth0" / "device").mkdir(parents=True)
    (sysfs / "docker0").mkdir(parents=True)
    assert bm.is_physical_iface("eth0", [], str(sysfs)) is True
    assert bm.is_physical_iface("docker0", [], str(sysfs)) is False
    assert bm.is_physical_iface("vethx", ["veth"], str(sysfs)) is False
    assert bm.is_physical_iface("lo", [], str(sysfs)) is False


def test_cycle_start_ts_before_and_after():
    # 2026-09-15 with cycle_day 1 -> 2026-09-01 00:00 local
    ts = bm.cycle_start_ts(bm.datetime(2026, 9, 15, 12, 0).timestamp(), 1)
    assert bm.datetime.fromtimestamp(ts).strftime("%Y-%m-%d") == "2026-09-01"
    # cycle_day 20, on the 5th -> previous month's 20th
    ts2 = bm.cycle_start_ts(bm.datetime(2026, 9, 5, 12, 0).timestamp(), 20)
    assert bm.datetime.fromtimestamp(ts2).strftime("%Y-%m-%d") == "2026-08-20"


def test_guard_level():
    budget = 350
    gb = 1024 ** 3
    assert bm.guard_level(0, budget, 70, 80) == "ok"
    assert bm.guard_level(245 * gb, budget, 70, 80) == "warn"
    assert bm.guard_level(300 * gb, budget, 70, 80) == "pause"
    assert bm.guard_level(10, 0, 70, 80) == "ok"


def test_format_bytes():
    assert bm.format_bytes(0) == "0.0B"
    assert bm.format_bytes(1024) == "1.0KB"
    assert bm.format_bytes(1024 ** 3 * 2) == "2.0GB"


def test_delta_ignores_resets():
    assert bm.delta((10, 10), (20, 30)) == (10, 20)
    assert bm.delta((100, 100), (5, 5)) == (0, 0)
    assert bm.delta(None, (1, 1)) == (0, 0)


def test_parse_docker_netio():
    out = "omniroute 11.3MB / 421kB\npostgres 1.2GB / 3.4kB\n"
    d = bm.parse_docker_netio(out)
    assert d["omniroute"][0] == int(11.3 * 1024 ** 2)
    assert d["postgres"][0] == int(1.2 * 1024 ** 3)


def test_record_and_report_roundtrip(tmp_path):
    db = tmp_path / "bw.db"
    conn = bm._connect(db)
    try:
        bm._record(conn, 1000.0, "host", "iface", "wlp58s0", (100, 200))
        bm._record(conn, 1060.0, "host", "iface", "wlp58s0", (150, 260))
        bm._record(conn, 1060.0, "host", "service", "operator@example.com", (10, 5))
        bm._record(conn, 1120.0, "host", "service", "operator@example.com", (30, 9))
        conn.commit()
    finally:
        conn.close()

    rep = bm.report(db, cycle_day=1, now=2000.0)
    names = {(r["scope"], r["name"]): (r["rx"], r["tx"]) for r in rep["rows"]}
    assert names[("iface", "wlp58s0")] == (50, 60)      # only the deltas
    assert names[("service", "operator@example.com")] == (20, 4)
    assert rep["total_bytes"] == 50 + 60 + 20 + 4
