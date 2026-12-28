"""Tests for scripts/fleet/opencode_session_guard.py."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "osg", ROOT / "scripts" / "fleet" / "opencode_session_guard.py")
osg = importlib.util.module_from_spec(spec)
sys.modules["osg"] = osg
spec.loader.exec_module(osg)

DAY = 86_400_000


def test_age_days():
    assert osg.age_days(None) is None
    assert osg.age_days(0) is None
    assert osg.age_days(1_000_000, 1_000_000 + 2 * DAY) == 2.0


def test_fresh_session_allowed():
    ok, msg = osg.check(Path("/nonexistent"), "sid", 2.0, now_ms=1_000_000)
    # unknown session -> allowed
    assert ok is True


def test_no_session_allowed():
    ok, msg = osg.check(Path("/nonexistent"), None, 2.0)
    assert ok and "fresh" in msg


def test_extract_session():
    assert osg._extract_session(["opencode", "-s", "ses_x", "-m", "m"]) == "ses_x"
    assert osg._extract_session(["opencode", "--session=ses_y"]) == "ses_y"
    assert osg._extract_session(["opencode"]) is None


def _db_with(tmp_path, sid, created_ms):
    import sqlite3
    db = tmp_path / "oc.db"
    con = sqlite3.connect(db)
    con.execute("create table session (id text, time_created int)")
    con.execute("insert into session values (?,?)", (sid, created_ms))
    con.commit(); con.close()
    return db


def test_check_only_refuses_old(tmp_path):
    import time
    old_ms = (int(time.time()) - 30 * 86400) * 1000
    db = _db_with(tmp_path, "ses_old", old_ms)
    rc = osg.main(["--db", str(db), "--session", "ses_old",
                   "--max-age-days", "2", "--check-only"])
    assert rc == 3


def test_check_only_allows_recent(tmp_path):
    import time
    now_ms = int(time.time() * 1000)
    db = _db_with(tmp_path, "ses_new", now_ms)
    rc = osg.main(["--db", str(db), "--session", "ses_new",
                   "--max-age-days", "2", "--check-only"])
    assert rc == 0
