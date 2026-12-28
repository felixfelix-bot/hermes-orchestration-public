#!/usr/bin/env python3
"""Every `hosts:` in a playbook must resolve to a real inventory group or host.

THE DEFECT CLASS THIS EXISTS FOR. An Ansible play whose `hosts:` names a group
that does not exist matches ZERO hosts. `ansible-playbook` prints
`[WARNING]: Could not match supplied host pattern, ignoring: <name>` and then
exits 0. Combined with `--limit`, the converge logs a short, green-looking run
having changed nothing at all — rc=0 is not success.

Three measured instances in this repo:

2026-11-08: playbook-kicad-headless.yml declared `hosts: pcb_toolchain` and NO
SUCH GROUP EXISTED. Every "converge" was a silent no-op (fixed in 681fc64a).

2026-11-13: playbook-live-router.yml declared `hosts: fleet`. `fleet` contains
only node-b and node-a; node-f — the node that actually runs zai-proxy — is in
[hermes]. `converge_request.sh ... --limit node-f` therefore matched NOTHING and
the converge logged `ok ... 7s` having changed nothing. A stale
lane_capacity.json survived five weeks of "successful" converges that way.

2026-11-30: the same `hosts: fleet` defect in playbook-provider-probe.yml, so
the merged gen_ts stamp for the generation latch never reached node-f.

scripts/deploy.sh now FAILS a void run, turning a silent no-op into a red
converge — but that costs a 10-minute converge to discover. These tests catch
the mismatch statically, offline, in under a second.

TWO LAYERS, because neither alone is sufficient:

  * test_every_playbook_targets_a_real_group — the general net. Catches the
    2026-11-08 class (a group that does not exist at all) in ANY playbook.
    It can NOT catch the 2026-11-13/30 class: `fleet` does exist, it just does
    not contain the node the play is written for.
  * test_damage_causing_playbooks_target_hermes — pins the two node-level
    playbooks whose mis-targeting caused measured production damage. `hosts:
    fleet` is not automatically wrong (see KNOWN_NARROW); for these two it is.

SCOPE of the fleet allowlist — deliberately narrow, on purpose.

`hosts: fleet` is NOT automatically wrong. Six playbooks use it as a *focused*
play invoked with an explicit `--limit <node>` (router-lan-share,
config-as-code, repo-first, repo-consolidation, adb-tunnel,
router-lan-share-client). Re-targeting those to `hosts: hermes` would widen a
deployment to seven nodes to fix a targeting bug — a far larger change than the
bug itself. They are listed in KNOWN_NARROW with that reasoning and flagged for
a separate audit; this test does not bless them, it declines to change them by
assertion. What it enforces: the two playbooks that caused measured damage
target `hosts: hermes`, and no NEW playbook joins the fleet-narrow set
unnoticed.

Fast and offline by construction: it reads files, starts no process, and never
invokes ansible.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Every inventory the repo ships. A group needs to exist in ONE of them: the
# router plays target groups that live in the dedicated router inventory, and
# holding them to inventory.ini would fail on groups that are real.
INVENTORIES = tuple(sorted(REPO.glob("inventory*.ini")))

# Implicit Ansible patterns, valid without appearing in any inventory.
IMPLICIT = frozenset({"all", "localhost", "ungrouped"})

# Playbooks that legitimately declare `hosts: fleet` and are run with an explicit
# --limit. Each entry MUST state why, so widening one is a deliberate act.
KNOWN_NARROW: dict[str, str] = {
    "playbook-adb-tunnel.yml":
        "pairs one driver host with one emulator host; run with --limit",
    "playbook-config-as-code.yml":
        "runtime manifest/gate; run with --limit on the node being converged",
    "playbook-repo-consolidation.yml":
        "safe on any node, no-ops where repos are absent; run with --limit",
    "playbook-repo-first.yml":
        "Phase L drift auditor; run with --limit node-a",
    "playbook-router-lan-share-client.yml":
        "repoints specific clients at CW's share; run with --limit",
    "playbook-router-lan-share.yml":
        "serves the share from one node; run with --limit node-a",
}

# Playbooks whose mis-targeting caused measured production damage. Never regress.
DAMAGE_CAUSED: tuple[str, ...] = (
    "playbook-live-router.yml",      # 5 weeks of false-green converges
    "playbook-provider-probe.yml",   # live probe stale at 2026-10-30
)

_SECTION = re.compile(r"^\[([^\]]+)\]$")
_HOSTS = re.compile(r"^\s*hosts:\s*(.+?)\s*$")


def _inventory_groups() -> dict[str, list[str]]:
    """{group name -> member hosts} across every inventory the repo ships.

    `[group:vars]` declares the group `group` (an empty group, legitimately);
    `[group:children]` likewise. The suffix is a section type, never part of
    the name — so `[all:vars]` must not be read as a group named `all:vars`.
    """
    groups: dict[str, list[str]] = {}
    for inv in INVENTORIES:
        cur: str | None = None
        for line in inv.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith(";"):
                continue
            m = _SECTION.match(s)
            if m:
                name, _, kind = m.group(1).partition(":")
                if kind and kind not in ("vars", "children"):
                    cur = None
                    continue
                cur = name
                groups.setdefault(name, [])
                continue
            if cur is None:
                continue
            token = s.split()[0]
            if "=" not in token:
                groups[cur].append(token)
    return groups


def _inventory_names() -> tuple[set[str], set[str]]:
    """(group names, host names) — the set of patterns that resolve."""
    groups = _inventory_groups()
    return set(groups), {h for members in groups.values() for h in members}


def _declared_hosts(path: Path) -> list[str]:
    """Active `hosts:` values, ignoring YAML comment lines.

    An inline `# comment` is stripped, and a value may be a pattern list
    (`a:b`) or comma-separated set (`a,b`).
    """
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = _HOSTS.match(line.split(" #", 1)[0])
        if m:
            out.append(m.group(1).strip().strip("\"'"))
    return out


def _patterns(value: str) -> list[str]:
    return [p for p in re.split(r"[,:]", value) if p and p != "!"]


def test_inventories_are_discovered():
    """Guard the guard: a rename that empties this list must fail loudly."""
    assert INVENTORIES, "no inventory*.ini found — the checks below would be vacuous"


def test_hermes_group_contains_the_nodes_that_run_the_services():
    groups = _inventory_groups()
    assert "hermes" in groups, "inventory.ini must define [hermes]"
    for node in ("node-f", "node-b", "node-a"):
        assert node in groups["hermes"], f"{node} must be in [hermes]"


def test_observability_wrapper_targets_only_its_active_host():
    """The observability wrapper must not deploy the stack fleet-wide."""
    groups = _inventory_groups()
    assert groups.get("observability") == ["node-c"], (
        "[observability] must contain only the active placement host; inventory "
        "section placement must not accidentally absorb later host definitions"
    )


def test_every_playbook_targets_a_real_group():
    """THE GENERAL NET: every `hosts:` in every playbook must resolve.

    A pattern that names neither an inventory group nor a host matches zero
    hosts, and ansible-playbook exits 0 anyway. `fleet:workers` and `a,b` are
    split into their components; each component must resolve.
    """
    groups, hosts = _inventory_names()
    known = groups | hosts | IMPLICIT
    offenders: dict[str, list[str]] = {}
    for pb in sorted(REPO.glob("playbook*.yml")):
        for value in _declared_hosts(pb):
            bad = [p for p in _patterns(value) if p not in known]
            if bad:
                offenders[pb.name] = bad
    assert not offenders, (
        "these playbooks target a host pattern that matches NOTHING, so they "
        "would converge zero hosts and still exit 0 (rc=0 is not success):\n  "
        + "\n  ".join(f"{k}: {v}" for k, v in sorted(offenders.items()))
    )


def test_damage_causing_playbooks_target_hermes():
    """The two regressions, pinned by name."""
    for name in DAMAGE_CAUSED:
        declared = _declared_hosts(REPO / name)
        assert "hermes" in declared, f"{name} must target hosts: hermes"
        assert "fleet" not in declared, (
            f"{name} still targets `hosts: fleet`, which excludes node-f — the node "
            f"it was written for. That is the 2026-11-13 / 2026-11-30 defect."
        )


def test_no_new_playbook_joins_the_fleet_narrow_set():
    """A new `hosts: fleet` playbook must be a deliberate entry in KNOWN_NARROW.

    Otherwise this is how a seventh instance appears: someone copies an existing
    playbook, keeps `hosts: fleet`, and the converge reports success having
    matched nothing.
    """
    offenders = []
    for pb in sorted(REPO.glob("playbook*.yml")):
        if pb.name in KNOWN_NARROW:
            continue
        if "fleet" in _declared_hosts(pb):
            offenders.append(pb.name)
    assert not offenders, (
        "playbooks declaring `hosts: fleet` (which excludes node-f/node-e/node-g/"
        "node-d/node-c). Either target `hosts: hermes`, or add the file "
        "to KNOWN_NARROW with a reason:\n  " + "\n  ".join(offenders)
    )


def test_known_narrow_entries_do_not_rot():
    """Keep the allowlist honest: no missing files, no entries already widened."""
    stale = [n for n in KNOWN_NARROW if not (REPO / n).exists()]
    assert not stale, f"KNOWN_NARROW references missing playbooks: {stale}"
    widened = [n for n in KNOWN_NARROW if "fleet" not in _declared_hosts(REPO / n)]
    assert not widened, (
        f"widened away from fleet and should be removed from KNOWN_NARROW: {widened}"
    )
