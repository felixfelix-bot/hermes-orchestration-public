#!/usr/bin/env python3
"""flat_router.py — flat router: select_provider() as the PRIMARY router.

Implements the flat-hierarchy provider selection described in
~/.hermes/profiles/manager/state/flat-router-design.md (§2).

This module REPLACES the old best_key() routing as the primary path
(Phase 3 full cutover, 2026-08-24). The old best_key() chain in
production/zai_proxy.py is retained as the ROLLBACK path: touch
~/.hermes/bot/.disable_flat_router to fall back to it.

Key design principles:
  - All providers are equal (no z.ai preference).
  - Model matching is a first-class filter.
  - Health gating excludes unhealthy providers before cost comparison.
  - Cost ordering uses the existing RoutingOptimizer / Kalman infrastructure.
  - Never raises — all failures produce safe defaults.

Author: Hermes Agent (manager profile)
Date: 2026-08-24
Phase: 3 (primary router; best_key() retained as rollback only)
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import yaml

# ── Path bootstrap ──────────────────────────────────────────────────────────
# Repo copy: works in two layouts without editing.
#   * repo checkout — this file at repo root, zai_proxy.py in production/,
#     Kalman modules (price_kalman, consumption_kalman) in src/
#   * deployed host — this file copied next to zai_proxy.py (e.g.
#     ~/.hermes/bot/), Kalman modules from ~/merchant-routing-engine/src
# Entries added later take import priority, so the repo layout wins when
# running the in-repo test suite; deployed-host paths only fill gaps.
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in [
    os.path.expanduser("~/.hermes/bot"),                      # deployed host layout
    os.path.expanduser("~/merchant-routing-engine"),          # (legacy fallback)
    os.path.expanduser("~/merchant-routing-engine/src"),
    _HERE,                                                    # repo root / host dir
    os.path.join(_HERE, "src"),                               # repo src/ modules
    os.path.join(_HERE, "production"),                        # repo production/zai_proxy.py
]:
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

# ── Shared routing state (single source of truth) ───────────────────────────
# Read funding/delivery/manual-disable directly from router_state instead of
# reaching into a possibly-separate `zai_proxy` module object. See router_state.py.
import router_state as _router_state
try:  # WS2A — durable in-memory filter state across restarts/failovers
    import kalman_state as _kalman_state
except Exception:  # pragma: no cover
    _kalman_state = None

# ── Provider time-of-day PRICE schedule (peak/off-peak) ─────────────────────
# The single source of "is this lane expensive right now?". Optional: a missing
# module/file must never break routing (peak_factor/base_rate fail to 1.0/None).
try:
    import peak_schedule as _peak_schedule
except Exception:  # pragma: no cover - defensive
    _peak_schedule = None

# ── Lazy imports from zai_proxy (avoid circular at module-load) ─────────────
# These are resolved at call time so importing this module never crashes.

def _resolve(name: str):
    """Resolve a name from zai_proxy module, returning None on failure."""
    try:
        import zai_proxy
        return getattr(zai_proxy, name, None)
    except Exception:
        return None


# ── ProviderCandidate ───────────────────────────────────────────────────────

@dataclass
class ProviderCandidate:
    """One viable provider in the flat routing candidate list.

    Attributes:
        name: provider name (e.g., "ppq", "ours", "ollama_cloud")
        model: model name to send to this provider
        effective_cost: $/M effective cost (float('inf') if unreachable)
        dispatch_fn: callable — the Handler._try_* method to invoke.
                     None for the fallback candidate.
        reason: why this provider was chosen/ranked
    """
    name: str
    model: str
    effective_cost: float
    dispatch_fn: Callable | None
    reason: str = ""
    quota_diagnostics: dict = field(default_factory=dict)


# ── Model alias canonicalization (2026-08-27 fix; V4.1 consolidation 2026-09-27)
# Short-form / tagged model IDs that clients (cron jobs, workers, ollama
# habits) send but that only match ONE provider's registry entry (opencode_go)
# unless normalized. Mapping them to the canonical form lets ALL providers
# compete — market-driven routing (Felix-approved).
# Incident 2026-08-25: 2,305 prod requests for short forms got single-candidate
# lists; when opencode_go hit 429 weekly-cap + 403 RegionError, they 503'd.
#
# 2026-09-27 (pr/ds-v41-consolidation) — OPERATOR DIRECTIVE, verbatim:
#   "please note that deepseek v4 flash and deepseek v4.1 flash are not the
#    same. I want to make sure that we send our traffic through v4.1 flash,
#    not through v4 flash. Please check if this mistake is wired in to our
#    setup anywhere?"
#
# DeepSeek V4 Flash and DeepSeek V4.1 Flash are DIFFERENT models (V4.1 is both
# better and cheaper — see state/fleet/model_benchmarks.yaml + the chutes price
# $0.0753/M for the V4 tag vs DeepSeek V4.1 at $0.035/M). The fleet previously
# carried TWO canonicals for the family: "deepseek/deepseek-flash" (V4.1) and
# "deepseek/deepseek-v4-flash" (the older V4, served by genuinely older weights
# on chutes/neuralwatt/openrouter/deepinfra/ppq/opencode_go/deepseek-direct).
# ~20% of DeepSeek-family volume landed on the older/retired V4 endpoints.
#
# There is now EXACTLY ONE canonical — "deepseek/deepseek-flash" (V4.1 Flash) —
# and every legacy/V4 spelling ALIASES to it. This mirrors DeepSeek's own vendor
# behaviour: the legacy names are still accepted upstream and are served with
# V4.1 Flash weights at Flash pricing. (Doctrine note: this deliberately
# REPLACES the older "no silent substitution — keep the legacy id on genuinely
# older weights" rule for this family. The vendor itself declares the legacy
# names equivalent, so aliasing is canonicalization, not substitution.)
MODEL_ALIASES: dict[str, str] = {
    # ── DeepSeek-flash family → the ONE V4.1 canonical ──────────────────────
    "deepseek-flash":               "deepseek/deepseek-flash",
    "deepseek-v4.1-flash":          "deepseek/deepseek-flash",
    "deepseek/deepseek-v4.1-flash": "deepseek/deepseek-flash",
    # 1017 is a DISTINCT newer weights snapshot (20261017) — NOT an alias of
    # the base V4.1 Flash. Only its own spellings canonicalize to it.
    "deepseek-v4.1-flash-1017":          "deepseek/deepseek-v4.1-flash-1017",
    "deepseek/deepseek-v4.1-flash-1017": "deepseek/deepseek-v4.1-flash-1017",
    # 2026-12-15: 1214 is its own weights snapshot (20261214) and the primary
    # DeepSeek V4.1 Flash checkpoint where a lane serves it. Never alias it to
    # 1017 or the unversioned base flash.
    "deepseek-v4.1-flash-1214":          "deepseek/deepseek-v4.1-flash-1214",
    "deepseek/deepseek-v4.1-flash-1214": "deepseek/deepseek-v4.1-flash-1214",
    # 2026-10-25 OpenRouter allowlist: native ids -> canonical ids.
    "moonshotai/kimi-k3.1-pro":     "kimi-k3.1",
    "kimi-k3.1-pro":                "kimi-k3.1",
    "z-ai/glm-5.3":                 "glm-5.3",
    "z-ai/glm-5.3-flash":           "glm-5.3-flash",
    # Legacy V4 spellings (the older model) — must NOT reach older-V4 weights.
    "deepseek-v4-flash":            "deepseek/deepseek-flash",
    "deepseek/deepseek-v4-flash":   "deepseek/deepseek-flash",
    "deepseek/v4-flash":            "deepseek/deepseek-flash",
    "deepseek-v4-flash-0731":       "deepseek/deepseek-flash",
    # ollama's RETIRED colon tag (HTTP 410 since 2026-09-25). Kept as an alias
    # so a stale caller spelling it is served by V4.1 instead of getting a 410.
    "deepseek-v4-flash:0731":       "deepseek/deepseek-flash",
    # ── DeepSeek-pro family (a DIFFERENT model — out of this consolidation) ──
    "deepseek-v4-pro":              "deepseek/deepseek-v4-pro",
    "deepseek/deepseek-v4-pro":     "deepseek/deepseek-v4-pro",
    "deepseek-v4-pro-0813":         "deepseek/deepseek-v4-pro",
    "deepseek-v4-pro:0813":         "deepseek/deepseek-v4-pro",
    # Tencent Hunyuan Hy4-preview (2026-09-27, pr/hy4-reviewer): the new
    # Tencent-family reviewer lane. Short forms resolve to the canonical id so
    # every Hy4-bearing lane competes (market routing), and dispatch translates
    # per provider in zai_proxy._PROVIDER_MODEL_NAMES.
    "hy4":                          "tencent/hy4-preview",
    "hy4-preview":                  "tencent/hy4-preview",
    # ── Advertised-but-undeclared PHANTOM ids → declared canonicals ─────────
    # 2026-10-02 (t_a8866a04). These ids were ADVERTISED by GET /v1/models (and
    # named by the proxy's own tier/task maps) while NO lane declared them, so a
    # request naming one could only ever return a PERMANENT, non-retryable
    # 503 "no lane declares this model (flat router)" (no_candidate_lane=true,
    # candidates_considered=[]). Aliasing (not hiding) keeps existing callers
    # working; the ids stay OUT of PROVIDER_MODELS because no lane serves them
    # natively. Successors: glm-5.3-flash is the cheap rung, glm-5.2 the mid
    # rung. Same doctrine as the DeepSeek legacy spellings above.
    "kimi-k3:cloud":                "kimi-k3",          # ollama-native is bare
    "minimax-m3:cloud":             "minimax-m3",       # ollama-native is bare
    "glm-4.5-flash":                "glm-5.3-flash",    # cheap rung successor
    "glm-4.5-air":                  "glm-5.2",          # mid rung successor
    "glm-4.5":                      "glm-5.2",          # tier-map "mid" spelling
    "glm-4.6-flash":                "glm-5.3-flash",    # reported phantom
}


def canonicalize_model(model: str | None) -> str:
    """Canonicalize a model ID: strip whitespace, resolve known aliases.

    Idempotent: canonical forms and unknown models pass through verbatim.
    Never raises — a None input returns "".
    """
    if not model:
        return ""
    m = model.strip()
    return MODEL_ALIASES.get(m, m)


# ── PROVIDER_MODELS registry (design doc §2.6) ──────────────────────────────
# Dict mapping provider name -> set of model IDs it can serve.
# Covers ALL 12 providers from the design doc §3.
# NO CAPS on any provider — free market price discovery.
#
# CANONICAL-ONLY (2026-08-27, FR-2): every entry is a canonical short ID.
# No ':cloud' tags, no slashed deepseek forms, no phantom ollama entries.
# Dispatch-time translation to provider-native names happens in
# _resolve_model_for_provider() via zai_proxy._PROVIDER_MODEL_NAMES.
# Evidence: FR-0 live probe (ollama_tags_key1.json) — ollama real tags are
# kimi-k3 / minimax-m3 / deepseek-v4-flash:0731 / deepseek-v4-pro:0813.
# glm-5.3 / glm-5.3-flash are NO LONGER phantom on ollama (2026-08-29 live
# verification: both served 5-token completions HTTP 200, listed in /v1/models).
# kimi-k3:cloud, minimax-m3:cloud, glm-4.5-flash are PHANTOM on ollama
# (verbatim 404 or silent downgrade) and are removed here.

PROVIDER_MODELS: dict[str, set[str]] = {
    # z.ai keys — z.ai catalog only (deepseek/qwen/minimax/mimo are NOT
    # served by z.ai — they get 400. Excluded here so the flat router never
    # tries z.ai for them; the key is NOT marked dead, just not a candidate.)
    # glm-4.6v: z.ai vision model, served on the coding endpoint but UNLISTED
    # in GET /models (live-verified 2026-08-27). Required by manager
    # auxiliary.vision — without it the flat router 503'd all vision requests.
    # glm-4.7/glm-5/glm-5-turbo/glm-5.1/glm-5.3-flash: LIVE in z.ai /models
    # (2026-08-30 catalog-drift baseline) — added as rungs (quota tier, $0).
    "ours": {
        "glm-5.2", "glm-5.3",
        "glm-4.6v", "glm-4.7", "glm-5", "glm-5-turbo", "glm-5.1",
        "glm-5.3-flash",
    },
    "friend": {
        "glm-5.2", "glm-5.3",
        "glm-4.6v", "glm-4.7", "glm-5", "glm-5-turbo", "glm-5.1",
        "glm-5.3-flash",
    },
    # Ollama Cloud — included subscription, wide model catalog.
    # Canonical IDs only. glm-5.3 / glm-5.3-flash are LIVE on ollama
    # (2026-08-29 verification) — included. glm-4.5-flash / kimi-k3:cloud /
    # minimax-m3:cloud are PHANTOM on ollama (FR-0 live probe) — removed.
    # deepseek stays in SLASHED canonical form (FR-1 direction, do NOT
    # reverse to short). Dispatch translates kimi-k3 -> kimi-k3,
    # minimax-m3 -> minimax-m3, deepseek/deepseek-flash ->
    # deepseek-v4.1-flash (real tag).
    #
    # 2026-09-25 catalog drift (completes PLAN-fleet-governance Phase 14.2 for
    # the ollama lanes — they were missed when 14.2 landed for the other
    # providers):
    #   * live catalog = 17 tags (authed GET https://ollama.com/api/tags)
    #   * deepseek-v4-flash:0731 RETIRED — POST /v1/chat/completions with that
    #     model returned HTTP 410 ("was retired at 2026-09-25 00:00:00 -0700
    #     PDT"); replacement tag is deepseek-v4.1-flash (HTTP 429 weekly-limit
    #     => it exists)
    #   * glm-5.1 and qwen3.5:397b are GONE from the catalog -> dropped here
    #   * canonical deepseek/deepseek-flash (V4.1) is wired into these lanes so
    #     the router can price/dispatch the live V4.1 tag. No v4-flash -> v4.1
    #     silent substitution: the legacy canonical id is dropped, clients must
    #     migrate to deepseek/deepseek-flash.
    "ollama_cloud": {
        "glm-5.2", "glm-5.3", "glm-5.3-flash", "kimi-k3", "kimi-k2.7-code",
        # kimi-k3.1 (canonical; upstream serves it as "kimi-k3.1-pro").
        # Added 2026-11-12 after a live 1-token probe: HTTP 200 on the
        # OLLAMA_CLOUD_API_KEY account, which is the point — K3.1 had been
        # OpenRouter-only, i.e. DOXED (internal-only) AND the most expensive
        # lane, so a K3.1 review shipped on the priciest carrier available.
        # The ollama subscription already pays for it: marginal cost $0.
        "kimi-k3.1",
        "gpt-oss:120b", "gpt-oss:20b", "gemma4:31b",
        "kimi-k2.6", "minimax-m2.7", "mistral-large-3:675b",
        "nemotron-3-nano:30b", "nemotron-3-ultra",
        "deepseek/deepseek-flash", "deepseek/deepseek-v4-pro",
        # 2026-12-25: 1214/1017 explicit Ollama Cloud cloud tags are live and
        # have dispatch translations in zai_proxy._PROVIDER_MODEL_NAMES; they
        # must be declared here or select_provider can never price/deliver them.
        "deepseek/deepseek-v4.1-flash-1214",
        "deepseek/deepseek-v4.1-flash-1017",
        # 2026-11-03 (pr/workhorse-multilane-and-402): the general workhorse
        # alias is a DeepSeek V4.1 Flash identity. Register it on every lane
        # that genuinely serves the same model, so one lane's funding failure
        # cannot strand the alias. See GENERAL_ALIAS below.
        "hermes/workhorse",
        "minimax-m3",
        # 2026-11-13 (operator directive): K3.1-Pro is served by ollama.com
        # (verified live: GET /api/tags lists kimi-k3.1-pro; a real completion
        # returned finish_reason=stop). The included subscription is the
        # cheapest lane for this model — it must be reachable there, not only
        # on the pay-per-token OpenRouter lane ($2.25/M).
        # NOTE: K3.1 is a REASONING model — callers must send max_tokens >= 2048
        # or the whole budget is consumed by hidden CoT and the completion comes
        # back empty (same caveat as glm-5.2 on chutes).
        "kimi-k3.1",
        # 2026-11-03 (pr/workhorse-multilane): the general workhorse alias is a
        # DeepSeek V4.1 Flash identity. Register it on every lane that genuinely
        # serves the same model, so one lane's funding failure cannot strand the
        # alias. See GENERAL_ALIAS below.
        "hermes/workhorse",
    },
    # Retired 2026-12-27 by operator decision: this Free-plan lane returned
    # model restrictions (402) and has no distinct routing role. Keep its
    # historical identity in ollama_lanes.yaml; an empty set makes it ineligible
    # without deleting audit evidence or secrets prematurely.
    "ollama_cloud_2": set(),
    # 2026-10-12 (pr/retire-local-inference): the on-box local lane is RETIRED —
    # no tier used it, and the manager must never run on an underpowered local
    # model. role 05 stops/masks the on-box ollama service. The cloud ollama
    # lanes are unaffected.
    # Retired 2026-12-27 by operator decision: Free-plan 402 restrictions and
    # no distinct workload. Leave identity/audit metadata intact, but never
    # offer this lane to the router.
    "ollama_cloud_4": set(),
    # OpenCode Go — flat-rate $10/mo, native glm-5.3, 29 models.
    # deepseek stays in SLASHED canonical form (FR-1 direction).
    "opencode_go": {
        "glm-5.2", "glm-5.3", "kimi-k3", "kimi-k2.7-code",
        # deepseek/deepseek-v4-flash REMOVED (2026-09-27, pr/ds-v41-consolidation):
        # this lane's live DeepSeek-flash entry is the LEGACY V4 slug, and the
        # legacy spelling now ALIASES to the V4.1 canonical — so advertising a
        # flash id here could only ever serve the older V4 weights. deepseek-v4-pro
        # is a different model and stays.
        "deepseek/deepseek-v4-pro",
    },
    # NeuralWatt — per-token, deepseek-v4-flash $0.14/M
    # glm-5.3: LIVE (2026-08-30 catalog + pricing page verification —
    # $1.45/M in, $4.50/M out, context 1048.576K, "Try Now" not
    # request-access). Adds the only paid glm-5.3 rung; was the missing
    # fallback during the 2026-08-30 503 incident.
    # kimi-k2.7-code: LIVE (2026-08-30) — $0.95/M in, $4.00/M out; cheaper
    # paid code rung than kimi-k3 ($3.00/$15.00).
    "neuralwatt": {
        # glm-5.3 REMOVED (2026-09-05) — NW glm-5.3 endpoint intermittently
        # streams degenerate token-spam (77k+ completion tokens, HTTP 200).
        # glm-5.2 REMOVED (2026-09-06 incident) — same class: NW glm-5.2
        # produced degenerate/repetition output + unbounded CoT loops
        # (2.3k-token completions off 40-58k prompts, 23:36-23:38 evidence,
        # state-db-corruption evening). Reversible registry change —
        # re-add after quality re-verification via canary.
        "kimi-k3",
        # kimi-k2.7-code REMOVED (2026-10-29, catalog_drift_check): neuralwatt's
        # live catalog does not serve this id, so declaring it here routed a
        # model upstream does not have. The runtime phantom guard withheld it
        # (fail-open → wasted attempt + fallback hop); the registry entry was
        # never corrected, which is why the drift report repeated it for days.
        # Re-add only after the id appears in neuralwatt's upstream catalog.
        # deepseek/deepseek-v4-flash REMOVED (2026-09-27): the legacy spelling
        # now aliases to the V4.1 canonical; NW's legacy V4 slug must not be a
        # flash candidate. The canonical V4.1 id (deepseek-v4.1-flash) stays.
        "deepseek/deepseek-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): multi-lane workhorse.
        "hermes/workhorse",
        "deepseek/deepseek-v4-pro",
        "deepseek/gemma-4-31b",
        # N2 (2026-09-16): Qwen family — neuralwatt live catalog serves
        # qwen-3.8-27b/qwen3.6-35b. Mapping the review-tier candidate here gives
        # tier/review-qwen a second provider FAMILY (was ollama-only -> starved).
        "qwen3.6-35b",
        # 2026-11-03 (pr/workhorse-multilane): the general workhorse alias is a
        # DeepSeek V4.1 Flash identity. Register it on every lane that genuinely
        # serves the same model, so one lane's funding failure cannot strand the
        # alias. See GENERAL_ALIAS below.
        "hermes/workhorse",
    },
    # DeepInfra — per-token. SCOPE (2026-10-12, operator directive): DeepSeek
    # family ONLY. glm-5.2/glm-5.3/tencent/hy4-preview are removed so the lane is
    # never a candidate for non-deepseek ids (z.ai serves glm; hy4 has its own
    # reviewers). Internal-only — see DOXED_PROVIDERS.
    # FLASH-ONLY (2026-10-14, operator directive): deepinfra is server-side
    # configured to serve ONLY deepseek-ai/DeepSeek-V4.1-Flash and substitutes
    # any other requested model. `deepseek/deepseek-v4-pro` is therefore removed
    # — registering it let a pro request be dispatched here and returned as
    # Flash (a model-identity violation). The dispatch translation was pruned to
    # match (zai_proxy._PROVIDER_MODEL_NAMES['deepinfra']).
    "deepinfra": {
        # deepseek/deepseek-v4-flash REMOVED (2026-09-27): legacy spelling, now
        # an alias of the V4.1 canonical; deepinfra's "DeepSeek-V4-Flash" slug is
        # the older V4. The V4.1 name ("DeepSeek-V4.1-Flash") is what the
        # canonical translates to.
        "deepseek/deepseek-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): multi-lane workhorse.
        "hermes/workhorse",
    },
    # PPQ — per-token, ~$0.80/M
    "ppq": {
        # 2026-10-26: PPQ DOES advertise deepseek/deepseek-v4.1-flash-1017.
        # Staged: the account balance was -$0.0192 (HTTP 402) on 2026-10-26;
        # the rate row carries available:false until it is topped up.
        "deepseek/deepseek-v4.1-flash-1017",
        # 2026-12-15: PPQ advertises deepseek/deepseek-v4.1-flash-1214 at
        # $0.1055/$0.00211/$0.422 per M. Staged: live probe still returns
        # HTTP 402 (balance -$0.0192), so available:false until funded.
        "deepseek/deepseek-v4.1-flash-1214",
        "glm-5.2", "kimi-k3", "deepseek/deepseek-v4-pro",
    },
    # OpenRouter — per-token, rates vary by model. SCOPE (2026-10-12, operator
    # directive): DeepSeek family ONLY. kimi-k3 (5 other lanes serve it) removed.
    # Internal-only (already in DOXED_PROVIDERS).
    # EXCEPTION (2026-10-15, operator decision): tencent/hy4-preview is
    # re-enabled here. It was orphaned when OpenRouter+DeepInfra were both
    # scoped to DeepSeek-only, and the $0 default reviewer (glm-5.3, z.ai
    # `ours` lane) is weekly-exhausted — leaving NO cross-family reviewer
    # dispatchable. OpenRouter is hy4's sole carrier (DeepInfra stays
    # DeepSeek-V4.1-Flash-only by its substitution directive). See
    # docs/PLAN-hy4-openrouter-reviewer-2026-10-15.md.
    "openrouter": {
        # glm-5.2 REMOVED (2026-09-06 incident) — openrouter z-ai/glm-5.2
        # served degenerate repetition output (2.2k-token junk completion,
        # 23:38 evidence, state-db-corruption evening). Reversible.
        # deepseek/deepseek-v4-flash REMOVED (2026-09-27): openrouter's
        # "deepseek/deepseek-v4-flash" is a DIFFERENT model from its
        # "deepseek/deepseek-v4.1-flash" — the legacy spelling is now an alias of
        # the V4.1 canonical, which translates to the V4.1 openrouter id.
        "deepseek/deepseek-flash",
        # 2026-12-25: guardrail-allowed dated DeepSeek snapshots on OpenRouter;
        # both have dispatch mappings and live rate rows (1214 available, 1017
        # available) and must be routable so 1214 can win over 1017 on cost.
        "deepseek/deepseek-v4.1-flash-1214",
        "deepseek/deepseek-v4.1-flash-1017",
        "hermes/workhorse",
        "tencent/hy4-preview",
        "kimi-k3.1", "glm-5.3", "glm-5.3-flash",
        # 2026-11-03 (pr/workhorse-multilane): the general workhorse alias is a
        # DeepSeek V4.1 Flash identity. Register it on every lane that genuinely
        # serves the same model, so one lane's funding failure cannot strand the
        # alias. See GENERAL_ALIAS below.
        "hermes/workhorse",
    },
    # Chutes — transient lane (ADR-014, onboarded 2026-09-06). Plus plan:
    # 2000 req/day + $50/mo + $4.17/4h-burst caps. Canonical forms only;
    # dispatch translates via _PROVIDER_MODEL_NAMES['chutes'] to the
    # -TEE slugs. Reasoning models: clients must send max_tokens >= 2048
    # for glm-5.2 (hidden CoT in completion_tokens) — see zai_proxy comment.
    #
    # 2026-09-27 (pr/ds-v41-consolidation): chutes' ONLY DeepSeek slug is
    # "deepseek-ai/DeepSeek-V4-Flash-0731-TEE" — the GENUINELY OLDER V4 (0731
    # build, TEE). It is NOT the V4.1 model the operator wants traffic on, and
    # at $0.0753/M it is also >2x DeepSeek V4.1 Flash's $0.035/M.
    #
    # DECISION (explicit, not silent): the lane is kept alive but re-keyed to a
    # DISTINCT opt-in id, "deepseek/deepseek-v4-flash-0731-tee". NOTHING routes
    # to it by default — it appears in no tier candidate list, no fallback_model,
    # no fallback chain, no benchmark-driven resolution and no profile pin; it is
    # reachable only by a caller that names that exact id. The alternative
    # (dropping the entry) would leave chutes with ZERO registered models and
    # silently retire the whole lane, which this change does not do.
    # Legacy spellings ("deepseek-v4-flash", "deepseek/deepseek-v4-flash", …) all
    # canonicalize to deepseek/deepseek-flash (V4.1) and can never land here.
    "chutes": {
        "deepseek/deepseek-v4-flash-0731-tee",
    },
    # Telnyx — Kimi-focused by operator decision.
    # kimi-k3:cloud deduped under canonical kimi-k3 (2026-08-27, FR-2):
    # the :cloud form silently downgraded to Kimi-K2.5 — a silent
    # substitution that violated the never-substitute principle.
    "telnyx": {
        "kimi-k3", "kimi-k2.5", "gpt-5", "claude-haiku-4-5",
        "minimax-m3", "kimi-k2.7-code",
    },
    # Routstr — Cashu-metered, same model IDs as proxy
    #
    # 2026-09-26 catalog drift (Completes the V4.1 wiring for the two routstr
    # lanes — they were MISSED when the canonical DeepSeek V4.1 id landed for
    # the per-token and ollama providers):
    #   * canonical deepseek/deepseek-flash (V4.1) added, so the fleet's
    #     workhorse model can actually be priced/routed on this lane. Before
    #     this the lane listed only the LEGACY ids, so the canonical V4.1 id
    #     never became a candidate here and 100% of our deepseek traffic
    #     bypassed routstr.
    #   * legacy deepseek/deepseek-v4-flash / -v4-pro KEPT (no silent
    #     substitution, FR-2): they still resolve on the lane's own catalog.
    #     SUPERSEDED 2026-09-27 (pr/ds-v41-consolidation): the legacy flash id
    #     is no longer a canonical at all — it ALIASES to the V4.1 canonical, so
    #     it is removed from this lane set (keeping it would re-open the older-V4
    #     path). -v4-pro is a different model and stays.
    #   * dispatch translation lives in zai_proxy._PROVIDER_MODEL_NAMES ->
    #     "deepseek-v4.1-flash" (the id the local routstrd lane advertises;
    #     note the DOT, not a dash).
    "routstr": {
        "glm-5.2", "kimi-k3",
        "deepseek/deepseek-v4-pro", "glm-5.3",
        "deepseek/deepseek-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): multi-lane workhorse.
        "hermes/workhorse",
    },
    # Routstrd — Cashu-metered, network catalog.
    # Same V4.1 wiring as the routstr lane above: canonical
    # deepseek/deepseek-flash added (live network id "deepseek-v4.1-flash",
    # verified 2026-09-26 via GET http://localhost:8008/v1/models), legacy ids
    # kept for the no-substitution rule.
    "routstrd": {
        "glm-5.2", "kimi-k3",
        "deepseek/deepseek-v4-pro", "glm-5.3",
        "deepseek/deepseek-flash",
        # 2026-11-03 (pr/workhorse-multilane-and-402): multi-lane workhorse.
        "hermes/workhorse",
    },
    # Numes Proxy Node at numes.chatstr.ai: direct OpenAI-compatible Routstr
    # endpoint, not a replacement for another model. Its live catalog rates are
    # read on each cached market-price refresh, so promotion expiry changes the
    # selection. Only exact identities are registered here: uncensored
    # DeepSeek/GLM builds never stand in for their normal canonical IDs, and
    # hermes/workhorse is deliberately not mapped onto one of those variants.
    "numes": {"kimi-k3.1-pro", "kimi-k3", "glm-5.3-flash"},
    # DeepSeek Direct — per-token, operator-pasted key 2026-09-06.
    # Serves only DeepSeek models (canonical short IDs on the direct API).
    # Note: NOT vision-exp (experimental, not in PROVIDER_MODELS deliberately
    # until we have a use case; can be added when needed).
    "deepseek": {
        # NOTE: DeepSeek Direct rejects deepseek-v4-pro (HTTP 400 — its catalog
        # is deepseek-flash / deepseek-v4-flash). Do not re-add v4-pro here;
        # serve it via neuralwatt/ollama instead.
        # The legacy bare id "deepseek-v4-flash" is accepted by the vendor and
        # served with V4.1 Flash weights at Flash pricing — that is EXACTLY the
        # vendor behaviour this consolidation mirrors, so the canonical
        # "deepseek/deepseek-flash" (dispatched as the bare "deepseek-flash") is
        # the only DeepSeek-flash id registered here. The legacy bare spelling is
        # removed as a REGISTRY id (it is an alias now).
        "deepseek/deepseek-flash",
        # 2026-12-15: DeepSeek's API changelog says `deepseek-flash` now routes
        # to the 1214 checkpoint ("API calling method and pricing remain
        # unchanged — simply use deepseek-flash to access the latest model").
        # DeepSeek Direct only exposes the latest checkpoint (no dated tag), so
        # only 1214 is registered here — 1017 lives on OpenRouter/Ollama.
        "deepseek/deepseek-v4.1-flash-1214",
        # Fleet-internal GENERAL alias (2026-10-08): the DeepSeek-class workhorse
        # competes for general work on the DeepSeek Direct lane. It is NOT an
        # OpenAI/Codex alias — the OpenAI lane is reserved for review + spatial
        # work (operator directive 2026-10-12). Dispatch translates it to the
        # vendor's bare `deepseek-flash` in
        # zai_proxy._PROVIDER_MODEL_NAMES["deepseek"].
        "hermes/workhorse",
    },
    # openai_codex — ChatGPT-subscription Codex OAuth lane (2026-10-02,
    # t_c6be1643). INTERNAL-ONLY: see DOXED_PROVIDERS below — reselling
    # ChatGPT-subscription quota breaches the OpenAI ToS, so this lane is never
    # a market participant.
    #
    # Catalog = the Codex route's own ids (agent-side authority:
    # hermes_cli.codex_models.DEFAULT_CODEX_MODELS). These are BARE ids — the
    # Codex backend accepts them verbatim, so canonical == native here and
    # zai_proxy._PROVIDER_MODEL_NAMES carries the (identity) translation the
    # dispatch layer requires.
    # The set below is the account's LIVE catalog (2026-10-06), not the
    # client-side DEFAULT_CODEX_MODELS list: the backend exposes ten slugs
    # (gpt-5.5, gpt-5.6-sol, gpt-5.6-terra, gpt-5.6-luna, gpt-6-sol,
    # gpt-6.1-sol, gpt-6-luna, gpt-6-astra, gpt-reserve, codex-auto-review)
    # and does NOT expose gpt-5.3-codex / gpt-5.4* (those now return HTTP 400
    # "not supported when using Codex with a ChatGPT account").
    # The allow-list drifts every few weeks; the drift test is the guard.
    # The catalog is DISJOINT from every other lane's (only ollama carries
    # gpt-oss:* and telnyx the bare "gpt-5"), so registering it changes no
    # existing routing decision.
    "openai_codex": {
        # Live catalog observed 2026-10-06 via
        # GET /backend-api/codex/models?client_version=1.0.0 (operator account).
        # The Codex allow-list drifts (t_c6be1643); test_codex_registry_drift
        # pins this set so a silent miss (dead slug -> 400 -> failover) is
        # impossible.
        "gpt-5.5", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
        "gpt-6-sol", "gpt-6.1-sol", "gpt-6-luna", "gpt-6-astra",
        "gpt-reserve", "codex-auto-review",
        # 2026-10-10 (operator): STRICT spatial/vision/review ONLY. The general
        # alias is deliberately NOT declared here (it stays on the DeepSeek lane)
        # so general work can never select gpt-6-astra; only a pinned gpt-* slug
        # from a spatial/vision/review tier reaches this lane.
    },
}


# ── Routability predicate (2026-10-02, t_a8866a04) ──────────────────────────
# The CONFIG-level contract behind /v1/models: an advertised id that no lane
# declares can only ever produce a permanent, non-retryable
# "no lane declares this model (flat router)" 503. Registry lookup only —
# CHEAP and side-effect free. Health / quota / price are MARKET questions and
# deliberately NOT part of this predicate (a declared model whose lanes are all
# quota-capped still has a lane; it is priced, not missing).

def declared_models() -> set[str]:
    """Union of every model id declared by any lane in PROVIDER_MODELS."""
    out: set[str] = set()
    for _models in PROVIDER_MODELS.values():
        out |= set(_models)
    return out


def is_model_routable(model: str | None) -> bool:
    """True iff >=1 lane declares this model (canonical or via MODEL_ALIASES).

    This is the predicate /v1/models filters on and registry-audit.py ratchets:
    advertising an id for which this is False is a permanent-503 defect.
    """
    canon = canonicalize_model(model)
    return bool(canon) and canon in declared_models()


# ── Seed rates for providers not in the shadow optimizer ────────────────────
# These are used to seed PriceKalman for providers that don't have one yet.
_SEED_RATES: dict[str, float] = {
    "ours":          0.068,
    "friend":        0.082,   # 0.068 * 1.21
    "ollama_cloud":  0.40,
    "ollama_cloud_2": 0.40,
    "ollama_cloud_4": 0.40,   # mirrors oc/oc2 (shadow PK is authoritative)
    "opencode_go":   0.40,
    "neuralwatt":    2.21,
    # deepinfra — per-token. Seed was $1.30/M (6.5x the real rate) so the lane
    # could never win candidacy even when funded+healthy. Set to the verified
    # DeepSeek-V4.1-Flash flex blended rate (2026-10-12): cache-hit input
    # $0.0048, cache-miss $0.16, output $0.48 /M at `service_tier:"flex"`
    # (list −20%, before the 30% discount); ~0.15/M blended at our cache ratio.
    # Kalman refines from live cost data. Guard: test_seed_rates_match_vendor.
    "deepinfra":     0.15,
    "ppq":           0.80,
    "openrouter":    1.50,    # estimated, varies by model
    "telnyx":        5.40,
    "routstr":       1.00,    # estimated from routstr_probe
    "routstrd":      1.00,    # estimated
    "numes":        0.001,    # catalog-anchored; min effective floor, not a guarantee
    # Chutes — transient lane (ADR-014): $0.096/M eff on DS-V4-Flash
    # (in 0.44 / out 1.32 / cached 0.044 $/M); Kalman refines from live data.
    "chutes":        0.096,
    # DeepSeek Direct — per-token seed set BELOW market to win traffic and
    # let Kalman measure real blended cost. Theoretical off-peak blended
    # (in 0.22 / cache-hit 0.007 / out 0.66 $/M) is ~$0.22 uncached, but
    # operator's real platform data shows $0.05/M blended (heavy cache hits
    # from warm-context worker loops). Seed 0.30 was 6× too high → never
    # won against chutes (0.096) → zero traffic → no Kalman data. Felix
    # OK'd lowering to collect real measurements; Kalman auto-corrects up
    # if actual cost exceeds chutes.
    "deepseek":     0.05,
    # openai_codex — ChatGPT-subscription (Codex OAuth) lane, T4
    # included/subscription class: the marginal cost inside the plan is ~$0, so
    # the routing price comes from compute_effective_price()'s sunk-cost floor
    # plus depletion/opportunity weighting, NOT from this seed. The seed exists
    # because the registry must never hold a $0 (nor the 999.0 default-miss)
    # rate: a $0 seed + flat-rate membership would win every argmin on an
    # unmeasured lane, and the 999.0 miss would silently price the lane out.
    # Mirrors the ollama included lanes' opportunity-cost seed.
    "openai_codex":  0.40,
}

# Map proxy provider names to shadow optimizer names
_PROXY_TO_OPTIMIZER_NAME = {
    "ours": "zai_ours",
    "friend": "zai_friend",
    "ppq": "ppq_external",
}

# ── PROVIDER_TIER: 5-tier classification (time-aware pricing design §2) ──────
# T1 quota:   z.ai keys with weekly reset — unused quota is wasted
# T2 balance: NeuralWatt prepaid balance — depletes, then per-token overage
# T3 flat:    opencode_go $10/mo — marginal cost $0
# T4 included: ollama_cloud subscriptions — marginal cost $0
# T5 per-token: pay per token — standard Kalman discovery
PROVIDER_TIER: dict[str, str] = {
    "ours":           "quota",
    "friend":         "quota",
    "neuralwatt":     "balance",
    "opencode_go":    "flat",
    "ollama_cloud":   "included",
    "ollama_cloud_2": "included",
    # ollama_cloud_4 (sleepy_easley_477) — 4th ollama subscription, T4 included
    # like oc/oc2 (marginal cost $0). Required by the repo's own consistency
    # test TestProviderTierRegistry::test_all_providers_classified: without it a
    # routed lane falls back to the "per_token" default and is priced as a
    # pay-per-token provider instead of the $0 marginal-cost subscription.
    "ollama_cloud_4": "included",
    "deepinfra":      "per_token",
    "ppq":            "per_token",
    "telnyx":         "per_token",
    "openrouter":     "per_token",
    "routstr":        "per_token",
    "routstrd":       "per_token",
    "numes":          "per_token",
    "chutes":         "per_token",
    "deepseek":       "per_token",
    # openai_codex — ChatGPT-subscription Codex lane. T4 "included": the plan
    # is already paid for, so the marginal cost of a request is ~$0 and the
    # tier formula prices the sunk-cost floor (raised by depletion ×
    # opportunity weight) instead of a measured per-token rate. An unclassified
    # lane would default to per_token and be priced as PAYGO.
    "openai_codex":   "included",
}

# ── Tier-specific constants ──────────────────────────────────────────────────
MIN_EFFECTIVE_PRICE = 0.001           # $/M floor (T3/T4, and global min)
NW_CORRECTION_FACTOR = 0.2762         # NeuralWatt 3.6× overcounting fix
NW_MAX_DEPLETION_PENALTY = 2.0        # At 0 balance, price triples
NW_INITIAL_BALANCE = 100.0            # NeuralWatt $100/mo Pro plan
QUOTA_WEEK_DAYS = 7.0                 # z.ai weekly quota window
# 2026-10-12: the legacy global OFF_PEAK_FACTOR / _OFF_PEAK_HOURS (an inverted
# 06:00–10:00 window) are RETIRED. The z.ai quota peak is now sourced from
# state/fleet/peak_schedule.json via _peak_factor() — the SAME single source of
# truth DeepSeek uses — so the schedule lives in exactly one place.
# z.ai keys are named "ours"/"friend" in the router but "z.ai" in the schedule.
_ZAI_SCHEDULE_KEY = "z.ai"

# Kill switch flag files
_TIME_DECAY_FLAG = os.path.expanduser("~/.hermes/bot/.disable_time_decay")
_DEPLETION_FLAG = os.path.expanduser("~/.hermes/bot/.disable_depletion_penalty")


# ── _ALL_PROVIDERS: runtime registry of provider Kalman state ───────────────
# Populated at module init from the shadow optimizer (if available).
# Each entry: { "price_kalman": PriceKalman, "consumption_kalman": ConsumptionKalman }
_ALL_PROVIDERS: dict[str, dict[str, Any]] = {}


def _init_provider_registry():
    """Populate _ALL_PROVIDERS from the shadow optimizer's registered providers."""
    try:
        import zai_proxy
        shadow_opt = getattr(zai_proxy, "_shadow_optimizer", None)
        if shadow_opt is not None:
            for name, prov in shadow_opt._providers.items():
                _ALL_PROVIDERS[name] = {
                    "price_kalman": prov.get("price_kalman"),
                    "consumption_kalman": prov.get("consumption_kalman"),
                }
    except Exception:
        pass

    # Also seed providers not in the shadow optimizer (openrouter, routstr, routstrd, ours)
    try:
        from price_kalman import PriceKalman
        from consumption_kalman import ConsumptionKalman

        for name, rate in _SEED_RATES.items():
            opt_name = _PROXY_TO_OPTIMIZER_NAME.get(name, name)
            if opt_name not in _ALL_PROVIDERS:
                pk = PriceKalman(initial_rate=rate, process_noise=1e-6, measurement_noise=1e-4)
                pk.update(rate)
                _ALL_PROVIDERS[opt_name] = {
                    "price_kalman": pk,
                    "consumption_kalman": ConsumptionKalman(),
                }
            # Also register under the proxy name (without zai_ prefix)
            if name not in _ALL_PROVIDERS:
                pk = PriceKalman(initial_rate=rate, process_noise=1e-6, measurement_noise=1e-4)
                pk.update(rate)
                _ALL_PROVIDERS[name] = {
                    "price_kalman": pk,
                    "consumption_kalman": ConsumptionKalman(),
                }
    except Exception:
        pass

    # WS2A: restore the last durable filter snapshot (if any) after seeding.
    # A missing/corrupt snapshot is ignored; zai_usage.db remains the history
    # source of truth and burn_predictor rebuilds from it.
    if _kalman_state is not None:
        try:
            _kalman_state.apply_state(_ALL_PROVIDERS, _kalman_state.read_state())
        except Exception:
            pass


_init_provider_registry()


# ── Health gate helpers (resolve from zai_proxy at call time) ───────────────

def _is_manually_disabled(name: str) -> bool:
    """Check if provider is manually disabled (shared router_state)."""
    try:
        return _router_state.is_manually_disabled(name)
    except Exception:
        return False


def _is_key_healthy(name: str) -> bool:
    """Check if key is healthy (backoff, paywall, circuit breaker).

    The circuit-breaker/backoff state lives in router_state, so this resolves
    zai_proxy's richer predicate (ollama paywall / monthly-budget delist) against the SAME
    shared dict the handlers mutate.
    """
    fn = _resolve("_is_key_healthy")
    if fn is not None:
        return fn(name)
    return True


def _is_provider_funded(name: str) -> bool:
    """Check if external provider has credits (shared router_state)."""
    if name == "numes":
        # The direct node reports MILLISATOSHI, not sats or dollars. A dry wallet
        # is undeliverable; cached last-known-good balances are handled inside
        # the snapshot helper so a solitary GET hiccup is not a false 402.
        try:
            balance = _resolve("_numes_balance_snapshot")()
            # Balance and reserved fields are millisatoshi. The raw balance can
            # be positive while being fully reserved, which is not available
            # for new inference.
            spendable = (int(balance.get("remaining_msats", 0))
                         - int(balance.get("reserved_msats", 0) or 0))
            return spendable > 0
        except Exception:
            pass
    try:
        return _router_state.is_provider_funded(name)
    except Exception:
        return True


def _lane_has_key(name: str) -> bool:
    """True when a DIALABLE credential exists for lane *name* (t_0b25ccf3 D1).

    A lane with no configured key can only ever produce a ``dispatch_fail``;
    it must never be dialed. The live ghosts are ``friend`` (its z.ai key was
    deleted 2026-09-26, so it is absent from the KEYS registry) and
    ``deepinfra`` (no ``DEEPINFRA_API_KEY``). The key registry lives in
    ``zai_proxy``; resolve it at call time (mirrors ``_is_key_healthy``).

    Optimistic (True) whenever the predicate cannot be resolved — a registry
    bug must never strand the candidate pool.
    """
    fn = _resolve("_lane_has_key")
    if fn is None:
        return True
    try:
        return bool(fn(name))
    except Exception:
        return True


def _deliverable_lanes(cands) -> list:
    """Lanes of *cands* that can actually serve a request (t_0b25ccf3 D1/D3).

    A candidate is deliverable only when it has a real dispatch arm, a FINITE
    effective cost, and a configured key. ``resolve_tier`` /
    ``tier_fallback_lanes`` use this instead of "first candidate is not +inf"
    so a tier cannot resolve to a model whose only lane is a ghost (no key) or
    otherwise un-dialable — the ``tier/coding-worker`` → dead ``glm-5.3`` case.

    Fail-closed: a candidate object that does not even carry a ``dispatch_fn``
    attribute is treated as NOT deliverable (a real ``ProviderCandidate`` always
    has the attribute, None only for the fallback sentinel). Marking a missing
    arm deliverable would let ``resolve_tier`` pin a tier to a lane it can never
    dial (cold-review finding, t_0b25ccf3 round 1).
    """
    out = []
    for c in cands or []:
        try:
            if getattr(c, "name", "fallback") == "fallback":
                continue
            if getattr(c, "dispatch_fn", None) is None:
                continue
            if math.isinf(getattr(c, "effective_cost", float("inf"))):
                continue
            if not _lane_has_key(c.name):
                continue
            out.append(c)
        except Exception:
            continue
    return out


# ── _is_provider_healthy() — unified health gate (design doc §2.7) ──────────

# Names that are z.ai keys (subscription, not balance-tracked)
_ZAI_KEYS = frozenset({"ours", "friend"})

# Names that are flat-rate / included (no balance tracking)
# oc4 belongs here like oc/oc2: the funding check (step 3 of
# _is_provider_healthy) is skipped for these, so a routed flat-rate lane is
# never dropped for lacking a balance read.
_FLAT_RATE_PROVIDERS = frozenset({
    "ollama_cloud", "ollama_cloud_2", "ollama_cloud_4",
    "opencode_go",
    # openai_codex — subscription, not balance-metered. It has no
    # /balance-style read to consult, so without membership here a routed
    # candidate would be dropped by _is_provider_healthy()'s funding check for
    # lacking a balance read.
    "openai_codex",
})


# ── Live-catalog phantom guard (catalog-drift D1) ────────────────────────────
# catalog_drift_check.py writes ~/.hermes/bot/live_catalog_state.json with the
# canonical model set each provider ACTUALLY serves. When fresh, candidates
# absent from the live snapshot are skipped (fail-open otherwise).
_LIVE_CATALOG_PATH = Path(__file__).resolve().parent / "live_catalog_state.json"
_LIVE_CATALOG_MAX_AGE_S = 48 * 3600
_live_catalog_cache: dict = {"mtime": 0.0, "providers": {}}


def _load_live_catalog() -> dict:
    """Read live_catalog_state.json with mtime caching. Never raises."""
    try:
        mtime = _LIVE_CATALOG_PATH.stat().st_mtime
    except OSError:
        return {}
    if mtime == _live_catalog_cache["mtime"]:
        return _live_catalog_cache["providers"]
    try:
        raw = json.loads(_LIVE_CATALOG_PATH.read_text())
        age = time.time() - raw.get("fetched_at", 0)
        if age > _LIVE_CATALOG_MAX_AGE_S:
            _live_catalog_cache.update(mtime=mtime, providers={})
        else:
            _live_catalog_cache.update(mtime=mtime,
                                       providers=raw.get("providers", {}))
    except Exception:
        _live_catalog_cache.update(mtime=mtime, providers={})
    return _live_catalog_cache["providers"]


def _passes_live_catalog_guard(provider: str, model_id: str) -> bool:
    """Live-catalog phantom guard. Fail-open in every uncertain case.

    Blocks a candidate ONLY when all of the following hold:
      - a fresh (<48h) live-catalog snapshot exists for the provider
      - the snapshot's upstream listing is marked catalog_complete
      - model_id is absent from BOTH the snapshot and allowlist_extra
    """
    try:
        providers = _load_live_catalog()
        entry = providers.get(provider)
        if not entry:
            return True
        if not entry.get("catalog_complete", False):
            return True
        models = set(entry.get("models", []))
        models.update(entry.get("allowlist_extra", []))
        if model_id in models:
            return True
        # Live catalogs list the provider's NATIVE ids (e.g. neuralwatt lists
        # "deepseek-v4.1-flash" while the canonical model is
        # "deepseek/deepseek-flash"). Accept the translated native id too, or a
        # valid lane is silently dropped as a "phantom".
        try:
            native = _resolve_model_for_provider(provider, model_id)
        except Exception:
            native = None
        if not native:
            return False
        if native in models:
            return True
        # Some live catalogs publish the provider-local short id and drop the
        # vendor prefix: OpenRouter lists "kimi-k3.1-pro" for the native
        # "moonshotai/kimi-k3.1-pro". Accept the basename too, otherwise a
        # valid lane is silently dropped as a phantom (2026-10-25: Kimi K3.1
        # was blocked by the guard even after the workspace guardrail allowed
        # it). Do NOT accept version-suffixed siblings: the catalog's
        # "deepseek-v4.1-flash-1017" must not satisfy a request for the base
        # "deepseek-v4.1-flash".
        short = str(native).rsplit("/", 1)[-1]
        return bool(short) and short in models
    except Exception:
        return True


# ── Proactive endpoint probe (D-139) ─────────────────────────────────────────
# scripts/fleet/provider_probe.py writes per-endpoint inference health every
# ~2 min (cheap /models + periodic TTFT). Merge it into the health gate so an
# endpoint the router cannot complete inference against is priced to +inf and
# routed around — a proactive signal on top of D-138's reactive delivery health.
_PROBE_PATH = Path(__file__).resolve().parent / "provider_probe.json"
_PROBE_MAX_AGE_S = 900
# How long a GENERATION verdict may pin a lane (t_probe_gen_ttl, 2026-11-30).
#
# `_PROBE_MAX_AGE_S` guards the ROW, but the row is rewritten by cheap /models
# ticks every ~2 min — so the row stays fresh while the generation evidence
# inside it goes stale. provider_probe.py runs the deep (real completion) probe
# only every ``--deep-every`` ticks (default 5, ~10 min) and `_merge_hysteresis`
# CARRIES gen_ok/gen_dead across every cheap tick.
#
# Live cost: a single 402 latched `ollama_cloud` gen_dead and priced it +inf for
# two hours while the lane showed 62% of a weekly window free — 1,884 DeepSeek
# calls in that window (~$14/day) that belonged on the subscription lane.
#
# 30 min = three deep cycles. Past that the verdict has no evidence behind it and
# must not hold: optimistic health is the correct failure direction, because a
# lane wrongly trusted recovers on its next real failure, whereas a lane wrongly
# benched silently moves paid traffic and nothing alerts on it.
_GEN_MAX_AGE_S = 1800
# Cache shape: {"mtime": <file mtime>, "raw": {provider: row}} — RAW rows only.
# The age filter is applied on EVERY read, never at cache-fill time (t_a70a53ba):
# the probe writes every ~2 min, but when it stops (cron paused, box asleep,
# script crash) the mtime never moves again. A cache that re-filtered only on
# mtime change replayed the last-seen unhealthy rows forever, so the long-lived
# router kept pricing a lane +inf from a row a fresh import dropped as stale.
_probe_cache: dict = {"mtime": None, "raw": {}}


def _load_probe_health() -> dict:
    """Read provider_probe.json with mtime caching; drop stale rows. Never raises.

    Rows older than ``_PROBE_MAX_AGE_S`` are dropped on every call, even when
    the file has not been rewritten since the previous read.
    """
    try:
        mtime = _PROBE_PATH.stat().st_mtime
    except OSError:
        return {}
    if mtime != _probe_cache.get("mtime"):
        try:
            raw = json.loads(_PROBE_PATH.read_text())
            rows = {}
            for k, v in raw.items():
                if k.startswith("_") or not isinstance(v, dict):
                    continue
                rows[k] = v
            _probe_cache.update(mtime=mtime, raw=rows)
        except Exception:
            _probe_cache.update(mtime=mtime, raw={})
    # Backwards compatibility: a caller/test may hand us the legacy shape, whose
    # "providers" are already row dicts — they are re-aged just the same.
    rows = _probe_cache.get("raw")
    if rows is None:
        rows = _probe_cache.get("providers") or {}
    now = time.time()
    out = {}
    for k, v in rows.items():
        try:
            ts = float(v.get("ts", 0) or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if now - ts > _PROBE_MAX_AGE_S:
            continue
        out[k] = v
    return out


def _health_kalman():
    """Lazy singleton for the per-lane HealthKalman (ADR-015). None on failure."""
    try:
        from health_kalman import get_health_kalman

        return get_health_kalman()
    except Exception:
        return None


def _probe_says_unhealthy(name: str) -> bool:
    """True when this endpoint should be routed around.

    ADR-015/016: the per-lane **HealthKalman** is authoritative — it folds each
    fresh probe tick in (deduped by ``ts``) and bumps on failure / decays on
    success, so a single 429 raises the price but only *sustained* failure
    excludes the lane. The legacy probe hysteresis (`healthy is False` after
    FAIL_TH, or ≥2 consecutive failures) is kept as a conservative backstop.
    """
    # Local egress degradation (DNS/route/TLS) fails EVERY probe at once — that
    # is not a provider outage. Don't price the whole pool +inf because the box
    # briefly could not reach the internet.
    try:
        _eg = _resolve("_egress_health_hint")
        if _eg is not None and _eg():
            return False
    except Exception:
        pass
    rows = _load_probe_health()
    hk = _health_kalman()
    if hk is not None:
        try:
            hk.ingest_probe(rows)
            if hk.is_unhealthy(name):
                return True
        except Exception:
            pass
    try:
        row = rows.get(name, {}) or {}
        if row.get("ok") is False and int(row.get("failure_streak") or 0) >= 2:
            return True
        # A GENERATION verdict must expire with its own evidence (t_probe_gen_ttl).
        # The row is kept fresh by cheap /models ticks, so `_PROBE_MAX_AGE_S`
        # above cannot see that the deep result behind `gen_dead` is old. When it
        # is, ignore it and fall through to the cheap row's own health.
        if row.get("gen_dead"):
            gen_ts = row.get("gen_ts")
            try:
                if gen_ts is not None and (time.time() - float(gen_ts)) > _GEN_MAX_AGE_S:
                    return row.get("ok") is False and \
                        int(row.get("failure_streak") or 0) >= 2
            except (TypeError, ValueError):
                pass
        return row.get("healthy") is False
    except Exception:
        return False


def _is_provider_healthy(name: str) -> bool:
    """Unified health gate for ALL providers.

    Combines:
      1. Manual disable check (~/.hermes/bot/.key_disabled_<name>)
      2. Proactive probe health (provider_probe.json, D-139)
      3. Key health (backoff, paywall, circuit breaker)
      4. Provider funding (for external per-token providers only)

    Returns True if the provider is healthy and can serve requests.
    Never raises — all failures default to True (optimistic) to avoid
    blocking the shadow comparison.
    """
    try:
        # 1. Manual disable — checked first, overrides everything
        if _is_manually_disabled(name):
            return False

        # 1b. Proactive probe health (D-139): an endpoint the probe could not
        #     complete inference against is priced out.
        if _probe_says_unhealthy(name):
            return False

        # 2. Key health (backoff, paywall, circuit breaker)
        if not _is_key_healthy(name):
            return False

        # 3. Funding check — only for external per-token providers
        #    z.ai keys are subscription, flat-rate providers have no balance
        if name not in _ZAI_KEYS and name not in _FLAT_RATE_PROVIDERS:
            if not _is_provider_funded(name):
                return False

        return True
    except Exception:
        # Never raise — shadow mode must not break production
        return True


# ── Tier-specific helper functions (time-aware pricing design §2) ────────────

def _is_time_decay_disabled() -> bool:
    """Check if the time-decay kill switch is active."""
    return os.path.exists(_TIME_DECAY_FLAG)


def _is_depletion_disabled() -> bool:
    """Check if the depletion penalty kill switch is active."""
    return os.path.exists(_DEPLETION_FLAG)


def _schedule_key(provider: str) -> str:
    """Map a router provider name to its peak_schedule.json key.

    The z.ai subscription keys are "ours"/"friend" in the router but "z.ai" in
    the schedule (one schedule entry documents the whole z.ai quota peak).
    """
    return _ZAI_SCHEDULE_KEY if provider in ("ours", "friend") else provider


def _peak_factor(provider: str) -> float:
    """Provider time-of-day price multiplier from the peak schedule.

    1.0 for any provider without a schedule entry (or on any error), so this is
    inert for every lane except the ones deliberately declared time-variable.
    The single clock source for BOTH the DeepSeek per-token off-peak discount and
    the z.ai quota peak (via _schedule_key).
    """
    if _peak_schedule is None:
        return 1.0
    try:
        return float(_peak_schedule.peak_factor(_schedule_key(provider)))
    except Exception:
        return 1.0


def _peak_schedule_base_rate(provider: str):
    """Declared PEAK list rate ($/M) for a time-variable provider, else None.

    When set, the lane prices at ``peak rate × factor`` (exact off-peak
    discount) instead of discounting a peak/off-peak-blended measured rate.
    """
    if _peak_schedule is None:
        return None
    try:
        return _peak_schedule.peak_base_rate(provider)
    except Exception:
        return None


# ── Per-(lane, model) rate table (2026-10-26, operator directive) ───────────
# Pricing must be keyed by BOTH lane and model: the same model can have a
# different price on a different lane, and two models on one lane must not share
# a single provider-level Kalman rate. ``model_rates.json`` is config-as-code
# (role 29 deploys it); the provider Kalman remains the fallback for lanes with
# no row. Rows are vendor-card snapshots with provenance, never guesses.
_MODEL_RATES_PATH = Path(
    os.environ.get("HERMES_MODEL_RATES")
    or (Path.home() / ".hermes/bot/model_rates.json")
)
_MODEL_RATES_CACHE: dict = {"mtime": 0.0, "data": None}
_MODEL_RATE_BLEND_INPUT = 0.75
_MODEL_RATE_BLEND_OUTPUT = 0.25


def _model_rates_config() -> dict:
    """Read model_rates.json (mtime-cached, never raises). Empty dict on failure."""
    try:
        p = _MODEL_RATES_PATH
        mtime = p.stat().st_mtime
        if (_MODEL_RATES_CACHE.get("data") is not None
                and mtime == _MODEL_RATES_CACHE.get("mtime")):
            return _MODEL_RATES_CACHE["data"]
        data = json.loads(p.read_text())
        if not isinstance(data, dict):
            data = {}
        _MODEL_RATES_CACHE["data"] = data
        _MODEL_RATES_CACHE["mtime"] = mtime
        return data
    except Exception:
        return _MODEL_RATES_CACHE.get("data") or {}


def _blend_model_rate(row: dict, cache_ratio: float | None = None) -> float | None:
    """Blended $/M for a rate row (same 3:1 input/output ratio as the proxy).

    cache_ratio overrides the row's static cache-hit assumption with an
    observed session/lane ratio. A ratio of 0 (novel/short prefix) prices the
    full input rate; None keeps legacy row behavior.
    """
    try:
        inp = float(row["input"])
        out = float(row["output"])
        cached = row.get("cached_input")
        if cached is not None:
            if cache_ratio is not None:
                h = float(cache_ratio)
            else:
                h = float(row.get("cache_hit_ratio_observed",
                                   row.get("cache_hit_ratio", 0.91)))
            h = max(0.0, min(1.0, h))
            inp = h * float(cached) + (1.0 - h) * inp
        return inp * _MODEL_RATE_BLEND_INPUT + out * _MODEL_RATE_BLEND_OUTPUT
    except Exception:
        return None


def _model_rate_row(lane: str, model: str | None) -> dict | None:
    """The ``(lane, model)`` rate row, or None when the lane has no scoped row.

    Resolution:
      1. ``model_rates.json`` -> ``lanes.<lane>.<canonical model>``
      2. OpenRouter only: ``or_model_rates.json`` -> ``models.<native slug>``
         (keeps the existing audited cache-aware table reachable)
    """
    if not model:
        return None
    canon = canonicalize_model(model) or model
    cfg = _model_rates_config()
    rows = ((cfg.get("lanes") or {}).get(lane) or {})
    row = rows.get(canon) or rows.get(model)
    if not isinstance(row, dict) and lane == "openrouter":
        try:
            import zai_proxy
            native = zai_proxy._MODEL_ID_TO_PROVIDER_ID.get(canon, {}).get("openrouter")
            or_rows = zai_proxy._or_model_rates_config().get("models") or {}
            row = or_rows.get(native) if native else None
        except Exception:
            row = None
    return row if isinstance(row, dict) else None


def _model_rate_available(lane: str, model: str | None) -> bool:
    """False only when the row is explicitly staged/unavailable.

    Availability is a LANE fact (guardrail/funding/entitlement), not a price
    fact: a row with ``available: false`` still carries a real price for
    planning and for the moment the lane is unblocked, but the router must not
    select it.
    """
    row = _model_rate_row(lane, model)
    return not (isinstance(row, dict) and row.get("available") is False)


def _model_rate_blended(lane: str, model: str | None,
                        cache_ratio: float | None = None,
                        observed_ratio: float | None = None) -> float | None:
    """Model-scoped blended $/M for ``(lane, model)``, or None for the Kalman.

    Precedence for cache-hit ratio: explicit session ratio -> learned lane
    observed ratio -> static row value.
    """
    row = _model_rate_row(lane, model)
    if not row:
        return None
    if cache_ratio is not None:
        return _blend_model_rate(row, cache_ratio=cache_ratio)
    if observed_ratio is None:
        observed_ratio = _observed_cache_metric(lane, model)
    if observed_ratio is not None:
        return _blend_model_rate(row, cache_ratio=observed_ratio)
    return _blend_model_rate(row)


_CACHE_METRIC_LAST_WRITE: dict[str, float] = {}


def _persist_lane_cache_metric(provider: str, model: str | None,
                               ratio: float, prompt_tokens: int,
                               now: float | None = None) -> bool:
    """Persist observed per-lane/model cache-hit ratio into model_rates.json.

    Stored under top-level ``observed_cache_hit_ratio.<lane>.<canonical_model>``
    so vendor card rows stay untouched. Atomic replace; best-effort. Throttled
    to one write per (lane, model) per 60s to avoid hot-path churn.
    """
    try:
        if not model:
            return False
        now = now if now is not None else time.time()
        key = f"{provider}:{canonicalize_model(model) or model}"
        if now - _CACHE_METRIC_LAST_WRITE.get(key, 0.0) < 60.0:
            return False
        path = _MODEL_RATES_PATH
        cfg = {}
        try:
            cfg = json.loads(path.read_text())
            if not isinstance(cfg, dict):
                cfg = {}
        except Exception:
            cfg = {}
        canon = canonicalize_model(model) or model
        section = cfg.setdefault("observed_cache_hit_ratio", {})
        if not isinstance(section, dict):
            section = {}; cfg["observed_cache_hit_ratio"] = section
        lane = section.setdefault(provider, {})
        if not isinstance(lane, dict):
            lane = {}; section[provider] = lane
        prev = lane.get(canon) if isinstance(lane.get(canon), dict) else {}
        samples = int(prev.get("samples") or 0) + 1
        old = prev.get("ratio")
        new_ratio = float(ratio) if old is None else (0.8 * float(old) + 0.2 * float(ratio))
        lane[canon] = {"ratio": round(new_ratio, 6), "samples": samples,
                       "prompt_tokens": int(prompt_tokens),
                       "updated_at": int(now)}
        tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        os.replace(tmp, path)
        _MODEL_RATES_CACHE.update({"mtime": 0.0, "data": None})
        _CACHE_METRIC_LAST_WRITE[key] = now
        return True
    except Exception:
        return False


def _observed_cache_metric(provider: str, model: str | None) -> float | None:
    try:
        canon = canonicalize_model(model) or model
        cfg = _model_rates_config()
        m = (((cfg.get("observed_cache_hit_ratio") or {}).get(provider) or {})
             .get(canon) or {})
        r = m.get("ratio") if isinstance(m, dict) else None
        if r is None:
            return None
        return max(0.0, min(1.0, float(r)))
    except Exception:
        return None


def model_is_staged(model: str | None) -> bool:
    """True when the model has rate rows but EVERY one is explicitly unavailable.

    This is the fail-closed guard for models that are registered and priced but
    have no deliverable lane yet (guardrail/funding). Callers must NOT substitute
    a sibling model: serving base V4.1 Flash when the caller explicitly asked for
    1017 is silent substitution, not a fallback.

    Declared lanes without a per-model rate row (e.g. included Ollama Cloud
    lanes, whose price comes from the subscription tier, not a vendor card) are
    deliverable by declaration; a model declared there is not staged. For an
    undeclared model (unit fixtures with only a rate table) the historical
    all-rows-unavailable rule still applies.
    """
    if not model:
        return False
    canon = canonicalize_model(model) or model
    cfg = _model_rates_config()
    declaring = [lane for lane, models in PROVIDER_MODELS.items()
                 if canon in (models or ())]
    if declaring:
        seen = False
        for lane in declaring:
            row = _model_rate_row(lane, canon)
            if not isinstance(row, dict):
                # No scoped rate row: the lane is not explicitly blocked.
                return False
            seen = True
            if row.get("available") is not False:
                return False
        return seen
    seen = False
    for rows in (cfg.get("lanes") or {}).values():
        row = (rows or {}).get(canon)
        if isinstance(row, dict):
            seen = True
            if row.get("available") is not False:
                return False
    return seen


def _congestion() -> float:
    """Router request-queue congestion multiplier (2026-10-11).

    1.0 when the queue is empty; rises (linearly, bounded) as requests queue, so
    the lane price the dispatch gate sees goes UP with load and back DOWN as the
    queue drains. Best-effort: any error → 1.0.
    """
    try:
        import router_queue as _rq  # type: ignore
        return float(_rq.congestion_mult())
    except Exception:
        return 1.0


def _ollama_quota_diagnostics(name: str) -> dict:
    """Keep local estimates distinct from server evidence on dispatch candidates."""
    if not name.startswith("ollama_cloud"):
        return {}
    try:
        getter = _resolve("_get_ollama_quota_status")
        st = dict(getter(name) or {}) if getter else {}
    except Exception:
        st = {}
    st.setdefault("status", "unknown")
    st.setdefault("server_status", "unknown")
    st["reported_regime"] = st.get("regime", "unknown")
    # This is local operator policy, not provider exhaustion. Preserve it even
    # if a fresh provider observation says the subscription has reset.
    if st.get("operator_capped") or st.get("regime") == "operator_capped":
        st["regime"] = "operator_capped"
    elif st.get("probe_exhausted") or st.get("regime") == "exhausted":
        st["regime"] = "exhausted"
    elif st["server_status"] != "fresh":
        st["regime"] = "unknown"
    return st


def _get_quota_windows(name: str) -> list[dict]:
    """Live quota windows for a lane, from whichever cache actually holds them.

    TWO caches, and this function is the only thing that knows it:
      * ``quota_cache`` — z.ai keys only (refreshed by the proxy's refresh loop
        from ``_fetch_quota_windows``);
      * ``_ollama_quota_cache`` — the ollama subscription lanes, keyed by lane
        name, carrying ``session/weekly/monthly_used_pct``.

    Consulting only the first is why an included lane could never price from
    live truth: ``_live_quota_capacity("ollama_cloud")`` returned None, fell
    through to the static seed, and the lane stayed pinned at a 2026-09-27
    "0 remaining" snapshot. That priced the subscription out of every dispatch
    and sent 6,657 calls to paid deepseek in 7 days.
    """
    try:
        qc = _resolve("quota_cache")
        if qc is not None:
            entry = qc.get(name)
            if entry is not None:
                return entry[0]  # (windows, timestamp)
    except Exception:
        pass

    # Ollama subscription lanes: translate their status dict into the same
    # window shape the rest of the pricing code expects.
    try:
        import zai_proxy as _zp
        getter = getattr(_zp, "_get_ollama_quota_status", None)
        if getter is not None:
            st = getter(name) or {}
            windows = []
            for key, label in (("session_used_pct", "session"),
                               ("weekly_used_pct", "weekly"),
                               ("monthly_used_pct", "monthly")):
                if label == "monthly" and st.get("monthly_is_quota") is False:
                    continue
                pct = st.get(key)
                if pct is None:
                    continue
                try:
                    windows.append({"name": label,
                                    "used_pct": max(0.0, float(pct)),
                                    "source": "local_estimate",
                                    "status": st.get("status", "estimated"),
                                    "server_status": st.get("server_status", "unknown")})
                except (TypeError, ValueError):
                    continue
            # A fresh server fraction overrides only its corresponding local
            # estimate. Stale observations remain diagnostics, not headroom.
            if st.get("server_status") == "fresh":
                for label, row in (st.get("server_windows") or {}).items():
                    if label not in ("session", "weekly", "monthly"):
                        continue
                    try:
                        pct = float(row["usage"]) * 100.0
                        if not math.isfinite(pct) or pct < 0:
                            continue
                    except (KeyError, TypeError, ValueError):
                        continue
                    windows = [w for w in windows if w["name"] != label]
                    windows.append({"name": label, "used_pct": pct,
                                    "source": "server", "status": "fresh",
                                    "server_status": "fresh"})
            if windows:
                return windows
    except Exception:
        pass
    return []


def _compute_time_decay(name: str) -> float:
    """Compute time_decay for a quota provider.

    time_decay = days_to_reset / 7.0
    - At 7 days to reset: 1.0 (full price, quota is fresh)
    - At 0 days to reset: 0.0 (use-it-or-lose-it, price drops to zero)
    - Unknown reset time: 1.0 (no decay, safe default)

    Returns a value in [0.01, 1.0] — never quite zero so the floor in
    effective_price() prevents always-wins.
    """
    windows = _get_quota_windows(name)
    weekly = next((w for w in windows if w.get("name") == "weekly"), None)
    if weekly and weekly.get("resets_at"):
        seconds_to_reset = weekly["resets_at"] - time.time()
        days_to_reset = max(0.0, seconds_to_reset / 86400.0)
        return max(0.01, days_to_reset / QUOTA_WEEK_DAYS)
    # Check if it's a "1w" or "7d" window as fallback
    if weekly and weekly.get("window_hours", 0) >= 168:
        # Has a weekly window but no reset time → no decay
        return 1.0
    return 1.0  # unknown → no decay


def _compute_quota_health(name: str) -> float:
    """Compute quota_health for a quota provider.

    quota_health = 1.0 - used_pct / 100.0
    - 0% used: 1.0 (healthy, full quota available)
    - 100% used: 0.0 (exhausted — provider should be excluded by health gate)

    Returns a value in [0.0, 1.0].
    """
    windows = _get_quota_windows(name)
    weekly = next((w for w in windows if w.get("name") == "weekly"), None)
    if weekly:
        used_pct = float(weekly.get("used_pct", 0))
        return max(0.0, 1.0 - used_pct / 100.0)
    # Fallback: use max across all windows
    if windows:
        max_pct = max(w.get("used_pct", 0) for w in windows)
        return max(0.0, 1.0 - max_pct / 100.0)
    return 1.0  # unknown → optimistic


# ── Quota scarcity: quota pressure expressed as PRICE, not a hard lock ───────
# A quota-tier lane's price rises CONTINUOUSLY with its used fraction so the
# market routes around it. There is no binary lock: only true exhaustion
# (used_frac >= 1.0) prices to +inf. Knobs live in allocation_policy.json
# (`quota_scarcity`) so the curve is config, never a lane literal. See
# docs/PLAN-quota-as-price-signal.md.
_QUOTA_SCARCITY_DEFAULTS = {
    "enabled": True,
    "start": 0.60,
    "gain": 40.0,
    "exponent": 2.0,
    "ceiling": 1000000.0,
}


def quota_scarcity_mult(used_frac: float, knobs: dict | None = None) -> float:
    """Continuous price multiplier for a quota lane at ``used_frac`` (0..1).

    ``1.0`` below ``start``; rises to ``ceiling`` as ``used_frac`` → 1.0; ``+inf``
    at/above full. Pure and deterministic so the router and the pricing feed
    share exactly one curve (no second `locked` flag).
    """
    k = dict(_QUOTA_SCARCITY_DEFAULTS)
    if knobs:
        k.update(knobs)
    if not k.get("enabled", True):
        return 1.0
    try:
        u = float(used_frac)
    except Exception:
        return 1.0
    if not math.isfinite(u):
        return 1.0
    if u >= 1.0:
        return float("inf")
    start = float(k.get("start", 0.60))
    if u <= start:
        return 1.0
    gain = float(k.get("gain", 40.0))
    exponent = float(k.get("exponent", 2.0))
    ceiling = float(k.get("ceiling", 1000000.0))
    frac = (u - start) / (1.0 - start)
    return min(ceiling, 1.0 + gain * (frac ** exponent))


def _quota_used_frac(name: str) -> float | None:
    """Live weekly used fraction for a quota lane, or None when unknown."""
    windows = _get_quota_windows(name)
    if not windows:
        return None
    weekly = next((w for w in windows if w.get("name") == "weekly"), None)
    w = weekly or max(windows, key=lambda x: x.get("used_pct", 0))
    try:
        return max(0.0, float(w.get("used_pct", 0)) / 100.0)
    except Exception:
        return None


def _quota_scarcity(name: str) -> float:
    """Quota pressure → price multiplier for a quota-tier lane (1.0 otherwise)."""
    if PROVIDER_TIER.get(name) != "quota":
        return 1.0
    u = _quota_used_frac(name)
    if u is None:
        return 1.0
    return quota_scarcity_mult(u, _policy_knobs().get("quota_scarcity"))


# ── OpenAI Codex: general workhorse + continuous quota backoff (2026-10-08) ──
# The operator directive: declare OpenAI a GENERAL model, price it below DeepSeek
# V4.1 Flash while its weekly window is plentiful, then back it off CONTINUOUSLY
# as the window fills, reserving the tail for spatial/vision. Historically the
# lane was a hard binary skip at codex_budget.weekly_cap_pct (20%); per ADR-021
# "quota is a price, not a lock", this replaces the skip with the shared curve.
# Knobs: state/fleet/allocation_policy.json -> "openai_codex".
GENERAL_ALIAS = "hermes/workhorse"

#: Dated DeepSeek V4.1 Flash checkpoints are exact-identity models. Tier/Kev
#: resolution may choose 1017 when no 1214 lane is deliverable, but an explicit
#: request for one snapshot must never be silently served by its sibling via
#: class fallback (1214 -> 1017 or 1017 -> 1214).
DATED_DEEPSEEK_SNAPSHOTS = frozenset({
    "deepseek/deepseek-v4.1-flash-1214",
    "deepseek/deepseek-v4.1-flash-1017",
})
_CODEX_QUOTA_FILE = os.path.join(os.path.expanduser("~/.hermes/bot"), "codex_quota.json")
_CODEX_BACKOFF_OFF = os.path.join(os.path.expanduser("~/.hermes/bot"),
                                  ".disable_codex_price_backoff")


def _codex_knobs() -> dict:
    return _policy_knobs().get("openai_codex") or {}


def _codex_used_frac() -> float | None:
    """Live weekly used fraction for the Codex subscription, or None if unknown."""
    try:
        with open(_CODEX_QUOTA_FILE) as fh:
            used = float(json.load(fh).get("used_pct", 0.0) or 0.0)
        return max(0.0, min(1.0, used / 100.0))
    except Exception:
        return None


def _is_pinned_openai_model(model: str | None) -> bool:
    """A gpt-* slug pinned by a spatial/vision tier (as opposed to the alias)."""
    return bool(model) and model != GENERAL_ALIAS \
        and model in PROVIDER_MODELS.get("openai_codex", ())


def _tier_is_spatial(tier: dict | None) -> bool:
    """True when a tier is a spatial/visual request class (D-128 F5).

    The Codex reserve is exempt for SPATIAL WORK, not for any gpt-* pin: a
    non-spatial request that explicitly pins an OpenAI model still pays the
    backoff, otherwise a hard pin drains the reserved tail.
    """
    if not isinstance(tier, dict):
        return False
    return any(tier.get(k) for k in
               ("min_spatial", "min_schematic", "min_chart", "min_vision"))


def _codex_scarcity(model: str | None = None, spatial: bool = False) -> float:
    """Multiplier for the openai_codex lane.

    1.0 when disabled / no data; ``price_skew`` (<1) while the window is
    plentiful so general work prefers OpenAI over DeepSeek; rises on the shared
    ``quota_scarcity_mult`` curve as the weekly window fills; ``+inf`` at
    ``hard_cap`` (true exhaustion). A SPATIAL request (a spatial/vision tier)
    is exempt (returns 1.0) so the reserved tail is usable by exactly that
    work; an explicit non-spatial gpt-* pin is NOT exempt.

    ORDER MATTERS (2026-11-03): ``hard_cap`` is checked BEFORE the spatial
    exemption. Measured live with ``used_pct: 100.0``: the exemption returned
    1.0 — free — for a spatial request, so the router dialed a lane holding zero
    quota, the upstream rejected it, and the caller was served by another family
    (glm-4.6v) without any signal. The visible symptom was an Astra spatial lane
    that "worked" while answering from a different model. A reserve buys
    PRIORITY inside the window; it cannot resurrect an empty one.
    """
    k = _codex_knobs()
    if not k.get("enabled", True):
        return 1.0
    if os.path.exists(_CODEX_BACKOFF_OFF):
        return 1.0
    u = _codex_used_frac()
    if u is not None and u >= float(k.get("hard_cap", 0.95)):
        return float("inf")
    if spatial and k.get("spatial_exempt", True) and _is_pinned_openai_model(model):
        return 1.0
    if u is None:
        return 1.0
    return (quota_scarcity_mult(u, k.get("quota_backoff"))
            * float(k.get("price_skew", 1.0)))


def _live_quota_capacity(name: str) -> dict | None:
    """Synthesise a lane_capacity dict from live quota windows for a quota lane.

    Keeps the static, hand-seeded lane_capacity.json from pinning a lane (e.g.
    ``ours: remaining 0.0`` recorded at a past 100% moment) permanently expensive.
    Returns None when no live quota data is available (caller keeps the file).
    """
    windows = _get_quota_windows(name)
    if not windows:
        return None
    weekly = next((w for w in windows if w.get("name") == "weekly"), None)
    if weekly is None:
        return None
    try:
        used = max(0.0, min(1.0, float(weekly.get("used_pct", 0)) / 100.0))
    except Exception:
        return None
    hours = 168.0
    try:
        resets = float(weekly.get("resets_at") or 0.0)
        if resets > 0:
            hours = max(1.0, (resets - time.time()) / 3600.0)
    except Exception:
        pass
    return {
        "kind": "subscription",
        "window": "weekly",
        "capacity_unit": "quota_share",
        "included": 1.0,
        "used": used,
        "remaining": 1.0 - used,
        "burn_rate": None,
        "window_hours": hours,
        **{k: weekly[k] for k in ("source", "status", "server_status") if k in weekly},
    }


def _compute_depletion_penalty(name: str) -> float:
    """Compute depletion penalty for a balance-based provider (NeuralWatt).

    depletion_penalty = (1 - remaining_balance / initial_balance) × max_penalty
    - At 100% balance: 0.0 (no penalty)
    - At 0% balance: max_penalty (2.0 — price triples)

    Returns 0.0 if the kill switch is active.
    """
    if _is_depletion_disabled():
        return 0.0

    try:
        snap_fn = _resolve("_neuralwatt_quota_snapshot")
        if snap_fn is not None:
            entry = snap_fn()
            remaining = float(entry.get("remaining_usd", 0.0))
            initial = float(entry.get("total_credits_usd", NW_INITIAL_BALANCE))
            if initial <= 0:
                return NW_MAX_DEPLETION_PENALTY  # conservative
            depletion = max(0.0, 1.0 - remaining / initial)
            return depletion * NW_MAX_DEPLETION_PENALTY
    except Exception:
        pass

    # Bridge disabled or error → conservative (treat as depleted)
    return NW_MAX_DEPLETION_PENALTY


# ── Price-based allocation policy (2026-09-27) ──────────────────────────────
# The market router: EVERY routing decision is a PRICE.
#
#   price(lane, model) = marginal_cost(lane, model)
#                        × depletion_mult(lane)
#                        × opportunity_weight(lane, model)
#
# All three inputs are versioned CONFIG, read at request time from the bot dir
# (deployed by role 29-live-router):
#   state/fleet/lane_capacity.json      — per-lane capacity/window/truth source
#   state/fleet/lane_model_coverage.json— per-lane model catalog (derived)
#   state/fleet/allocation_policy.json  — the knobs (curve, k, floors, band)
#
# There is NO lane/model allowlist, denylist, condition or special case in this
# path: the intended routing (e.g. GLM-5.3 → z.ai while z.ai has headroom,
# because the multi-family Ollama lane is more valuable per unit) is produced by
# PRICES alone. See docs/designs/price-based-allocation-policy-2026-09-27.md.
#
# Kill switch (presence disables → allocation_price() is the identity):
#   touch ~/.hermes/bot/.disable_price_allocation
# Env override for the config dir (tests / ops): $HERMES_ALLOCATION_CONFIG_DIR

_ALLOC_CONFIG_TTL = 30.0
_alloc_cache: dict = {}
# Per-lane depletion hysteresis state: lane -> (last_value, ts).
_alloc_depletion_state: dict = {}


def _alloc_config_dir() -> str:
    return os.environ.get(
        "HERMES_ALLOCATION_CONFIG_DIR", os.path.expanduser("~/.hermes/bot"))


def _alloc_disabled() -> bool:
    try:
        return os.path.exists(os.path.join(
            _alloc_config_dir(), ".disable_price_allocation"))
    except Exception:
        return False  # never block routing on a broken stat


def _load_alloc_config(name: str) -> dict:
    """Load a versioned policy config (short TTL, never raises). {} on error."""
    now = time.time()
    key = (_alloc_config_dir(), name)
    ent = _alloc_cache.get(key)
    if ent is not None and now - ent[1] < _ALLOC_CONFIG_TTL:
        return ent[0]
    data: dict = {}
    try:
        with open(os.path.join(key[0], name)) as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}
    _alloc_cache[key] = (data, now)
    return data


def _reset_alloc_config_cache() -> None:
    """Test/ops hook: drop the memoised policy config + hysteresis state."""
    _alloc_cache.clear()
    _alloc_depletion_state.clear()


def _policy_knobs() -> dict:
    return _load_alloc_config("allocation_policy.json")


# Live capacity overlay (2026-10-07, pr/lane-capacity-refresh): the static
# lane_capacity.json seed drifts (ollama pools seeded remaining=0 while the
# router /quota reports live headroom). lane_capacity_refresh.py writes a fresh
# overlay from /quota; use it, freshest-first, over the seed.
_LANE_CAP_LIVE_TTL = 2 * 3600.0


def _lane_capacity(name: str) -> dict:
    lanes = _load_alloc_config("lane_capacity.json").get("lanes")
    cap = dict((lanes or {}).get(name) or {})
    live = _load_alloc_config("lane_capacity_live.json")
    entry = (live.get("lanes") or {}).get(name)
    try:
        fresh = (time.time() - float(live.get("collected_at") or 0.0)) <= _LANE_CAP_LIVE_TTL
    except Exception:
        fresh = False
    if isinstance(entry, dict) and fresh:
        for k in ("included", "used", "remaining", "window"):
            if entry.get(k) is not None:
                cap[k] = entry[k]
        if entry.get("measured_at") is not None:
            cap["measured_at"] = entry["measured_at"]
        cap["_live_source"] = live.get("_source") or "overlay"
    return cap


def _lane_coverage(name: str) -> dict:
    lanes = _load_alloc_config("lane_model_coverage.json").get("lanes")
    return (lanes or {}).get(name) or {}


def _lane_remaining_frac(cap: dict) -> float | None:
    """Remaining fraction of a subscription lane's included capacity, or None."""
    try:
        included = float(cap.get("included") or 0.0)
        if included <= 0:
            return None
        remaining = cap.get("remaining")
        if remaining is None:
            remaining = included - float(cap.get("used") or 0.0)
        return max(0.0, min(1.0, float(remaining) / included))
    except Exception:
        return None


def _window_hours(cap: dict) -> float:
    """Hours until the lane's included window resets (anchored or defaulted)."""
    reset = cap.get("reset")
    if reset:
        try:
            h = (float(reset) - time.time()) / 3600.0
            if h > 0:
                return h
        except Exception:
            pass
    try:
        wh = float(cap.get("window_hours"))
        if wh > 0:
            return wh
    except Exception:
        pass
    defaults = (_policy_knobs().get("depletion") or {}).get(
        "default_window_hours") or {}
    try:
        return float(defaults.get(cap.get("window") or "", 24.0) or 24.0)
    except Exception:
        return 24.0


def _seed_admissible(cap: dict) -> bool:
    """True when a static capacity snapshot plausibly describes the CURRENT
    window (t_ef53ad89).

    A dated seed is evidence only for the window it measured: a weekly
    snapshot taken 12 days ago describes a window that has since rolled
    away — the lane may have fully reset since, and no live quota window
    is available to say otherwise. Admissible when:

      * it anchors a reset still in the future (it describes the live
        window no matter its age), or
      * ``measured_at`` falls within one window length of now.

    Undated legacy seeds (curated fixtures, cascade tests) stay trusted,
    and unparseable dates never invent staleness.
    """
    # A probe that never reached the vendor is not a capacity reading. The
    # 2026-10-26 lane_capacity_live.json snapshot carried _probe_dead=true with
    # all three ollama lanes at 100% used; trusting it would pin them forever.
    if cap.get("_probe_dead"):
        return False
    try:
        reset = float(cap.get("reset") or 0.0)
        if reset > 0.0 and reset > time.time():
            return True
    except Exception:
        pass
    measured = cap.get("measured_at")
    if measured is None:
        # An UNDATED zero-remaining snapshot is not evidence of the present:
        # it describes a moment that may have reset, and trusting it pins the
        # lane at the depletion ceiling forever (the 2026-09-27 ollama seed).
        # Undated non-zero legacy seeds (fixtures, cascade tests) stay trusted.
        try:
            included = float(cap.get("included") or 0.0)
            remaining = cap.get("remaining")
            if included > 0 and remaining is not None and float(remaining) <= 0.0:
                return False
        except Exception:
            pass
        return True  # undated legacy seed — trusted as before
    try:
        age_h = (time.time() - float(measured)) / 3600.0
    except Exception:
        return True
    if age_h <= 0.0:
        return True  # future timestamp (clock skew) — trust it
    return age_h <= _window_hours(cap)


def _raw_depletion_mult(name: str) -> float:
    """How badly the lane's remaining capacity fails to cover its window.

    1.0 when the remaining included capacity lasts to the reset (or when the
    lane is paygo, or when we have no burn evidence and the lane is not empty);
    large when it cannot — scaled by the window's recovery time so a lane that
    will not reset for a long time costs more than one that resets soon.

    A static seed that no longer describes the current window (rolled away,
    no future reset anchor) cannot deplete the lane either — see
    _seed_admissible; only live quota windows may, and those replace the
    seed entirely before this check.
    """
    pol = _policy_knobs()
    dep = pol.get("depletion") or {}
    ceiling = float(dep.get("depletion_ceiling", 1e6))
    cap = _effective_capacity(name)
    # Subscription lanes carry live usage in quota_cache too (ollama reports a
    # real weekly window); prefer it over the static, hand-seeded
    # lane_capacity.json, which can pin a lane at a stale 100%. The 2026-11-12
    # measurement: lane_capacity.json said ollama_cloud used=500M/remaining=0
    # (a 2026-09-27 snapshot) while /quota reported 58.3% of a live weekly
    # window with 208.4M left. The stale seed priced the included lane out of
    # every dispatch and sent 6,657 calls ($41.86) to paid deepseek in 7 days.
    if PROVIDER_TIER.get(name) in ("quota", "included", "flat"):
        live = _live_quota_capacity(name)
        if live is not None:
            cap = live
    if not cap or cap.get("kind") != "subscription":
        return 1.0  # paygo / unknown lanes have no included pool to deplete
    if not _seed_admissible(cap):
        # A snapshot from a rolled-away window must not pin the lane: it
        # cannot know the present, so the lane fails open to no depletion.
        return 1.0
    frac = _lane_remaining_frac(cap)
    if frac is None:
        return 1.0
    hours = _window_hours(cap)
    try:
        burn = float(cap.get("burn_rate")) if cap.get("burn_rate") is not None else 0.0
    except Exception:
        burn = 0.0
    included = float(cap.get("included") or 0.0)
    remaining = frac * included
    if frac <= 0.0:
        shortfall = 1.0
    elif burn > 0.0 and hours > 0.0:
        need = burn * hours
        coverage = remaining / need if need > 0 else 1.0
        shortfall = max(0.0, 1.0 - min(1.0, coverage))
    else:
        shortfall = 0.0  # no burn evidence and not empty → assume it lasts
    if shortfall <= 0.0:
        return 1.0
    gain = float(dep.get("gain", 40.0))
    exponent = float(dep.get("exponent", 2.0))
    core = 1.0 + gain * (shortfall ** exponent)
    ref = float(dep.get("window_reference_hours", 24.0)) or 24.0
    wgain = float(dep.get("window_gain", 0.5))
    wcap = float(dep.get("window_factor_cap", 30.0))
    urgency = 1.0 + wgain * min(wcap, max(0.0, hours / ref - 1.0))
    return min(ceiling, core * urgency)


def _depletion_mult(name: str) -> float:
    """Depletion multiplier with a hysteresis deadband (no flip on noise)."""
    raw = _raw_depletion_mult(name)
    hys = _policy_knobs().get("hysteresis") or {}
    band = float(hys.get("band", 0.15))
    ttl = float(hys.get("ttl_s", 60.0))
    now = time.time()
    st = _alloc_depletion_state.get(name)
    if st is not None:
        last, ts = st
        if now - ts < ttl and abs(raw - last) / max(1.0, last) <= band:
            return last  # within the band → hold (a single noisy sample cannot flip)
    _alloc_depletion_state[name] = (raw, now)
    return raw


def _effective_capacity(name: str) -> dict:
    """The capacity row routing should use: live quota window first, else seed.

    ONE precedence rule, deliberately factored out. The static
    ``lane_capacity.json`` seed is a snapshot; a live quota window is the
    present. Any caller that reads the seed directly re-introduces the
    2026-11-12 defect, where ``_lane_has_headroom`` consulted the stale seed
    while ``_raw_depletion_mult`` used the live window — so the lane was
    dropped from candidacy regardless of how depletion was computed.

    Applies to subscription tiers (quota/included/flat). Paygo lanes have no
    included pool, so the substitution is inert for them.
    """
    cap = _lane_capacity(name)
    if PROVIDER_TIER.get(name) in ("quota", "included", "flat"):
        try:
            live = _live_quota_capacity(name)
        except Exception:
            live = None
        if live is not None:
            cap = live
    return cap or {}


def _lane_has_headroom(name: str) -> bool:
    """True when the lane can still serve (remaining included capacity > 0)."""
    cap = _effective_capacity(name)
    if not cap or cap.get("kind") != "subscription":
        return True  # paygo lanes are always available (bounded by price only)
    frac = _lane_remaining_frac(cap)
    return True if frac is None else frac > 0.0


def _fungibility(model: str | None, lane: str) -> float:
    """Share of OTHER serving lanes that could serve `model` today.

    Derived entirely from the deployed coverage + capacity config: lanes whose
    catalog contains `model`, excluding `lane`, that still have headroom, over
    all OTHER lanes that can serve it. 0.0 when nothing else
    can serve it (irreplaceable → no opportunity premium). This is a price
    input, never a filter.
    """
    if not model:
        return 0.0
    lanes = _load_alloc_config("lane_model_coverage.json").get("lanes") or {}
    serving = [ln for ln, d in lanes.items() if model in (d.get("models") or [])]
    others = [ln for ln in serving if ln != lane]
    if not others:
        return 0.0
    return sum(1 for ln in others if _lane_has_headroom(ln)) / len(others)


def _lane_scarcity(name: str) -> float:
    try:
        return float(_lane_coverage(name).get("lane_scarcity") or 0.0)
    except Exception:
        return 0.0


def _opportunity_weight(name: str, model: str | None) -> float:
    """1 + k × fungibility(model) × lane_scarcity(lane); ≥ 1, capped."""
    if not model:
        return 1.0
    knobs = _policy_knobs().get("opportunity") or {}
    k = float(knobs.get("k", 4.0))
    if k <= 0.0:
        return 1.0
    w = 1.0 + k * _fungibility(model, name) * _lane_scarcity(name)
    ceiling = float(knobs.get("opportunity_ceiling", 1000.0))
    return min(ceiling, max(1.0, w))


def allocation_price(name: str, model: str | None, marginal_cost: float) -> float:
    """price(lane, model) = marginal_cost × depletion_mult × opportunity_weight.

    Never zero (floored) and never above the policy ceiling. Returns the
    marginal_cost unchanged when the policy is disabled or absent (fail-open).
    """
    if not math.isfinite(marginal_cost):
        return marginal_cost
    pol = _policy_knobs()
    if _alloc_disabled() or not pol:
        return marginal_cost
    floor = float((pol.get("floors") or {}).get("min_price", MIN_EFFECTIVE_PRICE))
    ceiling = float((pol.get("ceilings") or {}).get("max_price", 1e9))
    try:
        price = (marginal_cost
                 * _depletion_mult(name)
                 * _opportunity_weight(name, model))
    except Exception:
        return marginal_cost
    if not math.isfinite(price):
        return ceiling
    return max(floor, min(ceiling, price))


def _select_by_price(model: str, lanes, base_costs: dict | None = None) -> str | None:
    """Argmin lane by allocation price — the market decision, prices alone.

    No exclusion, no condition: every candidate lane is priced and the cheapest
    wins. ``base_costs`` are the marginal costs ($/M); lanes absent from it use
    the floor. Returns None for an empty candidate set.
    """
    best: str | None = None
    best_p = float("inf")
    for lane in lanes:
        try:
            mc = float((base_costs or {}).get(lane, MIN_EFFECTIVE_PRICE))
        except Exception:
            mc = MIN_EFFECTIVE_PRICE
        p = allocation_price(lane, model, mc)
        if p < best_p:
            best, best_p = lane, p
    return best


def compute_effective_price(
    provider: str,
    base_rate: float,
    context: dict | None = None,
    model: str | None = None,
    pace_mult: float = 1.0,
    spatial: bool = False,
) -> float:
    """Compute the effective $/M price for a provider based on its tier.

    This applies the tier-specific formula from the time-aware pricing design:

    T1 (quota): MIN_EFFECTIVE_PRICE × max(0.0001, time_decay) × peak_factor × health_factor
                — SUNK COST model: quota is already paid for, marginal cost = $0.
                time_decay = days_to_reset / 7 (use-it-or-lose-it urgency).
                quota_health GATES availability (inf when exhausted) but does NOT
                multiply the price — using quota should never be penalized.
    T2 (balance): base × (1 + depletion_penalty) × correction_factor
    T3 (flat): MIN_EFFECTIVE_PRICE ($0.001/M)
    T4 (included): MIN_EFFECTIVE_PRICE ($0.001/M)
    T5 (per_token): base_rate (Kalman-measured, no time decay or balance factor)

    The Kalman filter CONTINUES measuring real $/M from traffic. The tier formula
    adjusts the EFFECTIVE cost for routing decisions only.

    Args:
        provider: provider name (e.g., "ours", "neuralwatt", "ppq")
        base_rate: Kalman-measured base $/M rate for this provider
        context: optional dict with pre-computed values:
            - "quota_windows": list of window dicts (for T1)
            - "depletion_penalty": float (for T2, overrides computation)
            - "health_factor": float (for T1, overrides computation)
            - "peak_factor": float (for T1, overrides computation)
            - "time_decay": float (for T1, overrides computation)
            - "quota_health": float (for T1, overrides computation)

    Returns:
        Effective $/M price. T1 can go below MIN_EFFECTIVE_PRICE (time-decay).
        T2-T5 are always >= MIN_EFFECTIVE_PRICE.
        Returns float('inf') if the provider is exhausted/unavailable.
    """
    if _ollama_quota_diagnostics(provider).get("regime") in {"exhausted", "operator_capped"}:
        return float("inf")
    ctx = context or {}
    tier = PROVIDER_TIER.get(provider, "per_token")  # default to per-token

    try:
        if tier == "quota":
            # T1: z.ai keys — SUNK COST model with time-decay on $0 floor
            #
            # Quota is already paid for → marginal cost = $0 when available.
            # effective_price = MIN_EFFECTIVE_PRICE × max(0.0001, time_decay) × peak × health
            #
            # time_decay = days_to_reset / 7 (use-it-or-lose-it urgency):
            #   - 7 days to reset: 1.0 → effective = $0.001 (same as T3/T4)
            #   - 3 days:         0.43 → effective = $0.00043 (prefer z.ai)
            #   - 1 day:          0.14 → effective = $0.00014 (strongly prefer)
            #   - 1 hour:         0.006 → effective = $0.000006 (aggressively burn)
            #   - At reset: jumps back to 1.0 (fresh quota, new week)
            #
            # quota_health GATES availability (inf when exhausted) but does NOT
            # multiply the price — using quota should never be penalized.
            if _is_time_decay_disabled():
                # Kill switch: flat $0.001 floor (same as T3/T4)
                peak_factor = ctx.get("peak_factor", _peak_factor(provider))
                health_factor = ctx.get("health_factor", 1.0)
                if health_factor <= 0:
                    return float("inf")
                effective = MIN_EFFECTIVE_PRICE * peak_factor * health_factor
            else:
                time_decay = ctx.get("time_decay", _compute_time_decay(provider))
                quota_health = ctx.get("quota_health", _compute_quota_health(provider))

                # If quota exhausted, provider is unavailable
                if quota_health <= 0.0:
                    return float("inf")

                peak_factor = ctx.get("peak_factor", _peak_factor(provider))
                health_factor = ctx.get("health_factor", 1.0)

                if health_factor <= 0:
                    return float("inf")

                # SUNK COST: $0.001 floor × time-decay × peak × health
                # NOT: base_rate × time_decay × quota_health × ...
                # Using quota is FREE (sunk cost) — time_decay creates urgency.
                decay_floor = max(0.0001, time_decay)
                effective = MIN_EFFECTIVE_PRICE * decay_floor * peak_factor * health_factor

        elif tier == "balance":
            # T2: NeuralWatt — depletion penalty + correction factor
            depletion_penalty = ctx.get("depletion_penalty", _compute_depletion_penalty(provider))
            effective = base_rate * (1.0 + depletion_penalty) * NW_CORRECTION_FACTOR

        elif tier in ("flat", "included"):
            # T3/T4: flat-rate / included subscription lanes. The marginal cost
            # is the sunk-cost floor; the price-based allocation policy raises
            # it by the lane's depletion and the model's opportunity weight
            # (applied below). The former used_pct>50%→2× scarcity rule is
            # DELETED — there is exactly one scarcity mechanism now.
            effective = MIN_EFFECTIVE_PRICE

        else:
            # T5: per-token — Kalman-measured rate, no time decay. A provider
            # with a declared peak schedule (DeepSeek) prices at its PEAK list
            # rate × the time-of-day factor, so off-peak is exactly cheaper and
            # peak is not understated by a peak/off-peak-blended rate. Applied
            # here (not only in the shadow-optimizer branch) so the seed/fallback
            # path agrees.
            _sched_base = _peak_schedule_base_rate(provider)
            _base = _sched_base if _sched_base is not None else base_rate
            effective = _base * _peak_factor(provider)

        # Price-based allocation policy (2026-09-27): the SINGLE scarcity
        # mechanism for subscription lanes. The sunk/flat marginal price is
        # raised by the lane's depletion and the model's opportunity weight.
        # (T2 balance keeps its measured balance depletion; T5 per-token lanes
        # are paygo → depletion 1, handled in _get_effective_cost.)
        if tier in ("quota", "flat", "included"):
            try:
                effective = (effective
                             * _depletion_mult(provider)
                             * _opportunity_weight(provider, model)
                             * _quota_scarcity(provider)
                             * (_codex_scarcity(model, spatial=spatial)
                                if provider == "openai_codex" else 1.0))
            except Exception:
                pass

        # ADR-016: apply the target-pressure pacing multiplier (bounded to
        # [0.25, 8] by the controller; defensive default 1.0 on bad input).
        pm = pace_mult if (pace_mult and math.isfinite(pace_mult) and pace_mult > 0) else 1.0

        # T1 (quota): NO global floor — time-decay can go below MIN_EFFECTIVE_PRICE.
        # The decay_floor = max(0.0001, time_decay) already prevents true $0.
        if tier == "quota":
            return effective * pm

        # T2-T5: apply global floor
        return max(MIN_EFFECTIVE_PRICE, effective * pm)

    except Exception:
        # Never crash — return base_rate as safe fallback
        return max(MIN_EFFECTIVE_PRICE, base_rate)


# ── Cost evaluation ─────────────────────────────────────────────────────────

# ADR-016 target-pressure controller wiring. Kill-switch: TARGET_PRESSURE_ENABLED=0.
_TARGET_PRESSURE_ENABLED = os.environ.get(
    "TARGET_PRESSURE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
# Own traffic is routed by *relative* lane price, so raising one lane's price
# diverts our own burn to cheaper lanes → demand is effectively elastic.
_TARGET_PRESSURE_ELASTICITY = float(os.environ.get("TARGET_PRESSURE_ELASTICITY", "1.0"))


def _target_pace_mult(name: str, prov: dict) -> float:
    """Price multiplier from the target-pressure controller (ADR-016).

    Solves for the multiplier that lands projected window usage at reset (100%)
    from the lane's live burn rate (``consumption_kalman``) and its anchored
    ``resets_at`` (ADR-017). Returns 1.0 (no adjustment) when any input is
    missing, when the controller is disabled, or on any error.
    """
    if not _TARGET_PRESSURE_ENABLED:
        return 1.0
    try:
        import target_pressure

        ck = prov.get("consumption_kalman")
        burn = float(ck.predict()) if ck is not None else 0.0
        total = prov.get("quota_total")
        remaining = prov.get("quota_remaining")
        if not total or float(total) <= 0 or burn <= 0 or remaining is None:
            return 1.0
        used = max(0.0, float(total) - float(remaining))
        try:
            import quota_clock

            resets_at = quota_clock.next_reset(name, "session")
        except Exception:
            resets_at = None
        now = time.time()
        if not resets_at or float(resets_at) <= now:
            return 1.0
        return float(target_pressure.multiplier_for_window(
            quota_used=used, quota_total=float(total), burn_rate=burn,
            resets_at=float(resets_at), now=now, window_hours=5.0,
            elasticity=_TARGET_PRESSURE_ELASTICITY))
    except Exception:
        return 1.0


# ── Session cache observation (2026-12-17 cache-aware routing) ──────────────
_SESSION_CACHE_TTL_S = 30.0
_SESSION_CACHE_CACHE: dict[str, tuple[float, dict]] = {}


def _session_cache_info(session_id: str | None, db_path: str | None = None,
                        now: float | None = None) -> dict:
    """Return observed cache ratio and last lane for a session from api_calls.

    The first request of a session has no rows -> ratio 0.0 (full input price).
    Short prefixes (<20k prompt tokens) are treated as no cache benefit, even
    if the provider happened to report a few cached tokens.
    """
    if not session_id:
        return {"ratio": 0.0, "last_lane": None, "prompt_tokens": 0, "samples": 0}
    now = now if now is not None else time.time()
    cached_hit = _SESSION_CACHE_CACHE.get(session_id)
    if cached_hit and now - cached_hit[0] < _SESSION_CACHE_TTL_S:
        return cached_hit[1]
    info = {"ratio": 0.0, "last_lane": None, "prompt_tokens": 0, "samples": 0}
    try:
        p = db_path or os.path.join(_BOT_DIR, "zai_usage.db")
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = con.execute(
                "SELECT key_name, prompt_tokens, cached_tokens FROM api_calls "
                "WHERE session_id=? AND ts>? ORDER BY ts DESC LIMIT 200",
                (session_id, now - 86400)).fetchall()
        finally:
            con.close()
        if rows:
            info["last_lane"] = rows[0][0]
            info["samples"] = len(rows)
            total_prompt = sum(int(r[1] or 0) for r in rows)
            total_cached = sum(int(r[2] or 0) for r in rows)
            info["prompt_tokens"] = total_prompt
            info["ratio"] = (max(0.0, min(1.0, total_cached / total_prompt))
                             if total_prompt >= 20000 else 0.0)
    except Exception:
        pass
    _SESSION_CACHE_CACHE[session_id] = (now, info)
    if len(_SESSION_CACHE_CACHE) > 5000:
        for k in list(_SESSION_CACHE_CACHE)[:1000]:
            _SESSION_CACHE_CACHE.pop(k, None)
    return info


def _get_effective_cost(name: str, model: str | None, difficulty: str = "medium",
                        spatial: bool = False,
                        cache_ratio: float | None = None) -> float:
    """Get the effective $/M cost for a provider.

    Uses the shadow optimizer's PriceKalman to get the base rate, then applies
    the 5-tier time-aware pricing formula via compute_effective_price().

    Falls back to seed rate with tier formula, then to raw seed rate.
    """
    # Numes' catalog is per-model (unlike the older single-seed external lanes).
    # Zero is a meaningful advertised token price here, so use `is not None`,
    # never truthiness, for the override. Missing/stale entries retain the seed.
    # The downstream Kalman effective-price function supplies the $0.001/M floor.
    live_base_rate = None
    if name == "numes":
        try:
            import zai_proxy
            fetched = getattr(zai_proxy, "_get_numes_rate", lambda _model: None)(model)
            if isinstance(fetched, (int, float)) and math.isfinite(fetched) and fetched >= 0:
                live_base_rate = float(fetched)
        except Exception:
            live_base_rate = None
    try:
        # D-138: undeliverable → price ties to +inf, not a delist. A lane that
        # is unfunded, in backoff, or breaker-tripped stays in the pool but
        # sorts last, so the router naturally routes around it.
        if not _is_provider_healthy(name):
            return float("inf")
        # Try shadow optimizer first
        import zai_proxy
        shadow_opt = getattr(zai_proxy, "_shadow_optimizer", None)
        if shadow_opt is not None:
            opt_name = _PROXY_TO_OPTIMIZER_NAME.get(name, name)
            prov = shadow_opt._providers.get(opt_name)
            if prov is None:
                prov = shadow_opt._providers.get(name)
            if prov is not None:
                pk = prov.get("price_kalman")
                quota_remaining = prov.get("quota_remaining", float("inf"))
                quota_total = prov.get("quota_total")
                failure_count = _get_failure_count(name)
                breaker = failure_count > 10

                from price_kalman import peak_multiplier, health_pricing_factor
                # scarcity_factor is intentionally NOT imported: the used_pct
                # scarcity rule is superseded by the depletion_mult from the
                # versioned lane-capacity config (2026-09-27).
                # D-138: prefer the decayed delivery-error rate over the
                # reset-on-success consecutive counter. Read from the shared
                # router_state (the handlers write there), not a second module.
                try:
                    _err_rate, _err_n = _router_state.delivery_stats(name)
                except Exception:
                    _err_rate, _err_n = None, 0
                prov_ph = prov.get("peak_hours_utc")
                hour = None
                if prov_ph:
                    prov_peak = peak_multiplier(
                        hour=hour, peak_hours_utc=prov_ph,
                        peak_mult=prov.get("peak_mult", 1.0))
                else:
                    prov_peak = 1.0

                # Depletion (price-based allocation policy, 2026-09-27): the
                # former price_kalman.scarcity_factor() used_pct→≤2× rule is
                # DELETED. Depletion now comes from the versioned lane-capacity
                # config (remaining vs burn-to-reset), the single scarcity
                # mechanism. paygo/unknown lanes → 1.0.
                scarcity = _depletion_mult(name)

                # Health (ADR-015/016): the boolean/streak penalty × the
                # per-lane HealthKalman multiplier (error-bump / success-decay).
                # The filter is what makes the price *depend on health* — a
                # degrading lane gets progressively more expensive before it is
                # outright excluded.
                #
                # ADR-016 track-record: feed the DECAYED delivery error rate as
                # the primary health term (it survives a lucky success), instead
                # of relying only on the reset-on-success failure_count. The
                # error rate is dropped inside health_pricing_factor unless there
                # are enough samples, so a cold lane still uses failure_count.
                try:
                    health = health_pricing_factor(
                        failure_count=failure_count, breaker_tripped=breaker,
                        error_rate=_err_rate, samples=int(_err_n or 0))
                except TypeError:
                    # Older price_kalman wrapper without the record args.
                    health = health_pricing_factor(
                        failure_count=failure_count, breaker_tripped=breaker)
                # Fast outage bump on an observed failure (D-140++): raise the
                # price hard for a short window so a sudden outage sheds load
                # within one request, before the slower HealthKalman reacts.
                try:
                    health = health * _router_state.outage_multiplier(name)
                except Exception:
                    pass
                # Slower predictive HealthKalman multiplier (ADR-015/016).
                try:
                    from health_kalman import health_pricing_multiplier as _hk

                    health = health * _hk(name)
                except Exception:
                    pass

                if math.isinf(health):
                    return float("inf")

                # ADR-016: target-pressure pacing multiplier (phase-correct via
                # the anchored reset clock; 1.0 when inputs are unavailable).
                pace_mult = _target_pace_mult(name, prov)

                # Get the Kalman-measured base rate ($/M). Numes supplies a
                # catalog-derived, per-model alternative while the node's offer
                # changes; the measured PriceKalman still applies for all others.
                base_rate = (live_base_rate if live_base_rate is not None
                             else float(pk.predict()))

                # Build context for tier-specific computation
                tier = PROVIDER_TIER.get(name, "per_token")
                context: dict[str, Any] = {
                    "health_factor": health if not math.isinf(health) else 0.0,
                    "peak_factor": prov_peak,
                }

                # For per-token providers (T5), apply the existing Kalman
                # effective_price multipliers (peak, scarcity, health) on top
                # of the base rate — this preserves the original behavior.
                #
                # EXCEPT a lane with a declared PEAK list rate (DeepSeek,
                # 2026-10-11 pr/peak-price-dispatch): price at that PEAK rate ×
                # the time-of-day schedule factor, so off-peak is exactly
                # cheaper (not a discount on a peak/off-peak-blended Kalman
                # average) and the dispatch gate becomes more willing off-peak
                # with zero dispatch-side clock logic.
                if tier == "per_token":
                    # Model-scoped base rate wins over the provider-level
                    # Kalman: two models on one lane must not share a price.
                    # The same model on another lane resolves its own row.
                    _obs = prov.get("observed_cache_ratio")
                    if _obs is None:
                        _obs = _observed_cache_metric(name, model)
                    model_base = _model_rate_blended(
                        name, model, cache_ratio=cache_ratio,
                        observed_ratio=_obs)
                    sched_base = _peak_schedule_base_rate(name)
                    if model_base is not None and not _model_rate_available(name, model):
                        # Registered + priced, but the lane is explicitly
                        # blocked (guardrail/funding). Do not select it.
                        return float("inf")
                    if model_base is not None:
                        hf = health if not math.isinf(health) else 0.0
                        effective = (model_base * _peak_factor(name) * scarcity
                                     * hf * pace_mult)
                    elif sched_base is not None:
                        hf = health if not math.isinf(health) else 0.0
                        effective = (sched_base * _peak_factor(name) * scarcity
                                     * hf * pace_mult)
                    else:
                        effective = pk.effective_price(
                            peak_mult=prov_peak, scarcity=scarcity,
                            health=health, pace_mult=pace_mult)
                    # Price-based allocation policy: the model's opportunity
                    # weight (paygo lanes have depletion 1.0, already folded
                    # into `scarcity`). Raises GLM-5.3 on a multi-family lane so
                    # the market sends it to a cheaper single-family lane.
                    try:
                        effective = effective * _opportunity_weight(name, model)
                    except Exception:
                        pass
                    return float(effective) * _congestion()

                # For all other tiers, use compute_effective_price() which
                # applies the tier-specific formula on top of the Kalman base.
                effective = compute_effective_price(
                    name, base_rate, context, model=model, pace_mult=pace_mult,
                    spatial=spatial)
                return float(effective) * _congestion()
    except Exception:
        pass

    # Fall back: use seed rate with tier formula
    try:
        base_rate = live_base_rate if live_base_rate is not None else _SEED_RATES.get(name, 999.0)
        effective = compute_effective_price(name, base_rate, model=model,
                                            spatial=spatial)
        return float(effective)
    except Exception:
        pass

    # Ultimate fallback: seed rate
    return _SEED_RATES.get(name, 999.0)


def _get_failure_count(name: str) -> int:
    """Get the consecutive failure count for a provider (shared router_state)."""
    try:
        h = _router_state.zai_key_health.get(name)
        if h:
            return int(h.get("consecutive_failures", 0))
    except Exception:
        pass
    return 0


# ── Exhaust soft-preference (Felix: ALERTS-NOT-BLOCKS) ───────────────────────
# Reads the latest kalman_samples row per key and inflates effective_cost for
# lanes predicted to exhaust their quota soon. SOFT only — never removes a
# lane, never touches the pressure FSM. See src/exhaust_weight.py for the
# formula (ALPHA=0.5, HORIZON=6h) and graceful-degradation guarantees.

def _apply_exhaust_weight(name: str, cost: float) -> float:
    """Multiply a lane's effective cost by its exhaust soft-preference weight.

    Returns ``cost`` unchanged (×1.0) when the lane is not predicted to exhaust,
    the sample is stale, or the DB is unreadable. Never raises.
    """
    if not math.isfinite(cost):
        return cost  # inf/NaN already sort to the end; don't touch them
    try:
        from exhaust_weight import exhaust_multiplier
        mult = exhaust_multiplier(name)
        return cost * mult
    except Exception:
        return cost  # never raise into routing


# ── Sold-traffic gate (ADR-007 Gate 2 / PLAN P0-3 rugpull-resilience) ───────
# Caller-class separation: "internal" traffic (Hermes agents, kanban workers,
# crons) is ALWAYS served; "sold" traffic (routstr public sell lane) is served
# only while the pool is predicted to retain > SOLD_SAFETY_HOURS of quota.
# When a sold request would exhaust the pool sooner, select_provider() attaches
# ``_sold_retry_after`` (seconds) to the returned candidate list and the HTTP
# layer emits 429 + Retry-After. Fail-open: absent/stale predictions never
# block — a broken predictor must not starve sold traffic into an infinite 429.

#: Hours of predicted-quota headroom below which SOLD traffic is rejected.
#: Env-overridable; default 2h (PLAN-routstr-serving-lane T-A "(default 2)";
#: canonical reference impl merchant-routing-engine @5af467f pins 2.0).
def _sold_safety_hours_default() -> float:
    """Parse SOLD_SAFETY_HOURS from the env, defaulting to 2.0 on any error.

    The module-level parse MUST never raise: an import-time ValueError (e.g.
    a malformed ``SOLD_SAFETY_HOURS=2h``) would drop the whole flat router to
    the legacy path at every zai_proxy import site (cold-review finding 2) —
    losing market routing AND the sold gate on a config typo. Degrade to the
    2.0 default instead (fail-open; the pure gate still honors an explicit
    ``0`` / negative value as "gate disabled").
    """
    try:
        return float(os.environ.get("SOLD_SAFETY_HOURS", "2"))
    except (TypeError, ValueError):
        return 2.0


SOLD_SAFETY_HOURS = _sold_safety_hours_default()


# ── C3 doxed-lane allowlist filter (PLAN inference-routing-remediation
# C3, task t_f36fc1ef, 2026-09-09) ──────────────────────────────────────────
# Operator override 2026-09-09 (docs/opsec-dox-status-log.md): the doxed
# lanes are re-enabled for INTERNAL use — their free included quota was
# idling while ~$40/day flowed to PAYGO. Constraint: INTERNAL-ONLY. Sold
# traffic (routstr public sell lane through tag-sidecar) must NEVER touch
# these accounts — doxed upstreams are an opsec exposure, not a market
# participant. This is a hard lane-availability filter at the
# candidate-build step, deliberately NOT a price multiplier: no amount of
# market pressure may route a sold request onto a doxed account.
#
# The set below is the opsec-flagged lanes PLUS deepinfra. deepinfra was
# operator-EXCLUDED (believed doxed) with no flag; operator directive
# 2026-10-12 re-enables it for INTERNAL deepseek traffic but keeps it
# internal-only, so it is now added to this set explicitly.

#: Lanes that may serve INTERNAL traffic ONLY — never returned for
#: caller_class="sold", whatever their price or health.
#:
#: Two admission classes:
#:   1. OPSEC DOX — an account whose identity is exposed upstream. Selling
#:      through it publishes the operator's egress identity (the six lanes
#:      above).
#:   2. LICENCE WALL — a subscription whose upstream terms FORBID resale.
#:      `openai_codex` (2026-10-02, t_c6be1643) is the first of these:
#:      reselling ChatGPT-subscription quota violates the OpenAI ToS and risks
#:      an account ban for the whole fleet — the same class of exposure as the
#:      z.ai tier wall, and emphatically not a price or health question.
#: This is lane AVAILABILITY, so the filter runs at the candidate-build step
#: before every price gate; no market pressure can route a sold request here.
DOXED_PROVIDERS: frozenset[str] = frozenset({
    "ollama_cloud", "ollama_cloud_2", "ollama_cloud_4",
    "openrouter", "telnyx",
    # deepinfra — operator directive 2026-10-12: funded for INTERNAL deepseek
    # traffic, but the account is doxed (its /v1/me exposes the operator email
    # + GitHub), so it must never carry sold traffic. ENFORCED, not merely
    # documented.
    "deepinfra",
    # ChatGPT-subscription Codex OAuth lane — INTERNAL-ONLY, never sold.
    "openai_codex",
})


def _sold_lane_allowed(name: str) -> bool:
    """True when ``name`` may appear in a SOLD candidate pool.

    False ONLY for the doxed lanes (opsec allowlist). Internal callers never
    consult this — the filter is inert for caller_class="internal". Never
    raises; unknown lane names are allowed (fail-open to the rest of the
    router's gates: health/cost/catalog still apply)."""
    try:
        return name not in DOXED_PROVIDERS
    except Exception:
        return True  # never block routing on a broken comparison

#: TTL for the sold-gate prediction memo. predict_exhaustion() performs a
#: self-HTTP GET to /quota plus a burn-history DB read per provider, so the
#: request path must NOT call it per candidate per request (zai_proxy's own
#: _get_predictions wrapper exists for exactly this reason). 60s mirrors
#: _PROACTIVE_PREDICTION_TTL in zai_proxy.
_SOLD_PRED_TTL = 60.0
_sold_pred_cache: dict[str, tuple[float, list[dict]]] = {}


def _sold_predictions_cached(name: str) -> list[dict]:
    """predict_exhaustion(name) with a short TTL memo (fail-open to []).

    Errors are NOT memoized: a transient predictor failure is re-attempted on
    every call so the gate heals as soon as the predictor recovers — it must
    never block sold traffic on a stale error, and never serve on one longer
    than necessary.
    """
    now = time.time()
    try:
        hit = _sold_pred_cache.get(name)
        if hit and (now - hit[0]) < _SOLD_PRED_TTL:
            return hit[1]
    except Exception:
        pass
    try:
        from burn_predictor import predict_exhaustion
        preds = list(predict_exhaustion(name) or [])
    except Exception:
        return []  # broken predictor must never gate (fail-open, no memo)
    try:
        _sold_pred_cache[name] = (now, preds)
    except Exception:
        pass
    return preds


def sold_gate_retry_after(
    predictions: list[dict],
    sold_safety_hours: float | None = None,
) -> int | None:
    """Pure sold-traffic gate decision (ADR-007 Gate 2 / PLAN P0-3).

    Given ``burn_predictor.predict_exhaustion()`` per-window prediction dicts,
    return the ``Retry-After`` SECONDS a SOLD request should wait when the pool
    is predicted to exhaust within ``sold_safety_hours``; ``None`` when the
    traffic may be served.

    Rule: blocked iff the most-urgent predicted exhaustion (min
    ``exhausts_in_hours`` across windows with ``will_exhaust`` true) is
    STRICTLY LESS than the horizon. Retry-After = that remaining headroom
    converted to seconds (ceil(hours * 3600), min 1s) — a 2h headroom yields
    Retry-After: 7200, NOT 2 (hours ≠ seconds; a 2-second retry would be a
    retry storm against a still-gated pool). Degrades to None (serve) when no
    window predicts exhaustion or no numeric projection exists. Pure +
    deterministic; never raises.
    """
    try:
        horizon = float(sold_safety_hours if sold_safety_hours is not None
                        else SOLD_SAFETY_HOURS)
    except (TypeError, ValueError):
        horizon = SOLD_SAFETY_HOURS
    if horizon <= 0:
        return None

    exhaust_near_h: float | None = None
    for p in predictions or []:
        if not isinstance(p, dict):
            continue  # non-dict entry can never block (cold-review finding 3)
        if not bool(p.get("will_exhaust")):
            continue
        in_h = p.get("exhausts_in_hours")
        if in_h is None:
            continue  # will_exhaust without a numeric projection cannot block
        try:
            in_h = float(in_h)
        except (TypeError, ValueError):
            continue
        if in_h < 0:
            in_h = 0.0
        if exhaust_near_h is None or in_h < exhaust_near_h:
            exhaust_near_h = in_h

    if exhaust_near_h is None or exhaust_near_h >= horizon:
        return None
    return max(1, math.ceil(exhaust_near_h * 3600.0))


def _sold_pool_predictions(candidates: list) -> list[dict]:
    """Gather ``predict_exhaustion()`` per-window predictions for the provider
    lanes a request would route to (non-fallback candidates only).

    Returns a flat list of per-window prediction dicts. Any failure (missing
    predictor, quota-DB / prediction error) yields ``[]`` so the sold gate
    degrades to *serve* (never block sold traffic on a broken predictor).
    Predictions are memoized 60s per provider (see _sold_predictions_cached).
    """
    out: list[dict] = []
    for cand in candidates or []:
        name = getattr(cand, "name", None)
        if name in ("fallback", None):
            continue
        out.extend(_sold_predictions_cached(name))
    return out


# ── Garbage-output price penalty (PLAN-garbage-output-detection, 2026-09-07) ─
# Content-quality garbage on a delivered (provider, model) lane raises its
# effective price via a decaying strike multiplier. SOFT only — never removes
# a lane; if the offender is the ONLY lane for a model, traffic still flows.
# Strikes decay out of garbage_detector's window, so the penalty is temporary.
# Degrades to ×1.0 (no effect) on any error or missing module.

def _garbage_mult_or_one(name: str, model: str | None) -> float:
    """Escalating garbage multiplier for (provider, model); 1.0 when clean,
    disabled, or on any error. Never raises."""
    try:
        import garbage_detector
        mult = garbage_detector.garbage_price_mult(name, model)
        return mult if (isinstance(mult, (int, float))
                        and mult >= 1.0) else 1.0
    except Exception:
        return 1.0


# ── _dispatch_to_provider() — maps provider name to dispatch method ─────────

def _make_dispatch_fn(name: str) -> Callable | None:
    """Create a dispatch function for the given provider name.

    Returns a callable that, when invoked with (handler, body, model, buffer, t0),
    calls the right _try_* method on the handler.
    """
    # z.ai keys → _try_zai_key (extracted from the old retry loop in _proxy)
    if name in ("ours", "friend"):
        def _dispatch_zai(handler, body, model, buffer, t0):
            return handler._try_zai_key(name, body, model, buffer, t0)
        return _dispatch_zai

    # ollama_cloud → _try_ollama_cloud_any
    # All three ollama lanes share this arm. oc4 must be listed: without it a
    # routed oc4 candidate falls through to _dispatch_external, which has no
    # EXTERNAL_PROVIDERS entry for it and returns a falsy handler — oc4 would
    # win on price and then never dispatch (wasted attempt per request).
    if name in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4"):
        def _dispatch_ollama(handler, body, model, buffer, t0):
            # Pass an accurate reason so _try_ollama_cloud()'s self-log does
            # NOT emit the legacy "zai_both_keys_exhausted_ollama_fallback" /
            # "peak_hour_ollama_primary" label. Those labels imply a bypass of
            # the flat-router market argmin, but this dispatch runs AFTER
            # select_provider() already chose ollama as the cheapest healthy
            # candidate. The legacy label is reserved for the .disable_flat_router
            # rollback path (which calls _try_ollama_cloud_any with no reason).
            return handler._try_ollama_cloud_any(
                body, model, buffer, t0, reason="flat_router_dispatch_ollama")
        return _dispatch_ollama

    # opencode_go → _try_opencode_go
    if name == "opencode_go":
        def _dispatch_opencode(handler, body, model, buffer, t0):
            return handler._try_opencode_go(body, model, buffer, t0)
        return _dispatch_opencode

    # telnyx → _try_telnyx
    if name == "telnyx":
        def _dispatch_telnyx(handler, body, model, buffer, t0):
            return handler._try_telnyx(body, model, buffer, t0)
        return _dispatch_telnyx

    # openai_codex → _try_external_codex (ChatGPT-subscription Codex lane).
    # INTERNAL-ONLY (see DOXED_PROVIDERS). The arm is MANDATORY and has its own
    # branch: without it the lane falls through to _dispatch_external, which
    # has no EXTERNAL_PROVIDERS entry for it, so a routed candidate would win
    # on price and never dispatch (the oc4 lesson, commit 3b60b48). The
    # Responses-API client itself lands in T3 (t_983e7570, dispatch arm +
    # single-flight OAuth holder) — this card owns only the arm, so the handler
    # entry point exists now and fails CLOSED with an explicit log line.
    if name == "openai_codex":
        def _dispatch_codex(handler, body, model, buffer, t0):
            return handler._try_external_codex(body, model, buffer, t0)
        return _dispatch_codex

    # External providers (deepinfra, ppq, openrouter, neuralwatt, routstr, routstrd)
    # → _try_external_single (contacts exactly ONE provider, not the whole chain)
    def _dispatch_external(handler, body, model, buffer, t0):
        return handler._try_external_single(name, body, model, buffer, t0)
    return _dispatch_external


def _dispatch_to_provider(handler, name: str, body: bytes, model: str,
                          response_buffer: bytearray, t0: float) -> bool:
    """Unified dispatch: call the right _try_* method for this provider.

    Maps provider name to dispatch function:
      ours/friend → z.ai upstream (retry loop handles this)
      ollama_cloud/_2/_4 → _try_ollama_cloud_any
      opencode_go → _try_opencode_go
      telnyx → _try_telnyx
      deepinfra/ppq/openrouter/neuralwatt/routstr/routstrd → _try_external_failover (single provider)

    Returns True on success (response already sent),
    False on failure (caller should try next provider).
    """
    try:
        dispatch_fn = _make_dispatch_fn(name)
        if dispatch_fn is None:
            return False
        return dispatch_fn(handler, body, model, response_buffer, t0)
    except Exception as exc:
        # t_ec4ad19d: this used to swallow silently, so an exception escaping the
        # dispatch layer (or _make_dispatch_fn) left no trace at all and the
        # candidate simply "failed" — the third silent site behind the
        # un-attributable `ours` latch.
        print(f"[flat-router] {name} dispatch raised "
              f"{type(exc).__name__}: {exc}", flush=True)
        return False


# ── _update_kalman_after_request() — post-request Kalman update ─────────────

# ── WS2A: durable filter-state persistence (debounced) ─────────────────────
_KALMAN_STATE_LAST_WRITE = 0.0
_KALMAN_STATE_MIN_INTERVAL_S = 5.0


def _persist_kalman_state(force: bool = False) -> None:
    """Write the in-memory filter snapshot at most every ~5s.

    Per-request updates are frequent; an atomic JSON write on every call would
    add avoidable I/O. The debounce keeps the snapshot within ~5s of live state
    while leaving the hot path untouched. Never raises.
    """
    global _KALMAN_STATE_LAST_WRITE
    if _kalman_state is None:
        return
    now = time.monotonic()
    if not force and (now - _KALMAN_STATE_LAST_WRITE) < _KALMAN_STATE_MIN_INTERVAL_S:
        return
    _KALMAN_STATE_LAST_WRITE = now
    try:
        _kalman_state.write_state(_ALL_PROVIDERS)
    except Exception:
        pass


def _update_kalman_after_request(
    provider: str,
    cost_usd: float | None,
    total_tokens: int,
    prompt_tokens: int | None = None,
    cached_tokens: int | None = None,
    completion_tokens: int | None = None,
    model: str | None = None,
) -> None:
    """Update the provider's PriceKalman + ConsumptionKalman after a request.

    PriceKalman: updated with measured $/M = (cost_usd / total_tokens) * 1_000_000
    ConsumptionKalman: updated with token count

    Called after successful dispatch (but NOT wired into routing yet —
    just available for Phase 2). Never raises.

    Args:
        provider: provider name (proxy name, e.g., "ppq", "ours")
        cost_usd: measured cost in USD (from _extract_cost), or None
        total_tokens: total tokens consumed in the request
    """
    try:
        opt_name = _PROXY_TO_OPTIMIZER_NAME.get(provider, provider)
        prov = _ALL_PROVIDERS.get(opt_name) or _ALL_PROVIDERS.get(provider)
        if prov is None:
            return

        # Update PriceKalman with measured $/M
        pk = prov.get("price_kalman")
        if pk is not None and cost_usd is not None and total_tokens > 0:
            measured_rate = (cost_usd / total_tokens) * 1_000_000
            if measured_rate >= 0 and not math.isinf(measured_rate) and not math.isnan(measured_rate):
                pk.update(measured_rate)

        # Update ConsumptionKalman with token count
        ck = prov.get("consumption_kalman")
        if ck is not None and total_tokens > 0:
            ck.update(float(total_tokens))

        # Learn observed cache-hit ratio per lane (EWMA) rather than assuming
        # a global 0.91. This feeds _get_effective_cost when a session has no
        # observed ratio yet. Also keep a separate cache-ratio Kalman when the
        # price_kalman module is available.
        try:
            pt = int(prompt_tokens or 0)
            ct = int(cached_tokens or 0)
            if pt >= 20000:
                obs = max(0.0, min(1.0, ct / pt))
                prev = prov.get("observed_cache_ratio")
                prov["observed_cache_ratio"] = (obs if prev is None
                                                else 0.8 * float(prev) + 0.2 * obs)
                ck_ratio = prov.get("cache_ratio_kalman")
                if ck_ratio is None:
                    from price_kalman import PriceKalman
                    ck_ratio = PriceKalman(initial_rate=float(prov.get("observed_cache_ratio") or 0.5),
                                           process_noise=1e-5, measurement_noise=1e-3)
                    prov["cache_ratio_kalman"] = ck_ratio
                ck_ratio.update(obs)
                _persist_lane_cache_metric(
                    provider, model, obs, pt)
        except Exception:
            pass

        # WS2A: persist the updated state (debounced inside the helper).
        _persist_kalman_state()
    except Exception:
        pass  # Never raise — Kalman update failure must not break routing


# ── select_provider() — the flat router core function ───────────────────────

def apply_aux_cap(
    candidates: list["ProviderCandidate"],
    caller_class: str = "internal",
    soft: float | None = None,
    hard: float | None = None,
) -> list["ProviderCandidate"]:
    """Pure: cap auxiliary/compression candidates by effective $/M (D-133).

    Non-aux callers are unaffected. For aux callers, drop candidates above the
    soft cap; if none survive, allow up to the hard ceiling; if still none,
    return the original list (the cheapest lane still serves — we never turn an
    auxiliary call into a 503 just because every lane is pricey).
    """
    if caller_class != "aux" or not candidates:
        return candidates
    _soft = soft if soft is not None else float(
        os.environ.get("AUX_MAX_EFFECTIVE_USD_PER_M", "0.20"))
    _hard = hard if hard is not None else float(
        os.environ.get("AUX_HARD_REFUSE_USD_PER_M", "0.50"))
    under = [c for c in candidates if c.effective_cost <= _soft]
    if not under:
        under = [c for c in candidates if c.effective_cost <= _hard]
    return under or candidates


def select_provider(
    model: str | None,
    task_type: str = "coding",
    estimated_tokens: int = 10000,
    difficulty: str = "medium",
    caller_class: str = "internal",
    spatial: bool = False,
    session_id: str | None = None,
) -> list[ProviderCandidate]:
    """Flat-hierarchy provider selection.

    Returns an ORDERED LIST of viable providers, cheapest first.
    The caller iterates the list: try each provider, on failure try the next.

    Each ProviderCandidate contains:
        - name: str (provider name)
        - model: str (model name to send to this provider)
        - effective_cost: float ($/M effective)
        - dispatch_fn: callable (the _try_* method to invoke)
        - reason: str (why this provider was chosen/ranked)

    Never returns empty list — if no provider is viable, returns
    [ProviderCandidate(name="fallback", ...)] so the caller can send a 503.

    Phase 1: runs in SHADOW MODE only. best_key() still drives all routing.
    """
    try:
        # No hardcoded model choice (Phase M3): when the caller sends none,
        # assume the fleet's recommended workhorse tier. Resolved from the
        # version-controlled registry (model_tiers.yaml) that role 29 also
        # deploys alongside this module.
        if not model:
            model = _default_model_fallback()
        original_model = (model or "").strip()
        # Canonicalize BEFORE the model filter so short forms
        # ("deepseek-v4-flash", tagged "-0731"/"-0813") resolve to the
        # canonical IDs that ALL providers register, not just opencode_go.
        model_id = canonicalize_model(original_model) or original_model
        # Rollback/A-B switch: presence of this file restores legacy 0.91
        # cache-hit pricing and disables session cache observation/affinity.
        if session_id and os.path.exists(os.path.join(_BOT_DIR, ".disable_cache_aware_routing")):
            session_id = None
        _sess_cache = _session_cache_info(session_id) if session_id else {
            "ratio": None, "last_lane": None, "prompt_tokens": 0, "samples": 0}
        _cache_ratio = _sess_cache.get("ratio")
        candidates: list[ProviderCandidate] = []

        for name, models in PROVIDER_MODELS.items():
            # 0. C3 doxed-lane allowlist — sold traffic NEVER sees a doxed
            # lane, whatever its price/health. A doxed account is an opsec
            # exposure for the public sell chain, not a market participant:
            # this is lane availability, so it runs BEFORE every price-based
            # gate (a doxed lane must not even influence cost evaluation).
            # Inert for internal (the default and the operator's intent —
            # doxed included quota is free internal capacity). Runs first so
            # a broken comparison can never re-admit a doxed lane through a
            # later gate.
            if caller_class == "sold" and not _sold_lane_allowed(name):
                continue

            # 1. Model filter — only providers that can serve this model
            if model_id not in models:
                # Exact match only — model translation happens at dispatch time.
                # (glm-5.3 is served verbatim on ollama since 2026-08-29; no
                # downgrade-to-5.2 substitution exists anymore.)
                continue

            # 1b. Phantom-catalog guard — if a fresh live-catalog snapshot for
            # this provider says it can NOT serve the model, skip despite the
            # static registry (prevents route → 404 → key_health poison
            # cascade; incident 2026-08-30). Fail-open: missing/stale snapshot
            # or incomplete upstream listing → keep candidate as before.
            if not _passes_live_catalog_guard(name, model_id):
                continue

            # 1c. Codex quota is now a CONTINUOUS PRICE, not a binary skip
            # (2026-10-08, ADR-021 + allocation_policy.openai_codex): the lane
            # self-prices by _codex_scarcity (skew when plentiful, backoff as the
            # weekly window fills, +inf at the hard cap). The former
            # `_codex_budget_exceeded()` skip has been REMOVED ENTIRELY
            # (2026-10-09, wt/openai-lean-hardening) — it also gated the legacy
            # safe-fallback path, which no longer has a budget branch.
            # (no `continue` here)

            # 2. D-138: NO health/funding EXCLUSION. Undeliverable lanes stay
            # candidates and are priced to +inf by _get_effective_cost() below,
            # so the router routes around them purely on price (no delisting).

            # 3. Cost evaluation (via Kalman / shadow optimizer)
            cost = _get_effective_cost(name, model_id, difficulty, spatial=spatial,
                                       cache_ratio=_cache_ratio)

            # Cache-affinity penalty (2026-12-17): if this session recently
            # had prompt-cache hits on a different lane, charge the candidate
            # lane the expected lost cache discount for the observed hit share.
            if (_cache_ratio is not None and _sess_cache.get("last_lane")
                    and name != _sess_cache.get("last_lane")
                    and _cache_ratio > 0.05 and math.isfinite(cost)):
                _row = _model_rate_row(name, model_id)
                if isinstance(_row, dict) and _row.get("cached_input") is not None:
                    try:
                        _delta = max(0.0, float(_row["input"]) - float(_row["cached_input"]))
                        cost += _delta * float(_cache_ratio) * _MODEL_RATE_BLEND_INPUT
                    except Exception:
                        pass

            # NaN guard: a Kalman blow-up (invalid matmul) can yield NaN. NaN is
            # NOT inf, so the candidate loop's `math.isinf()` skip does not catch
            # it and the lane is dialed as if it were free (seen live: the shadow
            # rate table printed `ollama_cloud $nan/M`). Treat NaN as
            # undeliverable (+inf) so it sorts last like any other unpriceable
            # lane instead of being preferentially dialed.
            if isinstance(cost, float) and math.isnan(cost):
                cost = float("inf")

            # 3b. Exhaust soft-preference (Felix: ALERTS-NOT-BLOCKS) — lanes
            # predicted to exhaust their quota within HORIZON hours get their
            # effective cost inflated so they sort lower in the cheapest-first
            # ordering. SOFT only: never removes a lane, never touches the
            # pressure FSM. Degrades to ×1.0 (no effect) on any DB failure.
            cost = _apply_exhaust_weight(name, cost)

            # 3c. Garbage-output price penalty — content-quality strikes on
            # this (provider, model) lane inflate its effective cost so the
            # market routes elsewhere while the penalty decays. SOFT only;
            # ×1.0 when clean or disabled. The lookup uses the SAME translated
            # model string the dispatch will record strikes under.
            _gmult = _garbage_mult_or_one(name, _resolve_model_for_provider(name, model_id))
            if _gmult > 1.0:
                cost = cost * _gmult if math.isfinite(cost) else cost

            # 3d. Empty-200 backoff (t_0b25ccf3 D4): a paid lane that answered
            #     200 with no content is priced up for a short window so the
            #     NEXT request routes around it instead of re-dialing it. SOFT
            #     only; ×1.0 when clean. Keyed per (lane, translated model) so a
            #     reasoning-only model artifact does not taint the lane's other
            #     models.
            try:
                _emult = _router_state.empty200_penalty(name, _resolve_model_for_provider(name, model_id))
                if _emult > 1.0:
                    cost = cost * _emult if math.isfinite(cost) else cost
            except Exception:
                _emult = 1.0

            # 3e. Per-model hourly budget (WS2, pr/codex-astra-followups):
            # a token-heavy model (kimi-k3) is priced up once it exceeds its
            # call budget so tiers route around it; explicit calls still work.
            try:
                _bmul = _model_budget_multiplier(model_id)
                if _bmul > 1.0 and math.isfinite(cost):
                    cost = cost * _bmul
            except Exception:
                pass

            # 4. Build dispatch function
            dispatch_fn = _make_dispatch_fn(name)

            # 5. Determine the model name to send to this provider
            provider_model = _resolve_model_for_provider(name, model_id)

            reason = f"effective ${cost:.6f}/M (model={provider_model}"
            if _gmult > 1.0:
                reason += f", garbage×{_gmult:.1f}"
            reason += ")"
            quota = _ollama_quota_diagnostics(name)
            if quota:
                reason += (f" quota_local={quota['status']}"
                           f" quota_server={quota['server_status']}"
                           f" quota_regime={quota.get('regime', 'unknown')}")
            candidates.append(ProviderCandidate(
                name=name,
                model=provider_model,
                effective_cost=cost,
                dispatch_fn=dispatch_fn,
                reason=reason,
                quota_diagnostics=quota,
            ))

        # Sort cheapest first (inf sorts to end)
        candidates.sort(key=lambda c: c.effective_cost)

        # Aux/compression price cap (D-133): auxiliary calls are
        # quality-insensitive and must not land on an expensive per-token lane.
        candidates = apply_aux_cap(candidates, caller_class)

        # Hysteresis (D-140++ / CLBOSS-style dead-band): prefer the last lane
        # that successfully served this model unless another is cheaper by more
        # than HYSTERESIS_BAND. Prevents flip-flop between near-equal lanes.
        try:
            if candidates and math.isfinite(candidates[0].effective_cost):
                _lg = _router_state.last_good_provider.get(model_id)
                for _i, _c in enumerate(candidates):
                    if (_c.name == _lg and math.isfinite(_c.effective_cost)
                            and _c.effective_cost <= candidates[0].effective_cost
                            * (1.0 + _router_state.HYSTERESIS_BAND)):
                        candidates.insert(0, candidates.pop(_i))
                        break
        except Exception:
            pass

        if not candidates:
            # Fallback candidate — no viable providers.
            # Echo the ORIGINAL requested string (pre-canonicalization) for
            # debuggability: the caller's 503 must show what was asked for.
            candidates.append(ProviderCandidate(
                name="fallback",
                model=original_model,
                effective_cost=float("inf"),
                dispatch_fn=None,
                reason="no viable provider found",
            ))

        # Sold-traffic gate (ADR-007 Gate 2 / PLAN P0-3): when this request is
        # classified "sold", reject with 429+Retry-After if the pool is
        # predicted to exhaust within SOLD_SAFETY_HOURS. Internal requests are
        # ALWAYS served (caller_class="internal" skips the gate entirely). The
        # decision rides on the FIRST ProviderCandidate as ``_sold_retry_after``
        # (a plain @dataclass without __slots__ accepts the transient attribute)
        # so the HTTP layer emits 429 + Retry-After without re-reading
        # predictions; degrades to None (serve) on any prediction failure. The
        # list is never empty (a fallback candidate is always appended above),
        # so candidates[0] always exists.
        if caller_class == "sold":
            try:
                candidates[0]._sold_retry_after = sold_gate_retry_after(
                    _sold_pool_predictions(candidates))
            except Exception:
                try:
                    candidates[0]._sold_retry_after = None
                except Exception:
                    pass  # never raise into routing

        return candidates
    except Exception:
        # Never raise — return a fallback candidate
        return [ProviderCandidate(
            name="fallback",
            model=model or "unknown",
            effective_cost=float("inf"),
            dispatch_fn=None,
            reason="select_provider error",
        )]


# ── Deliverability trust band (gate ↔ dial parity) ──────────────────────────
# The price step and the dispatch walk must agree on *deliverability*.
#   * DIALABILITY (the executor's skip rule): a candidate with a finite
#     effective price is dialed; +inf is "route around" (D-138). That rule
#     stays exactly as it is.
#   * TRUST (what the dispatch gate may base a decision on): a single
#     suspiciously-cheap finite lane is NOT enough evidence that the market can
#     serve. Measured live 2026-10-03: `/v1/dispatch_gate` returned
#     `can_dispatch: true, chosen_lane: opencode_go, $0.0016/M` while the
#     executor listed opencode_go in `candidates_skipped_undeliverable` — a
#     PHANTOM ALLOW (false positive). Conversely the same minute reported
#     `all_inf: true` (everything unpriced) while `deepseek/deepseek-flash`
#     completed real content — a FALSE HOLD (false negative).
# So a market is *deliverable* only when either
#   (a) >= FLAT_ROUTER_THIN_QUORUM independent lanes carry a sane finite price,
#       i.e. more than one field agrees the pool is priced, or
#   (b) one lane's price is grounded at/above FLAT_ROUTER_THIN_TRUST_PRICE
#       ($/M) — a substantial measured price is real demand/supply evidence, not
#       a seed artifact.
# A lone lane at a near-zero seed price fails both and is reported as thin
# inventory (HOLD), never as an ALLOW that the executor would then skip.
_MIN_SANE_PRICE = float(os.environ.get("FLAT_ROUTER_MIN_SANE_PRICE", "0.0005"))
_THIN_TRUST_PRICE = float(os.environ.get("FLAT_ROUTER_THIN_TRUST_PRICE", "0.01"))
_THIN_QUORUM = int(os.environ.get("FLAT_ROUTER_THIN_QUORUM", "2"))


def deliverability_of(cands) -> dict:
    """Trust verdict over a candidate list — shared by the gate and the tests.

    Returns ``{"any", "sane_lanes", "dialable_lanes", "reason"}``:
      * ``dialable_lanes`` — finite-priced lanes the executor would dial (D-138);
      * ``sane_lanes``     — dialable lanes above the sanity floor
                             (a literal $0/NaN seed is not a price);
      * ``any``            — True when the price ranking may be trusted
                             (quorum, or a single grounded price).

    Never raises; an empty/garbage list yields ``any=False``.
    """
    sane_max: dict[str, float] = {}
    dialable: set[str] = set()
    for c in cands or ():
        try:
            if getattr(c, "name", "fallback") == "fallback":
                continue
            cost = float(getattr(c, "effective_cost", float("inf")))
        except Exception:
            continue
        if not math.isfinite(cost):
            continue
        dialable.add(c.name)
        if cost > _MIN_SANE_PRICE:
            # `gathered` concatenates candidates across models, so the SAME lane
            # name can appear more than once. Keep the MAX cost per name so the
            # single-lane grounding test never depends on which occurrence was
            # appended first (round-1 review finding 4a, 2026-10-04).
            sane_max[c.name] = max(sane_max.get(c.name, 0.0), cost)
    sane_names = sorted(sane_max)
    if len(sane_names) >= max(1, _THIN_QUORUM):
        return {"any": True, "sane_lanes": sane_names,
                "dialable_lanes": sorted(dialable),
                "reason": f"{len(sane_names)} independent priced lanes agree"}
    if len(sane_names) == 1 and sane_max[sane_names[0]] >= _THIN_TRUST_PRICE:
        return {"any": True, "sane_lanes": sane_names,
                "dialable_lanes": sorted(dialable),
                "reason": (f"single lane {sane_names[0]} grounded at "
                           f"${sane_max[sane_names[0]]:.4f}/M "
                           f"(>= ${_THIN_TRUST_PRICE}/M)")}
    return {
        "any": False,
        "sane_lanes": sane_names,
        "dialable_lanes": sorted(dialable),
        "reason": (f"thin inventory: {len(sane_names)} sane priced lane(s) "
                   f"(< {max(1, _THIN_QUORUM)} quorum and none grounded at "
                   f">= ${_THIN_TRUST_PRICE}/M) — one suspiciously-cheap finite "
                   "lane is not a trusted market (gate-dial parity, "
                   "LIVE-ROUTER-FEDERATION)"),
    }


def _first_sane_lane(cands):
    """Cheapest candidate in *cands* above the sanity floor, as (cost, name).

    Distinct from the cheapest FINITE candidate: `select_provider()` is
    cheapest-first, so a probe can be led by a sub-sanity seed ($0 / near-zero)
    while a grounded lane for the same model sits further down the list. The
    dispatch gate may only name a TRUSTED lane, so the quote must remember it
    (round-2 review: `by_model` alone records only the cheapest finite lane).
    Returns None when no candidate carries a sane price.
    """
    for c in cands or ():
        try:
            name = getattr(c, "name", None)
            if not name or name == "fallback":
                continue
            cost = float(getattr(c, "effective_cost", float("inf")))
        except Exception:
            continue
        if math.isfinite(cost) and cost > _MIN_SANE_PRICE:
            return (cost, name)
    return None


def quote_for_models(
    models,
    *,
    difficulty: str = "medium",
    caller_class: str = "internal",
) -> dict:
    """Read-only market quote across a set of acceptable models (2026-09-28).

    Summarises :func:`select_provider` for every model a task can accept, so the
    dispatch gate can compare ONE number — the cheapest reachable effective
    price — against a per-task ceiling. A VIEW only: it never dials, never
    mutates routing state, and prices a drained lane to +inf exactly as the
    router would (D-138). The gate's decision therefore cannot drift from the
    router's: quota is a price here, never a separate availability gate.

    ``deliverable`` (2026-10-03) is :func:`deliverability_of` over EVERY
    candidate gathered — the gate must never ALLOW on a single suspiciously-
    cheap lane the executor would skip, nor HOLD while the pool is priced but
    unpriced-by-accident.

    Args:
        models: acceptable model ids, cheapest-to-serve order is irrelevant
            (the quote picks the cheapest across all of them).

    Returns:
        ``{"all_inf", "deliverable", "deliverability", "best_model",
        "best_provider", "best_lane", "effective_price_per_m", "by_model",
        "reachable_providers"}``.  ``deliverable`` False = no trusted priced
        lane (the gate should HOLD); ``all_inf`` is the narrower literal
        "everything priced +inf (nothing dialable at all)".
    """
    best = None          # (price, model, provider) — cheapest FINITE lane
    best_trusted = None  # (price, model, provider) — cheapest TRUSTED lane
    by_model: dict = {}
    reachable: set = set()
    gathered: list = []
    for model in (models or ()):
        try:
            cands = select_provider(model=model, difficulty=difficulty,
                                    caller_class=caller_class)
        except Exception:
            cands = []
        gathered.extend(cands)
        finite = None
        for c in cands:
            # select_provider() is cheapest-first; the fallback sentinel is +inf.
            if getattr(c, "name", None) == "fallback":
                continue
            cost = getattr(c, "effective_cost", float("inf"))
            if isinstance(cost, float) and math.isfinite(cost):
                finite = c
                break
        if finite is None:
            by_model[model] = {"provider": None, "price": float("inf")}
            continue
        price = float(finite.effective_cost)
        by_model[model] = {"provider": finite.name, "price": price}
        reachable.add(finite.name)
        if best is None or price < best[0]:
            best = (price, model, finite.name)
        _sc = _first_sane_lane(cands)
        if _sc is not None and (best_trusted is None or _sc[0] < best_trusted[0]):
            best_trusted = (_sc[0], model, _sc[1])

    deliverability = deliverability_of(gathered)
    if deliverability["any"]:
        # The identical dict the executor's candidate walk would build for the
        # finite lanes it dials -- carried on the quote so the gate's decision
        # and the dispatch step share ONE deliverability signal.
        deliverability["candidates_deliverable"] = sorted(
            deliverability["dialable_lanes"])
    _empty = {
        "all_inf": True,
        "deliverable": bool(deliverability["any"]),
        "deliverability": deliverability,
        "best_model": None,
        "best_lane": None,
        "effective_price_per_m": float("inf"),
        "by_model": by_model,
        "reachable_providers": sorted(reachable),
    }
    if best is None:
        out = dict(_empty)
        out["best_provider"] = None
        return out
    price, model, provider = best
    if deliverability["any"] and best_trusted is not None:
        # The ALLOW must name a lane the executor may dial AND that the trust
        # band accepts, and the quoted price must belong to THAT lane. Select
        # the cheapest TRUSTED candidate (from `gathered`, not from the
        # cheapest-finite `by_model`) as ONE consistent triple, so chosen_lane
        # always owns effective_price_per_m (round-1 finding 4b + round-2
        # residual: a sub-sanity first candidate must not mask a sane lane).
        price, model, provider = best_trusted
        lane = provider
        deliverable = True
    else:
        # Not trusted (or a producer/consumer drift where no trusted lane was
        # found) — HOLD. Never name a lane OR its provider: the acceptance is
        # that an undeliverable lane can never be `chosen_lane`, and the
        # provider field names the lane that serves it (round-3 review).
        deliverable = False
        lane = None
        provider = None
    return {
        "all_inf": False,
        "deliverable": deliverable,
        "deliverability": deliverability,
        "best_model": model,
        "best_provider": provider,
        "best_lane": lane,
        "effective_price_per_m": price,
        "by_model": by_model,
        "reachable_providers": sorted(reachable),
    }


# ── resolve_tier() — benchmark-tier model resolution ───────────────────────
# Design: plans/benchmark-tier-model-resolution-2026-09-06.md
# Profiles pin "tier/<name>" instead of a concrete model. The proxy resolves
# the alias to the CHEAPEST healthy model meeting the tier's minimum
# benchmarks (model_benchmarks.yaml) plus live fleet gates (provider
# health, garbage demotion, trailing empty-rate). Reuses select_provider()
# per candidate model so resolution logic can NEVER drift from the actual
# walk: whatever the router would do, the resolver sees.
#
# Contract:
#   - concrete model strings are NEVER alias-resolved (escape hatch).
#   - stickiness: one resolution per session (24h TTL) — conversations
#     never switch models mid-flight.
#   - hysteresis: an incumbent is kept unless it fails a gate or a
#     challenger costs < hysteresis_switch_cost_ratio of it.
#   - fallback: empty pool -> tier fallback_model. Never 503, never raise.
#   - kill-switch: <bot dir>/.disable_tier_resolution pins every tier to
#     its fallback_model instantly (30s cache, no restart).

_TIER_PREFIX = "tier/"
_BOT_DIR = os.path.expanduser("~/.hermes/bot")
_TIER_CFG_CACHE: dict[str, Any] = {"mtime": 0, "bench_mtime": 0}
_TIER_STICKINESS: dict[str, tuple[str, float, float]] = {}  # session -> (model, cost, expires)
_TIER_SHADOW_TS: dict[str, float] = {}                       # tier -> last shadow eval
_TIER_KILLSWITCH_TS: dict[str, float] = {"checked": 0.0, "present": False}

_CODING_CLASS_ORDER = {"economy": 0, "solid": 1, "pro": 2}
_TOOL_USE_ORDER = {"ok": 0, "good": 1, "strong": 2}

# Visual/spatial axes (2026-10-06, pr/codex-astra-visual). Ordered levels,
# mirroring scripts/engine/src/task_capabilities.py. An undeclared axis is its
# lowest level (fail-closed), so a model with no measured vision cannot satisfy
# a vision floor.
_AXIS_ORDER = {
    "vision": ("none", "basic", "strong"),
    "spatial": ("none", "basic", "strong"),
    "chart": ("none", "basic", "strong"),
    "schematic": ("none", "basic", "strong"),
    "reasoning": ("none", "basic", "solid", "deep", "strong"),
    "writing": ("none", "basic", "solid", "good", "strong"),
}


def _axis_rank(value, axis: str) -> int:
    order = _AXIS_ORDER[axis]
    v = str(value)
    return order.index(v) if v in order else 0


def _model_call_count(model: str, window_hours: float) -> int:
    """api_calls in the last `window_hours` for `model` (+ its reported_as)."""
    db = os.path.join(_BOT_DIR, "zai_usage.db")
    names = [model]
    try:
        with open(os.path.join(_BOT_DIR, "model_benchmarks.yaml")) as fh:
            pass
    except Exception:
        pass
    try:
        bench = _load_yaml_cached(os.path.join(_BOT_DIR, "model_benchmarks.yaml"),
                                  "bench_mtime") or {}
        names += list(((bench.get("models") or {}).get(model) or {})
                      .get("reported_as") or [])
    except Exception:
        pass
    try:
        conn = sqlite3.connect(db, timeout=5)
        try:
            q = conn.execute(
                "SELECT COUNT(*) FROM api_calls WHERE ts > ? AND model IN (%s)"
                % ",".join("?" * len(names)),
                (time.time() - window_hours * 3600, *names)).fetchone()
        finally:
            conn.close()
        return int(q[0] or 0)
    except Exception:
        return 0


def _model_budget_multiplier(model: str) -> float:
    """Soft price multiplier when a model exceeds its hourly call budget.

    Config: ~/.hermes/bot/model_budget.json {enabled, window_hours,
    kill_switch, models:{<id>:{max_calls_per_hour, penalty}}}. Over budget ->
    `penalty` (default 1000x) so capability tiers route around the model while
    an explicit request can still reach it. Fail-open (1.0) on any read error.
    """
    try:
        with open(os.path.join(_BOT_DIR, "model_budget.json")) as fh:
            cfg = json.load(fh)
        if not cfg.get("enabled", True):
            return 1.0
        ks = cfg.get("kill_switch", ".disable_model_budget")
        if ks and os.path.exists(os.path.join(_BOT_DIR, ks)):
            return 1.0
        spec = (cfg.get("models") or {}).get(model)
        if not isinstance(spec, dict):
            return 1.0
        cap = int(spec.get("max_calls_per_hour", 0) or 0)
        if cap <= 0:
            return 1.0
        window = float(cfg.get("window_hours", 1.0))
        if _model_call_count(model, window) >= cap:
            return float(spec.get("penalty", 1000.0))
    except Exception:
        pass
    return 1.0


def _codex_safe_fallback(tier: dict) -> str:
    """The tier's configured ``fallback_model``, returned verbatim.

    Historically this downgraded a Codex fallback to a cheap vision model when
    the 20% weekly Codex budget cap was spent. That HARD SKIP was removed
    (2026-10-09, wt/openai-lean-hardening) because it contradicted ADR-021
    ("quota is a price, not a lock"): ``_codex_scarcity()`` already prices the
    openai_codex lane continuously (price_skew while plentiful, rising on the
    shared quota curve as the weekly window fills, ``+inf`` only at
    ``hard_cap``). A binary cap on top of that can only mis-price the lane — it
    skipped a lane with 80% of the window still available.

    The kill-switch and empty-pool callers (:3079, :3138, :3192) therefore no
    longer need a budget branch.
    """
    return tier.get("fallback_model") or ""


def _load_yaml_cached(path: str, mtime_key: str) -> Any:
    """Load a YAML file with mtime caching; None if missing/broken."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _TIER_CFG_CACHE.get(mtime_key) == mtime:
        return _TIER_CFG_CACHE.get("cfg_" + mtime_key)
    try:
        with open(path) as f:
            data = yaml.safe_load(f) or {}
    except Exception:
        return None
    _TIER_CFG_CACHE[mtime_key] = mtime
    _TIER_CFG_CACHE["cfg_" + mtime_key] = data
    return data


def _tier_killswitch_active() -> bool:
    """True if the kill-switch file exists (30s cache, fail-closed to the
    LAST known state on errors — operator intent is sticky)."""
    now = time.time()
    if now - _TIER_KILLSWITCH_TS["checked"] < 30:
        return _TIER_KILLSWITCH_TS["present"]
    present = False
    try:
        present = os.path.exists(os.path.join(
            _BOT_DIR, ".disable_tier_resolution"))
    except Exception:
        present = _TIER_KILLSWITCH_TS["present"]
    _TIER_KILLSWITCH_TS["checked"] = now
    _TIER_KILLSWITCH_TS["present"] = present
    return present


def _default_model_fallback() -> str:
    """Registry-derived default model when a caller sends none (Phase M3).

    No model id is hardcoded here: prefer the fleet workhorse tiers' configured
    fallback_model from ``model_tiers.yaml`` (version-controlled, deployed by
    role 29 to ``_BOT_DIR``), then an operator env override. Returns "" when the
    registry is unavailable — callers then fail safe (503 candidate) rather than
    silently route to a stale hardcoded model.
    """
    cfg, _bench = _tier_registry()
    tiers = (cfg or {}).get("tiers") or {}
    for name in ("tier/coding-worker", "tier/worker-heavy", "tier/fleet-3", "tier/manager-min"):
        fb = (tiers.get(name) or {}).get("fallback_model")
        if fb:
            return str(fb)
    return os.environ.get("HERMES_DEFAULT_MODEL", "").strip()


def _tier_registry() -> tuple[dict | None, dict | None]:
    """(tiers config, benchmarks) from the YAML files; (None, None) if the
    tier system is unconfigured — resolver inert, concrete passthrough."""
    cfg = _load_yaml_cached(os.path.join(_BOT_DIR, "model_tiers.yaml"), "mtime")
    bench = _load_yaml_cached(os.path.join(_BOT_DIR, "model_benchmarks.yaml"), "bench_mtime")
    if not isinstance(cfg, dict) or not isinstance(bench, dict):
        return None, None
    return cfg, bench


# ── Model families (D-115) ──────────────────────────────────────────────────
# Cross-family review must NOT be satisfiable by a substituted sibling. The
# authoritative map is config/desired/router/gates.json ("families"), deployed
# to ~/.hermes/bot. Mirrors gate_engine.family() so the router and the governance
# gate agree on "family".
_DEFAULT_FAMILIES = {
    "claude": "anthropic", "deepseek": "deepseek", "gemini": "google",
    "glm": "zhipu", "gpt": "openai", "grok": "xai", "kimi": "moonshot",
    "llama": "meta", "mistral": "mistral", "o1": "openai", "o3": "openai",
    "qwen": "alibaba", "tencent": "tencent", "hy4": "tencent",
}
_FAMILIES_CACHE: dict = {"mtime": 0.0, "map": {}}


def _families_map() -> dict:
    """{prefix -> family} from gates.json (bot copy, else repo); default on miss."""
    repo_gates = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "config", "desired", "router", "gates.json")
    for path in (os.path.join(_BOT_DIR, "gates.json"), repo_gates):
        try:
            st = os.stat(path)
            if _FAMILIES_CACHE.get("mtime") == st.st_mtime and _FAMILIES_CACHE.get("map"):
                return _FAMILIES_CACHE["map"]
            with open(path) as fh:
                data = json.load(fh)
            fams = data.get("families")
            if isinstance(fams, dict) and fams:
                merged = dict(_DEFAULT_FAMILIES)
                merged.update(fams)
                _FAMILIES_CACHE.update(mtime=st.st_mtime, map=merged)
                return merged
        except Exception:
            continue
    return _DEFAULT_FAMILIES


def model_family(model: str) -> str:
    """Map a model id to its LLM family (D-115). Unknown -> its own token.

    Longest-prefix/substring match over the gates.json families; falls back to
    the first token so two distinct unknown families never collapse to one.
    """
    m = (model or "").lower()
    if not m:
        return "unknown"
    fams = _families_map()
    for key in sorted(fams, key=len, reverse=True):
        if m.startswith(key) or f"/{key}" in m or f"-{key}" in m or f":{key}" in m:
            return fams[key]
    return m.replace("/", "-").replace(":", "-").split("-")[0] or "unknown"


def _model_passes_benchmarks(model: str, tier: dict, bench: dict) -> str | None:
    """Return None if model qualifies, else the failing reason. Filters on
    the explicit tier candidate allowlist FIRST (belt-and-suspenders), then
    the benchmark minima."""
    allowed = tier.get("candidates") or []
    if allowed and model not in allowed:
        return "not_in_tier_allowlist"
    m = (bench.get("models") or {}).get(model)
    if not isinstance(m, dict):
        return "no_benchmark_entry"
    if int(m.get("context_window") or 0) < int(tier.get("min_context") or 0):
        return "context_below_min"
    if _CODING_CLASS_ORDER.get(m.get("coding_class"), -1) < \
            _CODING_CLASS_ORDER.get(tier.get("min_coding_class"), 0):
        return "coding_class_below_min"
    if _TOOL_USE_ORDER.get(m.get("tool_use"), -1) < \
            _TOOL_USE_ORDER.get(tier.get("min_tool_use"), 0):
        return "tool_use_below_min"
    # Visual/spatial floors (2026-10-06, pr/codex-astra-visual): honor the
    # min_vision/min_spatial/min_chart/min_schematic keys when present. Absent
    # key -> no floor (backward compatible with the pre-visual tiers).
    for _axis in ("vision", "spatial", "chart", "schematic", "reasoning", "writing"):
        _floor = tier.get("min_" + _axis)
        if _floor and _axis_rank(m.get(_axis, "none"), _axis) < \
                _axis_rank(_floor, _axis):
            return _axis + "_below_min"
    # Numeric benchmark floor (hard minimum-benchmark pin). Missing score is
    # not a pass — unknown/unbenchmarked models are excluded.
    _min_score = tier.get("min_benchmark_score")
    if _min_score is not None:
        _raw_score = m.get("benchmark_score")
        if not isinstance(_raw_score, (int, float)) or isinstance(_raw_score, bool):
            return "benchmark_score_missing"
        if float(_raw_score) < float(_min_score):
            return "benchmark_score_below_min"
    return None


# ── Model-class fallback (2026-10-08, operator request) ─────────────────────
# "Don't depend on any one model id: if every lane for the requested model is
# dead, route a model from the SAME CLASS." The classes already exist —
# model_tiers.yaml's candidate allowlists (coding-worker, worker-heavy,
# manager-min, consultant, ...). When a request's pool prices out (+inf), the
# gateway/zai_proxy calls _resolve_fallback_model; these functions let it pick a
# healthy sibling from the tier(s) that declare the model. Kill switch:
# ~/.hermes/bot/.disable_class_fallback.
def _canon_model(model: str) -> str:
    try:
        return canonicalize_model(model) or model
    except Exception:
        return model


def tiers_containing(model: str) -> list[str]:
    """Tier names whose candidate allowlist includes ``model`` (its class home)."""
    if not model:
        return []
    key = _canon_model(model)
    cfg, _ = _tier_registry()
    if not cfg:
        return []
    out = []
    for name, tier in (cfg.get("tiers") or {}).items():
        if key in ((tier or {}).get("candidates") or []):
            out.append(name)
    return out


def class_fallback_models(model: str, caller_class: str = "internal") -> list[str]:
    """Sibling models from the tier(s) that contain ``model``, cheapest-first.

    Only models that pass the tier's benchmark floors are returned. The caller
    (zai_proxy._resolve_fallback_model) still checks each for a deliverable lane,
    so a dead sibling is skipped. Returns [] on unknown model / unconfigured
    tiers / kill switch — never raises.
    """
    if os.path.exists(os.path.join(_BOT_DIR, ".disable_class_fallback")):
        return []
    if not (_policy_knobs().get("class_fallback") or {}).get("enabled", True):
        return []
    key = _canon_model(model)
    cfg, bench = _tier_registry()
    if not cfg:
        return []
    scored: list[tuple[float, str]] = []
    seen: set[str] = set()
    for tier_name in tiers_containing(key):
        tier = (cfg.get("tiers") or {}).get(tier_name) or {}
        for cand in tier.get("candidates") or []:
            c = _canon_model(cand)
            if not c or c == key or c in seen:
                continue
            seen.add(c)
            try:
                if _model_passes_benchmarks(c, tier, bench) is not None:
                    continue
            except Exception:
                pass
            try:
                cost = _get_effective_cost(c, c, "medium")
            except Exception:
                cost = float("inf")
            scored.append((cost if math.isfinite(cost) else float("inf"), c))
    scored.sort(key=lambda t: t[0])
    return [m for _, m in scored]


def _model_empty_rate(model: str, reported_as: list, window_hours: float,
                      min_samples: int) -> tuple[float, int]:
    """Trailing empty-completion rate for a model across its logged names.
    Fail-open: <min_samples -> rate 0 so the gate passes on thin data
    (canaries pre-qualify NEW cheap models; this gate catches SICK ones)."""
    db_path = os.path.join(_BOT_DIR, "zai_usage.db")
    names = [model] + [n for n in (reported_as or []) if n]
    if not names:
        return 0.0, 0
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            q = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN completion_tokens IS NULL "
                "OR completion_tokens = 0 THEN 1 ELSE 0 END) "
                "FROM api_calls WHERE ts > ? AND status_code = 200 "
                "AND model IN (%s)" % ",".join("?" * len(names)),
                (time.time() - window_hours * 3600, *names))
            row = q.fetchone()
            total = int(row[0] or 0)
            empties = int(row[1] or 0)
        finally:
            conn.close()
    except Exception:
        return 0.0, 0
    return (empties / total if total else 0.0), total


def _tier_log_resolution(mode: str, tier_name: str, resolved: str,
                         reason: str, session_id: str | None,
                         incumbent: str | None, switched: bool,
                         would_cost: float | None, actual_model: str | None,
                         considered: list) -> None:
    """Insert into tier_resolutions (best-effort; never raises)."""
    try:
        db_path = os.path.join(_BOT_DIR, "zai_usage.db")
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS tier_resolutions ("
                "ts REAL NOT NULL, mode TEXT, tier TEXT, resolved_model TEXT,"
                " reason TEXT, session_id TEXT, incumbent TEXT,"
                " switched INTEGER, would_cost REAL, actual_model TEXT,"
                " candidates TEXT)")
            conn.execute(
                "INSERT INTO tier_resolutions (ts, mode, tier, resolved_model,"
                " reason, session_id, incumbent, switched, would_cost,"
                " actual_model, candidates) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), mode, tier_name, resolved, reason, session_id,
                 incumbent, int(switched), would_cost, actual_model,
                 json.dumps(considered)))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


_MODEL_RANKING = None


def _load_model_ranking():
    """Load the router's own shared ranking module (src/model_ranking.py)."""
    global _MODEL_RANKING
    if _MODEL_RANKING is not None:
        return _MODEL_RANKING
    import importlib.util as _ilu
    path = os.path.join(_HERE, "src", "model_ranking.py")
    spec = _ilu.spec_from_file_location("hermes_model_ranking", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = _ilu.module_from_spec(spec)
    sys.modules.setdefault("hermes_model_ranking", mod)
    spec.loader.exec_module(mod)
    _MODEL_RANKING = mod
    return mod


_QUALITY_SELECTION = None


def _load_quality_selection():
    """Load the router's own pure chooser without trusting the ``src`` package.

    The deployed bootstrap prepends MRE paths; a different ``src`` package may
    already be in sys.modules. Filename loading guarantees the code under test
    and the router's declared module are the same object.
    """
    global _QUALITY_SELECTION
    if _QUALITY_SELECTION is not None:
        return _QUALITY_SELECTION
    import importlib.util as _ilu
    path = os.path.join(_HERE, "src", "model_selection.py")
    spec = _ilu.spec_from_file_location("hermes_model_selection", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = _ilu.module_from_spec(spec)
    sys.modules.setdefault("hermes_model_selection", mod)
    spec.loader.exec_module(mod)
    _QUALITY_SELECTION = mod
    return mod


_MODEL_LATENCY_CACHE: dict = {"ts": 0.0, "values": {}}


def _model_latency_stats(model: str, bench: dict,
                        lane: str | None = None) -> tuple[float | None, int]:
    """Median ms per 1k completion tokens for a model/lane (10-minute cache).

    Uses only calls with actual content completion (successes, or older rows
    without a finish marker/truncated length). With *lane*, samples are limited
    to that provider. No lane-specific samples means no guardable evidence and
    a fail-open ``(None, 0)`` rather than mixing differently performing lanes.
    """
    now = time.time()
    names = tuple([model] + [n for n in (
        ((bench.get("models") or {}).get(model) or {}).get("reported_as") or [])
        if n])
    cache_key = (names, lane)
    if now - _MODEL_LATENCY_CACHE["ts"] > 600:
        _MODEL_LATENCY_CACHE["values"] = {}
        _MODEL_LATENCY_CACHE["ts"] = now
    if cache_key in _MODEL_LATENCY_CACHE["values"]:
        return _MODEL_LATENCY_CACHE["values"][cache_key]
    result: tuple[float | None, int] = (None, 0)
    try:
        median_latency_per_1k_output = getattr(
            _load_quality_selection(), "median_latency_per_1k_output")
        conn = sqlite3.connect(os.path.join(_BOT_DIR, "zai_usage.db"), timeout=5)
        try:
            sql = (
                "SELECT duration_ms, completion_tokens FROM api_calls "
                "WHERE ts > ? AND status_code = 200 AND completion_tokens > 0 "
                "AND duration_ms > 0 AND model IN (%s) "
                "AND (finish_reason IS NULL OR finish_reason != 'length')"
                % ",".join("?" * len(names))
            )
            params: list = [now - 7 * 86400, *names]
            if lane:
                sql += " AND key_name = ?"
                params.append(lane)
            sql += " ORDER BY ts DESC LIMIT 500"
            q = conn.execute(sql, params)
            rows = [(int(r[0]), int(r[1])) for r in q.fetchall()]
        finally:
            conn.close()
        result = median_latency_per_1k_output(rows)
    except Exception:
        pass
    _MODEL_LATENCY_CACHE["values"][cache_key] = result
    return result


def _should_keep_sticky(incumbent: str, best_model: str, reason: str,
                        best_cost: float, incumbent_cost: float,
                        ratio: float) -> bool:
    """Sticky-session acceptance under quality/latency policies.

    A strict better+cheaper upgrade and a hard manager latency downgrade bypass
    the cost-only hysteresis band; otherwise the incumbent stays while the
    challenger is not decisively cheaper.
    """
    if best_model and best_model != incumbent and reason in (
            "better_cheaper", "latency_budget"):
        return False
    return (not best_model) or (best_cost >= ratio * incumbent_cost)


def _tier_resolve_uncached(tier_name: str) -> tuple[str, str, float, list]:
    """Pure resolution: deterministic shared ranking for a tier (no
    stickiness/hysteresis). Returns (model, reason, best_cost, considered).

    Shared policy (model_ranking): hard benchmark/health gates, snapshot
    dominance (e.g. 1214 supersedes 1017 within cost tolerance), equal-cost
    higher-quality tie-break, then the tier's declared objective (listed /
    quality_cost / cheapest). Missing numeric quality scores are never imputed.
    """
    cfg, bench = _tier_registry()
    if cfg is None:
        return "", "tier_system_unconfigured", float("inf"), []
    tier = (cfg.get("tiers") or {}).get(tier_name)
    if not isinstance(tier, dict):
        return "", "unknown_tier", float("inf"), []
    if _tier_killswitch_active():
        return (_codex_safe_fallback(tier), "killswitch_active",
                float("inf"), [])
    # Runtime kill-switches: when the flat router is hard-disabled
    # (.disable_flat_router) or emergency ollama-only is active, NEVER
    # consult select_provider — resolve straight to the configured pin so
    # tier machinery cannot violate the emergency dispatch contract.
    try:
        if os.path.exists(os.path.join(_BOT_DIR, ".emergency_ollama_only")) \
                or os.path.exists(os.path.join(_BOT_DIR, ".disable_flat_router")):
            return (tier.get("fallback_model") or "",
                    "flat_router_disabled", float("inf"), [])
    except Exception:
        pass
    window_h = float(cfg.get("empty_rate_window_hours") or 6)
    min_s = int(cfg.get("empty_rate_min_samples") or 50)
    max_rate = float(tier.get("max_empty_rate") or 0.01)
    # F5 (D-128): the Codex reserve exemption is request-class bound — only a
    # spatial/visual tier prices its OpenAI candidate exempt from the backoff.
    spatial = _tier_is_spatial(tier)

    considered: list[dict] = []
    priced: list[dict] = []
    resolution_mode = str(tier.get("resolution") or "")
    # Fast rollback: preserve operator ordering across quality/latency tiers
    # without restarting the proxy. The broader .disable_tier_resolution still
    # pins the configured fallback model before this point.
    try:
        if (resolution_mode == "quality_cost"
                and os.path.exists(os.path.join(
                    _BOT_DIR, ".disable_quality_selection"))):
            resolution_mode = "listed"
    except Exception:
        pass
    quality_mode = resolution_mode == "quality_cost"
    latency_sensitive = bool(tier.get("latency_sensitive", False))
    latency_budget = tier.get("max_latency_ms_per_1k_output")
    latency_min = int(tier.get("latency_min_samples") or 5)
    try:
        mr = _load_model_ranking()
    except Exception:
        mr = None

    for model in tier.get("candidates") or []:
        fail = _model_passes_benchmarks(model, tier, bench)
        if fail:
            considered.append({"model": model, "rejected": fail})
            continue
        rate, n = _model_empty_rate(
            model, ((bench.get("models") or {}).get(model) or {})
            .get("reported_as"), window_h, min_s)
        if n >= min_s and rate > max_rate:
            considered.append({"model": model, "rejected": "empty_rate",
                               "empty_rate": round(rate, 4), "n": n})
            continue
        # Reuse the router itself: cheapest-first candidates for THIS model.
        cands = select_provider(model, task_type="coding", spatial=spatial)
        deliverable = _deliverable_lanes(cands)
        if not deliverable:
            # Distinguish "no lane at all" (empty pool / fallback sentinel) from
            # "lanes exist but none can be dialed" (ghost no-key lane, +inf, no
            # dispatch arm) so the resolver deterministically moves on to a
            # deliverable candidate instead of pinning the tier to a dead model.
            if not cands or getattr(cands[0], "name", "fallback") == "fallback":
                considered.append({"model": model,
                                   "rejected": "no_healthy_provider"})
            else:
                considered.append({"model": model,
                                   "rejected": "no_deliverable_lane"})
            continue
        cost = deliverable[0].effective_cost
        _max_cost = tier.get("max_cost_per_m")
        if _max_cost is not None:
            try:
                if float(cost) > float(_max_cost):
                    considered.append({"model": model, "cost": round(cost, 6),
                                       "via": deliverable[0].name,
                                       "rejected": "cost_above_max"})
                    continue
            except (TypeError, ValueError):
                pass
        ce = {"model": model, "cost": round(cost, 6),
              "via": deliverable[0].name}
        considered.append(ce)
        c = {
            "model": model,
            "cost_per_m": float(cost),
            "via": deliverable[0].name,
            "tier_order": len(priced),
        }
        if quality_mode:
            latency, latency_n = (
                _model_latency_stats(model, bench, lane=deliverable[0].name)
                if latency_sensitive else (None, 0))
            c["latency_ms_per_1k_output"] = latency
            c["latency_samples"] = int(latency_n)
        priced.append(c)

    if not priced:
        if str(tier.get("fallback_policy") or "") == "fail_closed":
            return "", "empty_pool_fail_closed", float("inf"), considered
        return (_codex_safe_fallback(tier), "empty_pool_fallback",
                float("inf"), considered)

    # Snapshot dominance (e.g. 1214 over 1017) before any objective.
    original_priced = list(priced)
    try:
        dominance_tol = float(cfg.get("dominance_cost_tolerance") or 0.05)
    except (TypeError, ValueError):
        dominance_tol = 0.05
    dropped: dict[str, str] = {}
    if mr is not None:
        try:
            priced, dropped = mr.apply_snapshot_dominance_with_dropped(
                priced, bench=bench, tolerance=dominance_tol,
                cost_key="cost_per_m")
        except Exception:
            dropped = {}
    if not priced:
        priced = original_priced
        dropped = {}
    for model, successor in dropped.items():
        for ce in considered:
            if ce.get("model") == model and not ce.get("rejected"):
                ce["rejected"] = "snapshot_dominated"
                ce["dominated_by"] = successor
                ce.pop("chosen", None)

    # Attach numeric quality + bang-for-buck/headroom metrics for logging and
    # tie-breaking. Missing numeric scores leave these fields None/empty.
    if mr is not None:
        try:
            floor = mr.tier_floor_levels(tier)
            priced = mr.attach_metrics(priced, bench=bench, floor=floor,
                                       focus_axes=None, cost_key="cost_per_m")
            cmap = {c["model"]: c for c in priced}
            for ce in considered:
                c = cmap.get(ce.get("model"))
                if c is None:
                    continue
                for key in ("quality_score", "quality_axes", "bang_for_buck",
                            "headroom_per_dollar", "composite_efficiency",
                            "efficiency_available", "quality_meta"):
                    if key in c:
                        ce[key] = c.get(key)
        except Exception:
            pass

    def finish(model: str, reason: str, cost: float):
        if mr is not None and model:
            try:
                warns = mr.superseded_warnings(
                    model, original_priced, bench=bench,
                    tolerance=dominance_tol, cost_key="cost_per_m")
                if warns:
                    for ce in considered:
                        if ce.get("model") == model:
                            ce["superseded_warning"] = warns
            except Exception:
                pass
        for ce in considered:
            if ce.get("model") == model:
                ce["chosen"] = reason
        return model, reason, float(cost), considered

    # Capability-priority tiers: take FIRST qualifying candidate in list order
    # (after snapshot dominance pruning) instead of the cheapest.
    if resolution_mode == "listed":
        c = priced[0]
        return finish(c["model"], "listed_priority", c["cost_per_m"])

    if quality_mode:
        decision = None
        try:
            Choice = getattr(_load_quality_selection(), "Choice")
            select_quality_cost = getattr(
                _load_quality_selection(), "select_quality_cost")
            choices = []
            bench_models = bench.get("models") or {}
            for c in priced:
                raw_score = (bench_models.get(c["model"]) or {}).get(
                    "benchmark_score")
                qscore = (float(raw_score)
                          if isinstance(raw_score, (int, float))
                          and math.isfinite(float(raw_score)) else None)
                choices.append(Choice(
                    model=c["model"], effective_cost=float(c["cost_per_m"]),
                    benchmark_score=qscore,
                    latency_ms_per_1k_output=c.get("latency_ms_per_1k_output"),
                    latency_samples=int(c.get("latency_samples") or 0)))
            decision = select_quality_cost(
                choices,
                latency_sensitive=latency_sensitive,
                max_latency_ms_per_1k_output=(
                    float(latency_budget) if latency_budget is not None else None),
                latency_min_samples=latency_min)
        except Exception:
            decision = None
        if decision is not None and decision.choice is not None:
            chosen = decision.choice
            return finish(chosen.model, decision.reason, chosen.effective_cost)
        # Preserve the previous fail-safe: keep the first priced candidate and
        # mark quality_selection_error when the chooser is unavailable.
        model = priced[0]["model"]
        return finish(model, "quality_selection_error", priced[0]["cost_per_m"])

    chosen = priced[0]
    mr_reason = None
    if mr is not None:
        try:
            sel_cfg = {"selection": {
                "economy_upgrade_max_premium": float(
                    cfg.get("economy_upgrade_max_premium", 0.02)),
            }}
            _chosen, mr_reason = mr.select_candidate(
                priced, {"band": "economy", "tier_order_first": False},
                sel_cfg)
            if _chosen is not None:
                chosen = _chosen
        except Exception:
            pass
    else:
        for c in priced[1:]:
            if c["cost_per_m"] < chosen["cost_per_m"]:
                chosen = c
    reason = "cheapest_qualified"
    if dropped and chosen["model"] in set(dropped.values()):
        reason = "dominance"
    elif mr_reason == "equal_cost_higher_score":
        reason = "equal_cost_higher_score"
    elif mr_reason == "economy_near_cost_upgrade":
        reason = "economy_near_cost_upgrade"
    return finish(chosen["model"], reason, chosen["cost_per_m"])

def resolve_tier(model: str, session_id: str | None = None) -> tuple[str, str]:
    """Resolve a model string. tier/* aliases resolve per the contract
    (stickiness + hysteresis + fallback); concrete strings pass through
    untouched. Returns (resolved_model, reason). Never raises."""
    try:
        if not isinstance(model, str) or not model.startswith(_TIER_PREFIX):
            return model, "concrete_passthrough"
        cfg, _bench = _tier_registry()
        if cfg is None:
            return model, "tier_system_unconfigured"
        ttl_s = float(cfg.get("stickiness_ttl_hours") or 24) * 3600
        ratio = float(cfg.get("hysteresis_switch_cost_ratio") or 0.75)
        max_sessions = int(cfg.get("stickiness_max_sessions") or 10000)

        key = session_id or "__sessionless__"
        now = time.time()
        tier = (cfg.get("tiers") or {}).get(model)
        # Kill-switch takes precedence over stickiness: operator intent is
        # "pin to fallback_model NOW" — including in-flight sticky sessions.
        if _tier_killswitch_active():
            fallback = (tier or {}).get("fallback_model") or ""
            _tier_log_resolution("live", model, fallback,
                                 "killswitch_active", key, None, False,
                                 None, None, [])
            _TIER_STICKINESS.pop(key, None)
            return fallback or model, "killswitch_active"
        incumbent = _TIER_STICKINESS.get(key)
        if incumbent:
            in_model, in_cost, expires = incumbent
            if now < expires:
                # Re-validate: is the incumbent still healthy & cheap enough?
                cands = select_provider(in_model, task_type="coding")
                still_ok = bool(_deliverable_lanes(cands))
                best_model, reason, best_cost, considered = \
                    _tier_resolve_uncached(model)
                if still_ok and _should_keep_sticky(
                        in_model, best_model, reason, best_cost, in_cost, ratio):
                    _tier_log_resolution(
                        "live", model, in_model, "sticky_kept", key,
                        in_model, False, in_cost, None, considered)
                    return in_model, "sticky"
                if not best_model:
                    if str((tier or {}).get("fallback_policy") or "") == "fail_closed":
                        _tier_log_resolution(
                            "live", model, "", reason, key, in_model, True,
                            None, None, considered)
                        return model, reason
                    # No challenger at all AND incumbent unhealthy? Fall back
                    # to the configured pin (last known good) rather than
                    # caching a dead model.
                    _tier_log_resolution(
                        "live", model, tier.get("fallback_model") or "",
                        "empty_pool_fallback", key, in_model, True,
                        None, None, considered)
                    return (tier.get("fallback_model") or model,
                            "empty_pool_fallback")
                _tier_log_resolution(
                    "live", model, best_model, reason, key, in_model, True,
                    best_cost, None, considered)
                _TIER_STICKINESS[key] = (best_model, best_cost, now + ttl_s)
                return best_model, "re_resolved_switched"

        best_model, reason, best_cost, considered = _tier_resolve_uncached(model)
        if not best_model:
            # Nothing resolved (unknown tier / unconfigured / empty
            # fallback): pass the alias through, never cache it.
            return model, reason
        # Evict oldest stickiness entries when over cap (cheap FIFO —
        # sessions are transient; correctness only needs liveness).
        if len(_TIER_STICKINESS) >= max_sessions:
            for k in list(_TIER_STICKINESS)[:max(1, max_sessions // 10)]:
                _TIER_STICKINESS.pop(k, None)
        _TIER_STICKINESS[key] = (best_model, best_cost, now + ttl_s)
        _tier_log_resolution("live", model, best_model, reason, key,
                             incumbent[0] if incumbent else None,
                             bool(incumbent), best_cost, None, considered)
        return best_model, reason
    except Exception:
        # Never break a request on resolver failure: pass the alias through
        # untouched (fails exactly like an unknown concrete model would).
        return model, "resolver_error"


# ── Tier model-level fallback on provider exhaustion (t_e37882b5) ───────────
# A tier/* request resolves ONCE per session (stickiness) to candidate #1.
# When that model's provider LANES all drain mid-session the request used to
# return EXHAUSTED even though a sibling tier candidate was healthy and
# serving — measured 2026-10-02: six workers died on their first call with a
# 503 while the tier's own fallback_model answered 200 on a direct probe
# seconds later. `resolve_tier` only ever yields ONE model, so the HTTP
# candidate walk never saw the tier's other candidates.
#
# `tier_fallback_lanes` exposes those remaining candidates as extra provider
# lanes. The caller appends them AFTER the primary model's lanes, so:
#   * a HEALTHY incumbent is never switched (the walk serves a primary lane
#     first — prompt caching is sacred), and
#   * an exhausted incumbent fails over to a healthy sibling instead of 503.
# The gates are identical to `_tier_resolve_uncached` (explicit candidate
# allowlist, benchmark minima, trailing empty-rate) plus the live lane gates
# already inside `select_provider()`.
_TIER_FALLBACK_MAX_MODELS = 3


def tier_fallback_lanes(tier_alias: str, primary_model: str,
                        caller_class: str = "internal") -> list:
    """Extra, LOWER-priority provider lanes for a tier-resolved request.

    Returns a (possibly empty) list of ProviderCandidate objects for the
    tier's REMAINING qualified candidates, cheapest-first, excluding the model
    the tier already resolved to. Each lane is tagged with
    ``_tier_fallback_model`` / ``_tier_fallback_alias`` so the HTTP layer can
    LOG the model switch — a silent switch is worse than a 503.

    Returns ``[]`` (leaving the caller's EXHAUSTED/503 semantics untouched)
    when the registry/tier is unavailable, a kill-switch is active, no other
    candidate passes the gates, or no other candidate has a deliverable lane.
    Never raises.
    """
    try:
        cfg, bench = _tier_registry()
        if not isinstance(cfg, dict) or not isinstance(bench, dict):
            return []
        tier = (cfg.get("tiers") or {}).get(tier_alias)
        if not isinstance(tier, dict):
            return []
        # Kill-switch = "pin to fallback_model NOW"; the emergency runtime
        # switches pin too. Widening the pool would violate all of them.
        if _tier_killswitch_active():
            return []
        try:
            if os.path.exists(os.path.join(_BOT_DIR, ".emergency_ollama_only")) \
                    or os.path.exists(os.path.join(_BOT_DIR, ".disable_flat_router")):
                return []
        except Exception:
            pass

        primary = canonicalize_model(primary_model) or primary_model
        window_h = float(cfg.get("empty_rate_window_hours") or 6)
        min_s = int(cfg.get("empty_rate_min_samples") or 50)
        max_rate = float(tier.get("max_empty_rate") or 0.01)

        ranked_cands: list[dict] = []
        for order, model in enumerate(tier.get("candidates") or []):
            if not model:
                continue
            if (canonicalize_model(model) or model) == primary:
                continue
            if _model_passes_benchmarks(model, tier, bench):
                continue
            rate, n = _model_empty_rate(
                model, ((bench.get("models") or {}).get(model) or {})
                .get("reported_as"), window_h, min_s)
            if n >= min_s and rate > max_rate:
                continue
            try:
                cands = select_provider(
                    model, task_type="coding", caller_class=caller_class)
            except Exception:
                continue
            deliverable = _deliverable_lanes(cands)
            if not deliverable:
                continue
            ranked_cands.append({
                "model": model,
                "cost_per_m": float(deliverable[0].effective_cost),
                "tier_order": order,
                "_deliverable": deliverable,
            })

        try:
            mr = _load_model_ranking()
        except Exception:
            mr = None
        if mr is not None and ranked_cands:
            try:
                try:
                    tol = float(cfg.get("dominance_cost_tolerance") or 0.05)
                except (TypeError, ValueError):
                    tol = 0.05
                ranked_cands, _dropped = \
                    mr.apply_snapshot_dominance_with_dropped(
                        ranked_cands, bench=bench, tolerance=tol,
                        cost_key="cost_per_m")
                ranked_cands = mr.attach_metrics(
                    ranked_cands, bench=bench,
                    floor=mr.tier_floor_levels(tier), cost_key="cost_per_m")
                ranked_cands.sort(key=lambda c: (
                    c["cost_per_m"],
                    -(c.get("quality_score") if c.get("quality_score")
                      is not None else 0),
                    c.get("tier_order", 999),
                    c.get("model") or ""))
            except Exception:
                ranked_cands.sort(key=lambda c: (
                    c["cost_per_m"], c.get("tier_order", 999),
                    c.get("model") or ""))
        else:
            ranked_cands.sort(key=lambda c: (
                c["cost_per_m"], c.get("tier_order", 999),
                c.get("model") or ""))
        lanes: list = []
        for rc in ranked_cands[:_TIER_FALLBACK_MAX_MODELS]:
            model = rc["model"]
            for c in rc["_deliverable"]:
                try:
                    c._tier_fallback_model = model
                    c._tier_fallback_alias = tier_alias
                except Exception:
                    pass
                lanes.append(c)
        return lanes
    except Exception:
        # Never break a request on fallback-arming failure: the caller's
        # existing 503 semantics apply unchanged.
        return []


def shadow_tier_evaluate(actual_model: str | None,
                         session_id: str | None = None) -> None:
    """SHADOW mode: for each tier, log what WOULD have been resolved, at a
    per-tier rate limit — zero effect on routing. Precedent: the pressure
    FSM shadow hook (S2b, t_4dfaf0d5). Never raises."""
    try:
        cfg, _bench = _tier_registry()
        if cfg is None:
            return
        if str(cfg.get("mode") or "shadow") != "shadow":
            return  # live mode: real resolutions are logged by resolve_tier
        min_interval = float(cfg.get("shadow_min_interval_seconds") or 300)
        now = time.time()
        for tier_name in (cfg.get("tiers") or {}):
            if now - _TIER_SHADOW_TS.get(tier_name, 0.0) < min_interval:
                continue
            _TIER_SHADOW_TS[tier_name] = now
            best_model, reason, best_cost, considered = \
                _tier_resolve_uncached(tier_name)
            _tier_log_resolution(
                "shadow", tier_name, best_model, reason, session_id,
                None, False, best_cost, actual_model, considered)
    except Exception:
        pass


def _resolve_model_for_provider(name: str, model: str) -> str:
    """Resolve the model name to send to a specific provider.

    Uses _PROVIDER_MODEL_NAMES from zai_proxy for translation.
    Falls back to the original model name if no mapping exists.

    ALIAS-AWARE (2026-08-27, FR-2): the registry now stores canonical SHORT
    IDs (e.g. "deepseek-v4-flash"), but _PROVIDER_MODEL_NAMES is keyed by the
    SLASHED canonical form (e.g. "deepseek/deepseek-v4-flash"). We try the
    exact key first, then the canonicalized (slashed) form, so a short-ID
    lookup still resolves to the provider-native name instead of being sent
    verbatim (which would 400 on deepinfra). We do NOT re-key zai_proxy's map
    — that would break rollback consumers at zai_proxy.py:4517,4784,4951,
    5153,5273-5355.
    """
    try:
        model_names = _resolve("_PROVIDER_MODEL_NAMES")
        if model_names is not None:
            mapping = model_names.get(name, {})
            if model in mapping:
                return mapping[model]
            # Alias-aware fallback: try the canonicalized (slashed) form.
            canonical = canonicalize_model(model)
            if canonical != model and canonical in mapping:
                return mapping[canonical]
    except Exception:
        pass
    return model


# ── Shadow logging — records the comparison for observability ───────────────

_CREATE_SHADOW_TABLE_SQL = """\
CREATE TABLE IF NOT EXISTS routing_shadow_decisions (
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
    pressure_provider TEXT,
    pressure_model TEXT,
    pressure_cost REAL,
    actual_cost REAL,
    divergence REAL,
    is_429 INTEGER DEFAULT 0,
    paid_provider INTEGER DEFAULT 0,
    requested_model TEXT,
    per_model_base_rate REAL,
    per_model_source TEXT,
    quota_regime TEXT
);
"""

_CREATE_FLAT_ROUTER_SHADOW_SQL = """\
CREATE TABLE IF NOT EXISTS flat_router_shadow_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    best_key_choice TEXT,
    flat_router_top TEXT,
    flat_router_top_cost REAL,
    agreement INTEGER,
    model TEXT,
    candidate_list TEXT
);
"""


def _log_flat_router_shadow(
    db_path: str | None = None,
    best_key_choice: str | None = None,
    candidates: list[ProviderCandidate] | None = None,
    model: str | None = None,
) -> None:
    """Log a flat router shadow comparison to the DB.

    Records:
      - timestamp
      - best_key choice
      - select_provider top candidate
      - agreement (yes=1/no=0)
      - full candidate list with prices (JSON)

    Uses a separate table 'flat_router_shadow_decisions' so it doesn't
    interfere with the existing shadow logging. Falls back to the existing
    'routing_shadow_decisions' table if db_path is the production DB.

    Never raises — logging must not break the hot path.
    """
    try:
        if db_path is None:
            db_path = os.path.expanduser("~/.hermes/bot/zai_usage.db")

        if candidates is None:
            candidates = []

        top = candidates[0] if candidates else None
        top_name = top.name if top else None
        top_cost = top.effective_cost if top else None

        # Agreement: does best_key's choice match the flat router's top pick?
        # Normalize names: "zai_friend" == "friend", "zai_ours" == "ours"
        bk_norm = best_key_choice
        if bk_norm == "ours":
            bk_norm = "ours"
        elif bk_norm == "friend":
            bk_norm = "friend"

        top_norm = top_name
        if top_norm == "zai_ours":
            top_norm = "ours"
        elif top_norm == "zai_friend":
            top_norm = "friend"

        agreement = 1 if bk_norm == top_norm else 0

        # Serialize candidate list
        candidate_list = json.dumps([
            {
                "name": c.name,
                "model": c.model,
                "effective_cost": c.effective_cost if not math.isinf(c.effective_cost) else None,
                "reason": c.reason[:200] if c.reason else "",
            }
            for c in candidates
        ], default=str)

        conn = sqlite3.connect(db_path, timeout=5)
        conn.execute(_CREATE_FLAT_ROUTER_SHADOW_SQL)
        conn.execute(
            "INSERT INTO flat_router_shadow_decisions "
            "(ts, best_key_choice, flat_router_top, flat_router_top_cost, "
            " agreement, model, candidate_list) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), best_key_choice, top_name, top_cost,
             agreement, model, candidate_list)
        )
        conn.commit()
        conn.close()
    except Exception:
        pass  # Never raise


# ── Shadow hook — called from _proxy() after best_key() decision ────────────

def shadow_compare(best_key_choice: str | None, model: str | None) -> None:
    """Run select_provider() in shadow and log the comparison.

    Called after best_key() makes its decision. Runs select_provider()
    with the same model and logs what it WOULD have chosen alongside
    the best_key() pick. Never raises — shadow mode must not break production.
    """
    try:
        candidates = select_provider(model=model)
        _log_flat_router_shadow(
            best_key_choice=best_key_choice,
            candidates=candidates,
            model=model,
        )
    except Exception:
        pass  # Shadow mode never blocks production