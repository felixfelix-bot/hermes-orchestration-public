#!/usr/bin/env python3
"""Contract tests for roles/93-repo-layout + the $HOME/repos layout declaration.

Why this role exists (2026-10-18)
---------------------------------
The node-f home migration (2026-10-16) rebuilt `~/repos` with REAL CLONES of one
repo set while 17 canonical checkouts stayed in `/data/repos`. Manager scripts
resolve `Path.home()/"repos"/"<repo>"` — a documented layout
(cross-host-work-handover/references/post-migration-long-tail.md) — so for those
repos the path did not resolve, and two `no_agent` crons delivered operator
alarms:

  * work-and-apartment-open-items -> "data file missing .../open-items.json"
  * work-and-apartment-deadlines  -> "data file missing .../deadlines.json"

The script was correct and the repo existed; only the path was gone. There was no
guard because NOTHING DECLARED THE REPO SET: `00-bootstrap` merely scans `$HOME/*`
for `.git` dirs, so a migration had no checklist and the gap could only surface
as a runtime alarm.

Layers pinned here (config-as-code, not prose):
  * the role is self-gating (no declared repos => no-op) so the uniform node
    playbook stays safe on every host
  * a declared repo that resolves in NO layout FAILS the converge
  * linking never replaces an existing entry (a real clone beats a symlink)
  * the role runs inside playbook-node.yml AND has a focused playbook
  * node-f's declaration matches the canonical checkouts it actually carries
  * the runtime reconciler the role installs is the same file the repo ships
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "93-repo-layout"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS_TEXT = (ROLE / "tasks" / "main.yml").read_text()
TASKS = yaml.safe_load(TASKS_TEXT)
NODE_PLAYBOOK = (ROOT / "playbook-node.yml").read_text()
FOCUSED_PLAYBOOK = yaml.safe_load((ROOT / "playbook-repo-layout.yml").read_text())
node-f_VARS = yaml.safe_load((ROOT / "host_vars" / "node-f.yml").read_text())


def _load_reconciler():
    import importlib.util
    path = ROOT / "scripts" / "fleet" / "fleet_repo_layout_reconcile.py"
    spec = importlib.util.spec_from_file_location("fleet_repo_layout_reconcile", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _all_tasks() -> list[dict]:
    out: list[dict] = []

    def walk(tasks):
        for task in tasks:
            if isinstance(task, dict):
                out.append(task)
                if "block" in task:
                    walk(task["block"])

    walk(TASKS)
    return out


def _names() -> list[str]:
    return [t.get("name", "") for t in _all_tasks()]


# --------------------------------------------------------------------------
# 1. Self-gating: an undeclared node is a no-op, so the uniform playbook is safe
# --------------------------------------------------------------------------
def test_defaults_declare_no_repos():
    assert DEFAULTS["repo_layout_repos"] == [], (
        "repo_layout_repos must default to [] — a node that declares nothing "
        "must not be touched by the uniform node playbook")


def test_role_is_gated_on_a_non_empty_declaration():
    gated = [t for t in _all_tasks() if "repo_layout_expected | length > 0" in str(t.get("when", ""))]
    assert gated, "the linking/asserting work must be gated on a non-empty declaration"
    # the gating block must actually contain the work
    assert any("block" in t for t in gated), "gated work must be a block"


# --------------------------------------------------------------------------
# 2. A declared repo that resolves in NO layout fails the converge
# --------------------------------------------------------------------------
def test_missing_declared_repo_fails_the_converge():
    """The check must be able to FAIL.

    History (2026-10-18): the first version asserted on Jinja set arithmetic and
    a negative test with a deliberately-absent repo reported "All assertions
    passed" — vacuous green. The rule now runs in tested Python (`--check`), and
    the converge fails on a non-zero rc.
    """
    checks = [t for t in _all_tasks()
              if "ansible.builtin.command" in t and "--check" in str(t["ansible.builtin.command"].get("argv", ""))]
    assert checks, ("a declared repo absent from every layout must fail the converge; "
                    "expected the reconciler invoked with --check")
    t = checks[0]
    assert t.get("failed_when") == "repo_layout_check.rc != 0", (
        "the --check task must fail the play on a non-zero rc")
    # and the underlying rule must actually detect absence, in Python
    mod = _load_reconciler()
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "repos"; shared = Path(td) / "data-repos"
        home.mkdir(); shared.mkdir()
        (shared / "present-repo").mkdir()
        missing = mod.missing_expected(["present-repo", "ghost-repo"], home, shared)
        assert missing == ["ghost-repo"], f"expected ghost-repo missing, got {missing}"


# --------------------------------------------------------------------------
# 3. Linking never replaces an existing entry
# --------------------------------------------------------------------------
def test_linking_never_replaces_an_existing_entry():
    """Delegated to the reconciler, which is unit tested for exactly this."""
    links = [t for t in _all_tasks()
             if "ansible.builtin.command" in t
             and "repo_layout_reconciler" in str(t["ansible.builtin.command"].get("argv", ""))
             and "--dry-run" not in str(t["ansible.builtin.command"].get("argv", ""))
             and "--check" not in str(t["ansible.builtin.command"].get("argv", ""))]
    assert links, "role must perform the linking step"
    mod = _load_reconciler()
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "repos"; shared = Path(td) / "data-repos" / "real"
        shared.mkdir(parents=True)
        home.mkdir()
        (home / "real").mkdir()                       # a REAL clone already there
        (home / "real" / "marker").write_text("gold")
        mod.reconcile(home, Path(td) / "data-repos")
        assert not (home / "real").is_symlink(), "a real clone must never be replaced"
        assert (home / "real" / "marker").read_text() == "gold"


# --------------------------------------------------------------------------
# 4. The role is wired into the uniform playbook AND has a focused playbook
# --------------------------------------------------------------------------
def test_role_is_in_the_uniform_node_playbook():
    assert re.search(r"^\s*-\s*93-repo-layout\s*$", NODE_PLAYBOOK, re.M), (
        "role 93 must run in playbook-node.yml, or a converge never reconciles it")


def test_focused_playbook_targets_the_hermes_group():
    plays = FOCUSED_PLAYBOOK if isinstance(FOCUSED_PLAYBOOK, list) else [FOCUSED_PLAYBOOK]
    assert any(p.get("hosts") == "hermes" for p in plays)
    assert "93-repo-layout" in str(plays[0].get("roles"))


# --------------------------------------------------------------------------
# 5. Every fleet node that carries repos DECLARES them, and the declarations are
#    structurally sane. Declaring only node-f was the first gap: the other nodes
#    took the no-op path, so their repo sets were still undeclared.
# --------------------------------------------------------------------------
HOST_VARS = {
    p.stem: (yaml.safe_load(p.read_text()) or {})
    for p in (ROOT / "host_vars").glob("*.yml")
}
DECLARING = {h: v.get("repo_layout_repos") or [] for h, v in HOST_VARS.items()}


def test_every_fleet_node_with_repos_declares_them():
    """Nodes measured to carry repos must not rely on the no-op path."""
    measured = {"node-b", "node-c", "node-e", "node-g", "node-f"}
    undeclared = sorted(h for h in measured if not DECLARING.get(h))
    assert not undeclared, f"node(s) carry repos but declare none: {undeclared}"


def test_node-f_declares_the_work_and_apartment_repo():
    """The repo whose absence produced the operator alarms must be declared."""
    assert "work-and-apartment" in DECLARING["node-f"]


def test_declarations_have_no_duplicates_or_paths():
    for host, repos in DECLARING.items():
        assert len(repos) == len(set(repos)), f"{host}: declaration has a duplicate"
        for r in repos:
            assert "/" not in r, f"{host}: {r!r} is a path, not a repo name"
            assert not r.startswith("."), f"{host}: {r!r} is a scratch entry"


def test_declarations_exclude_scratch_artifacts():
    """A declaration lists durable checkouts; worktrees and PR checkouts drift
    constantly and would make parity useless noise."""
    import re as _re
    scratch = _re.compile(r"(market-wt-|market-pr|base-check|^_scrub|^_seed"
                          r"|\.pre-fleet-|pr\d+-push)")
    for host, repos in DECLARING.items():
        bad = [r for r in repos if scratch.search(r)]
        assert not bad, f"{host}: scratch artifacts declared as durable repos: {bad}"


def test_node-f_shared_dir_is_the_data_repos_root():
    assert HOST_VARS["node-f"]["repo_layout_shared_dir"] == "/data/repos"


# --------------------------------------------------------------------------
# 6. The role installs the runtime reconciler the repo actually ships
# --------------------------------------------------------------------------
def test_role_installs_the_shipped_reconciler():
    copies = [t for t in _all_tasks() if "ansible.builtin.copy" in t]
    srcs = [str(t["ansible.builtin.copy"].get("src", "")) for t in copies]
    assert any("fleet_repo_layout_reconcile.py" in s for s in srcs), (
        "the role must install the runtime reconciler (the cron path)")
    shipped = ROOT / "scripts" / "fleet" / "fleet_repo_layout_reconcile.py"
    assert shipped.is_file(), "the reconciler the role deploys must exist in the repo"


# --------------------------------------------------------------------------
# 6. Parity (declaration vs disk): undeclared = warning, missing = failure
# --------------------------------------------------------------------------
def _parity_fixture(td):
    from pathlib import Path
    home = Path(td) / "repos"; shared = Path(td) / "data-repos"
    home.mkdir(); shared.mkdir()
    for n in ("declared-a", "undeclared-b"):
        (home / n / ".git").mkdir(parents=True)
    (shared / "declared-c" / ".git").mkdir(parents=True)
    (home / "market-wt-123" / ".git").mkdir(parents=True)     # scratch
    (home / "not-a-repo").mkdir()                              # no .git
    return home, shared


def test_parity_reports_undeclared_repos_but_not_scratch():
    mod = _load_reconciler()
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        home, shared = _parity_fixture(td)
        rep = mod.parity(["declared-a", "declared-c"], home, shared)
        assert rep["undeclared"] == ["undeclared-b"], rep
        assert rep["missing"] == [], rep
        # scratch and non-git dirs must never appear as drift
        assert "market-wt-123" not in rep["undeclared"]
        assert "not-a-repo" not in rep["undeclared"]


def test_parity_reports_missing_declared_repos():
    mod = _load_reconciler()
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        home, shared = _parity_fixture(td)
        rep = mod.parity(["declared-a", "ghost"], home, shared)
        assert rep["missing"] == ["ghost"], rep


def test_parity_does_not_fail_the_converge():
    """Undeclared drift is a warning. Failing on it would paint the fleet red
    whenever someone clones a repo before updating host_vars."""
    t = [x for x in _all_tasks()
         if "ansible.builtin.command" in x
         and "--parity" in str(x["ansible.builtin.command"].get("argv", ""))]
    assert t, "role must run the parity check"
    assert t[0].get("failed_when") is False, "parity must not fail the play"
    # and the hard direction is still enforced by --check
    checks = [x for x in _all_tasks()
              if "ansible.builtin.command" in x
              and "--check" in str(x["ansible.builtin.command"].get("argv", ""))]
    assert checks and checks[0].get("failed_when") == "repo_layout_check.rc != 0"


def test_role_reads_back_from_the_node():
    """Post-condition must be verified on the node, not assumed."""
    dry = [t for t in _all_tasks()
           if "ansible.builtin.command" in t
           and "--dry-run" in str(t["ansible.builtin.command"].get("argv", ""))]
    assert dry, "role must read the post-state back from the node with --dry-run"
    assert "repo_layout_reconciler" in str(dry[0]["ansible.builtin.command"]["argv"])


if __name__ == "__main__":
    import inspect
    import sys

    fails = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            if len(inspect.signature(fn).parameters) == 0:
                fn()
            else:
                fn()
            print(f"PASS {name}")
        except AssertionError as exc:
            fails += 1
            print(f"FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            fails += 1
            print(f"ERROR {name}: {type(exc).__name__}: {exc}")
    sys.exit(1 if fails else 0)
