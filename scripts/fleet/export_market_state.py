#!/usr/bin/env python3
"""export_market_state.py — compact global market snapshot for router federation.

Writes a SMALL JSON summary of the shared market state (never the 500 MB
zai_usage.db): provider balances, key health, measured rates, quota, pricing
policy, dispatch headroom. Designed to be replicated read-only to the peer so a
warm-standby router can make informed decisions.

No secrets are included (only provider names, fractions, rates, percentages).

See docs/PLAN-live-router-federation.md (D-125).
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import time
from pathlib import Path

HOME = Path.home()
BOT = HOME / ".hermes" / "bot"
OUT_DIR = HOME / ".hermes" / "state" / "router-market"
OUT = OUT_DIR / "market_state.json"


def _read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default if default is not None else {}


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return bool(conn.execute(
            "select 1 from sqlite_master where type='table' and name=?", (name,)
        ).fetchone())
    except sqlite3.Error:
        return False


def _latest_provider_balances() -> list[dict]:
    out = []
    db = BOT / "api_burn.db"
    if not db.exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        if not _table_exists(conn, "provider_balances"):
            return out
        rows = conn.execute(
            "select provider, collected_at, usage_fraction, limit_remaining, "
            "is_unlimited, is_free_tier from provider_balances "
            "where (provider, collected_at) in "
            "(select provider, max(collected_at) from provider_balances group by provider)"
        ).fetchall()
        for provider, ts, frac, remaining, unlimited, free in rows:
            out.append({
                "provider": provider, "collected_at": ts,
                "usage_fraction": frac, "limit_remaining": remaining,
                "is_unlimited": bool(unlimited), "is_free_tier": bool(free),
            })
        conn.close()
    except sqlite3.Error:
        pass
    return out


def _latest_key_health() -> list[dict]:
    out = []
    db = BOT / "zai_usage.db"
    if not db.exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        for table in ("key_health", "provider_health"):
            if not _table_exists(conn, table):
                continue
            cols = [r[1] for r in conn.execute(f"pragma table_info({table})")]
            tcol = "ts" if "ts" in cols else cols[0]
            keep = [c for c in ("key", "provider", "healthy", "state", "backoff_until",
                                "locked", "unfunded_until") if c in cols]
            if not keep:
                continue
            for row in conn.execute(
                f"select {','.join(keep)} from {table} order by {tcol} desc limit 20"
            ):
                out.append(dict(zip(keep, row)))
        conn.close()
    except sqlite3.Error:
        pass
    return out


def _latest_measured_rates() -> list[dict]:
    out = []
    db = BOT / "zai_usage.db"
    if not db.exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        if not _table_exists(conn, "measured_rates"):
            return out
        cols = [r[1] for r in conn.execute("pragma table_info(measured_rates)")]
        keep = [c for c in ("provider", "model", "rate", "rate_usd_per_m",
                            "effective_price_usd_per_m", "ts", "updated_at") if c in cols]
        tcol = "ts" if "ts" in cols else ("updated_at" if "updated_at" in cols else cols[0])
        for row in conn.execute(
            f"select {','.join(keep)} from measured_rates order by {tcol} desc limit 50"
        ):
            out.append(dict(zip(keep, row)))
        conn.close()
    except sqlite3.Error:
        pass
    return out


def collect() -> dict:
    return {
        "node": os.environ.get("ROUTER_NODE", socket.gethostname()),
        "ts": int(time.time()),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "quota": _read_json(BOT / "zai_proxy_state.json", {}),
        "provider_balances": _latest_provider_balances(),
        "key_health": _latest_key_health(),
        "measured_rates": _latest_measured_rates(),
        "kalman_pricing": _read_json(BOT / "kalman_pricing.json", {}),
        "pressure_policy": _read_json(BOT / "pressure_policy.json", {}),
        "dispatch_headroom": _read_json(BOT / "dispatch_headroom.json", {}),
    }


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    state = collect()
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(OUT)
    print(f"[market-state] wrote {OUT} ({OUT.stat().st_size} bytes, "
          f"{len(state['provider_balances'])} balances, {len(state['key_health'])} health)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
