#!/usr/bin/env python3
"""The z.ai keys must have a probe row, or a latched z.ai lane can never be
re-admitted on evidence (t_ec4ad19d item 2).

`router_state.readmit_probe_healthy_backoff()` only considers a key that has a
FRESH probe-healthy row in ``provider_probe.json``. Neither `ours` nor `friend`
had one, so a latched z.ai key could recover only by backoff expiry and the
every-30s "re-admitted N probe-healthy latched key(s)" line never named a z.ai
lane (measured 2026-09-23). These tests pin:

  * the z.ai lanes are registered in provider_probe.PROVIDERS,
  * they are CHEAP_ONLY — the probe must not spend the metered quota it exists
    to observe (no deep chat completion even with --deep),
  * the row it writes is exactly the shape router_state.probe_healthy_names()
    accepts, so the two halves of the hand-off cannot drift apart.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"
PROBE = ROOT / "scripts" / "fleet" / "provider_probe.py"
ZAI_BASE = "https://api.z.ai/api/coding/paas/v4"


def _probe_module():
    spec = importlib.util.spec_from_file_location("provider_probe", PROBE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["provider_probe"] = mod
    spec.loader.exec_module(mod)
    return mod


def _router_state():
    if str(ENGINE) not in sys.path:
        sys.path.insert(0, str(ENGINE))
    import router_state
    return router_state


TARGETS = ("ours", "friend")


@pytest.mark.parametrize("name", TARGETS)
def test_zai_lane_is_registered(name):
    mod = _probe_module()
    assert name in mod.PROVIDERS, f"{name} has no probe row -> un-re-admittable"
    base, keynames, model = mod.PROVIDERS[name]
    assert base == ZAI_BASE
    assert keynames, "probe needs the key env var name"
    assert model == "glm-5.3"


def test_zai_lanes_are_cheap_only():
    mod = _probe_module()
    assert set(TARGETS) <= set(mod.CHEAP_ONLY)


@pytest.mark.parametrize("name", TARGETS)
def test_deep_tick_never_spends_zai_quota(name, monkeypatch):
    """--deep must still be a /models-only probe for the metered z.ai keys."""
    mod = _probe_module()
    env_var = mod.PROVIDERS[name][1][0]
    monkeypatch.setattr(mod, "ENV", {env_var: "test-key"})
    calls: list[tuple[str, str]] = []

    def _fake_req(url, key, method="GET", body=None, timeout=12):
        calls.append((url, method))
        return 200, 3.0, ""

    monkeypatch.setattr(mod, "_req", _fake_req)
    rec = mod.probe_one(name, deep=True)

    assert calls == [(f"{ZAI_BASE}/models", "GET")], calls
    assert rec["ok"] is True
    assert "deep_http" not in rec and "ttft_ms" not in rec


def test_probe_row_is_accepted_by_the_readmit_gate(monkeypatch, tmp_path):
    """Cross-module contract: what the probe writes is what the router reads."""
    mod = _probe_module()
    monkeypatch.setattr(mod, "ENV", {"ZAI_OUR_KEY": "test-key"})
    monkeypatch.setattr(mod, "_req", lambda *a, **k: (200, 2.0, ""))
    row = mod._merge_hysteresis({}, mod.probe_one("ours", deep=True))
    assert row["ok"] is True

    probe_file = tmp_path / "provider_probe.json"
    probe_file.write_text(json.dumps({"ours": row,
                                      "stale": {"ts": 1, "ok": True},
                                      "_meta": {"ts": 1}}))
    rs = _router_state()
    monkeypatch.setattr(rs, "PROBE_HEALTH_PATH", str(probe_file))
    healthy = rs.probe_healthy_names()
    assert "ours" in healthy
    assert "stale" not in healthy          # age window still applies


def test_readmit_re_admits_a_latched_zai_key_and_names_it(monkeypatch, tmp_path, capsys):
    """End-to-end for item 2: latched `ours` + live probe row -> re-admitted."""
    mod = _probe_module()
    monkeypatch.setattr(mod, "ENV", {"ZAI_OUR_KEY": "test-key"})
    monkeypatch.setattr(mod, "_req", lambda *a, **k: (200, 2.0, ""))
    probe_file = tmp_path / "provider_probe.json"
    probe_file.write_text(json.dumps(
        {"ours": mod._merge_hysteresis({}, mod.probe_one("ours", deep=True))}))

    rs = _router_state()
    monkeypatch.setattr(rs, "PROBE_HEALTH_PATH", str(probe_file))
    monkeypatch.setattr(rs, "disabled_flag_path",
                        lambda n: tmp_path / f".key_disabled_{n}")
    rs.zai_key_health.clear()
    rs.zai_key_health["ours"] = {"healthy": False, "retry_after": 10 ** 12,
                                 "consecutive_failures": 3}
    rs.last_key_readmit = 0.0

    n = rs.readmit_probe_healthy_backoff()

    assert n == 1
    assert rs.zai_key_health["ours"]["healthy"] is True
    assert rs.zai_key_health["ours"]["retry_after"] == 0
    assert "ours" in capsys.readouterr().out
