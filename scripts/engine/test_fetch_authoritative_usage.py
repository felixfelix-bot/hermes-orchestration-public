"""Tests for fetch_authoritative_usage.

The dangerous failure is SILENT: if the pull returns a stub (node-f's local db has
~1.5k rows vs the authoritative >500k), every dashboard silently renders ~0.3% of
the real traffic. So the stub guard and the atomic swap are the properties under
test, not the plumbing.
"""
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_authoritative_usage as F


def make_db(path: Path, rows: int) -> Path:
    """A ledger with the REAL schema the fleet's readers depend on."""
    c = sqlite3.connect(str(path))
    c.execute("""create table if not exists api_calls (
        id integer primary key, ts real, key_name text, key_suffix text,
        model text, prompt_tokens integer, completion_tokens integer,
        total_tokens integer, cost_usd real, caller text)""")
    c.executemany(
        "insert into api_calls (ts, key_name, model, total_tokens, cost_usd, caller)"
        " values (0.0, 'k', 'm', 1, 0.0, 'c')", [()] * rows)
    c.commit()
    c.close()
    return path


def test_row_count_reads_a_real_ledger(tmp_path):
    db = make_db(tmp_path / "z.db", 7)
    assert F.row_count(db) == 7


def test_row_count_is_minus_one_for_a_non_db(tmp_path):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a sqlite file at all")
    assert F.row_count(junk) == -1, "a corrupt file must not look like an empty ledger"


def test_structurally_broken_ledger_is_rejected(tmp_path):
    """HIGH (round 1): a file that answers count(*) but is missing required
    columns must NOT be publishable."""
    bad = tmp_path / "bad.db"
    c = sqlite3.connect(str(bad))
    c.execute("create table api_calls (id integer primary key)"); c.commit(); c.close()
    rows, err = F.verify_ledger(bad)
    assert rows == -1 and "missing columns" in err, (rows, err)


def test_quick_check_failure_is_rejected(tmp_path):
    """A file whose header is intact but whose pages are corrupt must fail."""
    db = make_db(tmp_path / "z.db", 5)
    with open(db, "r+b") as fh:        # scribble over a page to corrupt it
        fh.seek(4096); fh.write(b"\x00" * 512)
    rows, err = F.verify_ledger(db)
    assert rows == -1, f"corrupt db accepted: rows={rows} err={err}"


def test_destination_untouched_on_failed_swap(tmp_path, monkeypatch):
    """HIGH (round 2): if the swap fails, the live destination must be restored
    EXACTLY — same rows, sidecars intact. Nothing may be altered without a
    successful refresh."""
    dest = make_db(tmp_path / "zai_usage.db", 7)
    wal = Path(str(dest) + "-wal"); wal.write_bytes(b"live-wal")

    def fake_snapshot(host, remote_db, staging):
        make_db(staging, 500_000)

    monkeypatch.setattr(F, "snapshot_remote", fake_snapshot)

    real_replace = F.os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        # fail exactly on the swap of the NEW generation into place
        calls["n"] += 1
        if str(src).endswith("staged.db"):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst)

    monkeypatch.setattr(F.os, "replace", flaky_replace)
    with pytest.raises(OSError):
        F.fetch(dest=dest, min_rows=100_000)
    # destination fully restored: same data AND its WAL back
    assert F.row_count(dest) == 7, "destination content changed on a failed swap"
    assert wal.exists() and wal.read_bytes() == b"live-wal", "destination WAL lost"


def test_no_stale_sidecars_after_a_successful_swap(tmp_path, monkeypatch):
    """HIGH (round 2): after a successful refresh the old -wal/-shm must be gone,
    so SQLite can never replay a stale WAL over the new database."""
    dest = make_db(tmp_path / "zai_usage.db", 2)
    Path(str(dest) + "-wal").write_bytes(b"stale")
    Path(str(dest) + "-shm").write_bytes(b"stale")

    def fake_snapshot(host, remote_db, staging):
        make_db(staging, 500_000)

    monkeypatch.setattr(F, "snapshot_remote", fake_snapshot)
    F.fetch(dest=dest, min_rows=100_000)
    assert F.row_count(dest) == 500_000
    assert not Path(str(dest) + "-wal").exists(), "stale WAL survived the refresh"
    assert not Path(str(dest) + "-shm").exists(), "stale SHM survived the refresh"

def test_stub_is_refused_and_the_live_db_is_left_alone(tmp_path, monkeypatch):
    """The core safety property: a small (stub) source must NOT overwrite the
    destination, and must fail loudly."""
    dest = make_db(tmp_path / "zai_usage.db", 5)

    def fake_snapshot(host, remote_db, staging):
        make_db(staging, 1545)          # node-f's stub row count

    monkeypatch.setattr(F, "snapshot_remote", fake_snapshot)
    with pytest.raises(SystemExit) as e:
        F.fetch(dest=dest, min_rows=100_000)
    assert "stub" in str(e.value)
    assert F.row_count(dest) == 5, "the existing db must be untouched on refusal"


def test_good_pull_replaces_atomically_and_removes_stale_sidecars(tmp_path, monkeypatch):
    dest = make_db(tmp_path / "zai_usage.db", 2)
    # simulate leftover WAL/SHM from the previous generation
    (Path(str(dest) + "-wal")).write_bytes(b"stale")
    (Path(str(dest) + "-shm")).write_bytes(b"stale")

    def fake_snapshot(host, remote_db, staging):
        make_db(staging, 500_000)

    monkeypatch.setattr(F, "snapshot_remote", fake_snapshot)
    res = F.fetch(dest=dest, min_rows=100_000)
    assert res["rows"] == 500_000 and res["previous"] == 2
    assert F.row_count(dest) == 500_000
    assert not (Path(str(dest) + "-wal")).exists()
    assert not (Path(str(dest) + "-shm")).exists()


def test_failed_rsync_does_not_touch_the_live_db(tmp_path, monkeypatch):
    dest = make_db(tmp_path / "zai_usage.db", 9)

    def boom(host, remote_db, staging):
        raise F.FetchError("fetch: rsync failed: connection reset")

    monkeypatch.setattr(F, "snapshot_remote", boom)
    with pytest.raises(SystemExit):
        F.fetch(dest=dest)
    assert F.row_count(dest) == 9, "a failed pull must never damage the live db"


def test_dry_run_reports_without_writing(tmp_path, monkeypatch, capsys):
    dest = make_db(tmp_path / "zai_usage.db", 3)

    def fake_snapshot(host, remote_db, staging):
        make_db(staging, 500_000)

    monkeypatch.setattr(F, "snapshot_remote", fake_snapshot)
    res = F.fetch(dest=dest, dry_run=True)
    assert res["dry_run"] is True and res["rows"] == 500_000
    assert F.row_count(dest) == 3, "dry-run must not modify the destination"
    assert "dry-run" in capsys.readouterr().out


def test_no_temp_files_are_left_behind(tmp_path, monkeypatch):
    dest = make_db(tmp_path / "zai_usage.db", 2)

    def fake_snapshot(host, remote_db, staging):
        make_db(staging, 500_000)

    monkeypatch.setattr(F, "snapshot_remote", fake_snapshot)
    F.fetch(dest=dest, min_rows=100_000)
    leftovers = [p.name for p in dest.parent.iterdir() if p.name.startswith(".zai-usage-fetch.")]
    assert leftovers == [], f"temp dirs left behind: {leftovers}"


def test_partial_rollback_reports_the_verified_state(tmp_path, monkeypatch):
    """MEDIUM (round 4): if the DB restore SUCCEEDS but a sidecar restore fails,
    the error must not claim the previous generation is at `backup` (it is gone)
    nor that the live path lacks the previous database (it has it)."""
    dest = make_db(tmp_path / "zai_usage.db", 5)
    Path(str(dest) + "-wal").write_bytes(b"live-wal")

    def fake_snapshot(host, remote_db, staging):
        make_db(staging, 500_000)

    monkeypatch.setattr(F, "snapshot_remote", fake_snapshot)

    real_replace = F.os.replace

    def flaky(src, dst):
        s, d = str(src), str(dst)
        if s.endswith("staged.db"):
            raise OSError(28, "No space left on device")      # the swap fails
        if s.endswith("previous-wal"):
            raise OSError(28, "No space left on device")      # the sidecar restore fails
        return real_replace(src, dst)

    monkeypatch.setattr(F.os, "replace", flaky)
    with pytest.raises(SystemExit) as e:
        F.fetch(dest=dest, min_rows=100_000)
    msg = str(e.value)
    # the DB restore DID succeed, so dest holds the previous database
    assert "PREVIOUS DATABASE IS RESTORED" in msg, msg
    assert "does NOT hold the previous database" not in msg, msg
    # and the message must not point at a backup that no longer exists
    assert "previous generation still at" not in msg, msg
    assert F.row_count(dest) == 5, "the previous database was not actually restored"
