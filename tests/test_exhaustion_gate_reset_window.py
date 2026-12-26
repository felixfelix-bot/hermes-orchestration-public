#!/usr/bin/env python3
"""tests/test_exhaustion_gate_reset_window.py — reset-aware weekly usage.

Regression for the 2026-09-22 incident: a freshly paid z.ai Max plan reset its
weekly quota to 0% (nextResetTime 2026-09-29), but
``exhaustion-gate._weekly_used_pct`` kept summing the trailing 7 days — which
still contained > ``WEEKLY_CAPS['ours']`` of pre-reset burn — so ``ours`` stayed
at 100% and stayed delisted (``source=delisted_weekly_cap_60``), pricing the
whole lane ``+inf`` and keeping the paid subscription out of the flat router.

The weekly window must come from the ``quota_clock`` anchor registry (z.ai
``nextResetTime``), not a naive ``now - 7d``.

Run:
    /usr/bin/python3 -m pytest tests/test_exhaustion_gate_reset_window.py -v
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]

# Layout-tolerant module lookup (t_f646318f): the canonical repo
# (hermes-orchestration) keeps the engine under scripts/engine/src/, the
# deployed live tree (~/.hermes/bot) keeps it under src/. The file is
# byte-identical in both after the snapshot, so this test must run in
# either tree. EXHAUSTION_GATE_PATH overrides for ad-hoc runs.
_CANDIDATES = [
    Path(os.environ["EXHAUSTION_GATE_PATH"]) if os.environ.get("EXHAUSTION_GATE_PATH") else None,
    _REPO_ROOT / "src" / "exhaustion-gate.py",
    _REPO_ROOT / "scripts" / "engine" / "src" / "exhaustion-gate.py",
]
_SCRIPT = next((c for c in _CANDIDATES if c and c.is_file()), None)
assert _SCRIPT is not None, f"exhaustion-gate.py not found under {_REPO_ROOT}"

_spec = importlib.util.spec_from_file_location("exhaustion_gate", _SCRIPT)
assert _spec and _spec.loader, f"cannot build spec for {_SCRIPT}"
eg = importlib.util.module_from_spec(_spec)
sys.modules["exhaustion_gate"] = eg
_spec.loader.exec_module(eg)

# quota_clock lives beside the gate.
sys.path.insert(0, str(_SCRIPT.parent))
import quota_clock  # noqa: E402

NOW = 1_800_000_000.0
CAP = eg.WEEKLY_CAPS["ours"]  # 14_000_000
WEEK_S = 7 * 86400


def _db(tmp_path):
    con = sqlite3.connect(str(tmp_path / "usage.db"))
    con.execute("CREATE TABLE api_calls (ts REAL, key_name TEXT, total_tokens INTEGER)")
    return con


def _insert(con, ts, key, tok):
    con.execute("INSERT INTO api_calls VALUES (?,?,?)", (ts, key, tok))


class TestWeeklyUsedPctResetWindow:
    def _anchor(self, tmp_path, monkeypatch, next_reset):
        monkeypatch.setattr(quota_clock, "_STATE_PATH",
                            tmp_path / "quota_clock_state.json")
        monkeypatch.setattr(quota_clock, "_ENABLED", True)
        quota_clock.register_anchor("ours", "weekly", next_reset)

    def test_pre_reset_burn_is_excluded_after_reset(self, tmp_path, monkeypatch):
        """The incident: reset 10 min ago, 20M burned pre-reset -> not 100%."""
        reset = NOW - 600
        self._anchor(tmp_path, monkeypatch, reset + WEEK_S)
        con = _db(tmp_path)
        _insert(con, NOW - 3 * 86400, "ours", 20_000_000)   # pre-reset
        _insert(con, NOW - 120, "ours", 500_000)            # post-reset
        con.commit()
        pct = eg._weekly_used_pct(con, "ours", NOW)
        con.close()
        assert pct < eg.WEEKLY_DELIST_THRESHOLD
        assert pct == pytest.approx(500_000 / CAP, rel=0.01)

    def test_naive_rolling_sum_would_have_delisted(self, tmp_path, monkeypatch):
        """Pins the bug: the same rows summed over a naive 7d window trip the cap."""
        self._anchor(tmp_path, monkeypatch, NOW + WEEK_S)   # window starts ~now
        con = _db(tmp_path)
        _insert(con, NOW - 3 * 86400, "ours", 20_000_000)
        con.commit()
        naive = con.execute(
            "SELECT COALESCE(SUM(total_tokens),0) FROM api_calls "
            "WHERE key_name='ours' AND ts > ?", (NOW - WEEK_S,)).fetchone()[0]
        reset_aware = eg._weekly_used_pct(con, "ours", NOW)
        con.close()
        assert min(1.0, naive / CAP) >= eg.WEEKLY_DELIST_THRESHOLD  # old behavior
        assert reset_aware == 0.0                                   # new behavior

    def test_falls_back_to_rolling_without_anchor(self, tmp_path, monkeypatch):
        monkeypatch.setattr(quota_clock, "_STATE_PATH", tmp_path / "empty.json")
        monkeypatch.setattr(quota_clock, "_ENABLED", True)
        con = _db(tmp_path)
        _insert(con, NOW - 3600, "ours", 5_000_000)
        con.commit()
        pct = eg._weekly_used_pct(con, "ours", NOW)
        con.close()
        assert pct == pytest.approx(5_000_000 / CAP, rel=0.01)

    def test_post_reset_full_week_still_counts(self, tmp_path, monkeypatch):
        """A genuinely full current window must still trip the delist."""
        self._anchor(tmp_path, monkeypatch, NOW + WEEK_S - 3600)  # window started 1h ago
        con = _db(tmp_path)
        _insert(con, NOW - 60, "ours", 15_000_000)
        con.commit()
        pct = eg._weekly_used_pct(con, "ours", NOW)
        con.close()
        assert pct == 1.0

    def test_unknown_pool_is_zero(self, tmp_path, monkeypatch):
        self._anchor(tmp_path, monkeypatch, NOW + WEEK_S)
        con = _db(tmp_path)
        con.commit()
        assert eg._weekly_used_pct(con, "no_such_pool", NOW) == 0.0
        con.close()


class TestQuotaIsPriceNotDelist:
    """Weekly >= 60% prices up (finite); it is no longer a null/delist."""

    SAT = 1e8 / 97500.0

    def _quote(self, projected, weekly, peer=None):
        return eg._pool_quote(
            "ours", weekly, 0.0,
            {"projected_total_pct": projected, "uncertainty": 0,
             "burn_rate_tph": 0},
            peer or {}, mape=0.5, kappa=3, floor_mult=1.0, sat_per_usd=self.SAT)

    def test_over_60pct_is_finite_price_not_null(self):
        q = self._quote(70, 0.64)
        assert q["effective_rate_per_m"] is not None
        assert q["effective_rate_per_m"] > 0
        assert q["delisted"] is False
        assert q["source"] == "kalman_exhaustion_gate"

    def test_more_pressure_raises_price(self):
        lo = self._quote(40, 0.40)["effective_rate_per_m"]
        hi = self._quote(90, 0.90)["effective_rate_per_m"]
        assert 0 < lo < hi, (lo, hi)

    def test_60_to_99_band_is_finite_price_not_null(self):
        for projected, weekly in ((70, 0.64), (85, 0.70), (95, 0.90)):
            q = self._quote(projected, weekly)
            assert q["effective_rate_per_m"] is not None, (projected, weekly)
            assert q["effective_rate_per_m"] > 0
            assert q["delisted"] is False

    def test_true_exhaustion_is_unsellable_null(self):
        # A peer delist (or projected >= 100%) is the ONLY null/unsellable state,
        # so consumers that branch on null still see it (opportunity_watch etc.).
        q = self._quote(10, 0.10, peer={"delisted": True, "p_exhaust": 0.0})
        assert q["effective_rate_per_m"] is None
        assert q["delisted"] is True
        assert q["p_exhaust"] >= 0.99
