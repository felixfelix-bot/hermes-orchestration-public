"""Layer 1 (PLAN-router-monitor-integrity-2026-09-27 F2) — regression tests for the
funding-price watch's *blindness* invariant.

RED-first: written before the sensor-health invariant existed.

F2 as measured: ``funding_price_watch.py`` was green for 598 consecutive runs with
``funding_price_state.json == {}``. Its only alarm path needs a 402 event, and a
402 is written when a lane is *dialled* — but the disabled-lane flag prevents
dialling, so the remedy destroys the sensor (PLAN §2.3: "the sensor must not
depend on the failure it watches").

The fix makes blindness itself observable: when the sensor input is absent over
the whole analysis window, the watch says so — it does not stay silent. It also
flags a seed/served ratio above two orders of magnitude as a suspected unit
mismatch instead of silently failing the ``>= seed * 2.0`` comparison.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "funding_price_watch.py"


def _load(monkeypatch, tmp_path):
    assert SCRIPT.exists(), f"missing {SCRIPT}"
    spec = importlib.util.spec_from_file_location("funding_price_watch", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    # hermetic: never read or write the operator's real paths
    monkeypatch.setattr(mod, "USAGE_DB", tmp_path / "zai_usage.db")
    monkeypatch.setattr(mod, "FUNDING_EVENTS", tmp_path / "funding_events.jsonl")
    monkeypatch.setattr(mod, "STATE", tmp_path / "funding_price_state.json")
    monkeypatch.setattr(mod, "ALERTS_CFG", tmp_path / "alerts_channel.json")
    monkeypatch.setattr(mod, "NSEC", tmp_path / "nope.nsec")
    monkeypatch.setattr(mod, "_post_buzz", lambda text: True)  # capture, don't post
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


def _payload(out: str) -> dict:
    """The script prints the JSON object last (after any DRY: lines)."""
    lines = out.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i] == "{":     # top-level object: indent=1 never indents it
            return json.loads("\n".join(lines[i:]))
    raise AssertionError(f"no JSON payload in output: {out!r}")


def test_blindness_is_reported_when_the_sensor_never_sees_an_event(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    # served traffic exists, but the 402 sensor file has never produced an event
    _usage_db(mod.USAGE_DB, [(time.time() - 60, "cheap-lane", 0.05, 5000)])
    payload = _run(mod)
    assert payload["sensor_health"]["events_total"] == 0
    assert payload["sensor_health"]["file_present"] is False
    assert payload["blindness"], "a watch with no sensor input must say so"
    assert "blind" in payload["blindness"].lower()


def test_blindness_not_reported_when_the_sensor_has_a_recent_event(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    _usage_db(mod.USAGE_DB, [(time.time() - 60, "pricey-lane", 0.5, 5000)])
    mod.FUNDING_EVENTS.write_text(json.dumps({"ts": time.time() - 300,
                                              "provider": "cheap-lane"}) + "\n")
    payload = _run(mod)
    assert payload["sensor_health"]["events_in_window"] >= 1
    assert payload["blindness"] is None


def test_unit_mismatch_is_reported_instead_of_a_silent_false_negative(monkeypatch, tmp_path):
    """served 0.0354 vs seed 4.42 style: the ratio is implausible, so the watch
    must not silently decide 'no hint' — it reports a suspected unit mismatch."""
    mod = _load(monkeypatch, tmp_path)
    _usage_db(mod.USAGE_DB, [(time.time() - 60, "pricey-lane", 0.0354, 1_000_000)])
    mod.FUNDING_EVENTS.write_text(json.dumps({"ts": time.time() - 300,
                                              "provider": "neuralwatt"}) + "\n")
    monkeypatch.setattr(mod, "_seed_rates", lambda: {"neuralwatt": 4.42})
    payload = _run(mod)
    assert payload["hints"] == [], "the 2x comparison legitimately fails here"
    assert payload["unit_suspect"], "a 125x seed/served gap must be surfaced, not swallowed"
    assert payload["unit_suspect"][0]["provider"] == "neuralwatt"


def test_normal_hint_still_fires(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    _usage_db(mod.USAGE_DB, [(time.time() - 60, "pricey-lane", 0.50, 1_000_000)])
    mod.FUNDING_EVENTS.write_text(json.dumps({"ts": time.time() - 300,
                                              "provider": "cheap-lane"}) + "\n")
    monkeypatch.setattr(mod, "_seed_rates", lambda: {"cheap-lane": 0.10})
    payload = _run(mod)
    assert payload["hints"] and payload["hints"][0]["unfunded"] == "cheap-lane"
    assert payload["unit_suspect"] == []
    assert payload["blindness"] is None


def test_existing_topup_path_is_preserved(monkeypatch, tmp_path):
    """The independent pre-emptive top-up sensor (kalman exhaustion) must survive."""
    mod = _load(monkeypatch, tmp_path)
    _usage_db(mod.USAGE_DB, [(time.time() - 60, "fading-lane", 0.10, 1000)])
    con = sqlite3.connect(mod.USAGE_DB)
    con.execute("INSERT INTO kalman_samples VALUES (?,?,?,?)",
                (time.time(), "fading-lane", 3.5, 1))
    con.commit()
    con.close()
    payload = _run(mod)
    assert payload["topup_fired"] and payload["topup_fired"][0]["provider"] == "fading-lane"


def _run(mod):
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = mod.main(["--dry-run", "--json"])
    assert rc == 0
    return _payload(buf.getvalue())
