#!/usr/bin/env python3
"""provider_lane_guard — is the router actually able to serve the GATEWAY's models?

The 2026-10-08 silent failure: a transient OpenBao drop left the provider keys
unmaterialized, zai-proxy started keyless, and the gateway's primary (and its
dead-lane fallbacks) all 503'd — the operator only saw fallback churn. Nothing
watched "can the gateway's configured models be served at all?".

This guard reads the gateway config's primary + fallback models and asks the
ROUTER for each with a 1-token request. It is SILENT when the primary serves, and
SILENT when the primary is degraded but a fallback still serves (the router's
last-resort cascade is its designed behaviour and the gateway can still answer).

A TIMEOUT IS NOT BREAKAGE (2026-10-10). When the router's pool is priced out it
falls back to last-resort lanes, and a legitimate serve then takes 14-72s. With
a 20s timeout that healthy-but-slow serve was paged as
"primary 'tier/manager-min' returned HTTP 0" — a timeout misreported as a refusal,
with the wrong remedy attached. So a probe now records WHY it failed, the default
timeout is patient enough for the cascade, and models we never got to probe are
never declared unserviceable.

EXIT CODES ARE FRAMING (2026-10-11). The cron job is `no_agent`, so the scheduler
reads this script's exit status: a non-zero exit is re-framed and delivered as
"Cron provider-lane-guard failed: Script exited with code 1 ...", while exit 0
with non-empty stdout is delivered verbatim as a normal message (and exit 0 with
empty stdout is silent). A legitimate status bulletin — "nothing is serviceable,
here is the tried chain" — is therefore printed to stdout and exits 0. Only
genuine internal breakage (an unreadable/misconfigured config, an unexpected
exception) may exit non-zero, and errors are never swallowed to force exit 0.

REPEAT SUPPRESSION (2026-10-11). `_signature()` keys on the PRIMARY model's
condition (kind+code) plus whether anything served — NOT on the full tried model
list, which the router reshuffles run to run (the stored
"glm-5.2=503|kimi-k2.7-code=503|tencent/hy4-preview=503|tier/manager-min=503"
never matched the next run, so suppression never engaged).

Bounded: small timeouts, a call cap, a wall-clock deadline, no retries.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

DEFAULT_CONFIG = os.path.expanduser("~/.hermes/profiles/manager/config.yaml")
DEFAULT_ROUTER = os.environ.get("HERMES_ROUTER_URL", "http://127.0.0.1:9099")

# Probe outcome kinds. The guard's whole failure mode on 2026-10-10 was
# collapsing these into one integer, so "we gave up waiting" read as "it refused".
SERVED = "served"
TIMEOUT = "timeout"
UNREACHABLE = "unreachable"
HTTP_ERROR = "http_error"


class Probe:
    """Outcome of one liveness probe. `kind` says WHY, not just whether."""

    __slots__ = ("kind", "code", "elapsed", "detail")

    def __init__(self, kind: str, code: int | None = None,
                 elapsed: float = 0.0, detail: str = ""):
        self.kind = kind
        self.code = code
        self.elapsed = elapsed
        self.detail = detail

    @property
    def ok(self) -> bool:
        return self.kind == SERVED

    def describe(self) -> str:
        if self.kind == SERVED:
            return f"served in {self.elapsed:.0f}s"
        if self.kind == TIMEOUT:
            return f"timed out after {self.elapsed:.0f}s"
        if self.kind == UNREACHABLE:
            return f"unreachable ({self.detail or 'connection failed'})"
        return f"HTTP {self.code}"


def load_chain(path: str) -> tuple[str | None, list[str]]:
    """(primary_model, [fallback_models]) from a gateway config.yaml."""
    import yaml
    try:
        with open(path) as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception:
        return None, []
    primary = (cfg.get("model") or {}).get("default")
    fbs = []
    for f in cfg.get("fallback_providers") or []:
        m = f.get("model") if isinstance(f, dict) else None
        if m:
            fbs.append(m)
    # de-dup, drop any that equal the primary
    seen = set()
    out = []
    for m in fbs:
        if m != primary and m not in seen:
            seen.add(m)
            out.append(m)
    return primary, out


def probe(router: str, model: str, timeout: int) -> Probe:
    """One 1-token liveness probe. Never raises; never returns a bare int."""
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "ok"}],
                       "max_tokens": 1}).encode()
    req = urllib.request.Request(f"{router}/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return Probe(SERVED, code=resp.status, elapsed=time.time() - t0)
    except urllib.error.HTTPError as e:
        return Probe(HTTP_ERROR, code=e.code, elapsed=time.time() - t0,
                     detail=str(getattr(e, "reason", "") or ""))
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", None)
        blob = f"{reason} {e}".lower()
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in blob:
            return Probe(TIMEOUT, elapsed=time.time() - t0)
        return Probe(UNREACHABLE, elapsed=time.time() - t0, detail=str(reason or e))
    except (socket.timeout, TimeoutError):
        return Probe(TIMEOUT, elapsed=time.time() - t0)
    except Exception as e:  # noqa: BLE001 — a guard must never crash the cron
        blob = str(e).lower()
        if "timed out" in blob:
            return Probe(TIMEOUT, elapsed=time.time() - t0)
        return Probe(UNREACHABLE, elapsed=time.time() - t0, detail=type(e).__name__)


def _read_state(path: str) -> dict:
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — an unreadable state file is not an outage
        return {}


def _signature(primary: str, primary_probe: Probe, served: bool) -> str:
    """Identify the CONDITION, coarsely enough that suppression engages.

    Keys ONLY on the primary model's condition (kind+code) plus whether anything
    served — e.g. ``primary=tier/manager-min:http_error503 served=false``. The
    tried/fallback list is deliberately EXCLUDED: the router reshuffles its
    last-resort lanes run to run, so keying on the full list made two runs of the
    same primary outage hash differently and the repeat paged every time
    (2026-10-11). Elapsed time is excluded for the same reason (2026-10-10): the
    message carries a live duration, so the same failure at 20.0s and 21.0s must
    hash the same.
    """
    kind = getattr(primary_probe, "kind", "unknown")
    code = getattr(primary_probe, "code", None)
    return (f"primary={primary}:{kind}{code if code else ''} "
            f"served={'true' if served else 'false'}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--router", default=DEFAULT_ROUTER)
    # The gateway itself tolerates `gateway_timeout: 600`; the router's
    # last-resort cascade legitimately answers in 14-72s. 20s was too tight and
    # paged a healthy router (2026-10-10).
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--max-calls", type=int, default=6)
    ap.add_argument("--deadline", type=int, default=600)
    # Repeat suppression: the cron is a PAGER, not a logger. Re-sending an
    # unchanged condition every 15 minutes (96x/day) trains the operator to
    # ignore the alarm. 6h default; 0 disables suppression.
    ap.add_argument("--state", default=os.path.expanduser(
        "~/.hermes/bot/provider_lane_guard_state.json"))
    ap.add_argument("--re-alert-s", type=int, default=21600)
    ap.add_argument("--dry-run", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    primary, fallbacks = load_chain(args.config)
    if args.dry_run:
        print(f"primary={primary} fallbacks={fallbacks} router={args.router} "
              f"timeout={args.timeout}")
        return 0
    if not os.path.exists(args.config):
        # Not a gateway node (no manager profile config) — nothing to guard here.
        return 0
    if not primary:
        # A misconfigured guard is BREAKAGE, not a status bulletin: stay loud and
        # exit non-zero so the scheduler pages it as a failure. Suppression is for
        # genuine router conditions only.
        print(f"provider-lane-guard: no primary model in {args.config} (fail-closed)")
        return 1

    start = time.time()
    results: dict[str, Probe] = {}
    tried: list[str] = []

    # Probe the primary FIRST and stop on success: the healthy case costs one
    # call, and we never spend the deadline on fallbacks we don't need.
    results[primary] = probe(args.router, primary, args.timeout)
    tried.append(primary)
    if results[primary].ok:
        # Healthy: silent, but KEEP the last-alert record. Wiping it here is the
        # flap bug — a router oscillating healthy/degraded would re-page the same
        # condition as if it were brand new on every oscillation.
        return 0

    for model in fallbacks:
        if len(tried) >= args.max_calls or (time.time() - start) >= args.deadline:
            break
        results[model] = probe(args.router, model, args.timeout)
        tried.append(model)

    serving_fbs = [m for m in tried if m != primary and results[m].ok]
    skipped = [m for m in fallbacks if m not in results]

    # Primary degraded, but the router's designed last-resort cascade served at
    # least one fallback: the gateway can still answer. Paging on designed
    # behaviour is exactly the noise the operator is removing (2026-10-11).
    # Stay silent and exit 0 — and DON'T touch the last-alert record.
    if serving_fbs:
        return 0

    # Nothing serviceable: this is real news, so deliver a status bulletin. It
    # goes out as stdout on exit 0, which the no_agent scheduler relays
    # verbatim; a non-zero exit here would be re-framed as
    # "Cron provider-lane-guard failed: Script exited with code 1".
    sig = _signature(primary, results[primary], served=False)
    state = _read_state(args.state)
    stored_sig = str(state.get("signature") or "")
    try:
        last_alert = float(state.get("ts") or 0.0)
    except (TypeError, ValueError):
        last_alert = 0.0
    if (args.re_alert_s > 0 and stored_sig == sig
            and (time.time() - last_alert) < args.re_alert_s):
        return 0  # same condition, already delivered, inside the window

    try:
        with open(args.state, "w") as fh:
            json.dump({"signature": sig, "ts": time.time()}, fh)
    except OSError:
        pass  # never mask the bulletin with a state-write failure

    print(f"provider-lane-guard: primary '{primary}' "
          f"{results[primary].describe()} via {args.router}")
    if skipped:
        print(f"  not probed (budget): {', '.join(skipped)}")
        print("  -> no PROBED model served, but the chain was not exhausted — "
              "degraded, not confirmed down.")
    else:
        print(f"  no fallback served (tried: {', '.join(tried[1:]) or 'none'})")
        print("  -> NO configured model is serviceable: the gateway will churn "
              "and fail. Check provider keys (openbao-env/providers.env) and lane "
              "health (provider_probe.json).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
