"""ollama_quota_tracker.py — Cumulative token tracking per 5h/7d windows.

Determines the current Ollama Cloud quota regime by querying the local
api_calls table (zai_usage.db) for cumulative token usage within the
rolling 5-hour session window and 7-day weekly window, then comparing
against configured included-quota limits from providers.yaml.

Regimes:
  - "included":  both windows below 100% of their included quota
  - "extra":     at least one window >= 100% but not both at hard limit
  - "exhausted": both windows have hit their hard limit (no tokens left)

This module is the deterministic arithmetic layer that feeds the
pricing_engine's extra-usage multiplier (Step 3 of the plan) and the
live_router's routing decisions (Step 4).
"""
from __future__ import annotations

import os
import sqlite3
import time
from typing import Optional

try:
    import yaml
except ImportError:  # pragma: no cover — yaml is a dev dep
    yaml = None

# ── Window durations in seconds ──────────────────────────────────────────────
SESSION_WINDOW_S = 5 * 3600   # 5 hours
WEEKLY_WINDOW_S = 7 * 86400   # 7 days
MONTHLY_WINDOW_S = 30 * 86400  # 30 days (monthly-budget plans)

# ── Default limits (from providers.yaml, used if config not readable) ────────
DEFAULT_SESSION_LIMIT = 500_000_000      # 500M tokens / 5h
DEFAULT_WEEKLY_LIMIT = 3_500_000_000     # 3.5B tokens / 7d
# Monthly-budget plans: budget is server-side (limits.monthly.usage
# fraction). This local budget is only a fallback ceiling when the server fraction
# is unavailable; a large default starts at "included". Tune via providers.yaml
# included_quota_tokens_monthly once the exact $20/mo allotment is known.
DEFAULT_MONTHLY_LIMIT = 3_500_000_000

# ── Config path ──────────────────────────────────────────────────────────────
_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config",
    "providers.yaml",
)


def _load_limits(
    config_path: Optional[str] = None,
) -> tuple[int, int, int, bool]:
    """Read included-quota limits from providers.yaml.

    Returns (session_limit, weekly_limit, monthly_limit, monthly_is_quota).
    ``monthly_is_quota`` is True only when the config declares an explicit
    monthly cap. Falls back to
    defaults if the config file is missing or the keys are absent.
    """
    path = config_path or _CONFIG_PATH
    session_limit = DEFAULT_SESSION_LIMIT
    weekly_limit = DEFAULT_WEEKLY_LIMIT
    # monthly_limit exists only as a FALLBACK for the local 30-day estimate.
    # It is NOT a quota unless the config declares one explicitly — see
    # monthly_is_quota below. Defaulting it to the weekly cap made "monthly
    # exhausted" a mathematical inevitability for any lane that used more than
    # its weekly cap across 30 days, because the 30d window CONTAINS the 7d one.
    monthly_limit = DEFAULT_MONTHLY_LIMIT
    monthly_is_quota = False

    if yaml is None:
        return session_limit, weekly_limit, monthly_limit, monthly_is_quota

    try:
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
        oc = cfg.get("ollama_cloud", {}) or {}
        session_limit = int(
            oc.get("included_quota_tokens_session", session_limit)
        )
        weekly_limit = int(
            oc.get("included_quota_tokens_weekly", weekly_limit)
        )
        monthly_limit = int(
            oc.get("included_quota_tokens_monthly", monthly_limit)
        )
        # A monthly quota exists ONLY if the config declares one. `oc.get()`
        # with a default cannot distinguish "declared" from "absent", which is
        # exactly how a copied weekly constant became a phantom monthly quota.
        monthly_is_quota = oc.get("included_quota_tokens_monthly") is not None
    except (FileNotFoundError, OSError, ValueError, TypeError):
        pass

    return session_limit, weekly_limit, monthly_limit, monthly_is_quota


def _window_start_anchored(
    provider: str, kind: str, now: float, duration_s: int,
) -> float:
    """Phase-correct window start from the quota_clock registry (ADR-017).

    Falls back to the historical rolling ``now - duration_s`` when the registry
    is unavailable or no anchor is known for this provider/kind.
    """
    try:
        import quota_clock

        return float(quota_clock.window_start(provider, kind, now))
    except Exception:
        return now - duration_s


def query_cumulative_tokens(
    db_path: str,
    key_name: str = "ollama_cloud",
    window_s: int = SESSION_WINDOW_S,
    now: Optional[float] = None,
    window_start_ts: Optional[float] = None,
) -> int:
    """Sum total_tokens from api_calls for *key_name* within the window.

    By default the window is a **rolling** cutoff ``ts > now - window_s``
    (historical behaviour). When *window_start_ts* is provided it is used
    instead — this is the **phase-correct** path (ADR-017): the caller passes
    the anchored window start so a window that resets at a fixed clock time is
    counted from its real reset, not from an arbitrary ``now - duration``.
    Returns 0 when the table is empty or no rows match.
    """
    if now is None:
        now = time.time()
    if window_start_ts is not None:
        since = float(window_start_ts)
    else:
        since = now - window_s

    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT COALESCE(SUM(total_tokens), 0) "
            "FROM api_calls WHERE key_name = ? AND ts > ?",
            (key_name, since),
        )
        row = cur.fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def get_quota_status(
    db_path: str,
    config_path: Optional[str] = None,
    now: Optional[float] = None,
    key_name: str = "ollama_cloud",
) -> dict:
    """Compute the full quota status for an Ollama Cloud key.

    Args:
        db_path: Absolute path to zai_usage.db.
        config_path: Optional override for providers.yaml path.
        now: Override current time for testing.
        key_name: Which Ollama Cloud key to query (default: "ollama_cloud").
            Each subscription account gets its own quota window tracked
            independently via the api_calls.key_name column.

    Returns:
        Dict with keys::

            {
                "regime": "included" | "extra" | "exhausted",
                "session_used_pct": float,   # 0.0-100.0+
                "weekly_used_pct": float,    # 0.0-100.0+
                "session_tokens": int,       # cumulative tokens in 5h
                "weekly_tokens": int,        # cumulative tokens in 7d
            }
    """
    if now is None:
        now = time.time()

    session_limit, weekly_limit, monthly_limit, monthly_is_quota = _load_limits(config_path)

    # ADR-017: count each window from its real reset anchor when one is known
    # (quota_clock registry), else fall back to the rolling window.
    session_start = _window_start_anchored(key_name, "session", now, SESSION_WINDOW_S)
    weekly_start = _window_start_anchored(key_name, "weekly", now, WEEKLY_WINDOW_S)
    monthly_start = _window_start_anchored(key_name, "monthly", now, MONTHLY_WINDOW_S)

    session_tokens = query_cumulative_tokens(
        db_path, key_name=key_name, window_s=SESSION_WINDOW_S, now=now,
        window_start_ts=session_start,
    )
    weekly_tokens = query_cumulative_tokens(
        db_path, key_name=key_name, window_s=WEEKLY_WINDOW_S, now=now,
        window_start_ts=weekly_start,
    )
    # Monthly-budget plans: local rolling-30d estimate. The authoritative
    # monthly_used_pct is overridden by the server /api/usage fraction in the
    # proxy (_get_ollama_quota_status) for a monthly plan; this value is the
    # deterministic fallback so routing never breaks if the fetch fails.
    monthly_tokens = query_cumulative_tokens(
        db_path, key_name=key_name, window_s=MONTHLY_WINDOW_S, now=now,
        window_start_ts=monthly_start,
    )

    session_used_pct = (
        (session_tokens / session_limit * 100.0) if session_limit > 0 else 100.0
    )
    weekly_used_pct = (
        (weekly_tokens / weekly_limit * 100.0) if weekly_limit > 0 else 100.0
    )
    monthly_used_pct = (
        (monthly_tokens / monthly_limit * 100.0) if monthly_limit > 0 else 100.0
    )

    # Local rolling totals can fall simply because old calls age out. They
    # cannot establish provider reset anchors; only provider observations can.

    session_exhausted = session_used_pct >= 100.0
    weekly_exhausted = weekly_used_pct >= 100.0
    monthly_exhausted = monthly_used_pct >= 100.0 and monthly_is_quota

    # OPERATOR RULE (2026-11-13): a lane is exhausted when ANY one of its
    # provider quota windows is exhausted. An explicit local operator budget is
    # separate: it intentionally removes only this lane and must never be
    # misreported as provider exhaustion.
    if session_exhausted or weekly_exhausted or monthly_exhausted:
        regime = "exhausted"
    else:
        regime = "included"

    try:
        from ollama_lanes import operator_budget
        budget = operator_budget(key_name)
    except Exception:
        budget = {"enabled": True, "valid": False, "capped": True,
                  "reason": "operator budget policy unavailable"}
    budget_used_tokens = None
    budget_used_pct = None
    if budget.get("enabled") and budget.get("valid"):
        window = budget["window"]
        starts = {"session": session_start, "weekly": weekly_start,
                  "monthly": monthly_start}
        durations = {"session": SESSION_WINDOW_S, "weekly": WEEKLY_WINDOW_S,
                     "monthly": MONTHLY_WINDOW_S}
        budget_used_tokens = query_cumulative_tokens(
            db_path, key_name=key_name, window_s=durations[window], now=now,
            window_start_ts=starts[window])
        budget_used_pct = budget_used_tokens / budget["tokens"] * 100.0
        budget["capped"] = budget_used_tokens >= budget["tokens"]
    if budget.get("capped"):
        regime = "operator_capped"

    return {
        "regime": regime,
        "status": "estimated",
        "session_limit": session_limit,
        "weekly_limit": weekly_limit,
        "session_used_pct": round(session_used_pct, 2),
        "weekly_used_pct": round(weekly_used_pct, 2),
        "monthly_used_pct": round(monthly_used_pct, 2),
        "monthly_is_quota": monthly_is_quota,
        "session_tokens": session_tokens,
        "weekly_tokens": weekly_tokens,
        "monthly_tokens": monthly_tokens,
        "monthly_limit": monthly_limit,
        "operator_budget": ({k: v for k, v in budget.items()
                             if k not in {"capped", "valid"}} if budget.get("enabled") else None),
        "operator_budget_used_tokens": budget_used_tokens,
        "operator_budget_used_pct": (round(budget_used_pct, 2)
                                     if budget_used_pct is not None else None),
        "operator_capped": bool(budget.get("capped")),
    }