"""Tests for fleet_loop_guard (auto-block after N reclaims)."""
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fleet_loop_guard as g  # noqa: E402


def test_is_looping_threshold_two():
    now = time.time()
    two = [(now, "reclaimed", "reclaimed"), (now - 10, "reclaimed", "reclaimed")]
    one = [(now, "reclaimed", "reclaimed"), (now - 10, "done", "completed")]
    assert g.is_looping(two, 2) is True
    assert g.is_looping(one, 2) is False


def test_is_looping_counts_blocked_outcome():
    now = time.time()
    assert g.is_looping([(now, "blocked", "blocked"), (now - 5, "blocked", "blocked")], 2)


def _mkdb(path: Path, rows, tasks):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, "
              "started_at REAL, status TEXT, outcome TEXT, summary TEXT)")
    c.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT)")
    for i, row in enumerate(rows, 1):
        tid, ts, status, outcome = row[:4]
        summary = row[4] if len(row) > 4 else None
        c.execute("INSERT INTO task_runs(id,task_id,started_at,status,outcome,summary) "
                  "VALUES (?,?,?,?,?,?)", (i, tid, ts, status, outcome, summary))
    for tid, status in tasks:
        c.execute("INSERT INTO tasks VALUES (?,?)", (tid, status))
    c.commit()
    c.close()


def test_board_loopers_finds_actionable_looping_card(tmp_path):
    db = tmp_path / "kanban.db"
    now = time.time()
    _mkdb(db, [
        ("t_loop", now, "reclaimed", "reclaimed"),
        ("t_loop", now - 60, "reclaimed", "reclaimed"),
        ("t_ok", now, "reclaimed", "reclaimed"),
        ("t_done", now, "reclaimed", "reclaimed"),
        ("t_done", now - 60, "reclaimed", "reclaimed"),
    ], [("t_loop", "ready"), ("t_ok", "ready"), ("t_done", "done")])
    found = {tid: bad for tid, bad, _rl, _st in g.board_loopers(str(db), now - 3600, 2)}
    assert "t_loop" in found and found["t_loop"] == 2
    assert "t_ok" not in found          # only one bad run
    assert "t_done" not in found        # not actionable (already done)


def test_board_loopers_reports_status(tmp_path):
    """The status is returned so the caller knows block vs archive."""
    db = tmp_path / "kanban.db"
    now = time.time()
    _mkdb(db, [
        ("t_tri", now, "reclaimed", "reclaimed"),
        ("t_tri", now - 60, "reclaimed", "reclaimed"),
    ], [("t_tri", "triage")])
    assert g.board_loopers(str(db), now - 3600, 2) == [("t_tri", 2, 0, "triage")]


def test_needs_archive_only_for_triage():
    # `kanban block` refuses triage and `promote` refuses triage; only archive
    # is a supported terminal transition, so triage loopers must be archived.
    assert g.needs_archive("triage") is True
    assert g.needs_archive("ready") is False
    assert g.needs_archive("blocked") is False


def _capture_run(calls):
    class _R:
        returncode = 0

    def _run(cmd, **kw):
        calls.append(cmd)
        return _R()

    return _run


def test_block_task_archives_triage():
    calls = []
    orig = g.subprocess.run
    g.subprocess.run = _capture_run(calls)
    try:
        assert g.block_task("b", "t_1", "reason", "/bin/hermes", "triage") is True
    finally:
        g.subprocess.run = orig
    verbs = [c[4] for c in calls]
    assert "comment" in verbs and "archive" in verbs and "block" not in verbs


def test_block_task_blocks_ready():
    calls = []
    orig = g.subprocess.run
    g.subprocess.run = _capture_run(calls)
    try:
        assert g.block_task("b", "t_1", "reason", "/bin/hermes", "ready") is True
    finally:
        g.subprocess.run = orig
    assert calls[0][4] == "block"


def test_board_loopers_ignores_old_runs(tmp_path):
    db = tmp_path / "kanban.db"
    now = time.time()
    old = now - 100000
    _mkdb(db, [
        ("t_a", old, "reclaimed", "reclaimed"),
        ("t_a", old - 60, "reclaimed", "reclaimed"),
    ], [("t_a", "ready")])
    assert g.board_loopers(str(db), now - 3600, 2) == []


def test_is_looping_rate_limit_storm_requires_active_probes():
    """A rate-limit storm parks only while it is ACTIVE; stale probes (recovered
    lane) must never block the card (the stale-streak trap)."""
    now = time.time()
    active = [(now - 60, "running", "rate_limited")] * 6
    stale = [(now - 3600, "running", "rate_limited")] * 6
    below = [(now - 60, "running", "rate_limited")] * 5
    assert g.is_looping(active, 2, 6, now=now, rl_recency_s=2700) is True
    assert g.is_looping(stale, 2, 6, now=now, rl_recency_s=2700) is False
    assert g.is_looping(below, 2, 6, now=now, rl_recency_s=2700) is False


def test_is_looping_rate_limit_disabled_without_threshold():
    now = time.time()
    runs = [(now - 60, "running", "rate_limited")] * 6
    assert g.is_looping(runs, 2) is False   # no rl threshold -> reclaimed path only


def test_board_loopers_rate_limit_storm(tmp_path):
    db = tmp_path / "kanban.db"
    now = time.time()
    _mkdb(db, [
        ("t_storm", now - 60, "running", "rate_limited"),
        ("t_storm", now - 120, "running", "rate_limited"),
        ("t_storm", now - 180, "running", "rate_limited"),
        ("t_storm", now - 240, "running", "rate_limited"),
        ("t_storm", now - 300, "running", "rate_limited"),
        ("t_storm", now - 360, "running", "rate_limited"),
        ("t_stale", now - 7200, "running", "rate_limited"),
        ("t_stale", now - 7260, "running", "rate_limited"),
        ("t_stale", now - 7320, "running", "rate_limited"),
        ("t_stale", now - 7380, "running", "rate_limited"),
        ("t_stale", now - 7440, "running", "rate_limited"),
        ("t_stale", now - 7500, "running", "rate_limited"),
    ], [("t_storm", "ready"), ("t_stale", "ready")])
    found = {tid: (bad, rl) for tid, bad, rl, _st in
             g.board_loopers(str(db), now - 21600, 2, 6)}
    assert "t_storm" in found and found["t_storm"] == (0, 6)
    assert "t_stale" not in found   # storm over -> recovered lane must not be blocked


if __name__ == "__main__":
    import tempfile
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            import inspect
            if "tmp_path" in inspect.signature(fn).parameters:
                with tempfile.TemporaryDirectory() as t:
                    fn(Path(t))
            else:
                fn()
            print("PASS", name)


def test_board_loopers_ignores_its_own_block_runs(tmp_path):
    db = tmp_path / "kanban.db"
    now = time.time()
    _mkdb(db, [
        ("t1", now, "blocked", "blocked", "auto: looped 2x (dispatcher guard)"),
        ("t1", now - 60, "blocked", "blocked", "auto: looped 1x (dispatcher guard)"),
    ], [("t1", "ready")])
    assert g.board_loopers(str(db), now - 3600, 2) == []


def test_board_loopers_ignores_superseded_and_remote_retry(tmp_path):
    db = tmp_path / "kanban.db"
    now = time.time()
    _mkdb(db, [
        ("t1", now, "reclaimed", "superseded"),
        ("t1", now - 60, "done", "remote_retry"),
        ("t1", now - 120, "blocked", "superseded"),
    ], [("t1", "ready")])
    assert g.board_loopers(str(db), now - 3600, 2) == []
