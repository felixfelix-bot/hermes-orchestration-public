#!/usr/bin/env python3
"""zai_proxy — local reverse proxy for z.ai that auto-rotates API keys.

ContextVM-pattern: a local service that fetches + caches external data (key quotas)
and serves routing decisions transparently. Hermes points base_url here; the proxy
picks the best key per request + retries on 429.

Endpoints:
  POST /* → forwarded to z.ai (with the healthiest key; retries on 429)
  GET  /quota → both keys' cached quotas + which is active
  GET  /health → simple liveness check

Usage logging (separate SQLite DB at ~/.hermes/bot/zai_usage.db, WAL mode):
  api_calls      — one row per request (tokens, model, key, status, duration,
                   cache/ollama/ppq hit flags)
  key_decisions  — one row per key-selection decision (chosen key, reason, both
                   quota percentages, availability flags)
Logging never raises — all write paths are wrapped to swallow errors so a
logging failure can never break a proxied request.
"""
from __future__ import annotations
import hashlib, hmac, json, math, os, re, sqlite3, sys, threading, time, urllib.request, urllib.error
from datetime import datetime, timezone, date as _date
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

# ── Module-identity alias (FIRST executable statement after imports) ─────────
# systemd runs this file as `__main__`. Any `import zai_proxy` (e.g. from
# flat_router._resolve) would otherwise load a SECOND copy with its own empty
# `quota_cache` (plus a duplicate ShadowHook/LiveRouter), making the quota/price
# curve silently no-op (scarcity always 1.0). Bind the canonical names to the
# running module BEFORE importing anything that may transitively import us.
# `setdefault` is a no-op for a normal `import zai_proxy`; it also covers a
# package-style `import scripts.engine.zai_proxy`. Under the script entrypoint
# we then ASSERT the binding, so a future regression fails LOUD instead of
# silently reverting to the no-op.
#
# Guard the lookup: `spec.loader.exec_module()` does NOT register the module in
# `sys.modules`, so a loader that execs this file under an ad-hoc name (e.g.
# `spec_from_file_location("zp", …)`, used by several tests) has no
# `sys.modules[__name__]` entry and indexing it would raise `KeyError`.  When
# there is no canonical module to bind we simply skip the alias — nothing was
# registered, so nothing gets aliased.
_self = sys.modules.get(__name__)
if _self is not None:
    sys.modules.setdefault("zai_proxy", _self)
    sys.modules.setdefault("scripts.engine.zai_proxy", _self)
if __name__ == "__main__":
    # raise (not assert): `python -O` strips asserts, which would silently
    # restore the no-op this guard exists to prevent.
    if sys.modules.get("zai_proxy") is not sys.modules[__name__]:
        raise RuntimeError("zai_proxy module-identity alias failed")

# Shared routing state (single source of truth; see router_state.py). Both the
# __main__ handler and the `import zai_proxy` copy used by flat_router resolve
# to the SAME dicts/functions, so a 402/backoff written by a handler is visible
# to the price gate (and vice-versa).
import router_state as _router_state
# Sibling module (same dir; role 29 installs scripts/engine/*.py): the flat-router
# 503 body. Extracted so the exhaustion-vs-no-lane distinction is unit-testable.
import router_error_body as _router_error_body
try:
    from src.response_cost import attach_cost as _attach_response_cost
except Exception:  # deployed flat layout / safe no-op fallback
    try:
        from response_cost import attach_cost as _attach_response_cost
    except Exception:
        _attach_response_cost = lambda body, cost, source, stream=False: body

# ── Historical-rate loader shadow guard (2026-10-14) ─────────────────────────
# Same PYTHONPATH-shadowing class as the dispatch_gate / ollama_quota_tracker /
# drain_fallback guards below, but with a MODEL-QUALITY consequence instead of
# an inert feature, and verified live on the authority node (node-a):
#
# The MRE path bootstrap just below inserts ~/merchant-routing-engine at
# sys.path[0], so the pre-existing bare
#   `from scripts.feed_historical_costs import load_historical_rates`
# resolved to the MRE copy of that module. The MRE copy is a DIFFERENT
# implementation which (a) has NO attribution-completeness gate — measured
# 2026-10-14: it derived 18 rates over a window where 37.8% of `api_calls` rows
# had `session_id IS NULL`, violating the operator requirement to model
# endpoints on *complete* data; (b) derives from the `daily_spend` table, which
# the 2026-08-21 reform showed is itself computed FROM the same `api_calls`
# estimates (circular); and (c) emits `nan` for a zero-token lane
# (`ollama_cloud`), which the live proxy logged as `$nan/M` and fed into
# PriceKalman — `RuntimeWarning: invalid value encountered in matmul`.
#
# The repo's own gated copy was therefore shadowed and NEVER ran on the router,
# so "the Kalman filters model the endpoints correctly" stayed unmet even after
# attribution was fixed. Register the BOT's own copy under
# `scripts.feed_historical_costs` BEFORE the bootstrap, so the import resolves
# here regardless of sys.path order. Never raises: an absent local copy falls
# through to the previous behaviour (MRE/whatever sys.path yields).
def _register_local_rates_module(module_dir: str):
    """Bind the repo's OWN ``feed_historical_costs`` into sys.modules.

    Layout-robust on purpose: the loader sits at ``<root>/scripts/
    feed_historical_costs.py`` where ``<root>`` is the directory CONTAINING the
    ``scripts`` package. The proxy lives at ``<root>/scripts/engine/zai_proxy.py``
    in the repo but at ``<bot>/zai_proxy.py`` in the deployed bot dir (role 29
    installs it flat, and the loader into ``<bot>/scripts/``), so a fixed
    ``<module_dir>/scripts`` guess silently resolves nothing on one of them.
    Walk up from the proxy's own directory to find it.

    Returns the loaded module, or None when no in-tree copy is found/unloadable.
    Registering the PARENT ``scripts`` namespace first makes the binding
    deterministic: ``from scripts.feed_historical_costs import …`` must not
    depend on which ``scripts`` directory the MRE bootstrap put first.
    """
    import importlib.util as _lu
    import importlib.machinery as _lm
    # Walk UP from the proxy's own dir looking for an ancestor that contains a
    # `scripts/feed_historical_costs.py`. Repo layout: <root>/scripts/engine/ →
    # found at grandparent <root>/scripts/. Bot layout: <bot>/ → found at once.
    _dir = os.path.abspath(str(module_dir))
    target = scripts_dir = None
    for _ in range(4):
        _cand = os.path.join(_dir, "scripts", "feed_historical_costs.py")
        if os.path.exists(_cand):
            target, scripts_dir = _cand, os.path.join(_dir, "scripts")
            break
        _parent = os.path.dirname(_dir)
        if _parent == _dir:
            break
        _dir = _parent
    if target is None:
        return None
    try:
        # Point the `scripts` namespace at OUR scripts dir. A bare `setdefault`
        # is not enough: a preceding import (e.g. the MRE bootstrap, or another
        # guard) may have bound `scripts` to a DIFFERENT directory, and a stale
        # __path__ leaves the namespace resolving the shadowed copy.
        _pkg = sys.modules.get("scripts")
        if _pkg is None or getattr(_pkg, "__path__", None) != [scripts_dir]:
            _ns = _lm.ModuleSpec("scripts", None, is_package=True)
            _pkg = _lu.module_from_spec(_ns)
            _pkg.__path__ = [scripts_dir]
            sys.modules["scripts"] = _pkg
        spec = _lu.spec_from_file_location(
            "scripts.feed_historical_costs", target)
        mod = _lu.module_from_spec(spec)
        sys.modules["scripts.feed_historical_costs"] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception as _e:  # pragma: no cover - defensive
        print(f"[feed_historical_costs] shadow guard failed — {_e}", flush=True)
        return None


_BOT_RATES = _register_local_rates_module(
    os.path.dirname(os.path.abspath(__file__)))
if _BOT_RATES is not None:
    print("[feed_historical_costs] local gated copy registered as "
          "scripts.feed_historical_costs", flush=True)
else:
    print("[feed_historical_costs] no local copy next to the proxy — the "
          "ungated/legacy costs module may be resolved from sys.path", flush=True)


# ── Shadow mode (Phase 2) — price-first optimizer running read-only ──────────
# Import bridge: logs shadow routing decisions alongside live best_key() picks.
# Wrapped so a missing repo or import error NEVER breaks production routing.
_shadow_hook = None
try:
    _MRE_PATH = os.path.expanduser("~/merchant-routing-engine")
    if _MRE_PATH not in sys.path:
        sys.path.insert(0, _MRE_PATH)
    from src.shadow_hook import ShadowHook
    # ── Token audit (Phase 2.5.4) ──────────────────────────────────────
    # Extracted into src/token_audit.py so the billed-vs-actual mismatch
    # check is unit-testable.  Falls back to a local stub below if missing.
    from src.token_audit import audit_token_count as _audit_token_count
    # ── Converged rates (Phase 3.0) ────────────────────────────────────
    # Load converged Kalman base rates from historical daily_spend data at
    # startup instead of using static seed costs.  This gives the shadow
    # optimizer an immediately-converged cost model.  Falls back to seeds
    # (inside the ShadowHook constructor) on any failure.
    _converged_rates: dict[str, float] | None = None
    try:
        from scripts.feed_historical_costs import load_historical_rates
        _converged_rates = load_historical_rates()
        if _converged_rates:
            print(f"[shadow] Converged rates loaded:", flush=True)
            for _p, _r in sorted(_converged_rates.items()):
                print(f"[shadow]   {_p:15s}  ${_r:.6f}/M", flush=True)
    except Exception as _ce:
        print(f"[shadow] converged-rate load failed — using seed costs: {_ce}", flush=True)
        _converged_rates = None
    _shadow_hook = ShadowHook(
        db_path=os.path.expanduser("~/.hermes/bot/zai_usage.db"),
        converged_rates=_converged_rates,
    )
    print(f"[shadow] ShadowHook initialized — logging to zai_usage.db", flush=True)
except Exception as _e:
    print(f"[shadow] DISABLED — {_e}", flush=True)
    _shadow_hook = None
    _converged_rates = None

# ── Dispatch gate (P5.1) ─────────────────────────────────────────────────────
# Pure three-dimension decision fn (hardware → quota-margin → price) extracted
# into src/dispatch_gate.py so it is unit-testable.  Falls back to None on any
# import error — the endpoint then degrades to a coarse candidate check.
_evaluate_dispatch = None
try:
    # PYTHONPATH shadowing guard (same class as t_52763d41 for ollama_quota):
    # the path bootstrap inserts ~/merchant-routing-engine at sys.path[0], so a
    # bare `from src.dispatch_gate import ...` would load the MRE copy and
    # silently diverge from the repo's scripts/engine/src. Load the BOT's own
    # copy by absolute path and register it under `src.dispatch_gate`.
    import importlib.util as _dgiu
    _BOT_DG = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "src", "dispatch_gate.py")
    if os.path.exists(_BOT_DG):
        _dg_spec = _dgiu.spec_from_file_location("src.dispatch_gate", _BOT_DG)
        _dg_mod = _dgiu.module_from_spec(_dg_spec)
        sys.modules["src.dispatch_gate"] = _dg_mod
        _dg_spec.loader.exec_module(_dg_mod)
    from src.dispatch_gate import (
        evaluate_dispatch as _evaluate_dispatch,
        DEFAULT_MODEL_FALLBACKS as _DG_MODEL_FALLBACKS,
        DEFAULT_DISPATCH_BUDGET as _DG_DEFAULT_BUDGET,
        resolve_task_profile as _dg_resolve_profile,
    )
except Exception as _dge:
    print(f"[dispatch_gate] DISABLED — {_dge}", flush=True)
    _evaluate_dispatch = None
    _DG_MODEL_FALLBACKS = ("deepseek/deepseek-flash",)
    _DG_DEFAULT_BUDGET = None
    _dg_resolve_profile = None

try:
    from src.dispatch_decisions import log_dispatch_decision as _log_dispatch_decision
except Exception:  # pragma: no cover
    try:
        from dispatch_decisions import log_dispatch_decision as _log_dispatch_decision
    except Exception:
        _log_dispatch_decision = None


def _load_dispatch_budget() -> dict:
    """Load the versioned dispatch_budget.yaml (deployed by role 59).

    Search order: ``$HERMES_DISPATCH_BUDGET``, ``~/.hermes/bot/dispatch_budget.yaml``,
    ``~/.hermes/state/fleet/dispatch_budget.yaml``. Never raises — an absent or
    broken file returns ``{}`` so the gate falls back to its in-code
    ``DEFAULT_DISPATCH_BUDGET``. The file bounds *spend* only; it can never
    re-introduce a quota veto.
    """
    candidates = []
    env_path = os.environ.get("HERMES_DISPATCH_BUDGET")
    if env_path:
        candidates.append(env_path)
    candidates.append(os.path.expanduser("~/.hermes/bot/dispatch_budget.yaml"))
    candidates.append(os.path.expanduser("~/.hermes/state/fleet/dispatch_budget.yaml"))
    for path in candidates:
        try:
            if not os.path.exists(path):
                continue
            import yaml
            data = yaml.safe_load(Path(path).read_text()) or {}
            if isinstance(data, dict):
                # Accept either a flat {urgent,soon,defer,batch} map or a
                # {"ceiling_per_m": {...}} wrapper.
                if isinstance(data.get("ceiling_per_m"), dict):
                    return data["ceiling_per_m"]
                return data
        except Exception:
            continue
    return {}


_URGENCY_BUCKET = {
    "now": "urgent", "urgent": "urgent", "high": "urgent",
    "soon": "soon", "standard": "soon", "normal": "soon", "medium": "soon",
    "defer": "defer", "low": "defer",
    "batch": "batch", "background": "batch",
}


def _load_dispatch_quality_floor() -> dict:
    """Read the optional quality_floor map from dispatch_budget.yaml."""
    for path in (
        os.environ.get("HERMES_DISPATCH_BUDGET"),
        os.path.expanduser("~/.hermes/bot/dispatch_budget.yaml"),
        os.path.expanduser("~/.hermes/state/fleet/dispatch_budget.yaml"),
    ):
        if not path or not os.path.exists(path):
            continue
        try:
            import yaml
            data = yaml.safe_load(Path(path).read_text()) or {}
            qf = data.get("quality_floor") if isinstance(data, dict) else None
            if isinstance(qf, dict):
                return qf
        except Exception:
            continue
    return {}


# ── WS3: capability-driven dispatch candidates ──────────────────────────────
# The gate's legacy TASK_PROFILES pin one model per task type. This path
# resolves a capability floor from model_benchmarks.yaml, optionally consumes
# the async classification cache (board/task_id), and hands the whole candidate
# set to flat_router.quote_for_models(). The market still picks the cheapest
# deliverable lane; no price/Kalman mechanics change.
_TASK_CLASS_BY_TYPE = {
    "coding": "coding", "review": "code_review", "research": "reasoning",
    "docs": "docs", "mechanical": "mechanical",
}
_DISPATCH_BENCH_CACHE: dict = {"mtime": None, "data": None}
_DISPATCH_TIERS_CACHE: dict = {"mtime": None, "data": None}
try:
    from src.capability_candidates import models_for_task as _models_for_task
except Exception:  # pragma: no cover
    try:
        from capability_candidates import models_for_task as _models_for_task
    except Exception:
        _models_for_task = None
try:
    from src.task_class_cache import lookup_task_class as _lookup_task_class
except Exception:  # pragma: no cover
    try:
        from task_class_cache import lookup_task_class as _lookup_task_class
    except Exception:
        _lookup_task_class = None


def _load_dispatch_benchmarks() -> dict:
    """Load model_benchmarks.yaml from the deployed bot dir (mtime cached)."""
    path = os.path.expanduser("~/.hermes/bot/model_benchmarks.yaml")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    if _DISPATCH_BENCH_CACHE.get("mtime") == mtime:
        return _DISPATCH_BENCH_CACHE.get("data") or {}
    try:
        import yaml
        data = yaml.safe_load(Path(path).read_text()) or {}
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    _DISPATCH_BENCH_CACHE["mtime"] = mtime
    _DISPATCH_BENCH_CACHE["data"] = data
    return data


def _load_dispatch_tiers() -> dict:
    """Load model_tiers.yaml (curated fallback candidates; mtime cached)."""
    path = os.path.expanduser("~/.hermes/bot/model_tiers.yaml")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    if _DISPATCH_TIERS_CACHE.get("mtime") == mtime:
        return _DISPATCH_TIERS_CACHE.get("data") or {}
    try:
        import yaml
        data = yaml.safe_load(Path(path).read_text()) or {}
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    _DISPATCH_TIERS_CACHE["mtime"] = mtime
    _DISPATCH_TIERS_CACHE["data"] = data
    return data

# ── Egress health hint (D-136) ───────────────────────────────────────────────
# When every provider candidate fails, distinguish a network/egress outage
# (slow TLS, no reachable uplink) from providers genuinely being exhausted, so
# the operator gets the right signal instead of a bare 503. Reads the state
# written by scripts/fleet/egress_health.py; never raises.
_EGRESS_STATE_PATH = os.path.expanduser("~/.hermes/bot/egress_health_state.json")
_EGRESS_ALERT_LOG = os.path.expanduser("~/.hermes/bot/egress_degraded.log")
# D-140: append-only record of 402/unfunded events, consumed by
# scripts/fleet/funding_price_watch.py to surface when underfunding is forcing
# the router onto a materially more expensive lane.
_FUNDING_EVENTS = os.path.expanduser("~/.hermes/bot/funding_events.jsonl")


def _egress_health_hint() -> "str | None":
    """Short reason when the last egress probe looks degraded, else None."""
    try:
        with open(_EGRESS_STATE_PATH) as _fh:
            st = json.load(_fh)
    except Exception:
        return None
    if not st.get("chosen"):
        return "no healthy egress uplink (all interfaces failed probe)"
    try:
        fresh = (time.time() - float(st.get("ts", 0))) < 600
    except Exception:
        fresh = False
    for _r in st.get("interfaces", []):
        if _r.get("iface") == st.get("chosen"):
            if _r.get("ok_providers", 0) == 0:
                if _r.get("ip_ok"):
                    return (f"dns degraded on {_r['iface']} "
                            "(ip reachable, hostnames do not resolve)")
                return "chosen uplink reached no providers"
            _ms = _r.get("median_tls_ms")
            if _ms and _ms > 4000:
                return f"chosen uplink {_r['iface']} slow (median TLS {_ms:.0f}ms)"
            break
    if not fresh:
        return "egress probe stale"
    return None


def _record_egress_degraded(model, hint: str) -> None:
    print(f"[flat-router] EGRESS DEGRADED — {hint}", flush=True)
    try:
        with open(_EGRESS_ALERT_LOG, "a") as _fh:
            _fh.write(f"{time.time()}\t{model}\t{hint}\n")
    except Exception:
        pass

# ── Ollama Cloud quota tracker (EUv2-5) ──────────────────────────────────────
# Real quota regime from cumulative token usage in zai_usage.db.
# Falls back to "included" (no penalty) on any failure — never breaks routing.
_ollama_quota_status = None
try:
    # ── PYTHONPATH shadowing guard (t_52763d41) ─────────────────────────
    # The proxy's path bootstrap inserts ~/merchant-routing-engine at
    # sys.path[0] (above), so a bare `from src.ollama_quota_tracker import ...`
    # would resolve to the merchant-routing-engine copy, which LACKS
    # DEFAULT_MONTHLY_LIMIT -> "[ollama_quota] DISABLED". Load the BOT's own
    # copy by absolute path and register it under the `src.ollama_quota_tracker`
    # name so the imports below resolve to the bot's copy regardless of
    # sys.path ordering. Other src.* modules (shadow_hook, pricing_exposure,
    # real_price_tracker) are intentionally left to the existing sys.path
    # resolution — some exist only in the MRE repo.
    import importlib.util as _oqt_ilu
    _BOT_OQT = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "src", "ollama_quota_tracker.py"
    )
    if os.path.exists(_BOT_OQT):
        _oqt_spec = _oqt_ilu.spec_from_file_location(
            "src.ollama_quota_tracker", _BOT_OQT
        )
        _oqt_mod = _oqt_ilu.module_from_spec(_oqt_spec)
        sys.modules["src.ollama_quota_tracker"] = _oqt_mod
        _oqt_spec.loader.exec_module(_oqt_mod)
    from src.ollama_quota_tracker import get_quota_status as _get_quota_status
    from src.ollama_quota_tracker import DEFAULT_SESSION_LIMIT as _OC_SESSION_LIMIT
    from src.ollama_quota_tracker import DEFAULT_MONTHLY_LIMIT as _OC_MONTHLY_LIMIT
    from src.ollama_quota_tracker import _load_limits as _oc_load_limits
except Exception as _oqe:
    print(f"[ollama_quota] DISABLED — {_oqe}", flush=True)
    _get_quota_status = None
    _OC_SESSION_LIMIT = 500_000_000  # fallback default
    _OC_MONTHLY_LIMIT = 3_500_000_000  # fallback default
    _oc_load_limits = None

# ── Codex drain-fallback module (P4, pr/codex-drain-fallback) ─────────────────
# PYTHONPATH shadowing guard (same class as dispatch_gate / ollama_quota): the
# path bootstrap puts ~/merchant-routing-engine (a REGULAR `src` package) ahead
# of the engine's src/ namespace dir, so a bare `from src import drain_fallback`
# loaded the MRE copy and raised ImportError — the P4 Codex drain-fallback was
# silently dead at runtime (observed 2026-10-08, every spatial drain). Register
# the bot's own copy under `src.drain_fallback` so both import sites resolve here.
try:
    import importlib.util as _df_ilu
    _BOT_DF = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "src", "drain_fallback.py")
    if os.path.exists(_BOT_DF):
        _df_spec = _df_ilu.spec_from_file_location("src.drain_fallback", _BOT_DF)
        _df_mod = _df_ilu.module_from_spec(_df_spec)
        sys.modules["src.drain_fallback"] = _df_mod
        _df_spec.loader.exec_module(_df_mod)
        print("[drain_fallback] loaded — Codex drain fallback active", flush=True)
    else:
        print(f"[drain_fallback] not found at {_BOT_DF}", flush=True)
except Exception as _dfle:
    print(f"[drain_fallback] DISABLED — {_dfle}", flush=True)

# ── Cost extraction (RP-2) ───────────────────────────────────────────────────
# Parses the real $ cost from each provider's API response body. Falls back to
# None (no per-call cost extraction) on any import error — the proxy's
# _extract_cost wrapper then zeroes flat-rate providers and estimates ollama.
_extract_cost_module = None
try:
    from src.cost_extraction import extract_cost as _ce_extract_cost
    _extract_cost_module = _ce_extract_cost
except Exception as _cee:
    print(f"[cost_extraction] DISABLED — {_cee}", flush=True)
    _extract_cost_module = None

# ── Real price tracker (RP-4) ────────────────────────────────────────────────
# Replaces ALL hardcoded rate constants with real measured rates from
# real_price_tracker.get_rate_with_fallback(). The tracker resolves:
#   1. Real measured cost_usd data from the DB
#   2. Ollama billing API (for ollama_cloud)
#   3. LAST_RESORT_RATES (clearly-marked estimates)
# Every import failure degrades gracefully to the inline _FALLBACK_RATES below.
_rpt_get_rate = None
try:
    from src.real_price_tracker import get_rate_with_fallback as _rpt_get_rate
    print("[real_price_tracker] loaded — cost estimation uses measured rates", flush=True)
except Exception as _rpte:
    print(f"[real_price_tracker] DISABLED — {_rpte}", flush=True)
    _rpt_get_rate = None

# Kill switch: set OLLAMA_EXTRA_USAGE_ENABLED=false to disable regime-based
# pricing. DEFAULT IS ON (t_c8b7a852): the proxy must never silently go
# quota-blind just because an instance was spawned outside systemd — the
# 2026-09-09 QUOTA_MODEL_DRIFT incident had a watchdog-spawned instance
# (proxy-watchdog.sh nohup, no unit env) serving :9099 with all ollama
# lanes frozen at "included/0%" while a monthly-budget pool was
# server-side 100% exhausted (live probes 429). Explicit =false still
# disables; unset now means ENABLED.
_OLLAMA_EXTRA_USAGE_ENABLED = os.environ.get("OLLAMA_EXTRA_USAGE_ENABLED", "true").lower() in ("1", "true", "yes")

# ── Caller attribution (2026-10-03) ──────────────────────────────────────────
# The productivity-gate session_id column only attributes clients that send the
# X-Hermes-Session header. Traffic that does not (measured 2026-10-03: 5210
# calls/day, ~39% of the day's spend, 94% cache hits, continuous and running
# all night) was fully unattributable — no way to name the emitting process.
#
# When PROXY_CALLER_TAGGING=1 the proxy resolves each request back to its
# OWNING PROCESS (peer port -> socket inode -> /proc/<pid>/fd -> cmdline) and
# persists it to api_calls.caller. OFF by default: enabled per node by the
# version-controlled drop-in systemd/zai-proxy.service.d/caller-tagging.conf
# (role 29-live-router, D-141 config-as-code pattern) so behaviour is never a
# live-only hand edit.
import threading as _threading

PROXY_CALLER_TAGGING = os.environ.get("PROXY_CALLER_TAGGING", "0").lower() in ("1", "true", "yes")
# Optional label for callers that resolve only to a User-Agent (root-owned SSH
# tunnel peers, e.g. node-b's cw-router-tunnel). When set, such rows are tagged
# `tunnel:<label>` instead of a generic `ua:` bucket. Config-as-code via a
# systemd drop-in; unset leaves behaviour unchanged.
PROXY_TUNNEL_LABEL = os.environ.get("PROXY_TUNNEL_LABEL", "").strip()
_PROXY_CALLER_MAXLEN = int(os.environ.get("PROXY_CALLER_MAXLEN", "120") or 120)
_REQ_CTX = _threading.local()

# Cache the quota status to avoid DB queries on every snapshot call.
# Updated by _snapshot_quota() at most every _OLLAMA_QUOTA_CACHE_TTL seconds.
# Per-key caches so each Ollama Cloud subscription has independent tracking.
_ollama_quota_cache: dict[str, dict] = {}
_ollama_quota_cache_ts: dict[str, float] = {}
_OLLAMA_QUOTA_CACHE_TTL = 30.0  # seconds

# OpenCode Go allowance cache — parsed from response body's cost.allowance_remaining_usd.
# Go is a $10/mo flat-rate subscription with an allowance that depletes; once it
# hits $0, requests switch to pay-per-use. Tracking it lets the flat router apply
# per-model pressure (models burning more of the allowance get penalized).
_opencode_go_allowance: dict = {"remaining_usd": None, "ts": 0.0}
_OPENCODE_GO_INITIAL_ALLOWANCE = 10.0  # $10/mo

# Per-(provider, model) burn share cache. Updated from api_calls table by
# _compute_model_burn_share(). Used by the flat router's effective price
# formula to push high-burn models off scarce providers.
_model_burn_cache: dict[str, dict[str, float]] = {}  # provider → {model → share}
_model_burn_cache_ts: float = 0.0
_MODEL_BURN_CACHE_TTL = 60.0  # seconds

# Key-state transition tracking for sustained-down alerts.
# _key_down_since[name] = timestamp when the key first went unhealthy.
# _key_alerted[name] = True after the 15-min CRITICAL alert fires (once per down period).
_key_down_since: dict[str, float] = _router_state.key_down_since
_key_alerted: dict[str, bool] = {}
_KEY_SUSTAINED_DOWN_THRESHOLD = 900.0  # 15 minutes

# Written only by the background collector; request paths never fetch usage.
_ollama_observations: dict[str, dict] = {}


def _get_ollama_quota_status(key_name: str = "ollama_cloud") -> dict:
    """Local estimates plus independently timestamped server observations.

    Never performs network I/O. Server fractions are separate from local token
    estimates: a provider percentage cannot imply a local token count.
    """
    now = time.time()
    cached = _ollama_quota_cache.get(key_name)
    if cached is not None and now - _ollama_quota_cache_ts.get(key_name, 0) < _OLLAMA_QUOTA_CACHE_TTL:
        status = dict(cached)
    else:
        try:
            if _get_quota_status is None or not _OLLAMA_EXTRA_USAGE_ENABLED:
                raise RuntimeError("tracker unavailable")
            status = dict(_get_quota_status(str(USAGE_DB), key_name=key_name))
            status["status"] = "estimated"
            status["local_error"] = None
        except Exception as exc:
            status = {"regime": "unknown", "status": "unknown",
                      "local_error": type(exc).__name__}
            for window in ("session", "weekly", "monthly"):
                status[window + "_used_pct"] = None
                status[window + "_tokens"] = None
        _ollama_quota_cache[key_name] = dict(status)
        _ollama_quota_cache_ts[key_name] = now
    observation = _ollama_observations.get(key_name, {})
    observed_at = observation.get("observed_at")
    server_status = observation.get("status", "unknown")
    if server_status == "fresh" and (observed_at is None or now - observed_at >= 30):
        server_status = "stale" if observation.get("data") else "unknown"
    status.update(server_status=server_status, observed_at=observed_at,
                  attempted_at=observation.get("attempted_at"),
                  server_error=observation.get("error"),
                  next_attempt_at=observation.get("next_attempt_at"),
                  probe_ts=observed_at, probe_exhausted=False,
                  server_used_pct=None, server_windows={})
    limits = (observation.get("data") or {}).get("limits", {})
    for window in ("session", "weekly", "monthly"):
        if window in limits:
            status["server_windows"][window] = dict(limits[window])
    try:
        from src.ollama_lanes import (filter_server_windows, lane_status_fields)
    except Exception:
        try:
            from ollama_lanes import (filter_server_windows, lane_status_fields)
        except Exception:
            filter_server_windows = None
            lane_status_fields = None
    if lane_status_fields is not None:
        _oc_key = {"ollama_cloud": OLLAMA_CLOUD_KEY,
                   "ollama_cloud_2": OLLAMA_CLOUD_KEY_2,
                   "ollama_cloud_4": OLLAMA_CLOUD_KEY_4}.get(key_name, "")
        status.update(lane_status_fields(key_name, _oc_key))
        status["server_windows"] = filter_server_windows(
            key_name, status.get("server_windows") or {})
        if status.get("monthly_budget") is False:
            status["monthly_used_pct"] = None
            status["monthly_is_quota"] = False
    # A fresh provider observation can clear provider exhaustion, but it never
    # clears the independent local allocation cap computed from our ledger.
    operator_capped = bool(status.get("operator_capped"))
    fractions = [w["usage"] for w in status["server_windows"].values()]
    if fractions:
        status["server_used_pct"] = max(fractions) * 100.0
        status["probe_exhausted"] = max(fractions) >= 1.0
        if server_status == "fresh":
            status["regime"] = ("exhausted" if max(fractions) >= 1 else
                                "extra" if max(fractions) >= .9 else "included")
        elif status["probe_exhausted"]:
            # Keep known exhaustion conservative until fresh evidence of reset.
            status["regime"] = "exhausted"
    if operator_capped:
        status["regime"] = "operator_capped"
        status["operator_capped"] = True
    return status

def _probe_hardware(hardware_req: str) -> dict:
    """Probe physical hardware state for the dispatch gate (Dimension 1).

    Only runs when ``hardware_req != "none"``.  Fault-tolerant: missing files,
    failed udevadm/ssh calls, and parse errors all degrade to safe defaults
    (absent / unknown / unreachable).  Sources per IMPL-SPEC v2:
      - board presence: ``ls /dev/ttyACM*``
      - board identity: ``udevadm`` serial of the first ttyACM device
      - lock status: ``~/.hermes/peripheral_locks/board-lock-monitor.json``
      - DQ05 reachability: ``ssh -o ConnectTimeout=3 node-b true``
    """
    import glob as _glob, subprocess as _sp
    if hardware_req == "none":
        return {"required": "none"}
    state: dict = {}
    if hardware_req in ("board", "dual_board"):
        acm: list = []
        try:
            acm = sorted(_glob.glob("/dev/ttyACM*"))
            state["board_present"] = len(acm) > 0
            state["board_count"] = len(acm)
        except Exception:
            state["board_present"] = False
            state["board_count"] = 0
        # Board identity (udevadm serial of first device).
        try:
            if acm:
                out = _sp.run(
                    ["udevadm", "info", "-q", "property", "-n", acm[0]],
                    capture_output=True, text=True, timeout=3,
                ).stdout
                for _line in out.splitlines():
                    if _line.startswith("ID_SERIAL_SHORT="):
                        state["board_id"] = _line.split("=", 1)[1]
                        break
        except Exception:
            pass
        # Lock status from the board-lock monitor JSON.
        try:
            import json as _json
            _lp = os.path.expanduser(
                "~/.hermes/peripheral_locks/board-lock-monitor.json")
            with open(_lp) as _f:
                _lmon = _json.load(_f) or {}
            _locks = _lmon.get("locks", []) or []
            _board_locks = [l for l in _locks
                            if str(l.get("resource", "")).startswith("board")]
            _free = [l for l in _board_locks if l.get("status") == "free"]
            _held = [l for l in _board_locks if l.get("status") == "locked"]
            state["lock_status"] = (
                "free" if _free else ("held" if _held else "unknown"))
            state["queue_depth"] = len(_held)
            state["estimated_wait_minutes"] = sum(
                int(l.get("age_minutes", 0) or 0) for l in _held)
        except Exception:
            state.setdefault("lock_status", "unknown")
    elif hardware_req == "node-b":
        # Lightweight reachability probe — 3s connect timeout, no shell.
        try:
            _r = _sp.run(
                ["ssh", "-o", "ConnectTimeout=3", "-o", "BatchMode=yes",
                 "node-b", "true"],
                capture_output=True, timeout=6)
            state["node-b_reachable"] = (_r.returncode == 0)
        except Exception:
            state["node-b_reachable"] = False
    return state

# ── Token-audit fallback (Phase 2.5.4) ──────────────────────────────────────
# If the src import above failed, define a never-raising stub so the request
# path's audit call is still safe.  Real logic lives in src/token_audit.py.
#
# IMPORTANT (false-positive fix): `billed_tokens` MUST be the provider's
# completion_tokens — NOT total_tokens.  The estimate is derived from
# len(response_buffer)//4, and the response buffer contains ONLY the completion
# text (the prompt is never echoed back).  Passing total_tokens (prompt +
# completion) makes the billed count always much larger than the completion-only
# estimate, which guarantees a spurious >20% mismatch on any request with a
# non-trivial prompt.
if "_audit_token_count" not in globals():

    def _audit_token_count(billed_tokens, response_buffer, threshold=0.20):
        try:
            _buf = response_buffer if response_buffer is not None else b""
            _actual = len(_buf) // 4
            _billed = int(billed_tokens or 0)
            if _billed <= 0 or _actual <= 0:
                return (_actual, False, 0.0)
            _rate = abs(_billed - _actual) / max(_billed, 1)
            return (_actual, _rate > threshold, _rate)
        except Exception:
            return (0, False, 0.0)

# ── LiveRouter (Phase 1.2) — Kalman-driven failover selection ───────────────
# LiveRouter wraps the RoutingOptimizer for LIVE failover routing.  It is
# ONLY called when BOTH z.ai keys are exhausted (best_key() Phase 4 sets
# chosen = None).  Normal ours/friend routing is completely unaffected.
#
# Kill switch: touch ~/.hermes/bot/.enable_live_routing to enable.
#             rm    ~/.hermes/bot/.enable_live_routing to disable.
# No restart needed — the flag is checked on every failover call.
#
# Safety: every LiveRouter call is wrapped in try/except.  If LiveRouter
# fails (import error, exception, no provider found), best_key() returns
# None and the existing hardcoded ollama → ppq → openrouter chain runs.
_LIVE_ROUTER = None
_LIVE_ROUTING_FLAG = os.path.expanduser("~/.hermes/bot/.enable_live_routing")
try:
    from src.live_router import LiveRouter as _LiveRouterCls
    _LIVE_ROUTER = _LiveRouterCls.get_instance(
        db_path=os.path.expanduser("~/.hermes/bot/zai_usage.db"),
        converged_rates=_converged_rates,
    )
    print(f"[live] LiveRouter initialized — failover selection ready "
          f"(kill switch: {_LIVE_ROUTING_FLAG})", flush=True)
except Exception as _le:
    print(f"[live] LiveRouter DISABLED — {_le}", flush=True)
    _LIVE_ROUTER = None

# ── PPQ credit-balance bridge (P3-PPQ) ───────────────────────────────────────
# quota_state['ppq'] used to be hardcoded {'used_pct': 0.0} — PPQ credit
# depletion never reached the pricing engine. This imports the bridge fn from
# the merged collector (src.balance_collectors.ppq_quota_entry), which reads
# the newest 'ppq' row from provider_balances in api_burn.db (written by
# the every-5min balance_collectors --provider ppq cron). _snapshot_quota()
# calls _ppq_quota_snapshot() instead of the old hardcoded dict. Revert-safe:
# any failure → the old optimistic {'used_pct': 0.0} so routing never breaks.
_ppq_quota_entry_fn = None
try:
    from src.balance_collectors import ppq_quota_entry as _ppq_quota_entry_fn
    print("[ppq] balance bridge loaded — quota_state['ppq'] reads real credit balance",
          flush=True)
except Exception as _pqe:
    print(f"[ppq] balance bridge DISABLED — {_pqe}", flush=True)
    _ppq_quota_entry_fn = None

# ── OpenRouter credit-balance bridge (T1T3) ──────────────────────────────────
# quota_state['openrouter'] was hardcoded {used_pct:0.0, remaining:inf} — credit
# depletion never reached the pricing engine. Mirrors the PPQ bridge above:
# imports openrouter_quota_entry from the merged balance_collectors module
# (reads newest 'openrouter' row from provider_balances, written by the
# every-5min balance_collectors --provider openrouter cron). Revert-safe: any
# failure → old optimistic {used_pct:0.0, remaining:inf} so routing never
# breaks. REVERT: delete this block + restore the one-line hardcode
# `snap["openrouter"] = {"used_pct": 0.0, "remaining": float("inf")}`
# in _snapshot_quota().
_openrouter_quota_entry_fn = None
try:
    from src.balance_collectors import openrouter_quota_entry as _openrouter_quota_entry_fn
    print("[openrouter] balance bridge loaded — quota_state['openrouter'] reads real credit balance",
          flush=True)
except Exception as _oqe:
    print(f"[openrouter] balance bridge DISABLED — {_oqe}", flush=True)
    _openrouter_quota_entry_fn = None

# ── Telnyx self-tracking balance bridge (TELNYX-3.2) ───────────────────────────
# quota_state['telnyx'] was hardcoded {used_pct:0.0, remaining:inf} — balance
# depletion never reached the pricing engine. Mirrors the PPQ/OpenRouter
# bridges above: imports telnyx_quota_entry from the merged balance_collectors
# module (reads newest 'telnyx' row from provider_balances, written by the
# every-5min balance_collectors --provider telnyx cron). Revert-safe: any
# failure → old optimistic {used_pct:0.0, remaining:inf} so routing never
# breaks. REVERT: delete this block + restore the one-line hardcode
# `snap["telnyx"] = {"used_pct": 0.0, "remaining": float("inf")}`
# in _snapshot_quota().
_telnyx_quota_entry_fn = None
try:
    from src.balance_collectors import telnyx_quota_entry as _telnyx_quota_entry_fn
    print("[telnyx] balance bridge loaded — quota_state['telnyx'] reads real balance",
          flush=True)
except Exception as _tqe:
    print(f"[telnyx] balance bridge DISABLED — {_tqe}", flush=True)
    _telnyx_quota_entry_fn = None

_routstr_quota_entry_fn = None
try:
    from src.balance_collectors import routstr_quota_entry as _routstr_quota_entry_fn
    print("[routstr] balance bridge loaded — quota_state['routstr'] reads real sats balance",
          flush=True)
except Exception as _rqe:
    print(f"[routstr] balance bridge DISABLED — {_rqe}", flush=True)
    _routstr_quota_entry_fn = None

# ── NeuralWatt credit-balance bridge (NW-API) ───────────────────────────────
# quota_state['neuralwatt'] was hardcoded {used_pct:0.0, remaining:inf} —
# spend tracking was invisible to the pricing engine. The $258-in-one-day
# incident burned ~3,300 glm-5.2 calls through neuralwatt with no guardrail
# in place because the proxy literally saw "infinity remaining".
#
# 2026-08-23: Felix found NeuralWatt's REAL billing API:
#   * GET /v1/quota           → balance, subscription, kWh allowance
#   * GET /v1/usage/summary   → daily cost time_series (period → today → total)
#
# NeuralWatt uses ENERGY-based pricing (kWh, not per-token). The Pro plan
# ($100/mo) includes 13.33 kWh/month. 94% of prompt tokens are cached at a
# 5× discount, so our per-token cost estimate OVERCOUNTS by ~5.7×. The bridge
# imports `neuralwatt_quota_entry` from src.balance_collectors — which calls
# /v1/quota for real kWh remaining and /v1/usage/summary for today's real USD
# spend — and a `get_neuralwatt_cost_correction_factor()` helper used by
# `_estimate_cost_usd()` to scale our over-estimated per-token cost down to
# the real spend ratio.
#
# The NEURALWATT_DAILY_CAP hard block was REMOVED 2026-09-08 (operator
# override): neuralwatt stays healthy/price-eligible regardless of daily
# spend. The market (Kalman + scarcity) makes it un-competitive via price
# when it should be, never by hard-disabling the key for the day. The
# cost-escalation cron still reports NW spend (alert kept, hard block
# dropped). Revert-safe: any failure → the old optimistic
# {used_pct:0.0, remaining:inf} so routing never breaks.
# REVERT: delete this block + restore the one-line hardcode
# `snap["neuralwatt"] = {"used_pct": 0.0, "remaining": float("inf")}` in
# _snapshot_quota(), and `h["neuralwatt"] = True` in _snapshot_health().
_neuralwatt_quota_entry_fn = None
try:
    from src.balance_collectors import neuralwatt_quota_entry as _neuralwatt_quota_entry_fn
    print("[neuralwatt] balance bridge loaded — quota_state['neuralwatt'] reads real /v1/quota API",
          flush=True)
except Exception as _nwe:
    print(f"[neuralwatt] balance bridge DISABLED — {_nwe}", flush=True)
    _neuralwatt_quota_entry_fn = None

# Cost-correction factor (cached) — applied in _estimate_cost_usd() so the
# per-token cost estimate is brought in-line with the real NeuralWatt bill.
# Computed as real_api_total / db_sum_cost_usd, refreshed every 10 minutes.
_neuralwatt_cost_correction_fn = None
try:
    from src.balance_collectors import (
        get_neuralwatt_cost_correction_factor as _neuralwatt_cost_correction_fn,
    )
    print("[neuralwatt] cost-correction bridge loaded — _estimate_cost_usd will scale to real API spend",
          flush=True)
except Exception as _nce:
    print(f"[neuralwatt] cost-correction bridge DISABLED — {_nce}", flush=True)
    _neuralwatt_cost_correction_fn = None

# ── Pressure FSM bridge (S2b two-layer pressure routing, t_4dfaf0d5) ────────
# Layer-2 request-time half of DESIGN-two-layer-pressure-routing.md:
# GREEN/AMBER/RED band FSM over friend-key quota + Kalman exhaust
# predictions. SHADOW MODE ONLY — computes and logs the decision it
# WOULD make (pressure_decisions table); never reroutes a live request.
# Kill switches: touch ~/.hermes/bot/.pressure_routing_disabled OR set
# pressure_policy.json {"mode":"off"}. Revert-safe: None → all hooks
# no-op. Enforce mode is a later stage (S2c+) and behaves as shadow here.
_pressure_tracker = None
try:
    from pressure_fsm import PressureTracker as _PressureTrackerCls
    _pressure_tracker = _PressureTrackerCls()
    print(f"[pressure] FSM bridge loaded — shadow mode "
          f"(state: {_pressure_tracker.mode()}, kill switch: "
          f"{_pressure_tracker.flag_path})", flush=True)
except Exception as _pre:
    print(f"[pressure] FSM bridge DISABLED — {_pre}", flush=True)
    _pressure_tracker = None


def _pressure_shadow(model: str | None, session_id: str | None,
                     ollama_regime: str | None = None) -> object | None:
    """Shadow-only pressure decision (t_4dfaf0d5). NEVER raises.

    Reads the Ollama regime from the live quota status when the caller
    doesn't supply one, and forwards the proxy's current friend-key lock
    verdict (LOCK_THRESHOLDS) so decisions never overstate capacity
    (cold review pass 1). Returns a pressure_fsm.Decision or None
    (tracker missing / kill switch active / any internal error).
    """
    if _pressure_tracker is None or not model:
        return None
    try:
        regime = ollama_regime
        if regime is None:
            regime = _get_ollama_quota_status().get("regime")
        friend_locked = False
        try:
            windows = quota_cache.get("friend", ([], 0.0))[0]
            friend_locked = bool(is_key_locked("friend", windows)[0])
        except Exception:
            pass  # no cache yet / helper missing -> unlocked default
        return _pressure_tracker.shadow_decision(
            model, session_id=session_id, ollama_regime=regime,
            friend_locked=friend_locked)
    except Exception:
        return None  # shadow hooks must never break request handling


# ── Benchmark-tier resolution hooks (plans/benchmark-tier-…-2026-09-06) ─────
# Thin module-level wrappers so (a) the request handler stays linear and
# (b) tests can patch these exactly like _pressure_shadow (see
# TestPhase0Hardening) instead of flat_router internals.
def _tier_alias_resolve(model: str, session_id: str | None) -> tuple[str, str]:
    """Resolve a tier/* alias to a concrete model (flat_router contract:
    stickiness/hysteresis/kill-switch/fallback). NEVER raises; on any
    failure the alias is returned unchanged (fails exactly like an
    unknown concrete model would downstream)."""
    try:
        from flat_router import resolve_tier
        return resolve_tier(model, session_id) or (model, "no_result")
    except Exception:
        return model, "resolver_error"


# ── Fleet auto triage hooks (tier/auto) ─────────────────────────────────────
# The triage core lives in src/auto_triage.py (deployed by role 29) and calls
# the same classify_task -> choose_tier -> quality_bands/kev_backends pipeline
# Hermes uses. Thin wrappers here keep the request handler linear and let tests
# patch these exactly like _tier_alias_resolve / _pressure_shadow.
_AUTO_TIER_ALIAS = "tier/auto"
_AUTO_TIER_PROFILES = {
    "tier/auto": "tier/auto",
    "tier/auto-1m": "tier/auto-1m",
}


def _auto_tier_profile(model) -> str | None:
    try:
        if not isinstance(model, str):
            return None
        return _AUTO_TIER_PROFILES.get(model.strip().lower())
    except Exception:
        return None


def _is_auto_tier_model(model) -> bool:
    return _auto_tier_profile(model) is not None


def _auto_extract_context(body, headers) -> dict:
    try:
        from auto_triage import extract_context
        return extract_context(body, headers) or {}
    except Exception:
        return {}


def _auto_triage_request(body, headers, profile: str | None = None) -> dict:
    try:
        from auto_triage import triage_request
        return triage_request(body=body, headers=headers,
                              context_profile=profile or _AUTO_TIER_ALIAS,
                              priority=2, allow_llm=True, timeout_s=1.5) or {}
    except Exception:
        return {
            "ok": False,
            "fallback": True,
            "killswitch": False,
            "tier": "tier/fleet-3",
            "chosen_model": None,
            "decision_source": "fallback",
            "fallback_reason": "auto_triage_module_error",
            "context_profile": profile or _AUTO_TIER_ALIAS,
        }


def _apply_auto_triage_decision(body: bytes, decision: dict,
                                context_profile: str | None = None):
    """Apply a tier/auto decision to the request body.

    Returns ``(body, model_or_fallback_tier, tier_alias_or_None, decision)``.
    On success the concrete chosen model replaces only ``body["model"]``
    (messages/tools/stream flags untouched) and the selected tier alias is
    armed for the existing model-level fallback lanes. On kill switch or any
    failure the request falls back to the normal tier/fleet-3 path.
    """
    if not isinstance(decision, dict):
        decision = {
            "ok": False, "fallback": True,
            "tier": "tier/fleet-3", "chosen_model": None,
            "decision_source": "fallback",
            "fallback_reason": "auto_triage_module_error",
        }
    chosen = str(decision.get("chosen_model") or "")
    if decision.get("ok") and chosen and not chosen.startswith("tier/"):
        try:
            obj = json.loads(body)
            if not isinstance(obj, dict):
                raise ValueError("request body is not a JSON object")
            obj["model"] = chosen
            new_body = json.dumps(obj).encode()
            tier_alias = str(decision.get("tier") or "tier/fleet-3")
            return new_body, chosen, tier_alias, decision
        except Exception:
            decision = {**decision, "ok": False, "fallback": True,
                        "fallback_reason": "auto_body_rewrite_error",
                        "tier": "tier/fleet-3"}
    elif decision.get("ok"):
        decision = {
            **decision, "ok": False, "fallback": True,
            "fallback_reason": (decision.get("fallback_reason")
                                or "auto_non_concrete_choice"),
            "tier": "tier/fleet-3",
        }
    return body, "tier/fleet-3", None, decision


def _auto_profile_error_payload(decision, profile: str) -> dict:
    d = decision or {}
    return {
        "error": "no eligible 1M-context model for this task",
        "profile": profile,
        "fallback_reason": d.get("fallback_reason"),
        "capacity_exhausted": True,
        "no_candidate_1m": True,
    }


def _auto_triage_headers(decision, served_model=None) -> list[tuple[str, str]]:
    try:
        from auto_triage import decision_headers
        return decision_headers(decision, served_model=served_model)
    except Exception:
        return []


def _log_auto_triage(decision) -> None:
    try:
        from auto_triage import log_auto_triage
        log_auto_triage(decision)
    except Exception:
        pass


def _tier_resolution_shadow(model: str | None,
                            session_id: str | None) -> None:
    """Shadow-evaluate every tier (rate-limited) and log the would-be
    resolution. Read-only with respect to routing. NEVER raises."""
    if not model:
        return
    try:
        from flat_router import shadow_tier_evaluate
        shadow_tier_evaluate(model, session_id)
    except Exception:
        pass  # shadow hooks must never break request handling

# ── ProfitTracker (consumer-mode savings ledger, MRE Phase 2.3) ─────────────
# Records every external-failover routing decision + savings vs the next-best
# alternative into the routing_profit table. Fire-and-forget daemon writer;
# revert-safe (None → calls are skipped).
_PROFIT_TRACKER = None
try:
    from src.profit_tracker import ProfitTracker as _ProfitTrackerCls
    _PROFIT_TRACKER = _ProfitTrackerCls()
    print("[profit] ProfitTracker loaded — routing_profit savings ledger active",
          flush=True)
except Exception as _pte:
    print(f"[profit] ProfitTracker DISABLED — {_pte}", flush=True)
    _PROFIT_TRACKER = None

# ── config ──────────────────────────────────────────────────────────────────
def _load_keys():
    """Load keys from the manager .env (gitignored, never in repo)."""
    keys = {}
    for ep in [Path.home()/".hermes/profiles/manager/.env", Path.home()/".hermes/.env",
               Path.home()/".hermes/bot/.env"]:
        if ep.exists():
            for line in ep.read_text(errors="ignore").splitlines():
                line = line.strip()
                # Phase M: the z.ai "friend" lane was deleted 2026-09-26 (key
                # deactivated). Do NOT load ZAI_API_KEY as a key — with no
                # "friend" in KEYS every downstream friend reference is inert.
                if line.startswith("ZAI_OUR_KEY=") and "ours" not in keys:
                    keys["ours"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
    return keys

KEYS = _load_keys()
# Per-window lock thresholds: a key is "locked" when ANY window's used_pct
# meets/exceeds its threshold for that key name.  Burst protection on the short
# window, quota preservation on the weekly window for the friend key.
LOCK_THRESHOLDS = {
    "5-hour":  {"ours": 90, "friend": 80},   # burst protection; switch off friend earlier (80%)
    "weekly":  {"ours": 60, "friend": 80},   # INFO ONLY since 2026-10-01 (see below)
    "monthly": {"ours": 95, "friend": 95},   # tools limit (high — rarely hit)
}
# Quota is a PRICE, not a lock (docs/PLAN-quota-as-price-signal.md): these
# thresholds now only populate the advisory `locked*` fields on /quota and
# /kalman-pricing. They never set `available=False` and never disable the
# sell-side lane below true exhaustion. `is_key_locked()` is kept for
# observability + the legacy rollback best_key() path.
# Strictly-positive floor for the published z.ai price so the routstr hook
# (kalman_fee = price / base; 0/None => DISABLE) sees a usable quote.
_ZAI_FEED_FLOOR = 0.001  # $/M
# Cap for the published scarcity price: the feed must stay FINITE and emit
# standards-compliant JSON (never `Infinity`) at true exhaustion; the lane is
# marked available=False instead. The router keeps its own +inf for routing.
_ZAI_SCARCITY_CAP = 1000000.0

# Cost-aware routing tie-breaker. Cheapest key wins when both are unlocked
# AND healthy. NOTE: cost is a TIE-BREAKER only — Kalman exhaustion prediction
# and per-window lock thresholds remain the primary signals in best_key().
#
#   ours          1.0   — base rate (z.ai subscription); CHEAPEST when healthy.
#                         Subscription may be cancelled → mark dead with:
#                         touch ~/.hermes/bot/.key_disabled_ours
#   friend        1.21  — z.ai courtesy key (21% premium over base rate).
#   ollama_cloud  1.0   — flat-rate cloud ($100/mo, rate from real_price_tracker). Preferred
#                         during z.ai peak hours (UTC 6-10) or when z.ai is dead.
#   ppq           — pay-per-token; most expensive, last-resort failover only.
_KEY_COST_MULTIPLIER = {"ours": 1.0, "friend": 1.21, "ollama_cloud": 1.0, "ollama_cloud_2": 1.0, "ollama_cloud_4": 1.0, "opencode_go": 1.0, "neuralwatt": 1.0}
UPSTREAM   = "https://api.z.ai/api/coding/paas/v4"
QUOTA_URL  = "https://api.z.ai/api/monitor/usage/quota/limit"
CACHE_TTL  = 300                                # 5 min
PORT       = int(os.environ.get("PORT", "9099"))
# ADR-014: bind host is configurable so the shared router can listen on the
# NetBird mesh interface (firewall keeps it mesh-only). Default stays loopback.
BIND_HOST  = os.environ.get("ZAI_PROXY_HOST", "127.0.0.1")
STATE_FILE = Path.home() / ".hermes" / "bot" / "zai_proxy_state.json"

# ── Inbound bearer auth for NON-looback callers (audit 2026-12-04, C2) ───────
#
# WHY THIS IS HERE AND NOT IN A FRONTING PROXY
# --------------------------------------------
# Router sharing over the FIPS mesh is intentional (roles/16-router-mesh,
# 17-root-active): the leader exposes the proxy on its fips0 address with
# `socat TCP6-LISTEN:<fips0>:9099 … TCP:127.0.0.1:9099`, and followers relay
# 127.0.0.1:9099 to it. Two consequences drive the design:
#
#  1. socat is a raw byte relay — it cannot add a header. If the check lived in
#     something the follower had to configure, the intended mesh path would break
#     on the next converge. So the token is verified HERE, at the real HTTP layer,
#     and the follower's relay (router_mesh_relay.py --mode inject) adds it.
#  2. The loopback contract is what the mesh relay depends on. Loopback is
#     therefore EXEMPT — no token needed, exactly as safe as the old local-only
#     proxy, and it is what keeps the leader's own gateway/worker traffic working
#     unchanged.
#
# WHAT THIS DOES AND DOES NOT BUY
# ------------------------------
# The nft source-scoping (role 17) bounds WHICH mesh hosts may open the port. It
# is not authentication: a compromised peer sources its own tunnel address. This
# check is the authentication half — a peer must also hold the fleet router token.
# Both are needed; neither alone closes C2.
#
# FAIL CLOSED: no token configured while serving a non-loopback caller ⇒ the
# caller is refused (503, not 401 — "unconfigured" is an operator error, not a
# bad credential). That way a lost secret breaks the mesh forward loudly instead
# of silently restoring the unauthenticated endpoint.
_ROUTE_AUTH_ENV = os.environ.get("ZAI_ROUTER_TOKEN_ENV", "DISPATCH_GATE_PROXY_TOKEN")
# Delivered as a 0600 file by the Ansible role (state/fleet/router.json:
# auth.token_ref = openbao:secret/fleet/router-token). The env var is the
# OpenBao/systemd path; the file is the fallback (and the path follower relays
# read). Neither ever appears in argv or logs.
_ROUTE_AUTH_FILE = os.environ.get(
    "ZAI_ROUTER_TOKEN_FILE",
    str(Path.home() / ".hermes" / "bot" / "router_token"))


def _route_auth_exempt_peer(peer: str | None) -> bool:
    """True when the caller is on the loopback interface.

    Covers the v4-mapped form too: a dual-stack listener (``::``) sees an IPv4
    loopback client as ``::ffff:127.0.0.1``, and treating that as non-loopback
    would demand a token from the local gateway on every request.
    """
    try:
        a = str(peer or "").strip().lower()
        if a.startswith("::ffff:"):
            a = a[len("::ffff:"):]
        return a in ("127.0.0.1", "::1", "0:0:0:0:0:0:0:1", "localhost")
    except Exception:
        return False


def _load_route_auth_token(token_file: str | None = None) -> str:
    """Resolve the shared router token: env first, then the 0600 file.

    Whitespace-only values are treated as UNSET (an empty `.env` line must not
    become a valid credential). Never raises — a missing file is "" (which
    fails closed), not an exception on the request path.
    """
    try:
        tok = (os.environ.get(_ROUTE_AUTH_ENV, "") or "").strip()
    except Exception:
        tok = ""
    if tok:
        return tok
    try:
        p = Path(token_file or _ROUTE_AUTH_FILE)
        if p.is_file():
            return (p.read_text(errors="ignore") or "").strip()
    except Exception:
        pass
    return ""


# Loaded once at import so a rotate-without-restart is a restart, which is
# honest: the token is a service credential, not per-request config.
_ROUTE_AUTH_TOKEN = _load_route_auth_token()


def _route_auth_ok(authorization: str, peer: str | None,
                   x_router_token: str = "") -> bool:
    """Authorize one request. Loopback is always allowed.

    Accepts ``Authorization: Bearer <tok>`` (what the hermes zai provider sends
    natively) and ``X-Router-Token: <tok>`` (what lan-share-sidecar.py accepts),
    so the fleet has ONE credential format rather than two dialects.
    Comparison is constant-time: a first-byte short-circuit is a timing oracle
    on a shared mesh.
    """
    if _route_auth_exempt_peer(peer):
        return True
    expected = _ROUTE_AUTH_TOKEN or ""
    supplied = ""
    try:
        a = (authorization or "").strip()
        if a[:7].lower() == "bearer ":
            supplied = a[7:].strip()
        if not supplied:
            supplied = (x_router_token or "").strip()
    except Exception:
        supplied = ""
    if not expected or not supplied:
        return False
    try:
        return hmac.compare_digest(supplied.encode(), expected.encode())
    except Exception:
        return False


# Endpoints that must never need a credential: liveness only. Everything else
# (completions, /quota, /v1/pricing, /kalman-pricing, /pressure, /tier, route
# quotes) exposes either the fleet's budget or its cost structure and is gated.
_ROUTE_AUTH_EXEMPT_PATHS = frozenset({"/health", "/healthz"})


def _route_path_needs_auth(path: str) -> bool:
    try:
        return (str(path or "").split("?", 1)[0] or "/") not in _ROUTE_AUTH_EXEMPT_PATHS
    except Exception:
        return True   # unparseable path: gate it

# ── external failover providers ─────────────────────────────────────────────
def _load_external_keys():
    """Load PPQ, OpenRouter, Ollama Cloud, DeepInfra, and Telnyx keys from .env."""
    keys = {}
    # ADR-020: prefer the OpenBao-materialized env (systemd EnvironmentFile at
    # %t/hermes-openbao/providers.env). The .env files below remain the fallback.
    _env_map = {
        "PPQ_API_KEY": "ppq", "OPENROUTER_API_KEY": "openrouter",
        "OLLAMA_CLOUD_API_KEY": "ollama_cloud",
        "OLLAMA_CLOUD_API_KEY_2": "ollama_cloud_2",
        "OLLAMA_CLOUD_API_KEY_4_SLEEPY_EASLEY_477": "ollama_cloud_4",
        "DEEPINFRA_API_KEY": "deepinfra",
        "TELNYX_API_KEY": "telnyx", "DEEPSEEK_API_KEY": "deepseek",
        "ROUTSTR_API_KEY": "routstr", "ROUTSTR_BASE": "routstr_base",
        "ROUTSTRD_API_KEY": "routstrd", "ROUTSTRD_BASE": "routstrd_base",
        "NUMES_API_KEY": "numes", "NUMES_BASE": "numes_base",
        "OPENCODE_GO_API_KEY": "opencode_go",
        "NEURALWATT_API_KEY": "neuralwatt", "CHUTES_API_KEY": "chutes",
    }
    for _ev, _name in _env_map.items():
        _val = os.environ.get(_ev, "").strip()
        if _val:
            keys[_name] = _val
    for ep in [Path.home()/".hermes/profiles/manager/.env", Path.home()/".hermes/.env",
               Path.home()/".hermes/bot/.env"]:
        if ep.exists():
            for line in ep.read_text(errors="ignore").splitlines():
                line = line.strip()
                if line.startswith("PPQ_API_KEY=") and "ppq" not in keys:
                    keys["ppq"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("OPENROUTER_API_KEY=") and "openrouter" not in keys:
                    keys["openrouter"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("OLLAMA_CLOUD_API_KEY=") and "ollama_cloud" not in keys:
                    keys["ollama_cloud"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("OLLAMA_CLOUD_API_KEY_2=") and "ollama_cloud_2" not in keys:
                    keys["ollama_cloud_2"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("OLLAMA_CLOUD_API_KEY_4_SLEEPY_EASLEY_477=") and "ollama_cloud_4" not in keys:
                    keys["ollama_cloud_4"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("DEEPINFRA_API_KEY=") and "deepinfra" not in keys:
                    keys["deepinfra"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("DEEPINFRA_STARTING_BALANCE=") and "deepinfra_balance" not in keys:
                    keys["deepinfra_balance"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("TELNYX_API_KEY=") and "telnyx" not in keys:
                    keys["telnyx"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("TELNYX_STARTING_BALANCE=") and "telnyx_balance" not in keys:
                    keys["telnyx_balance"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("DEEPSEEK_API_KEY=") and "deepseek" not in keys:
                    keys["deepseek"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("ROUTSTR_API_KEY=") and "routstr" not in keys:
                    keys["routstr"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("ROUTSTR_BASE=") and "routstr_base" not in keys:
                    keys["routstr_base"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("ROUTSTRD_API_KEY=") and "routstrd" not in keys:
                    keys["routstrd"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("ROUTSTRD_BASE=") and "routstrd_base" not in keys:
                    keys["routstrd_base"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("NUMES_API_KEY=") and "numes" not in keys:
                    keys["numes"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("NUMES_BASE=") and "numes_base" not in keys:
                    keys["numes_base"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("OPENCODE_GO_API_KEY=") and "opencode_go" not in keys:
                    keys["opencode_go"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("NEURALWATT_API_KEY=") and "neuralwatt" not in keys:
                    keys["neuralwatt"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
                elif line.startswith("CHUTES_API_KEY=") and "chutes" not in keys:
                    keys["chutes"] = line.split("=",1)[1].split("#")[0].strip().strip("'").strip('"')
    return keys

_EXTERNAL_KEYS = _load_external_keys()

# Lanes that authenticate with a KEY. A name outside this set is not
# key-classified here and stays optimistic (True) so an unknown/future lane is
# never silently dropped. (t_0b25ccf3 D1)
_KEYED_LANES = frozenset({
    "ours", "friend",
    "ollama_cloud", "ollama_cloud_2", "ollama_cloud_4",
    "opencode_go", "neuralwatt", "ppq", "openrouter", "deepinfra", "deepseek",
    "chutes", "routstr", "routstrd", "numes", "telnyx",
})


def _lane_has_key(name: str) -> bool:
    """True when lane *name* has a dialable credential configured.

    t_0b25ccf3 D1: a lane with no key can only ever produce a ``dispatch_fail``
    and must never be dialed — it is pure fuel for the "all providers
    exhausted" storm. The live ghosts are ``friend`` (its z.ai key was deleted
    2026-09-26, so it is absent from ``KEYS``) and ``deepinfra`` (no
    ``DEEPINFRA_API_KEY``).

    Returns True for lanes this module does not key-classify (optimistic), so a
    registry gap can never strand the candidate pool.
    """
    try:
        if name not in _KEYED_LANES:
            return True
        if (KEYS.get(name) or "").strip():
            return True
        val = _EXTERNAL_KEYS.get(name)
        if isinstance(val, str) and val.strip():
            return True
        if name in {n for n, _k in _OLLAMA_CLOUD_KEYS}:
            return True
        if name == "telnyx":
            # the demo endpoint serves Kimi without an API key
            return True
        return False
    except Exception:
        return True

# Ollama Cloud — primary provider (same tier as z.ai, not just failover)
OLLAMA_CLOUD_KEY = _EXTERNAL_KEYS.get("ollama_cloud", "")
OLLAMA_CLOUD_BASE = "https://ollama.com/v1"
# Ollama Cloud key #2 — second subscription account (market-routed, own Kalman)
OLLAMA_CLOUD_KEY_2 = _EXTERNAL_KEYS.get("ollama_cloud_2", "")
# Ollama Cloud key #4 (sleepy_easley_477, operator@example.com) — $20/mo
# weekly-pool subscription, same shape as #1/#2 (500M/wk included + 5h session
# windows; no monthly special-casing). Added 2026-09-06: keys 1-3 exhaust
# mid-week at fleet demand (~1.78B in-tokens/wk) and the relief fell to
# metered lanes. plans/fleet-recovery-chutes-wiring-2026-09-06.md Phase 0.
OLLAMA_CLOUD_KEY_4 = _EXTERNAL_KEYS.get("ollama_cloud_4", "")

# The primary account worked on 2026-12-26 but reached its provider session
# limit. Retain it for reset recovery. The _2/_4 Free-plan lanes are retired by
# operator decision (documented 2026-12-27): never dispatch to them, while their
# credentials and historical audit records remain untouched pending a separate
# secret-cleanup change.
_OLLAMA_CLOUD_KEYS: list[tuple[str, str]] = [
    ("ollama_cloud", OLLAMA_CLOUD_KEY),
]
_OLLAMA_CLOUD_KEYS = [(n, k) for n, k in _OLLAMA_CLOUD_KEYS if k]  # drop empty

# DeepInfra — preferred external failover (prompt caching reduces effective cost)
DEEPINFRA_KEY = _EXTERNAL_KEYS.get("deepinfra", "")
DEEPINFRA_BASE = "https://api.deepinfra.com/v1/openai"
DEEPINFRA_STARTING_BALANCE = float(_EXTERNAL_KEYS.get("deepinfra_balance", "5.0") or "5.0")

# Telnyx — Kimi K3 failover provider (demo endpoint needs no API key)
# Demo endpoint: POST https://telnyx.com/api/inference (10 req/min, SSE streaming)
# Production API: https://api.telnyx.com/v2/ai (requires account + API key)
TELNYX_KEY = _EXTERNAL_KEYS.get("telnyx", "")
TELNYX_BASE = "https://api.telnyx.com/v2/ai"
TELNYX_DEMO_URL = "https://telnyx.com/api/inference"
TELNYX_STARTING_BALANCE = float(_EXTERNAL_KEYS.get("telnyx_balance", "10.0") or "10.0")

# DeepSeek Direct — per-token provider, operator-pasted key 2026-09-06.
# Pricing from https://api-docs.deepseek.com/quick_start/pricing (verified live).
# DeepSeek uses its own peak hours (UTC 01:00-04:00 + 06:00-10:00 Mon-Fri).
DEEPSEEK_KEY = _EXTERNAL_KEYS.get("deepseek", "")
DEEPSEEK_BASE = "https://api.deepseek.com"
# Per-model rates for DeepSeek Direct (cash-outs / cost logging / routing).
# Authoritative values from ~/.hermes/profiles/manager/.env (operator-provided):
# flash $0.14/M input, $0.03/M cached, $0.28/M output. Same tier as NeuralWatt.
DEEPSEEK_RATES: dict[str, dict[str, float]] = {
    # V4.1 Flash (2026-09-10). Reduced vs v4-flash; using the v4-flash rate as a
    # conservative placeholder until the V4.1 price is verified/measured.
    # `cache_hit` alias kept for the cost-extraction branch (line ~4478).
    "deepseek-flash":    {"input": 0.14, "cached_input": 0.03, "cache_hit": 0.03, "output": 0.28},
    "deepseek-v4-flash": {"input": 0.14, "cached_input": 0.03, "cache_hit": 0.03, "output": 0.28},
    "deepseek-v4-pro":   {"input": 1.00, "cached_input": 0.10, "cache_hit": 0.10, "output": 3.00},
}

# OpenCode Go — $10/month flat-rate subscription (GLM-5.2/5.3, Kimi, DeepSeek)
OPENCODE_GO_KEY = _EXTERNAL_KEYS.get("opencode_go", "")
OPENCODE_GO_BASE = "https://opencode.ai/zen/go/v1"

# NeuralWatt — per-token (deepseek-v4-flash $0.14/M, prompt caching at $0.03/M)
NEURALWATT_KEY = _EXTERNAL_KEYS.get("neuralwatt", "")
NEURALWATT_BASE = "https://api.neuralwatt.com/v1"

# Startup diagnostics — print key/balance status like other external providers
print(f"[telnyx] key={'loaded' if TELNYX_KEY else 'MISSING'} "
      f"suffix={TELNYX_KEY[-4:] if TELNYX_KEY else 'N/A'} "
      f"starting_balance=${TELNYX_STARTING_BALANCE:.2f}", flush=True)

# Models that have Telnyx fallback when Ollama Cloud fails
_TELNYX_FALLBACK_MODELS = {"kimi-k2.7-code", "kimi-k3:cloud", "kimi-k3"}

# Models that route DIRECTLY to Telnyx (bypass z.ai entirely — these models
# don't exist on z.ai).  The proxy sends them straight to Telnyx's API.
_TELNYX_DIRECT_MODELS = {"kimi-k3"}

# Provider failover sort: cost is primary (cheapest first). When costs tie,
# providers with fewer recent failures are tried first (from _provider_health).
# The old static _PROVIDER_PRIORITY dict was removed — the Kalman-adjusted
# cost from _get_provider_cost() + failure_count from _provider_health now
# fully determine ordering. LiveRouter (Kalman-based) runs as the primary
# routing system; this only affects the fallback path.

# Per-provider model name translation.
# PPQ/OpenRouter use canonical short IDs (e.g., "deepseek/deepseek-v4-pro")
# but DeepInfra expects case-sensitive dotted form (e.g., "deepseek-ai/DeepSeek-V4-Pro").
# Any provider not in this dict uses ext_model verbatim.
_PROVIDER_MODEL_NAMES = {
    # 2026-10-12 (pr/retire-local-inference): the on-box local lane is RETIRED
    # (role 05 stops/masks ollama; no tier used it).
    # deepinfra is a DeepSeek **V4.1-Flash-ONLY** lane (operator directive
    # 2026-10-14): it is server-side configured to serve only
    # deepseek-ai/DeepSeek-V4.1-Flash and SUBSTITUTES any other requested model.
    # So the dispatch map carries the flash canonical and nothing else —
    # deepseek/deepseek-v4-pro, glm-5.2, glm-5.3 and tencent/hy4-preview were
    # removed (they could only ever dispatch a substituted, wrong model).
    "deepinfra": {
        "hermes/workhorse": "deepseek-ai/DeepSeek-V4.1-Flash",
        # "deepseek/deepseek-v4-flash" REMOVED (2026-09-27, pr/ds-v41-consolidation):
        # that id is now an ALIAS of the V4.1 canonical (flat_router.MODEL_ALIASES),
        # so a legacy spelling must NEVER resolve to deepinfra's older-V4 slug.
        "deepseek/deepseek-flash":    "deepseek-ai/DeepSeek-V4.1-Flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): dispatch translation
        # for the multi-lane general workhorse alias.
        "hermes/workhorse":           "deepseek-ai/DeepSeek-V4.1-Flash",
    },
    # Telnyx is Kimi-only by operator decision (2026-08-20): glm-5.2 ran
    # ~$12/M blended here vs ~$0.11-0.20/M on deepinfra/ppq/openrouter.
    # The generic failover guard below skips Telnyx for any model missing
    # from this map (verbatim-name passthrough would otherwise still hit it).
    "telnyx": {
        "kimi-k3":         "moonshotai/Kimi-K3",
        "kimi-k2.5":       "moonshotai/Kimi-K2.5",
        "gpt-5":           "openai/gpt-5",
        "claude-haiku-4-5": "anthropic/claude-haiku-4-5",
        "minimax-m3":      "MiniMaxAI/MiniMax-M3-MXFP8",
        "kimi-k3:cloud":   "moonshotai/Kimi-K2.5",  # Fallback to cheaper K2.5 (K3 costs extra on Ollama Cloud)
        "kimi-k2.7-code":  "moonshotai/Kimi-K2.5",  # K2.5 closest to K2.7 on Telnyx
    },
    "openrouter": {
        "hermes/workhorse": "deepseek/deepseek-v4.1-flash",
        # 2026-10-25 allowlist: only models accepted on the account.
        "deepseek/deepseek-flash":    "deepseek/deepseek-v4.1-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): dispatch translation
        # for the multi-lane general workhorse alias.
        "hermes/workhorse":           "deepseek/deepseek-v4.1-flash",
        # "deepseek/deepseek-v4-flash" REMOVED (2026-09-27): a DIFFERENT model
        # from openrouter's "deepseek/deepseek-v4.1-flash". The legacy spelling
        # now aliases to the V4.1 canonical, so the older-V4 id must not be a
        # translation target for it.
        "deepseek/deepseek-v4-pro":    "deepseek/deepseek-v4-pro",
        # tencent/hy4-preview (2026-09-27, pr/hy4-reviewer): openrouter serves
        # the id verbatim. The entry is still MANDATORY — a model registered in
        # flat_router.PROVIDER_MODELS with no _PROVIDER_MODEL_NAMES entry is the
        # documented "registered but every dispatch fails" trap.
        "tencent/hy4-preview":         "tencent/hy4-preview",
        "kimi-k3.1":                   "moonshotai/kimi-k3.1-pro",
        "glm-5.3":                     "z-ai/glm-5.3",
        "glm-5.3-flash":               "z-ai/glm-5.3-flash",
    },
    # Chutes — transient lane (ADR-014, onboarded 2026-09-06). Verified live
    # slugs from llm.chutes.ai/v1. NOTE: Chutes serves reasoning models whose
    # completion_tokens include hidden CoT — GLM-5.2 needs max_tokens >= 2048
    # on dispatch or responses come back empty. The proxy forwards the
    # client's max_tokens verbatim (no special handling, by design): clients
    # requesting glm-5.2 via chutes must send max_tokens >= 2048 themselves.
    "chutes": {
        # 2026-09-27 (pr/ds-v41-consolidation): re-keyed from the legacy
        # "deepseek/deepseek-v4-flash" to a DISTINCT opt-in id. chutes' only
        # DeepSeek slug is genuinely the older V4 (0731/TEE) at $0.0753/M (vs
        # V4.1 Flash at $0.035/M), so no legacy spelling and no tier/fallback
        # reference may reach it — only a caller naming this exact id.
        "deepseek/deepseek-v4-flash-0731-tee":
            "deepseek-ai/DeepSeek-V4-Flash-0731-TEE",
    },
    "ppq": {
        "glm-5.2":                    "z-ai/glm-5.2",
        "kimi-k3":                    "moonshotai/kimi-k3",
        # 2026-10-26: PPQ advertises the distinct 1017 snapshot (verified in
        # /v1/models). The lane is staged until the negative balance is topped up.
        "deepseek/deepseek-v4.1-flash-1017": "deepseek/deepseek-v4.1-flash-1017",
        # 2026-12-15: PPQ advertises 1214 at $0.1055/$0.00211/$0.422 per M;
        # still staged (live probe HTTP 402, balance -$0.0192).
        "deepseek/deepseek-v4.1-flash-1214": "deepseek/deepseek-v4.1-flash-1214",
    },
    "opencode_go": {
        "glm-5.2":                    "glm-5.2",
        "glm-5.3":                    "glm-5.3",
        "kimi-k3":                    "kimi-k3",
        "kimi-k2.7-code":             "kimi-k2.7-code",
        "deepseek/deepseek-v4-pro":    "deepseek-v4-pro",
        # "deepseek/deepseek-v4-flash" REMOVED (2026-09-27): opencode_go's
        # DeepSeek-flash slug is the legacy V4 and it advertises no V4.1 id.
    },
    # DeepSeek Direct — expects BARE native names (deepseek-v4-flash/-pro),
    # NOT the slashed canonical form. Without this block, the flat router
    # forwards "deepseek/deepseek-v4-flash" verbatim → DeepSeek 400 →
    # dispatch_fail (734 failures observed 2026-09-08 → provider backoff,
    # zero traffic on a funded $24.55-key). Same fix class as opencode_go.
    "deepseek": {
        # api.deepseek.com uses bare ids and does NOT serve v4-pro (400).
        "deepseek/deepseek-flash":    "deepseek-flash",
        # 2026-12-15: vendor changelog: `deepseek-flash` now routes to the 1214
        # snapshot ("simply use deepseek-flash to access the latest model").
        "deepseek/deepseek-v4.1-flash-1214": "deepseek-flash",
        # The bare legacy name "deepseek-v4-flash" is still ACCEPTED by the
        # vendor and served with V4.1 Flash weights at Flash pricing — so the
        # canonical's own bare id ("deepseek-flash") already covers it, and the
        # legacy key is removed here (it is an alias, not a separate model).
        #
        # Fleet-internal workhorse alias (2026-10-12). Dispatch reads THIS
        # provider-keyed map (_try_external_single / the legacy per-provider
        # dial), NOT _MODEL_ID_TO_PROVIDER_ID (which is cost-lookup only). Absent
        # here, `hermes/workhorse` was forwarded VERBATIM and rejected by
        # api.deepseek.com with HTTP 400 ("supported model names are
        # deepseek-flash, deepseek-v4-pro") — and each 400 tripped a 30 s
        # key-health backoff on the WHOLE deepseek lane, starving every tier that
        # falls over to deepseek/deepseek-flash (the 2026-10-12 manager-min 503).
        #
        # This is the SAME defect that t_b48a4afe (d1e662d1, 2026-10-10) fixed on
        # the sibling branch; master landed it first under the 2026-10-12
        # incident label. The original diagnostic is kept below because it names
        # the MECHANISM the invariant tests pin
        # (scripts/engine/test_dispatch_deliverability.py, registry<->dispatch
        # parity), not just the symptom:
        #   `_MODEL_ID_TO_PROVIDER_ID["hermes/workhorse"]["deepseek"]` ALREADY
        #   named this native id, so the COST map priced a lane the DISPATCH
        #   layer could not address — making the alias the CHEAPEST candidate for
        #   its own name. tier/coding-worker resolved to it and armed the tier
        #   fallback on every request; a direct `{"model": "hermes/workhorse"}`
        #   request 503'd with `candidates_tried: ["deepseek"]`.
        # On this lane the alias means the DeepSeek-class workhorse, i.e. the
        # same model as the canonical V4.1 flash id (identity translation for
        # the lane, exactly as openai_codex translates it to gpt-6-astra).
        "hermes/workhorse":           "deepseek-flash",
    },
    "neuralwatt": {
        "hermes/workhorse": "deepseek-v4.1-flash",
        "glm-5.2":                    "glm-5.2",
        "kimi-k3":                    "kimi-k3",
        "kimi-k2.7-code":             "kimi-k2.7-code",
        "deepseek/deepseek-flash":     "deepseek-v4.1-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): dispatch translation
        # for the multi-lane general workhorse alias.
        "hermes/workhorse":            "deepseek-v4.1-flash",
        # "deepseek/deepseek-v4-flash" REMOVED (2026-09-27): NW's legacy V4 slug
        # must not be a translation target for a legacy spelling that now means
        # V4.1. NW's V4.1 slug is "deepseek-v4.1-flash" (see above).
        "deepseek/deepseek-v4-pro":    "deepseek-v4-pro",
        "deepseek/gemma-4-31b":        "gemma-4-31b",
    },
    # 2026-09-26: the two Cashu-metered routstr lanes had NO entry here at all,
    # so ANY canonical id was forwarded VERBATIM (deepseek/deepseek-flash ->
    # deepseek/deepseek-flash) and 404'd upstream. The lanes advertise the
    # NETWORK id `deepseek-v4.1-flash` (DOTTED "v4.1", not a dash) — verified
    # byte-exactly via `curl -s -m 20 http://localhost:8008/v1/models` on
    # 2026-09-26 (21 ids; also `tinfoil-deepseek-v4-1-flash`).
    #
    # The `routstr` lane is our VPS2 node (base http://203.0.113.128.51:8009,
    # reachable over a tunnel): the tunnel was DOWN at change time (curl timed
    # out after 15s, HTTP 000) so its live listing could not be re-confirmed.
    # It carries the SAME mapping — not a guess: its staticProviders include our
    # zai_proxy and its catalog is the same network catalog routstrd buys from
    # (see catalog_drift_check.PROVIDERS comments for both lanes).
    #
    # NO v4-flash -> v4.1 re-point (FR-2 / telnyx `kimi-k3:cloud` precedent):
    # the legacy canonical is simply not listed here, so a caller asking for it
    # gets an explicit failure on these lanes rather than a substituted model.
    "routstr": {
        "hermes/workhorse": "deepseek-v4.1-flash",
        "deepseek/deepseek-flash":     "deepseek-v4.1-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): multi-lane workhorse.
        "hermes/workhorse":            "deepseek-v4.1-flash",
    },
    "routstrd": {
        "hermes/workhorse": "deepseek-v4.1-flash",
        "deepseek/deepseek-flash":     "deepseek-v4.1-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): multi-lane workhorse.
        "hermes/workhorse":            "deepseek-v4.1-flash",
    },
    # Exact native ids only (Numes direct node, 2026-11-07). No alias from
    # hermes/workhorse to an uncensored variant listed by the same node.
    # `select_provider` and this dispatcher read this same table.
    "numes": {
        "kimi-k3.1":     "kimi-k3.1-pro",
        "kimi-k3.1-pro": "kimi-k3.1-pro",
        "kimi-k3":       "kimi-k3",
        "glm-5.3-flash": "glm-5.3-flash",
    },
    # 2026-09-25: deepseek-v4-flash:0731 RETIRED by ollama (HTTP 410 — "was
    # retired at 2026-09-25 00:00:00 -0700 PDT"). The live replacement tag is
    # deepseek-v4.1-flash, so the canonical deepseek/deepseek-flash maps to it.
    # NO v4-flash -> v4.1 re-point: this fleet forbids silent substitution
    # (see the telnyx kimi-k3:cloud / FR-2 notes) — the legacy canonical id is
    # dropped here and clients migrate to deepseek/deepseek-flash.
    "ollama_cloud": {
        "hermes/workhorse": "deepseek-v4.1-flash",
        "deepseek/deepseek-flash":     "deepseek-v4.1-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): multi-lane workhorse.
        "hermes/workhorse":            "deepseek-v4.1-flash",
        "deepseek/deepseek-v4-pro":    "deepseek-v4-pro:0813",
        # 2026-12-15: dated DeepSeek V4.1 Flash checkpoints must not ride the
        # moving bare tag — pin each canonical to its explicit Ollama Cloud
        # cloud tag (live 1-token probes HTTP 200 on both, 2026-12-15).
        "deepseek/deepseek-v4.1-flash-1214": "deepseek-v4.1-flash:1214-cloud",
        "deepseek/deepseek-v4.1-flash-1017": "deepseek-v4.1-flash:1017-cloud",
        # Canonical kimi-k3.1 -> ollama's native slug. Without this the lane
        # would advertise kimi-k3.1 and dispatch the bare id, which ollama
        # answers 404 for (its catalog name is "kimi-k3.1-pro").
        "kimi-k3.1":                   "kimi-k3.1-pro",
    },
    "ollama_cloud_2": {
        "deepseek/deepseek-flash":     "deepseek-v4.1-flash",
        "deepseek/deepseek-v4-pro":    "deepseek-v4-pro:0813",
        "hermes/workhorse":            "deepseek-v4.1-flash",
    },
    # ollama_cloud_4 (sleepy_easley_477) — 4th ollama lane. Its PROVIDER_MODELS
    # entry is entitlement-REDUCED to the open-weight set (t_5bb4fe41,
    # live-probed 2026-10-25: the account is on the FREE plan, premium ids 402
    # "This model is not in the Free plan"). These two translations are kept
    # deliberately: oc4 can no longer be ROUTED for deepseek ids, but the
    # legacy non-flat-router ollama arm iterates every ollama key, and a
    # verbatim "deepseek/deepseek-flash" there would surface as an opaque
    # 400/404 instead of the upstream's honest per-model 402.
    "ollama_cloud_4": {
        "deepseek/deepseek-flash":     "deepseek-v4.1-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): multi-lane workhorse.
        "hermes/workhorse":            "deepseek-v4.1-flash",
        "deepseek/deepseek-v4-pro":    "deepseek-v4-pro:0813",
        "hermes/workhorse":            "deepseek-v4.1-flash",
    },
    # openai_codex — ChatGPT-subscription Codex OAuth lane (2026-10-02,
    # t_c6be1643), INTERNAL-ONLY (flat_router.DOXED_PROVIDERS).
    #
    # The block is REQUIRED even though every entry is an identity mapping:
    # _resolve_model_for_provider() / _try_external_single() read this dict to
    # translate a canonical id to the lane's native slug, and a provider
    # registered in flat_router.PROVIDER_MODELS with NO block here is the
    # documented "registered but every dispatch fails" trap (and a
    # registry-audit WARN). The Codex backend takes these bare ids verbatim —
    # there is no vendor-prefixed native form to translate to, so canonical ==
    # native by construction. Registering them explicitly also means a future
    # slug change (the Codex allow-list drifts; gpt-5.3-codex → gpt-5.2-codex →
    # gpt-5.4 inside six weeks) has exactly ONE place to edit.
    "openai_codex": {
        "gpt-5.5":              "gpt-5.5",
        "gpt-5.6-sol":          "gpt-5.6-sol",
        "gpt-5.6-terra":        "gpt-5.6-terra",
        "gpt-5.6-luna":         "gpt-5.6-luna",
        "gpt-6-sol":            "gpt-6-sol",
        "gpt-6.1-sol":          "gpt-6.1-sol",
        "gpt-6-luna":           "gpt-6-luna",
        "gpt-6-astra":          "gpt-6-astra",
        "gpt-reserve":          "gpt-reserve",
        "codex-auto-review":    "codex-auto-review",
    },
}

# NeuralWatt per-model pricing ($/M tokens) for accurate cost_usd logging.
# The Kalman filter refines from this seed as real cost_usd data accumulates.
NEURALWATT_RATES: dict[str, dict[str, float]] = {
    "deepseek-v4.1-flash":   {"input": 0.14, "cached_input": 0.03, "output": 0.28},
    "deepseek-v4-flash":     {"input": 0.14, "cached_input": 0.03, "output": 0.28},
    "deepseek-v4-pro":       {"input": 1.00, "cached_input": 0.10, "output": 3.00},
    "gemma-4-31b":            {"input": 0.14, "cached_input": 0.01, "output": 0.42},
    "glm-5.2":               {"input": 1.45, "cached_input": 0.14, "output": 4.50},
    "kimi-k3":               {"input": 1.45, "cached_input": 0.14, "output": 4.50},  # same tier as glm
}

EXTERNAL_PROVIDERS = {
    "deepinfra": {
        "base_url": DEEPINFRA_BASE,
        "key": DEEPINFRA_KEY,
    },
    "telnyx": {
        "base_url": TELNYX_BASE,
        "key": TELNYX_KEY,
    },
    "ppq": {
        "base_url": "https://api.ppq.ai/v1",
        "key": _EXTERNAL_KEYS.get("ppq", ""),
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "key": _EXTERNAL_KEYS.get("openrouter", ""),
    },
    # Chutes — transient inference lane (ADR-014, onboarded 2026-09-06).
    # Plus plan: 2000 req/day + $50/mo + $4.17/4h-burst caps. $0.096/M eff
    # seed on DS-V4-Flash; Kalman refines from real cost data.
    "chutes": {
        "base_url": "https://llm.chutes.ai/v1",
        "key": _EXTERNAL_KEYS.get("chutes", ""),
    },
    "routstr": {
        # Our own VPS2 routstr node — z.ai-backed upstream, Cashu-metered.
        # Identity model mapping (node uses the same IDs as us).
        "base_url": _EXTERNAL_KEYS.get("routstr_base", "http://203.0.113.128.51:8009") + "/v1",
        "key": _EXTERNAL_KEYS.get("routstr", ""),
    },
    "routstrd": {
        # Local routstrd daemon — buys from cheapest network node via Cashu.
        # Model IDs come from the network catalog (same short IDs as ours).
        "base_url": _EXTERNAL_KEYS.get("routstrd_base", "http://localhost:8008") + "/v1",
        "key": _EXTERNAL_KEYS.get("routstrd", ""),
    },
    "numes": {
        # Direct Numes Proxy Node. NUMES_BASE is the node root, not a
        # secret; NUMES_API_KEY arrives via providers.env/OpenBao.
        "base_url": _EXTERNAL_KEYS.get("numes_base", "https://numes.chatstr.ai").rstrip("/") + "/v1",
        "key": _EXTERNAL_KEYS.get("numes", ""),
    },
    "neuralwatt": {
        # NeuralWatt — per-token, deepseek-v4-flash $0.14/M, prompt caching.
        "base_url": NEURALWATT_BASE,
        "key": NEURALWATT_KEY,
    },
    "deepseek": {
        # DeepSeek Direct — per-token, $0.22/$0.007 cache-miss/cache-hit input, $0.66 output (off-peak flash).
        # Peak UTC 01:00-04:00 + 06:00-10:00 Mon-Fri (half price all other hours).
        "base_url": DEEPSEEK_BASE,
        "key": DEEPSEEK_KEY,
    },
    # 2026-10-12 (pr/retire-local-inference): the on-box local lane is RETIRED —
    # role 05 stops/masks the on-box ollama service. The cloud ollama lanes remain.
}

# Fallback models — chosen based on the requesting profile's quality tier.
# Manager (glm-5.2): quality floor at deepseek-v4-pro (55.4% SWE-bench).
#   NEVER falls back to flash — returns error instead of low-quality output.
# Workers (glm-5.3-flash): cheapest available is fine (output gets vetted).
MANAGER_FALLBACK_MODEL = "glm-5.2"
WORKER_FALLBACK_MODEL = "deepseek/deepseek-flash"

# ── Known external model detection (FIX: silent substitution, 2026-08-25) ───
# Models that are recognized by at least one external provider. If a model
# is in this set (or starts with a known provider prefix), _try_external_failover
# passes it through to the provider verbatim instead of silently substituting
# WORKER_FALLBACK_MODEL. Unknown models cause failover to return False so the
# caller sends a proper 404/503 — never HTTP 200 with a different model.
_KNOWN_EXTERNAL_PREFIXES = ("deepseek/", "qwen", "minimax", "mimo")

def _is_known_external_model(model: str | None) -> bool:
    """Check if a model is known to at least one external provider.

    A model is 'known' if:
      1. It appears in _PROVIDER_MODEL_NAMES for any provider, OR
      2. It starts with a known provider prefix (deepseek/, qwen, minimax, mimo), OR
      3. It matches any model in the flat router's PROVIDER_MODELS sets.

    Short-form aliases (e.g. "deepseek-v4-flash") are canonicalized first
    (single source of truth: flat_router.canonicalize_model) so they are
    recognized even though registries list the canonical ID.
    """
    if not model:
        return False
    model = model.strip()
    # Canonicalize aliases before any registry/prefix check
    try:
        from flat_router import canonicalize_model as _fr_canonicalize
        model = _fr_canonicalize(model) or model
    except Exception:
        pass
    # Check known prefixes
    if model.startswith(_KNOWN_EXTERNAL_PREFIXES):
        return True
    # Check _PROVIDER_MODEL_NAMES (per-provider model mapping)
    for _prov_map in _PROVIDER_MODEL_NAMES.values():
        if model in _prov_map:
            return True
    # Check flat router PROVIDER_MODELS
    try:
        from flat_router import PROVIDER_MODELS
        for _models in PROVIDER_MODELS.values():
            if model in _models:
                return True
    except Exception:
        pass
    # 2026-10-02 (t_a8866a04): the old hardcoded z.ai list here named the
    # PHANTOM ids glm-4.5-flash / glm-4.5-air / glm-4.5, which no lane declares —
    # it made the proxy treat a guaranteed-503 model as "known", so a phantom
    # took the failover path instead of the clean no-lane path. The registry
    # check above is now the single source of truth (every live z.ai model is
    # declared by the `ours`/`friend` lanes).
    return False

# z.ai peak: Beijing 14:00-18:00 = UTC 6-10. During peak, z.ai burns 3x quota.
# 2026-10-12: SOURCED from state/fleet/peak_schedule.json (the "z.ai" entry) —
# the SAME single source of truth DeepSeek uses — instead of hardcoded literals.
# Fallback constants are used only when peak_schedule is unavailable.
_PEAK_HOURS_UTC_FALLBACK = {6, 7, 8, 9, 10}
_PEAK_MULT_FALLBACK = 3.0


def _zai_peak_schedule() -> tuple[bool, float]:
    """(is_peak_now, peak_mult) for z.ai from peak_schedule.json. Fail-safe."""
    try:
        import peak_schedule as _ps
        return bool(_ps.is_peak("z.ai")), float(_ps.peak_factor("z.ai"))
    except Exception:
        from datetime import datetime, timezone
        peak = datetime.now(timezone.utc).hour in _PEAK_HOURS_UTC_FALLBACK
        return peak, (_PEAK_MULT_FALLBACK if peak else 1.0)


def _zai_peak_window_mult() -> tuple[tuple[int, int], float]:
    """((start,end), peak_mult) for the optimizer constructor, schedule-driven."""
    try:
        import peak_schedule as _ps
        win, mult = _ps.peak_window_and_mult("z.ai")
        return (win if win is not None else (6, 10)), mult
    except Exception:
        return (6, 10), _PEAK_MULT_FALLBACK


def _is_peak_hour() -> bool:
    """Check if current UTC hour is a z.ai peak hour (schedule-sourced)."""
    return _zai_peak_schedule()[0]

# ── provider funding tracker ────────────────────────────────────────────────
# D-138: funding is a PRICE signal, not a delist gate. A 402 marks the provider
# unfunded; the router prices it to +inf so it is routed around, and it clears
# only when a real attempt (a last-resort probe) succeeds. No time-based
# re-admit — "everything controlled via price".
_provider_health = _router_state.provider_health
_is_provider_funded = _router_state.is_provider_funded
_mark_unfunded = _router_state.mark_unfunded
_mark_funded = _router_state.mark_funded


# ── D-138: decayed delivery-error rate (price-only health) ──────────────────
# Each dispatched attempt records a delivery success or failure (connection
# reset, broken pipe, read/write timeout, stall, 402). The router reads the
# time-decayed error rate and runs the lane's price to +inf when it cannot
# deliver often enough — even if it occasionally succeeds. Recovery is decay +
# sustained success. This is NEVER used to delist; only to price.
_DELIVERY_WINDOW_S = _router_state.DELIVERY_WINDOW_S
_DELIVERY_HALFLIFE_S = _router_state.DELIVERY_HALFLIFE_S
_delivery_events = _router_state.delivery_events
_record_delivery = _router_state.record_delivery
_delivery_stats = _router_state.delivery_stats


# D-140: all-∞ recovery. A lane priced +inf (decayed delivery-error >= ~50%) is
# skipped, so it is never dialled, so it never records a success, so the latch
# never clears — a deadlock that 503s every request until the 900s window ages
# out. On an all-exhausted result, clear the delivery latches (rate-limited) so
# the very next attempt dials every lane fresh and can recover immediately.
_LAST_LATCH_RESET = _router_state.last_latch_reset
_LATCH_RESET_MIN_INTERVAL_S = _router_state.LATCH_RESET_MIN_INTERVAL_S
_PROBE_HEALTH_PATH = _router_state.PROBE_HEALTH_PATH
_KEY_READMIT_MIN_INTERVAL_S = _router_state.KEY_READMIT_MIN_INTERVAL_S
_reset_delivery_latches = _router_state.reset_delivery_latches
_probe_healthy_names = _router_state.probe_healthy_names


def _reset_all_latches(reason: str = "") -> bool:
    """Clear delivery latches AND re-admit probe-healthy lanes (D-140/D-140+).

    State lives in router_state so every module copy shares the same latches and
    counters; zai_proxy only supplies the ollama-paywall predicate (a zai_proxy
    concern). Manual disables and paywall flags are preserved; a 402'd lane is
    re-opened to the market only after a bounded cool-down.
    """
    def _paywalled(name: str) -> bool:
        try:
            return name in _OLLAMA_PAYWALL_FLAGS and _ollama_paywall_active(name)
        except Exception:
            return False
    return _router_state.recover_all(reason, paywall_active=_paywalled)


# ── D-138: model fallback (healthy different model) ─────────────────────────
# When EVERY lane for the requested model is undeliverable (price = ∞ — e.g.
# all V4.1 lanes unfunded/flaky), fall back to a healthy different model so the
# operator still gets a response instead of a 503. Opt-in per primary model via
# ~/.hermes/bot/model_fallbacks.json; a sensible default is built in.
_FALLBACKS_PATH = os.path.expanduser("~/.hermes/bot/model_fallbacks.json")
_DEFAULT_MODEL_FALLBACKS: dict[str, list[str]] = {
    # 2026-09-27 (pr/ds-v41-consolidation): the old chain fell back to
    # "deepseek/deepseek-v4-flash" — the OLDER V4 model. That id is now an alias
    # of the V4.1 canonical, so it is a SELF-REFERENCE (a no-op rung that can
    # never be more deliverable than the primary). Only genuinely different
    # models remain: glm-5.3 (z.ai / ollama / deepinfra / routstr lanes).
    "deepseek/deepseek-flash": ["tencent/hy4-preview"],
    "deepseek-flash": ["tencent/hy4-preview"],
}
_FALLBACKS_CACHE: dict = {"mtime": 0.0, "map": {}}


def _load_model_fallbacks() -> dict:
    try:
        st = os.stat(_FALLBACKS_PATH)
        if st.st_mtime != _FALLBACKS_CACHE["mtime"]:
            with open(_FALLBACKS_PATH) as fh:
                data = json.load(fh)
            _FALLBACKS_CACHE["map"] = data if isinstance(data, dict) else {}
            _FALLBACKS_CACHE["mtime"] = st.st_mtime
    except Exception:
        pass
    return _FALLBACKS_CACHE["map"] or _DEFAULT_MODEL_FALLBACKS


def _candidates_deliverable(cands) -> bool:
    """True if at least one real candidate has a finite effective cost."""
    try:
        return any(
            c.name != "fallback"
            and not math.isinf(getattr(c, "effective_cost", float("inf")))
            for c in cands)
    except Exception:
        return False


def _resolve_fallback_model(primary: str, caller_class: str = "internal",
                            allow_substitution: bool = True,
                            require_family: str | None = None):
    """First healthy fallback model for *primary*.

    Returns ``(fallback_model, candidates)`` or ``(None, [])`` when no mapped
    fallback currently has a deliverable lane.

    ``allow_substitution=False`` (the ``X-No-Class-Fallback`` opt-in) disables
    the D-138 sibling substitution entirely: a review for family X must be served
    by X or fail closed, never by a silently-substituted different family.

    ``require_family`` (family-invariant review routing) allows same-family
    fallback (glm-5.3 -> glm-5.2) but rejects any cross-family rung: a review is
    never answered by a different family, substituted or otherwise."""
    if not allow_substitution:
        # Strict mode (X-No-Class-Fallback): the requested family must serve, or
        # the request fails closed. No static-chain and no class-fallback model.
        return None, []
    # A staged model is registered + priced but has NO deliverable lane by
    # operator decision (guardrail/funding). Substituting a sibling would serve
    # base V4.1 Flash while the caller asked for 1017 — silent substitution.
    try:
        from flat_router import model_is_staged as _staged
        if _staged(primary):
            return None, []
    except Exception:
        pass
    if require_family:
        _fam_cache: dict = {}

        def _ok(m: str) -> bool:
            if m not in _fam_cache:
                _fam_cache[m] = _model_family(m)
            return _fam_cache[m] == require_family
    else:
        def _ok(_m: str) -> bool:  # type: ignore[misc]
            return True
    # CANONICALIZE the lookup key (2026-09-27, pr/ds-v41-consolidation): the
    # caller passes the RAW requested spelling (zai_proxy.py:7533 passes
    # ``original_model``), while the map is keyed by canonical ids. Without this
    # a request for a legacy spelling ("deepseek-v4-flash") would silently miss
    # its fallback chain. Mirrors _is_known_external_model()'s canonicalize-first
    # rule (single source of truth: flat_router.canonicalize_model).
    try:
        from flat_router import canonicalize_model as _canon
        primary = _canon(primary) or primary
    except Exception:
        pass
    for fb in _load_model_fallbacks().get(primary) or []:
        if not _ok(fb):
            continue
        try:
            from flat_router import select_provider as _sp
            cands = _sp(model=fb, caller_class=caller_class)
        except Exception:
            continue
        if _candidates_deliverable(cands):
            return fb, cands
    # 2026-12-15: dated DeepSeek V4.1 Flash checkpoints (1214/1017) are exact
    # identities — never class-fallback to a sibling snapshot. Tier/Kev
    # resolution already chose the snapshot before dispatch; an explicit
    # request whose snapshot has no deliverable lane must fail/queue (or dial
    # its own last-resort lane), not be silently served by the other snapshot.
    try:
        from flat_router import DATED_DEEPSEEK_SNAPSHOTS as _dated_ds
        if primary in _dated_ds:
            return None, []
    except Exception:
        pass
    # Class fallback (2026-10-08, operator request): if no static rung is
    # deliverable, pick a healthy sibling from the requested model's tier(s) —
    # "route any model from the class rather than depend on one model id".
    # The classes are model_tiers.yaml's candidate allowlists; see
    # flat_router.class_fallback_models. Kill switch: .disable_class_fallback.
    try:
        from flat_router import (
            select_provider as _sp,
            class_fallback_models as _cfm,
        )
        for fb in _cfm(primary, caller_class):
            if not _ok(fb):
                continue
            try:
                cands = _sp(model=fb, caller_class=caller_class)
            except Exception:
                continue
            if _candidates_deliverable(cands):
                return fb, cands
    except Exception:
        pass
    return None, []


_CODEX_DRAIN_BUDGET = None


def _codex_drain_budget(cfg):
    """Lazy per-hour budget for the Codex drain fallback.

    Rebuilds when the configured cap changes, so a config edit takes effect on
    the next request without a restart.
    """
    global _CODEX_DRAIN_BUDGET
    cap = int(cfg.get("max_per_hour") or 0)
    if _CODEX_DRAIN_BUDGET is None or _CODEX_DRAIN_BUDGET.max_per_hour != cap:
        from src.drain_fallback import HourlyBudget
        _CODEX_DRAIN_BUDGET = HourlyBudget(cap)
    return _CODEX_DRAIN_BUDGET


def _last_resort_candidates(cands, limit: int = 2) -> list:
    """Rank the priced-out (+∞) lanes best-first for a bounded last-resort dial.

    D-138: a +∞ price is a *soft* "route around" signal, not a delist. When
    EVERY lane for a model prices to +∞ the pool is priced out, not truly down,
    so returning 503 immediately is a hard delist in disguise — exactly the
    2026-09-16 "all providers exhausted (flat router)" 503 where all paid lanes
    were skipped and only the quota-dead ollama lanes were dialed. Rank the
    skipped lanes by underlying health/funding and return the top `limit` names
    to dial anyway; the per-request candidate budget still bounds the cost of a
    genuinely dead lane.

    Ordering: probe+key healthy and funded first, then key-healthy, then the
    rest. No-key and explicitly disabled lanes are never dialed. Never raises.
    """
    ranked: list[tuple[int, str]] = []
    for c in cands or []:
        if getattr(c, "name", "fallback") == "fallback" \
                or getattr(c, "dispatch_fn", None) is None:
            continue
        try:
            import flat_router as _fr
            probe_ok = not _fr._probe_says_unhealthy(c.name)
            key_ok = bool(_fr._is_key_healthy(c.name))
            funded = bool(_fr._is_provider_funded(c.name))
            disabled = bool(_fr._is_manually_disabled(c.name))
            has_key = bool(getattr(_fr, "_lane_has_key",
                                   lambda _n: True)(c.name))
        except Exception:
            probe_ok = key_ok = funded = True
            disabled = False
            has_key = True
        # Two hard exclusions only: a lane with NO key (friend, deepinfra) can
        # only ever dispatch_fail, and an explicitly disabled lane must stay off
        # even as a last resort (the anti-503 path is not an operator opt-out
        # bypass). Probe-dead/unfunded-but-keyed lanes remain eligible for the
        # bounded last-resort dial, preserving the D-138 anti-503 path.
        if not has_key or disabled:
            continue
        if probe_ok and key_ok and funded:
            tier = 0
        elif key_ok:
            tier = 1
        else:
            tier = 2
        ranked.append((tier, c.name))
    ranked.sort()
    return [n for _, n in ranked[:max(0, int(limit))]]


_ADMIT_WAIT_S = float(os.environ.get("ROUTER_ADMIT_WAIT_S", "8") or 8)


def _acquire_slot(name: str, caller_class: str, deadline: float) -> str:
    """Reserve a dispatch slot, smoothing bursts instead of failing them.

    The concurrency cap exists to stop a burst hammering a provider into a 429.
    Returning False from :func:`router_state.admit` and *skipping* the lane made
    a saturated pool surface as ``all providers exhausted (… :cap)`` 503s — the
    exact error the operator kept seeing while every lane was healthy. So:

      * free slot            -> reserve it ("ok")
      * sold traffic at cap  -> "shed" (sold load is allowed to fail)
      * internal at cap      -> wait briefly for a slot, then force it ("ok")

    ``caller_class == "internal"`` is never gated, matching the sold-gate design.
    """
    if _router_state.admit(name):
        return "ok"
    if caller_class == "sold":
        return "shed"
    waited = 0.0
    while waited < _ADMIT_WAIT_S and time.time() < deadline:
        time.sleep(0.05)
        waited += 0.05
        if _router_state.admit(name):
            return "ok"
    # Saturated: exceed the soft cap rather than 503 internal work.
    _router_state.admit(name, force=True)
    return "ok"



# ── z.ai key health tracker ─────────────────────────────────────────────────
# Same pattern as _provider_health, but for z.ai keys. When a key returns
# an empty response or 429, it's marked exhausted with BINARY EXPONENTIAL
# BACKOFF: each consecutive failure doubles the retry-after delay (capped
# at 1 hour). best_key() skips exhausted keys. When both are exhausted,
# the proxy fails over to external providers (PPQ/OpenRouter).
#
# Manual override: drop a flag file ~/.hermes/bot/.key_disabled_<name> to
# force a key to be treated as unhealthy (e.g. a cancelled subscription).
# Re-enable with: rm ~/.hermes/bot/.key_disabled_<name>
#
# OPERATOR TOUCH PATH (P1, self-healing disable policy): when placing a flag
# by hand, also write the companion sidecar so auto-clear logic can tell a
# deliberate operator disable from an auto-placed one:
#   touch ~/.hermes/bot/.key_disabled_<name>
#   python3 -c "import zai_proxy as z; z._write_disable_meta('<name>', 'operator', 'manual')"
# The sidecar is NEVER the gate — .key_disabled_<name> remains authoritative.
# A flag with no sidecar is treated as operator (legacy/unclassified) and is
# never auto-cleared.

# Exponential backoff ramp for QUOTA-EXHAUSTION failures (429 / empty response).
# Spec: 2s→4s→8s→16s→32s→60s (capped). A single 429 blocks a key for only 2s so
# the other key / external failover covers traffic immediately; repeated 429s
# escalate up to the 60s cap.
# Extended for high failure counts: after 6 consecutive exhaustions, the key is
# clearly quota-exhausted (not transient). Backoff escalates to 5min (11-20
# failures) then 15min (21+) to stop retry storms on keys that take hours to
# reset. This prevents the ollama_cloud_2 scenario (79 consecutive 60s retries).
_BACKOFF_SEQUENCE = (2, 4, 8, 16, 32, 60)
_BACKOFF_HIGH_THRESHOLD = 6     # failures beyond _BACKOFF_SEQUENCE length
_BACKOFF_HIGH_SECONDS = 300     # 5 min for failures 7-20
_BACKOFF_VERY_HIGH_THRESHOLD = 20  # failures beyond this → 15 min
_BACKOFF_VERY_HIGH_SECONDS = 900   # 15 min for 21+ failures

# Dead key (401/403) — auth failure, likely revoked/cancelled. Flat 1h: a dead
# key will not recover by retrying quickly, so park it for an hour.
_DEAD_KEY_BACKOFF_SECONDS = 3600

# Upstream server error (500/502/503/504) — transient, not the key's fault.
# Medium flat backoff.
_SERVER_ERROR_BACKOFF_SECONDS = 30

# Log a KEY_DEAD anomaly after this many consecutive failures of any type —
# surfaces persistently-failing keys (e.g. a cancelled subscription) to dashboards.
_KEY_DEAD_THRESHOLD     = 7

_zai_key_health: dict[str, dict] = _router_state.zai_key_health


def _disabled_flag_path(name: str) -> Path:
    """Filesystem flag path used to manually disable key *name*."""
    return Path.home() / ".hermes" / "bot" / f".key_disabled_{name}"


def _disabled_meta_path(name: str) -> Path:
    """Companion sidecar path for a disable flag: ``.key_disabled_<name>.meta``.

    The sidecar records *who* placed the flag (``auto`` vs ``operator``) so
    auto-clear logic can refuse to touch a deliberate operator disable. It is
    NEVER the authoritative gate — ``.key_disabled_<name>`` remains that. A
    missing sidecar means the flag predates the marker (legacy/unclassified).
    """
    return Path(str(_disabled_flag_path(name)) + ".meta")


def _write_disable_meta(name: str, placed_by: str, reason: str,
                        expiry: float | None = None) -> None:
    """Write the ``.key_disabled_<name>.meta`` sidecar for key *name*.

    ``placed_by`` is ``"auto"`` (placed by exhaustion/backoff/auto-kill logic)
    or ``"operator"`` (deliberate manual disable). ``expiry`` is an optional
    epoch-seconds time bound for auto-placed flags (mirrors the ollama paywall
    window). Never raises — a sidecar write failure must not break routing.
    """
    try:
        meta = {
            "placed_by": placed_by,
            "placed_at": time.time(),
            "reason": reason,
            "expiry": expiry,
        }
        p = _disabled_meta_path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(meta))
    except Exception:
        pass


def _read_disable_meta(name: str) -> dict | None:
    """Read the ``.key_disabled_<name>.meta`` sidecar, or None if absent/invalid.

    Returns a dict with keys ``placed_by``, ``placed_at``, ``reason``,
    ``expiry``. A missing or corrupt sidecar returns None (legacy flag →
    treated as operator for auto-clear safety). Never raises.
    """
    try:
        p = _disabled_meta_path(name)
        if not p.exists():
            return None
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            return None
        return data
    except Exception:
        return None


def _disable_placed_by(name: str) -> str | None:
    """Classify how a disable flag for *name* was placed.

    Returns ``"auto"``, ``"operator"``, ``"unclassified"`` (flag exists but no
    sidecar — legacy, treated as operator for safety but surfaced as suspect),
    or ``None`` when no flag exists. Never raises.
    """
    if not _is_manually_disabled(name):
        return None
    meta = _read_disable_meta(name)
    if meta is None:
        return "unclassified"
    return meta.get("placed_by", "unclassified")


# ── Ollama Cloud paywall flag (G1/G2) ───────────────────────────────────────
# Ollama signals quota exhaustion on the largest plan as 403 "requires a
# subscription" — NOT 429 — and the quota tracker's LOCAL token counting
# can't see the server-side weekly window. The 403 handler arms this file
# with the next Monday-00:00-UTC reset (minus probe margin). While fresh:
#   * _is_key_healthy('ollama_cloud') → False (skip round-trips)
#   * quota state used_pct=100 → quota_pressure +inf (price-level avoidance)
_OLLAMA_PAYWALL_FLAG = Path.home() / ".hermes" / "bot" / ".ollama_exhausted_until"

# Per-key paywall flag paths. Key #1 keeps the historical filename (no
# migration needed); key #2 gets its own suffix. Looked up by key_name.
_OLLAMA_PAYWALL_FLAGS: dict[str, Path] = {
    "ollama_cloud": _OLLAMA_PAYWALL_FLAG,
    "ollama_cloud_2": Path.home() / ".hermes" / "bot" / ".ollama_exhausted_until_2",
    "ollama_cloud_4": Path.home() / ".hermes" / "bot" / ".ollama_exhausted_until_4",
}


def _next_monday_utc(now: float | None = None) -> float:
    """Next Monday 00:00 UTC strictly after *now* (86400*4 probe margin is
    subtracted by the caller, not here)."""
    import datetime as _dt
    now = now if now is not None else time.time()
    d = _dt.datetime.fromtimestamp(now, tz=_dt.timezone.utc)
    days_ahead = (7 - d.weekday()) % 7  # Monday=0
    if days_ahead == 0 and d.time() == _dt.time(0, 0):
        days_ahead = 7
    nxt = (d + _dt.timedelta(days=days_ahead)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return nxt.timestamp()


def _arm_ollama_paywall_flag(key_name: str = "ollama_cloud") -> float:
    """Arm the per-key paywall flag until next Monday 00:00 UTC minus a 4h
    probe margin. Returns the armed expiry. Never raises."""
    try:
        until = _next_monday_utc() - 4 * 3600
        flag = _OLLAMA_PAYWALL_FLAGS.get(key_name, _OLLAMA_PAYWALL_FLAG)
        flag.write_text(str(until))
        return until
    except Exception:
        return 0.0


def _ollama_paywall_active(key_name: str = "ollama_cloud") -> bool:
    """True while the per-key persisted paywall flag is fresh. Never raises."""
    try:
        flag = _OLLAMA_PAYWALL_FLAGS.get(key_name, _OLLAMA_PAYWALL_FLAG)
        if not flag.exists():
            return False
        return time.time() < float(flag.read_text().strip())
    except Exception:
        return False


# ── Time-bound auto-clear for AUTO-placed flags (P2, t_a653c1b3) ─────────────
# P1 gave an auto-placed flag a companion sidecar; P2 gives it a TIME BOUND.
# An auto-placed flag is armed with expiry = next Monday 00:00 UTC - 4h (the
# ollama-paywall window, see _arm_ollama_paywall_flag) and is unlinked — flag
# AND sidecar — once that bound has passed, so a lane benched during an
# incident self-heals after a full quota window even if no recovery probe ever
# runs (the 2026-09-08 incident: 4 scripted ollama flags killed every ollama
# lane for 2+ days while the account sat at 96% headroom).
#
# The sidecar is the guard that makes the bound safe: ONLY placed_by=auto is
# ever cleared. Operator-placed flags, legacy flags with no sidecar, and any
# flag whose bound is missing/non-positive/malformed are LEFT ALONE
# (fail-safe). The whole path fails harmless — an error in the expiry check
# must never change a routing decision.
_DISABLE_EXPIRY_MARGIN_S = 4 * 3600   # probe margin before the Monday reset


def _disable_expiry(now: float | None = None) -> float:
    """Expiry for an AUTO-placed disable flag: next Monday 00:00 UTC - 4h.

    Mirrors the ollama paywall horizon (``_arm_ollama_paywall_flag``). Returns
    +inf (never expires) when the horizon cannot be computed — fail-safe: an
    uncomputable bound must never be able to clear a flag. Never raises.
    """
    try:
        return _next_monday_utc(now) - _DISABLE_EXPIRY_MARGIN_S
    except Exception:
        return float("inf")


def _place_auto_disable(name: str, reason: str,
                        now: float | None = None) -> float:
    """Place an AUTO disable flag for *name* with a time bound.

    Touches the authoritative ``.key_disabled_<name>`` gate and writes the P1
    sidecar with ``placed_by="auto"`` and ``expiry=_disable_expiry(now)``.
    Returns the expiry written. Never raises: if the sidecar cannot be written
    the flag reads as legacy/unclassified and is simply never auto-cleared
    (safe direction), so a placement failure can never break the caller.
    """
    try:
        expiry = _disable_expiry(now)
        flag = _disabled_flag_path(name)
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
        _write_disable_meta(name, "auto", reason, expiry)
        return expiry
    except Exception:
        return float("inf")


def _auto_clear_expired_disable(name: str, now: float | None = None) -> bool:
    """Unlink an AUTO-placed flag whose time bound has passed.

    Returns True only when the flag was in force and is now cleared (flag +
    sidecar removed). OPERATOR-placed flags, legacy flags with no sidecar, and
    flags whose ``expiry`` is absent, non-positive, non-numeric or malformed
    are never cleared. Never raises.
    """
    try:
        flag = _disabled_flag_path(name)
        if not flag.exists():
            return False
        meta = _read_disable_meta(name)
        if meta is None:
            return False                        # legacy ⇒ treat as operator
        if str(meta.get("placed_by", "")).lower() != "auto":
            return False                        # operator ⇒ never auto-clear
        expiry = meta.get("expiry")
        if expiry is None or isinstance(expiry, bool):
            return False                        # no usable bound ⇒ keep
        try:
            expiry_f = float(expiry)
        except (TypeError, ValueError):
            return False                        # unparseable bound ⇒ keep
        if expiry_f <= 0:
            return False                        # non-positive ⇒ no real bound
        if (time.time() if now is None else now) < expiry_f:
            return False                        # still inside the window
        flag.unlink(missing_ok=True)
        _disabled_meta_path(name).unlink(missing_ok=True)
        return True
    except Exception:
        return False


# Install the clear into the shared funnel (router_state), which flat_router
# also delegates to, so an expired auto flag stops gating EVERYWHERE — not only
# on the zai_proxy read paths below. A process that never imported this module
# leaves the flag authoritative (conservative), and the hook failing is
# swallowed inside router_state.is_manually_disabled (fail-open).
try:
    _router_state.set_expiry_clear_hook(_auto_clear_expired_disable)
except Exception:
    pass


# ── Probe-driven paywall disarm (t_30dde4c7 prong b) ────────────────────────
# The persisted 403-paywall flag is armed until a next-Monday-00:00-UTC horizon,
# which is only an APPROXIMATION of the real pool reset: ollama's weekly window
# is a rolling 7 days anchored at the subscription start, and the monthly-budget
# pool is MONTHLY. A key benched by the flag therefore stayed benched for days
# after the server pool had already reset — the same stale-health livelock this
# task removes, one level down (the flag is consulted FIRST in _is_key_healthy,
# so clearing the in-memory backoff alone is not enough).
# _recover_ollama_stale_backoffs now disarms the flag as soon as a FRESH server
# probe proves the pool is no longer exhausted.
#
# Anti-thrash guard: a 403 "requires a subscription" body is emitted BOTH for
# quota exhaustion (pool resets) and for a lapsed/cancelled plan (never resets),
# and /api/usage only reports usage fractions — it cannot tell them apart. A
# genuine reset heals on the first disarm; a lapsed plan simply re-arms on the
# next 403 and a genuinely dead pool would flap forever. So cap probe-driven
# disarms per key per 24h and then leave the flag to expire on its own horizon.
_OLLAMA_PAYWALL_DISARM_LIMIT = 3
_OLLAMA_PAYWALL_DISARM_WINDOW_S = 24 * 3600
_ollama_paywall_disarms: dict[str, list] = {}


def _ollama_paywall_disarm_allowed(key_name: str,
                                   now: float | None = None) -> bool:
    """True while *key_name* is still under the probe-disarm cap.

    Prunes the per-key disarm history to the trailing 24h window and compares
    against _OLLAMA_PAYWALL_DISARM_LIMIT. Fail-CLOSED (False) on error: a
    bookkeeping failure must never authorise unbounded disarms.
    """
    try:
        _now = time.time() if now is None else now
        _hist = [t for t in _ollama_paywall_disarms.get(key_name, [])
                 if _now - t < _OLLAMA_PAYWALL_DISARM_WINDOW_S]
        _ollama_paywall_disarms[key_name] = _hist
        return len(_hist) < _OLLAMA_PAYWALL_DISARM_LIMIT
    except Exception:
        return False


def _disarm_ollama_paywall_flag(key_name: str = "ollama_cloud") -> bool:
    """Remove the persisted paywall flag after a probe proved the pool reset.

    Returns True when a flag was actually removed. Counts against the
    anti-thrash cap. Never raises.
    """
    try:
        flag = _OLLAMA_PAYWALL_FLAGS.get(key_name, _OLLAMA_PAYWALL_FLAG)
        existed = flag.exists()
        flag.unlink(missing_ok=True)
        _ollama_paywall_disarms.setdefault(key_name, []).append(time.time())
        return existed
    except Exception:
        return False


def _is_manually_disabled(name: str) -> bool:
    """True iff ~/.hermes/bot/.key_disabled_<name> is in force.

    P2 (t_a653c1b3): an AUTO-placed flag past its time bound is cleared here
    first, so the bound actually heals routing on this read path too. The clear
    never raises; if it did, the flag stays authoritative (fail-open).

    Delegates to router_state so the file-flag gate is identical everywhere
    (lightweight, no logging; fails OPEN)."""
    try:
        if _auto_clear_expired_disable(name):
            return False
    except Exception:
        pass
    return _router_state.is_manually_disabled(name)


def _upstream_timeout() -> float:
    """Per-request upstream inference timeout (seconds).

    D-140++: a hardcoded 180s made a large-context prefill stall hang the caller
    for ~3 minutes before failing. Env-tunable (``ROUTER_UPSTREAM_TIMEOUT_S``,
    default 60) so ops can shorten it without a code change; a stall now fails
    fast and feeds the D-138 delivery signal so the router routes around it.
    """
    try:
        return max(5.0, float(os.environ.get("ROUTER_UPSTREAM_TIMEOUT_S", "60") or 60))
    except (TypeError, ValueError):
        return 60.0


def _is_empty_completion(buf: bytes) -> bool:
    """True if a 200 completion has no content and no tool-calls.

    Reasoning models (DeepSeek V4.x) can emit only reasoning and stop at
    max_tokens, yielding `content:""` with `finish_reason:"length"`. Treat that
    as a soft miss: price the lane up and let the retry route elsewhere, rather
    than surfacing an empty turn.
    """
    try:
        obj = json.loads(buf.decode("utf-8", "ignore"))
        msg = (obj.get("choices") or [{}])[0].get("message") or {}
        content = (msg.get("content") or "").strip()
        tool_calls = msg.get("tool_calls")
        return (not content) and (not tool_calls)
    except Exception:
        return False


def _backoff_for_failure(failure_count: int) -> float:
    """Exponential backoff (seconds) for the Nth consecutive *exhaustion* failure
    (1-indexed): returns 2,4,8,16,32,60 for failures 1-6, then 300 (5min) for
    failures 7-20, then 900 (15min) for 21+. This prevents retry storms on
    quota-exhausted keys that take hours to reset."""
    if failure_count <= 0:
        return 0.0
    if failure_count > _BACKOFF_VERY_HIGH_THRESHOLD:
        return float(_BACKOFF_VERY_HIGH_SECONDS)
    if failure_count > _BACKOFF_HIGH_THRESHOLD:
        return float(_BACKOFF_HIGH_SECONDS)
    idx = min(failure_count - 1, len(_BACKOFF_SEQUENCE) - 1)
    return float(_BACKOFF_SEQUENCE[idx])


def _ensure_anomaly_table() -> None:
    """Ensure the anomaly_events table exists. Swallows all errors.

    Uses the SHARED monitoring schema (severity/category/title/detail) that the
    bot's anomaly detector also writes to. On systems where the table already
    exists this is a defensive no-op (CREATE IF NOT EXISTS)."""
    try:
        _usage_db().execute(
            "CREATE TABLE IF NOT EXISTS anomaly_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "ts REAL NOT NULL,"
            "severity TEXT NOT NULL,"
            "category TEXT NOT NULL,"
            "title TEXT,"
            "detail TEXT,"
            "alerted INTEGER DEFAULT 0,"
            "resolved INTEGER DEFAULT 0)")
        _usage_db().execute(
            "CREATE INDEX IF NOT EXISTS idx_anomaly_ts ON anomaly_events(ts)")
    except Exception:
        pass


def _log_anomaly(severity: str, category: str, title: str,
                 detail: str, key_name: str | None = None) -> None:
    """Insert one row into the shared anomaly_events table.

    Writes to the monitoring schema (severity/category/title/detail). ``detail``
    is stored as a JSON object so dashboards can parse key_name + extras.
    Swallows all errors.
    """
    try:
        _ensure_anomaly_table()
        payload: dict = {"detail": detail}
        if key_name is not None:
            payload["key_name"] = key_name
        _usage_db().execute(
            "INSERT INTO anomaly_events (ts, severity, category, title, detail) "
            "VALUES (?,?,?,?,?)",
            (time.time(), severity, category, title, json.dumps(payload)))
    except Exception:
        pass


def _garbage_check(provider, model, resp_bytes, request_body=None,
                   prompt_tokens: int = 0, completion_tokens: int = 0,
                   duration_ms=None) -> None:
    """Content-quality garbage check on a DELIVERED successful response.

    Detects degenerate outputs (repetition, mojibake, empty-on-200, bad JSON,
    gibberish, oversized) via garbage_detector, records a strike for
    market-based routing backoff (flat router price multiplier) + a ledger
    entry for visibility — INCLUDING manager↔worker traffic the operator
    never sees. Pass-through: never alters delivery, never raises.
    Alert-once per window via _log_anomaly (MODEL_GARBAGE)."""
    try:
        import garbage_detector
        info = garbage_detector.report_success_response(
            provider=provider, model=model, resp_bytes=resp_bytes,
            request_body=request_body, prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens, duration_ms=duration_ms)
        if info and info.get("first_in_window"):
            _log_anomaly(
                "WARN", "MODEL_GARBAGE",
                f"Garbage output from {info.get('provider')}/{info.get('model')}",
                f"reason={info.get('reason')} "
                f"strikes={info.get('strikes_in_window')} "
                f"mult={'inf' if info.get('price_mult') == float('inf') else info.get('price_mult')} "
                f"completion_tokens={info.get('completion_tokens')} "
                f"snippet={info.get('snippet', '')[:200]}",
                key_name=str(info.get("provider")))
    except Exception:
        pass


def _is_key_healthy(name: str) -> bool:
    """Check if a z.ai key has quota remaining.

    Returns False immediately if a manual-disable flag file exists:
        ~/.hermes/bot/.key_disabled_<name>
    Re-enable by removing the file, e.g.:
        rm ~/.hermes/bot/.key_disabled_ours
    """
    # G2: Ollama paywall flag — skip round-trips while the largest plan is
    # quota-exhausted (403) until the Monday reset. Per-key since 2026-08-23
    # (ollama_cloud_2 has its own flag file).
    if name in _OLLAMA_PAYWALL_FLAGS and _ollama_paywall_active(name):
        return False
    # Manual disable via flag file — checked first, overrides everything.
    # P2 (t_a653c1b3): routed through the shared gate so an AUTO-placed flag
    # past its time bound is cleared (flag + sidecar) instead of benching the
    # lane forever.
    try:
        if _is_manually_disabled(name):
            _log_key_decision(chosen_key=None,
                              reason=f"manually_disabled_{name}")
            return False
    except Exception:
        pass

    h = _zai_key_health.get(name)
    if not h or h.get("healthy", True):
        return True
    return time.time() >= h.get("retry_after", 0)


def _parse_opencode_reset_seconds(text: str | None) -> float | None:
    """Parse an upstream 'Resets in N days[/hours/minutes]' message → seconds.

    Used by the opencode_go 429 path so the backoff matches the REAL reset
    time (e.g. weekly cap → 'Resets in 3 days' → 259200s) instead of the
    flat exponential default. Returns None when nothing parseable is found.
    Never raises.
    """
    if not text:
        return None
    try:
        import re as _re
        m = _re.search(
            r"resets?\s+in\s+"
            r"((?:\d+\s*(?:days?|hours?|hrs?|h|minutes?|mins?|m|"
            r"seconds?|secs?|s)[,\s]*)+)",
            text, _re.IGNORECASE)
        if not m:
            return None
        total = 0.0
        found = False
        for num, unit in _re.findall(
                r"(\d+)\s*(days?|hours?|hrs?|h|minutes?|mins?|m|"
                r"seconds?|secs?|s)", m.group(1), _re.IGNORECASE):
            n = float(num)
            u = unit.lower()
            if u.startswith("day"):
                total += n * 86400.0
            elif u.startswith("hour") or u.startswith("hr") or u == "h":
                total += n * 3600.0
            elif u.startswith("min") or u == "m":
                total += n * 60.0
            else:  # seconds / secs / s
                total += n
            found = True
        if not found or total <= 0:
            return None
        return min(total, 14 * 86400.0)  # sanity cap: 14 days
    except Exception:
        return None


def _mark_key_failure(name: str, error_type: str = "exhausted",
                      retry_after_seconds: float | None = None,
                      detail: str | None = None) -> None:
    """Record one failure for *name* and arm the appropriate backoff window.

    error_type selects the backoff strategy (req 2 — dead-key detection):
      "exhausted" (429 / empty) → exponential ramp 2→60s (req 1)
      "dead"     (401/403)      → flat 1h (key likely revoked)
      "server"   (500/502/503/504) → flat 30s (transient upstream issue)

    retry_after_seconds, when provided (>0), OVERRIDES the computed backoff
    with the upstream-declared reset time (e.g. parsed from a 429
    "Resets in N days" body). Capped at 14 days.

    detail (t_ec4ad19d), when provided, is the *cause* of the failure —
    "RuntimeError: boom" / "HTTP 503" / "RemoteDisconnected: Remote end closed
    connection without response". The calls used to swallow the exception and
    latch the lane with no trace at all: `journalctl -u zai-proxy | grep ours`
    returned zero lines while the lane kept failing (measured 2026-09-23).
    The cause now lands in the journal line AND in the anomaly_events detail,
    so a latch is attributable after the fact.

    Bumps the consecutive-failure counter (reset on success), mirrors the new
    state to the ``key_health`` table (req 4), and logs backoff/KEY_DEAD
    anomalies for dashboards. Never raises — a logging failure must never break
    a proxied request."""
    try:
        now = time.time()
        _record_delivery(name, False)  # D-138: feeds price-only delivery health
        prev = _zai_key_health.get(name, {})
        prev_healthy = prev.get("healthy", True)
        failures = int(prev.get("consecutive_failures", 0)) + 1

        # Track health transition: available → unavailable
        if prev_healthy:
            _key_down_since[name] = now
            _key_alerted.pop(name, None)  # new down period, allow re-alert
        if error_type == "dead":
            backoff = _DEAD_KEY_BACKOFF_SECONDS
        elif error_type in ("server", "dispatch_fail"):
            backoff = _SERVER_ERROR_BACKOFF_SECONDS
        else:  # "exhausted" — 429 / empty response
            backoff = _backoff_for_failure(failures)
        if retry_after_seconds is not None:
            try:
                _parsed_reset = float(retry_after_seconds)
                if _parsed_reset > 0:
                    backoff = min(_parsed_reset, 14 * 86400.0)
            except Exception:
                pass
        retry_after = now + backoff
        disabled = _is_manually_disabled(name)
        _zai_key_health[name] = {
            "healthy": False,
            "last_empty": now,
            "retry_after": retry_after,
            "consecutive_failures": failures,
            "backoff_seconds": backoff,
            "last_error_type": error_type,
            "last_error_detail": detail,
            "last_failure_ts": now,
            "backoff_until": retry_after,
            "disabled_manually": disabled,
        }
        # Mirror per-key state to the key_health table (req 4 — circuit breaker
        # state: failure_count, last_failure_ts, last_error_type, backoff_until,
        # disabled_manually). _log_key_health is defined near the other _log_*
        # helpers below; forward reference is resolved at call time.
        _log_key_health(name, _zai_key_health[name])
        # t_ec4ad19d: one journal line per failure so a lane going dark is
        # attributable from `journalctl -u zai-proxy` alone — the two dispatch
        # sites used to swallow the exception (zero `ours` lines over hours
        # while the lane kept failing). Failures are rare; not a firehose.
        print(f"[key-health] {name} {error_type} failure #{failures} "
              f"(backoff {backoff:.0f}s)"
              + (f" — {detail}" if detail else ""), flush=True)
        # Anomaly logging (dashboard visibility). _log_anomaly signature is
        # (severity, category, title, detail, key_name=None) — the logger
        # JSON-encodes detail+key_name into the shared anomaly_events table.
        _anomaly_detail = f"backoff {backoff}s; error_type={error_type}"
        if detail:
            _anomaly_detail += f"; detail={detail}"
        _log_anomaly("WARN", "key_backoff",
                     f"{name} {error_type} failure #{failures}",
                     _anomaly_detail,
                     key_name=name)
        # A definitive auth failure means the key is dead right now — surface it
        # immediately rather than waiting for the N-failure threshold.
        if error_type == "dead":
            _log_anomaly("CRITICAL", "KEY_DEAD",
                         f"{name} marked dead (auth failure 401/403)",
                         f"backoff {_DEAD_KEY_BACKOFF_SECONDS}s; error_type=dead",
                         key_name=name)
        elif failures == _KEY_DEAD_THRESHOLD:
            if error_type == "exhausted":
                _log_anomaly("WARN", "QUOTA_EXHAUSTED",
                             f"{name} reached {failures} consecutive quota-exhaustion failures",
                             f"backoff {backoff}s; transient — will recover on window reset",
                             key_name=name)
            else:
                _log_anomaly("CRITICAL", "KEY_DEAD",
                             f"{name} reached {failures} consecutive failures",
                             f"backoff {backoff}s; likely dead",
                             key_name=name)
    except Exception:
        pass


def _mark_key_exhausted(name: str) -> None:
    """Backward-compat shim — record a quota-exhaustion failure (429 / empty).

    Preserved so existing call sites (and the ollama_cloud 429 path) keep
    working; routes into the circuit breaker with error_type='exhausted'."""
    _mark_key_failure(name, error_type="exhausted")


def _mark_key_dead(name: str) -> None:
    """Record an auth failure (401/403) — long flat backoff, key may be revoked."""
    _mark_key_failure(name, error_type="dead")


def _mark_key_server_error(name: str, detail: str | None = None) -> None:
    """Record a 5xx upstream error — medium flat backoff (not the key's fault).

    detail (t_ec4ad19d) carries the cause (exception type+message, or
    "HTTP 503") into the journal line and the anomaly_events detail. The
    backoff semantics are unchanged (flat 30s via _SERVER_ERROR_BACKOFF_SECONDS).
    """
    _mark_key_failure(name, error_type="server", detail=detail)


def _mark_key_healthy(name: str) -> None:
    """Mark a key healthy (successful response) and reset its failure counter.

    Resets consecutive_failures to 0 so the next exhaustion starts fresh from
    the minimum backoff. A manually-disabled key is kept disabled even on a
    success — the flag file is the operator's explicit override and is not
    auto-cleared here (remove the file to re-enable). Mirrors the reset to the
    key_health table. Never raises."""
    try:
        disabled = _is_manually_disabled(name)
        _record_delivery(name, True)  # D-138: feeds price-only delivery health
        prev = _zai_key_health.get(name, {})
        _zai_key_health[name] = {
            "healthy": not disabled,
            "consecutive_failures": 0,
            "last_error_type": None,
            "last_failure_ts": prev.get("last_failure_ts", 0),
            "backoff_until": 0 if not disabled else prev.get("backoff_until", 0),
            "backoff_seconds": 0,
            "disabled_manually": disabled,
            # legacy fields
            "last_empty": prev.get("last_empty", 0),
            "retry_after": 0 if not disabled else prev.get("retry_after", 0),
        }
        _log_key_health(name, _zai_key_health[name])
        # Track recovery transition: unavailable → available
        if name in _key_down_since:
            down_duration = time.time() - _key_down_since.pop(name)
            _key_alerted.pop(name, None)
            _log_anomaly("INFO", "KEY_RECOVERED",
                         f"{name} recovered after {down_duration/60:.0f}min",
                         f"down_since={time.ctime(_key_down_since.get(name, 0))}",
                         key_name=name)
    except Exception:
        pass


# `_mark_unfunded` / `_mark_funded` are owned by router_state (imported at the
# top of this module) so the funding signal is shared with flat_router's price
# gate. They must NOT be redefined here — a local definition would shadow the
# shared alias and re-introduce the split-brain.


def _dialable_cost(cost) -> bool:
    """Whether a candidate at *cost* should be dialed (D-138 / §32.11).

    A candidate priced to **+inf** is unreachable (unfunded, in backoff, breaker
    tripped, or probe-excluded). It sorts last, but must be **skipped rather than
    tried** — otherwise the router keeps dialing an unfunded lane (e.g.
    deepinfra/openrouter returning 402 on inference while their /models probe
    stays healthy) and can 503 a request before reaching a funded lane.
    """
    if cost is None:
        return True  # unpriced fallback candidate — not an exclusion
    try:
        return math.isfinite(float(cost))
    except (TypeError, ValueError):
        return True


_measured_rate_cache: dict = {"rates": None, "ts": 0.0}


def _get_measured_rate(provider: str, model: str) -> float | None:
    """Return the latest measured $/M rate from the measured_rates table.

    Source: routstr_probe.py (daily 03:00 crontab) sends a fixed prompt
    through each Cashu provider, records the wallet balance delta, and
    computes sats/M → USD/M. Also seeded from published sats_pricing
    (verified against actual wallet burn). 5-min in-memory cache; returns
    None if no measurement <24h old, so _get_provider_cost falls through
    to catalog-based estimation.
    """
    if time.time() - _measured_rate_cache["ts"] < 300 and _measured_rate_cache["rates"] is not None:
        rates = _measured_rate_cache["rates"]
    else:
        try:
            c = sqlite3.connect(f"file:{USAGE_DB}?mode=ro", uri=True, timeout=3)
            c.row_factory = sqlite3.Row
            cutoff = time.time() - 86400
            rows = c.execute(
                "SELECT provider, model, usd_per_M FROM measured_rates "
                "WHERE measured_at > ? AND usd_per_M IS NOT NULL "
                "ORDER BY measured_at DESC", (cutoff,)).fetchall()
            c.close()
            rates = {}
            for r in rows:
                key = (r["provider"], r["model"])
                if key not in rates:
                    rates[key] = r["usd_per_M"]
            _measured_rate_cache["rates"] = rates
            _measured_rate_cache["ts"] = time.time()
        except Exception:
            return None
    return _measured_rate_cache["rates"].get((provider, model))


def _compute_model_burn_share(provider: str, model: str,
                               window_s: float = 3600.0) -> float:
    """Compute model's share of a provider's token burn in the last window.

    Returns a float in [0.0, 1.0]: what fraction of the provider's total
    tokens in the window came from this model. Used by the flat router's
    per-model pressure formula: when a provider's quota is depleting,
    models contributing the most burn get penalized first (pushed to
    alternative providers). Cached for _MODEL_BURN_CACHE_TTL seconds.
    """
    global _model_burn_cache, _model_burn_cache_ts
    try:
        now = time.time()
        if now - _model_burn_cache_ts < _MODEL_BURN_CACHE_TTL:
            prov_cache = _model_burn_cache.get(provider, {})
            return prov_cache.get(model, 0.0)

        # Query api_calls for per-model token counts in the window
        since = now - window_s
        rows = _usage_db().execute(
            "SELECT model, SUM(total_tokens) as tokens "
            "FROM api_calls WHERE key_name=? AND ts>? AND total_tokens>0 "
            "GROUP BY model", (provider, since)).fetchall()
        total = sum(r[1] for r in rows) if rows else 0
        prov_cache = {}
        if total > 0:
            for r in rows:
                prov_cache[r[0]] = r[1] / total
        _model_burn_cache[provider] = prov_cache
        _model_burn_cache_ts = now
        return prov_cache.get(model, 0.0)
    except Exception:
        return 0.0


def _opencode_go_quota_fraction() -> float:
    """Return Go allowance remaining as a fraction [0.0, 1.0].
    1.0 = full allowance, 0.0 = depleted (pay-per-use mode)."""
    try:
        rem = _opencode_go_allowance.get("remaining_usd")
        if rem is None:
            return 1.0  # unknown → optimistic
        return max(0.0, min(1.0, rem / _OPENCODE_GO_INITIAL_ALLOWANCE))
    except Exception:
        return 1.0


# Persisted bench flag (t_5f82cd0f): ~/.hermes/bot/.opencode_go_exhausted_until
# holds the epoch the upstream 429 GoUsageLimitError reset lands on. Needed
# because the routing gate is the in-memory _zai_key_health dict (restart =
# empty = all lanes healthy) — without persistence /quota would flip back to
# included/Infinity after a proxy restart even though the upstream monthly
# limit is still hit, and the lane-wiring-audit (probes upstream directly)
# would re-fire QUOTA_MODEL_DRIFT. Same shape as the ollama paywall
# _ollama_exhausted_until flag: only LONG reset windows get persisted (a
# 429 without a parseable "Resets in N days" hint is a transient throttle —
# the in-memory short backoff alone is correct there).
_OPENCODE_GO_BENCH_FLAG = Path.home() / ".hermes" / "bot" / ".opencode_go_exhausted_until"


def _opencode_go_persist_bench(reset_seconds: float | None) -> None:
    """Persist the upstream-declared exhaustion window to the bench flag.

    Called from the 429 path with the parsed reset hint (e.g. "Resets in 15
    days" → 1296000s, already capped at 14d by _parse_opencode_reset_seconds).
    reset_seconds None/<=0 → write nothing (transient throttle, no known
    window). Never raises."""
    try:
        if reset_seconds is None:
            return
        rs = float(reset_seconds)
        if rs <= 0:
            return
        _OPENCODE_GO_BENCH_FLAG.parent.mkdir(parents=True, exist_ok=True)
        _OPENCODE_GO_BENCH_FLAG.write_text(str(time.time() + rs))
    except Exception:
        pass


def _opencode_go_clear_persisted_bench() -> None:
    """Remove the persisted bench flag — called from the 200-success path so a
    probe-confirmed recovery restores /quota headroom immediately. Never raises."""
    try:
        _OPENCODE_GO_BENCH_FLAG.unlink(missing_ok=True)
    except Exception:
        pass


def _opencode_go_persisted_bench_until() -> float:
    """Epoch the persisted bench flag expires at; 0.0 when absent/stale/garbage.
    Never raises."""
    try:
        if not _OPENCODE_GO_BENCH_FLAG.exists():
            return 0.0
        return float(_OPENCODE_GO_BENCH_FLAG.read_text().strip() or 0.0)
    except Exception:
        return 0.0


def _opencode_go_quota_entry() -> dict:
    """Truthful /quota entry for the opencode_go lane (t_5f82cd0f).

    Replaces the hardcoded "Per-token providers — effectively unlimited" dict
    in _snapshot_quota() that kept reporting ``regime=included,
    remaining=Infinity, used_pct=0.0`` while the lane sat 429-benched for a real
    ``GoUsageLimitError: Monthly usage limit reached. Resets in 15 days``
    (live 2026-09-09: key_health exhausted, backoff_until 2026-09-23). The
    lane-wiring-audit compares /quota against a live probe and correctly flagged
    QUOTA_MODEL_DRIFT — this builder makes /quota tell the same truth the
    upstream API and the circuit breaker already hold.

    Precedence (mirrors how routing actually gates):
      1. ACTIVE circuit-breaker bench (healthy=False AND backoff_until in the
         future) → regime="exhausted", used_pct=100, probe_exhausted=True,
         resets_at = bench expiry. An EXPIRED bench is a historical mirror
         note, not an active bench (the routing gate honours retry_after —
         see the 2026-09-09 oc2 sticky-mirror false-positive).
      2. Allowance depletion (remaining_usd fed by 200-response bodies'
         cost.allowance_remaining_usd): used_pct = depletion fraction of the
         $10/mo initial allowance; remaining/total carry USD figures.
         remaining_usd <= 0 reads as exhausted (pay-per-use threshold).
      3. Neither → legacy included/Infinity shape (full headroom).

    Fail-open: any internal error returns the legacy dict — /quota must never
    break because of this builder. Same probe-truth marker pattern as the
    ollama t_30dde4c7 fix.
    """
    legacy = {"used_pct": 0.0, "remaining": float("inf"), "total": float("inf"),
              "regime": "included", "probe_exhausted": False}
    try:
        entry = dict(legacy)
        # 1. Active bench — in-memory breaker OR persisted upstream window;
        #    the longer window wins (restart clears memory but not the flag).
        h = _zai_key_health.get("opencode_go")
        bench_until = 0.0
        if h and not h.get("healthy", True):
            try:
                bench_until = float(h.get("backoff_until")
                                    or h.get("retry_after") or 0)
            except (TypeError, ValueError):
                bench_until = 0.0
        bench_until = max(bench_until,
                          _opencode_go_persisted_bench_until())
        benched = bench_until > time.time()
        # 2. Allowance cache — best-effort, never authoritative over a bench.
        try:
            rem = _opencode_go_allowance.get("remaining_usd")
        except Exception:
            rem = None
        if rem is not None:
            rem = float(rem)
            entry["used_pct"] = round(
                max(0.0, min(100.0,
                             (1.0 - rem / _OPENCODE_GO_INITIAL_ALLOWANCE) * 100.0)), 2)
            entry["remaining"] = max(0.0, rem)
            entry["total"] = _OPENCODE_GO_INITIAL_ALLOWANCE
        depleted = rem is not None and rem <= 0.0
        if benched or depleted:
            entry["regime"] = "exhausted"
            entry["used_pct"] = 100.0
            entry["remaining"] = 0.0
            entry["probe_exhausted"] = True
            if rem is None:
                entry["total"] = float("inf")
            if benched:
                entry["resets_at"] = bench_until
                entry["error_type"] = (h or {}).get("last_error_type")
        return entry
    except Exception:
        return legacy


def _get_provider_cost(name: str, model_id: str) -> float:
    """Look up the combined cost per 1M tokens for a model on a provider.
    Resolution: per-model rate tables → model_matrix.json → real_price_tracker → PPQ_PRICING.
    Returns 999.0 if unknown."""
    # 1. Per-model rate tables (accurate, verified from provider APIs)
    provider_model = _MODEL_ID_TO_PROVIDER_ID.get(model_id, {}).get(name)
    if provider_model:
        rates = None
        if name == "telnyx":
            rates = _TELNYX_MODEL_RATES.get(provider_model)
            if rates:
                return _telnyx_cache_aware_blended_rate(rates)
        elif name == "openrouter":
            # Config-as-code (pr/or-rates-cac): the deployed
            # or_model_rates.json rows win; the _OPENROUTER_MODEL_RATES seed
            # is the fallback the loader returns when the file is absent.
            rates = _or_model_rates_config().get("models", {}).get(provider_model)
            if rates:
                # Cache-aware when the entry declares a `cached_input` tier
                # (measured OR cache economics), legacy plain blend otherwise.
                if rates.get("cached_input") is not None:
                    return _openrouter_cache_aware_blended_rate(rates)
                return _blended_rate(rates["input"], rates["output"])
        elif name == "ppq":
            rates = _PPQ_MODEL_RATES.get(provider_model)
            if rates:
                return _blended_rate(rates["input"], rates["output"])
        elif name == "neuralwatt":
            rates = NEURALWATT_RATES.get(provider_model) or NEURALWATT_RATES.get(model_id)
            if rates:
                return _blended_rate(rates["input"], rates["output"])
        elif name == "deepseek":
            rates = DEEPSEEK_RATES.get(provider_model) or DEEPSEEK_RATES.get(model_id)
            if rates:
                # DeepSeek has cache_hit pricing — blend with a 60:40 cache-hit ratio
                # (conservative; PAE-6/7 warm-context will push toward 94%).
                blended_input = 0.6 * rates.get("cache_hit", rates["input"]) + 0.4 * rates["input"]
                return _blended_rate(blended_input, rates["output"])
    # 1b. Routstr/routstrd: check MEASURED rates first (ground truth via
    # wallet balance deltas and published sats_pricing, stored in
    # measured_rates table by routstr_probe.py daily at 03:00).
    # Falls through to catalog fetch if no measurement <24h old.
    if name in ("routstr", "routstrd"):
        measured = _get_measured_rate(name, model_id)
        if measured is not None:
            return measured
    if name == "routstr":
        rate = _get_routstr_rates().get(model_id)
        if rate is not None:
            return rate
    elif name == "routstrd":
        rate = _get_routstrd_rates().get(model_id)
        if rate is not None:
            return rate
    # 2. Try model_matrix.json (live pricing)
    try:
        matrix_path = BOT / "model_matrix.json"
        if matrix_path.exists():
            import json as _json
            matrix = _json.loads(matrix_path.read_text())
            key = f"{name}/{model_id}"
            entry = matrix.get("models", {}).get(key, {})
            if entry:
                keys = entry.get("keys", {})
                for k in keys.values():
                    return k.get("cost_per_1m_offpeak", k.get("cost_per_1m_combined", 999.0))
    except Exception:
        pass
    # 3. Try real_price_tracker (measured rates)
    if _rpt_get_rate is not None:
        try:
            tracked = _rpt_get_rate(name, model_id)
            if tracked is not None and tracked < 999.0:
                return tracked
        except Exception:
            pass
    # 4. Last-resort fallback to known pricing
    from model_matrix import PPQ_PRICING
    pricing = PPQ_PRICING.get(model_id, PPQ_PRICING.get(model_id.lower(), (0.14, 0.28)))
    return pricing[0] + pricing[1]

# Model tier map: tier name → model name (cheapest first).
# The X-Model-Tier request header selects one of these tiers to rewrite the
# model field in the proxied request body.  Absent header = no rewrite.
#
# 2026-10-02 (t_a8866a04): re-pointed off the PHANTOM ids glm-4.5-flash /
# glm-4.5-air / glm-4.5. No lane declared them, so any request rewritten to one
# could only ever get a permanent "no lane declares this model (flat router)"
# 503. Every value below is declared by >=1 lane in PROVIDER_MODELS (ratcheted
# by registry-audit.py's task-map check).
MODEL_TIER_MAP: dict[str, str] = {
    "flash": "glm-5.3-flash",   # cheap rung (was glm-4.5-flash — phantom)
    "air":   "glm-5.2",         # mid rung   (was glm-4.5-air   — phantom)
    "mid":   "glm-5.2",
    "heavy": "glm-5.3",
}

# Urgency/task-type → {rung: model} used by the dispatch gate's legacy "chain"
# field. Hoisted to module scope (was a local inside the gate handler) so the
# registry audit can ratchet it: every literal here MUST be declared by >=1 lane
# (t_a8866a04). glm-4.5-flash/glm-4.5-air/glm-4.5 were re-pointed to their
# declared successors.
TASK_TYPE_MODELS: dict[str, dict[str, str]] = {
    "coding":     {"high": "glm-5.3",       "standard": "glm-5.2",       "low": "glm-5.3-flash"},
    "reasoning":  {"high": "glm-5.3",       "standard": "glm-5.2",       "low": "glm-5.3-flash"},
    "chat":       {"high": "glm-5.2",       "standard": "glm-5.2",       "low": "glm-5.3-flash"},
    "simple":     {"high": "glm-5.3-flash", "standard": "glm-5.3-flash", "low": "glm-5.3-flash"},
    "mechanical": {"high": "glm-5.3-flash", "standard": "glm-5.3-flash", "low": "glm-5.3-flash"},
    "research":   {"high": "glm-5.2",       "standard": "glm-5.2",       "low": "glm-5.3-flash"},
    "review":     {"high": "glm-5.3",       "standard": "glm-5.2",       "low": "glm-5.3-flash"},
    "docs":       {"high": "glm-5.3-flash", "standard": "glm-5.3-flash", "low": "glm-5.3-flash"},
}

# ── GET /v1/models advertised catalogue (t_a8866a04) ────────────────────────
# The ids the proxy tells clients exist. Every entry MUST resolve — directly or
# via flat_router.MODEL_ALIASES — to a canonical declared by >=1 lane in
# PROVIDER_MODELS; otherwise a client that picks it hits a PERMANENT 503. The
# handler enforces this with flat_router.is_model_routable() and
# registry-audit.py fails loudly if the rule is ever violated.
# (id, owned_by, context_window)
ADVERTISED_MODELS: tuple[tuple[str, str, int], ...] = (
    ("glm-5.3",                    "zai",      1048576),
    ("glm-5.2",                    "zai",      1048576),
    ("glm-4.5-flash",              "zai",      1048576),  # aliases → glm-5.3-flash
    ("glm-4.5-air",                "zai",      1048576),  # aliases → glm-5.2
    ("kimi-k2.7-code",             "ollama",    262144),
    ("kimi-k3:cloud",              "ollama",    262144),  # aliases → kimi-k3
    ("kimi-k3",                    "telnyx",    262144),
    ("kimi-k3.1-pro",              "numes",    1048576),
    ("minimax-m3:cloud",           "ollama",   1048576),  # aliases → minimax-m3
    ("deepseek/deepseek-v4-flash", "deepseek", 1048576),  # aliases → deepseek/deepseek-flash
    ("deepseek/deepseek-v4-pro",   "deepseek", 1048576),
    # 2026-10-26: the distinct 20261017 snapshot (not an alias of V4.1 Flash).
    ("deepseek/deepseek-v4.1-flash-1017", "openrouter", 1048576),
    # 2026-12-15: the distinct 20261214 snapshot; live via Ollama Cloud.
    ("deepseek/deepseek-v4.1-flash-1214", "ollama", 1048576),
)

# Model → backing quota pool (which pool serves this model's sats_pricing).
MODEL_POOL: dict[str, str] = {
    "glm-5.3":          "ours",
    "glm-5.2":           "ollama_cloud",
    "glm-4.5-flash":    "ollama_cloud",
    "glm-4.5-air":      "ollama_cloud",
    "kimi-k2.7-code":   "ollama_cloud",
    "kimi-k3:cloud":    "ollama_cloud",
    "kimi-k3":          "telnyx",
    "kimi-k3.1-pro":    "numes",
    "minimax-m3:cloud": "ollama_cloud",
    "deepseek/deepseek-v4-flash": "deepseek",
    "deepseek/deepseek-v4-pro":   "deepseek",
    "deepseek/deepseek-v4.1-flash-1017": "openrouter",
    "deepseek/deepseek-v4.1-flash-1214": "ollama_cloud",
}

# ── usage logging DB (separate from response_cache.db) ──────────────────────
USAGE_DB = Path.home() / ".hermes" / "bot" / "zai_usage.db"
# Per-session worker budget (2026-10-29 burn stop). Optional import so a
# partial deploy cannot crash the router; the request path fails open.
try:
    import session_budget as _session_budget
except Exception:  # pragma: no cover - deploy-order safety
    _session_budget = None
_usage_db_conn: sqlite3.Connection | None = None
_usage_db_lock = threading.Lock()

# ── CG-2 price-exposure state (written by collect_price_observations.py) ─────
# JSON {generated_ts, kalman_verdict, capacity_estimates}. Read by
# _build_v1_pricing() for the /v1/pricing endpoint's convergence gate and
# per-key smoothed capacity denominators. Absent file → "unverified" gate.
_PRICING_EXPOSURE_STATE = str(
    Path.home() / ".hermes" / "bot" / ".pricing_exposure_state.json"
)

# ── CG-2 provider config (z.ai fees + entitlement). Points at the MRE repo's
# providers.yaml; overridden in tests. Used by _build_v1_pricing().
PROVIDERS_YAML = str(Path.home() / "merchant-routing-engine" / "config" / "providers.yaml")

quota_cache: dict[str, tuple[list[dict], float]] = {}   # name → (windows, ts)

# ── Phase 2.4: Pace windows for LiveRouter ──────────────────────────────────
# Computed in _refresh_loop() from quota_cache + LiveRouter's ConsumptionKalman
# burn rates. Stored here so best_key() can pass them to select_failover() on
# the next failover call. Thread-safe reads via `lock`.
_pace_windows: dict[str, list[tuple[float, float, float, float, float]]] = {}
lock = threading.Lock()

# ── Shadow mode snapshot helpers ────────────────────────────────────────────
def _ppq_quota_snapshot() -> dict:
    """quota_state['ppq'] from the latest collected PPQ credit balance (P3-PPQ).

    Delegates to the extracted ``ppq_quota_entry`` (reads provider_balances in
    api_burn.db). Cold-start contract: no/stale row → ``{}`` (passes through)
    so LiveRouter's ``_compute_ppq_pressure`` applies conservative
    ``cold_start_pressure`` (Task 4) instead of the old optimistic 1.0 — a PPQ
    endpoint we have no fresh data for must not look artificially cheap.
    Only falls back to ``{'used_pct': 0.0}`` when the bridge import is disabled
    or raises. Never raises.
    """
    if _ppq_quota_entry_fn is None:
        return {"used_pct": 0.0, "remaining": float("inf")}
    try:
        entry = _ppq_quota_entry_fn()
        # Pass {} (cold-start marker) through unchanged; only fall back on a
        # genuinely bad (non-dict) return.
        return entry if isinstance(entry, dict) else {
            "used_pct": 0.0, "remaining": float("inf"),
        }
    except Exception:
        return {"used_pct": 0.0, "remaining": float("inf")}


def _openrouter_quota_entry_snapshot() -> dict:
    """quota_state['openrouter'] from the latest collected balance (T1T3).

    Mirrors _ppq_quota_snapshot: delegates to the extracted
    ``openrouter_quota_entry`` (reads provider_balances in api_burn.db). Returns
    the cold-start ``{}`` marker when there is no/stale row, which the proxy
    maps to the optimistic ``{used_pct:0.0, remaining:inf}`` below. Never raises.
    """
    if _openrouter_quota_entry_fn is None:
        return {"used_pct": 0.0, "remaining": float("inf")}
    try:
        entry = _openrouter_quota_entry_fn()
        return entry if isinstance(entry, dict) else {
            "used_pct": 0.0, "remaining": float("inf"),
        }
    except Exception:
        return {"used_pct": 0.0, "remaining": float("inf")}


def _telnyx_quota_snapshot() -> dict:
    """quota_state['telnyx'] from the latest collected balance (TELNYX-3.2).

    Mirrors _ppq_quota_snapshot / _openrouter_quota_entry_snapshot: delegates
    to the extracted ``telnyx_quota_entry`` (reads provider_balances in
    api_burn.db). Returns the cold-start ``{}`` marker when there is no/stale
    row, which the proxy maps to the optimistic ``{used_pct:0.0, remaining:inf}``
    below. Never raises.

    Fallback: when the balance_collectors bridge is disabled, queries the
    Telnyx balance API directly (https://api.telnyx.com/v2/balance) and
    derives used_pct from the starting balance.
    """
    if _telnyx_quota_entry_fn is None:
        # Direct API fallback — query Telnyx balance endpoint
        balance = _get_telnyx_balance()
        if balance is not None and TELNYX_STARTING_BALANCE > 0:
            used_pct = max(0.0, (1.0 - balance / TELNYX_STARTING_BALANCE) * 100.0)
            return {
                "used_pct": round(used_pct, 2),
                "remaining": balance,
                "total": TELNYX_STARTING_BALANCE,
            }
        return {"used_pct": 0.0, "remaining": float("inf")}
    try:
        entry = _telnyx_quota_entry_fn()
        return entry if isinstance(entry, dict) else {
            "used_pct": 0.0, "remaining": float("inf"),
        }
    except Exception:
        return {"used_pct": 0.0, "remaining": float("inf")}


def _routstr_quota_snapshot() -> dict:
    """quota_state['routstr'] from the balance bridge (provider_balances).

    Cold-start / bridge-disabled / stale row → optimistic fallback so
    routing never breaks. Never raises.
    """
    if _routstr_quota_entry_fn is None:
        return {"used_pct": 0.0, "remaining": float("inf")}
    try:
        entry = _routstr_quota_entry_fn()
        return entry if isinstance(entry, dict) else {
            "used_pct": 0.0, "remaining": float("inf"),
        }
    except Exception:
        return {"used_pct": 0.0, "remaining": float("inf")}


def _neuralwatt_quota_snapshot() -> dict:
    """quota_state['neuralwatt'] from the real /v1/quota API (NW-API).

    Mirrors _ppq_quota_snapshot / _routstr_quota_snapshot: delegates to the
    extracted ``neuralwatt_quota_entry`` (reads the newest 'neuralwatt' row
    from provider_balances in api_burn.db, written by the
    balance_collectors --provider neuralwatt cron).

    The collector itself calls GET https://api.neuralwatt.com/v1/quota for the
    real kWh allowance (kwh_used / kwh_included) and GET
    https://api.neuralwatt.com/v1/usage/summary for today's real USD spend
    via /v1/usage/summary.time_series[today].cost_usd. The NEURALWATT_DAILY_CAP
    hard clamp was REMOVED 2026-09-08 (operator override): used_pct reflects
    the REAL quota fraction (kWh or credit fraction), never a cap-clamped 100.
    is_exhausted (kwh_remaining <= 0 or in_overage) is preserved as-is.

    Cold-start contract (matches the proxy's current hardcoded fallback):
      * bridge import disabled, OR no fresh row →
        ``{used_pct:0.0, remaining:inf}`` (current optimistic behavior).
      * fresh row → forwards the collector's dict unchanged (no daily-cap
        override).

    Credit-mode override (NW-API 2026-09-02, B1): the kWh subscription
    allowance can be EXHAUSTED while a pay-as-you-go CREDIT balance remains
    (user top-up). The kWh pool drives is_exhausted/used_pct, but with
    credits > 0 NeuralWatt keeps serving on credit — ADR-004 "Phase B
    overage" is real, it bills the credit balance. When that happens we
    treat CREDITS as the binding budget (is_exhausted=False, regime
    "credit", used_pct from the credit fraction) so the router keeps using
    neuralwatt as a paid rung with scarcity pricing protecting the balance.

    Revert-safe: on any failure returns the cold-start fallback dict so
    routing never breaks. Never raises.
    """
    if _neuralwatt_quota_entry_fn is None:
        return {"used_pct": 0.0, "remaining": float("inf")}
    try:
        entry = _neuralwatt_quota_entry_fn()
        if not isinstance(entry, dict):
            return {"used_pct": 0.0, "remaining": float("inf")}
        entry = dict(entry)  # copy so we don't mutate the collector's dict
        # Credit-mode override: kWh exhausted but credits remain → funded.
        remaining_credits = float(entry.get("remaining_usd", 0.0) or 0.0)
        total_credits = float(entry.get("total_credits_usd", 0.0) or 0.0)
        if remaining_credits > 0.0 and entry.get("is_exhausted"):
            used_frac = 0.0
            if total_credits > 0.0:
                used_frac = max(
                    0.0, min(1.0, 1.0 - remaining_credits / total_credits)
                )
            entry["is_exhausted"] = False
            entry["regime"] = "credit"
            entry["used_pct"] = round(used_frac * 100.0, 2)
            entry["remaining"] = remaining_credits
            entry["total"] = total_credits
        # Daily-cap enforcement REMOVED 2026-09-08 (operator override): the
        # NEURALWATT_DAILY_CAP hard clamp (used_pct=100 / regime="daily-capped")
        # is gone. used_pct now reflects the REAL quota fraction (kWh or credit
        # fraction) so the market (Kalman + scarcity) raises the effective
        # $/M as the budget depletes — making neuralwatt un-competitive via
        # price when it should be, never by hard-disabling the key for the day.
        return entry
    except Exception:
        return {"used_pct": 0.0, "remaining": float("inf")}


def _ollama_probe_truth_override(used_pct: float, regime: str,
                                 oc_status: dict) -> tuple:
    """Force /quota's aggregate ollama used_pct/regime to match the probe.

    t_30dde4c7 prong (c): the LOCAL token counter cannot see a consumed
    server-side pool, so without this the aggregate fields contradicted the
    probe markers and misled operators — live 2026-09-11, ollama_cloud_4 read
    ``used_pct=21.62 / remaining=392M`` while ollama.com/api/usage reported
    ``monthly.usage=1.0`` (the plan's only window; it has no weekly field).
    Exhausted → used_pct 100 so remaining computes to 0 and the entry agrees
    with ``probe_exhausted``. Never raises; an unusable status is a no-op.
    """
    try:
        if oc_status.get("probe_exhausted", False):
            return 100.0, "exhausted"
    except Exception:
        pass
    return used_pct, regime


def _ollama_quota_entry(key_name: str) -> dict:
    """Display coherent local token windows, independent of server fractions."""
    status = _get_ollama_quota_status(key_name)
    entry = dict(status)
    windows = {}
    for window in ("session", "weekly", "monthly"):
        if window == "monthly" and not status.get("monthly_is_quota"):
            continue
        used = status.get(window + "_tokens")
        total = status.get(window + "_limit")
        windows[window] = {
            "used": used, "total": total,
            "remaining": max(0, total - used) if total is not None and used is not None else None,
            "used_pct": status.get(window + "_used_pct"),
            "status": status["status"], "reset_at": None,
        }
    known = [(w, v) for w, v in windows.items() if v["used_pct"] is not None]
    window, limiting = max(known, key=lambda item: item[1]["used_pct"]) if known else (None, {})
    entry.update(windows=windows, limiting_window=window,
                 used_pct=limiting.get("used_pct"), total=limiting.get("total"),
                 remaining=limiting.get("remaining"))
    if _ollama_paywall_active(key_name):
        entry["regime"] = "paywalled"
    if entry["regime"] in ("paywalled", "exhausted") or status.get("probe_exhausted"):
        # Aggregate is the admission/price signal, not a local token measurement.
        # Preserve coherent estimated windows while denying known-unavailable headroom.
        entry.update(used_pct=100.0, remaining=0.0)
    return entry


def _snapshot_quota() -> dict:
    """Snapshot current quota state for all providers. Thread-safe."""
    snap = {}
    try:
        with lock:
            # Only surface keys that are actually configured. A missing key
            # (e.g. the retired z.ai friend key, 2026-09-18) must NOT be
            # synthesized with reset-to-0 quota, or dispatch_gate reports
            # friend 'unlocked' and the gate ALLOWs on a key that cannot serve.
            for name in [n for n in ("ours", "friend") if n in KEYS]:
                wins = quota_cache.get(name, ([], 0.0))[0]
                pct = _max_pct(wins)
                snap[name] = {
                    "used_pct": float(pct),
                    "remaining": max(0.0, 2_000_000 * (1.0 - pct / 100.0)),
                    "total": 2_000_000,
                }
        # Ollama Cloud — real quota from ollama_quota_tracker (EUv2-5)
        # Per-key since 2026-08-23: each subscription gets its own snapshot,
        # driven by its session + weekly windows.
        for _oc_key in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4"):
            snap[_oc_key] = _ollama_quota_entry(_oc_key)
        # opencode_go — truthful entry (t_5f82cd0f): breaker bench + allowance
        # depletion replace the old hardcoded "effectively unlimited" dict that
        # reported included/Infinity while the lane was 429-benched (drift).
        snap["opencode_go"] = _opencode_go_quota_entry()
        # NW-API: real /v1/quota (energy allowance + lifetime cost) via the
        # neuralwatt_quota_entry bridge. Falls back to "{used_pct:0.0,
        # remaining:inf}" when the bridge is disabled / no fresh row (current
        # pre-bridge behavior) so routing never breaks.
        snap["neuralwatt"] = _neuralwatt_quota_snapshot()
        snap["ppq"] = _ppq_quota_snapshot()  # P3-PPQ: real credit balance
        snap["openrouter"] = _openrouter_quota_entry_snapshot()  # T1T3: real credit balance
        snap["telnyx"] = _telnyx_quota_snapshot()  # TELNYX-3.2: real balance
        snap["routstr"] = _routstr_quota_snapshot()  # VPS2 node sats balance
        snap["routstrd"] = _routstrd_balance_snapshot()  # local daemon, 420s cache
        snap["numes"] = _numes_balance_snapshot()  # direct Numes node; balance is msats
    except Exception:
        pass
    return snap

# ── Ollama pool-weighted key ordering (2026-09-02, plan B1) ──────────────────
# Orders _OLLAMA_CLOUD_KEYS by REMAINING quota (most remaining first) so the
# dispatcher equalizes burn across subscriptions. Falls back to the static
# registration order on any error. The per-key disable flags and each lane's
# own scarcity gate still apply per attempt inside _try_ollama_cloud — ordering
# only decides WHO is tried first, never bypasses protection.
_ollama_order_cache: dict = {"order": None, "ts": 0.0}
_OLLAMA_ORDER_TTL = 120.0  # seconds — quota snapshots are not free


def _ollama_cloud_key_order() -> list[tuple[str, str]]:
    """Return (key_name, api_key) pairs ordered by remaining quota (desc).

    Uses a TTL-cached slice of _snapshot_quota() for the three ollama keys.
    Unknown remaining (inf / missing data) sorts LAST (conservative), and
    the static registration order breaks ties.
    """
    now = time.time()
    cached = _ollama_order_cache.get("order")
    if cached and now - _ollama_order_cache["ts"] < _OLLAMA_ORDER_TTL:
        return cached
    base = list(_OLLAMA_CLOUD_KEYS)  # (name, key) pairs, static registration order
    order = base
    try:
        rem: dict[str, float] = {}
        for name, _key in base:
            entry = _ollama_quota_entry(name)
            remaining = entry.get("remaining")
            rem[name] = (float(remaining) if remaining is not None
                         and entry.get("used_pct") is not None else -1.0)
        base_pos = {name: i for i, (name, _k) in enumerate(base)}
        order = sorted(
            base,
            key=lambda nk: (-rem.get(nk[0], 0.0), base_pos[nk[0]]))
    except Exception:
        order = base
    _ollama_order_cache.update({"order": order, "ts": now})
    return order

def _snapshot_health() -> dict:
    """Snapshot health state for all providers. Thread-safe read."""
    h = {}
    try:
        for name in ("ours", "friend"):
            h[name] = _is_key_healthy(name)
        h["ollama_cloud"] = _is_key_healthy("ollama_cloud")
        h["ollama_cloud_2"] = _is_key_healthy("ollama_cloud_2")
        h["ollama_cloud_4"] = _is_key_healthy("ollama_cloud_4")
        h["opencode_go"] = _is_key_healthy("opencode_go")
        # NW-API: health is driven purely by _is_key_healthy (backoff, manual
        # disable, 401/403), NOT by daily spend. The NEURALWATT_DAILY_CAP hard
        # delist was REMOVED 2026-09-08 (operator override): neuralwatt stays
        # healthy/price-eligible regardless of daily spend — the market
        # (Kalman + scarcity) makes it un-competitive via price when it should
        # be, never by hard-disabling the key for the day. The cost-escalation
        # cron still reports NW spend (alert kept, hard block dropped).
        h["neuralwatt"] = _is_key_healthy("neuralwatt")
        h["ppq"] = _is_key_healthy("ppq")
        h["openrouter"] = True
        h["telnyx"] = _is_key_healthy("telnyx")
        h["routstr"] = _is_key_healthy("routstr")
        h["deepseek"] = _is_key_healthy("deepseek")
        h["routstrd"] = _is_key_healthy("routstrd")
    except Exception:
        pass
    return h


def _snapshot_failures() -> dict[str, int]:
    """Build failure_counts dict from _zai_key_health for LiveRouter.

    Extracts ``consecutive_failures`` per key so the router can apply
    graduated health pricing (failed keys are penalised).  Keys with
    no failures or no health entry are excluded (zero-fill happens
    inside LiveRouter's pricing engine).
    """
    f = {}
    try:
        for name, health in _zai_key_health.items():
            fc = health.get("consecutive_failures", 0)
            if fc > 0:
                f[name] = fc
    except Exception:
        pass
    return f


def _tier_to_task_type(tier_hint: str) -> str:
    """Map an X-Model-Tier header value to a LiveRouter task_type string.

    Tier values from the client (flash/air/mid/heavy) map to task
    difficulty categories the router uses for model selection:

        * heavy     → ``\"coding\"``    (most capable, highest cost ceiling)
        * mid       → ``\"reasoning\"`` (balanced, mid-cost)
        * air/flash → ``\"simple\"``    (cheapest viable tier)
        * absent/unknown → ``\"coding\"`` (default — no downgrade assumed)

    The router only uses task_type for per-model pricing and model
    mapping (model_mapping.get_model).  glm-5.3 is served verbatim on
    failover providers (Ollama Cloud since 2026-08-29) — it is no longer
    substituted to glm-5.2.
    """
    if tier_hint in ("heavy", "high"):
        return "coding"
    elif tier_hint in ("mid", "medium"):
        return "reasoning"
    elif tier_hint in ("air", "flash", "low"):
        return "simple"
    return "coding"


# ── proactive burn-rate prediction (Phase 3) ─────────────────────────────────
# Import the burn predictor.  Wrapped so a broken burn_predictor.py never crashes
# the proxy — if the import fails, proactive switching is silently disabled and
# the proxy falls back to reactive (lock-based) key selection.
_predict_exhaustion = None
_route_request = None
try:
    sys.path.insert(0, os.path.dirname(__file__))
    from burn_predictor import predict_exhaustion as _predict_exhaustion
    from burn_predictor import route_request as _route_request
except Exception:
    pass

# ── shadow-mode decision tap (Phase 2.1, ADR-014) ────────────────────────────
# READ-ONLY tap: logs what the price-first RoutingOptimizer WOULD have chosen
# alongside the live best_key() pick, so the two strategies can be compared
# after a soak period. NEVER affects routing — every failure is swallowed and
# `_shadow_logger`/`_shadow_optimizer` stay None on any import error, leaving
# production routing 100% unchanged.
#
# NOTE on deviation from the task body template: the body called
# `RoutingOptimizer(config_path=...)` and `log_decision(live_key=...,
# shadow_decision=...)`, but those signatures DO NOT EXIST. RoutingOptimizer
# has no config loader (providers are registered via add_provider, each backed
# by a PriceKalman + ConsumptionKalman), and ShadowLogger.log_decision takes
# positional fields (ts, live_provider, live_model, shadow_provider,
# shadow_model, shadow_cost, tokens, reason, live_cost). Pasting the body
# verbatim would raise TypeError on import and silently disable the tap forever
# (the TEST row-count check would never increase). The construction below
# mirrors tests/test_integration.py::_three_provider_optimizer and the topology
# in config/providers.yaml; the tap below maps route()'s return dict to
# log_decision()'s real signature. Static seeded Kalman rates are used because
# no config->optimizer loader exists yet (out of scope for a read-only tap).
_shadow_logger = None
_shadow_optimizer = None
try:
    _SHADOW_REPO = '/home/fleet/merchant-routing-engine'
    if _SHADOW_REPO not in sys.path:
        sys.path.insert(0, _SHADOW_REPO)
    from src.shadow_logger import ShadowLogger as _ShadowLogger
    from src.routing_optimizer import RoutingOptimizer as _RoutingOptimizer
    from src.price_kalman import PriceKalman as _ShadowPriceKalman
    from src.consumption_kalman import ConsumptionKalman as _ShadowConsumptionKalman

    def _shadow_pk(rate):
        kf = _ShadowPriceKalman(initial_rate=rate, process_noise=1e-6,
                                measurement_noise=1e-4)
        kf.update(rate)
        return kf

    # z.ai peak window/mult are schedule-sourced (peak_schedule.json "z.ai").
    _zai_peak_win, _zai_peak_mult = _zai_peak_window_mult()
    _shadow_optimizer = _RoutingOptimizer(peak_hours_utc=_zai_peak_win, peak_mult=_zai_peak_mult)
    # S3b (t_872743b5, 2026-08-17): zai_ours REMOVED from the shadow set —
    # the 'ours' z.ai key was disabled Aug 15 and retired permanently per
    # Felix (friend-only policy, never re-add). It was never health-gated
    # in this tap, so it kept winning the shadow comparison and polluting
    # routing_shadow_decisions with un-actionable 'ours' proposals
    # (~4.8k disagreeing rows/24h). Live key handling is untouched.
    # zai_friend — derived +21% premium over the historical ours rate
    # (ADR-005: ours 0.068 → friend 0.068 * 1.21), high tier
    _shadow_optimizer.add_provider(
        "zai_friend", _shadow_pk(0.068 * 1.21), _ShadowConsumptionKalman(),
        quota_remaining=1_000_000, model_tier="high", quota_total=2_000_000,
        peak_hours_utc=_zai_peak_win, peak_mult=_zai_peak_mult,
    )
    # ollama_cloud — T4 included subscription: marginal cost $0, $0.001/M floor.
    # NO peak window. Initial rate = MIN_EFFECTIVE_PRICE (not $0.40 which was
    # the old per-token estimate). The Kalman filter will converge to the
    # measured rate ($0.0155/M) from real traffic.
    _shadow_optimizer.add_provider(
        "ollama_cloud", _shadow_pk(0.001), _ShadowConsumptionKalman(),
        quota_remaining=500_000, model_tier="standard", quota_total=1_000_000,
    )
    # ollama_cloud_2 — second T4 included subscription (2026-08-23)
    _shadow_optimizer.add_provider(
        "ollama_cloud_2", _shadow_pk(0.001), _ShadowConsumptionKalman(),
        quota_remaining=500_000, model_tier="standard", quota_total=1_000_000,
    )
    # ollama_cloud_4 (sleepy_easley_477) — 4th weekly-pool sub (2026-09-06).
    _shadow_optimizer.add_provider(
        "ollama_cloud_4", _shadow_pk(0.001), _ShadowConsumptionKalman(),
        quota_remaining=500_000, model_tier="standard", quota_total=1_000_000,
    )
    # opencode_go — T3 flat-rate $10/mo subscription: marginal cost $0,
    # $0.001/M floor. Native glm-5.3. Initial rate = MIN_EFFECTIVE_PRICE.
    _shadow_optimizer.add_provider(
        "opencode_go", _shadow_pk(0.001), _ShadowConsumptionKalman(),
        quota_remaining=500_000, model_tier="standard", quota_total=1_000_000,
    )
    # neuralwatt — per-token, standard tier (glm-5.2 primary model ~$2.21/M blended)
    _shadow_optimizer.add_provider(
        "neuralwatt", _shadow_pk(2.21), _ShadowConsumptionKalman(),
        quota_remaining=float("inf"), model_tier="standard", quota_total=float("inf"),
    )
    # ppq_external — per-token, low tier, most expensive, last resort
    _shadow_optimizer.add_provider(
        "ppq_external", _shadow_pk(0.80), _ShadowConsumptionKalman(),
        quota_remaining=10_000_000, model_tier="low", quota_total=20_000_000,
    )
    # deepinfra — per-token, low tier (same models as PPQ), preferred external
    # due to prompt-caching discounts. No peak window.
    try:
        import sys as _sys
        _sys.path.insert(0, '/home/fleet/.hermes/bot')
        from zai_proxy import _get_deepinfra_balance as _gdb
        _di_balance = _gdb() * 1_000_000  # USD → token-equiv (rough)
    except Exception:
        _di_balance = 5.0 * 1_000_000
    _shadow_optimizer.add_provider(
        "deepinfra", _shadow_pk(0.15), _ShadowConsumptionKalman(),
        quota_remaining=_di_balance, model_tier="low",
        quota_total=DEEPINFRA_STARTING_BALANCE * 1_000_000,
    )
    # telnyx — per-token, low tier (expensive per-token), last resort.
    # Seed rate: 5.40/M = blended kimi-k3 cost: (2.70*3 + 13.50*1) / 4
    _shadow_optimizer.add_provider(
        "telnyx", _shadow_pk(5.40), _ShadowConsumptionKalman(),
        quota_remaining=TELNYX_STARTING_BALANCE * 1_000_000,
        model_tier="low",
        quota_total=TELNYX_STARTING_BALANCE * 1_000_000,
    )
    # ── Flat router Phase 1: add missing providers to the shadow optimizer ──
    # openrouter — per-token, low tier, rates vary by model (~$1.50/M est)
    _shadow_optimizer.add_provider(
        "openrouter", _shadow_pk(1.50), _ShadowConsumptionKalman(),
        quota_remaining=10_000_000, model_tier="low",
        quota_total=20_000_000,
    )
    # routstr — Cashu-metered, same model IDs as proxy (~$1.00/M est)
    _shadow_optimizer.add_provider(
        "routstr", _shadow_pk(1.00), _ShadowConsumptionKalman(),
        quota_remaining=5_000_000, model_tier="low",
        quota_total=10_000_000,
    )
    # routstrd — Cashu-metered, buys from cheapest network node (~$1.00/M est)
    _shadow_optimizer.add_provider(
        "routstrd", _shadow_pk(1.00), _ShadowConsumptionKalman(),
        quota_remaining=5_000_000, model_tier="low",
        quota_total=10_000_000,
    )
    # numes — direct Cashu-metered Numes Proxy Node. Its per-model catalog
    # override carries current token prices; this tiny positive seed matches
    # the floor retained by PriceKalman (never an unpriced zero seed).
    _shadow_optimizer.add_provider(
        "numes", _shadow_pk(0.001), _ShadowConsumptionKalman(),
        quota_remaining=5_000_000, model_tier="low",
        quota_total=10_000_000,
    )
    # Re-add zai_ours if the key is present in KEYS dict
    if "ours" in KEYS:
        _shadow_optimizer.add_provider(
            "zai_ours", _shadow_pk(0.068), _ShadowConsumptionKalman(),
            quota_remaining=1_000_000, model_tier="high", quota_total=2_000_000,
            peak_hours_utc=_zai_peak_win, peak_mult=_zai_peak_mult,
        )
    # Defaults to ~/.hermes/bot/zai_usage.db (config/providers.yaml :: shadow_mode.db_path)
    _shadow_logger = _ShadowLogger()
except Exception:
    _shadow_logger = None
    _shadow_optimizer = None

# ── Phase 2.2: Routing Advisor (optimizer-first, hot-swappable) ──────────────
# Wraps the shadow optimizer + best_key() into the RoutingAdvisor decision
# layer (src/routing_advisor.py). This is the half-step between shadow mode
# (log only) and primary mode (replace best_key entirely): when the feature
# flag is OFF, best_key() is used exactly as before — zero behaviour change.
# When ON, the optimizer is consulted FIRST and best_key() is the fallback on
# any failure. The advisor NEVER raises — every failure degrades to best_key().
#
# Hot-swap toggle (no restart needed — checked per request):
#   touch ~/.hermes/bot/.optimizer_advisor_mode   → ENABLE
#   rm    ~/.hermes/bot/.optimizer_advisor_mode   → DISABLE
# The ROUTING_ADVISOR_ENABLED env var (1/true/yes/on) is honoured too.
_routing_advisor = None
_ADVISOR_FLAG = os.path.expanduser("~/.hermes/bot/.optimizer_advisor_mode")
try:
    if _shadow_optimizer is not None:
        from src.routing_advisor import (
            RoutingAdvisor as _RoutingAdvisorCls,
            AdvisorDecision as _AdvisorDecision,
        )

        def _best_key_adapter():
            """Adapt the production best_key() (returns str|None) to the
            AdvisorDecision contract the advisor expects. Resolved at call
            time so best_key() (defined later in this module) is in scope."""
            _k = best_key()
            _prov = ("ours" if _k == "ours"
                     else "friend" if _k == "friend"
                     else "fallback")
            return _AdvisorDecision(provider=_prov, model="", key=_k,
                                    source="best_key")

        class _ProxyRoutingAdvisor(_RoutingAdvisorCls):
            """RoutingAdvisor that ALSO honours the .optimizer_advisor_mode
            file marker, so operators can hot-swap without touching env vars."""
            def enabled(self):
                if os.path.exists(_ADVISOR_FLAG):
                    return True
                return super().enabled()

        _routing_advisor = _ProxyRoutingAdvisor(
            _shadow_optimizer, _best_key_adapter,
            env_var="ROUTING_ADVISOR_ENABLED")
except Exception:
    _routing_advisor = None

def _shadow_live_label(chosen_key):
    """Map the proxy's key name ('ours'/'friend') into the optimizer's
    provider namespace ('zai_ours'/'zai_friend') so the agreement comparison
    in ShadowLogger.log_decision is meaningful."""
    return {"ours": "zai_ours", "friend": "zai_friend"}.get(chosen_key, "zai")

# ── Model tier router DISABLED — model selection is now profile-level ──
# Each profile (manager, workers) sets its own model in config.yaml.
# Manager: always GLM-5.2 (user-facing, high quality)
# Workers: glm-5.3-flash (background, bounded tasks)
# The proxy passes through whatever model the profile requests.
_select_model_tier = None

# ── Compression model selection hook ──────────────────────────────────────────
# Parallel to _select_model_tier — when a request is tagged as a compression
# call (X-Task-Type: compression or model == "__compress__" sentinel), this
# hook would select the cheapest capable summarizer model. The router that
# backed it was retired in Phase M5 (see the note below).
#
# Phase M5 (2026-09-17): the proxy-side compression-selection hook
# (`compression_model_router`) was retired with the other dead routers. As
# verified above, no live client ever used the `__compress__` sentinel — Hermes
# profiles resolve `compression.model` in config and pass a concrete model, so
# the flat-router path is correct without this hook. The two symbols are kept
# inert so the legacy call sites (if ever reached) are no-ops.
_select_compression_model = None
_is_compression_request = lambda tt, m: False  # noqa: E731

# ── Kalman-backed rate-limit predictor (unlimited retries) ───────────────────
# Models 429 inter-arrival times to predict recovery.  Falls back to capped
# exponential backoff when insufficient data.  A broken import never crashes
# the proxy — _rate_limit_predictor stays None and old backoff is used.
_rate_limit_predictor = None
try:
    from rate_limit_predictor import RateLimitPredictor as _RLP_cls
    _rate_limit_predictor = _RLP_cls()
except Exception:
    pass

_PROACTIVE_PREDICTION_TTL   = 60            # cache predictions for 60 s
_proactive_switch_state     = {"key": None, "until": 0.0}
_prediction_cache: dict[str, tuple[list[dict], float]] = {}
_prediction_cache_lock = threading.Lock()


def _fetch_predictions(key_name: str) -> list[dict]:
    """Call predict_exhaustion directly (uncached).  Returns [] if the predictor
    is unavailable or errors — callers treat [] as "no prediction, skip logic"."""
    if _predict_exhaustion is None:
        return []
    try:
        return _predict_exhaustion(key_name)
    except Exception:
        return []


def _get_predictions(key_name: str) -> list[dict]:
    """Cached wrapper around predict_exhaustion — avoids a per-request HTTP
    roundtrip to /quota.  NOTE: predict_exhaustion does a self-HTTP GET to
    /quota internally, so this must NEVER be called while holding ``lock``
    (deadlock) or from inside the /quota handler with a cold cache (recursion)."""
    now = time.time()
    with _prediction_cache_lock:
        cached = _prediction_cache.get(key_name)
        if cached and (now - cached[1]) < _PROACTIVE_PREDICTION_TTL:
            return cached[0]
    preds = _fetch_predictions(key_name)
    with _prediction_cache_lock:
        _prediction_cache[key_name] = (preds, now)
    return preds


def _get_cached_predictions(key_name: str) -> list[dict]:
    """Return cached predictions ONLY — never triggers a fetch.  Safe to call
    inside the /quota handler (avoids self-HTTP recursion deadlock)."""
    with _prediction_cache_lock:
        cached = _prediction_cache.get(key_name)
        return cached[0] if cached else []


def _will_exhaust(predictions: list[dict]) -> dict | None:
    """Return the first window predicted to exhaust, ignoring 'Insufficient data'
    entries (which carry a non-empty ``note``).  Returns None if no window is
    predicted to exhaust or there is insufficient data."""
    for p in predictions:
        if p.get("will_exhaust") and not p.get("note"):
            return p
    return None


def _extract_cache_read_tokens(usage: dict | None) -> int:
    """Return how many PROMPT tokens were served from the provider's prompt
    cache, resolving both OpenAI-compatible usage shapes. 0 when absent.

    Cost-audit (T4): DeepSeek discounts cached prefixes ~10x and NW charges
    real prefill compute, so the cached-vs-uncached prompt split drives a
    large cost delta.  We persist exactly what the upstream reports:

      * ``usage.cache_read_input_tokens``           — Anthropic/z.ai style
      * ``usage.prompt_tokens_details.cached_tokens`` — OpenAI standard

    When both are present the top-level ``cache_read_input_tokens`` wins (
    it is the source of truth on Anthropic-compatible responses). Never
    raises; never returns None.
    """
    if not isinstance(usage, dict):
        return 0
    try:
        top = usage.get("cache_read_input_tokens")
        if isinstance(top, int):
            return max(top, 0)
        if isinstance(top, float):
            return max(int(top), 0)
    except Exception:
        pass
    try:
        details = usage.get("prompt_tokens_details") or {}
        if not isinstance(details, dict):
            return 0
        cached = details.get("cached_tokens") or 0
        return max(int(cached), 0)
    except Exception:
        pass
    return 0


def _ensure_api_calls_cached_tokens(conn: sqlite3.Connection) -> None:
    """Backwards-safe migration: add the ``cached_tokens`` column to
    ``api_calls``. Idempotent (guarded ALTER — duplicate-column error is
    swallowed). Never rewrites existing rows — historical rows keep the
    DEFAULT 0 because the split was never observed before this migration.
    Mirrors the session_id / task_type guarded-ALTER pattern."""
    try:
        conn.execute("ALTER TABLE api_calls ADD COLUMN cached_tokens INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # column already migrated


def _ensure_api_calls_task_id(conn: sqlite3.Connection) -> None:
    """Backwards-safe migration: add the card ``task_id`` attribution column."""
    try:
        conn.execute("ALTER TABLE api_calls ADD COLUMN task_id TEXT DEFAULT NULL")
    except sqlite3.OperationalError:
        pass  # column already migrated


def _ensure_api_calls_caller(conn: sqlite3.Connection) -> None:
    """Backwards-safe migration: add the ``caller`` column to ``api_calls``.

    ``caller`` names the PROCESS that issued the request (peer port -> socket
    inode -> pid -> cmdline), which is the only way to attribute traffic from
    clients that send no ``X-Hermes-Session`` header. NULL for rows written
    before this migration and for every request while PROXY_CALLER_TAGGING is
    off — no backfill, the value was never known. Same guarded-ALTER pattern as
    cached_tokens/session_id/task_type."""
    try:
        conn.execute("ALTER TABLE api_calls ADD COLUMN caller TEXT DEFAULT NULL")
    except sqlite3.OperationalError:
        pass  # column already migrated


def _ensure_api_calls_latency(conn: sqlite3.Connection) -> None:
    """Add nullable first-token and observed output-rate telemetry columns.

    ``first_token_ms`` is only recorded when the proxy can actually observe the
    first streamed output; non-streamed calls leave it NULL rather than calling
    a whole-response latency "TTFT". ``output_tokens_per_second`` is derived
    from provider-reported completion tokens and the generation interval.
    """
    for ddl in (
        "ALTER TABLE api_calls ADD COLUMN first_token_ms INTEGER DEFAULT NULL",
        "ALTER TABLE api_calls ADD COLUMN output_tokens_per_second REAL DEFAULT NULL",
        "ALTER TABLE api_calls ADD COLUMN finish_reason TEXT DEFAULT NULL",
    ):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass  # column already migrated


def _usage_db() -> sqlite3.Connection:
    """Lazy WAL-mode connection to the usage DB; creates schema on first call.
    Double-checked-locked singleton. Returns the shared autocommit connection."""
    global _usage_db_conn
    if _usage_db_conn is not None:
        return _usage_db_conn
    with _usage_db_lock:
        if _usage_db_conn is not None:
            return _usage_db_conn
        conn = sqlite3.connect(str(USAGE_DB), timeout=10, isolation_level=None,
                               check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("""CREATE TABLE IF NOT EXISTS api_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            key_name TEXT,
            key_suffix TEXT,
            model TEXT,
            prompt_tokens INTEGER,
            completion_tokens INTEGER,
            total_tokens INTEGER,
            tier TEXT,
            cache_hit INTEGER DEFAULT 0,
            ollama_hit INTEGER DEFAULT 0,
            ppq_hit INTEGER DEFAULT 0,
            status_code INTEGER,
            error TEXT,
            duration_ms INTEGER,
            cost_usd REAL DEFAULT NULL,
            cost_source TEXT DEFAULT NULL,
            session_id TEXT DEFAULT NULL,
            task_type TEXT DEFAULT NULL,
            cached_tokens INTEGER DEFAULT 0,
            caller TEXT DEFAULT NULL,
            first_token_ms INTEGER DEFAULT NULL,
            output_tokens_per_second REAL DEFAULT NULL,
            finish_reason TEXT DEFAULT NULL
        )""")
        # ── T4 cached-token split (cost-reduction-sprint) ─────────────────
        # Same guarded-ALTER pattern as session_id/task_type: legacy DBs get
        # the nullable cached_tokens column added on connect (defaulting to 0
        # — the split was never observed before this migration). NO backfill —
        # historical rows keep 0 by design because the value was never known
        # (see docs/cached-tokens-instrumentation.md). Fresh DBs get it via
        # the CREATE TABLE above.
        _ensure_api_calls_cached_tokens(conn)
        # Caller attribution column (2026-10-03): names the process behind a
        # request when PROXY_CALLER_TAGGING=1. Same guarded-ALTER pattern.
        _ensure_api_calls_caller(conn)
        # True first-output / observed generation-rate columns (2026-11-08).
        _ensure_api_calls_latency(conn)
        conn.execute("""CREATE TABLE IF NOT EXISTS key_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            chosen_key TEXT,
            reason TEXT,
            ours_pct INTEGER,
            friend_pct INTEGER,
            ours_available INTEGER,
            friend_available INTEGER
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_api_calls_ts ON api_calls(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_api_calls_key_model ON api_calls(key_name, model)")
        # ── Phase 1 attribution (productivity-gate §1.4) ────────────────────
        # Legacy DBs predate the session_id column (fresh DBs get it via the
        # CREATE TABLE above). Idempotent ALTER — swallow the duplicate-column
        # error, mirroring the telemetry schema pattern. Index backs the
        # attribution queries (per-session burn over time windows).
        try:
            conn.execute("ALTER TABLE api_calls ADD COLUMN session_id TEXT")
        except sqlite3.OperationalError:
            pass  # column already migrated
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_calls_session_ts "
            "ON api_calls(session_id, ts)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_calls_task_ts "
            "ON api_calls(task_id, ts)")
        # ── CG-5 task-type attribution (cost-gate-reform-v2 §CG-5) ─────────
        # Same idempotent-ALTER pattern as session_id above: legacy DBs get
        # the nullable task_type column added on connect; fresh DBs get it
        # via the CREATE TABLE above. NO backfill — historical rows keep
        # task_type NULL by design (the value was never known, and CG-5
        # never guesses; see docs/task-type-logging.md).
        try:
            conn.execute("ALTER TABLE api_calls ADD COLUMN task_type TEXT")
        except sqlite3.OperationalError:
            pass  # column already migrated
        conn.execute("CREATE INDEX IF NOT EXISTS idx_key_decisions_ts ON key_decisions(ts)")
        conn.execute("""CREATE TABLE IF NOT EXISTS model_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            key_name TEXT,
            model TEXT,
            original_model TEXT,
            tier TEXT,
            base_tier TEXT,
            hint TEXT,
            reason TEXT,
            peak INTEGER,
            hours_left REAL,
            active_key TEXT
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_model_decisions_ts ON model_decisions(ts)")
        # ── circuit-breaker state (one row per key, upserted) ───────────────
        # Tracks failure_count, last_failure_ts, last_error_type, backoff_until,
        # disabled_manually for each key. Written by _log_key_health on every
        # state change. PK=key_name so it always reflects the LATEST state.
        conn.execute("""CREATE TABLE IF NOT EXISTS key_health (
            key_name           TEXT PRIMARY KEY,
            healthy            INTEGER NOT NULL,
            failure_count      INTEGER NOT NULL DEFAULT 0,
            last_failure_ts    REAL,
            last_error_type    TEXT,
            backoff_until      REAL,
            disabled_manually  INTEGER NOT NULL DEFAULT 0,
            backoff_seconds    INTEGER DEFAULT 0,
            updated_ts         REAL NOT NULL
        )""")
        # ── provider telemetry (Phase 2.5.1) ───────────────────────────────
        # One row per proxied request: success/fail, latency, token-mismatch.
        _ensure_telemetry_table(conn)
        _usage_db_conn = conn
    return _usage_db_conn


def _parse_usage(response_buffer: bytes) -> dict:
    """Extract the `usage` object from a z.ai response buffer.

    Handles non-streaming plain-JSON responses and streaming SSE `data: {...}`
    buffers. Returns {} if nothing usable is found. Never raises."""
    if not response_buffer:
        return {}
    # Non-streaming: whole buffer is one JSON object
    try:
        obj = json.loads(response_buffer)
        if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
            return obj["usage"]
    except Exception:
        pass
    # Streaming: scan each `data:` line for an embedded usage object
    try:
        for line in response_buffer.decode("utf-8", "ignore").splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]" or not payload:
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                return obj["usage"]
    except Exception:
        pass
    return {}


def _classify_response(response_buffer: bytes, error_text: str | None) -> tuple:
    """Classify an upstream response buffer for provider telemetry.

    Returns (response_received, response_valid, error_type):
      * response_received — buffer was non-empty
      * response_valid    — buffer held a usable completion (JSON or SSE with
                            a ``choices`` payload)
      * error_type        — 'none' on success; the upstream ``error_text`` for
                            known failures (HTTP/proxy/network errors); 'api_error'
                            for provider error bodies; 'parse_error' ONLY for a
                            genuinely unparseable 200 body.

    Mirrors _parse_usage's SSE handling. Preserves the real ``error_text``
    instead of clobbering it with 'parse_error' when the buffer is non-JSON —
    e.g. a DNS/connection failure writes a plain-text ``'proxy error: ...'``
    body that should be reported as the connection error it is, not as a
    generic parse_error. Never raises.
    """
    resp_received = len(response_buffer) > 0
    if not resp_received:
        return (False, False, error_text or "no_response")
    try:
        rj = json.loads(response_buffer)
    except Exception:
        rj = None
    if isinstance(rj, dict):
        if "choices" in rj:
            return (True, True, "none")
        if "error" in rj:
            return (True, False, "api_error")
        # Valid JSON but no choices/error — keep the upstream error_text if any.
        return (True, False, error_text or "none")
    # Not single-JSON — likely SSE streaming format. Scan data: lines for a
    # choices/error payload (mirrors _parse_usage).
    try:
        found_valid = False
        found_error = False
        for _line in response_buffer.decode("utf-8", "ignore").splitlines():
            _line = _line.strip()
            if not _line.startswith("data:"):
                continue
            _payload = _line[5:].strip()
            if _payload == "[DONE]" or not _payload:
                continue
            try:
                _cj = json.loads(_payload)
            except Exception:
                continue
            if isinstance(_cj, dict) and "choices" in _cj:
                found_valid = True
                break
            if isinstance(_cj, dict) and "error" in _cj:
                found_error = True
        if found_valid:
            return (True, True, "none")
        if found_error:
            return (True, False, "api_error")
        # Genuinely unparseable body (non-JSON, non-SSE). Preserve the real
        # error_text when we have one (network/DNS/HTTP failures) so the
        # 'parse_error' bucket is not contaminated by known connection errors.
        return (True, False, error_text or "parse_error")
    except Exception:
        return (True, False, error_text or "parse_error")


def _extract_model(body: bytes):
    """Best-effort extraction of the `model` field from a request body."""
    if not body:
        return None
    try:
        obj = json.loads(body)
        if isinstance(obj, dict):
            return obj.get("model")
    except Exception:
        pass
    return None


# ── DeepSeek reasoning_content echo-back pad (FLEET-400) ─────────────────────
_REASONING_ECHO_PROVIDERS = frozenset({"deepseek"})
_REASONING_ECHO_MODEL_SUBSTRINGS = ("deepseek",)


def _reasoning_echo_required(provider_name: str, model: str, base_url: str) -> bool:
    p = (provider_name or "").lower(); m = (model or "").lower(); b = (base_url or "").lower()
    if p in _REASONING_ECHO_PROVIDERS or "api.deepseek.com" in b:
        return True
    return any(s in m for s in _REASONING_ECHO_MODEL_SUBSTRINGS)


def _pad_reasoning_echo(body_json: dict) -> None:
    msgs = body_json.get("messages")
    if not isinstance(msgs, list):
        return
    for _m in msgs:
        if isinstance(_m, dict) and _m.get("role") == "assistant":
            rc = _m.get("reasoning_content")
            if rc is None or rc == "":
                _m["reasoning_content"] = " "


def _sanitize_empty_tool_calls(body: bytes) -> bytes:
    """Drop assistant tool_calls that are an empty array (DeepSeek 400)."""
    if not body:
        return body
    try:
        obj = json.loads(body)
    except Exception:
        return body
    msgs = obj.get("messages") if isinstance(obj, dict) else None
    if not isinstance(msgs, list):
        return body
    changed = False
    for m in msgs:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        tc = m.get("tool_calls")
        if isinstance(tc, list) and len(tc) == 0:
            m.pop("tool_calls", None)
            changed = True
    if not changed:
        return body
    try:
        return json.dumps(obj).encode()
    except Exception:
        return body


_BUDGET_TASK_RE = re.compile(
    r"(?:BUDGET_TASK_ID|KANBAN_TASK_ID|X-Hermes-Task)\s*[:=]\s*['\"]?"
    r"(t_[A-Za-z0-9_]+)", re.IGNORECASE)
_WORK_TASK_RE = re.compile(
    r"work\s+kanban\s+task\s+(t_[A-Za-z0-9_]+)", re.IGNORECASE)


_WORKER_SESSION_PREFIXES = ("fleet:", "kanban:")


def _is_worker_session(session_id) -> bool:
    return str(session_id or "").startswith(_WORKER_SESSION_PREFIXES)


def _taskid_gating_disabled() -> bool:
    """Kill switch: restore legacy (ungated) card attribution."""
    try:
        return os.path.exists(
            os.path.expanduser("~/.hermes/bot/.disable_taskid_gating"))
    except Exception:
        return False


def _gate_task_id(task_id, source, session_id):
    """Return the card id to attribute, or None.

    A card tag is only trusted for ``fleet:``/``kanban:`` worker sessions, whether
    it came from the explicit ``X-Hermes-Task`` header or a worker-prompt marker.
    An incidental ``t_...`` marker in an interactive/goal prompt must not bill
    that session to (or cap it on) a card (2026-10-30 402 incident). Header tags
    are no longer trusted for arbitrary ``auto:`` sessions: no in-tree client
    sends that header (fleet workers use ``BUDGET_TASK_ID:`` prompts), so the
    extra trust only widened the spoofing surface (review PR #1179, finding 1).
    Full caller authentication is a separate trust-boundary change. The kill
    switch restores legacy behaviour.
    """
    if not task_id:
        return None
    if _taskid_gating_disabled():
        return task_id
    if not _is_worker_session(session_id):
        return None
    if source in ("header", "prompt"):
        return task_id
    return None


def _extract_task_id(headers, body: bytes):
    """Best-effort ``(card_id, source)`` for spend attribution.

    Priority: X-Hermes-Task header (``source="header"``) > an explicit
    worker-prompt marker or the gateway worker prompt ("work kanban task t_...")
    (``source="prompt"``). Never guesses a card from a generic title; returns
    ``(None, None)`` when the request carries no card tag. Callers must gate the
    result through :func:`_gate_task_id` before using it.
    """
    try:
        if headers is not None:
            raw = (headers.get("X-Hermes-Task", "") or "").strip()
            m = re.fullmatch(r"(t_[A-Za-z0-9_]+)", raw)
            if m:
                return m.group(1), "header"
    except Exception:
        pass
    if not body:
        return None, None
    try:
        text = body.decode("utf-8", "replace")
    except Exception:
        return None, None
    m = _BUDGET_TASK_RE.search(text) or _WORK_TASK_RE.search(text)
    return (m.group(1), "prompt") if m else (None, None)


def _extract_task_type(body: bytes):
    """Best-effort extraction of the `task_type` field from a request body.

    CG-5 (cost-gate-reform-v2 §CG-5): only plain string values count —
    anything else (numbers, null, lists, objects) is treated as unset.
    Whitespace-only values are unset. NEVER guessed, NEVER coerced.
    """
    if not body:
        return None
    try:
        obj = json.loads(body)
        if isinstance(obj, dict):
            tt = obj.get("task_type")
            if isinstance(tt, str):
                return tt.strip() or None
    except Exception:
        pass
    return None


def _resolve_task_type(headers, body: bytes):
    """Resolve the CG-5 task type for a request: X-Task-Type header wins.

    Precedence: ``X-Task-Type`` request header (stripped; empty/whitespace
    counts as absent) over the body ``task_type`` field. Returns None when
    neither is set — unknown/unset is logged as NULL, never guessed.
    Loopback trust boundary — same handling as X-Hermes-Session.
    """
    try:
        header_val = (headers.get("X-Task-Type", "") or "") if headers is not None else ""
        tt = header_val.strip()
        if tt:
            return tt
    except Exception:
        pass  # headers object misbehaving — fall through to body
    return _extract_task_type(body)


def _resolve_caller_class(headers) -> str:
    """Resolve the P0-3 caller class for a request from the X-Priority header.

    Returns ``"internal"`` (default) or ``"sold"``. Internal requests are
    ALWAYS served; sold requests are gated on pool exhaustion risk (PLAN
    P0-3 rugpull-resilience / ADR-007 Gate 2). The header is loopback-trusted
    (same boundary as X-Hermes-Session / X-Model-Tier — the proxy is
    localhost-only). Unknown/missing/empty values fall back to
    ``"internal"`` — a request is NEVER classified sold unless it explicitly
    says so (defensive default protects own workload).

    ``"aux"`` (D-134) is a third class for auxiliary/compression calls
    (X-Task-Type: compression/aux/auxiliary): they get a price cap in
    flat_router.apply_aux_cap so they never land on an expensive per-token lane.

    ``"async"`` (2026-10-12) is a fourth class for latency-tolerant, retryable
    work (batch/cron/bulk) via ``X-Priority: async``. It is gated like
    ``internal`` (never sold) but, on a flex-capable lane, opts into the
    provider's cheaper best-effort ``service_tier:"flex"`` (see ``_apply_flex``).
    """
    try:
        tt = (headers.get("X-Task-Type", "") or "") if headers is not None else ""
        if tt.strip().lower() in ("compression", "aux", "auxiliary"):
            return "aux"
    except Exception:
        pass
    try:
        val = (headers.get("X-Priority", "") or "") if headers is not None else ""
        cc = val.strip().lower()
        if cc in ("internal", "sold", "async"):
            return cc
    except Exception:
        pass  # headers object misbehaving — fall back to internal
    return "internal"


def _resolve_no_class_fallback(headers) -> bool:
    """Resolve the per-request "never substitute the model" opt-in.

    A review must be served by the family that was requested (the cross-family
    gate is meaningless on a substituted model). When ``X-No-Class-Fallback`` is
    truthy the D-138 sibling fallback (``_resolve_fallback_model``) is suppressed
    for this request: an undeliverable pool returns no candidates, so the caller
    gets the existing queue/last-resort/503 path instead of a silently-served
    DIFFERENT family. The header is loopback-trusted (same boundary as
    X-Hermes-Session / X-Model-Tier / X-Priority — the proxy is localhost-only).
    Default (missing/empty/falsey) = False → existing substitution behavior.
    """
    try:
        val = (headers.get("X-No-Class-Fallback", "") or "") if headers is not None else ""
        return val.strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        return False


def _model_family(model: str) -> str:
    """flat_router.model_family() wrapper; 'unknown' when unavailable."""
    try:
        from flat_router import model_family as _mf
        return _mf(model)
    except Exception:
        return "unknown"


def _served_family_allowed(served_model, review_family) -> bool:
    """A review may be served ONLY by its requested family (fail closed).

    F6 (D-128): the fallback paths already clamp to the family; this is the
    dial-time guard for the PRIMARY and last-resort lanes. An unknown family is
    refused for reviews (a registry model always resolves).
    """
    if not review_family:
        return True
    return _model_family(served_model) == review_family


def _provenance_headers(original_model, served_model,
                        review_family=None) -> list[tuple[str, str]]:
    """Served-model provenance attached to every response (F6, D-128).

    X-Hermes-Served-Model / -Family always; a review request also carries the
    requested family and a mismatch marker. The dial-time guard makes a
    mismatch unreachable — this header is the audit trail (a DeepSeek answer to
    a GLM review can never be silently relabelled).
    """
    try:
        served = str(served_model or original_model or "")
        if not served:
            return []
        fam = _model_family(served)
        out = [("X-Hermes-Served-Model", served),
               ("X-Hermes-Served-Family", fam)]
        if review_family:
            out.append(("X-Hermes-Requested-Family", str(review_family)))
            if fam != review_family:
                out.append(("X-Hermes-Family-Mismatch", "1"))
        return out
    except Exception:
        return []


def _is_review_request(model, headers) -> bool:
    """True for a request that MUST be answered by the requested family.

    A cross-family verdict is meaningless, so a review-family request may fall
    back only WITHIN its family. Recognised by the ``tier/review-*`` alias family
    or the loopback-trusted ``X-Task-Type: review`` header.
    """
    try:
        if isinstance(model, str) and model.startswith("tier/review-"):
            return True
    except Exception:
        pass
    try:
        tt = (headers.get("X-Task-Type", "") or "") if headers is not None else ""
        return tt.strip().lower() == "review"
    except Exception:
        return False


# ── Flex service tier (2026-10-12) ──────────────────────────────────────────
# DeepInfra's `service_tier:"flex"` bills ~20% less but is best-effort (docs:
# may wait up to 10 min, may 429). Only ASYNC/retryable traffic opts in;
# interactive/sold/priority stay standard. Policy: state/fleet/flex_policy.json
# (deployed to ~/.hermes/bot). Kill switch: ~/.hermes/bot/.disable_flex.
# Fail-open: a rejected flex dial retries the SAME lane at standard before the
# candidate queue advances.
_FLEX_CACHE = {"cfg": None, "ts": 0.0}


def _flex_policy() -> dict:
    """flex_policy.json (30s TTL). {} on any error."""
    now = time.time()
    if _FLEX_CACHE["cfg"] is not None and now - _FLEX_CACHE["ts"] < 30:
        return _FLEX_CACHE["cfg"]
    cfg: dict = {}
    try:
        p = Path.home() / ".hermes" / "bot" / "flex_policy.json"
        if p.exists():
            loaded = json.loads(p.read_text())
            if isinstance(loaded, dict):
                cfg = loaded
    except Exception:
        cfg = {}
    _FLEX_CACHE.update(cfg=cfg, ts=now)
    return cfg


def _flex_enabled() -> bool:
    try:
        if os.path.exists(os.path.expanduser("~/.hermes/bot/.disable_flex")):
            return False
    except Exception:
        pass
    return bool(_flex_policy().get("enabled", True))


# ── Upstream-4xx classification (t_7b67c71e) ────────────────────────────────
# 2026-10-12 lane starvation: a strict upstream (api.deepseek.com) returns
# HTTP 400 for REQUEST-CONTENT errors that say nothing about the lane's
# health. Measured live, every one of these fired from ordinary agent
# traffic, and each fell into the candidate loop's unconditional
# ``_mark_key_failure(<lane>, "dispatch_fail")`` → 30 s lane-wide backoff:
#   * "An assistant message with 'tool_calls' must be followed by tool
#      messages responding to each 'tool_call_id'."
#     (agent compaction drops a tool result)
#   * "The `reasoning_content` in the thinking mode must be passed back to
#      the API."      (thinking-model replay mismatch)
#   * "Prompt must contain the word 'json' in some form to use
#      'response_format' of type 'json_object'."
#   * "Empty input messages" / "Failed to deserialize the JSON body ..."
# With agent traffic emitting these constantly, the cheapest lane
# (deepseek, $0.07/M) was benched almost permanently, its Kalman went
# quiet, the priced pool emptied and EVERY request paid the last-resort
# cascade — the starvation this classifier exists to stop.
#
# A request-shaped 4xx is the CLIENT's fault: no lane health mutation, and
# the candidate loop stops cycling (every other lane would 400 the same
# body) and surfaces a clean 400 to the caller instead.

#: Substrings that mark an upstream 4xx as REQUEST-shaped (client's fault).
#: All are lowercased before matching.
_4XX_REQUEST_SHAPED_MARKERS: tuple[str, ...] = (
    # tool-call pairing (deepseek)
    "must be followed by tool messages responding to each 'tool_call_id'",
    "insufficient tool messages following tool_calls message",
    # thinking-mode replay (deepseek)
    "reasoning_content` in the thinking mode must be passed back",
    # structured-output gating (deepseek json_object)
    "must contain the word 'json' in some form",
    # request content errors (deepseek / generic strictness)
    "empty input messages",
    "failed to deserialize the json body",
    "messages: invalid type",
    "missing field `tool_call_id`",
)

#: Substrings that mark an upstream 4xx as LANE-shaped (this lane cannot
#: serve what was asked of it — route around it / fix its wiring).
_4XX_LANE_SHAPED_MARKERS: tuple[str, ...] = (
    "the supported api model names are",
    "model not found",
    "does not exist",
    "not a known model",
    "unsupported model",
    "authentication fails",
    "invalid api key",
    "permission denied",
    "access denied",
    "regionerror",
)


def _classify_upstream_4xx(code: int, body: str) -> str:
    """Classify an upstream 4xx as ``"request"`` or ``"lane"`` shaped.

    * ``"request"`` — the 4xx describes the REQUEST's content (tool pairing,
      thinking replay, json-mode gating, empty/malformed messages). The lane
      is innocent; the caller gets a clean 400 and NO health mutation.
    * ``"lane"`` — the 4xx indicts the lane itself (model not served here,
      auth/permission) or the body cannot be read; the legacy dispatch_fail
      benching (30 s) keeps protecting the pool.

    Fail-safe: unparseable/empty bodies and unmatched shapes return
    ``"lane"`` so an unknown strict upstream can never silently unbench a
    lane the old code would have benched. Never raises.
    """
    try:
        text = " ".join(str(body or "").lower().split())
        if not text:
            return "lane"
        for marker in _4XX_REQUEST_SHAPED_MARKERS:
            if marker in text:
                return "request"
        for marker in _4XX_LANE_SHAPED_MARKERS:
            if marker in text:
                return "lane"
        # A 404 is the upstream saying "no such endpoint/model HERE".
        if int(code) == 404:
            return "lane"
        # Deserialization / validation of OUR payload = request-shaped.
        if ("invalid_request_error" in text and (
                "deserialize" in text or "expected" in text)):
            return "request"
        # Unmatched 4xx: fail-safe to the legacy lane treatment.
        return "lane"
    except Exception:
        return "lane"


def _request_shaped_client_error(rq: dict) -> tuple[int, bytes]:
    """Build the client-facing (status, body) for a request-shaped upstream 4xx.

    ``rq`` is ``self._upstream_request_shaped`` — {code, provider, body}. The
    upstream's own error message is preserved so the caller can fix the body;
    a generic message is used when it cannot be parsed. Pure; never raises
    (falls back to a 400 with a generic message)."""
    code = 400
    msg = ""
    prov = None
    try:
        code = int((rq or {}).get("code") or 400)
        prov = (rq or {}).get("provider")
        try:
            msg = (json.loads((rq or {}).get("body") or "{}")
                   .get("error", {}).get("message") or "")
        except Exception:
            msg = ""
    except Exception:
        pass
    payload = json.dumps({
        "error": {
            "message": msg or "upstream rejected the request body",
            "type": "invalid_request_error",
            "code": "upstream_request_shaped",
            "provider": prov,
        }
    }).encode()
    return code, payload


def _apply_flex(body_json: dict, provider_name: str, caller_class: str) -> bool:
    """Set ``service_tier='flex'`` when the async class hits a flex-capable lane.

    Returns True when applied. Never raises (fails closed to standard tier).
    """
    try:
        if not _flex_enabled():
            return False
        cfg = _flex_policy()
        if provider_name not in (cfg.get("flex_lanes") or []):
            return False
        classes = cfg.get("classes") or {}
        if str(classes.get(caller_class, "")).lower() != "flex":
            return False
        body_json["service_tier"] = "flex"
        return True
    except Exception:
        return False


def _record_provider_exhaustion(model: str, candidates=None, egress_hint=None) -> None:
    """T3 (2026-09-24): persist a provider-exhaustion 503 so the failure signal
    is learnable instead of only living in board logs. Best-effort; never
    raises into the request path.
    """
    import json as _json
    import time as _time
    try:
        conn = sqlite3.connect(str(USAGE_DB), timeout=5)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS provider_exhaustion ("
                "ts REAL, model TEXT, candidates TEXT, egress_hint TEXT)")
            conn.execute(
                "INSERT INTO provider_exhaustion VALUES (?,?,?,?)",
                (_time.time(), model or "", _json.dumps(candidates or []),
                 egress_hint or ""))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _caller_from_tables(tcp_text: str, tcp6_text: str,
                        inode_pid: dict, port: int) -> int | None:
    """PURE matcher: given /proc/net/tcp{,6} TEXT and an inode->pid map, return
    the pid owning the ESTABLISHED socket whose LOCAL port is ``port``.

    Split out from the IO wrapper so it is unit-testable with fixtures (no
    /proc dependency). Returns None when the socket is gone or unresolvable —
    a short-lived client can close before we look, which is expected.
    """
    want = f"{port:04X}"
    for text in (tcp_text, tcp6_text):
        if not text:
            continue
        for ln in text.splitlines()[1:]:
            f = ln.split()
            if len(f) < 10 or f[3] != "01":      # 01 == ESTABLISHED
                continue
            if f[1].split(":")[1].upper() != want:
                continue
            pid = inode_pid.get(f[9])
            if pid:
                return pid
    return None


def _inode_pid_map() -> dict:
    """Map socket:[inode] -> pid by scanning /proc/<pid>/fd. Best-effort: other
    users' pids are unreadable and simply skipped."""
    m = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        d = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(d):
                try:
                    tgt = os.readlink(f"{d}/{fd}")
                except OSError:
                    continue
                if tgt.startswith("socket:["):
                    m[tgt[8:-1]] = int(pid)
        except OSError:
            continue
    return m


def _resolve_caller(client_port: int, user_agent: str = "") -> str | None:
    """Name the PROCESS behind one request: peer port -> socket inode -> pid.

    Returns ``"<pid> <cmdline>"`` (truncated) when resolvable, else
    ``"ua:<user-agent>"`` so the row is still attributable by client, else
    ``"unknown"``. Never raises — attribution must not break a request.
    """
    try:
        tcp = open("/proc/net/tcp").read()
        try:
            tcp6 = open("/proc/net/tcp6").read()
        except OSError:
            tcp6 = ""
        pid = _caller_from_tables(tcp, tcp6, _inode_pid_map(), client_port)
        if pid:
            try:
                cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace").strip()
            except OSError:
                cmd = ""
            out = f"{pid} {cmd}".strip()
            return out[:_PROXY_CALLER_MAXLEN]
    except Exception:
        pass
    ua = (user_agent or "").strip()
    return f"ua:{ua[:_PROXY_CALLER_MAXLEN - 3]}" if ua else "unknown"


# ── Router-side session attribution (2026-10-13) ────────────────────────────
# Defect (consult 2026-10-09): api_calls.session_id was stamped ONLY from the
# client-supplied `X-Hermes-Session` header, so the hub DB carried 267,293 of
# 533,430 rows (~50%) with session_id IS NULL. Unattributed rows are invisible
# to per-session accounting and force the Kalman endpoint models to be derived
# on incomplete data.
#
# The durable fix belongs in the ROUTER, not in each client/provider profile:
# the router is the one chokepoint EVERY inference call passes through, whereas
# a per-provider hook fails open (silent NULL) for every path that lacks it.
# When the header is absent the router stamps a deterministic, low-cardinality
# bucket namespaced under the RESERVED `auto:` prefix, so:
#   * no row is ever NULL (the literal defect),
#   * the value can never collide with, or masquerade as, a real client session
#     id (downstream can split "true session" from "router best-effort"), and
#   * determinism (not a random uuid) keeps the bucket stable so the endpoint
#     Kalman models can still converge on a given origin.
PROXY_SESSION_STAMPING = os.environ.get(
    "PROXY_SESSION_STAMPING", "1").lower() in ("1", "true", "yes")
ATTRIB_SYNTHETIC_PREFIX = "auto:"
ATTRIB_MAXLEN = int(os.environ.get("PROXY_ATTRIB_MAXLEN", "120") or 120)
_ATTRIB_SLUG_OK = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._@:+")


def _attrib_slug(text: str, maxlen: int = 48) -> str:
    """Collapse arbitrary text (cmdlines, User-Agents) to a slug safe to store.

    Drops control characters, spaces and path separators (mapped to a single
    ``-``) so the persisted value never carries a newline/tab/NUL or stray
    whitespace. Never returns empty — falls back to ``unknown``.
    """
    out: list[str] = []
    for ch in text:
        if ch in _ATTRIB_SLUG_OK:
            out.append(ch)
        elif out and out[-1] != "-":
            out.append("-")
    slug = "".join(out).strip("-.")
    return (slug[:maxlen] if slug else "unknown")


def _attribution_session_id(explicit, *, caller=None, user_agent="",
                           tunnel="") -> str:
    """Return the session id to persist for one request. NEVER NULL.

    ``explicit`` (the X-Hermes-Session header) wins verbatim when present.
    Otherwise synthesise ``auto:<slug>-<hash>`` from the best origin signal
    the router can observe, in priority order:

      1. explicit tunnel/node label  (cross-node attribution, D-125)
      2. resolved process caller     (``_resolve_caller`` cmdline)
      3. User-Agent                  (last-resort client class)

    Deterministic per origin so repeated calls from the same source share a
    bucket; distinct origins get distinct buckets. Bounded to ATTRIB_MAXLEN.
    """
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()[:ATTRIB_MAXLEN]
    if tunnel and str(tunnel).strip():
        origin = f"tunnel:{str(tunnel).strip()}"
    elif caller and caller != "unknown" and not str(caller).startswith("ua:"):
        origin = str(caller)
    elif caller and str(caller).startswith("ua:"):
        origin = str(caller)
    elif user_agent and str(user_agent).strip():
        origin = f"ua:{str(user_agent).strip()}"
    else:
        origin = "unknown"
    digest = hashlib.sha1(origin.encode("utf-8", "replace")).hexdigest()[:12]
    return f"{ATTRIB_SYNTHETIC_PREFIX}{_attrib_slug(origin)}-{digest}"[:ATTRIB_MAXLEN]


def _resolve_session_id(headers, caller=None):
    """Adapter the request handler calls: header mapping -> session id.

    Reads only the attribution headers (X-Hermes-Session / X-Hermes-Tunnel /
    X-Hermes-Node / User-Agent), never the body. Never raises — a broken header
    mapping degrades to a synthetic bucket rather than failing the request.
    When PROXY_SESSION_STAMPING is disabled, restores the legacy behaviour
    (NULL when the header is absent).
    """
    explicit = None
    user_agent = ""
    tunnel = ""
    try:
        explicit = headers.get("X-Hermes-Session")
    except Exception:
        explicit = None
    try:
        user_agent = headers.get("User-Agent") or ""
    except Exception:
        user_agent = ""
    try:
        tunnel = (headers.get("X-Hermes-Tunnel")
                  or headers.get("X-Hermes-Node") or "")
    except Exception:
        tunnel = ""
    if PROXY_SESSION_STAMPING:
        return _attribution_session_id(
            explicit, caller=caller, user_agent=user_agent, tunnel=tunnel)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()[:ATTRIB_MAXLEN]
    return None


def _response_finish_reason(response_buffer: bytes | bytearray) -> str | None:
    """Extract the final provider finish_reason from JSON or SSE, or None."""
    try:
        raw_objs = []
        try:
            whole = json.loads(bytes(response_buffer))
            if isinstance(whole, dict):
                raw_objs.append(whole)
        except Exception:
            for line in bytes(response_buffer).decode("utf-8", "ignore").splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    obj = json.loads(payload)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    raw_objs.append(obj)
        for obj in reversed(raw_objs):
            choices = obj.get("choices")
            if isinstance(choices, list) and choices:
                reason = (choices[0] or {}).get("finish_reason")
                if reason:
                    return str(reason)
    except Exception:
        pass
    return None


def _observed_output_tokens_per_second(
        completion_tokens, first_token_ms, duration_ms) -> float | None:
    """Generation rate after true first output; None when not measurable.

    The first output token was delivered at ``first_token_ms``. Exclude it from
    the numerator and divide remaining output tokens by the time since it first
    arrived. This is deliberately NOT total_tokens / whole-request duration.
    """
    try:
        completion = int(completion_tokens or 0)
        first = float(first_token_ms)
        total = float(duration_ms)
    except (TypeError, ValueError):
        return None
    if completion <= 1 or total <= first:
        return None
    elapsed_s = (total - first) / 1000.0
    # A buffered upstream can deliver the entire SSE body in one read: the first
    # chunk then arrives at (almost) the end and would imply an impossible rate.
    # Do not fabricate generation speed from that; the logger records the
    # observable request-average rate instead.
    if elapsed_s < 0.05:
        return None
    return (completion - 1) / elapsed_s


def _log_api_call(*, key_name=None, key_suffix=None, model=None,
                  prompt_tokens=0, completion_tokens=0, total_tokens=0,
                  tier=None, cache_hit=0, ollama_hit=0, ppq_hit=0,
                  status_code=None, error=None, duration_ms=None,
                  cost_usd=None, cost_source=None, session_id=None,
                  task_type=None, cached_tokens=0, caller=None,
                  first_token_ms=None, output_tokens_per_second=None,
                  finish_reason=None):
    """Log one API call event. Swallows all errors — logging must never break a request.

    cost_usd / cost_source (RP-2): the real $ cost of this call and how it was
    determined ('measured' from the response, 'estimated' from a rate model,
    'flat_rate' for subscriptions). Both default to NULL when unknown.

    session_id (productivity-gate §1.4): the originating agent session, from
    the X-Hermes-Session request header. NULL when the client doesn't send it
    (pre-upgrade agents, curl probes) — those rows stay unattributed and are
    covered by the time-window fallback join.

    task_type (CG-5, cost-gate-reform-v2 §CG-5): the caller-declared task
    type, from the X-Task-Type header (wins) or the body task_type field.
    NULL when unset/unknown — NEVER guessed. Threaded into EVERY logging
    site (z.ai primary, ollama_cloud, telnyx, external failover hops).

    cached_tokens (T4, cost-reduction-sprint): the number of PROMPT tokens
    the provider served from its prompt cache (usage.cache_read_input_tokens
    or usage.prompt_tokens_details.cached_tokens; 0 when absent). Persisted
    to the dedicated api_calls.cached_tokens column so cost analytics can
    price cached vs uncached prompt tokens differently (DeepSeek discounts
    cached prefixes ~10x). Defaults to 0.

    COST SAFETY NET: if cost_usd is None and key_name is a known provider,
    an estimated cost is computed via _estimate_cost_usd() before insert.
    This ensures cost_usd is NEVER NULL for known providers, even when
    _extract_cost() returns (None, None) due to parse failures, missing
    model rates, or unhandled provider branches. Source = 'estimated'.

    LATENCY: ``first_token_ms`` is the client-observed first streamed output
    (NULL when it was not measurably streamed). ``output_tokens_per_second`` is
    the post-first-token generation rate when measurable; if the upstream
    buffered the whole SSE body, callers pass None and the logger stores the
    observable request-average completion rate instead of a fabricated one.
    """
    # ── Caller attribution (2026-10-03) ──────────────────────────────────────
    # Handler._proxy sets this thread-local per request; the ~15 _log_api_call
    # call sites therefore do NOT need `caller` threaded through them. None when
    # PROXY_CALLER_TAGGING is off or the caller was unresolvable.
    if caller is None:
        caller = getattr(_REQ_CTX, "caller", None)
    task_id = getattr(_REQ_CTX, "task_id", None)

    # Every completed call gets an observed output rate. When first-token time
    # was captured this is the true post-first-token generation rate (passed by
    # the external dispatch path); otherwise it is explicitly the request-
    # average completion rate, not mislabeled as TTFT.
    if (output_tokens_per_second is None and completion_tokens
            and duration_ms and int(completion_tokens) > 0
            and float(duration_ms) > 0):
        output_tokens_per_second = (
            float(completion_tokens) / (float(duration_ms) / 1000.0))

    # ── Cost safety net: never insert NULL cost_usd for known providers ──
    if cost_usd is None and key_name:
        try:
            _est = _estimate_cost_usd(key_name, total_tokens or 0,
                                       model=model,
                                       prompt_tokens=prompt_tokens,
                                       completion_tokens=completion_tokens)
            if _est is not None and _est != float('inf'):
                cost_usd = _est
                if cost_source is None:
                    cost_source = 'estimated'
        except Exception:
            pass
    try:
        _usage_db().execute(
            "INSERT INTO api_calls (ts, key_name, key_suffix, model, prompt_tokens, "
            "completion_tokens, total_tokens, tier, cache_hit, ollama_hit, ppq_hit, "
            "status_code, error, duration_ms, cost_usd, cost_source, session_id, "
            "task_type, cached_tokens, caller, first_token_ms, "
            "output_tokens_per_second, finish_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), key_name, key_suffix, model, prompt_tokens, completion_tokens,
             total_tokens, tier, cache_hit, ollama_hit, ppq_hit, status_code, error,
             duration_ms, cost_usd, cost_source, session_id, task_type, cached_tokens,
             caller, first_token_ms, output_tokens_per_second, finish_reason))
    except Exception:
        # Fallback 1: task_type column absent (DB predates the CG-5
        # migration) — retry without task_type (it is nullable telemetry;
        # losing it is acceptable, losing the row is not).
        try:
            _usage_db().execute(
                "INSERT INTO api_calls (ts, key_name, key_suffix, model, prompt_tokens, "
                "completion_tokens, total_tokens, tier, cache_hit, ollama_hit, ppq_hit, "
                "status_code, error, duration_ms, cost_usd, cost_source, session_id, "
                "task_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), key_name, key_suffix, model, prompt_tokens, completion_tokens,
                 total_tokens, tier, cache_hit, ollama_hit, ppq_hit, status_code, error,
                 duration_ms, cost_usd, cost_source, session_id, task_id))
        except Exception:
            # Fallback 2: session_id column absent (DB predates the §1.4
            # migration) but cost columns present — retry without it.
            try:
                _usage_db().execute(
                    "INSERT INTO api_calls (ts, key_name, key_suffix, model, prompt_tokens, "
                    "completion_tokens, total_tokens, tier, cache_hit, ollama_hit, ppq_hit, "
                    "status_code, error, duration_ms, cost_usd, cost_source) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (time.time(), key_name, key_suffix, model, prompt_tokens, completion_tokens,
                     total_tokens, tier, cache_hit, ollama_hit, ppq_hit, status_code, error,
                     duration_ms, cost_usd, cost_source))
            except Exception:
                # Fallback 3: cost_usd/cost_source columns absent too (pre-RP-1
                # DB) — retry with the base columns so we don't lose the row.
                try:
                    _usage_db().execute(
                        "INSERT INTO api_calls (ts, key_name, key_suffix, model, prompt_tokens, "
                        "completion_tokens, total_tokens, tier, cache_hit, ollama_hit, ppq_hit, "
                        "status_code, error, duration_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (time.time(), key_name, key_suffix, model, prompt_tokens, completion_tokens,
                         total_tokens, tier, cache_hit, ollama_hit, ppq_hit, status_code, error,
                         duration_ms))
                except Exception:
                    pass


def _log_key_decision(*, chosen_key, reason, ours_pct=0, friend_pct=0,
                      ours_available=0, friend_available=0):
    """Log one key-selection decision. Swallows all errors."""
    try:
        _usage_db().execute(
            "INSERT INTO key_decisions (ts, chosen_key, reason, ours_pct, friend_pct, "
            "ours_available, friend_available) VALUES (?,?,?,?,?,?,?)",
            (time.time(), chosen_key, reason, ours_pct, friend_pct,
             ours_available, friend_available))
    except Exception:
        pass


# ── P3.4 Fix 2: routing_live_decisions table ────────────────────────────────
# Same schema as routing_shadow_decisions (so the two strategies can be
# compared in one query) PLUS a ``pace_mults`` column (JSON text) capturing
# the per-provider pace multipliers LiveRouter actually used. Mirrors the
# inline CREATE-TABLE-then-INSERT pattern of _log_rate_limit / _log_key_decision.
_ROUTING_LIVE_DECISIONS_SQL = """\
CREATE TABLE IF NOT EXISTS routing_live_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    live_provider TEXT,
    live_model TEXT,
    shadow_provider TEXT,
    shadow_model TEXT,
    shadow_cost REAL,
    live_cost REAL,
    tokens INTEGER,
    agree INTEGER,
    reason TEXT,
    pace_mults TEXT
);
"""


def _log_live_decision(*, provider, model=None, fallback=None,
                       fallback_model=None, reason="", pace_mults=None):
    """Log one LIVE LiveRouter failover decision to ``routing_live_decisions``.

    Column mapping (deliberate reuse of the shadow schema for direct
    comparison): ``live_provider``/``live_model`` = the provider LiveRouter
    chose and we routed to; ``shadow_provider``/``shadow_model`` = the
    fallback LiveRouter considered (second-cheapest viable); ``pace_mults``
    = JSON of the per-provider pace multipliers used (Fix 2).

    ``pace_mults`` may be a dict (JSON-encoded) or an already-serialised
    string. Never raises — logging must not break the hot failover path.
    """
    try:
        db = _usage_db()
        db.execute(_ROUTING_LIVE_DECISIONS_SQL)
        if pace_mults is None:
            pace_json = None
        elif isinstance(pace_mults, str):
            pace_json = pace_mults
        else:
            pace_json = json.dumps(pace_mults, default=str)
        db.execute(
            "INSERT INTO routing_live_decisions "
            "(ts, live_provider, live_model, shadow_provider, shadow_model, "
            " shadow_cost, live_cost, tokens, agree, reason, pace_mults) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), provider, model, fallback, fallback_model,
             None, None, 0, 1, reason if reason is not None else "", pace_json))
    except Exception:
        pass


def _consult_live_router(*, model: str | None = None,
                          task_type: str = "coding",
                          failure_counts: dict[str, int] | None = None):
    """Consult LiveRouter for a failover pick. Returns
    ``(provider, model, fallback, fallback_model)`` or ``(None, None, None,
    None)`` when disabled / unavailable / no viable pick. Never raises — any
    failure yields all-None so the caller falls through to the hardcoded
    ollama->external failover chain.

    This is the single shared entry point used by BOTH the best_key() Phase 5
    gate AND the request-handler retry-loop terminal fallback (P3.4 Fix 1).
    Centralising it here fixes the latent tuple-unpack bug (the old gate did
    ``_provider, _fallback = select_failover(...)`` then used ``_provider`` —
    a ``(provider, model)`` tuple — as the provider string, so the pick was
    never routable) and ensures the retry-loop bypass path actually engages
    LiveRouter under real dual-key-exhaustion.

    Kill switch: ``_LIVE_ROUTING_FLAG`` (``.enable_live_routing``) must exist.
    Side effect: logs the decision to ``routing_live_decisions`` (Fix 2).
    """
    if _LIVE_ROUTER is None or not os.path.exists(_LIVE_ROUTING_FLAG):
        return (None, None, None, None)
    try:
        _pw = None
        with lock:
            _pw = dict(_pace_windows) if _pace_windows else None
        if failure_counts is None:
            failure_counts = _snapshot_failures()
        (pick, pick_model), (fb, fb_model) = _LIVE_ROUTER.select_failover(
            quota_state=_snapshot_quota(),
            health_state=_snapshot_health(),
            peak=_is_peak_hour(),
            pace_windows=_pw,
            failure_counts=failure_counts,
            task_type=task_type,
            model=model,
        )
        if not pick:
            return (None, None, None, None)
        # Capture the ACTUAL pace multipliers LiveRouter used (single source
        # of truth — computed inside select_failover under its lock).
        try:
            pace_mults = _LIVE_ROUTER.last_pace_mults
        except Exception:
            pace_mults = None
        _log_live_decision(provider=pick, model=pick_model,
                           fallback=fb, fallback_model=fb_model,
                           reason=f"live_kalman_failover_{pick}",
                           pace_mults=pace_mults)
        return (pick, pick_model, fb, fb_model)
    except Exception:
        return (None, None, None, None)


def _log_rate_limit(*, key_used=None, attempt=0, duration_ms=None):
    try:
        _usage_db().execute(
            "CREATE TABLE IF NOT EXISTS rate_limit_samples ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "ts REAL NOT NULL,"
            "key_name TEXT,"
            "attempt_num INTEGER,"
            "duration_ms INTEGER,"
            "retry_after_estimate INTEGER DEFAULT 0)",
        )
        _usage_db().execute(
            "INSERT INTO rate_limit_samples (ts, key_name, attempt_num, duration_ms) VALUES (?,?,?,?)",
            (time.time(), key_used, attempt, duration_ms))
    except Exception:
        pass


def _log_model_decision(*, key_name=None, model=None, original_model=None,
                        tier=None, base_tier=None, hint=None, reason=None,
                        peak=0, hours_left=None, active_key=None):
    """Log one model-tier decision. Swallows all errors."""
    try:
        _usage_db().execute(
            "INSERT INTO model_decisions (ts, key_name, model, original_model, "
            "tier, base_tier, hint, reason, peak, hours_left, active_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), key_name, model, original_model,
             tier, base_tier, hint, reason, peak, hours_left, active_key))
    except Exception:
        pass


def _log_key_health(name: str, state: dict) -> None:
    """Upsert the current per-key circuit-breaker state into ``key_health``.

    One row per key (PRIMARY KEY = key_name) — queryable for dashboards and
    post-mortems. Called from _mark_key_failure / _mark_key_healthy on every
    state transition. Swallows all errors — never breaks a request."""
    try:
        _usage_db().execute(
            "INSERT INTO key_health (key_name, healthy, failure_count, "
            "last_failure_ts, last_error_type, backoff_until, "
            "disabled_manually, backoff_seconds, updated_ts) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(key_name) DO UPDATE SET "
            "healthy=excluded.healthy, failure_count=excluded.failure_count, "
            "last_failure_ts=excluded.last_failure_ts, "
            "last_error_type=excluded.last_error_type, "
            "backoff_until=excluded.backoff_until, "
            "disabled_manually=excluded.disabled_manually, "
            "backoff_seconds=excluded.backoff_seconds, "
            "updated_ts=excluded.updated_ts",
            (name,
             1 if state.get("healthy") else 0,
             int(state.get("consecutive_failures", 0)),
             state.get("last_failure_ts"),
             state.get("last_error_type"),
             state.get("backoff_until", 0),
             1 if state.get("disabled_manually") else 0,
             int(state.get("backoff_seconds", 0)),
             time.time()))
    except Exception:
        pass


# ── provider telemetry (Phase 2.5.1) ────────────────────────────────────────
# One row per proxied request: success/fail, latency, token-mismatch (fraud
# signal).  This is the data foundation for CPVO (cost-per-valid-output) and
# quality probes.  NEVER raises — telemetry failure is silent and must never
# break request handling.

_TELEMETRY_SCHEMA = """CREATE TABLE IF NOT EXISTS provider_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    provider TEXT NOT NULL,
    response_received INTEGER,
    response_valid INTEGER,
    latency_ms INTEGER,
    error_type TEXT,
    billed_tokens INTEGER,
    actual_tokens INTEGER,
    token_mismatch INTEGER,
    model TEXT
)"""


def _ensure_telemetry_table(conn: sqlite3.Connection | None) -> None:
    """Create the provider_telemetry table if it doesn't exist.

    Idempotent — safe to call on every request or at startup.  Swallows all
    errors so a schema migration failure never breaks request handling.

    Phase 4.5b: also adds the ``model`` column to legacy DBs that predate it
    (idempotent ALTER; the duplicate-column error is swallowed) so the
    model-aware CPVO calculator (``cpvo_calculator.py``) can track quality
    per ``(provider, model)`` pair.
    """
    if conn is None:
        return
    try:
        conn.execute(_TELEMETRY_SCHEMA)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_telemetry_ts "
            "ON provider_telemetry(ts)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_telemetry_provider "
            "ON provider_telemetry(provider)"
        )
        # Ensure legacy DBs (created before the model column was added to
        # _TELEMETRY_SCHEMA) get the column too.  Idempotent: the
        # OperationalError on a duplicate column is expected and swallowed.
        try:
            conn.execute(
                "ALTER TABLE provider_telemetry ADD COLUMN model TEXT"
            )
        except Exception:
            pass
    except Exception:
        pass


def _log_provider_telemetry(
    *,
    conn: sqlite3.Connection | None,
    provider: str | None,
    response_received: bool | None,
    response_valid: bool | None,
    latency_ms: int | None,
    error_type: str | None,
    billed_tokens: int | None,
    actual_tokens: int | None,
    token_mismatch: bool | None,
    model: str | None = None,
) -> None:
    """Insert one telemetry row.  NEVER raises — telemetry failure is silent.

    Called from the _proxy() finally block after every request completes.
    One INSERT per request using the existing shared DB connection.

    Phase 4.5b: ``model`` is the model that served the request.  When present
    it lets ``cpvo_calculator.CPVOCalculator`` track quality per
    ``(provider, model)`` pair.  Defaults to ``None`` for backward
    compatibility (legacy callers / pre-existing rows stay NULL).
    """
    if conn is None:
        return
    try:
        _ensure_telemetry_table(conn)
        conn.execute(
            "INSERT INTO provider_telemetry "
            "(ts, provider, response_received, response_valid, "
            "latency_ms, error_type, billed_tokens, actual_tokens, "
            "token_mismatch, model) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (datetime.now(timezone.utc).isoformat(),
             provider or "unknown",
             int(response_received) if response_received is not None else 0,
             int(response_valid) if response_valid is not None else 0,
             int(latency_ms) if latency_ms is not None else 0,
             error_type or "none",
             int(billed_tokens) if billed_tokens is not None else 0,
             int(actual_tokens) if actual_tokens is not None else 0,
             int(token_mismatch) if token_mismatch is not None else 0,
             model),
        )
    except Exception:
        pass


# ── global spend cap (runaway-loop circuit breaker) ─────────────────────────
# Tracks cumulative daily spend across ALL providers (z.ai, PPQ, OpenRouter).
# When the daily cap for a tier is exceeded, the proxy returns 503 — preventing
# runaway agent loops from burning unlimited tokens.
#
# z.ai models are $0/1M (subscription). External failover models have real
# per-token cost. The cap protects against the expensive external path.

# Spend caps deactivated (2026-08-20): the merchant module markets and
# wallet balance decide routing. Hard-coded caps block UX when we need
# things to work. Set env vars to re-enable if ever needed.
_SPEND_CAP_MANAGER = float(os.environ.get("SPEND_CAP_MANAGER", "inf"))
_SPEND_CAP_WORKER  = float(os.environ.get("SPEND_CAP_WORKER", "inf"))

# D6 (2026-09-02): metered-only cash breaker tiers. These are the providers
# where a request spends NEW money (pay-per-token / credits). Subscription
# lanes are deliberately absent. KEPT for accounting/alerting (cost-escalation
# cron reads daily_spend) but NO LONGER gates routing — the global spend cap
# is DEACTIVATED 2026-09-08 (operator override: markets + Kalman handle it
# via price, never a kill switch). See _check_global_spend_cap docstring.
_METERED_SPEND_TIERS = frozenset({
    "neuralwatt", "routstr", "routstrd", "deepinfra",
    "telnyx", "ppq", "openrouter",
})

# ── Cost per 1M tokens (RP-4: real_price_tracker is the source of truth) ──────
# Hardcoded rate constants have been replaced by real_price_tracker.
# get_rate_with_fallback() resolves: real data → Ollama API → LAST_RESORT_RATES.
# The values below are EMERGENCY FALLBACKS for when the tracker module fails to
# import — they mirror LAST_RESORT_RATES in src/real_price_tracker.py.
_FALLBACK_OLLAMA_CLOUD_BASE = 0.0155    # was 0.024 (35% wrong); measured = 0.0155
_FALLBACK_OLLAMA_CLOUD_EXTRA = 0.15     # above-quota rate
_FALLBACK_RATES: dict[str, float] = {
    "ollama_cloud": _FALLBACK_OLLAMA_CLOUD_BASE,
    "ollama_cloud_2": _FALLBACK_OLLAMA_CLOUD_BASE,
    "ollama_cloud_4": _FALLBACK_OLLAMA_CLOUD_BASE,
    "opencode_go":  0.0155,   # $10/mo flat-rate → marginal $0, floored
    "neuralwatt":   2.21,     # glm-5.2 blended (primary model, conservative seed)
    "friend":       0.015,    # z.ai $300/yr amortized seed
    "ours":         0.03,     # z.ai $960/yr amortized seed
    "deepinfra":    0.15,   # DeepSeek-V4.1-Flash flex blended (2026-10-12; was 1.30)
    "telnyx":       1.50,     # blended fallback (was 5.40 — 100x too high)
}

# ── Telnyx per-model rates ($/M tokens) ──────────────────────────────────────
# Sourced from https://telnyx.com/pricing.md (2026-08-21).  Three rate tiers:
#   input        — uncached prompt tokens
#   cached_input — prompt tokens served from Telnyx's prompt cache (~17% of
#                  input price; Telnyx applies caching automatically and
#                  reports hit count via usage.prompt_tokens_details.cached_tokens)
#   output       — completion tokens (never cached)
# Used by _extract_cost() for granular per-request cost tracking.  The
# calibration factor from periodic balance API checks is now a slow
# corrective on top of the cached-aware per-call math (should converge to
# ~1.0 instead of the old 0.001 floor).
_TELNYX_MODEL_RATES: dict[str, dict[str, float]] = {
    "moonshotai/Kimi-K3":           {"input": 2.70,  "cached_input": 0.46,  "output": 13.50},
    "moonshotai/Kimi-K2.5":         {"input": 0.95,  "cached_input": 0.16,  "output": 4.00},
    "moonshotai/Kimi-K2-5":         {"input": 0.95,  "cached_input": 0.16,  "output": 4.00},
    "zai-org/GLM-5.2":              {"input": 1.40,  "cached_input": 0.26,  "output": 4.40},  # GLM-5.1-FP8 rate
    "thudm/glm-5.1-fp8":            {"input": 1.40,  "cached_input": 0.26,  "output": 4.40},
    "MiniMaxAI/MiniMax-M3-MXFP8":   {"input": 0.51,  "cached_input": 0.102, "output": 2.04},
    "minimax/minimax-m2-5":         {"input": 0.51,  "cached_input": 0.102, "output": 2.04},
    "openai/gpt-5":                 {"input": 1.25,  "cached_input": 0.21,  "output": 10.00},  # 17% est.
    "anthropic/claude-haiku-4-5":   {"input": 1.00,  "cached_input": 0.17,  "output": 5.00},   # 17% est.
}

# OpenRouter per-model rates (from openrouter.ai/api/v1/models, refreshed
# 2026-10-10 by t_0cfd0899 — see the block comment below).
# Used by _get_provider_cost so the failover sorts by REAL prices.
#
# ── PROVENANCE + REFRESH POLICY (2026-10-10, t_0cfd0899) ────────────────────
# The F1 price audit (scripts/fleet/price_truth_audit.py) compares every row of
# this table against the VENDOR's own published figure and found 12 lanes out of
# tolerance. Two distinct causes, two distinct fixes:
#
#  (1) The rows below were a frozen 2026-08-14 copy of OpenRouter's CATALOG card
#      (`/api/v1/models` → `pricing`, per-token strings × 1e6). OpenRouter's
#      catalog price is the price of ONE listing — the model's default route —
#      and its price-based routing has since moved several models onto cheaper
#      third-party listings, so the frozen numbers described routes nobody uses
#      any more. Refreshed to the live catalog card (fetched 2026-10-10):
#        z-ai/glm-5.2               0.63/1.98   → 0.06  / 7.00   (Wafer default)
#        moonshotai/kimi-k3         3.00/15.00  → 0.64  / 13.50  (InferenceNet)
#        deepseek/deepseek-v4-flash 0.14/0.28   → 0.0111/ 1.28   (Relace)
#        deepseek/deepseek-v4-pro   0.53/2.12   → 0.9483/ 1.8966 (StreamLake)
#      Note the direction on the live v4-pro lane: we believed $0.53/M input
#      where the vendor's own card says $0.9483/M — a 1.8x UNDER-belief on a lane
#      the failover sorts by price (the "money bleed" direction).
#  (2) deepseek/deepseek-v4.1-flash is deliberately NOT the catalog card: we pin
#      that lane to one upstream, so its truth is that upstream's published card
#      (see the entry's own comment). Its vendor figure is declared in
#      state/fleet/vendor_truth_sources.json → providers.openrouter
#      .per_model_rate_source, which is what makes the comparison like-for-like.
#
# Policy: a row here is a SNAPSHOT of a vendor card with a date, never a guess.
# When the audit fires, re-read the vendor endpoint named in the entry's comment
# (or in vendor_truth_sources.json), update the number AND the date, and cite
# the URL + the exact $/M figures in the commit message. Never widen the
# tolerance to silence the audit (see the audit's docstring: exit 2 is the
# finding, exit 0 is the truth).
#
# deepseek/deepseek-v4-flash is a LEGACY id (the fleet serves V4.1 through
# `deepseek/deepseek-flash`; _MODEL_ID_TO_PROVIDER_ID redirects this spelling to
# the v4.1-flash row, so this row is not on the canonical cost-lookup path). It
# is kept — and kept truthful — rather than deleted so that (a) a legacy-spelling
# lookup still finds a real rate instead of falling through to a generic one, and
# (b) the audit keeps a live comparison on the id rather than losing coverage.
_OPENROUTER_MODEL_RATES: dict[str, dict[str, float]] = {
    # 2026-10-12 (pr/or-rates-fix): refreshed from the live authenticated
    # OpenRouter GET to the values the deployed state/fleet/or_model_rates.json
    # now carries (kimi 0.73/10.00 cached 0.55, v4-flash 0.03/1.28 cached 0.03,
    # v4-pro 0.424212/0.848424 cached 0.035351). The JSON is the live table; this
    # dict is the FALLBACK seed for a node without the repo, so it must stay
    # truthful too (tests/test_or_model_rates.py asserts the two agree).
    "z-ai/glm-5.2":                {"input": 0.06,   "output": 7.00},
    "z-ai/glm-5.3-flash":          {"input": 0.0375, "output": 0.125, "cached_input": 0.0075},
    "qwen/qwen4-35b-a3b":          {"input": 0.024,  "output": 0.144, "cached_input": 0.0012},
    "moonshotai/kimi-k3":          {"input": 0.73,   "output": 10.00, "cached_input": 0.55},
    "deepseek/deepseek-v4-flash":  {"input": 0.03,   "output": 1.28,  "cached_input": 0.03},
    "deepseek/deepseek-v4-pro":    {"input": 0.424212, "output": 0.848424, "cached_input": 0.035351},
    # tencent/hy4-preview (2026-09-27, pr/hy4-reviewer) — live OpenRouter
    # pricing for all three upstreams (Tencent / Novita / SiliconFlow):
    # $0.834 in / $0.042 cached / $2.501 out per M, implicit caching NOT
    # supported (canary measured cached_tokens=0 on a repeated 36,035-token
    # prompt, so the cached rate is unusable and every request pays full
    # input). Without this entry the lane was silently priced by the generic
    # openrouter fallback (~$1.50/M) and the Kalman would learn the wrong
    # number. NOTE the known fleet gap: this is a PER-MODEL table, so the
    # provider-level _SEED_RATES['openrouter']/['deepinfra'] still understate
    # Hy4's real cost in the seed path — separate track, out of scope here.
    "tencent/hy4-preview":         {"input": 0.834, "output": 2.501},
    # deepseek/deepseek-v4.1-flash — CACHE-AWARE per-model rate for the lane we
    # PIN to a specific upstream (state/fleet/or_upstream_order.json → order[0]
    # InferenceNet; see _or_provider_preference). The OpenRouter DEFAULT
    # (documented price-based load balancing) rotates the upstream per request,
    # so a second identical prompt is served by a DIFFERENT provider,
    # `cached_tokens` stays 0 and we pay the full input rate every call. Measured
    # live 2026-09-27 on a 16,153-token prefix (canary:
    # ~/reports/canary/or-deepseek-cache-probe-2026-09-27.json, writeup:
    # ~/reports/or-cache-pinning-finding-2026-09-27.md): default routing cached=0
    # across two passes (Parasail → Novita); pinned to InferenceNet the second
    # pass served 16,128 tokens cached (26x cheaper per call).
    # Values are the PINNED UPSTREAM's own published card — the like-for-like
    # truth for this lane — NOT the catalog card:
    #   openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash/endpoints
    #   2026-10-12 (pr/or-rates-fix): InferenceNet inference-net/fp8 = $0.077 in /
    #   $0.01 cached_read / $0.55 out per M. Superseded readings of the SAME
    #   upstream: 2026-10-10 $0.105 / $0.015 / $0.60 (t_0cfd0899) and 2026-09-27
    #   $0.035 / $0.001 / $0.29 — the live vendor card keeps moving and this row
    #   must be re-read with it (the exact drift the F1 price audit exists to
    #   catch; it must be compared against the pinned upstream's card, which
    #   state/fleet/vendor_truth_sources.json declares via
    #   providers.openrouter.per_model_rate_source). The model's CATALOG card is
    #   a different listing ($0.30 in / $1.20 out = Baidu/Parasail/Together/…),
    #   so comparing this lane against it would compare two different upstreams.
    # The `cached_input` key is what selects the cache-aware blend below; rate
    # entries WITHOUT it keep the legacy plain blend (see
    # _telnyx_cache_aware_blended_rate for the same shape on the telnyx lane).
    "deepseek/deepseek-v4.1-flash": {"input": 0.077, "cached_input": 0.01, "output": 0.55},
    # 1017 (2026-10-26): PINNED InferenceNet card, not the catalog card.
    "deepseek/deepseek-v4.1-flash-1017": {"input": 0.088, "cached_input": 0.009, "output": 0.698},
    # 2026-12-15: 1214 pinned InferenceNet card (OpenRouter guardrail currently
    # blocks this model; Ollama Cloud is the live serving lane).
    "deepseek/deepseek-v4.1-flash-1214": {"input": 0.088, "cached_input": 0.009, "output": 0.698},
}

# PPQ per-model rates (from api.ppq.ai/v1/models pricing field, 2026-08-14).
_PPQ_MODEL_RATES: dict[str, dict[str, float]] = {
    "z-ai/glm-5.2":                {"input": 1.477,  "output": 4.642},
    # 2026-10-26: distinct 1017 snapshot; PPQ's published card.
    "deepseek/deepseek-v4.1-flash-1017": {"input": 0.3165, "cached_input": 0.00633, "output": 1.266},
    # 2026-12-15: PPQ 1214 published card ($/M).
    "deepseek/deepseek-v4.1-flash-1214": {"input": 0.1055, "cached_input": 0.00211, "output": 0.422},
    "moonshotai/kimi-k3":          {"input": 3.165,  "output": 15.825},
    "deepseek/deepseek-v4-flash":  {"input": 0.1477, "output": 0.2954},
}

# Map proxy model IDs to provider-specific model IDs for rate lookup.
# The proxy uses short IDs (e.g. "glm-5.2") but providers use vendor-prefixed IDs.
_MODEL_ID_TO_PROVIDER_ID: dict[str, dict[str, str]] = {
    "glm-5.2": {
        "telnyx": "zai-org/GLM-5.2",
        "openrouter": "z-ai/glm-5.2",
        "ppq": "z-ai/glm-5.2",
        "neuralwatt": "glm-5.2",
    },
    # glm-5.3 entry REMOVED (2026-09-05) — neuralwatt no longer routes glm-5.3
    # (see flat_router PROVIDER_MODELS). This map (_MODEL_ID_TO_PROVIDER_ID) is
    # cost-lookup only; the leftover "neuralwatt":"glm-5.3" identity entry is now
    # dead and was a no-op (NEURALWATT_RATES has no glm-5.3 key).
    "kimi-k3": {
        "telnyx": "moonshotai/Kimi-K3",
        "openrouter": "moonshotai/kimi-k3",
        "ppq": "moonshotai/kimi-k3",
        "neuralwatt": "kimi-k3",
    },
    # 2026-09-27 (pr/ds-v41-consolidation): this table is COST LOOKUP ONLY and
    # is keyed by the model id as it arrives (canonical OR a legacy spelling).
    # Every DeepSeek-flash key therefore resolves to that provider's V4.1 native
    # id — never to an older-V4 slug. The legacy keys are kept so a cost lookup
    # for a legacy spelling still finds the right rate row instead of silently
    # falling through to a generic provider rate.
    "deepseek/deepseek-flash": {
        "openrouter": "deepseek/deepseek-v4.1-flash",
        "neuralwatt": "deepseek-v4.1-flash",
        "deepseek": "deepseek-flash",
    },
    "deepseek/deepseek-v4-flash": {
        "openrouter": "deepseek/deepseek-v4.1-flash",
        "neuralwatt": "deepseek-v4.1-flash",
        "deepseek": "deepseek-flash",
    },
    # Fleet-internal general workhorse alias (2026-10-08): the COST-LOOKUP row
    # for the id the general tiers request. 2026-11-03
    # (pr/workhorse-multilane-and-402): this row is now MULTI-LANE. The alias is
    # a DeepSeek V4.1 Flash identity, so every lane that genuinely serves the
    # same model carries it. A single funded DeepSeek Direct key is no longer
    # the alias's only possible lane.
    "hermes/workhorse": {
        "deepseek": "deepseek-flash",
        "openrouter": "deepseek/deepseek-v4.1-flash",
        "neuralwatt": "deepseek-v4.1-flash",
        "deepinfra": "deepseek-ai/DeepSeek-V4.1-Flash",
        "ollama_cloud": "deepseek-v4.1-flash",
        "ollama_cloud_4": "deepseek-v4.1-flash",
        "routstr": "deepseek-v4.1-flash",
        "routstrd": "deepseek-v4.1-flash",
    },
    "deepseek-v4-flash": {
        "neuralwatt": "deepseek-v4.1-flash",
        "deepseek": "deepseek-flash",
    },
    # NOTE (known, deliberate): there is no "ppq" entry for the flash ids — PPQ
    # advertises no V4.1 flash slug (see _PROVIDER_MODEL_NAMES["ppq"]), so PPQ
    # falls through to the generic provider-level cost resolution. The now-dead
    # _PPQ_MODEL_RATES["deepseek/deepseek-v4-flash"] row is left in place (it is
    # unreachable) because another worker owned the per-model rate work.
    # chutes is intentionally absent: its only deepseek slug is the older V4,
    # re-keyed to the distinct opt-in id (no default routing reaches it).
    "deepseek-v4-pro": {
        "neuralwatt": "deepseek-v4-pro",
        "deepseek": "deepseek-v4-pro",
    },
    "gemma-4-31b": {
        "neuralwatt": "gemma-4-31b",
    },
    # tencent/hy4-preview (2026-09-27, pr/hy4-reviewer): REQUIRED for the
    # _OPENROUTER_MODEL_RATES entry to be reachable — _get_provider_cost()
    # resolves provider_model = _MODEL_ID_TO_PROVIDER_ID[model][provider] FIRST
    # and only then looks the rate up, so without this row the per-model rate is
    # dead code and the lane falls through to the generic openrouter fallback
    # (the exact mispricing this change is meant to prevent).
    "tencent/hy4-preview": {
        "openrouter": "tencent/hy4-preview",
    },
    "qwen4-35b-a3b": {
        "openrouter": "qwen/qwen4-35b-a3b",
    },
    # deepseek/deepseek-flash → the OpenRouter slug for DeepSeek V4.1 Flash
    # (2026-09-27, pr/or-permodel-pin). REQUIRED for the cache-aware
    # _OPENROUTER_MODEL_RATES entry above to be reachable — the same trap
    # documented for tencent/hy4-preview: _get_provider_cost resolves
    # provider_model = _MODEL_ID_TO_PROVIDER_ID[model][provider] FIRST, so
    # without this row the canonical id falls through to the generic
    # model_matrix / real_price_tracker / PPQ fallback (measured before the
    # change: $0.135/M "last-resort ESTIMATE", i.e. a number with no relation
    # to the cache economics we actually pay).
    "deepseek/deepseek-flash": {
        "openrouter": "deepseek/deepseek-v4.1-flash",
    },
    # The OpenRouter slug is itself a real inbound model id (clients and canaries
    # address the lane directly). Identity row so the model SPELLING alone can't
    # bypass the cache-aware rate above and fall through to the generic
    # $0.135/M last-resort estimate.
    "deepseek/deepseek-v4.1-flash": {
        "openrouter": "deepseek/deepseek-v4.1-flash",
    },
    "deepseek/deepseek-v4.1-flash-1017": {
        "openrouter": "deepseek/deepseek-v4.1-flash-1017",
        "deepinfra": "deepseek-ai/DeepSeek-V4.1-Flash-1017",
        "ppq": "deepseek/deepseek-v4.1-flash-1017",
    },
    "deepseek/deepseek-v4.1-flash-1214": {
        "openrouter": "deepseek/deepseek-v4.1-flash-1214",
        "deepinfra": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
        "ppq": "deepseek/deepseek-v4.1-flash-1214",
        "deepseek": "deepseek-flash",
    },
}

# ── OpenRouter upstream pin (prefix-cache preservation) ─────────────────────
#
# OpenRouter's DEFAULT routing is price-based load balancing: it re-picks the
# upstream per request. Measured live 2026-09-27 on `deepseek/deepseek-v4.1-flash`
# with an identical 16,153-token prefix: pass 1 served by Parasail, pass 2 by
# Novita, `cached_tokens` = 0 on both — a different provider cannot see the
# previous provider's KV/prefix cache, so we pay the FULL input rate on every
# call (and the ~26x cheaper cached rate is unreachable). Pinned to InferenceNet,
# pass 2 served 16,128 tokens from cache.
#
# So an OR request for a cache-eligible model carries an explicit
# `provider.order` (cache-capable upstreams, cheapest first) with
# `allow_fallbacks: true` so OR still serves the request if our preferred
# upstreams are unhealthy.
#
# The ORDER IS CONFIGURATION AS CODE: the versioned file
# `state/fleet/or_upstream_order.json` (repo) → deployed to the bot dir by role
# 29-live-router. Nothing about which upstreams we prefer is hardcoded here.
#
# Kill switch (checked PER REQUEST, like the other flags):
#   touch ~/.hermes/bot/.disable_or_provider_pin   → no `provider` field is sent,
#                                                    i.e. today's rotation behaviour
#   rm    ~/.hermes/bot/.disable_or_provider_pin   → pin re-enabled
_OR_UPSTREAM_ORDER_PATH = os.path.expanduser("~/.hermes/bot/or_upstream_order.json")
_OR_PIN_DISABLE_FLAG = os.path.expanduser("~/.hermes/bot/.disable_or_provider_pin")
_or_upstream_order_cache: dict = {"data": None, "ts": 0.0}
_OR_UPSTREAM_ORDER_TTL = 30.0  # seconds — picks up a redeploy without a restart


def _or_upstream_order_config() -> dict:
    """Load the versioned OR upstream-order config (short TTL, never raises).

    Returns {} for a missing/corrupt/non-dict file so callers fail open to
    OpenRouter's default routing rather than breaking the request.
    """
    now = time.time()
    cached = _or_upstream_order_cache.get("data")
    if cached is not None and now - float(_or_upstream_order_cache.get("ts") or 0.0) < _OR_UPSTREAM_ORDER_TTL:
        return cached
    data: dict = {}
    try:
        with open(_OR_UPSTREAM_ORDER_PATH) as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}
    _or_upstream_order_cache["data"] = data
    _or_upstream_order_cache["ts"] = now
    return data


# OpenRouter per-model RATES are also configuration as code (pr/or-rates-cac,
# 2026-10-12): the versioned file `state/fleet/or_model_rates.json` (repo) is
# deployed to the bot dir by role 29-live-router — the same pattern as
# or_upstream_order.json above. `_OPENROUTER_MODEL_RATES` (near _PPQ_MODEL_RATES)
# stays as the hard-coded FALLBACK SEED: this loader returns its rows whenever
# the deployed file is missing/corrupt, and the file's rows whenever it exists
# and parses — so a price update is a data edit + redeploy, never an engine
# edit + restart (that was the 8-violation F1 drift this kills).
#
# File shape: {"version": 1, "updated": <date>, "models": {<or-model-id>: {
#   "input": f, "output": f, "cached_input": f (optional), "upstream": <name
#   for pinned lanes>, "fetched": <date>}}}. `cached_input` selects the
# cache-aware blend in _get_provider_cost, exactly like the seed rows.
_OR_MODEL_RATES_PATH = os.path.expanduser("~/.hermes/bot/or_model_rates.json")
_or_model_rates_cache: dict = {"data": None, "ts": 0.0}
_OR_MODEL_RATES_TTL = 300.0  # seconds — a redeployed card lands within 5 min


def _or_model_rates_config() -> dict:
    """Load the versioned OR per-model rate table (TTL cache, never raises).

    Returns ``{"version": 1, "updated": ..., "models": {<id>: {input, output,
    cached_input?, ...}}}``. The deployed JSON wins when it exists and parses;
    the hard-coded `_OPENROUTER_MODEL_RATES` seed is the fallback, so a
    missing/corrupt file degrades to the last-known-good numbers instead of
    breaking the request or silently dropping per-model coverage.
    """
    now = time.time()
    cached = _or_model_rates_cache.get("data")
    if cached is not None and now - float(_or_model_rates_cache.get("ts") or 0.0) < _OR_MODEL_RATES_TTL:
        return cached
    models: dict = {}
    try:
        with open(_OR_MODEL_RATES_PATH) as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            m = loaded.get("models")
            if isinstance(m, dict):
                models = {str(k): v for k, v in m.items() if isinstance(v, dict)}
    except Exception:
        models = {}
    if not models:
        # one-liner, not a per-request log: the proxy logs to the journal and
        # a missing/corrupt deployed file is a deploy problem, not per-request
        # noise. Fall back to the hard-coded seed (never raises).
        try:
            sys.stderr.write(
                f"[zai-proxy] or_model_rates.json missing/corrupt at "
                f"{_OR_MODEL_RATES_PATH}; using _OPENROUTER_MODEL_RATES seed\n")
            sys.stderr.flush()
        except Exception:
            pass
        models = dict(_OPENROUTER_MODEL_RATES)
    data = {"version": 1, "updated": None, "models": models}
    _or_model_rates_cache["data"] = data
    _or_model_rates_cache["ts"] = now
    return data


def _or_provider_preference(model_id: str | None) -> dict | None:
    """Ordered upstream preference for an OpenRouter request, or None.

    Returns ``{"order": [...], "allow_fallbacks": bool}`` for a model the
    versioned config covers — i.e. a cache-eligible model we want held on a
    cache-capable upstream instead of letting OR rotate per request.

    Returns None (today's behaviour: no `provider` field) when the kill switch
    exists, the config is absent/unreadable, the model is not covered, or the
    order list is empty/invalid. Never raises.
    """
    try:
        if os.path.exists(_OR_PIN_DISABLE_FLAG):
            return None
        if not model_id:
            return None
        cfg = _or_upstream_order_config()
        models = cfg.get("models") if isinstance(cfg, dict) else None
        entry = models.get(model_id) if isinstance(models, dict) else None
        if not isinstance(entry, dict):
            return None
        raw_order = entry.get("order")
        if not isinstance(raw_order, list):
            return None
        order = [str(p).strip() for p in raw_order
                 if isinstance(p, str) and str(p).strip()]
        if not order:
            return None
        return {
            "order": order,
            "allow_fallbacks": bool(entry.get("allow_fallbacks", True)),
        }
    except Exception:
        return None


def _apply_or_provider_pin(provider_name: str, body_json: dict,
                           model_id: str | None) -> bool:
    """Attach the OpenRouter upstream preference to an outgoing payload.

    Mutates *body_json* in place and returns True when a preference was
    attached. No-op (False) for any non-OpenRouter provider, when the caller
    already sent an explicit `provider` object (their intent wins), and
    whenever _or_provider_preference() returns None.
    """
    try:
        if provider_name != "openrouter":
            return False
        if not isinstance(body_json, dict):
            return False
        if isinstance(body_json.get("provider"), dict):
            return False
        pref = _or_provider_preference(model_id)
        if pref is None:
            return False
        body_json["provider"] = pref
        return True
    except Exception:
        return False


# Blended rate ratio: typical LLM usage is ~3:1 input:output tokens.
# Used to compute a single $/M number from input + output rates.
_BLENDED_RATIO_INPUT = 0.75  # 3 parts input
_BLENDED_RATIO_OUTPUT = 0.25  # 1 part output


def _blended_rate(input_rate: float, output_rate: float) -> float:
    """Compute blended $/M from input + output rates (3:1 ratio)."""
    return input_rate * _BLENDED_RATIO_INPUT + output_rate * _BLENDED_RATIO_OUTPUT


# Rolling Telnyx cache-hit ratio (prompt tokens served from cache vs total).
# Used by _get_provider_cost so the failover sort ranks Telnyx fairly for
# our cache-heavy (repeated-context) workload — without it, Telnyx's full
# input rate makes it look ~6x more expensive than it actually is.
_telnyx_cache_hit_ratio: float = 0.99  # default: our workload is ~99% cache
_telnyx_cache_ratio_ts: float = 0.0


def _refresh_telnyx_cache_hit_ratio() -> float:
    """Recompute the rolling cache-hit ratio from recent telnyx api_calls.

    Cached/total prompt tokens over the last 200 telnyx calls. Falls back
    to the last known value (default 0.99) if the DB is unreachable or no
    rows have cached_tokens yet. Refreshed lazily (5-min TTL)."""
    global _telnyx_cache_hit_ratio, _telnyx_cache_ratio_ts
    now = time.time()
    if now - _telnyx_cache_ratio_ts < 300:  # 5-min TTL
        return _telnyx_cache_hit_ratio
    _telnyx_cache_ratio_ts = now
    try:
        row = _usage_db().execute(
            "SELECT SUM(prompt_tokens), SUM(cache_hit) FROM ("
            "  SELECT prompt_tokens, cache_hit FROM api_calls "
            "  WHERE tier='telnyx' AND prompt_tokens > 0 "
            "  ORDER BY ts DESC LIMIT 200)"
        ).fetchone()
        total_prompt = int(row[0] or 0)
        total_cached = int(row[1] or 0) if row[1] is not None else 0
        if total_prompt > 0 and total_cached > 0:
            _telnyx_cache_hit_ratio = max(0.0, min(1.0, total_cached / total_prompt))
    except Exception:
        pass  # keep last known / default
    return _telnyx_cache_hit_ratio


# OpenRouter measured cache-hit ratio for our repeated-context workload.
#
# 91% — measured live 2026-09-27 on the pinned route: 16,128 of 16,153 prompt
# tokens served from the upstream prefix cache (~/reports/or-cache-pinning-
# finding-2026-09-27.md). Applied ONLY to _OPENROUTER_MODEL_RATES entries that
# declare a `cached_input` tier; the legacy {input, output} shape is untouched.
# NOTE (honest gap, out of scope for this increment): the hit ratio is a
# measured CONSTANT here, not a live rolling measurement like
# _refresh_telnyx_cache_hit_ratio() — our OR rows currently log cache_hit=0
# because OpenRouter's default routing never produced a hit to log. Revisit
# once the pin is live and real cached_tokens accumulate.
_openrouter_cache_hit_ratio: float = 0.91


def _openrouter_cache_aware_blended_rate(rates: dict) -> float:
    """Blended $/M for OpenRouter accounting for the prompt-cache hit ratio.

    Mirrors _telnyx_cache_aware_blended_rate: input is split into cached
    (× cached_input) and uncached (× input) per the measured hit ratio; output
    stays at full rate. The standard 3:1 input:output blend then applies.

    Rationale: on the OpenRouter lane the cache is the dominant term — with a
    cache-capable upstream pinned, 91% of prompt tokens bill at $0.001/M
    instead of $0.035/M. Pricing OR off the FULL input rate (or a provider-level
    seed) overstates our real cost by ~4.5x and mis-sorts the failover order.
    """
    input_rate = rates.get("input", 0.0)
    cached_rate = rates.get("cached_input", input_rate)
    output_rate = rates.get("output", 0.0)
    hit = max(0.0, min(1.0, _openrouter_cache_hit_ratio))
    effective_input = cached_rate * hit + input_rate * (1.0 - hit)
    return _blended_rate(effective_input, output_rate)


def _telnyx_cache_aware_blended_rate(rates: dict) -> float:
    """Blended $/M for Telnyx accounting for the prompt-cache hit ratio.

    input is split into cached (× cached_input rate) and uncached (× input
    rate) per the rolling hit ratio; output stays at full rate. Then the
    standard 3:1 input:output blend is applied, plus the calibration factor.
    """
    input_rate = rates.get("input", 0.95)
    cached_rate = rates.get("cached_input", input_rate * 0.17)
    output_rate = rates.get("output", 4.00)
    hit = _refresh_telnyx_cache_hit_ratio()
    effective_input = cached_rate * hit + input_rate * (1.0 - hit)
    return _blended_rate(effective_input, output_rate) * _telnyx_calibration_factor


# Cached Routstr model rates (dynamic — refreshed every 10 min from the node's
# /v1/models endpoint, which is auth-free). Returns {model_id: blended_usd_per_M}.
_routstr_rates_cache: dict = {"rates": None, "ts": 0.0}
# Same, for the local routstrd daemon (network catalog prices).
_routstrd_rates_cache: dict = {"rates": None, "ts": 0.0}

# Endpoint liveness probes (5-min cache). A routstr/routstrd endpoint that
# accepts TCP but cannot serve (e.g. VPS2 memory pressure, dead Cashu mint)
# would otherwise stall the failover chain for the full 180s timeout.
_endpoint_alive_cache: dict = {"probes": {}, "ts": 0.0}


def _endpoint_alive(base_url: str) -> bool:
    """Cheap GET health probe with a 5-min cache. Never raises."""
    now = time.time()
    probes = _endpoint_alive_cache["probes"]
    if now - _endpoint_alive_cache["ts"] > 300:
        probes.clear()
        _endpoint_alive_cache["ts"] = now
    if base_url in probes:
        return probes[base_url]
    alive = False
    try:
        root = base_url.rstrip("/")
        if root.endswith("/v1"):
            root = root[:-3]
        path = "/health" if ":8008" in root else "/v1/models"
        req = urllib.request.Request(root + path, method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            alive = 200 <= resp.status < 500
    except Exception:
        alive = False
    probes[base_url] = alive
    return alive


def _get_routstr_rates() -> dict:
    """Fetch per-model blended $/M rates from our Routstr node (10-min cache).

    The node's /v1/models returns per-token USD pricing in
    pricing.prompt / pricing.completion. Multiply by 1e6 and blend 3:1.
    Never raises; on failure returns the last known cache (or {}).
    """
    if time.time() - _routstr_rates_cache["ts"] < 600 and _routstr_rates_cache["rates"] is not None:
        return _routstr_rates_cache["rates"]
    base = _EXTERNAL_KEYS.get("routstr_base", "http://203.0.113.128.51:8009")
    rates = _fetch_openrouter_style_rates(base, _routstr_rates_cache)
    return rates


def _get_routstrd_rates() -> dict:
    """Per-model blended $/M rates from the local routstrd daemon (10-min cache).

    The daemon's /v1/models is auth-free and returns network-catalog prices
    in pricing.prompt / pricing.completion per token. Never raises.
    """
    if time.time() - _routstrd_rates_cache["ts"] < 600 and _routstrd_rates_cache["rates"] is not None:
        return _routstrd_rates_cache["rates"]
    base = _EXTERNAL_KEYS.get("routstrd_base", "http://localhost:8008")
    return _fetch_openrouter_style_rates(base, _routstrd_rates_cache)


_numes_rates_cache: dict = {"rates": None, "ts": 0.0}


def _get_numes_rate(model: str | None) -> float | None:
    """Return the live blended USD/M price of a Numes-native model id.

    A real zero-priced token row returns 0.0. Missing or malformed rows return
    None, allowing flat_router to retain its positive seed/fallback. Fresh
    measured wallet-rates take precedence over published catalog rates; the
    10-minute cache keeps price reads out of the per-request network path.
    """
    if not model:
        return None
    native = _PROVIDER_MODEL_NAMES.get("numes", {}).get(model, model)
    try:
        measured = _get_measured_rate("numes", native)
        if measured is not None:
            return measured
    except Exception:
        pass
    if time.time() - _numes_rates_cache["ts"] >= 600 or _numes_rates_cache["rates"] is None:
        base = _EXTERNAL_KEYS.get("numes_base", "https://numes.chatstr.ai")
        _fetch_openrouter_style_rates(base, _numes_rates_cache)
    rate = (_numes_rates_cache.get("rates") or {}).get(native)
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        if 0 <= rate < float("inf"):
            return float(rate)
    return None


# ── CG-2 GET /v1/pricing (price exposure, plan v2.1 §2.1 / §0.5) ─────────────
# Builds the price-exposure payload: z.ai subscription rows (fee ÷ entitlement
# baseline × pressure × peak, plus a Kalman-gated forecast) and flat-tier rows
# (routstrd / routstr catalog rates). Delegates to src.pricing_exposure so the
# gate and the endpoint cannot drift. Never raises — degrades to a minimal
# payload on any error so the endpoint stays responsive.
def _build_v1_pricing(
    model: str | None = None,
    horizon_min: int | None = None,
) -> dict:
    # Lazy import: pull the pure builders from the MRE repo (already on
    # sys.path via the shadow-hook bridge). Any failure degrades gracefully.
    try:
        from src.pricing_exposure import (
            build_flat_row,
            build_pricing_payload,
            build_zai_pricing_row,
            load_zai_fees,
            trailing_usage_tokens,
        )
    except Exception:
        return {
            "error": "pricing_exposure unavailable",
            "providers": {},
            "kalman_convergence": {"green": False, "verdict": "unverified"},
        }

    now_ts = time.time()

    # ── collector state: kalman verdict + smoothed capacity estimates ──────
    kalman_verdict: str | None = None
    capacity_estimates: dict[str, float] = {}
    try:
        with open(_PRICING_EXPOSURE_STATE, encoding="utf-8") as fh:
            st = json.load(fh)
        kalman_verdict = st.get("kalman_verdict") if isinstance(st, dict) else None
        se = st.get("capacity_estimates") if isinstance(st, dict) else None
        if isinstance(se, dict):
            capacity_estimates = {str(k): float(v) for k, v in se.items() if v}
    except Exception:
        kalman_verdict = None  # missing/unreadable → unverified gate

    rows: dict[str, dict] = {}

    # ── z.ai subscription rows (per configured key) ─────────────────────────
    try:
        fees = load_zai_fees(PROVIDERS_YAML)
    except Exception:
        fees = {}

    zai_keys = [k for k in KEYS if k in fees]
    for key_name in zai_keys:
        fee_cfg = fees.get(key_name) or {}
        windows = quota_cache.get(key_name, ([], 0.0))[0]
        try:
            projections = _get_cached_predictions(key_name)
        except Exception:
            projections = []
        try:
            row = build_zai_pricing_row(
                provider=key_name,
                monthly_fee_usd=float(fee_cfg.get("monthly_fee_usd", 0.0) or 0.0),
                entitlement_tokens_mo=float(
                    fee_cfg.get("entitlement_tokens_mo", 18.45e9)
                ),
                capacity_estimate_tokens=capacity_estimates.get(key_name),
                trailing_30d_tokens=float(trailing_usage_tokens(USAGE_DB, key_name, 30)),
                windows=windows,
                projections=projections,
                now_ts=now_ts,
                kalman_verdict=kalman_verdict,
                extra_horizons_min=([int(horizon_min)] if horizon_min else ()),
            )
            if row.get("provider"):
                rows[key_name] = row
        except Exception as _e:
            print(f"[v1/pricing] zai row failed for {key_name}: {_e}", flush=True)

    # ── flat-tier rows (routstrd, routstr) from catalog rates ───────────────
    for prov_name in ("routstrd", "routstr"):
        try:
            rates = (_get_routstrd_rates() if prov_name == "routstrd"
                     else _get_routstr_rates()) or {}
            usable = {k: v for k, v in rates.items() if isinstance(v, (int, float))}
            if not usable:
                continue
            if model and model in usable:
                catalog = float(usable[model])
            else:
                catalog = float(min(usable.values()))
            rows[prov_name] = build_flat_row(
                provider=prov_name,
                catalog_price_usd_per_m=catalog,
                measured=False,
                now_ts=now_ts,
            )
        except Exception as _e:
            print(f"[v1/pricing] flat row failed for {prov_name}: {_e}", flush=True)

    payload = build_pricing_payload(
        rows=rows,
        kalman_verdict=kalman_verdict,
        model=model,
        horizon_min=int(horizon_min) if horizon_min else None,
        now_ts=now_ts,
    )
    return payload


# Balance snapshot cache for routstrd — fixes the 300s/300s race condition
# (test_sp_routstrd_balance_race). TTL is 420s (7 min) so the cache always
# overlaps with the 5-min collector cron. On fetch failure, the last known
# good entry is preserved instead of fail-closing (stale-but-alive ≠ dead).
_routstrd_bal_cache: dict = {"ts": 0.0, "entry": None}
_ROUTSTRD_BAL_TTL = 420.0  # seconds — 7 min, > 5-min collector cadence


def _routstrd_balance_snapshot() -> dict:
    """Fetch routstrd wallet balance with 420s cache + last-known-good preservation.

    Race-condition fix (2026-08-23): the 5-min balance collector and the
    proxy's 300s cache TTL created a window where the cache expired just
    before the collector refreshed → fail-closed → skip → fall through to
    the more expensive openrouter. This function:
      - Uses a 420s TTL so the cache always overlaps the 5-min collector.
      - On fetch failure with a last-known-good entry, returns that entry
        instead of fail-closing (the endpoint liveness probe already
        confirmed the daemon is up — a stale balance ≠ exhausted wallet).
      - Only fails closed ({used_pct:100, remaining:0}) when there is no
        prior good entry AND the fetch fails (genuine cold-start blackout).

    Returns dict with keys: used_pct, remaining, balance_sats. Never raises.
    """
    now = time.time()
    # Fresh cache → return immediately (no network call)
    if now - _routstrd_bal_cache["ts"] < _ROUTSTRD_BAL_TTL and _routstrd_bal_cache["entry"] is not None:
        return dict(_routstrd_bal_cache["entry"])

    # Stale or empty cache → fetch fresh balance from the routstrd daemon
    fail_closed = {"used_pct": 100.0, "remaining": 0.0, "balance_sats": 0}
    base = _EXTERNAL_KEYS.get("routstrd_base", "http://localhost:8008")
    key = _EXTERNAL_KEYS.get("routstrd", "")
    root = base.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    entry = None
    for path in ("/v1/balance/info", "/v1/wallet/balance"):
        try:
            hdrs = {"Authorization": f"Bearer {key}"} if key else {}
            req = urllib.request.Request(base.rstrip("/") + path, headers=hdrs)
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read())
            bal_sats = data.get("balance")
            if bal_sats is not None:
                bal_sats = int(bal_sats)
                # starting balance: use env or default 25000 sats (matches collector)
                try:
                    starting = int(os.environ.get("ROUTSTR_STARTING_SATS", "25000"))
                except ValueError:
                    starting = 25000
                used_pct = max(0.0, (1.0 - (bal_sats / starting)) * 100.0) if starting > 0 else 0.0
                entry = {
                    "used_pct": round(used_pct, 2),
                    "remaining": float(bal_sats),
                    "balance_sats": bal_sats,
                }
                break
        except Exception:
            continue

    if entry is not None:
        # Fetch succeeded → update cache
        _routstrd_bal_cache["entry"] = dict(entry)
        _routstrd_bal_cache["ts"] = now
        return entry

    # Fetch failed → preserve last known good if we have one
    if _routstrd_bal_cache["entry"] is not None:
        return dict(_routstrd_bal_cache["entry"])

    # No prior good entry → fail closed (genuine cold-start blackout)
    return fail_closed


_numes_balance_cache: dict = {"entry": None, "ts": 0.0}
_NUMES_BAL_TTL = 420.0


def _numes_balance_snapshot() -> dict:
    """Read the Numes node wallet, whose ``balance`` is in MILLISATOSHI.

    A transient balance-read failure preserves the last-known-good entry;
    without any prior good read it fails closed as unknown/unfunded,
    so the market falls back rather than assuming free inference forever.
    """
    now = time.time()
    if now - _numes_balance_cache["ts"] < _NUMES_BAL_TTL and _numes_balance_cache["entry"] is not None:
        return dict(_numes_balance_cache["entry"])
    entry = None
    key = _EXTERNAL_KEYS.get("numes", "")
    base = _EXTERNAL_KEYS.get("numes_base", "https://numes.chatstr.ai")
    try:
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        req = urllib.request.Request(base.rstrip("/") + "/v1/balance/info", headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())
        msats = int(data.get("balance", 0))
        if msats < 0:
            raise ValueError("negative msat balance")
        starting = max(msats, int(os.environ.get("NUMES_STARTING_MSATS", "1000")))
        entry = {
            "used_pct": round(max(0.0, (1.0 - msats / starting) * 100.0), 2),
            "remaining": float(msats),
            "remaining_msats": msats,
            "reserved_msats": int(data.get("reserved") or 0),
        }
    except Exception:
        pass
    if entry is not None:
        _numes_balance_cache["entry"] = dict(entry)
        _numes_balance_cache["ts"] = now
        return entry
    # Preserve last-known-good only inside the explicit 7-minute grace window.
    # An unbounded stale wallet would otherwise keep the cheapest lane selected
    # after its balance or upstream availability disappeared.
    if (_numes_balance_cache["entry"] is not None
            and now - _numes_balance_cache["ts"] <= _NUMES_BAL_TTL):
        return dict(_numes_balance_cache["entry"])
    # Expired positive balance, or cold-start blackout: fail closed.
    return {"used_pct": 100.0, "remaining": 0.0, "remaining_msats": 0}


def _fetch_openrouter_style_rates(base: str, cache: dict) -> dict:
    """Shared fetcher for OpenAI-style /v1/models pricing (per-token USD)."""
    try:
        root = base.rstrip("/")
        if root.endswith("/v1"):
            root = root[:-3]
        req = urllib.request.Request(root + "/v1/models", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        rates: dict[str, float] = {}
        for m in data.get("data", []):
            pricing = m.get("pricing", {}) or {}
            try:
                p = float(pricing.get("prompt", 0) or 0)
                c = float(pricing.get("completion", 0) or 0)
            except (TypeError, ValueError):
                continue
            rates[m.get("id", "")] = _blended_rate(p * 1e6, c * 1e6)
        if rates:
            cache["rates"] = rates
            cache["ts"] = time.time()
        return cache.get("rates", {}) or {}
    except Exception:
        return cache.get("rates", {}) or {}

# Calibration factor applied to telnyx cost estimates. Updated every 10 min
# by _calibrate_telnyx_rates() in _refresh_loop() by comparing the real
# balance API delta with the sum of estimated costs. Default 1.0 (no
# calibration until the first balance check runs).
_telnyx_calibration_factor: float = 1.0


def _rpt_rate(provider: str, model: str | None = None) -> float:
    """Get a $/M rate from real_price_tracker, falling back to inline constants.

    Resolution chain: real_price_tracker.get_rate_with_fallback() →
    inline _FALLBACK_RATES → 0.0 (safe zero for unknown providers).
    Never raises.
    """
    if _rpt_get_rate is not None:
        try:
            return _rpt_get_rate(provider, model)
        except Exception:
            pass
    return _FALLBACK_RATES.get(provider, 0.0)


def _spend_tier_lanes() -> frozenset:
    """The lane universe a request can be recorded against (daily_spend.tier).

    Single source of truth is the flat router's lane registry:
    ``PROVIDER_MODELS`` (the candidacy gate every routed lane must appear in)
    and ``PROVIDER_TIER`` (the 5-tier pricing classification). This is
    deliberately NOT a hardcoded list — the literal tuple that used to live in
    ``_spend_tier()`` silently bucketed every market-router lane (deepseek,
    chutes, openai_codex, …) into tier='unknown', which by 2026-10-09 was the
    LARGEST bucket in the table ($83.53 / 6,448 calls in one day) and also fed
    ``realtime_pricing._measure_spend_tier()`` an empty rate series for those
    lanes.

    Fallback (flat_router unimportable, i.e. the ``.disable_flat_router``
    rollback path): the proxy's own lane maps, so classification degrades to
    the proxy's registry rather than to 'unknown'.

    Read live on every call on purpose — a lane added to the registry is
    classified with no restart, no module reload, and no code change
    (pinned by scripts/engine/test_spend_tier_registry.py).
    """
    lanes: set = set()
    try:
        from flat_router import PROVIDER_MODELS, PROVIDER_TIER
        lanes.update(PROVIDER_MODELS)
        lanes.update(PROVIDER_TIER)
    except Exception:
        lanes.update(_KEYED_LANES)
        lanes.update(_PROVIDER_MODEL_NAMES)
        lanes.update(EXTERNAL_PROVIDERS)
    return frozenset(lanes)


def _spend_tier(key_name: str | None) -> str:
    """Classify a request by LANE for cost tracking (``daily_spend.tier``).

    Returns the lane's own registry name (z.ai keys ``ours``/``friend``, ollama
    lanes, and every market-router lane: deepseek, chutes, openai_codex,
    opencode_go, neuralwatt, …), or ``'unknown'`` for a key that is not a
    registered lane. Membership comes from :func:`_spend_tier_lanes` — the live
    lane registry — never a hardcoded key list.
    """
    if not key_name:
        return "unknown"
    return key_name if key_name in _spend_tier_lanes() else "unknown"


def _get_ollama_cloud_cost_per_1m() -> float:
    """Dynamic cost per 1M tokens for ollama_cloud based on quota regime.

    RP-4: Rates are sourced from real_price_tracker.get_rate_with_fallback()
    which uses real measured cost_usd data, falling back to LAST_RESORT_RATES.
    - included:  real measured rate (≈ $0.0155/M)
    - extra:     above-quota rate (≈ $0.15/M, above PPQ $0.14/M → optimizer reroutes)
    - exhausted: float('inf') (effectively removes from routing)
    """
    regime = _get_ollama_quota_status()["regime"]
    if regime == "extra":
        if _rpt_get_rate is not None:
            try:
                return _rpt_get_rate("ollama_cloud_extra")
            except Exception:
                pass
        return _FALLBACK_OLLAMA_CLOUD_EXTRA
    elif regime == "exhausted":
        return float("inf")
    return _rpt_rate("ollama_cloud")


def _estimate_cost_usd(key_name: str | None, total_tokens: int,
                       model: str | None = None,
                       prompt_tokens: int | None = None,
                       completion_tokens: int | None = None) -> float:
    """Estimate USD cost for a request based on key type. Returns 0.0 for unknown/free keys.

    RP-4: Rates are sourced from real_price_tracker.get_rate_with_fallback()
    which uses real measured cost_usd data from the DB, falling back to
    LAST_RESORT_RATES estimates. For ollama_cloud, applies dynamic pricing
    based on the current quota regime (included/extra/exhausted).
    For NeuralWatt, uses per-model rates from NEURALWATT_RATES when the
    model and token breakdown are available, instead of the flat provider
    rate ($0.21/M) that severely undercounts glm-5.2 (~$2.21/M blended).
    """
    if not key_name or total_tokens <= 0:
        return 0.0
    if key_name == "ollama_cloud":
        cost_per_1m = _get_ollama_cloud_cost_per_1m()
    elif key_name == "numes" and model:
        # Reuse the exact model's live catalog rate. A fallback generic
        # $1/M "unknown provider" estimate would misreport a free-token offer
        # and corrupt measured spend attribution independent of lane selection.
        rate = _get_numes_rate(model)
        cost_per_1m = max(0.001, rate if rate is not None else 0.001)
        return (total_tokens / 1_000_000) * cost_per_1m
    elif key_name == "neuralwatt" and model:
        # Try exact match, then stripped prefix (deepseek/deepseek-v4-flash → deepseek-v4-flash)
        rates = NEURALWATT_RATES.get(model) or NEURALWATT_RATES.get(model.split("/")[-1])
        # NW-API: NeuralWatt uses ENERGY-based pricing. Our per-token estimate
        # overcounts by ~5.7× because 94% of prompt tokens are cached at a 5×
        # discount. Bring the logged cost_usd in line with the real bill by
        # multiplying by the correction factor from /v1/usage/summary totals
        # (real_api_total / db_sum_cost_usd, cached 10 min). Defaults to 1.0
        # (no correction) on any failure / bridge disabled, so we never
        # under-report.
        nw_correction = 1.0
        if _neuralwatt_cost_correction_fn is not None:
            try:
                nw_correction = float(_neuralwatt_cost_correction_fn() or 1.0)
            except Exception:
                nw_correction = 1.0
        if rates and prompt_tokens is not None and completion_tokens is not None:
            return (prompt_tokens * rates.get("input", 0.14)
                    + completion_tokens * rates.get("output", 0.28)) / 1_000_000 * nw_correction
        elif rates:
            return _blended_rate(rates["input"], rates["output"]) * total_tokens / 1_000_000 * nw_correction
        # No model match → fall through to flat provider rate (also scaled)
        cost_per_1m = _rpt_rate(key_name)
        if cost_per_1m == float("inf"):
            return float("inf")
        return (total_tokens / 1_000_000) * cost_per_1m * nw_correction
    else:
        cost_per_1m = _rpt_rate(key_name)
    if cost_per_1m == float("inf"):
        return float("inf")
    return (total_tokens / 1_000_000) * cost_per_1m


def _record_spend(key_name: str | None, model: str | None, total_tokens: int,
                  actual_cost: float | None = None,
                  prompt_tokens: int | None = None,
                  completion_tokens: int | None = None) -> None:
    """Record spend for today. Called from the finally block of every request.

    When actual_cost is provided (e.g., from DeepInfra's estimated_cost field),
    it is used directly instead of computing from the tracker. This
    captures prompt-caching discounts and real-time pricing changes.
    """
    try:
        tier = _spend_tier(key_name)
        cost = actual_cost if actual_cost is not None else _estimate_cost_usd(
            key_name, total_tokens, model=model,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')  # UTC, not local IST
        _usage_db().execute(
            "INSERT INTO daily_spend (date, tier, spend_usd, call_count, token_count) "
            "VALUES (?,?,?,1,?) ON CONFLICT(date, tier) "
            "DO UPDATE SET spend_usd = spend_usd + excluded.spend_usd, "
            "call_count = call_count + 1, "
            "token_count = token_count + excluded.token_count",
            (today, tier, cost, total_tokens))
    except Exception:
        pass


# ── PPQ good-use policy (D6) ─────────────────────────────────────────────────
# Guardrails for when PPQ (api.ppq.ai) is refilled and again eligible as the
# last-resort external failover. Before D6, PPQ burned 21.6M tokens in 48h via
# unattended fallback traffic. Policy, enforced BEFORE any PPQ request:
#
#   * daily spend cap        (default $2.00/day)  — PPQ suspended at cap
#   * max requests per hour  (default 20)         — hard rate ceiling
#   * crash-retry-storm block (same request-body sha256 attempted >=3 times
#     within 10 minutes = crash-loop signature; PPQ refuses that prompt —
#     other prompts unaffected, failover falls through to openrouter)
#   * warning at 80% of the daily cap, raised through the existing
#     anomaly_events chain (anomaly-notify.sh 5-min cron delivers it;
#     alert_dedup.py backoff applies)
#
# Config precedence: PPQ_* env vars > ~/.hermes/bot/ppq_policy.json > defaults.
# Runtime state lives in the `ppq_daily_used` table in zai_usage.db — one row
# per day (spend_usd, requests, tokens, storm_blocked, per-hour counts).
# Fail-open on internal errors: a broken tracker must not block failover, the
# caps themselves are the safety net and they never raise.

PPQ_POLICY_FILE = Path.home() / ".hermes" / "bot" / "ppq_policy.json"
_PPQ_POLICY_DEFAULTS: dict = {
    "enabled": True,
    "daily_cap_usd": float('inf'),  # deactivated — merchant module governs spend
    "max_requests_per_hour": float('inf'),  # deactivated
    "storm_min_hits": float('inf'),  # deactivated
    "storm_window_s": 600,
    "alert_pct": 0.8,
}
_ppq_policy_cache: tuple[float, dict] = (0.0, dict(_PPQ_POLICY_DEFAULTS))
_ppq_prompt_attempts: dict[str, list[float]] = {}   # sha256(body) -> [timestamps]
_ppq_state_lock = threading.Lock()

_PPQ_ANOMALY_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS anomaly_events (\n"
    "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
    "    ts REAL NOT NULL,\n"
    "    severity TEXT NOT NULL,\n"
    "    category TEXT NOT NULL,\n"
    "    title TEXT,\n"
    "    detail TEXT,\n"
    "    alerted INTEGER DEFAULT 0,\n"
    "    resolved INTEGER DEFAULT 0\n"
    ")"
)


def _ppq_policy() -> dict:
    """Merged PPQ policy: env vars override ppq_policy.json overrides defaults.

    Cached for 60s — the failover path is rare (z.ai down), so a cached
    dict lookup per call is effectively free and keeps file IO off the
    hot path.
    """
    global _ppq_policy_cache
    now = time.time()
    cached_at, cached = _ppq_policy_cache
    if now - cached_at < 60:
        return cached
    merged = dict(_PPQ_POLICY_DEFAULTS)
    try:
        with open(PPQ_POLICY_FILE) as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            merged.update(loaded)
    except Exception:
        pass  # no/invalid policy file -> defaults
    for env_key, cfg_key, conv in (
        ("PPQ_POLICY_ENABLED", "enabled",
         lambda v: str(v).strip().lower() not in ("0", "false", "no", "off")),
        ("PPQ_DAILY_CAP_USD", "daily_cap_usd", float),
        ("PPQ_MAX_REQ_PER_HOUR", "max_requests_per_hour", int),
        ("PPQ_STORM_MIN_HITS", "storm_min_hits", int),
        ("PPQ_STORM_WINDOW_S", "storm_window_s", int),
        ("PPQ_ALERT_PCT", "alert_pct", float),
    ):
        raw = os.environ.get(env_key)
        if raw is not None and raw.strip() != "":
            try:
                merged[cfg_key] = conv(raw)
            except (TypeError, ValueError):
                pass
    _ppq_policy_cache = (now, merged)
    return merged


def _ppq_hash_body(body: bytes) -> str:
    """Stable identity of a chat request for storm detection.

    Hashes the raw client body as received (before per-provider model
    rewriting) — a crash-retry loop re-sends byte-identical payloads.
    """
    import hashlib
    return hashlib.sha256(body or b"").hexdigest()


def _ppq_today() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%d')  # UTC, not local IST


def _ppq_hour_bucket() -> str:
    """UTC hour bucket, e.g. '2026-08-15T14' — matches alert/usage day basis."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")


def _ppq_usage_row() -> dict:
    """Today's ppq_daily_used row (zeroed dict when absent). Creates table."""
    today = _ppq_today()
    db = _usage_db()
    db.execute(
        "CREATE TABLE IF NOT EXISTS ppq_daily_used (\n"
        "    date TEXT PRIMARY KEY,\n"
        "    spend_usd REAL NOT NULL DEFAULT 0,\n"
        "    requests INTEGER NOT NULL DEFAULT 0,\n"
        "    tokens INTEGER NOT NULL DEFAULT 0,\n"
        "    storm_blocked INTEGER NOT NULL DEFAULT 0,\n"
        "    hour_requests TEXT NOT NULL DEFAULT '{}',\n"
        "    last_ts REAL NOT NULL DEFAULT 0\n"
        ")"
    )
    # Day rollover hygiene: auto-resolve yesterday's ppq_budget anomalies so
    # the anomaly chain doesn't show stale alerts after the cap resets.
    try:
        day_start = time.mktime(time.strptime(today, "%Y-%m-%d"))
        db.execute(
            "UPDATE anomaly_events SET resolved=1 "
            "WHERE category='ppq_budget' AND resolved=0 AND ts < ?",
            (day_start,))
    except Exception:
        pass
    row = db.execute(
        "SELECT spend_usd, requests, tokens, storm_blocked, hour_requests, last_ts "
        "FROM ppq_daily_used WHERE date=?", (today,)).fetchone()
    if row is None:
        return {"date": today, "spend_usd": 0.0, "requests": 0, "tokens": 0,
                "storm_blocked": 0, "hour_requests": "{}", "last_ts": 0.0}
    return {"date": today, "spend_usd": float(row[0]), "requests": int(row[1]),
            "tokens": int(row[2]), "storm_blocked": int(row[3]),
            "hour_requests": row[4] or "{}", "last_ts": float(row[5])}


def _ppq_alert(severity: str, title: str, detail: str) -> None:
    """Raise an anomaly via the existing anomaly_events chain. Never raises.

    anomaly-notify.sh (5-min no-agent cron) delivers unalerted+unresolved
    events; alert_dedup.py applies exponential backoff on repeated stable
    titles. Local dedup: one unresolved alert per title at a time.
    """
    try:
        db = _usage_db()
        db.execute(_PPQ_ANOMALY_SCHEMA)
        dup = db.execute(
            "SELECT 1 FROM anomaly_events WHERE category='ppq_budget' "
            "AND title=? AND resolved=0", (title,)).fetchone()
        if dup:
            return
        db.execute(
            "INSERT INTO anomaly_events (ts, severity, category, title, detail, "
            "alerted, resolved) VALUES (?,?, 'ppq_budget', ?,?,0,0)",
            (time.time(), severity, title, detail))
        print(f"[ppq-policy] ALERT [{severity}] {title}: {detail}", flush=True)
    except Exception as e:
        print(f"[ppq-policy] anomaly insert failed: {e}", flush=True)


def _ppq_gate_ok(prompt_hash: str) -> tuple[bool, str]:
    """Decide whether PPQ may serve this request. Pure-local, no network.

    Returns (ok, reason). reason explains the block in [ppq-policy] logs.
    Fail-open: if the tracker read raises, PPQ is allowed (the 402 path and
    spend caps downstream still bound the damage).
    """
    pol = _ppq_policy()
    if not pol.get("enabled", True):
        return True, "policy_disabled"
    try:
        usage = _ppq_usage_row()
    except Exception as e:
        print(f"[ppq-policy] tracker read failed ({e}) — fail-open", flush=True)
        return True, "tracker_error_fail_open"
    try:
        if usage["spend_usd"] >= float(pol["daily_cap_usd"]):
            _ppq_alert(
                "critical", "PPQ daily cap reached",
                f"${usage['spend_usd']:.2f} of ${float(pol['daily_cap_usd']):.2f} "
                f"used today — PPQ failover suspended until the cap resets at 00:00")
            return False, (f"daily_cap ${usage['spend_usd']:.2f}/"
                           f"${float(pol['daily_cap_usd']):.2f}")
        hours = json.loads(usage["hour_requests"] or "{}")
        this_hour = int(hours.get(_ppq_hour_bucket(), 0))
        if this_hour >= int(pol["max_requests_per_hour"]):
            return False, (f"hourly_cap {this_hour}/"
                           f"{int(pol['max_requests_per_hour'])}")
    except Exception as e:
        print(f"[ppq-policy] gate check failed ({e}) — fail-open", flush=True)
        return True, "gate_error_fail_open"
    # Crash-retry storm: same prompt attempted >= storm_min_hits times within
    # the storm window. Blocking is per-hash — other traffic still allowed.
    now = time.time()
    window = int(pol["storm_window_s"])
    min_hits = int(pol["storm_min_hits"])
    try:
        with _ppq_state_lock:
            ts = [t for t in _ppq_prompt_attempts.get(prompt_hash, [])
                  if now - t < window]
            if len(ts) >= min_hits:
                _ppq_count_storm_block()
                _ppq_alert(
                    "warning", "PPQ retry-storm blocked",
                    f"identical prompt (sha256 {prompt_hash[:8]}) attempted "
                    f"{len(ts)}x in {window}s — crash-loop signature, PPQ refused")
                return False, f"retry_storm {len(ts)} hits/{window}s"
    except Exception as e:
        print(f"[ppq-policy] storm check failed ({e}) — fail-open", flush=True)
        return True, "storm_error_fail_open"
    return True, "ok"


def _ppq_note_attempt(prompt_hash: str) -> None:
    """Record a PPQ attempt for storm detection (called pre-request)."""
    now = time.time()
    global _ppq_prompt_attempts
    with _ppq_state_lock:
        ts = _ppq_prompt_attempts.setdefault(prompt_hash, [])
        ts.append(now)
        _ppq_prompt_attempts[prompt_hash] = [t for t in ts if now - t < 3600]
        # Opportunistic GC — bounded memory even under pathological load.
        if len(_ppq_prompt_attempts) > 512:
            cutoff = now - 3600
            _ppq_prompt_attempts = {
                h: [t for t in v if t >= cutoff]
                for h, v in _ppq_prompt_attempts.items()
                if any(t >= cutoff for t in v)}


def _ppq_count_storm_block() -> None:
    """Bump today's storm_blocked counter (best-effort)."""
    try:
        _usage_db().execute(
            "INSERT INTO ppq_daily_used (date, storm_blocked) VALUES (?,1) "
            "ON CONFLICT(date) DO UPDATE SET storm_blocked = storm_blocked + 1",
            (_ppq_today(),))
    except Exception:
        pass


def _ppq_record_success(total_tokens: int, cost_usd: float | None) -> None:
    """Update the ppq_daily_used tracker after a successful PPQ response.

    Also fires the 80%-of-cap warning exactly once per crossing.
    Never raises — spend tracking must not break the response path.
    """
    try:
        pol = _ppq_policy()
        cap = float(pol["daily_cap_usd"])
        usage = _ppq_usage_row()
        prev = usage["spend_usd"]
        cost = cost_usd
        if cost is None:
            cost = _estimate_cost_usd("ppq", total_tokens)
        if cost == float("inf") or cost != cost:  # inf or NaN
            cost = 0.0
        cost = max(0.0, float(cost))
        hours = json.loads(usage["hour_requests"] or "{}")
        hb = _ppq_hour_bucket()
        hours[hb] = int(hours.get(hb, 0)) + 1
        _usage_db().execute(
            "INSERT INTO ppq_daily_used (date, spend_usd, requests, tokens, "
            "storm_blocked, hour_requests, last_ts) VALUES (?,?,1,?,0,?,?) "
            "ON CONFLICT(date) DO UPDATE SET "
            "spend_usd = spend_usd + excluded.spend_usd, "
            "requests = requests + 1, "
            "tokens = tokens + excluded.tokens, "
            "hour_requests = excluded.hour_requests, "
            "last_ts = excluded.last_ts",
            (_ppq_today(), cost, total_tokens, json.dumps(hours), time.time()))
        new_total = prev + cost
        alert_at = float(pol.get("alert_pct", 0.8)) * cap
        if cap > 0 and prev < alert_at <= new_total:
            _ppq_alert(
                "warning", "PPQ daily spend at 80% of cap",
                f"${new_total:.2f} of ${cap:.2f} used today — PPQ failover "
                f"suspends at ${cap:.2f}")
    except Exception as e:
        print(f"[ppq-policy] record_success failed: {e}", flush=True)


# ── DeepInfra local credit balance tracking (no billing API available) ───────
def _init_deepinfra_balance():
    """Initialize DeepInfra balance table with starting balance if not exists."""
    try:
        db = _usage_db()
        db.execute(
            "CREATE TABLE IF NOT EXISTS deepinfra_balance ("
            "id INTEGER PRIMARY KEY CHECK (id = 1),"
            "balance_usd REAL NOT NULL,"
            "last_updated REAL NOT NULL,"
            "total_deducted REAL DEFAULT 0.0,"
            "total_requests INTEGER DEFAULT 0)")
        row = db.execute("SELECT balance_usd FROM deepinfra_balance WHERE id=1").fetchone()
        if not row:
            db.execute(
                "INSERT INTO deepinfra_balance (id, balance_usd, last_updated) VALUES (1, ?, ?)",
                (DEEPINFRA_STARTING_BALANCE, time.time()))
        db.commit()
    except Exception:
        pass


def _deduct_deepinfra_balance(cost: float) -> float:
    """Deduct actual cost from local DeepInfra balance. Returns remaining balance.

    When balance drops below $1.0, marks DeepInfra as unfunded so the failover
    system skips to the next provider (PPQ). Mirrors the existing 402 handler.
    """
    if cost <= 0:
        return _get_deepinfra_balance()
    try:
        db = _usage_db()
        db.execute(
            "UPDATE deepinfra_balance SET "
            "balance_usd = balance_usd - ?, "
            "last_updated = ?, "
            "total_deducted = total_deducted + ?, "
            "total_requests = total_requests + 1 WHERE id=1",
            (cost, time.time(), cost))
        db.commit()
        row = db.execute("SELECT balance_usd FROM deepinfra_balance WHERE id=1").fetchone()
        remaining = row[0] if row else 0.0
        if remaining < 1.0:
            # D-138: a LOCAL balance ESTIMATE is a price signal, not a 402.
            # Hard-benching here caused a flap (bench -> readmit after 300s ->
            # success -> deduct -> bench) that also grew funding_events.jsonl
            # without bound. Price the lane up softly instead; a real 402 still
            # benches it via _mark_unfunded.
            try:
                _router_state.record_delivery("deepinfra", False)
            except Exception:
                pass
        return remaining
    except Exception:
        return DEEPINFRA_STARTING_BALANCE


def _get_deepinfra_balance() -> float:
    """Get current DeepInfra balance. Returns starting balance on error."""
    try:
        row = _usage_db().execute("SELECT balance_usd FROM deepinfra_balance WHERE id=1").fetchone()
        return row[0] if row else DEEPINFRA_STARTING_BALANCE
    except Exception:
        return DEEPINFRA_STARTING_BALANCE


# Initialize balance on module load
if DEEPINFRA_KEY:
    _init_deepinfra_balance()


# ── Telnyx balance tracking (direct API) ────────────────────────────────────
def _get_telnyx_balance() -> float | None:
    """Fetch the current Telnyx account balance via the Telnyx API.

    GET https://api.telnyx.com/v2/balance → response.data.balance (USD).
    Returns None on any error (network, parse, auth). Never raises.
    """
    if not TELNYX_KEY:
        return None
    try:
        req = urllib.request.Request(
            "https://api.telnyx.com/v2/balance",
            headers={
                "Authorization": f"Bearer {TELNYX_KEY}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
            # Telnyx balance API returns: {"data": {"balance": "12.34", ...}}
            balance = data.get("data", {}).get("balance")
            if balance is not None:
                return float(balance)
            return None
    except Exception:
        return None


def _codex_plan_equivalent_rate() -> float | None:
    """Plan-equivalent $/M for the ``openai_codex`` lane (T3, t_983e7570).

    The lane is a ChatGPT **subscription**: the marginal cash cost of a request
    is ~$0, so there is no measured rate to read. A NULL ``api_calls.cost_usd``
    would make the lane invisible to burn accounting and starve the Kalman
    ``PriceKalman`` of its signal, so — exactly like ``opencode_go`` (a flat
    $/mo plan) — the lane logs a *plan-equivalent* burn instead.

    The number is NOT invented here: it is read from
    ``flat_router._SEED_RATES["openai_codex"]``, the registry's own declared
    seed (a small positive by construction — a $0 seed would win every argmin on
    a flat-rate lane). Reading it keeps the routing price and the burn price
    from drifting apart. Returns None when the registry cannot be consulted, in
    which case the caller reports no cost rather than a fabricated one.
    """
    try:
        from flat_router import _SEED_RATES as _seed_rates
        rate = _seed_rates.get("openai_codex") if isinstance(_seed_rates, dict) else None
        if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0:
            return float(rate)
    except Exception:
        pass
    return None


def _extract_cost(provider: str | None, response_buffer: bytes | bytearray,
                  total_tokens: int = 0) -> tuple[float | None, str | None]:
    """Extract the real USD cost for one API call (RP-2).

    Returns ``(cost_usd, cost_source)`` or ``(None, None)``. Never raises.

    Resolution order:
      1. **Measured** — if the provider returns cost in the response body
         (openrouter ``usage.cost``, deepinfra ``usage.estimated_cost``, ppq
         and telnyx multi-path probe), parse it via src/cost_extraction.py.
         Source = 'measured'.
      2. **Flat-rate** — ours/friend (z.ai subscription): marginal cost is $0.
         Source = 'flat_rate'.
      3. **Estimated** — ollama_cloud (flat-rate, but compute an estimated
         per-call cost from the current quota regime rate × tokens so the
         real_price_tracker has a non-zero signal). Source = 'estimated'.
      4. **Rate-derived** — telnyx (when no in-body cost field is found):
         compute from token count × published rate so the balance collector
         has a non-zero spend signal. Source = 'rate_derived'.
      5. **Unknown** — provider is None/unknown or cost can't be determined.
         Returns (None, None).
    """
    try:
        if not provider:
            return (None, None)
        # 1. Paid providers: parse real cost from the response body.
        if _extract_cost_module is not None:
            cost, source = _extract_cost_module(provider, bytes(response_buffer))
            if cost is not None:
                return (cost, source)
        # 2. z.ai flat-rate subscription — marginal cost is always $0.
        if provider in ("ours", "friend"):
            return (0.0, "flat_rate")
        # 3. Ollama Cloud flat-rate — every registered subscription lane uses
        # the same regime-aware estimation path.
        if provider in {name for name, _ in _OLLAMA_CLOUD_KEYS}:
            rate = _get_ollama_cloud_cost_per_1m()
            if rate == float("inf"):
                # Exhausted regime — no meaningful cost; let it stay NULL.
                return (None, None)
            return ((total_tokens / 1_000_000) * rate, "estimated")
        # 3b. opencode_go — flat-rate $10/mo Go plan. Responses have no cost
        # field, but the opencode.ai dashboard meters usage at roughly
        # $0.43/M blended equivalent (derived from dashboard Nutzungsverlauf:
        # ~3M tokens ≈ $1.30 across mixed glm-5.3 sessions). Track the
        # equivalent cost so burn is visible in daily_spend and the Kalman
        # PriceKalman gets a real signal. Marginal cash cost remains $0
        # (included in plan); this is the metered-equivalent burn against
        # the plan's usage limits.
        if provider == "opencode_go":
            og_rate = 0.43  # $/M blended equivalent (dashboard-derived)
            return ((total_tokens / 1_000_000) * og_rate, "estimated")
        # 4. telnyx — if no in-body cost was found (step 1), derive from
        # per-model rates × token breakdown so the balance collector (which
        # sums cost_usd) has a non-zero signal. Source = 'rate_derived'.
        # Calibration factor from periodic balance API checks adjusts for
        # prompt-caching discounts (which Telnyx applies automatically).
        if provider == "telnyx":
            usage = _parse_usage(bytes(response_buffer))
            prompt_toks = int(usage.get("prompt_tokens") or 0)
            completion_toks = int(usage.get("completion_tokens") or 0)
            # Prompt-caching: Telnyx reports cached prompt tokens via the
            # OpenAI-compatible usage.prompt_tokens_details.cached_tokens
            # field.  Cached tokens are billed at ~17% of the input rate.
            # Without this, all prompt tokens were billed at the full input
            # rate → estimates ran ~1000x above real spend (prompt caching
            # makes our repeated-context workload ~99% cache hits).
            cached_toks = 0
            _ptd = usage.get("prompt_tokens_details") or {}
            if isinstance(_ptd, dict):
                cached_toks = int(_ptd.get("cached_tokens") or 0)
            # Fallback: if the response didn't report cached_tokens (Telnyx
            # SSE often omits prompt_tokens_details), estimate from the
            # rolling cache-hit ratio.  Without this, ALL prompt tokens get
            # billed at the full input rate, inflating cost ~6× and making
            # the calibration factor fight a losing battle.
            if cached_toks == 0 and prompt_toks > 0:
                hit = _refresh_telnyx_cache_hit_ratio()
                if hit > 0:
                    cached_toks = int(prompt_toks * hit)
            uncached_toks = max(prompt_toks - cached_toks, 0)
            # Extract model from the response to look up per-model rates
            model_name = None
            try:
                _obj = json.loads(bytes(response_buffer))
                if isinstance(_obj, dict):
                    model_name = _obj.get("model")
            except Exception:
                pass
            rates = _TELNYX_MODEL_RATES.get(model_name or "", {})
            if rates:
                input_rate = rates.get("input", 0.95)
                cached_rate = rates.get("cached_input", input_rate * 0.17)
                output_rate = rates.get("output", 4.00)
                raw_cost = (
                    uncached_toks * input_rate
                    + cached_toks * cached_rate
                    + completion_toks * output_rate
                ) / 1_000_000
                cost_source = "cached_rate_derived" if cached_toks > 0 else "rate_derived"
            else:
                # Fallback to blended rate if model not in table
                rate = _rpt_rate("telnyx")
                if rate == float("inf") or rate <= 0:
                    return (None, None)
                raw_cost = (total_tokens / 1_000_000) * rate
                cost_source = "rate_derived"
            calibrated = raw_cost * _telnyx_calibration_factor
            return (calibrated, cost_source)
        # 4b. NeuralWatt — per-model rate-derived cost from NEURALWATT_RATES.
        # NeuralWatt does not return a cost field in the response body, so
        # _extract_cost_module won't find it. Compute from per-model rates
        # × actual token breakdown for accurate cost_usd logging.
        if provider == "neuralwatt":
            usage = _parse_usage(bytes(response_buffer))
            prompt_toks = int(usage.get("prompt_tokens") or 0)
            completion_toks = int(usage.get("completion_tokens") or 0)
            cached_toks = 0
            _ptd = usage.get("prompt_tokens_details") or {}
            if isinstance(_ptd, dict):
                cached_toks = int(_ptd.get("cached_tokens") or 0)
            uncached_toks = max(prompt_toks - cached_toks, 0)
            model_name = None
            try:
                _obj = json.loads(bytes(response_buffer))
                if isinstance(_obj, dict):
                    model_name = _obj.get("model")
            except Exception:
                pass
            rates = NEURALWATT_RATES.get(model_name or "")
            if rates:
                input_rate = rates.get("input", 0.14)
                cached_rate = rates.get("cached_input", input_rate * 0.17)
                output_rate = rates.get("output", 0.28)
                raw_cost = (
                    uncached_toks * input_rate
                    + cached_toks * cached_rate
                    + completion_toks * output_rate
                ) / 1_000_000
                cost_source = "cached_rate_derived" if cached_toks > 0 else "rate_derived"
                # NW-CORRECTION: NeuralWatt overcounts usage by 3.6x (energy-based
                # pricing with cached token discounts not reflected in per-token
                # model). Hardcoded 0.2762 correction (1/3.6) — the lazy-loaded
                # function approach failed at runtime due to import scope /
                # threading issues. See design doc §8.
                nw_correction = 0.2762
                raw_cost = raw_cost * nw_correction
                return (raw_cost, cost_source)
            # Fallback: blended rate for the provider (still better than NULL)
            rate = _rpt_rate("neuralwatt")
            if rate == float("inf") or rate <= 0:
                return (None, None)
            raw_cost = (total_tokens / 1_000_000) * rate
            # NW-CORRECTION: Also apply hardcoded correction to the fallback
            # blended rate path for consistency (see comment above).
            nw_correction = 0.2762
            raw_cost = raw_cost * nw_correction
            return (raw_cost, "rate_derived")
        # 4b2. Chutes — transient lane (ADR-014). No in-body cost field, so
        # derive from per-model rates × actual token breakdown. Reasoning
        # models: completion_tokens include hidden CoT (billed as output).
        # Prices $/M: DS-V4-Flash in 0.44 / out 1.32 / cached 0.044;
        # GLM-5.2 in 0.275 / out 1.10 (blended seed fine — Kalman refines).
        if provider == "chutes":
            usage = _parse_usage(bytes(response_buffer))
            prompt_toks = int(usage.get("prompt_tokens") or 0)
            completion_toks = int(usage.get("completion_tokens") or 0)
            cached_toks = 0
            _ptd = usage.get("prompt_tokens_details") or {}
            if isinstance(_ptd, dict):
                cached_toks = int(_ptd.get("cached_tokens") or 0)
            uncached_toks = max(prompt_toks - cached_toks, 0)
            model_name = None
            try:
                _obj = json.loads(bytes(response_buffer))
                if isinstance(_obj, dict):
                    model_name = _obj.get("model")
            except Exception:
                pass
            _m = model_name or ""
            if "GLM-5.2" in _m:
                in_r, cache_r, out_r = 0.275, 0.0275, 1.10
            else:
                # DS-V4-Flash (default: any unrecognised slug → DS rates)
                in_r, cache_r, out_r = 0.44, 0.044, 1.32
            raw_cost = (
                uncached_toks * in_r
                + cached_toks * cache_r
                + completion_toks * out_r
            ) / 1_000_000
            return (raw_cost, "rate_derived_chutes")
        # 4c. DeepSeek — per-token, no in-body cost. Derive from DEEPSEEK_RATES
        # × actual token breakdown. Cache-hit pricing makes our warm-context
        # workload very cheap — account for prompt_tokens_details.cached_tokens
        # just like the telnyx branch does.
        if provider == "deepseek":
            usage = _parse_usage(bytes(response_buffer))
            prompt_toks = int(usage.get("prompt_tokens") or 0)
            completion_toks = int(usage.get("completion_tokens") or 0)
            cached_toks = 0
            _ptd = usage.get("prompt_tokens_details") or {}
            if isinstance(_ptd, dict):
                cached_toks = int(_ptd.get("cached_tokens") or 0)
            uncached_toks = max(prompt_toks - cached_toks, 0)
            model_name = None
            try:
                _obj = json.loads(bytes(response_buffer))
                if isinstance(_obj, dict):
                    model_name = _obj.get("model")
            except Exception:
                pass
            # SSE-aware fallback: streaming responses are multiple
            # "data: {...}" lines, not a single JSON. Scan for model.
            if not model_name:
                try:
                    _text = bytes(response_buffer).decode("utf-8", errors="replace")
                    for _line in _text.split("\n"):
                        if _line.startswith("data: "):
                            try:
                                _chunk = json.loads(_line[6:])
                                if _chunk.get("model"):
                                    model_name = _chunk["model"]
                                    break
                            except Exception:
                                continue
                except Exception:
                    pass
            rates = DEEPSEEK_RATES.get(model_name or "")
            if rates:
                in_r = rates.get("input", 0.22)
                cache_r = rates.get("cache_hit", 0.007)
                out_r = rates.get("output", 0.66)
                raw_cost = (
                    uncached_toks * in_r
                    + cached_toks * cache_r
                    + completion_toks * out_r
                ) / 1_000_000
                return (raw_cost, "cached_rate_derived" if cached_toks > 0 else "rate_derived")
            # fallback to blended rate (same as generic catch-all below)
            rate = _rpt_rate("deepseek")
            if rate is not None and rate > 0 and rate != float("inf"):
                return ((total_tokens / 1_000_000) * rate, "rate_derived")
            return (None, None)
        # 4d. Numes direct node. Its usage.cost is an OBJECT in MILLISATOSHI.
        # Keep this branch local to the router: the deployed bootstrap can bind
        # a different `src` package, and falling through to the generic-rate
        # catch-all would log a fake $1/M charge for a zero-charge request.
        if provider == "numes":
            usage = _parse_usage(bytes(response_buffer))
            cost_obj = usage.get("cost") if isinstance(usage, dict) else None
            if isinstance(cost_obj, dict):
                msats = cost_obj.get("charged_msats")
                if msats is None:
                    msats = cost_obj.get("total_msats")
                if msats is not None:
                    try:
                        msats_f = float(msats)
                        btc = float(os.environ.get("BTC_USD_RATE", "100000") or 100000)
                        if not math.isfinite(btc) or btc <= 0:
                            btc = 100000.0
                        if msats_f >= 0 and math.isfinite(msats_f):
                            return ((msats_f / 1000.0 / 1e8) * btc, "measured")
                    except (TypeError, ValueError):
                        pass
            model_name = None
            try:
                obj = json.loads(bytes(response_buffer))
                if isinstance(obj, dict):
                    model_name = obj.get("model")
            except Exception:
                pass
            rate = _get_numes_rate(model_name or "")
            if rate is not None:
                return ((max(0.001, rate) * int(total_tokens or 0)) / 1_000_000,
                        "rate_derived")
            return (None, None)
        # 4e. openai_codex — ChatGPT-subscription (Codex OAuth) lane, T3
        # (t_983e7570). Included/subscription class: marginal cash cost ~$0, so
        # the honest basis is a PLAN-EQUIVALENT burn (the registry's declared
        # seed × tokens) with source 'estimated' — the same treatment
        # opencode_go's flat plan gets. This branch is load-bearing, not
        # cosmetic: without it the catch-all below returns
        # 'rate_derived_fallback', and the card's evidence rule ("a mapping gap
        # looks exactly like a dead lane") exists because of that shape. It also
        # keeps api_calls.cost_usd non-NULL so daily_spend and the Kalman
        # PriceKalman see the lane at all.
        #
        # Usage is read from the TRANSLATED chat body/SSE the lane emits, i.e.
        # usage.prompt_tokens / completion_tokens / prompt_tokens_details.
        if provider == "openai_codex":
            usage = _parse_usage(bytes(response_buffer))
            prompt_toks = int(usage.get("prompt_tokens") or 0)
            completion_toks = int(usage.get("completion_tokens") or 0)
            toks = int(usage.get("total_tokens") or 0)
            if toks <= 0:
                toks = prompt_toks + completion_toks
            if toks <= 0:
                # Nothing parseable to meter. Report NO cost rather than a
                # fabricated one (a real 0.0 would look like a measured free
                # lane); the lane's own telemetry still records the call.
                toks = int(total_tokens or 0)
            if toks <= 0:
                return (None, None)
            rate = _codex_plan_equivalent_rate()
            if rate is None:
                return (None, None)
            return ((toks / 1_000_000) * rate, "estimated")
        # 4e. Catch-all fallback — for ANY provider without a specific branch
        # above (e.g. routstr, routstrd, deepinfra, ppq, openrouter,
        # ollama_cloud_2, and any future provider), derive cost from the
        # Kalman-measured $/M rate × total_tokens. These providers don't
        # return a cost field in their response body (so step 1 misses them)
        # and don't have a dedicated extraction branch, so without this they
        # fell through to (None, None) → api_calls.cost_usd stayed NULL →
        # invisible burn. This prevents that for ALL current and future
        # no-branch providers. Source = 'rate_derived_fallback'.
        rate = _rpt_rate(provider)
        if rate is not None and rate > 0 and rate != float("inf"):
            return ((total_tokens / 1_000_000) * rate, "rate_derived_fallback")
        # 5. Unknown / unhandled provider.
        return (None, None)
    except Exception:
        return (None, None)


def _check_spend_cap(key_name: str | None) -> tuple[bool, float, float]:
    """Check if the daily spend cap allows this request.

    DEACTIVATED (2026-08-20): always allows. The merchant module markets
    and wallet balance decide routing, not hard-coded caps.
    """
    return (True, 0.0, float('inf'))


def _session_budget_verdict(session_id: str | None,
                            task_id: str | None = None) -> dict:
    """Check the worker session's rolling spend against its own cap.

    This is deliberately narrower than the retired global cap: it applies only
    to fleet/kanban worker sessions (see session_budget.json), so interactive,
    reviewer and manager sessions are untouched. Any failure is fail-open.
    """
    if _session_budget is None:
        return {"allowed": True, "reason": "module_missing"}
    try:
        return _session_budget.check_session_budget(
            session_id, db_path=USAGE_DB, task_id=task_id)
    except Exception:
        return {"allowed": True, "reason": "check_error"}


def _check_global_spend_cap() -> tuple[bool, float, float]:
    """Global metered-spend circuit breaker — DEACTIVATED (always allows).

    DEACTIVATED (2026-09-08, operator override): always allows. The market
    (Kalman + scarcity pricing) makes un-competitive providers lose traffic
    via price, never by hard-disabling keys. The cost-escalation cron alert
    still reports metered spend (reads daily_spend directly); only the hard
    503 block is dropped. _METERED_SPEND_TIERS is kept for accounting/alerting
    but no longer gates routing.

    env SPEND_CAP_METERED (USD/day, default 25.0) is IGNORED — the cap is
    disabled (inf). Previously (2026-09-02 D6 burn-reduction plan) this was
    the last-resort cash circuit breaker scoped to METERED providers only
    (neuralwatt, routstr, routstrd, deepinfra, telnyx, ppq, openrouter).
    """
    return (True, 0.0, float('inf'))


def _init_spend_table() -> None:
    """Create the daily_spend table if it doesn't exist."""
    try:
        _usage_db().execute(
            "CREATE TABLE IF NOT EXISTS daily_spend ("
            "date TEXT NOT NULL, "
            "tier TEXT NOT NULL, "
            "spend_usd REAL DEFAULT 0, "
            "call_count INTEGER DEFAULT 0, "
            "token_count INTEGER DEFAULT 0, "
            "PRIMARY KEY (date, tier))")
    except Exception:
        pass


_init_spend_table()


# ── quota polling (background thread) ───────────────────────────────────────

# Mapping from z.ai limit unit codes to human names + hour durations.
# Observed from the z.ai /api/monitor/usage/quota/limit endpoint:
#   TOKENS_LIMIT unit=3 (hour),   number=N → N-hour token window
#   TOKENS_LIMIT unit=6 (week),   number=N → N-week token window (168 h each)
#   TIME_LIMIT   unit=5 (month),  number=N → N-month tool-call window (720 h each)
# As of 2026-08-23, z.ai renamed TOKENS_LIMIT → CREDIT_LIMIT (same unit codes).
#   CREDIT_LIMIT unit=3, number=5 → 5-hour credit window
#   CREDIT_LIMIT unit=6, number=1 → weekly credit window (168 h)
_UNIT_META = {
    # (type, unit) → (label_for_single, hours_per_unit)
    # z.ai renamed TOKENS_LIMIT → CREDIT_LIMIT (observed 2026-08-23).
    # Both types use the same unit codes, so we map them identically.
    ("TOKENS_LIMIT", 3): ("hour",   1),
    ("TOKENS_LIMIT", 6): ("weekly", 168),
    ("TIME_LIMIT",   5): ("monthly", 720),
    ("CREDIT_LIMIT", 3): ("hour",   1),
    ("CREDIT_LIMIT", 6): ("weekly", 168),
    ("CREDIT_LIMIT", 5): ("monthly", 720),
}


def _parse_limit_entry(entry: dict) -> dict | None:
    """Parse a single ``limits[]`` entry from the z.ai quota API into a window dict.

    Returns ``{name, type, used_pct, resets_at, window_hours}`` or *None* if the
    entry is unrecognised (skipped, not counted as an error).
    """
    entry_type = entry.get("type", "")
    unit   = entry.get("unit", 0)
    number = entry.get("number", 0)
    pct    = int(entry.get("percentage", 0))
    reset_ms = entry.get("nextResetTime", 0)
    resets_at = int(reset_ms / 1000) if reset_ms else 0

    meta = _UNIT_META.get((entry_type, unit))
    if meta is None:
        return None                      # unknown window type — skip
    label, hours_per_unit = meta
    window_hours = number * hours_per_unit

    # Friendly names for the common single-unit windows
    if entry_type in ("TOKENS_LIMIT", "CREDIT_LIMIT") and unit == 3 and number == 5:
        name = "5-hour"
    elif number == 1:
        name = label if label not in ("hour",) else f"{number}-hour"
    else:
        name = f"{number}{label[0]}" if label != "hour" else f"{number}-hour"

    return {"name": name, "type": entry_type, "used_pct": pct,
            "resets_at": resets_at, "window_hours": window_hours}


def _fetch_quota_windows(key: str) -> list[dict]:
    """Fetch **all** quota windows for *key* from the z.ai monitoring API.

    Returns a list of window dicts (see :func:`_parse_limit_entry`).
    On network / parse error returns a single sentinel window with
    ``used_pct=999`` so the caller treats the key as locked.
    """
    try:
        req = urllib.request.Request(QUOTA_URL, headers={"Authorization": f"Bearer {key}", "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        limits = data.get("data", {}).get("limits", [])
        windows = [w for w in (_parse_limit_entry(L) for L in limits) if w]
        return windows if windows else [
            {"name": "unknown", "type": "TOKENS_LIMIT",
             "used_pct": 0, "resets_at": 0, "window_hours": 0}]
    except Exception:
        return [{"name": "error", "type": "TOKENS_LIMIT",
                 "used_pct": 999, "resets_at": 0, "window_hours": 0}]


def _max_pct(windows: list[dict]) -> int:
    """Max ``used_pct`` across *windows* (backward-compat with lock logic)."""
    if not windows:
        return 0
    return max(w.get("used_pct", 0) for w in windows)


def is_key_locked(key_name: str, windows: list[dict]):
    """A key is locked if ANY window exceeds its fixed threshold.

    Proportional overage is handled as a cost penalty in the Kalman router
    (burn_predictor.py), NOT as a hard lock here. This lets the system keep
    working when both keys are slightly ahead of schedule.

    Returns (locked, window_name, used_pct, threshold).
    """
    # A key that is not configured (retired/removed, e.g. the z.ai friend key
    # removed 2026-09-18) can never serve: report it locked regardless of any
    # stale/reset-to-zero windows. Without this the gate synthesised friend
    # "unlocked @ 0%" and ALLOWed on a key that does not exist.
    if key_name not in KEYS:
        return True, "removed", 100.0, 0
    for w in windows:
        name = w.get("name", "")
        pct = w.get("used_pct", 0)
        threshold = LOCK_THRESHOLDS.get(name, {}).get(key_name, 100)
        if pct >= threshold:
            return True, name, pct, threshold
    return False, None, 0, 0


def _calibrate_telnyx_rates():
    """Calibrate Telnyx cost estimates against the real balance API.

    Called every 10 minutes from _refresh_loop(). Queries the Telnyx balance
    API, compares the real balance delta (since last check) with the sum of
    estimated costs recorded in api_calls for the same period, and updates
    _telnyx_calibration_factor to correct for prompt-caching discounts and
    any rate discrepancies.

    Two windows are used:
      * first run after startup: snapshot the current balance and SKIP the
        factor update.  Historically the first run summed ALL historical
        cost_usd against (STARTING_BALANCE - current_balance), but the
        historical cost_usd rows were themselves computed with a stale
        factor, so the denominator was garbage and the factor either
        spiked to the ceiling (inflating future costs 10×) or floored
        (under-reporting).  A clean 10-minute window starts on the next
        tick.
      * steady state: 10-minute balance delta vs 10-minute estimated spend

    The factor floor is 0.001 because Telnyx prompt caching can make the
    effective price 3 orders of magnitude below list (measured 2026-08-20:
    $5.02 real vs $5,925 estimated since Aug 12 ≈ 0.00085).

    The factor CEILING is 1.0 — the calibration can only DISCOUNT the
    rate-derived estimate, never inflate it.  A ceiling above 1.0 creates a
    runaway feedback loop: a bad denominator (garbage historical cost_usd)
    pushes the factor up, which inflates future cost_usd, which raises the
    next denominator further.  This is what produced the 2026-08-20
    $377.14 "burn" on an account whose total balance only dropped $6.08.

    The calibration factor is applied to all future _extract_cost() results
    for telnyx until the next calibration. This gives accurate spend tracking
    without adding latency to individual requests.
    """
    global _telnyx_calibration_factor
    try:
        if not TELNYX_KEY:
            return
        # Query the real balance from Telnyx API
        real_balance = _get_telnyx_balance()
        if real_balance is None:
            return
        first_run = not hasattr(_calibrate_telnyx_rates, "_last_ts")
        # Get the last calibration timestamp
        last_ts = getattr(_calibrate_telnyx_rates, "_last_ts", None)
        now = time.time()
        # First run after startup: snapshot the current balance and skip
        # the factor update.  Summing ALL historical cost_usd (which was
        # computed with a stale/broken factor) against the lifetime balance
        # delta produces a garbage denominator and the factor either spikes
        # or floors.  A clean 10-minute window starts on the next tick.
        if first_run:
            _calibrate_telnyx_rates._last_ts = now
            _calibrate_telnyx_rates._last_balance = real_balance
            print(f"[telnyx] calibration(first-run): snapshot balance=${real_balance:.2f}, "
                  f"factor stays at {_telnyx_calibration_factor:.6f} (clean window starts next tick)",
                  flush=True)
            return
        # Sum estimated costs for telnyx since last calibration.
        try:
            row = _usage_db().execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM api_calls "
                "WHERE key_name = 'telnyx' AND ts >= ?",
                (last_ts,)).fetchone()
            estimated_spend = row[0] if row else 0.0
        except Exception:
            estimated_spend = 0.0
        # Get the balance at last calibration (or starting balance if first run)
        last_balance = getattr(_calibrate_telnyx_rates, "_last_balance", TELNYX_STARTING_BALANCE)
        real_spend = last_balance - real_balance
        if real_spend < 0:
            # Balance went UP — topped up (or refund). Rebasing the
            # baseline is the only sane move; skip factor update.
            _calibrate_telnyx_rates._last_ts = now
            _calibrate_telnyx_rates._last_balance = real_balance
            return
        # Calculate calibration factor
        if estimated_spend > 0 and real_spend > 0:
            factor = real_spend / estimated_spend
            # Clamp to [0.001, 1.0] — the factor can only DISCOUNT the
            # rate-derived estimate, never inflate it.  The ceiling was
            # 10.0 historically, which let a bad denominator (e.g. cached
            # garbage cost_usd rows from a prior broken factor) push the
            # factor to 10.0 and inflate future estimates 10×, creating a
            # runaway feedback loop (2026-08-20: $377.14 "burn" on a $6.08
            # account).  Prompt caching makes the true price up to ~1000×
            # below list rates, so the 0.001 floor is still needed.
            _telnyx_calibration_factor = max(0.001, min(1.0, factor))
            print(f"[telnyx] calibration: "
                  f"real_spend=${real_spend:.4f} "
                  f"estimated=${estimated_spend:.4f} factor={_telnyx_calibration_factor:.6f} "
                  f"balance=${real_balance:.2f}", flush=True)
        # Store state for next calibration
        _calibrate_telnyx_rates._last_ts = now
        _calibrate_telnyx_rates._last_balance = real_balance
    except Exception:
        pass  # calibration must never break the refresh loop


def _build_key_state_overview() -> str:
    """Build a comprehensive situation overview for the sustained-down alert.

    Shows: today's burn per provider, last-1h burn, key states with failure
    details, quota/allowance pressure, effective routing chains, and action hints.
    """
    import datetime as _dt
    lines = []
    now = time.time()
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')

    try:
        db = _usage_db()

        # Today's burn
        spend_rows = db.execute(
            "SELECT tier, spend_usd, call_count, token_count "
            "FROM daily_spend WHERE date=?", (today,)).fetchall()
        total_spend = sum(r[1] for r in spend_rows) if spend_rows else 0

        # Last 1h burn
        h1_ago = now - 3600
        burn_rows = db.execute(
            "SELECT key_name, COUNT(*), SUM(total_tokens), "
            "AVG(duration_ms), MAX(duration_ms) "
            "FROM api_calls WHERE ts>? GROUP BY key_name", (h1_ago,)).fetchall()
    except Exception:
        spend_rows, burn_rows, total_spend = [], [], 0

    # Key states
    health = _snapshot_health()
    quota = _snapshot_quota()
    all_keys = ["ours", "friend", "ollama_cloud", "ollama_cloud_2", "ollama_cloud_4", "opencode_go",
                "neuralwatt", "deepinfra", "telnyx", "ppq", "openrouter",
                "routstr", "routstrd"]

    lines.append("")
    lines.append("═══ TODAY'S BURN ═══")
    for r in sorted(spend_rows, key=lambda x: -x[1]) if spend_rows else []:
        lines.append(f"  {r[0]:20s} ${r[1]:8.2f}  ({r[2]:5d} calls, {r[3]/1e6:.1f}M tokens)")
    lines.append(f"  {'Total':20s} ${total_spend:8.2f}")

    lines.append("")
    lines.append("═══ KEY STATES ═══")
    for name in all_keys:
        h = health.get(name, None)
        qh = _zai_key_health.get(name, {})
        qp = quota.get(name, {})
        key_present = bool(_EXTERNAL_KEYS.get(name) or KEYS.get(name))

        if not key_present and name not in ("ours", "friend"):
            status = "MISSING — no key configured"
        elif h is False:
            fail_count = qh.get("consecutive_failures", 0)
            err_type = qh.get("last_error_type", "?")
            backoff = qh.get("backoff_seconds", 0)
            status = f"UNHEALTHY — {err_type}, {backoff}s backoff, {fail_count} failures"
        elif h is True:
            quota_pct = qp.get("used_pct", 0) if isinstance(qp, dict) else 0
            regime = qp.get("regime", "") if isinstance(qp, dict) else ""
            if isinstance(quota_pct, (int, float)) and quota_pct >= 100:
                status = f"HEALTHY but quota locked ({quota_pct:.0f}% used)"
            else:
                status = "HEALTHY"
        else:
            status = "UNKNOWN"

        # Add quota/allowance info
        if name == "opencode_go":
            allow = _opencode_go_allowance.get("remaining_usd")
            if allow is not None:
                status += f" (allowance ${allow:.2f} remaining)"
        elif name in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4"):
            sess = qp.get("session_used_pct", 0) if isinstance(qp, dict) else 0
            wkly = qp.get("weekly_used_pct", 0) if isinstance(qp, dict) else 0
            moly = qp.get("monthly_used_pct", 0) if isinstance(qp, dict) else 0
            if isinstance(sess, (int, float)):
                status += f" (session {sess:.0f}%, weekly {wkly:.0f}%, monthly {moly:.0f}%)"

        lines.append(f"  {name:20s} {status}")

    # Effective routing for common models
    lines.append("")
    lines.append("═══ EFFECTIVE ROUTING ═══")
    try:
        from flat_router import select_provider as _sp
        for model in ["glm-5.2", "deepseek/deepseek-v4-flash", "kimi-k3"]:
            candidates = _sp(model=model)
            chain = " → ".join(c.name for c in candidates[:6] if c.name != "fallback")
            first_healthy = next((c.name for c in candidates if c.name != "fallback"
                                  and health.get(c.name, True)), "NONE")
            lines.append(f"  {model:35s} chain: {chain}")
            lines.append(f"  {'':35s} first healthy: {first_healthy}")
    except Exception:
        lines.append("  (flat router unavailable)")

    # Last 1h burn
    lines.append("")
    lines.append("═══ LAST 1H BURN ═══")
    for r in sorted(burn_rows, key=lambda x: -x[2]) if burn_rows else []:
        lines.append(f"  {r[0]:20s} {r[1]:4d} calls, {r[2]/1e6:6.1f}M tokens, "
                     f"avg {r[3]:.0f}ms, max {r[4]}ms")

    lines.append("")
    lines.append("═══ ACTION NEEDED ═══")
    for name in all_keys:
        if health.get(name) is False and name in _key_down_since:
            down_min = (now - _key_down_since[name]) / 60
            qh = _zai_key_health.get(name, {})
            err = qh.get("last_error_type", "?")
            if err == "dead":
                lines.append(f"  {name}: DEAD key (401/403) — rotate the API key")
            elif err == "dispatch_fail":
                lines.append(f"  {name}: transient dispatch failures ({down_min:.0f}min) — check network/provider status")
            elif err == "exhausted":
                lines.append(f"  {name}: quota exhausted — wait for reset or use a different provider")

    return "\n".join(lines)


def _recover_ollama_stale_backoffs():
    """Structural backoff-decay for ollama pools (t_30dde4c7).

    Exhausted ollama keys only re-entered rotation when their in-memory
    failure backoff expired AND a request happened to retry — a stale-health
    livelock. Weekly/monthly pool resets are invisible to both the frozen
    local token counter AND the backoff. Each refresh cycle, check the
    server-derived usage (fetch_ollama_usage → probe-truth override in
    _get_ollama_quota_status) for keys that are currently benched: if the
    server pool is no longer at 100% (reset), clear the bench so the key
    re-enters rotation immediately.

    TWO bench mechanisms are healed, because each blocks dispatch on its own
    (and the paywall flag is consulted FIRST in _is_key_healthy, so clearing
    the in-memory backoff alone leaves the key benched):
      * in-memory exhaustion backoff (`_mark_key_exhausted` on 429/403)
      * the persisted 403-paywall flag (`.ollama_exhausted_until[_N]`), whose
        next-Monday-00:00-UTC horizon is only an approximation of the real
        reset (rolling 7-day weekly window; MONTHLY pool for a monthly plan).

    Safe by design (mirrors the key-health-stale-backoff structural fix):
    - Only CONSIDER keys that are actually benched (health OR paywall flag).
    - Only heal when a FRESH server probe actually returned (probe_ts set) —
      a failed fetch will NOT heal, preventing a retry storm vs a genuinely
      exhausted key.
    - The probe must show a CLEAR reset (server used_pct well under 100), not
      a boundary value.
    - Paywall disarms are capped per key per 24h (see
      _ollama_paywall_disarm_allowed) so a lapsed-plan 403 cannot flap.
    - A genuinely-still-exhausted key simply re-429s on next dispatch and
      re-arms its backoff — self-healing either way (worst case 1 wasted try).
    Never raises.
    """
    for _oc_key in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4"):
        try:
            h = _zai_key_health.get(_oc_key, {})
            benched_health = (not h.get("healthy", True)
                              and h.get("last_error_type") == "exhausted")
            benched_flag = _ollama_paywall_active(_oc_key)
            if not (benched_health or benched_flag):
                continue  # not benched — nothing to recover
            st = _get_ollama_quota_status(_oc_key)  # server-truth (30s cache)
            if st.get("server_status") != "fresh" or st.get("probe_ts") is None:
                continue  # only fresh provider evidence can establish a reset
            if st.get("probe_exhausted", False):
                continue  # server still says 100% — pool not reset yet
            _srv_pct = st.get("server_used_pct")
            if _srv_pct is None or float(_srv_pct) >= 99.0:
                continue  # boundary value — not a clear reset
            if benched_health:
                _mark_key_healthy(_oc_key)
                print(f"[ollama] {_oc_key} server pool no longer exhausted "
                      f"(server_used_pct={_srv_pct}) → "
                      f"cleared stale exhaustion backoff", flush=True)
            if benched_flag:
                if not _ollama_paywall_disarm_allowed(_oc_key):
                    if len(_ollama_paywall_disarms.get(_oc_key, [])) == _OLLAMA_PAYWALL_DISARM_LIMIT:
                        print(f"[ollama] {_oc_key} probe-disarm cap reached "
                              f"({_OLLAMA_PAYWALL_DISARM_LIMIT}/"
                              f"{_OLLAMA_PAYWALL_DISARM_WINDOW_S // 3600}h) while "
                              f"the server reports the pool available "
                              f"(server_used_pct={_srv_pct}) — leaving the "
                              f"paywall flag to expire on its own horizon",
                              flush=True)
                    continue
                if _disarm_ollama_paywall_flag(_oc_key):
                    print(f"[ollama] {_oc_key} server pool no longer exhausted "
                          f"(server_used_pct={_srv_pct}) → disarmed persisted "
                          f"paywall flag (recovered without a restart)",
                          flush=True)
        except Exception:
            pass


def _check_sustained_down():
    """Check for keys that have been unavailable for ≥15 min and fire alerts.

    Called from _refresh_loop every CACHE_TTL (5 min). Fires ONCE per down
    period (tracked by _key_alerted). Writes a CRITICAL anomaly + journald
    print + espeak-ng voice notice.
    """
    try:
        now = time.time()
        for name, down_since in list(_key_down_since.items()):
            if _key_alerted.get(name):
                continue
            down_duration = now - down_since
            if down_duration >= _KEY_SUSTAINED_DOWN_THRESHOLD:
                _key_alerted[name] = True
                overview = _build_key_state_overview()
                alert_text = (
                    f"KEY SUSTAINED DOWN: \"{name}\" unavailable "
                    f"{down_duration/60:.0f}min (since {time.ctime(down_since)})"
                    f"{overview}"
                )
                # 1. Anomaly table (surfaced by anomaly-notify.sh cron)
                _log_anomaly("CRITICAL", "KEY_SUSTAINED_DOWN",
                             f"{name} unavailable {down_duration/60:.0f}min",
                             alert_text, key_name=name)
                # 2. Journald (immediate visibility)
                print(f"\n{'='*60}", flush=True)
                print(alert_text, flush=True)
                print(f"{'='*60}\n", flush=True)
                # 3. Voice notification (natural Piper voice via say.sh;
                #    espeak-ng fallback inside the wrapper guarantees audibility)
                try:
                    import subprocess as _sp
                    _sp.Popen(["/home/fleet/.hermes/voices/say.sh",
                               f"Alert: key {name} has been unavailable for "
                               f"{down_duration/60:.0f} minutes"],
                              stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
                except Exception:
                    pass
    except Exception:
        pass


def _refresh_ollama_observations():
    """Background-only, bounded usage fetch for each configured account."""
    from src.ollama_extra_usage import fetch_ollama_observation
    for name, key in _OLLAMA_CLOUD_KEYS:
        if not key:
            continue
        try:
            _ollama_observations[name] = fetch_ollama_observation(api_key=key, now=time.time())
        except Exception as exc:
            previous = dict(_ollama_observations.get(name, {}))
            previous.update(status="stale" if previous.get("data") else "unknown",
                            attempted_at=time.time(), error=type(exc).__name__)
            _ollama_observations[name] = previous


def _refresh_loop():
    _refresh_iteration = 0
    while True:
        _refresh_iteration += 1
        _refresh_ollama_observations()
        with lock:
            for name, key in KEYS.items():
                quota_cache[name] = (_fetch_quota_windows(key), time.time())
            STATE_FILE.write_text(json.dumps(
                {n: {"max_pct": _max_pct(v[0]), "windows": v[0],
                     "age_s": int(time.time() - v[1])}
                 for n, v in quota_cache.items()}
                | {"active": _best_unlocked()[0]}, indent=2))
        # B2 (provider-clock-alignment): persist nextResetTime into
        # quota_clock registry so downstream consumers (price_viz ASCII /
        # heatmaps) can show "resets in N hours" columns. Runs every refresh
        # cycle (5 min) for every z.ai key. Idempotent + best-effort.
        try:
            import sys as _sys
            _scrp = str(Path(__file__).resolve().parent / "src")
            if _scrp not in _sys.path:
                _sys.path.insert(0, _scrp)
            import quota_clock as _qc
            for name, key in KEYS.items():
                _qc.refresh_zai_anchors(key, name)
        except Exception:
            pass
        # Refresh burn predictions (OUTSIDE lock — predict_exhaustion does a
        # safe self-HTTP GET to /quota which itself acquires lock).
        for name in KEYS:
            try:
                _get_predictions(name)
            except Exception:
                pass
        # ── Phase 2.4: Compute pace windows for LiveRouter ───────────────
        # After quota refresh, compute pace_factor input tuples from
        # quota_cache + LiveRouter's ConsumptionKalman burn rates. Stored
        # in _pace_windows for best_key() to pass to select_failover().
        # NEVER blocks quota refresh — wrapped in try/except.
        try:
            global _pace_windows
            if _LIVE_ROUTER is not None:
                with lock:
                    pw = _LIVE_ROUTER.compute_pace_windows(dict(quota_cache))
                if pw:
                    with lock:
                        _pace_windows = pw
        except Exception:
            pass  # pace window computation must never block refresh
        # ── Telnyx balance calibration (every 10 min = every 2nd iteration) ──
        # Compares real Telnyx balance API with estimated costs to compute a
        # calibration factor that corrects for prompt-caching discounts.
        if _refresh_iteration % 2 == 0:
            _calibrate_telnyx_rates()
        # t_30dde4c7: forced re-probe of benched ollama pools — so weekly/
        # monthly resets recover WITHOUT a proxy restart. _recover_* calls
        # _get_ollama_quota_status which does its own server-truth fetch
        # (30s TTL cache); it heals only when a fresh probe confirms reset.
        _recover_ollama_stale_backoffs()
        # Check for keys that have been unavailable for ≥15 min
        _check_sustained_down()
        # Keep server observations current without blocking request handlers.
        for _ in range(max(1, int(CACHE_TTL / 30))):
            time.sleep(30)
            _refresh_ollama_observations()


def _best_unlocked():
    """Choose the best key using **per-window** lock thresholds.

    A key is "locked" when *any* of its windows meets/exceeds its threshold in
    :data:`LOCK_THRESHOLDS`.

    Returns ``(chosen, reason, ours_pct, friend_pct, ours_available,
    friend_available)`` — same signature as before so all callers stay
    compatible.

    Selection logic:
      * both locked   → least bad (lowest max_pct); reason ``fallback``
      * exactly one locked → use the other; reason embeds the locked window,
        e.g. ``only_available_friend_locked_weekly_80pct``
      * neither locked → lowest **weekly** percentage (prefer preserving quota);
        reason ``lowest_quota``
      * empty cache   → ``empty_cache`` (defaults to ours)
    """
    if not quota_cache:
        return ("ours", "empty_cache", 0, 0, 0, 0)

    ours_windows   = quota_cache.get("ours",   ([], 0.0))[0]
    friend_windows = quota_cache.get("friend", ([], 0.0))[0]

    op = _max_pct(ours_windows)
    fp = _max_pct(friend_windows)

    o_locked, o_lwin, o_lpct, o_lthr = is_key_locked("ours",   ours_windows)
    f_locked, f_lwin, f_lpct, f_lthr = is_key_locked("friend", friend_windows)

    oa = 0 if o_locked else 1
    fa = 0 if f_locked else 1

    # both locked → least bad (lowest max_pct); tie → ours (preferred)
    if o_locked and f_locked:
        chosen = "ours" if op <= fp else "friend"
        reason = (f"fallback_both_locked_"
                  f"ours_{o_lwin}_{o_lpct}pct_friend_{f_lwin}_{f_lpct}pct")
        return (chosen, reason, op, fp, 0, 0)

    # exactly one locked → use the other; note which window triggered the lock
    if o_locked:
        reason = f"only_available_ours_locked_{o_lwin}_{o_lpct}pct"
        return ("friend", reason, op, fp, 0, 1)
    if f_locked:
        reason = f"only_available_friend_locked_{f_lwin}_{f_lpct}pct"
        return ("ours", reason, op, fp, 1, 0)

    # neither locked → prefer the CHEAPER key (cost-aware tie-break).
    # Per _KEY_COST_MULTIPLIER, ours (1.0) is cheaper than friend (1.21), so
    # we default to ours. We own it; friend's key is a courtesy fallback.
    # If ours has been manually disabled or is mid-backoff, _is_key_healthy
    # catches that in Phase 4 of best_key() and switches to friend there.
    ours_cost  = _KEY_COST_MULTIPLIER.get("ours",   1.0)
    friend_cost = _KEY_COST_MULTIPLIER.get("friend", 1.0)
    if friend_cost < ours_cost:
        chosen, reason = "friend", (f"cost_aware_friend_{friend_cost}_cheaper_"
                                    f"ours_{ours_cost}_o{op}pct_f{fp}pct")
    else:
        chosen, reason = "ours", (f"cost_aware_prefer_ours_both_unlocked_"
                                  f"ours_{ours_cost}_friend_{friend_cost}_"
                                  f"o{op}pct_f{fp}pct")
    return (chosen, reason, op, fp, 1, 1)


def best_key() -> str:
    """LEGACY binary key-pick ("ours" | "friend").

    Legacy status (marked 2026-08-16, t_1bd8747e, from the 2026-08-15
    code-read): this is the original two-key selector that predates the
    price-argmin selection path now provided by the RoutingAdvisor /
    routing_optimizer (Phase 2.1, ADR-014).  It is NOT removed because it
    still has live callers and remains the guaranteed fallback whenever
    the advisor is disabled, unavailable, or fails to produce a pick.

    Live callers (all in this module):
      * _best_key_adapter()        — wraps best_key() for the RoutingAdvisor's
                                     fallback path (advisor mode).
      * request-path advisor       — `if chosen is None: chosen = best_key()`
                                     after the advisor attempt fails.
      * original cascade (flag off)— `chosen = best_key()` when the advisor
                                     feature flag is OFF or its module is
                                     unavailable.
      * /tier endpoint             — `chosen = best_key()` for tier queries.

    Selection: PROACTIVE prediction first — Kalman burn-rate predictions
    pick the key least likely to exhaust before its window resets.
    Predictions are fetched OUTSIDE the quota lock (the predictor does a
    safe self-HTTP GET to /quota).  Reactive (fallback): when predictions
    are unavailable (cold start, no data), fall back to per-window lock
    thresholds in _best_unlocked().

    Safety: a predictor failure never breaks key selection — every path is
    wrapped so the proxy always returns a valid key.
    """
    # Phase 1 — PROACTIVE: use Kalman predictions as the primary signal -------
    chosen = None
    reason = ""
    try:
        our_preds = _get_predictions("ours")
        friend_preds = _get_predictions("friend")
        our_exhaust = _will_exhaust(our_preds)
        friend_exhaust = _will_exhaust(friend_preds)

        if our_exhaust is not None and friend_exhaust is None:
            # Our key predicted to exhaust, friend is safe
            chosen = "friend"
            reason = (f"proactive_ours_exhausts_{our_exhaust.get('window','?')}"
                      f"_friend_safe")
        elif friend_exhaust is not None and our_exhaust is None:
            # Friend predicted to exhaust, our key is safe
            chosen = "ours"
            reason = (f"proactive_friend_exhausts_{friend_exhaust.get('window','?')}"
                      f"_ours_safe")
        elif our_exhaust is not None and friend_exhaust is not None:
            # Both exhausting — pick the one that lasts longer
            our_hours = our_exhaust.get("exhausts_in_hours") or 0
            friend_hours = friend_exhaust.get("exhausts_in_hours") or 0
            if friend_hours > our_hours:
                chosen = "friend"
                reason = ("proactive_both_exhausting_prefer_friend_longer_"
                          f"{friend_hours:.1f}h_ours_{our_hours:.1f}h")
            else:
                chosen = "ours"
                reason = ("proactive_both_exhausting_prefer_ours_longer_"
                          f"{our_hours:.1f}h_friend_{friend_hours:.1f}h")
    except Exception:
        pass  # predictor failure → fall through to reactive

    # Also record quota percentages for the log (read outside lock if possible)
    op = fp = 0
    try:
        with lock:
            op = _max_pct(quota_cache.get("ours", ([], 0.0))[0])
            fp = _max_pct(quota_cache.get("friend", ([], 0.0))[0])
    except Exception:
        pass

    # Phase 2 — REACTIVE fallback (when predictions not available) ------------
    if chosen is None:
        with lock:
            chosen, reason, op, fp, oa, fa = _best_unlocked()
    else:
        # Proactive gave us a choice — still determine availability flags
        # from reactive thresholds for the log
        with lock:
            ours_w = quota_cache.get("ours", ([], 0.0))[0]
            friend_w = quota_cache.get("friend", ([], 0.0))[0]
            o_locked, *_ = is_key_locked("ours", ours_w)
            f_locked, *_ = is_key_locked("friend", friend_w)
            oa = 0 if o_locked else 1
            fa = 0 if f_locked else 1

    # Phase 3 — RECOVER: if the non-chosen (previously locked) key has recovered
    # below threshold, prefer it without waiting for next 5-min refresh.  This
    # runs regardless of whether we used proactive or reactive selection.
    try:
        locked_key = "friend" if chosen == "ours" else "ours"
        locked_windows = quota_cache.get(locked_key, ([], 0.0))[0]
        locked_now, *_ = is_key_locked(locked_key, locked_windows)
        if not locked_now:
            # Locked key has recovered — re-evaluate (but only from reactive,
            # to avoid oscillation from stale predictions)
            with lock:
                reactive_choice, reactive_reason, _, _, _, _ = _best_unlocked()
            if reactive_choice != chosen:
                chosen = reactive_choice
                reason = f"proactive_recover_{locked_key}_unlocked"
    except Exception:
        pass  # NEVER break key selection

    # Phase 4 — HEALTH CHECK: skip exhausted keys (empty response / 429)
    if chosen and not _is_key_healthy(chosen):
        other = "friend" if chosen == "ours" else "ours"
        if _is_key_healthy(other):
            chosen = other
            reason = f"health_switch_{other}_other_exhausted"
        else:
            chosen = None
            reason = "both_keys_exhausted"

    # Phase 5 — LIVE ROUTER FAILOVER (Phase 1.2) ─────────────────────────
    # ONLY fires when both z.ai keys are exhausted (chosen is None after
    # Phase 4 health check).  Asks LiveRouter for the cheapest viable
    # external provider via Kalman-converged pricing.  Kill switch:
    # ~/.hermes/bot/.enable_live_routing must exist.  Every call wrapped
    # in try/except — on any failure, falls through to None and the
    # hardcoded ollama → ppq → openrouter chain in _proxy() runs.
    # Phase 5 — LIVE ROUTER FAILOVER (Phase 1.2) ─────────────────────────
    # Fires when best_key()'s INITIAL health check already sees both z.ai
    # keys exhausted (chosen is None). Asks LiveRouter for the cheapest
    # viable external provider via Kalman-converged pricing. Kill switch
    # (.enable_live_routing) + safe fallthrough live inside _consult_live_router.
    #
    # NOTE: this is the LESS common path. In production best_key() usually
    # returns a key whose health cache lags the real 429; that key 429s
    # mid-request and the request-handler retry loop exhausts both keys
    # DURING the loop. That retry-loop terminal fallback now also calls
    # _consult_live_router() (P3.4 Fix 1) — previously it bypassed
    # LiveRouter entirely (841 dual-exhaustion events/2h, 0 live events).
    if chosen is None:
        _pick, _pick_model, _fb, _fb_model = _consult_live_router()
        if _pick:
            chosen = _pick
            reason = f"live_kalman_failover_{_pick}"
            _log_key_decision(chosen_key=chosen, reason=reason,
                              ours_pct=op, friend_pct=fp,
                              ours_available=oa, friend_available=fa)
            return chosen

    _log_key_decision(chosen_key=chosen, reason=reason, ours_pct=op,
                      friend_pct=fp, ours_available=oa, friend_available=fa)
    return chosen


# Constants for retry logic
TRANSIENT_ERRORS = {404, 429, 500, 502, 503, 504}
RETRYABLE_EXCEPTIONS = (
    "Broken pipe",
    "Connection reset",
    "Connection timed out",
    "Remote end closed connection without response",
)

def _is_retryable_error(error):
    """Check if an error should trigger a retry."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in TRANSIENT_ERRORS
    error_str = str(error)
    return any(err in error_str for err in RETRYABLE_EXCEPTIONS)

def _attempt_retry(e, attempt, name, t0, key_order):
    """Retry with binary exponential backoff.

    Between key switches: short jittered delay (prevents hammering endpoint).
    Full cycle (all keys tried): exponential backoff with Kalman override.
    """
    import random

    if attempt >= len(key_order) - 1:
        # All keys exhausted — full backoff cycle
        _log_rate_limit(key_used=name, attempt=attempt, duration_ms=int((time.time() - t0) * 1000))
        retry_num = attempt - len(key_order) + 1
        if retry_num >= 50:
            return False  # Safety cap exhausted
        elif _rate_limit_predictor is not None:
            _rate_limit_predictor.record_429()
            wait = _rate_limit_predictor.predict_retry_at()
            time.sleep(wait)
            return True
        else:
            # Binary exponential: 2s, 4s, 8s, 16s, 32s, 60s cap
            wait = min(2 ** (retry_num + 1), 60)
            wait *= (0.75 + random.random() * 0.5)
            time.sleep(wait)
            return True
    else:
        # Between key switches — brief delay to let endpoint recover
        time.sleep(1 + random.random())  # 1-2s jitter
        return True

# ── proxy handler ───────────────────────────────────────────────────────────
def _subst_header(requested: str | None,
                  served: str | None) -> list[tuple[str, str]]:
    """Observability header for a SILENT model substitution (2026-10-14).

    The routing layer can serve a DIFFERENT model than the one requested (the
    D-138 fallback at ~8855, or a tier-fallback lane at ~9122). Before this the
    only signal was the upstream response ``model`` field, which is easy to miss.
    Emitted ONLY when the model actually changed. Pure function; never raises.
    """
    try:
        if not requested or not served or requested == served:
            return []
        return [("X-Model-Substituted", f"{requested} -> {served}")]
    except Exception:
        return []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ── Inbound auth gate (audit 2026-12-04, C2) ─────────────────────────────
    def _route_auth_gate(self) -> bool:
        """Refuse a non-loopback request that does not hold the router token.

        Called at the top of every verb handler so a new endpoint cannot be
        added unauthenticated by accident: the gate is on the ENTRY POINT, not
        on a list of routes. Returns True when the request may proceed.
        """
        try:
            if not _route_path_needs_auth(self.path):
                return True
            peer = self.client_address[0] if self.client_address else ""
            if _route_auth_ok(self.headers.get("Authorization", "") if self.headers else "",
                              peer,
                              self.headers.get("X-Router-Token", "") if self.headers else ""):
                return True
        except Exception:
            # Any failure to evaluate the gate is a refusal, never a pass.
            pass
        configured = bool(_ROUTE_AUTH_TOKEN)
        status = 401 if configured else 503
        msg = ("unauthorized: this router is shared over the fleet mesh and requires "
               "the fleet router token (Authorization: Bearer <token> or "
               "X-Router-Token: <token>)" if configured else
               "router inbound auth is not configured on this node "
               "(no DISPATCH_GATE_PROXY_TOKEN / router_token): refusing "
               "non-loopback requests rather than serving them unauthenticated")
        body = json.dumps({"error": {"message": msg,
                                     "type": "auth_error" if configured else "auth_unconfigured",
                                     "status": status}}, indent=2).encode()
        try:
            print(f"[auth] refused {self.command} {self.path} from {peer!r} "
                  f"(configured={configured})", flush=True)
        except Exception:
            pass
        try:
            self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass
        return False

    def send_error(self, code, message=None, explain=None):
        """Gate the default error handler too.

        BaseHTTPRequestHandler answers an unimplemented verb (DELETE, PATCH,
        OPTIONS …) from `send_error` without ever entering `_proxy`, so a gate
        that only guards the verb methods would leave those paths reachable.
        The 501 itself carries no data, but it confirms the listener and version
        to an unauthenticated mesh peer — and the next added verb would inherit
        the hole. Refuse first for non-loopback callers.
        """
        try:
            if self.command and not _route_auth_exempt_peer(
                    self.client_address[0] if self.client_address else "") \
                    and not _route_auth_ok(
                        self.headers.get("Authorization", "") if self.headers else "",
                        self.client_address[0] if self.client_address else "",
                        self.headers.get("X-Router-Token", "") if self.headers else ""):
                self.close_connection = True
                body = b'{"error":{"message":"unauthorized","type":"auth_error","status":401}}'
                self.send_response(401 if _ROUTE_AUTH_TOKEN else 503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return
        except Exception:
            pass
        return super().send_error(code, message, explain)


    def end_headers(self):
        # Fleet auto (tier/auto) triage observability headers, emitted once at
        # the central header point so streaming and non-streaming success paths
        # both carry them. Reset per request at the top of _proxy.
        try:
            for _th, _tv in (getattr(self, "_triage_headers", None) or []):
                self.send_header(_th, _tv)
        except Exception:
            pass
        # Central emission point for the model-substitution signal: every
        # response of a request whose model was rewritten carries
        # X-Model-Substituted, without touching each _try_* send site. Reads the
        # per-request self._subst_from/_to (reset at the top of _proxy).
        try:
            for _h, _v in _subst_header(
                    getattr(self, "_subst_from", None),
                    getattr(self, "_subst_to", None)):
                self.send_header(_h, _v)
        except Exception:
            pass
        # F6 (D-128): served-model provenance, emitted ONCE per response at the
        # central point so every success path (streaming or not) carries it.
        try:
            _served = getattr(self, "_served_for_headers", None)
            if _served:
                for _h, _v in _provenance_headers(
                        getattr(self, "_original_for_headers", None), _served,
                        getattr(self, "_review_family", None)):
                    self.send_header(_h, _v)
            # Route visibility headers (requested/tier/lane/effective cost).
            try:
                from src.route_visibility import route_headers as _route_headers
            except Exception:
                try:
                    from route_visibility import route_headers as _route_headers
                except Exception:
                    _route_headers = None
            if _route_headers is not None:
                for _rh, _rv in _route_headers(
                        getattr(self, "_route_requested_for_headers", None),
                        _served,
                        getattr(self, "_route_lane_for_headers", None),
                        getattr(self, "_route_tier_for_headers", None),
                        getattr(self, "_route_cost_per_m_for_headers", None)):
                    self.send_header(_rh, _rv)
            if _served:
                self._served_for_headers = None
        except Exception:
            pass
        super().end_headers()

    def _pressure_headers(self, original_model: str | None,
                          served_model: str | None,
                          model_tier_info: dict | None) -> list[tuple[str, str]]:
        """Observability headers for the silent model rewrite (S2b, t_4dfaf0d5).

        Emitted ONLY when the rewrite actually changed the model — the
        rewrite behavior itself is untouched (shadow-first). Headers:
          X-Served-Model:    the model actually served
          X-Downgrade-Reason: tier reason + pressure shadow note (if any)
        Pure function of its args + self._pressure_decision; NEVER raises.
        """
        try:
            if not original_model or not served_model \
                    or served_model == original_model:
                return []
            parts = []
            if model_tier_info and model_tier_info.get("reason"):
                parts.append(str(model_tier_info["reason"])[:100])
            else:
                parts.append("tier_rewrite")
            pd = getattr(self, "_pressure_decision", None)
            if pd is not None and getattr(pd, "reason", None):
                parts.append(f"shadow:{pd.reason}")
            return [("X-Served-Model", str(served_model)),
                    ("X-Downgrade-Reason", "; ".join(parts)[:200])]
        except Exception:
            return []

    def _pressure_tracker_snapshot(self, limit: int = 20) -> dict:
        """Snapshot for GET /pressure (S2b, t_4dfaf0d5). NEVER raises."""
        if _pressure_tracker is None:
            return {"enabled": False, "mode": "unavailable",
                    "hint": "pressure_fsm module not loaded"}
        try:
            return _pressure_tracker.snapshot(limit=limit)
        except Exception as e:
            return {"enabled": False, "mode": "error", "error": str(e)}

    def _try_ollama_cloud(self, body: bytes, model: str | None,
                           response_buffer: bytearray, t0: float,
                           reason: str | None = None,
                           key_name: str = "ollama_cloud",
                           api_key: str | None = None) -> bool:
        """Forward request to Ollama Cloud API (primary provider, not failover).

        Ollama Cloud is a $20/mo flat-rate subscription with no per-token cost.
        During z.ai peak hours (UTC 6-10), z.ai burns 3x quota — Ollama has no
        peak pricing, making it the preferred provider during peak.

        reason: optional override for the key-decision log (used by the S2c
        pressure enforce hook); None keeps the historical peak/exhausted
        reasons so existing call sites are unchanged.

        key_name / api_key: which Ollama Cloud key to use. Defaults to the
        original key #1 ("ollama_cloud" / OLLAMA_CLOUD_KEY) for backward
        compatibility. Pass key_name="ollama_cloud_2" + the second key to
        use the second subscription account.

        Returns True on success (response already sent),
        False on failure (caller should try next provider).
        """
        _api_key = api_key if api_key is not None else OLLAMA_CLOUD_KEY
        if not _api_key:
            return False
        if not _is_key_healthy(key_name):
            return False

        # Map model names: z.ai names work directly on Ollama Cloud API
        # (glm-5.2 → glm-5.2, no :cloud suffix needed for direct API).
        # glm-5.3 / glm-5.3-flash pass through verbatim — Ollama Cloud serves
        # them natively (2026-08-29 live verification). For deepseek models,
        # translate to Ollama's tagged IDs via _PROVIDER_MODEL_NAMES
        # (e.g. deepseek/deepseek-flash → deepseek-v4.1-flash).
        ollama_model = model or "glm-5.2"
        _oc_map = _PROVIDER_MODEL_NAMES.get(key_name, {})
        ollama_model = _oc_map.get(ollama_model, ollama_model)

        try:
            body_json = json.loads(body) if body else {}
            body_json["model"] = ollama_model
            fwd_body = json.dumps(body_json).encode()

            url = OLLAMA_CLOUD_BASE + "/chat/completions"
            hdrs = {
                "Authorization": f"Bearer {_api_key}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            }

            req = urllib.request.Request(url, data=fwd_body, method="POST", headers=hdrs)
            with urllib.request.urlopen(req, timeout=_upstream_timeout()) as resp:
                # Cost must be calculated and ledgered before we can truthfully
                # decorate the final response body, so both modes buffer here.
                response_status = resp.status
                response_headers = [(h, v) for h, v in resp.headers.items()
                                    if h.lower() not in ("transfer-encoding", "connection", "content-length")]
                # FIX-1b (2026-09-02): ollama reasoning models (glm-5.3,
                # qwen3.5:397b, ...) can spend the entire completion budget
                # in the separate "reasoning" field and return content="" —
                # clients that only read message.content then store empty
                # assistant turns (the degenerate-delegate mechanism from
                # tonight's incidents). For NON-streaming requests, buffer
                # the body and inject reasoning into content before
                # forwarding (same treatment _try_zai_key gives
                # "reasoning_content"). Streaming requests forward unchanged.
                if not body_json.get("stream"):
                    full_body = resp.read()
                    try:
                        resp_json = json.loads(full_body.decode("utf-8", errors="ignore"))
                        _msg = (resp_json.get("choices") or [{}])[0].get("message", {})
                        _content = _msg.get("content", "")
                        if not _content or not _content.strip():
                            _reason = (_msg.get("reasoning_content")
                                      or _msg.get("reasoning") or "")
                            if isinstance(_reason, str) and _reason.strip():
                                _msg["content"] = _reason
                                full_body = json.dumps(resp_json).encode()
                    except Exception:
                        pass
                    response_buffer.extend(full_body)
                else:
                    # SSE must remain live: clients use the first content frame
                    # as their first-byte/idle-timeout signal. Forward every
                    # complete ordinary SSE frame immediately. Hold only an
                    # existing terminal usage frame (and following [DONE]) until
                    # its ledger cost is known; this preserves live content and
                    # never fabricates a terminal event when upstream lacks one.
                    self.send_response(response_status)
                    self._response_started = True
                    for h, v in response_headers:
                        self.send_header(h, v)
                    self.send_header("X-Provider", key_name)
                    self.end_headers()
                    stream_pending = bytearray()
                    stream_terminal = None
                    stream_after_terminal = bytearray()
                    while True:
                        chunk = resp.read(4096)
                        if not chunk:
                            break
                        response_buffer.extend(chunk)
                        stream_pending.extend(chunk)
                        while True:
                            # SSE permits CRLF and LF blank-line delimiters. Pick
                            # the earliest complete delimiter so either framing
                            # forwards content before the next upstream read.
                            lf_at = stream_pending.find(b"\n\n")
                            crlf_at = stream_pending.find(b"\r\n\r\n")
                            ends = [(p, d) for p, d in ((lf_at, b"\n\n"),
                                    (crlf_at, b"\r\n\r\n")) if p >= 0]
                            if not ends:
                                break
                            frame_at, delimiter = min(ends, key=lambda x: x[0])
                            frame = bytes(stream_pending[:frame_at])
                            del stream_pending[:frame_at + len(delimiter)]
                            wire_frame = frame + delimiter
                            normalized_frame = frame.replace(b"\r\n", b"\n")
                            has_usage = False
                            if normalized_frame.startswith(b"data: "):
                                try:
                                    has_usage = isinstance(json.loads(normalized_frame[6:]).get("usage"), dict)
                                except (UnicodeDecodeError, json.JSONDecodeError):
                                    pass
                            if has_usage and stream_terminal is None:
                                stream_terminal = wire_frame
                            elif stream_terminal is not None:
                                stream_after_terminal.extend(wire_frame)
                            else:
                                self.wfile.write(wire_frame)
                                self.wfile.flush()
                    # An incomplete trailing frame cannot safely be decorated.
                    # It is still forwarded unchanged rather than withheld.
                    if stream_pending:
                        if stream_terminal is not None:
                            stream_after_terminal.extend(stream_pending)
                        else:
                            self.wfile.write(stream_pending)
                            self.wfile.flush()

                # Parse usage for spend tracking
                ollama_usage = _parse_usage(bytes(response_buffer))
                ollama_tokens = int(ollama_usage.get("total_tokens") or 0)
                _record_spend(key_name, ollama_model, ollama_tokens)
                self._spend_recorded = True
                _mark_key_healthy(key_name)
                if _LIVE_ROUTER is not None:
                    try:
                        _LIVE_ROUTER.record_request(provider=key_name, tokens=ollama_tokens)
                    except Exception:
                        pass
                # RP-2: extract real cost (estimated from regime rate × tokens)
                _oc_cost, _oc_cost_src = _extract_cost(
                    key_name, bytes(response_buffer), ollama_tokens)
                _log_api_call(
                    key_name=key_name, key_suffix=_api_key[-4:],
                    model=ollama_model,
                    prompt_tokens=int(ollama_usage.get("prompt_tokens") or 0),
                    completion_tokens=int(ollama_usage.get("completion_tokens") or 0),
                    total_tokens=ollama_tokens,
                    tier=key_name, status_code=resp.status, error=None,
                    duration_ms=int((time.time() - t0) * 1000),
                    cost_usd=_oc_cost, cost_source=_oc_cost_src,
                    session_id=getattr(self, "_session_id", None),
                    task_type=getattr(self, "_task_type", None),
                    cached_tokens=_extract_cache_read_tokens(ollama_usage),
                )
                if not body_json.get("stream"):
                    client_body = _attach_response_cost(
                        bytes(response_buffer), _oc_cost, _oc_cost_src,
                    )
                    self.send_response(response_status)
                    self._response_started = True
                    for h, v in response_headers:
                        self.send_header(h, v)
                    self.send_header("X-Provider", key_name)
                    self.send_header("Content-Length", str(len(client_body)))
                    self.end_headers()
                    self.wfile.write(client_body)
                    self.wfile.flush()
                elif stream_terminal is not None:
                    # At this point usage was parsed and the corresponding
                    # ledger row was recorded above. Decorate that *existing*
                    # terminal frame, then preserve the upstream suffix.
                    terminal = _attach_response_cost(
                        stream_terminal, _oc_cost, _oc_cost_src, stream=True)
                    self.wfile.write(terminal)
                    self.wfile.write(stream_after_terminal)
                    self.wfile.flush()
                # Log key decision so dashboard shows the switch to ollama_cloud
                _log_key_decision(
                    chosen_key=key_name,
                    reason=reason or ("peak_hour_ollama_primary" if _is_peak_hour() else "zai_both_keys_exhausted_ollama_fallback"),
                )
                return True

        except urllib.error.HTTPError as he:
            if he.code == 429:
                _mark_key_exhausted(key_name)
            elif he.code == 403:
                # G1: quota-exhaustion on the largest plan surfaces as
                # 403 "requires a subscription" (not 429). Read the body to
                # distinguish a real paywall from an auth/ACL problem, then
                # arm the persisted until-Monday flag so quota_pressure sends
                # the price to +inf (routing avoids Ollama on PRICE, not just
                # health) and the health tracker skips it too.
                try:
                    body403 = he.read(4096).decode(errors="ignore").lower()
                except Exception:
                    body403 = ""
                if "subscription" in body403 or "upgrade" in body403:
                    _mark_key_exhausted(key_name)
                    _arm_ollama_paywall_flag(key_name)
                    print(f"[ollama] 403 paywall — armed paywall flag for {key_name} "
                          f"(price → +inf until Monday reset)", flush=True)
            return False
        except Exception:
            return False

    # ── z.ai key dispatch (Phase 3 flat router) ───────────────────────────
    # Extracted from the old inline retry loop in _proxy(). This method
    # proxies a single request to the z.ai upstream using a specific key.
    # It handles: path stripping, auth, response buffering, empty/error
    # detection, reasoning-content injection, and key health marking.
    # Returns True on success (response sent to client), False on failure.

    def _try_zai_key(self, key_name: str, body: bytes, model: str | None,
                     response_buffer: bytearray, t0: float) -> bool:
        """Proxy a single request to z.ai upstream using the named key.

        Args:
            key_name: "ours" or "friend"
            body: request body bytes
            model: model name (for logging, may be rewritten by tier routing)
            response_buffer: bytearray to extend with response bytes
            t0: request start time

        Returns True on success (response already sent to client),
        False on failure (caller should try next candidate).
        """
        key = KEYS.get(key_name)
        if not key:
            return False
        try:
            path = self.path
            if path.startswith("/v1/"):
                path = path[3:]
            if not path.endswith("/chat/completions"):
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"only /chat/completions is proxied"}')
                return True  # response sent (404), not a failure to retry
            url = UPSTREAM + path
            hdrs = {k: v for k, v in self.headers.items()
                    if k.lower() not in ("host", "authorization", "connection", "content-length")}
            hdrs["Authorization"] = f"Bearer {key}"
            hdrs["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=body, method=self.command, headers=hdrs)
            with urllib.request.urlopen(req, timeout=_upstream_timeout()) as resp:
                full_body = resp.read()

                # Check for empty or error response
                resp_text = full_body.decode('utf-8', errors='ignore').strip()
                is_empty = (not resp_text or resp_text == "data: [DONE]")

                is_error_response = False
                is_truncated = False
                if not is_empty:
                    try:
                        resp_json = json.loads(resp_text)
                        if "error" in resp_json and "choices" not in resp_json:
                            is_error_response = True
                        else:
                            choices = resp_json.get("choices", [])
                            if choices:
                                msg_obj = choices[0].get("message", {})
                                content = msg_obj.get("content", "")
                                finish_reason = choices[0].get("finish_reason", "")
                                if finish_reason == "length":
                                    is_truncated = True
                                if not content or not content.strip():
                                    # FIX-1 (2026-09-02): z.ai names the field
                                    # "reasoning_content"; ollama + neuralwatt
                                    # name it "reasoning". Accept either so
                                    # ollama-routed glm responses with
                                    # content="" are not treated as empty.
                                    reasoning = (msg_obj.get("reasoning_content")
                                                 or msg_obj.get("reasoning") or "")
                                    if isinstance(reasoning, str) and reasoning.strip():
                                        msg_obj["content"] = reasoning
                                        full_body = json.dumps(resp_json).encode()
                                        is_empty = False
                                    else:
                                        is_empty = True
                    except Exception:
                        pass

                if is_error_response:
                    # Transient error — don't mark key exhausted, just failover
                    return False

                if is_empty:
                    # Key produced nothing — don't mark key exhausted, just failover
                    return False

                # Garbage-output check (pass-through, fail-open): content-
                # quality strike for market-based backoff + ledger visibility.
                # Runs BEFORE delivery; delivery proceeds regardless.
                # (usage/completion tokens are parsed inside the detector.)
                _garbage_check(key_name, model, bytes(full_body),
                               request_body=body,
                               duration_ms=int((time.time() - t0) * 1000))

                # Non-empty response — send to client
                _mark_key_healthy(key_name)
                try:
                    self.send_response(resp.status)
                    self._response_started = True  # response bytes committed — no retry
                    for h, v in resp.headers.items():
                        # content-length MUST NOT be copied: FIX-1 may have
                        # rewritten full_body (reasoning injected into content),
                        # which changes its length. A stale upstream length
                        # truncates the JSON the client sees (invalid body) and
                        # leaves bytes in the socket to corrupt the next
                        # keep-alive response. Same pattern as the ollama
                        # FIX-1b path above.
                        if h.lower() not in ("transfer-encoding", "connection",
                                             "content-length"):
                            self.send_header(h, v)
                    self.send_header("X-Provider", f"zai:{key_name}")
                    if is_truncated:
                        self.send_header("X-Response-Truncated", "true")
                    self.send_header("Content-Length", str(len(full_body)))
                    self.end_headers()
                    response_buffer.extend(full_body)
                    self.wfile.write(full_body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # Client vanished — upstream succeeded, key stays healthy
                    pass
                # Success — reset rate limit predictor
                if _rate_limit_predictor is not None:
                    _rate_limit_predictor.record_success()
                return True

        except urllib.error.HTTPError as e:
            if e.code == 429:
                _mark_key_exhausted(key_name)
            elif e.code in (401, 403):
                _body_403 = b""
                try:
                    _body_403 = e.read()
                except Exception:
                    pass
                _body_403_lower = _body_403.decode(errors="ignore").lower()
                if any(_kw in _body_403_lower for _kw in
                       ("quota", "exhaust", "limit", "rate", "exceed",
                        "insufficient", "weekly", "session")):
                    _mark_key_exhausted(key_name)
                else:
                    _mark_key_dead(key_name)
            elif e.code in (500, 502, 503, 504):
                _mark_key_server_error(key_name, detail=f"HTTP {e.code}")
            return False

        except Exception as e:
            # t_ec4ad19d: this used to be a bare silent swallow — the lane
            # latched as a `server` failure with no journal line and no anomaly
            # detail, so a failing `ours` left ZERO trace (journalctl -u
            # zai-proxy | grep ours returned 0 lines over hours of failure).
            # Name the cause; _mark_key_server_error keeps its flat-30s
            # semantics (only the attribution changed).
            print(f"[zai] {key_name} dispatch failed: "
                  f"{type(e).__name__}: {e}", flush=True)
            _mark_key_server_error(key_name, detail=f"{type(e).__name__}: {e}")
            return False

    # ── Ollama Cloud multi-key dispatcher (2026-08-23) ─────────────────────
    # Tries each registered Ollama Cloud key in order. Key #1 (existing) is
    # tried first; if it's paywalled/unhealthy, key #2 (new subscription)
    # picks up. Each key has its own Kalman filter, quota tracker, and
    # paywall flag — the market picks whichever has more quota remaining.

    def _try_ollama_cloud_any(self, body: bytes, model: str | None,
                               response_buffer: bytearray, t0: float,
                               reason: str | None = None) -> bool:
        """Try all registered Ollama Cloud keys until one succeeds.

        Iterates over (key_name, api_key) pairs in _ollama_cloud_key_order()
        — pool-weighted (most remaining quota first) since 2026-09-02 (plan
        B1). The previous static [oc, oc2, oc3-LAST] order drained oc at
        2.3× its weekly pool (1,143M tokens/7d vs ~500M/wk nominal) while
        oc2 sat nearly idle — a root cause of the ollama-burst flapping
        that spilled metered traffic into routstrd. Remaining-pool ordering
        equalizes burn across subscriptions (~800M tokens/wk of paid-but-
        unused combined capacity recovered) without touching the per-key
        scarcity guards (.key_disabled_* flags, per-key
        disable) — those still apply inside _try_ollama_cloud per attempt.
        (The third key in that historical order was removed 2026-10-04 —
        unfunded 403 plan — so the ordering now spans oc/oc2/oc4; the algorithm
        is unchanged.)
        Returns True on the first success, False if all keys fail.
        """
        for _kn, _kk in _ollama_cloud_key_order():
            if not _kk:
                continue
            if self._try_ollama_cloud(body, model, response_buffer, t0,
                                      reason=reason, key_name=_kn, api_key=_kk):
                return True
        return False

    def _try_opencode_go(self, body: bytes, model: str | None,
                         response_buffer: bytearray, t0: float,
                         reason: str | None = None) -> bool:
        """Forward request to OpenCode Go API (flat-rate $10/mo subscription).

        OpenCode Go serves native glm-5.3 (as does ollama_cloud since
        2026-08-29), has prompt caching, and 29 models including kimi-k3,
        deepseek-v4.
        No 403 paywall behavior observed — no Monday-reset flag needed.

        Returns True on success (response already sent),
        False on failure (caller should try next provider).
        """
        if not OPENCODE_GO_KEY:
            return False
        if not _is_key_healthy("opencode_go"):
            return False

        # OpenCode Go uses bare model IDs (glm-5.2, glm-5.3, kimi-k3, etc.)
        og_model = model or "glm-5.2"
        # MODEL-TRANSLATION: Translate prefixed model names to bare IDs that
        # opencode.ai expects. The early-exit path at line ~4939 passes the raw
        # model name (e.g. "deepseek/deepseek-v4-flash") but opencode.ai only
        # accepts the bare form ("deepseek-v4-flash"). Without this translation,
        # opencode.ai rejects the request and it falls through to NeuralWatt
        # ($1.43/M) instead of opencode_go ($0 marginal). The flat router's
        # _resolve_model_for_provider() already does this correctly, but the
        # early-exit path bypasses it. See design doc §9.
        _oc_model_map = _PROVIDER_MODEL_NAMES.get("opencode_go", {})
        og_model = _oc_model_map.get(og_model, og_model)
        # glm-5.3 stays as glm-5.3 — OpenCode Go serves it natively.

        try:
            body_json = json.loads(body) if body else {}
            body_json["model"] = og_model
            fwd_body = json.dumps(body_json).encode()

            url = OPENCODE_GO_BASE + "/chat/completions"
            hdrs = {
                "Authorization": f"Bearer {OPENCODE_GO_KEY}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            }

            req = urllib.request.Request(url, data=fwd_body, method="POST", headers=hdrs)
            with urllib.request.urlopen(req, timeout=_upstream_timeout()) as resp:
                self.send_response(resp.status)
                self._response_started = True  # response bytes committed — no retry
                for h, v in resp.headers.items():
                    if h.lower() not in ("transfer-encoding", "connection"):
                        self.send_header(h, v)
                self.send_header("X-Provider", "opencode_go")
                self.end_headers()
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    response_buffer.extend(chunk)
                    self.wfile.write(chunk)
                    self.wfile.flush()

                og_usage = _parse_usage(bytes(response_buffer))
                og_tokens = int(og_usage.get("total_tokens") or 0)
                _record_spend("opencode_go", og_model, og_tokens)
                self._spend_recorded = True
                _mark_key_healthy("opencode_go")
                # t_5f82cd0f: a live 200 proves the lane recovered — clear the
                # persisted bench flag so /quota reports headroom again at once.
                _opencode_go_clear_persisted_bench()

                # Parse allowance_remaining_usd from Go response body for
                # per-model pressure routing. The field is nested under
                # cost.allowance_remaining_usd in the JSON response.
                try:
                    _og_resp = json.loads(bytes(response_buffer))
                    _og_allow = _og_resp.get("cost", {}).get("allowance_remaining_usd")
                    if _og_allow is not None:
                        _og_allowance_val = float(_og_allow)
                        _opencode_go_allowance["remaining_usd"] = _og_allowance_val
                        _opencode_go_allowance["ts"] = time.time()
                        # B3 (provider-clock-alignment): append (ts, value) to the
                        # allowance log for later cycle-anchor inference. Bounded to
                        # ~1000 lines; rotation keeps the file ~30KB worst case.
                        try:
                            _allow_log_path = Path.home() / ".hermes" / "bot" / "opencode_allowance_log.jsonl"
                            _allow_log_path.parent.mkdir(parents=True, exist_ok=True)
                            _allow_line = json.dumps({"ts": _opencode_go_allowance["ts"], "remaining_usd": _og_allowance_val}) + "\n"
                            with open(_allow_log_path, "a") as _alf:
                                _alf.write(_allow_line)
                                # Rotate if file grew beyond ~30KB (≈1000 lines)
                                _alf.flush()
                            if _allow_log_path.stat().st_size > 30_000:
                                lines = _allow_log_path.read_text().splitlines()
                                _allow_log_path.write_text("\n".join(lines[-500:]) + "\n")
                        except Exception:
                            pass
                except Exception:
                    pass
                if _LIVE_ROUTER is not None:
                    try:
                        _LIVE_ROUTER.record_request(provider="opencode_go", tokens=og_tokens)
                    except Exception:
                        pass
                # Flat-rate subscription → marginal $0 cost (like ollama_cloud included)
                _og_cost, _og_cost_src = _extract_cost(
                    "opencode_go", bytes(response_buffer), og_tokens)
                _log_api_call(
                    key_name="opencode_go", key_suffix=OPENCODE_GO_KEY[-4:],
                    model=og_model,
                    prompt_tokens=int(og_usage.get("prompt_tokens") or 0),
                    completion_tokens=int(og_usage.get("completion_tokens") or 0),
                    total_tokens=og_tokens,
                    tier="opencode_go", status_code=resp.status, error=None,
                    duration_ms=int((time.time() - t0) * 1000),
                    cost_usd=_og_cost, cost_source=_og_cost_src,
                    session_id=getattr(self, "_session_id", None),
                    task_type=getattr(self, "_task_type", None),
                    cached_tokens=_extract_cache_read_tokens(og_usage),
                )
                _log_key_decision(
                    chosen_key="opencode_go",
                    reason=reason or "opencode_go_flat_rate_primary",
                )
                return True

        except urllib.error.HTTPError as he:
            # Read the error body once — needed for RegionError detection
            # (model-scoped 403) and 429 reset-time parsing.
            _og_err_body = b""
            try:
                _og_err_body = he.read() or b""
            except Exception:
                pass
            try:
                _og_err_text = _og_err_body.decode("utf-8", "replace")
            except Exception:
                _og_err_text = ""
            if he.code == 429:
                # Quota cap — mark exhausted, but use the upstream
                # "Resets in N days/hours" hint for the backoff when present
                # instead of the exponential default.
                _og_reset_s = _parse_opencode_reset_seconds(_og_err_text)
                _mark_key_failure("opencode_go", "exhausted",
                                  retry_after_seconds=_og_reset_s)
                # t_5f82cd0f: persist the upstream-declared window so /quota
                # stays truthful across proxy restarts (the in-memory breaker
                # dies with the process; the lane-wiring-audit probes upstream
                # directly and would re-fire QUOTA_MODEL_DRIFT otherwise).
                _opencode_go_persist_bench(_og_reset_s)
            elif he.code in (401, 403):
                # Model-scoped 403 (RegionError): the MODEL is unavailable in
                # the key's region, but the KEY is fine — glm-5.3, kimi-k3
                # and everything else still route here. Do NOT poison the
                # key. (Incident 2026-08-25: RegionError marked the key
                # exhausted → glm-5.3 dead/exhausted cycled for 72h.)
                if he.code == 403 and "regionerror" in _og_err_text.lower():
                    print(f"[opencode_go] 403 RegionError (model-scoped) "
                          f"model={og_model} — key kept healthy, skipping "
                          f"this model on this provider", flush=True)
                    try:
                        _log_anomaly("INFO", "model_scoped_skip",
                                     "opencode_go 403 RegionError — model skipped, key kept",
                                     f"model={og_model}; body={_og_err_text[:200]}",
                                     key_name="opencode_go")
                    except Exception:
                        pass
                    return False
                # Don't immediately mark "dead" on first 401 — the key may be
                # valid but the endpoint returned a transient auth error.
                # Use "exhausted" backoff (shorter) instead of "dead" (1h).
                # After _KEY_DEAD_THRESHOLD consecutive 401s, _mark_key_failure
                # will escalate to KEY_DEAD via the threshold logic.
                _og_failures = _zai_key_health.get("opencode_go", {}).get("consecutive_failures", 0)
                if OPENCODE_GO_KEY and _og_failures < _KEY_DEAD_THRESHOLD:
                    _mark_key_failure("opencode_go", "exhausted")
                else:
                    _mark_key_failure("opencode_go", "dead")
            return False
        except Exception:
            return False

    def _pressure_enforce(self, decision, body: bytes, t0: float) -> bool:
        """S2c (t_b82e5665): apply an enforce-mode pressure decision.

        Acts ONLY when the tracker runs mode=enforce AND the decision is
        an Ollama downgrade (reason bg_downgraded_ollama[_extra] — the
        AMBER/RED background-glm-5.3 rows of the decision matrix): serve
        glm-5.2 via ollama_cloud (flat-rate, protects the friend key).
        Interactive, friend-path and last-resort decisions return False
        untouched; a failed Ollama attempt also returns False so the
        normal cascade serves the request (bg_last_resort semantics —
        enforcement can redirect pressure traffic, never block it).
        Never raises.
        """
        try:
            if (decision is None
                    or _pressure_tracker is None
                    or not _pressure_tracker.enabled()
                    or _pressure_tracker.mode() != "enforce"):
                return False
            if decision.reason not in ("bg_downgraded_ollama",
                                       "bg_downgraded_ollama_extra"):
                return False
            served_model = decision.would_serve_model or "glm-5.2"
            response_buffer = bytearray()
            served = self._try_ollama_cloud_any(
                body, served_model, response_buffer, t0,
                reason=f"pressure_enforce_{decision.state.lower()}")
            if served:
                return True
            print(f"[pressure] enforce: ollama_cloud unavailable — "
                  f"falling back to normal cascade ({decision.reason})",
                  flush=True)
            return False
        except Exception as e:
            print(f"[pressure] enforce error ({type(e).__name__}: {e}) — "
                  f"normal cascade", flush=True)
            return False

    def _try_telnyx(self, body: bytes, model: str | None,
                     response_buffer: bytearray, t0: float) -> bool:
        """Forward request to Telnyx as failover for Kimi models.

        Uses the demo endpoint (https://telnyx.com/api/inference) which
        requires no API key — only browser-like Origin/Referer headers.
        Rate-limited to 10 req/min per IP. Returns SSE stream.

        If a production API key (TELNYX_KEY) is available, uses the
        production endpoint instead (no rate limit).

        Returns True on success (response already sent),
        False on failure (caller should send 503).
        """
        # Skip if Telnyx was recently rate-limited (circuit breaker)
        if not _is_key_healthy("telnyx"):
            return False

        # Map model name to Telnyx model ID
        telnyx_model = _PROVIDER_MODEL_NAMES.get("telnyx", {}).get(
            model or "", model or "")
        if not telnyx_model:
            return False

        try:
            body_json = json.loads(body) if body else {}
            body_json["model"] = telnyx_model
            fwd_body = json.dumps(body_json).encode()

            # Use production API if key available, else demo endpoint
            if TELNYX_KEY:
                url = TELNYX_BASE + "/chat/completions"
                hdrs = {
                    "Authorization": f"Bearer {TELNYX_KEY}",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0",
                }
            else:
                url = TELNYX_DEMO_URL
                hdrs = {
                    "Content-Type": "application/json",
                    "Origin": "https://telnyx.com",
                    "Referer": "https://telnyx.com/products/inference",
                    "User-Agent": "Mozilla/5.0",
                }

            req = urllib.request.Request(url, data=fwd_body, method="POST", headers=hdrs)
            with urllib.request.urlopen(req, timeout=_upstream_timeout()) as resp:
                self.send_response(resp.status)
                self._response_started = True  # response bytes committed — no retry
                for h, v in resp.headers.items():
                    if h.lower() not in ("transfer-encoding", "connection"):
                        self.send_header(h, v)
                self.send_header("X-Provider", "telnyx")
                self.end_headers()
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    response_buffer.extend(chunk)
                    self.wfile.write(chunk)
                    self.wfile.flush()

                # Parse usage for spend tracking
                telnyx_usage = _parse_usage(bytes(response_buffer))
                telnyx_tokens = int(telnyx_usage.get("total_tokens") or 0)
                telnyx_cost, telnyx_cost_src = _extract_cost(
                    "telnyx", bytes(response_buffer), telnyx_tokens)
                _record_spend("telnyx", telnyx_model, telnyx_tokens,
                              actual_cost=telnyx_cost)
                self._spend_recorded = True
                _mark_key_healthy("telnyx")
                if _LIVE_ROUTER is not None:
                    try:
                        _LIVE_ROUTER.record_request(provider="telnyx", tokens=telnyx_tokens)
                    except Exception:
                        pass
                # Capture cached_tokens for the rolling cache-hit ratio
                # (used by _get_provider_cost to rank Telnyx fairly).
                _telnyx_ptd = telnyx_usage.get("prompt_tokens_details") or {}
                _telnyx_cached = int(_telnyx_ptd.get("cached_tokens") or 0) if isinstance(_telnyx_ptd, dict) else 0
                _log_api_call(
                    key_name="telnyx",
                    key_suffix=TELNYX_KEY[-4:] if TELNYX_KEY else "demo",
                    model=telnyx_model,
                    prompt_tokens=int(telnyx_usage.get("prompt_tokens") or 0),
                    completion_tokens=int(telnyx_usage.get("completion_tokens") or 0),
                    total_tokens=telnyx_tokens,
                    tier="telnyx", status_code=resp.status, error=None,
                    duration_ms=int((time.time() - t0) * 1000),
                    cost_usd=telnyx_cost, cost_source=telnyx_cost_src,
                    cache_hit=_telnyx_cached,
                    session_id=getattr(self, "_session_id", None),
                    task_type=getattr(self, "_task_type", None),
                    cached_tokens=_telnyx_cached,
                )
                _log_key_decision(
                    chosen_key="telnyx",
                    reason="telnyx_direct" if model in _TELNYX_DIRECT_MODELS else "ollama_cloud_failed_telnyx_fallback",
                )
                return True

        except urllib.error.HTTPError as he:
            if he.code == 429:
                # Rate limited — mark telnyx as temporarily unhealthy
                _mark_key_failure("telnyx", error_type="exhausted")
            elif he.code == 402:
                # Out of credits — mark unfunded for 1 hour
                _mark_unfunded("telnyx")
            return False
        except Exception:
            return False

    # ── openai_codex — ChatGPT-subscription Codex lane (2026-10-02)
    # Skeleton + registry: t_c6be1643. Responses client + OAuth holder:
    # t_983e7570 (this change).
    #
    # INTERNAL-ONLY (flat_router.DOXED_PROVIDERS): never served to
    # caller_class="sold". Reselling ChatGPT-subscription quota violates the
    # OpenAI ToS and risks an account ban — the same class of exposure as the
    # z.ai tier wall.
    #
    # WHY THIS METHOD EXISTS (and why the dispatch arm must exist with it):
    # flat_router._make_dispatch_fn has a dedicated openai_codex arm that calls
    # it. The arm is the difference between "chosen on price and dispatched" and
    # "chosen on price and silently dropped"; an arm pointing at a missing
    # attribute would raise AttributeError inside the walk instead of failing
    # over cleanly. The client lives in ``codex_lane`` (a module, not an
    # arm-local converter) because the same chat ⇄ Responses translation serves
    # a future inbound /v1/responses edge.
    #
    # It still fails CLOSED whenever it cannot authenticate — with no
    # openai-codex credential in ~/.hermes/auth.json (providers: [] on this box
    # as of the T1 recon) or a terminal refresh failure, it logs and returns
    # False without sending a byte. Returning False lets the candidate walk move
    # to the next lane exactly as an upstream failure would; it never fabricates
    # a success and it never sends a request it cannot authenticate.
    def _try_external_codex(self, body: bytes, model: str | None,
                            response_buffer: bytearray, t0: float) -> bool:
        """ChatGPT-subscription Codex (Responses API) lane — INTERNAL ONLY.

        INTERNAL-ONLY (flat_router.DOXED_PROVIDERS): never served to
        caller_class="sold". Reselling ChatGPT-subscription quota violates the
        OpenAI ToS and risks an account ban — the same class of exposure as the
        z.ai tier wall.

        THE TRANSLATION BOUNDARY. The market speaks chat.completions; the Codex
        backend speaks ONLY the Responses API
        (``POST {base}/responses``). Everything between the two lives in
        ``codex_lane`` so the same converter can later serve an inbound
        ``/v1/responses`` edge without a second implementation:

          * request:  messages -> ``input``, system -> ``instructions``,
                      ``store=false``, tools guard (omit when empty) + strict
                      schema sanitising, ``max_output_tokens`` NOT sent;
          * response: ``output_text`` -> ``choices[0].message.content``,
                      ``function_call`` -> ``tool_calls``,
                      ``input_tokens``/``output_tokens`` -> chat ``usage``;
          * stream:   ``response.output_text.delta`` -> chat chunk deltas, the
                      TERMINAL event carries ``usage`` (the proxy's cost
                      extraction reads it back out of the buffered SSE).

        CREDENTIALS FIRST, AND ONCE. The single-flight holder refreshes at most
        one token per account across all processes (see codex_lane's docstring
        for why a second holder would revoke the token family). No token -> no
        request: this method NEVER emits an unauthenticated call and never
        fabricates a success. It returns False so the candidate walk moves to
        the next lane exactly as an upstream failure would.

        Header casing: urllib capitalises header names (``originator`` ->
        ``Originator``). HTTP header names are case-insensitive (RFC 7230 §3.2),
        which is how the rest of this handler already talks to its providers;
        T4's live proof is the place that would falsify a case-sensitive
        Cloudflare whitelist, and the remedy would be an http.client sender.
        """
        try:
            import codex_lane as _cl
        except Exception as _imp_exc:
            print(f"[flat-router] openai_codex: codex_lane unavailable "
                  f"({type(_imp_exc).__name__}: {_imp_exc}) — failing over",
                  flush=True)
            return False

        # ── 1. credential (single-flight) ────────────────────────────────────
        holder = _cl.default_holder()
        try:
            access_token, account_id = holder.get_token()
        except _cl.CodexAuthUnavailable as _auth_exc:
            print(f"[flat-router] openai_codex: no usable OAuth credential "
                  f"[{_auth_exc.code}"
                  f"{', relogin required' if _auth_exc.relogin_required else ''}"
                  f"]: {_auth_exc} — failing over", flush=True)
            return False
        except Exception as _auth_exc:  # never let a holder bug eat the request
            print(f"[flat-router] openai_codex: credential error "
                  f"{type(_auth_exc).__name__}: {_auth_exc} — failing over",
                  flush=True)
            return False

        # ── 2. translate chat.completions -> Responses ───────────────────────
        try:
            body_json = json.loads(body) if body else {}
        except Exception:
            return False
        if not isinstance(body_json, dict):
            return False

        canonical_model = model or ""
        native_model = _PROVIDER_MODEL_NAMES.get("openai_codex", {}).get(
            canonical_model, canonical_model)
        if not native_model:
            print("[flat-router] openai_codex: no model resolved — failing over",
                  flush=True)
            return False
        # The Codex Responses backend is STREAMING-ONLY (a non-stream request
        # returns 400 "Stream must be set to true"), so ALWAYS stream upstream
        # and, for a non-stream client, aggregate before replying.
        _client_stream = bool(body_json.get("stream"))
        try:
            payload = _cl.chat_request_to_responses(
                body_json, native_model, stream=True)
        except _cl.CodexRequestError as _tr_exc:
            print(f"[flat-router] openai_codex: request not representable on "
                  f"the Responses API ({_tr_exc}) — failing over", flush=True)
            return False

        url = _cl.CODEX_BASE_URL + "/responses"
        hdrs = _cl.codex_headers(
            access_token, account_id,
            session_id=getattr(self, "_session_id", None),
            client_request_id=payload.get("prompt_cache_key"),
        )
        client_model = canonical_model or native_model
        print(f"[flat-router] trying openai_codex model={native_model} "
              f"stream={_client_stream}", flush=True)

        # ── 3. send + translate back to chat.completions ─────────────────────
        try:
            req = urllib.request.Request(
                url, data=json.dumps(payload).encode(), method="POST",
                headers=hdrs)
            with urllib.request.urlopen(req, timeout=_upstream_timeout()) as resp:
                if _client_stream:
                    _translator = _cl.CodexStreamTranslator(model=client_model)
                    self.send_response(200)
                    self._response_started = True
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Failover-Provider", "openai_codex")
                    self.end_headers()
                    try:
                        while True:
                            _line = resp.readline()
                            if not _line:
                                break
                            for _out in _translator.feed_bytes(_line):
                                response_buffer.extend(_out)
                                self.wfile.write(_out)
                                self.wfile.flush()
                            if _translator.terminal:
                                break
                    except _cl.CodexRequestError as _st_exc:
                        # Mid-stream failure: the response is already committed,
                        # so there is no retry path — surface it as the terminal
                        # frame and let the client see a truncated stream.
                        print(f"[flat-router] openai_codex stream error after "
                              f"commit: {_st_exc}", flush=True)
                    for _out in _translator.finalize():
                        response_buffer.extend(_out)
                        self.wfile.write(_out)
                        self.wfile.flush()
                    _up_status = 200
                else:
                    # Non-stream client, but the backend streamed. Fold the SSE
                    # into the terminal Responses object, then translate. D-138:
                    # buffer BEFORE committing so an empty completion retries on
                    # the next candidate instead of surfacing an empty turn.
                    _raw = resp.read()
                    try:
                        _upstream_obj = _cl.collect_responses_from_sse(_raw)
                    except _cl.CodexRequestError as _agg_exc:
                        print(f"[flat-router] openai_codex stream produced no "
                              f"completable output ({_agg_exc}) — failing over",
                              flush=True)
                        return False
                    try:
                        _completion = _cl.responses_to_chat_completion(
                            _upstream_obj, client_model)
                    except _cl.CodexRequestError as _empty_exc:
                        self._empty_completion = True
                        print(f"[flat-router] openai_codex {_empty_exc} — "
                              "retrying next candidate", flush=True)
                        return False
                    _out = json.dumps(_completion).encode()
                    response_buffer.extend(_out)
                    self.send_response(200)
                    self._response_started = True
                    self.send_header("Content-Type", "application/json")
                    self.send_header("X-Failover-Provider", "openai_codex")
                    self.end_headers()
                    self.wfile.write(_out)
                    self.wfile.flush()
                    _up_status = 200
        except urllib.error.HTTPError as he:
            if he.code == 401 and not getattr(self, "_codex_auth_retried", False):
                # A token can be invalidated server-side (401 token_invalidated)
                # while its JWT exp is still in the future, so get_token()'s fast
                # path keeps handing back a dead token. Force ONE refresh and
                # retry the whole arm before declaring the lane dead.
                self._codex_auth_retried = True
                try:
                    holder.force_refresh()
                    print("[flat-router] openai_codex 401 — forced token refresh, "
                          "retrying once", flush=True)
                    return self._try_external_codex(body, model, buffer, t0)
                except Exception as _rf_exc:                   # noqa: BLE001
                    print(f"[flat-router] openai_codex forced refresh failed: "
                          f"{type(_rf_exc).__name__}: {_rf_exc}", flush=True)
            if he.code == 401:
                # A genuine auth rejection — the refresh itself was refused
                # (revoked / wrong account).
                print("[flat-router] openai_codex returned 401 — marking DEAD "
                      "(1h backoff); check the OAuth login", flush=True)
                _mark_key_failure("openai_codex", "dead")
            elif he.code == 403:
                # 403 is ambiguous on this endpoint: a revoked token AND a
                # Cloudflare originator/IP challenge both land here. Do NOT mark
                # the lane dead on the strength of it.
                print("[flat-router] openai_codex returned 403 — if the body "
                      "says cf-mitigated the request was challenged by "
                      "Cloudflare (originator header / egress IP), not a bad "
                      "token", flush=True)
                _mark_key_failure("openai_codex", "server")
            elif he.code == 429:
                print("[flat-router] openai_codex returned 429 — marking "
                      "exhausted", flush=True)
                _mark_key_exhausted("openai_codex")
            else:
                print(f"[flat-router] openai_codex returned HTTP {he.code} "
                      f"({he.reason})", flush=True)
            return False
        except Exception as e:
            print(f"[flat-router] openai_codex exception: "
                  f"{type(e).__name__}: {e}", flush=True)
            if not getattr(self, "_response_started", False):
                try:
                    _record_delivery("openai_codex", False)
                    _mark_key_failure("openai_codex", "server")
                except Exception:
                    pass
            return False

        # ── 4. telemetry + cost (shared by both paths) ───────────────────────
        try:
            _mark_funded("openai_codex")
            _mark_key_healthy("openai_codex")
        except Exception:
            pass
        try:
            _usage = _parse_usage(bytes(response_buffer))
            _toks = int(_usage.get("total_tokens") or 0)
            _p_toks = int(_usage.get("prompt_tokens") or 0)
            _c_toks = int(_usage.get("completion_tokens") or 0)
            _cost, _cost_src = _extract_cost(
                "openai_codex", bytes(response_buffer), _toks)
            _record_spend("openai_codex", native_model, _toks,
                          actual_cost=_cost,
                          prompt_tokens=_p_toks, completion_tokens=_c_toks)
            _garbage_check("openai_codex", canonical_model,
                           bytes(response_buffer),
                           request_body=body,
                           prompt_tokens=_p_toks, completion_tokens=_c_toks,
                           duration_ms=int((time.time() - t0) * 1000))
            if _LIVE_ROUTER is not None:
                try:
                    _LIVE_ROUTER.record_request(
                        provider="openai_codex", tokens=_toks)
                except Exception:
                    pass
            self._spend_recorded = True
            _log_model = client_model
            try:
                from flat_router import canonicalize_model as _canon
                _log_model = _canon(client_model) or client_model
            except Exception:
                pass
            _log_api_call(
                key_name="openai_codex", key_suffix=None,
                model=_log_model,
                prompt_tokens=_p_toks, completion_tokens=_c_toks,
                total_tokens=_toks,
                tier="flat_router", status_code=_up_status, error=None,
                duration_ms=int((time.time() - t0) * 1000),
                cost_usd=_cost, cost_source=_cost_src,
                session_id=getattr(self, "_session_id", None),
                task_type=getattr(self, "_task_type", None),
                cached_tokens=_extract_cache_read_tokens(_usage),
            )
        except Exception as _bk_exc:
            print(f"[flat-router] openai_codex bookkeeping error: "
                  f"{type(_bk_exc).__name__}: {_bk_exc}", flush=True)
        return True

    def _try_external_single(self, provider_name: str, body: bytes,
                              model: str | None,
                              response_buffer: bytearray, t0: float) -> bool:
        """Try a SINGLE external provider. Returns True on success (response
        sent), False on failure (caller tries next candidate).

        Unlike _try_external_failover which iterates ALL external providers,
        this method contacts exactly ONE provider. Used by the flat router's
        _dispatch_external so candidate ordering is respected.

        On 401/403: marks the key as dead (1h backoff) — the key is likely
        revoked. On 402: marks unfunded. Other errors: just return False.
        """
        prov = EXTERNAL_PROVIDERS.get(provider_name)
        if not prov or not prov.get("key"):
            return False

        # Determine the model name for this provider
        ext_model = model or "glm-5.2"
        actual_model = _PROVIDER_MODEL_NAMES.get(provider_name, {}).get(ext_model, ext_model)

        try:
            body_json = json.loads(body) if body else {}
            body_json["model"] = actual_model
            # Flex service tier (2026-10-12): async/retryable traffic on a
            # flex-capable lane opts into the provider's cheaper best-effort
            # tier. Fail-open (standard retry) is handled around the dial below.
            _flex_applied = _apply_flex(
                body_json, provider_name, getattr(self, "_caller_class", "internal"))
            # OpenRouter upstream pin (config-as-code, kill-switchable): send
            # provider.order so a cache-eligible model is held on a cache-capable
            # upstream instead of OR rotating per request and forfeiting the
            # prefix cache. No-op for other providers / for an explicit client
            # `provider` / when the kill switch is up.
            if _apply_or_provider_pin(provider_name, body_json, actual_model):
                print(f"[flat-router] {provider_name} upstream pin -> "
                      f"{body_json['provider']['order']} "
                      f"(allow_fallbacks={body_json['provider']['allow_fallbacks']})",
                      flush=True)
            if provider_name == "neuralwatt":
                for _sk in ("reasoning", "task_type", "tier_hint",
                            "X-Model-Tier", "X-Task-Type"):
                    body_json.pop(_sk, None)
            if _reasoning_echo_required(provider_name, actual_model, prov["base_url"]):
                _pad_reasoning_echo(body_json)
            fwd_body = json.dumps(body_json).encode()
            _req_stream = bool(body_json.get("stream")) if isinstance(body_json, dict) else False
            _first_token_ms = None

            url = prov["base_url"] + "/chat/completions"
            hdrs = {
                "Authorization": f"Bearer {prov['key']}",
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            }
            if provider_name == "openrouter":
                hdrs["HTTP-Referer"] = "https://hermes.local"
                hdrs["X-Title"] = "Hermes Agent"

            print(f"[flat-router] trying {provider_name} model={actual_model}", flush=True)
            req = urllib.request.Request(url, data=fwd_body, method="POST", headers=hdrs)
            # Fail-open flex (2026-10-12): a rejected flex dial retries the SAME
            # lane once at standard tier before the candidate queue advances.
            _flex_retry_done = False
            try:
                while True:
                    try:
                        resp = urllib.request.urlopen(
                            req, timeout=_upstream_timeout())
                        break
                    except urllib.error.HTTPError as _he:
                        if (not _flex_retry_done and _flex_applied
                                and _he.code in (400, 429, 503)):
                            _flex_retry_done = True
                            try:
                                _std = json.loads(fwd_body)
                                if isinstance(_std, dict):
                                    _std.pop("service_tier", None)
                                req = urllib.request.Request(
                                    url, data=json.dumps(_std).encode(),
                                    method="POST", headers=hdrs)
                            except Exception:
                                pass
                            print(f"[flat-router] {provider_name} flex rejected "
                                  f"(HTTP {_he.code}) — retrying standard",
                                  flush=True)
                            continue
                        raise
                with resp:
                    # D-138: for a NON-streaming request, buffer the full body
                    # BEFORE committing so an empty 200 (reasoning-only /
                    # max_tokens) can be retried on the next candidate instead
                    # of surfacing an empty turn. A streaming request commits
                    # immediately (TTFT) and keeps the soft-miss behaviour.
                    _pre = None
                    if not _req_stream:
                        _pre = resp.read()
                        response_buffer.extend(_pre)
                        if _is_empty_completion(bytes(_pre)):
                            self._empty_completion = True
                            self._last_empty_body = bytes(_pre)
                            # t_0b25ccf3 D4: an empty 200 is a PAID call that
                            # produced no content. Marking the lane funded +
                            # healthy here made every follow-up request re-dial
                            # the same paid lane ("empty 200 — retrying next
                            # candidate" multiplied paid calls). Record a short
                            # per-(lane, model) backoff instead so the market
                            # routes around it on the next request.
                            #
                            # Key the record on `actual_model` — the
                            # provider-native name actually sent upstream. The
                            # select_provider lookup keys on
                            # `_resolve_model_for_provider(name, model_id)`,
                            # which is the SAME translation, so the two keys
                            # agree (verified by
                            # tests/test_router_integrity_phase4.py::
                            # test_d4_empty200_key_matches_the_select_lookup).
                            try:
                                _router_state.record_empty_200(
                                    provider_name,
                                    actual_model or model or "")
                            except Exception:
                                pass
                            print(f"[flat-router] {provider_name} returned "
                                  "empty 200 — retrying next candidate "
                                  "(lane priced up)", flush=True)
                            return False
                    self.send_response(resp.status)
                    self._response_started = True  # response bytes committed — no retry
                    for h, v in resp.headers.items():
                        if h.lower() not in ("transfer-encoding", "connection"):
                            self.send_header(h, v)
                    self.send_header("X-Failover-Provider", provider_name)
                    self.end_headers()
                    if _pre is not None:
                        self.wfile.write(_pre)
                        self.wfile.flush()
                    else:
                        while True:
                            chunk = resp.read(4096)
                            if not chunk:
                                break
                            if _first_token_ms is None:
                                _first_token_ms = int((time.time() - t0) * 1000)
                            response_buffer.extend(chunk)
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    _mark_funded(provider_name)
                    _mark_key_healthy(provider_name)
                    ext_usage = _parse_usage(bytes(response_buffer))
                    ext_tokens = int(ext_usage.get("total_tokens") or 0)
                    ext_cost, ext_src = _extract_cost(
                        provider_name, bytes(response_buffer), ext_tokens)
                    _record_spend(provider_name, actual_model, ext_tokens,
                                  actual_cost=ext_cost,
                                  prompt_tokens=int(ext_usage.get("prompt_tokens") or 0),
                                  completion_tokens=int(ext_usage.get("completion_tokens") or 0))
                    # Garbage-output check on the streamed buffer (pass-through,
                    # fail-open): strike + ledger for market-based backoff.
                    _garbage_check(provider_name, model, bytes(response_buffer),
                                   request_body=body,
                                   prompt_tokens=int(ext_usage.get("prompt_tokens") or 0),
                                   completion_tokens=int(ext_usage.get("completion_tokens") or 0),
                                   duration_ms=int((time.time() - t0) * 1000))
                    if _LIVE_ROUTER is not None:
                        try:
                            _LIVE_ROUTER.record_request(provider=provider_name, tokens=ext_tokens)
                        except Exception:
                            pass
                    self._spend_recorded = True
                    _log_model = ext_model
                    try:
                        from flat_router import canonicalize_model as _canon
                        _log_model = _canon(ext_model) or ext_model
                    except Exception:
                        pass
                    _duration_ms = int((time.time() - t0) * 1000)
                    _output_tps = _observed_output_tokens_per_second(
                        ext_usage.get("completion_tokens"),
                        _first_token_ms, _duration_ms)
                    _finish_reason = _response_finish_reason(bytes(response_buffer))
                    _log_api_call(
                        key_name=provider_name, key_suffix=prov["key"][-4:],
                        model=_log_model,  # canonical — real_price_tracker queries this form
                        prompt_tokens=int(ext_usage.get("prompt_tokens") or 0),
                        completion_tokens=int(ext_usage.get("completion_tokens") or 0),
                        total_tokens=ext_tokens,
                        tier="flat_router", status_code=resp.status, error=None,
                        duration_ms=_duration_ms,
                        cost_usd=ext_cost, cost_source=ext_src,
                        session_id=getattr(self, "_session_id", None),
                        task_type=getattr(self, "_task_type", None),
                        cached_tokens=_extract_cache_read_tokens(ext_usage),
                        first_token_ms=_first_token_ms,
                        output_tokens_per_second=_output_tps,
                        finish_reason=_finish_reason,
                    )
                    return True
            except urllib.error.HTTPError as he:
                if he.code == 401 or he.code == 403:
                    print(f"[flat-router] {provider_name} returned {he.code} — marking DEAD (1h backoff)", flush=True)
                    _mark_key_failure(provider_name, "dead")
                elif he.code == 402:
                    print(f"[flat-router] {provider_name} returned 402 — marking unfunded", flush=True)
                    _mark_unfunded(provider_name)
                elif he.code == 429:
                    print(f"[flat-router] {provider_name} returned 429 — marking exhausted", flush=True)
                    _mark_key_exhausted(provider_name)
                else:
                    # t_7b67c71e: a 4xx that describes the REQUEST's content
                    # (tool-call pairing, thinking-mode replay, json-mode
                    # gating, empty/malformed messages) is the CLIENT's fault,
                    # not a lane fault. Read the body, classify, and — when
                    # request-shaped — flag it so the candidate loop neither
                    # benches this lane nor keeps cycling the remaining lanes
                    # (they would 400 the same body). Surfaced as a clean 400.
                    _e4_body = ""
                    try:
                        _e4_body = he.read(2048).decode(errors="replace")
                    except Exception:
                        _e4_body = ""
                    _kind = _classify_upstream_4xx(he.code, _e4_body)
                    if _kind == "request":
                        self._upstream_request_shaped = {
                            "code": int(he.code), "provider": provider_name,
                            "body": _e4_body,
                        }
                        print(f"[flat-router] {provider_name} returned HTTP "
                              f"{he.code} — REQUEST-shaped (client error, lane "
                              f"NOT benched): {_e4_body[:200]}", flush=True)
                    else:
                        print(f"[flat-router] {provider_name} returned HTTP {he.code}", flush=True)
                return False
        except Exception as e:
            print(f"[flat-router] {provider_name} exception: {type(e).__name__}: {e}", flush=True)
            # D-138/D-140++: a timeout/stall before the first byte is a
            # non-delivery — record it (prices the lane up and lets the
            # candidate loop continue) and arm a short server backoff so the
            # NEXT request routes around the slow lane. Never do this once
            # response bytes are committed (a mid-stream failure is terminal).
            if not getattr(self, "_response_started", False):
                try:
                    _record_delivery(provider_name, False)
                    _mark_key_failure(provider_name, "server")
                except Exception:
                    pass
            return False

    def _try_external_failover(self, body: bytes, model: str | None,
                                response_buffer: bytearray, t0: float,
                                preferred: str | None = None) -> bool:
        """Try forwarding to the cheapest funded external provider when z.ai fails.

        Dynamically selects the provider with the lowest cost that still has
        credits remaining. On 402 (out of credits), marks that provider
        unfunded for 1 hour and tries the next cheapest.

        Args:
            preferred: Optional provider name (e.g. LiveRouter's pick) to try
                FIRST, ahead of the cost-sorted order. If it is funded + keyed
                it is attempted before the rest; on failure the remaining
                candidates are tried cheapest-first as normal. Honours the
                LiveRouter pick (P3.4 Fix 1) without weakening the safe
                cost-ordered fallback.

        Returns True on success (response already sent),
        False on failure (caller should send error response).
        """

        # ── FIX: Silent model substitution bug (2026-08-25) ──────────────────
        # Previously, ANY non-glm-5.2/5.3 model was silently replaced with
        # WORKER_FALLBACK_MODEL ("deepseek/deepseek-v4-flash") and returned
        # HTTP 200 — customers got a cheaper model without knowing.
        #
        # New behavior:
        #   1. glm-5.2/glm-5.3 → MANAGER_FALLBACK_MODEL (unchanged, intended)
        #   2. Known external models (in _PROVIDER_MODEL_NAMES for any
        #      provider, or starting with known prefixes like deepseek/,
        #      qwen, minimax, mimo) → passed through verbatim. The provider
        #      will either serve it or return 404, which we propagate.
        #   3. Truly unknown models → return False immediately so the caller
        #      sends a proper 503/404 error. NEVER return 200 with a
        #      different model than what was requested.
        if model in ("glm-5.2", "glm-5.3"):
            ext_model = MANAGER_FALLBACK_MODEL
        elif model is not None and _is_known_external_model(model):
            ext_model = model  # pass through verbatim — provider handles 404
        else:
            # Unknown model — don't silently substitute. Return False so
            # the caller sends a proper error response.
            print(f"[failover] rejecting unknown model={model!r} — "
                  f"no silent substitution", flush=True)
            return False

        # Collect funded providers with their cost
        candidates = []
        for name, prov in EXTERNAL_PROVIDERS.items():
            if not prov.get("key"):
                continue
            if not _is_provider_funded(name):
                continue
            # Telnyx Kimi-only guard (2026-08-20): skip Telnyx in generic
            # failover when the model has no explicit telnyx translation.
            # Prevents glm-5.2-class traffic (MANAGER_FALLBACK_MODEL) from
            # reaching the ~$12/M per-token route.
            if name == "telnyx" and ext_model not in _PROVIDER_MODEL_NAMES.get("telnyx", {}):
                continue
            # D6: PPQ good-use policy — daily cap / hourly cap / retry-storm
            # gate, enforced before PPQ can even join the candidate list.
            if name == "ppq":
                ok, why = _ppq_gate_ok(_ppq_hash_body(body))
                if not ok:
                    print(f"[ppq-policy] skipping PPQ — {why}", flush=True)
                    continue
            # Cashu-routed providers must pass an endpoint liveness probe:
            # a TCP-accepting-but-starved endpoint (VPS2 memory pressure /
            # dead mint) would otherwise stall the chain for the full timeout.
            if name in ("routstr", "routstrd") and not _endpoint_alive(prov["base_url"]):
                print(f"[failover] skipping {name} — endpoint probe failed ({prov['base_url']})", flush=True)
                continue
            # Balance gate for routstrd (race-fix 2026-08-23): use the
            # 420s-cache + last-known-good snapshot instead of fail-closed.
            # When the endpoint is alive (checked above) but the balance
            # cache is stale, the last-known-good entry is used so a
            # probe hiccup no longer skips a funded routstrd wallet.
            if name == "routstrd":
                _rd_bal = _routstrd_balance_snapshot()
                _rd_used_pct = float(_rd_bal.get("used_pct", 0.0))
                _rd_remaining = float(_rd_bal.get("remaining", 0.0))
                if _rd_used_pct >= 100.0 or _rd_remaining <= 0.0:
                    print(f"[failover] skipping {name} — wallet exhausted "
                          f"(used={_rd_used_pct:.1f}%, rem={_rd_remaining:.0f} sats)", flush=True)
                    continue
            cost = _get_provider_cost(name, ext_model)
            candidates.append((cost, name, prov))

        # Sort cheapest first; ties broken by failure_count (fewer = tried first)
        candidates.sort(key=lambda c: (c[0], _provider_health.get(c[1], {}).get("failure_count", 0)))

        # Honour a LiveRouter-chosen provider (P3.4 Fix 1): if `preferred` is
        # funded + keyed, move it to the front so it is tried FIRST; the rest
        # keep their cost order as the safe fallback. No-op when preferred is
        # absent, unknown, or not a viable candidate.
        if preferred:
            pref = [c for c in candidates if c[1] == preferred]
            if pref:
                candidates = pref + [c for c in candidates if c[1] != preferred]

        if not candidates:
            print(f"[failover] no candidates available for ext_model={ext_model}", flush=True)
            return False

        for cost, provider_name, prov in candidates:
            # D-138 / §32.11: skip lanes priced to +inf (unfunded / unhealthy /
            # probe-excluded) instead of dialing them and burning the request.
            if not _dialable_cost(cost):
                continue
            try:
                body_json = json.loads(body) if body else {}
                # Per-provider model name translation.
                # PPQ/OpenRouter use "deepseek/deepseek-v4-pro" but DeepInfra expects
                # "deepseek-ai/DeepSeek-V4-Pro" (case-sensitive, dotted form).
                actual_model = _PROVIDER_MODEL_NAMES.get(provider_name, {}).get(ext_model, ext_model)
                body_json["model"] = actual_model
                # Flex service tier (2026-10-12): same policy as
                # _try_external_single (legacy per-provider dial).
                _apply_flex(body_json, provider_name,
                            getattr(self, "_caller_class", "internal"))
                # OpenRouter upstream pin — same policy as _try_external_single
                # (this is the flat router's single-provider path; this one is
                # the legacy chain's per-provider dial).
                if _apply_or_provider_pin(provider_name, body_json, actual_model):
                    print(f"[failover] {provider_name} upstream pin -> "
                          f"{body_json['provider']['order']}", flush=True)
                # Strip non-OpenAI fields that some providers reject with 422.
                # neuralwatt is strict — it rejects reasoning/task_type/tier_hint.
                if provider_name == "neuralwatt":
                    for _strip_key in ("reasoning", "task_type", "tier_hint",
                                       "X-Model-Tier", "X-Task-Type"):
                        body_json.pop(_strip_key, None)
                if _reasoning_echo_required(provider_name, actual_model, prov["base_url"]):
                    _pad_reasoning_echo(body_json)
                fwd_body = json.dumps(body_json).encode()

                url = prov["base_url"] + "/chat/completions"
                hdrs = {
                    "Authorization": f"Bearer {prov['key']}",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0",
                }
                if provider_name == "openrouter":
                    hdrs["HTTP-Referer"] = "https://hermes.local"
                    hdrs["X-Title"] = "Hermes Agent"

                print(f"[failover] trying {provider_name} model={actual_model} cost=${cost:.4f}/M", flush=True)
                # D6: record the PPQ attempt so a crash-retry loop of this
                # exact prompt is detected and refused on later gate checks.
                if provider_name == "ppq":
                    _ppq_note_attempt(_ppq_hash_body(body))
                req = urllib.request.Request(url, data=fwd_body, method="POST", headers=hdrs)
                try:
                    with urllib.request.urlopen(req, timeout=_upstream_timeout()) as resp:
                        self.send_response(resp.status)
                        for h, v in resp.headers.items():
                            if h.lower() not in ("transfer-encoding", "connection"):
                                self.send_header(h, v)
                        self.send_header("X-Failover-Provider", provider_name)
                        self.end_headers()
                        while True:
                            chunk = resp.read(4096)
                            if not chunk:
                                break
                            response_buffer.extend(chunk)
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        _mark_funded(provider_name)
                        # Parse usage from the streamed response for spend tracking
                        ext_usage = _parse_usage(bytes(response_buffer))
                        ext_tokens = int(ext_usage.get("total_tokens") or 0)
                        # RP-2: extract real cost from the response body.
                        # Unifies per-provider cost parsing (openrouter usage.cost,
                        # deepinfra usage.estimated_cost, ppq multi-path probe)
                        # into one call. Returns (None, None) when the provider
                        # doesn't return a cost field.
                        ext_cost_usd, ext_cost_source = _extract_cost(
                            provider_name, bytes(response_buffer), ext_tokens)
                        # Use extracted cost for spend tracking (falls back to
                        # _estimate_cost_usd inside _record_spend when None).
                        _record_spend(provider_name, ext_model, ext_tokens,
                                      actual_cost=ext_cost_usd,
                                      prompt_tokens=int(ext_usage.get("prompt_tokens") or 0),
                                      completion_tokens=int(ext_usage.get("completion_tokens") or 0))
                        # Garbage-output check on the streamed buffer
                        # (pass-through, fail-open): strike + ledger for
                        # market-based backoff.
                        _garbage_check(provider_name, ext_model, bytes(response_buffer),
                                       request_body=body,
                                       prompt_tokens=int(ext_usage.get("prompt_tokens") or 0),
                                       completion_tokens=int(ext_usage.get("completion_tokens") or 0),
                                       duration_ms=int((time.time() - t0) * 1000))
                        if _LIVE_ROUTER is not None:
                            try:
                                _LIVE_ROUTER.record_request(provider=provider_name, tokens=ext_tokens)
                            except Exception:
                                pass
                        # D6: PPQ daily-budget tracker (cap / hourly / 80% alert)
                        if provider_name == "ppq":
                            _ppq_record_success(ext_tokens, ext_cost_usd)
                        # Deduct from DeepInfra local credit balance
                        if provider_name == "deepinfra" and ext_cost_usd is not None and ext_cost_usd > 0:
                            remaining = _deduct_deepinfra_balance(ext_cost_usd)
                        self._spend_recorded = True
                        # Capture cached_tokens (Telnyx prompt caching) for the
                        # rolling cache-hit ratio used by _get_provider_cost.
                        _ext_ptd = ext_usage.get("prompt_tokens_details") or {}
                        _ext_cached = int(_ext_ptd.get("cached_tokens") or 0) if isinstance(_ext_ptd, dict) else 0
                        _log_api_call(
                            key_name=provider_name, key_suffix=prov["key"][-4:],
                            model=ext_model,
                            prompt_tokens=int(ext_usage.get("prompt_tokens") or 0),
                            completion_tokens=int(ext_usage.get("completion_tokens") or 0),
                            total_tokens=ext_tokens,
                            tier=provider_name, status_code=resp.status, error=None,
                            duration_ms=int((time.time() - t0) * 1000),
                            cost_usd=ext_cost_usd, cost_source=ext_cost_source,
                            cache_hit=_ext_cached,
                            session_id=getattr(self, "_session_id", None),
                            cached_tokens=_ext_cached,
                            task_type=getattr(self, "_task_type", None),
                        )
                        # Log key decision so dashboard shows the failover switch
                        _log_key_decision(
                            chosen_key=provider_name,
                            reason=f"zai_exhausted_{provider_name}_failover",
                        )
                        # ProfitTracker: record consumer-mode savings (next-best
                        # alternative minus what we paid). Fire-and-forget.
                        if _PROFIT_TRACKER is not None:
                            try:
                                idx = candidates.index((cost, provider_name, prov))
                                next_cost = candidates[idx + 1][0] if idx + 1 < len(candidates) else None
                            except Exception:
                                next_cost = None
                            _PROFIT_TRACKER.record_decision(
                                provider=provider_name,
                                effective_price=float(cost),
                                next_best_price=float(next_cost) if next_cost is not None else None,
                                tokens=ext_tokens,
                                is_peak=_is_peak_hour(),
                            )
                        return True
                except urllib.error.HTTPError as he:
                    if he.code == 402:
                        print(f"[failover] {provider_name} returned 402 (unfunded) — marking unfunded, trying next", flush=True)
                        _mark_unfunded(provider_name)
                        if provider_name == "routstrd":
                            _routstrd_bal_cache["entry"] = {"used_pct": 100.0, "remaining": 0.0, "balance_sats": 0}
                            _routstrd_bal_cache["ts"] = time.time()
                        continue
                    print(f"[failover] {provider_name} returned HTTP {he.code} — trying next", flush=True)
                    raise
            except Exception as e:
                print(f"[failover] {provider_name} exception: {type(e).__name__}: {e} — trying next", flush=True)
                continue

        return False

    def _proxy(self):
        # We strip Transfer-Encoding from upstream responses (below) yet pass no
        # Content-Length for streamed bodies, so connection-close is the body
        # delimiter. Force it — otherwise HTTP/1.1 keep-alive leaves the socket
        # open and clients hang waiting for body-end (the /quota + BrokenPipe
        # symptoms). Sending the "Connection: close" header alone is NOT enough;
        # BaseHTTPRequestHandler keys off self.close_connection.
        self.close_connection = True
        t0 = time.time()
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        body = _sanitize_empty_tool_calls(body)
        self._spend_recorded = False  # set True by _try_external_failover on success
        # Reset the model-substitution signal per request (Handler instances can
        # be reused); set only when the routing layer serves a different model.
        self._subst_from = None
        self._subst_to = None
        # F6: provenance headers are opt-in per dial attempt (set in the
        # candidate loop, consumed once by end_headers).
        self._served_for_headers = None
        self._original_for_headers = None
        # Route visibility (2026-12-24): requested model, resolved lane, tier,
        # effective cost per M emitted centrally in end_headers.
        self._route_requested_for_headers = None
        self._route_lane_for_headers = None
        self._route_tier_for_headers = None
        self._route_cost_per_m_for_headers = None
        # Fleet auto (tier/auto) per-request triage state.
        self._triage_headers = []
        self._auto_decision = None

        # ── Quota-aware model tier routing (auto-downgrade) ────────────────
        # Step 1: Extract original model + client tier hint
        original_model = _extract_model(body)
        self._route_requested_for_headers = original_model
        # Family-invariant review routing: a review (tier/review-* or
        # X-Task-Type: review) must be answered by the requested FAMILY or fail
        # closed — never by a substituted sibling (which would let a same-family
        # model satisfy a cross-family gate). The required family is resolved
        # from the CONCRETE model after tier resolution below.
        self._review_requested = _is_review_request(original_model, self.headers)
        self._review_family = None
        tier_hint = self.headers.get("X-Model-Tier", "")
        # Phase 1 attribution (productivity-gate §1.4): originating agent
        # session, threaded into every _log_api_call below. Loopback trust
        # boundary — same handling as X-Model-Tier (proxy is localhost-only).
        #
        # NOTE (2026-10-13): the value is resolved AFTER the caller-attribution
        # block below, so a router-synthesised bucket (when the client sent no
        # header) can use the resolved process caller as its origin. See
        # _resolve_session_id() and the assignment further down. Pre-upgrade
        # behaviour (header-only, NULL when absent) left ~50% of rows
        # unattributed — consult 2026-10-09.

        # CG-5 task-type attribution (cost-gate-reform-v2 §CG-5): the
        # caller-DECLARED task type — X-Task-Type header wins over the body
        # task_type field; unset/unknown -> None (never guessed; NULL in
        # api_calls). Threaded into every _log_api_call below, including
        # ollama_cloud / telnyx / external failover hops. Read-only with
        # respect to the body — the forwarded request is untouched.
        self._task_type = _resolve_task_type(self.headers, body)
        # Card attribution for the per-card budget is resolved AFTER the session
        # id below (the tag is not extracted here): worker-only gating needs the
        # resolved session, so _extract_task_id/_gate_task_id run after it.

        # Caller attribution (2026-10-03): name the PROCESS behind this request
        # for clients that send no X-Hermes-Session. Thread-local, so the
        # ThreadingHTTPServer worker pool cannot cross-attribute. Off unless
        # PROXY_CALLER_TAGGING=1 (config-as-code drop-in, role 29-live-router).
        #
        # Tunnel attribution (PLAN-cron-script-first): loopback client that
        # reaches us over an SSH -L tunnel (e.g. node-b's cw-router-tunnel) is a
        # root-owned sshd on the peer side, so the pid scan fails and the row
        # falls into a generic `ua:` bucket. Two fixes: (a) honour an explicit
        # X-Hermes-Tunnel / X-Hermes-Node header; (b) if PROXY_TUNNEL_LABEL is
        # set, relabel any still-unresolved `ua:` caller as tunnel:<label>.
        try:
            _tunnel = (self.headers.get("X-Hermes-Tunnel", "")
                       or self.headers.get("X-Hermes-Node", "")).strip()
            if PROXY_CALLER_TAGGING:
                if _tunnel:
                    _REQ_CTX.caller = f"tunnel:{_tunnel[:_PROXY_CALLER_MAXLEN - 7]}"
                else:
                    _resolved = _resolve_caller(self.client_address[1],
                                                self.headers.get("User-Agent", ""))
                    if (PROXY_TUNNEL_LABEL and _resolved
                            and str(_resolved).startswith("ua:")):
                        _resolved = f"tunnel:{PROXY_TUNNEL_LABEL}"[:_PROXY_CALLER_MAXLEN]
                    _REQ_CTX.caller = _resolved
            else:
                _REQ_CTX.caller = None
        except Exception:
            _REQ_CTX.caller = None

        # ── Router-side session attribution (2026-10-13) ────────────────────
        # Guarantee a non-NULL session_id for EVERY request the router serves.
        # Stamping only from the client header left ~50% of api_calls rows NULL
        # (consult 2026-10-09), blinding per-session accounting and the Kalman
        # endpoint models. When the header is absent, _resolve_session_id
        # synthesises a deterministic `auto:`-namespaced bucket from the best
        # origin signal available (tunnel label > resolved process caller >
        # User-Agent). Computed AFTER caller resolution above on purpose.
        self._session_id = _resolve_session_id(
            self.headers, caller=getattr(_REQ_CTX, "caller", None))

        # Fleet auto (tier/auto): prefer X-Hermes-Session; OpenCode sends none,
        # so synthesise a stable per-conversation key from the system prompt +
        # first user message and use it for stickiness + attribution. This
        # replaces the coarse caller/UA synthetic bucket for auto requests only.
        if _is_auto_tier_model(original_model):
            _auto_ctx = _auto_extract_context(body, self.headers)
            if _auto_ctx.get("session_key"):
                self._session_id = _auto_ctx["session_key"]

        # Card attribution for the per-card budget (2026-10-30). Gateway workers
        # use their own agent session id, so the session header alone cannot
        # identify the card; the worker prompt carries an explicit tag. Card
        # tags are trusted ONLY for fleet:/kanban: worker sessions — neither a
        # prompt-derived `t_...` nor a client-supplied X-Hermes-Task header may
        # bill or cap an `auto:` session. Must run after _session_id is resolved.
        _raw_task_id, _task_source = _extract_task_id(self.headers, body)
        self._task_id = _gate_task_id(
            _raw_task_id, _task_source, self._session_id)
        _REQ_CTX.task_id = self._task_id

        # P0-3 caller-class attribution (ADR-007 Gate 2 / PLAN P0-3): the
        # caller classifies this request as internal vs sold via the
        # X-Priority header (internal default | sold). Internal requests are
        # ALWAYS served; sold requests are served only while the pool is
        # predicted to retain > SOLD_SAFETY_HOURS. Read-only w.r.t. the body /
        # forwarded request. Threaded into select_provider() below so sold
        # requests observe the SAME gate the flat router applies (the HTTP
        # layer emits the actual 429 + Retry-After).
        self._caller_class = _resolve_caller_class(self.headers)

        # Per-request "never substitute the model" opt-in (X-No-Class-Fallback).
        # Reviews send this so a cross-family gate cannot be satisfied by a
        # silently-substituted sibling; default False preserves existing behavior.
        self._no_class_fallback = _resolve_no_class_fallback(self.headers)

        # Early bail: model-only probe (no messages field) — return 400
        # immediately. These are health-check/model-availability probes that
        # every provider rejects with 422. Don't waste time cycling providers.
        try:
            _probe = json.loads(body) if body else {}
            if not isinstance(_probe, dict) or not _probe.get("messages"):
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "38")
                self.end_headers()
                self.wfile.write(b'{"error":"messages field required"}')
                return
        except Exception:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "33")
            self.end_headers()
            self.wfile.write(b'{"error":"invalid request body"}')
            return

        # ── Per-session worker spend cap (2026-10-29 burn stop) ───────────
        # The claim guard bounds retry loops; this bounds a single long-running
        # session so one card cannot spend the fleet's daily budget. Only
        # fleet:/kanban: worker sessions are enforced (session_budget.json);
        # interactive, reviewer, manager and LAN-share clients are untouched.
        _sb = _session_budget_verdict(self._session_id, getattr(self, "_task_id", None))
        if not _sb.get("allowed", True):
            _sb_status = int(_sb.get("status_code") or 429)
            _sb_retry = int(_sb.get("retry_after_s") or 3600)
            try:
                _log_api_call(
                    model=original_model, status_code=_sb_status,
                    error="session_budget_exhausted",
                    cost_usd=0.0, cost_source="blocked",
                    session_id=getattr(self, "_session_id", None),
                    task_type=getattr(self, "_task_type", None),
                )
            except Exception:
                pass
            _err = json.dumps({
                "error": "session budget exhausted",
                "session": _sb.get("session_id"),
                "spent_usd": _sb.get("spent_usd"),
                "cap_usd": _sb.get("cap_usd"),
                "window_hours": _sb.get("window_hours"),
                "retry_after_seconds": _sb_retry,
                "hint": "card session is over its rolling spend cap; "
                        "park the card and let an operator approve a retry",
            }).encode()
            self.send_response(_sb_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(_err)))
            self.send_header("Retry-After", str(_sb_retry))
            self.send_header("X-Provider", "session-budget")
            self.end_headers()
            self.wfile.write(_err)
            print(f"[session-budget] {_sb_status} session={_sb.get('session_id')} "
                  f"task={_sb.get('task_id')} spent={_sb.get('spent_usd')} "
                  f"cap={_sb.get('cap_usd')} window={_sb.get('window_hours')}h",
                  flush=True)
            return

        # ── Benchmark-tier resolution (plans/ …-model-resolution-2026-09-06) ─
        # tier/* aliases resolve to the cheapest healthy model meeting the
        # tier's minimum benchmarks (model_benchmarks.yaml + model_tiers.yaml;
        # stickiness/hysteresis/kill-switch per the resolver contract).
        # Concrete model strings are NEVER alias-resolved. The resolver never
        # raises; on internal error the alias passes through unchanged.
        # Shadow evaluation (mode: shadow in model_tiers.yaml) logs what
        # each tier WOULD resolve to at a per-tier rate limit — read-only.
        _tier_alias = None
        _auto_profile = _auto_tier_profile(original_model)
        if _auto_profile:
            # Fleet auto: classify -> choose_tier -> quality bands/dominance ->
            # deterministic-first/Kev -> concrete model. The chosen concrete
            # model then goes through the normal flat market lane router below.
            # For the default profile, kill switch / triage failure falls back
            # to tier/fleet-3. The 1M profile fails closed with an explicit
            # error instead of silently routing below its context guarantee.
            _decision = _auto_triage_request(body, self.headers, _auto_profile)
            if (_auto_profile == "tier/auto-1m"
                    and not (_decision.get("ok") and _decision.get("chosen_model"))):
                self._auto_decision = _decision
                self._triage_headers = _auto_triage_headers(_decision)
                _err = json.dumps(
                    _auto_profile_error_payload(_decision, _auto_profile)
                ).encode()
                try:
                    _log_auto_triage(_decision)
                except Exception:
                    pass
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(_err)))
                self.send_header("X-Provider", "flat-router-context-profile")
                self.end_headers()
                self.wfile.write(_err)
                return
            body, original_model, _tier_alias, self._auto_decision = \
                _apply_auto_triage_decision(body, _decision, _auto_profile)
        if isinstance(original_model, str) and original_model.startswith("tier/"):
            _resolved, _tier_reason = _tier_alias_resolve(
                original_model, self._session_id)
            if _resolved:
                # Remember the requested tier even when it resolves to itself:
                # that is the fail-closed empty-qualified-pool form and the 503
                # must describe a tier pool, not an unknown concrete model.
                _tier_alias = original_model
                if _resolved != original_model:
                    try:
                        _body_json = json.loads(body)
                        _body_json["model"] = _resolved
                        body = json.dumps(_body_json).encode()
                        original_model = _resolved
                    except Exception:
                        pass
        if self._auto_decision is not None:
            self._triage_headers = _auto_triage_headers(
                self._auto_decision, served_model=original_model)
            _triage_record = dict(self._auto_decision)
            if (not _triage_record.get("chosen_model")
                    and isinstance(original_model, str)
                    and not original_model.startswith("tier/")):
                _triage_record["chosen_model"] = original_model
            _log_auto_triage(_triage_record)
        self._route_tier_for_headers = _tier_alias or (
            original_model if isinstance(original_model, str)
            and original_model.startswith("tier/") else None)
        _tier_resolution_shadow(original_model, self._session_id)

        # Resolve the required review family from the CONCRETE model (post
        # tier-alias) so a tier/review-* request is clamped to its resolved
        # family (e.g. tier/review-spatial -> gpt-6-astra -> openai), not to the
        # alias token. None => non-review request, substitution behavior unchanged.
        if self._review_requested:
            self._review_family = _model_family(original_model)

        # ── Pressure FSM shadow hook (S2b, t_4dfaf0d5) ────────────────────
        # Compute + log the pressure decision this request WOULD get.
        # READ-ONLY: `body`, `chosen` and every routing step below are
        # untouched — enforce mode is S2c+. Never raises (helper swallows).
        self._pressure_decision = _pressure_shadow(
            original_model, self._session_id)

        # Step 1b: Global spend cap — DEACTIVATED (2026-09-08, operator
        # override). The market (Kalman + scarcity pricing) makes un-competitive
        # providers lose traffic via price, never by hard-disabling keys. The
        # cost-escalation cron alert still reports metered spend; only the hard
        # 503 block is dropped. _check_global_spend_cap() always allows.

        # ── Pressure FSM enforce hook (S2c, t_b82e5665) ────────────────
        # Apply the S2b decision when the tracker runs mode=enforce:
        # AMBER/RED background glm-5.3 → ollama_cloud glm-5.2 (flat-rate,
        # friend-key protection). Shadow mode, non-Ollama decisions and
        # Ollama failures all fall through to the normal cascade below.
        # (The global spend cap that previously preceded this hook is
        # DEACTIVATED 2026-09-08 — the market handles spend via price.)
        if self._pressure_enforce(self._pressure_decision, body, t0):
            return

        # ── Phase 3: Flat router full cutover ──────────────────────────────
        # When .disable_flat_router does NOT exist, use select_provider() as
        # the primary router. When it DOES exist, fall through to the old
        # best_key() + failover chain (rollback path, unchanged).
        #
        # The flat router:
        #   1. Calls select_provider(model) → ordered candidate list (cheapest first)
        #   2. Iterates candidates: try each via _dispatch_to_provider()
        #   3. On success: update Kalman filters, log, return
        #   4. On failure: mark key failure, try next candidate
        #   5. If all candidates fail: send 503
        #
        # Special cases: ollama-only models, telnyx-direct models, and
        # non-z.ai models are NOT special-cased above — the flat router
        # handles them naturally via PROVIDER_MODELS. The old best_key()
        # rollback path keeps its own special-case handling.

        _FLAT_ROUTER_DISABLE_FLAG = os.path.expanduser(
            "~/.hermes/bot/.disable_flat_router")

        # ── EMERGENCY KILL-SWITCH (2026-09-04) ─────────────────────────────
        # When ~/.hermes/bot/.emergency_ollama_only exists, dispatch EVERYTHING
        # directly via the _try_ollama_cloud_any() chain (ollama_cloud →
        # ollama_cloud_2), bypassing select_provider entirely.
        # This is the fast rollback once .disable_flat_router dies in Phase 1.
        # On total ollama failure we return a clean 503 (never fall through to
        # the legacy cascade). Startup log line is emitted in __main__.
        _EMERGENCY_OLLAMA_FLAG = os.path.expanduser(
            "~/.hermes/bot/.emergency_ollama_only")
        if os.path.exists(_EMERGENCY_OLLAMA_FLAG):
            _resp = bytearray()
            if self._try_ollama_cloud_any(
                    body, original_model, _resp, t0,
                    reason="emergency_ollama_only"):
                return
            _err = json.dumps({
                "error": "emergency ollama-only mode: all ollama keys failed",
                "model": original_model,
            }).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(_err)))
            self.send_header("X-Provider", "none")
            self.end_headers()
            self.wfile.write(_err)
            return

        if not os.path.exists(_FLAT_ROUTER_DISABLE_FLAG):
            # ── FLAT ROUTER PATH (Phase 3) ─────────────────────────────
            try:
                from flat_router import (
                    select_provider as _flat_select_provider,
                    _dispatch_to_provider as _flat_dispatch,
                    _update_kalman_after_request as _flat_kalman_update,
                    shadow_compare as _flat_router_shadow_compare,
                )
            except Exception:
                # Import failed — fall through to old path as safety net
                _flat_select_provider = None

            if _flat_select_provider is not None:
                # Opportunistic self-heal: re-admit probe-healthy benched lanes
                # (rate-limited internally) so recovery does not need a restart.
                try:
                    _router_state.periodic_readmit()
                except Exception:
                    pass
                # Get ordered candidate list from the flat router.
                # GAP D (2026-09-04): select_provider() is wrapped so a RUNTIME
                # exception (corrupt quota cache, sqlite error, etc.) can never
                # kill the request handler. On failure we log the traceback to
                # the journal and return a clean 503 — we do NOT fall through to
                # the legacy cascade (the flag check already passed, so the old
                # path is not a valid fallback here).
                try:
                    _candidates = _flat_select_provider(
                        model=original_model,
                        caller_class=getattr(self, "_caller_class", "internal"),
                        session_id=getattr(self, "_session_id", None),
                    )
                except Exception as _fr_err:
                    import traceback as _tb
                    print("[flat-router] select_provider raised "
                          f"{type(_fr_err).__name__}: {_fr_err} — returning 503",
                          flush=True)
                    print(_tb.format_exc(), flush=True)
                    _err = json.dumps({
                        "error": "router selection failed",
                        "detail": str(_fr_err),
                    }).encode()
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(_err)))
                    self.send_header("X-Provider", "none")
                    self.end_headers()
                    self.wfile.write(_err)
                    return

                # D-138: if every lane for the primary model is undeliverable
                # (price = ∞), fall back to a healthy different model so the
                # operator still gets a response. Opt-in map; never substitutes
                # while a primary lane is deliverable.
                if _candidates and not _candidates_deliverable(_candidates):
                    _fb_model, _fb_cands = _resolve_fallback_model(
                        original_model,
                        getattr(self, "_caller_class", "internal"),
                        allow_substitution=not getattr(
                            self, "_no_class_fallback", False),
                        require_family=getattr(self, "_review_family", None))
                    if _fb_cands:
                        print(f"[flat-router] FALLBACK {original_model} -> "
                              f"{_fb_model} (primary pool undeliverable)",
                              flush=True)
                        self._subst_from = original_model
                        self._subst_to = _fb_model
                        original_model = _fb_model
                        _candidates = _fb_cands
                        self._fallback_model_used = _fb_model

                # ── Request QUEUE (2026-10-11, pr/router-queue-congestion) ──
                # When the pool is still undeliverable after the model fallback,
                # HOLD the request and retry lane selection at a sustainable rate
                # instead of 503-ing a transient dry spell. Bounded by
                # max_queue_depth (over the cap the caller is served directly —
                # never 503 on congestion) and max_wait_s; on timeout the existing
                # last-resort/503 path runs. The waiters also feed the congestion
                # price (routing raises its price as this queue fills).
                try:
                    import router_queue as _rq
                    if _rq.enabled() and not _candidates_deliverable(_candidates):
                        _requeued = _rq.wait_for_deliverable(
                            _flat_select_provider, model=original_model,
                            caller_class=getattr(self, "_caller_class", "internal"))
                        if _requeued and _candidates_deliverable(_requeued):
                            _candidates = _requeued
                            print("[router-queue] served after wait "
                                  f"model={original_model} depth={_rq.depth()}",
                                  flush=True)
                except Exception:
                    pass

                # ── Tier model-level fallback (t_e37882b5) ────────────────
                # `resolve_tier` returns ONE model and sticks to it. If that
                # model's provider lanes all drain mid-session the walk below
                # used to fall through to EXHAUSTED/503 even though a sibling
                # tier candidate — in the measured 2026-10-02 incident the
                # tier's OWN fallback_model — was healthy and serving.
                #
                # Append the tier's remaining qualified candidates as
                # LOWER-priority lanes: the walk still dials every primary lane
                # first (a healthy incumbent is never switched — prompt cache
                # preserved) and only reaches these once the resolved model is
                # exhausted. Gates (allowlist / benchmark minima / empty-rate /
                # live lane health) are re-applied by flat_router; an empty
                # list leaves the existing 503 semantics exactly as they were.
                # D-138 above already handled the all-+∞ case — do not widen on
                # top of it.
                if _tier_alias and not getattr(self, "_fallback_model_used",
                                               None):
                    _fb_lanes = []
                    try:
                        from flat_router import (
                            tier_fallback_lanes as _tier_fb_lanes)
                        _fb_lanes = _tier_fb_lanes(
                            _tier_alias, original_model,
                            getattr(self, "_caller_class", "internal"))
                    except Exception:
                        _fb_lanes = []
                    # Family-invariant review routing: keep only same-family tier
                    # siblings, so a review tier can never widen across families.
                    _rf = getattr(self, "_review_family", None)
                    if _fb_lanes and _rf:
                        _fb_lanes = [
                            c for c in _fb_lanes
                            if _model_family(
                                getattr(c, "_tier_fallback_model", "")) == _rf]
                    if _fb_lanes:
                        _fb_models = list(dict.fromkeys(
                            getattr(c, "_tier_fallback_model", "?")
                            for c in _fb_lanes))
                        _candidates = list(_candidates) + list(_fb_lanes)
                        print(
                            f"[flat-router] tier fallback armed: "
                            f"tier={_tier_alias} from={original_model} -> "
                            f"{_fb_models} ({len(_fb_lanes)} lane(s), "
                            f"primary lanes first)", flush=True)

                # ── SOLD-TRAFFIC GATE (ADR-007 Gate 2 / PLAN P0-3) ─────────────
                # select_provider() attaches _sold_retry_after (on the first
                # ProviderCandidate) when the request is caller_class="sold"
                # AND the pool is predicted to exhaust within
                # SOLD_SAFETY_HOURS. Emit 429 + Retry-After so sold traffic
                # degrades gracefully while internal requests (no attribute)
                # are always served. Degrades to serving the request when the
                # gate is absent/None (fail-open).
                try:
                    _sold_retry = getattr(
                        _candidates[0], "_sold_retry_after", None)
                except Exception:
                    _sold_retry = None
                if _sold_retry is not None:
                    try:
                        _sold_retry = int(_sold_retry)
                    except (TypeError, ValueError):
                        _sold_retry = None
                if _sold_retry is not None and _sold_retry > 0:
                    _err = json.dumps({
                        "error": "quota pressure — sold traffic paused until "
                                 "pool exhaustion risk clears",
                        "model": original_model,
                        "retry_after_seconds": _sold_retry,
                        "hint": "internal requests are never gated; retry "
                                "after the Retry-After window",
                    }).encode()
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(_err)))
                    self.send_header("Retry-After", str(_sold_retry))
                    self.send_header("X-Provider", "sold-gate")
                    self.end_headers()
                    self.wfile.write(_err)
                    print(
                        f"[sold-gate] 429 caller_class=sold model="
                        f"{original_model} retry_after={_sold_retry}s",
                        flush=True)
                    return

                # Shadow log: record what the flat router chose
                try:
                    _flat_router_shadow_compare(None, original_model)
                except Exception:
                    pass

                # Log the candidate list for observability
                _cand_names = [c.name for c in _candidates
                               if c.name != "fallback"]
                if _cand_names:
                    _log_key_decision(
                        chosen_key=_cand_names[0] if _cand_names else "",
                        reason=f"flat_router: {' -> '.join(_cand_names[:5])}"[:120])

                _flat_response_buffer = bytearray()
                _flat_key_used: str | None = None
                # Diagnostics: distinguish lanes the router *considered* from the
                # lanes it actually dialed. Lanes priced +inf are skipped (D-138)
                # and must not be reported as "tried" — that mismatch made the
                # 2026-09-15 all-exhausted 503 misdiagnosed as a full outage.
                _cand_dialed: list[str] = []
                _cand_skipped: list[str] = []
                _cand_lastresort: list[str] = []
                # Reset the double-response guard for THIS request (the
                # handler instance is reused across keep-alive requests).
                self._response_started = False
                self._empty_completion = False
                self._last_empty_body = None
                # t_7b67c71e: set by _try_external_single when an upstream 4xx
                # is REQUEST-shaped (client's fault). Such a failure must not
                # bench the lane and must short-circuit the candidate loop into
                # a clean 400 (every other lane would reject the same body).
                self._upstream_request_shaped = None
                _flat_status_code = None
                _flat_error_text = None
                _flat_served = False
                # D-140: bound total candidate-cycling time. Even with ∞ lanes
                # skipped, several finite-but-flaky lanes can each burn their
                # connect/read timeout; cycling them all can exceed the caller's
                # own timeout and surface as APITimeoutError → 503. Cap the wall
                # clock for this request and fall through to the 503 promptly.
                try:
                    _CAND_BUDGET_S = float(os.environ.get(
                        "FLAT_ROUTER_CAND_BUDGET_S", "90") or 90)
                except (TypeError, ValueError):
                    _CAND_BUDGET_S = 90.0
                _cand_deadline = t0 + _CAND_BUDGET_S

                # D-138 (2026-09-16): "price, don't delist". When EVERY lane for
                # this model prices to +∞ the pool is *priced out*, not delisted
                # — dialing none and returning 503 is a hard delist in disguise
                # (the all-exhausted 503 where all paid lanes were skipped and
                # only quota-dead ollama lanes were tried). Rank the priced-out
                # lanes by underlying health/funding and dial the best few as a
                # bounded last resort. The candidate budget above caps the cost
                # of a genuinely dead lane.
                _last_resort_rank: dict[str, int] = {}
                if _candidates:
                    try:
                        _lrmax = int(os.environ.get(
                            "FLAT_ROUTER_LAST_RESORT_MAX", "2") or 2)
                    except (TypeError, ValueError):
                        _lrmax = 2
                    _inf_cands = [
                        c for c in _candidates
                        if c.name != "fallback"
                        and c.dispatch_fn is not None
                        and math.isinf(getattr(c, "effective_cost", 0.0))]
                    _lr_order = _last_resort_candidates(_inf_cands, _lrmax)
                    if _lr_order:
                        _last_resort_rank = {
                            n: i for i, n in enumerate(_lr_order)}
                        # Finite lanes keep their cheapest-first order; the
                        # ranked +∞ lanes are appended AFTER them as a bounded
                        # fallback. This must fire not only when EVERY lane is
                        # +∞ but also when the only finite lane is dead — a
                        # quota-exhausted ollama lane kept forcing a 503 while
                        # the healthy paid lanes were transiently +∞.
                        _finite = [c for c in _candidates
                                   if c.name not in _last_resort_rank]
                        _lr_cands = sorted(
                            [c for c in _candidates
                             if c.name in _last_resort_rank],
                            key=lambda c: _last_resort_rank[c.name])
                        _candidates = _finite + _lr_cands
                        if not _candidates_deliverable(_finite):
                            print("[flat-router] pool priced out (all ∞) — "
                                  f"dialing last-resort {_lr_order} instead of "
                                  "503 [D-138]", flush=True)

                for _cand in _candidates:
                    if _cand.name == "fallback" or _cand.dispatch_fn is None:
                        continue
                    # D-138: price = ∞ means "route around, don't dial". Skipping
                    # undeliverable lanes avoids cycling 402/timeout candidates
                    # for minutes. The ranked last-resort set (above) is dialed
                    # only AFTER every finite lane has been tried and failed, so
                    # a +∞ lane is a fallback, never a silent delist.
                    if math.isinf(getattr(_cand, "effective_cost", 0.0)):
                        if _cand.name in _last_resort_rank:
                            _cand_lastresort.append(_cand.name)
                        else:
                            _cand_skipped.append(_cand.name)
                            continue
                    # D-140: stop cycling once the per-request budget is spent.
                    if time.time() > _cand_deadline:
                        print("[flat-router] candidate budget "
                              f"{_CAND_BUDGET_S:.0f}s exhausted at {_cand.name} "
                              "— returning 503", flush=True)
                        break

                    # F6 (D-128): fail closed on a cross-family review lane. The
                    # fallback paths clamp already; this also covers primary and
                    # last-resort candidates, so a DeepSeek answer to a GLM
                    # review can never be served.
                    if not _served_family_allowed(
                            getattr(_cand, "model", None) or original_model,
                            getattr(self, "_review_family", None)):
                        _cand_skipped.append(f"{_cand.name}:family-mismatch")
                        continue
                    # Provenance (audit): emitted once by end_headers on success.
                    self._served_for_headers = (
                        getattr(_cand, "model", None) or original_model)
                    self._original_for_headers = original_model
                    self._route_lane_for_headers = _cand.name
                    try:
                        _ec = float(getattr(_cand, "effective_cost", float("inf")))
                        if _ec == _ec and _ec not in (float("inf"), float("-inf")):
                            self._route_cost_per_m_for_headers = _ec
                    except Exception:
                        pass

                    _flat_key_used = _cand.name
                    _cand_dialed.append(_cand.name)

                    # Apply model name translation for this candidate
                    _cand_body = body
                    if _cand.model and _cand.model != original_model:
                        try:
                            _body_json = json.loads(body)
                            _body_json["model"] = _cand.model
                            _cand_body = json.dumps(_body_json).encode()
                        except Exception:
                            pass

                    # Admission control: prefer a free slot, but never fail the
                    # request because of the concurrency cap — the cap smooths
                    # bursts, it must not turn them into 503s (the ':cap'
                    # all-exhausted the operator kept seeing). Internal work
                    # waits briefly then force-admits; sold load is shed.
                    if _acquire_slot(
                            _cand.name,
                            getattr(self, "_caller_class", "internal"),
                            _cand_deadline) == "shed":
                        _cand_skipped.append(f"{_cand.name}:cap-sold")
                        continue
                    # Dispatch to this provider
                    _cand_buffer = bytearray()
                    try:
                        _success = _flat_dispatch(
                            self, _cand.name, _cand_body, _cand.model,
                            _cand_buffer, t0)
                    except Exception as _cand_exc:
                        # t_ec4ad19d: this wrapper swallowed silently too, so an
                        # exception raised OUTSIDE _try_zai_key's own handler
                        # (dispatch mapper, model translation, admission) left
                        # no trace at all for the candidate — the second half of
                        # "a failed `ours` dispatch leaves no trace".
                        print(f"[flat-router] {_cand.name} dispatch raised "
                              f"{type(_cand_exc).__name__}: {_cand_exc}",
                              flush=True)
                        _success = False
                    finally:
                        _router_state.release(_cand.name)

                    if _success:
                        # Success — update Kalman filters with real cost data
                        _flat_served = True
                        # t_e37882b5: this lane belongs to a DIFFERENT model
                        # than the tier resolved to — the resolved model's
                        # lanes were all exhausted and the walk failed over
                        # across the tier's remaining candidates. Log the
                        # (tier, from, to, reason) switch: a silent model
                        # change is worse than a 503.
                        if getattr(_cand, "_tier_fallback_model", None):
                            print(
                                f"[flat-router] tier fallback USED: "
                                f"tier={getattr(_cand, '_tier_fallback_alias', '')} "
                                f"from={original_model} "
                                f"to={_cand._tier_fallback_model} "
                                f"via={_cand.name} "
                                f"reason=primary_lanes_exhausted", flush=True)
                            if not getattr(self, "_subst_from", None):
                                self._subst_from = original_model
                                self._subst_to = _cand._tier_fallback_model
                        _flat_response_buffer.extend(_cand_buffer)
                        if _is_empty_completion(bytes(_cand_buffer)):
                            # Empty content (reasoning-only / max_tokens): price
                            # this lane up so the retry routes elsewhere; do NOT
                            # trip the provider breaker (it is a model artifact).
                            try:
                                _router_state.record_delivery(_cand.name, False)
                            except Exception:
                                pass
                            print(f"[flat-router] {_cand.name} returned empty "
                                  "content — pricing lane up (soft miss)", flush=True)
                        else:
                            # Hysteresis: remember the lane that served this model.
                            try:
                                _router_state.last_good_provider[original_model] = _cand.name
                            except Exception:
                                pass

                        # Extract cost and tokens for Kalman update
                        try:
                            _usage = _parse_usage(bytes(_cand_buffer))
                            _total_tokens = int(_usage.get("total_tokens") or 0)
                            _cost_usd, _cost_src = _extract_cost(
                                _cand.name, bytes(_cand_buffer), _total_tokens)
                            _flat_kalman_update(
                                provider=_cand.name,
                                cost_usd=_cost_usd,
                                total_tokens=_total_tokens,
                                prompt_tokens=int(_usage.get("prompt_tokens") or 0),
                                completion_tokens=int(_usage.get("completion_tokens") or 0),
                                cached_tokens=_extract_cache_read_tokens(_usage),
                                model=original_model,
                            )
                        except Exception:
                            pass

                        # Log the API call — skip if _try_external_failover
                        # already logged it (sets _spend_recorded=True at the
                        # same time it calls _log_api_call internally).
                        # Without this guard, a failover from e.g. routstr→
                        # neuralwatt produces a phantom flat_router row in
                        # addition to the real neuralwatt row.
                        try:
                            if not getattr(self, '_spend_recorded', False):
                                _suffix = None
                                if _cand.name in KEYS and KEYS.get(_cand.name):
                                    _suffix = KEYS[_cand.name][-4:]
                                elif _cand.name in _EXTERNAL_KEYS:
                                    _ext_key = _EXTERNAL_KEYS.get(_cand.name, {})
                                    _ext_k = _ext_key.get("key", "") if isinstance(_ext_key, dict) else ""
                                    if _ext_k:
                                        _suffix = _ext_k[-4:]
                                _latency_ms = int((time.time() - t0) * 1000)
                                _log_api_call(
                                    key_name=_cand.name,
                                    key_suffix=_suffix,
                                    model=original_model,  # canonical — real_price_tracker queries this form
                                    prompt_tokens=int(_usage.get("prompt_tokens") or 0) if '_usage' in dir() else 0,
                                    completion_tokens=int(_usage.get("completion_tokens") or 0) if '_usage' in dir() else 0,
                                    total_tokens=_total_tokens if '_total_tokens' in dir() else 0,
                                    tier="flat_router",
                                    status_code=200,
                                    error=None,
                                    duration_ms=_latency_ms,
                                    cost_usd=_cost_usd if '_cost_usd' in dir() else None,
                                    cost_source=_cost_src if '_cost_src' in dir() else None,
                                    session_id=getattr(self, "_session_id", None),
                                    task_type=getattr(self, "_task_type", None),
                                    cached_tokens=_extract_cache_read_tokens(
                                        _usage) if '_usage' in dir() else 0,
                                )
                        except Exception:
                            pass

                        # Record spend
                        try:
                            if not getattr(self, '_spend_recorded', False):
                                _record_spend(_cand.name, _cand.model or original_model,
                                              _total_tokens if '_total_tokens' in dir() else 0)
                        except Exception:
                            pass

                        # LiveRouter consumption tracking
                        if _LIVE_ROUTER is not None:
                            try:
                                _LIVE_ROUTER.record_request(
                                    provider=_cand.name,
                                    tokens=_total_tokens if '_total_tokens' in dir() else 0,
                                )
                            except Exception:
                                pass

                        return
                    else:
                        # Double-response guard: if this candidate already
                        # sent status/headers/body bytes to the client, we
                        # CANNOT try the next candidate (the client would get
                        # two concatenated responses) and CANNOT send a 503
                        # either. Treat a started response as terminal.
                        if getattr(self, "_response_started", False):
                            print("[flat-router] response already started — "
                                  "aborting candidate iteration "
                                  f"(failed at {_cand.name})", flush=True)
                            return
                        # Empty 200 (non-streaming): a soft miss, not a key
                        # failure — price the lane up and try the next candidate
                        # without tripping the breaker.
                        if getattr(self, "_empty_completion", False):
                            self._empty_completion = False
                            _cand_skipped.append(f"{_cand.name}:empty")
                            try:
                                _router_state.record_delivery(_cand.name, False)
                            except Exception:
                                pass
                            continue
                        # Failure — mark key and try next candidate.
                        # Guard: only increment failure count if the key was
                        # actually healthy (i.e. the dispatch was attempted).
                        # If the key was already in backoff, the dispatch
                        # returned False without contacting the API — don't
                        # increment the failure count (prevents death spiral
                        # where every request increments failures while the
                        # key is in backoff, making it never recover).
                        #
                        # t_7b67c71e: a REQUEST-shaped upstream 4xx (tool-call
                        # pairing, thinking-mode replay, json-mode gating,
                        # empty/malformed messages) is the CLIENT's fault. Do
                        # NOT bench this lane for it, and stop cycling — every
                        # other lane rejects the same body identically. Break
                        # out and surface a clean 400 below.
                        if getattr(self, "_upstream_request_shaped", None):
                            _cand_skipped.append(f"{_cand.name}:request-4xx")
                            break
                        try:
                            if _is_key_healthy(_cand.name):
                                _mark_key_failure(_cand.name, "dispatch_fail")
                        except Exception:
                            pass
                        continue

                # All candidates failed — send 503
                # (skip if a response was already started — see guard above)
                if not _flat_served and not getattr(self, "_response_started", False):
                    # t_7b67c71e: a REQUEST-shaped upstream 4xx means the body
                    # itself was rejected — every lane rejects it identically,
                    # so a 503 "all providers exhausted" would be a lie (the
                    # lanes are fine; the request is malformed). Surface the
                    # upstream's own 400 with its message so the CLIENT can fix
                    # the body, and leave every lane's health untouched.
                    _rq = getattr(self, "_upstream_request_shaped", None)
                    if _rq:
                        try:
                            _rq_code, _rq_body = _request_shaped_client_error(_rq)
                            self.send_response(_rq_code)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(_rq_body)))
                            self.send_header("X-Fallback", "request-shaped-4xx")
                            self.end_headers()
                            self.wfile.write(_rq_body)
                            print("[flat-router] surfaced REQUEST-shaped "
                                  f"{_rq_code} from {_rq.get('provider')} "
                                  "to client (no lane benched) [t_7b67c71e]",
                                  flush=True)
                            return
                        except Exception:
                            pass
                    # Every lane returned empty content: an empty assistant turn
                    # beats a hard 503. (Non-streaming retries exhausted the
                    # candidates; streaming already committed and never lands
                    # here.)
                    _eb = getattr(self, "_last_empty_body", None)
                    if _eb:
                        try:
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(_eb)))
                            self.send_header("X-Fallback", "empty-content")
                            self.end_headers()
                            self.wfile.write(_eb)
                            return
                        except Exception:
                            pass
                    # D-140: break the all-∞ deadlock so the next attempt can
                    # recover (a lane priced +inf is never dialled, so its latch
                    # would otherwise never clear).
                    _reset_all_latches(f"all-exhausted model={original_model}")
                    _eg_hint = _egress_health_hint()
                    if _eg_hint:
                        _record_egress_degraded(original_model, _eg_hint)
                    # NOTE: the capacity-outage SENTINEL is owned solely by the
                    # /v1/dispatch_gate handler (global verdict). A per-model
                    # exhaustion here must NOT write it — otherwise a single
                    # model's drained lane would flap the sentinel while other
                    # lanes still serve.
                    # Body construction lives in router_error_body.py (sibling
                    # module) so the exhaustion-vs-no-lane distinction is
                    # unit-tested rather than reviewed. An EMPTY considered list is
                    # NOT exhaustion: it means no provider declares this model, and
                    # reporting that as "all providers exhausted" made workers
                    # conclude the lanes were out of budget and ask the operator
                    # for cross-family review waivers (2026-09-28).
                    # P4 (pr/codex-drain-fallback): bounded Codex fallback for
                    # spatial/review requests ONLY (operator rule). Never for
                    # general traffic; caller_class=sold is excluded by config.
                    if not getattr(self, "_codex_drain_tried", False):
                        self._codex_drain_tried = True
                        try:
                            from src import drain_fallback as _df
                            _codex_dir = os.path.dirname(os.path.abspath(__file__))
                            _cfg = _df.load_config(os.path.join(_codex_dir, "drain_fallback.json"))
                            _ks = os.path.exists(os.path.join(
                                _codex_dir, str(_cfg.get("kill_switch") or ".disable_codex_fallback")))
                            _has_stream = False
                            try:
                                _has_stream = bool(json.loads(body).get("stream"))
                            except Exception:
                                _has_stream = False
                            _ok, _why = _df.allowed(
                                _cfg, getattr(self, "_caller_class", "internal"),
                                kill_switch_present=_ks,
                                budget_allows=_codex_drain_budget(_cfg).allow(),
                                has_stream=_has_stream)
                            if _ok and _df.signaled(self.headers, tier_hint):
                                print(f"[flat-router] codex drain-fallback {original_model} "
                                      f"(spatial/review signal) after exhaustion", flush=True)
                                if self._try_external_codex(
                                        body, str(_cfg.get("model") or "gpt-5.5"),
                                        _flat_response_buffer, t0):
                                    return
                        except Exception as _dfe:                  # noqa: BLE001
                            print(f"[flat-router] codex drain-fallback error: "
                                  f"{type(_dfe).__name__}: {_dfe}", flush=True)

                    _err_obj = _router_error_body.exhausted_error_body(
                        original_model, _cand_dialed, _cand_names, _cand_skipped,
                        egress_hint=_eg_hint,
                        candidates_last_resort=_cand_lastresort,
                        qualified_tier_pool_unavailable=bool(
                            _tier_alias and not _cand_names))
                    _err = json.dumps(_err_obj).encode()
                    _record_provider_exhaustion(original_model, _cand_dialed, _eg_hint)
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(_err)))
                    self.send_header("X-Provider", "none")
                    self.end_headers()
                    self.wfile.write(_err)
                    return

        # ── OLD PATH (rollback when .disable_flat_router exists) ────────
        # The code below is the ORIGINAL routing path, unchanged.
        # It runs when .disable_flat_router flag file exists.

        # Step 1d + Step 2 — choose a routing key.
        #
        # ADVISOR MODE (Phase 2.2, hot-swappable): when the feature flag is ON
        # (touch ~/.hermes/bot/.optimizer_advisor_mode  OR
        #  ROUTING_ADVISOR_ENABLED=1) the price-first RoutingOptimizer is
        # consulted FIRST; best_key() is the fallback on any failure. Peak-hour
        # pricing is now the optimizer's job — during z.ai peak (UTC 6-10) it
        # charges z.ai 3x, making ollama_cloud cheaper, so it routes there
        # automatically. best_key() is NEVER removed — it is the fallback on
        # ANY optimizer exception or "no viable provider" result.
        #
        # Flag OFF → behaviour is UNCHANGED: the original peak-hour Ollama
        # pre-check + best_key() cascade runs exactly as before.
        # `peak` is computed once here so downstream (failover chain, logging)
        # always sees a defined value regardless of which branch ran.
        peak = _is_peak_hour()
        if _routing_advisor is not None and _routing_advisor.enabled():
            chosen = None
            try:
                _adv = _routing_advisor.decide(
                    difficulty="medium", estimated_tokens=0)
                # Optimizer may route directly to ollama_cloud (self-hosted,
                # bypasses z.ai). If it does and ollama fails, fall through to
                # best_key() (chosen stays None → failover chain below).
                if _adv.routed_directly_to_ollama and OLLAMA_CLOUD_KEY:
                    response_buffer = bytearray()
                    if self._try_ollama_cloud_any(
                            body, original_model, response_buffer, t0):
                        return
                chosen = _adv.key
                _log_key_decision(
                    chosen_key=chosen or "",
                    reason=("optimizer_advisor:"
                            + (_adv.reason or "price_optimal"))[:120])
            except Exception:
                pass  # advisor must never break routing
            if chosen is None:
                chosen = best_key()
        else:
            # ORIGINAL CASCADE — flag off or advisor module unavailable.
            # Step 1d: Peak-hour routing — consult LiveRouter first (P3.4-fix),
            # then fall through to peak-hour Ollama pre-check.
            if peak:
                _pick, _pick_model, _fb, _fb_model = _consult_live_router(
                    model=original_model,
                    task_type=_tier_to_task_type(tier_hint),
                )
                if _pick:
                    _log_key_decision(
                        chosen_key=_pick,
                        reason=f"live_kalman_failover_{_pick}")
                    response_buffer = bytearray()
                    if _pick in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4") and (OLLAMA_CLOUD_KEY or OLLAMA_CLOUD_KEY_2 or OLLAMA_CLOUD_KEY_4):
                        if self._try_ollama_cloud_any(
                                body, original_model, response_buffer, t0):
                            return
                    elif _pick in EXTERNAL_PROVIDERS or _pick == "deepinfra":
                        if self._try_external_failover(body, original_model,
                                                       response_buffer, t0,
                                                       preferred=_pick):
                            return
                    # LiveRouter pick failed — fall through
            # Peak-hour Ollama pre-check (fallback if LiveRouter disabled/no pick)
            if peak and OLLAMA_CLOUD_KEY:
                response_buffer = bytearray()
                if self._try_ollama_cloud_any(
                        body, original_model, response_buffer, t0):
                    return
            # Step 2: Choose key.
            chosen = best_key()

        # Shadow mode (Phase 2.1, ADR-014): record what the price-first
        # optimizer WOULD have chosen, alongside the live pick. READ-ONLY —
        # never changes `chosen`. In advisor mode the live pick already came
        # from the optimizer, so this logs the agreement (useful monitoring);
        # any failure is swallowed so production is unaffected.
        #
        # T7 / C1 fix (docs/shadow-7d-report.md §3/§6): ALSO compute the
        # LiveRouter's pressure-routing pick so the P6 divergence and 429
        # exit-gate columns get genuine data.  Before this fix the live path
        # called log_decision() (legacy API) which left pressure_provider,
        # actual_cost, divergence, is_429 all NULL — making the exit gate
        # degenerate (passed trivially on empty inputs).  The pressure pick
        # bypasses the kill switch intentionally — that's the point of SHADOW
        # mode (log, don't route).
        if _shadow_logger and _shadow_optimizer and chosen:
            try:
                _sd = _shadow_optimizer.route(difficulty="medium", estimated_tokens=0)
                if _sd:
                    # ── C1: compute LiveRouter pressure pick (best-effort) ──
                    _pr_prov = _pr_mod = _pr_cost = _act_cost = None
                    if _LIVE_ROUTER is not None:
                        try:
                            _pw_s = None
                            with lock:
                                _pw_s = dict(_pace_windows) if _pace_windows else None
                            (_pr_prov, _pr_mod), _ = _LIVE_ROUTER.select_failover(
                                quota_state=_snapshot_quota(),
                                health_state=_snapshot_health(),
                                peak=_is_peak_hour(),
                                pace_windows=_pw_s,
                            )
                            _rates = _converged_rates or {}
                            if _pr_prov:
                                _pr_cost = (_rates.get(_pr_prov)
                                            or _rates.get(str(_pr_prov).replace("zai_", "")))
                            _ll = _shadow_live_label(chosen)
                            _act_cost = (_rates.get(_ll)
                                         or _rates.get(chosen)
                                         or _rates.get(_ll.replace("zai_", "")))
                        except Exception:
                            pass  # pressure pick is best-effort only
                    # ── Log with pressure dimension if available ──
                    if hasattr(_shadow_logger, 'log_decision_with_pressure'):
                        _shadow_logger.log_decision_with_pressure(
                            ts=time.time(),
                            live_provider=_shadow_live_label(chosen),
                            live_model=original_model,
                            shadow_provider=_sd.get("chosen_provider"),
                            shadow_model=_sd.get("chosen_model"),
                            shadow_cost=_sd.get("effective_cost_per_1m"),
                            tokens=0,
                            reason=(_sd.get("reason") or "")[:200],
                            live_cost=_act_cost,
                            quota_regime=_get_ollama_quota_status().get("regime"),
                            pressure_provider=_pr_prov,
                            pressure_model=_pr_mod,
                            pressure_cost=_pr_cost,
                            actual_cost=_act_cost,
                        )
                    else:
                        _shadow_logger.log_decision(
                            ts=time.time(),
                            live_provider=_shadow_live_label(chosen),
                            live_model=original_model,
                            shadow_provider=_sd.get("chosen_provider"),
                            shadow_model=_sd.get("chosen_model"),
                            shadow_cost=_sd.get("effective_cost_per_1m"),
                            tokens=0,
                            reason=(_sd.get("reason") or "")[:200],
                            live_cost=None,
                            quota_regime=_get_ollama_quota_status().get("regime"),
                        )
            except Exception:
                pass  # Shadow mode never blocks production

        # ── Flat router shadow comparison (Phase 1) ──────────────────────
        # Run select_provider() in shadow and log what it WOULD have chosen
        # alongside the best_key() pick. NO routing change — best_key() still
        # drives all routing. This is observability only.
        try:
            from flat_router import shadow_compare as _flat_router_shadow_compare
            _flat_router_shadow_compare(chosen, original_model)
        except Exception:
            pass  # Flat router shadow never blocks production

        # If both z.ai keys exhausted, consult LiveRouter first (P3.4-fix),
        # then fall through to Ollama Cloud / PPQ hardcoded chain.
        if chosen is None:
            # LiveRouter consultation (kill switch checked inside)
            _pick, _pick_model, _fb, _fb_model = _consult_live_router(
                model=original_model,
                task_type=_tier_to_task_type(tier_hint),
            )
            if _pick:
                _log_key_decision(
                    chosen_key=_pick,
                    reason=f"live_kalman_failover_{_pick}")
                response_buffer = bytearray()
                if _pick in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4") and (OLLAMA_CLOUD_KEY or OLLAMA_CLOUD_KEY_2 or OLLAMA_CLOUD_KEY_4):
                    if self._try_ollama_cloud_any(body, original_model, response_buffer, t0):
                        return
                elif _pick in EXTERNAL_PROVIDERS or _pick == "deepinfra":
                    if self._try_external_failover(body, original_model,
                                                   response_buffer, t0,
                                                   preferred=_pick):
                        return
                # LiveRouter pick failed — fall through to hardcoded chain
            response_buffer = bytearray()
            if self._try_ollama_cloud_any(body, original_model, response_buffer, t0):
                return
            # OpenCode Go — flat-rate $10/mo, native glm-5.3, try before per-token
            if OPENCODE_GO_KEY and self._try_opencode_go(body, original_model, response_buffer, t0):
                return
            if self._try_external_failover(body, original_model, response_buffer, t0):
                return
            _record_provider_exhaustion(locals().get("original_model") or "")
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"all providers exhausted, retry later"}')
            return

        # Phase 1.2: LiveRouter returned an external provider (not a z.ai
        # key).  Route to the appropriate external handler.  This ONLY
        # happens when both z.ai keys are exhausted AND the kill switch
        # (.enable_live_routing) is active.  If the external provider fails,
        # fall through to the hardcoded failover chain below.
        if chosen not in KEYS:
            response_buffer = bytearray()
            if chosen in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4") and (OLLAMA_CLOUD_KEY or OLLAMA_CLOUD_KEY_2 or OLLAMA_CLOUD_KEY_4):
                if self._try_ollama_cloud_any(body, original_model, response_buffer, t0):
                    return
            elif chosen in EXTERNAL_PROVIDERS or chosen == "deepinfra":
                # Try the LiveRouter-chosen provider first, then the rest
                if self._try_external_failover(body, original_model,
                                               response_buffer, t0):
                    return
            # LiveRouter provider failed — fall through to hardcoded chain
            response_buffer = bytearray()
            if self._try_ollama_cloud_any(body, original_model, response_buffer, t0):
                return
            if OPENCODE_GO_KEY and self._try_opencode_go(body, original_model, response_buffer, t0):
                return
            if self._try_external_failover(body, original_model, response_buffer, t0):
                return
            _record_provider_exhaustion(locals().get("original_model") or "")
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"all providers exhausted, retry later"}')
            return

        # Step 3: Compute tier for chosen key from Kalman + peak hours + client hint
        model_tier_info = None
        if _select_model_tier is not None and body:
            try:
                model_tier_info = _select_model_tier(chosen, tier_hint if tier_hint else None)
                new_model = model_tier_info.get("model")
                if original_model and new_model and new_model != original_model:
                    body_json = json.loads(body)
                    body_json["model"] = new_model
                    body = json.dumps(body_json).encode()
                    self.headers["Content-Length"] = str(len(body))
            except Exception:
                pass

        # Step 3b: Compression model selection (parallel to tier routing)
        # When the request is a compression call (X-Task-Type: compression or
        # model == "__compress__" sentinel), select the cheapest capable
        # summarizer model based on cost × pressure × benchmarks.
        compression_info = None
        if _select_compression_model is not None and _is_compression_request(self._task_type, original_model):
            try:
                session_ctx = 131072
                compression_info = _select_compression_model(
                    session_id=self._session_id,
                    session_context_length=session_ctx,
                )
                new_model = compression_info.get("model")
                if new_model:
                    body_json = json.loads(body)
                    body_json["model"] = new_model
                    body = json.dumps(body_json).encode()
                    self.headers["Content-Length"] = str(len(body))
            except Exception:
                compression_info = None

        # Step 4: Extract final model (may have been rewritten)
        model = _extract_model(body)

        # Step 5: Log the model decision
        if model_tier_info:
            _log_model_decision(
                key_name=chosen,
                model=model,
                original_model=original_model,
                tier=model_tier_info.get("tier"),
                base_tier=model_tier_info.get("base_tier"),
                hint=tier_hint if tier_hint else None,
                reason=model_tier_info.get("reason"),
                peak=1 if model_tier_info.get("peak") else 0,
                hours_left=model_tier_info.get("hours_left"),
                active_key=chosen,
            )
        elif original_model != model:
            _log_model_decision(
                key_name=chosen,
                model=model,
                original_model=original_model,
                tier="client",
                base_tier="client",
                hint=tier_hint if tier_hint else None,
                reason=f"client X-Model-Tier={tier_hint}",
                peak=0,
                active_key=chosen,
            )

        if compression_info:
            _log_model_decision(
                key_name=chosen,
                model=model,
                original_model=original_model,
                tier="compression",
                base_tier="compression",
                hint=None,
                reason=compression_info.get("reason"),
                peak=0,
                active_key=chosen,
            )

        order = [chosen] + [n for n in KEYS if n != chosen]
        # Never try manually-disabled keys (operator touched
        # ~/.hermes/bot/.key_disabled_<name>). best_key() Phase 4 already steers
        # the *initial* choice away from them via _is_key_healthy; this filter
        # also drops them from the retry fallback list so the loop skips them
        # entirely. If every key is disabled, `order` empties and the request
        # falls through to Ollama Cloud / external failover (correct behaviour).
        order = [n for n in order if not _is_manually_disabled(n)]

        response_buffer = bytearray()
        key_used: str | None = None
        status_code = None
        error_text = None
        try:
            for attempt, name in enumerate(order):
                key_used = name
                key = KEYS[name]
                try:
                    path = self.path
                    # Strip /v1 prefix (OpenAI SDK sends /v1/chat/completions but
                    # the z.ai v4 base URL already contains the API version).
                    if path.startswith("/v1/"):
                        path = path[3:]
                    # Only proxy /chat/completions to z.ai.  Non-chat paths
                    # (model listings, Ollama API probes, version checks) get
                    # a fast local 404 — sending them to z.ai wastes quota
                    # and triggers Hermes fallback retries that burn PPQ.
                    if not path.endswith("/chat/completions"):
                        self.send_response(404)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(b'{"error":"only /chat/completions is proxied"}')
                        return
                    url = UPSTREAM + path
                    hdrs = {k: v for k, v in self.headers.items()
                            if k.lower() not in ("host", "authorization", "connection", "content-length")}
                    hdrs["Authorization"] = f"Bearer {key}"
                    hdrs["Content-Type"] = "application/json"
                    req = urllib.request.Request(url, data=body, method=self.command, headers=hdrs)
                    with urllib.request.urlopen(req, timeout=_upstream_timeout()) as resp:
                        status_code = resp.status
                        # Buffer full response before sending — allows
                        # empty-response detection for key health tracking.
                        full_body = resp.read()

                        # Check for empty or error response
                        resp_text = full_body.decode('utf-8', errors='ignore').strip()
                        is_empty = (
                            not resp_text
                            or resp_text == "data: [DONE]"
                        )

                        # Parse JSON to check content field
                        is_error_response = False
                        is_truncated = False  # finish_reason=length (ran out of tokens)
                        if not is_empty:
                            try:
                                resp_json = json.loads(resp_text)
                                # Check for error response (quota exhausted, etc.)
                                if "error" in resp_json and "choices" not in resp_json:
                                    is_error_response = True
                                else:
                                    choices = resp_json.get("choices", [])
                                    if choices:
                                        msg_obj = choices[0].get("message", {})
                                        content = msg_obj.get("content", "")
                                        finish_reason = choices[0].get("finish_reason", "")
                                        if finish_reason == "length":
                                            is_truncated = True
                                        if not content or not content.strip():
                                            # Content is empty — check if reasoning
                                            # has value we can use instead
                                            # FIX-1 (2026-09-02): also accept the
                                            # ollama/neuralwatt field name "reasoning"
                                            # (z.ai uses "reasoning_content").
                                            reasoning = (msg_obj.get("reasoning_content")
                                                         or msg_obj.get("reasoning") or "")
                                            if isinstance(reasoning, str) and reasoning.strip():
                                                # Inject reasoning as content so
                                                # the tokens aren't wasted
                                                msg_obj["content"] = reasoning
                                                full_body = json.dumps(resp_json).encode()
                                                is_empty = False
                                            else:
                                                is_empty = True
                            except Exception:
                                pass

                        if is_error_response:
                            # Error responses are transient (model overload,
                            # internal errors) — NOT quota issues. Only 429
                            # should block a key. Failover this request only.
                            continue

                        if is_empty:
                            # Content AND reasoning both empty — key produced nothing.
                            # Try external failover for THIS request only.
                            # Do NOT mark key as exhausted (it might work next time).
                            if self._try_external_failover(body, model, response_buffer, t0):
                                return
                            continue  # try next key

                        # Garbage-output check (pass-through, fail-open):
                        # strike + ledger for market-based backoff.
                        _garbage_check(name, model, bytes(full_body),
                                       request_body=body,
                                       duration_ms=int((time.time() - t0) * 1000))

                        # Non-empty response — send to client
                        _mark_key_healthy(name)
                        status_code = resp.status
                        try:
                            self.send_response(resp.status)
                            for h, v in resp.headers.items():
                                # See _try_zai_key: full_body may have been
                                # rewritten (reasoning injected into content), so
                                # the upstream content-length is stale and must
                                # not be forwarded.
                                if h.lower() not in ("transfer-encoding",
                                                     "connection",
                                                     "content-length"):
                                    self.send_header(h, v)
                            # S2b (t_4dfaf0d5): surface the silent rewrite —
                            # shadow observability, rewrite behavior unchanged.
                            for _ph, _pv in self._pressure_headers(
                                    original_model, model, model_tier_info):
                                self.send_header(_ph, _pv)
                            if is_truncated:
                                self.send_header("X-Response-Truncated", "true")
                            self.send_header("Content-Length", str(len(full_body)))
                            self.end_headers()
                            response_buffer.extend(full_body)
                            self.wfile.write(full_body)
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError) as _ce:
                            # Client vanished mid-stream — the upstream
                            # succeeded, so the key stays healthy and must
                            # NOT be marked failed (nor retried elsewhere).
                            # Truthful api_calls row: upstream status + a
                            # client-disconnect note instead of a fake 502.
                            error_text = f"client disconnect: {_ce.__class__.__name__}"
                            return
                        # Success — reset the Kalman consecutive-429 streak.
                        if _rate_limit_predictor is not None:
                            _rate_limit_predictor.record_success()
                        return
                except urllib.error.HTTPError as e:
                    # Classify the failure by HTTP status to arm the correct
                    # circuit-breaker backoff (req 2 — dead-key detection):
                    #   429              → exhausted (exponential 2→60s)
                    #   401/403          → dead key  (flat 1h)
                    #   500/502/503/504  → server err (flat 30s)
                    _body_403 = b""
                    if e.code == 429:
                        _mark_key_exhausted(name)
                    elif e.code in (401, 403):
                        # Distinguish 403-quota-exhaustion from 403-auth-revocation.
                        # z.ai returns 403 (not 429) when the weekly quota is
                        # exhausted — this is TRANSIENT (recovers on window
                        # reset), not a dead key. Parse the body for keywords.
                        _body_403 = b""
                        try:
                            _body_403 = e.read()
                        except Exception:
                            pass
                        _body_403_lower = _body_403.decode(errors="ignore").lower()
                        if any(_kw in _body_403_lower for _kw in
                               ("quota", "exhaust", "limit", "rate", "exceed",
                                "insufficient", "weekly", "session")):
                            _mark_key_exhausted(name)
                        else:
                            _mark_key_dead(name)
                    elif e.code in (500, 502, 503, 504):
                        _mark_key_server_error(name)
                    if _is_retryable_error(e):
                        if _attempt_retry(e, attempt, name, t0, order):
                            continue
                    # z.ai failure — try external failover before giving up
                    # Include 429 (rate limit) since z.ai returns 429 when exhausted
                    if e.code in (401, 403, 429) and self._try_external_failover(body, model, response_buffer, t0):
                        return
                    # Non-retryable error
                    status_code = e.code
                    error_text = f"HTTPError {e.code}"
                    # 403 body was already read during classification above;
                    # reuse it instead of calling e.read() again (which returns b"").
                    if e.code in (401, 403) and _body_403:
                        body_err = _body_403
                    else:
                        body_err = e.read()
                    response_buffer.extend(body_err)
                    self.send_response(e.code)
                    self.end_headers()
                    self.wfile.write(body_err)
                    return
                except Exception as e:
                    if _is_retryable_error(e):
                        if _attempt_retry(e, attempt, name, t0, order):
                            continue
                    # Non-retryable error. A timeout / connection failure IS
                    # an upstream server-side failure: mark the key so the
                    # anomaly trail (and the recent_503 gate) sees the burst
                    # class that previously surfaced only as client 502s with
                    # zero anomaly rows (t_8e2673cd, 2026-08-15 read timeouts).
                    _mark_key_server_error(name)
                    status_code = 502
                    error_text = f"proxy error: {e}"
                    msg = f"proxy error: {e}".encode()
                    response_buffer.extend(msg)
                    self.send_response(status_code)
                    self.end_headers()
                    self.wfile.write(msg)
                    return

            # Phase 1.2 LIVE ROUTER — retry-loop terminal fallback (P3.4 Fix 1).
            # When BOTH z.ai keys 429-exhaust DURING the retry loop, best_key()'s
            # initial pick already returned a key (its health cache lagged the
            # real 429), so the Phase 5 gate inside best_key() never fired. This
            # is the production path that previously bypassed LiveRouter (841
            # dual-exhaustion events/2h, 0 live events). Consult LiveRouter HERE
            # and route its pick before the hardcoded ollama->external chain.
            # Kill switch + safe fallthrough live inside _consult_live_router;
            # on any failure / no pick we fall through to the chain below.
            _pick, _pick_model, _fb, _fb_model = _consult_live_router(
                model=original_model,
                task_type=_tier_to_task_type(tier_hint),
            )
            if _pick:
                _log_key_decision(
                    chosen_key=_pick,
                    reason=f"live_kalman_failover_{_pick}")
                response_buffer = bytearray()
                if _pick in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4") and (OLLAMA_CLOUD_KEY or OLLAMA_CLOUD_KEY_2 or OLLAMA_CLOUD_KEY_4):
                    if self._try_ollama_cloud_any(body, model, response_buffer, t0):
                        return
                elif _pick in EXTERNAL_PROVIDERS:
                    if self._try_external_failover(body, model,
                                                   response_buffer, t0,
                                                   preferred=_pick):
                        return
                # LiveRouter pick failed (or was a z.ai key) — fall through to
                # the hardcoded chain below (safe fallback, criterion 4).

            # All z.ai keys exhausted — try Ollama Cloud (primary, not failover)
            if not peak and OLLAMA_CLOUD_KEY:
                if self._try_ollama_cloud_any(body, model, response_buffer, t0):
                    return

            # All primary providers exhausted — try paid failover (PPQ/OpenRouter)
            if self._try_external_failover(body, model, response_buffer, t0):
                return

            # All providers failed
            _record_provider_exhaustion(locals().get("original_model") or "")
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"all providers exhausted, retry later"}')
            return
        finally:
            usage = _parse_usage(bytes(response_buffer))
            suffix = None
            if key_used and KEYS.get(key_used):
                suffix = KEYS[key_used][-4:]
            # RP-2: extract real cost (flat-rate $0 for ours/friend z.ai keys)
            _zai_tokens = int(usage.get("total_tokens") or 0)
            _zai_cost, _zai_cost_src = _extract_cost(
                key_used, bytes(response_buffer), _zai_tokens)
            # T4: cached-token split — how many prompt tokens came from the
            # upstream prompt cache (persisted for cost analytics). Always 0
            # when the provider didn't report the split.
            _zai_cached = _extract_cache_read_tokens(usage)
            _log_api_call(
                key_name=key_used, key_suffix=suffix, model=model,
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
                total_tokens=_zai_tokens,
                tier="zai", status_code=status_code, error=error_text,
                duration_ms=int((time.time() - t0) * 1000),
                cost_usd=_zai_cost, cost_source=_zai_cost_src,
                session_id=getattr(self, "_session_id", None),
                task_type=getattr(self, "_task_type", None),
                cached_tokens=_zai_cached,
            )
            if not getattr(self, '_spend_recorded', False):
                _record_spend(key_used, model, _zai_tokens)

            # ── Provider telemetry (Phase 2.5.1) ─────────────────────────────
            # One row per request: success/fail, latency, token-mismatch.
            # NEVER raises — telemetry failure is silent and must never break
            # request handling.  Wrapped in its own try/except (the function
            # itself also swallows errors, so this is belt-and-suspenders).
            try:
                _latency_ms = int((time.time() - t0) * 1000)
                # Use completion_tokens — NOT total_tokens — for the audit.
                # `actual_tokens` is estimated from len(response_buffer)//4,
                # and the response buffer contains ONLY the completion content
                # (the prompt is never echoed back).  Comparing total_tokens
                # (prompt+completion) against a completion-only estimate always
                # looks like a >20% over-billing gap whenever the prompt is
                # non-trivial, producing false-positive billing-mismatch alerts.
                # (Phase 2.5.4 false-positive fix.)
                _billed = int(usage.get("completion_tokens") or 0)
                _resp_buf = bytes(response_buffer)
                # Classify the upstream response for telemetry. Extracted to
                # _classify_response() (testable; mirrors _parse_usage's SSE
                # handling) so genuine HTTP/network errors are reported with
                # their real error_text instead of a generic 'parse_error'.
                _resp_received, _resp_valid, _err_type = _classify_response(
                    _resp_buf, error_text)
                # Estimate actual tokens + detect billing mismatch (Phase 2.5.4).
                # Uses the unit-tested audit_token_count from src/token_audit.py
                # (with a never-raising fallback stub if the import failed).
                # Token audit NEVER blocks request handling — _audit_token_count
                # swallows all errors internally.
                _actual, _mismatch, _mm_rate = _audit_token_count(_billed, _resp_buf)
                if _mismatch:
                    # Quality signal: feed mismatch_rate into CPVO via the
                    # token_mismatch telemetry column. Warn loudly — a large
                    # billed-vs-actual gap on the COMPLETION content is a
                    # billing-fraud / silent-downgrade signal worth
                    # investigating.  (Note: total_tokens is intentionally NOT
                    # used here — see the comment at the _billed assignment
                    # above — because the response buffer holds completion text
                    # only, so completion_tokens is the correct comparison basis.)
                    print(
                        f"[telemetry] token billing mismatch (completion): "
                        f"provider={key_used or 'unknown'} "
                        f"billed={_billed} actual~={_actual} "
                        f"gap={_mm_rate:.0%}",
                        flush=True,
                    )
                _log_provider_telemetry(
                    conn=_usage_db(),
                    provider=key_used or "unknown",
                    response_received=_resp_received,
                    response_valid=_resp_valid,
                    latency_ms=_latency_ms,
                    error_type=_err_type,
                    billed_tokens=_billed,
                    actual_tokens=_actual,
                    token_mismatch=_mismatch,
                    model=model,
                )
            except Exception:
                pass

            # ── Shadow mode: log optimizer decision alongside live pick ────
            # Read-only comparison. NEVER affects routing. Wrapped so any
            # shadow failure cannot break the proxied request.
            if _shadow_hook is not None:
                try:
                    _shadow_hook.compare(
                        live_provider=key_used,
                        live_model=model,
                        tokens=int(usage.get("total_tokens") or 0),
                        quota_state=_snapshot_quota(),
                        health_state=_snapshot_health(),
                        peak=peak if 'peak' in dir() else False,
                    )
                except Exception:
                    pass

            # ── Phase 2.3: Live consumption tracking ──────────────────────
            # Feed completed request token count to LiveRouter's Kalman
            # filters. Wrapped in try/except — NEVER breaks request handling.
            # record_request updates the ConsumptionKalman for the provider
            # that served this request, keeping burn-rate predictions fresh.
            if _LIVE_ROUTER is not None:
                try:
                    total_tokens = int(usage.get("total_tokens") or 0)
                    _LIVE_ROUTER.record_request(
                        provider=key_used if key_used else "unknown",
                        tokens=total_tokens,
                    )
                except Exception:
                    pass  # recording must never break production

    def do_POST(self):
        if not self._route_auth_gate():
            return
        self._proxy()

    def do_PUT(self):
        if not self._route_auth_gate():
            return
        self._proxy()

    def do_DELETE(self):
        if not self._route_auth_gate():
            return
        self._proxy()

    def do_PATCH(self):
        if not self._route_auth_gate():
            return
        self._proxy()

    def do_GET(self):
        if not self._route_auth_gate():
            return
        if self.path == "/v1/pricing" or self.path.startswith("/v1/pricing?"):
            # CG-2 price-exposure feed (plan v2.1 §2.1). Read-only snapshot.
            # ?model= filters flat-tier catalog rates; ?horizon_min= appends a
            # forecast horizon for task-duration pricing.
            self.close_connection = True
            try:
                from urllib.parse import urlsplit, parse_qs
                qs = parse_qs(urlsplit(self.path).query)
                _model = qs.get("model", [None])[0]
                _h = qs.get("horizon_min", [None])[0]
                _horizon = int(_h) if _h is not None and str(_h).lstrip("-").isdigit() else None
                result = _build_v1_pricing(model=_model, horizon_min=_horizon)
                payload = json.dumps(result, indent=2).encode()
            except Exception as e:
                payload = json.dumps(
                    {"error": str(e), "hint": "v1/pricing endpoint failed"},
                    indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/quota":
            with lock:
                data = {}
                for n, v in quota_cache.items():
                    wins = v[0]
                    lckd, lwin, lpct, lthr = is_key_locked(n, wins)
                    data[n] = {
                        "windows": wins,
                        "locked": lckd,
                        "locked_window": lwin,
                        "locked_pct": lpct,
                        "locked_threshold": lthr,
                        "max_pct": _max_pct(wins),
                        "age_s": int(time.time() - v[1]),
                    }
                data["active"] = _best_unlocked()[0]
                data["proactive_cooldown"] = {
                    "switched_to": _proactive_switch_state["key"],
                    "active": time.time() < _proactive_switch_state["until"],
                    "expires_in_s": max(0, int(_proactive_switch_state["until"] - time.time())),
                }
            # Predictions: cache-ONLY (never triggers a fetch → no self-HTTP
            # recursion deadlock).  The background _refresh_loop keeps these warm.
            for n in KEYS:
                if n in data:
                    data[n]["predictions"] = _get_cached_predictions(n)
            # Ollama Cloud quota from tracker (EUv2-5)
            _sq = _snapshot_quota()
            data["ollama_cloud"] = _sq.get("ollama_cloud", {})
            data["ollama_cloud_2"] = _sq.get("ollama_cloud_2", {})
            data["ollama_cloud_4"] = _sq.get("ollama_cloud_4", {})
            data["opencode_go"] = _sq.get("opencode_go", {})
            data["neuralwatt"] = _sq.get("neuralwatt", {})
            payload = json.dumps(data, indent=2).encode()
            self.close_connection = True   # honor the Connection: close header below
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/pressure" or self.path.startswith("/pressure?"):
            # Pressure FSM observability (S2b, t_4dfaf0d5) — band state,
            # mode, kill-switch status and last shadow decisions.
            # ?limit=N clamps to [1,100]; anything invalid -> 20.
            self.close_connection = True
            limit = 20
            try:
                from urllib.parse import urlsplit, parse_qs
                _q = parse_qs(urlsplit(self.path).query)
                _n = int(_q.get("limit", [""])[0])
                limit = 20 if _n < 1 else (100 if _n > 100 else _n)
            except Exception:
                pass
            try:
                payload = json.dumps(
                    self._pressure_tracker_snapshot(limit=limit),
                    indent=2).encode()
            except Exception as e:
                payload = json.dumps(
                    {"error": str(e), "hint": "pressure FSM snapshot failed"}
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/health":
            self.close_connection = True   # honor the Connection: close header below
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"ok")
        elif self.path == "/kalman-pricing":
            # Kalman-aware pricing feed for routstrd (read-only).
            # Returns effective prices per z.ai key + PPQ, computed from
            # the same Kalman state the dispatch_gate uses.  See
            # IMPL-SPEC-kalman-pricing-feed.md.
            #
            # Uses the shared _build_kalman_pricing_json() function so the
            # endpoint and the Nostr publisher always emit identical data.
            self.close_connection = True
            try:
                result = _build_kalman_pricing_json()
                payload = json.dumps(result, indent=2).encode()
            except Exception as e:
                payload = json.dumps(
                    {"error": str(e), "hint": "kalman-pricing endpoint failed"},
                    indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/tier":
            # Current recommended model tier (for dispatch gate queries)
            # Supports ?urgency=urgent|standard|background query parameter
            self.close_connection = True
            try:
                from urllib.parse import urlparse, parse_qs
                qs = parse_qs(urlparse(self.path).query)
                urgency = qs.get("urgency", ["standard"])[0]
                # GAP C (2026-09-04): re-point /tier off best_key() to the flat
                # router's top candidate. select_provider() picks the cheapest
                # healthy provider for the representative model (glm-5.2, the
                # manager default); its top candidate becomes active_key. The
                # response shape (active_key / quota_pct) is unchanged. best_key()
                # remains as the fallback when the flat router is unavailable or
                # raises (it is removed in Phase 1).
                chosen = None
                try:
                    from flat_router import select_provider as _tier_sp
                    _tier_cands = _tier_sp(model="glm-5.2")
                    _tier_top = next(
                        (c for c in _tier_cands if c.name != "fallback"), None)
                    if _tier_top is not None:
                        chosen = _tier_top.name
                except Exception:
                    chosen = None
                if chosen is None:
                    chosen = best_key()
                if _select_model_tier is not None:
                    info = _select_model_tier(chosen, None, urgency)
                else:
                    # Tier router is disabled — model selection is profile-level
                    # (each profile sets its own model in config.yaml). The proxy
                    # passes through whatever model the profile requests.
                    info = {"tier": "disabled", "model": "profile-level",
                            "reason": "model selection is profile-level, proxy passes through"}
                info["active_key"] = chosen
                info["quota_pct"] = {n: _max_pct(v[0]) for n, v in quota_cache.items()}
            except Exception as e:
                info = {"tier": "error", "reason": str(e)}
            payload = json.dumps(info, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path.startswith("/v1/route_quote"):
            # Read-only per-model lane quote (2026-10-12). Exposes the flat
            # router's candidate list for ONE model — {lane, model,
            # effective_cost, reason} — with NO inference and NO dispatch, so the
            # price-viz can compare the SAME model across providers
            # apples-to-apples against realized cost. ?model=<id> required.
            self.close_connection = True
            from urllib.parse import urlsplit, parse_qs
            try:
                qs = parse_qs(urlsplit(self.path).query)
                _m = (qs.get("model", [""])[0] or "").strip()
                if not _m:
                    result = {"error": "missing ?model=", "candidates": []}
                else:
                    from flat_router import select_provider, canonicalize_model
                    cands = select_provider(_m, task_type="coding") or []
                    cands_out = []
                    for c in cands:
                        try:
                            _ec = float(getattr(c, "effective_cost", float("inf")))
                            cands_out.append({
                                "lane": getattr(c, "name", None),
                                "model": getattr(c, "model", None),
                                "effective_cost": (
                                    None if _ec == float("inf") else round(_ec, 8)),
                                "reason": getattr(c, "reason", "") or "",
                            })
                        except Exception:
                            continue
                    result = {"model": _m,
                              "canonical": canonicalize_model(_m),
                              "candidates": cands_out}
            except Exception as e:
                result = {"error": str(e), "candidates": []}
            payload = json.dumps(result, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path.startswith("/v1/route/last"):
            # Route/cost visibility for the most recent completion (2026-12-24).
            self.close_connection = True
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            _sess = (qs.get("session", [""])[0] or "").strip() or None
            try:
                try:
                    from src.route_visibility import latest_route as _latest_route
                except Exception:
                    from route_visibility import latest_route as _latest_route
                result = _latest_route(str(USAGE_DB), session=_sess)
            except Exception as e:
                result = {"ok": False, "error": str(e)}
            payload = json.dumps(result, indent=2, default=str).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path.startswith("/route"):
            # Full routing decision endpoint (Kalman + costs + difficulty)
            self.close_connection = True
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            tokens = int(qs.get("tokens", ["0"])[0])
            difficulty = qs.get("difficulty", ["medium"])[0]
            try:
                sys.path.insert(0, os.path.dirname(__file__))
                from burn_predictor import route_request
                decision = route_request(estimated_tokens=tokens, difficulty=difficulty)
            except Exception as e:
                decision = {"error": str(e)}
            payload = json.dumps(decision, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path.startswith("/v1/dispatch_gate"):
            # Dispatch gate — should this job run now?
            # Three-dimension Kalman-gated decision (no SQLite reads):
            #   D1 hardware availability (binary) → D2 quota sufficiency
            #   (hardware-scaled safety margin + flash downgrade) → D3 price
            #   (scarcity override when hardware present).  See
            #   IMPL-SPEC-kalman-dispatch-gate.md (v2) + src/dispatch_gate.py.
            self.close_connection = True
            from urllib.parse import urlparse, parse_qs
            # NOTE: do NOT `from datetime import datetime, timezone` here.
            # A local import anywhere in do_GET makes `datetime` a local name
            # for the WHOLE method scope, so branches that use it without
            # binding it first (e.g. /spend at datetime.now(timezone.utc))
            # raise UnboundLocalError → HTTP 500. The module-level import
            # (top of file) already provides datetime/timezone.
            try:
                qs = parse_qs(urlparse(self.path).query)
                estimated_tokens = int(qs.get("estimated_tokens", ["0"])[0])
                task_type = qs.get("task_type", ["coding"])[0]
                urgency = qs.get("urgency", ["standard"])[0]
                hardware_req = qs.get("hardware_req", ["none"])[0]
                task_subtype = qs.get("task_subtype", [None])[0]
                # WS3: optional capability-driven inputs. board/task_id read the
                # async classification cache; task_class/priority can be passed
                # explicitly by the dispatcher.
                task_class = qs.get("task_class", [None])[0]
                priority = qs.get("priority", ["normal"])[0]
                board = qs.get("board", [None])[0]
                task_id = qs.get("task_id", [None])[0]
                try:
                    projected_context = int(qs.get("projected_context", ["0"])[0] or 0)
                except (TypeError, ValueError):
                    projected_context = 0

                peak, peak_mult = _zai_peak_schedule()
                quota_snap = _snapshot_quota()
                health_snap = _snapshot_health()

                # 1. Gather primary candidates (ours/friend) for BOTH the gate
                #    and the legacy recommended_provider / downgrade_chain fields.
                candidates = []
                gate_quota = {}
                for key in ("ours", "friend"):
                    if not health_snap.get(key):
                        gate_quota[key] = {"used_pct": 100.0, "remaining": 0.0, "healthy": False}
                        continue
                    q = quota_snap.get(key, {})
                    remaining = q.get("remaining", 0)
                    gate_quota[key] = {
                        "used_pct": q.get("used_pct", 0.0),
                        "remaining": remaining,
                        "healthy": True,
                    }
                    if remaining >= estimated_tokens:
                        base = (_converged_rates or {}).get(key)
                        if base is None:
                            base = _rpt_rate(key)
                        eff = base * _KEY_COST_MULTIPLIER.get(key, 1.0) * peak_mult
                        candidates.append({
                            "provider": key,
                            "price_per_m": eff,
                            "remaining": remaining,
                            "used_pct": q.get("used_pct", 0.0),
                        })
                # Flat-rate lanes (ollama_cloud + its shards) — BYPASS the quota
                # margin gate (no exhaustion risk). Tracked separately so they can
                # act as the fallback when the primary-key gate holds. Include ALL
                # healthy shards: a single shard's momentary probe dip must not
                # force a hard hold when other free flat lanes are serving
                # (2026-09-17: target_workers hit 0 while flat lanes were live).
                flat_candidates = []
                for _fp in sorted(health_snap or {}):
                    _fpn = str(_fp)
                    # Non-keyed lanes only: the two z.ai keys ('ours'/'friend')
                    # are the ones this quota gate is predicting exhaustion for,
                    # so they must not be their own fallback.
                    if _fpn in ("ours", "friend"):
                        continue
                    if not health_snap.get(_fp):
                        continue
                    # Capacity-aware: a healthy-but-DRAINED lane is not a usable
                    # fallback. Dispatching onto it just 503s the worker (the
                    # neuralwatt/opencode_go drain burnt worker slots, 2026-09-17).
                    _rem = quota_snap.get(_fp, {}).get("remaining", 999999999)
                    try:
                        if float(_rem) <= 0:
                            continue
                    except (TypeError, ValueError):
                        pass
                    _base = (_converged_rates or {}).get(_fp)
                    if _base is None:
                        _base = _rpt_rate(_fp)
                    _eff = _base * _KEY_COST_MULTIPLIER.get(_fp, 1.0) * peak_mult
                    if _eff != _eff:          # NaN-safe (no math import needed)
                        _eff = 0.0
                    flat_candidates.append({
                        "provider": _fp,
                        "price_per_m": _eff,
                        "remaining": _rem,
                        "used_pct": 0.0,
                    })
                candidates.sort(key=lambda c: c["price_per_m"])
                flat_candidates.sort(key=lambda c: c["price_per_m"])
                all_candidates = candidates + flat_candidates

                # 2. Cached burn-rate predictions (cache-only → never fetches).
                burn_rate = {}
                hours_until = {}
                for key in ("ours", "friend"):
                    preds = _get_cached_predictions(key)
                    exhaust = _will_exhaust(preds)
                    burn_rate[key] = (exhaust or {}).get("burn_rate_pct_per_hour", 0.0) or 0.0
                    hours_until[key] = (exhaust or {}).get("exhausts_in_hours", 999)

                # 3. Hardware probe (Dimension 1) — only when hardware_req != none.
                hw_state = _probe_hardware(hardware_req)

                # 3b. Reachability set (2026-09-20): a lane whose effective price
                #     is non-finite (priced to +inf by the router) is NOT
                #     reachable, even if the z.ai subscription key still reports
                #     quota headroom. The gate must not recommend an unreachable
                #     model (glm-5.2 with a priced-out z.ai pool just 503s).
                def _finite(v):
                    try:
                        return v == v and abs(float(v)) != float("inf")
                    except (TypeError, ValueError):
                        return False

                reachable_providers = frozenset(
                    c["provider"] for c in all_candidates if _finite(c.get("price_per_m"))
                )

                # 3c. Market quote (2026-09-28): the router's price is the
                #     decision. The cheapest reachable lane across the task's
                #     model family is quoted from flat_router, so a drained z.ai
                #     key (priced +inf, D-138) can never hold the board while a
                #     healthy deepseek/ollama lane is affordable. The runtime
                #     flag restores the legacy z.ai quota path (rollback).
                price_gate_on = not (
                    Path.home() / ".hermes" / "bot" / ".disable_price_dispatch_gate"
                ).exists()
                _models: list[str] = []
                _tc_name = task_class or _TASK_CLASS_BY_TYPE.get(task_type)
                _tc_row = None
                market = None
                budget_cfg = _load_dispatch_budget()
                if price_gate_on:
                    try:
                        import flat_router as _fr_quote
                        # Cache lookup is a read-only indexed query; the
                        # classifier is never called here. A miss/stale row
                        # falls through to the deterministic task_type map.
                        if not task_class and board and task_id and _lookup_task_class:
                            try:
                                _tc_row = _lookup_task_class(board, task_id)
                            except Exception:
                                _tc_row = None
                            if _tc_row:
                                _tc_name = _tc_row.get("task_class") or _tc_name
                                try:
                                    projected_context = int(
                                        _tc_row.get("projected_context_tokens")
                                        or projected_context)
                                except (TypeError, ValueError):
                                    pass
                        _floor = {}
                        try:
                            _qf = _load_dispatch_quality_floor()
                            _floor = _qf.get(
                                _URGENCY_BUCKET.get(str(urgency).lower(), "soon")
                            ) or {}
                        except Exception:
                            _floor = {}
                        if _tc_name and _models_for_task:
                            try:
                                _cap_models = _models_for_task(
                                    _load_dispatch_benchmarks(),
                                    _load_dispatch_tiers(), _tc_name,
                                    projected_context_tokens=projected_context,
                                    priority=priority,
                                    quality_floor=_floor)
                            except Exception:
                                _cap_models = []
                            if _cap_models:
                                _models.extend(_cap_models)
                        # Legacy profile + configured fallbacks are a safety net
                        # when the benchmark registry is empty/unavailable.
                        if _dg_resolve_profile is not None:
                            _pm = _dg_resolve_profile(task_type).get("model")
                            if _pm and _pm not in _models:
                                _models.append(_pm)
                        for _m in (_DG_MODEL_FALLBACKS or ()):
                            if _m not in _models:
                                _models.append(_m)
                        market = _fr_quote.quote_for_models(_models)
                    except Exception:
                        market = None

                # 4. Run the three-dimension gate (src/dispatch_gate.py).
                if _evaluate_dispatch is not None:
                    gate = _evaluate_dispatch(
                        estimated_tokens=estimated_tokens,
                        task_type=task_type,
                        hardware_req=hardware_req,
                        task_subtype=task_subtype,
                        quota=gate_quota,
                        burn_rate_pct_per_hour=burn_rate,
                        converged_rates=(_converged_rates or {"ours": 0.001, "friend": 0.001}),
                        is_peak=peak,
                        peak_mult=peak_mult,
                        hardware_state=hw_state,
                        reachable_providers=reachable_providers,
                        market=market,
                        urgency=urgency,
                        budget=budget_cfg,
                    )
                else:
                    # Module unavailable — coarse decision, but the HARDWARE
                    # GATE (D1) must stay FAIL-CLOSED.  Without the real
                    # module we cannot safely confirm a board/DQ05, so default
                    # to *unavailable* unless the probed hw_state actually
                    # confirms presence+free.  This mirrors
                    # src/dispatch_gate._hardware_available so a board-required
                    # task can never dispatch on ollama_cloud (flat-rate path
                    # below also checks gate["hardware"]["available"]).
                    _hws = hw_state or {}
                    _lock_free = _hws.get("lock_status") == "free"
                    _hw_avail = (
                        hardware_req == "none"
                        or (hardware_req == "board"
                            and _hws.get("board_present") and _lock_free)
                        or (hardware_req == "dual_board"
                            and _hws.get("board_count", 0) >= 2 and _lock_free)
                        or (hardware_req == "node-b"
                            and _hws.get("node-b_reachable"))
                    )
                    gate = {
                        "can_dispatch": bool(candidates) and _hw_avail,
                        "reason": "dispatch_gate module unavailable; coarse check",
                        "recommended_model": (candidates[0] and "glm-5.2") if candidates else None,
                        "effective_price_per_m": round(candidates[0]["price_per_m"], 6) if candidates else None,
                        "predicted_cost": None,
                        "hours_until_exhaustion": {k: hours_until[k] for k in ("ours", "friend")},
                        "quota_used_pct": {k: round(gate_quota[k]["used_pct"], 1) for k in ("ours", "friend")},
                        "burn_rate_pct_per_hour": {k: round(burn_rate[k], 1) for k in ("ours", "friend")},
                        "is_peak_hour": peak, "peak_multiplier": peak_mult,
                        "scarcity_factor": 1.0, "downgraded": False,
                        "scarcity_override": False,
                        "hardware": {"required": hardware_req, "available": _hw_avail},
                        "task_budget": estimated_tokens, "safety_margin": 2.0,
                    }

                if isinstance(gate, dict):
                    gate["task_class"] = _tc_name
                    gate["candidate_set"] = _models
                    gate["classification_source"] = (
                        "cache" if _tc_row else
                        ("request" if task_class else "task_type_map"))

                # 5. Flat-rate fallback: gate held on QUOTA (primary keys tight)
                #    but a flat-rate provider is available → dispatch anyway (no
                #    quota risk).  Does NOT apply to hardware holds — a task that
                #    needs a board/DQ05 cannot run on a flat-rate LLM provider.
                recommended_provider = all_candidates[0]["provider"] if all_candidates else None
                if gate.get("chosen_provider"):
                    recommended_provider = gate["chosen_provider"]
                hw_avail = gate.get("hardware", {}).get("available", True)
                # The coarse flat-rate override is a LEGACY-path safety net only.
                # When the price gate is on, the market quote (which already
                # includes every flat-rate shard at its true price) and the
                # task's ceiling are authoritative — overriding here would let a
                # task jump its ceiling.
                if market is None and not gate["can_dispatch"] and flat_candidates and hw_avail:
                    fc = flat_candidates[0]
                    gate["can_dispatch"] = True
                    gate["downgraded"] = True
                    gate["recommended_model"] = "deepseek/deepseek-flash"
                    gate["reason"] = ("primary keys tight (gate hold); dispatching "
                                      "on flat-rate " + fc["provider"])
                    _ep = fc["price_per_m"]
                    gate["effective_price_per_m"] = round(_ep, 6) if _ep == _ep else None
                    recommended_provider = fc["provider"]
                elif market is None and not gate["can_dispatch"] and hw_avail and not candidates:
                    # No keyed lane has headroom AND no non-keyed lane has
                    # capacity: a genuine *capacity* hold. Distinguish it from
                    # the predictive key-exhaustion reason so operators can tell
                    # "wait for reset / add budget" apart from a routing bug.
                    gate["reason"] = ("all lanes exhausted (capacity): no provider "
                                      "has remaining headroom")

                # 6. Legacy fields (kept for backward compatibility — ADDITIVE).
                # Urgency-tier model selection incl. the new spec task types.
                # Source of truth is the module-level TASK_TYPE_MODELS so the
                # registry audit can ratchet every literal to a model declared
                # by >=1 lane (t_a8866a04 — these used to name the phantoms
                # glm-4.5-flash / glm-4.5-air / glm-4.5).
                tt = task_type if task_type in TASK_TYPE_MODELS else "coding"
                chain = []
                for tier in ("high", "standard", "low"):
                    m = TASK_TYPE_MODELS[tt][tier]
                    viable = bool(all_candidates)
                    provider = all_candidates[0]["provider"] if all_candidates else "none"
                    chain.append({"model": m, "tier": tier, "provider": provider, "viable": viable})

                # Defer suggestion (suppressed when scarcity override is active).
                defer = None
                if peak and urgency == "background" and not gate.get("scarcity_override"):
                    defer = {"reason": "peak_hours_3x_cost", "wait_until_utc_hour": 11, "savings_factor": 3.0}

                # Quota state snapshot (thread-safe).
                quota_state = {}
                with lock:
                    for key in ("ours", "friend"):
                        wins = quota_cache.get(key, ([], 0.0))[0]
                        pct = _max_pct(wins)
                        lckd, _lwin, _lpct, _lthr = is_key_locked(key, wins)
                        quota_state[key] = {
                            "used_pct": pct,
                            "remaining_tokens": int(max(0.0, 2_000_000 * (1.0 - pct / 100.0))),
                            "locked": lckd,
                        }

                # Peak timing.
                now_utc = datetime.now(timezone.utc)
                peak_ends_in = max(0, 11 - now_utc.hour) if peak else None

                # 7. Build response — gate fields (authoritative) + legacy fields.
                est_cost = None
                if gate.get("effective_price_per_m") is not None:
                    est_cost = round(gate["effective_price_per_m"] * estimated_tokens / 1e6, 6)
                info = dict(gate)
                info.update({
                    "recommended_provider": recommended_provider,
                    "estimated_cost_usd": est_cost,
                    "hours_until_exhaust": hours_until,
                    "peak_active": peak,
                    "peak_ends_in_hours": peak_ends_in,
                    "defer_suggestion": defer,
                    "downgrade_chain": chain,
                    "quota_state": quota_state,
                    "timestamp": int(time.time()),
                })
                # Kev realtime resource gate (config-as-code: bot/kev_dispatch_gate.json).
                # Shadow by default; enforce only after a bake. 2s timeout; any
                # failure falls back to the deterministic gate above.
                try:
                    _kg_cfg_path = Path.home() / ".hermes" / "bot" / "kev_dispatch_gate.json"
                    _kg_cfg = json.loads(_kg_cfg_path.read_text()) if _kg_cfg_path.exists() else {}
                    _kg_mode = str(_kg_cfg.get("mode", "off")).lower()
                    if _kg_mode in ("shadow", "enforce"):
                        _kg_interval = float(_kg_cfg.get("min_interval_s", 30))
                        _kg_last_path = Path.home() / ".hermes" / "bot" / ".kev_dispatch_gate_last"
                        _kg_now = time.time()
                        try:
                            _kg_last = float(_kg_last_path.read_text().strip() or 0)
                        except Exception:
                            _kg_last = 0.0
                        if _kg_now - _kg_last >= _kg_interval:
                            try:
                                _kg_last_path.write_text(str(_kg_now))
                            except Exception:
                                pass
                            _kg_scripts = str(Path.home() / ".hermes" / "scripts")
                            if _kg_scripts not in sys.path:
                                sys.path.insert(0, _kg_scripts)
                            import kev_dispatch_gate as _kg
                            # Operator priority 0..4: prefer the async
                            # classifier's normalized value for this card;
                            # otherwise map the raw kanban number via urgency
                            # (a default numeric 8 is normal, not urgent).
                            _kg_prio = None
                            if _tc_row:
                                try:
                                    _cand = int(_tc_row.get("priority"))
                                    if 0 <= _cand <= 4:
                                        _kg_prio = _cand
                                except (TypeError, ValueError):
                                    pass
                            if _kg_prio is None:
                                _kg_prio = _kg.operator_priority(urgency, priority)
                            _kg_extra = {
                                "gate": {k: info.get(k) for k in (
                                    "can_dispatch", "reason", "recommended_model",
                                    "effective_price_per_m", "hardware", "task_class")},
                                "hardware_req": hardware_req,
                                "task_type": task_type,
                            }
                            _kg_rec = _kg.evaluate(
                                _kg_prio,
                                info.get("task_class") or task_type or "general",
                                timeout_s=float(_kg_cfg.get("timeout_s", 2.0)),
                                shadow=(_kg_mode == "shadow"),
                                extra=_kg_extra,
                            )
                            info["kev"] = {k: _kg_rec.get(k) for k in (
                                "decision", "shadow_decision", "source", "reason",
                                "probabilities", "latency_ms")}
                            if _kg_mode == "enforce" and _kg_rec.get("decision") != "allow":
                                info["can_dispatch"] = False
                                info["reason"] = "kev: " + str(_kg_rec.get("reason"))
                except Exception:
                    pass
                # WS3: best-effort audit row. Never blocks or fails the gate.
                try:
                    if _log_dispatch_decision is not None:
                        _log_dispatch_decision(
                            board=board, task_id=task_id, task_type=task_type,
                            task_class=info.get("task_class") or task_class,
                            priority=priority, urgency=urgency,
                            can_dispatch=info.get("can_dispatch"),
                            reason=info.get("reason"),
                            chosen_model=info.get("recommended_model"),
                            chosen_lane=info.get("chosen_lane"),
                            effective_price=info.get("effective_price_per_m"),
                            ceiling=info.get("price_ceiling_per_m"),
                            candidate_set=info.get("candidate_set"),
                            classification_source=info.get("classification_source"),
                            all_inf=info.get("all_inf"),
                            deliverable=info.get("deliverable"),
                            forecast_hours=info.get("hours_until_exhaustion"),
                        )
                except Exception:
                    pass
            except Exception as e:
                info = {"can_dispatch": False, "reason": "error: " + str(e)}
            # K3: manage the capacity-outage sentinel from the authoritative
            # gate — set it while no lane has headroom, clear it on recovery.
            try:
                _cap = Path.home() / ".hermes" / "bot" / ".capacity_outage"
                if info.get("can_dispatch"):
                    if _cap.exists():
                        _cap.unlink()
                elif "capacity" in str(info.get("reason", "")).lower():
                    if not _cap.exists():
                        _cap.write_text(str(int(time.time())))
            except Exception:
                pass
            payload = json.dumps(info, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/v1/models" or self.path == "/models":
            # Model listing with Kalman-driven dynamic sats_pricing.
            # Reads ~/.hermes/bot/kalman_pricing.json (written by exhaustion-gate.py
            # every 5 min). Price per model is determined by its backing pool's
            # effective_rate_per_m. Delisted pools → model omitted from listing.
            self.close_connection = True
            now = int(time.time())

            # Load dynamic pricing state
            _kp = {}
            try:
                _kp_path = Path.home() / ".hermes" / "bot" / "kalman_pricing.json"
                if _kp_path.exists():
                    _kp = json.loads(_kp_path.read_text()).get("providers", {})
            except Exception:
                pass

            # Backing-pool map is module-level (MODEL_POOL) so the advertised
            # catalogue and its pricing pools stay in one place.
            _MODEL_POOL = MODEL_POOL

            # Default near-zero pricing (internal use — our own agents pay ~$0)
            _DEFAULT_SP = {
                "prompt": 0.000001, "completion": 0.000001, "request": 1,
                "image": 0, "web_search": 0, "internal_reasoning": 0,
                "max_completion_cost": 2, "max_prompt_cost": 2, "max_cost": 3,
            }

            def _m(mid, owner, ctx=1048576):
                # Routability gate (t_a8866a04): never advertise an id that no
                # lane declares — that is a PERMANENT-503 trap (no_candidate_lane)
                # for any client that picks it from this listing. Fail-open on
                # import error; registry-audit.py is the loud ratchet.
                try:
                    from flat_router import is_model_routable
                    if not is_model_routable(mid):
                        return None
                except Exception:
                    pass
                pool = _MODEL_POOL.get(mid, "ollama_cloud")
                kp_entry = _kp.get(pool, {})
                if kp_entry.get("delisted"):
                    return None
                sat_per_m = kp_entry.get("sat_per_m")
                if sat_per_m and sat_per_m > 0:
                    sat_per_token = sat_per_m / 1e6
                    sp = {
                        "prompt": sat_per_token,
                        "completion": sat_per_token,
                        "request": 1, "image": 0, "web_search": 0,
                        "internal_reasoning": 0,
                        "max_completion_cost": int(sat_per_m * 2),
                        "max_prompt_cost": int(sat_per_m),
                        "max_cost": int(sat_per_m * 3),
                    }
                else:
                    sp = dict(_DEFAULT_SP)
                return {"id": mid, "object": "model", "created": now,
                        "owned_by": owner, "context_window": ctx,
                        "sats_pricing": sp}

            _all_models = [
                _m(_mid, _owner, _ctx)
                for (_mid, _owner, _ctx) in ADVERTISED_MODELS
            ]
            models_data = {
                "object": "list",
                "data": [m for m in _all_models if m is not None],
            }
            payload = json.dumps(models_data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/spend":
            # Daily spend tracker — shows current spend vs caps
            self.close_connection = True
            try:
                today = datetime.now(timezone.utc).strftime('%Y-%m-%d')  # UTC, not local IST
                rows = _usage_db().execute(
                    "SELECT tier, spend_usd, call_count, token_count "
                    "FROM daily_spend WHERE date=?", (today,)).fetchall()
                data = {
                    "date": today,
                    "caps": {"manager": _SPEND_CAP_MANAGER, "worker": _SPEND_CAP_WORKER},
                    "tiers": {},
                }
                # D6: PPQ good-use policy state (daily cap / hourly / storms)
                try:
                    pol = _ppq_policy()
                    ppq_row = _ppq_usage_row()
                    data["ppq_policy"] = {
                        "enabled": pol.get("enabled", True),
                        "daily_cap_usd": pol["daily_cap_usd"],
                        "max_requests_per_hour": pol["max_requests_per_hour"],
                        "spend_usd": round(ppq_row["spend_usd"], 4),
                        "pct_of_cap": round(
                            ppq_row["spend_usd"] / pol["daily_cap_usd"] * 100, 1
                        ) if pol["daily_cap_usd"] > 0 else 0,
                        "requests_today": ppq_row["requests"],
                        "requests_this_hour": int(
                            json.loads(ppq_row["hour_requests"] or "{}").get(
                                _ppq_hour_bucket(), 0)),
                        "tokens_today": ppq_row["tokens"],
                        "storm_blocked_today": ppq_row["storm_blocked"],
                    }
                except Exception as _ppq_e:
                    data["ppq_policy"] = {"error": str(_ppq_e)}
                for tier, spend, calls, tokens in rows:
                    # Map key-based tier names to the correct cap for display.
                    # "ours" is the z.ai subscription — serves manager models
                    # (glm-5.2/glm-5.3) so gets manager cap.
                    _MANAGER_DISPLAY_TIERS = {"ours", "ollama_cloud", "friend",
                                              "deepinfra", "telnyx", "ppq",
                                              "openrouter", "routstr"}
                    cap = _SPEND_CAP_MANAGER if tier in _MANAGER_DISPLAY_TIERS else _SPEND_CAP_WORKER
                    data["tiers"][tier] = {
                        "spend_usd": round(spend, 4),
                        "cap_usd": cap,
                        "pct_of_cap": round(spend / cap * 100, 1) if cap > 0 else 0,
                        "call_count": calls,
                        "token_count": tokens,
                    }
            except Exception as e:
                data = {"error": str(e)}
            payload = json.dumps(data, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        elif self.path.startswith("/viz/"):
            # Price/quota visualization static handler (price_viz.py)
            self.close_connection = True
            viz_dir = os.path.expanduser("~/.hermes/viz")
            requested = self.path[len("/viz/"):]
            # Prevent path traversal
            safe_name = os.path.basename(requested)
            if not safe_name or ".." in safe_name:
                self.send_error(404)
                return
            filepath = os.path.join(viz_dir, safe_name)
            if not os.path.isfile(filepath):
                self.send_error(404)
                return
            ext = os.path.splitext(safe_name)[1].lower()
            ct = {"png": "image/png", "txt": "text/plain", "json": "application/json"}.get(ext.lstrip("."), "application/octet-stream")
            try:
                with open(filepath, "rb") as f:
                    payload = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
            except Exception:
                self.send_error(500)
        else:
            self._proxy()

    def log_message(self, *a):
        pass


# ── Nostr kind-30315 Kalman pricing publisher ────────────────────────────────
# Background thread that publishes the /kalman-pricing endpoint data as a
# public kind-30315 replaceable Nostr event every 30 seconds.  This replaces
# the old reverse SSH tunnel — Nostr relays are the transport now, so any
# machine on any network can subscribe.
#
# The publisher uses the `nak` CLI (available at ~/.local/bin/nak) to sign
# and publish events.  Falls back gracefully: all exceptions are caught and
# logged, never crashing the main proxy.
_NOSTR_SEC_PATH = Path.home() / ".hermes" / "bot" / "kalman_npub.nsec"
_NOSTR_RELAYS = [
    "wss://relay.primal.net",
    "wss://nos.lol",
    "wss://relay.damus.io",
]
_NOSTR_PUBLISH_INTERVAL = 30  # seconds
_NOSTR_PUBLISHER_NPUB = "npub1redacted"


def _load_nostr_sec() -> str | None:
    """Load the Nostr private key from disk.  Returns hex sec or None."""
    try:
        if _NOSTR_SEC_PATH.exists():
            sec = _NOSTR_SEC_PATH.read_text().strip()
            if len(sec) == 64:
                return sec
    except Exception:
        pass
    return None


def _build_kalman_pricing_json() -> dict:
    """Build the same JSON that /kalman-pricing returns, plus source field.
    Extracted so the publisher thread can call it without HTTP self-request.
    """
    peak, peak_mult = _zai_peak_schedule()
    quota_snap = _snapshot_quota()
    health_snap = _snapshot_health()

    zai_providers = {}
    available_zai = []
    for key in ("ours", "friend"):
        healthy = health_snap.get(key, False)
        with lock:
            wins = quota_cache.get(key, ([], 0.0))[0]
        locked, lwin, lpct, lthr = is_key_locked(key, wins)
        pct = _max_pct(wins)

        win_pcts = {}
        for w in wins:
            wname = w.get("name", "unknown")
            win_pcts[wname] = w.get("used_pct", 0)

        base = (_converged_rates or {}).get(key)
        if base is None:
            base = _rpt_rate(key)

        cost_mult = _KEY_COST_MULTIPLIER.get(key, 1.0)
        # Quota pressure is PRICE, not a lock: share ONE curve with the router
        # (flat_router.quota_scarcity_mult via allocation_policy.json knobs).
        scarcity_mult = 1.0
        try:
            from flat_router import _quota_scarcity as _fr_quota_scarcity
            scarcity_mult = _fr_quota_scarcity(key)
        except Exception:
            if pct >= 80:  # defensive fallback if flat_router is unavailable
                scarcity_mult = 1.0 + (pct - 80) / 20.0

        # True exhaustion is a flag (available=False), but the PUBLISHED price
        # must remain finite and standards-compliant JSON — clamp, never inf.
        exhausted = pct >= 100 or math.isinf(scarcity_mult)
        if not math.isfinite(scarcity_mult):
            scarcity_mult = _ZAI_SCARCITY_CAP

        health_mult = 1.0 if healthy else 10.0

        preds = _get_cached_predictions(key)
        exhaust = _will_exhaust(preds)
        burn_rate = (exhaust or {}).get("burn_rate_pct_per_hour", 0.0) or 0.0
        hours_until = (exhaust or {}).get("exhausts_in_hours", None)
        will_exhaust = bool(exhaust)
        pace_mult = 1.0
        if will_exhaust and hours_until is not None and hours_until < 6:
            pace_mult = 1.0 + (6.0 - hours_until) / 6.0

        # Strictly-positive base so the published price (and hence the sell-side
        # fee) is never 0/None below exhaustion — that is what made the routstr
        # hook DISABLE the lane instead of just repricing it.
        feed_base = base if (base and base > 0) else _ZAI_FEED_FLOOR
        effective = feed_base * cost_mult * peak_mult * scarcity_mult * health_mult * pace_mult

        # Safety: if there are NO quota windows at all (empty list from the
        # API or cache miss), we are blind — do NOT publish "available" on
        # the false 0% that _max_pct([]) returns. Also guard the "unknown"
        # sentinel case where the API returned no parseable limits.
        quota_data_unavailable = bool(
            not wins or all(w.get("name") == "unknown" for w in wins)
        )
        if quota_data_unavailable:
            lwin = "no_quota_data" if not wins else "unknown_quota_data"
            locked = True

        # PRICE decides availability, not the advisory 60% lock flag: the lane
        # stays available through 0..99% usage (priced up by scarcity_mult) and
        # is unavailable only at true exhaustion or when we have no quota data.
        available = bool(healthy and not quota_data_unavailable and not exhausted)

        zai_providers[f"zai_{key}"] = {
            "base_rate_usd_per_m": round(base, 6),
            "effective_price_usd_per_m": round(effective, 6),
            "peak_multiplier": peak_mult,
            "scarcity_multiplier": round(scarcity_mult, 3),
            "health_multiplier": health_mult,
            "pace_multiplier": round(pace_mult, 3),
            "quota_used_pct": win_pcts,
            "locked": locked,
            "locked_window": lwin,
            "locked_threshold": lthr,
            "will_exhaust": will_exhaust,
            "hours_until_exhaustion": round(hours_until, 1) if hours_until else None,
            "burn_rate_tph": round(burn_rate, 1),
            "available": available,
            "quota_data_unavailable": quota_data_unavailable,
        }
        if available:
            available_zai.append((key, effective))

    ppq_base = 0.28
    ppq_snap = quota_snap.get("ppq", {})
    ppq_available = ppq_snap.get("used_pct", 0.0) < 100.0
    zai_providers["ppq"] = {
        "base_rate_usd_per_m": ppq_base,
        "effective_price_usd_per_m": ppq_base,
        "available": ppq_available,
    }

    if available_zai:
        available_zai.sort(key=lambda x: x[1])
        zai_eff_price = available_zai[0][1]
        zai_available = True
        zai_locked_reason = None
    else:
        zai_eff_price = None
        zai_available = False
        reasons = []
        for key in ("ours", "friend"):
            p = zai_providers.get(f"zai_{key}", {})
            if p.get("available"):
                continue
            if p.get("quota_data_unavailable"):
                reasons.append(f"{key}:no_quota_data")
            elif not health_snap.get(key, False):
                reasons.append(f"{key}:unhealthy")
            else:
                reasons.append(f"{key}:exhausted")
        zai_locked_reason = "; ".join(reasons) if reasons else "no keys available"

    return {
        "timestamp": int(time.time()),
        # Source node identity. Default stays "T470" for backward compatibility
        # (historical consumers keyed on that literal). Set ZAI_NODE_SOURCE in
        # the systemd unit on other hosts (e.g. DQ05) so telemetry attributes
        # correctly to the serving node.
        "source": os.environ.get("ZAI_NODE_SOURCE", "T470"),
        "providers": zai_providers,
        "zai_effective_price_usd_per_m": round(zai_eff_price, 6) if zai_eff_price else None,
        "zai_available": zai_available,
        "zai_locked_reason": zai_locked_reason,
        "is_peak_hour": peak,
    }


def _nostr_publish_kalman():
    """Background thread: publish kalman pricing as kind-30315 every 30s."""
    import subprocess as _sp

    sec = _load_nostr_sec()
    if not sec:
        print("[nostr] No private key found at ~/.hermes/bot/kalman_npub.nsec — publisher disabled",
              flush=True)
        return

    nak_bin = None
    for candidate in [os.path.expanduser("~/.local/bin/nak"), "/usr/local/bin/nak", "nak"]:
        try:
            _r = _sp.run(["which", candidate], capture_output=True, text=True, timeout=3)
            if _r.returncode == 0 or os.path.exists(candidate):
                nak_bin = candidate if os.path.exists(candidate) else _r.stdout.strip()
                break
        except Exception:
            pass
    if not nak_bin:
        print("[nostr] nak CLI not found — publisher disabled", flush=True)
        return

    print(f"[nostr] Kalman publisher thread started — npub={_NOSTR_PUBLISHER_NPUB}", flush=True)

    while True:
        try:
            pricing = _build_kalman_pricing_json()
            content = json.dumps(pricing, separators=(",", ":"))

            # Build nak event command — publish to all relays in one call
            # NOTE: pass the secret key via NOSTR_SECRET_KEY env var, NOT --sec
            # CLI arg, so it doesn't appear in ps aux / /proc/*/cmdline.
            env = os.environ.copy()
            env["NOSTR_SECRET_KEY"] = sec
            cmd = [
                nak_bin, "event",
                "--kind", "30315",
                "--tag", "d=kalman-pricing",
                "--tag", "t=routstr",
                "--content", content,
            ] + _NOSTR_RELAYS

            result = _sp.run(cmd, capture_output=True, text=True, timeout=20, env=env)
            if result.returncode == 0:
                # Log a compact summary
                zai_avail = pricing.get("zai_available", False)
                zai_price = pricing.get("zai_effective_price_usd_per_m")
                print(f"[nostr] Published kind-30315 — zai_available={zai_avail} "
                      f"price={zai_price} ts={pricing.get('timestamp')}", flush=True)
            else:
                print(f"[nostr] nak event failed (rc={result.returncode}): "
                      f"{result.stderr[:200]}", flush=True)
        except _sp.TimeoutExpired:
            print("[nostr] nak event timed out — will retry next cycle", flush=True)
        except Exception as e:
            print(f"[nostr] publisher error: {e}", flush=True)

        time.sleep(_NOSTR_PUBLISH_INTERVAL)


if __name__ == "__main__":
    if os.environ.get("ZAI_PROXY_NO_SERVE") == "1":
        # Test-only hook (tests/test_feed_quota_price.py): exits WITHOUT serving
        # so the module-identity binding can be verified under the real entrypoint.
        # It logs loudly so an accidentally-set var is visible, never silent.
        print("[test-hook] ZAI_PROXY_NO_SERVE=1 — module identity verified, "
              "NOT serving", flush=True)
        print("ZAI_PROXY_ALIAS_OK", flush=True)
        raise SystemExit(0)
    t = threading.Thread(target=_refresh_loop, daemon=True)
    t.start()
    # Nostr kind-30315 Kalman pricing publisher
    _nostr_thread = threading.Thread(target=_nostr_publish_kalman, daemon=True)
    _nostr_thread.start()
    time.sleep(3)  # let first quota fetch complete
    print(f"zai_proxy on :{PORT}  quotas={ {n: _max_pct(v[0]) for n, v in quota_cache.items()} }")
    # Emergency kill-switch startup notice (2026-09-04)
    if os.path.exists(os.path.expanduser("~/.hermes/bot/.emergency_ollama_only")):
        print("[emergency] .emergency_ollama_only ACTIVE — all requests routed "
              "directly to ollama_cloud chain, select_provider bypassed", flush=True)
    # Allow socket reuse to prevent "Address already in use" on restart
    from socketserver import TCPServer
    TCPServer.allow_reuse_address = True
    ThreadingHTTPServer((BIND_HOST, PORT), Handler).serve_forever()
