"""Operator rule (2026-11-13): a lane is exhausted when ANY of its quota windows
is exhausted — 5-hour session, weekly, or monthly — regardless of which one it
is. It resets when that window resets.

Context for why this is not a cosmetic label: `zai_proxy._ollama_cloud_rate()`
returns float("inf") when regime == "exhausted", which removes the lane from
candidate selection entirely. So the regime string GATES MONEY: a false
"exhausted" sends traffic to a paid lane; a false "included" overdraws a pool.

Two defects had to be fixed together:

1. The old predicate was `(session and weekly) or monthly` — it demanded BOTH
   short windows be spent before calling a lane exhausted, while letting the
   monthly window decide alone. Asymmetric, and it is exactly why
   ollama_cloud reported `exhausted` while 39% of its weekly pool sat unused.

2. `monthly_limit` defaulted to a COPY of `weekly_limit` (both 3.5B), and no
   providers.yaml exists, so the default always won. Because a 30-day window
   CONTAINS a 7-day window, monthly_used_pct >= weekly_used_pct is a
   mathematical certainty. Any lane using more than its weekly cap across a
   month therefore reported "monthly exhausted" forever, regardless of its
   actual server-side limits. Ollama's /api/usage confirms this phantom: for
   this key it returns only `totals.request_count` and NO `limits` block at
   all, so there is no real monthly quota to measure against.

Fix: any single exhausted window => exhausted; the monthly window only counts
when the config DECLARES an explicit monthly cap (monthly_is_quota).

NOTE on the harness: no importlib.reload and no module-level state munging —
monkeypatch alone isolates each case. Reloading swaps the module object out
from under other test modules holding a reference to the original, which made
these tests pass in isolation and fail in a full-suite run.
"""

import sys
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))

from src import ollama_quota_tracker as oqt  # noqa: E402

SESSION_LIMIT = 500_000_000
WEEKLY_LIMIT = 3_500_000_000
MONTHLY_LIMIT = 3_500_000_000


def _status(monkeypatch, session=0.0, weekly=0.0, monthly=0.0,
            monthly_is_quota=False):
    """Drive get_quota_status with fixed window percentages.

    No DB, no anchors: query_cumulative_tokens is stubbed to return the exact
    token count that yields the requested percentage for each window, so the
    percentages under test are the percentages observed.
    """
    monkeypatch.setattr(
        oqt, "_load_limits",
        lambda p=None: (SESSION_LIMIT, WEEKLY_LIMIT, MONTHLY_LIMIT,
                        monthly_is_quota),
    )
    monkeypatch.setattr(oqt, "_window_start_anchored", lambda *a, **k: 0.0)

    wanted = {
        oqt.SESSION_WINDOW_S: (session, SESSION_LIMIT),
        oqt.WEEKLY_WINDOW_S: (weekly, WEEKLY_LIMIT),
        oqt.MONTHLY_WINDOW_S: (monthly, MONTHLY_LIMIT),
    }

    def _tokens(db, key_name, window_s, now, window_start_ts):
        pct, limit = wanted[window_s]
        return int(pct / 100.0 * limit)

    monkeypatch.setattr(oqt, "query_cumulative_tokens", _tokens)
    return oqt.get_quota_status("/nonexistent.db", key_name="ollama_cloud")


def test_weekly_exhausted_alone_is_exhausted(monkeypatch):
    """THE regression. Weekly 100%, session 0% — old rule said 'extra'."""
    assert _status(monkeypatch, weekly=100.0)["regime"] == "exhausted"


def test_session_exhausted_alone_is_exhausted(monkeypatch):
    """Either short window alone is enough, not both."""
    assert _status(monkeypatch, session=100.0)["regime"] == "exhausted"


def test_monthly_exhausted_alone_is_exhausted_when_declared(monkeypatch):
    """A DECLARED monthly quota still gates on its own."""
    s = _status(monkeypatch, monthly=100.0, monthly_is_quota=True)
    assert s["regime"] == "exhausted", s


def test_phantom_monthly_does_not_gate_when_not_declared(monkeypatch):
    """THE second regression: undeclared monthly at 142% must not kill the lane.

    30d contains 7d, so monthly >= weekly is automatic; without this guard the
    lane reads 'exhausted' forever while its real weekly pool is half free.
    """
    s = _status(monkeypatch, weekly=60.37, monthly=142.67, monthly_is_quota=False)
    assert s["regime"] == "included", s
    assert s["monthly_is_quota"] is False


def test_nothing_exhausted_is_included(monkeypatch):
    assert _status(monkeypatch, session=10.0, weekly=60.0, monthly=90.0)[
        "regime"] == "included"


def test_regime_goes_back_to_included_after_window_reset(monkeypatch):
    """Resets when the exhausted window resets — same code path, new usage."""
    assert _status(monkeypatch, weekly=100.0)["regime"] == "exhausted"
    assert _status(monkeypatch, weekly=1.0)["regime"] == "included"


def test_load_limits_marks_monthly_as_quota_only_when_declared(tmp_path):
    """`oc.get(k, default)` cannot distinguish declared from absent — that is
    how a copied weekly constant became a phantom monthly quota."""
    pytest.importorskip("yaml")

    cfg = tmp_path / "providers.yaml"
    cfg.write_text(
        "ollama_cloud:\n"
        "  included_quota_tokens_session: 400000000\n"
        "  included_quota_tokens_weekly: 3000000000\n"
    )
    sess, week, _month, is_quota = oqt._load_limits(str(cfg))
    assert (sess, week) == (400_000_000, 3_000_000_000)
    assert is_quota is False, "absent monthly key must not become a quota"

    cfg.write_text(
        "ollama_cloud:\n"
        "  included_quota_tokens_weekly: 3000000000\n"
        "  included_quota_tokens_monthly: 12000000000\n"
    )
    *_, is_quota2 = oqt._load_limits(str(cfg))
    assert is_quota2 is True, "declared monthly must gate"
