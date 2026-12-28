#!/usr/bin/env python3
"""Read-only canary for the egress DNS pin.

The pin timer (`86-egress-dns-pin`) repairs the resolver after an uplink or
gateway change. This canary answers the other question: *is the pin actually
installed, running, and healthy right now?*

It never mutates DNS. It runs `egress_dns_pin.py --dry-run --json` and fails
when any of the following is true:

- `hermes-egress-dns.timer` is not active;
- the last `hermes-egress-dns.service` result is `failed`;
- the pin script reports an error;
- the probe host does not resolve;
- the pin reports an unapplied repair (`needs_apply` and not the repair-only
  `already resolving` no-op);
- a pin run changed the link but the post-change probe failed.

Exit 0 when healthy, 1 otherwise. The verdict is also written to the status
file (default `/run/hermes-egress-dns-canary.json`) for monitoring.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULTS = {
    "pin_script": "/usr/local/sbin/egress_dns_pin.py",
    "pin_config": "/etc/hermes/egress-dns.json",
    "probe_host": "api.deepseek.com",
    "status_file": "/run/hermes-egress-dns-canary.json",
    "timer_unit": "hermes-egress-dns.timer",
    "service_unit": "hermes-egress-dns.service",
}


def _run(args: list[str], timeout: int = 25) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return subprocess.CompletedProcess(args, 1, "", f"{type(exc).__name__}: {exc}")


def parse_pin(text: str) -> dict:
    """Parse the pin JSON; an empty/garbled payload is an empty dict."""
    try:
        data = json.loads(text or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def evaluate(
    pin: dict,
    *,
    timer_active: bool,
    service_result: str,
    probe_ok: bool,
) -> dict:
    """Pure health decision, kept separate so it is unit-testable."""
    reasons: list[str] = []
    if not timer_active:
        reasons.append("timer_inactive")
    if service_result == "failed":
        reasons.append("pin_service_failed")
    if pin.get("error"):
        reasons.append("pin_error")
    if not probe_ok:
        reasons.append("probe_unresolved")
    if pin.get("needs_apply") and str(pin.get("reason") or "") != "already resolving":
        reasons.append("pin_not_applied")
    if pin.get("changed") and not pin.get("probe_ok", True):
        reasons.append("pin_probe_failed")
    return {"ok": not reasons, "reasons": reasons}


def probe_host(host: str) -> bool:
    """True when the system resolver can answer for ``host``.

    Prefer `resolvectl query --cache=no` so a cached answer cannot hide a dead
    resolver; fall back to the plain query and then `getent`.
    """
    if not host:
        return True
    if shutil.which("resolvectl"):
        r = _run(["resolvectl", "query", "--cache=no", host], timeout=12)
        if r.returncode == 0 and (r.stdout or "").strip():
            return True
        stderr = (r.stderr or "").lower()
        if "cache" in stderr or "unknown option" in stderr or "invalid option" in stderr:
            r = _run(["resolvectl", "query", host], timeout=12)
            if r.returncode == 0 and (r.stdout or "").strip():
                return True
    if shutil.which("getent"):
        r = _run(["getent", "hosts", host], timeout=12)
        return r.returncode == 0 and bool((r.stdout or "").strip())
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pin-script", default=DEFAULTS["pin_script"])
    ap.add_argument("--pin-config", default=DEFAULTS["pin_config"])
    ap.add_argument("--probe-host", default=DEFAULTS["probe_host"])
    ap.add_argument("--status-file", default=DEFAULTS["status_file"])
    ap.add_argument("--timer-unit", default=DEFAULTS["timer_unit"])
    ap.add_argument("--service-unit", default=DEFAULTS["service_unit"])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-probe", action="store_true", help="skip the live DNS probe")
    args = ap.parse_args(argv)

    pin_result = _run(
        [sys.executable, args.pin_script, "--dry-run", "--json",
         "--config", args.pin_config]
    )
    pin = parse_pin(pin_result.stdout)

    timer = _run(["systemctl", "is-active", args.timer_unit]).stdout.strip()
    service = _run(
        ["systemctl", "show", "-p", "Result", "--value", args.service_unit]
    ).stdout.strip()
    probe_ok = True if args.no_probe else probe_host(args.probe_host)

    verdict = evaluate(
        pin,
        timer_active=(timer == "active"),
        service_result=service,
        probe_ok=probe_ok,
    )
    result = {
        "ok": verdict["ok"],
        "reasons": verdict["reasons"],
        "timer": timer or "unknown",
        "service_result": service or "unknown",
        "probe_host": args.probe_host,
        "probe_ok": probe_ok,
        "pin": pin,
    }
    if pin_result.returncode != 0 and not pin:
        result["ok"] = False
        result["reasons"].append("pin_script_failed")
        result["pin_stderr"] = (pin_result.stderr or "").strip()[:400]

    text = json.dumps(result, indent=1)
    try:
        Path(args.status_file).write_text(text + "\n")
    except OSError:
        pass
    if args.json:
        print(text)
    else:
        state = "ok" if result["ok"] else "FAIL"
        detail = ", ".join(result["reasons"]) or "all checks passed"
        print(f"[egress-dns-canary] {state}: {detail}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
