#!/usr/bin/env python3
"""Quota is a PRICE on the z.ai pricing feed, not a hard lock.

Regression for the 2026-10-01 incident: `ours` at 64% weekly was published with
`available:false` (via the 60% `LOCK_THRESHOLDS` gate), which the VPS2 routstr
hook maps to `DISABLE zai-coding`, while the router still dialed the lane and
burned 429s. After the fix the feed stays available through 0..99% with a price
that RISES with usage, and only goes unavailable at true exhaustion / no data.

Run: /home/fleet/.hermes/hermes-agent/venv/bin/python -m pytest \
        tests/test_feed_quota_price.py -q
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ENG / "src"))

# Import the router BEFORE zai_proxy so zai_proxy's `from flat_router import ...`
# resolves to this worktree, not a deployed ~/.hermes/bot copy.
import flat_router  # noqa: E402


def _load_zai_proxy():
    spec = importlib.util.spec_from_file_location("zai_proxy", ENG / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["zai_proxy"] = mod
    spec.loader.exec_module(mod)
    return mod


zp = _load_zai_proxy()
assert Path(zp.__file__).resolve() == (ENG / "zai_proxy.py").resolve(), zp.__file__


def _policy_dir(tmp_path: Path) -> Path:
    pol = json.loads((ROOT / "state" / "fleet" / "allocation_policy.json").read_text())
    (tmp_path / "allocation_policy.json").write_text(json.dumps(pol))
    return tmp_path


def _feed(monkeypatch, tmp_path, used_pct):
    monkeypatch.setenv("HERMES_ALLOCATION_CONFIG_DIR", str(_policy_dir(tmp_path)))
    flat_router._reset_alloc_config_cache()

    wins = [{"name": "weekly", "used_pct": used_pct}]
    monkeypatch.setattr(zp, "quota_cache", {"ours": (wins, time.time())}, raising=False)
    monkeypatch.setattr(zp, "_snapshot_quota",
                        lambda: {"ollama_cloud": {}, "ppq": {"used_pct": 0.0}})
    monkeypatch.setattr(zp, "_snapshot_health", lambda: {"ours": True, "friend": False})
    monkeypatch.setattr(zp, "_get_cached_predictions", lambda k: [])
    monkeypatch.setattr(zp, "_converged_rates", {})
    monkeypatch.setattr(zp, "_rpt_rate", lambda k: 0.0)
    # The advisory lock is STILL "true" — the feed must ignore it below exhaustion.
    monkeypatch.setattr(zp, "is_key_locked",
                        lambda k, w: (k == "ours", "weekly", used_pct, 60))
    return zp._build_kalman_pricing_json()


def test_flat_router_resolves_the_live_quota_cache():
    # Module-identity guard: flat_router._resolve('quota_cache') must return the
    # SAME cache object the proxy handlers mutate. Regression: when the service
    # ran as `__main__`, `import zai_proxy` loaded a second copy with an empty
    # cache, so the quota/price curve silently no-opped (scarcity always 1.0).
    assert sys.modules.get("zai_proxy") is zp
    assert flat_router._resolve("quota_cache") is zp.quota_cache


def test_alias_binds_under_main_entrypoint():
    # Run the REAL systemd entrypoint (`python zai_proxy.py`) with serving
    # disabled: the script asserts sys.modules['zai_proxy'] is __main__ and
    # prints a marker. This is the path the quota price silently no-op'd on.
    import os as _os
    import subprocess
    env = dict(_os.environ, ZAI_PROXY_NO_SERVE="1")
    r = subprocess.run([sys.executable, str(ENG / "zai_proxy.py")],
                       capture_output=True, text=True, env=env,
                       cwd=str(ENG), timeout=180)
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    assert "ZAI_PROXY_ALIAS_OK" in r.stdout, (r.stdout[-2000:], r.stderr[-2000:])


def test_feed_available_at_64pct_with_positive_price(monkeypatch, tmp_path):
    out = _feed(monkeypatch, tmp_path, 64)
    ours = out["providers"]["zai_ours"]
    assert ours["available"] is True
    assert ours["effective_price_usd_per_m"] > 0
    assert out["zai_available"] is True


def test_feed_price_rises_with_usage(monkeypatch, tmp_path):
    lo = _feed(monkeypatch, tmp_path, 62)["providers"]["zai_ours"]["effective_price_usd_per_m"]
    hi = _feed(monkeypatch, tmp_path, 95)["providers"]["zai_ours"]["effective_price_usd_per_m"]
    assert 0 < lo < hi, (lo, hi)


def test_feed_unavailable_at_true_exhaustion(monkeypatch, tmp_path):
    out = _feed(monkeypatch, tmp_path, 100)
    ours = out["providers"]["zai_ours"]
    assert ours["available"] is False
    assert out["zai_available"] is False
    # The published price must stay FINITE / standards-compliant JSON even when
    # the lane is exhausted (never `Infinity`).
    assert math.isfinite(ours["effective_price_usd_per_m"])
    assert "Infinity" not in json.dumps(out)


def test_feed_price_finite_just_below_exhaustion(monkeypatch, tmp_path):
    out = _feed(monkeypatch, tmp_path, 99)
    ours = out["providers"]["zai_ours"]
    assert ours["available"] is True
    assert math.isfinite(ours["effective_price_usd_per_m"])
    assert ours["effective_price_usd_per_m"] > 0
