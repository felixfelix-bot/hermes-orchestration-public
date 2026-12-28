#!/usr/bin/env python3
"""Integration tests: deploy.sh fail-fast bound + ANSIBLE_CONFIG.

2026-10-09: an intermittent remote-module stall hung a converge for 400 s+.
deploy.sh now (a) runs ansible under `timeout` (RUN_TIMEOUT, DEPLOY_TIMEOUT_S,
default 1800 s; 0 disables) and (b) points ANSIBLE_CONFIG at the clean deploy
worktree's ansible.cfg. These drive deploy.sh end-to-end with a fake
`ansible-playbook`.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts" / "deploy.sh"
GITENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e",
}


def _env(**kw):
    return {**os.environ, **GITENV, **kw}


def _git(repo: Path, *a: str):
    subprocess.run(["git", "-C", str(repo), *a], check=True,
                   env=_env(), capture_output=True)


def _repo(tmp_path: Path, with_cfg: bool = True) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True, env=_env())
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "checkout", "-q", "-b", "master")
    (repo / "inventory.ini").write_text("[all]\nlocalhost ansible_connection=local\n")
    (repo / "playbook-test.yml").write_text("- hosts: all\n  gather_facts: false\n  tasks: []\n")
    if with_cfg:
        (repo / "ansible.cfg").write_text("[defaults]\nforks = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "-u", "origin", "master")
    return repo


#: A real ansible-playbook ALWAYS prints a PLAY RECAP before exiting, even for a
#: play whose every task was skipped. deploy.sh's void-run guard (2026-11-13)
#: reads that recap, so a fake that exits 0 silently is no longer a faithful
#: stand-in — it would look exactly like the "matched no hosts" false green.
_REAL_RECAP = (
    'echo "PLAY RECAP *****"; '
    "echo 'localhost                  : ok=1    changed=0    unreachable=0"
    "    failed=0    skipped=0    rescued=0    ignored=0'"
)


def _fake_pb(tmp_path: Path, body: str, recap: bool = True) -> Path:
    p = tmp_path / "fake-pb"
    text = "#!/bin/bash\n" + body + "\n"
    if recap:
        text += _REAL_RECAP + "\n"
    p.write_text(text)
    p.chmod(0o755)
    return p


def _deploy(tmp_path: Path, repo: Path, pb: Path, timeout_s, caller_config: bool = True):
    env = _env(
        HERMES_ORCH_REPO=str(repo),
        HERMES_DEPLOY_WT=str(tmp_path / "deploy-wt"),
        ANSIBLE_PLAYBOOK_BIN=str(pb),
        DEPLOY_TIMEOUT_S=str(timeout_s),
        # Never share idempotence stamps with other tests or the live fleet.
        CONVERGE_STAMP_DIR=str(tmp_path / "stamps"),
    )
    if caller_config:
        env["ANSIBLE_CONFIG"] = str(tmp_path / "caller-stale-ansible.cfg")
    else:
        env.pop("ANSIBLE_CONFIG", None)
    return subprocess.run(
        ["bash", str(DEPLOY), "playbook-test.yml", "--allow-dirty-runtime", "--no-fetch"],
        capture_output=True, text=True, env=env, timeout=180)


def test_stalled_check_times_out_fast(tmp_path):
    repo = _repo(tmp_path)
    pb = _fake_pb(tmp_path, "exec sleep 120")
    t0 = time.time()
    r = _deploy(tmp_path, repo, pb, timeout_s=2)
    dt = time.time() - t0
    assert r.returncode != 0, (r.stdout, r.stderr)
    assert dt < 30, f"did not fail fast (took {dt:.1f}s)"
    assert "timed out" in (r.stdout + r.stderr)


def test_apply_timeout_reports_diagnostic(tmp_path):
    repo = _repo(tmp_path)
    pb = _fake_pb(tmp_path, 'case "$*" in *--check*) exit 0 ;; esac; exec sleep 120')
    t0 = time.time()
    r = _deploy(tmp_path, repo, pb, timeout_s=2)
    dt = time.time() - t0
    assert r.returncode != 0, (r.stdout, r.stderr)
    assert dt < 30, f"did not fail fast (took {dt:.1f}s)"
    assert "apply timed out" in (r.stdout + r.stderr)


def test_ansible_config_points_at_worktree(tmp_path):
    repo = _repo(tmp_path)
    out = tmp_path / "pb-cfg.txt"
    pb = _fake_pb(tmp_path, f'echo "${{ANSIBLE_CONFIG:-none}}" >> {out}; exit 0')
    r = _deploy(tmp_path, repo, pb, timeout_s=0, caller_config=True)
    assert r.returncode == 0, (r.stdout, r.stderr)
    seen = [ln for ln in out.read_text().splitlines() if ln]
    expected = str(tmp_path / "deploy-wt" / "ansible.cfg")
    assert seen, "the fake ansible-playbook never ran"
    assert all(p == expected for p in seen), seen


def test_missing_worktree_config_unsets_caller(tmp_path):
    repo = _repo(tmp_path, with_cfg=False)
    out = tmp_path / "pb-cfg2.txt"
    pb = _fake_pb(tmp_path, f'echo "${{ANSIBLE_CONFIG:-none}}" >> {out}; exit 0')
    r = _deploy(tmp_path, repo, pb, timeout_s=0, caller_config=True)
    assert r.returncode == 0, (r.stdout, r.stderr)
    seen = [ln for ln in out.read_text().splitlines() if ln]
    assert seen and all(p == "none" for p in seen), seen


def test_invalid_timeout_rejected(tmp_path):
    repo = _repo(tmp_path)
    pb = _fake_pb(tmp_path, "exit 0")
    r = _deploy(tmp_path, repo, pb, timeout_s="abc")
    assert r.returncode != 0
    assert "DEPLOY_TIMEOUT_S must be" in (r.stdout + r.stderr)


def test_leading_zero_timeout_accepted(tmp_path):
    repo = _repo(tmp_path)
    pb = _fake_pb(tmp_path, "exit 0")
    r = _deploy(tmp_path, repo, pb, timeout_s="08")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "integer expression" not in (r.stdout + r.stderr)


def test_timeout_zero_padded_disables(tmp_path):
    repo = _repo(tmp_path)
    pb = _fake_pb(tmp_path, "exec sleep 4")
    r = _deploy(tmp_path, repo, pb, timeout_s="00")
    assert r.returncode == 0, (r.stdout, r.stderr)


def test_timeout_zero_disables(tmp_path):
    repo = _repo(tmp_path)
    pb = _fake_pb(tmp_path, "exec sleep 4")
    t0 = time.time()
    r = _deploy(tmp_path, repo, pb, timeout_s=0)
    dt = time.time() - t0
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert dt >= 6, f"check+apply both ran unbounded (~8s expected), took {dt:.1f}s"


# ── VOID ≠ GREEN: a play that matched no host is not a deploy ───────────────
# 2026-11-13: ansible-playbook exits 0 when `--limit` matches nothing, so
# `converge_request.sh playbook-live-router.yml --limit node-f` logged
# "ok ... 7s" while changing nothing (playbook-live-router.yml targets
# `hosts: fleet`; node-f is in [hermes]). A stale lane_capacity.json survived
# five weeks of those "successful" converges and kept the included ollama lane
# priced 164x above its sunk cost, diverting real money to DeepSeek.
def test_no_hosts_matched_is_not_success(tmp_path):
    repo = _repo(tmp_path)
    pb = _fake_pb(
        tmp_path,
        'echo "PLAY [fleet] *****"; '
        'echo "skipping: no hosts matched"; '
        'echo "PLAY RECAP *****"',
        recap=False,
    )
    r = _deploy(tmp_path, repo, pb, timeout_s=0)
    assert r.returncode != 0, ("a no-host run was reported as success", r.stdout)
    assert "matched NO hosts" in (r.stdout + r.stderr)


def test_real_recap_with_ok_still_succeeds(tmp_path):
    # The guard must not reject a genuine converge.
    repo = _repo(tmp_path)
    pb = _fake_pb(tmp_path, 'echo "PLAY RECAP *****"')
    r = _deploy(tmp_path, repo, pb, timeout_s=0)
    assert r.returncode == 0, (r.stdout, r.stderr)
