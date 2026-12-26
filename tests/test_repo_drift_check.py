#!/usr/bin/env python3
"""Tests for repo_drift_check.py runtime-checkout gate + quarantine (Phase L).

Covers the "a runtime checkout must be clean and on its authoritative ref"
enforcement added for ~/.hermes/hermes-agent, and the alert+quarantine path.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import repo_drift_check as rdc  # noqa: E402
import managed_manifest as mm  # noqa: E402


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    (path / "a.txt").write_text("a")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _manifest(tmp_path: Path, checkouts: list[dict], rules: list[dict] | None = None) -> Path:
    m = tmp_path / "managed_files.json"
    m.write_text(json.dumps({
        "version": 1, "default_authority": "repo", "rules": rules or [],
        "runtime_checkouts": checkouts,
    }))
    return m


# ---------------------------------------------------------------- manifest
def test_manifest_loads_runtime_checkouts(tmp_path):
    m = _manifest(tmp_path, [{"id": "x", "path": "~/.hermes/hermes-agent",
                              "authority_ref": "fork/main", "blocking": True}])
    out = mm.load_runtime_checkouts(mm.load(m))
    assert out[0]["id"] == "x"
    assert not out[0]["path"].startswith("~")  # expanded
    assert mm.validate(mm.load(m)) == []


def test_manifest_validate_rejects_bad_runtime_checkout(tmp_path):
    m = _manifest(tmp_path, [{"id": "x", "path": "", "authority_ref": 5,
                              "blocking": "yes"}])
    problems = mm.validate(mm.load(m))
    assert any("missing path" in p for p in problems)
    assert any("authority_ref" in p for p in problems)
    assert any("blocking" in p for p in problems)


# ---------------------------------------------------------------- checks
def test_clean_checkout_is_clean(tmp_path):
    repo = _init_repo(tmp_path / "clean")
    rows = rdc.check_runtime_checkouts(
        [{"id": "r", "path": str(repo), "blocking": True}])
    assert rows[0]["state"] == rdc.RUNTIME_CLEAN


def test_gitlink_worktree_dirt_is_not_primary_dirt(tmp_path):
    """A dirty *embedded* repo (gitlink) must not mark the runtime dirty.

    Nested-repo working-tree dirt cannot be landed in the parent repo (e.g.
    kanban task workspaces under state/kanban/boards/*/t_*), and the recorded
    commit still matches the checkout — so it is not primary drift. Without
    --ignore-submodules=dirty the primary mirror looks permanently dirty and
    deploy.sh refuses forever.
    """
    repo = _init_repo(tmp_path / "parent")
    embedded = repo / "embedded"
    embedded.mkdir()
    _git(embedded, "init", "-q", "-b", "main")
    _git(embedded, "config", "user.email", "t@t")
    _git(embedded, "config", "user.name", "t")
    (embedded / "f.txt").write_text("v1")
    _git(embedded, "add", "-A")
    _git(embedded, "commit", "-q", "-m", "init")
    sha = subprocess.run(["git", "-C", str(embedded), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},embedded")
    _git(repo, "commit", "-q", "-m", "add gitlink")
    # Make the embedded working tree dirty (unlandable in the parent).
    (embedded / "f.txt").write_text("v2")
    rows = rdc.check_runtime_checkouts(
        [{"id": "r", "path": str(repo), "blocking": True}])
    assert rows[0]["state"] == rdc.RUNTIME_CLEAN


def test_dirty_checkout_quarantines_without_mutating(tmp_path):
    repo = _init_repo(tmp_path / "dirty")
    (repo / "a.txt").write_text("changed")
    (repo / "untracked.txt").write_text("new")
    qdir = tmp_path / "q"
    rows = rdc.check_runtime_checkouts(
        [{"id": "r", "path": str(repo), "blocking": True}],
        quarantine=True, quarantine_dir=str(qdir))
    row = rows[0]
    assert row["state"] == rdc.RUNTIME_DIRTY
    assert row["dirty_count"] >= 2
    art = row["quarantine"]
    assert Path(art["patch"]).is_file()
    assert "untracked_tar" in art and Path(art["untracked_tar"]).is_file()
    assert art["backup_branch"].startswith("backup/")
    # The dirty worktree itself is never mutated.
    assert (repo / "a.txt").read_text() == "changed"
    assert (repo / "untracked.txt").is_file()
    # Backup branch resolves to a commit object.
    assert subprocess.run(
        ["git", "-C", str(repo), "rev-parse", art["backup_branch"]],
        capture_output=True).returncode == 0


def test_off_ref_checkout_reported(tmp_path):
    repo = _init_repo(tmp_path / "offref")
    _git(repo, "update-ref", "refs/heads/authority", "HEAD")
    _git(repo, "checkout", "-q", "-b", "other")
    (repo / "b.txt").write_text("b")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "advance")
    rows = rdc.check_runtime_checkouts(
        [{"id": "r", "path": str(repo), "authority_ref": "authority",
          "blocking": True}])
    assert rows[0]["state"] == rdc.RUNTIME_OFF_REF


def test_missing_checkout_reported(tmp_path):
    rows = rdc.check_runtime_checkouts(
        [{"id": "r", "path": str(tmp_path / "nope")}])
    assert rows[0]["state"] == rdc.RUNTIME_MISSING


# ---------------------------------------------------------------- CLI gate
def test_runtime_gate_blocks_on_dirty(tmp_path, capsys):
    repo = _init_repo(tmp_path / "dirty")
    (repo / "a.txt").write_text("x")
    m = _manifest(tmp_path, [{"id": "r", "path": str(repo), "blocking": True}])
    rc = rdc.main(["--runtime-gate", "--manifest", str(m)])
    capsys.readouterr()
    assert rc == 1


def test_runtime_gate_passes_when_clean(tmp_path, capsys):
    repo = _init_repo(tmp_path / "clean")
    m = _manifest(tmp_path, [{"id": "r", "path": str(repo), "blocking": True}])
    rc = rdc.main(["--runtime-gate", "--manifest", str(m)])
    capsys.readouterr()
    assert rc == 0


def test_runtime_gate_ignores_nonblocking(tmp_path, capsys):
    repo = _init_repo(tmp_path / "dirty")
    (repo / "a.txt").write_text("x")
    m = _manifest(tmp_path, [{"id": "r", "path": str(repo), "blocking": False}])
    rc = rdc.main(["--runtime-gate", "--manifest", str(m)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "RUNTIME_DIRTY" in out


# ------------------------------------------------- state file (no_live_drift)
def _run_audit(tmp_path, checkouts, capsys):
    """Run the auditor against a rule-less manifest; return (rc, state dict)."""
    m = _manifest(tmp_path, checkouts)
    state = tmp_path / "repo_drift_state.json"
    rc = rdc.main(["--repo", str(tmp_path), "--root", str(tmp_path),
                   "--base-ref", "origin/master", "--manifest", str(m),
                   "--state", str(state)])
    capsys.readouterr()
    return rc, json.loads(state.read_text())


def test_state_ignores_nonblocking_runtime_drift(tmp_path, capsys):
    """A report-only checkout must not poison the fleet-wide no_live_drift state.

    `blocking: false` is the manifest's declared decision (hermes-bot: report-only
    until L8 reconciles its historical dirty tree). The gate reads this file
    globally, so listing a non-blocking checkout blocked every code card on every
    board — the regression this test pins.
    """
    repo = _init_repo(tmp_path / "dirty-noblock")
    (repo / "a.txt").write_text("x")
    rc, state = _run_audit(tmp_path, [{"id": "nb", "path": str(repo),
                                       "blocking": False}], capsys)
    assert state["drifted"] == []
    assert rc == 0


def test_state_lists_blocking_runtime_drift_only(tmp_path, capsys):
    nb = _init_repo(tmp_path / "dirty-noblock")
    (nb / "a.txt").write_text("x")
    bl = _init_repo(tmp_path / "dirty-block")
    (bl / "a.txt").write_text("x")
    rc, state = _run_audit(tmp_path, [{"id": "nb", "path": str(nb), "blocking": False},
                                      {"id": "bl", "path": str(bl), "blocking": True}],
                           capsys)
    assert state["drifted"] == ["runtime:bl"]
    assert rc == 1


# ------------------------------------------- live managed dir must not be a repo
def _dir_rule(live_dir: Path, repo_dir: str = "scripts/fleet",
              authority: str = "repo", rid: str = "fleet-scripts") -> dict:
    return {"id": rid, "kind": "dir", "repo_dir": repo_dir,
            "live_dir": str(live_dir), "include": ["*.py"],
            "authority": authority, "recurse": False}


def test_live_dir_that_is_a_git_checkout_is_flagged(tmp_path):
    """A live authority=repo deploy dir must not itself be a git checkout.

    2026-10-07: ~/.hermes/scripts was BOTH the role-23 deploy target and an
    in-place clone of example-user/hermes-scripts. Fixes landed there were
    invisible to Ansible and role converge copied the stale repo copy back over
    them. This pins the detection of that dual-authority state.
    """
    live = _init_repo(tmp_path / "live")
    rows = rdc.check_live_dirs([_dir_rule(live)])
    assert rows[0]["state"] == rdc.LIVE_DIR_IS_GIT


def test_live_dir_without_git_is_clean(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    (live / "x.py").write_text("x")
    rows = rdc.check_live_dirs([_dir_rule(live)])
    assert rows[0]["state"] == rdc.LIVE_DIR_CLEAN


def test_live_dir_missing_is_reported(tmp_path):
    rows = rdc.check_live_dirs([_dir_rule(tmp_path / "nope")])
    assert rows[0]["state"] == rdc.LIVE_DIR_MISSING


def test_only_repo_authority_dirs_are_checked(tmp_path):
    """authority=live dirs (manager scripts) legitimately hold a checkout."""
    live = _init_repo(tmp_path / "live-manager")
    dirs = mm.load_managed_dirs_from_rules([_dir_rule(live, authority="live")])
    rows = rdc.check_live_dirs(dirs)
    assert rows == []


def test_live_dir_gate_blocks(tmp_path, capsys):
    live = _init_repo(tmp_path / "live")
    m = _manifest(tmp_path, [], rules=[_dir_rule(live)])
    state = tmp_path / "state.json"
    rc = rdc.main(["--repo", str(tmp_path), "--root", str(tmp_path),
                   "--base-ref", "origin/master", "--manifest", str(m),
                   "--state", str(state), "--no-runtime"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "LIVE_DIR_IS_GIT" in out
    assert "livedir:fleet-scripts" in json.loads(state.read_text())["drifted"]



def test_drift_rows_carry_owner_and_commit_attribution(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / "f").write_text("repo")
    env = {"GIT_AUTHOR_DATE": "2030-01-01T00:00:00",
           "GIT_COMMITTER_DATE": "2030-01-01T00:00:00"}
    subprocess.run(["git", "-C", str(repo), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed f"],
                   check=True, env={**__import__("os").environ, **env})
    live = tmp_path / "live" / "f"
    live.parent.mkdir()
    live.write_text("live")
    __import__("os").utime(live, (946684800, 946684800))  # 2000: older than commit
    mf = mm.ManagedFile("f", str(live), "repo", "r1")
    rows = rdc.audit([mf], rdc.base_reader(str(repo), "HEAD", None),
                     repo=str(repo), base_ref="HEAD",
                     rule_meta={"r1": {"owner_role": "29-live-router",
                                       "note": "written by deploy.sh"}})
    row = rows[0]
    assert row["state"] == rdc.DRIFTED_REPO_NEWER
    assert row["owner_role"] == "29-live-router"
    assert "seed f" in row["repo_commit"]
    assert "owner=29-live-router" in rdc._attribution(row)
