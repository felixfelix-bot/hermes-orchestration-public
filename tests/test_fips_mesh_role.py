#!/usr/bin/env python3
"""Contract tests for roles/03-fips-mesh (Phase R / ADR-018).

The operator asked that FIPS be the fleet transport, config-as-code, as a
**private** mesh: no account/setup-key (replacing NetBird), and never the public
FIPS network (its bloom filters are hitting scalability limits). These tests pin
the privacy invariants and the data-driven roster so a future edit cannot
silently reintroduce public discovery.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "03-fips-mesh"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
FIPS_YAML = (ROLE / "templates" / "fips.yaml.j2").read_text()
HOSTS = (ROLE / "templates" / "hosts.j2").read_text()
PEERS_DENY = (ROLE / "templates" / "peers.deny.j2").read_text()
PLAYBOOK = (ROOT / "playbook-node.yml").read_text()
NODES = json.loads((ROOT / "state" / "fleet" / "nodes.json").read_text())
FIPS_POLICY = json.loads((ROOT / "state" / "fleet" / "fips.json").read_text())
HARDENING_DEFAULTS = yaml.safe_load(
    (ROOT / "roles" / "01-node-hardening" / "defaults" / "main.yml").read_text()
)
HARDENING_TASKS = (
    ROOT / "roles" / "01-node-hardening" / "tasks" / "main.yml"
).read_text()
HARDENING_PLAYBOOK = (ROOT / "playbook-hardening.yml").read_text()


def test_role_layout():
    for rel in (
        "defaults/main.yml",
        "tasks/main.yml",
        "handlers/main.yml",
        "templates/fips.yaml.j2",
        "templates/hosts.j2",
        "templates/peers.allow.j2",
        "templates/peers.deny.j2",
        "templates/ssh.nft.j2",
        "templates/hermes.nft.j2",
        "templates/resolved-fips.conf.j2",
        "README.md",
    ):
        assert (ROLE / rel).exists(), f"missing role file: {rel}"


# --------------------------------------------------------------------------- #
# pinned upstream release
# --------------------------------------------------------------------------- #
def test_pins_upstream_release_and_checksum():
    assert DEFAULTS["fips_version"] == "0.5.1"
    assert DEFAULTS["fips_deb_url"].startswith(
        "https://github.com/jmcorgan/fips/releases/download/"
    )
    assert "v{{ fips_version }}" in DEFAULTS["fips_deb_url"]
    assert "amd64.deb" in DEFAULTS["fips_deb_url"]
    assert DEFAULTS["fips_deb_sha256"].startswith("5ac8a8d1")
    assert DEFAULTS["fips_udp_port"] == 2121
    assert DEFAULTS["fips_scope"] == "hermes-fleet"


# --------------------------------------------------------------------------- #
# privacy invariants (the whole point)
# --------------------------------------------------------------------------- #
def test_public_nostr_discovery_is_absent():
    # Strip comments: the file documents *why* nostr is off, but the rendered
    # config must not carry a `nostr:` key (that would enable public discovery).
    body = "\n".join(
        ln for ln in FIPS_YAML.splitlines() if not ln.strip().startswith("#")
    )
    assert "rendezvous" in body
    assert "nostr:" not in body.lower()


def test_lan_rendezvous_is_scoped_to_the_fleet():
    assert "lan:" in FIPS_YAML
    assert "scope:" in FIPS_YAML


def test_strict_acl_denies_all_by_default():
    assert "ALL" in PEERS_DENY


def test_hosts_template_has_no_public_test_mesh():
    assert "test-de01" not in HOSTS
    assert "test-es01" not in HOSTS


# --------------------------------------------------------------------------- #
# data-driven roster (ADR-012)
# --------------------------------------------------------------------------- #
def test_policy_keeps_external_peer_and_scope():
    assert FIPS_POLICY["scope"] == "hermes-fleet"
    aliases = {p["alias"] for p in FIPS_POLICY["external_peers"]}
    assert "andre" in aliases


def test_every_node_declares_a_fips_identity_field():
    for node in NODES["nodes"]:
        assert "fips_npub" in node, node["id"]
        assert node.get("vpn") == "fips", node["id"]
    # known existing identities are populated
    by_id = {n["id"]: n for n in NODES["nodes"]}
    assert by_id["node-d"]["fips_npub"].startswith("npub1")
    assert by_id["node-d"]["fips_addr"] == "203.0.113.128.51:2121"


# --------------------------------------------------------------------------- #
# wiring
# --------------------------------------------------------------------------- #
def test_role_is_in_the_uniform_node_playbook_before_hardening():
    assert "03-fips-mesh" in PLAYBOOK
    assert PLAYBOOK.index("03-fips-mesh") < PLAYBOOK.index("01-node-hardening")


def test_netbird_is_demoted_to_fallback():
    assert HARDENING_DEFAULTS["hardening_netbird_enabled"] is False
    assert HARDENING_DEFAULTS["hardening_fips_iface"] == "fips0"


def test_no_controller_user_literal_in_role():
    for f in ROLE.rglob("*"):
        if f.suffix not in (".yml", ".yaml", ".j2", ".md"):
            continue
        for line in f.read_text(errors="ignore").splitlines():
            assert "fleet" not in line.split("#", 1)[0], f


# --------------------------------------------------------------------------- #
# hardening firewall: NetBird transport + dedicated playbook
# --------------------------------------------------------------------------- #
def test_netbird_transport_port_allowed_in_firewall():
    """Default-deny must allow inbound udp/51820 or NetBird peers fall back to
    the relay (extra metered WAN)."""
    assert HARDENING_DEFAULTS["hardening_netbird_udp_port"] == 51820
    assert "hardening_netbird_udp_port" in HARDENING_TASKS
    assert "proto: udp" in HARDENING_TASKS


def test_netbird_apt_key_is_installed_dearmored():
    """An armored key at the .gpg path breaks python-apt; the role must dearmor."""
    assert "--dearmor" in HARDENING_TASKS


def test_dedicated_hardening_playbook_orders_fips_before_hardening():
    assert "03-fips-mesh" in HARDENING_PLAYBOOK
    assert HARDENING_PLAYBOOK.index("03-fips-mesh") < \
        HARDENING_PLAYBOOK.index("01-node-hardening")


def test_bootstrap_ssh_hole_is_closable():
    """A node can drop the public SSH bootstrap hole (management via LAN/FIPS/NetBird)."""
    assert "hardening_bootstrap_allow_public_ssh" in HARDENING_TASKS
    assert "Close the public SSH bootstrap hole" in HARDENING_TASKS
    assert "delete: yes" in HARDENING_TASKS


def test_vps_ansible_host_prefers_fips():
    """VPS are managed over the FIPS mesh (ADR-018) — not public SSH/NetBird or a
    public proxy hop through node-c. Guards the FIPS-over-NetBird priority."""
    for n in ("node-c", "node-d", "node-e"):
        y = yaml.safe_load((ROOT / "host_vars" / f"{n}.yml").read_text())
        assert str(y.get("ansible_host", "")).startswith("fd"), n
        assert "ProxyCommand" not in (y.get("ansible_ssh_common_args") or ""), n


# --------------------------------------------------------------------------- #
# DNS loopback alignment (the `.fips` resolution outage on node-c)
# --------------------------------------------------------------------------- #
def test_dns_binds_the_ipv6_loopback_the_package_expects():
    """The upstream fips-dns-setup helper's preferred global-drop-in backend
    hardcodes DNS=[::1]:5354; the daemon must bind the same IPv6 loopback or
    `.fips` resolution dies with ECONNREFUSED (observed on node-c)."""
    assert DEFAULTS["fips_dns_addr"] == "::1"
    assert "bind_addr" in FIPS_YAML


def test_resolved_dropin_brackets_the_ipv6_loopback():
    from jinja2 import Template

    rendered = Template(
        (ROLE / "templates" / "resolved-fips.conf.j2").read_text()
    ).render(
        fips_dns_addr=DEFAULTS["fips_dns_addr"],
        fips_dns_port=DEFAULTS["fips_dns_port"],
    )
    assert (
        f"DNS=[{DEFAULTS['fips_dns_addr']}]:{DEFAULTS['fips_dns_port']}" in rendered
    )


def test_hermes_nvme_is_enrolled_with_a_static_peer():
    """node-c is the build/CI runner's path to the bench (ADR-018); its
    enrollment must carry an npub and a static peer address so off-LAN peers
    auto-connect."""
    by_id = {n["id"]: n for n in NODES["nodes"]}
    nvme = by_id["node-c"]
    assert nvme["fips_npub"].startswith("npub1")
    assert nvme["fips_addr"] == "203.0.113.128.219:2121"


def test_fips_dns_unit_is_neutralized_not_enabled():
    # fips-dns-setup clobbers the Ansible resolved drop-in on systemd 255; the
    # role stops + disables it and keeps it out of the enable/start loop.
    t = (ROLE / "tasks" / "main.yml").read_text()
    assert "Neutralize the daemon" in t
    assert "name: fips-dns" in t and "enabled: false" in t
    loop_block = t[t.index("Enable and start the FIPS daemon"):]
    assert "- fips-dns" not in loop_block.split("when:")[0]
