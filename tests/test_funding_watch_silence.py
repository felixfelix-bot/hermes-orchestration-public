"""funding-price-watch must be SILENT when it has nothing to report.

It runs as a `no_agent` cron on `0/30 * * * *`: the scheduler delivers the
script's STDOUT verbatim to the operator group. The suppression notice
"(rate-limited: blind:funding-events)" was printed to stdout, so the group got a
message every 30 minutes — 48/day — that said, in effect, "nothing to say",
while the underlying alert fires at most once per 24h.

Reaching the blind branch requires real inputs (a usage DB with served traffic
and an absent 402 sensor file), so this borrows the fixture from
test_funding_price_watch_blindness.py. A subprocess with an isolated HOME never
reaches the branch and would pass against the unfixed code — a vacuous test.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "funding_price_watch.py"


def _load(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("funding_price_watch", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "USAGE_DB", tmp_path / "zai_usage.db")
    monkeypatch.setattr(mod, "FUNDING_EVENTS", tmp_path / "funding_events.jsonl")
    monkeypatch.setattr(mod, "STATE", tmp_path / "funding_price_state.json")
    monkeypatch.setattr(mod, "ALERTS_CFG", tmp_path / "alerts_channel.json")
    monkeypatch.setattr(mod, "NSEC", tmp_path / "nope.nsec")
    monkeypatch.setattr(mod, "_post_buzz", lambda text: True)
    return mod


def _usage_db(path: Path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE api_calls (ts REAL, key_name TEXT, cost_usd REAL,"
                " total_tokens INTEGER)")
    con.execute("CREATE TABLE kalman_samples (ts REAL, key TEXT, exhausts_in_hours REAL,"
                " will_exhaust INTEGER)")
    con.executemany("INSERT INTO api_calls VALUES (?,?,?,?)", rows)
    con.commit()
    con.close()


def _blind_run(monkeypatch, tmp_path, last_alert_age_s):
    """Blind sensor + served traffic + a recent last_alert => suppressed."""
    mod = _load(monkeypatch, tmp_path)
    _usage_db(mod.USAGE_DB, [(time.time() - 60, "cheap-lane", 0.05, 5000)])
    mod.STATE.write_text(json.dumps(
        {"blind:funding-events": {"last_alert": time.time() - last_alert_age_s}}))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    try:
        mod.main(["--window-h", "168"])
    except SystemExit:
        pass
    return out.getvalue(), err.getvalue()


def test_suppression_notice_never_reaches_stdout(monkeypatch, tmp_path):
    """THE regression: stdout IS the delivery channel for a no_agent cron."""
    out, _ = _blind_run(monkeypatch, tmp_path, 3600)
    assert out.strip() == "", (
        "a suppressed-only run wrote to stdout, so the cron delivered it: "
        f"{out[:200]!r}")


def test_suppression_notice_is_still_visible_on_stderr(monkeypatch, tmp_path):
    """Silence must not make the suppression undebuggable."""
    _, err = _blind_run(monkeypatch, tmp_path, 3600)
    assert "rate-limited" in err, (
        "the suppression notice vanished instead of moving to stderr")


def test_a_real_alert_still_reaches_stdout(monkeypatch, tmp_path):
    """The fix must not silence genuine alerts (no over-correction)."""
    # no prior alert => the blind alert is NOT suppressed, so it must be posted
    mod = _load(monkeypatch, tmp_path)
    _usage_db(mod.USAGE_DB, [(time.time() - 60, "cheap-lane", 0.05, 5000)])
    posted = []
    monkeypatch.setattr(mod, "_post_buzz", lambda t: posted.append(t) or True)
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    try:
        mod.main(["--window-h", "168"])
    except SystemExit:
        pass
    assert posted, "a genuine blind alert was not posted at all"
