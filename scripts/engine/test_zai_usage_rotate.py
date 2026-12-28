#!/usr/bin/env python3
"""Contract tests for scripts/engine/zai_usage_rotate.py.

These pin the properties the whole rotation scheme rests on:

  * a rotation is only ever triggered by REAL byte size, measured including the
    WAL (a db can look small while its WAL holds the growth);
  * the NEXT db CONTINUES from the last (schema + already-committed rows), so
    turning over does not lose continuity — the operator's explicit requirement;
  * the live name keeps resolving to a real, writable db across the flip, so the
    ~105 hardcoded `zai_usage.db` call sites never notice;
  * the closed db is preserved (never deleted) and can be published;
  * publishing is ONCE-only per closed db — the operator's "avoid re-committing
    the same large file over and over" rule;
  * publishing REFUSES a db that is still live.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("zai_usage_rotate.py")
sys.path.insert(0, str(SCRIPT.parent))
import zai_usage_rotate as R  # noqa: E402


def make_db(path: Path, *, rows: int = 10, big: bool = False) -> Path:
    """A stand-in usage db with the real table set (subset) and a WAL."""
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE api_calls (id INTEGER PRIMARY KEY, key_name TEXT, "
              "prompt_tokens INTEGER, cost_usd REAL)")
    c.execute("CREATE TABLE key_health (key_name TEXT, dispatch_fail INTEGER)")
    for i in range(rows):
        c.execute("INSERT INTO api_calls (key_name, prompt_tokens, cost_usd) "
                  "VALUES (?,?,?)", (f"k{i%3}", 100 + i, 0.001 * i))
    if big:
        # pad well past a small test threshold
        c.execute("CREATE TABLE filler (blob BLOB)")
        c.executemany("INSERT INTO filler VALUES (?)",
                      [(os.urandom(4096),) for _ in range(300)])
    c.commit()
    c.close()
    return path


def wal_size(db: Path) -> int:
    return R._db_bytes(db)


# ------------------------------------------------------------------ thresholds

def test_status_reports_due_when_over_the_limit(tmp_path):
    db = make_db(tmp_path / "zai_usage.db", big=True)
    assert R.rotation_due(db, limit=1024) is True
    assert R.rotation_due(db, limit=10**12) is False


def test_size_counts_the_wal(tmp_path):
    """Growth lands in the -wal before a checkpoint; ignoring it would let the
    live file silently blow past the limit."""
    db = make_db(tmp_path / "zai_usage.db", big=True)
    total = R._db_bytes(db)
    plain = R.live_path(db).stat().st_size
    assert total >= plain, "size must include WAL/shm"
    # the WAL should exist given journal_mode=WAL
    assert Path(str(R.live_path(db)) + "-wal").exists() or total == plain


# ------------------------------------------------------------------- rotation

def test_rotation_is_a_noop_below_the_limit(tmp_path):
    db = make_db(tmp_path / "zai_usage.db", rows=5)
    assert R.rotate(db, limit=10**12) is None
    assert not list(tmp_path.glob("zai_usage.closed.*.db"))


def test_rotation_preserves_continuity(tmp_path):
    """THE core requirement: the new db continues where the old one left off."""
    db = make_db(tmp_path / "zai_usage.db", rows=7, big=True)
    before = sqlite3.connect(db)
    n_before = before.execute("SELECT count(*) FROM api_calls").fetchone()[0]
    before.close()

    closed = R.rotate(db, limit=1024)
    assert closed is not None and closed.is_file()

    # the live name still opens, and sees the same rows (continuity)
    after = sqlite3.connect(db)
    n_after = after.execute("SELECT count(*) FROM api_calls").fetchone()[0]
    # schema carried forward too
    cols = [r[1] for r in after.execute("PRAGMA table_info(api_calls)")]
    after.close()
    assert n_after == n_before, "rotation lost rows — continuity broken"
    assert cols[:3] == ["id", "key_name", "prompt_tokens"]
    # and the live db is the NEW file, not the closed one
    assert R.live_path(db) != closed.resolve()


def test_live_name_stays_writable_across_the_flip(tmp_path):
    """~105 call sites open the live path; it must never be dangling."""
    db = make_db(tmp_path / "zai_usage.db", rows=3, big=True)
    R.rotate(db, limit=1024)
    assert R.live_path(db).is_file()
    c = sqlite3.connect(db)                       # writer through the live name
    c.execute("INSERT INTO api_calls (key_name, prompt_tokens, cost_usd) "
              "VALUES ('post-rotate', 1, 0.0)")
    c.commit()
    got = c.execute("SELECT count(*) FROM api_calls WHERE key_name='post-rotate'"
                    ).fetchone()[0]
    c.close()
    assert got == 1, "the live db must accept writes immediately after rotation"


def test_closed_db_is_preserved_not_deleted(tmp_path):
    db = make_db(tmp_path / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)
    assert closed.is_file(), "rotation must never delete the closed db"


def test_dry_run_changes_nothing(tmp_path):
    db = make_db(tmp_path / "zai_usage.db", rows=3, big=True)
    before = R.live_path(db)
    closed = R.rotate(db, limit=1024, dry_run=True)
    assert closed is not None
    assert R.live_path(db) == before, "dry-run must not move the live file"
    assert not list(tmp_path.glob("zai_usage.closed.*.db"))
    assert not list(tmp_path.glob("*.gz"))


# -------------------------------------------------------------------- publish

def test_publish_compresses_and_records_the_closed_db(tmp_path):
    db = make_db(tmp_path / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)
    entry = R.publish(db, closed, repo=None)
    gz = R.archive_dir(db) / entry["archive"]
    assert gz.is_file()
    # gzip round-trips to the original bytes
    with gzip.open(gz, "rb") as fh:
        head = fh.read(16)
    assert head.startswith(b"SQLite format 3"), "archive is not the real db"
    # manifest records it
    m = json.loads(R.manifest_path(db).read_text())
    assert m["rotations"][0]["closed"] == closed.name
    assert len(m["rotations"][0]["sha256"]) == 64


def test_publish_is_once_only(tmp_path):
    """'avoid re-committing the same large file over and over'."""
    db = make_db(tmp_path / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)
    R.publish(db, closed, repo=None)
    assert R.is_published(db, closed.name) is True
    second = R.publish(db, closed, repo=None)
    assert second.get("skipped") is True, "second publish must be a no-op"
    m = json.loads(R.manifest_path(db).read_text())
    assert len(m["rotations"]) == 1, "manifest must not grow on re-publish"


def test_publish_refuses_a_still_live_db(tmp_path):
    db = make_db(tmp_path / "zai_usage.db", rows=3)
    with pytest.raises(SystemExit):
        R.publish(db, R.live_path(db), repo=None)


def test_publish_refuses_before_any_rotation(tmp_path):
    db = make_db(tmp_path / "zai_usage.db", rows=3)
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db), "publish"],
                       capture_output=True, text=True)
    assert r.returncode == 0
    assert "no closed db" in r.stdout


# ------------------------------------------------------------------ end to end

def test_cli_status_rotate_publish_cycle(tmp_path):
    db = make_db(tmp_path / "zai_usage.db", rows=4, big=True)
    st = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                         "--limit", "1024", "status"],
                        capture_output=True, text=True)
    assert st.returncode == 0 and "due:   YES" in st.stdout

    ro = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                         "--limit", "1024", "rotate"],
                        capture_output=True, text=True)
    assert ro.returncode == 0, ro.stderr[-800:]
    assert "closed" in ro.stdout

    closed = R.closed_dbs(db)
    assert len(closed) == 1, [p.name for p in tmp_path.iterdir()]

    for _ in range(2):      # publish twice — the second must be a no-op
        pub = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                              "--limit", "1024", "publish"],
                             capture_output=True, text=True)
        assert pub.returncode == 0, pub.stderr[-800:]
    m = json.loads(R.manifest_path(db).read_text())
    assert len(m["rotations"]) == 1


# ------------------------------------------- failure paths the reviewer named

def test_live_path_never_goes_missing_on_a_failed_flip(tmp_path, monkeypatch):
    """CRITICAL: if the symlink flip fails, the previous generation must be live.

    Injects the failure at the exact boundary (os.replace of the link) and
    asserts the live name still resolves to a readable db with the original rows.
    """
    db = make_db(tmp_path / "zai_usage.db", rows=5, big=True)
    before = sqlite3.connect(db).execute("SELECT count(*) FROM api_calls").fetchone()[0]

    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst, *a, **k):
        calls["n"] += 1
        # fail the generation switch (the link rename), not earlier renames
        if str(dst).endswith("zai_usage.db") and str(src).endswith(".link"):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(R.os, "replace", flaky_replace)
    with pytest.raises(SystemExit):
        R.rotate(db, limit=1024)
    monkeypatch.undo()

    assert R.live_path(db).is_file(), "live db vanished after a failed flip"
    n = sqlite3.connect(db).execute("SELECT count(*) FROM api_calls").fetchone()[0]
    assert n == before, "rollback lost rows"


def test_stamp_is_collision_resistant(tmp_path):
    """HIGH: two rotations must never select the same names."""
    stamps = {R._stamp() for _ in range(50)}
    assert len(stamps) == 50, "stamps collide — unique names are required"


def test_publish_does_not_mark_published_when_git_fails(tmp_path):
    """HIGH: a failed git op must NOT permanently record the archive."""
    db = make_db(tmp_path / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)
    repo = tmp_path / "repo"
    (repo / "scripts" / "engine").mkdir(parents=True)
    # point the archive helper at a dir INSIDE the fake repo so relative_to works
    with pytest.raises(SystemExit):
        R.publish(db, closed, repo=repo)      # no git repo => git add fails
    assert R.is_published(db, closed.name) is False, \
        "archive was marked published although git failed"


def test_corrupt_manifest_fails_loudly(tmp_path):
    """HIGH: invalid JSON must not be silently read as an empty manifest."""
    db = make_db(tmp_path / "zai_usage.db", rows=3)
    R.archive_dir(db).mkdir(parents=True, exist_ok=True)
    R.manifest_path(db).write_text("{not json")
    with pytest.raises(SystemExit):
        R.load_manifest(db)


def test_manifest_write_is_atomic(tmp_path):
    db = make_db(tmp_path / "zai_usage.db", rows=3)
    R.save_manifest(db, {"rotations": [{"closed": "x"}]})
    assert json.loads(R.manifest_path(db).read_text())["rotations"][0]["closed"] == "x"
    assert not list(R.archive_dir(db).glob(".*tmp")), "temp manifest left behind"


def test_rotation_survives_a_writer_committing_during_the_backup(tmp_path):
    """The concurrent guarantee the tests previously did not exercise.

    A writer commits rows WHILE rotate() runs; every row committed before the
    backup snapshot must appear in the new generation (continuity under load).
    """
    import threading
    db = make_db(tmp_path / "zai_usage.db", rows=5, big=True)
    stop = threading.Event()

    def writer():
        c = sqlite3.connect(db, timeout=30)
        i = 0
        while not stop.is_set() and i < 200:
            try:
                c.execute("INSERT INTO api_calls (key_name, prompt_tokens, cost_usd) "
                          "VALUES ('concurrent', 1, 0.0)")
                c.commit()
                i += 1
            except sqlite3.Error:
                pass
        c.close()

    t = threading.Thread(target=writer)
    t.start()
    try:
        closed = R.rotate(db, limit=1024)
    finally:
        stop.set()
        t.join(timeout=10)

    # the new live db must be readable and contain the pre-rotation rows
    c = sqlite3.connect(db)
    n = c.execute("SELECT count(*) FROM api_calls").fetchone()[0]
    c.close()
    assert closed is not None and closed.is_file()
    assert n >= 5, f"continuity lost under concurrent writes (saw {n})"


# ------------------------------------------------ lock + ordering (round 2)

def test_concurrent_rotations_are_serialised(tmp_path):
    """HIGH: a second rotation must REFUSE while another holds the lock."""
    import fcntl as _fcntl
    db = make_db(tmp_path / "zai_usage.db", rows=5, big=True)
    lock_path = db.with_name("zai_usage_rotate.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                            "--limit", "1024", "--lock-timeout", "3", "rotate"],
                           capture_output=True, text=True, timeout=30)
        assert r.returncode != 0, "child rotated despite the lock being held"
        assert "holds" in (r.stderr + r.stdout).lower()
        assert not R.closed_dbs(db), "child rotated despite the lock being held"
    finally:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        os.close(fd)


def test_manifest_is_not_written_when_git_fails(tmp_path):
    """HIGH (round 3): the manifest must not record an archive before the push.

    With ordering [commit archive -> push -> write manifest], a failed git step
    must leave NO manifest entry at all (not even an empty manifest file), so a
    later run retries instead of silently skipping the archive.
    """
    db = make_db(tmp_path / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)
    repo = tmp_path / "repo"
    (repo / "scripts" / "engine").mkdir(parents=True)
    with pytest.raises(SystemExit):
        R.publish(db, closed, repo=repo)          # not a git repo => add fails
    assert R.is_published(db, closed.name) is False
    # no entry was recorded: the manifest either does not exist or is empty
    mp = R.manifest_path(db)
    if mp.exists():
        assert json.loads(mp.read_text())["rotations"] == []


def test_truncated_archive_is_rejected_by_publish(tmp_path, monkeypatch):
    """MEDIUM (round 3): the truncation test must exercise the PRODUCTION path.

    Calls `R.publish()` and corrupts the archive as it is renamed into place, so
    removing publish()'s own whole-stream validation makes this test fail.
    """
    db = make_db(tmp_path / "zai_usage.db", rows=200, big=True)
    closed = R.rotate(db, limit=1024)

    # publish() validates the temp gzip BEFORE renaming it, so the corruption
    # must exist at validation time. Truncate the temp as it is written by
    # wrapping gzip.open -- i.e. the archive lands already-truncated.
    real_gzip_open = R.gzip.open

    class _TruncatingGzip:
        def __init__(self, path, mode="rb", **kw):
            self._path = Path(path)
            self._fh = real_gzip_open(path, mode, **kw)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._fh.close()
            if "w" in getattr(self._fh, "mode", "w") or True:
                try:
                    data = self._path.read_bytes()
                    if data[:2] == b"\x1f\x8b" and len(data) > 32:
                        self._path.write_bytes(data[: max(16, len(data) // 2)])
                except OSError:
                    pass
            return False

        def read(self, n=-1):
            return self._fh.read(n)

        def write(self, b):
            return self._fh.write(b)

    monkeypatch.setattr(R.gzip, "open", lambda p, *a, **k: _TruncatingGzip(p, *a, **k))
    with pytest.raises((SystemExit, EOFError)):
        R.publish(db, closed, repo=None)
    monkeypatch.undo()
    assert not R.is_published(db, closed.name), "a truncated archive was recorded"
    assert not list(R.archive_dir(db).glob(".*tmp")), "temp archive left behind"


def test_publish_takes_the_rotation_lock(tmp_path):
    """HIGH (round 3): a publisher must REFUSE while another holds the lock."""
    import fcntl as _fcntl
    db = make_db(tmp_path / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)
    lock_path = db.with_name("zai_usage_rotate.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        with pytest.raises(SystemExit):
            R.publish(db, closed, repo=None, lock_timeout=1)
        assert not R.is_published(db, closed.name), "published despite the lock"
    finally:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        os.close(fd)




# ------------------------------------------- idempotency + validation (round 4)

def _git_init(path):
    path.mkdir(parents=True, exist_ok=True)
    for cmd in (["init", "-q"], ["config", "user.email", "t@t"],
                ["config", "user.name", "t"]):
        subprocess.run(["git", *cmd], cwd=path, capture_output=True, text=True)
    return path


def test_publish_retry_is_idempotent_after_partial_completion(tmp_path):
    """HIGH (round 4): a re-run after a partially completed publish must COMPLETE
    the work rather than fail on 'nothing to commit'.

    The db lives INSIDE the repo (as it must in production), so the archive and
    manifest are committable. The first pass creates the local commit but its
    push fails (no remote); the second pass must not choke on 'nothing to
    commit' and must not create a duplicate archive commit.
    """
    repo = _git_init(tmp_path / "repo")
    botdir = repo / "bot"
    botdir.mkdir(parents=True, exist_ok=True)
    db = make_db(botdir / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)

    with pytest.raises(SystemExit):
        R.publish(db, closed, repo=repo)          # local commit ok, push fails
    with pytest.raises(SystemExit) as e2:
        R.publish(db, closed, repo=repo)          # retry
    assert "nothing to commit" not in str(e2.value), f"retry not idempotent: {e2.value}"

    rc, log = R._git(repo, "log", "--oneline")
    assert rc == 0, log
    assert log.count("archive closed") <= 1, f"duplicate archive commits:\n{log}"


def test_publish_rejects_paths_outside_the_repo(tmp_path):
    """MEDIUM (round 4): refuse an uncommittable configuration up front."""
    db = make_db(tmp_path / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)
    repo = _git_init(tmp_path / "repo")
    # db lives OUTSIDE repo, so the archive dir is outside it too
    with pytest.raises(SystemExit) as e:
        R.publish(db, closed, repo=repo)
    assert "outside the repo" in str(e.value)
    # and nothing was created in the repo
    rc, out = R._git(repo, "status", "--porcelain")
    assert out == ""


# ------------------------------------------------- remote authority (round 5)

def test_local_commit_is_not_treated_as_published(tmp_path):
    """HIGH (round 5): a LOCAL commit must never count as pushed.

    Reproduces the bug: `git log --all` matched the local commit, so the retry
    skipped the push. `archive_in_remote` must ask the UPSTREAM only.
    """
    repo = _git_init(tmp_path / "repo")
    botdir = repo / "bot"; botdir.mkdir(parents=True, exist_ok=True)
    db = make_db(botdir / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)
    gz = R.pack_for_test(closed) if hasattr(R, "pack_for_test") else None
    # commit locally with NO upstream configured
    (repo / "x.txt").write_text("x")
    R._git(repo, "add", "x.txt"); R._git(repo, "commit", "-m", "local only")
    assert R.upstream_ref(repo) is None
    assert R.archive_in_remote(repo, "x.txt") is False, \
        "a local-only commit must NOT be reported as published"


def test_archive_pack_is_deterministic(tmp_path):
    """HIGH (round 5, discovered via the duplicate-commit test): compressing the
    same db twice must produce byte-identical output, so a retry cannot create a
    spurious commit and the recorded sha256 is a usable identity."""
    import hashlib
    db = make_db(tmp_path / "zai_usage.db", rows=50, big=True)
    closed = R.rotate(db, limit=1024)
    a = R.pack(closed, tmp_path / "a")
    b = R.pack(closed, tmp_path / "b")
    assert hashlib.sha256(a.read_bytes()).hexdigest() == \
           hashlib.sha256(b.read_bytes()).hexdigest(), "archive is not reproducible"


def test_publish_completes_when_a_remote_exists(tmp_path):
    """MEDIUM (round 5): a retry must actually COMPLETE publication, not just
    fail gracefully. Uses a local bare 'remote' so push can succeed."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], capture_output=True)
    repo = _git_init(tmp_path / "repo")
    R._git(repo, "remote", "add", "origin", str(remote))
    (repo / "seed").write_text("s"); R._git(repo, "add", "seed")
    R._git(repo, "commit", "-m", "seed"); R._git(repo, "push", "-u", "origin", "HEAD")
    botdir = repo / "bot"; botdir.mkdir(parents=True, exist_ok=True)
    db = make_db(botdir / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)

    entry = R.publish(db, closed, repo=repo)
    assert entry and not entry.get("skipped")
    # the archive must be reachable FROM THE UPSTREAM (it lives beside the db)
    rel = os.path.join("bot", R.ARCHIVE_DIRNAME, f"{closed.name}.gz")
    assert R.archive_in_remote(repo, rel), f"{rel} not on the upstream"
    # and a second publish is a clean once-only no-op
    assert R.publish(db, closed, repo=repo).get("skipped") is True


def test_rewritten_upstream_is_detected(tmp_path):
    """MEDIUM (round 6): a stale tracking ref must not mask a rewritten upstream.

    We publish the archive, then FORCE the remote back to its pre-archive state
    (as a rebase/force-push would) while leaving our local tracking ref stale.
    A correct implementation must NOT report the archive as published.
    """
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], capture_output=True)
    repo = _git_init(tmp_path / "repo")
    R._git(repo, "remote", "add", "origin", str(remote))
    (repo / "seed").write_text("s"); R._git(repo, "add", "seed")
    R._git(repo, "commit", "-m", "seed"); R._git(repo, "push", "-u", "origin", "HEAD")
    botdir = repo / "bot"; botdir.mkdir(parents=True, exist_ok=True)
    db = make_db(botdir / "zai_usage.db", rows=3, big=True)
    closed = R.rotate(db, limit=1024)

    R.publish(db, closed, repo=repo)
    rel = os.path.join("bot", R.ARCHIVE_DIRNAME, f"{closed.name}.gz")
    assert R.archive_in_remote(repo, rel) is True

    # rewrite the remote: reset it back to the seed commit (force-push scenario)
    seed = R._git(repo, "rev-parse", "HEAD~2")[1].strip().splitlines()[0]
    R._git(repo, "push", "--force", "origin", f"{seed}:refs/heads/" + (
        R._git(repo, "rev-parse", "--abbrev-ref", "HEAD")[1].strip()))
    # local tracking ref is now stale; a fetch must reveal the truth
    assert R.archive_in_remote(repo, rel) is False, \
        "stale tracking ref masked a rewritten upstream"
