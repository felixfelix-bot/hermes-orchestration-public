#!/usr/bin/env python3
"""price_viz.py — Price/Quota visualization for the flat router.

Renders multiple visualization variants as PNG files and an ASCII summary.
Designed to be called by cron (hourly) or on demand via `python3 price_viz.py`.

Outputs to ~/.hermes/viz/ by default.
Served by zai_proxy at /viz/<name>.png.

Visualizations:
  V1: measured price-vs-quota bubbles (log scale); the synthetic envelope is
      retired (render_envelope is no longer called by render_all)
  V2: Observed price-estimate heatmap (provider × hourly median $/M, LogNorm);
      the realized-price heatmap is retired (F1 deletion)
  V3: Quota heatmap (time × provider, linear 0-100%)
  T1-7: Caller-class spend bars (api_calls.caller, last 7d)
  V7: ASCII block for Signal/terminal embedding
  V8b: Dynamic 2-panel headroom (token lanes + USD balance lanes)
  V9: Model-mix 7d stacked area (tokens by model)
  V10: Model x lane stacked bars (with $/M column)
  V11: ASCII insights strip (triggered-only suggestion engine)
  (V4 3D pressure surface retired — theoretical single-provider model, no
   measured data; message already covered by V1 y-axis.)

Usage:
  python3 price_viz.py [--linear] [--outdir DIR]
"""
from __future__ import annotations

import os
import sys
import ast
import json
import time
import hashlib
import sqlite3
import math
from pathlib import Path
from typing import Optional

import matplotlib
matplotlib.use("Agg")  # non-interactive backend
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
import numpy as np

# ── Configuration ────────────────────────────────────────────────────────────

BOT_DIR = Path.home() / ".hermes" / "bot"
FLAT_ROUTER_PATH = BOT_DIR / "flat_router.py"
VIZ_OVERLAY_PATH = BOT_DIR / "viz_provider_overlay.json"
ZAI_USAGE_DB = BOT_DIR / "zai_usage.db"
API_BURN_DB = Path.home() / ".hermes" / "bot" / "api_burn.db"
DEFAULT_OUTDIR = Path.home() / ".hermes" / "viz"


def _refresh_codex_quota() -> None:
    """Best-effort refresh of the OpenAI Codex quota/traffic snapshot.

    Runs codex_quota_bridge.py so the overlay in load_current_quota_state() is
    fresh whenever the viz renders. Never raises: a missing credential simply
    leaves the previous snapshot (or none) in place.
    """
    try:
        import subprocess
        script = Path(__file__).resolve().parent / "codex_quota_bridge.py"
        subprocess.run([sys.executable, str(script), "--write"], timeout=25,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

# ── flat_router / overlay sources (AST only — never import flat_router) ──────
# Importing flat_router has heavy side effects (balance bridges, file reads,
# prints) and must never run at render import time, so its tables are parsed
# out of the source with `ast`.

def _parse_flat_router_tables(path) -> tuple[dict, dict, dict]:
    """AST-parse PROVIDER_MODELS / PROVIDER_TIER / _SEED_RATES from flat_router.

    Returns (provider_models, provider_tier, seed_rates). Fail-open: empty
    dicts on any read/parse/shape error.
    """
    models: dict = {}
    tier: dict = {}
    seed: dict = {}
    try:
        tree = ast.parse(Path(path).read_text())
    except Exception:
        return models, tier, seed
    for node in ast.walk(tree):
        name = None
        val = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name, val = node.target.id, node.value
        elif (isinstance(node, ast.Assign) and len(node.targets) == 1
              and isinstance(node.targets[0], ast.Name)):
            name, val = node.targets[0].id, node.value
        if val is None or name not in ("PROVIDER_MODELS", "PROVIDER_TIER",
                                       "_SEED_RATES"):
            continue
        try:
            literal = ast.literal_eval(val)
        except Exception:
            continue
        if not isinstance(literal, dict):
            continue
        if name == "PROVIDER_MODELS":
            models = {str(k): set(v) for k, v in literal.items()}
        elif name == "PROVIDER_TIER":
            tier = {str(k): str(v) for k, v in literal.items()}
        else:
            seed = {str(k): float(v) for k, v in literal.items()}
    return models, tier, seed


def _load_provider_overlay(path=None) -> dict:
    """Read the self-heal overlay written by src/viz_coverage_survey.py.

    Fail-open: absent / malformed / wrong-shape → empty structure.
    """
    p = Path(path) if path else VIZ_OVERLAY_PATH
    try:
        data = json.loads(p.read_text())
    except Exception:
        return {"providers": {}, "lanes": {}}
    if not isinstance(data, dict):
        return {"providers": {}, "lanes": {}}
    out = {"providers": {}, "lanes": {}}
    if isinstance(data.get("providers"), dict):
        out["providers"] = data["providers"]
    if isinstance(data.get("lanes"), dict):
        out["lanes"] = data["lanes"]
    return out


# Static FALLBACK tiers (used only when flat_router is missing/unparseable; the
# authoritative map is derived from flat_router + the survey overlay below).
_PROVIDER_TIER_FALLBACK = {
    "ours": "quota",
    "friend": "quota",
    "neuralwatt": "balance",
    "opencode_go": "flat",
    "ollama_cloud": "included",
    "ollama_cloud_2": "included",
    "deepinfra": "per_token",
    "ppq": "per_token",
    "telnyx": "per_token",
    "openrouter": "per_token",
    "routstr": "per_token",
    "routstrd": "per_token",
    "numes": "per_token",
    "openai_codex": "included",
}

# Quota pressure curve parameters (from pricing_engine.py)
QUOTA_PRESSURE_ONSET = float(os.environ.get("OLLAMA_QUOTA_PRESSURE_ONSET", "0.70"))
QUOTA_PRESSURE_ASYMPTOTE = float(os.environ.get("OLLAMA_QUOTA_PRESSURE_ASYMPTOTE", "1.5"))
MIN_EFFECTIVE_PRICE = 0.001  # $/M floor

# The price landscape is delivered as ONE Signal message. Measured 2026-10-15:
# at 1,466 chars the table was cut off in transit after 4 of 16 lanes, and because
# it is sorted ascending by $/M the rows that vanished were the DEAREST ones —
# exactly the ones being asked about. This budget is the contract: keep the whole
# table under it so it can never be truncated. Enforced by
# tests/test_price_landscape_completeness.py.
MESSAGE_BYTE_BUDGET = int(os.environ.get("VIZ_MESSAGE_BYTE_BUDGET", "2000"))
_WEEKLY_S_FALLBACK = 7 * 86400  # rolling weekly duration when no anchor

# Static FALLBACK seed rates (see _PROVIDER_TIER_FALLBACK).
_SEED_RATES_FALLBACK = {
    "ours": 0.068,
    "friend": 0.082,
    "ollama_cloud": 0.40,
    "ollama_cloud_2": 0.40,
    "opencode_go": 0.40,
    "neuralwatt": 2.21,
    "deepinfra": 0.15,
    "ppq": 0.80,
    "openrouter": 1.50,
    "telnyx": 5.40,
    "routstr": 1.00,
    "routstrd": 1.00,
    "numes": 0.001,
    "openai_codex": 0.40,
}

# Color palette per provider.
# 12 maximally-distinct hues — picked so NO two curves look alike at thin,
# log-scale, alpha-0.8 rendering. Pairs that previously blurred together
# (ollama_cloud green vs ollama_cloud_2 teal vs routstr olive; friend cyan vs
# ollama_cloud_2; neuralwatt red vs routstrd pink) are now far apart.
PROVIDER_COLORS = {
    "ours": "#053061",          # dark blue
    "friend": "#4393c3",        # light blue
    "ollama_cloud": "#a6d96a",  # light green
    "ollama_cloud_2": "#1b7837", # dark green
    "opencode_go": "#7fbc41",   # mid green (distinct from light/dark greens)
    "neuralwatt": "#b2182b",    # crimson
    "deepinfra": "#fddbc7",     # pale salmon
    "ppq": "#8c510a",           # brown
    "telnyx": "#762a83",        # purple
    "openrouter": "#01665e",    # teal (dark — distinct from blues/greens)
    "routstr": "#f768a1",       # hot pink
    "routstrd": "#f4a582",      # light coral
    "numes": "#9467bd",       # purple
    "openai_codex": "#e08214",  # orange (OpenAI Codex subscription lane)
}

# Per-provider dash pattern — belt-and-suspenders so even colorblind viewers
# can tell curves apart by marker/dash even if two hues still read as close.
# Eor=evenly-spaced dashes, em=em-width units; mirror the 12-provider set.
PROVIDER_LINESTYLES = {
    "ours": "-",                 # solid
    "friend": "--",              # dashed
    "ollama_cloud": (0, (5, 4)), # dash-dot 5/4
    "ollama_cloud_2": ":",       # dotted
    "opencode_go": (0, (3, 2, 1, 2)),  # dense dash-dot
    "neuralwatt": (0, (5, 5)),   # wide dash
    "deepinfra": (0, (1, 1)),    # 1px dash
    "ppq": (0, (8, 3, 2, 3)),    # long-short
    "telnyx": (0, (3, 5)),       # dash 3/5
    "openrouter": (0, (2, 3, 4, 3)),   # short-long
    "routstr": (0, (6, 2, 1, 2, 1, 2)),  # dash-dot-dot
    "routstrd": (0, (4, 4, 1, 4)),      # dash-dot 4/4/1/4
    "numes": (0, (2, 2, 1, 2, 1, 6)),
    "openai_codex": (0, (10, 2)),       # long dash
}

# ── Derived lane universe ────────────────────────────────────────────────────
# The authoritative tier/seed tables come from flat_router (parsed via AST,
# never imported); the static dicts above are FALLBACK only. The survey's
# self-heal overlay is merged on top by _merge_overlay() (see below).
_FLAT_MODELS, _FLAT_TIER, _FLAT_SEED = _parse_flat_router_tables(FLAT_ROUTER_PATH)

PROVIDER_TIER: dict[str, str] = {
    **_PROVIDER_TIER_FALLBACK,
    **_FLAT_TIER,
}
SEED_RATES: dict[str, float] = {
    **_SEED_RATES_FALLBACK,
    **_FLAT_SEED,
}

# Lanes whose quota series is synthesised from api_calls in load_quota_series():
# every quota/flat/included lane in the ROUTER universe. Overlay-only guesses
# are deliberately excluded — a lane the router does not know must not
# synthesise a series.
_QUOTA_SYNTH_LANES = tuple(sorted(
    lane for lane, tier in {**_PROVIDER_TIER_FALLBACK, **_FLAT_TIER}.items()
    if tier in ("quota", "flat", "included")))

# Deterministic palette derivation for any lane absent from the hand-picked
# palettes below — a lane must NEVER render as the anonymous #cccccc fallback.
_LANE_LINESTYLE_CYCLE = (
    "-", "--", ":", (0, (5, 4)), (0, (3, 2, 1, 2)), (0, (5, 5)), (0, (1, 1)),
    (0, (8, 3, 2, 3)), (0, (3, 5)), (0, (2, 3, 4, 3)), (0, (6, 2, 1, 2, 1, 2)),
    (0, (4, 4, 1, 4)), (0, (10, 2)),
)


def _derive_color(lane: str) -> str:
    """Deterministic colour for a lane name (sha1 → HSV hex, never #cccccc)."""
    h = int(hashlib.sha1(lane.encode("utf-8")).hexdigest()[:8], 16)
    hue = (h % 360) / 360.0
    sat = 0.55 + ((h >> 9) % 26) / 100.0
    val = 0.62 + ((h >> 17) % 28) / 100.0
    return mcolors.to_hex(mcolors.hsv_to_rgb((hue, sat, val)))


def _derive_linestyle(lane: str):
    """Deterministic dash pattern for a lane name."""
    h = int(hashlib.sha1(("ls:" + lane).encode("utf-8")).hexdigest()[:8], 16)
    return _LANE_LINESTYLE_CYCLE[h % len(_LANE_LINESTYLE_CYCLE)]


def _unique_color(lane: str) -> str:
    """A derived colour that collides with no lane already in the palette."""
    used = {(c or "").lower() for c in PROVIDER_COLORS.values()}
    for i in range(64):
        cand = _derive_color(f"{lane}#{i}")
        if cand.lower() not in used:
            return cand
    return _derive_color(lane)  # unreachable in practice


def lane_color(lane: str) -> str:
    """Colour for any lane — hand-picked palette first, deterministic else."""
    col = PROVIDER_COLORS.get(lane)
    if not col:
        col = _unique_color(lane)
        PROVIDER_COLORS[lane] = col
    return col


def lane_linestyle(lane: str):
    """Linestyle for any lane — hand-picked palette first, deterministic else."""
    ls = PROVIDER_LINESTYLES.get(lane)
    if ls is None:
        ls = _derive_linestyle(lane)
        PROVIDER_LINESTYLES[lane] = ls
    return ls

LOG_Y = True  # default: logarithmic y-axis


# ── Data layer ───────────────────────────────────────────────────────────────

def _connect_usage_db():
    return sqlite3.connect(f"file:{ZAI_USAGE_DB}?mode=ro", uri=True, timeout=5)


def _connect_api_burn_db():
    return sqlite3.connect(f"file:{API_BURN_DB}?mode=ro", uri=True, timeout=5)


def load_realized_prices(hours_back: int = 168) -> dict[str, list[tuple[float, float]]]:
    """Load realized effective prices from routing_profit.

    Returns {provider: [(ts, effective_price), ...]}.
    """
    db = _connect_usage_db()
    db.row_factory = sqlite3.Row
    now = time.time()
    cutoff = now - hours_back * 3600
    rows = db.execute(
        "SELECT ts, provider_used, effective_price FROM routing_profit "
        "WHERE ts > ? AND effective_price > 0 ORDER BY ts",
        (cutoff,)
    ).fetchall()
    db.close()
    result: dict[str, list[tuple[float, float]]] = {}
    for r in rows:
        p = r["provider_used"]
        if p not in result:
            result[p] = []
        result[p].append((r["ts"], r["effective_price"]))
    return result


def load_quota_series(hours_back: int = 48) -> dict[str, list[tuple[float, float]]]:
    """Load quota usage_fraction over time.

    Primary source: ``provider_balances`` table (balance-style providers like
    neuralwatt/openrouter/ppq/telnyx/routstr). Falls back to synthesizing a
    time-series from ``api_calls`` token sums for quota-tier providers
    (ours, friend, ollama_cloud, ollama_cloud_2, opencode_go) that don't write
    rows to provider_balances.

    Returns {provider: [(ts, usage_fraction), ...]}.
    """
    result: dict[str, list[tuple[float, float]]] = {}

    db = _connect_api_burn_db()
    db.row_factory = sqlite3.Row
    now = time.time()
    cutoff = now - hours_back * 3600

    # --- Primary: provider_balances ---
    try:
        rows = db.execute(
            "SELECT collected_at, provider, usage_fraction FROM provider_balances "
            "WHERE collected_at > ? ORDER BY collected_at",
            (cutoff,)
        ).fetchall()
        for r in rows:
            p = r["provider"]
            if p not in result:
                result[p] = []
            result[p].append((r["collected_at"], r["usage_fraction"]))
    except Exception:
        pass

    # --- Fallback: synthesize from api_calls for quota-tier providers ---
    # Limits come from LANE_REGISTRY_STATIC (single source of truth) via
    # _lane_limits — the hardcoded QUOTA_LIMITS dict is retired.
    registry = dict(LANE_REGISTRY_STATIC)
    for prov in _QUOTA_SYNTH_LANES:
        sess_limit, weekly_limit = _lane_limits(prov, registry)
        synth: list[tuple[float, float]] = []
        try:
            udb = _connect_usage_db()
            udb.row_factory = sqlite3.Row
            sess_w = 5 * 3600
            week_s = 7 * 86400
            n_buckets = min(hours_back, 48)
            for i in range(n_buckets):
                ts = cutoff + i * 3600
                sess_tok = udb.execute(
                    "SELECT COALESCE(SUM(total_tokens),0) AS t FROM api_calls "
                    "WHERE key_name=? AND ts > ? AND ts <= ?",
                    (prov, ts - sess_w, ts)
                ).fetchone()["t"]
                wk_tok = udb.execute(
                    "SELECT COALESCE(SUM(total_tokens),0) AS t FROM api_calls "
                    "WHERE key_name=? AND ts > ? AND ts <= ?",
                    (prov, ts - week_s, ts)
                ).fetchone()["t"]
                sess_pct = min(1.0, sess_tok / sess_limit) if sess_limit > 0 else 0.0
                wk_pct = min(1.0, wk_tok / weekly_limit) if weekly_limit > 0 else 0.0
                synth.append((ts, max(sess_pct, wk_pct)))
            udb.close()
        except Exception:
            pass
        if prov not in result:
            result[prov] = synth
        else:
            # Merge with balance-derived series (densify)
            result[prov].extend(synth)
            result[prov].sort(key=lambda x: x[0])
    db.close()
    return result


def load_provider_tokens(hours_back: int = 168) -> dict[str, float]:
    """Per-lane token volume (api_calls.key_name -> total tokens). Bubble size."""
    out: dict[str, float] = {}
    try:
        db = _connect_usage_db()
        rows = db.execute(
            "SELECT key_name, COALESCE(SUM(total_tokens),0) AS t FROM api_calls "
            "WHERE ts > ? GROUP BY key_name",
            (time.time() - hours_back * 3600,)
        ).fetchall()
        db.close()
        for r in rows:
            out[str(r[0])] = float(r[1] or 0)
    except Exception:
        pass
    return out


def load_current_quota_state() -> dict[str, float]:
    """Get current quota usage_pct per provider from api_calls token sums.

    For z.ai (ours/friend) anchors: weekly window starts at the provider's
    actual reset clock (from quota_clock registry), not rolling-7d.
    """
    # Lazy import quota_clock — optional, falls back to rolling.
    try:
        import sys as _sys
        _scrp = str(Path(__file__).resolve().parent / "src")
        if _scrp not in _sys.path:
            _sys.path.insert(0, _scrp)
        from quota_clock import window_start as _window_start
    except Exception:
        _window_start = lambda p, k, n: n - _WEEKLY_S_FALLBACK

    db = _connect_usage_db()
    db.row_factory = sqlite3.Row
    now = time.time()
    result = {}
    registry = dict(LANE_REGISTRY_STATIC)
    for provider in PROVIDER_TIER:
        if PROVIDER_TIER[provider] in ("quota", "flat", "included"):
            sess_start = now - 5 * 3600     # session stays rolling (no provider publishes a session anchor)
            weekly_start = _window_start(provider, "weekly", now)
            sess_tokens = db.execute(
                "SELECT COALESCE(SUM(total_tokens), 0) as t FROM api_calls "
                "WHERE key_name=? AND ts > ?", (provider, sess_start)
            ).fetchone()["t"]
            weekly_tokens = db.execute(
                "SELECT COALESCE(SUM(total_tokens), 0) as t FROM api_calls "
                "WHERE key_name=? AND ts > ?", (provider, weekly_start)
            ).fetchone()["t"]
            sess_limit, weekly_limit = _lane_limits(provider, registry)
            sess_pct = min(100.0, sess_tokens / sess_limit * 100) if sess_limit > 0 else 0
            weekly_pct = min(100.0, weekly_tokens / weekly_limit * 100) if weekly_limit > 0 else 0
            result[provider] = max(sess_pct, weekly_pct) / 100.0
        else:
            result[provider] = 0.0
    db.close()

    # OpenAI Codex is a percentage-window lane (weekly), not a token cap;
    # overlay the bridge snapshot written by codex_quota_bridge.py.
    try:
        snap = json.loads((BOT_DIR / "codex_quota.json").read_text())
        if isinstance(snap, dict) and "error" not in snap and "used_pct" in snap:
            result["openai_codex"] = max(0.0, min(1.0, float(snap["used_pct"]) / 100.0))
    except Exception:
        pass
    return result


def compute_theoretical_curve(provider: str, n_points: int = 200) -> tuple[np.ndarray, np.ndarray]:
    """Compute the theoretical price-vs-quota curve for a provider.

    Returns (usage_fractions, effective_prices).
    """
    tier = PROVIDER_TIER.get(provider, "per_token")
    base_rate = SEED_RATES.get(provider, 1.0)

    usage = np.linspace(0.0, 1.2, n_points)
    prices = np.zeros(n_points)

    if tier in ("quota",):
        # T1: MIN_EFFECTIVE_PRICE × max(0.0001, time_decay) × peak × health
        # Simplified: floor + quadratic ramp above onset
        prices = np.full(n_points, MIN_EFFECTIVE_PRICE)
        for i, u in enumerate(usage):
            if u > QUOTA_PRESSURE_ONSET:
                t = (u - QUOTA_PRESSURE_ONSET) / (1.0 - QUOTA_PRESSURE_ONSET)
                k = QUOTA_PRESSURE_ASYMPTOTE - 1.0
                factor = 1.0 + k * t / max(1e-6, 1.0 - t)
                if u >= 1.0:
                    factor = float("inf")
                prices[i] = MIN_EFFECTIVE_PRICE * factor
    elif tier in ("flat", "included"):
        # T3/T4: MIN_EFFECTIVE_PRICE + per-model pressure
        prices = np.full(n_points, MIN_EFFECTIVE_PRICE)
        for i, u in enumerate(usage):
            if u > QUOTA_PRESSURE_ONSET:
                t = (u - QUOTA_PRESSURE_ONSET) / (1.0 - QUOTA_PRESSURE_ONSET)
                k = QUOTA_PRESSURE_ASYMPTOTE - 1.0
                factor = 1.0 + k * t / max(1e-6, 1.0 - t)
                if u >= 1.0:
                    factor = QUOTA_PRESSURE_ASYMPTOTE  # cap for Ollama
                prices[i] = MIN_EFFECTIVE_PRICE * factor
    else:
        # T2/T5: base_rate (flat, no quota pressure)
        prices = np.full(n_points, base_rate)

    return usage, prices


# ── Renderers ────────────────────────────────────────────────────────────────

def render_envelope(outdir: Path, log_y: bool = True) -> Path:
    """V1: 2D price-vs-quota envelope curves for all providers."""
    fig, ax = plt.subplots(figsize=(12, 7))
    current_state = load_current_quota_state()

    for provider in sorted(PROVIDER_TIER, key=lambda p: SEED_RATES.get(p, 99)):
        usage, prices = compute_theoretical_curve(provider)
        color = lane_color(provider)
        linestyle = lane_linestyle(provider)
        label = provider
        ax.plot(usage * 100, prices, label=label, color=color, linestyle=linestyle, linewidth=1.5, alpha=0.8)

        # Mark current operating point
        cur_pct = current_state.get(provider, 0) * 100
        if cur_pct > 0:
            idx = min(int(cur_pct / 100 * len(usage)), len(usage) - 1)
            tier = PROVIDER_TIER.get(provider, "per_token")
            if tier in ("quota", "flat", "included"):
                # For quota-tier, the curve caps at asymptote
                # (MIN_EFFECTIVE_PRICE * QUOTA_PRESSURE_ASYMPTOTE),
                # not at SEED_RATES (which is the cold-start estimate).
                cur_price = min(prices[idx], MIN_EFFECTIVE_PRICE * QUOTA_PRESSURE_ASYMPTOTE) if not math.isinf(prices[idx]) else MIN_EFFECTIVE_PRICE * QUOTA_PRESSURE_ASYMPTOTE
            else:
                cur_price = prices[idx] if not math.isinf(prices[idx]) else SEED_RATES.get(provider, 1.0)
            ax.plot(cur_pct, cur_price, "o", color=color, markersize=6, zorder=5)

    ax.axvline(x=QUOTA_PRESSURE_ONSET * 100, color="gray", linestyle="--", alpha=0.5, label=f"onset ({QUOTA_PRESSURE_ONSET:.0%})")
    ax.axvline(x=100, color="red", linestyle="--", alpha=0.3, label="quota limit")

    ax.set_xlabel("Quota Usage (%)")
    ax.set_ylabel("Effective $/M tokens")
    ax.set_title("Price vs Quota — All Providers" + (" (log)" if log_y else " (linear)"))
    if log_y:
        ax.set_yscale("log")
        ax.set_ylim(bottom=MIN_EFFECTIVE_PRICE * 0.5, top=max(SEED_RATES.values()) * 3)
    ax.legend(loc="upper left", fontsize=7, ncol=2)
    ax.grid(True, alpha=0.3)
    ax.set_xlim(0, 120)

    outpath = outdir / "price-envelope.png"
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return outpath


def compute_bubble_points(realized: dict, quota: dict, tokens: dict) -> list[dict]:
    """Pure: per-provider bubble = (quota%, realized median $/M, size, measured)."""
    max_tok = max(tokens.values(), default=1.0) or 1.0
    pts = []
    for provider in sorted(PROVIDER_TIER, key=lambda p: SEED_RATES.get(p, 99)):
        samples = sorted(pr for _, pr in realized.get(provider, []))
        measured = bool(samples)
        y = samples[len(samples) // 2] if measured else SEED_RATES.get(provider, 1.0)
        if not y or not math.isfinite(y) or y <= 0:
            y = MIN_EFFECTIVE_PRICE
        tok = tokens.get(provider, 0.0)
        pts.append({
            "provider": provider,
            "x": max(0.0, min(120.0, quota.get(provider, 0.0) * 100.0)),
            "y": float(y),
            "size": (30 + 600 * (tok / max_tok) ** 0.5) if tok > 0 else 30.0,
            "measured": measured,
            "color": lane_color(provider),
        })
    return pts


def render_price_bubbles(outdir: Path, log_y: bool = True) -> Path:
    """V1 (measured): quota usage % (x) vs realized $/M (y, log), bubble = tokens.

    Replaces the synthetic envelope, which drew one identical theoretical curve
    per quota/flat provider and flat lines for per-token providers. This uses
    the *measured* operating point from routing_profit (realized price) and the
    live quota state; only providers with no measurement fall back to a hollow
    marker at their seed rate.
    """
    realized = load_realized_prices(168)
    quota = load_current_quota_state()
    tokens = load_provider_tokens(168)
    pts = compute_bubble_points(realized, quota, tokens)

    fig, ax = plt.subplots(figsize=(12, 7))
    for pt in pts:
        ax.scatter(pt["x"], pt["y"], s=pt["size"], color=pt["color"], alpha=0.75,
                   edgecolors=("black" if pt["measured"] else pt["color"]),
                   facecolors=(pt["color"] if pt["measured"] else "none"),
                   linewidths=1.2, zorder=5)
        ax.annotate(pt["provider"], (pt["x"], pt["y"]), fontsize=7, xytext=(4, 4),
                    textcoords="offset points", color="#333")

    # faint theoretical reference (quota-pressure shape), no longer the main line
    ref_u, ref_p = compute_theoretical_curve("ours")
    ax.plot(ref_u * 100, [p if math.isfinite(p) else np.nan for p in ref_p],
            color="gray", alpha=0.25, linewidth=1.0, linestyle="--",
            label="theoretical quota-pressure (reference)")
    ax.axvline(x=QUOTA_PRESSURE_ONSET * 100, color="gray", linestyle="--",
               alpha=0.4, label=f"onset ({QUOTA_PRESSURE_ONSET:.0%})")
    ax.axvline(x=100, color="red", linestyle="--", alpha=0.3, label="quota limit")

    ax.set_xlabel("Current quota usage (%)")
    ax.set_ylabel("Realized effective $/M tokens" + (" (log)" if log_y else ""))
    ax.set_title("Price vs Quota — measured operating points (bubble = tokens)"
                 + (" (log)" if log_y else ""))
    if log_y:
        ax.set_yscale("log")
    ax.set_xlim(0, 120)
    ax.legend(loc="upper left", fontsize=7, ncol=2)
    ax.grid(True, alpha=0.3, which="both")
    outpath = outdir / "price-bubbles.png"
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return outpath


def _load_caller_class_spend(hours_back: int = 168) -> list[tuple[str, int, float, float]]:
    """T1-7: aggregate api_calls spend per caller class.

    Returns ``[(caller, calls, total_tokens, cost_usd), ...]`` ordered by cost
    descending. Reads ``api_calls.caller`` (NULLs collapse to ``(unattributed)``).
    """
    db = _connect_usage_db()
    cutoff = time.time() - hours_back * 3600
    rows = db.execute(
        "SELECT COALESCE(caller, '(unattributed)') AS caller, COUNT(*), "
        "COALESCE(SUM(total_tokens), 0), COALESCE(SUM(cost_usd), 0) "
        "FROM api_calls WHERE ts > ? GROUP BY 1 ORDER BY 4 DESC",
        (cutoff,),
    ).fetchall()
    db.close()
    return [(str(r[0]), int(r[1]), float(r[2]), float(r[3])) for r in rows]


def _short_caller_label(caller: str, width: int = 38) -> str:
    """Compact a raw caller string (often ``<pid> <cmdline>``) for axis labels."""
    caller = caller.strip()
    if len(caller) <= width:
        return caller
    keep = (width - 1) // 2
    return caller[:keep] + "…" + caller[-keep:]


def render_caller_class_spend(outdir: Path, hours_back: int = 168,
                              top_n: int = 15) -> Path:
    """T1-7: Horizontal bars of spend ($) by caller class, last 7 days.

    ``api_calls.caller`` is high-cardinality (pid-prefixed command lines), so the
    chart shows the ``top_n`` spenders and folds the remainder into one
    ``(other, N callers)`` bar.
    """
    data = _load_caller_class_spend(hours_back=hours_back)
    if not data:
        return None

    if len(data) > top_n:
        head = data[:top_n]
        rest = data[top_n:]
        data = head + [(f"(other, {len(rest)} callers)",
                        sum(d[1] for d in rest), 0.0, sum(d[3] for d in rest))]

    data = list(reversed(data))  # largest at the top of the chart
    callers = [_short_caller_label(d[0]) for d in data]
    costs = [d[3] for d in data]
    calls = [d[1] for d in data]

    fig, ax = plt.subplots(figsize=(10, max(3, len(callers) * 0.5)))
    ypos = np.arange(len(callers))
    palette = plt.get_cmap("tab20").colors
    colors = [palette[i % len(palette)] for i in range(len(callers))]
    ax.barh(ypos, costs, color=colors, alpha=0.85, edgecolor="black", linewidth=0.6)
    ax.set_yticks(ypos)
    ax.set_yticklabels(callers, fontsize=8)
    for i, (cost, n) in enumerate(zip(costs, calls)):
        ax.text(cost, i, f"  ${cost:,.2f} · {n:,} calls", va="center", fontsize=7,
                color="#333")
    ax.set_xlabel("Spend (USD)")
    ax.set_title(f"Spend by caller class — last {hours_back // 24} days")
    ax.margins(x=0.18)
    ax.grid(True, axis="x", alpha=0.3)
    outpath = outdir / "caller-class-spend.png"
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return outpath


def load_observed_prices(hours_back: int = 168) -> dict[str, list[tuple[float, float]]]:
    """T1-5: observed $/M estimates from ``price_observations``.

    Returns ``{provider: [(ts, usd_per_m), ...]}`` ordered by ts.
    """
    db = _connect_usage_db()
    cutoff = time.time() - hours_back * 3600
    rows = db.execute(
        "SELECT ts, provider, rate_per_m FROM price_observations "
        "WHERE ts > ? AND rate_per_m > 0 ORDER BY ts",
        (cutoff,),
    ).fetchall()
    db.close()
    result: dict[str, list[tuple[float, float]]] = {}
    for ts, provider, rate in rows:
        result.setdefault(str(provider), []).append((float(ts), float(rate)))
    return result


def render_price_estimate_heatmap(outdir: Path, hours_back: int = 168) -> Path:
    """T1-5: provider × hourly-median observed $/M over time (LogNorm colour).

    Replaces the retired realized-price heatmap (F1 deletion).
    """
    data = load_observed_prices(hours_back=hours_back)
    if not data:
        return None

    now = time.time()
    n_hours = int(hours_back)
    providers = sorted(data.keys())
    buckets: list[list[list[float]]] = [[[] for _ in range(n_hours)] for _ in providers]
    for i, prov in enumerate(providers):
        for ts, rate in data[prov]:
            hour_idx = int((ts - (now - n_hours * 3600)) / 3600)
            if 0 <= hour_idx < n_hours:
                buckets[i][hour_idx].append(rate)

    matrix = np.full((len(providers), n_hours), np.nan)
    for i in range(len(providers)):
        for j in range(n_hours):
            if buckets[i][j]:
                matrix[i, j] = float(np.median(buckets[i][j]))

    valid = matrix[~np.isnan(matrix)]
    vmin = MIN_EFFECTIVE_PRICE
    vmax = float(valid.max()) if valid.size else vmin * 10
    if vmax <= vmin:
        vmax = vmin * 10

    fig, ax = plt.subplots(figsize=(14, max(4, len(providers) * 0.4)))
    display = np.copy(matrix)
    display[np.isnan(display)] = vmin * 0.5
    norm = mcolors.LogNorm(vmin=vmin, vmax=vmax)
    im = ax.imshow(display, aspect="auto", cmap="YlOrRd", norm=norm, interpolation="nearest")

    ax.set_yticks(range(len(providers)))
    ax.set_yticklabels(providers, fontsize=8)
    hour_bins = [now - (n_hours - i) * 3600 for i in range(n_hours)]
    ax.set_xticks(range(0, n_hours, 24))
    ax.set_xticklabels(
        [time.strftime("%m-%d", time.gmtime(hour_bins[i])) for i in range(0, n_hours, 24)],
        fontsize=7, rotation=45,
    )
    ax.set_xlabel("Time (UTC)")
    ax.set_title("Observed price estimate ($/M, hourly median, log colour) — Last 7 Days")
    plt.colorbar(im, ax=ax, label="$/M tokens (log)")

    outpath = outdir / "price-estimate-heatmap.png"
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return outpath


def render_quota_heatmap(outdir: Path) -> Path:
    """V3: Heatmap of quota usage_fraction over time (linear 0-100%)."""
    quota_data = load_quota_series(hours_back=48)
    if not quota_data:
        return None

    now = time.time()
    n_mins = 576  # 48h in 5-min buckets
    providers = sorted(quota_data.keys())
    bucket_bins = [now - (n_mins - i) * 300 for i in range(n_mins)]

    matrix = np.full((len(providers), n_mins), np.nan)
    for i, prov in enumerate(providers):
        for ts, frac in quota_data[prov]:
            min_idx = int((ts - (now - n_mins * 300)) / 300)
            if 0 <= min_idx < n_mins:
                matrix[i, min_idx] = frac * 100

    fig, ax = plt.subplots(figsize=(14, max(4, len(providers) * 0.4)))
    display = np.copy(matrix)
    display[np.isnan(display)] = 0

    im = ax.imshow(display, aspect="auto", cmap="RdYlGn_r", vmin=0, vmax=100, interpolation="nearest")

    ax.set_yticks(range(len(providers)))
    ax.set_yticklabels(providers, fontsize=8)
    ax.set_xticks(range(0, n_mins, 72))
    ax.set_xticklabels([time.strftime("%H:%M", time.gmtime(bucket_bins[i])) for i in range(0, n_mins, 72)], fontsize=7, rotation=45)
    ax.set_xlabel("Time (UTC, last 48h)")
    ax.set_title("Quota Usage (%) — Last 48h")
    plt.colorbar(im, ax=ax, label="Usage %")

    outpath = outdir / "quota-heatmap.png"
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return outpath


def render_ascii() -> str:
    """V7: ASCII block for Signal/terminal embedding.

    Includes a ``resets`` column showing hours-until-reset when an anchor is
    known (only z.ai publishes nextResetTime via quota_clock registry).
    """
    # Lazy import quota_clock — optional.
    try:
        import sys as _sys
        _scrp = str(Path(__file__).resolve().parent / "src")
        if _scrp not in _sys.path:
            _sys.path.insert(0, _scrp)
        from quota_clock import next_reset as _next_reset
    except Exception:
        _next_reset = lambda p, k="weekly": None

    current_state = load_current_quota_state()
    now = time.time()
    lines = ["📊 PRICE LANDSCAPE (current)", ""]
    # Compact: ONE line per lane. The old layout spent a second 22-char line on a
    # ░/█ bar for every lane (~350 chars of pure overhead), which is what pushed
    # the table past a single message and let the tail be cut in transit.
    lines.append(f"{'Provider':<16s} {'Tier':<10s} {'Quota%':>7s} {'$/M':>10s} {'Resets':>7s}")
    lines.append("-" * 54)

    for provider in sorted(PROVIDER_TIER, key=lambda p: SEED_RATES.get(p, 99)):
        tier = PROVIDER_TIER[provider]
        quota = current_state.get(provider, 0) * 100
        rate = SEED_RATES.get(provider, 1.0)

        if tier in ("quota", "flat", "included"):
            if quota > QUOTA_PRESSURE_ONSET * 100:
                effective = MIN_EFFECTIVE_PRICE * 2.5  # simplified
            else:
                effective = MIN_EFFECTIVE_PRICE
            tier_label = tier.upper()
        else:
            effective = rate
            tier_label = tier.upper()

        # Reset column — only for providers with known anchors
        reset_str = ""
        anchor_ts = _next_reset(provider, "weekly")
        if anchor_ts and anchor_ts > now:
            hrs = (anchor_ts - now) / 3600
            if hrs >= 24:
                reset_str = f"{hrs/24:.1f}d"
            else:
                reset_str = f"{hrs:.0f}h"

        lines.append(f"{provider:<16s} {tier_label:<10s} {quota:>6.1f}% ${effective:>8.4f}/M {reset_str:>7s}")


    lines.append("")
    # The lane count is printed so a TRUNCATED table is SELF-EVIDENT. That matters
    # more here than in most tables: the rows are price-ASCENDING, so truncation
    # removes the DEAREST lanes — the ones the reader most wants when asking what
    # things cost. A table that ends early must therefore ANNOUNCE that it is
    # short instead of reading as complete (asked-for after the 2026-10-15
    # incident in which only 4 of 16 lanes reached the operator unnoticed).
    #
    # The numerator is the count of lanes ACTUALLY RENDERED above, not
    # len(PROVIDER_TIER) (review LOW): if rendering ever skips a lane, the footer
    # must show 15/16 rather than a reassuring 16/16.
    _rendered = sum(1 for l in lines
                    if any(l.startswith(f"{p} ") for p in PROVIDER_TIER))
    lines.append(f"lanes={_rendered}/{len(PROVIDER_TIER)}  "
                 f"onset={QUOTA_PRESSURE_ONSET:.0%}  "
                 f"asymptote={QUOTA_PRESSURE_ASYMPTOTE}x  "
                 f"floor=${MIN_EFFECTIVE_PRICE}/M")
    return "\n".join(lines)


# ── Main ─────────────────────────────────────────────────────────────────────

# ── V8b lane registry ────────────────────────────────────────────────────────
# Single source of truth mapping every provider lane -> (kind, capacity).
#   token: token caps (weekly token limit) — stacked in Panel A.
#   usd:   balance lanes (routstrd/telnyx/ppq/neuralwatt) — absolute USD in
#          Panel B, NEVER token-stacked.
#   flat:  flat/included lanes (opencode_go) — hatched band, never stacked.
# Capacity comes from the limits table (static weekly token caps); the live
# /quota payload overlays used_pct/remaining and absorbs any extra lanes it
# carries that aren't in the static registry.

# ``capacity`` is the weekly token limit for token kind lanes (single source
# of truth — replaces the old hardcoded QUOTA_LIMITS dict in the loaders).
# ``session_capacity`` is the rolling 5h session cap used by load_current_
# quota_state for the max(session, weekly) usage fraction. Flat lanes carry
# numeric caps too (they ARE token-capped at the same 3.5B/500M as the other
# z.ai general lanes) but are rendered as a hatched band, never stacked.
# Explicit lane entries carry lane-SPECIFIC semantics only (a 14M z.ai cap, a
# percentage-window codex lane, USD balance lanes). Every other routed lane is
# derived from its flat_router tier and the survey overlay is merged in, so this
# dict is no longer the (drifting) source of truth for WHICH lanes exist.
_LANE_REGISTRY_EXPLICIT = {
    "ours":           {"kind": "token", "capacity": 14_000_000,     "session_capacity": 2_000_000},
    "friend":         {"kind": "token", "capacity": 14_000_000,     "session_capacity": 2_000_000},
    "ollama_cloud":   {"kind": "token", "capacity": 3_500_000_000,  "session_capacity": 500_000_000},
    "ollama_cloud_2": {"kind": "token", "capacity": 3_500_000_000,  "session_capacity": 500_000_000},
    # 4th ollama lane — twin of ollama_cloud / _2 (same 3.5B weekly cap).
    "ollama_cloud_4": {"kind": "token", "capacity": 3_500_000_000,  "session_capacity": 500_000_000},
    "opencode_go":    {"kind": "flat",  "capacity": 3_500_000_000,  "session_capacity": 500_000_000},
    "neuralwatt":     {"kind": "usd",   "capacity": None,           "session_capacity": None},
    "routstrd":       {"kind": "usd",   "capacity": None,           "session_capacity": None},
    "numes":         {"kind": "usd",   "capacity": None,           "session_capacity": None},
    "telnyx":         {"kind": "usd",   "capacity": None,           "session_capacity": None},
    "ppq":            {"kind": "usd",   "capacity": None,           "session_capacity": None},
    "openai_codex":   {"kind": "flat",  "capacity": None,           "session_capacity": None},
}

# Fallbacks for a lane absent from the registry (shouldn't happen in practice).
_DEFAULT_WEEKLY_LIMIT = 3_500_000_000
_DEFAULT_SESSION_LIMIT = 500_000_000


def _default_lane_entry(tier: str) -> dict:
    """Classify an otherwise-unknown lane from its flat_router tier."""
    if tier == "quota":
        return {"kind": "token", "capacity": 14_000_000,
                "session_capacity": 2_000_000}
    if tier in ("flat", "included"):
        return {"kind": "flat", "capacity": _DEFAULT_WEEKLY_LIMIT,
                "session_capacity": _DEFAULT_SESSION_LIMIT}
    # balance / per_token / unknown → absolute-USD lane (never token-stacked).
    return {"kind": "usd", "capacity": None, "session_capacity": None}


def _build_static_lane_registry() -> dict:
    """Derived defaults for every routed lane; explicit entries win."""
    reg = {lane: _default_lane_entry(tier)
           for lane, tier in PROVIDER_TIER.items()}
    reg.update({lane: dict(entry) for lane, entry in _LANE_REGISTRY_EXPLICIT.items()})
    return reg


LANE_REGISTRY_STATIC = _build_static_lane_registry()


def _merge_overlay() -> dict:
    """Merge viz_provider_overlay.json into the live tables. Fail-open.

    The overlay is the coverage survey's self-heal output. The router stays
    authoritative for lanes it declares (their tier/seed are never overridden);
    overlay-only endpoints are added. Additive and idempotent. Returns the
    overlay dict. Safe to call again after repointing VIZ_OVERLAY_PATH.
    """
    overlay = _load_provider_overlay(VIZ_OVERLAY_PATH)
    for name, meta in overlay["providers"].items():
        if not isinstance(meta, dict):
            continue
        if name not in _FLAT_TIER:
            if meta.get("tier"):
                PROVIDER_TIER[name] = str(meta["tier"])
            if meta.get("seed_rate") is not None:
                SEED_RATES[name] = float(meta["seed_rate"])
        if name not in LANE_REGISTRY_STATIC and name not in _LANE_REGISTRY_EXPLICIT:
            LANE_REGISTRY_STATIC[name] = _default_lane_entry(
                PROVIDER_TIER.get(name, "per_token"))
        lane_color(name)
        lane_linestyle(name)
    for name, entry in overlay["lanes"].items():
        # Explicit lane semantics (a 14M z.ai cap, a percentage-window lane) win
        # over the survey's derived guess.
        if name in _LANE_REGISTRY_EXPLICIT or not isinstance(entry, dict):
            continue
        LANE_REGISTRY_STATIC[name] = dict(entry)
    return overlay


_OVERLAY = _merge_overlay()

# Backfill a deterministic colour + linestyle for every lane now known, so no
# render can fall back to the anonymous #cccccc / "-" default.
for _lane in PROVIDER_TIER:
    lane_color(_lane)
    lane_linestyle(_lane)
for _lane in LANE_REGISTRY_STATIC:
    lane_color(_lane)
    lane_linestyle(_lane)


def _lane_limits(lane: str, registry: dict) -> tuple[int, int]:
    """Return (session_limit, weekly_limit) for a lane from the registry.

    Single source of truth; falls back to the generic z.ai general-lane caps
    only when the lane is absent entirely (never for a registry present lane).
    """
    entry = registry.get(lane) or {}
    sess = entry.get("session_capacity") or _DEFAULT_SESSION_LIMIT
    wkly = entry.get("capacity") or _DEFAULT_WEEKLY_LIMIT
    return int(sess), int(wkly)

QUOTA_ENDPOINT = "http://localhost:9099/quota"


def _fetch_quota_payload() -> Optional[dict]:
    """Fetch the live /quota payload from the local proxy. None on failure."""
    try:
        import urllib.request
        with urllib.request.urlopen(QUOTA_ENDPOINT, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def build_lane_registry(payload: Optional[dict]) -> dict:
    """Map every provider lane -> {kind, capacity}.

    Merges the static registry with any lanes the /quota payload carries, so
    extra lanes are absorbed automatically. Token capacities stay from the
    limits table (the payload's ``total`` is the session cap, not weekly).
    """
    reg = {lane: dict(entry) for lane, entry in LANE_REGISTRY_STATIC.items()}
    if payload:
        for lane, info in payload.items():
            if not isinstance(info, dict):
                continue
            if lane not in reg:
                # Unknown lane from payload — classify by shape.
                if "remaining_usd" in info or "total_credits_usd" in info:
                    reg[lane] = {"kind": "usd", "capacity": None, "session_capacity": None}
                elif info.get("regime") == "included":
                    reg[lane] = {"kind": "flat", "capacity": None, "session_capacity": None}
                else:
                    reg[lane] = {"kind": "token", "capacity": None, "session_capacity": None}
    return reg


def _rolling_window_sums(ts_arr, tok_arr, boundaries, window_s):
    """In-memory rolling window sums (numpy) — replaces per-hour SQL scans.

    ts_arr/tok_arr: parallel arrays of event timestamps and token counts.
    boundaries: list of window-end timestamps.
    Returns list of total tokens used in [b - window_s, b] for each b.
    """
    if len(ts_arr) == 0:
        return [0.0] * len(boundaries)
    order = np.argsort(ts_arr)
    ts_s = ts_arr[order]
    tok_s = tok_arr[order]
    prefix = np.concatenate(([0.0], np.cumsum(tok_s)))
    out = []
    for b in boundaries:
        i_end = int(np.searchsorted(ts_s, b, side="right"))
        i_start = int(np.searchsorted(ts_s, b - window_s, side="right"))
        out.append(float(prefix[i_end] - prefix[i_start]))
    return out


def _parse_usd_remaining(limit_remaining, raw_json):
    """Resolve a USD lane's remaining balance, reader-side.

    The api_burn collector writes ``limit_remaining=0.0`` for neuralwatt on
    every row (its kwh-included bucket is exhausted) while the real dollar
    balance lives in ``raw_json.remaining_usd``. When the mirror column is 0
    or None, fall back to parsing the raw_json payload (covers historical
    rows too — we do NOT patch the collector).

    Returns the best float balance, or None when nothing usable is present.
    """
    if limit_remaining is not None:
        try:
            rem = float(limit_remaining)
        except (TypeError, ValueError):
            rem = None
        if rem is not None and rem > 0:
            return rem
    # limit_remaining is 0 / None / unparseable → try raw_json.remaining_usd
    if raw_json:
        try:
            obj = json.loads(raw_json)
            rem = obj.get("remaining_usd")
            if rem is not None:
                return float(rem)
        except (ValueError, TypeError):
            return None
    return None


def _ffill_series(points, boundaries):
    """Forward-fill sparse (ts, value) points onto boundaries.

    Returns a list aligned to ``boundaries``; entries before the first point
    are None (no data yet).
    """
    vals = []
    idx = 0
    for b in boundaries:
        while idx < len(points) and points[idx][0] <= b:
            idx += 1
        vals.append(points[idx - 1][1] if idx > 0 else None)
    return vals


def _fmt_token_count(n: float) -> str:
    """Human-readable token/call count (e.g. 12_399_810 -> "12.4M")."""
    n = float(n or 0)
    if n >= 1e9:
        return f"{n / 1e9:.2f}B"
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}K"
    return str(int(n))


def render_headroom_weekly(outdir: Path) -> Path:
    """V8b: Dynamic 2-panel headroom over last 7 days.

    Panel A: token lanes remaining-headroom stacked area.
    Panel B: USD balance lanes as absolute USD (never stacked into tokens).
    Flat lanes (opencode_go) drawn as a hatched band, never stacked.

    Query fix: 1 query per pool (SELECT key_name, ts, total_tokens over the
    window) + numpy cumulative/rolling sums in memory — replaces the old
    168-bucket x N-pool per-hour SUM scan (the 1850-q bug).
    """
    payload = _fetch_quota_payload()
    registry = build_lane_registry(payload)

    now = time.time()
    n_hours = 168
    window_s = 7 * 86400
    hour_bins = [now - (n_hours - i) * 3600 for i in range(n_hours)]

    token_lanes = [l for l, e in registry.items() if e["kind"] == "token"]
    usd_lanes = [l for l, e in registry.items() if e["kind"] == "usd"]
    flat_lanes = [l for l, e in registry.items() if e["kind"] == "flat"]

    # ── Panel A data: token lanes (1 query per pool) ──
    token_series: dict[str, list[float]] = {}
    db = _connect_usage_db()
    db.row_factory = sqlite3.Row
    for lane in token_lanes:
        cap = registry[lane]["capacity"]
        if not cap:
            continue
        rows = db.execute(
            "SELECT ts, total_tokens FROM api_calls "
            "WHERE key_name=? AND ts > ? ORDER BY ts",
            (lane, now - window_s - 3600)
        ).fetchall()
        ts_arr = np.array([r["ts"] for r in rows], dtype=np.float64)
        tok_arr = np.array([r["total_tokens"] or 0 for r in rows], dtype=np.float64)
        used = _rolling_window_sums(ts_arr, tok_arr, hour_bins, window_s)
        token_series[lane] = [max(0.0, (cap - u) / 1e9) for u in used]

    # ── Panel B data: USD balance lanes (absolute USD) ──
    usd_series: dict[str, list[Optional[float]]] = {}
    burn_db = _connect_api_burn_db()
    burn_db.row_factory = sqlite3.Row
    for lane in usd_lanes:
        if lane == "telnyx":
            # Self-tracked: remaining = starting(10.0) - cumulative cost_usd.
            rows = db.execute(
                "SELECT ts, cost_usd FROM api_calls "
                "WHERE key_name=? AND cost_usd IS NOT NULL AND ts > ? ORDER BY ts",
                (lane, now - window_s - 3600)
            ).fetchall()
            spent = 0.0
            points = []
            for r in rows:
                spent += r["cost_usd"] or 0.0
                points.append((r["ts"], 10.0 - spent))
            usd_series[lane] = _ffill_series(points, hour_bins)
        else:
            rows = burn_db.execute(
                "SELECT collected_at, limit_remaining, raw_json FROM provider_balances "
                "WHERE provider=? AND collected_at > ? ORDER BY collected_at",
                (lane, now - window_s - 3600)
            ).fetchall()
            points = []
            for r in rows:
                try:
                    raw = r["raw_json"]
                except (KeyError, IndexError):
                    raw = None
                rem = _parse_usd_remaining(r["limit_remaining"], raw)
                if rem is not None:
                    points.append((r["collected_at"], rem))
            if not points and payload and isinstance(payload.get(lane), dict):
                # Fall back to a single live point from the /quota payload.
                rem = payload[lane].get("remaining_usd")
                if rem is not None:
                    points = [(now, rem)]
            usd_series[lane] = _ffill_series(points, hour_bins)

    # ── Flat-lane usage (for NAMED bands) ──
    # One query per flat lane over the window; used to label each band with its
    # real token/call volume (e.g. "opencode_go — 12.4M tokens / 370 calls (7d)").
    flat_usage: dict[str, tuple[int, int]] = {}
    for lane in flat_lanes:
        try:
            rows = db.execute(
                "SELECT ts, total_tokens FROM api_calls "
                "WHERE key_name=? AND ts > ? ORDER BY ts",
                (lane, now - window_s)
            ).fetchall()
        except Exception:
            rows = []
        tokens = int(sum(r["total_tokens"] or 0 for r in rows))
        calls = len(rows)
        flat_usage[lane] = (tokens, calls)
    db.close()
    burn_db.close()

    # ── Figure: two panels ──
    fig, (ax_a, ax_b) = plt.subplots(nrows=2, figsize=(14, 9), sharex=True)
    x = range(n_hours)

    # Panel A: token lanes — each drawn individually on a LOG y-axis so the
    # 14M z.ai lanes (ours/friend) stay visible next to the 3.5B ollama lanes.
    # Stacking is impossible on a log axis (bottom=0 breaks log scale), so each
    # lane is a separate headroom line, floor-clamped to stay visible.
    token_floor_b = 0.001  # 0.001B floor so a 0-headroom lane doesn't vanish on log
    panel_top_b = 5.0      # headroom top covering the 3.5B ollama lanes w/ margin
    colors = ["#1f77b4", "#2ca02c", "#90c3c4", "#ff7f0e", "#d62728", "#9467bd"]
    ci = 0
    for lane in token_lanes:
        vals = token_series.get(lane)
        if vals is None:
            continue
        arr = np.array([v if v and v > 0 else token_floor_b for v in vals],
                       dtype=float)
        color = lane_color(lane)
        ci += 1
        ax_a.plot(x, arr, color=color, linewidth=1.6, label=lane)

    # Flat lanes: each drawn as its own NAMED band (per-lane color) with a live
    # usage note (7d tokens / calls) so "included" lanes are individually
    # identifiable instead of one anonymous gray band.
    for lane in flat_lanes:
        tokens, calls = flat_usage.get(lane, (0, 0))
        color = lane_color(lane)
        note = f"{lane} — {_fmt_token_count(tokens)} tokens / {calls} calls (7d)"
        ax_a.axhspan(token_floor_b, panel_top_b, color=color,
                     alpha=0.18, hatch="//", label=note)

    ax_a.set_yscale("log")
    ax_a.set_ylabel("Weekly headroom (B tokens, log scale)")
    ax_a.set_title("Weekly Quota Headroom — Token Lanes (log scale)")
    ax_a.legend(loc="upper right", fontsize=8)
    ax_a.grid(True, alpha=0.2)
    ax_a.set_ylim(bottom=token_floor_b, top=panel_top_b)

    # Panel B: USD balance lanes (absolute, never stacked)
    for lane in usd_lanes:
        series = usd_series.get(lane)
        if not series or all(v is None for v in series):
            continue
        arr = np.array([v if v is not None else np.nan for v in series], dtype=np.float64)
        ax_b.plot(x, arr, linewidth=1.5, label=lane)
    ax_b.set_ylabel("Balance (USD)")
    ax_b.set_title("USD Balance Lanes (absolute, never token-stacked)")
    ax_b.legend(loc="upper right", fontsize=8)
    ax_b.grid(True, alpha=0.2)

    xticks = range(0, n_hours, 24)
    ax_b.set_xticks(xticks)
    ax_b.set_xticklabels([time.strftime("%m-%d", time.gmtime(hour_bins[i])) for i in xticks], fontsize=8)
    ax_b.set_xlabel("Date (UTC, last 7 days)")
    ax_b.set_xlim(0, n_hours)

    outpath = outdir / "headroom-weekly.png"
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return outpath


# ── V9 model-mix + V10 model x lane ─────────────────────────────────────────
# Per-model usage visualization. The model column is rich (48h calls:
# glm-5.3=4966, dsv4-flash=3497, glm-5.2=1812, glm-4.5-flash=907, kimi-k3=313)
# but was previously invisible. V9 shows token-share evolution over 7d; V10
# shows who-uses-which-model-on-which-key-at-what-cost.

def _load_model_token_series(hours_back: int = 168, bucket_s: int = 86400):
    """Load per-model token totals bucketed over time.

    Returns (series, boundaries) where:
      series: {model: [tokens_per_bucket, ...]} aligned to boundaries
      boundaries: list of bucket-end timestamps (len = hours_back*3600/bucket_s)
    """
    now = time.time()
    cutoff = now - hours_back * 3600
    n_buckets = max(1, int(hours_back * 3600 / bucket_s))
    boundaries = [now - (n_buckets - i) * bucket_s for i in range(n_buckets)]

    db = _connect_usage_db()
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT model, ts, total_tokens FROM api_calls "
            "WHERE ts > ? AND model IS NOT NULL AND model != '' ORDER BY ts",
            (cutoff,)
        ).fetchall()
    finally:
        db.close()

    series: dict[str, list[float]] = {}
    for r in rows:
        m = r["model"]
        tok = r["total_tokens"] or 0
        if m not in series:
            series[m] = [0.0] * n_buckets
        # Find the bucket this event falls into (last bucket = most recent).
        idx = int((r["ts"] - cutoff) // bucket_s)
        idx = min(max(idx, 0), n_buckets - 1)
        series[m][idx] += tok
    return series, boundaries


def render_model_mix(outdir: Path) -> Path:
    """V9: 7-day stacked area of TOKENS by model (share evolution).

    Answers "is glm-5.3 share growing". Each model is a stacked area; the
    top edge of each band shows that model's cumulative token share over the
    last 7 days. Filename model-mix-7d.png.
    """
    series, boundaries = _load_model_token_series(hours_back=168, bucket_s=86400)
    n_buckets = len(boundaries)
    x = range(n_buckets)

    fig, ax = plt.subplots(figsize=(14, 6))
    if series:
        # Order models by total tokens desc so the biggest sits at the bottom.
        ordered = sorted(series.items(), key=lambda kv: -sum(kv[1]))
        bottom = np.zeros(n_buckets)
        palette = ["#1f77b4", "#2ca02c", "#ff7f0e", "#d62728", "#9467bd",
                   "#8c564b", "#e377c2", "#7f7f7f", "#bcbd22", "#17becf"]
        for i, (model, vals) in enumerate(ordered):
            arr = np.array(vals, dtype=np.float64)
            color = palette[i % len(palette)]
            ax.fill_between(x, bottom, bottom + arr, alpha=0.6, color=color,
                            label=model)
            ax.plot(x, bottom + arr, color=color, linewidth=0.8)
            bottom = bottom + arr
        ax.set_ylim(bottom=0)
    else:
        ax.text(0.5, 0.5, "No model token data in last 7d",
                ha="center", va="center", transform=ax.transAxes)

    ax.set_ylabel("Tokens (7d, stacked)")
    ax.set_title("Model Mix — Token Share Evolution (last 7 days)")
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, alpha=0.2)

    xticks = range(0, n_buckets, max(1, n_buckets // 7))
    ax.set_xticks(list(xticks))
    ax.set_xticklabels([time.strftime("%m-%d", time.gmtime(boundaries[i]))
                        for i in xticks], fontsize=8)
    ax.set_xlabel("Date (UTC, last 7 days)")
    ax.set_xlim(0, n_buckets - 1)

    outpath = outdir / "model-mix-7d.png"
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return outpath


def _load_model_lane_tokens(hours_back: int = 168) -> dict[str, dict[str, float]]:
    """Load per-model token volume split by lane (key_name).

    Returns {model: {lane: total_tokens}} over the window.
    """
    now = time.time()
    cutoff = now - hours_back * 3600
    db = _connect_usage_db()
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT model, key_name, SUM(total_tokens) AS tok FROM api_calls "
            "WHERE ts > ? AND model IS NOT NULL AND model != '' "
            "AND key_name IS NOT NULL AND key_name != '' "
            "GROUP BY model, key_name",
            (cutoff,)
        ).fetchall()
    finally:
        db.close()
    result: dict[str, dict[str, float]] = {}
    for r in rows:
        result.setdefault(r["model"], {})[r["key_name"]] = r["tok"] or 0.0
    return result


def _load_model_realized_pm(hours_back: int = 168) -> dict[str, float]:
    """Load realized $/M per model from api_calls cost_usd.

    Returns {model: dollars_per_million} for models with positive cost.
    """
    now = time.time()
    cutoff = now - hours_back * 3600
    db = _connect_usage_db()
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT model, SUM(total_tokens) AS tok, SUM(cost_usd) AS cost "
            "FROM api_calls WHERE ts > ? AND model IS NOT NULL AND model != '' "
            "AND cost_usd > 0 GROUP BY model",
            (cutoff,)
        ).fetchall()
    finally:
        db.close()
    result: dict[str, float] = {}
    for r in rows:
        tok = r["tok"] or 0
        cost = r["cost"] or 0.0
        if tok > 0:
            result[r["model"]] = cost / tok * 1e6
    return result


def render_model_by_lane(outdir: Path) -> Path:
    """V10: HORIZONTAL stacked bars per model, segments = lanes.

    Right column annotates realized $/M per model (from api_calls cost_usd).
    Answers who-uses-which-model-on-which-key-at-what-cost.
    Filename model-by-lane.png.
    """
    m2l = _load_model_lane_tokens(hours_back=168)
    realized_pm = _load_model_realized_pm(hours_back=168)

    # Collect all lanes, ordered by total volume desc.
    lane_totals: dict[str, float] = {}
    for model, lanes in m2l.items():
        for lane, tok in lanes.items():
            lane_totals[lane] = lane_totals.get(lane, 0.0) + tok
    lanes = sorted(lane_totals, key=lambda l: -lane_totals[l])

    # Order models by total tokens desc (biggest at top).
    models = sorted(m2l, key=lambda m: -sum(m2l[m].values()))

    fig, ax = plt.subplots(figsize=(14, max(4, 0.5 * len(models) + 2)))
    if models:
        palette = ["#1f77b4", "#2ca02c", "#ff7f0e", "#d62728", "#9467bd",
                   "#8c564b", "#e377c2", "#7f7f7f", "#bcbd22", "#17becf"]
        y_pos = range(len(models))
        for i, model in enumerate(models):
            left = 0.0
            for j, lane in enumerate(lanes):
                tok = m2l[model].get(lane, 0.0)
                if tok <= 0:
                    continue
                color = palette[j % len(palette)]
                ax.barh(i, tok, left=left, color=color, edgecolor="white",
                        linewidth=0.3, label=lane if i == 0 else None)
                left += tok
        ax.set_yticks(list(y_pos))
        ax.set_yticklabels(models, fontsize=9)
        # Annotate realized $/M on the right of each bar.
        for i, model in enumerate(models):
            total = sum(m2l[model].values())
            pm = realized_pm.get(model)
            if pm is not None:
                ax.text(total, i, f"  ${pm:.3f}/M", va="center", fontsize=8,
                        color="#333333")
        ax.set_xlim(0, max(sum(m2l[m].values()) for m in models) * 1.25)
    else:
        ax.text(0.5, 0.5, "No model x lane data in last 7d",
                ha="center", va="center", transform=ax.transAxes)

    ax.set_xlabel("Tokens (7d)")
    ax.set_title("Model x Lane — Token Volume by Key (realized $/M on right)")
    if lanes:
        ax.legend(loc="lower right", fontsize=8)
    ax.grid(True, axis="x", alpha=0.2)

    outpath = outdir / "model-by-lane.png"
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return outpath


# ── V12 model x lane price (APPLES-TO-APPLES, 2026-10-12) ────────────────────
# The other price charts aggregate at the wrong grain: V1/V2 are provider-level
# (blended across every model a lane serves) and V10's $/M column is per-model
# blended across lanes. V12 compares the SAME model across providers — realized
# $/M from api_calls (cost_usd / tokens) PLUS the router's CURRENT quoted price
# from /v1/route_quote — so a lane choice is like-for-like.

def _load_model_lane_pm(hours_back: int = 168) -> dict:
    """Per (model, lane) realized $/M + cache-hit ratio + calls (7d)."""
    now = time.time()
    cutoff = now - hours_back * 3600
    db = _connect_usage_db()
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT model, key_name, SUM(total_tokens) AS tok, "
            "SUM(cost_usd) AS cost, SUM(COALESCE(cached_tokens,0)) AS cached, "
            "COUNT(*) AS calls FROM api_calls "
            "WHERE ts > ? AND model IS NOT NULL AND model != '' "
            "AND key_name IS NOT NULL AND key_name != '' "
            "GROUP BY model, key_name", (cutoff,)).fetchall()
    finally:
        db.close()
    out: dict = {}
    for r in rows:
        tok = r["tok"] or 0
        if tok <= 0:
            continue
        out.setdefault(str(r["model"]), {})[str(r["key_name"])] = {
            "pm": (r["cost"] or 0.0) / tok * 1e6,
            "tok": tok,
            "calls": r["calls"] or 0,
            "cache_hit_ratio": (r["cached"] or 0) / tok,
        }
    return out


def _load_quoted_prices(models) -> dict:
    """Current router quote per (model, lane) via /v1/route_quote (read-only)."""
    base = QUOTA_ENDPOINT.rsplit("/quota", 1)[0]
    out: dict = {}
    for m in models:
        out[str(m)] = {}
        try:
            import urllib.parse
            import urllib.request
            url = base + "/v1/route_quote?model=" + urllib.parse.quote(str(m))
            with urllib.request.urlopen(url, timeout=6) as r:
                d = json.loads(r.read().decode())
            for c in d.get("candidates", []):
                if c.get("lane"):
                    out[str(m)][str(c["lane"])] = c.get("effective_cost")
        except Exception:
            pass
    return out


def _lane_schedule_note() -> str:
    """One-line peak/off-peak schedule factors (deepseek, z.ai)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import peak_schedule as ps
        sched = ps.load_schedule()
        parts = []
        for prov in ("deepseek", "z.ai"):
            win, mult = ps.peak_window_and_mult(prov)
            spec = sched.get(prov) or {}
            off = spec.get("offpeak_mult")
            if win:
                parts.append(
                    f"{prov} peak x{mult:g} / offpeak x"
                    f"{(off if off is not None else 1):g}")
        return "  ".join(parts)
    except Exception:
        return ""


def render_model_lane_price(outdir: Path) -> Path:
    """V12: per-model x per-lane realized + quoted $/M (apples-to-apples)."""
    m2l = _load_model_lane_pm(hours_back=168)
    if not m2l:
        return None
    quoted = _load_quoted_prices(list(m2l.keys()))
    lanes = sorted({ln for d in m2l.values() for ln in d})
    models = sorted(m2l, key=lambda m: -sum(v["tok"] for v in m2l[m].values()))

    matrix = np.full((len(models), len(lanes)), np.nan)
    for i, m in enumerate(models):
        for j, ln in enumerate(lanes):
            cell = m2l[m].get(ln)
            if cell:
                matrix[i, j] = cell["pm"]

    fig, ax = plt.subplots(
        figsize=(max(8, len(lanes) * 1.1), max(3, len(models) * 0.7) + 1.5))
    disp = np.copy(matrix)
    valid = disp[~np.isnan(disp) & (disp > 0)]
    vmin = MIN_EFFECTIVE_PRICE
    vmax = float(valid.max()) if valid.size else vmin * 10
    if vmax <= vmin:
        vmax = vmin * 10
    disp[np.isnan(disp)] = vmin * 0.5
    im = ax.imshow(disp, aspect="auto", cmap="YlOrRd",
                   norm=mcolors.LogNorm(vmin=vmin, vmax=vmax),
                   interpolation="nearest")
    ax.set_xticks(range(len(lanes)))
    ax.set_xticklabels(lanes, rotation=30, ha="right", fontsize=8)
    ax.set_yticks(range(len(models)))
    ax.set_yticklabels(models, fontsize=8)
    for i, m in enumerate(models):
        for j, ln in enumerate(lanes):
            cell = m2l[m].get(ln)
            if not cell:
                continue
            q = quoted.get(str(m), {}).get(ln)
            txt = f"${cell['pm']:.3f}\n{_fmt_token_count(cell['tok'])}"
            if q is not None:
                txt += f"\n->${q:.3f}"
            ax.text(j, i, txt, ha="center", va="center", fontsize=6.5,
                    color="#111")
    note = _lane_schedule_note()
    title = ("Model x Lane — realized $/M (cell) + router quote (->) "
             "per (model, lane); subscription lanes ~$0 marginal")
    if note:
        title += f"\npeak schedule: {note}"
    ax.set_title(title, fontsize=9)
    plt.colorbar(im, ax=ax, label="$/M realized (log)")
    outpath = outdir / "model-lane-price.png"
    fig.savefig(outpath, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return outpath


# ── V11 ASCII insights strip ────────────────────────────────────────────────
# Triggered-only suggestion engine. render_insights() returns an ASCII strip
# that is EMPTY when no rule fires — it never fabricates a line.
#
# Prefix semantics:
#   ALERT   real money at risk (action needed)
#   EST     derived estimate / trend (labeled as such)
#   SUGGEST tunable waste (reweight / reclaim / tune)
#   NAG     repeated unaddressed issue (weekly dedupe)
#
# Caps:
#   hourly = red-only (ALERT) and <= 3 lines
#   daily  = <= 12 lines and ~1900 chars
#
# Schema-safety: every rule that touches optional columns (cache_hit,
# task_type, session_id, duration_ms) introspects PRAGMA table_info first and
# gracefully skips when the column is absent. cached_tokens is NOT in the live
# schema and is never assumed.

# Rule thresholds (all tunable via env; defaults documented inline).
# These are the 14 suggestion-engine thresholds from VIZ-P0B plus the two
# min-sample / share floor constants that keep rules false-positive damped.
INSIGHTS_MIN_CALLS = int(os.environ.get("VIZ_INSIGHTS_MIN_CALLS", "100"))
INSIGHTS_L1_IDLE_PCT = float(os.environ.get("VIZ_L1_IDLE_PCT", "0.05"))   # twin < 5% used
INSIGHTS_L1_ACTIVE_PCT = float(os.environ.get("VIZ_L1_ACTIVE_PCT", "0.20"))  # twin > 20% used
INSIGHTS_L2_EXHAUST_PCT = float(os.environ.get("VIZ_L2_EXHAUST_PCT", "0.90"))
INSIGHTS_L3_MIN_SAMPLES = int(os.environ.get("VIZ_L3_MIN_SAMPLES", "48"))
INSIGHTS_L3_DAYS = float(os.environ.get("VIZ_L3_DAYS", "14.0"))  # days-to-zero trigger
INSIGHTS_L4_ZOMBIE_H = float(os.environ.get("VIZ_L4_ZOMBIE_H", "72"))
INSIGHTS_C1_MIN_CALLS = int(os.environ.get("VIZ_C1_MIN_CALLS", "1000"))
INSIGHTS_C3_MULT = float(os.environ.get("VIZ_C3_MULT", "10.0"))
INSIGHTS_C3_MIN_SESSIONS = int(os.environ.get("VIZ_C3_MIN_SESSIONS", "10"))
INSIGHTS_M1_PP = float(os.environ.get("VIZ_M1_PP", "15.0"))
INSIGHTS_M1_MIN_SHARE = float(os.environ.get("VIZ_M1_MIN_SHARE", "0.05"))
INSIGHTS_M3_MIN_SHARE = float(os.environ.get("VIZ_M3_MIN_SHARE", "0.30"))  # >=30% traffic on locked lane
INSIGHTS_Q2_MULT = float(os.environ.get("VIZ_Q2_MULT", "2.0"))
INSIGHTS_Q2_MIN_CALLS = int(os.environ.get("VIZ_Q2_MIN_CALLS", "50"))
INSIGHTS_N1_NULL_PCT = float(os.environ.get("VIZ_N1_NULL_PCT", "0.90"))
INSIGHTS_E1_OVER_PCT = float(os.environ.get("VIZ_E1_OVER_PCT", "100.0"))


def _usage_columns() -> set:
    """Introspect api_calls columns (schema-safe). Empty set on failure."""
    try:
        db = _connect_usage_db()
        cols = {r[1] for r in db.execute("PRAGMA table_info(api_calls)").fetchall()}
        db.close()
        return cols
    except Exception:
        return set()


def _build_insights_ctx() -> dict:
    """Load live data into a ctx dict for the rule engine.

    Schema-safe: optional columns are only queried if present in PRAGMA.
    """
    cols = _usage_columns()
    now = time.time()
    h48 = now - 48 * 3600
    h7d = now - 7 * 86400
    h72 = now - 72 * 3600
    h14d = now - 14 * 86400

    ctx = {
        "now": now,
        "usage_columns": cols,
        "quota_state": load_current_quota_state(),
        "seed_rates": dict(SEED_RATES),
        "tiers": dict(PROVIDER_TIER),
        "lane_registry": dict(LANE_REGISTRY_STATIC),
        "quota_payload": _fetch_quota_payload() or {},
        "model_counts_48h": {},
        "model_counts_7d": {},
        "model_latency_48h": {},
        "lane_counts_48h": {},
        "lane_last_seen": {},
        "model_lane_48h": {},
        "session_stats": None,
        "balance_history": {},
        "cache_stats": None,
        "task_type_stats": None,
        "overall_avg_ms": None,
    }

    db = _connect_usage_db()
    db.row_factory = sqlite3.Row
    try:
        # Model counts (48h + 7d) and latency.
        rows = db.execute(
            "SELECT model, COUNT(*) c, AVG(duration_ms) avg_ms "
            "FROM api_calls WHERE ts > ? AND model IS NOT NULL AND model != '' "
            "GROUP BY model", (h48,)).fetchall()
        for r in rows:
            ctx["model_counts_48h"][r["model"]] = r["c"]
            if r["avg_ms"] is not None:
                ctx["model_latency_48h"][r["model"]] = (r["c"], r["avg_ms"])
        rows = db.execute(
            "SELECT model, COUNT(*) c FROM api_calls WHERE ts > ? "
            "AND model IS NOT NULL AND model != '' GROUP BY model", (h7d,)).fetchall()
        for r in rows:
            ctx["model_counts_7d"][r["model"]] = r["c"]

        # Lane counts + last-seen (48h) and model x lane.
        rows = db.execute(
            "SELECT key_name, model, COUNT(*) c, MAX(ts) last_ts "
            "FROM api_calls WHERE ts > ? AND key_name IS NOT NULL "
            "GROUP BY key_name, model", (h48,)).fetchall()
        for r in rows:
            lane = r["key_name"]
            ctx["lane_counts_48h"][lane] = ctx["lane_counts_48h"].get(lane, 0) + r["c"]
            ctx["lane_last_seen"][lane] = max(ctx["lane_last_seen"].get(lane, 0), r["last_ts"])
            if r["model"]:
                ctx["model_lane_48h"].setdefault(r["model"], {})[lane] = r["c"]

        # Overall avg latency (48h).
        row = db.execute(
            "SELECT AVG(duration_ms) a FROM api_calls WHERE ts > ? AND duration_ms IS NOT NULL",
            (h48,)).fetchone()
        if row and row["a"] is not None:
            ctx["overall_avg_ms"] = row["a"]

        # Cache stats — only if cache_hit column exists.
        if "cache_hit" in cols:
            row = db.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(cache_hit),0) h FROM api_calls WHERE ts > ?",
                (h48,)).fetchone()
            if row:
                ctx["cache_stats"] = (row["c"], row["h"])

        # task_type stats — only if task_type column exists.
        if "task_type" in cols:
            row = db.execute(
                "SELECT COUNT(*) c, SUM(CASE WHEN task_type IS NULL OR task_type='' "
                "THEN 1 ELSE 0 END) n FROM api_calls WHERE ts > ?", (h48,)).fetchone()
            if row:
                ctx["task_type_stats"] = (row["c"], row["n"] or 0)

        # Session stats — only if session_id column exists.
        if "session_id" in cols:
            row = db.execute(
                "SELECT COUNT(*) n, AVG(cnt) avg_calls, MAX(cnt) max_calls FROM ("
                "SELECT session_id, COUNT(*) cnt FROM api_calls WHERE ts > ? "
                "AND session_id IS NOT NULL AND session_id != '' GROUP BY session_id)",
                (h48,)).fetchone()
            if row and row["n"]:
                ctx["session_stats"] = (row["n"], row["avg_calls"] or 0.0, row["max_calls"] or 0)
    finally:
        db.close()

    # Balance history (14d) for USD lanes — OLS days-to-zero. Also enrich
    # quota_state with balance-lane usage_fraction so L2 lane-exhaust catches
    # balance-tier providers (e.g. neuralwatt 99.5%) that load_current_quota_state
    # reports as 0.0.
    try:
        bdb = _connect_api_burn_db()
        bdb.row_factory = sqlite3.Row
        rows = bdb.execute(
            "SELECT provider, collected_at, limit_remaining, usage_fraction "
            "FROM provider_balances "
            "WHERE collected_at > ? AND limit_remaining IS NOT NULL ORDER BY collected_at",
            (h14d,)).fetchall()
        bdb.close()
        latest_frac = {}
        for r in rows:
            ctx["balance_history"].setdefault(r["provider"], []).append(
                (r["collected_at"], r["limit_remaining"]))
            # Only overlay usage_fraction if the sample is fresh (<=24h), so a
            # stale balance (e.g. ppq last seen 260h ago) can't trigger a false
            # lane-exhaust ALERT.
            if r["usage_fraction"] is not None and (now - r["collected_at"]) <= 24 * 3600:
                latest_frac[r["provider"]] = r["usage_fraction"]
        # Overlay balance-lane usage_fraction onto quota_state (only where the
        # static loader left 0.0, i.e. balance-tier lanes).
        for prov, frac in latest_frac.items():
            if ctx["quota_state"].get(prov, 0.0) == 0.0:
                ctx["quota_state"][prov] = frac
    except Exception:
        pass

    return ctx


def _ols_slope(points):
    """Least-squares slope of (ts, value) points. Returns (slope_per_s, n)."""
    if len(points) < 2:
        return None, 0
    xs = np.array([p[0] for p in points], dtype=np.float64)
    ys = np.array([p[1] for p in points], dtype=np.float64)
    xm = xs.mean()
    ym = ys.mean()
    denom = float(((xs - xm) ** 2).sum())
    if denom == 0:
        return None, len(points)
    slope = float(((xs - xm) * (ys - ym)).sum() / denom)
    return slope, len(points)


# ── Rules ───────────────────────────────────────────────────────────────────

def rule_l1_idle_twin(ctx) -> Optional[str]:
    """L1: idle twin — same-cost, same-tier lane nearly idle while its twin works.

    Twins are lanes sharing the same seed rate AND the same tier (e.g. two
    ``included`` lanes like ollama_cloud / ollama_cloud_2). A flat lane is not
    a twin of an included lane even if the seed rate matches.
    """
    tiers = ctx["tiers"]
    for lane, entry in ctx["lane_registry"].items():
        tier = tiers.get(lane)
        if tier not in ("included", "flat"):
            continue
        rate = ctx["seed_rates"].get(lane)
        if rate is None:
            continue
        twins = [l for l in ctx["lane_registry"]
                 if l != lane and tiers.get(l) == tier
                 and ctx["seed_rates"].get(l) == rate]
        if not twins:
            continue
        idle = ctx["quota_state"].get(lane, 0.0)
        for twin in twins:
            active = ctx["quota_state"].get(twin, 0.0)
            if idle < INSIGHTS_L1_IDLE_PCT and active > INSIGHTS_L1_ACTIVE_PCT:
                return (f"SUGGEST {lane} idle at {idle*100:.1f}% vs {twin} "
                        f"{active*100:.1f}% (same ${rate:.2f}/mo) — reweight or reclaim")
    return None


def rule_l2_lane_exhaust(ctx) -> Optional[str]:
    """L2: lane exhaust — a lane near/at its cap.

    Emits one ALERT per exhausted lane (multi-line), so e.g. both ours (100%)
    and neuralwatt (99.5%) surface rather than only the first in iteration order.
    """
    alerts = []
    for lane, frac in sorted(ctx["quota_state"].items(), key=lambda kv: -kv[1]):
        if frac >= INSIGHTS_L2_EXHAUST_PCT:
            alerts.append(f"ALERT {lane} at {frac*100:.1f}% used — near exhaust, "
                          f"reweight traffic off this lane")
    return "\n".join(alerts) if alerts else None


def rule_l3_days_to_zero_ols(ctx) -> Optional[str]:
    """L3: days-to-zero OLS projection on rolling window (USD balance lanes)."""
    for lane, hist in ctx["balance_history"].items():
        if len(hist) < INSIGHTS_L3_MIN_SAMPLES:
            continue
        slope, n = _ols_slope(hist)
        if slope is None or slope >= 0:
            continue  # not draining
        last = hist[-1][1]
        if last <= 0:
            continue
        days = last / (-slope * 86400)
        if days < 0:
            continue
        if days <= INSIGHTS_L3_DAYS:  # only surface when meaningful
            return (f"EST {lane} balance ${last:.2f} draining at ${-slope*86400:.2f}/day "
                    f"→ ~{days:.0f} days to zero (OLS, {n} samples)")
    return None


def rule_l4_zombie_key(ctx) -> Optional[str]:
    """L4: zombie key — lane carrying zero traffic for >72h."""
    now = ctx["now"]
    for lane, last_ts in ctx["lane_last_seen"].items():
        if ctx["lane_counts_48h"].get(lane, 0) == 0 and (now - last_ts) > INSIGHTS_L4_ZOMBIE_H * 3600:
            hrs = (now - last_ts) / 3600
            return (f"SUGGEST {lane} zombie — zero traffic for {hrs:.0f}h, "
                    f"reclaim or reweight")
    return None


def rule_c1_cache_worth(ctx) -> Optional[str]:
    """C1: cache-worth — zero cache hits over many calls."""
    if ctx["cache_stats"] is None:
        return None  # cache_hit column absent — graceful skip
    total, hits = ctx["cache_stats"]
    if total < INSIGHTS_C1_MIN_CALLS:
        return None
    if hits == 0:
        return (f"SUGGEST semantic cache 0 hits/{total} calls (48h) — "
                f"enable/tune or drop")
    return None


def rule_c3_runaway_session(ctx) -> Optional[str]:
    """C3: runaway session — single session consuming >> median."""
    if ctx["session_stats"] is None:
        return None
    n, avg, mx = ctx["session_stats"]
    if n < INSIGHTS_C3_MIN_SESSIONS or avg <= 0:
        return None
    if mx > INSIGHTS_C3_MULT * avg:
        return (f"SUGGEST runaway session — top session {mx} calls vs avg {avg:.0f} "
                f"({n} sessions, 48h)")
    return None


def rule_m1_mix_drift(ctx) -> Optional[str]:
    """M1: model-mix drift — share change WoW (7d vs 48h) beyond threshold."""
    if not ctx["model_counts_7d"] or not ctx["model_counts_48h"]:
        return None
    tot7 = sum(ctx["model_counts_7d"].values())
    tot48 = sum(ctx["model_counts_48h"].values())
    if tot7 <= 0 or tot48 <= 0:
        return None
    for model, c7 in ctx["model_counts_7d"].items():
        share7 = c7 / tot7
        if share7 < INSIGHTS_M1_MIN_SHARE:
            continue
        c48 = ctx["model_counts_48h"].get(model, 0)
        share48 = c48 / tot48
        delta_pp = (share48 - share7) * 100
        if abs(delta_pp) >= INSIGHTS_M1_PP:
            direction = "up" if delta_pp > 0 else "down"
            return (f"SUGGEST model-mix drift — {model} share {share7*100:.0f}%→"
                    f"{share48*100:.0f}% ({direction} {abs(delta_pp):.0f}pp WoW)")
    return None


def rule_m2_model_lane_mismatch(ctx) -> Optional[str]:
    """M2: expensive model on a paid lane while a flat lane sits idle."""
    # Find flat lanes with zero traffic.
    flat_idle = [l for l, e in ctx["lane_registry"].items()
                 if e.get("kind") == "flat" and ctx["lane_counts_48h"].get(l, 0) == 0]
    if not flat_idle:
        return None
    # Find paid/quota lanes carrying traffic.
    for model, lanes in ctx["model_lane_48h"].items():
        for lane, cnt in lanes.items():
            tier = ctx["tiers"].get(lane, "per_token")
            if tier in ("quota", "per_token") and cnt >= INSIGHTS_MIN_CALLS:
                return (f"SUGGEST {model} on {lane} (paid) while {flat_idle[0]} "
                        f"(flat) idle — consider reweight")
    return None


def rule_q2_latency_outlier(ctx) -> Optional[str]:
    """Q2: latency outlier — a model's avg latency >> overall avg."""
    if ctx["overall_avg_ms"] is None or ctx["overall_avg_ms"] <= 0:
        return None
    for model, (calls, avg_ms) in ctx["model_latency_48h"].items():
        if calls < INSIGHTS_Q2_MIN_CALLS:
            continue
        if avg_ms > INSIGHTS_Q2_MULT * ctx["overall_avg_ms"]:
            return (f"SUGGEST {model} avg {avg_ms/1000:.1f}s/call vs overall "
                    f"{ctx['overall_avg_ms']/1000:.1f}s — slow lane or giant context")
    return None


def rule_n1_task_type_nag(ctx) -> Optional[str]:
    """N1: task_type NAG — most calls lack task_type (weekly dedupe)."""
    if ctx["task_type_stats"] is None:
        return None  # task_type column absent — graceful skip
    total, null_calls = ctx["task_type_stats"]
    if total < INSIGHTS_MIN_CALLS:
        return None
    if null_calls / total >= INSIGHTS_N1_NULL_PCT:
        return (f"NAG {null_calls/total*100:.1f}% of calls lack task_type — "
                f"1-line router fix unlocks per-task cost")
    return None


def rule_e1_weekly_over_budget(ctx) -> Optional[str]:
    """E1: weekly over-budget projection from the /quota payload."""
    for lane, info in ctx["quota_payload"].items():
        if not isinstance(info, dict):
            continue
        for pred in info.get("predictions", []):
            if pred.get("window") != "weekly":
                continue
            if pred.get("will_exhaust") and pred.get("projected_total_pct", 0) >= INSIGHTS_E1_OVER_PCT:
                return (f"ALERT {lane} weekly projected {pred['projected_total_pct']:.0f}% "
                        f"of quota — over budget, reweight now")
    return None


def rule_m3_heavy_on_locked_lane(ctx) -> Optional[str]:
    """M3: heavy traffic on a locked / over-budget lane while a cheaper twin idles.

    Catches the "54% of traffic on 'ours' while z.ai quota probe inactive" case:
    a quota lane that is locked (weekly 100%) or over-budget still carries a
    large share of 48h traffic, while a same-tier twin (e.g. ollama_cloud) has
    headroom. Suggests reweighting off the exhausted lane.
    """
    # Identify locked / over-budget quota lanes from the payload.
    locked = set()
    for lane, info in ctx["quota_payload"].items():
        if not isinstance(info, dict):
            continue
        if info.get("locked") or info.get("locked_pct", 0) >= 100:
            locked.add(lane)
        for pred in info.get("predictions", []):
            if pred.get("window") == "weekly" and pred.get("will_exhaust"):
                locked.add(lane)
    if not locked:
        return None

    total = sum(ctx["lane_counts_48h"].values())
    if total <= 0:
        return None
    for lane in locked:
        cnt = ctx["lane_counts_48h"].get(lane, 0)
        share = cnt / total
        if share >= INSIGHTS_M3_MIN_SHARE:  # >= threshold share of traffic on an exhausted lane
            return (f"SUGGEST {share*100:.0f}% of 48h traffic on {lane} (locked/"
                    f"over-budget) — reweight to a lane with headroom")
    return None


# All rules, in display order. Each returns a line string or None.
_INSIGHT_RULES = [
    rule_l2_lane_exhaust,      # ALERT
    rule_e1_weekly_over_budget,  # ALERT
    rule_l3_days_to_zero_ols,  # EST
    rule_l1_idle_twin,         # SUGGEST
    rule_l4_zombie_key,        # SUGGEST
    rule_c1_cache_worth,       # SUGGEST
    rule_c3_runaway_session,   # SUGGEST
    rule_m1_mix_drift,         # SUGGEST
    rule_m2_model_lane_mismatch,  # SUGGEST
    rule_m3_heavy_on_locked_lane,  # SUGGEST
    rule_q2_latency_outlier,   # SUGGEST
    rule_n1_task_type_nag,     # NAG
]


def _load_nag_state(path) -> dict:
    path = Path(path)
    try:
        if path.exists():
            return json.loads(path.read_text())
    except Exception:
        pass
    return {}


def _save_nag_state(path, state: dict):
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state))
    except Exception:
        pass


def render_insights(mode: str = "daily", ctx: Optional[dict] = None,
                    nag_state_file: Optional[Path] = None) -> str:
    """V11: triggered-only ASCII insights strip.

    Returns an empty string when no rule fires. ``mode`` is "hourly" (red-only
    ALERT, <=3 lines) or "daily" (<=12 lines, ~1900 chars). NAG rules are
    deduped weekly via a persistent state file.
    """
    if ctx is None:
        ctx = _build_insights_ctx()

    if nag_state_file is None:
        nag_state_file = DEFAULT_OUTDIR / "insights-nag-state.json"

    lines = []
    for rule in _INSIGHT_RULES:
        try:
            out = rule(ctx)
        except Exception:
            continue  # a rule must never crash the strip
        if not out:
            continue
        # A rule may return multiple lines (e.g. L2 one ALERT per exhausted lane).
        for ln in out.split("\n"):
            if ln.strip():
                lines.append(ln)

    # NAG weekly dedupe.
    if nag_state_file is not None:
        state = _load_nag_state(nag_state_file)
        week = int(ctx["now"] // (7 * 86400))
        deduped = []
        for line in lines:
            if line.startswith("NAG"):
                key = line.split(" ", 1)[0] + ":" + line.split(" ", 1)[1][:40]
                if state.get(key) == week:
                    continue  # already nagged this week
                state[key] = week
                deduped.append(line)
            else:
                deduped.append(line)
        lines = deduped
        _save_nag_state(nag_state_file, state)

    if not lines:
        return ""

    if mode == "hourly":
        # Red-only (ALERT) and <= 3 lines.
        lines = [l for l in lines if l.startswith("ALERT")][:3]
    else:
        # Daily: <= 12 lines, ~1900 chars.
        lines = lines[:12]

    if not lines:
        return ""

    strip = "\n".join(lines)
    if len(strip) > 1900:
        strip = strip[:1900]
    return strip


def render_all(outdir: Path = None, log_y: bool = True) -> list[Path]:
    """Render all visualizations. Returns list of output file paths."""
    if outdir is None:
        outdir = DEFAULT_OUTDIR
    outdir.mkdir(parents=True, exist_ok=True)
    _refresh_codex_quota()

    rendered = []
    try:
        p = render_price_bubbles(outdir, log_y=log_y)
        rendered.append(p)
    except Exception as e:
        print(f"V1 envelope: {e}", file=sys.stderr)
    try:
        p = render_price_estimate_heatmap(outdir)
        if p:
            rendered.append(p)
    except Exception as e:
        print(f"V2 price-estimate heatmap: {e}", file=sys.stderr)
    try:
        p = render_quota_heatmap(outdir)
        if p:
            rendered.append(p)
    except Exception as e:
        print(f"V3 quota heatmap: {e}", file=sys.stderr)
    try:
        p = render_caller_class_spend(outdir)
        if p:
            rendered.append(p)
    except Exception as e:
        print(f"T1-7 caller-class spend: {e}", file=sys.stderr)

    # ASCII always
    ascii_text = render_ascii()
    (outdir / "ascii-summary.txt").write_text(ascii_text)
    rendered.append(outdir / "ascii-summary.txt")

    # V11: ASCII insights strip — triggered-only, prepended to the digest.
    # Silent (empty) when no rule fires. Written to insights-strip.txt so the
    # sender can prepend it to the digest message.
    try:
        insights = render_insights(mode="daily")
        (outdir / "insights-strip.txt").write_text(insights)
        if insights:
            rendered.append(outdir / "insights-strip.txt")
    except Exception as e:
        print(f"V11 insights: {e}", file=sys.stderr)

    # B4 (provider-clock-alignment): shadow validation — log rolling vs
    # anchored weekly % for any provider with a known anchor. Hourly cron
    # → 48h of side-by-side data helps spot divergence >2 points.
    try:
        import sys as _sys
        _scrp = str(Path(__file__).resolve().parent / "src")
        if _scrp not in _sys.path:
            _sys.path.insert(0, _scrp)
        from quota_clock import next_reset as _qnext, window_start as _qws, _load_state as _qstate
        state = _qstate()
        if state:
            log_path = outdir / "shadow-comparison.jsonl"
            now = time.time()
            db = _connect_usage_db()
            entries = []
            for prov, entry in state.items():
                anchor = entry.get("weekly_anchor_ts")
                if not anchor:
                    continue
                wkly_limit = 14_000_000 if prov in ("ours", "friend") else 3_500_000_000
                anchored_start = _qws(prov, "weekly", now)
                rolling_start = now - 7 * 86400
                anchored_tok = db.execute(
                    "SELECT COALESCE(SUM(total_tokens),0) FROM api_calls WHERE key_name=? AND ts > ?",
                    (prov, anchored_start)).fetchone()[0]
                rolling_tok = db.execute(
                    "SELECT COALESCE(SUM(total_tokens),0) FROM api_calls WHERE key_name=? AND ts > ?",
                    (prov, rolling_start)).fetchone()[0]
                entries.append({
                    "ts": now,
                    "provider": prov,
                    "anchored_pct": min(100.0, anchored_tok / wkly_limit * 100),
                    "rolling_pct": min(100.0, rolling_tok / wkly_limit * 100),
                })
            db.close()
            if entries:
                with open(log_path, "a") as f:
                    for e in entries:
                        f.write(json.dumps(e) + "\n")
                # Cap at ~1000 lines
                if log_path.exists() and log_path.stat().st_size > 30_000:
                    lines = log_path.read_text().splitlines()
                    log_path.write_text("\n".join(lines[-500:]) + "\n")
    except Exception:
        pass

    # V8: headroom-weekly.png — total remaining quota over last 7d
    try:
        p = render_headroom_weekly(outdir)
        if p:
            rendered.append(p)
    except Exception as e:
        print(f"V8 headroom: {e}", file=sys.stderr)

    # V9: model-mix-7d.png — 7d stacked area of tokens by model (share evolution)
    try:
        p = render_model_mix(outdir)
        if p:
            rendered.append(p)
    except Exception as e:
        print(f"V9 model mix: {e}", file=sys.stderr)

    # V10: model-by-lane.png — horizontal stacked bars, model rows x lane cols,
    # with realized $/M annotation column.
    try:
        p = render_model_by_lane(outdir)
        if p:
            rendered.append(p)
    except Exception as e:
        print(f"V10 model by lane: {e}", file=sys.stderr)
    try:
        p = render_model_lane_price(outdir)
        if p:
            rendered.append(p)
    except Exception as e:
        print(f"V12 model x lane price: {e}", file=sys.stderr)

    # Kev decision/usage/outcome panels. kev_viz.py is deployed next to this
    # file; a missing module degrades to a warning, never blocks price_viz.
    try:
        import kev_viz
        rendered.extend(kev_viz.render_all(outdir))
    except Exception as e:
        print(f"Kev panels: {e}", file=sys.stderr)

    return rendered


if __name__ == "__main__":
    log_mode = "--linear" not in sys.argv
    outdir_arg = None
    for arg in sys.argv[1:]:
        if arg.startswith("--outdir="):
            outdir_arg = Path(arg.split("=", 1)[1])

    files = render_all(outdir=outdir_arg or DEFAULT_OUTDIR, log_y=log_mode)
    print(f"Rendered {len(files)} files:")
    for f in files:
        print(f"  {f}")
    print()
    print(render_ascii())
    print()
    insights = render_insights(mode="daily")
    if insights:
        print("── INSIGHTS ──")
        print(insights)