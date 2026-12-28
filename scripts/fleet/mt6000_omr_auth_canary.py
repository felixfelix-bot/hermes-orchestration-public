#!/usr/bin/env python3
"""Read-only canary for the MT6000 OMR Shadowsocks-2022 auth path.

The 2026-12-12 incident: the MT6000 client held a bare server PSK while the
VPS runs SIP022 multi-user, so the VPS reset every tunnelled flow. `omr.proxy`
reported `up` because the tracker probes reachability, not authentication.
TCP to the VPS connected; `curl` through the LAN still failed.

This canary checks the live router without printing any secret:

- the SS2022 password has exactly two parts (`serverPSK:userPSK`) and a
  plausible length;
- `openmptcprouter.vps.get_config` is `0` (no pending key pull);
- the local SOCKS listener returns an HTTP response (`200`/`301`/`302`);
- the router's egress is the expected OMR VPS address.

`--repair` performs the single authoritative pull (`get_config=1`,
`openmptcprouter-vps restart`, `shadowsocks-rust restart`) and re-checks. It
does not change SSH, firewall, or WAN configuration.

Run it from a host that can reach the router LAN (T14 via the operator, node-g,
or node-f over the serial/LAN path). The router key is never printed.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_HOST = "root@192.0.2.50.1"
DEFAULT_EXPECTED_EGRESS = "167.235.218.44"
DEFAULT_STATUS_FILE = "/tmp/hermes-mt6000-omr-auth-canary.json"

CHECK_SCRIPT = r"""
p="$(uci -q get shadowsocks-rust.sss0.password)"
printf 'password_len=%s\n' "${#p}"
printf 'password_parts=%s\n' "$(printf '%s' "$p" | awk -F: '{print NF}')"
printf 'get_config=%s\n' "$(uci -q get openmptcprouter.vps.get_config)"
printf 'socks=%s\n' "$(curl -sS -o /dev/null -m 8 -w '%{http_code}' --socks5-hostname 127.0.0.1:1111 http://1.1.1.1/ 2>/dev/null || echo 000)"
printf 'egress=%s\n' "$(curl -4 -sS -m 8 http://ifconfig.me 2>/dev/null || echo '')"
printf 'dns=%s\n' "$(nslookup www.google.com 127.0.0.1 2>/dev/null | sed -n 's/^Address: //p' | tail -1)"
"""

REPAIR_SCRIPT = r"""
uci set openmptcprouter.vps.get_config=1
uci commit openmptcprouter
/etc/init.d/openmptcprouter-vps restart >/dev/null 2>&1
sleep 20
/etc/init.d/shadowsocks-rust restart >/dev/null 2>&1
sleep 10
"""


def _run(args: list[str], timeout: int = 45) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return subprocess.CompletedProcess(args, 1, "", f"{type(exc).__name__}: {exc}")


def ssh_argv(host: str, remote: str, key: str | None = None) -> list[str]:
    args = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ServerAliveInterval=10",
        "-o", "ServerAliveCountMax=3",
    ]
    if key:
        args += ["-o", "IdentitiesOnly=yes", "-i", str(Path(key).expanduser())]
    args += [host, remote]
    return args


def parse_info(text: str) -> dict[str, str]:
    """Parse the line-oriented remote probe; unknown lines are ignored."""
    info: dict[str, str] = {}
    for line in (text or "").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            info[key] = value.strip()
    return info


def evaluate(info: dict[str, str], expected_egress: str = DEFAULT_EXPECTED_EGRESS) -> dict:
    """Pure decision function; no secrets are included in the result."""
    reasons: list[str] = []
    try:
        length = int(info.get("password_len", "0"))
    except ValueError:
        length = 0
    try:
        parts = int(info.get("password_parts", "0"))
    except ValueError:
        parts = 0

    if length < 40:
        reasons.append("password_too_short")
    if parts != 2:
        reasons.append("password_not_serverpsk_userpsk")
    if info.get("get_config", "0") != "0":
        reasons.append("get_config_pending")
    if info.get("socks", "000") not in {"200", "301", "302"}:
        reasons.append("socks_auth_failed")
    if expected_egress and info.get("egress", "") != expected_egress:
        reasons.append("egress_mismatch")
    dns = info.get("dns", "").strip()
    try:
        ipaddress.ip_address(dns)
    except ValueError:
        reasons.append("dns_failed")

    return {
        "ok": not reasons,
        "reasons": reasons,
        "observed": {
            "password_len": length,
            "password_parts": parts,
            "get_config": info.get("get_config", "0"),
            "socks": info.get("socks", "000"),
            "egress": info.get("egress", ""),
            "dns": info.get("dns", ""),
        },
    }


def verdict_for_probe(
    info: dict[str, str],
    error: str,
    expected_egress: str = DEFAULT_EXPECTED_EGRESS,
) -> dict:
    """Return the auth verdict, or a single ssh_failed reason on no probe.

    When the router is unreachable there is no key material to judge; do not
    report derived auth failures such as password_too_short/socks_auth_failed.
    """
    if error:
        return {
            "ok": False,
            "reasons": ["ssh_failed"],
            "observed": {},
            "hint": (
                "run from a host that can reach the MT6000 private LAN "
                "(node-g) or via the serial host (node-f)"
            ),
        }
    return evaluate(info, expected_egress)


def probe(host: str, key: str | None, timeout: int = 45) -> tuple[dict[str, str], str]:
    r = _run(ssh_argv(host, CHECK_SCRIPT, key), timeout=timeout)
    if r.returncode != 0:
        return {}, (r.stderr or r.stdout or "ssh failed").strip()[:400]
    return parse_info(r.stdout), ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default=os.environ.get("MT6000_HOST", DEFAULT_HOST))
    ap.add_argument("--key", default=os.environ.get("MT6000_SSH_KEY") or None)
    ap.add_argument("--expected-egress", default=DEFAULT_EXPECTED_EGRESS)
    ap.add_argument("--status-file", default=DEFAULT_STATUS_FILE)
    ap.add_argument("--repair", action="store_true",
                    help="pull the authoritative key from the VPS and restart the proxy")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    info, error = probe(args.host, args.key)
    result = verdict_for_probe(info, error, args.expected_egress)
    result.update({"host": args.host, "error": error})

    if not result["ok"] and args.repair and not error:
        rr = _run(ssh_argv(args.host, REPAIR_SCRIPT, args.key), timeout=90)
        if rr.returncode != 0:
            result["repair_error"] = (rr.stderr or rr.stdout or "repair failed").strip()[:400]
            result["ok"] = False
            result["reasons"].append("repair_failed")
        else:
            info, error = probe(args.host, args.key)
            result = verdict_for_probe(info, error, args.expected_egress)
            result.update({"host": args.host, "error": error, "repaired": True})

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
        print(f"[mt6000-omr-auth-canary] {state}: {detail}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
