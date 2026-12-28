#!/usr/bin/env python3
"""wifi_profiles_apply.py — render shared WiFi profiles, idempotently.

Reads ``{"profiles": [...]}`` (or a bare array) on **stdin** and writes the
secured profile set to netplan, with a DETERMINISTIC uuid/merge so repeated
converges are idempotent. Passwords come from the in-memory stdin payload
(delivered from OpenBao by fleet_secret.py) and land only in the root-owned
netplan file — never the repo, a temp file, or a log.

Two renderers, because the fleet's laptops do not all run NetworkManager:

* ``--renderer nm`` (default) — one file per profile at
  ``<netplan-dir>/90-NM-<uuid5>.yaml`` with ``renderer: NetworkManager`` and a
  ``networkmanager.passthrough`` autoconnect priority. This is node-a's shape.

* ``--renderer networkd`` — merge the profiles into the ``access-points`` map of
  the existing ``network.wifis.<dev>`` interface in the host's netplan (the
  subiquity/cloud-init layout the node-e/node-g/node-f laptops use). Existing APs are
  preserved; existing SSIDs are left alone unless ``--update-existing`` is given
  (role 85 uses it to refresh a rotated fallback PSK).

``--reload`` runs the safe ``netplan generate`` (and, for the nm renderer,
``nmcli connection reload``). It never runs ``netplan apply`` unless ``--apply``
is passed explicitly, because applying can bounce the live link (and an SSH
session) — especially on the networkd laptops.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import yaml

# Fixed namespace so the same SSID+key-mgmt yields the same connection uuid on
# every laptop (needed for idempotency and for netplan file naming).
_NAMESPACE = uuid.UUID("6f2f0f0e-9c2b-4b2a-9c2b-6f2f0f0e9c2b")


def _uuid_for(ssid: str, key_mgmt: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"hermes-wifi:{ssid}:{key_mgmt}"))


def _run(args: list[str]) -> subprocess.CompletedProcess:
    cmd = list(args)
    if os.geteuid() != 0 and shutil.which("sudo"):
        cmd = ["sudo", "-n", *cmd]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except Exception as exc:  # noqa: BLE001
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))


# ─────────────────────────────────────────────────────────── NetworkManager
def render(profile: dict, priority: int) -> str:
    ssid = profile["ssid"]
    key_mgmt = (profile.get("key_mgmt") or "none").strip()
    psk = (profile.get("psk") or "").strip()
    conn_uuid = _uuid_for(ssid, key_mgmt)
    ap: dict = {
        "networkmanager": {
            "uuid": conn_uuid,
            "name": ssid,
            "passthrough": {
                "connection.autoconnect": "true",
                "connection.autoconnect-priority": str(int(priority)),
            },
        },
    }
    if psk:
        ap["auth"] = {"key-management": key_mgmt, "password": psk}
    doc = {"network": {"version": 2, "wifis": {
        f"NM-{conn_uuid}": {
            "renderer": "NetworkManager",
            "dhcp4": True,
            "dhcp6": True,
            "access-points": {ssid: ap},
            "networkmanager": {"uuid": conn_uuid, "name": ssid},
        },
    }}}
    return yaml.safe_dump(doc, default_flow_style=False, sort_keys=False,
                          allow_unicode=True)


def apply_nm(profiles: list[dict], netplan_dir: Path, priority: int,
             dry_run: bool) -> tuple[list[str], list[dict]]:
    changed, results = [], []
    for p in profiles:
        if not p.get("ssid"):
            continue
        conn_uuid = _uuid_for(p["ssid"], (p.get("key_mgmt") or "none").strip())
        path = netplan_dir / f"90-NM-{conn_uuid}.yaml"
        content = render(p, priority)
        status = "unchanged"
        if not path.exists() or path.read_text() != content:
            status = "written"
            if not dry_run:
                netplan_dir.mkdir(parents=True, exist_ok=True)
                if path.exists():
                    try:
                        shutil.copy2(path, str(path) + ".bak-wifi-profiles")
                    except OSError as exc:  # a full disk must not block the write
                        print(f"wifi_profiles_apply: backup skipped ({exc})",
                              file=sys.stderr)
                path.write_text(content)
                os.chmod(path, 0o600)
            changed.append(p["ssid"])
        results.append({"ssid": p["ssid"], "uuid": conn_uuid,
                        "path": str(path), "status": status})
    return changed, results


# ────────────────────────────────────────────── systemd-networkd (netplan)
def _detect_wifi_iface() -> str | None:
    try:
        out = subprocess.run(["ip", "-br", "link"], capture_output=True,
                             text=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        return None
    for line in out.splitlines():
        name = line.split()[0] if line.split() else ""
        if name.startswith("wl"):
            return name
    return None


def _find_netplan_with_wifi(netplan_dir: Path) -> tuple[Path, dict, str] | None:
    for f in sorted(netplan_dir.glob("*.yaml")):
        try:
            doc = yaml.safe_load(f.read_text()) or {}
        except yaml.YAMLError:
            continue
        wifis = ((doc.get("network") or {}).get("wifis") or {})
        if wifis:
            return f, doc, next(iter(wifis))
    return None


def apply_networkd(profiles: list[dict], netplan_dir: Path,
                   netplan_file: str | None, iface: str | None,
                   dry_run: bool, update_existing: bool = False,
                   ) -> tuple[str, list[str], list[dict]]:
    found = None
    if netplan_file:
        path = Path(netplan_file)
        try:
            doc = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError:
            doc = {}
        wifis = ((doc.get("network") or {}).get("wifis") or {})
        found = (path, doc, (iface or (next(iter(wifis)) if wifis else None)))
    else:
        found = _find_netplan_with_wifi(netplan_dir)
    if not found or not found[0]:
        raise RuntimeError(f"no netplan file with a wifi interface under {netplan_dir}")
    path, doc, dev = found
    dev = iface or dev or _detect_wifi_iface()
    if not dev:
        raise RuntimeError("cannot determine the wifi interface name")

    net = doc.setdefault("network", {})
    wifis = net.setdefault("wifis", {})
    w = wifis.setdefault(dev, {"dhcp4": True})
    aps = w.setdefault("access-points", {})

    # The fallback needs a default route from DHCP. Some base images carry
    # `dhcp4-overrides: use-routes: false` (often to stop WiFi stealing the
    # default from Ethernet). That makes every associated fallback AP look
    # gateway-less. Route preference is handled by metrics, not by suppressing
    # the route entirely.
    iface_changed = False
    overrides = w.setdefault("dhcp4-overrides", {})
    if overrides.get("use-routes") is not True:
        overrides["use-routes"] = True
        iface_changed = True

    changed, results = [], []
    for p in profiles:
        ssid = p.get("ssid")
        if not ssid:
            continue
        if ssid in aps:
            if update_existing and p.get("psk"):
                new_auth = {"key-management": p.get("key_mgmt") or "psk",
                            "password": p["psk"]}
                if (aps[ssid] or {}).get("auth") != new_auth:
                    aps[ssid] = dict(aps[ssid] or {})
                    aps[ssid]["auth"] = new_auth
                    changed.append(ssid)
                    results.append({"ssid": ssid, "status": "updated"})
                else:
                    results.append({"ssid": ssid, "status": "exists"})
            else:
                results.append({"ssid": ssid, "status": "exists"})
            continue
        if p.get("psk"):
            aps[ssid] = {"auth": {"key-management": p.get("key_mgmt") or "psk",
                                  "password": p["psk"]}}
        else:
            aps[ssid] = {}
        changed.append(ssid)
        results.append({"ssid": ssid, "status": "written"})

    if iface_changed:
        changed.append("use-routes")

    if (changed or iface_changed) and not dry_run:
        try:
            shutil.copy2(path, str(path) + ".bak-wifi-profiles")
        except OSError as exc:  # a full disk must not block the write
            print(f"wifi_profiles_apply: backup skipped ({exc})", file=sys.stderr)
        path.write_text(yaml.safe_dump(doc, default_flow_style=False,
                                       sort_keys=False, allow_unicode=True))
    return dev, changed, results


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--renderer", choices=["nm", "networkd"], default="nm")
    ap.add_argument("--netplan-dir", default="/etc/netplan")
    ap.add_argument("--netplan-file", default=None,
                    help="networkd: the file holding network.wifis.<dev> "
                         "(auto-detected when omitted)")
    ap.add_argument("--interface", default=None,
                    help="networkd: wifi interface name (auto-detected when omitted)")
    ap.add_argument("--trusted-priority", type=int, default=100)
    ap.add_argument("--reload", action="store_true")
    ap.add_argument("--apply", action="store_true",
                    help="also run netplan apply (can bounce the live link)")
    ap.add_argument("--update-existing", action="store_true",
                    help="networkd: refresh auth on an existing SSID instead of "
                         "leaving it untouched (used for a rotated PSK)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    raw = sys.stdin.read().strip()
    if not raw:
        print("wifi_profiles_apply: empty stdin (no profiles) — nothing to do",
              file=sys.stderr)
        return 0
    data = json.loads(raw)
    profiles = data.get("profiles", data) if isinstance(data, dict) else data
    if not isinstance(profiles, list):
        print("wifi_profiles_apply: stdin is not a profile list", file=sys.stderr)
        return 2

    netplan_dir = Path(args.netplan_dir)
    if args.renderer == "nm":
        changed, results = apply_nm(profiles, netplan_dir,
                                    args.trusted_priority, args.dry_run)
        detail = {"renderer": "nm", "changed": changed, "profiles": results}
    else:
        dev, changed, results = apply_networkd(
            profiles, netplan_dir, args.netplan_file, args.interface, args.dry_run,
            update_existing=args.update_existing)
        detail = {"renderer": "networkd", "interface": dev,
                  "changed": changed, "profiles": results}

    if args.reload and not args.dry_run:
        _run(["netplan", "generate"])
        if args.renderer == "nm":
            _run(["nmcli", "connection", "reload"])
        else:
            # Pick up changed interface-level settings such as
            # dhcp4-overrides.use-routes without bouncing the link.
            _run(["networkctl", "reload"])
        if args.apply:
            _run(["netplan", "apply"])

    if args.json:
        print(json.dumps(detail, indent=1))
    else:
        for r in detail["profiles"]:
            print(f"[{r['status']:9}] {r['ssid']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
