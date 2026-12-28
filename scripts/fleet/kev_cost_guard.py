#!/usr/bin/env python3
"""kev_cost_guard.py — hard remote-inference cost guard for Kev.

Remote Kev (OpenRouter `/api/alpha/decisions`) is allowed only while Kev's
remote spend is strictly below `max_remote_cost_share` (default 1%) of total
fleet inference spend over the guard window AND below the daily USD backstop.
Missing/unreadable total-spend evidence fails CLOSED. A kill-switch file blocks
all remote Kev calls immediately. Never logs secrets.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

try:
    import yaml
except Exception:  # pragma: no cover
    yaml = None

DEFAULTS: dict[str, Any] = {
    "max_remote_cost_share": 0.01,
    "window_hours": 24,
    "max_remote_daily_usd": 0.50,
    "fail_closed": True,
    "kill_switch_file": "~/.hermes/bot/.kev_remote_disabled",
    "remote_spend_log": "~/.hermes/bot/kev_remote_spend.jsonl",
    "usage_db": "~/.hermes/bot/zai_usage.db",
    "openrouter_rate_usd_per_m_input": 0.042,
}


def _config_path() -> Path:
    env = os.environ.get("KEV_BACKENDS_CONFIG", "").strip()
    if env:
        return Path(env).expanduser()
    hermes = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
    return hermes / "bot" / "kev_backends.yaml"


def load_guard_config(cfg: dict | None = None) -> dict[str, Any]:
    out = dict(DEFAULTS)
    if cfg is not None:
        g = cfg.get("cost_guard") if isinstance(cfg, dict) else None
        if isinstance(g, dict):
            out.update(g)
        return out
    try:
        p = _config_path()
        if p.is_file() and yaml is not None:
            raw = yaml.safe_load(p.read_text()) or {}
            g = raw.get("cost_guard")
            if isinstance(g, dict):
                out.update(g)
    except Exception:
        pass
    return out


def _path(value: str, env_name: str | None = None) -> Path:
    if env_name:
        override = os.environ.get(env_name, "").strip()
        if override:
            value = override
    return Path(os.path.expanduser(str(value)))


def total_inference_cost(window_hours: float, now: float,
                         usage_db: str | Path | None = None) -> float:
    db = Path(os.path.expanduser(str(usage_db))) if usage_db else _path(
        load_guard_config()["usage_db"], "HERMES_USAGE_DB")
    if not db.is_file():
        return 0.0
    try:
        conn = sqlite3.connect(str(db), timeout=5)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(api_calls)")}
            if "cost_usd" not in cols or "ts" not in cols:
                return 0.0
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd),0) FROM api_calls WHERE ts > ?",
                (now - window_hours * 3600,)).fetchone()
            return max(0.0, float(row[0] or 0.0))
        finally:
            conn.close()
    except Exception:
        return 0.0


def kev_remote_spend(window_hours: float, now: float,
                     spend_log: str | Path | None = None) -> float:
    p = Path(os.path.expanduser(str(spend_log))) if spend_log else _path(
        load_guard_config()["remote_spend_log"], "KEV_REMOTE_SPEND_LOG")
    if not p.is_file():
        return 0.0
    total = 0.0
    cutoff = now - window_hours * 3600
    try:
        for raw in p.read_text(errors="ignore").splitlines():
            try:
                rec = json.loads(raw)
                ts = float(rec.get("ts") or 0)
                if ts > cutoff:
                    total += max(0.0, float(rec.get("cost_usd") or 0.0))
            except Exception:
                continue
    except Exception:
        return 0.0
    return total


def check_remote_allowed(now: float | None = None, cfg: dict | None = None,
                         usage_db: str | Path | None = None,
                         spend_log: str | Path | None = None) -> tuple[bool, str, dict]:
    now = time.time() if now is None else float(now)
    g = load_guard_config(cfg)
    window_h = float(g.get("window_hours") or 24)
    max_share = float(g.get("max_remote_cost_share") or 0.01)
    max_daily = float(g.get("max_remote_daily_usd") or 0.0)
    fail_closed = bool(g.get("fail_closed", True))
    kill = _path(str(g.get("kill_switch_file") or DEFAULTS["kill_switch_file"]),
                 "KEV_KILL_SWITCH")
    stats = {"window_hours": window_h, "max_remote_cost_share": max_share,
             "max_remote_daily_usd": max_daily}
    try:
        if kill.exists():
            stats.update(reason="kill_switch")
            return False, "kill_switch", stats
    except Exception:
        if fail_closed:
            return False, "kill_switch_unreadable", stats
    udb = (Path(usage_db) if usage_db else
           _path(str(g.get("usage_db") or DEFAULTS["usage_db"]), "HERMES_USAGE_DB"))
    slog = (Path(spend_log) if spend_log else
            _path(str(g.get("remote_spend_log") or DEFAULTS["remote_spend_log"]),
                  "KEV_REMOTE_SPEND_LOG"))
    total = total_inference_cost(window_h, now, udb)
    kev = kev_remote_spend(window_h, now, slog)
    # daily-cap window uses the same guard window (24h default)
    share = (kev / total) if total > 0 else 0.0
    stats.update(total_inference_usd=round(total, 6),
                 kev_remote_usd=round(kev, 6),
                 kev_remote_share=round(share, 6))
    if total <= 0:
        if fail_closed:
            return False, "no_total_spend_evidence", stats
        # explicit fail-open is only possible when total spend is proven > 0 above
        return False, "no_total_spend_evidence", stats
    if share >= max_share:
        return False, "share_exceeded", stats
    if max_daily > 0 and kev >= max_daily:
        return False, "daily_cap", stats
    return True, "ok", stats


def record_remote_spend(usage: dict | None, model: str = "",
                        now: float | None = None, cfg: dict | None = None
                        ) -> float:
    g = load_guard_config(cfg)
    now = time.time() if now is None else float(now)
    usage = usage if isinstance(usage, dict) else {}
    tokens = 0
    for key in ("prompt_tokens", "input_tokens", "total_tokens"):
        try:
            v = int(usage.get(key) or 0)
        except (TypeError, ValueError):
            v = 0
        if v > tokens:
            tokens = v
    cost = usage.get("cost")
    try:
        cost = float(cost) if cost is not None else None
    except (TypeError, ValueError):
        cost = None
    if cost is None:
        rate = float(g.get("openrouter_rate_usd_per_m_input") or 0.042)
        cost = tokens / 1_000_000.0 * rate
    rec = {"ts": now, "model": model or "jaredpalmer/kev-4b",
           "tokens": tokens, "cost_usd": round(max(0.0, cost), 9)}
    p = _path(str(g.get("remote_spend_log") or DEFAULTS["remote_spend_log"]),
              "KEV_REMOTE_SPEND_LOG")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except Exception:
        pass
    return rec["cost_usd"]
