#!/usr/bin/env python3
"""fleet_spend_viz.py — render the fleet spend + routing-health dashboards.

Produces two PNGs into the viz dir (default ~/.hermes/viz) so the existing
digest chain (`digest_plots.py` -> `send-viz-signal.sh`) can attach them:

  fleet-spend-patterns.png  token volume / model mix / realized spend / intensity
  fleet-health.png          telemetry completeness, lane availability, task
                            outcomes, cost-source integrity, null-join integrity

DATA SOURCE — the authoritative usage DB.
    The router runs on CobradorWave, so node-a's `zai_usage.db` is the complete
    record (~529k api_calls rows). Any other node's copy is a PARTIAL node-local
    stub (node-f's had 1,545 rows) and MUST NOT be used for spend reporting: it
    produced a dashboard claiming 99.9% of all tokens landed in one hour, which
    was an artifact of the 0.3% sample. Resolve order:
      1. --db PATH
      2. $FLEET_USAGE_DB
      3. the local DB, but ONLY if it passes a row-count sanity check

Exit codes: 0 ok, 1 no usable DB (message on stderr, no output written) so a
caller can skip quietly rather than publish a stub-derived chart.

Usage:
  fleet_spend_viz.py [--db PATH] [--outdir DIR] [--min-rows N]
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

# Row-count floor: below this the DB is a node-local stub, not the record.
MIN_ROWS = 100_000

DEFAULT_LOCAL_DB = Path.home() / ".hermes" / "bot" / "zai_usage.db"
DEFAULT_OUT = Path.home() / ".hermes" / "viz"

LANE_COLOR = {
    "deepseek": "#E8834C", "ours": "#4C9BE8", "ollama_cloud": "#7ED957",
    "deepinfra": "#E85D9E", "openrouter": "#B18CFA", "neuralwatt": "#3FD0C9",
    "openai_codex": "#F5D547", "ollama_cloud_2": "#8B949E",
}
LANE_LABEL = {
    "ours": "z.ai (own key)", "ollama_cloud": "Ollama Cloud",
    "openai_codex": "Codex (subscription)", "ollama_local": "Ollama (local)",
    "ollama_cloud_2": "Ollama Cloud (2nd key)", "ollama_cloud_3": "Ollama Cloud (3rd key)",
    "ollama_cloud_4": "Ollama Cloud (4th key)",
}
OK, WARN, BAD = "#7ED957", "#F5D547", "#E85D4C"


def _mpl():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib as mpl
    mpl.rcParams.update({
        "text.color": "#e6edf3", "axes.labelcolor": "#e6edf3",
        "xtick.color": "#c9d1d9", "ytick.color": "#c9d1d9",
        "axes.titlecolor": "#f0f6fc", "figure.facecolor": "#0e1117",
        "savefig.facecolor": "#0e1117", "axes.edgecolor": "#30363d",
        "grid.color": "#30363d", "font.size": 11,
    })
    import matplotlib.pyplot as plt
    import numpy as np
    return plt, np


def resolve_db(explicit: str | None, extra_floor: int | None = None) -> Path:
    """Resolve the authoritative usage DB.

    The stub floor is a SAFETY property, not a tunable: a caller may RAISE it
    (e.g. to require a bigger sample) but can never lower it below MIN_ROWS.
    A `--min-rows 1` escape hatch would let the digest ship a 0.3%-sample chart,
    which is the exact defect this guard exists to prevent.
    """
    min_rows = max(MIN_ROWS, extra_floor or 0)
    # An EXPLICIT --db is authoritative: if the caller names a database, silently
    # rendering from a DIFFERENT one is worse than failing. (Found 2026-10-15:
    # `--db /tmp/typo.db` fell through to the default and produced a chart that
    # looked right but measured another database entirely.) Only the env/default
    # fallbacks may cascade.
    # `is not None`, NOT truthiness: `--db ""` is an EXPLICIT argument and must be
    # rejected, not silently reclassified as "absent" and cascaded to the env or
    # default ledger. Truthiness here preserved the exact wrong-database failure
    # mode this guard exists to remove (review HIGH).
    env_db = os.environ.get("FLEET_USAGE_DB")
    # A NAMED database is authoritative, whichever channel named it. `--db` and
    # $FLEET_USAGE_DB are the same configuration intent under two spellings, so
    # giving them different authority was incoherent: `--db /tmp/typo.db` failed
    # while `FLEET_USAGE_DB=/tmp/typo.db` silently rendered from the DEFAULT
    # ledger — the identical wrong-but-plausible-chart failure (review HIGH r2).
    named = explicit if explicit is not None else env_db
    if named is not None:
        if not str(named).strip():
            src = "--db" if explicit is not None else "FLEET_USAGE_DB"
            raise SystemExit(f"fleet_spend_viz: {src} was given an empty value; "
                             "unset it to use the default ledger instead")
        # The floor STILL applies to a named DB. Round-2 review argued a named
        # small DB should render with a warning; that is REJECTED. Refusing to
        # render a stub is the entire point of this guard — a 1,545-row node-local
        # stub produces numbers that "still look plausible", which is the defect
        # this exists to prevent, and naming the file does not make the data
        # complete. `--min-rows` may only RAISE the floor (see the guard tests).
        candidates = ((str(named), min_rows),)
    else:
        candidates = ((str(DEFAULT_LOCAL_DB), min_rows),)
    for cand, floor in candidates:
        if not cand:
            continue
        p = Path(cand).expanduser()
        if not p.exists():
            continue
        try:
            c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            n = c.execute("SELECT COUNT(*) FROM api_calls").fetchone()[0]
            c.close()
        except Exception:
            continue
        if n >= floor:
            if floor == 0 and n < min_rows:
                print(f"fleet_spend_viz: WARNING — {p} has only {n:,} api_calls "
                      f"rows (< {min_rows:,}); aggregate metrics will be weak",
                      file=sys.stderr)
            return p
        print(f"fleet_spend_viz: {p} has only {n:,} api_calls rows (< {floor:,}) — "
              f"looks like a node-local stub, skipping", file=sys.stderr)
    raise SystemExit("fleet_spend_viz: no authoritative usage DB found "
                     "(pass --db or set FLEET_USAGE_DB)")


def make_q(db: Path):
    def q(sql, args=()):
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in c.execute(sql, args)]
        finally:
            c.close()
    return q


def human(v: float) -> str:
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(v) >= div:
            return f"{v/div:.1f}{suf}"
    return f"{v:,.0f}"


def lbl(k: str) -> str:
    return LANE_LABEL.get(k, k)


def col(k: str) -> str:
    return LANE_COLOR.get(k, "#8B949E")


# ---------------------------------------------------------------- spend panel set

MIN_PNG_BYTES = 20_000


def _save_verified(fig, gen: Path, name: str, plt) -> Path:
    """Render `fig` into the run's generation directory and verify it.

    Nothing visible is written: the generation dir is private until
    :func:`commit_generation` flips the `current` symlink in ONE atomic rename.
    """
    gen.mkdir(parents=True, exist_ok=True)
    # NB: keep a .png suffix — matplotlib infers the format from the extension
    # and raises "Format 'tmp' is not supported" otherwise.
    dst = gen / name
    try:
        fig.savefig(dst, dpi=145, bbox_inches="tight", facecolor="#0e1117")
        size = dst.stat().st_size
        if size < MIN_PNG_BYTES:
            raise RuntimeError(f"{name}: rendered only {size} bytes (< {MIN_PNG_BYTES}) "
                               f"— refusing to publish a truncated image")
    except BaseException:
        _rm(dst)
        raise
    finally:
        plt.close(fig)
    return dst


def _rm(path: Path) -> bool:
    """Removal that REPORTS failure. Returns True if the path is now absent."""
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as e:
        print(f"fleet_spend_viz: could not remove {path}: {e}", file=sys.stderr)
        return False


def _run_token() -> str:
    """A token unique to this RUN, not merely this process.

    PID alone is not run-unique: threads and re-entrant callers in one process
    share a PID, and a recycled PID can collide with an old staging dir. pid +
    monotonic time + a random suffix is unique for any practical concurrency.
    """
    import secrets
    return f"{os.getpid()}-{time.monotonic_ns()}-{secrets.token_hex(4)}"


def _generation_dir(out: Path, token: str) -> Path:
    return out / f".gen-{token}"


def _rm_tree(path: Path) -> bool:
    """Remove a staging directory, REPORTING failure. True if it is now absent."""
    import shutil
    try:
        shutil.rmtree(path, ignore_errors=False)
        return True
    except OSError as e:
        print(f"fleet_spend_viz: could not remove {path}: {e}", file=sys.stderr)
        return False


def _prune_generations(out: Path, keep: Path) -> None:
    """Drop superseded generation dirs so staging cannot accumulate.

    `keep` (and whatever the `current` symlink resolves to) are retained; every
    other `.gen-*` is old staging. Failure is reported, never silent.
    """
    published = latest_generation(out)
    for d in sorted(out.glob(".gen-*")):
        if d in (keep, published):
            continue
        if not _rm_tree(d):
            print(f"fleet_spend_viz: stale generation {d} not removed", file=sys.stderr)


def commit_generation(out: Path, token: str, names: "list[str]") -> "list[Path]":
    """Make a whole GENERATION of dashboards visible with ONE atomic operation.

    Why this shape (four review rounds converged here): `os.replace` is atomic
    per FILE, not across files. Publishing N dashboards with N renames can always
    be observed half-applied (a new spend chart beside an old health chart) and a
    failure mid-loop leaves the directory mixed. No amount of per-file care fixes
    that — only a single atomic pointer can.

    So: every figure is rendered and verified inside a run-private generation
    directory (which nothing reads), and the generation is then published by ONE
    `os.replace` of a symlink. Readers therefore observe exactly one of:
      * the previous complete generation, or
      * the new complete generation.
    A failure at ANY point before the flip leaves the previous generation
    untouched, and a failure does not need a rollback because nothing visible
    was modified.

    ``names`` is the ordered list of file names in this generation, and must
    match the order used when staging.
    """
    gen = _generation_dir(out, token)
    if not gen.is_dir():
        raise RuntimeError(f"generation {gen} was not staged")

    missing = [n for n in names if not (gen / n).is_file()]
    if missing:
        raise RuntimeError(f"generation {gen} incomplete: missing {missing}")

    # The ONLY visible mutation: one symlink flip. `os.replace` on a symlink is
    # a single atomic rename, so the whole generation appears at once.
    link = out / "current"
    link_tmp = out / f".current.{token}.tmp"
    _rm(link_tmp)
    os.symlink(gen.name, link_tmp)          # relative target, portable
    os.replace(link_tmp, link)              # <-- the atomic publish
    return [link / n for n in names]


def latest_generation(out: Path) -> "Path | None":
    """Resolve the currently-published generation directory (or None).

    Readers (and the digest) should use THIS rather than scanning for PNGs, so
    they are never exposed to a half-written generation.
    """
    link = out / "current"
    try:
        if link.is_symlink() or link.exists():
            target = (out / os.readlink(link)) if link.is_symlink() else link
            return target if target.is_dir() else None
    except OSError:
        return None
    return None


def stage_spend(db: Path, gen: Path) -> Path:
    plt, np = _mpl()
    q = make_q(db)
    now = time.time()

    fig = plt.figure(figsize=(19, 12.5))
    gs = fig.add_gridspec(2, 2, hspace=0.44, wspace=0.26,
                          left=0.055, right=0.97, top=0.855, bottom=0.055)
    axes = [fig.add_subplot(gs[r, c]) for r in (0, 1) for c in (0, 1)]
    for ax in axes:
        ax.set_facecolor("#161b22")
        for sp in ax.spines.values():
            sp.set_color("#30363d")

    # A — 7d tokens per lane (this IS the bubble-diameter quantity: load_provider_tokens(168))
    rows = [r for r in q("SELECT key_name, SUM(total_tokens) t FROM api_calls "
                         "WHERE ts > ? GROUP BY key_name ORDER BY t DESC",
                         (now - 168 * 3600,)) if r["t"] >= 1000]
    ax = axes[0]
    mx = max((r["t"] for r in rows), default=1)
    y = np.arange(len(rows))[::-1]
    for i, r in enumerate(rows):
        ax.plot([1, r["t"]], [y[i], y[i]], color=col(r["key_name"]), lw=5,
                solid_capstyle="round", alpha=0.9)
        ax.plot([r["t"]], [y[i]], "o", color=col(r["key_name"]), ms=13, zorder=3)
        ax.annotate(human(r["t"]), (r["t"], y[i]), textcoords="offset points",
                    xytext=(16, 0), va="center", fontsize=10.5, fontweight="bold",
                    color=col(r["key_name"]))
    ax.set_yticks(y)
    ax.set_yticklabels([lbl(r["key_name"]) for r in rows], fontsize=10)
    ax.set_xscale("log"); ax.set_xlim(1e3, mx * 12)
    ax.set_xlabel("tokens — trailing 7 days (log)", fontsize=10)
    ax.set_title("A. Bubble-size input: 7-day rolling tokens per lane\n"
                 "(price_viz loads exactly this: load_provider_tokens(168))",
                 fontsize=12, fontweight="bold", loc="left")
    ax.grid(axis="x", alpha=0.22, which="both")

    # B — daily volume per lane, last 10 days
    ax = axes[1]
    rows = q("SELECT date(ts,'unixepoch','localtime') d, key_name, SUM(total_tokens) t "
             "FROM api_calls WHERE ts>? GROUP BY d, key_name", (now - 9 * 86400,))
    days = sorted({r["d"] for r in rows})
    lanes = ["deepseek", "ours", "ollama_cloud", "deepinfra", "openrouter", "openai_codex"]
    x = np.arange(len(days)); w = 0.135
    for i, ln in enumerate(lanes):
        vals = [next((r["t"] for r in rows if r["d"] == d and r["key_name"] == ln), 0) or np.nan
                for d in days]
        ax.bar(x + (i - 2.5) * w, vals, w, label=lbl(ln), color=col(ln), alpha=0.92)
    ax.set_yscale("log"); ax.set_ylim(1e5, 1e10)
    ax.set_xticks(x); ax.set_xticklabels([d[5:] for d in days], fontsize=9.5)
    ax.set_ylabel("tokens / day (log)", fontsize=10)
    ax.set_title("B. Daily volume, last 10 days (flat-to-rising, no collapse)",
                 fontsize=12, fontweight="bold", loc="left")
    ax.legend(fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.16), ncol=3,
              labelcolor="#e6edf3", facecolor="#161b22", edgecolor="#30363d", framealpha=0.95)
    ax.grid(axis="y", alpha=0.22, which="both")

    # C — realized spend, symlog
    ax = axes[2]
    rows = [r for r in q("SELECT key_name, SUM(cost_usd) c, SUM(total_tokens) t "
                         "FROM api_calls WHERE ts>? GROUP BY key_name", (now - 168 * 3600,))
            if r["t"] and r["t"] > 1e6]
    pts = sorted([(r["key_name"], (r["c"] or 0), 1e6 * (r["c"] or 0) / r["t"], r["t"])
                  for r in rows], key=lambda p: -p[1])
    grand = sum(p[1] for p in pts)
    y = np.arange(len(pts))[::-1]
    for i, (nm, cost, rate, tok) in enumerate(pts):
        ax.barh(y[i], max(cost, 1e-4), color=col(nm), alpha=0.9, height=0.62)
        money = f"${cost:,.2f}" if cost >= 0.01 else ("<$0.01" if cost > 0 else "$0")
        ax.annotate(f"{money}   ({rate:.3f} $/M · {human(tok)} tok)",
                    (max(cost, 1e-4), y[i]), textcoords="offset points",
                    xytext=(8, 0), va="center", fontsize=9.5, color="#e6edf3")
    ax.set_yticks(y); ax.set_yticklabels([lbl(p[0]) for p in pts], fontsize=10)
    ax.set_xscale("symlog", linthresh=0.01)
    ax.set_xlim(0, (max(p[1] for p in pts) or 1) * 220)
    ax.set_xlabel("7-day realized spend, USD (symlog)", fontsize=10)
    ds_share = 100 * next((p[1] for p in pts if p[0] == "deepseek"), 0) / grand if grand else 0
    ax.set_title(f"C. Realized spend — ${grand:,.2f} total / 7d, deepseek {ds_share:.0f}%\n"
                 "subscription lanes bill $0 here (see fleet-health panel D)",
                 fontsize=12, fontweight="bold", loc="left")
    ax.grid(axis="x", alpha=0.22, which="both")

    # D — model mix, shares computed from data
    ax = axes[3]
    rows = q("SELECT model, SUM(total_tokens) t FROM api_calls WHERE ts>? "
             "GROUP BY model ORDER BY t DESC", (now - 168 * 3600,))
    tot = sum(r["t"] for r in rows) or 1
    top = rows[:12]
    rest = tot - sum(r["t"] for r in top)
    names = [str(r["model"]).split("/")[-1] for r in top] + (["other"] if rest > 0 else [])
    vals = [r["t"] for r in top] + ([rest] if rest > 0 else [])
    y = np.arange(len(names))[::-1]
    cmap = plt.get_cmap("viridis")
    for i, (nm, v) in enumerate(zip(names, vals)):
        c = cmap(0.15 + 0.72 * (1 - i / max(1, len(names) - 1)))
        ax.barh(y[i], v, color=c, alpha=0.92, height=0.68)
        ax.annotate(f"{human(v)}  {100*v/tot:.1f}%", (v, y[i]), textcoords="offset points",
                    xytext=(7, 0), va="center", fontsize=9.5, color="#e6edf3")
    ax.set_yticks(y); ax.set_yticklabels(names, fontsize=9.5)
    ax.set_xscale("log"); ax.set_xlim(1e4, (max(vals) or 1) * 30)
    ax.set_xlabel("7-day tokens (log)", fontsize=10)
    ds = sum(r["t"] for r in rows if "deepseek" in str(r["model"]).lower()) / tot * 100
    glm = sum(r["t"] for r in rows if "glm" in str(r["model"]).lower()) / tot * 100
    ax.set_title(f"D. Model mix (7d) — {len(rows)} distinct models\n"
                 f"all DeepSeek variants {ds:.0f}% · all GLM variants {glm:.0f}%",
                 fontsize=12, fontweight="bold", loc="left")
    ax.grid(axis="x", alpha=0.22, which="both")

    n = q("SELECT COUNT(*) n FROM api_calls")[0]["n"]
    tok = q("SELECT SUM(total_tokens) t FROM api_calls")[0]["t"]
    rng = q("SELECT MIN(ts) a, MAX(ts) b FROM api_calls")[0]
    import datetime as dt
    fig.suptitle(f"Fleet API volume & spend  ·  {db} ({n:,} calls, {human(tok)} tokens, "
                 f"{dt.datetime.fromtimestamp(rng['a']):%d %b} → {dt.datetime.fromtimestamp(rng['b']):%d %b %Y})",
                 fontsize=15, fontweight="bold", color="#f0f6fc", x=0.055, ha="left", y=0.972)
    fig.text(0.055, 0.936,
             "Panel A is the exact quantity behind the price-bubble diameter: a 7-DAY rolling token sum per lane.",
             fontsize=10.5, color="#8b949e", ha="left")

    return _save_verified(fig, gen, "fleet-spend-patterns.png", plt)


# ------------------------------------------------------------ health panel set

def stage_health(db: Path, gen: Path) -> Path:
    plt, np = _mpl()
    q = make_q(db)
    now = time.time()

    fig = plt.figure(figsize=(19, 15))
    gs = fig.add_gridspec(3, 2, hspace=0.52, wspace=0.30,
                          left=0.135, right=0.965, top=0.875, bottom=0.045)
    axes = [fig.add_subplot(gs[r, c]) for r in range(3) for c in range(2)]
    for ax in axes:
        ax.set_facecolor("#161b22")
        for sp in ax.spines.values():
            sp.set_color("#30363d")

    # A — telemetry completeness
    ax = axes[0]
    tables = ["api_calls", "flat_router_shadow_decisions", "anomaly_events",
              "provider_exhaustion", "pressure_decisions", "kalman_samples",
              "task_duration_samples", "key_decisions", "routing_profit",
              "routing_shadow_decisions"]
    rows = []
    for t in tables:
        try:
            n = q(f"SELECT COUNT(*) n FROM {t}")[0]["n"]
            rng = q(f"SELECT MIN(ts) a, MAX(ts) b FROM {t}")[0]
            rows.append((t, n, (now - rng["b"]) / 3600 if rng["b"] else None))
        except Exception:
            rows.append((t, -1, None))
    y = np.arange(len(rows))[::-1]
    for i, (t, n, age) in enumerate(rows):
        if n <= 0:
            c, st = BAD, "EMPTY"
        elif age is not None and age > 48:
            c, st = WARN, f"STALE {age/24:.0f}d"
        else:
            c, st = OK, "live"
        ax.barh(y[i], max(n, 1), color=c, alpha=0.9, height=0.66)
        ax.annotate(f"{n:,}" if n > 0 else "0 rows", (max(n, 1), y[i]),
                    textcoords="offset points", xytext=(8, 0), va="center",
                    fontsize=9.5, color=c)
        ax.annotate(f"[{st}]", (max(n, 1), y[i]), textcoords="offset points",
                    xytext=(72, 0), va="center", fontsize=9, color="#e6edf3")
    ax.set_yticks(y); ax.set_yticklabels([r[0] for r in rows], fontsize=9.5)
    ax.set_xscale("log"); ax.set_xlim(0.8, (max(r[1] for r in rows) or 1) * 400)
    ax.set_xlabel("rows (log)", fontsize=10)
    ax.set_title("A. Telemetry completeness — 'why is that chart blank?'\n"
                 "RED = empty table, AMBER = nothing written in >48h",
                 fontsize=12, fontweight="bold", loc="left")
    ax.grid(axis="x", alpha=0.22, which="both")

    # B — lane availability
    ax = axes[1]
    try:
        rows = q("SELECT key_name, healthy, failure_count, last_error_type FROM key_health "
                 "ORDER BY healthy DESC, failure_count DESC")
    except Exception:
        rows = []
    y = np.arange(len(rows))[::-1]
    for i, r in enumerate(rows):
        ok = bool(r["healthy"])
        nf = r["failure_count"] or 0
        c = OK if ok else BAD
        if ok or nf == 0:
            ax.plot([0], [y[i]], "o", color=c, ms=7, zorder=3)
        else:
            ax.barh(y[i], nf, color=c, alpha=0.9, height=0.62)
        extra = "" if ok else f" ({r['last_error_type'] or '?'})"
        # label to the RIGHT of the bar -> light neutral, not the bar's own colour
        # (red-on-red was unreadable at this size)
        ax.annotate(f"{'healthy' if ok else 'DEAD'}{extra} · {nf} fails", (0, y[i]),
                    textcoords="offset points", xytext=(10, 0), va="center",
                    fontsize=9, color=("#e6edf3" if ok else c))
    n_ok = sum(1 for r in rows if r["healthy"])
    ax.set_yticks(y); ax.set_yticklabels([r["key_name"] for r in rows], fontsize=9)
    ax.set_xscale("symlog", linthresh=1)
    ax.set_xlim(0, (max((r["failure_count"] or 0) for r in rows) or 1) * 40)
    ax.set_xlabel("consecutive failures (symlog)", fontsize=10)
    pct = 100 * (len(rows) - n_ok) / len(rows) if rows else 0
    ax.set_title(f"B. Lane availability — {n_ok} of {len(rows)} keys healthy\n"
                 f"routes are chosen across a fleet that is {pct:.0f}% dead",
                 fontsize=12, fontweight="bold", loc="left")
    ax.grid(axis="x", alpha=0.22, which="both")

    # C — task outcomes. Optional telemetry: an absent table must DEGRADE, not
    # abort the whole render (the sender suppresses failure, so an abort would
    # silently leave a stale fleet-health.png attached).
    ax = axes[2]
    try:
        rows = q("SELECT outcome, COUNT(*) n FROM task_duration_samples "
                 "WHERE outcome IS NOT NULL GROUP BY outcome ORDER BY n DESC")
    except Exception as e:
        print(f"fleet_spend_viz: task_duration_samples unavailable ({e})", file=sys.stderr)
        rows = []
    tot = sum(r["n"] for r in rows) or 1
    done = next((r["n"] for r in rows if r["outcome"] == "completed"), 0)
    if not rows:
        ax.annotate("no task_duration_samples rows\n(table empty or absent)",
                    (0.5, 0.5), xycoords="axes fraction", ha="center", va="center",
                    fontsize=12, fontweight="bold", color=WARN)
        ax.set_yticks([])
    y = np.arange(len(rows))[::-1]
    for i, r in enumerate(rows):
        good = r["outcome"] in ("completed", "success")
        c = OK if good else (WARN if r["outcome"] in ("blocked", "review_requested",
                                                      "changes_requested") else BAD)
        ax.barh(y[i], r["n"], color=c, alpha=0.9, height=0.66)
        ax.annotate(f"{r['n']:,}  ({100*r['n']/tot:.1f}%)", (r["n"], y[i]),
                    textcoords="offset points", xytext=(7, 0), va="center",
                    fontsize=9.5, color="#e6edf3")
    ax.set_yticks(y); ax.set_yticklabels([r["outcome"] for r in rows], fontsize=9.5)
    ax.set_xlabel("tasks", fontsize=10)
    ax.set_title(f"C. Task outcomes — {done:,} of {tot:,} completed ({100*done/tot:.1f}%)\n"
                 "re-spawned work, not token spend, is the real waste",
                 fontsize=12, fontweight="bold", loc="left")
    ax.grid(axis="x", alpha=0.22)

    # D — cost-source integrity (plot the UNBILLED count)
    ax = axes[3]
    rows = q("SELECT key_name, COUNT(*) n, SUM(CASE WHEN cost_usd>0 THEN 1 ELSE 0 END) paid "
             "FROM api_calls WHERE ts > ? GROUP BY key_name HAVING n > 100 ORDER BY n DESC",
             (now - 168 * 3600,))
    rows = sorted(rows, key=lambda r: -(r["n"] - r["paid"]))
    y = np.arange(len(rows))[::-1]
    for i, r in enumerate(rows):
        unb = r["n"] - r["paid"]
        c = BAD if unb >= r["n"] * 0.5 else (WARN if unb > 0 else OK)
        if unb == 0:
            ax.plot([0], [y[i]], "o", color=c, ms=7, zorder=3)
        else:
            ax.barh(y[i], unb, color=c, alpha=0.9, height=0.62)
        note = ("NOT BILLED at all" if unb >= r["n"] * 0.5
                else ("all billed" if unb == 0 else f"{unb:,} missing cost"))
        # same contrast fix: the annotation is offset off the bar, so keep it light
        ax.annotate(f"{unb:,} of {r['n']:,} calls · {note}", (0, y[i]),
                    textcoords="offset points", xytext=(10, 0), va="center",
                    fontsize=9, color=("#e6edf3" if unb == 0 else "#ffd7d0"))
    ax.set_yticks(y); ax.set_yticklabels([r["key_name"] for r in rows], fontsize=9.5)
    ax.set_xscale("symlog", linthresh=10)
    ax.set_xlim(0, (max((r["n"] for r in rows), default=1)) * 6)
    ax.set_xlabel("calls with NO real cost_usd (7d, symlog)", fontsize=10)
    ax.set_title("D. Cost-source integrity — subscription lanes bill $0\n"
                 "every z.ai / Ollama call has cost_usd=0, so the spend chart is blind to them",
                 fontsize=12, fontweight="bold", loc="left")
    ax.grid(axis="x", alpha=0.22, which="both")

    # E — routing-shadow null join. The table may be ABSENT (schema drift) or
    # EMPTY (fresh node) — either must degrade, and the empty case must not
    # divide by zero.
    ax = axes[4]
    try:
        r = q("SELECT COUNT(*) n, SUM(CASE WHEN best_key_choice IS NULL THEN 1 ELSE 0 END) nul, "
              "SUM(CASE WHEN agreement=1 THEN 1 ELSE 0 END) agr "
              "FROM flat_router_shadow_decisions")[0]
    except Exception as e:
        print(f"fleet_spend_viz: flat_router_shadow_decisions unavailable ({e})", file=sys.stderr)
        r = {"n": 0, "nul": 0, "agr": 0}
    r = {"n": r["n"] or 0, "nul": r["nul"] or 0, "agr": r["agr"] or 0}
    if r["n"] == 0:
        ax.annotate("no flat_router_shadow_decisions rows\n(table empty or absent)",
                    (0.5, 0.5), xycoords="axes fraction", ha="center", va="center",
                    fontsize=12, fontweight="bold", color=WARN)
        ax.set_yticks([]); ax.set_xlim(0, 1)
    else:
        pct = 100 * r["nul"] / r["n"]
        ax.barh([0], [r["nul"]], color=BAD, alpha=0.92, height=0.42)
        ax.barh([0], [r["n"] - r["nul"]], left=[r["nul"]], color=OK, alpha=0.92, height=0.42)
        ax.annotate(f"{r['nul']:,} of {r['n']:,} rows ({pct:.1f}%) have "
                    f"best_key_choice = NULL", (r["n"] / 2, 0.34), ha="center",
                    fontsize=11, fontweight="bold", color=BAD)
        ax.annotate(f"agreement=1 in only {r['agr']:,} rows", (r["n"] / 2, -0.36),
                    ha="center", fontsize=9.5, color="#8b949e")
        ax.set_ylim(-0.6, 0.6); ax.set_yticks([]); ax.set_xlim(0, r["n"] * 1.02)
    ax.set_xlabel("flat_router_shadow_decisions rows", fontsize=10)
    ax.set_title("E. Routing-shadow integrity — the join key is NULL everywhere\n"
                 "any 'disagreement rate' from this table is measuring nothing",
                 fontsize=12, fontweight="bold", loc="left")
    ax.grid(axis="x", alpha=0.22)
    axes[5].axis("off")

    n = q("SELECT COUNT(*) n FROM api_calls")[0]["n"]
    tok = q("SELECT SUM(total_tokens) t FROM api_calls")[0]["t"]
    fig.suptitle(f"Fleet routing health  ·  {db} ({n:,} calls, {human(tok)} tokens)",
                 fontsize=15, fontweight="bold", color="#f0f6fc", x=0.045, ha="left", y=0.978)
    fig.text(0.045, 0.947,
             "Read from the router host's DB. A node-local copy is a ~0.3% stub and will fabricate "
             "'spikes' and 'empty tables' that do not exist.", fontsize=10.5, color="#8b949e", ha="left")

    return _save_verified(fig, gen, "fleet-health.png", plt)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--min-rows", type=int, default=None,
                    help=f"RAISE the stub floor (never lowers it; floor is MIN_ROWS={MIN_ROWS})")
    a = ap.parse_args(argv)

    db = resolve_db(a.db, a.min_rows)
    out = Path(a.outdir).expanduser() if a.outdir else DEFAULT_OUT

    # Two-phase generation publish: stage EVERY figure first, then flip all
    # visible names together. A failure in either renderer happens BEFORE any
    # rename, so the previous generation of BOTH files stays intact — and no
    # rollback is needed (or performed) because nothing was published yet.
    # Generation publish: every figure is rendered and verified inside a private
    # generation directory, then made visible by ONE symlink flip. A failure in
    # either renderer (or in the flip itself) leaves the PREVIOUS generation
    # completely intact — there is no rollback to get wrong, and readers never
    # observe a half-applied pair.
    token = _run_token()
    gen = _generation_dir(out, token)
    names = ["fleet-spend-patterns.png", "fleet-health.png"]
    try:
        # Stage in `names` order; a failure in the second renderer is caught by
        # the finally below, which discards the whole generation directory.
        stage_spend(db, gen)
        stage_health(db, gen)
        published = commit_generation(out, token, names)
    finally:
        # The generation dir is private staging. After a successful publish the
        # symlink points at it, so we only remove it when it was NOT published.
        if latest_generation(out) != gen:
            if not _rm_tree(gen):
                print(f"fleet_spend_viz: staging {gen} could not be fully removed",
                      file=sys.stderr)
        _prune_generations(out, keep=gen)
    for pth in published:
        print(f"fleet_spend_viz: wrote {pth}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
