"""Consumer-level quota uncertainty; all upstream I/O is replaced, never inference."""
import pytest
from src import live_router as lr
from src import ollama_extra_usage as usage
from src import real_price_tracker as tracker
from src import realtime_pricing as pricing


@pytest.mark.parametrize('status', ['stale', 'unknown'])
def test_tracker_does_not_measure_unfresh_billing(monkeypatch, status):
    monkeypatch.setattr(usage, 'fetch_ollama_observation', lambda *a, **k: {
        'status': status, 'data': {'activity': {'model': {'cost': 5, 'tokens': 1000000}}},
    })
    assert tracker._ollama_api_rate('model') is None


@pytest.mark.parametrize('status', ['stale', 'unknown'])
def test_realtime_pricing_marks_fallback_quota_uncertainty(monkeypatch, tmp_path, status):
    monkeypatch.setattr(usage, 'fetch_ollama_observation', lambda *a, **k: {
        'status': status, 'observed_at': 123, 'attempted_at': 153,
        'data': {'activity': {'cost': 5, 'models': [{'name': 'model', 'cost': 5, 'request_count': 1}]}},
    })
    engine = pricing.RealtimePricing(zai_db_path=str(tmp_path / 'empty.db'),
                                     burn_db_path=str(tmp_path / 'burn.db'))
    obs = engine._measure_ollama_billing()[('ollama_cloud', None)]
    assert not obs.is_measured
    assert obs.rate_per_m > 0
    assert obs.quota_status == status
    assert obs.quota_observed_at == 123


@pytest.mark.parametrize('status', ['stale', 'unknown'])
def test_unknown_router_preserves_local_routing_without_claiming_included(monkeypatch, tmp_path, status):
    monkeypatch.setattr(lr, '_EXTRA_USAGE_ENABLED', True)
    monkeypatch.setattr(lr, '_THROTTLE_ENABLED', True)
    monkeypatch.setattr(lr, '_QUOTA_PRESSURE_ENABLED', True)
    monkeypatch.setattr(lr, 'get_quota_status', lambda *a: {'regime': 'included'})
    monkeypatch.setattr(lr, 'fetch_ollama_usage', lambda: None)
    monkeypatch.setattr(lr, 'fetch_ollama_observation', lambda: {
        'data': None, 'status': status, 'observed_at': None,
        'attempted_at': 123, 'error': 'TimeoutError', 'next_attempt_at': 153,
    }, raising=False)
    router = lr.LiveRouter(db_path=str(tmp_path / 'empty.db'))
    result = router._do_select_failover({}, {}, False, None, None, model='gpt-oss:120b')
    assert result[0] == ('ollama_cloud', 'gpt-oss:120b')
    assert router.last_quota_regime == 'unknown'
    assert router.last_session_usage is None
    assert router.last_quota_status['observation_status'] == status
    assert router.last_quota_status['estimated_regime'] == 'included'


@pytest.mark.parametrize('status', ['fresh', 'stale'])
def test_known_exhaustion_cannot_be_bypassed_by_exclusive_model(monkeypatch, tmp_path, status):
    monkeypatch.setattr(lr, '_EXTRA_USAGE_ENABLED', True)
    monkeypatch.setattr(lr, '_QUOTA_PRESSURE_ENABLED', True)
    monkeypatch.setattr(lr, 'get_quota_status', lambda *a: {'regime': 'included'})
    monkeypatch.setattr(lr, 'fetch_ollama_observation', lambda: {
        'status': status, 'observed_at': 123,
        'data': {'limits': {'session': {'usage': 1.0}, 'weekly': {'usage': .1}}},
    })
    router = lr.LiveRouter(db_path=str(tmp_path / 'empty.db'))
    result = router._do_select_failover({}, {}, False, None, None, model='gpt-oss:120b')
    assert result[0] == (None, None)
    assert router.last_quota_status['pricing_regime'] == 'exhausted'


def test_nullable_snapshot_does_not_crash_routing(monkeypatch, tmp_path):
    monkeypatch.setattr(lr, 'fetch_ollama_observation', lambda: {'status': 'unknown'})
    monkeypatch.setattr(lr, 'get_quota_status', lambda *a: {'regime': 'included'})
    router = lr.LiveRouter(db_path=str(tmp_path / 'empty.db'))
    snapshot = {'ollama_cloud': {'remaining': None, 'total': None, 'used_pct': None}}
    assert router._do_select_failover(snapshot, {}, False, None, None,
        model='gpt-oss:120b')[0] == ('ollama_cloud', 'gpt-oss:120b')
    router._do_select_failover(snapshot, {}, False, None, None, model='glm-5.2')


def test_fresh_router_reports_real_zero_not_unknown(monkeypatch, tmp_path):
    monkeypatch.setattr(lr, '_EXTRA_USAGE_ENABLED', False)
    monkeypatch.setattr(lr, '_QUOTA_PRESSURE_ENABLED', True)
    monkeypatch.setattr(lr, 'fetch_ollama_observation', lambda: {
        'status': 'fresh', 'observed_at': 123,
        'data': {'limits': {'session': {'usage': 0.0}, 'weekly': {'usage': 0.0}}},
    })
    router = lr.LiveRouter(db_path=str(tmp_path / 'empty.db'))
    router._do_select_failover({}, {}, False, None, None, model='gpt-oss:120b')
    assert router.last_quota_regime == 'included'
    assert router.last_session_usage == 0.0

