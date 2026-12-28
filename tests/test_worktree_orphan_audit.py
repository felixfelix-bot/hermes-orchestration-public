#!/usr/bin/env python3
"""Tests for worktree_orphan_audit.py (Phase 3, 2026-10-30)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import worktree_orphan_audit as wa  # noqa: E402


def _aged(path: Path, days: float, now: float) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    t = now - days * 86400
    os.utime(path, (t, t))
    return path


def _by_name(entries, name):
    return next(e for e in entries if e["name"] == name)


def test_non_git_old_is_quarantine_and_young_is_review(tmp_path):
    now = time.time()
    _aged(tmp_path / "old-junk", 30, now)
    _aged(tmp_path / "new-junk", 1, now)
    entries = wa.audit(tmp_path, orphan_max_age_days=14, now=now, cwds=set())
    assert _by_name(entries, "old-junk")["decision"] == "quarantine"
    assert _by_name(entries, "new-junk")["decision"] == "review"
    assert _by_name(entries, "old-junk")["kind"] == "non-git"


def test_plain_clone_is_quarantined_when_old(tmp_path):
    now = time.time()
    clone = tmp_path / "clone"
    clone.mkdir()
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    t = now - 30 * 86400
    os.utime(clone, (t, t))
    entries = wa.audit(tmp_path, orphan_max_age_days=14, now=now, cwds=set())
    e = _by_name(entries, "clone")
    assert e["kind"] == "plain-clone"
    assert e["decision"] == "quarantine"


def test_broken_gitdir_is_detected(tmp_path):
    now = time.time()
    d = _aged(tmp_path / "broken", 30, now)
    (d / ".git").write_text("gitdir: /nonexistent/worktree\n")
    entries = wa.audit(tmp_path, orphan_max_age_days=14, now=now, cwds=set())
    assert _by_name(entries, "broken")["kind"] == "broken"


def test_registered_clean_worktree_is_kept(tmp_path):
    now = time.time()
    main = tmp_path / "main"
    main.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "master", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(main), "config", "user.name", "t"], check=True)
    (main / "a").write_text("a")
    subprocess.run(["git", "-C", str(main), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(main), "commit", "-qm", "init"], check=True)
    root = tmp_path / "wts"
    root.mkdir()
    wt = root / "ho-task"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt)],
                   check=True)
    entries = wa.audit(root, orphan_max_age_days=14, now=now, cwds=set())
    e = _by_name(entries, "ho-task")
    assert e["kind"] == "registered"
    assert e["decision"] == "keep"


def test_in_use_forces_review():
    assert wa.decide("non-git", age_days=99, dirty=0, unique=0, in_use=True,
                     orphan_max_age_days=14) == "review"
    assert wa.decide("broken", age_days=99, dirty=0, unique=0, in_use=False,
                     orphan_max_age_days=14) == "quarantine"


def test_dirty_or_unique_forces_review():
    assert wa.decide("registered", age_days=99, dirty=1, unique=0, in_use=False,
                     orphan_max_age_days=14) == "review"
    assert wa.decide("registered", age_days=99, dirty=0, unique=2, in_use=False,
                     orphan_max_age_days=14) == "review"


def test_apply_quarantines_and_removes(tmp_path, capsys):
    now = time.time()
    root = tmp_path / "wts"
    _aged(root / "junk-a", 30, now)
    _aged(root / "junk-b", 40, now)
    qdir = tmp_path / "q"
    rc = wa.main(["--root", str(root), "--apply", "--json", "--no-size",
                  "--orphan-max-age-days", "14", "--quarantine-dir", str(qdir)])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert len(report["applied"]) == 2
    assert not (root / "junk-a").exists() and not (root / "junk-b").exists()
    manifest = (qdir / "manifest.jsonl").read_text().splitlines()
    assert len(manifest) == 2
    for line in manifest:
        art = json.loads(line)
        assert Path(art["tar"]).is_file()
        assert len(art["sha256"]) == 64


def test_dry_run_does_not_remove(tmp_path, capsys):
    now = time.time()
    root = tmp_path / "wts"
    _aged(root / "junk", 30, now)
    rc = wa.main(["--root", str(root), "--json", "--no-size",
                  "--orphan-max-age-days", "14"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["applied"] == []
    assert (root / "junk").exists()


def test_budget_declares_worktree_limits():
    budget = json.loads((ROOT / "state/fleet/disk_budget.json").read_text())
    assert budget["worktrees_max_gb"] > 0
    assert budget["orphan_max_age_days"] >= 1
