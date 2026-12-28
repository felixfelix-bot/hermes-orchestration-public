#!/usr/bin/env python3
"""kalman_state_audit.py — read-only audit for Phase 2 (Kalman extension gate).

Measures live noise/drift in the inputs available to the deterministic ranker
from the router usage DB (``zai_usage.db``) and Kalman/outcome sidecars:

  * effective cost per M ($/M) coefficient of variation per model/lane
  * latency per 1k completion tokens median / IQR ratio
  * error rate and empty-completion rate
  * Kalman sample coverage/uncertainty summary
  * whether per-axis quality outcome history (needed for quality-drift
    smoothing) exists at all

It emits a JSON report with ``needs_kalman_extension`` and reasons. By design,
Phase 2 only extends Kalman smoothing when enough observations show material
instability; otherwise the deterministic ranker uses existing inputs and the
phase is closed as not warranted. Never writes the DB.

Usage:
  scripts/fleet/kalman_state_audit.py [--db PATH] [--window-days 7] [--json]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import statistics
import time
from pathlib import Path

DEFAULT_DB = "~/.hermes/bot/zai_usage.db"
DEFAULT_KEV_HISTORY = "~/.hermes/state/fleet/kev_history.json"
DEFAULT_MIN_SAMPLES = 50
DEFAULT_MAX_COST_CV = 0.25
DEFAULT_MAX_LATENCY_IQR_RATIO = 0.50
DEFAULT_MAX_ERROR_RATE = 0.02
DEFAULT_MAX_EMPTY_RATE = 0.05


def _quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return vals[lo]
    frac = pos - lo
    return vals[lo] * (1 - frac) + vals[hi] * frac


def _stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "mean": None, "std": None, "cv": None,
                "median": None, "iqr_ratio": None}
    mean = sum(values) / len(values)
    std = statistics.pstdev(values) if len(values) > 1 else 0.0
    median = statistics.median(values)
    p25 = _quantile(values, 0.25)
    p75 = _quantile(values, 0.75)
    return {
        "n": len(values),
        "mean": round(mean, 6),
        "std": round(std, 6),
        "cv": round(std / abs(mean), 6) if mean else None,
        "median": round(median, 6),
        "iqr_ratio": round((p75 - p25) / abs(median), 6) if median else None,
    }


def _latency_backtest(values: list[float], history: int = 20,
                      alpha: float = 0.2) -> dict:
    """Causal comparison: rolling-median predictor vs EWMA on log latency.

    Used by the Phase 2 exit gate: Kalman/EWMA smoothing is only warranted when
    it consistently improves prediction error over the current robust median
    (at least 5% mean log-MAE improvement across enough groups).
    """
    vals = [float(v) for v in values if v and v > 0]
    if len(vals) < 2:
        return {"n": 0, "median_mae_log": None, "ewma_mae_log": None,
                "improvement_pct": None}
    hist: list[float] = []
    ew: float | None = None
    err_med = 0.0
    err_ew = 0.0
    n = 0
    for v in vals:
        logv = math.log(max(v, 1.0))
        if hist:
            med = statistics.median(hist[-history:])
            err_med += abs(math.log(max(med, 1.0)) - logv)
            err_ew += abs((ew if ew is not None else logv) - logv)
            n += 1
        hist.append(v)
        ew = logv if ew is None else (1.0 - alpha) * ew + alpha * logv
    if not n:
        return {"n": 0, "median_mae_log": None, "ewma_mae_log": None,
                "improvement_pct": None}
    med_mae = err_med / n
    ew_mae = err_ew / n
    imp = ((med_mae - ew_mae) / med_mae * 100.0) if med_mae else 0.0
    return {"n": n, "median_mae_log": round(med_mae, 6),
            "ewma_mae_log": round(ew_mae, 6),
            "improvement_pct": round(imp, 4)}


def _quality_history(path: Path) -> dict:
    try:
        if not path.is_file():
            return {"available": False, "reason": "kev_history_missing"}
        doc = json.loads(path.read_text() or "{}")
        hist = doc.get("history") if isinstance(doc, dict) else None
        if not isinstance(hist, dict) or not hist:
            return {"available": False,
                    "reason": "kev_history_empty",
                    "generated_at": doc.get("generated_at") if isinstance(doc, dict) else None}
        # Per-axis outcome quality drift requires numeric axis outcomes.
        has_scores = any(
            isinstance(v, dict) and any(
                k in v for k in ("axes", "quality_scores", "axis_scores", "quality_delta"))
            for v in hist.values())
        if not has_scores:
            return {"available": False,
                    "reason": "kev_history_has_no_per_axis_quality_scores",
                    "entries": len(hist)}
        return {"available": True, "entries": len(hist)}
    except Exception as exc:
        return {"available": False, "reason": f"error: {exc}"}


def audit(db_path: str | Path, *, window_days: float = 7.0,
          now: float | None = None, min_samples: int = DEFAULT_MIN_SAMPLES,
          max_cost_cv: float = DEFAULT_MAX_COST_CV,
          max_latency_iqr_ratio: float = DEFAULT_MAX_LATENCY_IQR_RATIO,
          max_error_rate: float = DEFAULT_MAX_ERROR_RATE,
          max_empty_rate: float = DEFAULT_MAX_EMPTY_RATE,
          kev_history: str | Path | None = None) -> dict:
    path = Path(os.path.expanduser(str(db_path)))
    now = time.time() if now is None else float(now)
    since = now - float(window_days) * 86400.0
    if not path.is_file():
        return {"ok": False, "error": "usage_db_missing", "db": str(path)}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(api_calls)")}
        if not cols:
            return {"ok": False, "error": "api_calls_missing", "db": str(path)}
        need = ("ts", "model", "key_name", "status_code", "duration_ms",
                "completion_tokens", "total_tokens", "cost_usd")
        missing = [c for c in need if c not in cols]
        if missing:
            return {"ok": False, "error": "api_calls_columns_missing",
                    "missing": missing, "db": str(path)}
        rows = conn.execute(
            "SELECT ts, model, key_name, status_code, duration_ms, "
            "completion_tokens, total_tokens, cost_usd FROM api_calls "
            "WHERE ts > ? ORDER BY ts", (since,)).fetchall()
        kalman = {"table": False, "samples": 0, "recent_24h": 0,
                  "avg_uncertainty": None}
        try:
            kcount = conn.execute(
                "SELECT COUNT(*) FROM kalman_samples").fetchone()[0]
            k24 = conn.execute(
                "SELECT COUNT(*) FROM kalman_samples WHERE ts > ?",
                (now - 86400.0,)).fetchone()[0]
            kunc = conn.execute(
                "SELECT AVG(uncertainty) FROM kalman_samples WHERE ts > ?",
                (since,)).fetchone()[0]
            kalman = {"table": True, "samples": int(kcount or 0),
                      "recent_24h": int(k24 or 0),
                      "avg_uncertainty": (round(float(kunc), 4)
                                          if kunc is not None else None)}
        except Exception:
            pass
    finally:
        conn.close()

    groups: dict[str, dict] = {}
    for _ts, model, key_name, status_code, duration_ms, completion_tokens, \
            total_tokens, cost_usd in rows:
        key = f"{key_name or '?'}::{model or '?'}"
        g = groups.setdefault(key, {"model": model, "lane": key_name,
                                    "calls": 0, "errors": 0,
                                    "successes": 0, "empty": 0,
                                    "_cost": [], "_latency": [],
                                    "_latency_ts": []})
        g["calls"] += 1
        ok = int(status_code or 0) == 200
        if not ok:
            g["errors"] += 1
        else:
            g["successes"] += 1
            comp = int(completion_tokens or 0)
            if comp == 0:
                g["empty"] += 1
            if duration_ms and comp > 0:
                lat_val = float(duration_ms) * 1000.0 / comp
                g["_latency"].append(lat_val)
                g["_latency_ts"].append((_ts, lat_val))
            if cost_usd is not None and total_tokens and int(total_tokens) > 0:
                g["_cost"].append(float(cost_usd) * 1_000_000.0
                                  / float(total_tokens))

    out_groups: list[dict] = []
    reasons: list[str] = []
    for key in sorted(groups):
        g = groups[key]
        calls = g["calls"]
        cost = _stats(g.pop("_cost"))
        latency = _stats(g.pop("_latency"))
        lat_seq = [v for _, v in sorted(g.pop("_latency_ts") or [])]
        error_rate = g["errors"] / calls if calls else 0.0
        empty_rate = (g["empty"] / g["successes"]
                      if g["successes"] else 0.0)
        backtest = (_latency_backtest(lat_seq)
                    if calls >= min_samples else None)
        g.update({"cost_per_m": cost, "latency_per_1k_output": latency,
                  "latency_smoothing_backtest": backtest,
                  "error_rate": round(error_rate, 6),
                  "empty_rate": round(empty_rate, 6)})
        out_groups.append(g)
        if calls < min_samples:
            continue
        if cost.get("cv") is not None and cost["cv"] > max_cost_cv:
            reasons.append(f"{key}: cost_cv {cost['cv']} > {max_cost_cv}")
        if (latency.get("iqr_ratio") is not None
                and latency["iqr_ratio"] > max_latency_iqr_ratio):
            reasons.append(
                f"{key}: latency_iqr_ratio {latency['iqr_ratio']} > "
                f"{max_latency_iqr_ratio}")
        if error_rate > max_error_rate:
            reasons.append(f"{key}: error_rate {error_rate:.4f} > "
                           f"{max_error_rate}")
        if empty_rate > max_empty_rate:
            reasons.append(f"{key}: empty_rate {empty_rate:.4f} > "
                           f"{max_empty_rate}")

    # Exit gate: latency IQR noise alone only warrants smoothing when a causal
    # backtest shows consistent improvement over the current rolling median.
    bt_groups = [g["latency_smoothing_backtest"] for g in out_groups
                 if isinstance(g.get("latency_smoothing_backtest"), dict)
                 and (g.get("latency_smoothing_backtest") or {}).get("n")]
    imps = [float(b["improvement_pct"]) for b in bt_groups
            if b.get("improvement_pct") is not None]
    consistent_latency = bool(imps) and (
        sum(1 for x in imps if x >= 5.0) >= max(1, math.ceil(len(imps) / 2))
        and (sum(imps) / len(imps)) >= 5.0)
    latency_backtest = {
        "groups": len(bt_groups),
        "improvement_pct": [round(x, 4) for x in imps],
        "mean_improvement_pct": round(sum(imps) / len(imps), 4) if imps else None,
        "consistent_improvement": consistent_latency,
    }
    hard_reasons = [r for r in reasons
                    if not r.split(": ", 1)[-1].startswith("latency_iqr_ratio")]
    latency_noise = [r for r in reasons
                     if r.split(": ", 1)[-1].startswith("latency_iqr_ratio")]
    needs = bool(hard_reasons) or (bool(latency_noise)
                                   and consistent_latency)

    qpath = Path(os.path.expanduser(str(
        kev_history or DEFAULT_KEV_HISTORY)))
    qhist = _quality_history(qpath)
    return {
        "ok": True,
        "db": str(path),
        "window_days": window_days,
        "rows": len(rows),
        "min_samples": min_samples,
        "thresholds": {
            "max_cost_cv": max_cost_cv,
            "max_latency_iqr_ratio": max_latency_iqr_ratio,
            "max_error_rate": max_error_rate,
            "max_empty_rate": max_empty_rate,
        },
        "groups": out_groups,
        "kalman_samples": kalman,
        "quality_drift": qhist,
        "latency_backtest": latency_backtest,
        "needs_kalman_extension": needs,
        "reasons": reasons,
        "extension_reasons": (hard_reasons if hard_reasons else
                              (latency_noise if needs else [])),
        "recommendation": (
            "extend-kalman-smoothing" if needs
            else "not-warranted-deterministic-scorer-suffices"),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--window-days", type=float, default=7.0)
    ap.add_argument("--min-samples", type=int, default=DEFAULT_MIN_SAMPLES)
    ap.add_argument("--kev-history", default=DEFAULT_KEV_HISTORY)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report = audit(args.db, window_days=args.window_days,
                   min_samples=args.min_samples,
                   kev_history=args.kev_history)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        if not report.get("ok"):
            print(f"audit failed: {report.get('error')}")
            return 2
        print(f"rows={report['rows']} window={report['window_days']}d "
              f"groups={len(report['groups'])} "
              f"recommendation={report['recommendation']}")
        for reason in report["reasons"]:
            print(f"  - {reason}")
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
