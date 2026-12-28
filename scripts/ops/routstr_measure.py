#!/usr/bin/env python3
"""Measure the real sats/M cost of the routstrd lane for the canonical DeepSeek
**V4.1** flash model.

NO MODEL-ID LITERALS IN THIS FILE (repo ratchet): the canonical id *and* the
lane's advertised network id are resolved at runtime from the repo's own
registries — ``zai_proxy._PROVIDER_MODEL_NAMES`` (the exact string dispatch will
send) with the lane's ``GET /v1/models`` listing as the fallback. This is both
required by ``tests/test_no_hardcoded_models.py`` (a shrink-only allowlist) and
correct on its own terms: the harness must measure exactly what the router sends,
so reading it from the registry is the point, not a workaround.

WHY THIS EXISTS (2026-09-26): the flat router now wires the canonical V4.1 id
into the two Cashu-metered routstr lanes (``pr/routstr-v41-lane-wiring``; see the
``docs/catalog-drift-routstr-*.md`` doc for this date), but wiring alone does not
prove the lane is *economically* real. This harness sends N short requests
through the local routstrd buy lane with the TRANSLATED network id and records
ground truth: the daemon reports per-request ``usage.cost.charged_msats`` and
an absolute ``usage.remaining_balance_msats`` wallet reading, so the spend is
measured, not inferred.

Budget discipline (hard): ``--budget-sats`` defaults to 200 sats and the run
ABORTS before the request that would exceed it. A second, tighter guard protects
the live buy lane: the run also refuses to spend more than
``--max-balance-fraction`` (default 0.25 = 25%) of the wallet currently on the
lane. Both guards use a deliberately pessimistic per-request estimate
(``_PESSIMISTIC_MULT`` × advertised sats_pricing), because published rates have
been observed an order of magnitude below what the network actually charges.

Usage::

    python3 scripts/ops/routstr_measure.py                # 12 requests, 200-sat cap
    python3 scripts/ops/routstr_measure.py --n 20 --dry-run
    python3 scripts/ops/routstr_measure.py --out ~/reports/routstr-measure-custom.json

Evidence is appended (never overwritten) to
``~/reports/routstr-measure-<YYYY-MM-DD>.json`` as ``{"runs": [...]}``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ENGINE = REPO_ROOT / "scripts" / "engine"

#: Substring used only to DISAMBIGUATE which canonical entry of the lane's
#: translation map we mean, if that map ever carries more than one model. It is a
#: hint fragment, NOT a model id.
_FLASH_HINT = "flash"

DEFAULT_BASE = "http://localhost:8008"
DEFAULT_N = 12
DEFAULT_MAX_TOKENS = 32                      # task budget: max_tokens <= 32
HARD_BUDGET_SATS = 200.0

#: Published rates have been observed ~4x below the charged amount; the
#: pre-flight estimator applies this multiplier so the budget guard is never
#: the reason we overspend.
_PESSIMISTIC_MULT = 20.0

#: Short prompts — the point is per-request overhead + token rates, not volume.
PROMPTS = (
    "Reply with the single word: ok",
    "What is 2+2? Answer with the digit only.",
    "Name the capital of France in one word.",
    "Say 'yes' and nothing else.",
    "Write the word: three",
    "Count to two, digits only.",
    "What colour is the sky on a clear day? One word.",
    "Reply with the chemical symbol for gold.",
    "Give the first letter of the alphabet.",
    "Reply with the number seven.",
    "What day follows Monday? One word.",
    "Reply with the plural of 'cat'.",
    "One word: the opposite of 'up'.",
    "Give the result of 5*3 as a digit only.",
    "Reply with the smallest prime number.",
    "Spell the word 'red'.",
    "One word for frozen water.",
    "Reply with the letter after B.",
    "What is 9-4? Digit only.",
    "Name a primary colour, one word.",
)


# ── secrets / env ───────────────────────────────────────────────────────────

def load_env_file(path: Path) -> dict:
    """Minimal .env parser (mirrors zai_proxy's own reader).

    Reads ``KEY=value`` lines, strips quotes and trailing comments. Never raises.
    """
    out: dict[str, str] = {}
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            out[k.strip()] = v.split("#", 1)[0].strip().strip("'").strip('"')
    except Exception:
        pass
    return out


def secret(name: str, env_file: dict) -> str:
    return os.environ.get(name) or env_file.get(name, "")


# ── model-id translation (must match what dispatch will send) ───────────────

def network_model_target(base: str = DEFAULT_BASE, key: str = "") -> tuple[str, str, str]:
    """Return ``(canonical_id, network_id, source)`` for the routstrd lane.

    Both ids come from the repo's own registry, so the harness measures exactly
    the string the flat router will dispatch (never a hand-copied literal).
    Fallback order:

      1. ``zai_proxy._PROVIDER_MODEL_NAMES["routstrd"]`` — the dispatch map;
      2. ``flat_router.PROVIDER_MODELS["routstrd"]`` + the lane's ``/v1/models``
         (the canonical's entry whose id the lane actually advertises);
      3. empty strings (the caller aborts).
    """
    for p in (str(ENGINE), str(ENGINE / "src")):
        if p not in sys.path:
            sys.path.insert(0, p)
    # 1. The dispatch translation map.
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_rm_zai_proxy", ENGINE / "zai_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_rm_zai_proxy"] = mod
        spec.loader.exec_module(mod)
        mapping = mod._PROVIDER_MODEL_NAMES["routstrd"]
        preferred = [k for k in mapping if _FLASH_HINT in k] or list(mapping)
        canonical = preferred[0]
        return (canonical, mapping[canonical],
                "scripts/engine/zai_proxy.py:_PROVIDER_MODEL_NAMES[routstrd]")
    except Exception as exc:                                   # pragma: no cover
        first_err = f"{type(exc).__name__}: {exc}"
    # 2. Static registry + the lane's own advertised listing.
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_rm_flat_router", ENGINE / "flat_router.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_rm_flat_router"] = mod
        spec.loader.exec_module(mod)
        canonicals = [m for m in mod.PROVIDER_MODELS["routstrd"]
                      if _FLASH_HINT in m]
        catalog = fetch_catalog(base, key)
        for canonical in canonicals:
            for advertised in catalog:
                if _FLASH_HINT in advertised:
                    return (canonical, advertised,
                            "flat_router.PROVIDER_MODELS[routstrd] + lane listing")
    except Exception:
        pass
    return "", "", f"unresolvable from the repo registries ({first_err})"


# ── BTC/USD ─────────────────────────────────────────────────────────────────

def btc_usd(proxy_url: str = "http://127.0.0.1:9099/kalman-pricing") -> tuple[float, str]:
    """Live BTC/USD: proxy /kalman-pricing, then CoinGecko, then cache/env.

    Returns ``(rate, source)``. Never raises; falls back to 100000.0.
    """
    # 1. The proxy's own pricing endpoint — authoritative when it carries a rate.
    try:
        with urllib.request.urlopen(proxy_url, timeout=6) as r:
            data = json.loads(r.read())
        for key in ("btc_usd", "btc_price_usd", "btc_usd_rate"):
            if isinstance(data.get(key), (int, float)) and data[key] > 0:
                return float(data[key]), f"proxy /kalman-pricing ({key})"
    except Exception:
        pass
    # 2. CoinGecko spot.
    try:
        url = ("https://api.coingecko.com/api/v3/simple/price"
               "?ids=bitcoin&vs_currencies=usd")
        with urllib.request.urlopen(url, timeout=12) as r:
            rate = float(json.loads(r.read())["bitcoin"]["usd"])
        if rate > 0:
            return rate, "coingecko"
    except Exception:
        pass
    # 3. Env override, then the bot's cache file.
    env_rate = os.environ.get("BTC_USD_RATE", "").strip()
    if env_rate:
        try:
            return float(env_rate), "BTC_USD_RATE env"
        except ValueError:
            pass
    cache = Path(os.path.expanduser("~/.hermes/bot/btc_usd_cache.json"))
    try:
        rate = float(json.loads(cache.read_text()).get("rate") or 0)
        if rate > 0:
            return rate, "btc_usd_cache.json"
    except Exception:
        pass
    return 100000.0, "assumed default"


# ── lane I/O ────────────────────────────────────────────────────────────────

def _post_json(url: str, payload: dict, key: str, timeout: int = 60) -> dict:
    body = json.dumps(payload).encode()
    hdrs = {"Content-Type": "application/json"}
    if key:
        hdrs["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def fetch_catalog(base: str, key: str) -> dict:
    """GET /v1/models → {id: model_entry}. Empty dict on failure."""
    try:
        req = urllib.request.Request(f"{base.rstrip('/')}/v1/models")
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        with urllib.request.urlopen(req, timeout=20) as r:
            return {m["id"]: m for m in json.loads(r.read()).get("data", [])}
    except Exception:
        return {}


def advertised_sats_per_token(entry: dict) -> dict:
    """Published sats/token rates from a /v1/models entry."""
    sp = (entry or {}).get("sats_pricing") or {}
    return {
        "prompt": float(sp.get("prompt") or 0.0),
        "completion": float(sp.get("completion") or 0.0),
        "request": float(sp.get("request") or 0.0),
        "input_cache_read": float(sp.get("input_cache_read") or 0.0),
    }


def pessimistic_estimate_sats(rates: dict, prompt_tokens: int, max_tokens: int) -> float:
    """Upper-bound sats for one request (guards the 200-sat budget)."""
    raw = (prompt_tokens * rates["prompt"]
           + max_tokens * rates["completion"]
           + rates["request"])
    return max(raw * _PESSIMISTIC_MULT, 0.001)


def _extract_cost(resp: dict) -> dict:
    """Pull the daemon's ground-truth cost + wallet reading out of a response."""
    usage = resp.get("usage") or {}
    cost = usage.get("cost") or (resp.get("cost") or {})
    return {
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
        "input_msats": int(cost.get("input_msats") or 0),
        "output_msats": int(cost.get("output_msats") or 0),
        "base_msats": int(cost.get("base_msats") or 0),
        "total_msats": int(cost.get("total_msats") or 0),
        "charged_msats": int(cost.get("charged_msats") or cost.get("total_msats") or 0),
        "total_usd": float(cost.get("total_usd") or 0.0),
        "cost_sats": float(usage.get("cost_sats") or 0.0),
        "remaining_balance_msats": usage.get("remaining_balance_msats"),
        "upstream_model": resp.get("model"),
        "upstream_provider": resp.get("provider"),
    }


# ── main ────────────────────────────────────────────────────────────────────

def run(args) -> int:
    env_file = load_env_file(
        Path(os.path.expanduser("~/.hermes/profiles/manager/.env")))
    key = secret("ROUTSTRD_API_KEY", env_file)
    base = (args.base or secret("ROUTSTRD_BASE", env_file) or DEFAULT_BASE).rstrip("/")

    canonical, mid, mid_source = network_model_target(base, key)
    if args.model:
        mid, mid_source = args.model, f"--model override (default was {mid_source})"
    if not mid:
        print(f"[routstr-measure] FATAL: cannot resolve the lane's model id "
              f"from the repo registries — {mid_source}")
        return 2
    rate, btc_source = btc_usd()
    catalog = fetch_catalog(base, key)
    entry = catalog.get(mid)
    rates = advertised_sats_per_token(entry)

    print(f"[routstr-measure] lane          : {base}")
    print(f"[routstr-measure] canonical id  : {canonical}")
    print(f"[routstr-measure] network id    : {mid}  ({mid_source})")
    print(f"[routstr-measure] in /v1/models : {mid in catalog} "
          f"({len(catalog)} ids advertised)")
    print(f"[routstr-measure] BTC/USD       : ${rate:,.0f}  ({btc_source})")
    if rates["prompt"]:
        print(f"[routstr-measure] published     : "
              f"{rates['prompt'] * 1e6:,.3f} sats/M in, "
              f"{rates['completion'] * 1e6:,.3f} sats/M out, "
              f"{rates['request']:.4f} sats/req")
    if not key:
        print("[routstr-measure] WARN: no ROUTSTRD_API_KEY found — requests may 401")

    budget = float(args.budget_sats)
    worst = pessimistic_estimate_sats(rates, 60, args.max_tokens)
    print(f"[routstr-measure] budget        : {budget:.3f} sats hard cap; "
          f"pessimistic worst-case {worst * args.n:.3f} sats for n={args.n}")

    if args.dry_run:
        print("[routstr-measure] --dry-run: no requests sent.")
        return 0

    chat_url = f"{base}/v1/chat/completions"
    results: list[dict] = []
    spent_msats = 0
    bal_before_msats = None
    bal_after_msats = None
    #: Effective cap — the hard sat budget, further tightened (once the wallet is
    #: readable, i.e. after request 1) to at most --max-balance-fraction of the
    #: live balance, so a measurement run can never drain the fleet's buy lane.
    cap = budget
    t0 = time.time()

    for i in range(args.n):
        # ── budget guard (BEFORE the request that would break it) ──────────
        projected = spent_msats / 1000.0 + worst
        if projected > cap:
            print(f"[routstr-measure] ABORT: next request could take spend to "
                  f"{projected:.3f} sats, over the {cap:.3f}-sat cap. "
                  f"Sent {i} requests.")
            break
        payload = {
            "model": mid,
            "messages": [{"role": "user", "content": PROMPTS[i % len(PROMPTS)]}],
            "max_tokens": args.max_tokens,
        }
        # routstrd route-shops per request against a live network marketplace, so
        # a 5xx ("No providers found for model: X") is usually transient churn,
        # not a dead lane. Retry with backoff before writing the request off.
        resp = None
        last_err = ""
        for attempt in range(max(1, args.retries)):
            try:
                resp = _post_json(chat_url, payload, key, timeout=args.timeout)
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode()[:200]
                except Exception:
                    pass
                last_err = f"HTTP {exc.code}: {detail}"
                if exc.code < 500 and exc.code != 429:
                    break
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < args.retries:
                delay = 2.0 * (attempt + 1)
                print(f"[routstr-measure] request {i + 1} transient failure "
                      f"({last_err}) — retry in {delay:.0f}s")
                time.sleep(delay)
        if resp is None:
            print(f"[routstr-measure] request {i + 1} FAILED after "
                  f"{max(1, args.retries)} attempt(s): {last_err}")
            results.append({"i": i + 1, "error": last_err})
            break

        c = _extract_cost(resp)
        c["i"] = i + 1
        results.append(c)
        spent_msats += c["charged_msats"]
        if bal_before_msats is None:
            # Absolute wallet reading BEFORE request 1 = post-request reading
            # plus what request 1 charged.
            rem = c["remaining_balance_msats"]
            if rem is not None:
                bal_before_msats = int(rem) + c["charged_msats"]
                frac_cap = bal_before_msats / 1000.0 * args.max_balance_fraction
                new_cap = min(budget, frac_cap)
                if new_cap < cap:
                    cap = new_cap
                    print(f"[routstr-measure] wallet {bal_before_msats} msat "
                          f"({bal_before_msats / 1000.0:.3f} sats) — tightening cap "
                          f"to {cap:.3f} sats "
                          f"({args.max_balance_fraction:.0%} of balance)")
        if c["remaining_balance_msats"] is not None:
            bal_after_msats = int(c["remaining_balance_msats"])

        sm = (c["charged_msats"] / 1000.0
              / (c["total_tokens"] or 1) * 1e6) if c["total_tokens"] else 0.0
        print(f"  #{i + 1:>2}  in={c['prompt_tokens']:>3} out={c['completion_tokens']:>3} "
              f"tok={c['total_tokens']:>4}  charged={c['charged_msats']:>4} msat  "
              f"{sm:>10.2f} sats/M  bal={c['remaining_balance_msats']} msat")

    ok = [r for r in results if "error" not in r]
    elapsed = time.time() - t0
    out_path = Path(os.path.expanduser(
        args.out or f"~/reports/routstr-measure-"
                    f"{datetime.now().strftime('%Y-%m-%d')}.json"))
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if not ok:
        # A run that measured nothing is still EVIDENCE (usually: the lane's
        # provider list for this id went transiently empty). Record it so the
        # next run is interpretable, then exit non-zero.
        print("[routstr-measure] no successful requests — nothing measured.")
        _append_evidence(out_path, {
            "ts": time.time(),
            "utc": datetime.now(timezone.utc).isoformat(),
            "lane": "routstrd",
            "base": base,
            "canonical_model": canonical,
            "network_model_id": mid,
            "network_model_id_source": mid_source,
            "advertised_in_catalog": mid in catalog,
            "catalog_size": len(catalog),
            "btc_usd": rate,
            "btc_usd_source": btc_source,
            "requests_requested": args.n,
            "requests_ok": 0,
            "requests_failed": len(results),
            "budget_sats": budget,
            "spend": {"charged_msats": 0, "charged_sats": 0.0},
            "measured": None,
            "error": "no successful requests",
            "git_head": _git_head(),
            "per_request": results,
        })
        print(f"[routstr-measure] failure evidence appended -> {out_path}")
        return 1

    tot_tok = sum(r["total_tokens"] for r in ok)
    tot_in = sum(r["prompt_tokens"] for r in ok)
    tot_out = sum(r["completion_tokens"] for r in ok)
    tot_in_msat = sum(r["input_msats"] for r in ok)
    tot_out_msat = sum(r["output_msats"] for r in ok)
    tot_base_msat = sum(r["base_msats"] for r in ok)
    tot_msat = sum(r["charged_msats"] for r in ok)
    tot_sats = tot_msat / 1000.0
    tot_usd = sum(r["total_usd"] for r in ok)

    blended_sats_per_m = tot_sats / tot_tok * 1e6 if tot_tok else 0.0
    in_sats_per_m = tot_in_msat / 1000.0 / tot_in * 1e6 if tot_in else 0.0
    out_sats_per_m = tot_out_msat / 1000.0 / tot_out * 1e6 if tot_out else 0.0
    blended_usd_per_m = blended_sats_per_m / 1e8 * rate

    wall_delta_msats = (bal_before_msats - bal_after_msats
                        if bal_before_msats is not None and bal_after_msats is not None
                        else None)

    print()
    print("=" * 78)
    print(f"RÉSUMÉ — {len(ok)}/{args.n} requests in {elapsed:.1f}s through {base}")
    print("=" * 78)
    print(f"  tokens                : {tot_tok}  ({tot_in} in / {tot_out} out)")
    print(f"  charged               : {tot_msat} msat = {tot_sats:.4f} sats "
          f"(${tot_usd:.8f})")
    print(f"  wallet delta          : "
          + (f"{wall_delta_msats} msat = {wall_delta_msats / 1000.0:.4f} sats"
             if wall_delta_msats is not None else "unavailable"))
    print(f"  wallet remaining      : "
          + (f"{bal_after_msats} msat = {bal_after_msats / 1000.0:.3f} sats"
             if bal_after_msats is not None else "unavailable"))
    print()
    print(f"  {'':<14}{'sats/M':>14}{'$/M':>14}")
    print(f"  {'input':<14}{in_sats_per_m:>14,.3f}{in_sats_per_m / 1e8 * rate:>14,.6f}")
    print(f"  {'output':<14}{out_sats_per_m:>14,.3f}{out_sats_per_m / 1e8 * rate:>14,.6f}")
    print(f"  {'blended':<14}{blended_sats_per_m:>14,.3f}{blended_usd_per_m:>14,.6f}")
    print(f"  (blended = all tokens; BTC/USD ${rate:,.0f} from {btc_source})")
    if bal_before_msats is not None and bal_after_msats is not None:
        if wall_delta_msats != tot_msat:
            print(f"  NOTE: wallet delta ({wall_delta_msats} msat) != summed "
                  f"charged ({tot_msat} msat) — delta {wall_delta_msats - tot_msat} "
                  f"msat (concurrent lane traffic or rounding).")
    for r in ok[:3]:
        print(f"  routed via            : {r['upstream_provider']} "
              f"(model alias {r['upstream_model']})")
        break

    # ── evidence ───────────────────────────────────────────────────────────
    evidence = {
        "ts": time.time(),
        "utc": datetime.now(timezone.utc).isoformat(),
        "lane": "routstrd",
        "base": base,
        "canonical_model": canonical,
        "network_model_id": mid,
        "network_model_id_source": mid_source,
        "advertised_in_catalog": mid in catalog,
        "catalog_size": len(catalog),
        "btc_usd": rate,
        "btc_usd_source": btc_source,
        "published_sats_per_m": {
            "input": rates["prompt"] * 1e6,
            "output": rates["completion"] * 1e6,
            "request_sats": rates["request"],
        },
        "requests_requested": args.n,
        "requests_ok": len(ok),
        "requests_failed": len(results) - len(ok),
        "max_tokens": args.max_tokens,
        "elapsed_s": round(elapsed, 2),
        "tokens": {"total": tot_tok, "input": tot_in, "output": tot_out},
        "spend": {
            "charged_msats": tot_msat,
            "charged_sats": tot_sats,
            "charged_usd": tot_usd,
            "input_msats": tot_in_msat,
            "output_msats": tot_out_msat,
            "base_msats": tot_base_msat,
            "wallet_delta_msats": wall_delta_msats,
            "wallet_before_msats": bal_before_msats,
            "wallet_after_msats": bal_after_msats,
        },
        "measured": {
            "input_sats_per_m": in_sats_per_m,
            "output_sats_per_m": out_sats_per_m,
            "blended_sats_per_m": blended_sats_per_m,
            "blended_usd_per_m": blended_usd_per_m,
        },
        "budget_sats": budget,
        "budget_guard": {"pessimistic_mult": _PESSIMISTIC_MULT,
                         "worst_case_per_request_sats": worst},
        "git_head": _git_head(),
        "per_request": results,
    }
    _append_evidence(out_path, evidence)
    print(f"\n[routstr-measure] evidence appended -> {out_path}")
    print(f"[routstr-measure] spend {tot_sats:.4f} sats of the {budget:.1f}-sat cap.")
    return 0


def _append_evidence(out_path: Path, evidence: dict) -> None:
    """Append one run to the evidence file (never overwrite earlier runs)."""
    doc = {"runs": []}
    if out_path.exists():
        try:
            doc = json.loads(out_path.read_text())
            if not isinstance(doc, dict) or not isinstance(doc.get("runs"), list):
                doc = {"runs": []}
        except Exception:
            doc = {"runs": []}
    doc["runs"].append(evidence)
    out_path.write_text(json.dumps(doc, indent=2))


def _git_head() -> str | None:
    try:
        import subprocess
        return subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5).stdout.strip() or None
    except Exception:
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--n", type=int, default=DEFAULT_N,
                    help=f"number of requests (default {DEFAULT_N}; task floor is 10)")
    ap.add_argument("--base", default=None,
                    help=f"lane base URL (default $ROUTSTRD_BASE or {DEFAULT_BASE})")
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS,
                    help=f"max_tokens per request (default {DEFAULT_MAX_TOKENS}, "
                         f"task ceiling 32)")
    ap.add_argument("--model", default=None,
                    help="override the network model id (measurement escape hatch: "
                         "routstrd's provider set for the wired id can be "
                         "transiently empty while a sibling alias of the SAME "
                         "model still has a provider)")
    ap.add_argument("--budget-sats", type=float, default=HARD_BUDGET_SATS,
                    help=f"hard spend cap (default {HARD_BUDGET_SATS})")
    ap.add_argument("--max-balance-fraction", type=float, default=0.25,
                    help="refuse to spend more than this fraction of the wallet")
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--retries", type=int, default=3,
                    help="attempts per request (routstrd 5xx = marketplace churn)")
    ap.add_argument("--out", default=None, help="evidence JSON path")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan + guards, send nothing")
    args = ap.parse_args(argv)
    if args.n < 10 and not args.dry_run:
        print(f"[routstr-measure] WARN: --n {args.n} is below the 10-request floor")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
