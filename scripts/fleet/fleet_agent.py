#!/usr/bin/env python3
"""fleet_agent.py — per-node telemetry + heartbeat publisher (P2).

The control plane's *data* half: a node publishes its OWN live state to its OWN
relay, over the FIPS mesh, with no third-party hop.

Two ADDRESSABLE REPLACEABLE (NIP-33) events, both ``kind 30078``:

    d = "fleet/status/<node>"      full telemetry snapshot (the dashboard card)
    d = "fleet/heartbeat/<node>"   minimal liveness + status_age_s

Two events, not one, because the questions differ:

  * **status** answers "what is the node doing?" and is only as trustworthy as
    the collector that produced it — it carries ``status_age_s`` so a stalled
    ``fleet_health.py`` cannot masquerade as a healthy node.
  * **heartbeat** answers "is the node *there*?" and is published even when the
    collector is broken or absent, so a stale node is **visibly stale** rather
    than silently absent (the plan's explicit requirement).

Collection is NOT rebuilt here. ``ExecStartPre`` runs the canonical
``fleet_health.py``; this script only *reads* ``~/.hermes/bot/fleet_health.json``
and publishes it. Reusing the collector is the point.

Netns note (Option A, P1): the upstream jmcorgan/fips sidecar runs its own FIPS
daemon in a private netns. Fleet nodes do NOT — role 91-fleet-relay rides the
node's EXISTING mesh (`03-fips-mesh`) and the node's EXISTING fleet key, so
there is exactly one namespace and this agent is simply a node-local publisher
talking to its own relay on the raw `fips0` address (`ws://[fd59:…]:80`).
The `ws://<npub>.fips` NAME is for PEERS only: a node cannot resolve its own
name (measured on node-e — the local stub resolver answers `server misbehaving`).

Usage:
  fleet_agent.py                 # one tick: publish status + heartbeat
  fleet_agent.py --json          # one tick, print the result JSON
  fleet_agent.py --dry-run       # build the events, publish nothing
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
HEALTH_PATH = BOT / "fleet_health.json"
FLEET_CFG = BOT / "fleet.json"
OPS_CFG = BOT / "hermes_ops.json"
FIPS_PUB = Path("/etc/fips/fips.pub")

KIND = 30078                # NIP-33 addressable/replaceable app-data
DEFAULT_PORT = 80
STALE_AFTER_S = 300         # a status older than this is shown stale
PUBLISH_TIMEOUT = 45


# --------------------------------------------------------------------------- #
# event identity — one addressable coordinate per node per event type
# --------------------------------------------------------------------------- #
def status_d(node: str) -> str:
    return f"fleet/status/{node}"


def heartbeat_d(node: str) -> str:
    return f"fleet/heartbeat/{node}"


# --------------------------------------------------------------------------- #
# content builders (pure: fixture health in -> exact event JSON out)
# --------------------------------------------------------------------------- #
def _age(health: dict, now) -> tuple:
    ts = (health or {}).get("ts")
    try:
        return int(now) - int(ts), False
    except (TypeError, ValueError):
        return None, True


def status_content(health: dict, node: str, now=None) -> dict:
    """The dashboard card. Every field is safe-defaulted so a partial
    ``fleet_health.json`` still yields a valid event (never a dropped node)."""
    health = health or {}
    now = int(now if now is not None else time.time())
    age, unknown = _age(health, now)
    swap = dict(health.get("swap_thrash") or {})
    swap_out = {"thrashing": bool(swap.get("thrashing", False)),
                "level": swap.get("level", "ok"),
                "in_mb_s": swap.get("in_mb_s", 0.0),
                "out_mb_s": swap.get("out_mb_s", 0.0),
                "window_s": swap.get("window_s", 0.0),
                "rate_valid": bool(swap.get("rate_valid", False)),
                "used_mb": health.get("swap_used_mb", 0)}
    bw = health.get("bandwidth") or {"metered": False, "scope": "unmetered"}
    return {
        "node": node,
        "role": health.get("role", "worker"),
        "ts": now,
        "status_age_s": age,
        "stale": bool(unknown or (age is not None and age > STALE_AFTER_S)),
        "health_ts": health.get("ts"),
        # resource
        "load1": health.get("load1"),
        "load1_per_cpu": health.get("load1_per_cpu"),
        "nproc": health.get("nproc"),
        "mem_total_mb": health.get("mem_total_mb"),
        "mem_available_mb": health.get("mem_available_mb"),
        "disk_free_gb": health.get("disk_free_gb"),
        "storage_ok": health.get("storage_ok"),
        # swap — volume AND the rate verdict, so the dashboard flags thrash
        "swap_used_mb": health.get("swap_used_mb"),
        "swap": swap_out,
        # workers
        "workers": health.get("hermes_workers", health.get("workers", 0)),
        "fleet_cap": health.get("fleet_cap"),
        "headroom_score": health.get("headroom_score"),
        "headroom_pred_60s": health.get("headroom_pred_60s"),
        # burn / cost
        "spend_1h": health.get("spend_1h"),
        "tokens_1h": health.get("tokens_1h"),
        "calls_1h": health.get("calls_1h"),
        "cost_per_unit": health.get("cost_per_unit"),
        "waste_ratio": health.get("waste_ratio"),
        # metered drain vs budget (unmetered nodes carry scope="unmetered")
        "bandwidth": bw,
        # specs (cpu/mem/disk) for a node with no collector history
        "specs": {
            "cpu": health.get("nproc"),
            "mem_total_mb": health.get("mem_total_mb"),
            "disk_free_gb": health.get("disk_free_gb"),
        },
    }


def heartbeat_content(health: dict, node: str, now=None, pid=None,
                      uptime_s=None) -> dict:
    """Small and always publishable: the node's presence + how stale its status
    is. ``stale`` is True when the collector is missing or behind."""
    health = health or {}
    now = int(now if now is not None else time.time())
    age, unknown = _age(health, now)
    return {
        "node": node,
        "ts": now,
        "status_age_s": age,
        "stale": bool(unknown or (age is not None and age > STALE_AFTER_S)),
        "pid": pid if pid is not None else os.getpid(),
        "uptime_s": uptime_s,
    }


# --------------------------------------------------------------------------- #
# addressing
# --------------------------------------------------------------------------- #
def _fips_addr(iface: str = "fips0", runner=None) -> str:
    """The node's OWN mesh address, or ``""``.

    Load-bearing: a node **cannot resolve its own** ``ws://<npub>.fips`` name.
    On node-e the lookup dies with ``server misbehaving`` on 127.0.0.53 (the local
    stub resolver carries no ``.fips`` zone) and nak exits 3 — while the SAME
    name resolves fine from a peer, which is why P1's peer readback passed and
    this only appeared once the relay was addressed from the node itself.
    Publishing to self therefore uses the raw fips0 address, exactly as role
    91-fleet-relay publishes (``relay_fips_addr``).
    """
    runner = runner or subprocess.run
    try:
        # stdin=DEVNULL for the same reason publish() needs it: an inherited or
        # empty-pipe stdin makes these tools stall or silently no-op.
        r = runner(["ip", "-6", "-o", "addr", "show", "dev", iface,
                    "scope", "global"],
                   capture_output=True, text=True, timeout=5,
                   stdin=subprocess.DEVNULL)
        for line in (getattr(r, "stdout", "") or "").splitlines():
            parts = line.split()
            # "61: fips0    inet6 fd59:.../128 scope global ..."
            if len(parts) >= 4 and parts[2] == "inet6":
                return parts[3].split("/")[0]
    except Exception:  # noqa: BLE001
        pass
    return ""


def relay_url(npub=None, addr=None, port=DEFAULT_PORT) -> str:
    """The node's own relay. Prefer the mesh NAME (``ws://<npub>.fips:80``); fall
    back to the raw mesh address, which must be bracketed as an IPv6 literal."""
    if npub:
        return f"ws://{npub}.fips:{port}"
    if addr:
        return f"ws://[{addr}]:{port}"
    return f"ws://127.0.0.1:{port}"


def _nak_bin() -> str:
    for cand in (os.path.expanduser("~/.local/bin/nak"), "/usr/local/bin/nak",
                 "/usr/bin/nak"):
        if Path(cand).exists():
            return cand
    return "nak"


def _read_json(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return default


def load_health(path=HEALTH_PATH, now=None) -> tuple:
    """(health, age_s|None). A missing file is ``({}, None)`` — not an error:
    the heartbeat still goes out and the node reads as stale."""
    h = _read_json(path, None)
    if not isinstance(h, dict):
        return {}, None
    age, unknown = _age(h, now if now is not None else time.time())
    return h, (None if unknown else age)


# --------------------------------------------------------------------------- #
# publish
# --------------------------------------------------------------------------- #
# nak prints the event as bare JSON on stdout (with --envelope, a ["EVENT",…]
# frame). Either shape proves a REAL signed event was produced; a bare token like
# "success"/"published" does NOT (nak v0.21.2 emits no such word), so the old
# check accepted a no-op. We now require a parsable id (and, when present, a sig).
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX128 = re.compile(r"[0-9a-f]{128}")


def _event_id(value):
    """The event id iff `value` is EXACTLY a signed event object, else None.

    Strict by construction: the value must be a dict with 64-hex `id`, 64-hex
    `pubkey` and 128-hex `sig`. `fullmatch` (not `match`) so a trailing newline
    or any stray character cannot satisfy a hex field (reviewer LOW, round 3).
    """
    if not isinstance(value, dict):
        return None
    i, pk, sg = value.get("id"), value.get("pubkey"), value.get("sig")
    for field in (i, pk, sg):
        if not isinstance(field, str) or len(field) != len(field.strip()):
            return None
    if not (isinstance(i, str) and _HEX64.fullmatch(i)):
        return None
    if not (isinstance(pk, str) and _HEX64.fullmatch(pk)):
        return None
    if not (isinstance(sg, str) and _HEX128.fullmatch(sg)):
        return None
    return i


def _published_event(blob: str):
    """Return the event id iff `blob` carries a REAL signed event, else None.

    Whole-payload parsing, deliberately NOT fragment scanning. Round 2 tried to
    tolerate log noise by scanning for balanced `{...}`/`[...]` fragments — which
    (a) accepted unrelated containers that merely CONTAINED an event, such as
    `["NOTICE", {event}]`, and a truncated `["EVENT", {event}` whose inner object
    still parsed, and (b) miscounted braces inside JSON strings, so a perfectly
    valid event whose `content` contained `}` was REJECTED (reviewer HIGH+MEDIUM,
    round 3). Scanning is the wrong tool: it cannot know which container is the
    event.

    So we accept only two exact top-level shapes, trying each line of the output
    (nak may print log lines around its payload):
      * the bare event object,
      * the `["EVENT", {...}]` envelope — where the SECOND element must itself be
        a signed event, so a NOTICE/OK frame cannot pass.
    Anything else, including a truncated fragment, yields None.
    """
    if not blob:
        return None
    for line in (blob or "").splitlines():
        # NO trailing-comma tolerance: `rstrip(",")` let `{...},` parse as a
        # complete value, reporting success for output that is not one JSON value
        # (reviewer MEDIUM, round 4). Only an exact JSON line is considered.
        text = line.strip()
        if not text or text[0] not in "{[":
            continue
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            found = _event_id(value)
            if found:
                return found
        elif isinstance(value, list):
            # envelope: must be EXACTLY ["EVENT", <signed event>] — the marker is
            # case-SENSITIVE, since the protocol frame is uppercase and a
            # lower/mixed-case container is not a relay frame at all (round 4 LOW)
            if len(value) == 2 and value[0] == "EVENT":
                found = _event_id(value[1])
                if found:
                    return found
    return None


def publish(d_tag: str, content: dict, *, nak: str, nsec: str, relay: str,
            kind: int = KIND, timeout: int = PUBLISH_TIMEOUT, runner=None) -> dict:
    """Publish one addressable event. Never raises; returns an ok/rc record.

    ``stdin=DEVNULL`` is load-bearing, and an empty PIPE is NOT good enough:
    `subprocess.run(..., input="")` (and `printf '' | nak event …`) makes nak
    v0.21.2 exit **0** with EMPTY stdout+stderr while storing nothing — a silent
    no-op that reads as success. Only a real /dev/null stdin publishes.

    SECRET HANDLING: the key is passed via ``$NOSTR_SECRET_KEY`` in the child
    ENV, never as ``--sec <key>`` in argv — argv is world-readable through
    /proc/<pid>/cmdline, so `--sec` leaked the node's identity to any local
    process. nak reads that env var natively, so nothing else changes.
    """
    runner = runner or subprocess.run
    cmd = [nak, "event", "-k", str(kind), "-d", d_tag,
           "-c", json.dumps(content, separators=(",", ":")),
           relay]
    env = dict(os.environ)
    env["NOSTR_SECRET_KEY"] = nsec
    try:
        r = runner(cmd, capture_output=True, text=True, timeout=timeout,
                   stdin=subprocess.DEVNULL, env=env)
        blob = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or ""))
        event_id = _published_event(blob)
        ok = getattr(r, "returncode", 1) == 0 and event_id is not None
        return {"ok": bool(ok), "d": d_tag, "rc": getattr(r, "returncode", 1),
                "event_id": event_id, "out": blob.strip()[-400:]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "d": d_tag, "rc": -1, "error": str(exc)[:200]}


def run_tick(health: dict, *, node: str, nak: str, nsec: str, relay: str,
             now=None, pid=None, uptime_s=None, runner=None) -> dict:
    """One publish tick: status (if there is health) + heartbeat (always)."""
    now = int(now if now is not None else time.time())
    out = {"node": node, "relay": relay, "status": None, "heartbeat": None}
    if health:
        out["status"] = publish(status_d(node), status_content(health, node, now),
                                nak=nak, nsec=nsec, relay=relay, runner=runner)
    out["heartbeat"] = publish(
        heartbeat_d(node),
        heartbeat_content(health, node, now, pid=pid, uptime_s=uptime_s),
        nak=nak, nsec=nsec, relay=relay, runner=runner)
    return out


# --------------------------------------------------------------------------- #
# CLI wiring
# --------------------------------------------------------------------------- #
def resolve_node() -> str:
    cfg = _read_json(FLEET_CFG, {})
    return cfg.get("node") or socket.gethostname()


def resolve_relay(node: str, port: int, addr_getter=None) -> str:
    """Where THIS node publishes. Order matters:

    1. an explicit ``FLEET_RELAY_URL``/``HERMES_RELAY_URL`` (the systemd unit
       sets one, so operator intent always wins);
    2. the node's own raw fips0 address — the reliable self-target, since the
       node cannot resolve its own ``<npub>.fips`` name (see ``_fips_addr``);
    3. the advertised ``<npub>.fips`` name (works from peers / if DNS is wired);
    4. ``ws://127.0.0.1:<port>`` — strfry-adjacent fallback, never silently
       "succeeds" because publish() fails closed on empty output.
    """
    for env in ("FLEET_RELAY_URL", "HERMES_RELAY_URL"):
        if os.environ.get(env):
            return os.environ[env]
    addr = (addr_getter or _fips_addr)()
    if addr:
        return relay_url(addr=addr, port=port)
    try:
        npub = FIPS_PUB.read_text().strip()
        if npub:
            return relay_url(npub=npub, port=port)
    except OSError:
        pass
    return relay_url(port=port)


def resolve_nsec(node: str) -> str:
    cfg = _read_json(OPS_CFG, {})
    path = cfg.get("node_nsec")
    if not path:
        path = str(HERMES / "keys" / "hermes-ops" / f"{node}.nsec")
    try:
        return Path(path).expanduser().read_text().strip()
    except OSError:
        return ""


def uptime_s() -> int:
    try:
        return int(float(Path("/proc/uptime").read_text().split()[0]))
    except Exception:  # noqa: BLE001
        return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="fleet telemetry + heartbeat publisher")
    ap.add_argument("--node")
    ap.add_argument("--relay")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    node = args.node or resolve_node()
    relay = args.relay or resolve_relay(node, args.port)
    health, age = load_health(now=time.time())
    now = int(time.time())

    if args.dry_run:
        payload = {"node": node, "relay": relay, "status_age_s": age,
                   "status": status_content(health, node, now) if health else None,
                   "heartbeat": heartbeat_content(health, node, now,
                                                  uptime_s=uptime_s())}
        print(json.dumps(payload, indent=1))
        return 0

    nsec = resolve_nsec(node)
    if not nsec:
        print(f"[fleet-agent] {node}: no node nsec; cannot publish", file=sys.stderr)
        return 2
    nak = _nak_bin()
    res = run_tick(health, node=node, nak=nak, nsec=nsec, relay=relay,
                   now=now, uptime_s=uptime_s())
    res["status_age_s"] = age
    if args.json:
        print(json.dumps(res))
    else:
        print(f"[fleet-agent] {node}: status="
              f"{bool((res['status'] or {}).get('ok'))} heartbeat="
              f"{bool((res['heartbeat'] or {}).get('ok'))} relay={relay}",
              file=sys.stderr)
    # the heartbeat is the liveness signal: its failure is the only hard failure
    return 0 if (res["heartbeat"] or {}).get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
