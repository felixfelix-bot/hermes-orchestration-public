"""Tests for scripts/ci/check_pr_scope.py — the PR foreign-commit/scope gate.

Most tests exercise the PURE analyze() function (no git repo needed); one
integration test builds a throwaway repo with `git init` and drives the CLI,
reproducing the 2026-10-09 incident shape: a PR branch cut from another open
PR's branch silently carries that branch's commits.
"""

import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts", "ci"))

from check_pr_scope import analyze, main  # noqa: E402


def _kinds(findings):
    return [f.kind for f in findings]


# --- pure decision function ----------------------------------------------------


def test_foreign_commit_detected():
    mine = [("aa110000000000000000000000000000000000aa", "state-health role change"),
            ("bb220000000000000000000000000000000000bb", "own work")]
    others = {"pr/host-swapchurn-3": {"aa110000000000000000000000000000000000aa"}}
    findings = analyze(mine, others, [], [], 25)
    assert _kinds(findings) == ["FOREIGN"]
    assert "aa1100000" in findings[0].message
    assert "pr/host-swapchurn-3" in findings[0].message
    assert "another branch's commit" in findings[0].message


def test_no_foreign_commits_clean():
    mine = [("cc300000000000000000000000000000000000cc", "own work")]
    others = {"pr/other": {"dd400000000000000000000000000000000000dd"}}
    assert analyze(mine, others, ["scripts/ci/x.py"], [], 25) == []


def test_same_foreign_commit_on_local_and_remote_refs_is_one_finding():
    sha = "aa110000000000000000000000000000000000aa"
    findings = analyze(
        [(sha, "foreign work")],
        {"pr/parent": {sha}, "origin/pr/parent": {sha}},
        [], [], 25,
    )
    assert _kinds(findings) == ["FOREIGN"]
    assert "also on origin/pr/parent, pr/parent" in findings[0].message


def test_out_of_scope_path_detected():
    findings = analyze([("ee500000000000000000000000000000000000ee", "w")],
                       {}, ["scripts/ci/ok.py", "state/manager/profiles/x.json"],
                       ["scripts/ci/*"], 25)
    assert _kinds(findings) == ["OUT-OF-SCOPE"]
    assert "state/manager/profiles/x.json" in findings[0].message


def test_allow_globs_respected():
    findings = analyze([("ff600000000000000000000000000000000000ff", "w")],
                       {}, ["scripts/ci/a.py", "scripts/ci/sub/b.py", "tests/t.py"],
                       ["scripts/ci/*", "tests/*"], 25)
    assert findings == []


def test_max_files_tripwire():
    changed = ["f%02d" % i for i in range(26)]
    findings = analyze([], {}, changed, [], 25)
    assert _kinds(findings) == ["TOO-MANY-FILES"]
    assert "26" in findings[0].message and "25" in findings[0].message


def test_max_files_exactly_at_limit_is_clean():
    changed = ["f%02d" % i for i in range(25)]
    assert analyze([], {}, changed, [], 25) == []


def test_empty_findings_ok():
    assert analyze([], {}, [], [], 25) == []


def test_all_checks_can_fire_together():
    mine = [("aa110000000000000000000000000000000000aa", "x")]
    findings = analyze(mine, {"other": {"aa110000000000000000000000000000000000aa"}},
                       ["a", "b", "z"], ["a", "b"], 2)
    assert _kinds(findings) == ["FOREIGN", "OUT-OF-SCOPE", "TOO-MANY-FILES"]


# --- CLI contract (no repo needed for argument plumbing) ------------------------


def test_cli_unknown_branch_errors_rc2(tmp_path):
    rc = main(["--repo", str(tmp_path), "--branch", "nope", "--base", "origin/master"])
    assert rc == 2


# --- integration: throwaway repo, the incident shape ----------------------------


GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "HOME": os.environ.get("HOME", "/tmp")}


def _git(repo, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", repo] + list(args),
                   check=True, capture_output=True, env={**os.environ, **GIT_ENV})


@pytest.fixture()
def incident_repo(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(str(repo), "init", "-q", "-b", "master")
    (repo / "f.txt").write_text("base\n")
    _git(str(repo), "add", "-A")
    _git(str(repo), "commit", "-q", "-m", "base")
    # an "open PR" branch with its own commits
    _git(str(repo), "checkout", "-q", "-b", "pr/host-swapchurn-3")
    (repo / "side.txt").write_text("foreign\n")
    _git(str(repo), "add", "-A")
    _git(str(repo), "commit", "-q", "-m", "state-health role change")
    # a fake remote-tracking base ref standing in for origin/master
    _git(str(repo), "update-ref", "refs/remotes/origin/master",
         subprocess.run(["git", "-C", str(repo), "rev-parse", "master"],
                        capture_output=True, text=True, check=True).stdout.strip())
    _git(str(repo), "checkout", "-q", "master")
    return repo


def test_integration_foreign_fires_for_branch_cut_from_side(incident_repo, capsys):
    repo = str(incident_repo)
    _git(repo, "checkout", "-q", "-b", "pr/victim", "pr/host-swapchurn-3")
    (incident_repo / "own.txt").write_text("own\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "victim's own work")
    rc = main(["--repo", repo, "--branch", "pr/victim", "--base", "origin/master"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "FOREIGN:" in out
    assert "pr/host-swapchurn-3" in out
    assert "state-health role change" in out
    assert out.strip().endswith("pr_scope_check: fail")


def test_integration_branch_from_master_is_clean(incident_repo, capsys):
    repo = str(incident_repo)
    _git(repo, "checkout", "-q", "-b", "pr/clean", "master")
    (incident_repo / "clean.txt").write_text("clean\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "clean work")
    rc = main(["--repo", repo, "--branch", "pr/clean", "--base", "origin/master"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "FOREIGN" not in out
    assert out.strip().endswith("pr_scope_check: pass")


def test_integration_cron_clean_is_silent_and_json_dirty(incident_repo, capsys):
    repo = str(incident_repo)
    _git(repo, "checkout", "-q", "-b", "pr/clean", "master")
    (incident_repo / "clean.txt").write_text("clean\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "clean work")
    assert main(["--repo", repo, "--branch", "pr/clean", "--base", "origin/master", "--cron"]) == 0
    assert capsys.readouterr().out == ""
