#!/usr/bin/env python3
"""Tests for state_db_backup.py — compressed, verified, bounded backups."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import state_db_backup as backup  # noqa: E402

pytestmark = pytest.mark.skipif(
    shutil.which("zstd") is None, reason="zstd not installed"
)


def _make_db(path: Path, rows: int = 3, fts: bool = False) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, content TEXT)")
        conn.executemany(
            "INSERT INTO messages(content) VALUES (?)",
            [(f"message {i}",) for i in range(rows)],
        )
        if fts:
            conn.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(content)")
            conn.execute(
                "CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN "
                "INSERT INTO messages_fts(content) VALUES (new.content); END"
            )
        conn.commit()
    finally:
        conn.close()


def _args(db: Path, dest: Path, **overrides):
    argv = ["--db", str(db), "--dest", str(dest), "--min-free-gb", "0"]
    for key, value in overrides.items():
        flag = "--" + key.replace("_", "-")
        if isinstance(value, bool):
            if value:
                argv.append(flag)
        else:
            argv.extend([flag, str(value)])
    return backup.build_parser().parse_args(argv)


def test_backup_creates_verified_archive(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db, rows=3)
    result = backup.run(_args(db, tmp_path / "backups"))

    assert result["ok"] is True
    archive = Path(result["archive"])
    assert archive.is_file() and archive.suffix == ".zst"
    assert result["messages"] == 3

    manifest = json.loads(
        archive.with_name(archive.name[: -len(".db.zst")] + ".json").read_text()
    )
    assert manifest["quick_check"] == "ok"
    assert manifest["messages"] == 3
    assert manifest["archive_bytes"] == archive.stat().st_size
    assert manifest["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    # The raw copy and its SQLite sidecars must be gone after success.
    assert not list((tmp_path / "backups").glob(".*.tmp.*"))


def test_exclude_fts_drops_rebuildable_indexes(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db, rows=2, fts=True)
    result = backup.run(_args(db, tmp_path / "backups", exclude_fts=True))
    assert result["ok"] is True

    # Exercise the transform directly on a copy so the assertion is readable.
    copy = tmp_path / "copy.db"
    backup.online_backup(db, copy)
    dropped = backup.drop_rebuildable_indexes(copy)
    assert "messages_fts" in dropped
    conn = sqlite3.connect(str(copy))
    try:
        names = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'messages_fts%'"
            )
        ]
        assert names == []
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
    finally:
        conn.close()


def _make_db_with_trigram_vtable_last(path: Path) -> None:
    """Reproduce the live manager DB's sqlite_master order.

    2026-11-03: messages_fts_trigram_{data,idx,docsize,config} are listed
    BEFORE the virtual table itself (a schema migration rewrote the vtable
    row). Dropping every matching table in rowid order therefore drops the
    shadow tables first, and DROP TABLE on the vtable then fails with
    "vtable constructor failed: messages_fts_trigram".
    """
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, content TEXT)")
        conn.executemany(
            "INSERT INTO messages(content) VALUES (?)", [("a",), ("b",)]
        )
        conn.execute(
            "CREATE VIRTUAL TABLE messages_fts_trigram USING fts5("
            "content, content='messages', tokenize='trigram')"
        )
        conn.execute(
            "CREATE VIEW messages_fts_trigram_src AS "
            "SELECT rowid, content FROM messages_fts_trigram"
        )
        conn.execute(
            "CREATE TRIGGER messages_fts_trigram_insert AFTER INSERT ON messages "
            "BEGIN INSERT INTO messages_fts_trigram(rowid, content) "
            "VALUES (new.id, new.content); END"
        )
        conn.commit()
        (root,) = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name='messages_fts_trigram'"
        ).fetchone()
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute("DELETE FROM sqlite_master WHERE name='messages_fts_trigram'")
        conn.execute(
            "INSERT INTO sqlite_master(type,name,tbl_name,rootpage,sql) "
            "VALUES('table','messages_fts_trigram','messages_fts_trigram',?,?)",
            (
                root,
                "CREATE VIRTUAL TABLE messages_fts_trigram USING fts5("
                "content, content='messages', tokenize='trigram')",
            ),
        )
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
        conn.execute(f"PRAGMA schema_version={version + 1}")
        conn.execute("PRAGMA writable_schema=OFF")
        conn.commit()
    finally:
        conn.close()


def test_exclude_fts_drops_vtable_before_shadow_tables(tmp_path):
    """Regression for the 2026-11-03 live backup failure."""
    db = tmp_path / "state.db"
    _make_db_with_trigram_vtable_last(db)
    copy = tmp_path / "copy.db"
    backup.online_backup(db, copy)
    dropped = backup.drop_rebuildable_indexes(copy)
    assert "messages_fts_trigram" in dropped
    conn = sqlite3.connect(str(copy))
    try:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        leftover = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE '%fts%'"
            )
        ]
        assert leftover == []
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
    finally:
        conn.close()


def test_retention_keeps_newest_and_recent_days(tmp_path):
    now = time.time()
    archives = []
    for i, age_days in enumerate((0, 1, 2, 3)):
        path = tmp_path / f"manager-{i}.db.zst"
        path.write_bytes(b"x" * 10)
        os.utime(path, (now - age_days * 86400,) * 2)
        archives.append(path)

    deleted = backup.select_for_deletion(
        archives, keep_daily=2, keep_weekly=0, max_bytes=10**9
    )
    kept = set(archives) - set(deleted)
    assert archives[0] in kept  # newest
    assert archives[1] in kept  # yesterday
    assert archives[2] in deleted
    assert archives[3] in deleted


def test_max_bytes_trims_oldest_non_newest(tmp_path):
    now = time.time()
    archives = []
    for i in range(5):
        path = tmp_path / f"manager-{i}.db.zst"
        path.write_bytes(b"x" * 100)
        os.utime(path, (now - i * 60,) * 2)
        archives.append(path)

    deleted = backup.select_for_deletion(
        archives, keep_daily=10, keep_weekly=10, max_bytes=250
    )
    kept = [p for p in archives if p not in deleted]
    assert archives[0] in kept
    assert sum(p.stat().st_size for p in kept) <= 250
    assert len(deleted) >= 3


def test_free_space_gate_refuses(monkeypatch, tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    monkeypatch.setattr(backup, "free_bytes", lambda _path: 0)
    with pytest.raises(backup.GateError):
        backup.run(_args(db, tmp_path / "backups", min_free_gb=25))
    assert not list((tmp_path / "backups").glob("*.db.zst"))


def test_require_mount_refuses_a_directory(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    dest = tmp_path / "not-a-mount"
    dest.mkdir()
    with pytest.raises(backup.GateError):
        backup.run(_args(db, dest, require_mount=True))


def test_corrupt_source_fails_before_writing(tmp_path):
    db = tmp_path / "state.db"
    db.write_bytes(b"this is not a sqlite database")
    with pytest.raises((backup.BackupError, sqlite3.DatabaseError)):
        backup.run(_args(db, tmp_path / "backups"))
    assert not list((tmp_path / "backups").glob("*.db.zst"))
