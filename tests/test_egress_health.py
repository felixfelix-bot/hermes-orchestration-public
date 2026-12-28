#!/usr/bin/env python3
"""Tests for egress_health.py selection logic (D-136)."""
from __future__ import annotations

import importlib.util
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location(
    "eh", HERE / "egress_health.py")
eh = importlib.util.module_from_spec(spec); spec.loader.exec_module(eh)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    # score: provider success dominates; latency breaks ties
    fast = {"iface": "eth0", "gw_ok": True, "net_ok": True,
            "ok_providers": 3, "median_tls_ms": 200.0}
    slow = {"iface": "wifi0", "gw_ok": True, "net_ok": True,
            "ok_providers": 3, "median_tls_ms": 4000.0}
    fewer = {"iface": "eth1", "gw_ok": True, "net_ok": True,
             "ok_providers": 1, "median_tls_ms": 50.0}
    dead = {"iface": "eth2", "gw_ok": False, "net_ok": False,
            "ok_providers": 0, "median_tls_ms": float("inf")}
    check("score_more_providers_wins", eh.score(fast) > eh.score(fewer))
    check("score_faster_wins", eh.score(fast) > eh.score(slow))
    check("score_dead_negative", eh.score(dead) < 0)

    check("select_picks_fast", eh.select_best([slow, fast, fewer], 1)["iface"] == "eth0")
    check("select_min_ok_filters",
          eh.select_best([fewer], 3) is None)
    check("select_none_when_all_dead", eh.select_best([dead], 1) is None)
    check("select_ignores_no_net", eh.select_best([dead, slow], 1)["iface"] == "wifi0")

    # exclude-prefix filtering
    exc = eh.DEFAULTS["exclude_prefixes"]
    check("exclude_docker", eh._excluded("docker0", exc))
    check("exclude_veth", eh._excluded("veth123@if2", exc))
    check("exclude_bridge", eh._excluded("br-abc", exc))
    check("keep_eth", not eh._excluded("enp0s31f6", exc))
    check("keep_wifi", not eh._excluded("wlp58s0", exc))
    check("exclude_mvtest", eh._excluded("mvtest", exc))

    # kernel route enforcement: macvlan/test links must not win
    plan = eh.route_plan(
        "enx00e04c633a90",
        ["enx00e04c633a90", "wlp58s0", "mvtest"],
        {"enx00e04c633a90": "192.0.2.0.1", "wlp58s0": "10.107.73.60",
         "mvtest": "192.0.2.0.1"},
        100, exc,
        [{"dev": "mvtest", "gateway": "192.0.2.0.1", "metric": 100}])
    flat = [" ".join(c) for c in plan]
    check("route_del_mvtest_100", any("del default via 192.0.2.0.1 dev mvtest metric 100" in x for x in flat))
    check("route_winner_100", any("replace default via 192.0.2.0.1 dev enx00e04c633a90 metric 100" in x for x in flat))
    check("route_mvtest_high", any("dev mvtest metric 1000" in x for x in flat))
    check("route_no_mvtest_low", not any("dev mvtest metric 200" in x for x in flat))

    # discover_interfaces filters by operstate/scope/exclude (mock ip -j)
    real_run = eh._run
    eh._run = lambda args, timeout=20: type("R", (), {"stdout": __import__(
        "json").dumps([
            {"ifname": "enp0s31f6", "operstate": "UP",
             "addr_info": [{"family": "inet", "scope": "global", "local": "10.0.0.2"}]},
            {"ifname": "docker0", "operstate": "UP",
             "addr_info": [{"family": "inet", "scope": "global", "local": "172.17.0.1"}]},
            {"ifname": "wlan0", "operstate": "DOWN",
             "addr_info": [{"family": "inet", "scope": "global", "local": "10.0.0.3"}]},
            {"ifname": "eth1", "operstate": "UP",
             "addr_info": [{"family": "inet", "scope": "link", "local": "169.254.1.1"}]},
        ]), "stderr": "", "returncode": 0})()
    found = eh.discover_interfaces(exc)
    check("discover_keeps_eth", "enp0s31f6" in found)
    check("discover_drops_docker", "docker0" not in found)
    check("discover_drops_down", "wlan0" not in found)
    check("discover_drops_linklocal", "eth1" not in found)

    # USB-CDC NICs report operstate UNKNOWN with LOWER_UP; require carrier.
    def _run_unknown(args, timeout=20):
        payload = [
            {"ifname": "enxwan0", "operstate": "UNKNOWN",
             "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
             "addr_info": [{"family": "inet", "scope": "global",
                            "local": "192.0.2.1.250"}]},
            {"ifname": "enxdead0", "operstate": "UNKNOWN",
             "flags": ["BROADCAST", "MULTICAST", "UP"],
             "addr_info": [{"family": "inet", "scope": "global",
                            "local": "192.0.2.9.2"}]},
        ]
        return type("R", (), {"stdout": __import__("json").dumps(payload),
                              "stderr": "", "returncode": 0})()
    eh._run = _run_unknown
    found2 = eh.discover_interfaces(exc)
    check("discover_keeps_unknown_lower_up", "enxwan0" in found2)
    check("discover_drops_unknown_no_carrier", "enxdead0" not in found2)

    # The default-route device must always be probed, even if addr parsing
    # missed it (the exact 2026-12-11 node-f failure).
    def _run_route_only(args, timeout=20):
        if "route" in args:
            payload = [{"dst": "default", "gateway": "192.0.2.1.1",
                        "dev": "enxroute0", "metric": 40}]
        else:
            payload = []
        return type("R", (), {"stdout": __import__("json").dumps(payload),
                              "stderr": "", "returncode": 0})()
    eh._run = _run_route_only
    check("discover_includes_default_route_dev",
          "enxroute0" in eh.discover_interfaces(exc))
    eh._run = real_run

    # Probe separates raw-IP reachability from name resolution.
    real_ping, real_tls = eh._ping, eh._tls_ms
    eh._ping = lambda *a, **k: True
    eh._tls_ms = lambda iface, host, timeout: (
        5.0 if host == "1.1.1.1" else None)
    dns_dead = eh.probe_interface(
        "eth0", "192.0.2.1.1", eh.DEFAULTS["providers"], 8, 2)
    check("probe_dns_dead_ip_ok",
          dns_dead["ip_ok"] is True and dns_dead["dns_ok"] is False)
    check("probe_dns_dead_no_providers", dns_dead["ok_providers"] == 0)
    eh._tls_ms = lambda iface, host, timeout: 5.0
    healthy = eh.probe_interface(
        "eth0", "192.0.2.1.1", eh.DEFAULTS["providers"], 8, 2)
    check("probe_healthy_dns",
          healthy["ip_ok"] and healthy["dns_ok"]
          and healthy["ok_providers"] == 3)
    eh._ping, eh._tls_ms = real_ping, real_tls

    # config load creates defaults, overrides merge
    with tempfile.TemporaryDirectory() as d:
        eh.CONFIG = Path(d) / "egress_health.json"
        cfg = eh.load_config()
        check("config_defaults", cfg["min_ok_providers"] == 1 and cfg["enforce"] is True)
        eh.CONFIG.write_text('{"enforce": false, "providers": ["x.com"]}')
        cfg2 = eh.load_config()
        check("config_override", cfg2["enforce"] is False)
        check("config_keeps_defaults", cfg2["tls_timeout_s"] == 8)
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
