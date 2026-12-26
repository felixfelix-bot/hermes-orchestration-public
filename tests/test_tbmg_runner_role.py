#!/usr/bin/env python3
"""Contract tests for roles/86-tbmg-runner (the TBMG Trust Pipeline runner).

The runner is the CI host that builds the tollgate module, drives the OpenWrt
VM lab and reaches the physical bench through the elected router-bench gateway
over fips (ADR-018). It must be provisioned from the repo — a hand-registered
runner drifts, and a shared key would over-grant a CI host.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "86-tbmg-runner"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS_RAW = (ROLE / "tasks" / "main.yml").read_text()
TASKS = yaml.safe_load(TASKS_RAW)
PLAYBOOK = (ROOT / "playbook-tbmg-runner.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()


def _tasks():
    out = []

    def walk(ts):
        for t in ts:
            if isinstance(t, dict):
                out.append(t)
                walk(t.get("block", []))

    walk(TASKS)
    return out


def _find(fragment):
    for t in _tasks():
        if fragment.lower() in (t.get("name") or "").lower():
            return t
    raise AssertionError(f"no task matching {fragment!r}")


def test_role_layout():
    for rel in ("defaults/main.yml", "tasks/main.yml", "README.md"):
        assert (ROLE / rel).exists(), rel


def test_runner_release_is_pinned_with_a_checksum():
    assert DEFAULTS["tbmg_runner_version"] == "2.338.0"
    assert "latest" not in DEFAULTS["tbmg_runner_url"]
    assert DEFAULTS["tbmg_runner_url"].startswith(
        "https://github.com/actions/runner/releases/download/v"
    )
    assert len(DEFAULTS["tbmg_runner_sha256"]) == 64
    dl = _find("Download the pinned actions-runner")
    assert "sha256:" in dl["ansible.builtin.get_url"]["checksum"]


def test_runner_registers_to_the_right_repo_and_labels():
    assert DEFAULTS["tbmg_runner_repo"] == "OpenTollGate/tollgate-module-basic-go"
    assert "tbmg" in DEFAULTS["tbmg_runner_labels"]
    cfg = _find("Configure the runner")
    argv = cfg["ansible.builtin.command"]["argv"]
    assert "--labels" in argv
    assert any("tbmg_runner_labels" in str(a) for a in argv)


def test_registration_token_is_minted_not_stored():
    mint = _find("Mint a runner registration token")
    argv = mint["ansible.builtin.command"]["argv"]
    assert argv[0] == "gh"
    assert any("registration-token" in str(a) for a in argv)
    assert mint.get("no_log") is True
    # no classic PAT / bearer token literal is committed
    assert "ghp_" not in TASKS_RAW
    assert "Bearer " not in TASKS_RAW


def test_gateway_uses_a_dedicated_per_machine_key():
    key = DEFAULTS["tbmg_runner_gateway_key"]
    assert "id_tbmg_gateway" in key
    assert "id_fleet" not in key
    gen = _find("Generate the dedicated gateway keypair")
    assert gen["ansible.builtin.command"]["argv"][0] == "ssh-keygen"


def test_playbook_installs_runner_then_authorizes_gateway_key():
    assert "86-tbmg-runner" in PLAYBOOK
    assert "authorized_key" in PLAYBOOK
    assert "router_bench" in PLAYBOOK
    assert "tbmg_gateway_pubkey" in PLAYBOOK


def _group_members(name: str) -> list[str]:
    body = INVENTORY.split(f"[{name}]", 1)[1].split("[", 1)[0]
    return [
        ln.strip()
        for ln in body.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]


def test_inventory_group_lists_only_the_runner():
    # [tbmg_runners] carries exactly the TBMG build VPS ...
    assert _group_members("tbmg_runners") == ["node-c"]
    # ... and does not STEAL members from [build_runners] (node-g stays put).
    assert "node-g" in _group_members("build_runners")


def test_no_assistant_attribution():
    for f in ROLE.rglob("*"):
        if f.suffix in (".yml", ".yaml", ".md"):
            assert "generated with" not in f.read_text(errors="ignore").lower()


def test_operator_supplied_token_overrides_the_mint():
    """The controller's gh account may lack repo-admin; an operator/supplied
    token must be able to stand in for the minted one."""
    assert "tbmg_registration_token" in DEFAULTS
    sel = _find("Select the registration token")
    assert "tbmg_registration_token" in str(sel)
