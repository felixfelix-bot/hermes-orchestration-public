#!/usr/bin/env python3
"""Unit tests for last_mile_salvage (commit + push a worktree branch).

Run: python3 scripts/fleet/test_last_mile_salvage.py
"""
from __future__ import annotations

import importlib.util
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


lms = _load("last_mile_salvage")


def _git(*args, cwd):
    subprocess.run(["git", "-C", str(cwd), *args], check=True,
                   capture_output=True, text=True)


def _setup(tmp: Path):
    remote = tmp / "remote.git"
    wt = tmp / "wt"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    _git("config", "user.email", "t@t", cwd=wt)
    _git("config", "user.name", "t", cwd=wt)
    (wt / "a.txt").write_text("x")
    _git("add", "-A", cwd=wt)
    _git("commit", "-qm", "init", cwd=wt)
    _git("branch", "-M", "main", cwd=wt)
    _git("remote", "add", "origin", str(remote), cwd=wt)
    _git("push", "-q", "-u", "origin", "main", cwd=wt)
    return remote, wt


def test_refuses_non_repo(tmp_path=None):
    with tempfile.TemporaryDirectory() as td:
        plain = Path(td) / "plain"
        plain.mkdir()
        res = lms.salvage(plain)
        assert res["ok"] is False and "not a git repo" in res["error"]


def test_salvage_commits_and_pushes(tmp_path=None):
    with tempfile.TemporaryDirectory() as td:
        remote, wt = _setup(Path(td))
        (wt / "b.txt").write_text("y")
        res = lms.salvage(wt, "salvage test", remote="origin", branch="main", push=True)
        assert res["ok"] and res["committed"] and res["pushed"], res
        out = subprocess.run(["git", "-C", str(remote), "show", "main:b.txt"],
                             capture_output=True, text=True)
        assert out.returncode == 0 and "y" in out.stdout


def test_salvage_noop_when_clean(tmp_path=None):
    with tempfile.TemporaryDirectory() as td:
        _remote, wt = _setup(Path(td))
        res = lms.salvage(wt, "noop", branch="main", push=True)
        assert res["ok"] and res["committed"] is False


def test_dry_run_does_not_mutate(tmp_path=None):
    with tempfile.TemporaryDirectory() as td:
        remote, wt = _setup(Path(td))
        (wt / "c.txt").write_text("z")
        res = lms.salvage(wt, "dry", branch="main", push=True, dry_run=True)
        assert res["ok"] and res["steps"] and res["committed"] is False
        # remote unchanged: c.txt not present
        out = subprocess.run(["git", "-C", str(remote), "cat-file", "-e", "main:c.txt"],
                             capture_output=True, text=True)
        assert out.returncode != 0


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                if fn.__code__.co_argcount:
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
