"""Safety contracts for worktree_quarantine.py (2026-11-28).

The weekly job runs with --apply on a 7-day idle threshold against DQ05. These
tests pin the safer contract: 30-day default, dry-run wrapper, and a denylist
for backup/old directories that must never be moved.
"""
from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "worktree_quarantine_under_test", ROOT / "scripts" / "fleet" / "worktree_quarantine.py"
)
wq = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(wq)


def _old(path: Path, days: int = 40) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    ts = time.time() - days * 86400
    os.utime(path, (ts, ts))
    return path


def _candidates(tmp_path, monkeypatch, cards=None):
    monkeypatch.setattr(wq, "open_cards", lambda: set(cards or ()))
    monkeypatch.setattr(wq, "active_cwd", lambda _root: set())
    return wq.candidates(tmp_path, idle_days=30)


def test_candidates_include_old_orphan(tmp_path, monkeypatch):
    old = _old(tmp_path / "old-task")
    assert old in _candidates(tmp_path, monkeypatch)


def test_candidates_skip_recent(tmp_path, monkeypatch):
    recent = tmp_path / "recent-task"
    recent.mkdir()
    assert recent not in _candidates(tmp_path, monkeypatch)


def test_candidates_skip_backup_and_old_names(tmp_path, monkeypatch):
    for name in ("t8ccd77dc.bak-1792809935", "mut-r2.old-20261128", "thing.bak"):
        d = _old(tmp_path / name)
        assert d not in _candidates(tmp_path, monkeypatch), name


def test_candidates_skip_open_card(tmp_path, monkeypatch):
    card = _old(tmp_path / "t_abc123")
    # Worktree names are ``t_<task-id>``; the card id already carries the prefix.
    assert card not in _candidates(tmp_path, monkeypatch, cards={"t_abc123"})


def test_candidates_skip_registered_worktree(tmp_path, monkeypatch):
    d = _old(tmp_path / "registered")
    gitdir = tmp_path / "real-gitdir"
    gitdir.mkdir()
    (d / ".git").write_text(f"gitdir: {gitdir}\n")
    assert d not in _candidates(tmp_path, monkeypatch)


def test_policy_default_is_30_days():
    policy = json.loads((ROOT / "state" / "fleet" / "worktree_quarantine.json").read_text())
    assert policy["idle_days"] == 30


def test_dry_run_does_not_remove(tmp_path, monkeypatch, capsys):
    wt = _old(tmp_path / "worktrees" / "old-task", days=40)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({
        "worktrees_dir": str(tmp_path / "worktrees"),
        "idle_days": 30,
        "remote": "",
        "ledger": str(tmp_path / "ledger.log"),
    }))
    assert wq.main(["--policy", str(policy)]) == 0
    assert wt.exists()
    assert "WOULD MOVE" in capsys.readouterr().out


def test_apply_without_remote_keeps_local(tmp_path, monkeypatch, capsys):
    wt = _old(tmp_path / "worktrees" / "old-task", days=40)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({
        "worktrees_dir": str(tmp_path / "worktrees"),
        "idle_days": 30,
        "remote": "",
        "ledger": str(tmp_path / "ledger.log"),
    }))
    assert wq.main(["--policy", str(policy), "--apply"]) == 0
    assert wt.exists(), "no remote means nothing may be removed"
    assert "no remote configured" in capsys.readouterr().out
