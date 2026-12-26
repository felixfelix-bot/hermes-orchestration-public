#!/usr/bin/env python3
"""compression_objective.py — compression cost/quality optimizer (ADR-019).

Chooses the context-compaction threshold ``τ*`` that minimises

    E[cost(τ)] + λ · E[quality_loss(τ)]

where ``cost`` is **cache-aware** (compaction rewrites the prompt prefix, so it
can *bust* a warm prompt cache and raise input cost), and ``quality_loss`` comes
from an **explicit sampled LLM judge** plus retry/tool-loop telemetry.

Pure stdlib. The judge call is best-effort and isolated in :func:`judge_score`
so the objective logic is testable without a live model.
"""
from __future__ import annotations

import json
import os
import urllib.request

DEFAULT_LAMBDA = float(os.environ.get("COMPRESSION_QUALITY_LAMBDA", "1.0"))  # quality-first
_CACHE_TTL_NOTE = "compaction busts the 5m prompt cache → re-prefill cost"


def cost_usd(ctx_tokens: int, lane_per_m: float, *, cache_hit_tokens: int = 0,
             cache_rate_frac: float = 0.1, re_prefill_tokens: int = 0) -> float:
    """Cache-aware input cost in USD for a context of *ctx_tokens*.

    A warm cache bills ``cache_rate_frac`` of the normal rate on cached tokens;
    compaction sets ``re_prefill_tokens`` (the prefix that must be re-billed at
    full rate after the cache is busted).
    """
    rate = max(0.0, lane_per_m) / 1e6  # $/token
    cached = max(0, min(cache_hit_tokens, ctx_tokens))
    full = max(0, ctx_tokens - cached)
    return (full * rate) + (cached * rate * cache_rate_frac) + (re_prefill_tokens * rate)


def quality_loss(judge_score: float | None, *, retry_rate: float = 0.0,
                 loop_rate: float = 0.0) -> float:
    """0..1 quality loss: judge shortfall blended with retry/tool-loop rates."""
    if judge_score is None:
        judge = 0.0
    else:
        judge = max(0.0, min(1.0, float(judge_score)))
    return max(0.0, min(1.0, (1.0 - judge) * 0.7 + (retry_rate + loop_rate) * 0.15))


def objective(cost: float, q_loss: float, *, lam: float = DEFAULT_LAMBDA) -> float:
    return float(cost) + float(lam) * float(q_loss)


def best_threshold(candidates: list[dict], *, lam: float = DEFAULT_LAMBDA) -> dict | None:
    """Pick the candidate (``{"threshold","cost","quality"|"quality_loss",...}``)
    minimising the objective. ``quality`` is 0..1 (higher better)."""
    if not candidates:
        return None

    def score(c: dict) -> float:
        if "quality_loss" in c:
            ql = float(c["quality_loss"])
        else:
            ql = quality_loss(c.get("quality"), retry_rate=float(c.get("retry_rate", 0.0)),
                              loop_rate=float(c.get("loop_rate", 0.0)))
        return objective(float(c.get("cost", 0.0)), ql, lam=lam)

    best = min(candidates, key=score)
    return {**best, "_objective": round(score(best), 6)}


def judge_score(prompt: str, answer: str, *, base_url: str | None = None,
                model: str = "deepseek/deepseek-flash", timeout: float = 30.0) -> float | None:
    """Best-effort sampled LLM judge → 0..1 quality. None on any failure.

    Asks a cheap model to rate the answer's quality/correctness 0-10 and parses
    the first number. Kept tiny + fail-open so compaction never depends on it.
    """
    base = base_url or os.environ.get("COMPRESSION_JUDGE_URL", "http://127.0.0.1:9099")
    body = {
        "model": model, "max_tokens": 8, "temperature": 0,
        "messages": [
            {"role": "system", "content": "You are a strict evaluator. "
             "Reply with ONLY a number 0-10 for the answer's quality."},
            {"role": "user", "content": f"PROMPT:\n{prompt[:2000]}\n\nANSWER:\n{answer[:4000]}"},
        ],
    }
    try:
        req = urllib.request.Request(
            base.rstrip("/") + "/v1/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read())
        text = payload["choices"][0]["message"].get("content", "")
        for tok in (text or "").replace("/", " ").split():
            try:
                v = float(tok)
                return max(0.0, min(1.0, v / 10.0))
            except ValueError:
                continue
    except Exception:
        return None
    return None


if __name__ == "__main__":  # pragma: no cover
    print(__doc__)
