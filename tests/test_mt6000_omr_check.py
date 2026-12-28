"""Tests for the MT6000 OMR / public-edge diagnostic."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/mt6000_omr_check.py"
spec = importlib.util.spec_from_file_location("mt6000_omr_check", SCRIPT)
m = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(m)

FIXTURE = """__OMR__
up
up
up
__ROUTE__
203.0.113.128.219 via 10.255.220.1 dev tun0 src 10.255.220.11 uid 0
__WAN__
"up": true
"up": true
__PROBE__ bond 000
__PROBE__ apex 000
__PROBE__ control 200
__END__
"""


def test_parse_remote_and_classify_blocked_subnet():
    state = m.parse_remote(FIXTURE)
    assert state["omr"] == {"proxy": "up", "server": "up", "vpn": "up"}
    assert "dev tun0" in state["route"]
    assert state["probes"] == {"bond": "000", "apex": "000", "control": "200"}
    verdict = m.classify(state)
    assert verdict["ok"] is False
    assert verdict["reason"] == "vps_subnet_or_dashboard_tls_blocked"


def test_classify_ok_and_no_internet():
    ok = m.classify({"probes": {"bond": "200", "apex": "301", "control": "301"}})
    assert ok["ok"] is True and ok["reason"] == "public_edge_ok"
    noinet = m.classify({"probes": {"bond": "000", "apex": "000", "control": "000"}})
    assert noinet["reason"] == "gateway_has_no_internet"
    partial = m.classify({"probes": {"bond": "200", "apex": "000", "control": "200"}})
    assert partial["reason"] == "partial_edge_failure"


def test_cli_fixture_exit_codes(tmp_path):
    fx = tmp_path / "fx.txt"
    fx.write_text(FIXTURE)
    proc = subprocess.run([sys.executable, str(SCRIPT), "--offline-fixture", str(fx), "--json"],
                          text=True, capture_output=True)
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["reason"] == "vps_subnet_or_dashboard_tls_blocked"
    fx.write_text(FIXTURE.replace("__PROBE__ bond 000", "__PROBE__ bond 200")
                 .replace("__PROBE__ apex 000", "__PROBE__ apex 301"))
    proc = subprocess.run([sys.executable, str(SCRIPT), "--offline-fixture", str(fx), "--json"],
                          text=True, capture_output=True)
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["ok"] is True
    assert "uci get openmptcprouter.omr.proxy" in m.REMOTE_SCRIPT
