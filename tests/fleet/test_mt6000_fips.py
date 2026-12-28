"""Tests for the MT6000 FIPS IaC template (role 91-mt6000-fips)."""
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parent.parent.parent
TEMPLATES = ROOT / "roles" / "91-mt6000-fips" / "templates"
ENV = Environment(loader=FileSystemLoader(str(TEMPLATES)),
                  trim_blocks=True, lstrip_blocks=True)
TPL = ENV.get_template("fips.yaml.j2")

VARS = {
    "mt6000_fips_leaf_only": True,
    "mt6000_fips_tun_enabled": False,
    "mt6000_fips_dns_enabled": False,
    "mt6000_fips_lan_rendezvous": False,
    "mt6000_fips_scope": "hermes-fleet",
    "mt6000_fips_udp_port": 2121,
    "mt6000_fips_dns_addr": "::1",
    "mt6000_fips_dns_port": 5354,
    "mt6000_fips_limits": {
        "max_connections": 32,
        "max_peers": 4,
        "max_links": 8,
        "max_pending_inbound": 32,
        "max_sessions": 32,
    },
    "mt6000_fips_rekey": {
        "after_secs": 600,
        "after_messages": 1000000,
    },
    "mt6000_fips_peers": [
        {
            "npub": "npub1testpeer",
            "alias": "t14",
            "addresses": [
                {"transport": "udp", "addr": "192.0.2.1:2121"},
            ],
        },
    ],
}


def render(**over):
    return TPL.render(**{**VARS, **over})


def test_leaf_only_router_defaults():
    raw = render()
    doc = yaml.safe_load(raw)
    assert doc["node"]["leaf_only"] is True
    assert doc["tun"]["enabled"] is False
    assert doc["dns"]["enabled"] is False
    assert doc["node"]["rendezvous"]["lan"]["enabled"] is False
    assert doc["node"]["limits"]["max_peers"] == 4
    assert doc["node"]["limits"]["max_sessions"] == 32
    assert doc["node"]["rekey"]["after_secs"] == 600
    assert doc["node"]["rekey"]["after_messages"] == 1000000
    assert doc["peers"][0]["npub"] == "npub1testpeer"
    assert "nsec:" not in raw.lower()


def test_empty_peers_renders_a_list():
    doc = yaml.safe_load(render(mt6000_fips_peers=[]))
    assert doc["peers"] == []


def test_full_mode_flags_render_when_requested():
    doc = yaml.safe_load(render(
        mt6000_fips_leaf_only=False,
        mt6000_fips_tun_enabled=True,
        mt6000_fips_dns_enabled=True,
        mt6000_fips_lan_rendezvous=True,
    ))
    assert doc["node"]["leaf_only"] is False
    assert doc["tun"]["enabled"] is True
    assert doc["dns"]["enabled"] is True
    assert doc["node"]["rendezvous"]["lan"]["enabled"] is True
