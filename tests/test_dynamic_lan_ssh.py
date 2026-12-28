#!/usr/bin/env python3
"""Contract and unit tests for dynamic local-LAN SSH policy.

The reconciler must keep FIPS as the durable management path.  In observe mode
it reports a candidate and changes no firewall state; enforcement only owns its
explicitly named UFW rule and never broadens beyond an approved RFC1918 /24.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "01-node-hardening"
SCRIPT = ROLE / "files" / "reconcile_dynamic_lan_ssh.py"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS = (ROLE / "defaults" / "main.yml").read_text()


def run_script(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


def test_defaults_are_observe_only_and_narrow():
    assert "hardening_dynamic_lan_ssh_enabled: false" in DEFAULTS
    assert "hardening_dynamic_lan_ssh_enforce: false" in DEFAULTS
    assert "hardening_dynamic_lan_ssh_min_prefixlen: 24" in DEFAULTS
    assert "hardening_dynamic_lan_ssh_max_prefixlen: 24" in DEFAULTS


def test_role_installs_dispatcher_timer_and_script_without_replacing_fips_rule():
    for required in (
        "reconcile_dynamic_lan_ssh.py",
        "hermes-dynamic-lan-ssh.service",
        "hermes-dynamic-lan-ssh.timer",
        "NetworkManager/dispatcher.d/90-hermes-dynamic-lan-ssh",
        "enabled: true",
        "state: started",
        "Validate dynamic LAN SSH policy",
        "hardening_dynamic_lan_ssh_min_prefixlen | int >= 24",
    ):
        assert required in TASKS
    assert "Allow all traffic on the FIPS mesh interface" in TASKS


def test_enforcement_retires_only_the_static_broad_lan_baseline():
    assert "Remove retired static broad LAN management rule" in TASKS
    assert "hardening_dynamic_lan_ssh_enforce | bool" in TASKS
    assert "from_ip: \"{{ hardening_lan_cidr }}\"" in TASKS
    assert "hardening_ssh_port" not in TASKS.split("Remove retired static broad LAN management rule", 1)[1].split("Allow inbound FIPS transports", 1)[0]


def test_dispatcher_starts_the_oneshot_service_on_relevant_nm_events():
    dispatcher = (ROLE / "templates" / "90-hermes-dynamic-lan-ssh.j2").read_text()
    assert '"$2" = "up"' in dispatcher
    assert '"$2" = "dhcp4-change"' in dispatcher
    assert "systemctl start hermes-dynamic-lan-ssh.service" in dispatcher
    assert "try-restart" not in dispatcher


def _task(name_fragment: str) -> dict:
    import yaml
    tasks = yaml.safe_load(TASKS)
    for task in tasks:
        if name_fragment in str(task.get("name", "")):
            return task
    raise AssertionError(f"no task matching {name_fragment!r}")


def test_systemd_start_tasks_are_gated_out_of_check_mode():
    """deploy.sh's mandatory --check cannot start units it did not create.

    The timer/service templates are not written under --check, so an ungated
    systemd task fails "Could not find the requested service" before apply.
    """
    for fragment in (
        "Enable dynamic LAN SSH reconciler timer",
        "Run dynamic LAN SSH reconciler after role installation",
    ):
        task = _task(fragment)
        when = task.get("when")
        conditions = when if isinstance(when, list) else [when]
        assert "not ansible_check_mode" in [str(c).strip() for c in conditions], (
            f"{fragment!r} must be gated on not ansible_check_mode; got {when!r}"
        )
        assert "hardening_dynamic_lan_ssh_enabled | bool" in [str(c).strip() for c in conditions]


def test_node-a_is_observe_only_canary_not_enforcement():
    host_vars = (ROOT / "host_vars" / "node-a.yml").read_text()
    assert "hardening_dynamic_lan_ssh_enabled: true" in host_vars
    assert "hardening_dynamic_lan_ssh_enforce: false" in host_vars
    assert 'hardening_dynamic_lan_ssh_interfaces: ["enp0s31f6"]' in host_vars


def test_private_24_candidate_is_reported_in_observe_mode_without_commands():
    result = run_script(
        "--address", "192.0.2.97.200/24", "--interface", "enp0s31f6", "--observe"
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload == {
        "action": "observe",
        "candidate": "192.0.2.97.0/24",
        "interface": "enp0s31f6",
        "reason": "valid_candidate",
    }


def test_rejects_non_private_or_broad_or_disallowed_interface():
    cases = (
        ("8.8.8.8/24", "enp0s31f6", "non_private"),
        ("192.0.2.97.200/16", "enp0s31f6", "prefix_outside_policy"),
        ("192.0.2.97.200/24", "fips0", "interface_not_allowed"),
    )
    for address, interface, reason in cases:
        result = run_script("--address", address, "--interface", interface, "--observe")
        assert result.returncode == 2
        payload = json.loads(result.stdout)
        assert payload["action"] == "refuse"
        assert payload["reason"] == reason


def test_enforcement_replaces_only_the_prior_recorded_dynamic_rule(tmp_path: Path):
    calls = tmp_path / "ufw-calls.jsonl"
    fake_ufw = tmp_path / "ufw"
    fake_ufw.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\" >> \"$HERMES_TEST_UFW_CALLS\"\n"
    )
    fake_ufw.chmod(0o755)
    state_file = tmp_path / "state" / "rule.json"
    state_file.parent.mkdir()
    state_file.write_text(json.dumps({"interface": "enp0s31f6", "cidr": "192.0.2.2.0/24"}))
    env = os.environ | {
        "HERMES_DYNAMIC_LAN_SSH_UFW": str(fake_ufw),
        "HERMES_TEST_UFW_CALLS": str(calls),
    }
    result = run_script(
        "--address", "192.0.2.97.200/24", "--interface", "enp0s31f6", "--enforce",
        "--state-file", str(state_file), env=env,
    )
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == [
        "delete allow in on enp0s31f6 from 192.0.2.2.0/24 to any port 22 proto tcp",
        "allow in on enp0s31f6 from 192.0.2.97.0/24 to any port 22 proto tcp",
    ]
    assert json.loads(state_file.read_text()) == {
        "interface": "enp0s31f6", "cidr": "192.0.2.97.0/24"
    }


def test_enforcement_dry_run_owns_only_one_exact_rule():
    result = run_script(
        "--address", "192.0.2.97.200/24", "--interface", "enp0s31f6", "--enforce", "--dry-run"
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["action"] == "would_apply"
    assert payload["candidate"] == "192.0.2.97.0/24"
    assert payload["rule"] == [
        "allow", "in", "on", "enp0s31f6", "from", "192.0.2.97.0/24",
        "to", "any", "port", "22", "proto", "tcp",
    ]
