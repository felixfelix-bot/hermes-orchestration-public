#!/usr/bin/env python3
"""Contract tests for roles/92-ephemeral-buildbox + playbook-ephemeral-buildbox.yml.

Role 92 provisions an EPHEMERAL off-box build host (the VPS at
inr2.cashu.exchange) with the SAME build-dispatch contract as roles/79-build-runner,
so scripts/fleet/build-offload.sh can dispatch to it. It is deliberately NOT a
fleet node: no [hermes]/[fleet] membership, no durable identity.

Layers checked (config-as-code, not prose):
  * layout + pinned versions (in lockstep with 79) + fail-closed arch checksums
  * renders the vendors' real download asset names
  * versioned prefixes + forced symlinks; read-back after install
  * check-mode safety (deploy.sh runs a mandatory --check first)
  * a focused playbook that targets [ephemeral_runners] and bounces nothing
  * the ephemeral box is wired into build-offload.sh (with its ssh port)
  * it is NOT a fleet node (absent from [hermes]/[fleet]) and NOT in governance
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "92-ephemeral-buildbox"
REF_ROLE = ROOT / "roles" / "79-build-runner"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
REF_DEFAULTS = yaml.safe_load((REF_ROLE / "defaults" / "main.yml").read_text())
TASKS_YAML = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
RUNNER_HELPER = (ROLE / "files" / "hermes-build-run").read_text()
PLAYBOOK = (ROOT / "playbook-ephemeral-buildbox.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()
BUILD_OFFLOAD = (ROOT / "scripts" / "fleet" / "build-offload.sh").read_text()
GOVERNANCE = (ROOT / "playbook-governance.yml").read_text()


def _all_tasks() -> list[dict]:
    out: list[dict] = []

    def walk(tasks):
        for task in tasks:
            if isinstance(task, dict):
                out.append(task)
                if "block" in task:
                    walk(task["block"])

    walk(TASKS_YAML)
    return out


def _task(fragment: str) -> dict:
    for task in _all_tasks():
        if fragment.lower() in (task.get("name") or "").lower():
            return task
    raise AssertionError(f"no task matching {fragment!r}")


def _inventory_group(name: str) -> list[str]:
    lines = INVENTORY.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == f"[{name}]")
    except StopIteration:
        raise AssertionError(f"inventory has no [{name}] group")
    hosts: list[str] = []
    for ln in lines[start + 1:]:
        if ln.startswith("[") or ln.strip().startswith("#"):
            break
        if ln.strip():
            hosts.append(ln.split()[0])
    return hosts


# --------------------------------------------------------------------------- #
# layout + pins in lockstep with role 79
# --------------------------------------------------------------------------- #
def test_role_layout():
    for rel in ("defaults/main.yml", "tasks/main.yml",
                "files/hermes-build-run", "files/hermes-build-reap", "README.md"):
        assert (ROLE / rel).exists(), f"missing role file: {rel}"


def test_pins_are_in_lockstep_with_role_79():
    # Both roles dispatch through the same build-offload.sh, so a version skew
    # between them would make a green build on one runner unreproducible on the
    # other. Pin them equal.
    for key in ("build_runner_node_version", "build_runner_bun_version",
                "build_runner_node_sha256", "build_runner_bun_sha256",
                "build_runner_node_arch", "build_runner_bun_arch",
                "build_runner_root", "build_runner_prefix"):
        assert DEFAULTS[key] == REF_DEFAULTS[key], f"{key} drifted from role 79"


def test_versions_are_pinned_exactly():
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(DEFAULTS["build_runner_node_version"]))
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(DEFAULTS["build_runner_bun_version"]))
    assert "latest" not in (ROLE / "tasks" / "main.yml").read_text().lower()


def test_every_arch_has_both_checksums_and_uname_keys():
    uname_keys = {"x86_64", "aarch64"}
    for map_name in ("build_runner_node_arch", "build_runner_bun_arch",
                     "build_runner_node_sha256", "build_runner_bun_sha256"):
        assert set(DEFAULTS[map_name]) <= uname_keys, map_name
    assert set(DEFAULTS["build_runner_node_sha256"]) == set(DEFAULTS["build_runner_bun_sha256"])
    for sha in {**DEFAULTS["build_runner_node_sha256"], **DEFAULTS["build_runner_bun_sha256"]}.values():
        assert re.fullmatch(r"[0-9a-f]{64}", str(sha))


def test_unsupported_arch_fails_closed():
    task = _task("unsupported architecture")["ansible.builtin.assert"]
    that = " ".join(task["that"])
    assert "build_runner_node_sha256" in that and "build_runner_bun_sha256" in that
    assert "fail_msg" in task


def test_download_urls_and_checksums():
    text = (ROLE / "tasks" / "main.yml").read_text()
    assert "nodejs.org/dist/v{{ build_runner_node_version }}" in text
    assert "github.com/oven-sh/bun/releases" in text
    for task in _all_tasks():
        blob = str(task)
        if "get_url" in blob:
            assert "checksum" in blob, f"unpinned download: {task.get('name')}"
    # Never a piped install.
    assert "bun.sh/install" not in text and "curl | " not in text


def test_versioned_prefixes_and_forced_links():
    text = (ROLE / "tasks" / "main.yml").read_text()
    assert "build_runner_node_root" in text and "build_runner_bun_root" in text
    links = [t for t in _all_tasks()
             if t.get("ansible.builtin.file", {}).get("state") == "link"]
    assert links, "expected forced symlinks into the prefix"
    for t in links:
        assert t["ansible.builtin.file"]["force"] is True


def test_unpack_prereqs_and_read_back():
    pkgs = []
    for t in _all_tasks():
        p = t.get("ansible.builtin.package")
        if p:
            pkgs += list(p.get("name") or [])
    assert "unzip" in pkgs and "xz-utils" in pkgs
    probe = _task("Probe the installed toolchain")
    assert probe["changed_when"] is False
    assert "node" in str(probe) and "bun" in str(probe)


def _module_bodies() -> str:
    """Concatenate only the Ansible module arguments (not names/comments)."""
    parts = []
    for t in _all_tasks():
        for key, val in t.items():
            if key.startswith("ansible.") or key in {
                "command", "shell", "copy", "file", "get_url", "unarchive",
                "cron", "package", "debug", "assert",
            }:
                parts.append(str(val))
    return "\n".join(parts)


def test_check_mode_is_safe():
    # deploy.sh runs a mandatory --check before apply; every mutating task that
    # would fail on a fresh host in check mode (downloads/unarchive/probe) must
    # be guarded with `not ansible_check_mode`.
    text = (ROLE / "tasks" / "main.yml").read_text()
    assert "not ansible_check_mode" in text
    for frag in ("Install the pinned Node.js + Bun toolchain",
                 "Read the installed versions back"):
        task = _task(frag)
        assert task.get("when") == "not ansible_check_mode", f"{frag} not check-guarded"


def test_no_service_restarts():
    # Match module BODIES, not prose: the header comment legitimately says "no
    # service is restarted".
    body = _module_bodies()
    for forbidden in ("systemctl", "reboot", "restart"):
        assert forbidden not in body, f"a toolchain converge must not {forbidden}"


def test_helper_locks_the_declared_root():
    root = DEFAULTS["build_runner_root"]
    assert f"{root}/.lock" in RUNNER_HELPER
    assert "flock" in RUNNER_HELPER and "ionice" in RUNNER_HELPER


# --------------------------------------------------------------------------- #
# inventory + playbook wiring
# --------------------------------------------------------------------------- #
def test_ephemeral_group_exists_with_host_vars():
    assert _inventory_group("ephemeral_runners") == ["inr2"]
    m = re.search(r"^inr2 (.*)$", INVENTORY, re.M)
    assert m, "inr2 has no host vars line"
    line = m.group(1)
    assert "ansible_host=inr2.cashu.exchange" in line
    assert "ansible_port=22022" in line
    assert "ansible_user=ubuntu" in line
    assert "id_ephemeral_buildbox" in line


def test_ephemeral_box_is_not_a_fleet_node():
    # The whole point: it is a capability-scoped resource, never a [hermes]/[fleet]
    # member (no durable identity, no fleet roles, no roster entry).
    assert "inr2" not in _inventory_group("hermes")
    assert "inr2" not in _inventory_group("fleet")
    assert "inr2" not in _inventory_group("build_runners")


def test_dispatcher_lists_the_box_with_its_port():
    assert re.search(r'"inr2\|ubuntu@inr2\.cashu\.exchange\|[^|"]+\|22022"', BUILD_OFFLOAD), \
        "build-offload.sh must list inr2 with port 22022"
    # The dispatcher must actually honour a per-runner port.
    assert "runner_ssh_opts" in BUILD_OFFLOAD
    assert "-p $PORT" in BUILD_OFFLOAD or '-p "$PORT"' in BUILD_OFFLOAD


def test_playbook_targets_the_group_and_bounces_nothing():
    assert "hosts: ephemeral_runners" in PLAYBOOK
    assert "92-ephemeral-buildbox" in PLAYBOOK
    # Check executable lines only (comments legitimately mention "no restarts").
    code = "\n".join(ln for ln in PLAYBOOK.splitlines()
                     if not ln.strip().startswith("#"))
    for forbidden in ("restart", "systemctl", "reboot"):
        assert forbidden not in code, f"a toolchain converge must not {forbidden}"


def test_not_wired_into_governance_playbook():
    assert "92-ephemeral-buildbox" not in GOVERNANCE
    assert "playbook-ephemeral-buildbox" not in GOVERNANCE
