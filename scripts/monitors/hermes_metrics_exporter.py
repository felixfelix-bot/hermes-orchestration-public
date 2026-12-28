#!/usr/bin/env python3
"""hermes_metrics_exporter — turn the router's JSON endpoints into Prometheus text.

WHY THIS EXISTS
---------------
zai-proxy has no /metrics endpoint. It has /quota and /kalman-pricing, which
return JSON. A Prometheus scrape_config pointing at /metrics would collect
nothing and look healthy while doing it — the vacuous-green failure mode this
fleet keeps hitting. So the translation has to be explicit.

WHAT IT MAKES VISIBLE
---------------------
The specific bug that motivated the whole observability role (2026-11-13):

    ollama_quota_tracker.get_quota_status()   weekly 60.37%  monthly 142.67%
    zai_proxy._get_ollama_quota_status()      weekly  0.00%  monthly   0.00%

Same function, same DB, two live readings that disagreed. Nothing retained
either, so the divergence was found by a human reading two terminals. Exposing
BOTH as separate series is what turns it into a one-line alert:

    abs(hermes_lane_used_pct{source="tracker"} - hermes_lane_used_pct{source="proxy"}) > 1

DESIGN
------
- Read-only. It GETs endpoints that already exist; it spends nothing.
- Fail-soft: an unreachable endpoint yields no series for that source (a gap in
  the graph) rather than a wrong value. A metric that lies is worse than absent.
- Every series carries its `source` label, so "which reading is this" is always
  answerable.

Usage:
    hermes_metrics_exporter.py                 # serve on :9101
    hermes_metrics_exporter.py --once          # print metrics, exit (for tests)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

DEFAULT_PORT = 9101
PROXY_BASE = os.environ.get("HERMES_PROXY_BASE", "http://127.0.0.1:9099")
USAGE_DB = os.environ.get("HERMES_USAGE_DB", os.path.expanduser("~/.hermes/bot/zai_usage.db"))
BOT_DIR = os.environ.get("HERMES_BOT_DIR", os.path.expanduser("~/.hermes/bot"))
TIMEOUT_S = float(os.environ.get("HERMES_EXPORTER_TIMEOUT", "10"))


def _get_json(url: str):
    """GET a JSON endpoint. Returns None on ANY failure — never raises.

    A gap in the graph is honest; a fabricated 0 is not. Callers must treat
    None as 'unknown', not as zero.
    """
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError, OSError):
        return None


def _esc(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"')


def _line(name: str, value, labels: dict | None = None) -> str | None:
    """One exposition line. Skips non-numeric values rather than coercing."""
    if value is None or isinstance(value, bool):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return None
    if fv != fv:  # NaN
        return None
    lbl = ""
    if labels:
        inner = ",".join(f'{k}="{_esc(v)}"' for k, v in sorted(labels.items()))
        lbl = "{" + inner + "}"
    return f"{name}{lbl} {fv}"


# ── source 1: the proxy's own /quota view ────────────────────────────────────
def collect_quota() -> list[str]:
    """Lane quota as the PROXY reads it.

    This is the reading that disagreed with the tracker. Label source="proxy".
    """
    out: list[str] = []
    data = _get_json(f"{PROXY_BASE}/quota")
    if not isinstance(data, dict):
        return out

    # /quota has carried both a flat {lane: {...}} and a nested {"quota": {...}}
    # shape; accept either rather than silently collecting nothing.
    lanes = data.get("quota") if isinstance(data.get("quota"), dict) else data

    for lane, entry in lanes.items():
        if not isinstance(entry, dict):
            continue
        labels = {"lane": lane, "source": "proxy"}
        for key, metric in (
            ("used_pct", "hermes_lane_used_pct"),
            ("remaining", "hermes_lane_remaining_tokens"),
            ("total", "hermes_lane_total_tokens"),
            ("session_used_pct", "hermes_lane_window_used_pct"),
            ("weekly_used_pct", "hermes_lane_window_used_pct"),
            ("monthly_used_pct", "hermes_lane_window_used_pct"),
        ):
            v = entry.get(key)
            if v is None:
                continue
            lab = dict(labels)
            if key.endswith("_used_pct") and key != "used_pct":
                lab["window"] = key.replace("_used_pct", "")
            ln = _line(metric, v, lab)
            if ln:
                out.append(ln)
    return out


# ── source 2: the tracker's own reading (the other half of the divergence) ───
def collect_tracker() -> list[str]:
    """Lane quota as ollama_quota_tracker reads it. Label source="tracker".

    Imported lazily and defensively: the exporter must keep serving the proxy's
    numbers even if the tracker module is broken — that is precisely the state
    you most want to see graphed.
    """
    out: list[str] = []
    if BOT_DIR not in sys.path:
        sys.path.insert(0, BOT_DIR)
    try:
        from src.ollama_quota_tracker import get_quota_status  # type: ignore
    except Exception:
        return out

    for lane in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4"):
        try:
            s = get_quota_status(USAGE_DB, key_name=lane)
        except Exception:
            continue
        if not isinstance(s, dict):
            continue
        for key, window in (
            ("session_used_pct", "session"),
            ("weekly_used_pct", "weekly"),
            ("monthly_used_pct", "monthly"),
        ):
            ln = _line(
                "hermes_lane_window_used_pct",
                s.get(key),
                {"lane": lane, "window": window, "source": "tracker"},
            )
            if ln:
                out.append(ln)
        # 1 = exhausted, 0 = included. The regime drives lane selection, so its
        # value over time answers "when did we start paying DeepSeek again?".
        reg = s.get("regime")
        if reg is not None:
            out.append(
                f'hermes_lane_exhausted{{lane="{_esc(lane)}",source="tracker"}} '
                f'{1 if reg == "exhausted" else 0}'
            )
    return out


# ── source 3: effective lane prices (what the router would choose) ───────────
def collect_prices() -> list[str]:
    """Effective $/M per lane per model, from the live router.

    This is the series that shows the DeepSeek drain directly: if
    ollama_cloud's effective price rises above deepseek's, paid traffic follows.
    """
    out: list[str] = []
    if BOT_DIR not in sys.path:
        sys.path.insert(0, BOT_DIR)
    try:
        import flat_router  # type: ignore
    except Exception:
        return out

    models = os.environ.get(
        "HERMES_EXPORTER_MODELS",
        "deepseek/deepseek-flash,kimi-k3.1,hermes/workhorse",
    ).split(",")
    for model in (m.strip() for m in models if m.strip()):
        try:
            cands = flat_router.select_provider(model)
        except Exception:
            continue
        for c in cands or []:
            ln = _line(
                "hermes_lane_effective_cost_per_m",
                getattr(c, "effective_cost", None),
                {"model": model, "lane": getattr(c, "name", "?")},
            )
            if ln:
                out.append(ln)
    return out


# ── source 4: spend by lane (the "did we pay for what should be free" number) ─
def collect_spend() -> list[str]:
    """Calls and USD per lane over the last 24h, from the usage DB.

    Read-only sqlite. Answers "is traffic on the included lane or a paid one?"
    without a human running a query.
    """
    out: list[str] = []
    import sqlite3

    if not os.path.exists(USAGE_DB):
        return out
    try:
        con = sqlite3.connect(f"file:{USAGE_DB}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return out
    try:
        rows = con.execute(
            "select key_name, count(*), coalesce(sum(cost_usd),0) "
            "from api_calls where ts > strftime('%s','now') - 86400 "
            "group by key_name"
        ).fetchall()
    except sqlite3.Error:
        con.close()
        return out
    con.close()
    for lane, calls, usd in rows:
        ln = _line("hermes_lane_calls_24h", calls, {"lane": lane})
        if ln:
            out.append(ln)
        ln = _line("hermes_lane_spend_usd_24h", usd, {"lane": lane})
        if ln:
            out.append(ln)
    return out


COLLECTORS = (collect_quota, collect_tracker, collect_prices, collect_spend)


def render() -> str:
    """Full exposition text. Each collector is isolated: one raising must not
    blank the others."""
    lines = [
        "# HELP hermes_lane_used_pct Lane usage percent as reported by a source.",
        "# TYPE hermes_lane_used_pct gauge",
        "# HELP hermes_lane_window_used_pct Per-window usage percent (session/weekly/monthly).",
        "# TYPE hermes_lane_window_used_pct gauge",
        "# HELP hermes_lane_exhausted 1 when the lane's regime is exhausted.",
        "# TYPE hermes_lane_exhausted gauge",
        "# HELP hermes_lane_effective_cost_per_m Effective $/M the router would charge.",
        "# TYPE hermes_lane_effective_cost_per_m gauge",
        "# HELP hermes_lane_calls_24h Calls per lane, last 24h.",
        "# TYPE hermes_lane_calls_24h gauge",
        "# HELP hermes_lane_spend_usd_24h USD per lane, last 24h.",
        "# TYPE hermes_lane_spend_usd_24h gauge",
    ]
    body: list[str] = []
    for fn in COLLECTORS:
        try:
            body.extend(fn())
        except Exception as exc:  # never let one source blank the page
            body.append(
                f'hermes_exporter_collector_errors{{collector="{_esc(fn.__name__)}"}} 1'
            )
            print(f"[exporter] {fn.__name__} failed: {exc}", file=sys.stderr)
    if not body:
        # An empty scrape is the vacuous-green case. Say so loudly in-band.
        body.append("hermes_exporter_collectors_returning_nothing 1")
    return "\n".join(lines + body) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path not in ("/metrics", "/"):
            self.send_response(404)
            self.end_headers()
            return
        payload = render().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):  # keep the journal clean
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="print metrics and exit")
    ap.add_argument("--port", type=int, default=int(os.environ.get("HERMES_EXPORTER_PORT", DEFAULT_PORT)))
    args = ap.parse_args()

    if args.once:
        # The collectors import flat_router / ollama_quota_tracker, both of which
        # print banners ("[profit] ProfitTracker loaded", "[shadow] ShadowHook
        # initialized", ...) at import time. On stdout those lines land in the
        # middle of the exposition text and corrupt the scrape — a real failure,
        # not cosmetic. Route stdout to stderr for the duration of the render so
        # nothing but metrics reaches the caller.
        real_stdout = sys.stdout
        sys.stdout = sys.stderr
        try:
            payload = render()
        finally:
            sys.stdout = real_stdout
        real_stdout.write(payload)
        return 0

    srv = HTTPServer(("0.0.0.0", args.port), Handler)
    print(f"[exporter] serving :{args.port} (proxy={PROXY_BASE})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
