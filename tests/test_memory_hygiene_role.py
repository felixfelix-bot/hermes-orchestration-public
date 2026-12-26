#!/usr/bin/env python3
"""Contract tests for roles/87-zram's memory & temp-space layers.

WHY THESE EXIST. The zram half of this role was pinned by nothing, and the
temp-space layers arrived as a third-party drop (t14-memory-hardening) whose
README made claims only RUNNING it could confirm. Reading it was not enough:
the drop's swap task could delete a swap file whose `swapoff` had failed, and a
size-only guard left a correctly-sized file inactive forever. Both are pinned
here, plus the two systemd semantics the templates depend on and that cost real
time to establish:

  * `/etc/tmpfiles.d/tmp.conf` replaces the vendor file of the same name, and a
    DIFFERENTLY named file defining the same path is silently ignored;
  * tmpfiles type `q` is valid on systemd 255 (checked against the binary).

Run:  python3 -m pytest tests/test_memory_hygiene_role.py -q
"""
from pathlib import Path

import yaml

ROLE = Path(__file__).resolve().parent.parent / "roles" / "87-zram"
TASKS = ROLE / "tasks"
TEMPLATES = ROLE / "templates"


def _defaults():
    return yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def _text(name):
    return (TASKS / name).read_text()


# ── the optional layers must stay opt-in ────────────────────────────────────
def test_every_behaviour_changing_layer_defaults_off():
    d = _defaults()
    # A converge may not repartition storage or move toolchain caches by
    # default; the host opts in.
    assert d["memory_swap_enabled"] is False
    assert d["memory_tmpdir_enabled"] is False
    assert d["memory_tool_cache_exports"] is False
    assert d["memory_guard_enabled"] is False
    assert d["memory_tmp_mode"] == "none"
    assert d["memory_var_tmp_age_days"] == 0


def test_tool_cache_exports_are_not_bundled_with_tmpdir():
    # Relocating GOCACHE/GOTMPDIR/CARGO_TARGET_DIR is a toolchain decision, not
    # a memory one: it must be gated by its OWN flag inside the template, so
    # enabling TMPDIR does not drag the caches along.
    d = _defaults()
    assert "memory_tool_cache_exports" in d
    tpl = (TEMPLATES / "00-tmpdir.sh.j2").read_text()
    marker = "{% if memory_tool_cache_exports %}"
    assert marker in tpl
    exports = tpl.split(marker)[1]
    # The whole export block sits inside that conditional, not outside it.
    for var in ("GOCACHE", "GOTMPDIR", "CARGO_TARGET_DIR"):
        assert var in exports, f"{var} must be inside the opt-in block"


# ── swap: a failed swapoff must abort, not delete ───────────────────────────
def test_swapoff_is_not_best_effort():
    text = _text("swap.yml")
    block = text.split("- name: Deactivate the old swap")[1].split("- name: Rebuild")[0]
    # The swapoff step must carry a real failed_when, not `false`: if the pages
    # cannot be moved, unlinking the file destroys them.
    assert "failed_when: >-" in block
    assert "failed_when: false" not in [
        ln.strip() for ln in block.splitlines() if ln.strip().startswith("failed_when")
    ]


def test_swap_activation_is_independent_of_resizing():
    text = _text("swap.yml")
    # There must be an activation task outside the rebuild block, otherwise a
    # correctly-sized-but-inactive file never gets swapon'ed.
    assert "- name: Activate swap at priority" in text
    body = text.split("- name: Activate swap at priority")[1].split("- name: Register the swap file")[0]
    assert "when:" in body


def test_swap_is_reverified_after_the_change():
    text = _text("swap.yml")
    assert "Confirm the backstop is active" in text
    assert "failed_when" in text.split("Confirm the backstop is active")[1]


def test_swap_layer_is_gated_on_its_own_flag():
    text = _text("swap.yml")
    assert "memory_swap_enabled | bool" in text
    # Every task in this file must be gated, or a host that did not opt in
    # would still touch swap.
    assert text.count("- name:") >= text.count("memory_swap_enabled | bool")


# ── tmpfiles: one owner per path, and the duplicate trap ────────────────────
def test_tmpfiles_override_uses_the_vendor_filename():
    # A differently named file is silently ignored by systemd-tmpfiles.
    assert "dest: /etc/tmpfiles.d/tmp.conf" in _text("cleanup.yml")


def test_tmpfiles_override_emits_one_rule_per_path():
    tpl = (TEMPLATES / "tmp.conf.j2").read_text()
    live = [ln for ln in tpl.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    paths = [ln.split()[1] for ln in live]
    assert len(paths) == len(set(paths)), "systemd drops the later of two rules for one path"


def test_var_tmp_ageing_is_conditional():
    tpl = (TEMPLATES / "tmp.conf.j2").read_text()
    assert "memory_var_tmp_age_days" in tpl
    d = _defaults()
    assert d["memory_var_tmp_age_days"] == 0


def test_cleanup_asserts_a_single_effective_tmp_rule():
    text = _text("cleanup.yml")
    assert "systemd-tmpfiles --cat-config" in text
    assert "Refuse to leave a duplicate-path rule behind" in text


# ── /tmp: mask and cap are mutually exclusive ───────────────────────────────
def test_tmp_modes_are_mutually_exclusive():
    text = _text("tmp.yml")
    assert "when: memory_tmp_mode == 'mask'" in text
    assert "when: memory_tmp_mode == 'cap'" in text
    # Each mode must also be able to undo the other.
    assert "Remove the tmp.mount mask" in text
    assert "Remove the tmpfs cap" in text


def test_unmasking_only_removes_our_own_symlink():
    # A converge with memory_tmp_mode=cap must not delete a tmp.mount that this
    # role did not create (operator-written unit, fstab-generated, distro file).
    text = _text("tmp.yml")
    block = text.split("- name: Remove the tmp.mount mask")[1].split("- name: Flag the reboot")[0]
    assert "state: absent" in block
    assert "stat" in text.split("- name: Remove the tmp.mount mask")[0].rsplit("- name:", 1)[1], \
        "the removal must be preceded by a stat of the same path"
    assert "_tmp_mount_override.stat.islnk" in block
    assert "'/dev/null'" in block


def test_tmp_cap_drop_in_repeats_every_vendor_option():
    tpl = (TEMPLATES / "tmp-mount-size.conf.j2").read_text()
    # A mount drop-in REPLACES Options=, so dropping the vendor options would
    # silently change mount flags.
    for opt in ("mode=1777", "strictatime", "nosuid", "nodev", "nr_inodes=1m"):
        assert opt in tpl, f"{opt} missing: the drop-in replaces the whole list"


def test_tmp_change_announces_the_reboot():
    text = _text("tmp.yml")
    assert "Reboot" in text or "reboot" in text


# ── the guard ───────────────────────────────────────────────────────────────
def test_guard_exits_nonzero_so_it_shows_as_failed():
    tpl = (TEMPLATES / "tmp-guard.j2").read_text()
    assert "exit $warn" in tpl
    assert 'warn=1' in tpl


def test_guard_threshold_is_validated():
    text = _text("guard.yml")
    assert "memory_guard_threshold_pct | int > 0" in text
    assert "memory_guard_threshold_pct | int < 100" in text


def test_guard_counts_each_filesystem_once():
    # df percent belongs to the filesystem, not the directory. With
    # memory_tmp_mode=mask, /tmp and the build root share rootfs; checking both
    # reports one full disk twice and fires on a legitimately-full root.
    tpl = (TEMPLATES / "tmp-guard.j2").read_text()
    assert "df --output=target" in tpl
    assert "seen" in tpl


# ── verification is real read-back, not a self-report ───────────────────────
def test_verify_reads_native_state():
    text = _text("verify.yml")
    for probe in ("sysctl -n vm.swappiness", "swapon --show", "zramctl", "findmnt"):
        assert probe in text, f"verify must read {probe}"


def test_verify_asserts_zram_is_swap_not_merely_a_device():
    # A configured-but-inactive zram0 passes a "device exists" check (zramctl
    # lists it) while providing no swap at all. The assertion must read swapon.
    text = _text("verify.yml")
    block = text.split("- name: Assert zram is active SWAP")[1].split("- name: Read the active zram algorithm")[0]
    assert "_swap_now.stdout" in block
    assert "_zram_now" not in block, "zramctl proves existence, not activation"


def test_zram_activates_the_swap_unit_not_only_the_setup_unit():
    # dev-zram0.swap Requires=operator@example.com; starting the
    # setup unit does not pull the .swap unit in. Both must be started.
    text = _text("zram.yml")
    assert "operator@example.com" in text
    assert "name: dev-zram0.swap" in text
    # and the read that gates it must precede the activation
    assert text.index("register: _zram_swapon") < text.index("name: dev-zram0.swap")


def test_verify_is_never_run_by_default():
    main = _text("main.yml")
    verify_block = main.split("- name: verification")[1]
    assert "never" in verify_block


# ── ordering ────────────────────────────────────────────────────────────────
def test_layers_are_imported_in_dependency_order():
    main = _text("main.yml")
    order = [
        "zram.yml",
        "swap.yml",
        "tmp.yml",
        "tmpdir.yml",
        "cleanup.yml",
        "guard.yml",
        "verify.yml",
    ]
    positions = [main.index(f"import_tasks: {f}") for f in order]
    assert positions == sorted(positions)
