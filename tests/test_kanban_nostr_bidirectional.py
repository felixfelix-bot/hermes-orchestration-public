#!/usr/bin/env python3
"""node-b-M2a — bidirectional kanban sync must actually RUN, and fail loudly.

Covers `state/manager/scripts/kanban-nostr-replicate.py` (kind 38010) and the two
cron wrapper scripts. The LWW/conflict-resolution semantics are covered by
`tests/test_kanban_nostr_lww.py`; this file covers the deployment contract that
made the feature a silent no-op in production.

Acceptance criteria (card t_36ca6f0f, "work in both directions"):

  1. Bidirectional mode must be single-entry: one invocation that both
     publishes local changes and applies remote ones, so scheduling the sync
     cannot half-exist (this host had an inbound job and NO outbound job).
  2. Key resolution must not depend on one hardcoded path that is absent:
     `~/nostr-glasses/secrets/.env` does not exist on the node-b node, and the
     inbound cron ran 9536 times printing "No Nostr key configured" with rc=0.
     The resolver must consult an env override and the host's real key
     locations, and a missing key must be a REPORTED failure, not silent exit 0.
  3. A blocked run must be observable: exit rc != 0 (or an explicit marker)
     when the sync cannot do its job, so a cron watchdog can see it.
  4. Board coverage: the replicator must be willing to sync all boards (it
     already does) — asserted so a future "human-gate only" regression fails.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "state" / "manager" / "scripts" / "kanban-nostr-replicate.py"
OUTBOUND_SH = REPO / "state" / "manager" / "scripts" / "nostr-kanban-sync.sh"
INBOUND_SH = REPO / "state" / "manager" / "scripts" / "nostr-kanban-inbound-sync.sh"


def _load():
    spec = importlib.util.spec_from_file_location("kanban_nostr_replicate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


k = _load()


SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT,
    status TEXT NOT NULL, priority INTEGER DEFAULT 0, created_by TEXT,
    created_at INTEGER NOT NULL, started_at INTEGER, completed_at INTEGER,
    workspace_kind TEXT NOT NULL DEFAULT 'scratch', workspace_path TEXT,
    branch_name TEXT, tenant TEXT, result TEXT, idempotency_key TEXT,
    max_runtime_seconds INTEGER, skills TEXT, model_override TEXT,
    max_retries INTEGER, goal_mode INTEGER, goal_max_turns INTEGER,
    session_id TEXT
);
CREATE TABLE task_comments (
    id INTEGER PRIMARY KEY, task_id TEXT, author TEXT, body TEXT,
    created_at INTEGER
);
CREATE TABLE task_links (parent_id TEXT, child_id TEXT);
CREATE TABLE task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT, payload TEXT
);
"""


@pytest.fixture()
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(k, "STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(k, "BOARDS_DIR", str(tmp_path / "boards"))
    db = tmp_path / "boards" / "b" / "kanban.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()
    return db


# ── 1. Single-entry bidirectional mode ───────────────────────────────────────


def _mode_flags():
    """The CLI flags `main()` declares, parsed from the source."""
    src = SCRIPT.read_text()
    return set(re.findall(r'add_argument\(\s*"(--[a-z-]+)"', src))


def test_bidirectional_mode_exists():
    """Card requirement 1+2+3 in ONE scheduled invocation.

    Two separate half-jobs is what broke this host: the inbound job existed,
    the outbound one was never created. A single `--sync` mode makes the
    bidirectional contract schedulable as one unit.
    """
    assert "--sync" in _mode_flags(), (
        "expected a single --sync mode that publishes AND applies; "
        f"got {sorted(_mode_flags())}"
    )


def test_sync_mode_runs_both_directions(board, monkeypatch):
    """--sync must call the outbound publisher AND the inbound applier."""
    calls = []
    monkeypatch.setenv("NOSTR_SECRET_KEY", "00" * 32)
    monkeypatch.setattr(k, "outbound", lambda *a, **kw: calls.append("outbound"))
    monkeypatch.setattr(k, "inbound", lambda *a, **kw: calls.append("inbound"))
    k.run_sync("00" * 32, k.DEFAULT_RELAYS, dry_run=False)
    assert calls == ["outbound", "inbound"], (
        f"--sync must do both directions in order; did {calls}"
    )


def test_sync_outbound_failure_does_not_skip_inbound(board, monkeypatch):
    """An outbound crash must not stop the inbound half (and vice versa)."""
    calls = []

    def boom(*a, **kw):
        calls.append("outbound")
        raise RuntimeError("relay down")

    monkeypatch.setattr(k, "outbound", boom)
    monkeypatch.setattr(k, "inbound", lambda *a, **kw: calls.append("inbound"))
    errors = k.run_sync("00" * 32, k.DEFAULT_RELAYS, dry_run=False)
    assert "inbound" in calls, "inbound must still run after outbound fails"
    assert errors, "the failure must be reported back to the caller"


# ── 2. Key resolution is multi-path, not one hardcoded file ──────────────────


def _write_key(path: Path, key: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"export NOSTR_SECRET_KEY={key}\n")


def test_key_resolves_from_env_override(tmp_path, monkeypatch):
    """An explicit env var must win — it is how the fleet injects secrets."""
    monkeypatch.setenv("KANBAN_NOSTR_KEY_FILE", str(tmp_path / "nope"))
    monkeypatch.setenv("NOSTR_SECRET_KEY", "aa" * 32)
    assert k.get_secret_key() == "aa" * 32


def test_key_resolves_from_configured_file(tmp_path, monkeypatch):
    """KANBAN_NOSTR_KEY_FILE points at the host's real key location."""
    monkeypatch.delenv("NOSTR_SECRET_KEY", raising=False)
    kf = tmp_path / "secrets" / ".env"
    _write_key(kf, "bb" * 32)
    monkeypatch.setenv("KANBAN_NOSTR_KEY_FILE", str(kf))
    assert k.get_secret_key() == "bb" * 32


def test_key_resolves_from_a_candidate_when_default_absent(tmp_path, monkeypatch):
    """The node-b node has no ~/nostr-glasses/secrets/.env at all.

    A key present at ANY configured candidate location must be found, so the
    resolver is not hostage to one path that exists only on the other machine.
    """
    monkeypatch.delenv("NOSTR_SECRET_KEY", raising=False)
    monkeypatch.delenv("KANBAN_NOSTR_KEY_FILE", raising=False)
    kf = tmp_path / "alt" / ".env"
    _write_key(kf, "cc" * 32)
    monkeypatch.setattr(k, "KEY_FILE_CANDIDATES", [str(kf)])
    assert k.get_secret_key() == "cc" * 32


def test_missing_key_is_reported_not_silently_ok(tmp_path, monkeypatch, capsys):
    """The 9536-run silent no-op is the bug: rc=0 with 'No Nostr key configured'.

    Resolving nothing must be an explicit, non-zero, named outcome.
    """
    monkeypatch.delenv("NOSTR_SECRET_KEY", raising=False)
    monkeypatch.delenv("KANBAN_NOSTR_KEY_FILE", raising=False)
    monkeypatch.setattr(k, "KEY_FILE_CANDIDATES", [str(tmp_path / "absent")])
    with pytest.raises(k.MissingKeyError):
        k.require_secret_key()


# ── 3. The wrappers must not swallow a missing key as success ────────────────


def test_outbound_wrapper_surfaces_missing_key():
    """`source … || { echo …; exit 0; }` is the silent-success bug.

    A missing key must not exit 0 from the outbound wrapper.
    """
    assert "exit 0" not in OUTBOUND_SH.read_text().split("Nostr key")[1][:80], (
        "outbound wrapper still exits 0 when no Nostr key is configured"
    )


def test_inbound_wrapper_uses_the_replicator_for_all_boards():
    """Both wrappers must delegate to the shared engine (all boards), not
    re-implement a human-gate-only loop."""
    for sh, mode in ((OUTBOUND_SH, "--outbound"), (INBOUND_SH, "--inbound")):
        assert "kanban-nostr-replicate.py" in sh.read_text(), (
            f"{sh.name} must delegate to the replicator"
        )


# ── 4. Board coverage: no board is silently exempt ───────────────────────────


def test_all_boards_are_listed_for_sync(board, monkeypatch):
    """The replicator covers every board with a kanban.db (privacy exclusions
    are a separate, explicit list)."""
    boards = k.list_boards()
    assert "b" in boards


def test_privacy_exclusions_remain_explicit():
    """All-boards sync must not mean 'publish everything': the client-privacy
    incident requires an explicit exclusion list."""
    assert isinstance(k.EXCLUDE_BOARDS, set)
    assert k.EXCLUDE_BOARDS, "privacy exclusions must not be emptied"
