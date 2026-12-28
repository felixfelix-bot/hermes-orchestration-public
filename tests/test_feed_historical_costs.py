#!/usr/bin/env python3
"""Tests for scripts/feed_historical_costs.py (endpoint-model re-derivation).

Contract under test:
  * endpoint $/M models are re-derived from the api_calls ledger;
  * the re-derivation REFUSES on incomplete attribution ("complete data"
    requirement, consult 2026-10-09) unless explicitly overridden;
  * load_historical_rates() returns {} (→ caller falls back to seeds) whenever
    a trustworthy model cannot be produced.

Run: python3 -m pytest tests/test_feed_historical_costs.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


fh = _load("feed_historical_costs", "scripts/feed_historical_costs.py")

NOW = 1_800_000_000.0
DAY = 86400.0


def _mkdb(path: Path, rows) -> Path:
    """rows: (ts, key_name, model, total_tokens, cost_usd, cost_source, session_id)."""
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE api_calls (id INTEGER PRIMARY KEY, ts REAL, key_name TEXT,"
        " model TEXT, total_tokens INTEGER, cost_usd REAL, cost_source TEXT,"
        " session_id TEXT)")
    con.executemany(
        "INSERT INTO api_calls (ts,key_name,model,total_tokens,cost_usd,"
        "cost_source,session_id) VALUES (?,?,?,?,?,?,?)", list(rows))
    con.commit()
    con.close()
    return path


def _complete_rows(ts=NOW - 3600):
    """6 rows, all attributed to real sessions."""
    return [
        (ts, "deepseek", "deepseek-v4-flash", 1_000_000, 0.15, "measured", "sess-1"),
        (ts, "deepseek", "deepseek-v4-flash", 1_000_000, 0.15, "estimated", "sess-2"),
        (ts, "ollama_cloud", "glm-5.2", 500_000, 0.012, "measured", "sess-3"),
        (ts, "ppq", "glm-5.2", 100_000, 0.014, "measured", "sess-4"),
        (ts, "zai", "glm-5.3", 200_000, 0.062, "measured", "sess-5"),
        (ts, "unknown_lane", "x", 900_000, 1.0, "measured", "sess-6"),
    ]


def test_derives_per_endpoint_rates_on_complete_data(tmp_path):
    db = _mkdb(tmp_path / "ok.db", _complete_rows())
    models = fh.derive_endpoint_models(str(db), days=7, now=NOW)
    # deepseek: 2M tokens / $0.30 = $0.15/M
    assert models["deepseek"]["rate_per_m"] == 0.15
    assert models["deepseek"]["calls"] == 2
    assert models["deepseek"]["tokens"] == 2_000_000
    assert models["deepseek"]["measured_share"] == 0.5
    # ollama_cloud: 0.5M / $0.012
    assert models["ollama_cloud"]["rate_per_m"] == 0.024
    # zai maps to the 'ours' provider namespace
    assert models["ours"]["rate_per_m"] == 0.31
    # unmapped key_name is dropped, not guessed
    assert "unknown_lane" not in models


def test_refuses_on_incomplete_attribution(tmp_path):
    """THE 'complete data' gate: half NULL → no model at all."""
    rows = [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured", None)] * 3
    rows += [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured", "s")] * 3
    db = _mkdb(tmp_path / "half.db", rows)
    comp = fh.attribution_completeness(str(db), days=7, now=NOW)
    assert comp["unattributed_share"] == 0.5
    assert fh.derive_endpoint_models(str(db), days=7, now=NOW) == {}


def test_allow_incomplete_override_still_derives(tmp_path):
    rows = [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured", None)] * 3
    rows += [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured", "s")] * 3
    db = _mkdb(tmp_path / "half2.db", rows)
    models = fh.derive_endpoint_models(str(db), days=7, now=NOW,
                                       require_complete=False)
    assert models["deepseek"]["rate_per_m"] == 0.15


def test_synthetic_bucket_counts_as_incomplete(tmp_path):
    """A router-stamped `auto:` row is not complete attribution."""
    rows = [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured",
             "auto:ua:x-abc")] * 5
    rows += [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured", "s")] * 5
    db = _mkdb(tmp_path / "synth.db", rows)
    comp = fh.attribution_completeness(str(db), days=7, now=NOW)
    assert comp["null"] == 0 and comp["synthetic"] == 5
    assert comp["unattributed_share"] == 0.5
    assert fh.derive_endpoint_models(str(db), days=7, now=NOW) == {}


def test_low_signal_lane_is_skipped(tmp_path):
    rows = [(NOW - 3600, "ppq", "m", 5_000, 0.01, "measured", "s")]  # < MIN_TOKENS
    db = _mkdb(tmp_path / "small.db", rows)
    assert fh.derive_endpoint_models(str(db), days=7, now=NOW) == {}


def test_rows_outside_window_ignored(tmp_path):
    rows = _complete_rows(ts=NOW - 30 * DAY)
    db = _mkdb(tmp_path / "old.db", rows)
    assert fh.derive_endpoint_models(str(db), days=7, now=NOW) == {}


def test_load_historical_rates_complete_vs_incomplete(tmp_path):
    good = _mkdb(tmp_path / "g.db", _complete_rows())
    rates = fh.load_historical_rates(seed_costs={"ours": 0.31}, db=str(good),
                                     days=7)
    assert rates["deepseek"] == 0.15 and rates["ours"] == 0.31

    rows = [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured", None)] * 9
    rows += [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured", "s")]
    bad = _mkdb(tmp_path / "b.db", rows)
    assert fh.load_historical_rates(db=str(bad), days=7) == {}


def test_never_raises_on_missing_or_corrupt_db(tmp_path):
    assert fh.derive_endpoint_models("/nonexistent/x.db", days=7, now=NOW) == {}
    assert fh.load_historical_rates(db="/nonexistent/x.db") == {}
    p = tmp_path / "bad.db"
    p.write_bytes(b"nope" * 100)
    assert fh.derive_endpoint_models(str(p), days=7, now=NOW) == {}


def test_tier_to_provider_mapping():
    assert fh._tier_to_provider("zai") == "ours"
    assert fh._tier_to_provider("OLLAMA_CLOUD") == "ollama_cloud"
    assert fh._tier_to_provider("unknown") is None
    assert fh._tier_to_provider(None) is None


def test_main_exit_codes(tmp_path, capsys):
    good = _mkdb(tmp_path / "g2.db", _complete_rows())
    rc = fh.main(["--db", str(good), "--days", "7", "--now", str(NOW), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["models"]["deepseek"]["rate_per_m"] == 0.15

    rows = [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured", None)] * 9
    rows += [(NOW - 3600, "deepseek", "m", 1_000_000, 0.15, "measured", "s")]
    bad = _mkdb(tmp_path / "b2.db", rows)
    rc = fh.main(["--db", str(bad), "--days", "7", "--now", str(NOW)])
    assert rc == 3
    assert "attribution_incomplete" in capsys.readouterr().out

    empty = _mkdb(tmp_path / "e.db", [])
    rc = fh.main(["--db", str(empty), "--days", "7", "--now", str(NOW)])
    assert rc == 2


def test_main_human_readable_success_path(tmp_path, capsys):
    """The non-JSON success path must not crash.

    Regression (found 2026-10-14 against the live hub DB, the first time the
    derivation ever ran on *complete* data): `main()` built the rc=0 payload
    WITHOUT a `reason` key, but the human-readable branch unconditionally read
    `payload['reason']` -> `KeyError: 'reason'`. The prior test suite only ever
    exercised the rc=0 path with `--json` (which skips that branch) and the
    rc=3/rc=2 paths (which DO set `reason`), so the bug was invisible until the
    router's attribution actually became complete. Exit code must also be 0.
    """
    good = _mkdb(tmp_path / "g3.db", _complete_rows())
    rc = fh.main(["--db", str(good), "--days", "7", "--now", str(NOW)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "deepseek" in out and "rc=0" in out


def test_main_json_success_payload_shape(tmp_path, capsys):
    """The rc=0 JSON payload must be shaped exactly like the other verdicts:
    it carries a `reason` key, so a consumer can branch on a single schema."""
    good = _mkdb(tmp_path / "g4.db", _complete_rows())
    rc = fh.main(["--db", str(good), "--days", "7", "--now", str(NOW), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["reason"] == "complete"
    assert set(payload) >= {"completeness", "models", "reason"}


def test_non_finite_rate_is_dropped_not_modelled(tmp_path):
    """A non-finite rate must never enter an endpoint model.

    Observed live 2026-10-14 on the authority node: the legacy (shadowed) loader
    returned `nan` for a zero-token lane; the proxy logged `ollama_cloud $nan/M`
    and PriceKalman raised `invalid value encountered in matmul` — one non-finite
    rate poisons the whole filter state for every endpoint.

    A NaN cannot be stored in SQLite (Python's sqlite3 writes it as NULL, so the
    `cost_usd IS NOT NULL` filter would mask the bug and make this test
    vacuous). The reachable non-finite path for real rows is overflow: a huge
    finite spend over a 1-token window yields `inf` at the $/M scaling. That is
    what this pins.
    """
    import math as _math
    # tokens must clear MIN_TOKENS (10_000) or the row is skipped for low signal
    # and the gate is never reached — that would make this test vacuous again.
    rows = [(NOW - 3600, "deepseek", "m", 10_000, 1e308, "measured", "s")]
    db = _mkdb(tmp_path / "inf.db", rows)
    # sanity: the raw arithmetic really does overflow to a non-finite $/M
    assert not _math.isfinite(1e308 / 10_000 * 1_000_000.0)
    models = fh.derive_endpoint_models(db, 7, now=NOW, require_complete=True)
    assert "deepseek" not in models, f"non-finite rate was modelled: {models!r}"
    assert all(_math.isfinite(m["rate_per_m"]) for m in models.values())
