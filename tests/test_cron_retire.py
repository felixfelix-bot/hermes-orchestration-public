#!/usr/bin/env python3
"""ADR-004: reversible cron retirement + dedupe.

Run:
  /usr/bin/python3 -m pytest tests/test_cron_retire.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

FLEET = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))

import cron_retire as cr  # noqa: E402


def _job(name, created="2026-01-01T00:00:00", **kw):
    return {"name": name, "created_at": created, "enabled": True, **kw}


def test_retire_splits_by_name():
    jobs = [_job("a"), _job("b"), _job("c")]
    kept, retired = cr.retire(jobs, ["b"])
    assert [j["name"] for j in kept] == ["a", "c"]
    assert [j["name"] for j in retired] == ["b"]


def test_dedupe_keeps_newest():
    jobs = [
        _job("dup", "2026-01-01T00:00:00", id="old"),
        _job("dup", "2026-03-01T00:00:00", id="new"),
        _job("dup", "2026-02-01T00:00:00", id="mid"),
        _job("solo"),
    ]
    kept, dropped = cr.dedupe(jobs, names=["dup"])
    names = {j.get("id") for j in kept if j["name"] == "dup"}
    assert names == {"new"}, kept
    assert sorted(j.get("id") for j in dropped) == ["mid", "old"]
    assert any(j["name"] == "solo" for j in kept)


def test_apply_preserves_dict_wrapper(tmp_path):
    """jobs.json is {\"jobs\": [...], \"updated_at\": ...} — must not be flattened."""
    p = tmp_path / "jobs.json"
    p.write_text(json.dumps({
        "jobs": [
            _job("keep"),
            _job("gone"),
            _job("dup", "2026-01-01T00:00:00", id="o"),
            _job("dup", "2026-02-01T00:00:00", id="n"),
        ],
        "updated_at": "2020-01-01T00:00:00Z",
    }))
    rep = cr.apply(p, retire_names=["gone"], dedupe_names=["dup"],
                   ts="TESTTS", apply=True)
    assert rep["applied"] is True
    assert rep["retired"] == ["gone"]
    assert rep["deduped"] == ["dup"]
    doc = json.loads(p.read_text())
    assert isinstance(doc, dict) and "jobs" in doc, doc
    kept = doc["jobs"]
    assert [j["name"] for j in kept] == ["keep", "dup"]
    assert kept[1]["id"] == "n"
    assert doc["updated_at"] != "2020-01-01T00:00:00Z"


def test_apply_preserves_bare_list(tmp_path):
    p = tmp_path / "jobs.json"
    p.write_text(json.dumps([_job("a"), _job("b")]))
    cr.apply(p, retire_names=["b"], dedupe_names=[], ts="T", apply=True)
    out = json.loads(p.read_text())
    assert isinstance(out, list) and [j["name"] for j in out] == ["a"]


def test_dry_run_does_not_write(tmp_path):
    p = tmp_path / "jobs.json"
    original = json.dumps([_job("a"), _job("b")])
    p.write_text(original)
    rep = cr.apply(p, retire_names=["b"], dedupe_names=[], ts="T", apply=False)
    assert rep["applied"] is False
    assert p.read_text() == original
    assert not (tmp_path / "jobs.json.retired-T").exists()
