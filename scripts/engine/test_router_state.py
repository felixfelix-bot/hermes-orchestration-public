#!/usr/bin/env python3
"""Tests for router_state.py — the shared single-source-of-truth routing state.

Regression target (2026-09-15 "all providers exhausted" recurrence):
`zai_proxy.py` ran as __main__ while flat_router reached it via `import
zai_proxy`, creating two module objects with separate state. A 402 on the last
finite lane (chutes) never priced it out, so every request 503'd. These tests
pin the shared-state contract so the split cannot silently return.
"""
import json
import math
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import router_state as rs  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_state():
    rs.provider_health.clear()
    rs.delivery_events.clear()
    rs.zai_key_health.clear()
    rs.key_down_since.clear()
    rs.outage_until.clear()
    rs.outage_factor.clear()
    rs.last_good_provider.clear()
    rs.reset_inflight()
    rs.last_latch_reset = 0.0
    rs.last_key_readmit = 0.0
    yield
    rs.provider_health.clear()
    rs.delivery_events.clear()
    rs.zai_key_health.clear()
    rs.key_down_since.clear()
    rs.outage_until.clear()
    rs.outage_factor.clear()
    rs.last_good_provider.clear()


# ── funding signal ──────────────────────────────────────────────────────────
def test_unfunded_then_funded():
    assert rs.is_provider_funded("chutes") is True
    rs.mark_unfunded("chutes")
    assert rs.is_provider_funded("chutes") is False
    rs.mark_funded("chutes")
    assert rs.is_provider_funded("chutes") is True


def test_mark_unfunded_records_a_delivery_failure():
    rs.mark_unfunded("chutes")
    rate, n = rs.delivery_stats("chutes")
    assert n == 1
    assert rate == pytest.approx(1.0)


# ── decayed delivery health ─────────────────────────────────────────────────
def test_delivery_error_rate_and_window():
    rs.record_delivery("p", True)
    rs.record_delivery("p", False)
    rate, n = rs.delivery_stats("p")
    assert n == 2
    assert 0.0 < rate < 1.0
    # Age everything out of the window -> no samples.
    rs.delivery_events["p"] = [(time.time() - rs.DELIVERY_WINDOW_S - 10, False)]
    assert rs.delivery_stats("p") == (0.0, 0)


def test_reset_delivery_latches_clears_and_rate_limits():
    rs.record_delivery("p", False)
    assert rs.reset_delivery_latches("test") is True
    assert rs.delivery_events == {}
    # Second call within the interval is a no-op.
    rs.record_delivery("p", False)
    assert rs.reset_delivery_latches("test") is False
    assert "p" in rs.delivery_events


# ── fast outage multiplier (D-140++) ────────────────────────────────────────
def test_outage_multiplier_fast_rise_and_decay():
    assert rs.outage_multiplier("lane") == 1.0
    rs.record_delivery("lane", False)
    now = time.time()
    peak = rs.outage_multiplier("lane", now=now)
    assert peak >= 1.5                       # jumps immediately
    mid = rs.outage_multiplier("lane", now=now + rs.OUTAGE_WINDOW_S / 2)
    assert 1.0 < mid < peak                  # decayed
    after = rs.outage_multiplier("lane", now=now + rs.OUTAGE_WINDOW_S + 1)
    assert after == 1.0                      # window elapsed
    rs.record_delivery("lane", False)
    rs.record_delivery("lane", True)         # success clears
    assert rs.outage_multiplier("lane") == 1.0


# ── admission control (D-140++) ─────────────────────────────────────────────
def test_admission_caps_concurrency(monkeypatch):
    monkeypatch.setattr(rs, "MAX_INFLIGHT_PER_LANE", 2)
    monkeypatch.setattr(rs, "MAX_INFLIGHT_TOTAL", 3)
    assert rs.admit("a") is True
    assert rs.admit("a") is True
    assert rs.admit("a") is False            # per-lane cap reached
    assert rs.inflight("a") == 2
    assert rs.admit("b") is True             # total now 3
    assert rs.admit("c") is False            # global cap reached
    rs.release("a")
    assert rs.admit("c") is True             # slot freed
    rs.reset_inflight()
    assert rs.inflight("a") == 0


# ── periodic self-heal (D-140++) ────────────────────────────────────────────
def test_periodic_readmit_heals_key_backoff(monkeypatch, tmp_path):
    probe = tmp_path / "p.json"
    monkeypatch.setattr(rs, "PROBE_HEALTH_PATH", str(probe))
    _write_probe(probe, ["ours"])
    rs.zai_key_health["ours"] = {"healthy": False, "retry_after": time.time() + 999,
                                 "consecutive_failures": 4}
    rs.last_key_readmit = 0.0
    rs.periodic_readmit()
    assert rs.zai_key_health["ours"]["healthy"] is True


# ── manual disable (file flag) ──────────────────────────────────────────────
def test_is_manually_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "disabled_flag_path",
                        lambda n: tmp_path / f".key_disabled_{n}")
    assert rs.is_manually_disabled("routstr") is False
    (tmp_path / ".key_disabled_routstr").write_text("")
    assert rs.is_manually_disabled("routstr") is True


# ── probe-gated funding re-admit (deadlock breaker) ─────────────────────────
def _write_probe(path: Path, healthy: list[str], ts: float | None = None):
    data = {n: {"ts": ts if ts is not None else time.time(), "ok": True}
            for n in healthy}
    path.write_text(json.dumps(data))


def test_readmit_stale_funding_requires_age_and_probe(monkeypatch, tmp_path):
    probe = tmp_path / "provider_probe.json"
    monkeypatch.setattr(rs, "PROBE_HEALTH_PATH", str(probe))
    # Hermeticity (t_ec4ad19d): the live tree legitimately carries
    # .key_disabled_chutes / .key_disabled_deepinfra (operator flags), and an
    # unpinned is_manually_disabled() made this test depend on the operator's
    # current disable set — it failed for exactly that reason.
    monkeypatch.setattr(rs, "disabled_flag_path",
                        lambda n: tmp_path / f".key_disabled_{n}")
    _write_probe(probe, ["good", "chutes"])

    now = time.time()
    rs.provider_health["good"] = {"funded": False, "last_402": now - 1000}
    rs.provider_health["chutes"] = {"funded": False, "last_402": now - 1000}
    rs.provider_health["fresh"] = {"funded": False, "last_402": now}
    # "unprobed" is stale but absent from the probe snapshot -> never re-admitted.
    rs.provider_health["unprobed"] = {"funded": False, "last_402": now - 1000}

    healthy = rs.probe_healthy_names(now=now)
    n = rs.readmit_stale_funding(min_age_s=300, probe_healthy=healthy, now=now)

    assert n == 2
    assert rs.is_provider_funded("good") is True
    assert rs.is_provider_funded("chutes") is True
    assert rs.is_provider_funded("fresh") is False   # too recent
    assert rs.is_provider_funded("unprobed") is False


def test_readmit_stale_funding_respects_manual_disable(monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "disabled_flag_path",
                        lambda n: tmp_path / f".key_disabled_{n}")
    (tmp_path / ".key_disabled_blocked").write_text("")
    now = time.time()
    rs.provider_health["blocked"] = {"funded": False, "last_402": now - 1000}
    n = rs.readmit_stale_funding(min_age_s=1, probe_healthy={"blocked"}, now=now)
    assert n == 0
    assert rs.is_provider_funded("blocked") is False


# ── key backoff re-admit (D-140+) ───────────────────────────────────────────
def test_readmit_probe_healthy_backoff(monkeypatch, tmp_path):
    probe = tmp_path / "provider_probe.json"
    monkeypatch.setattr(rs, "PROBE_HEALTH_PATH", str(probe))
    _write_probe(probe, ["ours"])
    rs.zai_key_health["ours"] = {"healthy": False, "retry_after": time.time() + 999,
                                 "consecutive_failures": 5}
    rs.zai_key_health["friend"] = {"healthy": False, "retry_after": time.time() + 999,
                                   "consecutive_failures": 3}
    n = rs.readmit_probe_healthy_backoff(now=time.time())
    assert n == 1
    assert rs.zai_key_health["ours"]["healthy"] is True
    assert rs.zai_key_health["friend"]["healthy"] is False


def test_readmit_log_names_the_re_admitted_lanes(monkeypatch, tmp_path, capsys):
    """t_ec4ad19d: the every-30s re-admit churn must name WHICH lane came back.

    The bare "(N key(s))" count made the churn unattributable — the operator
    could see that two keys were re-admitted but never that a z.ai lane was,
    which is exactly how the missing z.ai probe row stayed invisible.
    """
    probe = tmp_path / "provider_probe.json"
    monkeypatch.setattr(rs, "PROBE_HEALTH_PATH", str(probe))
    _write_probe(probe, ["ours", "deepseek"])
    for name in ("ours", "deepseek"):
        rs.zai_key_health[name] = {"healthy": False,
                                   "retry_after": time.time() + 999,
                                   "consecutive_failures": 2}
    assert rs.readmit_probe_healthy_backoff(now=time.time()) == 2
    out = capsys.readouterr().out
    assert "re-admitted 2 probe-healthy latched key(s) [D-140+]: deepseek, ours" in out


def test_latched_key_without_probe_row_is_not_re_admitted(monkeypatch, tmp_path):
    """Re-admission is EVIDENCE-based: no fresh probe row, no re-admit."""
    probe = tmp_path / "provider_probe.json"
    monkeypatch.setattr(rs, "PROBE_HEALTH_PATH", str(probe))
    _write_probe(probe, ["ours"])
    rs.zai_key_health["friend"] = {"healthy": False,
                                   "retry_after": time.time() + 999,
                                   "consecutive_failures": 2}
    assert rs.readmit_probe_healthy_backoff(now=time.time()) == 0
    assert rs.zai_key_health["friend"]["healthy"] is False


# ── env-driven upstream timeout (D-140++) ───────────────────────────────────
def test_upstream_timeout_env(monkeypatch):
    import importlib.util as ilu

    if "zai_proxy" in sys.modules:
        zp = sys.modules["zai_proxy"]
    else:
        spec = ilu.spec_from_file_location("zai_proxy", str(HERE / "zai_proxy.py"))
        zp = ilu.module_from_spec(spec)
        sys.modules["zai_proxy"] = zp
        try:
            spec.loader.exec_module(zp)
        except Exception as exc:  # pragma: no cover - env-dependent
            pytest.skip(f"zai_proxy import failed: {exc}")

    monkeypatch.delenv("ROUTER_UPSTREAM_TIMEOUT_S", raising=False)
    assert zp._upstream_timeout() == 60.0
    monkeypatch.setenv("ROUTER_UPSTREAM_TIMEOUT_S", "30")
    assert zp._upstream_timeout() == 30.0
    monkeypatch.setenv("ROUTER_UPSTREAM_TIMEOUT_S", "not-a-number")
    assert zp._upstream_timeout() == 60.0
    monkeypatch.setenv("ROUTER_UPSTREAM_TIMEOUT_S", "1")
    assert zp._upstream_timeout() == 5.0  # floored
def test_zai_proxy_and_flat_router_share_state(monkeypatch, tmp_path):
    """The 402 price signal must reach flat_router's gate in the same process."""
    import importlib.util as ilu

    def _load(name, path):
        if name in sys.modules:
            return sys.modules[name]
        spec = ilu.spec_from_file_location(name, str(path))
        mod = ilu.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    zai_proxy = pytest.importorskip(
        "zai_proxy", reason="zai_proxy import needs the deployed env")
    # Load THIS worktree's modules by path so the test never picks up a stale
    # deployed copy from ~/.hermes/bot.
    zai_proxy = _load("zai_proxy", HERE / "zai_proxy.py")
    flat_router = _load("flat_router", HERE / "flat_router.py")

    # Same dict/function objects, not copies.
    assert zai_proxy._provider_health is rs.provider_health
    assert zai_proxy._zai_key_health is rs.zai_key_health
    assert zai_proxy._mark_unfunded is rs.mark_unfunded
    assert flat_router._router_state is rs

    name = "deepinfra"  # per-token provider -> subject to the funding gate
    # Hermeticity (t_ec4ad19d): the live tree carries .key_disabled_deepinfra,
    # so an unpinned disable lookup gated this provider regardless of funding.
    monkeypatch.setattr(rs, "disabled_flag_path",
                        lambda n: tmp_path / f".key_disabled_{n}")
    monkeypatch.setattr(flat_router, "_is_key_healthy", lambda n: True)
    monkeypatch.setattr(flat_router, "_probe_says_unhealthy", lambda n: False)
    try:
        rs.mark_funded(name)
        assert flat_router._is_provider_healthy(name) is True
        # A 402 written via the zai_proxy alias is immediately priced +inf.
        zai_proxy._mark_unfunded(name)
        assert flat_router._is_provider_funded(name) is False
        assert flat_router._is_provider_healthy(name) is False
        assert math.isinf(flat_router._get_effective_cost(name, "glm-5.2"))
    finally:
        rs.provider_health.pop(name, None)


def test_router_registry_wiring():
    """neuralwatt backs up the V4.1-Flash primary; deepseek direct must NOT
    advertise v4-pro (api.deepseek.com returns HTTP 400 → the 2026-09-16
    400/520 storm)."""
    import importlib.util as ilu
    fr = sys.modules.get("flat_router")
    if fr is None:
        spec = ilu.spec_from_file_location("flat_router", str(HERE / "flat_router.py"))
        fr = ilu.module_from_spec(spec)
        sys.modules["flat_router"] = fr
        try:
            spec.loader.exec_module(fr)
        except Exception as exc:  # pragma: no cover - env-dependent
            pytest.skip(f"flat_router import failed: {exc}")
    assert "deepseek/deepseek-flash" in fr.PROVIDER_MODELS.get("neuralwatt", set())
    assert "deepseek/deepseek-v4-pro" not in fr.PROVIDER_MODELS.get("deepseek", set())
    # 2026-09-27 (pr/ds-v41-consolidation): the legacy flash id is no longer a
    # REGISTRY id on any lane — it is an ALIAS of the V4.1 canonical. Asserting
    # it is still registered would re-open the older-V4 path this change closed.
    assert "deepseek/deepseek-v4-flash" not in fr.PROVIDER_MODELS.get("deepseek", set())
    assert fr.canonicalize_model("deepseek/deepseek-v4-flash") == \
        "deepseek/deepseek-flash"


def test_live_catalog_guard_accepts_native_id(monkeypatch):
    """A catalog that lists the provider-native id must not drop the canonical
    model (neuralwatt lists `deepseek-v4.1-flash` for `deepseek/deepseek-flash`)."""
    import importlib.util as ilu
    fr = sys.modules.get("flat_router")
    if fr is None:
        spec = ilu.spec_from_file_location("flat_router", str(HERE / "flat_router.py"))
        fr = ilu.module_from_spec(spec)
        sys.modules["flat_router"] = fr
        try:
            spec.loader.exec_module(fr)
        except Exception as exc:  # pragma: no cover - env-dependent
            pytest.skip(f"flat_router import failed: {exc}")
    monkeypatch.setattr(fr, "_load_live_catalog", lambda: {
        "neuralwatt": {"catalog_complete": True,
                       "models": ["deepseek-v4.1-flash"], "allowlist_extra": []}})
    monkeypatch.setattr(fr, "_resolve_model_for_provider",
                        lambda p, m: {"deepseek/deepseek-flash": "deepseek-v4.1-flash"}.get(m, m))
    assert fr._passes_live_catalog_guard("neuralwatt", "deepseek/deepseek-flash") is True
    assert fr._passes_live_catalog_guard("neuralwatt", "deepseek/no-such-model") is False
