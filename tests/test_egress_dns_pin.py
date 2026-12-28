#!/usr/bin/env python3
"""Tests for egress_dns_pin.py (per-uplink resolver pin)."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location("edp", HERE / "egress_dns_pin.py")
edp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(edp)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


class R:
    def __init__(self, stdout="", rc=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, rc, stderr


def fake_run(routes=None, dns_text="", dom_text="", probe_ok=True, calls=None):
    state = {"flushed": False}

    def run(args, timeout=15):
        if calls is not None:
            calls.append(list(args))
        if args[:3] == ["ip", "-j", "route"]:
            return R(json.dumps(routes or []))
        if args[:2] == ["getent", "hosts"]:
            ok = probe_ok or state["flushed"]
            return R("1.2.3.4 probe\n" if ok else "", 0 if ok else 2)
        if args == ["resolvectl", "flush-caches"]:
            state["flushed"] = True
            return R("", 0)
        if args[:2] == ["resolvectl", "dns"] and len(args) == 2:
            return R(dns_text)
        if args[:2] == ["resolvectl", "domain"] and len(args) == 2:
            return R(dom_text)
        if args[:3] == ["ip", "link", "show"]:
            return R("", 0)
        return R("", 0)

    return run


def call_main(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = edp.main(argv)
    return rc, buf.getvalue()


def main():
    # lowest metric wins
    routes = [
        {"dev": "wlan0", "gateway": "192.0.2.50.1", "metric": 600},
        {"dev": "enxwan0", "gateway": "192.0.2.1.1", "metric": 40},
    ]
    check("route_lowest_metric",
          edp.parse_default_route(routes) == ("enxwan0", "192.0.2.1.1"))
    check("route_skips_incomplete",
          edp.parse_default_route([{"dev": "x"}, {"gateway": "y"}]) is None)
    check("route_empty", edp.parse_default_route([]) is None)

    table = (
        "Global: [::1]:5354\n"
        "Link 2 (enp0s31f6):\n"
        "Link 882 (enxwan0): 192.0.2.1.1 1.1.1.1\n"
    )
    parsed = edp.parse_resolvectl_table(table)
    check("table_parses_servers",
          parsed["enxwan0"] == ["192.0.2.1.1", "1.1.1.1"])
    check("table_keeps_empty_link", parsed["enp0s31f6"] == [])
    check("table_ignores_global", "Global" not in parsed)

    check("servers_gateway_first",
          edp.desired_servers("192.0.2.1.1", {"dns": ["1.1.1.1"]})
          == ["192.0.2.1.1", "1.1.1.1"])
    check("servers_dedupe",
          edp.desired_servers("1.1.1.1", {"dns": ["1.1.1.1"]}) == ["1.1.1.1"])
    check("servers_no_gateway",
          edp.desired_servers("192.0.2.1.1",
                              {"dns": ["1.1.1.1"], "include_gateway": False})
          == ["1.1.1.1"])

    check("needs_apply_false",
          not edp.needs_apply(["192.0.2.1.1", "1.1.1.1"], ["~."],
                              ["192.0.2.1.1", "1.1.1.1"]))
    check("needs_apply_true_dns",
          edp.needs_apply([], ["~."], ["192.0.2.1.1"]))
    check("needs_apply_true_domain",
          edp.needs_apply(["1.1.1.1"], [], ["1.1.1.1"]))

    cmds = edp.build_commands("enx0", ["192.0.2.1.1", "1.1.1.1"])
    check("commands_shape",
          cmds[0] == ["resolvectl", "dns", "enx0", "192.0.2.1.1", "1.1.1.1"]
          and cmds[1][-1] == "~." and cmds[-1][-1] == "flush-caches")

    # A pin must not drop the link's search/routing domains (lan, Realtek,
    # ~corp). Only the wildcard is replaced.
    check("preserved_domains",
          edp.preserved_domains(["lan", "~.", "~corp", "lan"])
          == ["lan", "~corp"])
    cmds = edp.build_commands("enx0", ["1.1.1.1"], ["lan", "~corp"])
    check("commands_preserve_domains",
          cmds[1] == ["resolvectl", "domain", "enx0", "lan", "~corp", "~."])

    real_run = edp._run
    # no default route -> no-op
    edp._run = fake_run(routes=[])
    rc, out = call_main(["--json"])
    check("main_no_route", rc == 0 and "no default route" in out)

    # already pinned and resolving -> no commands, no change
    calls: list[list[str]] = []
    edp._run = fake_run(
        routes=[{"dev": "enx0", "gateway": "192.0.2.1.1", "metric": 40}],
        dns_text="Link 2 (enx0): 192.0.2.1.1 1.1.1.1\n",
        dom_text="Link 2 (enx0): ~.\n", probe_ok=True, calls=calls)
    rc, out = call_main(["--json"])
    check("main_healthy_noop",
          rc == 0 and "already resolving" in out
          and not any(c[:2] == ["resolvectl", "dns"] and len(c) > 2
                      for c in calls))

    # Repair-only: a working resolver is left alone even when its server list
    # differs from the pin (this is what protects DHCP/split-DNS nodes).
    calls = []
    edp._run = fake_run(
        routes=[{"dev": "enx0", "gateway": "192.0.2.50.1", "metric": 40}],
        dns_text="Link 2 (enx0): 192.0.2.50.1\n",
        dom_text="Link 2 (enx0): lan\n", probe_ok=True, calls=calls)
    rc, out = call_main(["--json"])
    check("main_healthy_noop_diff_dns",
          rc == 0 and "already resolving" in out
          and not any(c[:2] in (["resolvectl", "dns"], ["resolvectl", "domain"])
                      and len(c) > 2 for c in calls))

    # no DNS on the winning link -> pin it
    calls = []
    edp._run = fake_run(
        routes=[{"dev": "enxwan0", "gateway": "192.0.2.1.1", "metric": 40}],
        dns_text="Link 882 (enxwan0):\n", dom_text="", probe_ok=False,
        calls=calls)
    with tempfile.TemporaryDirectory() as d:
        cfg = Path(d) / "cfg.json"
        cfg.write_text(json.dumps({"state_file": str(Path(d) / "state")}))
        rc, out = call_main(["--json", "--config", str(cfg)])
    check("main_pins_winning_link",
          rc == 0 and ["resolvectl", "dns", "enxwan0",
                       "192.0.2.1.1", "1.1.1.1"] in calls)
    check("main_sets_domain",
          ["resolvectl", "domain", "enxwan0", "~."] in calls)
    check("main_flushes", ["resolvectl", "flush-caches"] in calls)

    # dry-run never mutates, but reports the plan
    calls = []
    edp._run = fake_run(
        routes=[{"dev": "enxwan0", "gateway": "192.0.2.1.1", "metric": 40}],
        dns_text="", dom_text="", probe_ok=False, calls=calls)
    with tempfile.TemporaryDirectory() as d:
        cfg = Path(d) / "cfg.json"
        cfg.write_text(json.dumps({"state_file": str(Path(d) / "state")}))
        rc, out = call_main(["--dry-run", "--json", "--config", str(cfg)])
    check("main_dry_run_no_write",
          rc == 0 and not any(c[:2] == ["resolvectl", "dns"] and len(c) > 2
                              for c in calls))

    edp._run = real_run
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()


def test_egress_dns_pin():
    """pytest entry point (the suite is also runnable as a script)."""
    main()
