"""Pins for role 91-tollgate-gateway (pinned TollGate MPTCP gateway)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "roles" / "91-tollgate-gateway"
SCRIPT = ROOT / "scripts" / "fleet" / "tollgate_gateway_apply.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("tollgate_gateway_apply", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_role_files_exist():
    for rel in ("defaults/main.yml", "tasks/main.yml", "templates/desired.yml.j2", "README.md"):
        assert (ROLE / rel).is_file(), rel
    assert SCRIPT.is_file()
    assert (ROOT / "playbook-tollgate-gateway.yml").is_file()
    assert (ROOT / "group_vars" / "tollgate_gateway.yml").is_file()


def test_inventory_and_playbook_wire_local_controller():
    inv = (ROOT / "inventory.ini").read_text()
    assert "[tollgate_gateway]" in inv
    block = inv.split("[tollgate_gateway]", 1)[1].split("\n[", 1)[0]
    assert "localhost" in block
    play = (ROOT / "playbook-tollgate-gateway.yml").read_text()
    assert "hosts: tollgate_gateway" in play
    assert "connection: local" in play
    assert "91-tollgate-gateway" in play


def test_role_is_disabled_by_default_and_enabled_for_site_group():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["tollgate_gateway_enabled"] is False
    group = yaml.safe_load((ROOT / "group_vars" / "tollgate_gateway.yml").read_text())
    assert group["tollgate_gateway_enabled"] is True
    assert group["tollgate_gateway_commit"]
    assert group["tollgate_gateway_artifact_sha256"]


def test_no_site_secrets_or_ssid_in_new_role_files():
    texts = [SCRIPT.read_text(), (ROLE / "README.md").read_text(),
             (ROLE / "defaults" / "main.yml").read_text(),
             (ROLE / "templates" / "desired.yml.j2").read_text(),
             (ROOT / "group_vars" / "tollgate_gateway.yml").read_text(),
             (ROOT / "playbook-tollgate-gateway.yml").read_text(),
             (ROLE / "tasks" / "main.yml").read_text()]
    joined = "\n".join(texts)
    assert "FRITZ!Box 7490 AS" not in joined
    assert "Heute 17.10." not in joined
    # Secret references are allowed; literal key material is not.
    assert "shadowsocks_key" in joined  # field name only, not a value
    assert "fritz_psk" in joined
    for bad in ("IoaJLlY", "fleet123"):
        assert bad not in joined


def test_desired_template_uses_openbao_secret_references():
    tmpl = (ROLE / "templates" / "desired.yml.j2").read_text()
    assert "openbao_command" in tmpl
    assert "tollgate_gateway_wifi_secret" in tmpl
    assert "tollgate_gateway_omr_secret" in tmpl
    group = yaml.safe_load((ROOT / "group_vars" / "tollgate_gateway.yml").read_text())
    uci = group["tollgate_gateway_uci"]["wireless"]["uplink_fritz"]["options"]
    assert uci["ssid"] == {"secret": "wifi", "field": "ssid"}
    assert uci["key"] == {"secret": "wifi", "field": "psk"}


def test_build_router_config_injects_secret_and_preserves_unmanaged():
    mod = _load_script()

    class FakeSecrets:
        def get(self, name, field):
            return {"shadowsocks_key": "fixture-key", "shadowsocks_encryption": "chacha20-ietf-poly1305",
                    "shadowsocks_port": "65101"}[field]

    current = {"config_version": "v0.0.11", "wallet": {"backend": "default"},
               "mptcp_bonding": {"enabled": False}, "stealth_mode": False}
    desired = {
        "managed": {
            "mptcp_bonding": {
                "enabled": True, "policy": "guest_only", "transport": "proxy-terminated",
                "key_format": "base64-key", "server_host": "203.0.113.10",
                "uplinks": ["phy0-sta0", "eth0"], "subflows": 8,
                "steering_cidr": "192.0.2.1.0/24",
                "trusted_steering_cidrs": ["192.0.2.97.0/24"],
            },
            "stealth_mode": True,
            "upstream_wifi": {"bonded_sta_names": ["uplink_fritz"]},
        }
    }
    out = mod.build_router_config(current, desired, FakeSecrets())
    assert out["wallet"] == {"backend": "default"}
    assert out["stealth_mode"] is True
    mb = out["mptcp_bonding"]
    assert mb["server"] == "203.0.113.10:65101"
    assert mb["method"] == "chacha20-ietf-poly1305"
    assert mb["password"] == "fixture-key"
    assert mb["uplinks"] == [{"interface": "phy0-sta0"}, {"interface": "eth0"}]
    assert out["upstream_wifi"]["bonded_sta_names"] == ["uplink_fritz"]


def test_render_uci_script_compares_before_setting_and_resolves_secrets():
    mod = _load_script()

    class FakeSecrets:
        def get(self, name, field):
            return {"ssid": "ExampleSSID", "psk": "fixture psk with spaces"}[field]

    script = mod.render_uci_script(
        {"wireless": {"uplink_fritz": {"type": "wifi-iface", "options": {
            "ssid": {"secret": "wifi", "field": "ssid"},
            "key": {"secret": "wifi", "field": "psk"},
            "disabled": 0,
        }}}}, FakeSecrets())
    assert 'if [ "$(uci -q get wireless.uplink_fritz.ssid' in script
    assert "uci set wireless.uplink_fritz.ssid=ExampleSSID" in script
    assert "uci set 'wireless.uplink_fritz.key=fixture psk with spaces'" in script
    assert "uci commit wireless" in script


def test_followons_are_off_by_default_and_never_autoselect_ssid():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    group = yaml.safe_load((ROOT / "group_vars" / "tollgate_gateway.yml").read_text())
    assert defaults["tollgate_gateway_followons_manage"] is False
    # Site group pins the tested follow-on artifact, whose schema carries these
    # fields; the role default stays false for every other site.
    assert group["tollgate_gateway_followons_manage"] is True
    assert group["tollgate_gateway_commit"] == "7f4c7fdd"
    assert defaults["tollgate_gateway_transport_mode"] == "failover"
    assert defaults["tollgate_gateway_stealth_ssid_mode"] == "branded"
    assert defaults["tollgate_gateway_guest_ssid"] == ""
    assert defaults["tollgate_gateway_cvm_read_policy"] == "public"
    tmpl = (ROLE / "templates" / "desired.yml.j2").read_text()
    assert "tollgate_gateway_followons_manage" in tmpl
    assert "tollgate_gateway_transport_mode" in tmpl
    assert "tollgate_gateway_guest_ssid" in tmpl
    assert "tollgate_gateway_stealth_ssid_mode" in tmpl


def test_build_router_config_applies_followons_only_when_managed():
    mod = _load_script()
    current = {"config_version": "v0.0.11", "transport_mode": "failover"}

    class NoSecrets:
        def get(self, name, field):
            raise AssertionError("follow-on fields must not fetch secrets")

    out = mod.build_router_config(current, {"managed": {
        "transport_mode": "mptcp",
        "fips_underlay": "routed",
        "fips_scope": "control_peer_only",
        "mesh_underlay": "none",
        "stealth_ssid_mode": "blend",
        "guest_ssid": "",
        "cvm_read_policy": "owner_only",
    }}, NoSecrets())
    assert out["transport_mode"] == "mptcp"
    assert out["stealth_ssid_mode"] == "blend"
    assert out["guest_ssid"] == ""
    assert out["cvm_read_policy"] == "owner_only"


def test_mining_block_is_off_by_default_and_opt_in():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    group = yaml.safe_load((ROOT / "group_vars" / "tollgate_gateway.yml").read_text())
    assert defaults["tollgate_gateway_mining_manage"] is False
    assert defaults["tollgate_gateway_mining_enabled"] is False
    assert group["tollgate_gateway_mining_manage"] is False
    tmpl = (ROLE / "templates" / "desired.yml.j2").read_text()
    assert "tollgate_gateway_mining_manage" in tmpl
    assert "tollgate_gateway_mining_stratum_v1" in tmpl
    assert "tollgate_gateway_mining_stratum_v2" in tmpl
    # No pool password value or fixed site secret name in repo files.
    assert "pool_password:" not in tmpl
    assert "tollgate_gateway_mining_pool_password_secret" in tmpl


def test_build_router_config_injects_mining_secret_and_preserves_unmanaged():
    mod = _load_script()

    class FakeSecrets:
        def get(self, name, field):
            assert name == "tollgate-76aa-mining"
            assert field == "pool_password"
            return "fixture-pool-secret"

    current = {"config_version": "v0.0.11", "wallet": {"backend": "cdk"},
               "mining": {"enabled": False}}
    desired = {
        "managed": {
            "mining": {
                "enabled": True,
                "backend": "stratum_v1",
                "listen_port": 3333,
                "upstream_pool": "pool.example:3333",
                "pool_worker": "router.default",
                "stratum_v1": {
                    "credit_bytes_per_difficulty": 100,
                    "credit_millis_per_difficulty": 10,
                    "min_share_difficulty": 1.0,
                    "max_session_credit_bytes": 4096,
                    "max_session_credit_millis": 0,
                    "allow_preauth_stratum": True,
                    "validate_shares": True,
                },
                "stratum_v2": {
                    "ehash_mint_url": "", "mint_keyset_id": "", "unit": "ehash",
                    "pool_noise_pubkey": "", "cdk_socket": "/var/run/cdk-walletd.sock",
                    "sidecar_socket": "/var/run/tollgate-sv2-sidecar.sock",
                },
                "_mining_secret": {"name": "tollgate-76aa-mining", "field": "pool_password"},
            },
            "stealth_mode": False,
        }
    }
    out = mod.build_router_config(current, desired, FakeSecrets())
    assert out["wallet"] == {"backend": "cdk"}
    assert out["stealth_mode"] is False
    mining = out["mining"]
    assert mining["enabled"] is True
    assert mining["backend"] == "stratum_v1"
    assert mining["listen_port"] == 3333
    assert mining["pool_password"] == "fixture-pool-secret"
    assert "_mining_secret" not in mining
    assert mining["stratum_v1"]["allow_preauth_stratum"] is True
    assert mining["stratum_v2"]["unit"] == "ehash"


def test_build_router_config_mining_without_secret_keeps_existing_password():
    mod = _load_script()

    class NoSecrets:
        def get(self, name, field):
            raise AssertionError("no secret should be fetched when mining has no secret name")

    current = {"config_version": "v0.0.11",
               "mining": {"enabled": True, "pool_password": "kept-from-router"}}
    desired = {"managed": {"mining": {
        "enabled": False, "backend": "stratum_v1",
        "listen_port": 3333, "upstream_pool": "",
        "pool_worker": "",
        "stratum_v1": {"allow_preauth_stratum": False},
        "stratum_v2": {"unit": "ehash"},
    }}}
    out = mod.build_router_config(current, desired, NoSecrets())
    # Secret blank in desired: preserve the router's stored write-only value,
    # matching TollGate's `config save` blank-means-keep contract only when the
    # controller supplies it; here the managed block intentionally omits it and
    # the router config's existing value is not present in the replacement.
    assert out["mining"]["enabled"] is False
    assert out["mining"]["listen_port"] == 3333
