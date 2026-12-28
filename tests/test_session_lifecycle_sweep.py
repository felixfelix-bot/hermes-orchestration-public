#!/usr/bin/env python3
"""TDD tests for the tiered session-lifecycle sweep (Phase 1).

Two invariants are load-bearing and are what regressed in the first cut of
this feature:

1. SAFETY — the archiver's candidate set MUST be a superset of the set that
   `hermes sessions prune --older-than N` deletes.  The sweep archives first
   and prunes second, so any session the prune deletes but the archiver never
   exported is silently lost.
   The live prune (`hermes_state.py: prunes_sessions`) selects
   `ended_at IS NOT NULL AND started_at < cutoff` — NOT last-activity.  The
   archiver originally selected on last activity, which under-covers (a
   session that started 40 days ago but ran yesterday is pruned but not
   archived).

2. WIRING — the sweep must point the `hermes` CLI at the *profile's* home.
   The CLI resolves its DB from `HERMES_HOME`; `HERMES_PROFILE` is not read
   anywhere in hermes_cli, so `HERMES_PROFILE=x hermes sessions prune` prunes
   the DEFAULT profile's DB once per profile line — wrong DB, N times, with
   the intended profiles never pruned.

Plus the two CLI-contract bugs found in the first cut:
   - `hermes sessions optimize-storage` is not a verb (it is `optimize`);
   - `--older-than` is `type=int`, so `"30d"` fails argparse.
"""
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SWEEP = REPO / "scripts" / "engine" / "session-lifecycle-sweep.sh"
ARCHIVER = REPO / "scripts" / "engine" / "session_archiver.py"
PROFILES = REPO / "scripts" / "engine" / "session-lifecycle-profiles.txt"

DAY = 86400


def _import_archiver():
    import importlib.util

    spec = importlib.util.spec_from_file_location("session_archiver", ARCHIVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_db(path: Path, now: float):
    """Synthetic state.db with the four cases that matter."""
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, started_at REAL, ended_at REAL,
            source TEXT, title TEXT, parent_session_id TEXT);
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,
            role TEXT, content TEXT, timestamp REAL);
        """
    )
    rows = [
        # id, started_at, ended_at, last_msg_ts
        ("old_idle",   now - 40 * DAY, now - 39 * DAY, now - 39 * DAY),  # both select
        ("old_busy",   now - 40 * DAY, now - 1 * DAY,  now - 1 * DAY),   # prune YES, archiver MUST too
        ("new_busy",   now - 2 * DAY,  now - 1 * DAY,  now - 1 * DAY),   # neither
        ("old_empty",  now - 40 * DAY, now - 40 * DAY, None),            # prune YES, nothing to export
        ("old_active", now - 40 * DAY, None,           now - 1 * DAY),   # active: neither
    ]
    for sid, started, ended, last in rows:
        db.execute(
            "INSERT INTO sessions (id, started_at, ended_at, source, title) VALUES (?,?,?,?,?)",
            (sid, started, ended, "cli", sid))
        if last is not None:
            db.execute(
                "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                (sid, "user", "hi", last))
    db.commit()
    db.close()


def _prune_candidates(db, cutoff):
    """Mirror of the LIVE prune SQL (hermes_state.py: prune_sessions)."""
    cur = db.execute(
        "SELECT id FROM sessions WHERE started_at < ? AND ended_at IS NOT NULL",
        (cutoff,))
    return {r[0] for r in cur.fetchall()}


def test_archiver_covers_every_session_prune_would_delete(tmp_path):
    mod = _import_archiver()
    now = time.time()
    cutoff = now - 30 * DAY
    dbp = tmp_path / "state.db"
    _make_db(dbp, now)
    db = sqlite3.connect(dbp)

    pruned = _prune_candidates(db, cutoff)
    archived = {c["id"] for c in mod.candidates_native(db, cutoff)}

    # old_empty carries no messages so it cannot be exported; documented loss = nothing.
    assert "old_empty" in pruned and "old_empty" not in archived
    assert "old_busy" in pruned, "precondition: live prune deletes started_at<cutoff"
    assert "old_busy" in archived, (
        "SAFETY: archiver must export a session whose started_at is past the "
        "cutoff even when its last message is recent — prune deletes it")
    assert "old_active" not in pruned and "old_active" not in archived
    assert "new_busy" not in archived
    # The real invariant: prune set minus exportable set == sessions with no messages.
    assert pruned - archived == {"old_empty"}


def _code_only(path):
    """The sweep's executable lines — comments may legitimately quote the
    broken spellings they document."""
    return "\n".join(
        l for l in path.read_text().splitlines()
        if l.strip() and not l.lstrip().startswith("#"))


def test_sweep_uses_valid_hermes_verbs_and_int_window():
    txt = _code_only(SWEEP)
    assert "optimize-storage" not in txt, (
        "`hermes sessions optimize-storage` is not a subcommand — the monthly "
        "FTS/VACUUM step silently no-ops via `|| true`")
    assert "sessions optimize" in txt
    assert not re.search(r'--older-than\s+"?\$\{?OLDER_THAN\}?d', txt), (
        'prune --older-than is argparse type=int; "30d" aborts the call')
    assert re.search(r'--older-than\s+"\$(\{OLDER_THAN\}|OLDER_THAN)"', txt)
    assert "HERMES_PROFILE" not in txt, (
        "hermes_cli does not read HERMES_PROFILE — it would prune the default DB")
    assert "HERMES_HOME" in txt


def test_sweep_prunes_each_profile_against_its_own_home(tmp_path):
    """Functional: run the sweep with a stub `hermes` and assert every call
    carried HERMES_HOME=<that profile's dir> and a bare integer window."""
    home = tmp_path / "home"
    bindir = home / "bin"
    bindir.mkdir(parents=True)
    for p in ("alpha", "beta"):
        (home / ".hermes" / "profiles" / p).mkdir(parents=True)
    (home / ".hermes" / "state").mkdir(parents=True)

    log = tmp_path / "calls.log"
    stub = bindir / "hermes"
    stub.write_text(
        "#!/bin/sh\nprintf '%s|%s\\n' \"$HERMES_HOME\" \"$*\" >> " + str(log) + "\n")
    stub.chmod(0o755)
    # stub archiver so the test does not touch a real DB
    work = tmp_path / "engine"
    work.mkdir()
    (work / "session-lifecycle-sweep.sh").write_text(SWEEP.read_text())
    (work / "session_archiver.py").write_text(
        "import sys\nprint('stub archiver', sys.argv[1:])\n")
    (work / "session-lifecycle-profiles.txt").write_text(
        "# comment line\nalpha\n\nbeta  # inline\n")

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = "%s:%s" % (bindir, env.get("PATH", ""))
    env["XDG_RUNTIME_DIR"] = str(tmp_path / "run")
    (tmp_path / "run").mkdir()
    env.pop("HERMES_HOME", None)
    env.pop("HERMES_PROFILE", None)

    r = subprocess.run(["bash", str(work / "session-lifecycle-sweep.sh")],
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    lines = [l for l in log.read_text().splitlines() if l.strip()]
    homes = [l.split("|")[0] for l in lines]
    assert homes == [str(home / ".hermes" / "profiles" / "alpha"),
                     str(home / ".hermes" / "profiles" / "beta")], lines
    for l in lines:
        assert "sessions prune" in l, l
        assert "--older-than 30" in l, l
        assert l.rstrip().endswith("--yes"), l


def test_profiles_list_reconciles_with_this_host():
    txt = PROFILES.read_text()
    names = [l.split("#")[0].strip() for l in txt.splitlines()]
    names = [n for n in names if n]
    assert names, "profiles list is empty"
    assert len(names) == len(set(names)), "duplicate profile entries"
    # manager archives on its own scheduler and must never be swept here.
    assert "manager" not in names
    root = Path.home() / ".hermes" / "profiles"
    for n in names:
        assert (root / n).is_dir(), "profile %s does not exist on this host" % n


def test_monthly_compress_guard_counts_manifest_rows(tmp_path):
    """The monthly step only zstd's a month file when its row count EQUALS the
    manifest rows pointing at it.  That guard read 0 forever because the grep
    pattern assumed `"archived_to":"X.jsonl"` while the archiver writes
    `json.dumps` output (`"archived_to": "X.jsonl"`), and `|| echo 0` made the
    comparison itself error.  A short file was therefore compressed with
    unexported manifest rows — the exact loss the guard exists to prevent.

    Functional: seed one archive month whose file has 1 row but whose manifest
    has 2 rows for it, force the monthly branch, and assert it is NOT removed.
    Then a matched pair, and assert it IS compressed.
    """
    home = tmp_path / "home"
    engine = tmp_path / "engine"
    engine.mkdir(parents=True)
    (engine / "session-lifecycle-sweep.sh").write_text(SWEEP.read_text())
    # archiver stub that succeeds without touching a DB
    (engine / "session_archiver.py").write_text("import sys\nsys.exit(0)\n")
    (engine / "session-lifecycle-profiles.txt").write_text("alpha\n")
    archive = home / ".hermes" / "profiles" / "alpha" / "archive"
    archive.mkdir(parents=True)

    def rows(n):
        return "".join(
            '{"session_id": "s%d", "archived_to": "2026-08.jsonl"}\n' % i
            for i in range(n))

    # 1 file row vs 2 manifest rows -> MUST be skipped
    (archive / "2026-08.jsonl").write_text(rows(1))
    (archive / "manifest.jsonl").write_text(rows(2))
    # 1 file row vs 1 manifest row -> MUST be compressed
    (archive / "2026-07.jsonl").write_text(rows(1))
    (archive / "manifest.jsonl").write_text(
        rows(2) + '{"session_id": "j0", "archived_to": "2026-07.jsonl"}\n')

    bindir = home / "bin"
    bindir.mkdir(parents=True)
    stub = bindir / "hermes"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = "%s:%s" % (bindir, env.get("PATH", ""))
    env["XDG_RUNTIME_DIR"] = str(tmp_path / "run")
    (tmp_path / "run").mkdir()
    env["SESSION_LIFECYCLE_FORCE_MONTHLY"] = "1"
    env.pop("HERMES_HOME", None)
    env.pop("HERMES_PROFILE", None)

    r = subprocess.run(["bash", str(engine / "session-lifecycle-sweep.sh")],
                       env=env, capture_output=True, text=True, timeout=120)
    assert "integer expression expected" not in (r.stdout + r.stderr), \
        r.stdout + r.stderr

    assert (archive / "2026-08.jsonl").exists(), (
        "guarded month (2 manifest rows vs 1 file row) must not be compressed")
    assert not (archive / "2026-07.jsonl").exists(), (
        "matched month (1 row vs 1 manifest row) must be compressed")
    assert (archive / "2026-07.jsonl.zst").exists()


if __name__ == "__main__":
    sys.exit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))
