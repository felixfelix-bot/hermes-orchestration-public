#!/usr/bin/env python3
"""Tests for repo_drift_check (Phase L / L2)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import repo_drift_check as rdc  # noqa: E402


def _git(*a, cwd):
    subprocess.run(["git", *a], cwd=cwd, check=True,
                   capture_output=True, text=True)


def _fixture(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", "-b", "master", cwd=repo)
    (repo / "scripts/engine").mkdir(parents=True)
    (repo / "scripts/engine/a.py").write_text("A\n")
    (repo / "scripts/engine/b.py").write_text("B\n")
    (repo / "scripts/livec").mkdir(parents=True)
    (repo / "scripts/livec/skill.md").write_text("S\n")
    _git("add", "-A", cwd=repo)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init", cwd=repo)
    wt = tmp_path / "wt"
    _git("worktree", "add", "--quiet", "--detach", str(wt), "master", cwd=repo)

    live = tmp_path / "live"
    live.mkdir()
    (live / "a.py").write_text("A\n")          # in sync
    (live / "b.py").write_text("DIFFERENT\n")  # drifted (default: live-newer)
    (live / "skill.md").write_text("S\n")      # authority=live
    # deterministic direction: b.py edited in the future => LIVE_NEWER
    future = time.time() + 100000
    os.utime(live / "b.py", (future, future))

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "version": 1, "default_authority": "repo",
        "rules": [
            {"id": "engine", "kind": "dir", "repo_dir": "scripts/engine",
             "live_dir": str(live), "include": ["*.py"], "recurse": False,
             "authority": "repo"},
            {"id": "livec", "kind": "dir", "repo_dir": "scripts/livec",
             "live_dir": str(live), "include": ["*.md"], "recurse": False,
             "authority": "live"},
        ],
        "exempt": {"patterns": ["**/*.db"]},
    }))
    return repo, wt, live, manifest


def _run(repo, wt, manifest, *extra):
    argv = ["--repo", str(repo), "--root", str(repo), "--base-ref", "master",
            "--worktree", str(wt), "--manifest", str(manifest),
            "--state", str(repo.parent / "state.json"), *extra]
    return rdc.main(argv)


def test_drift_detected(tmp_path, capsys):
    repo, wt, live, manifest = _fixture(tmp_path)
    rc = _run(repo, wt, manifest, "--json")
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    states = {r["repo_path"]: r["state"] for r in out["rows"]}
    assert states["scripts/engine/a.py"] == rdc.IN_SYNC
    assert states["scripts/engine/b.py"] == rdc.DRIFTED_LIVE_NEWER
    assert "scripts/engine/b.py" in out["new_drift"]


def test_repo_newer_does_not_block(tmp_path, capsys):
    repo, wt, live, manifest = _fixture(tmp_path)
    # b.py last touched at epoch 1 => repo is newer => pending deploy, not a block
    os.utime(live / "b.py", (1, 1))
    rc = _run(repo, wt, manifest, "--json")
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    states = {r["repo_path"]: r["state"] for r in out["rows"]}
    assert states["scripts/engine/b.py"] == rdc.DRIFTED_REPO_NEWER
    assert out["new_drift"] == []


def test_no_drift_after_fix(tmp_path, capsys):
    repo, wt, live, manifest = _fixture(tmp_path)
    (live / "b.py").write_text("B\n")
    rc = _run(repo, wt, manifest)
    assert rc == 0
    out = capsys.readouterr().out
    assert "IN_SYNC=2" in out
    assert "DRIFTED" not in out


def test_live_authority_not_a_failure(tmp_path):
    repo, wt, live, manifest = _fixture(tmp_path)
    m = json.loads(manifest.read_text())
    m["rules"] = [m["rules"][1]]
    manifest.write_text(json.dumps(m))
    assert _run(repo, wt, manifest) == 0


def test_no_fail_flag(tmp_path):
    repo, wt, live, manifest = _fixture(tmp_path)
    assert _run(repo, wt, manifest, "--no-fail") == 0


def test_missing_live(tmp_path, capsys):
    repo, wt, live, manifest = _fixture(tmp_path)
    (live / "a.py").unlink()
    rc = _run(repo, wt, manifest, "--json", "--no-fail")
    out = json.loads(capsys.readouterr().out)
    states = {r["repo_path"]: r["state"] for r in out["rows"]}
    assert states["scripts/engine/a.py"] == rdc.MISSING_LIVE
    assert rc == 0
