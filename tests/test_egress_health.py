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
    eh._run = real_run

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
