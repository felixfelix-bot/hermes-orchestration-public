#!/usr/bin/env python3
"""Alert when an included (subscription) lane crosses into paid territory.

WHY THIS EXISTS
---------------
`flat_router` prices each lane by remaining subscription capacity. When a
subscription lane is exhausted it goes to float("inf") and traffic silently
falls through to the next lane — which, for deepseek/deepseek-flash, means
paying ~$0.05/M instead of ~$0.005/M. That is not hypothetical: 6,787 calls and
$42.95 went to paid deepseek-direct in 7 days while a paid-for ollama
subscription still had 60% of its weekly pool free. Nothing alerted. The burn
was discovered by reading a bill.

So the failure mode is a SILENT CLIFF at the subscription boundary. This script
is the alarm for that cliff. It runs from cron with no LLM (no agent, no quota
spend, cannot fail because inference is unavailable).

WHAT IT REPORTS
---------------
For every subscription lane in SUBSCRIPTION_LANES:
  * regime (included / extra / exhausted) and the worst window's used_pct;
  * whether the lane is about to fall off (>= WARN_PCT);
  * whether it HAS fallen off (exhausted), plus which lane takes over and what
    that lane costs per million tokens, so the cost consequence is explicit.

Exit codes: 0 = nothing to say (or alert delivered), 1 = only if --strict and a
lane is exhausted. Empty stdout means "no message delivered" once the alert
path is used; cron delivers nothing.

DESIGN NOTES
------------
* Reads the RUNNING proxy's /quota when available — that is the same view
  routing uses, so the alert cannot disagree with the router. Falls back to
  computing from the tracker module directly when the proxy is down (a down
  proxy is its own alert, but it must not mask the quota story).
* Cooldown is delegated to operator_alert.py (topic-scoped, on-disk state), so
  a persistently-exhausted lane does not page every 15 minutes.
* Deliberately does NOT alert on the phantom-monthly case: `monthly_is_quota`
  false means the monthly number is a local estimate against an invented cap,
  not a quota. Alerting on it is what trained everyone to ignore the channel.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request

PROXY_QUOTA = os.environ.get("ZAI_QUOTA_URL", "http://127.0.0.1:9099/quota")
BOT_DIR = os.path.expanduser("~/.hermes/bot")
USAGE_DB = os.path.join(BOT_DIR, "zai_usage.db")
ENGINE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "engine")

# Lanes we pay a flat/subscription fee for. Burning these is free at the margin;
# falling off them is what costs money.
SUBSCRIPTION_LANES = ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4")

# What each lane costs per 1M tokens, used to make the consequence concrete.
# Only used for the message text; routing prices come from flat_router.
APPROX_RATE_PER_M = {
    "ollama_cloud": 0.005,
    "ollama_cloud_2": 0.005,
    "ollama_cloud_4": 0.005,
    "deepseek": 0.05,
    "openrouter": 2.28,
    "deepinfra": 0.36,
}

WARN_PCT = float(os.environ.get("QUOTA_ALERT_WARN_PCT", "90"))
CRIT_PCT = 100.0


def _quota_from_proxy() -> dict | None:
    """The router's own view. Preferred: alert == what routing acts on."""
    try:
        with urllib.request.urlopen(PROXY_QUOTA, timeout=8) as r:
            data = json.loads(r.read().decode())
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _quota_from_tracker() -> dict | None:
    """Fallback: compute directly. Used only when the proxy is unreachable."""
    try:
        sys.path.insert(0, os.path.abspath(os.path.join(ENGINE_DIR, "..")))
        sys.path.insert(0, os.path.abspath(ENGINE_DIR))
        from src import ollama_quota_tracker as oqt

        out = {}
        for lane in SUBSCRIPTION_LANES:
            try:
                out[lane] = oqt.get_quota_status(USAGE_DB, key_name=lane)
            except Exception:
                continue
        return out or None
    except Exception:
        return None


def _worst_window(info: dict) -> tuple[str, float]:
    """The window that governs: highest used_pct among GENUINE quotas.

    monthly counts only when monthly_is_quota is true. Otherwise the monthly
    figure is a local estimate against an invented cap (the 30d window contains
    the 7d one, so monthly >= weekly is arithmetic, not measurement) and
    alerting on it is noise.
    """
    cands = [
        ("session", float(info.get("session_used_pct") or 0.0)),
        ("weekly", float(info.get("weekly_used_pct") or 0.0)),
    ]
    if info.get("monthly_is_quota"):
        cands.append(("monthly", float(info.get("monthly_used_pct") or 0.0)))
    return max(cands, key=lambda c: c[1])


def _fmt_lane(lane: str, info: dict) -> str | None:
    regime = str(info.get("regime") or "unknown")
    window, pct = _worst_window(info)
    if regime == "included" and pct < WARN_PCT:
        return None

    tokens = ""
    for key in (f"{window}_tokens", "weekly_tokens", "session_tokens"):
        if info.get(key) is not None:
            tokens = f", {int(info[key]):,} tokens in window"
            break

    if regime == "exhausted" or pct >= CRIT_PCT:
        head = f"⚠️ {lane} EXHAUSTED ({window} {pct:.1f}%)"
        consequence = _fallback_lane(lane)
        return f"{head}{tokens} → traffic now bills to {consequence}"
    if regime == "extra":
        return f"🟡 {lane} in paid-overage ({window} {pct:.1f}%){tokens}"
    return f"🟡 {lane} nearly spent ({window} {pct:.1f}%{tokens})"


def _fallback_lane(exhausted_lane: str) -> str:
    """Name the lane that takes over, with its rate, so cost is never abstract."""
    try:
        sys.path.insert(0, os.path.abspath(os.path.join(ENGINE_DIR, "..")))
        sys.path.insert(0, os.path.abspath(ENGINE_DIR))
        import flat_router as fr

        ranked = fr.select_provider("deepseek/deepseek-flash")
        for cand in ranked:
            name = getattr(cand, "name", None)
            if name and name != exhausted_lane and name in APPROX_RATE_PER_M:
                return f"{name} (${APPROX_RATE_PER_M[name]:.3f}/M)"
        if ranked:
            name = getattr(ranked[0], "name", "?")
            return f"{name} (${APPROX_RATE_PER_M.get(name, 0.0):.3f}/M)"
    except Exception:
        pass
    return "the next paid lane"


def _deliver(text: str) -> int:
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "operator_alert.py")
    if not os.path.exists(script):
        print(text)
        return 0
    try:
        r = subprocess.run(
            [sys.executable, script, "--topic", "quota-cliff", "--text", text,
             "--cooldown", "21600"],
            capture_output=True, text=True, timeout=60,
        )
        out = (r.stdout or "").strip()
        if out:
            print(out)
        return r.returncode
    except Exception as e:
        print(text)
        print(f"(operator_alert failed: {e})", file=sys.stderr)
        return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true",
                    help="exit 1 when any lane is exhausted")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--dry-run", action="store_true", help="print, do not deliver")
    args = ap.parse_args(argv)

    quota = _quota_from_proxy()
    source = "proxy"
    if not quota:
        quota = _quota_from_tracker()
        source = "tracker"
    if not quota:
        # Nothing readable at all. That is a real fault, not a quiet night.
        msg = "⚠️ quota-cliff: cannot read ANY quota source (proxy and tracker both failed)"
        if args.dry_run:
            print(msg)
            return 1
        return _deliver(msg) or 1

    lines = []
    exhausted = []
    for lane in SUBSCRIPTION_LANES:
        info = quota.get(lane)
        if not isinstance(info, dict):
            continue
        line = _fmt_lane(lane, info)
        if line:
            lines.append(line)
            regime = str(info.get("regime") or "")
            _, pct = _worst_window(info)
            if regime == "exhausted" or pct >= CRIT_PCT:
                exhausted.append(lane)

    if args.json:
        print(json.dumps({"source": source, "lanes": {
            k: quota.get(k) for k in SUBSCRIPTION_LANES if k in quota
        }, "exhausted": exhausted}, indent=2, default=str))
        return 1 if (args.strict and exhausted) else 0

    if not lines:
        return 0

    msg = "💸 subscription lane headroom\n" + "\n".join(lines)
    if exhausted:
        msg += "\n\nRouting has moved off a subscription lane — the next lane bills per token."

    if args.dry_run:
        print(msg)
        return 1 if (args.strict and exhausted) else 0
    rc = _deliver(msg)
    return 1 if (args.strict and exhausted) else rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
