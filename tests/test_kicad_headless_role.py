#!/usr/bin/env python3
"""Contract tests for the KiCad 9 headless fleet role."""
from pathlib import Path
import re
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "81-kicad-headless"
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
TASKS = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
PLAYBOOK = (ROOT / "playbook-kicad-headless.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()


def all_tasks():
    out=[]
    def walk(items):
        for item in items or []:
            if isinstance(item, dict):
                out.append(item)
                walk(item.get("block"))
    walk(TASKS)
    return out


def task(fragment):
    for item in all_tasks():
        if fragment.lower() in (item.get("name") or "").lower():
            return item
    raise AssertionError(f"missing task {fragment!r}")


def test_role_layout_and_playbook_wiring():
    assert (ROLE / "defaults/main.yml").exists()
    assert (ROLE / "tasks/main.yml").exists()
    assert "hosts: pcb_toolchain" in PLAYBOOK
    assert "81-kicad-headless" in PLAYBOOK
    assert "79-build-runner" not in PLAYBOOK
    assert "81-kicad-headless" not in (ROOT / "playbook-governance.yml").read_text()


def test_inventory_has_focused_pcb_toolchain_group():
    """The group must exist and be non-empty.

    This test previously pinned hosts == ["node-a", "node-b"], which was the state when
    the KiCad role was written. The fleet moved: node-f is now the host that actually runs
    kicad-cli 9.0.9 and pcbnew, and 681fc64a replaced the stale pair. Pinning hostnames
    turned a green test red for a change that was CORRECT, which teaches people to edit
    the test rather than read it.

    The invariant worth protecting is not WHICH hosts, it is that the group the KiCad
    playbook targets actually resolves to something. An empty or missing [pcb_toolchain]
    makes playbook-kicad-headless.yml match zero hosts and every converge a silent no-op
    -- the exact defect 681fc64a fixed.
    """
    assert "[pcb_toolchain]" in INVENTORY, "playbook targets a group that does not exist"
    section = INVENTORY.split("[pcb_toolchain]", 1)[1].split("[", 1)[0]
    hosts = [
        line.split()[0]
        for line in section.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert hosts, "[pcb_toolchain] is empty; the KiCad play would match zero hosts"
    for h in hosts:
        assert not h.startswith("#"), f"comment parsed as a host: {h}"


def test_package_is_pinned_to_kicad9_and_includes_cli_and_python_bindings():
    package = DEFAULTS["kicad_package"]
    assert package == "kicad"
    assert DEFAULTS["kicad_major_version"] == 9
    assert DEFAULTS["kicad_python"] == "/usr/bin/python3"
    install = task("Install KiCad")
    names = install["ansible.builtin.apt"]["name"]
    assert "{{ kicad_package }}" in names
    # `latest`, NOT `present`. Stock Ubuntu ships kicad 7.x, so `present` short-circuits
    # ("ok", changed=0) and never upgrades to the 9.x the PPA provides -- measured on node-g
    # (noble): PPA candidate 9.0.9~ubuntu24.04.1, installed stock build 7.0.11. This
    # assertion previously demanded `present`, i.e. it pinned the exact bug that kept the
    # fleet on KiCad 7 while the role claimed to install 9.
    assert install["ansible.builtin.apt"]["state"] == "latest", (
        "present short-circuits on stock kicad 7.x and never reaches 9.x"
    )
    # kicad-libraries is REQUIRED, not optional. It is the meta-package pulling
    # kicad-symbols, kicad-footprints and kicad-packages3d; without packages3d there is no
    # /usr/share/kicad/3dmodels and `kicad-cli pcb render` emits a plausible-looking but
    # WRONG image with no component bodies. This assertion used to demand the install list
    # be exactly ["{{ kicad_package }}"], so it failed on the fix that added the
    # dependency. Assert the dependency is present rather than forbidding additions.
    assert "kicad-libraries" in names, "without packages3d, pcb render silently omits bodies"


def test_role_fails_closed_on_non_debian_and_wrong_major():
    assert task("Debian or Ubuntu") ["ansible.builtin.assert"]["that"]
    verify = task("Verify KiCad major version")
    body = str(verify)
    assert "kicad_major_version" in body
    assert "kicad_cli" in body
    assert "failed_when" in verify


def test_post_install_probe_checks_cli_and_pcbnew():
    probe = task("Verify the installed headless toolchain")
    body = str(probe)
    assert "kicad_cli" in body
    assert "pcbnew" in body
    assert probe["changed_when"] is False
    assert probe["failed_when"] is not False


def test_probe_does_not_require_gui_or_display():
    text = (ROLE / "tasks/main.yml").read_text().lower()
    for forbidden in ("kicad", "xvfb", "display=", "systemctl", "reboot"):
        if forbidden == "kicad":
            continue
        assert forbidden not in text
