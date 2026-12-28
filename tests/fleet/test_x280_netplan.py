"""node-f management plane: wired-first, Wi-Fi for the FIPS-only peer (2026-11-04).

The USB NIC (6c:6e:07:50:c3:3b, 192.0.2.2.201) is the out-of-band management
path. It shares 192.0.2.2.0/24 with wlp59s0 (192.0.2.2.5), so exactly one of
them must own the connected route:

* Ethernet must win (metric < Wi-Fi 600), otherwise inbound SSH replies to
  .201 leave via Wi-Fi with source .5 and the TCP session dies (asymmetric).
* The FIPS peer 192.0.2.2.4 exists only on the Wi-Fi L2, so a single /32 is
  pinned to wlp59s0 by node-f-route.service and healed by node-f-net-watchdog.

History: the 2026-11-03 version put the USB NIC *above* Wi-Fi (900) to stop
FIPS sending handshakes out the wrong NIC. That broke wired management and was
replaced; do not invert these metrics without restoring a management path.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "roles" / "node-f_netplan"
FRAGMENT = ROLE / "files" / "60-usb-eth.yaml"
WIFI_METRIC = 600


def _eth() -> dict:
    return yaml.safe_load(FRAGMENT.read_text())["network"]["ethernets"]


def test_ethernet_wins_the_shared_subnet():
    alt = _eth()["fleet-uplink-alt"]
    assert alt["match"]["macaddress"] == "6c:6e:07:50:c3:3b"
    metric = alt["dhcp4-overrides"]["route-metric"]
    assert metric < WIFI_METRIC, (
        f"management NIC metric {metric} must be < Wi-Fi {WIFI_METRIC}; "
        "otherwise replies to 192.0.2.2.201 leave via wlp59s0 and SSH dies")


def test_both_usb_identities_are_below_wifi():
    eth = _eth()
    for name in ("fleet-uplink", "fleet-uplink-alt"):
        metric = eth[name]["dhcp4-overrides"]["route-metric"]
        assert metric < WIFI_METRIC, (name, metric)


def test_obsolete_mt6000_management_route_is_absent():
    # 2026-12-20: the static 192.0.2.50.1/32 via 192.0.2.2.1 route was removed;
    # a hermes-lan DHCP lease supplies the connected 192.0.2.50.0/24 route.
    routes = _eth()["fleet-uplink-alt"].get("routes", [])
    assert {"to": "192.0.2.50.1/32", "via": "192.0.2.2.1"} not in routes


def test_primary_dock_is_not_dhcp():
    assert _eth()["redundant-same-switch"]["dhcp4"] is False


# --- management units -------------------------------------------------------

def test_wifi_peer_pin_stays_on_wifi():
    unit = (ROLE / "files" / "node-f-route.service").read_text()
    assert "192.0.2.2.4/32 dev wlp59s0" in unit
    assert "enx6c6e" not in unit
    # `ip route replace` inherits src from an existing route, so the pin must
    # delete first (otherwise it can keep src 192.0.2.2.201 on wlp59s0).
    assert "ip route del 192.0.2.2.4/32" in unit


def test_watchdog_repairs_ssid_and_pin_only():
    script = (ROLE / "files" / "node-f-net-watchdog.sh").read_text()
    assert 'HOME_SSID="${HOME_SSID:-EnterSSID-5GHz}"' in script
    assert 'WIFI_PEER="${WIFI_PEER:-192.0.2.2.4}"' in script
    # The peer pin must go to the Wi-Fi device, never the management NIC.
    assert 'ip route replace "$WIFI_PEER/32" dev "$DEV"' in script
    assert 'ip route replace "$WIFI_PEER/32" dev "$ETH"' not in script
    assert 'ip route del "$WIFI_PEER/32"' in script
    # It must not force the home SSID when it is not in range.
    assert "scan_results" in script


def test_watchdog_runs_every_minute():
    timer = (ROLE / "files" / "node-f-net-watchdog.timer").read_text()
    assert "OnUnitActiveSec=60s" in timer
    assert "Unit=node-f-net-watchdog.service" in timer


def test_powersave_unit_targets_the_wifi_device():
    unit = (ROLE / "files" / "node-f-wifi-powersave-off.service").read_text()
    assert "iw dev wlp59s0 set power_save off" in unit
    assert "WantedBy=multi-user.target" in unit


def test_lab_uplinks_never_own_default_route_or_dns():
    """The 192.0.2.2.0/24 lab L2 must not blackhole internet or DNS.

    The wired USB adapters reach the TollGate test router at 192.0.2.2.1 and
    the 192.0.2.63.x bench link. Neither may install a DHCP default route or
    DHCP DNS. The connected route and the static 192.0.2.50.1/32 remain.
    """
    eth = _eth()
    for name in ("fleet-uplink", "fleet-uplink-alt", "lab-uplink"):
        ov = eth[name]["dhcp4-overrides"]
        assert ov.get("use-routes") is False, name
        assert ov.get("use-dns") is False, name
    assert eth["lab-uplink"]["match"]["macaddress"] == "9c:69:d3:ca:3c:fe"
