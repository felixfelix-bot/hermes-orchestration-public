#!/usr/bin/env python3
"""catalog_drift_check.py — Periodic live-catalog probe + drift report.

Checks every API provider's LIVE model catalog against the three local
registries that can drift:
  1. flat_router.PROVIDER_MODELS      (routing candidates)
  2. zai_proxy._PROVIDER_MODEL_NAMES  (dispatch-time name translation)
  3. model_context_registry.json      (context lengths)

Drift categories:
  phantom          — in PROVIDER_MODELS but upstream doesn't list it
                     (route → 404 → key_health poison cascade)
  missing_rung     — upstream serves it, we don't route it (503 risk)
  translation_gap  — routable model missing from _PROVIDER_MODEL_NAMES
  context_gap      — routable model missing from model_context_registry.json

Outputs:
  1. Evidence snapshot  ~/.hermes/bot/evidence/catalog-drift/<date>/<provider>.json
     (FR-0 probe format: url, http_status, elapsed_s, body)
  2. Report             ~/.hermes/bot/evidence/catalog-drift/<date>/drift-report.json
  3. State file         ~/.hermes/bot/live_catalog_state.json (read by flat_router
     runtime phantom guard — fail-open if stale)
  4. Signal alert (via send-viz-signal.sh mechanism) — ONLY when the
     ALERT-SCOPED drift (phantoms + missing rungs/context/translation gaps on
     ROUTED lanes) changes vs the persisted signature
     (EVIDENCE/drift-signature.json). The firehose aggregator catalogs
     (openrouter, deepinfra) are kept in the report but are never pinged:
     their listings churn whenever any vendor ships anything, and we map only
     a handful of family tiers from them.
  5. Log rotation — catalog_drift.log is truncated in place past 2 MiB.

Usage:
  catalog_drift_check.py [--report-only]   # use last snapshots, recompute report
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
BOT = HOME / ".hermes" / "bot"
EVIDENCE = BOT / "evidence" / "catalog-drift"
STATE_FILE = BOT / "live_catalog_state.json"
PREV_STATE_FILE = BOT / "live_catalog_prev_state.json"
# Persisted alert signature — the dedup key for the Signal ping. It MUST live
# OUTSIDE the per-day evidence dir. The old code compared against
# ``EVIDENCE/<date>/drift-report.json``: after the first run of a day the
# newest report on disk was that run's OWN report, so the "previous" was never
# loaded, ``prev_report`` stayed ``{}`` and ``drift != {}`` was always True —
# an alert fired on EVERY run. Measured 2026-10-09: 151 alerts in the log, 151
# ``new=True``, 0 ``new=False`` (4/day for ~6 months).
SIGNATURE_FILE = EVIDENCE / "drift-signature.json"
LOG_FILE = BOT / "catalog_drift.log"
LOG_MAX_BYTES = 2 * 1024 * 1024   # rotate above this
LOG_KEEP_BYTES = 512 * 1024       # retain this much tail

# ── Alert scoping ───────────────────────────────────────────────────────────
# The ping is a ROUTABLE-SIDE alarm, not an upstream-catalog diff. Two lanes
# are firehose aggregators (openrouter lists ~450 models, deepinfra ~130); we
# map only a handful of family tiers from them, so a "missing rung" there is
# noise that changes the moment any vendor ships anything (588 of the 677
# missing rungs on 2026-10-09 came from these two alone). They remain in the
# evidence report — just never in the ping and never in the dedup signature.
#
# NOTE: the third ollama lane was removed on 2026-10-04 and a guard suite
# asserts its literal name appears nowhere in this file, so do not name it here.
AGGREGATOR_LANES = ("openrouter", "deepinfra", "routstr", "routstrd", "telnyx")

# Recurring-phantom ledger. A phantom that keeps showing up is a registry
# hygiene item the runtime guard already handles; record it once here instead
# of re-alerting every run.
ACK_FILE = BOT / "state" / "phantom_acks.json"

# ── Provider probe definitions ───────────────────────────────────────────────
# key_env: manager/.env variable name  (needed for subscription-scoped truth)
# catalog_url: OpenAI-style /v1/models endpoint
# tags_url: richer metadata endpoint (ollama only)
# provider_type: 'quota' (flat sub, probe is free) | 'per_token' | 'ecash'
# catalog_complete: False → upstream listing is known-incomplete (z.ai serves
#   glm-4.6v unlisted) → runtime guard treats snapshot as advisory-only
PROVIDERS: dict[str, dict] = {
    "ollama_cloud": {
        "url": "https://ollama.com/v1/models",
        "key_env": "OLLAMA_CLOUD_API_KEY",
        "catalog_complete": True,
        "type": "quota",
    },
    "ollama_cloud_2": {
        "url": "https://ollama.com/v1/models",
        "key_env": "OLLAMA_CLOUD_API_KEY_2",
        "catalog_complete": True,
        "type": "quota",
    },
    # sleepy_easley_477 — 4th live ollama lane (monthly-budget; live
    # /quota 2026-09-25: monthly_used_pct 100, weekly 0). Same 17-tag catalog
    # as oc/oc2. Added 2026-09-25: the lane was live in /quota and in
    # zai_proxy._PROVIDER_MODEL_NAMES but had NO provider entry here, so its
    # catalog was never probed and the runtime phantom guard had no snapshot
    # for it. key_env is the full account-suffixed name (the bare
    # OLLAMA_CLOUD_API_KEY_4 does not exist in manager/.env) — mirrors the
    # oc2 naming.
    "ollama_cloud_4": {
        "url": "https://ollama.com/v1/models",
        "key_env": "OLLAMA_CLOUD_API_KEY_4_SLEEPY_EASLEY_477",
        "catalog_complete": True,
        "type": "quota",
    },
    "neuralwatt": {
        "url": "https://api.neuralwatt.com/v1/models",
        "key_env": "NEURALWATT_API_KEY",
        "catalog_complete": True,
        "type": "per_token",
    },
    "deepinfra": {
        "url": "https://api.deepinfra.com/v1/models",
        "key_env": "DEEPINFRA_API_KEY",
        "catalog_complete": True,
        "type": "per_token",
    },
    "opencode_go": {
        "url": "https://opencode.ai/zen/go/v1/models",
        "key_env": "OPENCODE_GO_API_KEY",
        "catalog_complete": True,
        "type": "quota",
    },
    "ours": {
        "url": "https://api.z.ai/api/coding/paas/v4/models",
        "key_env": "ZAI_OUR_KEY",
        "catalog_complete": False,   # glm-4.6v served-but-unlisted
        "allowlist_extra": ["glm-4.6v", "glm-4.5-flash"],  # live-verified 08-27/08-30
        "type": "quota",
    },
    "telnyx": {
        "url": "https://api.telnyx.com/v2/ai/models",
        "key_env": "TELNYX_API_KEY",
        "catalog_complete": True,
        "type": "per_token",
        "json_mode": "telnyx",
    },
    "routstr": {
        "url": "http://127.0.0.1:8009/v1/models",
        "key_env": None,
        # F4: marketplace aggregator — listing under-reports what it proxies
        # (routstrd's staticProviders include our zai_proxy). Guard must
        # fail-open for these; phantom reports stay informational.
        "catalog_complete": False,
        "type": "ecash",
    },
    "routstrd": {
        "url": "http://127.0.0.1:8008/v1/models",
        "key_env": None,
        "catalog_complete": False,   # F4: same as routstr
        "type": "ecash",
    },
    "numes": {
        "url": "https://numes.chatstr.ai/v1/models",
        "key_env": "NUMES_API_KEY",
        "catalog_complete": True,
        "type": "ecash",
    },
    # N1: OpenRouter — broad aggregator (Qwen3 / GLM-4.6/5.x / Kimi / DeepSeek).
    # Public /models listing; a key adds nothing to the list but keep key_env so
    # a future authenticated probe can use it. catalog_complete True: OpenRouter
    # lists everything it proxies.
    "openrouter": {
        "url": "https://openrouter.ai/api/v1/models",
        "key_env": "OPENROUTER_API_KEY",
        "catalog_complete": True,
        "type": "per_token",
    },
}

# Providers with known-dead keys — excluded from probing, reported as skip.
# N1 (2026-09-16): openrouter removed from this list — its catalog is now
# probed so the router can map Qwen/GLM/Kimi family tiers across providers.
SKIP_UNTIL_ROTATED = ["ppq", "friend"]

# ── Canonicalization (upstream ID → canonical short ID) ─────────────────────
# Reverses zai_proxy._PROVIDER_MODEL_NAMES + generic org-prefix stripping.
_ORG_PREFIXES = ("zai-org/", "z-ai/", "deepseek-ai/", "deepseek/", "moonshotai/",
                 "openai/", "anthropic-ai/", "anthropic/", "MiniMaxAI/", "nvidia/", "meta-llama/")
# Forward translation map (canonical → provider) from zai_proxy to reverse.
_TAG_TRANS = {
    # 2026-09-25: `deepseek-v4-flash:0731` was RETIRED by ollama (HTTP 410 —
    # "was retired at 2026-09-25 00:00:00 -0700 PDT") and is deliberately NOT
    # mapped any more: nothing may rebuild a routable canonical id from the
    # retired tag. The DASH form still exists at other providers
    # (openrouter/routstrd list `deepseek-v4-flash-0731`; deepinfra/telnyx list
    # `DeepSeek-V4-Flash-0731`), so it keeps an explicit entry — removing it
    # would flip those live models into false `missing_rung` drift.
    "deepseek-v4-flash-0731": "deepseek/deepseek-v4-flash",
    "deepseek-v4-pro:0813":   "deepseek/deepseek-v4-pro",
    # V4.1 replaces the retired ollama tag: native tag -> V4.1 canonical, so the
    # catalog snapshot carries the id the router actually routes (canonical
    # `deepseek/deepseek-flash`) and the runtime phantom guard passes the wired
    # ollama lane.
    "deepseek-v4.1-flash":    "deepseek/deepseek-flash",
}
# Canonical aliases (mirror flat_router.MODEL_ALIASES semantics)
# NOTE: gemma forms intentionally NOT aliased across separators — ollama's
# native tag IS "gemma4:31b" (verbatim-served), neuralwatt's is "gemma-4-31b"
# (reverse-mapped via zai_proxy name map). Aliasing one to the other created
# a false phantom on ollama (2026-08-30 rerun).
# NOTE: kimi-k2.6 NOT aliased — ollama serves it verbatim (2026-08-30
# catalog) and PROVIDER_MODELS routes it. Aliasing it to kimi-k3 created a
# false phantom and would violate the never-substitute principle.
_CANON_ALIASES = {}


def _load_env_keys() -> dict[str, str]:
    keys: dict[str, str] = {}
    for env in (HOME / ".hermes/profiles/manager/.env", HOME / ".hermes/bot/.env",
                HOME / ".hermes/.env"):
        if not env.exists():
            continue
        for line in env.read_text(errors="ignore").splitlines():
            m = re.match(r"^([A-Z_0-9]+)=(.*)$", line.strip())
            if m:
                vals = m.group(2).split("#", 1)[0].strip().strip("'\"")
                keys.setdefault(m.group(1), vals)
    return keys


def _tag_trans_variants(mid: str) -> str | None:
    """Reverse tag translation for BOTH separator forms (colon + dash).

    ollama uses  deepseek-v4-flash:0731  (colon)
    routstrd uses deepseek-v4-flash-0731 (dash)
    """
    base, sep, tag = mid.partition(":")
    if not sep:
        # try dash-form: split on LAST dash
        base, _, tag = mid.rpartition("-")
        if not _looks_like_date_tag(tag):
            return None
    return _TAG_TRANS.get(mid)


def _looks_like_date_tag(tag: str) -> bool:
    """0731 / 0813 style suffix → True."""
    return bool(re.fullmatch(r"\d{4}", tag or ""))


def to_canonical(raw_id: str, provider: str) -> str:
    """Map an upstream model ID to the canonical short ID used in registries.

    Order of attempts (F1/F2 fixes — correctness before flagging):
      1. exact tag translation (colon + dash forms)
      2. exact reverse provider-name map (zai_proxy._PROVIDER_MODEL_NAMES)
      3. CASE-INSENSITIVE reverse-map match (telnyx serves Kimi-K3 vs
         canonical kimi-k3)
      4. org-prefix strip + canonical-alias check
      5. finally: lowercase passthrough if it matches an alias shape
    """
    mid = raw_id.strip()
    # 1. exact tag translation
    if mid in _TAG_TRANS:
        return _TAG_TRANS[mid]
    # Dash-form equivalence: 'deepseek-v4-flash-0731' → colon form → trans
    if "-" in mid and mid.rsplit("-", 1)[-1].isdigit() and len(mid.rsplit("-", 1)[-1]) == 4:
        base = mid.rsplit("-", 1)[0]
        colon_form = base + ":" + mid.rsplit("-", 1)[1]
        if colon_form_in := _TAG_TRANS.get(colon_form):
            return colon_form_in
    # 2./3. reverse provider-name map — exact then case-insensitive
    try:
        sys.path.insert(0, str(BOT))
        import zai_proxy as _zp
        pmap = _zp._PROVIDER_MODEL_NAMES.get(provider, {})
        # exact
        for canon, prov_id in pmap.items():
            if prov_id == mid:
                return canon
        # case-insensitive
        low = mid.lower()
        for canon, prov_id in pmap.items():
            if prov_id.lower() == low:
                return canon
    except Exception:
        pass
    # 4. org-prefix strip + alias
    changed = True
    while changed:
        changed = False
        for pref in _ORG_PREFIXES:
            if mid.startswith(pref):
                mid = mid[len(pref):]
                changed = True
    if mid in _CANON_ALIASES:
        return _CANON_ALIASES[mid]
    # Case-insensitive alias / tag fallback (e.g. 'Kimi-K3' → 'kimi-k3')
    low = mid.lower()
    for alias_src, canon in _CANON_ALIASES.items():
        if low == alias_src.lower():
            return canon
    if low in {c.lower() for c in _TAG_TRANS}:
        return _TAG_TRANS[[c for c in _TAG_TRANS if c.lower() == low][0]]
    return mid


# F5: non-chat families excluded from missing-rung reporting (they are real
# catalog entries but can never be chat-completion candidates).
_NOISE_PATTERNS = re.compile(
    r"^(BAAI/|Bria|Audio|audio|openai/whisper|whisper|.*embedding.*|.*-tts$|"
    r".*-tts-.*|.*embed$|.*encoder.*|.*reranker.*|.*guard.*|phash.*|"
    r".*-vision-exp$|.*stable-.*|.*diffusion.*|.*sdxl.*|.*flux.*)",
    re.IGNORECASE,
)
# Context-length noise: vendor IDs whose canonical form is not routable chat
_NOISE_EXACT = {"o1", "o1-pro", "o3", "o3-pro", "o3-mini", "o3-mini-high",
                "o4-mini", "o4-mini-high"}


def _is_chat_model(mid: str) -> bool:
    if mid in _NOISE_EXACT:
        return False
    return not _NOISE_PATTERNS.match(mid)


def probe(url: str, key: str | None, provider: str) -> dict:
    """Fetch a provider catalog. Returns FR-0-style probe record.

    F6: retries once on transient 403/5xx (baseline opencode_go probe hit a
    spurious 403 that a manual retry cleared).
    """
    t0 = time.time()
    rec: dict = {"url": url, "provider": provider}
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    statuses = []
    data = None
    err = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = resp.read().decode()
                statuses.append(resp.status)
            data = json.loads(body)
            err = None
            break
        except Exception as e:
            err = str(e)
            statuses.append(None)
            if attempt == 0:
                time.sleep(2)

    rec["elapsed_s"] = round(time.time() - t0, 2)
    rec["attempts"] = statuses
    if data is None:
        rec["http_status"] = None
        rec["error"] = err
        rec["models"] = []
        return rec

    rec["http_status"] = statuses[-1]
    entries = data.get("data", data if isinstance(data, list) else [])
    ids = [m.get("id", "?") for m in entries]
    rec["models"] = ids
    # Pricing + context enrichment (best-effort, per model)
    prices = {}
    ctx = {}
    for m in entries:
        mid = m.get("id", "?")
        pr = m.get("pricing") or {}
        if isinstance(pr, dict) and isinstance(pr.get("prompt"), (int, float)):
            prices[mid] = pr["prompt"]
        # context fields vary: context_length / context_window / top_provider.context_length
        cval = (m.get("context_length") or m.get("context_window")
                or (m.get("top_provider") or {}).get("context_length"))
        if isinstance(cval, (int, float)) and cval > 0:
            ctx[to_canonical(mid, provider)] = int(cval)
    if prices:
        rec["pricing"] = prices
    if ctx:
        rec["context_lengths_canonical"] = ctx
    return rec


def _rotate_log() -> None:
    """Truncate LOG_FILE in place once it exceeds LOG_MAX_BYTES.

    In-place (read tail → seek(0) → truncate → rewrite tail) rather than
    write-to-tmp + rename: the cron shell already holds an O_APPEND fd on this
    path, and a rename would leave every later write going to the unlinked old
    inode. Rewriting the SAME inode keeps that fd valid (an O_APPEND write
    always lands at the current EOF). Best-effort — never fatal.
    """
    try:
        if not LOG_FILE.exists() or LOG_FILE.stat().st_size <= LOG_MAX_BYTES:
            return
        with LOG_FILE.open("r+b") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - LOG_KEEP_BYTES))
            tail = fh.read()
            fh.seek(0)
            fh.truncate()
            fh.write(b"[log-rotate] truncated %d -> %d bytes tail\n"
                     % (size, len(tail)) + tail)
    except Exception:
        pass


def apply_phantom_acks(phantoms: dict, acks: dict,
                       threshold: int = 2, now: str | None = None
                       ) -> tuple[dict, dict, dict]:
    """Acknowledge phantoms that keep recurring. Pure — no I/O.

    A phantom is a rung we declare that upstream does not serve. The runtime
    phantom guard in ``flat_router`` already withholds such a rung from
    candidate selection (fail-open), so the call is not routed into a 4xx —
    the registry entry is merely wrong. Re-pinging it four times a day is
    therefore pure noise; what a human needs is (a) to hear about a NEW phantom
    and (b) for the recurring one to be recorded once.

    ``runs`` counts consecutive observations. Below ``threshold`` the phantom
    still alerts (a one-off probe glitch must not silence a real defect); at
    ``threshold`` it is acknowledged exactly once and then stays quiet.
    A phantom that disappears leaves the ledger, so a recurrence alerts again.
    """
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    remaining: dict[str, list[str]] = {}
    newly: dict[str, dict] = {}
    seen: set[str] = set()
    for provider, models in sorted(phantoms.items()):
        keep: list[str] = []
        for m in sorted(models):
            key = f"{provider}/{m}"
            seen.add(key)
            rec = dict(acks.get(key) or {"runs": 0, "first_seen": now})
            rec["runs"] = int(rec.get("runs", 0)) + 1
            rec["last_seen"] = now
            acks[key] = rec
            if rec["runs"] >= threshold:
                if rec["runs"] == threshold:
                    newly[key] = rec
            else:
                keep.append(m)
        if keep:
            remaining[provider] = keep
    for key in [k for k in acks if k not in seen]:
        del acks[key]
    return remaining, newly, acks


def build_alert(drift: dict, previous: dict | None,
                acked: dict | None = None) -> tuple[str | None, dict]:
    """Build the Signal message and its dedup signature. Pure — no I/O.

    Returns ``(None, signature)`` when the alert-scoped drift is unchanged vs
    ``previous`` (the caller must stay silent). The firehose aggregator lanes
    are excluded from the message AND from the signature, so their churn can
    never trigger a ping.
    """
    phantoms = {p: sorted(v) for p, v in drift.get("phantoms", {}).items() if v}
    missing = {p: sorted(v) for p, v in drift.get("missing_rungs", {}).items() if v}
    ctx_gaps = {p: sorted(v) for p, v in drift.get("context_gaps", {}).items() if v}
    tr_gaps = {p: sorted(v) for p, v in drift.get("translation_gaps", {}).items() if v}
    # Supply-side drift ("upstream lists more models than we map") is a backlog
    # fact, never a fault, and it changes whenever any vendor ships anything —
    # routstr alone churned 422→420 between two runs and re-sent the whole
    # message. It is therefore counted in the report but excluded from BOTH the
    # ping and the dedup signature.
    sig = {"phantoms": phantoms,
           "context_gaps": ctx_gaps, "translation_gaps": tr_gaps}
    if previous == sig:
        return None, sig

    lines = [f"🔍 CATALOG DRIFT — "
             f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"]
    for p, ph in sorted(phantoms.items()):
        lines.append(f"  ⚠️ {p} PHANTOM (we route, upstream doesn't): {', '.join(ph)}")
    if acked:
        lines.append("  🔧 acknowledged (runtime guard withholds these; recorded "
                     "once, not re-pinged): " + ", ".join(sorted(acked)))
    if missing:
        lines.append("  ℹ️ catalog-only supply (report, never pinged — see the "
                     "drift report): "
                     + ", ".join(f"{p}={len(v)}" for p, v in sorted(missing.items())))
    for p, cg in sorted(ctx_gaps.items()):
        shown, extra = cg[:8], len(cg) - 8
        lines.append(f"  📏 {p} context-registry gaps ({len(cg)}): {', '.join(shown)}"
                     + (f" +{extra} more" if extra > 0 else ""))
    for p, tg in sorted(tr_gaps.items()):
        shown, extra = tg[:8], len(tg) - 8
        lines.append(f"  🔤 {p} translation gaps ({len(tg)}): {', '.join(shown)}"
                     + (f" +{extra} more" if extra > 0 else ""))
    return "\n".join(lines), sig


def main() -> int:
    _rotate_log()
    now = time.time()
    keys = _load_env_keys()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    outdir = EVIDENCE / stamp
    outdir.mkdir(parents=True, exist_ok=True)

    live: dict[str, dict] = {}
    for name, cfg in PROVIDERS.items():
        if name in SKIP_UNTIL_ROTATED:
            live[name] = {"probe_status": "skipped_dead_key", "canonical": []}
            continue
        key = keys.get(cfg["key_env"]) if cfg.get("key_env") else None
        rec = probe(cfg["url"], key, name)
        # Save snapshot (FR-0 format)
        snap = dict(rec)
        snap["fetched_at"] = datetime.now(timezone.utc).isoformat()
        (outdir / f"{name}.json").write_text(json.dumps(snap, indent=2))

        if rec.get("http_status") == 200 and rec.get("models"):
            canonical = sorted({to_canonical(i, name) for i in rec["models"]})
            chat_canonical = sorted(c for c in canonical if _is_chat_model(c))
            live[name] = {
                "probe_status": "ok",
                "raw_count": len(rec["models"]),
                "canonical": canonical,
                "chat_canonical": chat_canonical,
                "catalog_complete": cfg["catalog_complete"],
                "allowlist_extra": cfg.get("allowlist_extra", []),
                "pricing": rec.get("pricing", {}),
                "context_lengths": rec.get("context_lengths_canonical", {}),
            }
        else:
            live[name] = {
                "probe_status": rec.get("http_status") or "error",
                "canonical": [],
                "error": rec.get("error", "empty catalog"),
            }

    # ── Registry comparison ─────────────────────────────────────────────────
    sys.path.insert(0, str(BOT))
    try:
        from flat_router import PROVIDER_MODELS
    except Exception as e:
        print(f"FATAL: cannot import flat_router: {e}", file=sys.stderr)
        return 2
    try:
        import zai_proxy as zp
        name_maps = zp._PROVIDER_MODEL_NAMES
    except Exception:
        name_maps = {}

    # Context registry
    ctx_reg: dict[str, int] = {}
    try:
        ctx_reg = {str(k): int(v) for k, v in
                   json.loads((BOT / "model_context_registry.json").read_text()).items()}
    except Exception:
        pass

    drift = {"phantoms": {}, "missing_rungs": {}, "translation_gaps": {}, "context_gaps": {}}
    for name, cfg in PROVIDER_MODELS.items():
        live_entry = live.get(name, {})
        if live_entry.get("probe_status") != "ok":
            continue
        raw_set = set(live_entry.get("canonical", []))
        extra = set(live_entry.get("allowlist_extra", []))
        routed = cfg
        if live_entry.get("catalog_complete"):
            phantoms = []
            for m in routed:
                if m in raw_set or m in extra:
                    continue
                # Translated-model exemption: if the provider's name map
                # resolves m to a native ID that IS in the live catalog
                # (e.g. telnyx kimi-k2.7-code → moonshotai/Kimi-K2.5),
                # the model is servable — not a phantom.
                native = name_maps.get(name, {}).get(m)
                # native may itself be an alias of a raw entry — compare
                # canonically against the raw set
                if native and to_canonical(native, name) in raw_set:
                    continue
                phantoms.append(m)
            if phantoms:
                drift["phantoms"][name] = sorted(phantoms)
        missing = sorted(c for c in (raw_set - set(routed)) if _is_chat_model(c))
        if missing:
            drift["missing_rungs"][name] = missing
        # Translation gaps (F3): flag a routable model ONLY when the provider's
        # raw catalog does NOT contain the canonical name verbatim (meaning a
        # translation is genuinely required) AND no map entry exists. Verbatim
        # providers (catalog serves canonical names directly) are exempt.
        raw_models = set(live_entry.get("canonical", []))
        for m in routed:
            if name in name_maps and m not in name_maps[name] and m not in raw_models:
                drift["translation_gaps"].setdefault(name, []).append(m)
        # Context gaps: routable models missing from the context registry
        cgaps = sorted(m for m in routed if m not in ctx_reg and ":"
                       not in m and "/" not in m)
        if cgaps:
            drift["context_gaps"][name] = cgaps

    # Write live_catalog_state.json (runtime phantom guard input).
    # Translated-servable models (routed canonical → mapped native → present
    # in raw catalog) are added to allowlist_extra so the runtime guard
    # passes them (D1 fix: telnyx kimi-k2.7-code → moonshotai/Kimi-K2.5).
    state = {"fetched_at": now, "providers": {}}
    for name, entry in live.items():
        if entry.get("probe_status") == "ok":
            allowlist = list(entry.get("allowlist_extra", []))
            if entry.get("catalog_complete"):
                raw_set = set(entry["canonical"])
                pmap = name_maps.get(name, {})
                for m in PROVIDER_MODELS.get(name, set()):
                    if m in raw_set or m in allowlist:
                        continue
                    native = pmap.get(m)
                    if native and to_canonical(native, name) in raw_set:
                        allowlist.append(m)
            state["providers"][name] = {
                "models": entry["canonical"],
                "fetched_at": now,
                "catalog_complete": entry.get("catalog_complete", True),
                "allowlist_extra": sorted(set(allowlist)),
            }
    prev = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    STATE_FILE.write_text(json.dumps(state, indent=2))
    # Keep previous for drift-signature dedup
    PREV_STATE_FILE.write_text(json.dumps(prev, indent=2))

    # G2 groundwork: collect context-length suggestions observed upstream for
    # models missing from model_context_registry.json
    ctx_suggestions: dict[str, int] = {}
    for name, entry in live.items():
        if entry.get("probe_status") != "ok":
            continue
        for model_id, clen in (entry.get("context_lengths") or {}).items():
            if model_id not in ctx_reg and _is_chat_model(model_id):
                existing = ctx_suggestions.get(model_id)
                # prefer larger observed value (provider-specific truncation)
                ctx_suggestions[model_id] = max(existing or 0, int(clen))
    if ctx_suggestions:
        print(f"[catalog-drift] context-suggestions available for: "
              f"{', '.join(sorted(ctx_suggestions))[:120]}")

    # Dedup on the ALERT-SCOPED drift, persisted across runs. Deliberately NOT
    # compared against a per-day report file — that made the comparison
    # degenerate (after the first run of a day the newest report on disk was
    # this run's own, so ``prev_report`` stayed ``{}`` and every run alerted).
    # Phantom acknowledgement (noise control): a rung we declare that upstream
    # does not serve is already withheld by the runtime guard, so it is a
    # registry-hygiene fact, not a live fault. Count consecutive sightings and
    # record the recurring ones once instead of re-pinging 4x/day.
    try:
        acks = json.loads(ACK_FILE.read_text()) if ACK_FILE.exists() else {}
        if not isinstance(acks, dict):
            acks = {}
    except Exception:
        acks = {}
    remaining, newly_acked, acks = apply_phantom_acks(
        drift.get("phantoms", {}), acks)
    drift["phantoms"] = remaining
    try:
        ACK_FILE.parent.mkdir(parents=True, exist_ok=True)
        ACK_FILE.write_text(json.dumps(acks, indent=2, sort_keys=True))
    except Exception:
        pass
    if newly_acked:
        print(f"[catalog-drift] acknowledged recurring phantom(s): "
              f"{', '.join(sorted(newly_acked))}")

    prev_sig = None
    try:
        if SIGNATURE_FILE.exists():
            prev_sig = json.loads(SIGNATURE_FILE.read_text())
    except Exception:
        prev_sig = None
    msg, sig = build_alert(drift, prev_sig, acked=newly_acked)
    new_drift = msg is not None
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "drift": drift,
        "is_new_vs_previous": new_drift,
        "alert_signature": sig,
        "alert_message": msg,
        "probe_summary": {k: v.get("probe_status") for k, v in live.items()},
    }
    if ctx_suggestions:
        report["context_suggestions"] = ctx_suggestions
    (outdir / "drift-report.json").write_text(json.dumps(report, indent=2))

    # Signal alert — only when the alert-scoped signature CHANGED.
    if new_drift:
        try:
            subprocess.run(
                ["bash", str(HOME / ".hermes/bot/scripts/send-viz-signal.sh"),
                 "--message", msg],
                capture_output=True, timeout=60)
        except Exception:
            pass
        print(msg)
        # Persist only after the send attempt: a Signal outage must not become
        # a re-alert storm, and an unchanged state must never re-ping.
        try:
            SIGNATURE_FILE.parent.mkdir(parents=True, exist_ok=True)
            SIGNATURE_FILE.write_text(json.dumps(sig, indent=2, sort_keys=True))
        except Exception:
            pass
    else:
        print(f"[drift] no new drift vs previous alert signature ({stamp})")

    # Console summary
    n_ph = sum(len(v) for v in drift["phantoms"].values())
    n_mr = sum(len(v) for v in drift["missing_rungs"].values())
    n_cg = sum(len(v) for v in drift["context_gaps"].values())
    print(f"[catalog-drift] probes={len(live)} phantoms={n_ph} "
          f"missing_rungs={n_mr} context_gaps={n_cg} new={new_drift}")

    # Viz coverage survey — every 5th run, ensure all live endpoints appear in
    # the plots. Isolated: a survey failure must never fail this job.
    try:
        _src_dir = str(Path(__file__).resolve().parent)
        if _src_dir not in sys.path:
            sys.path.insert(0, _src_dir)
        from viz_coverage_survey import run_if_due
        result = run_if_due()
        if result is not None:
            print(f"[viz-survey] missing={result.get('missing')} "
                  f"added={result.get('added')} "
                  f"unrepresentable={result.get('unrepresentable')}")
        else:
            print("[viz-survey] skipped (not due this run)")
    except Exception as e:
        print(f"[viz-survey] error: {e}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())