#!/usr/bin/env python3
"""route_visibility.py — per-response route headers + last-route query/format.

Pure helpers used by zai_proxy and router_status.py. Never logs secrets.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any


def route_headers(requested_model: str | None = None,
                  served_model: str | None = None,
                  served_lane: str | None = None,
                  tier: str | None = None,
                  effective_cost_per_m: float | None = None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    def add(name, value):
        if value is None:
            return
        s = str(value).strip()
        if s:
            out.append((name, s))
    add("X-Hermes-Requested-Model", requested_model)
    add("X-Hermes-Served-Model", served_model)
    add("X-Hermes-Served-Lane", served_lane)
    add("X-Hermes-Tier", tier)
    if effective_cost_per_m is not None:
        try:
            c = float(effective_cost_per_m)
            if c == c and c not in (float("inf"), float("-inf")):
                add("X-Hermes-Effective-Cost-Per-M", f"{c:.6f}")
        except (TypeError, ValueError):
            pass
    return out


def latest_route(usage_db: str | Path | None = None,
                 session: str | None = None) -> dict[str, Any]:
    """Return the latest api_calls row + matching tier_resolutions row."""
    db = Path(os.path.expanduser(str(usage_db or (
        Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
        / "bot" / "zai_usage.db"))))
    if not db.is_file():
        return {"ok": False, "error": "usage_db_missing", "db": str(db)}
    try:
        conn = sqlite3.connect(str(db), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(api_calls)")}
            if not cols:
                return {"ok": False, "error": "api_calls_missing"}
            q = "SELECT * FROM api_calls"
            params: list[Any] = []
            if session and "session_id" in cols:
                q += " WHERE session_id = ?"
                params.append(session)
            q += " ORDER BY ts DESC LIMIT 1"
            row = conn.execute(q, params).fetchone()
            if row is None and session:
                return latest_route(db, session=None)
            if row is None:
                return {"ok": False, "error": "no_calls"}
            rec = {k: row[k] for k in row.keys()}
            tier_rec = None
            try:
                tcols = {r[1] for r in conn.execute("PRAGMA table_info(tier_resolutions)")}
                if tcols:
                    tq = "SELECT * FROM tier_resolutions"
                    tp: list[Any] = []
                    if session and "session_id" in tcols:
                        tq += " WHERE session_id = ?"
                        tp.append(session)
                    tq += " ORDER BY ts DESC LIMIT 1"
                    tr = conn.execute(tq, tp).fetchone()
                    if tr is not None:
                        tier_rec = {k: tr[k] for k in tr.keys()}
            except Exception:
                tier_rec = None
            superseded_warning = None
            if tier_rec:
                try:
                    cands = json.loads(tier_rec.get("candidates") or "[]")
                    if isinstance(cands, list):
                        resolved = tier_rec.get("resolved_model")
                        for cand in cands:
                            if (isinstance(cand, dict)
                                    and cand.get("model") == resolved
                                    and cand.get("superseded_warning")):
                                superseded_warning = cand["superseded_warning"]
                                break
                except Exception:
                    superseded_warning = None
            cost = rec.get("cost_usd")
            tokens = rec.get("total_tokens") or 0
            cost_per_m = None
            try:
                if cost is not None and int(tokens) > 0:
                    cost_per_m = round(float(cost) / (int(tokens) / 1_000_000), 6)
            except Exception:
                pass
            return {
                "ok": True,
                "ts": rec.get("ts"),
                "requested_model": (tier_rec or {}).get("tier") or rec.get("model"),
                "tier": (tier_rec or {}).get("tier") or rec.get("tier"),
                "tier_reason": (tier_rec or {}).get("reason"),
                "tier_resolved_model": (tier_rec or {}).get("resolved_model"),
                "resolved_model": rec.get("model"),
                "served_lane": rec.get("key_name"),
                "cost_usd": cost,
                "cost_per_m": cost_per_m,
                "cost_source": rec.get("cost_source"),
                "prompt_tokens": rec.get("prompt_tokens"),
                "completion_tokens": rec.get("completion_tokens"),
                "total_tokens": tokens,
                "duration_ms": rec.get("duration_ms"),
                "session_id": rec.get("session_id"),
                "status_code": rec.get("status_code"),
                "superseded_warning": superseded_warning,
            }
        finally:
            conn.close()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def format_route(rec: dict[str, Any]) -> str:
    if not rec.get("ok"):
        return f"route-status unavailable: {rec.get('error', 'unknown')}"
    tier = rec.get("tier") or rec.get("requested_model") or "-"
    model = rec.get("resolved_model") or "-"
    lane = rec.get("served_lane") or "-"
    cost = rec.get("cost_usd")
    cpm = rec.get("cost_per_m")
    cost_s = f"${float(cost):.6f}" if isinstance(cost, (int, float)) else "cost=?"
    cpm_s = f" (${float(cpm):.4f}/M)" if isinstance(cpm, (int, float)) else ""
    toks = rec.get("total_tokens")
    toks_s = f" tokens={toks}" if toks is not None else ""
    warn_s = ""
    if rec.get("superseded_warning"):
        warn_s = " | WARN superseded-snapshot-selected"
    return f"{tier} -> {model} via {lane} | {cost_s}{cpm_s}{toks_s}{warn_s}"
