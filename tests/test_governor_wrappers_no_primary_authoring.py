"""Regression (D-162): the compression / context-length governor cron wrappers
must NOT let configctl author in the PRIMARY clone (``~/hermes-orchestration``).

Root cause (observed live 2026-10-12)
-------------------------------------
``hermes-primary-reconcile`` logged::

    primary-reconcile: dirty=0 ahead=1 — authoring in the primary violates D-162:
      1180f2e9 configctl: growth-governor sweep (89 profile(s))

``git log --all --grep='growth-governor sweep'`` shows many instances
(``1180f2e9``, ``0a681876``, ``bd366ceb``, ``284502ea``, ``724af220``, …) and the
sibling ``configctl: ctx-governor sweep (3 profile(s))`` (``64b2e011``). Both
cron wrappers ``exec`` their governor with **no** ``CONFIGCTL_REPO`` set, so
``configctl_client`` falls back to its default repo — the primary clone. The
reconcile timer then quarantines + resets the primary every ~15 min, and
``scripts/deploy.sh`` (``repo_drift_check.py --runtime-gate``) refuses to deploy.

The fix
-------
Each wrapper points ``CONFIGCTL_REPO`` at the node's state worktree
(``$HOME/worktrees/ho-state``, branch ``state/<node>``) — the documented I1
pattern: state commits land on ``state/<node>`` and the manager merges them to
master (I3). Never the primary. If the state worktree cannot be established the
wrapper must NOT fall back to the primary; a loud configctl refusal (rc=127) is
the correct, safe outcome.

These tests pin the mechanism from OUTSIDE the wrapper: a stub ``python3``
records the environment the governor would actually receive, so a wrapper that
merely mentions ``CONFIGCTL_REPO`` in a comment cannot pass.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WRAPPERS = [
    ROOT / "state" / "manager" / "scripts" / "compression-growth-governor.sh",
    ROOT / "state" / "manager" / "scripts" / "dynamic-context-length-governor.sh",
]


def _stub(bindir: Path, name: str, body: str) -> Path:
    bindir.mkdir(parents=True, exist_ok=True)
    p = bindir / name
    p.write_text("#!/bin/bash\n" + body + "\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return p


def _sandbox_home(tmp_path: Path, *, with_state_worktree: bool) -> Path:
    """A fake $HOME: the primary clone path exists, plus (optionally) a
    state worktree and the repo's canonical worktree creator."""
    home = tmp_path / "home"
    (home / "hermes-orchestration" / "scripts" / "fleet").mkdir(parents=True)
    (home / ".hermes" / "bot").mkdir(parents=True)
    if with_state_worktree:
        wt = home / "worktrees" / "ho-state"
        wt.mkdir(parents=True)
        # `git worktree add` writes a .git FILE, not a directory.
        (wt / ".git").write_text("gitdir: /nowhere\n")
        _stub(home / "hermes-orchestration" / "scripts" / "fleet",
              "state_worktree.sh", 'echo "state worktree ready: $PWD"')
    return home


def _run_wrapper(wrapper: Path, home: Path, tmp_path: Path,
                 extra_env: dict | None = None) -> dict:
    """Run *wrapper* with a stub python3 that records the env it was handed."""
    bindir = tmp_path / "bin"
    out = tmp_path / "env.out"
    _stub(bindir, "python3",
          f'printf "CONFIGCTL_REPO=%s\\n" "${{CONFIGCTL_REPO-}}" > {out}')
    env = {
        "HOME": str(home),
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "STATE_WORKTREE": str(home / "worktrees" / "ho-state"),
    }
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(["bash", str(wrapper)], capture_output=True, text=True,
                          env=env, timeout=60)
    recorded = out.read_text().strip() if out.exists() else ""
    return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr,
            "recorded": recorded}


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.name)
def test_wrapper_points_configctl_at_the_state_worktree(wrapper, tmp_path):
    """The governor process must receive CONFIGCTL_REPO = the state worktree."""
    home = _sandbox_home(tmp_path, with_state_worktree=True)
    res = _run_wrapper(wrapper, home, tmp_path)
    assert res["rc"] == 0, res
    repo = res["recorded"].split("=", 1)[1]
    assert repo, f"{wrapper.name}: CONFIGCTL_REPO was not exported to the governor"
    assert repo == str(home / "worktrees" / "ho-state"), res
    assert repo != str(home / "hermes-orchestration"), \
        f"{wrapper.name}: must never author in the PRIMARY clone (D-162)"


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.name)
def test_wrapper_never_falls_back_to_the_primary(wrapper, tmp_path):
    """No state worktree => a loud refusal, NOT a commit into the primary."""
    home = _sandbox_home(tmp_path, with_state_worktree=False)
    res = _run_wrapper(wrapper, home, tmp_path)
    assert res["rc"] == 0, res
    repo = res["recorded"].split("=", 1)[1]
    assert repo, f"{wrapper.name}: must still set CONFIGCTL_REPO (never leave it default)"
    assert repo != str(home / "hermes-orchestration"), \
        f"{wrapper.name}: falling back to the primary re-creates the D-162 defect"
    assert not Path(repo).exists(), \
        f"{wrapper.name}: expected an unresolvable path so configctl refuses (rc=127)"


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.name)
def test_explicit_configctl_repo_is_respected(wrapper, tmp_path):
    """An operator-set CONFIGCTL_REPO must win (break-glass / tests)."""
    home = _sandbox_home(tmp_path, with_state_worktree=True)
    explicit = str(tmp_path / "explicit-repo")
    res = _run_wrapper(wrapper, home, tmp_path, {"CONFIGCTL_REPO": explicit})
    assert res["rc"] == 0, res
    assert res["recorded"] == f"CONFIGCTL_REPO={explicit}", res


# ---------------------------------------------------------------------------
# End-to-end predicate against the REAL configctl: a batch commit made through
# the state worktree must move NO ref in the primary clone.
# ---------------------------------------------------------------------------
PRIMARY = ROOT  # the primary clone this repo is checked out from (as a stand-in)

_MANAGED = {
    "version": 1, "deny_patterns": ["**api_key**", "**token**"],
    "targets": {"manager.config": {"path": "~/.hermes/config.yaml", "format": "yaml"}},
    "managed_keys": {"manager.config": ["model.*", "compression.**"]},
    "profile_config": {
        "base": "config/desired/base/config.yaml",
        "deltas_dir": "config/desired/profiles", "live_dir": "~/.hermes/profiles",
        "live_glob": "*/config.yaml",
        "managed_keys": ["model.*", "compression.**"],
        "authority": "repo", "risk": "high", "missing_live": "skip",
    },
}
_RISK = {
    "high_risk_patterns": ["model.default", "auxiliary.**", "agent.**"],
    "low_risk_patterns": ["model.context_length", "compression.threshold"],
    "default_risk": "high", "adaptive_ttl_default_hours": 24,
}


def _cfg(repo: Path) -> None:
    (repo / "config" / "policy").mkdir(parents=True, exist_ok=True)
    (repo / "config" / "desired" / "profiles").mkdir(parents=True, exist_ok=True)
    (repo / "config" / "policy" / "managed.json").write_text(json.dumps(_MANAGED))
    (repo / "config" / "policy" / "risk.json").write_text(json.dumps(_RISK))


def _g(repo: Path, *args: str):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, env=env)


def _new_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _cfg(path)
    _g(path, "init", "-q", "-b", "master")
    _g(path, "config", "user.email", "operator@example.com")
    _g(path, "config", "user.name", "test")
    _g(path, "add", "-A")
    _g(path, "commit", "-q", "-m", "seed")
    return path


def _client_env(repo: Path, home: Path) -> dict:
    # CONFIGCTL_BIN: the state worktree is a checkout of this very repo, so
    # scripts/governance/configctl.py is the same client; point at it explicitly
    # because the throwaway fixture repo has no script tree of its own.
    return dict(os.environ, CONFIGCTL_REPO=str(repo), CONFIGCTL_HOME=str(home),
                CONFIGCTL_BIN=str(ROOT / "scripts" / "governance" / "configctl.py"),
                GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")


def test_sweep_commit_through_state_worktree_leaves_primary_untouched(tmp_path):
    primary = _new_repo(tmp_path / "primary")
    primary_head = _g(primary, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "worktrees" / "ho-state"
    assert _g(primary, "worktree", "add", "-q", "-b", "state/testnode",
              str(wt), "master").returncode == 0
    wt_head_before = _g(wt, "rev-parse", "HEAD").stdout.strip()
    (tmp_path / "home" / ".hermes" / "profiles" / "worker-a").mkdir(parents=True)

    sys.path.insert(0, str(ROOT / "scripts" / "engine"))
    import configctl_client
    env_backup = dict(os.environ)
    try:
        os.environ.update(_client_env(wt, tmp_path / "home"))
        configctl_client.reset()
        r = configctl_client.propose("profile.worker-a", "compression.threshold",
                                     0.42, actor="compression_growth_governor",
                                     reason="unit", commit=False)
        assert r.ok, r.message
        batch = configctl_client.commit_pending(
            "configctl: growth-governor sweep (1 profile(s))")
        assert batch is not None and batch.ok, batch
    finally:
        os.environ.clear()
        os.environ.update(env_backup)

    # The state worktree advanced on state/testnode …
    assert _g(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "state/testnode"
    assert _g(wt, "rev-parse", "HEAD").stdout.strip() != wt_head_before
    # … and the PRIMARY is byte-for-byte untouched (no D-162 violation). The
    # state/testnode ref itself is shared between linked worktrees, so we assert
    # on the primary's HEAD/working tree — the surface repo_drift_check.py gates.
    assert _g(primary, "rev-parse", "HEAD").stdout.strip() == primary_head
    assert _g(primary, "status", "--porcelain").stdout.strip() == ""
    lease = _g(primary, "worktree", "list", "--porcelain").stdout
    assert "state/testnode" not in lease.split("\n")[0], \
        "the primary's own checkout must still be on master"



@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.name)
def test_symlinked_state_worktree_to_primary_is_rejected(wrapper, tmp_path):
    """A `ho-state` symlink that resolves to the primary clone must be refused.

    `.git` existence alone is not enough: validate the resolved git top-level
    with `git rev-parse --show-toplevel` and compare it to the primary's.
    """
    home = _sandbox_home(tmp_path, with_state_worktree=False)
    primary = home / "hermes-orchestration"
    subprocess.run(["git", "init", "-q", str(primary)], check=True)
    (primary / "x").write_text("x")
    subprocess.run(["git", "-C", str(primary), "add", "x"], check=True)
    subprocess.run(
        ["git", "-C", str(primary), "-c", "user.email=t@t", "-c",
         "user.name=t", "commit", "-qm", "init"], check=True)
    wt = home / "worktrees" / "ho-state"
    wt.parent.mkdir(parents=True, exist_ok=True)
    wt.symlink_to(primary, target_is_directory=True)

    res = _run_wrapper(wrapper, home, tmp_path)
    assert res["rc"] == 0, res
    repo = res["recorded"].split("=", 1)[1]
    assert repo, res
    assert os.path.realpath(repo) != os.path.realpath(str(primary)), res
    assert not Path(repo).exists(), res


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.name)
def test_wrapper_refuses_state_worktree_not_on_state_branch(wrapper, tmp_path):
    """A worktree that is not on state/<node> would publish to a live branch."""
    home = _sandbox_home(tmp_path, with_state_worktree=False)
    primary = home / "hermes-orchestration"
    subprocess.run(["git", "init", "-q", str(primary)], check=True)
    wt = home / "worktrees" / "ho-state"
    wt.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "symbolic-ref", "HEAD",
                    "refs/heads/master"], check=True)

    res = _run_wrapper(wrapper, home, tmp_path)
    assert res["rc"] == 0, res
    repo = res["recorded"].split("=", 1)[1]
    assert repo, res
    assert not Path(repo).exists(), \
        f"{wrapper.name}: must refuse a worktree that is not on state/<node>"
