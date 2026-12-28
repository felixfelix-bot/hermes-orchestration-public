#!/usr/bin/env python3
"""Tests for catalog_drift_check alert scoping + dedup (2026-10-09).

Root cause being pinned: the Signal ping fired on EVERY run (4/day, ~6 months).
The dedup compared ``drift`` against ``EVIDENCE/<date>/drift-report.json``, and
because ``outdir`` is per-DAY, after the first run of a day the newest report on
disk was that run's OWN report — so ``prev_reports[-1].parent != outdir`` was
False, ``prev_report`` stayed ``{}`` and ``drift != {}`` was always True.
Measured in ~/.hermes/bot/catalog_drift.log: 151 alerts, 151 ``new=True``,
0 ``new=False``.

Two fixes, both pinned here:
  A. dedup against a persisted signature file OUTSIDE the per-day dir;
  B. scope the ping to the ROUTABLE side — the firehose aggregator catalogs
     (openrouter ~450 models, deepinfra ~130) are report-only, never pinged
     (they were 588 of the 677 "missing rungs").

Run: /home/fleet/.hermes/hermes-agent/venv/bin/python -m pytest \
        tests/test_catalog_drift_alert.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "engine" / "src"))

import catalog_drift_check as cdc  # noqa: E402


def _drift(phantoms=None, missing=None, ctx=None, tr=None) -> dict:
    return {
        "phantoms": phantoms or {},
        "missing_rungs": missing or {},
        "context_gaps": ctx or {},
        "translation_gaps": tr or {},
    }


# ── A. dedup ────────────────────────────────────────────────────────────────
def test_first_run_alerts_then_identical_run_is_silent():
    d = _drift(phantoms={"neuralwatt": ["deepseek/deepseek-v4-pro"]},
               missing={"neuralwatt": ["glm-5.3"]})
    msg1, sig1 = cdc.build_alert(d, None)
    assert msg1 is not None and "CATALOG DRIFT" in msg1
    msg2, sig2 = cdc.build_alert(d, sig1)
    assert msg2 is None, "an unchanged drift must not re-alert"
    assert sig2 == sig1


def test_dedup_survives_a_json_round_trip():
    """The signature is persisted as JSON and reloaded — dict/list equality."""
    d = _drift(missing={"ours": ["glm-4.6"]})
    _, sig = cdc.build_alert(d, None)
    reloaded = json.loads(json.dumps(sig, indent=2, sort_keys=True))
    msg, _ = cdc.build_alert(d, reloaded)
    assert msg is None


def test_a_real_change_still_alerts():
    base = _drift(phantoms={"neuralwatt": ["a"]})
    _, sig = cdc.build_alert(base, None)
    changed = _drift(phantoms={"neuralwatt": ["a", "b"]})
    msg, _ = cdc.build_alert(changed, sig)
    assert msg is not None and "PHANTOM" in msg and "b" in msg


# ── B. scoping ──────────────────────────────────────────────────────────────
def test_aggregator_missing_rungs_are_not_in_the_ping():
    d = _drift(missing={
        "openrouter": [f"vendor/model-{i}" for i in range(450)],
        "deepinfra": [f"Vendor/Model-{i}" for i in range(130)],
        "ours": ["glm-4.6"],
    })
    msg, _ = cdc.build_alert(d, None)
    assert msg is not None
    # 2026-10-29: supply-side drift is report-only for EVERY lane — a routed
    # lane's "missing rungs" is backlog, not a fault, and its churn must not
    # re-send the whole message.
    assert "missing rungs" not in msg
    assert "ours=1" in msg                       # counted, not enumerated
    assert "vendor/model-0" not in msg


def test_aggregator_churn_does_not_change_the_signature():
    a = _drift(missing={"openrouter": ["x/one"]})
    b = _drift(missing={"openrouter": ["x/one", "x/two", "x/three"]})
    msg_a, sig_a = cdc.build_alert(a, None)
    msg_b, sig_b = cdc.build_alert(b, sig_a)
    assert sig_a == sig_b
    assert msg_b is None, "aggregator churn must never trigger a ping"
    assert msg_a is not None  # the first run still reports (with a count line)


def test_aggregator_counts_appear_as_a_non_actionable_footnote():
    d = _drift(missing={"openrouter": ["a", "b", "c"]})
    msg, _ = cdc.build_alert(d, None)
    assert "never pinged" in msg and "openrouter=3" in msg


def test_phantom_beats_scoping():
    d = _drift(phantoms={"openrouter": ["ghost-model"]})
    msg, _ = cdc.build_alert(d, None)
    assert msg is not None and "PHANTOM" in msg and "ghost-model" in msg


# ── regression pins on the old broken shape ─────────────────────────────────
def test_signature_file_lives_outside_the_per_day_dir():
    assert cdc.SIGNATURE_FILE.parent == cdc.EVIDENCE
    # a date-shaped directory must NOT contain the signature file
    assert not any(part[:4].isdigit() and part[4:5] == "-"
                   for part in cdc.SIGNATURE_FILE.parent.parts)


def test_source_no_longer_dedups_against_a_per_day_report():
    text = (ROOT / "scripts" / "engine" / "src" / "catalog_drift_check.py").read_text()
    assert 'EVIDENCE.glob("*/drift-report.json")' not in text
    assert "prev_reports" not in text          # the buggy glob loop is gone
    assert "prev_report = {}" not in text      # the always-empty comparison is gone
    assert "SIGNATURE_FILE" in text


# ── C. log rotation ─────────────────────────────────────────────────────────
def test_rotate_log_truncates_in_place_and_keeps_the_inode(tmp_path, monkeypatch):
    log = tmp_path / "catalog_drift.log"
    payload = b"".join(b"line %06d\n" % i for i in range(20000))  # ~280 KB
    log.write_bytes(payload)
    before_ino = log.stat().st_ino
    monkeypatch.setattr(cdc, "LOG_FILE", log)
    monkeypatch.setattr(cdc, "LOG_MAX_BYTES", 1000)
    monkeypatch.setattr(cdc, "LOG_KEEP_BYTES", 200)

    cdc._rotate_log()

    after = log.read_bytes()
    assert log.stat().st_ino == before_ino, "rename would orphan the cron O_APPEND fd"
    assert after.startswith(b"[log-rotate]")
    assert payload.endswith(after.split(b"\n", 1)[1])
    assert len(after) < len(payload)


def test_rotate_log_is_a_noop_below_the_threshold(tmp_path, monkeypatch):
    log = tmp_path / "small.log"
    log.write_bytes(b"x" * 50)
    monkeypatch.setattr(cdc, "LOG_FILE", log)
    monkeypatch.setattr(cdc, "LOG_MAX_BYTES", 10_000)
    cdc._rotate_log()
    assert log.read_bytes() == b"x" * 50


def test_rotate_log_never_raises_on_a_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(cdc, "LOG_FILE", tmp_path / "nope.log")
    monkeypatch.setattr(cdc, "LOG_MAX_BYTES", 1)
    cdc._rotate_log()  # must not raise
