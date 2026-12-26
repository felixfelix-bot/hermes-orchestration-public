"""Provider observation regression tests; HTTP and clock are deterministic."""
import json
from unittest.mock import MagicMock, patch

import pytest

# Other engine tests prepend live checkouts to sys.path. Load this worktree's
# source explicitly so suite order cannot silently exercise the deployed copy.
import importlib.util
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "ollama_observation_under_test", Path(__file__).parent / "src" / "ollama_extra_usage.py",
)
assert _spec is not None and _spec.loader is not None
usage = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = usage
_spec.loader.exec_module(usage)


@pytest.fixture(autouse=True)
def clear_cache():
    usage._reset_ollama_cache()
    yield
    usage._reset_ollama_cache()


def response(payload):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status = 200
    result.read.return_value = json.dumps(payload).encode()
    return result


def test_usage_analytics_without_limits_has_actionable_error():
    with patch.object(usage.urllib.request, "urlopen", return_value=response({
        "buckets": [], "from": 0, "granularity": "day", "range": "week",
        "scope": "user", "totals": {}, "until": 100,
    })):
        result = usage.fetch_ollama_observation("test-key", now=100)
    assert result["error"] == "missing_quota_fields"
    assert result["status"] == "unknown"


def test_success_observation_and_cache_use_injected_time():
    payload = {"limits": {"monthly": {"usage": 0.25}}}
    with patch.object(usage.urllib.request, "urlopen", return_value=response(payload)) as http:
        observation = usage.fetch_ollama_observation("test-key", now=0)
        assert observation == {
            "data": payload, "observed_at": 0, "attempted_at": 0,
            "status": "fresh", "error": None, "next_attempt_at": 30,
        }
        assert usage.fetch_ollama_observation("test-key", now=29) == observation
        assert usage.fetch_ollama_usage("test-key", now=29) == payload
        assert http.call_count == 1
        assert 0 < http.call_args.kwargs["timeout"] <= 2


def test_timeout_preserves_evidence_but_never_returns_stale_as_fresh():
    payload = {"limits": {"monthly": {"usage": 0.9}}}
    with patch.object(usage.urllib.request, "urlopen", side_effect=[
        response(payload), TimeoutError("secret test-key"), TimeoutError(), response(payload),
    ]) as http:
        usage.fetch_ollama_observation("test-key", now=100)
        failed = usage.fetch_ollama_observation("test-key", now=130)
        assert failed == {
            "data": payload, "observed_at": 100, "attempted_at": 130,
            "status": "stale", "error": "TimeoutError", "next_attempt_at": 160,
        }
        assert usage.fetch_ollama_observation("test-key", now=159) == failed
        assert usage.fetch_ollama_usage("test-key", now=159) is None
        assert http.call_count == 2
        failed_again = usage.fetch_ollama_observation("test-key", now=160)
        assert failed_again["next_attempt_at"] == 220
        recovered = usage.fetch_ollama_observation("test-key", now=220)
        assert recovered["status"] == "fresh"
        assert recovered["observed_at"] == 220
        assert recovered["error"] is None
        assert recovered["next_attempt_at"] == 250

@pytest.mark.parametrize("payload", [None, [], {}, {"limits": {}},
    {"limits": {"monthly": {}}}, {"limits": {"monthly": {"usage": None}}},
    *({"limits": {"monthly": {"usage": value}}} for value in
      [True, "0.1", -1, float("nan"), float("inf")]),
    {"limits": {"monthly": {"usage": 0}, "session": {}}},
])
@pytest.mark.parametrize("warm", [False, True])
def test_invalid_quota_is_unknown_or_preserves_stale_evidence(payload, warm):
    good = {"limits": {"monthly": {"usage": 0}}}
    responses = [response(good), response(payload)] if warm else [response(payload)]
    with patch.object(usage.urllib.request, "urlopen", side_effect=responses):
        if warm:
            usage.fetch_ollama_observation("test-key", now=100)
        result = usage.fetch_ollama_observation("test-key", now=130)
    assert result["status"] == ("stale" if warm else "unknown")
    assert result["data"] == (good if warm else None)
    assert result["observed_at"] == (100 if warm else None)
    assert result["attempted_at"] == 130
    assert result["error"]


def test_full_key_isolation_even_with_same_suffix():
    first = {"limits": {"monthly": {"usage": 0.1}}}
    second = {"limits": {"monthly": {"usage": 0.9}}}
    with patch.object(usage.urllib.request, "urlopen", side_effect=[response(first), response(second)]) as http:
        assert usage.fetch_ollama_usage("account-A-same-end", now=100) == first
        assert usage.fetch_ollama_usage("account-B-same-end", now=100) == second
        assert http.call_count == 2
    assert all(len(key) == 64 for key in usage._ollama_caches)


@pytest.mark.parametrize("warm", [False, True])
def test_inflight_fetch_is_single_and_old_data_is_not_fresh(warm):
    good = {"limits": {"monthly": {"usage": 0.1}}}
    if warm:
        with patch.object(usage.urllib.request, "urlopen", return_value=response(good)):
            usage.fetch_ollama_observation("test-key", now=100)
    nested = []
    def during_fetch(*args, **kwargs):
        nested.append(usage.fetch_ollama_observation("test-key", now=130))
        return response(good)
    with patch.object(usage.urllib.request, "urlopen", side_effect=during_fetch) as http:
        result = usage.fetch_ollama_observation("test-key", now=130)
    assert http.call_count == 1
    assert nested[0]["status"] == ("stale" if warm else "unknown")
    assert nested[0]["attempted_at"] == 130
    assert result["status"] == "fresh"


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("failure", ["malformed", "http", "timeout"])
def test_transport_failures_preserve_only_successful_payload(warm, failure):
    good = {"limits": {"session": {"usage": 0}, "weekly": {"usage": 1.2}}}
    bad = response(good)
    if failure == "malformed":
        bad.read.return_value = b"not json"
    elif failure == "http":
        bad.status = 503
    else:
        bad = TimeoutError()
    responses = [response(good), bad] if warm else [bad]
    with patch.object(usage.urllib.request, "urlopen", side_effect=responses):
        if warm:
            usage.fetch_ollama_observation("test-key", now=100)
        result = usage.fetch_ollama_observation("test-key", now=130)
    assert result["status"] == ("stale" if warm else "unknown")
    assert result["observed_at"] == (100 if warm else None)
    assert result["data"] == (good if warm else None)
    assert result["error"]


def test_backoff_is_capped_and_does_not_sleep():
    with patch.object(usage.urllib.request, "urlopen", side_effect=TimeoutError()), patch.object(usage.time, "sleep") as sleep:
        now = 100
        for delay in [30, 60, 120, 240, 300, 300, 300]:
            result = usage.fetch_ollama_observation("test-key", now=now)
            assert result["next_attempt_at"] == now + delay
            now = result["next_attempt_at"]
        sleep.assert_not_called()


def test_callers_cannot_mutate_cached_evidence():
    good = {"limits": {"monthly": {"usage": 0.1}}}
    with patch.object(usage.urllib.request, "urlopen", return_value=response(good)):
        result = usage.fetch_ollama_observation("test-key", now=100)
        result["data"]["limits"]["monthly"]["usage"] = 0.99
        assert usage.fetch_ollama_usage("test-key", now=101) == good






