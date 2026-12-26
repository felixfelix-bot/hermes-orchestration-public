"""Behavioral ref deploy tests; only disposable git repos/worktrees are used."""
import os
import subprocess
from pathlib import Path

import pytest
from test_deploy_timeout import _repo, _git, _fake_pb, _env, DEPLOY

REQ = DEPLOY.parent / "fleet/converge_request.sh"


def output(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def setup(tmp_path):
    repo = _repo(tmp_path)
    master = output(repo, "rev-parse", "origin/master")
    _git(repo, "checkout", "-qb", "pr/candidate")
    (repo / "candidate").write_text("candidate")
    _git(repo, "add", "candidate")
    _git(repo, "commit", "-qm", "candidate")
    candidate = output(repo, "rev-parse", "HEAD")
    wt = tmp_path / "deploy-wt"
    env = _env(HOME=str(tmp_path), HERMES_ORCH_REPO=str(repo),
               HERMES_DEPLOY_WT=str(wt), CONVERGE_QUEUE_DIR=str(tmp_path / "q"),
               CONVERGE_STAMP_DIR=str(tmp_path / "stamps"), DEPLOY_TIMEOUT_S="0")
    env.pop("CONVERGE_OWNER", None)
    return repo, master, candidate, wt, env


def run(setup, *args):
    return subprocess.run(["bash", str(DEPLOY), "playbook-test.yml", "--no-fetch", *args],
                          env=setup[-1], capture_output=True, text=True, timeout=20)


@pytest.mark.parametrize("failure", ["none", "check", "apply"])
def test_ref_runs_candidate_restores_master_under_lock(setup, tmp_path, failure):
    repo, master, candidate, wt, env = setup
    seen = tmp_path / "seen"
    pb = _fake_pb(tmp_path, f'git -C "$HERMES_DEPLOY_WT" rev-parse HEAD >> "{seen}"\n'
                  + ('exit 9' if failure == "check" else
                     '[[ " $* " == *" --check "* ]] || exit 9' if failure == "apply" else 'exit 0'))
    env["ANSIBLE_PLAYBOOK_BIN"] = str(pb)
    # Observe the restoration via a git shim, but execute all operations with real git.
    real_git = subprocess.check_output(["which", "git"], text=True).strip()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    marker = tmp_path / "restore-locked"
    shim = bindir / "git"
    shim.write_text(f'''#!/bin/bash
if [[ "$*" == *"reset --hard --quiet {master}"* ]]; then
  if flock -n "{wt}.lock" true; then exit 88; fi
  printf locked > "{marker}"
fi
exec {real_git} "$@"
''')
    shim.chmod(0o755)
    env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
    result = run(setup, "--ref", "pr/candidate")
    assert (result.returncode == 0) == (failure == "none"), result.stderr
    assert seen.exists(), result.stderr
    assert set(seen.read_text().splitlines()) == {candidate}
    assert output(wt, "rev-parse", "HEAD") == master
    assert output(wt, "status", "--porcelain") == ""
    assert marker.read_text() == "locked"
    assert f"pr/candidate@{candidate[:9]}" in result.stdout


def test_default_remains_origin_master(setup, tmp_path):
    repo, master, candidate, wt, env = setup
    seen = tmp_path / "seen"
    env["ANSIBLE_PLAYBOOK_BIN"] = str(_fake_pb(tmp_path, f'git -C "$HERMES_DEPLOY_WT" rev-parse HEAD >> "{seen}"'))
    result = run(setup)
    assert result.returncode == 0, result.stderr
    assert set(seen.read_text().splitlines()) == {master}
    assert "origin/master@" in result.stdout


@pytest.mark.parametrize("ref", ["missing-ref", "HEAD:candidate", "--help", ""])
def test_invalid_refs_never_deploy_or_queue(setup, ref):
    for script in [DEPLOY, REQ]:
        result = subprocess.run(["bash", str(script), "playbook-test.yml", "--ref", ref],
                                env=setup[-1], capture_output=True, text=True)
        assert result.returncode != 0
        assert "ref" in result.stderr.lower()
        assert not list(Path(setup[-1]["CONVERGE_QUEUE_DIR"]).glob("*.req"))
    assert not setup[3].exists()


def test_queue_preserves_ref_and_atomic_publication(setup, tmp_path):
    env = setup[-1]
    args = ["playbook-test.yml", "--ref", "pr/candidate", "--limit", "a b"]
    # Pause publication by intercepting mv: no .req may exist before rename.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    marker = tmp_path / "published"
    shim = bindir / "mv"
    shim.write_text(f'#!/bin/bash\ncompgen -G "$CONVERGE_QUEUE_DIR/*.req" && exit 77\nprintf atomic > "{marker}"\nexec /bin/mv "$@"\n')
    shim.chmod(0o755)
    env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
    result = subprocess.run(["bash", str(REQ), *args], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    queued = list(Path(env["CONVERGE_QUEUE_DIR"]).glob("*.req"))
    assert len(queued) == 1
    assert queued[0].read_text().splitlines() == args
    assert marker.exists(), "request must be published by atomic rename"


def test_queue_rejects_newline_in_any_argument(setup):
    result = subprocess.run(["bash", str(REQ), "playbook-test.yml", "--", "foo\n--ref\nHEAD"],
                            env=setup[-1], capture_output=True, text=True)
    assert result.returncode != 0
    assert not list(Path(setup[-1]["CONVERGE_QUEUE_DIR"]).glob("*.req"))
