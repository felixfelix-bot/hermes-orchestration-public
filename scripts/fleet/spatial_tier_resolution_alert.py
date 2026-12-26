#!/usr/bin/env python3
"""spatial_tier_resolution_alert.py — alert when a spatial tier serves below Astra.

WHY: config cannot prove what a lane actually SERVES. On 2026-10-18 the Codex
quota bridge reported `CodexAuthUnavailable` on the manager node, so the router's
backoff was inert and a 503 on the reserved OpenAI lane could silently fall
through to a text-only model (e.g. `glm-4.6v`) with no alarm. The drift guard
proves the tier ALIAS is pinned; this proves the SERVED model is still Astra.

One tiny colour probe is sent through the flat router per spatial tier. The
probe's ANSWER is irrelevant — only the response `model` matters. A transport
failure is retried a bounded number of times (a 503 burst is not an outage);
a persistent failure or a non-OpenAI served model alerts the operator.

Read-only (one completion request per tier). Exit 0 clean (or suppressed),
1 when any tier serves below Astra / probe persistently fails, 2 usage error.

Usage:
  spatial_tier_resolution_alert.py [--tiers ...] [--retries 1]
                                   [--quota-file PATH] [--no-alert] [--json]
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

import yaml

ROUTER_URL = os.environ.get("FLAT_ROUTER_URL",
                            "http://127.0.0.1:9099/v1/chat/completions").strip()
DEFAULT_TIERS = [
    "tier/spatial-worker",
    "tier/vision-plot",
    "tier/schematic-review",
    "tier/visual-consultant",
    "tier/review-spatial",
]
# A served model is "Astra or above" only when its ID is an OpenAI/Codex slug.
# Prefix-based, never substring: `deepseek-astra` must NOT pass just because it
# contains "astra". The reserved lane's siblings are accepted as their real ids
# (`gpt-5.6-terra`, `gpt-6-sol`, `gpt-5.6-luna` — all gpt- prefixed); a BARE
# `terra`/`sol`/`luna` is not a model id and is rejected. glm/deepseek/kimi/zai
# are rejected.
OPENAI_ID_PREFIXES = ("gpt-", "codex", "o1-", "o3-", "o4-")
DEFAULT_TIERS_FILE = Path.home() / ".hermes" / "bot" / "model_tiers.yaml"


def _solid_png(w: int = 24, h: int = 24, rgb=(220, 20, 20)) -> bytes:
    import struct
    import zlib
    raw = b""
    for _ in range(h):
        raw += b"\x00" + bytes(rgb) * w

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _ask_router(tier: str, image: bytes, timeout: float = 120.0) -> dict:
    """POST one image probe; return the FULL response (so `model` is visible)."""
    payload = {
        "model": tier,
        "stream": False,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "What single colour fills this image? One word."},
            {"type": "image_url", "image_url": {
                "url": "data:image/png;base64," + base64.b64encode(image).decode()}},
        ]}],
    }
    req = urllib.request.Request(ROUTER_URL, data=json.dumps(payload).encode(),
                                 method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _norm_served_id(model: str | None) -> str:
    """Lowercase, strip at most ONE leading provider namespace."""
    m = (model or "").strip().lower()
    for pfx in ("openai/", "codex/"):
        if m.startswith(pfx):
            return m[len(pfx):]
    return m


def served_ok(model: str | None, expected: list[str] | None = None) -> bool:
    """True when the served id is acceptable for the tier.

    ``expected`` (the tier's declared candidates) is STRICT identity: a
    near-miss like ``gpt-6-astra-pro`` or ``gpt-5.5`` on an Astra-only tier is a
    mismatch, not "Astra or above". Without ``expected`` the legacy family check
    applies (an OpenAI/Codex slug; prefix, never substring).
    """
    m = _norm_served_id(model)
    if not m or m.startswith("tier/"):
        return False  # empty or the router echoed the alias, not a served id
    if "/" in m:  # a non-OpenAI (or chained) namespace is not a served id
        return False
    if expected:
        return m in {_norm_served_id(c) for c in expected}
    return m.startswith(OPENAI_ID_PREFIXES)


def load_tier_candidates(path: str | Path | None = None) -> dict[str, list[str]]:
    """Tier name -> declared candidates from the deployed tier registry.

    Empty dict on any error (the caller falls back to family mode and says so).
    """
    try:
        cfg = yaml.safe_load(Path(path or DEFAULT_TIERS_FILE).read_text()) or {}
        out: dict[str, list[str]] = {}
        for name, spec in (cfg.get("tiers") or {}).items():
            cands = list((spec or {}).get("candidates") or [])
            if cands:
                out[name] = cands
        return out
    except Exception:
        return {}


def _valid_completion(d) -> tuple[bool, str, str]:
    """(ok, served_model, reason) — a strict OpenAI-compatible completion.

    Rejects an HTTP-200 error body (`{"error": ...}` has no `choices`) and a
    response that does not name a served `model`.
    """
    if not isinstance(d, dict):
        return False, "", "response is not a JSON object"
    if d.get("error"):
        # An error must win even if a partial body also carries choices.
        return False, "", f"router error: {d.get('error')}"
    ch = d.get("choices")
    if not isinstance(ch, list) or not ch:
        return False, "", "no choices in response"
    msg = ch[0].get("message") if isinstance(ch[0], dict) else None
    if not isinstance(msg, dict):
        return False, "", "no message in first choice"
    model = d.get("model")
    if not isinstance(model, str) or not model.strip():
        return False, "", "response names no served model"
    return True, model.strip(), ""


def probe(tier: str, *, ask=_ask_router, retries: int = 1, pause: float = 1.5,
          expected: list[str] | None = None) -> dict:
    """Resolve one tier once, retrying transport failures (burst vs outage)."""
    last = ""
    retries = max(0, min(int(retries), 5))  # bounded: never a retry storm
    for i in range(retries + 1):
        try:
            d = ask(tier, _solid_png())
            valid, served, reason = _valid_completion(d)
            if not valid:
                # A malformed/error body is not a transient burst: fail now.
                return {"tier": tier, "served": "", "ok": False, "error": reason}
            if served.lower() == tier.lower() or served.lower().startswith("tier/"):
                return {"tier": tier, "served": served, "ok": False,
                        "error": "router echoed the alias; served model unknown"}
            answer = (d.get("choices") or [{}])[0].get("message", {}).get("content", "")
            return {"tier": tier, "served": served,
                    "ok": served_ok(served, expected),
                    "answer": (answer or "")[:60]}
        except Exception as e:  # transport / 503 burst
            last = f"{type(e).__name__}: {e}"
            if i < retries:
                time.sleep(pause)
    return {"tier": tier, "served": "", "ok": False, "error": last}


def quota_blind(path: str | Path) -> bool:
    try:
        d = json.loads(Path(path).read_text())
    except Exception:
        return False
    if not isinstance(d, dict):
        return False
    return "CodexAuthUnavailable" in str(d.get("error") or "") or \
        "CodexAuthUnavailable" in str(d.get("source") or "")


def evaluate(results: list[dict], *, blind: bool) -> dict:
    """`clean` tracks the SERVED-model identity guarantee only.

    Quota blindness is reported (and added to any mismatch alert) but does not
    fail the run — otherwise a missing OAuth token would keep the canary red
    forever and mask a real resolution regression.
    """
    bad = [r for r in results if not r.get("ok")]
    # `sub_astra` is the legacy key the cron/alerts already consume; it now
    # means "served id outside the tier's declared candidates".
    return {"clean": not bad, "sub_astra": bad, "mismatched": bad,
            "quota_blind": blind}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tiers", nargs="*", default=DEFAULT_TIERS)
    ap.add_argument("--tiers-file", default=str(DEFAULT_TIERS_FILE))
    ap.add_argument("--all-tiers", action="store_true",
                    help="probe every tier in --tiers-file (metered lanes cost "
                         "real calls; the default is the spatial set)")
    ap.add_argument("--quota-file",
                    default=str(Path.home() / ".hermes" / "bot" / "codex_quota.json"))
    ap.add_argument("--retries", type=int, default=1)
    ap.add_argument("--no-alert", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    tier_cands = load_tier_candidates(a.tiers_file)
    if a.all_tiers:
        a.tiers = list(tier_cands) or list(DEFAULT_TIERS)
    a.tiers = [t.strip() for t in a.tiers if isinstance(t, str) and t.strip()]
    if not a.tiers:
        ap.error("at least one non-empty --tiers entry is required")
    a.tiers = list(dict.fromkeys(a.tiers))  # dedupe, keep order
    if not tier_cands:
        print(f"spatial-tier-resolution-alert: no tier registry at "
              f"{a.tiers_file} — family-level check only", file=sys.stderr)

    results = [probe(t, retries=a.retries, expected=tier_cands.get(t))
               for t in a.tiers]
    blind = quota_blind(a.quota_file)
    out = evaluate(results, blind=blind)
    if a.json:
        print(json.dumps(out, indent=1))
    else:
        for r in results:
            print(f"{r['tier']:24} served={r.get('served') or '?':22} "
                  f"ok={r['ok']} {r.get('error', '')}")
        if blind:
            print("quota: CodexAuthUnavailable (router headroom blind)")
    if not out["clean"] and not a.no_alert:
        oa = None
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import operator_alert as oa  # noqa: F811
        except Exception as e:
            # Never suppress silently: the cron captures stderr.
            print(f"spatial-tier-resolution-alert: operator_alert unavailable: {e}",
                  file=sys.stderr)
        detail = ", ".join(
            f"{r['tier']}->{r.get('served') or r.get('error') or '?'}"
            for r in out["sub_astra"])
        msg = "tier served outside its declared candidates: " + (detail or "none")
        if blind:
            msg += " | codex quota bridge blind (CodexAuthUnavailable)"
        if oa is not None:
            try:
                print(oa.post_alert(msg, topic="spatial-tier-resolution",
                                    cooldown_s=21600.0))
            except Exception as e:
                print(f"spatial-tier-resolution-alert: post_alert failed: {e}",
                      file=sys.stderr)
    return 0 if out["clean"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
