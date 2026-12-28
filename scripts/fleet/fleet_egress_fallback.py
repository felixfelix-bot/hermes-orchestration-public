#!/usr/bin/env python3
"""fleet_egress_fallback.py — failure-triggered WiFi egress fallback.

The fleet's normal gateway can be up as a LAN switch while its WAN is dead.  In
that state every node still reaches its peers, but has no internet.  This
watchdog detects that condition and brings up a known working WiFi profile
(the operator's hotspot), makes it the preferred default route, and fixes DNS.
When a healthy non-fallback path returns it restores the primary.

Design constraints:

* Works on NetworkManager *and* netplan/systemd-networkd laptops.
* Does not depend on ``ping`` (some fleet nodes do not ship it).
* Never touches ``fips0``: FIPS stays the fleet transport.
* The PSK is **not** in the runtime config.  It lives only in the root-owned
  netplan/NM profile rendered by role 85.  This script only associates with an
  already-rendered profile.
* A single ``flock`` prevents overlapping timer/manual runs.
* All changes are reversible; state is kept in ``/var/lib``.

Usage:
  fleet_egress_fallback.py [--once] [--status] [--dry-run]
                           [--activate] [--deactivate] [--failback]
                           [--config PATH] [--json] [--verbose]
"""
from __future__ import annotations

import argparse
import fcntl
import fnmatch
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_CONFIG = "/etc/hermes/egress-fallback.json"
# Must match scripts/fleet/wifi_profiles_apply.py so the refreshed profile wins
# over a stale duplicate for the same SSID.
_WIFI_NS = uuid.UUID("6f2f0f0e-9c2b-4b2a-9c2b-6f2f0f0e9c2b")
DEFAULT_STATE = "/var/lib/hermes-egress-fallback/state.json"
DEFAULT_LOCK = "/run/hermes-egress-fallback.lock"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # Legacy single-SSID key; new configs use fallback_ssids.
    "ssid": "",
    "fallback_ssids": ["fleet-7a", "fleet", "Pixel_9040"],
    "metered_ssids": ["Pixel_9040"],
    "exclude_ssids": [
        "TollGate-*", "tg-*", "tollgate-*", "berlin.freifunk.net",
        "dweb.freifunk.net", "BER-Portal", "FOSDEM", "_Free_Wifi_Berlin",
        "Geekz.open",
    ],
    "require_dns": True,
    "metric": 50,
    "idle_metric": 600,
    "primary_metric": 600,
    "dns": ["9.9.9.9", "1.1.1.1"],
    "probe_ips": ["1.1.1.1", "9.9.9.9"],
    "probe_hosts": ["api.deepseek.com", "api.deepinfra.com"],
    "probe_port": 443,
    "probe_timeout_s": 5,
    "settle_s": 8,
    "dhcp_wait_s": 25,
    "fail_threshold": 2,
    "recover_threshold": 3,
    "failback_probe_interval_s": 0,
    "metered": True,
    "manage_dns": True,
    "exclude_prefixes": [
        "fips", "docker", "br-", "veth", "virbr", "loomtap", "vnet",
        "tun", "wt0", "lo", "p2p-", "dummy", "tailscale", "mvtest",
    ],
    "alert_cmd": "",
    "alert_cooldown_s": 3600,
}


def log(*parts: Any) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"[fleet-egress-fallback] {stamp}", *parts, file=sys.stderr, flush=True)


def run(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return subprocess.CompletedProcess(args, 1, "", str(exc))


def load_config(path: str) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        cfg.update(json.loads(Path(path).read_text()))
    except FileNotFoundError:
        log(f"config {path} missing; using defaults")
    except Exception as exc:  # noqa: BLE001
        log(f"config {path} unreadable ({exc}); using defaults")
    return cfg


def load_state(path: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(path: str, state: dict[str, Any]) -> None:
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        state["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        p.write_text(json.dumps(state, indent=1, sort_keys=True))
        os.chmod(p, 0o644)
    except OSError as exc:  # noqa: BLE001
        log(f"cannot write state {path}: {exc}")


def acquire_lock(path: str):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fh = open(p, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


def is_wifi_iface(name: str) -> bool:
    return name.startswith("wl")


def excluded(name: str, prefixes: list[str]) -> bool:
    return any(name == p or name.startswith(p) for p in prefixes)


def discover_interfaces(cfg: dict[str, Any]) -> list[str]:
    """Physical interfaces that are UP and carry a global IPv4 address."""
    r = run(["ip", "-j", "-4", "addr", "show"])
    out: list[str] = []
    try:
        for dev in json.loads(r.stdout or "[]"):
            name = dev.get("ifname", "")
            if not name or dev.get("operstate") != "UP":
                continue
            if excluded(name, cfg.get("exclude_prefixes") or []):
                continue
            if any(ai.get("family") == "inet" and ai.get("scope") == "global"
                   for ai in dev.get("addr_info", [])):
                out.append(name)
    except json.JSONDecodeError:
        pass
    return out


def default_routes() -> list[dict[str, Any]]:
    r = run(["ip", "-j", "route", "show", "default"], timeout=10)
    try:
        raw = json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return []
    routes = []
    for route in raw:
        if route.get("dst") not in (None, "default", "0.0.0.0/0"):
            continue
        routes.append({
            "dev": route.get("dev"),
            "gateway": route.get("gateway"),
            "metric": int(route.get("metric", 0)),
            "protocol": route.get("protocol"),
        })
    return routes


def parse_default_routes(raw: str) -> list[dict[str, Any]]:
    """Pure helper for tests: parse `ip -j route show default` JSON."""
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    out = []
    for route in data:
        if route.get("dst") not in (None, "default", "0.0.0.0/0"):
            continue
        out.append({
            "dev": route.get("dev"),
            "gateway": route.get("gateway"),
            "metric": int(route.get("metric", 0)),
            "protocol": route.get("protocol"),
        })
    return out


def pick_gateway(routes: list[dict[str, Any]], iface: str) -> str | None:
    candidates = [r for r in routes if r.get("dev") == iface and r.get("gateway")]
    if not candidates:
        return None
    return min(candidates, key=lambda r: r["metric"])["gateway"]


def route_metric(routes: list[dict[str, Any]], iface: str) -> int | None:
    metrics = [r["metric"] for r in routes if r.get("dev") == iface]
    return min(metrics) if metrics else None


def tcp_probe(iface: str, host: str, port: int, timeout: float) -> bool:
    """TCP connect to host:port bound to iface. Root needs CAP_NET_RAW for this."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        bind = getattr(socket, "SO_BINDTODEVICE", 25)
        sock.setsockopt(socket.SOL_SOCKET, bind, iface.encode() + b"\0")
        sock.settimeout(timeout)
        sock.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def resolve_host(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    seen = []
    for info in infos:
        ip = info[4][0]
        if ip not in seen:
            seen.append(ip)
    return seen


def probe_interface(iface: str, cfg: dict[str, Any]) -> dict[str, Any]:
    timeout = float(cfg.get("probe_timeout_s", 5))
    port = int(cfg.get("probe_port", 443))
    ip_ok = any(tcp_probe(iface, ip, port, timeout)
                for ip in (cfg.get("probe_ips") or []))
    dns_ok = True
    if cfg.get("require_dns", True):
        dns_ok = any(resolve_host(host) for host in (cfg.get("probe_hosts") or []))
    host_ok = False
    if ip_ok and dns_ok:
        for host in cfg.get("probe_hosts") or []:
            for ip in resolve_host(host):
                if tcp_probe(iface, ip, port, timeout):
                    host_ok = True
                    break
            if host_ok:
                break
    return {"iface": iface, "ip_ok": ip_ok, "dns_ok": dns_ok,
            "host_ok": host_ok,
            "ok": bool(ip_ok and dns_ok)}


def default_route_json() -> list[dict[str, Any]]:
    return default_routes()


# ─────────────────────────────────────────────────────────── network renderers
def nm_present() -> bool:
    return shutil.which("nmcli") is not None


def nm_manages(iface: str) -> bool:
    """True only when NetworkManager actually owns this interface."""
    if not nm_present():
        return False
    r = run(["nmcli", "-t", "-f", "DEVICE,STATE", "device"], timeout=10)
    if r.returncode != 0:
        return False
    for line in (r.stdout or "").splitlines():
        parts = line.split(":")
        if len(parts) >= 2 and parts[0] == iface and parts[1] != "unmanaged":
            return True
    return False


def wpa_present(iface: str) -> bool:
    return shutil.which("wpa_cli") is not None and bool(iface)


def nm_connections() -> list[dict[str, str]]:
    r = run(["nmcli", "-t", "-f", "NAME,TYPE,UUID", "connection", "show"])
    out = []
    for line in (r.stdout or "").splitlines():
        parts = line.split(":")
        if len(parts) < 3 or parts[1] != "802-11-wireless":
            continue
        name, uuid = parts[0], parts[2]
        ssid = run(["nmcli", "-g", "802-11-wireless.ssid",
                    "connection", "show", uuid]).stdout.strip()
        iface = run(["nmcli", "-g", "connection.interface-name",
                     "connection", "show", uuid]).stdout.strip()
        key_mgmt = run(["nmcli", "-g", "802-11-wireless-security.key-mgmt",
                        "connection", "show", uuid]).stdout.strip()
        out.append({"name": name, "uuid": uuid, "ssid": ssid,
                    "interface": iface, "key_mgmt": key_mgmt})
    return out


def nm_active_connection(iface: str) -> str | None:
    r = run(["nmcli", "-t", "-f", "NAME,DEVICE,TYPE,STATE",
             "connection", "show", "--active"])
    for line in (r.stdout or "").splitlines():
        parts = line.split(":")
        if len(parts) >= 4 and parts[1] == iface and parts[2] == "802-11-wireless":
            return parts[0]
    return None


def wifi_uuid(ssid: str, key_mgmt: str = "psk") -> str:
    return str(uuid.uuid5(_WIFI_NS, f"hermes-wifi:{ssid}:{key_mgmt}"))


def nm_connection_for_ssid(ssid: str, iface: str | None = None) -> str | None:
    matches = [c for c in nm_connections() if c["ssid"] == ssid]
    if iface:
        bound = [c for c in matches if c.get("interface") == iface]
        if bound:
            matches = bound
    if not matches:
        return None
    # Prefer the deterministic profile, then SAE, then the first match.
    for key_mgmt in ("sae", "psk"):
        preferred = wifi_uuid(ssid, key_mgmt)
        for conn in matches:
            if conn.get("uuid") == preferred:
                return conn["name"]
    return matches[0]["name"]


def parse_wpa_status(raw: str) -> dict[str, str]:
    out = {}
    for line in (raw or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def wpa_status(iface: str) -> dict[str, str]:
    if not wpa_present(iface):
        return {}
    return parse_wpa_status(run(["wpa_cli", "-i", iface, "status"],
                                timeout=15).stdout or "")


def active_ssid(iface: str) -> str | None:
    if nm_manages(iface):
        conn = nm_active_connection(iface)
        if conn:
            for c in nm_connections():
                if c["name"] == conn:
                    return c["ssid"] or None
    else:
        st = wpa_status(iface)
        if st.get("wpa_state") == "COMPLETED" and st.get("ssid"):
            return st["ssid"]
    r = run(["iw", "dev", iface, "link"], timeout=10)
    for line in (r.stdout or "").splitlines():
        if line.strip().startswith("SSID:"):
            value = line.split(":", 1)[1].strip()
            return value or None
    return None


def parse_nm_wifi_list(raw: str) -> list[str]:
    """Pure helper for tests: `nmcli -t -f SSID,SIGNAL device wifi list`."""
    out = []
    for line in (raw or "").splitlines():
        ssid, _, signal = line.rpartition(":")
        if not ssid:
            continue
        try:
            int(signal)
        except ValueError:
            continue
        if ssid not in out:
            out.append(ssid)
    return out


def parse_nm_wifi_signals(raw: str) -> dict[str, int]:
    """Pure helper: `nmcli -t -f SSID,SIGNAL device wifi list` -> best signal."""
    out: dict[str, int] = {}
    for line in (raw or "").splitlines():
        ssid, _, signal = line.rpartition(":")
        if not ssid:
            continue
        try:
            value = int(signal)
        except ValueError:
            continue
        if ssid not in out or value > out[ssid]:
            out[ssid] = value
    return out


def parse_iw_scan_signals(raw: str) -> dict[str, int]:
    """Pure helper: `iw dev <if> scan` -> best dBm signal per SSID."""
    out: dict[str, int] = {}
    ssid = ""
    sig: int | None = None

    def flush() -> None:
        nonlocal ssid, sig
        if ssid and sig is not None:
            if ssid not in out or sig > out[ssid]:
                out[ssid] = sig
        ssid = ""
        sig = None

    for line in (raw or "").splitlines():
        text = line.strip()
        if text.startswith("BSS "):
            flush()
        elif text.startswith("signal:"):
            try:
                sig = int(round(float(text.split(":", 1)[1].strip().split()[0])))
            except (ValueError, IndexError):
                sig = None
        elif text.startswith("SSID:"):
            ssid = text.split(":", 1)[1].strip()
    flush()
    return out


def parse_wpa_scan_signals(raw: str) -> dict[str, int]:
    """Pure helper: `wpa_cli scan_results` -> best dBm signal per SSID."""
    out: dict[str, int] = {}
    for line in (raw or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 5 or not parts[4]:
            continue
        try:
            value = int(float(parts[2]))
        except ValueError:
            continue
        ssid = parts[4]
        if ssid not in out or value > out[ssid]:
            out[ssid] = value
    return out


def parse_iw_scan(raw: str) -> list[str]:
    out = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if line.startswith("SSID:"):
            ssid = line.split(":", 1)[1].strip()
            if ssid and ssid not in out:
                out.append(ssid)
    return out


def parse_wpa_networks(raw: str) -> list[dict[str, str]]:
    """Pure helper for tests: `wpa_cli list_networks` output."""
    out = []
    for line in (raw or "").splitlines():
        if not line or line.startswith("network id"):
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        out.append({"id": parts[0], "ssid": parts[1]})
    return out


def scan_ssids(iface: str) -> list[str]:
    if nm_manages(iface):
        r = run(["nmcli", "-t", "-f", "SSID,SIGNAL", "device", "wifi", "list",
                 "ifname", iface, "--rescan", "yes"], timeout=30)
        found = parse_nm_wifi_list(r.stdout or "")
        if found:
            return found
    if shutil.which("iw"):
        r = run(["iw", "dev", iface, "scan"], timeout=30)
        found = parse_iw_scan(r.stdout or "")
        if found:
            return found
    if wpa_present(iface):
        run(["wpa_cli", "-i", iface, "scan"], timeout=15)
        time.sleep(2)
        r = run(["wpa_cli", "-i", iface, "scan_results"], timeout=15)
        found = []
        for line in (r.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 5 and parts[4] and parts[4] not in found:
                found.append(parts[4])
        return found
    return []


def scan_ssid_signals(iface: str) -> dict[str, int]:
    """Visible SSID -> quality signal, used to rank fallback candidates."""
    if nm_manages(iface):
        r = run(["nmcli", "-t", "-f", "SSID,SIGNAL", "device", "wifi", "list",
                 "ifname", iface, "--rescan", "yes"], timeout=30)
        found = parse_nm_wifi_signals(r.stdout or "")
        if found:
            return found
    if shutil.which("iw"):
        r = run(["iw", "dev", iface, "scan"], timeout=30)
        found = parse_iw_scan_signals(r.stdout or "")
        if found:
            return found
    if wpa_present(iface):
        run(["wpa_cli", "-i", iface, "scan"], timeout=15)
        time.sleep(2)
        r = run(["wpa_cli", "-i", iface, "scan_results"], timeout=15)
        return parse_wpa_scan_signals(r.stdout or "")
    return {}


def wpa_networks(iface: str) -> list[dict[str, str]]:
    r = run(["wpa_cli", "-i", iface, "list_networks"], timeout=15)
    return parse_wpa_networks(r.stdout or "")


def wait_for_ipv4(iface: str, timeout_s: int) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r = run(["ip", "-j", "-4", "addr", "show", "dev", iface], timeout=10)
        try:
            for dev in json.loads(r.stdout or "[]"):
                if any(ai.get("family") == "inet" and ai.get("scope") == "global"
                       for ai in dev.get("addr_info", [])):
                    return True
        except json.JSONDecodeError:
            pass
        time.sleep(1)
    return False


def wait_for_wpa(iface: str, ssid: str, timeout_s: int) -> bool:
    """Wait until wpa_supplicant reports COMPLETED for the expected SSID."""
    deadline = time.time() + timeout_s
    last = ""
    while time.time() < deadline:
        st = wpa_status(iface)
        last = st.get("wpa_state", "")
        if last == "COMPLETED" and st.get("ssid") == ssid:
            return True
        time.sleep(1)
    log(f"wpa_supplicant did not complete {ssid!r} on {iface} (state={last})")
    return False


def parse_dhcp_gateway(raw: str, iface: str) -> str | None:
    """Find the on-link DHCP router address that networkd installed."""
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return None
    for route in data:
        if (route.get("dev") == iface
                and route.get("protocol") == "dhcp"
                and route.get("scope") == "link"
                and not route.get("gateway")
                and route.get("dst") not in (None, "default", "0.0.0.0/0")):
            return str(route["dst"]).split("/", 1)[0]
    return None


def dhcp_gateway(iface: str) -> str | None:
    r = run(["ip", "-j", "route", "show", "dev", iface], timeout=10)
    return parse_dhcp_gateway(r.stdout or "", iface)


def wait_for_route(iface: str, timeout_s: int) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if pick_gateway(default_routes(), iface):
            return True
        time.sleep(1)
    return False


def set_dns(iface: str, cfg: dict[str, Any], dry_run: bool = False) -> None:
    if not cfg.get("manage_dns", True) or not shutil.which("resolvectl"):
        return
    servers = [str(x) for x in (cfg.get("dns") or [])]
    if not servers:
        return
    if dry_run:
        log(f"would set DNS on {iface}: {servers}")
        return
    run(["resolvectl", "dns", iface, *servers], timeout=15)
    # Make this link the default DNS route while the primary is dead.
    run(["resolvectl", "domain", iface, "~."], timeout=15)
    run(["resolvectl", "default-route", iface, "yes"], timeout=15)
    run(["resolvectl", "flush-caches"], timeout=15)


def revert_dns(iface: str, cfg: dict[str, Any], dry_run: bool = False) -> None:
    if not cfg.get("manage_dns", True) or not shutil.which("resolvectl"):
        return
    if dry_run:
        log(f"would revert DNS on {iface}")
        return
    run(["resolvectl", "revert", iface], timeout=15)
    run(["resolvectl", "flush-caches"], timeout=15)


def saved_routes_for_others(iface: str, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    saved = []
    for route in default_routes():
        if route.get("dev") == iface or not route.get("gateway"):
            continue
        saved.append({"dev": route["dev"], "gateway": route["gateway"],
                      "metric": route.get("metric", 0)})
    return saved


def raise_other_defaults(iface: str, cfg: dict[str, Any], dry_run: bool) -> None:
    """Raise non-fallback defaults so the fallback route wins."""
    metric = int(cfg.get("primary_metric", 600))
    for route in default_routes():
        if route.get("dev") == iface or not route.get("gateway"):
            continue
        argv = ["ip", "route", "replace", "default", "via", route["gateway"],
                "dev", route["dev"], "metric", str(metric)]
        if dry_run:
            log("would run:", " ".join(argv))
        else:
            run(argv, timeout=15)


def restore_defaults(saved: list[dict[str, Any]], dry_run: bool) -> None:
    for route in saved:
        if not route.get("gateway") or not route.get("dev"):
            continue
        argv = ["ip", "route", "replace", "default", "via", route["gateway"],
                "dev", route["dev"], "metric", str(route.get("metric", 0))]
        if dry_run:
            log("would restore:", " ".join(argv))
        else:
            run(argv, timeout=15)


def configured_ssids(iface: str) -> list[str]:
    """SSIDs that have a local profile (NM or wpa_supplicant)."""
    if nm_manages(iface):
        return [c["ssid"] for c in nm_connections() if c.get("ssid")]
    return [n["ssid"] for n in wpa_networks(iface) if n.get("ssid")]


def ssid_excluded(ssid: str, cfg: dict[str, Any]) -> bool:
    return any(fnmatch.fnmatch(ssid, pat)
               for pat in (cfg.get("exclude_ssids") or []))


def candidate_ssids(iface: str, cfg: dict[str, Any],
                    signals: dict[str, int] | None = None) -> list[str]:
    """Configured profiles ∩ visible SSIDs ∩ allowlist, ranked by signal quality.

    The allowlist is membership; among visible allowed candidates the strongest
    signal wins, with the configured order as tie-break. Missing signal values
    are ranked last.
    """
    configured = configured_ssids(iface)
    visible = set(scan_ssids(iface))
    allow = cfg.get("fallback_ssids") or []
    ordered: list[str] = []
    if allow:
        for pat in allow:
            for ssid in configured:
                if (ssid == pat or fnmatch.fnmatch(ssid, pat)) and ssid not in ordered:
                    ordered.append(ssid)
    else:
        ordered = list(configured)
    result = [s for s in ordered if s in visible and not ssid_excluded(s, cfg)]
    signals = signals or {}
    if any(s in signals for s in result):
        position = {s: i for i, s in enumerate(ordered)}
        result.sort(key=lambda s: (-int(signals.get(s, -99999)),
                                   position.get(s, 99999)))
    return result


def idle_nm_profile(iface: str, ssid: str, cfg: dict[str, Any]) -> None:
    conn = nm_connection_for_ssid(ssid, iface)
    if not conn:
        return
    run(["nmcli", "connection", "modify", conn, "ipv4.route-metric",
         str(int(cfg.get("idle_metric", 600)))], timeout=20)
    run(["nmcli", "device", "reapply", iface], timeout=30)


def associate_nm(iface: str, cfg: dict[str, Any], state: dict[str, Any],
                 dry_run: bool, ssid: str) -> tuple[bool, str]:
    conn = nm_connection_for_ssid(ssid, iface)
    if not conn:
        return False, f"no NetworkManager profile for SSID {ssid!r}"
    old = nm_active_connection(iface)
    if dry_run:
        return True, f"would activate NM profile {conn!r} on {iface} (old={old!r})"
    if old != conn:
        if old and not state.get("pinned_nm"):
            run(["nmcli", "connection", "modify", old,
                 "connection.autoconnect", "no"], timeout=20)
            state["pinned_nm"] = old
        r = run(["nmcli", "connection", "up", conn, "ifname", iface], timeout=60)
        if r.returncode != 0:
            return False, f"nmcli up {conn!r} failed: {(r.stderr or r.stdout).strip()[:200]}"
        time.sleep(int(cfg.get("settle_s", 8)))
    if not wait_for_ipv4(iface, int(cfg.get("dhcp_wait_s", 25))):
        return False, f"no IPv4 lease on {iface} after activating {ssid!r}"
    return True, f"associated NM profile {conn!r}"


def associate_networkd(iface: str, cfg: dict[str, Any], state: dict[str, Any],
                       dry_run: bool, ssid: str) -> tuple[bool, str]:
    if not dry_run:
        # netplan generate updates the generated wpa_supplicant config; reload it
        # so the newly rendered SSIDs are selectable without `netplan apply`.
        run(["wpa_cli", "-i", iface, "reconfigure"], timeout=15)
        time.sleep(2)
    networks = wpa_networks(iface)
    target = next((n for n in networks if n["ssid"] == ssid), None)
    if not target:
        return False, (f"SSID {ssid!r} is not in wpa_supplicant's "
                       f"netplan-generated list on {iface}")

    st = wpa_status(iface)
    old_ssid = st.get("ssid") or active_ssid(iface)
    if old_ssid and old_ssid != ssid and not state.get("old_ssid"):
        state["old_ssid"] = old_ssid
        state["old_network_id"] = next(
            (n["id"] for n in networks if n["ssid"] == old_ssid), None)
    if dry_run:
        return True, f"would select wpa network {target['id']} ({ssid!r}) on {iface}"

    run(["wpa_cli", "-i", iface, "enable_network", target["id"]], timeout=15)
    r = run(["wpa_cli", "-i", iface, "select_network", target["id"]], timeout=15)
    if r.returncode != 0:
        return False, f"wpa_cli select_network failed: {(r.stderr or r.stdout).strip()[:200]}"

    # Do not trust an old lease from the previous AP: wait for association, then
    # drop the stale address/routes and force networkd to run DHCP again.
    if not wait_for_wpa(iface, ssid, int(cfg.get("wpa_wait_s", 25))):
        return False, f"wpa_supplicant failed to associate with {ssid!r} on {iface}"
    run(["ip", "addr", "flush", "dev", iface, "scope", "global"], timeout=10)
    run(["ip", "route", "flush", "dev", iface], timeout=10)
    run(["networkctl", "reconfigure", iface], timeout=30)
    run(["networkctl", "renew", iface], timeout=20)
    if not wait_for_ipv4(iface, int(cfg.get("dhcp_wait_s", 25))):
        # Fallback for hosts without networkctl renew support.
        if shutil.which("dhclient"):
            run(["dhclient", "-1", iface], timeout=int(cfg.get("dhcp_wait_s", 25)) + 5)
        run(["networkctl", "reconfigure", iface], timeout=30)
        if not wait_for_ipv4(iface, int(cfg.get("dhcp_wait_s", 25))):
            return False, f"no IPv4 lease on {iface} after selecting {ssid!r}"
    if not wait_for_route(iface, int(cfg.get("route_wait_s", 15))):
        # Safety net for images where dhcp4-overrides.use-routes is still false:
        # install the default via the on-link DHCP router address.
        gw = dhcp_gateway(iface)
        if gw:
            run(["ip", "route", "replace", "default", "via", gw, "dev", iface,
                 "metric", str(int(cfg.get("metric", 50)))], timeout=15)
        if not wait_for_route(iface, int(cfg.get("route_wait_s", 15))):
            return False, f"no default gateway on {iface} after selecting {ssid!r}"
    return True, f"selected wpa network {ssid!r}"


def prepare_wifi(iface: str, dry_run: bool = False) -> None:
    """Radio/link up before scanning or associating."""
    if dry_run:
        log(f"would ensure WiFi radio/link is up on {iface}")
        return
    if nm_manages(iface):
        run(["nmcli", "radio", "wifi", "on"], timeout=15)
        return
    if shutil.which("rfkill"):
        run(["rfkill", "unblock", "wifi"], timeout=10)
    run(["ip", "link", "set", iface, "up"], timeout=10)
    time.sleep(2)


def activate(iface: str, cfg: dict[str, Any], state: dict[str, Any],
             dry_run: bool = False) -> tuple[bool, str]:
    prepare_wifi(iface, dry_run)
    candidates = candidate_ssids(iface, cfg, scan_ssid_signals(iface))
    if not candidates:
        configured = configured_ssids(iface)
        visible = scan_ssids(iface)
        return False, (f"no visible configured fallback candidate on {iface} "
                       f"(configured={configured}, visible={len(visible)})")
    if dry_run:
        return True, f"would try fallback candidates on {iface}: {candidates}"

    state["saved_routes"] = saved_routes_for_others(iface, cfg)
    last_error = "no candidate passed the internet/DNS probe"
    for ssid in candidates:
        if nm_manages(iface):
            ok, detail = associate_nm(iface, cfg, state, dry_run, ssid)
        elif wpa_present(iface):
            ok, detail = associate_networkd(iface, cfg, state, dry_run, ssid)
        else:
            return False, f"neither NetworkManager nor wpa_cli manages {iface}"
        if not ok:
            log(f"candidate {ssid!r} failed: {detail}")
            last_error = detail
            continue

        gateway = pick_gateway(default_routes(), iface)
        if not gateway:
            log(f"candidate {ssid!r} has no default gateway; trying next")
            last_error = f"no default gateway learned on {iface} for {ssid!r}"
            continue

        raise_other_defaults(iface, cfg, False)
        run(["ip", "route", "replace", "default", "via", gateway,
             "dev", iface, "metric", str(int(cfg.get("metric", 50)))], timeout=15)
        set_dns(iface, cfg, False)
        time.sleep(1)
        probe = probe_interface(iface, cfg)
        if probe["ok"]:
            if nm_manages(iface):
                conn = nm_connection_for_ssid(ssid, iface)
                if conn:
                    run(["nmcli", "connection", "modify", conn,
                         "ipv4.route-metric", str(int(cfg.get("metric", 50)))],
                        timeout=20)
                    run(["nmcli", "device", "reapply", iface], timeout=30)
            state.update({"active": True, "fallback_iface": iface,
                          "fallback_ssid": ssid, "fallback_gateway": gateway,
                          "fail_count": 0, "recover_count": 0})
            return True, f"fallback active on {ssid!r} ({detail})"

        log(f"candidate {ssid!r} associated but probe failed "
            f"(ip={probe['ip_ok']} dns={probe['dns_ok']}); trying next")
        last_error = f"{ssid!r} associated but has no internet/DNS"
        revert_dns(iface, cfg, False)
        if nm_manages(iface):
            idle_nm_profile(iface, ssid, cfg)

    restore_defaults(state.get("saved_routes", []), False)
    revert_dns(iface, cfg, False)
    state.update({"active": False, "fallback_ssid": None, "saved_routes": []})
    return False, last_error


def deactivate(iface: str, cfg: dict[str, Any], state: dict[str, Any],
               dry_run: bool = False, failback: bool = False) -> str:
    detail = "fallback already inactive"
    ssid = state.get("fallback_ssid") or cfg.get("ssid") or ""
    if not state.get("active"):
        revert_dns(iface, cfg, dry_run)
        if ssid and nm_manages(iface) and not dry_run:
            idle_nm_profile(iface, ssid, cfg)
        return detail
    revert_dns(iface, cfg, dry_run)
    restore_defaults(state.get("saved_routes", []), dry_run)
    if not dry_run:
        routes = default_routes()
        gateway = pick_gateway(routes, iface)
        if gateway:
            run(["ip", "route", "replace", "default", "via", gateway,
                 "dev", iface, "metric", str(int(cfg.get("idle_metric", 600)))],
                timeout=15)
    pinned = state.get("pinned_nm")
    if pinned and nm_manages(iface) and not dry_run:
        run(["nmcli", "connection", "modify", pinned,
             "connection.autoconnect", "yes"], timeout=20)
    if ssid and nm_manages(iface) and not dry_run:
        idle_nm_profile(iface, ssid, cfg)
    old_id = state.get("old_network_id")
    old_ssid = state.get("old_ssid")
    if failback and old_id and wpa_present(iface) and not dry_run:
        run(["wpa_cli", "-i", iface, "enable_network", old_id], timeout=15)
        run(["wpa_cli", "-i", iface, "select_network", old_id], timeout=15)
        run(["networkctl", "reconfigure", iface], timeout=30)
        detail = f"failed back to {old_ssid!r}"
    elif failback and pinned and nm_manages(iface) and not dry_run:
        run(["nmcli", "connection", "up", pinned, "ifname", iface], timeout=60)
        detail = f"failed back to {pinned!r}"
    else:
        detail = "restored primary route/DNS; fallback link left idle"
    if not dry_run:
        state.update({"active": False, "saved_routes": [], "pinned_nm": None,
                      "old_ssid": None, "old_network_id": None,
                      "fail_count": 0, "recover_count": 0})
    return detail


def decide(state: dict[str, Any], healthy_non_fallback: bool,
           fallback_healthy: bool, cfg: dict[str, Any]) -> tuple[str, int, int]:
    """Pure decision function: (action, fail_count, recover_count)."""
    fail = int(state.get("fail_count", 0))
    recover = int(state.get("recover_count", 0))
    if state.get("active"):
        if healthy_non_fallback:
            recover += 1
            if recover >= int(cfg.get("recover_threshold", 3)):
                return "deactivate", fail, recover
        elif not fallback_healthy:
            return "reassociate", fail, recover
        else:
            recover = 0
        return "keep", fail, recover
    if healthy_non_fallback:
        return "noop", 0, 0
    fail += 1
    if fail >= int(cfg.get("fail_threshold", 2)):
        return "activate", fail, recover
    return "wait", fail, recover


def emit_alert(cfg: dict[str, Any], state: dict[str, Any], text: str) -> None:
    log("ALERT:", text)
    cmd = (cfg.get("alert_cmd") or "").strip()
    if not cmd:
        return
    now = time.time()
    if now - float(state.get("last_alert_ts", 0)) < float(cfg.get("alert_cooldown_s", 3600)):
        return
    try:
        subprocess.run([*shlex.split(cmd), text], timeout=30, check=False)
        state["last_alert_ts"] = now
    except Exception as exc:  # noqa: BLE001
        log(f"alert_cmd failed: {exc}")


def safe_config(cfg: dict[str, Any]) -> dict[str, Any]:
    keys = ("enabled", "ssid", "fallback_ssids", "metered_ssids",
            "exclude_ssids", "require_dns", "metric", "idle_metric",
            "primary_metric", "dns", "probe_ips", "probe_hosts",
            "probe_timeout_s", "fail_threshold", "recover_threshold",
            "metered", "manage_dns")
    return {k: cfg.get(k) for k in keys}


def status_payload(cfg: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    ifaces = discover_interfaces(cfg)
    routes = default_routes()
    probes = [probe_interface(i, cfg) for i in ifaces]
    wifi = next((i for i in ifaces if is_wifi_iface(i)), None)
    if not wifi:
        # The WiFi radio may be down and therefore absent from `ip -4 addr`.
        r = run(["ip", "-br", "link"], timeout=10)
        wifi = next((line.split()[0] for line in (r.stdout or "").splitlines()
                     if line.split() and is_wifi_iface(line.split()[0])), None)
    healthy = [p["iface"] for p in probes if p["ok"]]
    return {
        "config": safe_config(cfg),
        "wifi_interface": wifi,
        "wifi_ssid": active_ssid(wifi) if wifi else None,
        "configured_ssids": configured_ssids(wifi) if wifi else [],
        "visible_ssids": scan_ssids(wifi) if wifi else [],
        "candidates": candidate_ssids(wifi, cfg, scan_ssid_signals(wifi)) if wifi else [],
        "fallback_active": bool(state.get("active")),
        "fallback_ssid": state.get("fallback_ssid"),
        "interfaces": ifaces,
        "probes": probes,
        "healthy": healthy,
        "default_routes": routes,
        "state": state,
    }


def run_once(cfg: dict[str, Any], state_path: str, dry_run: bool,
             force: str | None = None) -> int:
    state = load_state(state_path)
    payload = status_payload(cfg, state)
    wifi = payload["wifi_interface"]
    if not wifi:
        log("no WiFi interface on this host; nothing to do")
        return 0
    if force == "deactivate":
        detail = deactivate(wifi, cfg, state, dry_run, failback=False)
        if not dry_run:
            save_state(state_path, state)
        log(detail)
        return 0
    if force == "failback":
        detail = deactivate(wifi, cfg, state, dry_run, failback=True)
        if not dry_run:
            save_state(state_path, state)
        log(detail)
        return 0
    if force == "activate":
        ok, detail = activate(wifi, cfg, state, dry_run)
        if ok:
            if not dry_run:
                emit_alert(cfg, state,
                           f"egress fallback active on {wifi} "
                           f"({state.get('fallback_ssid') or 'unknown'})")
                save_state(state_path, state)
            log(detail)
            return 0
        if not dry_run:
            save_state(state_path, state)
        log(detail)
        return 1

    healthy_non_fallback = any(i != wifi for i in payload["healthy"])
    fallback_healthy = wifi in payload["healthy"]
    action, fail, recover = decide(state, healthy_non_fallback,
                                   fallback_healthy, cfg)
    state["fail_count"], state["recover_count"] = fail, recover

    if action in ("activate", "reassociate"):
        ok, detail = activate(wifi, cfg, state, dry_run)
        if ok:
            if not dry_run:
                emit_alert(cfg, state,
                           f"egress fallback active on {wifi} "
                           f"({state.get('fallback_ssid') or 'unknown'})")
            log(detail)
        else:
            if not dry_run:
                emit_alert(cfg, state,
                           f"egress fallback FAILED on {wifi}: {detail}")
            log(detail)
            if not dry_run:
                save_state(state_path, state)
            return 1
    elif action == "deactivate":
        detail = deactivate(wifi, cfg, state, dry_run)
        if not dry_run:
            emit_alert(cfg, state, f"primary egress restored; {detail}")
        log(detail)
    else:
        log(f"action={action} healthy={payload['healthy']} "
            f"wifi={wifi} fail={fail} recover={recover}")

    if not dry_run:
        save_state(state_path, state)
    if dry_run:
        print(json.dumps({**payload, "action": action}, indent=1, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--lock", default=DEFAULT_LOCK)
    ap.add_argument("--once", action="store_true", help="one watchdog tick (default)")
    ap.add_argument("--status", action="store_true", help="print status JSON")
    ap.add_argument("--dry-run", action="store_true", help="plan, do not change")
    ap.add_argument("--activate", action="store_true", help="force activation now")
    ap.add_argument("--deactivate", action="store_true", help="restore primary now")
    ap.add_argument("--failback", action="store_true",
                    help="restore primary and switch the radio back")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    state = load_state(args.state)

    if args.status:
        print(json.dumps(status_payload(cfg, state), indent=1, sort_keys=True))
        return 0

    lock = acquire_lock(args.lock)
    if lock is None:
        log("another run holds the lock; exiting")
        return 0
    try:
        force = None
        if args.activate:
            force = "activate"
        elif args.deactivate:
            force = "deactivate"
        elif args.failback:
            force = "failback"
        return run_once(cfg, args.state, args.dry_run, force=force)
    finally:
        try:
            lock.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
