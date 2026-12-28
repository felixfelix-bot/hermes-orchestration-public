#!/usr/bin/env python3
"""Tests for scripts/fleet/systemone.py + jev_e1_replay.py (T4)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import systemone as so  # noqa: E402
import jev_e1_replay as e1  # noqa: E402


# ── systemone client ────────────────────────────────────────────────────
def test_decide_parses_choice_and_noul():
    def transport(url, headers, body):
        assert url.endswith("/v1/systemone")
        return {"choices": {"tier": {"choice": "coding", "confidence": 0.8},
                            "garbage": {"probability": 0.1}}}
    c = so.SystemOneClient("http://x", transport=transport)
    r = c.decide("state", {"tier": so.Choice(["coding", "docs"], "classify"),
                           "garbage": so.Noul("is it garbage?")})
    assert r["tier"]["answer"] == "coding"
    assert r["tier"]["probability"] == 0.8
    assert so.noul_prob(r, "garbage") == 0.1


def test_decide_fails_open_on_transport_error():
    def boom(url, headers, body):
        raise RuntimeError("down")
    c = so.SystemOneClient("http://x", transport=boom)
    assert c.decide("s", {"n": so.Noul("q")}) is None


# ── E1 metrics ──────────────────────────────────────────────────────────
def test_brier_and_agreement():
    preds = [0.9, 0.1, 0.6, 0.4]
    labels = [1, 0, 0, 1]
    assert e1.agreement(preds, labels) == 0.5
    assert round(e1.brier(preds, labels), 4) == round((0.01 + 0.01 + 0.36 + 0.36) / 4, 4)
    assert 0.0 <= e1.ece(preds, labels) <= 1.0


def test_stub_client_abstains():
    c = e1.stub_client()
    r = c.decide("x", {"garbage": so.Noul("q")})
    assert so.noul_prob(r, "garbage") == 0.5


def test_load_rows_and_dry_run(tmp_path, capsys):
    rows = tmp_path / "rows.jsonl"
    rows.write_text("\n".join(json.dumps({"text": f"t{i}", "label": i % 2})
                              for i in range(5)))
    assert len(e1.load_rows(str(rows), 200)) == 5
    rc = e1.main(["--rows", str(rows), "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["n"] == 5 and out["agreement"] == 0.4  # 0.5 stub (>=0.5) vs [0,1,0,1,0]


def test_no_rows_is_ready(capsys):
    assert e1.main([]) == 2
