#!/usr/bin/env python3
"""Tests for the router egress-degraded classifier (D-136)."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("zp", HERE / "zai_proxy.py")
zp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zp)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def write_state(path, obj):
    Path(path).write_text(json.dumps(obj))


def main():
    with tempfile.TemporaryDirectory() as d:
        st = Path(d) / "egress_state.json"
        zp._EGRESS_STATE_PATH = str(st)
        zp._EGRESS_ALERT_LOG = str(Path(d) / "degraded.log")

        check("missing_state_no_hint", zp._egress_health_hint() is None)

        write_state(st, {"ts": time.time(), "chosen": None, "interfaces": []})
        check("no_uplink_hint",
              "no healthy egress" in (zp._egress_health_hint() or ""))

        write_state(st, {"ts": time.time(), "chosen": "eth0",
                         "interfaces": [{"iface": "eth0", "ok_providers": 0,
                                         "median_tls_ms": float("inf")}]})
        check("no_providers_hint",
              "reached no providers" in (zp._egress_health_hint() or ""))

        write_state(st, {"ts": time.time(), "chosen": "eth0",
                         "interfaces": [{"iface": "eth0", "ok_providers": 0,
                                         "ip_ok": True,
                                         "median_tls_ms": float("inf")}]})
        check("dns_degraded_hint",
              "dns degraded" in (zp._egress_health_hint() or ""))

        write_state(st, {"ts": time.time(), "chosen": "eth0",
                         "interfaces": [{"iface": "eth0", "ok_providers": 2,
                                         "median_tls_ms": 5000.0}]})
        check("slow_hint", "slow" in (zp._egress_health_hint() or ""))

        write_state(st, {"ts": time.time(), "chosen": "eth0",
                         "interfaces": [{"iface": "eth0", "ok_providers": 3,
                                         "median_tls_ms": 120.0}]})
        check("healthy_no_hint", zp._egress_health_hint() is None)

        write_state(st, {"ts": time.time() - 3600, "chosen": "eth0",
                         "interfaces": [{"iface": "eth0", "ok_providers": 3,
                                         "median_tls_ms": 120.0}]})
        check("stale_hint", "stale" in (zp._egress_health_hint() or ""))

        zp._record_egress_degraded("deepseek-flash", "test reason")
        check("alert_logged",
              "test reason" in Path(zp._EGRESS_ALERT_LOG).read_text())
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
