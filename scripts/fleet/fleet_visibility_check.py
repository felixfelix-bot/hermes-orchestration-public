#!/usr/bin/env python3
"""fleet_visibility_check.py — alarm when the heartbeat peer mesh degrades.

The load-imbalance detector is only as good as its peer telemetry: with fewer
than two FRESH peers it stays silent (`analyze()` returns None), which is exactly
how the fleet reached three saturated nodes plus two idle nodes with no alert
(2026-10-06). This monitor is the cheap invariant that should have fired:

  * every node configured in `bot/fleet.json` (self + peers) must have a fresh
    heartbeat, and
  * at least `MIN_FRESH` nodes must be fresh, or cross-node routing is blind.

Exit codes:
  * 0 — healthy (silent), OR the problem is unchanged and was already alerted
    within the re-alert window (suppressed — deliberate: this cron is a pager,
    not a logger; the operator is re-notified on the 6h cadence, not every 15
    minutes). `--json` always prints the full JSON regardless of suppression.
  * 1 — fleet problem(s) printed (new or changed problem set, or the re-alert
    window elapsed).
  * 2 — the MONITOR itself is misconfigured (no fleet data under the resolved
    dir). A blind monitor must never look like a fleet outage.

Alert suppression: the signature of the problem set plus the last alert
timestamp are persisted in `<fleet_bot_dir>/fleet_visibility_state.json`
(same dir as the data, NOT under the profile). A healthy run KEEPS that record
— deleting it was the 2026-10-09 flap bug: an oscillating node recovered,
wiped the state, and re-paged on the next dip as if it were a new problem.
Re-alert window: `RE_ALERT_S` (default 21600 = 6h), env
`FLEET_VISIBILITY_RE_ALERT_S`, or `--re-alert-s` (0 = always re-alert).

Silent + exit 0 when healthy. Pure stdlib, zero tokens; safe as a `--no-agent`
cron.

Usage:
  fleet_visibility_check.py [--json] [--stale-s N] [--min-fresh N] [--re-alert-s N]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
from pathlib import Path

# The fleet data dir is resolved the way the fleet scripts do (see
# ~/.hermes/scripts/fleet_heartbeat.py: HOME/.hermes/bot). Do NOT consult
# HERMES_HOME here: the cron scheduler sets HERMES_HOME to the PROFILE
# directory, so a HERMES_HOME-based resolution silently relocates the fleet
# data to profiles/<x>/bot/ and turns a healthy fleet into a permanent false
# alarm (incident 2026-10-09: ~96 identical bogus alerts/day). FLEET_BOT_DIR
# remains the documented override (and what makes unit tests hermetic).
BOT = Path(os.environ.get("FLEET_BOT_DIR") or (Path.home() / ".hermes" / "bot"))
STALE_S = int(os.environ.get("FLEET_VISIBILITY_STALE_S", "300"))
MIN_FRESH = int(os.environ.get("FLEET_VISIBILITY_MIN_FRESH", "2"))
RE_ALERT_S = int(os.environ.get("FLEET_VISIBILITY_RE_ALERT_S", "21600"))
STATE_FILE = "fleet_visibility_state.json"


def _read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def _age(payload, now: float) -> float:
    ts = float((payload or {}).get("ts", 0) or 0)
    return (now - ts) if ts else float("inf")


def evaluate(cfg: dict, local: dict | None, peers: dict, now: float,
             stale_s: int = STALE_S, min_fresh: int = MIN_FRESH) -> tuple[int, list[str]]:
    """Return (fresh_count, problems). Pure — safe to unit-test."""
    node = cfg.get("node") or socket.gethostname()
    problems: list[str] = []
    fresh = 0

    if local and _age(local, now) <= stale_s:
        fresh += 1
    elif local:
        problems.append(f"{node}(self): heartbeat stale {int(_age(local, now))}s")
    else:
        problems.append(f"{node}(self): no heartbeat published")

    for peer in cfg.get("peers", []) or []:
        name = peer.get("name") or peer.get("host")
        if not name:
            continue
        p = peers.get(name)
        if p is None:
            problems.append(f"{name}: no heartbeat file (peer never pushed)")
            continue
        a = _age(p, now)
        if a > stale_s:
            problems.append(f"{name}: heartbeat stale {int(a)}s")
        else:
            fresh += 1

    if fresh < min_fresh:
        problems.append(
            f"only {fresh} fresh node(s) < {min_fresh}: "
            "cross-node load balancing is blind")
    return fresh, problems


def _load_peers(peer_dir: Path) -> dict:
    out: dict = {}
    if not peer_dir.is_dir():
        return out
    for f in sorted(peer_dir.glob("*.json")):
        if f.name.endswith((".ownership.json",)):
            continue
        payload = _read(f)
        if isinstance(payload, dict) and payload.get("node"):
            # prefer the plain <node>.json / <node>.health.json payload
            out.setdefault(str(payload["node"]), payload)
    return out


def _has_fleet_data(bot: Path) -> bool:
    return (any((bot / n).exists() for n in
                ("fleet.json", "fleet_heartbeat.json", "fleet_health.json"))
            or (bot / "peers").is_dir())


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--stale-s", type=int, default=STALE_S)
    ap.add_argument("--min-fresh", type=int, default=MIN_FRESH)
    ap.add_argument("--re-alert-s", type=int, default=RE_ALERT_S)
    args = ap.parse_args(argv)

    state_path = BOT / STATE_FILE

    if not _has_fleet_data(BOT):
        # A blind monitor is not a fleet outage: if the resolved dir holds no
        # fleet data at all, the monitor itself is misconfigured. The path IS
        # the diagnosis, so it goes in the message. Distinct exit code 2.
        fresh, problems, code = 0, [
            f"monitor misconfigured — no fleet data under {BOT} "
            "(looked for fleet.json, fleet_heartbeat.json, peers/)"], 2
    else:
        cfg = _read(BOT / "fleet.json", {}) or {}
        local = _read(BOT / "fleet_heartbeat.json", None) \
            or _read(BOT / "fleet_health.json", None)
        peers = _load_peers(BOT / "peers")
        fresh, problems = evaluate(cfg, local, peers, time.time(),
                                   stale_s=args.stale_s,
                                   min_fresh=args.min_fresh)
        code = 1

    if not problems:
        # Healthy: silent, but KEEP the last alert record. Deleting it here was
        # the flap bug (2026-10-09): a node whose heartbeat oscillated across
        # the threshold recovered, wiped the state, and then re-alerted as if it
        # were a brand-new problem — roughly every 15 minutes.
        return 0

    # Suppression: same problem set, already alerted, inside the window ->
    # say nothing (exit 0). The cron is a pager, not a logger.
    now = time.time()
    # Signature must be STABLE for a persistent problem. The message carries the
    # live age ("heartbeat stale 548s"), which grows every run — using the raw
    # text would give a fresh signature each time, defeat suppression, and re-page
    # a permanently stale node on every tick (2026-10-09).
    signature = "|".join(sorted(re.sub(r"\b\d+s\b", "Ns", p) for p in problems))
    state = _read(state_path, {}) or {}
    last_alert = float((state or {}).get("ts", 0) or 0)
    # Misconfiguration must remain loud on every run; suppression is only for
    # genuine fleet problems (exit 1), never for the monitor's own exit 2.
    # Normalize the STORED signature with the same age-bucketing before
    # comparing. A state file written by an older build carries an exact age
    # ("...stale 548s"); the current build computes "...stale Ns", so a raw
    # comparison reads a format change as a NEW problem and pages once more
    # (exactly what happened at 16:52 on 2026-10-09, right after the bucketing
    # shipped). Comparing both sides normalized makes a format drift harmless.
    stored_sig = re.sub(r"\b\d+s\b", "Ns", str(state.get("signature") or ""))
    suppressed = (code == 1
                  and stored_sig == signature
                  and args.re_alert_s > 0
                  and (now - last_alert) < args.re_alert_s)

    if args.json:
        print(json.dumps({"node": "monitor" if code == 2 else
                          (_read(BOT / "fleet.json", {}) or {}).get("node"),
                          "fresh": fresh, "problems": problems,
                          "suppressed": suppressed}, indent=1))
        if suppressed:
            return 0
    elif suppressed:
        return 0

    try:
        state_path.write_text(json.dumps(
            {"signature": signature, "ts": now, "problems": problems}))
    except OSError:
        pass  # never mask the alert with a state-write failure
    for p in problems:
        print(f"FLEET-VISIBILITY: {p}")
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
