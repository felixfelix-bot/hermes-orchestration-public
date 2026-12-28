"""Contracts for the 2026-12-13 egress DNS / OMR recurrence rollout."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_dns_canary_is_installed_by_the_role():
    tasks = (ROOT / "roles/86-egress-dns-pin/tasks/main.yml").read_text()
    defaults = (ROOT / "roles/86-egress-dns-pin/defaults/main.yml").read_text()
    assert "hermes-egress-dns-canary.timer" in tasks
    assert "egress_dns_canary.py" in tasks
    assert "fleet_egress_dns_canary_enabled: true" in defaults
    assert (ROOT / "roles/86-egress-dns-pin/templates/hermes-egress-dns-canary.service.j2").is_file()
    assert (ROOT / "roles/86-egress-dns-pin/templates/hermes-egress-dns-canary.timer.j2").is_file()


def test_fleet_wide_dns_pin_rollout():
    for host in ("node-g", "node-a", "node-e"):
        text = (ROOT / f"host_vars/{host}.yml").read_text()
        assert "fleet_egress_dns_pin_enabled: true" in text, host
    play = (ROOT / "playbook-egress-dns-pin.yml").read_text()
    assert "hosts: hermes" in play
    assert "86-egress-dns-pin" in play


def test_omr_canary_role_is_wired_and_opt_in():
    role = ROOT / "roles/86-mt6000-omr-canary"
    assert (role / "tasks/main.yml").is_file()
    assert (role / "templates/hermes-mt6000-omr-canary.service.j2").is_file()
    assert (role / "templates/hermes-mt6000-omr-canary.timer.j2").is_file()
    defaults = (role / "defaults/main.yml").read_text()
    assert "mt6000_omr_canary_enabled: false" in defaults
    assert "mt6000_omr_canary_status_file" in defaults
    assert "mt6000_omr_canary_enabled: true" in (ROOT / "host_vars/node-a.yml").read_text()
    assert "mt6000_omr_canary_enabled: false" in (ROOT / "host_vars/node-f.yml").read_text()
    play = (ROOT / "playbook-mt6000-omr-canary.yml").read_text()
    assert "hosts: hermes" in play
    assert "86-mt6000-omr-canary" in play
    node = (ROOT / "playbook-node.yml").read_text()
    assert "86-mt6000-omr-canary" in node


def test_fleet_health_exposes_both_canaries():
    body = (ROOT / "scripts/fleet/fleet_component_health.py").read_text()
    assert "def probe_egress_dns" in body
    assert "def probe_omr_auth" in body
    assert '"egress_dns": probe_egress_dns' in body
    assert '"omr_auth": probe_omr_auth' in body
    dashboard = (ROOT / "scripts/fleet/build_fleet_dashboard.py").read_text()
    assert "egress_dns" in dashboard
    assert "omr_auth" in dashboard


def test_canary_is_read_only_and_fails_closed():
    body = (ROOT / "scripts/fleet/egress_dns_canary.py").read_text()
    assert "--dry-run" in body
    assert "timer_inactive" in body
    assert "pin_service_failed" in body
    assert "probe_unresolved" in body
    assert "pin_not_applied" in body


def test_operator_laptop_is_opted_in_locally_only():
    host_vars = (ROOT / "host_vars/t14.yml").read_text()
    assert "fleet_egress_dns_pin_enabled: true" in host_vars
    play = (ROOT / "playbook-egress-dns-pin-local.yml").read_text()
    assert "connection: local" in play
    assert "fleet_egress_dns_pin_enabled: true" in play
    assert "86-egress-dns-pin" in play
    # T14 must stay out of the fleet node group (egress-only contract).
    inv = (ROOT / "inventory.ini").read_text()
    hermes = inv.split("[hermes]", 1)[1].split("\n[", 1)[0]
    assert "t14" not in {line.split()[0] for line in hermes.splitlines() if line.strip()}


def test_make_targets_exist():
    makefile = (ROOT / "Makefile").read_text()
    assert "egress-dns-local:" in makefile
    assert "mt6000-omr-auth-canary:" in makefile


def test_omr_auth_canary_checks_the_incident_signals():
    body = (ROOT / "scripts/fleet/mt6000_omr_auth_canary.py").read_text()
    assert "shadowsocks-rust.sss0.password" in body
    assert "password_parts" in body
    assert "get_config" in body
    assert "socks5-hostname" in body
    assert "ifconfig.me" in body
    assert "get_config=1" in body  # --repair path


def test_plan_document_exists():
    doc = ROOT / "docs/PLAN-egress-dns-recurrence-2026-12-13.md"
    assert doc.is_file()
    text = doc.read_text()
    for needle in ("Checklist", "Live rollout", "Rollback", "OMR"):
        assert needle in text, needle
