"""Ollama Cloud extra-usage detection.

When included limits are exhausted, Ollama silently switches to pay-per-token
with no 429 signal. This module detects that regime switch by:

1. Comparing usage fractions from ollama.com/api/usage against 1.0 (100%)
   - data.limits.session.usage  (0-1 fraction, 5h session window)
   - data.limits.weekly.usage   (0-1 fraction, 7d weekly window)

2. Tracking cumulative tokens from the api_calls table (key_name='ollama_cloud')
   in 5h session and 7d weekly windows as a secondary confirmation.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

# Window durations in seconds
SESSION_WINDOW_S = 5 * 3600      # 5 hours
WEEKLY_WINDOW_S = 7 * 86400      # 7 days

# ── Ollama API fetch with caching ─────────────────────────────────────────────

_OLLAMA_API_URL = "https://ollama.com/api/usage"
_OLLAMA_TIMEOUT_S = 2            # 2s timeout — mirrors cvm-server.ts AbortSignal.timeout(2000)
_OLLAMA_CACHE_TTL_S = 30         # 30s cache — mirrors OLLAMA_CACHE_TTL = 30_000

# Config-as-code: these timings are per-deployment policy, not physics. They are
# read from scripts/engine/config/providers.yaml (ollama_cloud.observation) with
# the module constants above as the last-resort fallback, so an operator can
# tune refresh cadence and failure backoff with a config edit + converge instead
# of a code review. Contract: scripts/engine/test_ollama_quota_config.py.
_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config",
    "providers.yaml",
)


def _observation_config(config_path: Optional[str] = None) -> dict:
    """Resolve observation timings from providers.yaml, fall back to constants.

    Never raises: a missing/corrupt config must degrade to the built-in
    defaults, because this sits on the request path and an exception here would
    take the proxy down over a tuning file.
    """
    resolved = {
        "cache_ttl_s": _OLLAMA_CACHE_TTL_S,
        "backoff_base_s": _OLLAMA_CACHE_TTL_S,
        "backoff_cap_s": _OLLAMA_BACKOFF_MAX_S,
        "request_timeout_s": _OLLAMA_TIMEOUT_S,
    }
    try:
        import yaml  # local dep; absence degrades to constants
        with open(config_path or _CONFIG_PATH) as f:
            cfg = yaml.safe_load(f) or {}
        obs = ((cfg.get("ollama_cloud") or {}).get("observation") or {})
        for key in resolved:
            value = obs.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                resolved[key] = value
    except (ImportError, FileNotFoundError, OSError, ValueError, TypeError):
        pass
    return resolved

# Thread-safe per-key cache state (mirrors cvm-server.ts ollamaApiCache + ollamaFetching).
# Each key gets its own cache entry so billing-API data doesn't leak between
# subscription accounts.
_ollama_cache_lock = threading.Lock()
_ollama_caches: dict[str, dict] = {}  # keyed by SHA-256 of the full API key
_ollama_fetching_keys: set[str] = set()
_ollama_failures: dict[str, int] = {}
_OLLAMA_BACKOFF_MAX_S = 300


class MissingQuotaFields(ValueError):
    """Usage analytics response does not expose subscription quota limits."""


def _ollama_cache_for(api_key: str) -> dict:
    """Get or create the cache entry for a specific api_key."""
    cache_key = hashlib.sha256((api_key or "").encode()).hexdigest()
    if cache_key not in _ollama_caches:
        _ollama_caches[cache_key] = {
            "data": None, "observed_at": None, "attempted_at": None,
            "status": "unknown", "error": None, "next_attempt_at": 0,
        }
    return _ollama_caches[cache_key]


def fetch_ollama_observation(
    api_key: Optional[str] = None,
    now: Optional[float] = None,
) -> dict:
    """Return data/observed_at/attempted_at/status/error/next_attempt_at.

    Times are epoch seconds (``now`` supplies a deterministic clock). Valid
    observations stay fresh for 30 seconds; failed attempts retain the last
    payload and its timestamp as stale, or unknown if no success exists.
    Every reported limits window must have finite, nonnegative numeric usage.
    Absent windows are not invented (monthly-only plans are supported).

    A single 2-second-timeout request is made per account, with no sleeping or
    inline retries. Failures back off 30/60/120/240/300 seconds, capped at 300;
    success resets backoff. Concurrent callers return immediately. Error values
    are exception class names only, never provider bodies or credentials.
    """
    if now is None:
        now = time.time()
    if api_key is None:
        api_key = os.environ.get("OLLAMA_CLOUD_API_KEY", "")
    cfg = _observation_config()
    cache_ttl_s = cfg["cache_ttl_s"]
    cache_key = hashlib.sha256((api_key or "").encode()).hexdigest()
    with _ollama_cache_lock:
        cached = _ollama_cache_for(api_key)
        if cached["next_attempt_at"] > now:
            return copy.deepcopy(cached)
        cached["status"] = "stale" if cached["data"] is not None else "unknown"
        if cache_key in _ollama_fetching_keys:
            return copy.deepcopy(cached)
        _ollama_fetching_keys.add(cache_key)
        cached["attempted_at"] = now
    try:
        req = urllib.request.Request(
            _OLLAMA_API_URL, headers={"Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(req, timeout=cfg["request_timeout_s"]) as resp:
            if resp.status != 200:
                raise urllib.error.HTTPError(_OLLAMA_API_URL, resp.status, "usage unavailable", resp.headers, None)
            data = json.loads(resp.read().decode("utf-8"))
        limits = data.get("limits") if isinstance(data, dict) else None
        if not isinstance(limits, dict) or not limits:
            raise MissingQuotaFields("missing quota limits")
        for window in limits.values():
            value = window.get("usage") if isinstance(window, dict) else None
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                raise ValueError("invalid quota usage")
    except Exception as exc:
        with _ollama_cache_lock:
            _ollama_fetching_keys.discard(cache_key)
            failures = min(_ollama_failures.get(cache_key, 0) + 1, 5)
            _ollama_failures[cache_key] = failures
            cached.update(attempted_at=now,
                          status="stale" if cached["data"] is not None else "unknown",
                          error=("missing_quota_fields" if isinstance(exc, MissingQuotaFields)
                                 else type(exc).__name__),
                          next_attempt_at=now + min(cfg["backoff_base_s"] * 2 ** (failures - 1),
                                                    cfg["backoff_cap_s"]))
            return copy.deepcopy(cached)
    with _ollama_cache_lock:
        _ollama_fetching_keys.discard(cache_key)
        _ollama_failures.pop(cache_key, None)
        cached.update(data=data, observed_at=now, attempted_at=now,
                      status="fresh", error=None,
                      next_attempt_at=now + cache_ttl_s)
        return copy.deepcopy(cached)


def fetch_ollama_usage(
    api_key: Optional[str] = None,
    now: Optional[float] = None,
) -> Optional[dict]:
    """Compatibility wrapper: only fresh, validated provider data is usable."""
    observation = fetch_ollama_observation(api_key, now)
    return observation["data"] if observation["status"] == "fresh" else None


def _reset_ollama_cache():
    """Reset cache state — for testing only."""
    with _ollama_cache_lock:
        _ollama_caches.clear()
        _ollama_failures.clear()
        _ollama_fetching_keys.clear()


@dataclass
class ExtraUsageStatus:
    """Result of extra-usage detection."""
    session_usage: float       # 0-1 fraction from API
    weekly_usage: float        # 0-1 fraction from API
    session_tokens: int        # cumulative tokens in 5h window from api_calls
    weekly_tokens: int         # cumulative tokens in 7d window from api_calls
    extra_usage: bool          # True when either usage >= 1.0
    monthly_usage: float = 0.0  # 0-1 fraction from API (monthly-budget plans)
    reason: str = field(default="")

    def to_dict(self) -> dict:
        return {
            "session_usage": round(self.session_usage, 4),
            "weekly_usage": round(self.weekly_usage, 4),
            "monthly_usage": round(self.monthly_usage, 4),
            "session_tokens": self.session_tokens,
            "weekly_tokens": self.weekly_tokens,
            "extra_usage": self.extra_usage,
            "reason": self.reason,
        }


def detect_extra_usage(
    session_usage: float,
    weekly_usage: float,
) -> bool:
    """Return True if either usage fraction >= 1.0 (100%).

    This is the core regime-switch detection. Ollama does not send a 429
    when included limits are exhausted — it silently switches to
    pay-per-token. Any usage fraction at or above 1.0 means the
    included quota is depleted.
    """
    return session_usage >= 1.0 or weekly_usage >= 1.0


def compute_cumulative_tokens(
    db_path: str,
    key_name: str = "ollama_cloud",
    window_s: int = SESSION_WINDOW_S,
    now: Optional[float] = None,
) -> int:
    """Sum total_tokens from api_calls for the given key within a time window.

    Uses the existing api_calls table — no schema changes needed.
    """
    if now is None:
        now = time.time()
    since = now - window_s
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT COALESCE(SUM(total_tokens), 0) AS v "
            "FROM api_calls WHERE key_name = ? AND ts > ?",
            (key_name, since),
        )
        row = cur.fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def get_extra_usage_status(
    ollama_api_response: dict,
    db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> ExtraUsageStatus:
    """Build full extra-usage status from API response + api_calls table.

    Args:
        ollama_api_response: Parsed JSON from ollama.com/api/usage.
            Expected shape: {"limits": {"session": {"usage": 0.06}, "weekly": {"usage": 0.11}}}
        db_path: Path to zai_usage.db for token counting. Optional —
            if None, session_tokens and weekly_tokens will be 0.
        now: Override current time for testing.

    Returns:
        ExtraUsageStatus with all fields populated.
    """
    if now is None:
        now = time.time()

    limits = ollama_api_response.get("limits", {}) or {}
    session_usage = float(limits.get("session", {}).get("usage", 0) or 0)
    weekly_usage = float(limits.get("weekly", {}).get("usage", 0) or 0)
    # Monthly-budget plans report limits.monthly.usage — a 0-1 fraction with NO
    # session/weekly windows. Parse it so the router can gate on the monthly
    # pool + apply a ~90% scarcity guard.
    monthly_usage = float(limits.get("monthly", {}).get("usage", 0) or 0)

    session_tokens = 0
    weekly_tokens = 0
    if db_path:
        session_tokens = compute_cumulative_tokens(
            db_path, window_s=SESSION_WINDOW_S, now=now
        )
        weekly_tokens = compute_cumulative_tokens(
            db_path, window_s=WEEKLY_WINDOW_S, now=now
        )

    extra = detect_extra_usage(session_usage, weekly_usage) or monthly_usage >= 1.0

    reasons = []
    if session_usage >= 1.0:
        reasons.append(f"session limit exhausted ({session_usage:.1%})")
    if weekly_usage >= 1.0:
        reasons.append(f"weekly limit exhausted ({weekly_usage:.1%})")
    if monthly_usage >= 1.0:
        reasons.append(f"monthly budget exhausted ({monthly_usage:.1%})")
    reason = "; ".join(reasons) if reasons else "within included limits"

    return ExtraUsageStatus(
        session_usage=session_usage,
        weekly_usage=weekly_usage,
        monthly_usage=monthly_usage,
        session_tokens=session_tokens,
        weekly_tokens=weekly_tokens,
        extra_usage=extra,
        reason=reason,
    )


def build_snapshot_ollama_section(status: ExtraUsageStatus) -> dict:
    """Build the quota.ollama section for /snapshot output.

    Mirrors the shape produced by cvm-server.ts computeQuota().
    """
    session_pct = round(status.session_usage * 100, 1)
    weekly_pct = round(status.weekly_usage * 100, 1)
    return {
        "used_pct": session_pct,
        "weekly_pct": weekly_pct,
        "session_usage": round(status.session_usage, 4),
        "weekly_usage": round(status.weekly_usage, 4),
        "session_limit": {
            "window": "5h",
            "usage": round(status.session_usage, 4),
            "usage_pct": session_pct,
        },
        "weekly_limit": {
            "window": "7d",
            "usage": round(status.weekly_usage, 4),
            "usage_pct": weekly_pct,
        },
        "session_tokens": status.session_tokens,
        "weekly_tokens": status.weekly_tokens,
        "extra_usage": status.extra_usage,
        "remaining": None,
        "healthy": not status.extra_usage,
        "locked": False,
        "resets_in_min": 300,
        "note": (
            f"EXTRA USAGE — session {session_pct}% / weekly {weekly_pct}% (pay-per-token)"
            if status.extra_usage
            else f"session {session_pct}% / weekly {weekly_pct}%"
        ),
    }


def get_status_with_fallback(
    db_path: str,
    api_key: Optional[str] = None,
    now: Optional[float] = None,
) -> ExtraUsageStatus:
    """Get extra-usage status with API fetch + DB fallback.

    Tries fetch_ollama_usage() first. If the API is unreachable (returns None),
    falls back to compute_cumulative_tokens() from zai_usage.db to provide
    a secondary signal based on actual token consumption.

    Args:
        db_path: Path to zai_usage.db for token counting (always used for
            session_tokens / weekly_tokens, and as fallback usage source
            when the API is unreachable).
        api_key: Ollama Cloud API key. If None, reads OLLAMA_CLOUD_API_KEY env var.
        now: Override current time for testing.

    Returns:
        ExtraUsageStatus with all fields populated. When API is unreachable,
        session_usage and weekly_usage are set to 0.0 (unknown) and the
        status is determined from token counts only (extra_usage=False
        unless token counts are non-zero, which alone cannot determine
        extra usage without the API fractions).
    """
    if now is None:
        now = time.time()

    api_response = fetch_ollama_usage(api_key=api_key, now=now)

    if api_response is not None:
        return get_extra_usage_status(api_response, db_path=db_path, now=now)

    # Fallback: API unreachable — use token counts from DB only
    session_tokens = compute_cumulative_tokens(
        db_path, window_s=SESSION_WINDOW_S, now=now
    )
    weekly_tokens = compute_cumulative_tokens(
        db_path, window_s=WEEKLY_WINDOW_S, now=now
    )

    return ExtraUsageStatus(
        session_usage=0.0,
        weekly_usage=0.0,
        session_tokens=session_tokens,
        weekly_tokens=weekly_tokens,
        extra_usage=False,
        reason="API unreachable — using token counts from DB (usage fractions unknown)",
    )