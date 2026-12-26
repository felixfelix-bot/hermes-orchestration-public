#!/usr/bin/env python3
"""Contract: the Ollama quota limits must come from tracked config, not constants.

WHY THIS TEST EXISTS
--------------------
`ollama_quota_tracker._load_limits()` documents itself as reading
"included-quota limits from providers.yaml" and falling back to module constants
only "if config not readable". In fact the config path it resolves —
`scripts/engine/config/providers.yaml` — has **never existed in git**, no role
deployed it, and no live tree contained it. So every call took the
`FileNotFoundError` branch, and the fallback constants were silently the only
behaviour that ever ran.

That is not a latent bug, it is a false affordance: the code reads as though
caps are tunable per deployment, while the only way to change them was to edit
Python. Worse, `ollama_extra_usage.py` gained refresh/backoff/window knobs in the
same PR that made quota freshness honest, and those are the settings an operator
must be able to change without a code review.

These tests fail if the config regresses to being absent, undeployed, or
unread — i.e. if the constants quietly become authoritative again.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / "scripts" / "engine"
CONFIG = ENGINE / "config" / "providers.yaml"
TRACKER = ENGINE / "src" / "ollama_extra_usage.py"
QUOTA_TRACKER = ENGINE / "src" / "ollama_quota_tracker.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def tracker():
    return _load(QUOTA_TRACKER, "cfg_contract_quota_tracker")


# ── 1. the config exists and is tracked ─────────────────────────────────────

def test_providers_config_exists():
    assert CONFIG.is_file(), (
        f"{CONFIG} is missing. ollama_quota_tracker._load_limits() resolves this "
        "exact path; without it every limit silently falls back to the Python "
        "constants and per-deployment tuning is impossible."
    )


def test_providers_config_is_tracked_in_git():
    try:
        out = subprocess.run(
            ["git", "ls-files", "--error-unmatch",
             str(CONFIG.relative_to(ROOT))],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        pytest.skip(f"git unavailable: {exc}")
    assert out.returncode == 0, (
        f"{CONFIG.relative_to(ROOT)} exists on disk but is not tracked by git — "
        "an untracked config is not config-as-code and will vanish on a rebuild."
    )


# ── 2. the config declares real values ──────────────────────────────────────

def test_providers_config_declares_ollama_limits():
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    oc = cfg.get("ollama_cloud")
    assert isinstance(oc, dict) and oc, (
        "providers.yaml has no `ollama_cloud` mapping — _load_limits() reads "
        "every limit out of that key, so an absent/mistyped key is invisible."
    )
    for key in ("included_quota_tokens_session", "included_quota_tokens_weekly"):
        assert isinstance(oc.get(key), int) and oc[key] > 0, (
            f"ollama_cloud.{key} must be a positive int, got {oc.get(key)!r}")


def test_providers_config_declares_observation_knobs():
    """The freshness/backoff knobs must be operator-tunable, not code constants."""
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    obs = cfg.get("ollama_cloud", {}).get("observation")
    assert isinstance(obs, dict) and obs, (
        "providers.yaml has no ollama_cloud.observation mapping — the refresh "
        "TTL / failure backoff / backoff cap cannot be tuned without editing "
        "ollama_extra_usage.py."
    )
    for key in ("cache_ttl_s", "backoff_base_s", "backoff_cap_s"):
        assert isinstance(obs.get(key), (int, float)) and obs[key] > 0, (
            f"ollama_cloud.observation.{key} must be a positive number, "
            f"got {obs.get(key)!r}")


# ── 3. the loader actually READS the config (the point of the whole thing) ──

def test_load_limits_returns_config_values_not_constants(tracker):
    """Mutate the real config, prove the loader follows it.

    This is the behavioural core: before the fix these values were unreachable
    because the file did not exist. A test that only asserted the constants
    would have passed against the broken tree.
    """
    s, w, m, monthly_is_quota = tracker._load_limits(str(CONFIG))
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["ollama_cloud"]
    assert s == cfg["included_quota_tokens_session"], (
        f"session limit {s} != configured "
        f"{cfg['included_quota_tokens_session']} — loader ignored the file")
    assert w == cfg["included_quota_tokens_weekly"], (
        f"weekly limit {w} != configured {cfg['included_quota_tokens_weekly']}")
    # A monthly cap must exist ONLY if declared. It is deliberately absent here.
    assert monthly_is_quota is False, (
        "providers.yaml must not declare included_quota_tokens_monthly: a "
        "monthly cap makes 'monthly exhausted' inevitable, because the 30d "
        "window CONTAINS the 7d one.")


def test_load_limits_follows_a_changed_config(tracker, tmp_path):
    """Positive control: change a value, loader must change with it."""
    mutated = tmp_path / "providers.yaml"
    mutated.write_text(yaml.safe_dump({
        "ollama_cloud": {
            "included_quota_tokens_session": 123_456,
            "included_quota_tokens_weekly": 7_654_321,
        }
    }), encoding="utf-8")
    s, w, _, monthly_is_quota = tracker._load_limits(str(mutated))
    assert (s, w) == (123_456, 7_654_321), (
        "a mutated config was not honoured — the loader is not reading the file")
    assert monthly_is_quota is False


def test_load_limits_still_falls_back_when_config_absent(tracker, tmp_path):
    """The documented fallback must survive; it just must not be the only path."""
    s, w, _, monthly_is_quota = tracker._load_limits(
        str(tmp_path / "does-not-exist.yaml"))
    assert s == tracker.DEFAULT_SESSION_LIMIT
    assert w == tracker.DEFAULT_WEEKLY_LIMIT
    assert monthly_is_quota is False


# ── 4. the observation knobs are read by code, not duplicated ───────────────

def test_observation_knobs_come_from_config():
    """ollama_extra_usage must resolve its timings through the config."""
    src = TRACKER.read_text(encoding="utf-8")
    assert "providers.yaml" in src or "_observation_config" in src, (
        "ollama_extra_usage.py does not reference the config at all — its "
        "cache TTL / backoff must be readable from providers.yaml.")
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["ollama_cloud"]["observation"]
    mod = _load(TRACKER, "cfg_contract_extra_usage")
    resolved = mod._observation_config()
    assert resolved["cache_ttl_s"] == cfg["cache_ttl_s"]
    assert resolved["backoff_base_s"] == cfg["backoff_base_s"]
    assert resolved["backoff_cap_s"] == cfg["backoff_cap_s"]
