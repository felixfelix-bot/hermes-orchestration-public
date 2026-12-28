"""Tests for role 87-zram (2026-10-13).

Pins the zram contract: 50% RAM, zstd, priority 100 (the operator request),
self-gating on `zram_enabled`, wired into the node + dedicated playbooks, and
node-f opted in.
"""
from __future__ import annotations

import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/87-zram"


def test_defaults_are_50pct_zstd_prio100():
    d = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert d["zram_enabled"] is False  # opt-in only
    assert d["zram_percent"] == 50
    assert d["zram_algorithm"] == "zstd"
    assert d["zram_priority"] == 100
    assert d["zram_swappiness"] == 100


def test_tasks_render_zram_generator_conf_and_gate():
    # The device tasks live in tasks/zram.yml and are IMPORTED from main.yml
    # (2026-11-11 split). Read the file that owns them — asserting against
    # main.yml only ever pinned the import line, so the 50%-RAM/zstd/prio-100
    # contract silently stopped being checked when the file was split.
    #
    # The generator directive is `zram-size = ram * <percent> / 100`, so the
    # assertion is on the expression prefix plus the rendered percent, not on a
    # literal concatenation that the template never emits.
    tasks = yaml.safe_load((ROLE / "tasks/zram.yml").read_text())
    blob = "\n".join(yaml.safe_dump(t) for t in tasks)
    assert "/etc/systemd/zram-generator.conf" in blob
    assert "zram-size = ram *" in blob
    assert "{{ zram_percent }}" in blob
    assert "compression-algorithm" in blob
    assert "swap-priority" in blob
    # every device task is gated on the opt-in flag
    for t in tasks:
        if "zram-generator.conf" in yaml.safe_dump(t):
            assert "zram_enabled | bool" in yaml.safe_dump(t["when"])


def test_main_imports_every_layer():
    # The split is only safe if main.yml actually imports the moved files.
    main = (ROLE / "tasks/main.yml").read_text()
    for layer in ("zram", "swap", "tmp", "tmpdir", "cleanup", "guard", "verify"):
        assert f"import_tasks: {layer}.yml" in main, f"{layer}.yml is orphaned"


def test_playbooks_include_the_role():
    node = yaml.safe_load((ROOT / "playbook-node.yml").read_text())
    names = []
    for r in node[0]["roles"]:
        names.append(r if isinstance(r, str) else r.get("role"))
    assert "87-zram" in names
    zram_pb = yaml.safe_load((ROOT / "playbook-zram.yml").read_text())
    zr = zram_pb[0]["roles"][0]
    assert (zr if isinstance(zr, str) else zr["role"]) == "87-zram"


def test_node-f_opts_in():
    inv = (ROOT / "inventory.ini").read_text()
    line = next(l for l in inv.splitlines() if l.startswith("node-f "))
    assert "zram_enabled=true" in line
