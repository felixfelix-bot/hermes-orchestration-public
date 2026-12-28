"""Contracts for the MT6000/MPTCP gateway IaC (no live router or VPS)."""
from pathlib import Path

import hashlib
import re

# SHA-256 of the retained lab router password. The literal is deliberately not
# stored in this repository.
_FORBIDDEN_PW_SHA256 = "3c27c014ba30d4a3bbd481dc558387d4cff4f9a4a266f64161d09281e4844d8b"
_PW_TOKEN = re.compile(r"[A-Za-z0-9_@#.$:/!%+=,-]{6,}")


def _contains_forbidden_password(text: str) -> bool:
    return any(
        hashlib.sha256(token.encode()).hexdigest() == _FORBIDDEN_PW_SHA256
        for token in _PW_TOKEN.findall(text)
    )

ROOT = Path(__file__).resolve().parent.parent
INV = (ROOT / "inventory.ini").read_text()


def test_inventory_has_gateway_and_server_groups():
    assert "[fleet_gateways]" in INV
    assert "[mptcp_servers]" in INV
    assert "mptcp-hel1" in INV
    assert "167.235.218.44" in INV


def _group_hosts(group: str) -> list[str]:
    block = INV.split(group, 1)[1].split("\n[", 1)[0]
    return [
        line.strip().split()[0]
        for line in block.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_gateway_is_not_in_test_groups():
    # It may be commented in fleet_gateways until the management IP is confirmed,
    # but it must never be part of these groups.
    for group in ("[routers]", "[router_bench]", "[wifi_fallback]"):
        assert "mt6000" not in {h.lower() for h in _group_hosts(group)}, group


def test_public_keys_only():
    keys = (ROOT / "ssh_keys/fleet_authorized_keys").read_text().splitlines()
    assert keys
    assert all(k.startswith(("ssh-", "ecdsa-", "sk-")) for k in keys)
    assert not any("PRIVATE KEY" in k for k in keys)


def test_playbooks_and_roles_exist():
    for name in (
        "playbook-mptcp-server-access.yml",
        "playbook-mptcp-server.yml",
        "playbook-mt6000-preflight.yml",
        "playbook-mt6000-gateway.yml",
    ):
        assert (ROOT / name).is_file(), name
    for role in ("86-mt6000-gateway", "87-mptcp-server", "88-mptcp-server-access"):
        assert (ROOT / "roles" / role / "tasks/main.yml").is_file(), role


def test_apply_is_gated_by_default():
    defaults = (ROOT / "group_vars/fleet_gateways.yml").read_text()
    assert "mt6000_apply: false" in defaults
    server = (ROOT / "group_vars/mptcp_servers.yml").read_text()
    assert "mptcp_server_omr_installer_sha256" in server
    tasks = (ROOT / "roles/87-mptcp-server/tasks/main.yml").read_text()
    assert "ip mptcp limits" in tasks
    assert "ansible.builtin.apt" not in tasks


def test_mt6000_lan_range_is_nonoverlapping():
    text = (ROOT / "group_vars/fleet_gateways.yml").read_text()
    assert "mt6000_lan_ip: 192.0.2.50.1" in text
    assert "mt6000_lan_prefix: 24" in text
    for observed in ("192.0.2.0.1", "192.0.2.1.1", "192.0.2.2.1", "192.0.2.77.1"):
        assert observed not in text


def test_no_plaintext_secret_markers():
    paths = [
        ROOT / "group_vars/fleet_gateways.yml",
        ROOT / "group_vars/mptcp_servers.yml",
        ROOT / "ssh_keys/fleet_authorized_keys",
    ]
    for p in paths:
        text = p.read_text()
        for marker in ("BEGIN OPENSSH PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "shadowsocks_password:", "glorytun_key:"):
            assert marker not in text, (p, marker)


def test_serial_tooling_is_mutexed_and_secret_free():
    runner = ROOT / "scripts/fleet/mt6000_serial_run.py"
    remote = ROOT / "scripts/fleet/mt6000_omr_client_apply.remote.sh"
    apply = ROOT / "scripts/fleet/mt6000_omr_client_apply.sh"
    for path in (runner, remote, apply):
        assert path.is_file(), path
    body = runner.read_text()
    assert "fcntl.flock" in body
    assert "hermes-mt6000-serial.lock" in body
    # The remote script must read secrets from the environment only.
    remote_body = remote.read_text()
    assert "STARGATE_PSK:-" in remote_body
    assert "OMR_SERVER_KEY:-" in remote_body
    assert "mt6000_omr_client_apply.remote.sh" in apply.read_text()


def test_omr_apply_reconciles_shadowsocks_2022_auth():
    """SIP022 multi-user needs serverPSK:userPSK; "proxy up" is not enough."""
    remote = (ROOT / "scripts/fleet/mt6000_omr_client_apply.remote.sh").read_text()
    # Probe the tracker's SOCKS port after start.
    assert "socks5-hostname" in remote
    # On failure, force OMR to pull the authoritative key from the VPS.
    assert "get_config=1" in remote
    assert "openmptcprouter-vps restart" in remote
    # A failed auth must fail the apply, not just warn.
    assert "APPLY: ok" in remote and "APPLY: fail" in remote
    assert "exit 1" in remote
    doc = (ROOT / "docs/MT6000-OMR-CUTOVER.md").read_text()
    assert "serverPSK:userPSK" in doc
    assert "upsks.json" in doc


def test_omr_client_targets_and_docs_exist():
    makefile = (ROOT / "Makefile").read_text()
    assert "mt6000-omr-client-apply:" in makefile
    docs = ROOT / "docs/MT6000-OMR-CUTOVER.md"
    assert docs.is_file()
    text = docs.read_text()
    for needle in ("StarGate", "192.0.2.50.1", "167.235.218.44", "wwan",
                   "MPTCP subflows form", "MPJoinSynRx",
                   "Fleet cutover readiness", "Dual-DHCP hazard"):
        assert needle in text, needle


def test_private_lan_and_live_wan_alignment():
    """The live MT6000 uses private/br-private and the 2.5G port (lan5)."""
    host_vars = (ROOT / "host_vars/mt6000.yml").read_text()
    assert "mt6000_ap_network: private" in host_vars
    wan_block = host_vars.split("mt6000_wan_ports:", 1)[1]
    assert "- lan5" in wan_block

    apply_remote = (ROOT / "scripts/fleet/mt6000_omr_client_apply.remote.sh").read_text()
    assert 'AP_NETWORK="${MT6000_AP_NETWORK:-private}"' in apply_remote
    assert 'wireless.ap_lan.network="$AP_NETWORK"' in apply_remote
    assert "wireless.sta1=wifi-iface" not in apply_remote
    assert 'uci set wireless.$STA_SEC.ssid="$STARGATE_SSID"' in apply_remote

    verify = (ROOT / "scripts/fleet/mt6000_omr_verify.remote.sh").read_text()
    assert "LAN_BR=br-private" in verify
    assert "lan[1-5]" in verify
    assert 'dhcp.$LAN_DHCP' in verify


def test_sta_failover_follows_the_live_sta_section():
    """The 5 GHz STA section is sta5 on the live MT6000, sta1 on older installs.

    A hardcoded section makes the watchdog create a second STA on radio1
    instead of switching the live one, so failover silently stops working.
    """
    body = (ROOT / "scripts/fleet/mt6000_sta_failover.sh").read_text()
    assert "sta_section()" in body
    assert "wireless.$SEC.ssid" in body
    assert "wireless.sta1.ssid" not in body
    assert "wireless.sta1.disabled" not in body

    installer = (ROOT / "scripts/fleet/mt6000_sta_failover_install.sh").read_text()
    assert "sta sections:" in installer


def test_hermes_lan_ap_is_radio0_ap_only_and_verified():
    """radio0 must not share hermes-lan with a 2.4 GHz STA by default.

    The live failure on 2026-12-08 was an AP with no channel while sta24 was
    associated to StarGate on a different channel. A configured SSID is not
    enough: the verify gate must also assert a real channel and the sta24
    disabled state.
    """
    host_vars = (ROOT / "host_vars/mt6000.yml").read_text()
    assert "mt6000_ap_ssid: \"hermes-lan\"" in host_vars
    assert "enabled: false" in host_vars.split("mt6000_sta24_upstream:", 1)[1]

    installer = (ROOT / "scripts/fleet/mt6000_sta_failover_install.sh").read_text()
    assert 'STA24_ENABLED="${MT6000_STA24_ENABLED:-0}"' in installer
    assert 'uci set wireless.sta24.disabled="1"' in installer
    assert 'uci set wireless.ap_lan.disabled="0"' in installer
    assert 'uci set wireless.radio0.channel="11"' in installer

    verify = (ROOT / "scripts/fleet/mt6000_omr_verify.remote.sh").read_text()
    assert "AP interface has a real channel" in verify
    assert "sta24 is disabled" in verify
    assert "EXPECTED_STA24_DISABLED" in verify
    wrapper = (ROOT / "scripts/fleet/mt6000_omr_verify.sh").read_text()
    assert "EXPECTED_STA24_DISABLED" in wrapper
    assert "mt6000_sta24_upstream" in wrapper


def test_host_vars_declare_applied_wan_and_dns_state():
    host = (ROOT / "host_vars/mt6000.yml").read_text()
    for needle in ("mt6000_wan2_proto: dhcp", "mt6000_stargate_ssid",
                   "mt6000_dns_forwarders", "mt6000_omr_server",
                   "mt6000_wwan_metric"):
        assert needle in host, needle


def test_verify_tooling_exists_and_is_wired():
    remote = ROOT / "scripts/fleet/mt6000_omr_verify.remote.sh"
    ctl = ROOT / "scripts/fleet/mt6000_omr_verify.sh"
    assert remote.is_file() and ctl.is_file()
    body = remote.read_text()
    for needle in ("MPTCP endpoint on a wired WAN", "omr-tracker wwan", "VERIFY: ok"):
        assert needle in body, needle
    assert "mt6000-omr-verify:" in (ROOT / "Makefile").read_text()
    # The runner must propagate the router-side exit code.
    runner = (ROOT / "scripts/fleet/mt6000_serial_run.py").read_text()
    assert "__SERIAL_RC__" in runner


def test_address_plan_is_central_and_unique():
    import yaml

    doc = yaml.safe_load((ROOT / "host_vars/mt6000.yml").read_text())
    rows = doc["mt6000_dhcp_reservations"]
    assert len(rows) >= 4
    macs = [r["mac"] for r in rows]
    ips = [str(r["ip"]) for r in rows]
    assert len(macs) == len(set(macs)), "duplicate MAC in reservations"
    assert len(ips) == len(set(ips)), "duplicate IP in reservations"
    assert all(ip.startswith("192.0.2.50.") for ip in ips)
    assert doc["mt6000_dns_domain"] == "lan"


def test_canary_gate_and_tunnel_check_are_wired():
    assert (ROOT / "scripts/fleet/mt6000_canary_gate.sh").is_file()
    assert "mt6000-canary-gate:" in (ROOT / "Makefile").read_text()
    lan = (ROOT / "group_vars/mt6000_lan.yml").read_text()
    assert "egress_health_expect_ip" in lan
    defaults = (ROOT / "roles/42-egress-health/defaults/main.yml").read_text()
    assert "egress_health_expect_ip" in defaults
    tpl = (ROOT / "roles/42-egress-health/templates/egress_health.json.j2").read_text()
    assert '"expect_ip"' in tpl
    assert (ROOT / "docs/MT6000-ADDRESS-PLAN.md").is_file()


def test_wifi_ap_is_configured_and_secret_free():
    import yaml

    doc = yaml.safe_load((ROOT / "host_vars/mt6000.yml").read_text())
    assert doc["mt6000_ap_ssid"] == "hermes-lan"
    assert doc["mt6000_ap_radio"] == "radio0"
    assert doc["mt6000_ap_network"] == "private"
    assert str(doc["mt6000_ap_isolate"]) == "0"
    remote = (ROOT / "scripts/fleet/mt6000_omr_client_apply.remote.sh").read_text()
    assert "wireless.ap_lan" in remote
    assert "network.br_lan" in remote
    verify = (ROOT / "scripts/fleet/mt6000_omr_verify.remote.sh").read_text()
    assert "LAN_BR=br-private" in verify
    # The PSK must only arrive via the environment.
    assert "MT6000_AP_PSK:-" in remote
    assert not any(_contains_forbidden_password(p.read_text(errors="replace"))
                   for p in (ROOT / "scripts").rglob("*") if p.is_file())

    client = ROOT / "scripts/fleet/mt6000_ap_client_apply.sh"
    assert client.is_file()
    assert "nmconnection" in client.read_text()


def test_all_wired_wans_are_dhcp_clients():
    import yaml

    doc = yaml.safe_load((ROOT / "host_vars/mt6000.yml").read_text())
    assert doc["mt6000_wan_proto"] == "dhcp"
    assert doc["mt6000_wan_ports"] == ["lan1", "lan2", "lan3", "lan5"]

    remote = (ROOT / "scripts/fleet/mt6000_omr_client_apply.remote.sh").read_text()
    assert "for _n in 1 2 3 4" in remote
    assert "network.wan${_n}.proto='dhcp'" in remote
    # No interface may be left as a static WAN with a hardcoded address.
    assert "network.wan1.proto='static'" not in remote

    verify = (ROOT / "scripts/fleet/mt6000_omr_verify.remote.sh").read_text()
    assert "all wired WANs are dhcp" in verify
    assert "at least one wired WAN has a default route" in verify

    doc_text = (ROOT / "docs/MT6000-OMR-CUTOVER.md").read_text()
    assert "every 1g port is a dhcp client" in doc_text.lower()


def test_serial_identity_and_e750_plan_are_documented():
    rules = (ROOT / "scripts/fleet/99-hermes-serial.rules").read_text()
    assert 'ATTRS{serial}=="BG02QAPG"' in rules
    assert 'SYMLINK+="ttyMT6000"' in rules
    assert 'ATTRS{serial}=="BH00DL3M"' in rules
    assert 'SYMLINK+="ttyE750"' in rules

    wake = ROOT / "scripts/fleet/serial_wake.py"
    assert wake.is_file()
    assert "A serial console emits nothing" in wake.read_text()

    doc = (ROOT / "docs/E750-4G-UPSTREAM.md").read_text()
    for needle in ("no official support yet", "ath79/nand", "multipath='on'",
                   "physical eSIM", "ttyE750", "V1 layout"):
        assert needle in doc, needle


def test_e750_ethernet_probe_is_present():
    probe = ROOT / "scripts/fleet/e750_ethernet_probe.sh"
    assert probe.is_file()
    body = probe.read_text()
    assert "192.0.2.1.2/24" in body and "192.0.2.8.2/24" in body
    assert "--cleanup" in body
    assert "no carrier" in body


def test_sta_failover_is_wired_and_secret_free():
    import yaml

    doc = yaml.safe_load((ROOT / "host_vars/mt6000.yml").read_text())
    cands = doc["mt6000_sta_failover_candidates"]
    assert [c["ssid"] for c in cands] == ["StarGate", "fleet-7a", "Pixel_9040"]
    assert all(c["ssid"] != "fleet" for c in cands), "2.4GHz AP must stay off radio1"
    assert doc["mt6000_sta_failover_interface"] == "phy1-sta0"

    for rel in ("scripts/fleet/mt6000_sta_failover.sh",
                "scripts/fleet/mt6000_sta_failover.init",
                "scripts/fleet/mt6000_sta_failover_install.sh",
                "docs/MT6000-STA-FAILOVER.md"):
        assert (ROOT / rel).is_file(), rel

    assert "mt6000-sta-failover:" in (ROOT / "Makefile").read_text()
    verify = (ROOT / "scripts/fleet/mt6000_omr_verify.remote.sh").read_text()
    assert "STA failover watchdog is running" in verify

    for path in (ROOT / "scripts/fleet").glob("mt6000_sta_failover*"):
        text = path.read_text()
        assert not _contains_forbidden_password(text)
        assert "stargate_psk" not in text or "secret" in text.lower()


def test_serial_typing_runner_is_present():
    runner = ROOT / "scripts/fleet/serial_typing_run.py"
    assert runner.is_file()
    body = runner.read_text()
    assert "SERIAL_DELAY" in body and "SERIAL_ATTEMPTS" in body
    assert "\\x03" in body  # Ctrl-C reset for a wedged console


def test_sta24_upstream_is_declared_and_secret_free():
    import yaml

    doc = yaml.safe_load((ROOT / "host_vars/mt6000.yml").read_text())
    sta24 = doc["mt6000_sta24_upstream"]
    assert sta24["ssid"] == "fleet"
    assert sta24["radio"] == "radio0"
    assert sta24["channel"] == 11
    assert sta24["network"] == "wwan24"
    assert sta24["table"] == 14
    assert sta24["secret_field"] == "fleet_psk"

    installer = (ROOT / "scripts/fleet/mt6000_sta_failover_install.sh").read_text()
    for needle in ("wireless.sta24", "network.wwan24", "openmptcprouter.wwan24",
                   "wireless.radio0.channel", "fleet_psk"):
        assert needle in installer, needle

    verify = (ROOT / "scripts/fleet/mt6000_omr_verify.remote.sh").read_text()
    assert "an STA uplink is associated" in verify
    assert "phy0-sta0" in verify

    doc_text = (ROOT / "docs/MT6000-STA-FAILOVER.md").read_text()
    assert "wwan24" in doc_text and "channel 11" in doc_text
    assert not _contains_forbidden_password(doc_text)


def test_ssh_lockdown_is_t14_only_and_keeps_serial_recovery_documented():
    pub = ROOT / "files/mt6000/t14-mt6000-ed25519.pub"
    assert pub.is_file()
    assert "t14-mt6000-2026" in pub.read_text()

    script = (ROOT / "scripts/fleet/mt6000_ssh_lockdown.sh").read_text()
    for needle in ("/etc/dropbear/authorized_keys", "/root/.ssh/authorized_keys",
                   "PasswordAuth", "RootPasswordAuth", "does not match"):
        assert needle in script, needle
    assert "mt6000-ssh-lockdown:" in (ROOT / "Makefile").read_text()

    doc = (ROOT / "docs/MT6000-SSH-ACCESS.md").read_text()
    assert "t14-mt6000-2026" in doc
    assert "serial" in doc.lower() and "192.0.2.1.1" in doc
    assert "root password" in doc.lower()


def test_watchdog_uses_a_real_internet_probe():
    body = (ROOT / "scripts/fleet/mt6000_sta_failover.sh").read_text()
    assert "connectivitycheck.gstatic.com/generate_204" in body
    assert "sta_ip()" in body and "wait_link()" in body
    assert "wifi down \"$RADIO\"" in body
    installer = (ROOT / "scripts/fleet/mt6000_sta_failover_install.sh").read_text()
    assert "Pixel_9040|sae-mixed" in installer
    host = (ROOT / "host_vars/mt6000.yml").read_text()
    assert "encryption: sae-mixed" in host


def test_t14_lan_onboarding_and_ap_only():
    import yaml

    doc = yaml.safe_load((ROOT / "host_vars/mt6000.yml").read_text())
    rows = {r["name"]: r for r in doc["mt6000_dhcp_reservations"]}
    assert rows["t14"]["mac"] == "d4:f3:2d:d2:18:74"
    assert str(rows["t14"]["ip"]) == "192.0.2.50.160"
    assert rows["t14-wired"]["mac"] == "c4:c6:e6:44:17:cd"
    assert str(rows["t14-wired"]["ip"]) == "192.0.2.50.161"

    sta24 = doc["mt6000_sta24_upstream"]
    assert sta24["enabled"] is False

    installer = (ROOT / "scripts/fleet/mt6000_sta_failover_install.sh").read_text()
    assert 'MT6000_STA24_ENABLED:-0' in installer
    assert "AP-only" in installer
    assert 'wireless.sta24.disabled="1"' in installer

    makefile = (ROOT / "Makefile").read_text()
    for target in ("mt6000-reservations:", "t14-lan-onboard:"):
        assert target in makefile, target

    script = ROOT / "scripts/fleet/t14_lan_onboard.sh"
    assert script.is_file() and script.stat().st_mode & 0o111
    body = script.read_text()
    for needle in ("netplan-enp0s31f6", "hermes-lan", "ipv4.method auto",
                   "ipv4.dns-search lan", "192.0.2.50.160", "192.0.2.50.161"):
        assert needle in body, needle

    for rel in ("docs/T14-LAN-ONBOARDING.md", "docs/MT6000-WIFI-AP.md"):
        text = (ROOT / rel).read_text()
        assert "AP-only" in text or "ap-only" in text, rel


def test_nr7101_wan_is_opt_in_and_gated():
    """The NR7101 WAN is enabled once the cable exists and stays verifiable."""
    import yaml

    doc = yaml.safe_load((ROOT / "host_vars/mt6000.yml").read_text())
    nr = doc["mt6000_nr7101_wan"]
    assert nr["enabled"] is True
    assert nr["device"] == "lan3"
    assert nr["interface"] == "wan3"
    assert nr["proto"] == "dhcp"
    assert nr["defaultroute"] == 0
    assert nr["ipaddr"] == "192.0.2.1.251"
    assert nr["gateway"] == "192.0.2.1.1"
    assert nr["table"] == 11
    assert nr["metric"] == 11
    assert nr["multipath"] == "on"

    lan = doc["mt6000_nr7101_lan_dhcp"]
    assert lan["enabled"] is True
    assert lan["start"] == 251
    assert lan["limit"] == 1
    assert lan["reservation_mac"] == "94:83:c4:d1:57:58"
    assert lan["reservation_ip"] == "192.0.2.1.251"

    apply_remote = (ROOT / "scripts/fleet/mt6000_omr_client_apply.remote.sh").read_text()
    for needle in (
        "MT6000_NR7101_WAN_ENABLED",
        "MT6000_NR7101_WAN_REMOVE",
        "MT6000_NR7101_DEFAULTROUTE",
        "network.$NR_IF=interface",
        'NR_AUTO="wan_auto_${NR_DEV}"',
        "openmptcprouter.$NR_IF=interface",
        "del_list firewall.zone_wan.network",
        "network.wan3.proto='dhcp'",
        "uci -q delete network.$NR_IF.ipaddr",
    ):
        assert needle in apply_remote, needle

    apply_wrapper = (ROOT / "scripts/fleet/mt6000_omr_client_apply.sh").read_text()
    assert "MT6000_NR7101_WAN_ENABLED" in apply_wrapper
    assert "MT6000_NR7101_INTERFACE" in apply_wrapper
    assert "MT6000_NR7101_DEFAULTROUTE" in apply_wrapper

    verify = (ROOT / "scripts/fleet/mt6000_omr_verify.remote.sh").read_text()
    assert "EXPECTED_NR7101_WAN" in verify
    assert "EXPECTED_NR7101_PROTO" in verify
    assert "reserved lease" in verify
    assert "NR7101 leg carries traffic" in verify
    assert '_dev="$EXPECTED_NR7101_DEVICE"' in verify
    assert "dev $_dev" in verify
    verify_wrapper = (ROOT / "scripts/fleet/mt6000_omr_verify.sh").read_text()
    assert "EXPECTED_NR7101_WAN" in verify_wrapper
    assert "EXPECTED_NR7101_IFACE" in verify_wrapper
    assert "EXPECTED_NR7101_DEVICE" in verify_wrapper
    assert "EXPECTED_NR7101_PROTO" in verify_wrapper

    makefile = (ROOT / "Makefile").read_text()
    assert "mt6000-nr7101-apply:" in makefile
    assert "mt6000-nr7101-remove:" in makefile
    assert "nr7101-lan-dhcp-apply:" in makefile
    assert "nr7101-lan-dhcp-remove:" in makefile

    dhcp_script = ROOT / "scripts/fleet/nr7101_lan_dhcp_apply.sh"
    assert dhcp_script.is_file() and dhcp_script.stat().st_mode & 0o111
    body = dhcp_script.read_text()
    for needle in ("dhcp.$NR_IF.ignore", "dhcp.$NR_IF.dhcpv4", "dhcp.mt6000_lan3",
                   "NR_RES_MAC", "NR_RES_IP", "dnsmasq restart"):
        assert needle in body, needle

    for rel in ("docs/MT6000-NR7101-WAN.md", "docs/PLAN-nr7101-multiwan-2026-12-08.md",
                "docs/NR7101-LAN-DHCP.md"):
        assert (ROOT / rel).is_file(), rel
