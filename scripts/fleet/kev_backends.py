#!/usr/bin/env python3
"""kev_backends — pluggable decision backends for the Kev model policy.

The policy owns all hard eligibility filters. A backend only chooses among the
already-eligible candidates.

Backends:
  * deterministic — weighted/band-aware choice, instant, no network
  * ollama_cloud — included Ollama lane via the local proxy chat endpoint
  * deepseek — DeepSeek direct via the local proxy (cheap paid fallback)
  * kev_local — a local Kev server's /v1/systemone
  * openrouter — the hosted Kev Decisions API (credits permitting)
  * poorjev — optional local NLI client (only if installed)

Configuration: ~/.hermes/bot/kev_backends.yaml (optional; sane defaults).
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

try:  # PyYAML is present in the fleet venv.
    import yaml
except Exception:  # pragma: no cover
    yaml = None

# Shared deterministic ranking/metrics layer lives under scripts/engine/src
# in the repo and bot/src (or hermes_home/scripts) when deployed.
for _p in (
    Path(__file__).resolve().parents[1] / "engine" / "src",
    Path(os.path.expanduser("~/.hermes")) / "scripts",
    Path(os.path.expanduser("~/.hermes")) / "bot" / "src",
):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
try:
    import model_ranking as _mr  # type: ignore
except Exception:  # pragma: no cover - defensive fallback in tests
    _mr = None

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
CONFIG_PATH = BOT / "kev_backends.yaml"

DEFAULTS: dict[str, Any] = {
    "mode": "ambiguous",             # deterministic | ambiguous | llm
    # Local Kev is explicit async/offline only; never put it on the hot path.
    "secondary": "ollama_cloud",
    "fallback_order": ["ollama_cloud", "deepseek"],
    "ambiguous_threshold": 0.10,      # normalized top-two score gap
    "premium_always_llm": True,
    "cache_ttl_hours": 24,
    "prompt_version": "kev-backends-2026-12-15a",
    # Pricing/quality policy (2026-12-15, 1214 migration):
    #  * a superseding snapshot within this cost tolerance of its predecessor
    #    dominates the predecessor (see kev_model_policy._apply_snapshot_dominance)
    #  * standard band may buy a materially stronger model for at most
    #    standard_upgrade_max_premium over the cheapest eligible candidate.
    "selection": {
        "dominance_cost_tolerance": 0.05,
        "economy_upgrade_max_premium": 0.02,
        "standard_upgrade_max_premium": 0.25,
        "standard_quality_gap": 0.10,
    },
    "ollama_cloud": {
        "url": "http://127.0.0.1:9099/v1/chat/completions",
        "model": "deepseek-v4.1-flash",
        "timeout_s": 30,
        "max_tokens": 300,
    },
    "deepseek": {
        "url": "http://127.0.0.1:9099/v1/chat/completions",
        "model": "deepseek/deepseek-flash",
        "timeout_s": 30,
        "max_tokens": 300,
    },
    "kev_local": {
        "url": "http://127.0.0.1:8009/v1/systemone",
        "model": "kev-latest",
        "timeout_s": 30,
    },
    "openrouter": {
        "model": "jaredpalmer/kev-4b",
        "timeout_s": 10,
        "retries": 2,
    },
    "poorjev": {"enabled": False},
    "cost_guard": {
        "max_remote_cost_share": 0.01,
        "window_hours": 24,
        "max_remote_daily_usd": 0.50,
        "fail_closed": True,
        "kill_switch_file": "~/.hermes/bot/.kev_remote_disabled",
        "remote_spend_log": "~/.hermes/bot/kev_remote_spend.jsonl",
        "usage_db": "~/.hermes/bot/zai_usage.db",
        "openrouter_rate_usd_per_m_input": 0.042,
    },
}

_config_cache: dict[str, Any] = {"mtime": 0.0, "data": None}


def load_config() -> dict[str, Any]:
    """Merge kev_backends.yaml over DEFAULTS. Never raises."""
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        if not CONFIG_PATH.exists():
            return cfg
        mtime = CONFIG_PATH.stat().st_mtime
        if _config_cache["data"] is not None and mtime == _config_cache["mtime"]:
            return _config_cache["data"]
        raw = yaml.safe_load(CONFIG_PATH.read_text()) if yaml else {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                    cfg[key].update(value)
                else:
                    cfg[key] = value
        _config_cache["data"] = cfg
        _config_cache["mtime"] = mtime
    except Exception:
        pass
    return cfg


# ── deterministic choice ───────────────────────────────────────────────────
def _score(c: dict) -> float:
    try:
        return float(c.get("score") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _cost(c: dict) -> float:
    try:
        return float(c.get("cost_per_m") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def select_candidate(candidates: list[dict],
                     band_info: dict | None = None,
                     cfg: dict | None = None) -> tuple[dict | None, str]:
    """Shared deterministic band policy -> (candidate, reason).

    Delegates to model_ranking.select_candidate when available; keeps a local
    fallback for isolated deployments/tests without the shared module.
    """
    if not candidates:
        return None, "no_candidates"
    cfg = cfg if cfg is not None else load_config()
    if _mr is not None:
        try:
            return _mr.select_candidate(candidates, band_info, cfg)
        except Exception:
            pass
    # Minimal fallback (old behaviour) if the shared module is unavailable.
    band_info = band_info or {}
    if band_info.get("tier_order_first"):
        return candidates[0], "tier_order_first"
    band = str(band_info.get("band") or "")
    by_price = sorted(candidates, key=lambda c: (
        _cost(c), -_score(c), str(c.get("model") or "")))
    if band == "economy":
        return by_price[0], "economy_cheapest"
    if band in ("", "premium"):
        return sorted(candidates, key=lambda c: (
            -_score(c), _cost(c), str(c.get("model") or "")))[0], (
                "premium_quality" if band == "premium" else "quality_first")
    return by_price[0], "standard_cheapest"


def choose_candidate(candidates: list[dict],
                     band_info: dict | None = None,
                     cfg: dict | None = None) -> dict | None:
    """Unified deterministic band choice (shared by Kev and fallbacks).

    Policy (2026-12-15 + 2026-12-25 shared ranker):
      * visual/operator-ordered tiers keep the tier order;
      * economy: cheapest eligible, optional near-zero-cost upgrade only when
        quality is strictly higher (<= economy_upgrade_max_premium, default 2%);
      * standard: cheapest baseline, bounded upgrade only when quality gain is
        material (normalized gap >= standard_quality_gap) and cost premium is
        <= standard_upgrade_max_premium;
      * premium: strongest eligible (quality first, then cost/efficiency);
      * equal cost always prefers higher quality (numeric quality_score when
        available, else discrete capability score).
    """
    chosen, _reason = select_candidate(candidates, band_info, cfg)
    return chosen

def deterministic_choice(candidates: list[dict],
                         band_info: dict | None = None) -> dict | None:
    """Pick one eligible candidate without a model call.

    Delegates to the unified band policy in choose_candidate().
    """
    return choose_candidate(candidates, band_info)


def normalized_score_gap(candidates: list[dict]) -> float:
    """Top-two normalized score gap. 1.0 = one candidate / clear winner."""
    if len(candidates) < 2:
        return 1.0
    scores = sorted((_score(c) for c in candidates), reverse=True)
    denom = max(1.0, abs(scores[0]), abs(scores[1]))
    return max(0.0, (scores[0] - scores[1]) / denom)


def should_use_llm(candidates: list[dict], band_info: dict | None,
                   cfg: dict | None = None) -> bool:
    cfg = cfg or load_config()
    if len(candidates) <= 1:
        return False
    mode = str(cfg.get("mode") or "ambiguous")
    if mode == "deterministic":
        return False
    if mode == "llm":
        return True
    if (band_info or {}).get("band") == "premium" and cfg.get("premium_always_llm", True):
        return True
    return normalized_score_gap(candidates) < float(
        cfg.get("ambiguous_threshold") or 0.10)


def _quality_margin(candidates: list[dict], chosen: dict) -> float:
    top = max((_score(c) for c in candidates), default=0.0) or 1.0
    return round(min(2.0, max(0.0, 2.0 * _score(chosen) / top)), 4)


def deterministic_answers(candidates: list[dict],
                          band_info: dict | None = None,
                          cfg: dict | None = None) -> dict | None:
    chosen, reason = select_candidate(candidates, band_info, cfg)
    if not chosen:
        return None
    model = str(chosen.get("model") or "")
    band = str((band_info or {}).get("band") or "")
    source = ("deterministic_single" if len(candidates) == 1
              else f"deterministic_{band or 'quality'}")
    noul = 0.2 if str(chosen.get("provider") or "").startswith(("openai", "codex")) else 0.0
    return {
        "model": "deterministic",
        "answers": {
            "best_model": {
                "type": "choice",
                "choice": model,
                "confidence": 1.0 if len(candidates) == 1 else 0.5,
                "probabilities": {model: 1.0},
            },
            "quality_margin": {
                "type": "score",
                "score": _quality_margin(candidates, chosen),
            },
            "use_openai_quota": {"type": "noul", "noul": noul},
        },
        "usage": {},
        "_source": source,
        "_selection_reason": reason,
        "_latency_ms": 0,
    }


# ── HTTP backends ──────────────────────────────────────────────────────────
def _post_json(url: str, body: dict, timeout: float,
               headers: dict | None = None) -> dict | None:
    try:
        req = urllib.request.Request(
            url, data=json.dumps(body, default=str).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer proxy",
                     **(headers or {})})
        with urllib.request.urlopen(req, timeout=max(0.05, timeout)) as resp:
            obj = json.loads(resp.read().decode("utf-8", "replace"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _extract_json(text: str) -> dict | None:
    """Parse the first JSON object in a model reply (handles fences/prose)."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
        text = "\n".join(lines).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        return obj if isinstance(obj, dict) else None
                    except Exception:
                        break
        start = text.find("{", start + 1)
    return None


def _chat_prompt(candidates: list[dict] | None, band_info: dict | None,
                 state: dict | None = None, questions: dict | None = None) -> str:
    """Compact prompt: reasoning on a 14k state is slow and often ignores JSON.

    The policy has already computed the eligible set and its scores/prices; the
    backend only needs that table plus the band rule.
    """
    if candidates:
        band = str((band_info or {}).get("band") or "standard")
        lines = [
            "You are a JSON-only routing classifier. Do not reason or explain.",
            "Reply with exactly one JSON object and nothing else.",
            f"Band: {band}. Eligible models:",
        ]
        for c in candidates:
            bits = [f"- {c.get('model')}",
                    f"cost=${c.get('cost_per_m')}/M",
                    f"score={c.get('score')}",
                    f"provider={c.get('provider')}"]
            for axis in ("coding", "tool_use", "reasoning", "math",
                         "data_analysis", "vision", "spatial", "chart",
                         "schematic", "writing", "research"):
                if c.get(axis):
                    bits.append(f"{axis}={c[axis]}")
            h = c.get("history") or {}
            if h:
                bits.append("history n=%s ok=%s block=%s empty=%s"
                            % (h.get("decisions"), h.get("success_rate"),
                               h.get("block_rate"), h.get("empty_rate")))
            lines.append("; ".join(bits))
        default_model = candidates[0].get("model") if candidates else None
        if _mr is not None:
            try:
                chosen = _mr.choose_candidate(candidates, band_info,
                                              load_config())
                if chosen:
                    default_model = chosen.get("model")
            except Exception:
                pass
        lines.append(
            f"Deterministic default: {default_model}. The eligible list is "
            "already hard-filtered, snapshot-dominance-pruned, and ranked by "
            "the deterministic policy.")
        lines.append(
            "Rule: economy -> cheapest eligible (near-zero-cost strictly "
            "higher-quality upgrade only); standard -> cheapest baseline, "
            "bounded upgrade only when quality gain is material and cost "
            "premium is within budget; premium -> strongest eligible. Equal "
            "cost prefers higher quality. Prefer the deterministic default; "
            "never choose outside the eligible list.")
        lines.append(
            'Output exactly: {"answers":{"best_model":{"type":"choice",'
            '"choice":"<model>"},"quality_margin":{"type":"score","score":1},'
            '"use_openai_quota":{"type":"noul","noul":0.0}}}')
        return "\n".join(lines)
    # Fallback for callers without candidates (kept for API compatibility).
    return (
        "You are a JSON-only routing classifier. Reply with exactly one JSON "
        "object. STATE:\n" + json.dumps(state or {}, default=str)[:6000] +
        "\nQUESTIONS:\n" + json.dumps(questions or {}, default=str)[:3000] +
        '\nOutput exactly: {"answers":{"best_model":{"type":"choice",'
        '"choice":"<option>"}}}'
    )


def _extract_answers(obj: dict | None) -> dict | None:
    if not isinstance(obj, dict):
        return None
    answers = obj.get("answers")
    if isinstance(answers, dict) and answers.get("best_model"):
        return answers
    # Some chat models return the answer keys at the top level.
    if obj.get("best_model"):
        return {k: obj[k] for k in
                ("best_model", "quality_margin", "use_openai_quota")
                if k in obj}
    return None


def _chat_backend(name: str, state: dict, questions: dict, cfg: dict,
                  candidates: list[dict] | None = None,
                  band_info: dict | None = None) -> dict | None:
    c = cfg.get(name) or {}
    body = {
        "model": c.get("model"),
        "messages": [{"role": "user",
                      "content": _chat_prompt(candidates, band_info,
                                              state, questions)}],
        "max_tokens": int(c.get("max_tokens") or 400),
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    if c.get("reasoning_effort"):
        body["reasoning_effort"] = c["reasoning_effort"]
    obj = _post_json(
        str(c.get("url") or DEFAULTS["ollama_cloud"]["url"]),
        body, float(c.get("timeout_s") or 30))
    if not obj:
        return None
    content = ((obj.get("choices") or [{}])[0].get("message") or {}).get("content")
    parsed = _extract_json(content) if isinstance(content, str) else None
    answers = _extract_answers(parsed) or _extract_answers(obj)
    if not answers:
        return None
    return {
        "model": obj.get("model") or c.get("model"),
        "answers": answers,
        "usage": obj.get("usage") or {},
        "_source": name,
    }


def ollama_cloud(state: dict, questions: dict, cfg: dict,
                 candidates: list[dict] | None = None,
                 band_info: dict | None = None) -> dict | None:
    return _chat_backend("ollama_cloud", state, questions, cfg,
                         candidates, band_info)


def deepseek(state: dict, questions: dict, cfg: dict,
             candidates: list[dict] | None = None,
             band_info: dict | None = None) -> dict | None:
    return _chat_backend("deepseek", state, questions, cfg,
                         candidates, band_info)


def kev_local(state: dict, questions: dict, cfg: dict) -> dict | None:
    c = cfg.get("kev_local") or {}
    obj = _post_json(
        str(c.get("url") or DEFAULTS["kev_local"]["url"]),
        {"state": state, "model": c.get("model") or "kev-latest",
         "questions": questions},
        float(c.get("timeout_s") or 30))
    answers = _extract_answers(obj)
    if not answers:
        return None
    return {"model": (obj or {}).get("model") or c.get("model"),
            "answers": answers, "usage": (obj or {}).get("usage") or {},
            "_source": "kev_local"}


def openrouter(state: dict, questions: dict, cfg: dict) -> dict | None:
    try:
        import kev_decisions  # type: ignore
    except Exception:
        return None
    c = cfg.get("openrouter") or {}
    resp = kev_decisions.decide(
        state, questions,
        model=str(c.get("model") or "jaredpalmer/kev-4b"),
        timeout_s=float(c.get("timeout_s") or 10),
        retries=int(c.get("retries") or 2))
    if not resp:
        return None
    answers = _extract_answers(resp)
    if not answers:
        return None
    resp["answers"] = answers
    resp["_source"] = "openrouter"
    return resp


# ── optional poorjev ───────────────────────────────────────────────────────
_poorjev_client = None


def _poorjev() -> Any:
    global _poorjev_client
    if _poorjev_client is None:
        from poorjev import Client  # type: ignore
        _poorjev_client = Client()
    return _poorjev_client


def _poorjev_state(candidates: list[dict] | None, band_info: dict | None,
                   state: dict | None) -> str:
    if not candidates:
        return json.dumps(state or {}, default=str)
    band = str((band_info or {}).get("band") or "standard")
    lines = [f"Band: {band}. Eligible routing models:"]
    for c in candidates:
        bits = [f"- {c.get('model')}: cost ${c.get('cost_per_m')}/M",
                f"score {c.get('score')}"]
        h = c.get("history") or {}
        if h:
            bits.append("history success %s block %s empty %s"
                        % (h.get("success_rate"), h.get("block_rate"),
                           h.get("empty_rate")))
        lines.append("; ".join(bits))
    lines.append("Which model is the best choice for this card?")
    return "\n".join(lines)


def poorjev(state: dict, questions: dict, cfg: dict,
            candidates: list[dict] | None = None,
            band_info: dict | None = None) -> dict | None:
    if not (cfg.get("poorjev") or {}).get("enabled"):
        return None
    try:
        from poorjev import Choice  # type: ignore
        client = _poorjev()
        opts = list((questions.get("best_model") or {}).get("criteria") or {})
        if len(opts) < 2:
            # poorjev Choice requires >=2 options; a single eligible model is
            # already handled by the deterministic short-circuit.
            return None
        result = client.ask(
            state=_poorjev_state(candidates, band_info, state),
            questions={"best_model": Choice(opts)})
        best = result.get("best_model")
        if best is None:
            return None
        return {
            "model": "poorjev",
            "answers": {
                "best_model": {"type": "choice", "choice": best.value,
                               "confidence": best.confidence},
                "quality_margin": {"type": "score", "score": 1.0},
                "use_openai_quota": {"type": "noul", "noul": 0.0},
            },
            "usage": {},
            "_source": "poorjev",
        }
    except Exception:
        return None


BACKENDS = {
    "ollama_cloud": ollama_cloud,
    "deepseek": deepseek,
    "kev_local": kev_local,
    "openrouter": openrouter,
    "poorjev": poorjev,
}


def call_backend(name: str, state: dict, questions: dict,
                 cfg: dict | None = None,
                 candidates: list[dict] | None = None,
                 band_info: dict | None = None) -> dict | None:
    cfg = cfg or load_config()
    fn = BACKENDS.get(name)
    if fn is None:
        return None
    started = time.time()
    try:
        if name in ("ollama_cloud", "deepseek", "poorjev"):
            resp = fn(state, questions, cfg, candidates, band_info)
        else:
            resp = fn(state, questions, cfg)
    except Exception:
        resp = None
    if resp is not None:
        resp["_latency_ms"] = int((time.time() - started) * 1000)
    return resp


def validate_answers(resp: dict | None, eligible: list[str]) -> bool:
    if not isinstance(resp, dict):
        return False
    choice = str(((resp.get("answers") or {}).get("best_model") or {})
                 .get("choice") or "")
    return bool(choice) and choice in set(eligible)


def decide_with_fallback(state: dict, questions: dict, candidates: list[dict],
                         band_info: dict | None,
                         cfg: dict | None = None) -> dict | None:
    """Ask the secondary backend, then the fallback chain, then deterministic."""
    cfg = cfg or load_config()
    eligible = [str(c.get("model")) for c in candidates]
    order: list[str] = []
    secondary = str(cfg.get("secondary") or "")
    if secondary:
        order.append(secondary)
    for name in cfg.get("fallback_order") or []:
        if name not in order:
            order.append(str(name))
    for name in order:
        resp = call_backend(name, state, questions, cfg, candidates, band_info)
        if validate_answers(resp, eligible):
            resp["_source"] = name
            return resp
    det = deterministic_answers(candidates, band_info)
    if det is not None:
        det["_fallback_reason"] = "backend_unavailable"
    return det


# ── cache key ──────────────────────────────────────────────────────────────
def decision_cache_key(row: dict, candidates: list[dict],
                       band_info: dict | None, cfg: dict | None = None) -> str:
    import hashlib
    cfg = cfg or load_config()
    payload = {
        "prompt_version": cfg.get("prompt_version"),
        "content_hash": row.get("card_content_hash"),
        "band": (band_info or {}).get("band"),
        "requested_band": (band_info or {}).get("requested_band"),
        "review_required": bool(row.get("review_required")),
        "priority_bucket": int(row.get("priority") or 0) >= 3,
        "context_profile": row.get("context_profile"),
        "candidates": sorted(
            (str(c.get("model")), round(_cost(c), 6),
             round(_score(c), 4),
             round(float(c.get("quality_score")), 4)
             if isinstance(c.get("quality_score"), (int, float)) else None)
            for c in candidates),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:24]
