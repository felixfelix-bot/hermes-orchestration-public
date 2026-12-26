"""A dangling deploy worktree must be recovered, not treated as healthy.

Regression test for a bug that blocked every converge before Ansible started
(2026-10-26). `~/worktrees/ho-deploy` survived as a shell: the directory was
there, `.git` was there as a FILE pointing at `.git/worktrees/ho-deploy`, and
that registration had been pruned away. The old existence test was

    if [ -d "$DEPLOY_WT/.git" ] || git -C "$DEPLOY_WT" rev-parse ...; then

so the shell satisfied the first disjunct, creation was skipped, and the run
died one line later with the misleading

    deploy: ERROR: deploy worktree is not a git tree: .../ho-deploy

That message blames the path when the real fault is the test: it asks "does a
.git entry exist" when the question it needs answered is "is this a USABLE git
tree". These tests pin the honest question and the recovery behaviour, and they
FAIL against the old check (which never reaches `worktree add`).
"""

import subprocess
from pathlib import Path

from test_deploy_timeout import DEPLOY, _env, _fake_pb, _repo


def _dangling_worktree(path: Path) -> Path:
    """Build the exact shape that broke the fleet: a non-empty directory whose
    `.git` file points at a gitdir that does not exist."""
    path.mkdir(parents=True)
    (path / ".git").write_text("gitdir: /nonexistent/worktrees/gone-forever\n")
    # Non-empty on purpose: `git worktree add` refuses to populate a non-empty
    # directory, so recovery must move it aside rather than write into it.
    (path / "leftover").write_text("stale deploy tree content\n")
    return path


def _run(tmp_path: Path, repo: Path, quarantine: Path):
    env = _env(
        HERMES_ORCH_REPO=str(repo),
        HERMES_DEPLOY_WT=str(tmp_path / "deploy-wt"),
        HERMES_QUARANTINE=str(quarantine),
        ANSIBLE_PLAYBOOK_BIN=str(_fake_pb(tmp_path, "exit 0")),
        DEPLOY_TIMEOUT_S="30",
        CONVERGE_STAMP_DIR=str(tmp_path / "stamps"),
    )
    env.pop("ANSIBLE_CONFIG", None)
    return subprocess.run(
        ["bash", str(DEPLOY), "playbook-test.yml", "--allow-dirty-runtime", "--no-fetch"],
        capture_output=True, text=True, env=env, timeout=180)


def test_dangling_deploy_worktree_is_recovered_not_fatal(tmp_path):
    repo = _repo(tmp_path)
    quarantine = tmp_path / "quarantine"
    wt = _dangling_worktree(tmp_path / "deploy-wt")

    result = _run(tmp_path, repo, quarantine)

    assert result.returncode == 0, (
        "a dangling deploy worktree must be repaired, not fatal\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    assert "not a git tree" not in result.stderr, (
        "the misleading 'not a git tree' death should no longer be reachable "
        f"for a dangling shell; stderr={result.stderr}"
    )

    # The path is now a REAL worktree again.
    rev = subprocess.run(["git", "-C", str(wt), "rev-parse", "--git-dir"],
                         capture_output=True, text=True, env=_env())
    assert rev.returncode == 0, f"deploy worktree was not recreated: {rev.stderr}"

    # ...and the old shell was quarantined rather than deleted: the leftover
    # file proves the original content was preserved somewhere.
    orphans = list(quarantine.glob("deploy-wt-orphan-*"))
    assert orphans, f"the unusable worktree was not quarantined under {quarantine}"
    assert (orphans[0] / "leftover").exists(), "quarantine lost the original content"


def test_healthy_deploy_worktree_is_left_alone(tmp_path):
    """The recovery path must not disturb a worktree that is already valid —
    quarantining a healthy tree mid-deploy would be worse than the original bug."""
    repo = _repo(tmp_path)
    quarantine = tmp_path / "quarantine"
    wt = tmp_path / "deploy-wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--quiet", "--detach",
         str(wt), "origin/master"],
        check=True, capture_output=True, env=_env())
    sentinel = wt / "do-not-touch"
    sentinel.write_text("healthy\n")

    result = _run(tmp_path, repo, quarantine)

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert not list(quarantine.glob("deploy-wt-orphan-*")), (
        "a valid worktree was quarantined; the usability test is too eager"
    )
