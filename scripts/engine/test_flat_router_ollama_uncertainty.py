"""Offline dispatch regressions: no live proxy import, network, or inference."""
import importlib.util
import math
from pathlib import Path
import sys
import types
from unittest.mock import patch

import pytest


@pytest.fixture
def router(monkeypatch):
    proxy = types.ModuleType('zai_proxy')
    proxy.quota_cache = {}
    proxy._get_ollama_quota_status = lambda name: status
    status = dict(status='estimated', server_status='unknown', regime='included',
                  session_used_pct=10.0, weekly_used_pct=20.0,
                  monthly_used_pct=150.0, monthly_is_quota=False,
                  server_windows={}, probe_exhausted=False, observed_at=None)
    spec = importlib.util.spec_from_file_location(
        'flat_router_offline_uncertainty', Path(__file__).with_name('flat_router.py'))
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'zai_proxy': proxy, spec.name: mod,
                                 'kalman_state': None}):
        spec.loader.exec_module(mod)
        monkeypatch.setattr(mod, 'PROVIDER_MODELS', {'ollama_cloud': {'gpt-oss:20b'}})
        monkeypatch.setattr(mod, '_passes_live_catalog_guard', lambda *a: True)
        monkeypatch.setattr(mod, '_is_provider_healthy', lambda *a: True)
        monkeypatch.setattr(mod, '_policy_knobs', lambda: {})
        monkeypatch.setattr(mod, '_lane_capacity', lambda *a: {})
        monkeypatch.setattr(mod, '_lane_coverage', lambda *a: {})
        monkeypatch.setattr(mod, '_apply_exhaust_weight', lambda name, cost: cost)
        monkeypatch.setattr(mod, '_garbage_mult_or_one', lambda *a: 1.0)
        monkeypatch.setattr(mod, '_model_budget_multiplier', lambda *a: 1.0)
        monkeypatch.setattr(mod, '_resolve_model_for_provider', lambda name, model: model)
        monkeypatch.setattr(mod._router_state, 'empty200_penalty', lambda *a: 1.0)
        monkeypatch.setattr(mod._router_state, 'last_good_provider', {})
        yield mod, status


def test_local_windows_are_estimates_not_monthly_quota(router):
    mod, status = router
    windows = mod._get_quota_windows('ollama_cloud')
    assert {w['name'] for w in windows} == {'session', 'weekly'}
    assert all(w['status'] == 'estimated' for w in windows)
    assert all(w['source'] == 'local_estimate' for w in windows)
    cap = mod._live_quota_capacity('ollama_cloud')
    assert cap['remaining'] == pytest.approx(.8)
    assert cap['status'] == 'estimated'
    assert cap['server_status'] == 'unknown'


@pytest.mark.parametrize('server_status', ['unknown', 'stale', 'fresh'])
def test_dispatch_candidate_carries_quota_provenance(router, server_status):
    mod, status = router
    status.update(server_status=server_status, observed_at=123,
                  server_windows={'weekly': {'usage': .3}})
    candidate, = mod.select_provider('gpt-oss:20b')
    assert candidate.name == 'ollama_cloud'
    assert callable(candidate.dispatch_fn)
    assert candidate.effective_cost == mod.MIN_EFFECTIVE_PRICE
    assert candidate.quota_diagnostics['status'] == 'estimated'
    assert candidate.quota_diagnostics['server_status'] == server_status
    assert candidate.quota_diagnostics['observed_at'] == 123
    assert candidate.quota_diagnostics['server_windows'] == status['server_windows']
    assert candidate.quota_diagnostics['regime'] == (
        'included' if server_status == 'fresh' else 'unknown')
    assert candidate.quota_diagnostics['reported_regime'] == 'included'
    assert f'quota_server={server_status}' in candidate.reason
    assert 'quota_local=estimated' in candidate.reason


@pytest.mark.parametrize('server_status', ['fresh', 'stale'])
@pytest.mark.parametrize('evidence', ['probe', 'regime'])
def test_known_exhaustion_prices_dispatch_candidate_out(router, server_status, evidence):
    mod, status = router
    status.update(server_status=server_status,
                  probe_exhausted=evidence == 'probe',
                  regime='exhausted' if evidence == 'regime' else 'included')
    candidate, = mod.select_provider('gpt-oss:20b')
    assert candidate.name == 'ollama_cloud'
    assert math.isinf(candidate.effective_cost)
    assert candidate.quota_diagnostics['regime'] == 'exhausted'


def test_fresh_server_windows_override_local_estimates_without_token_conversion(router):
    mod, status = router
    status.update(server_status='fresh',
                  server_windows={'weekly': {'usage': .7}, 'monthly': {'usage': .4}})
    windows = {w['name']: w for w in mod._get_quota_windows('ollama_cloud')}
    assert windows['weekly']['used_pct'] == 70.0
    assert windows['monthly']['used_pct'] == 40.0
    assert windows['weekly']['source'] == 'server'
    assert windows['weekly']['status'] == 'fresh'
    assert mod._live_quota_capacity('ollama_cloud')['remaining'] == pytest.approx(.3)


@pytest.mark.parametrize('server_status', ['unknown', 'stale'])
def test_unfresh_server_headroom_keeps_local_capacity(router, server_status):
    mod, status = router
    status.update(server_status=server_status,
                  server_windows={'weekly': {'usage': .9}})
    cap = mod._live_quota_capacity('ollama_cloud')
    assert cap['remaining'] == pytest.approx(.8)
    assert cap['source'] == 'local_estimate'


def test_missing_quota_getter_is_unknown_not_disabled(router, monkeypatch):
    mod, _ = router
    monkeypatch.delattr(sys.modules['zai_proxy'], '_get_ollama_quota_status')
    candidate, = mod.select_provider('gpt-oss:20b')
    assert math.isfinite(candidate.effective_cost)
    assert candidate.quota_diagnostics['status'] == 'unknown'
    assert candidate.quota_diagnostics['regime'] == 'unknown'


def test_non_ollama_cache_contract_is_unchanged(router):
    mod, _ = router
    windows = [{'name': 'weekly', 'used_pct': 42, 'resets_at': 123}]
    sys.modules['zai_proxy'].quota_cache['ours'] = (windows, 100)
    assert mod._get_quota_windows('ours') is windows
    assert mod._ollama_quota_diagnostics('ours') == {}

