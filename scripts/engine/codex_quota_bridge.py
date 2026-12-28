#!/usr/bin/env python3
"""codex_quota_bridge — surface OpenAI (Codex) quota + traffic to the burn viz.

The periodic burn overview (price_viz.py -> Signal) knows the z.ai/ollama/…
lanes but not OpenAI. This bridge reads

  * quota  — GET https://chatgpt.com/backend-api/wham/usage via the single-flight
             Codex holder (the same credential the router owns), parsed by
             ``balance_collectors.parse_codex_usage``; and
  * traffic — tokens/calls for key_name='openai_codex' from zai_usage.db,

and writes a small snapshot to ``~/.hermes/bot/codex_quota.json`` that price_viz
overlays onto its quota state. Best-effort: any failure is recorded in the
snapshot (``error``), never raised, so the viz can always render.

Usage:  python3 scripts/engine/codex_quota_bridge.py [--write]
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sqlite3
import sys
import time
import subprocess
import urllib.request

ENGINE = pathlib.Path(__file__).resolve().parent
for _p in (str(ENGINE), str(ENGINE / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import codex_lane as cl                                    # noqa: E402
from balance_collectors import parse_codex_usage           # noqa: E402

OUT_PATH = pathlib.Path.home() / ".hermes" / "bot" / "codex_quota.json"
USAGE_DB = pathlib.Path.home() / ".hermes" / "bot" / "zai_usage.db"
USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

#: Alert when the Codex weekly window is this used (operator visibility).
ALERT_PCT_DEFAULT = 80.0


def alert_needed(snap: dict, threshold: float = ALERT_PCT_DEFAULT) -> bool:
    """True when the snapshot's used_pct crosses the alert threshold."""
    used = snap.get("used_pct")
    if not isinstance(used, (int, float)):
        return False
    return float(used) >= float(threshold)


def _maybe_alert(snap: dict, threshold: float = ALERT_PCT_DEFAULT) -> None:
    """Best-effort operator alert via operator_alert.py. Never raises.

    Fired by the hourly viz render (price_viz -> this bridge), with a 6h
    cooldown in operator_alert so a hot window does not spam.
    """
    if not alert_needed(snap, threshold):
        return
    alert = pathlib.Path.home() / ".hermes" / "scripts" / "operator_alert.py"
    if not alert.exists():
        return
    try:
        subprocess.run(
            [sys.executable, str(alert), "--topic", "codex-quota",
             "--cooldown", "21600", "--text",
             f"OpenAI Codex usage {float(snap.get('used_pct')):.0f}% "
             f"(plan {snap.get('plan_type')}) — spatial/review lane headroom low"],
            timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:                                          # noqa: BLE001
        pass


def _traffic(db_path, window_seconds: int) -> tuple[int, int]:
    """(tokens, calls) for the openai_codex lane over the window. 0,0 on error."""
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        try:
            row = con.execute(
                "SELECT COALESCE(SUM(total_tokens),0), COUNT(*) FROM api_calls "
                "WHERE key_name=? AND ts > ?",
                ("openai_codex", int(time.time()) - window_seconds)).fetchone()
        finally:
            con.close()
        return int(row[0]), int(row[1])
    except Exception:                                          # noqa: BLE001
        return 0, 0


def collect(usage_db: pathlib.Path | None = None) -> dict:
    """Build the snapshot. Never raises; failures land under ``error``."""
    snap: dict = {"source": "codex_quota_bridge", "collected_at": time.time()}
    try:
        tok, acct = cl.default_holder().get_token()
        req = urllib.request.Request(
            USAGE_URL, headers={**cl.codex_headers(tok, acct), "Accept": "application/json"})
        raw = json.loads(urllib.request.urlopen(req, timeout=20).read())
        usage = parse_codex_usage(raw)
        if usage is None:
            snap["error"] = "unparseable /wham/usage payload"
        else:
            snap.update({
                "plan_type": usage.plan_type,
                "used_pct": usage.used_pct,
                "remaining_pct": max(0.0, 100.0 - usage.used_pct),
                "window_seconds": usage.limit_window_seconds,
                "reset_at": usage.reset_at,
                "is_exhausted": bool(usage.used_pct >= 100.0 or usage.limit_reached),
            })
    except Exception as exc:                                   # noqa: BLE001
        snap["error"] = f"{type(exc).__name__}: {exc}"

    db = usage_db or USAGE_DB
    t7, c7 = _traffic(db, 7 * 86400)
    t30, c30 = _traffic(db, 30 * 86400)
    snap.update({"tokens_7d": t7, "calls_7d": c7, "tokens_30d": t30, "calls_30d": c30})
    return snap


def write_snapshot(snap: dict, path: pathlib.Path | None = None) -> pathlib.Path:
    p = path or OUT_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(snap, indent=2))
    os.replace(tmp, p)
    return p


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args()
    snap = collect()
    if args.write:
        write_snapshot(snap)
    _maybe_alert(snap, float(os.environ.get("CODEX_QUOTA_ALERT_PCT", ALERT_PCT_DEFAULT)))
    print(json.dumps(snap, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
