"""Focused consumer contracts, loading proxy functions without startup side effects."""
import ast
from pathlib import Path
from types import SimpleNamespace
import time

import pytest
from src import ollama_quota_tracker as tracker

PROXY = Path(__file__).with_name('zai_proxy.py')


def proxy_functions(**overrides):
    tree = ast.parse(PROXY.read_text())
    names = {'_get_ollama_quota_status', '_ollama_quota_entry',
             '_refresh_ollama_observations', '_recover_ollama_stale_backoffs',
             '_ollama_cloud_key_order'}
    selected = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    ns = dict(time=SimpleNamespace(time=lambda: 1000), USAGE_DB='unused',
              _get_quota_status=lambda *a, **k: dict(regime='included',
                  session_tokens=50_000_000, weekly_tokens=700_000_000,
                  monthly_tokens=800_000_000, session_limit=500_000_000,
                  weekly_limit=3_500_000_000, monthly_limit=3_500_000_000,
                  session_used_pct=10., weekly_used_pct=20., monthly_used_pct=22.86,
                  monthly_is_quota=False),
              _OLLAMA_EXTRA_USAGE_ENABLED=True, _ollama_quota_cache={},
              _ollama_quota_cache_ts={}, _OLLAMA_QUOTA_CACHE_TTL=30,
              _ollama_observations={}, _OC_SESSION_LIMIT=500_000_000,
              _OC_MONTHLY_LIMIT=3_500_000_000,
              _ollama_paywall_active=lambda key: False)
    ns.update(overrides)
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(PROXY), 'exec'), ns)
    return ns


@pytest.mark.parametrize('paywall', [False, True])
def test_known_exhaustion_preserves_price_gate_without_falsifying_local_windows(paywall):
    ns = proxy_functions(_ollama_paywall_active=lambda key: paywall,
        _ollama_observations={'ollama_cloud': dict(status='stale', observed_at=500,
            data={'limits': {'weekly': {'usage': 1.0}}})})
    entry = ns['_ollama_quota_entry']('ollama_cloud')
    assert entry['used_pct'] == 100
    assert entry['remaining'] == 0
    assert entry['windows']['weekly']['used_pct'] == 20


def test_key_order_sorts_unknown_after_known_without_aborting_all_accounts():
    ns = proxy_functions(_ollama_order_cache={}, _OLLAMA_ORDER_TTL=30,
        _OLLAMA_CLOUD_KEYS=[('unknown', 'key-a'), ('known', 'key-b')])
    ns['_get_ollama_quota_status'] = lambda name: dict(
        regime='included', status='estimated', session_tokens=10, session_limit=100,
        session_used_pct=None if name == 'unknown' else 10)
    assert ns['_ollama_cloud_key_order']()[0][0] == 'known'


def test_local_fallback_is_explicitly_estimated_without_network():
    ns = proxy_functions()
    status = ns['_get_ollama_quota_status']()
    assert status['status'] == 'estimated'
    assert status['server_status'] == 'unknown'
    assert status['observed_at'] is None
    assert status['probe_ts'] is None
    assert status['session_used_pct'] == 10


def test_quota_entry_keeps_window_units_coherent():
    ns = proxy_functions(_ollama_observations={'ollama_cloud': dict(
        data={'limits': {'weekly': {'usage': .95}}}, status='fresh',
        observed_at=999, attempted_at=999, error=None)})
    entry = ns['_ollama_quota_entry']('ollama_cloud')
    assert entry['server_used_pct'] == 95
    assert entry['used_pct'] == 20
    assert entry['total'] == 3_500_000_000
    assert entry['remaining'] == 2_800_000_000
    assert entry['windows']['session']['total'] == 500_000_000
    assert entry['windows']['session']['used_pct'] == 10
    assert entry['windows']['weekly']['used'] == 700_000_000
    assert entry['windows']['weekly']['reset_at'] is None


def test_tracker_exposes_estimated_limits(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / 'usage.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE api_calls (key_name TEXT, ts REAL, total_tokens INTEGER)')
    monkeypatch.setattr(tracker, '_window_start_anchored', lambda p, k, n, d: n-d)
    status = tracker.get_quota_status(str(db), config_path=str(tmp_path/'absent'), now=1000)
    assert status['status'] == 'estimated'
    assert status['session_limit'] == 500_000_000
    assert status['weekly_limit'] == 3_500_000_000


def test_background_collector_populates_observations(monkeypatch):
    from src import ollama_extra_usage
    observation = dict(status='fresh', observed_at=1000, data={'limits': {'session': {'usage': .2}}})
    calls = []
    def fetch(api_key, now):
        calls.append(api_key)
        return observation
    monkeypatch.setattr(ollama_extra_usage, 'fetch_ollama_observation', fetch)
    ns = proxy_functions(_OLLAMA_CLOUD_KEYS=[('ollama_cloud', 'test-key')])
    ns['_refresh_ollama_observations']()
    assert calls == ['test-key']
    assert ns['_get_ollama_quota_status']()['server_status'] == 'fresh'


def test_observation_ages_even_with_local_cache():
    ns = proxy_functions(_ollama_observations={'ollama_cloud': dict(
        data={'limits': {'monthly': {'usage': 1.0}}}, status='fresh', observed_at=990)})
    first = ns['_get_ollama_quota_status']()
    ns['time'] = SimpleNamespace(time=lambda: 1021)
    second = ns['_get_ollama_quota_status']()
    assert first['server_status'] == 'fresh'
    assert second['server_status'] == 'stale'
    assert second['probe_ts'] == 990
    assert second['regime'] == 'exhausted'


def test_tracker_failure_is_unknown_not_included():
    ns = proxy_functions(_get_quota_status=None)
    entry = ns['_ollama_quota_entry']('ollama_cloud')
    assert entry['regime'] == 'unknown'
    assert entry['remaining'] is None
    assert entry['used_pct'] is None
    assert entry['session_tokens'] is None


def test_stale_success_cannot_clear_exhaustion_backoff():
    healed = []
    ns = proxy_functions(
        _ollama_observations={'ollama_cloud': dict(data={'limits': {'weekly': {'usage': .1}}},
                                                   status='stale', observed_at=500)},
        _zai_key_health={'ollama_cloud': {'healthy': False, 'last_error_type': 'exhausted'}},
        _mark_key_healthy=healed.append)
    ns['_recover_ollama_stale_backoffs']()
    assert healed == []


def test_local_rolling_estimates_do_not_create_provider_reset_anchors(tmp_path, monkeypatch):
    import sys
    import sqlite3
    observed = []
    monkeypatch.setitem(sys.modules, 'quota_clock', SimpleNamespace(
        window_start=lambda p, k, now: now-100,
        observe_usage=lambda *args: observed.append(args)))
    db = tmp_path / 'usage.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE api_calls (key_name TEXT, ts REAL, total_tokens INTEGER)')
    tracker.get_quota_status(str(db), config_path=str(tmp_path/'absent'), now=1000)
    assert observed == []
