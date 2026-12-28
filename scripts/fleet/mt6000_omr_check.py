#!/usr/bin/env python3
"""mt6000_omr_check.py — diagnose public-edge reachability from the MT6000.

Collects (read-only): OMR proxy/server/vpn state, route to the observability
host, and HTTPS probes to bond.orangesync.tech, orangesync.tech and a control
host (1.1.1.1). Flags the common failure class "control works, VPS /24 probes
time out" (VPS /24 or dashboard TLS blocked from the home WAN/OMR tunnel).

Usage:
  mt6000_omr_check.py --gateway root@192.0.2.50.1 [--json]
  mt6000_omr_check.py --offline-fixture fixture.txt [--json]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REMOTE_SCRIPT = r"""
echo __OMR__; (uci get openmptcprouter.omr.proxy; uci get openmptcprouter.omr.server; uci get openmptcprouter.omr.vpn) 2>/dev/null
echo __ROUTE__; ip route get 203.0.113.128.219 2>/dev/null | head -1
echo __WAN__; for w in wan3 wan4 wwan5; do ifstatus $w 2>/dev/null | grep -o '"up": [a-z]*' | head -1; done
for pair in "bond https://bond.orangesync.tech/api/dashboards/uid/hermes-fleet-health" \
            "apex https://orangesync.tech/" "control https://1.1.1.1/"; do
  name=${pair%% *}; url=${pair#* }
  code=$(curl -sS -m 6 -o /dev/null -w '%{http_code}' "$url" 2>/dev/null); [ -n "$code" ] || code=000
  echo "__PROBE__ $name $code"
done
echo __END__
"""


def parse_remote(text: str) -> dict:
    out = {"omr": {}, "route": "", "wan": [], "probes": {}}
    section = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line in ("__OMR__", "__ROUTE__", "__WAN__", "__END__"):
            section = line.strip("_").lower()
            continue
        if line.startswith("__PROBE__ "):
            parts = line.split()
            if len(parts) >= 3:
                out["probes"][parts[1]] = parts[2]
            continue
        if section == "omr" and line in ("up", "down"):
            keys = ["proxy", "server", "vpn"]
            if len(out["omr"]) < 3:
                out["omr"][keys[len(out["omr"])]] = line
        elif section == "route":
            out["route"] = line
        elif section == "wan":
            out["wan"].append(line)
    return out


def classify(state: dict) -> dict:
    probes = state.get("probes") or {}
    bond = probes.get("bond", "000")
    apex = probes.get("apex", "000")
    control = probes.get("control", "000")
    ok = lambda v: v not in ("000", "", None)
    control_ok, bond_ok, apex_ok = ok(control), ok(bond), ok(apex)
    if bond_ok and apex_ok:
        reason = "public_edge_ok"
    elif control_ok and not bond_ok and not apex_ok:
        reason = "vps_subnet_or_dashboard_tls_blocked"
    elif not control_ok:
        reason = "gateway_has_no_internet"
    else:
        reason = "partial_edge_failure"
    return {"ok": bool(bond_ok and apex_ok), "control_ok": control_ok,
            "bond_ok": bond_ok, "apex_ok": apex_ok, "reason": reason, "probes": probes}


def collect(runner, gateway: str, timeout: int = 45) -> dict:
    proc = runner(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", gateway, "sh -s"],
        input=REMOTE_SCRIPT, capture_output=True, text=True, timeout=timeout)
    state = parse_remote(proc.stdout or "")
    state["error"] = (proc.stderr or "").strip()[:300]
    state["gateway"] = gateway
    state.update(classify(state))
    return state


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gateway", default="root@192.0.2.50.1")
    ap.add_argument("--offline-fixture", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.offline_fixture:
        text = Path(args.offline_fixture).read_text(encoding="utf-8")
        state = parse_remote(text)
        state["gateway"] = "fixture"; state["error"] = ""
        state.update(classify(state))
    else:
        try:
            state = collect(subprocess.run, args.gateway)
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": str(exc)}) if args.json
                  else f"FAIL: {exc}", file=sys.stderr)
            return 1
    if args.json:
        print(json.dumps(state, indent=2, sort_keys=True))
    else:
        print(f"gateway={state['gateway']} ok={state['ok']} reason={state['reason']}")
        print(f"  omr={state['omr']} route={state['route']}")
        print(f"  probes={state['probes']}")
    return 0 if state["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
