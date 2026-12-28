#!/usr/bin/env python3
"""kev_viz — Kev decision/usage/outcome panels for the daily fleet digest.

Reads only local state:
  * kev_routing.jsonl (decisions)
  * kev_outcomes.jsonl (task outcomes)
  * kanban boards + applied-state (coverage/ownership)
  * zai_usage.db (model-level cost/empty/error/latency)

Renders PNGs into ~/.hermes/viz (or --outdir). Never writes routing state.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
KANBAN = HERMES / "kanban" / "boards"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
ROUTING = BOT / "kev_routing.jsonl"
OUTCOMES = HERMES / "state" / "fleet" / "kev_outcomes.jsonl"
APPLIED = BOT / "quality_band_applied.json"
KEV_STATE = BOT / "kev_applied_models.json"
USAGE = BOT / "zai_usage.db"
LIVE_COSTS = HERMES / "state" / "fleet" / "kev_model_costs.json"
DEFAULT_OUTDIR = HERMES / "viz"
ACTIVE = ("ready", "blocked", "todo", "triage", "running")
BAND_COLORS = {"economy": "#4C78A8", "standard": "#F58518",
               "premium": "#E45756", "unknown": "#9D9D9D"}
MODEL_COLORS = ["#4C78A8", "#F58518", "#E45756", "#72B7B2", "#54A24B",
                "#EECA3B", "#B279A2", "#FF9DA6", "#9D755D", "#BAB0AC"]


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _days(days: int) -> list[str]:
    now = datetime.now(timezone.utc)
    return [datetime.fromtimestamp(now.timestamp() - i * 86400,
                                   tz=timezone.utc).strftime("%m-%d")
            for i in range(days - 1, -1, -1)]


def _day(ts: float) -> str:
    return datetime.fromtimestamp(float(ts or 0), tz=timezone.utc).strftime("%m-%d")


def _decisions(days: int) -> list[dict]:
    since = time.time() - days * 86400
    return [d for d in _read_jsonl(ROUTING)
            if d.get("kind") == "model" and float(d.get("ts") or 0) >= since]


def _outcomes(days: int) -> list[dict]:
    since = time.time() - days * 86400
    return [d for d in _read_jsonl(OUTCOMES)
            if float(d.get("ts") or 0) >= since]


def _boards() -> list[str]:
    try:
        return [str(b) for b in (json.loads(POLICY.read_text()).get("boards") or [])]
    except Exception:
        return []


def _active_cards() -> list[dict]:
    out = []
    q = ",".join("?" for _ in ACTIVE)
    for board in _boards():
        db = KANBAN / board / "kanban.db"
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            rows = con.execute(
                f"SELECT id,status,model_override FROM tasks "
                f"WHERE status IN ({q})", ACTIVE).fetchall()
            con.close()
            for r in rows:
                d = dict(r)
                d["board"] = board
                out.append(d)
        except Exception:
            continue
    return out


def _model_costs(days: int) -> list[dict]:
    # The live proxy writes on node-f; the node-a usage DB is historical. The
    # hourly snapshot is the live model-level cost truth for these panels.
    try:
        data = json.loads(LIVE_COSTS.read_text())
        rows = []
        for m in data.get("models") or []:
            rows.append({"model": m.get("model"), "calls": m.get("calls"),
                         "tokens": m.get("tokens"), "cost": m.get("cost_usd"),
                         "empty": m.get("empty"), "errors": m.get("errors"),
                         "latency": m.get("latency_p50_ms")})
        if rows:
            return rows
    except Exception:
        pass
    since = time.time() - days * 86400
    try:
        con = sqlite3.connect(f"file:{USAGE}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT model, COUNT(*) calls, COALESCE(SUM(total_tokens),0) tokens, "
            "COALESCE(SUM(cost_usd),0) cost, "
            "SUM(CASE WHEN status_code=200 AND COALESCE(completion_tokens,0)=0 "
            "THEN 1 ELSE 0 END) empty, "
            "SUM(CASE WHEN status_code>=400 OR error IS NOT NULL THEN 1 ELSE 0 END) errors, "
            "AVG(duration_ms) latency "
            "FROM api_calls WHERE ts>=? GROUP BY model", (since,)).fetchall()
        con.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _bar(path: Path, labels, values, title, ylabel, colors=None):
    fig, ax = plt.subplots(figsize=(10, 4.5))
    ax.bar(labels, values, color=colors or "#4C78A8")
    ax.set_title(title)
    ax.set_ylabel(ylabel)
    ax.tick_params(axis="x", rotation=30)
    for i, v in enumerate(values):
        ax.text(i, v, str(v), ha="center", va="bottom", fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return path


def render_decisions(outdir: Path, days: int = 7) -> Path:
    ds = _decisions(days)
    dates = _days(days)
    by = defaultdict(Counter)
    for d in ds:
        by[_day(d.get("ts"))][d.get("band") or "unknown"] += 1
    bands = ["economy", "standard", "premium", "unknown"]
    fig, ax = plt.subplots(figsize=(10, 4.5))
    bottom = [0] * len(dates)
    for b in bands:
        vals = [by[d][b] for d in dates]
        if not any(vals):
            continue
        ax.bar(dates, vals, bottom=bottom, label=b,
               color=BAND_COLORS.get(b, "#9D9D9D"))
        bottom = [x + y for x, y in zip(bottom, vals)]
    ax.set_title(f"Kev decisions by band ({days}d)")
    ax.set_ylabel("decisions")
    ax.legend(loc="upper right", fontsize=8)
    ax.tick_params(axis="x", rotation=30)
    fig.tight_layout()
    out = outdir / "kev-decisions-7d.png"
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out


def render_model_mix(outdir: Path, days: int = 7) -> Path:
    ds = _decisions(days)
    dates = _days(days)
    counts = Counter(d.get("chosen_model") or "(none)" for d in ds)
    top = [m for m, _ in counts.most_common(8)]
    by = defaultdict(Counter)
    for d in ds:
        by[_day(d.get("ts"))][d.get("chosen_model") or "(none)"] += 1
    fig, ax = plt.subplots(figsize=(10, 4.8))
    bottom = [0] * len(dates)
    for i, m in enumerate(top):
        vals = [by[d][m] for d in dates]
        if not any(vals):
            continue
        ax.bar(dates, vals, bottom=bottom, label=m[:28],
               color=MODEL_COLORS[i % len(MODEL_COLORS)])
        bottom = [x + y for x, y in zip(bottom, vals)]
    ax.set_title(f"Kev chosen models ({days}d)")
    ax.set_ylabel("decisions")
    ax.legend(loc="upper right", fontsize=7, ncol=2)
    ax.tick_params(axis="x", rotation=30)
    fig.tight_layout()
    out = outdir / "kev-model-mix-7d.png"
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out


def render_fallbacks(outdir: Path, days: int = 7) -> Path:
    ds = _decisions(days)
    c = Counter()
    for d in ds:
        if d.get("fallback_reason"):
            c[d["fallback_reason"]] += 1
        src = d.get("band_source")
        if src and src != "band":
            c[f"band:{src}"] += 1
    labels = list(c) or ["none"]
    values = [c.get(l, 0) for l in labels]
    return _bar(outdir / "kev-fallbacks-7d.png", labels, values,
                f"Kev fallbacks / band-starved ({days}d)", "events",
                "#E45756")


def render_coverage(outdir: Path) -> Path:
    applied = _read(APPLIED, {}) or {}
    kev = _read(KEV_STATE, {}) or {}
    cards = _active_cards()
    bands = Counter()
    manual = 0
    for c in cards:
        key = f"{c['board']}/{c['id']}"
        band = (applied.get(key) or {}).get("band") or "unknown"
        bands[band] += 1
        if c.get("model_override") and key not in applied and key not in kev:
            manual += 1
    labels = list(bands) or ["none"]
    values = [bands.get(l, 0) for l in labels]
    colors = [BAND_COLORS.get(l, "#9D9D9D") for l in labels]
    path = _bar(outdir / "kev-coverage.png", labels, values,
                f"Active cards by band (manual pins={manual})", "cards", colors)
    return path


def render_cost_quality(outdir: Path, days: int = 7) -> Path:
    ds = _decisions(days)
    band_by_model = {}
    for d in ds:
        if d.get("chosen_model"):
            band_by_model[d["chosen_model"]] = d.get("band") or "unknown"
    rows = [r for r in _model_costs(days) if r.get("tokens")]
    fig, ax = plt.subplots(figsize=(10, 5))
    for r in rows:
        cost = (r["cost"] or 0) / r["tokens"] * 1e6
        empty = (r["empty"] or 0) / max(1, r["calls"])
        err = (r["errors"] or 0) / max(1, r["calls"])
        band = band_by_model.get(r["model"], "unknown")
        ax.scatter(cost, empty + err, s=max(20, min(1200, r["calls"] / 20)),
                   color=BAND_COLORS.get(band, "#9D9D9D"), alpha=0.8,
                   label=band)
        ax.annotate(str(r["model"])[:24], (cost, empty + err),
                    fontsize=7, xytext=(3, 3), textcoords="offset points")
    ax.set_xlabel("realized $/Mtok")
    ax.set_ylabel("empty + error rate")
    ax.set_title(f"Kev model cost vs quality ({days}d, bubble=calls)")
    handles = {h.get_label(): h for h in ax.collections if h.get_label() in BAND_COLORS}
    if handles:
        ax.legend(handles.values(), handles.keys(), fontsize=8)
    fig.tight_layout()
    out = outdir / "kev-cost-quality.png"
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out


def render_confidence(outdir: Path, days: int = 7) -> Path:
    ds = _decisions(days)
    conf = [d["kev_confidence"] for d in ds
            if isinstance(d.get("kev_confidence"), (int, float))]
    qm = [d["quality_margin"] for d in ds
          if isinstance(d.get("quality_margin"), (int, float))]
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.2))
    axes[0].hist(conf, bins=10, color="#4C78A8")
    axes[0].set_title("Kev best-model confidence")
    axes[0].set_xlabel("confidence")
    axes[0].set_ylabel("decisions")
    axes[1].hist(qm, bins=10, color="#54A24B")
    axes[1].set_title("Kev quality margin")
    axes[1].set_xlabel("score (0=low, 2=high)")
    low = sum(1 for c in conf if c < 0.6)
    fig.suptitle(f"low-confidence (<0.6): {low}/{len(conf)}")
    fig.tight_layout()
    out = outdir / "kev-confidence.png"
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out


def render_bands_taskclass(outdir: Path, days: int = 7) -> Path:
    ds = _decisions(days)
    classes = sorted({d.get("task_class") or "general" for d in ds})
    bands = ["economy", "standard", "premium"]
    mat = [[0] * len(bands) for _ in classes]
    for d in ds:
        c = d.get("task_class") or "general"
        b = d.get("band") or "unknown"
        if c in classes and b in bands:
            mat[classes.index(c)][bands.index(b)] += 1
    fig, ax = plt.subplots(figsize=(7.5, max(3.5, 0.45 * len(classes) + 1.5)))
    im = ax.imshow(mat, aspect="auto", cmap="Blues")
    ax.set_xticks(range(len(bands)), bands)
    ax.set_yticks(range(len(classes)), classes)
    ax.set_title(f"Kev band by task class ({days}d)")
    for i in range(len(classes)):
        for j in range(len(bands)):
            ax.text(j, i, mat[i][j], ha="center", va="center", fontsize=8)
    fig.colorbar(im, ax=ax, label="decisions")
    fig.tight_layout()
    out = outdir / "kev-bands-taskclass.png"
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out


def render_savings(outdir: Path, days: int = 7) -> Path:
    ds = _decisions(days)
    daily = defaultdict(float)
    for d in ds:
        chosen = d.get("chosen_cost_per_m")
        baseline = d.get("tier_default_cost")
        if baseline is None:
            baseline = d.get("cheapest_eligible_cost")
        if isinstance(chosen, (int, float)) and isinstance(baseline, (int, float)):
            daily[_day(d.get("ts"))] += max(0.0, baseline - chosen)
    dates = _days(days)
    values = [round(daily.get(d, 0.0), 6) for d in dates]
    return _bar(outdir / "kev-savings.png", dates, values,
                f"Kev $/Mtok saved vs premium alternative ({days}d)",
                "$/Mtok saved", "#54A24B")


def render_outcomes(outdir: Path, days: int = 7) -> Path:
    rows = _outcomes(days)
    by = defaultdict(Counter)
    for r in rows:
        m = r.get("chosen_model") or "(none)"
        by[m][r.get("status") or "unknown"] += 1
    models = sorted(by, key=lambda m: -sum(by[m].values()))[:10]
    states = ["done", "blocked", "failed", "pending"]
    fig, ax = plt.subplots(figsize=(10, max(3.5, 0.45 * len(models) + 1.5)))
    left = [0] * len(models)
    colors = {"done": "#54A24B", "blocked": "#E45756",
              "failed": "#B279A2", "pending": "#BAB0AC"}
    for st in states:
        vals = [by[m].get(st, 0) for m in models]
        if not any(vals):
            continue
        ax.barh(models, vals, left=left, label=st, color=colors[st])
        left = [a + b for a, b in zip(left, vals)]
    ax.set_title(f"Kev task outcomes by chosen model ({days}d)")
    ax.set_xlabel("cards")
    ax.legend(fontsize=8)
    fig.tight_layout()
    out = outdir / "kev-outcomes-7d.png"
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out


def render_backend_mix(outdir: Path, days: int = 7) -> Path:
    ds = _decisions(days)
    c = Counter(d.get("decision_source") or "unknown" for d in ds)
    labels = [k for k, _ in c.most_common()] or ["none"]
    values = [c.get(k, 0) for k in labels]
    return _bar(outdir / "kev-backend-mix-7d.png", labels, values,
                f"Kev decision source ({days}d)", "decisions", "#72B7B2")


def render_cache_hit(outdir: Path, days: int = 7) -> Path:
    ds = _decisions(days)
    dates = _days(days)
    by = defaultdict(lambda: [0, 0])
    for d in ds:
        row = by[_day(d.get("ts"))]
        row[0 if d.get("cache_hit") else 1] += 1
    fig, ax = plt.subplots(figsize=(10, 4.5))
    bottom = [0] * len(dates)
    for idx, label, color in ((0, "cache hit", "#54A24B"),
                              (1, "backend call", "#F58518")):
        vals = [by[d][idx] for d in dates]
        if not any(vals):
            continue
        ax.bar(dates, vals, bottom=bottom, label=label, color=color)
        bottom = [x + y for x, y in zip(bottom, vals)]
    ax.set_title(f"Kev decision cache ({days}d)")
    ax.set_ylabel("decisions")
    ax.legend(loc="upper right", fontsize=8)
    ax.tick_params(axis="x", rotation=30)
    fig.tight_layout()
    out = outdir / "kev-cache-hit-7d.png"
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out


def render_all(outdir: Path | None = None, days: int = 7) -> list[Path]:
    outdir = Path(outdir or DEFAULT_OUTDIR)
    outdir.mkdir(parents=True, exist_ok=True)
    rendered = []
    for fn in (render_decisions, render_model_mix, render_fallbacks,
               render_coverage, render_cost_quality, render_confidence,
               render_bands_taskclass, render_savings, render_outcomes,
               render_backend_mix, render_cache_hit):
        try:
            rendered.append(fn(outdir, days) if fn is not render_coverage
                            else fn(outdir))
        except Exception as e:
            print(f"kev_viz {fn.__name__}: {e}", file=sys.stderr)
    return rendered


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args()
    files = render_all(Path(args.outdir) if args.outdir else None, args.days)
    print(f"rendered {len(files)} Kev panels:")
    for f in files:
        print(" ", f)
