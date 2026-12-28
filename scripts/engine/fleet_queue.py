#!/usr/bin/env python3
"""fleet_queue.py — pull-based, fleet-aware work queue core (K.2–K.4).

- classify()  : score a task's resource class + fit tags/requires/exclusions
- fit_ok()    : can this node run it?
- headroom()  : normalized spare-capacity score (imported from fleet_health)
- route()     : claim | defer | skip — "own resource gates" policy
- resolve_claims() : deterministic lease winner (earliest ts, hostname tie-break)
- signed buzz I/O for fleet-task / fleet-claim / fleet-done events

Local durable state: ~/.hermes/bot/fleet_queue_state.json

Pure functions are unit-tested (test_fleet_queue.py). CLI:
  fleet_queue.py advertise --board B --task T [--repo R] [--title S] [--class C]
  fleet_queue.py ingest
  fleet_queue.py sweep            # ingest + route + publish claims
  fleet_queue.py status
"""
from __future__ import annotations

import argparse
import json
import contextlib
import os
import socket
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
STATE = BOT / "fleet_queue_state.json"
FLEET_CFG = BOT / "fleet.json"
FIT = BOT / "fleet_fit.json"
OPS = BOT / "hermes_ops.json"

CLASS_RANK = {"light": 0, "medium": 1, "heavy": 2}
HEAVY_MARGIN = 0.15     # a heavy task needs this much more headroom elsewhere
# 2026-10-11 (pr/dispatch-offload-queue): lowered 0.15 -> 0.08 so a loaded node
# offloads light/medium work to a materially-more-idle peer more readily (broad
# offload). HEADROOM_FLOOR stays 0.05; a peer at/above the floor still has to be
# this much more idle, so a lightly-loaded peer is not spammed.
FALLBACK_S = 1800       # after this, heavy may be claimed by any fitting node
HEADROOM_FLOOR = 0.05   # below this a node has effectively no headroom
DEFER_MARGIN = 0.08     # light/medium defer to a peer this much more idle (D-130)
PEER_MAX_AGE_S = 300    # ignore peer health older than this (staleness guard, §14.21)

# Per-task claim history is bounded (2026-10-10, t_a65c116c). `state["claims"]`
# held 19,780 entries across 3,683 tasks on the live node; nothing ever trimmed
# them, and the dedupe scan was O(entries). Only the newest claims can decide a
# lease, so keep a short tail — but never evict a `started` entry, which is the
# no-preempt marker that stops two nodes running the same card.
_MAX_CLAIM_ENTRIES_PER_TASK = int(os.environ.get("FLEET_MAX_CLAIM_ENTRIES", "64"))

_HEAVY_KW = ("build", "compile", "test suite", "full test", "e2e", "playwright",
             "matrix", "benchmark", "cargo", "platformio", "cross-compile",
             "integration test", "long-running", "migration", "fuzz")
_LIGHT_KW = ("docs", "readme", "typo", "rename", "changelog", "llms.txt",
             "status update", "comment")
# D-130: coding work runs on the heavy model tier (glm-5.3)
_CODING_KW = ("code", "implement", "refactor", "fix", "bug", "pytest", "compile",
              "migrate", "schema", "parser", "api", "function", "class",
              "module", "script", "endpoint", "query", "algorithm", "review")

# Phase V6.1 — task disk-footprint estimate. Explicit `disk:<n>` tag wins, then a
# keyword heuristic, then a per-class default. Placement compares this against a
# node's free disk minus its reserve (V6.3).
_DISK_CLASS_DEFAULT = {"light": 1.0, "medium": 5.0, "heavy": 15.0}
_DISK_HEAVY_GB = 10.0
_DISK_KW = (
    ("openwrt sdk", 25), ("android-sdk", 15), ("android sdk", 15),
    ("docker build", 10), ("docker pull", 10), ("model download", 20),
    ("huggingface", 20), ("compileall", 3), ("bazel", 10), ("cargo build", 8),
    ("npm ci", 3), ("conda", 8), ("node_modules", 3), ("test suite", 3),
    ("e2e", 3), ("build", 5), ("compile", 5),
)


def _read_json(p, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return d if d is not None else {}


def _write_json(p: Path, payload):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    tmp.replace(p)


def _self() -> str:
    return _read_json(FLEET_CFG, {}).get("node") or socket.gethostname()


def load_peers(now: float | None = None) -> list[dict]:
    """Fresh peer health dicts, deduped by node (prefer health over heartbeat).

    Staleness guard (§14.21): a peer whose ``ts`` is older than
    ``PEER_MAX_AGE_S`` is dropped, so routing/balancing never acts on a dead or
    lagging node's stale telemetry. ``peers/<node>.health.json`` (carries
    ``headroom_score``) wins over the raw ``peers/<node>.json`` heartbeat; ties
    prefer the newer ``ts``.
    """
    now = time.time() if now is None else now

    def _rank(h: dict) -> tuple[int, float]:
        return (1 if "headroom_score" in h else 0, float(h.get("ts", 0) or 0))

    best: dict[str, dict] = {}
    for f in sorted((BOT / "peers").glob("*.json")):
        h = _read_json(f, None)
        if not isinstance(h, dict):
            continue
        n = h.get("node")
        if not n or now - float(h.get("ts", 0) or 0) > PEER_MAX_AGE_S:
            continue
        if n not in best or _rank(h) > _rank(best[n]):
            best[n] = h
    return list(best.values())


def _fit() -> dict:
    return _read_json(FIT, {})


# ── pure logic ────────────────────────────────────────────────────────────────

def classify(board: str, repo: str, title: str, body: str,
             explicit_tags: str = "", explicit_class: str = "") -> dict:
    """Return {resource_class, tags, requires, exclusions, repo}."""
    text = f"{title} {body}".lower()
    cls = explicit_class if explicit_class in CLASS_RANK else ""
    if not cls:
        if any(k in text for k in _HEAVY_KW):
            cls = "heavy"
        elif any(k in text for k in _LIGHT_KW):
            cls = "light"
        else:
            cls = "medium"
    tags = [t.strip() for t in explicit_tags.split(",") if t.strip()]
    if repo and f"repo:{repo}" not in tags:
        tags.append(f"repo:{repo}")
    requires = [t for t in tags
                if t.startswith(("repo:", "cap:", "tool:"))]
    exclusions = [t[len("exclude:"):] for t in tags if t.startswith("exclude:")]
    exclusions += [t for t in tags if t == "canary-only"]
    disk_gb_est = estimate_disk_gb(text, cls, tags)
    return {"resource_class": cls, "tags": tags, "requires": requires,
            "exclusions": exclusions, "repo": repo,
            "disk_gb_est": disk_gb_est, "disk_heavy": disk_gb_est >= _DISK_HEAVY_GB}


def _class_rank(c: str) -> int:
    return CLASS_RANK.get(c, 1)


def estimate_disk_gb(text: str, cls: str, tags: list[str]) -> float:
    """Task disk estimate (GB): explicit `disk:<n>` tag > keyword > class default."""
    for t in tags:
        if t.startswith("disk:"):
            try:
                return float(t.split(":", 1)[1])
            except ValueError:
                pass
    low = (text or "").lower()
    for kw, gb in _DISK_KW:
        if kw in low:
            return float(gb)
    return float(_DISK_CLASS_DEFAULT.get(cls, 5.0))


def disk_fit(node_health: dict, task: dict, reserve_gb: float = 0.0) -> bool:
    """True if the node can host the task's disk footprint after its reserve
    (Phase V6.3). `node_health.disk_reserve_gb` overrides `reserve_gb`."""
    reserve = float(node_health.get("disk_reserve_gb", reserve_gb) or reserve_gb)
    free = float(node_health.get("disk_free_gb") or 0)
    est = float(task.get("disk_gb_est") or 0)
    return (free - reserve) >= est


def disk_defer(me: dict, peers: list[dict], task: dict,
               reserve_gb: float = 0.0) -> str | None:
    """If `me` lacks disk for the task, name the fitting peer with the most free
    disk (post-reserve); else None (Phase V6.3)."""
    if disk_fit(me, task, reserve_gb):
        return None
    best, best_name = -1.0, None
    for p in peers or []:
        if p.get("node") == me.get("node") or not disk_fit(p, task, reserve_gb):
            continue
        free = float(p.get("disk_free_gb") or 0)
        if free > best:
            best, best_name = free, p.get("node")
    return best_name


def disk_claim_warning(node_health: dict, task: dict,
                       reserve_gb: float = 0.0) -> str | None:
    """Warn-only (until V5.3 completes): a disk-heavy task about to run where it
    doesn't fit after reserve. Returns a message, or None."""
    if float(task.get("disk_gb_est") or 0) >= _DISK_HEAVY_GB and \
            not disk_fit(node_health, task, reserve_gb):
        return (f"disk-heavy {task.get('id') or task.get('title')} on "
                f"{node_health.get('node')} needs ~{task.get('disk_gb_est')}G, "
                f"free {node_health.get('disk_free_gb')}G - reserve {reserve_gb}G "
                f"(warn-only until V5.3)")
    return None


def is_heavy_or_coding(task: dict) -> bool:
    """D-130: route to the heavy model tier (glm-5.3) when the task is heavy or
    reads as coding; light/docs stay on the node default (glm-5.2)."""
    if task.get("resource_class") == "heavy":
        return True
    text = f"{task.get('title', '')} {task.get('body', '')}".lower()
    return any(k in text for k in _HEAVY_KW + _CODING_KW)


def reviewer_profile(task: dict) -> str | None:
    """D-131: honour a `reviewer:<name>` (or `review:<name>`) marker so a review
    card runs with the right cross-family profile on whichever node claims it."""
    import re
    tags = task.get("tags") or []
    for t in tags:
        m = re.match(r"^(?:reviewer|review):([a-z0-9_-]+)$", str(t).lower())
        if m:
            return f"worker-reviewer-{m.group(1)}"
    text = f"{task.get('title', '')} {task.get('body', '')}"
    m = re.search(r"\breviewer[:=]\s*([a-z0-9_-]+)", text, re.I)
    if m:
        return f"worker-reviewer-{m.group(1).lower()}"
    return None


def fit_ok(fit: dict, task: dict) -> tuple[bool, str]:
    """Can a node with this fit profile run the task?

    Fail CLOSED on a missing/empty fit profile: a node that has not been
    materialized (no `fleet_fit.json`, so no repos/providers) must NOT claim
    offload work. Previously an empty profile was treated as "fits everything",
    so unmaterialized peers claimed tasks they could not run; every worker then
    died and the card was written back to `blocked` (the 2026-10-09 block-loop).
    """
    if not fit:
        return False, "no-fit-profile"
    repos = set(fit.get("repos", []))
    caps = set(fit.get("capabilities", []))
    excl = set(fit.get("exclusions", []))
    if excl & set(task.get("exclusions", [])):
        return False, f"excluded:{sorted(excl & set(task.get('exclusions', [])))}"
    for r in task.get("requires", []):
        if r.startswith("repo:") and r[5:] not in repos:
            return False, f"missing {r}"
        if r.startswith("cap:") and r[4:] not in caps:
            return False, f"missing {r}"
    if _class_rank(task.get("resource_class", "medium")) > \
            _class_rank(fit.get("max_class", "heavy")):
        return False, "class>max_class"
    return True, ""


def _policy() -> dict:
    """Max-headroom placement policy (fail-soft to {} = no policy loaded)."""
    try:
        import placement_policy as pp  # type: ignore
        return pp.load_policy()
    except Exception:
        return {}


def _self_is_gateway(my_health: dict, pol: dict) -> bool:
    """True when THIS node is a gateway host reserved from batch work."""
    if not pol.get("gateway_hosts"):
        return False
    try:
        import placement_policy as pp  # type: ignore
        return pp.is_gateway_host(my_health.get("node"), pol) and \
            not bool(pol.get("gateway_host_batch_eligible", False))
    except Exception:
        return False


def headroom(health: dict) -> float:
    """Expected headroom for placement: the Kalman-predicted trajectory when a
    history/forecast is published, else the current ``headroom_score`` (K.1).

    The prediction lets placement act on where headroom is *going* (a node that
    just started six autorouting jobs collapses before its next sample), not
    just where it is right now.
    """
    if health.get("headroom_hist") or health.get("headroom_pred_60s") is not None:
        try:
            import placement_policy as pp  # type: ignore
            return pp.node_expected_headroom(health, pp.load_policy())
        except Exception:
            pass
    if "headroom_score" in health:
        try:
            return float(health["headroom_score"])
        except (TypeError, ValueError):
            pass
    try:
        from fleet_health import headroom_score  # type: ignore
        return float(headroom_score(health))
    except Exception:
        return 0.0


def route(task: dict, my_health: dict, peer_healths: list[dict],
          my_fit: dict, now: float) -> tuple[str, str]:
    """Decide whether THIS node should claim a task. Returns (decision, reason).

    claim = I take it; defer = leave for a better-fitting/higher-headroom peer;
    skip = I cannot/should not run it.
    """
    ok, why = fit_ok(my_fit, task)
    if not ok:
        return "skip", f"unfit: {why}"
    mine = headroom(my_health)
    cls = task.get("resource_class", "medium")

    # The placement policy is the single source of truth for the thresholds; the
    # module constants are only the fallback when no policy is loaded.
    pol = _policy()
    floor, fallback = HEADROOM_FLOOR, FALLBACK_S
    hmargin, dmargin = HEAVY_MARGIN, DEFER_MARGIN
    try:
        import placement_policy as pp  # type: ignore
        floor = pp.headroom_floor(pol)
        fallback = pp.fallback_s(pol)
        _m = pp.margins(pol)
        hmargin = _m.get("heavy", HEAVY_MARGIN)
        dmargin = _m.get("medium", DEFER_MARGIN)
    except Exception:
        pass

    # Phase V6.3 — disk-aware: a task whose footprint doesn't fit here (after the
    # node's reserve) must defer to the fitting peer with the most free disk.
    dpeer = disk_defer(my_health, peer_healths, task,
                       float((my_fit or {}).get("disk_reserve_gb") or 0.0))
    if dpeer:
        return "defer", (f"disk {task.get('disk_gb_est')}G->{dpeer} "
                         f"(free {my_health.get('disk_free_gb')}G < need)")

    best_peer, best_name = -1.0, None
    for p in peer_healths or []:
        if p.get("node") == my_health.get("node"):
            continue
        f = p.get("fit") or {}
        okp, _ = fit_ok(f, task) if f else (False, "no-fit")
        if not okp:
            continue
        hp = headroom(p)
        if hp > best_peer:
            best_peer, best_name = hp, p.get("node")

    cts = task.get("created_ts")
    waited = (now - float(cts)) if cts is not None else 0.0

    # Max-headroom placement: a gateway host is reserved for gateway/signal/
    # bridge work, so it defers ALL batch work to any fitting peer — but only
    # until the fallback window elapses (anti-deadlock): after `fallback` it may
    # claim like any other node, so a starved card is never held forever. With
    # no fitting peer it falls through to the normal branches (degraded mode).
    if best_name and best_peer >= floor and waited < fallback and \
            _self_is_gateway(my_health, pol):
        return "defer", f"gateway-host->{best_name}({best_peer:.2f})"

    if cls == "heavy":
        if best_name and best_peer >= mine + hmargin and waited < fallback:
            return "defer", f"heavy->{best_name}({best_peer:.2f}>{mine:.2f}+{hmargin})"
        if mine >= floor:
            return "claim", f"heavy headroom {mine:.2f}"
        if best_name:
            return "defer", f"heavy no-local-headroom->{best_name}"
        return "skip", f"heavy no-headroom (waited {int(waited)}s)"

    # light / medium — defer to a materially more idle peer (D-130)
    if best_name and best_peer >= floor and \
            best_peer >= mine + dmargin:
        return "defer", (f"{cls}->{best_name}"
                         f"({best_peer:.2f}>={mine:.2f}+{dmargin})")
    if mine >= floor:
        return "claim", f"{cls} headroom {mine:.2f}"
    if best_name and best_peer >= floor:
        return "defer", f"{cls}->{best_name}({best_peer:.2f})"
    return "skip", f"{cls} no-headroom"


def resolve_claims(claims: dict) -> dict:
    """claims: {task_id: [{node, ts, headroom, started}]} -> {task_id: winner}.

    D-130 resource-aware lease with a **started-sticky** guard: once a node has
    begun executing a task (`started`), it keeps the lease (no preemption of
    running work, no-kill). Otherwise prefer highest current headroom; tie-break
    earliest ts, then node. Deterministic on identical inputs. Backward
    compatible when `headroom`/`started` are absent (earliest ts)."""
    winners = {}
    for tid, entries in claims.items():
        valid = [e for e in entries if e.get("node") and e.get("ts") is not None]
        if not valid:
            continue
        started = {e["node"] for e in valid if e.get("started")}
        if started:
            pool = [e for e in valid if e["node"] in started]
            pool.sort(key=lambda e: (float(e["ts"]), e["node"]))
        else:
            pool = valid
            pool.sort(key=lambda e: (-float(e.get("headroom") or 0.0),
                                     float(e["ts"]), e["node"]))
        winners[tid] = pool[0]["node"]
    return winners


def should_yield(task: dict, my_health: dict, peer_healths: list[dict],
                 my_fit: dict, now: float,
                 margin: float = DEFER_MARGIN) -> str | None:
    """D-130 rebalance: return the name of a materially more-idle fitting peer
    that should take this task, else None. Callers MUST only use this for
    tasks that are queued/claimed but NOT running (no-kill policy)."""
    mine = headroom(my_health)
    me = my_health.get("node")
    best, best_name = mine + margin, None
    for p in peer_healths or []:
        if p.get("node") == me:
            continue
        f = p.get("fit") or {}
        okp, _ = fit_ok(f, task)
        if not okp:
            continue
        hp = headroom(p)
        if hp >= best:
            best, best_name = hp, p.get("node")
    return best_name


# ── signed buzz I/O ───────────────────────────────────────────────────────────

def _nak() -> str:
    for c in (os.path.expanduser("~/.local/bin/nak"), "/usr/local/bin/nak",
              "/usr/bin/nak"):
        if Path(c).exists():
            return c
    return "nak"


def _ops() -> dict:
    return _read_json(OPS, {})


def publish(content: dict, tag: str) -> bool:
    o = _ops()
    group = o.get("orange_group")
    nsec = Path(os.path.expanduser(o.get("node_nsec", "")))
    if not group or not nsec.exists():
        return False
    try:
        key = nsec.read_text().strip()
    except OSError:
        return False
    args = [_nak(), "event", "-k", "9",
            "-c", json.dumps(content, separators=(",", ":")),
            "-t", f"h={group}", "-t", "client=hermes-fleet", "-t", f"t={tag}",
            "--sec", key, "--auth", o.get("orange_relay", "wss://relay.orangesync.tech")]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=45)
        return "success" in (r.stdout + r.stderr)
    except Exception:
        return False


def fetch(tag: str, limit: int = 200) -> list[dict]:
    o = _ops()
    group = o.get("orange_group")
    nsec = Path(os.path.expanduser(o.get("node_nsec", "")))
    if not group or not nsec.exists():
        return []
    try:
        key = nsec.read_text().strip()
    except OSError:
        return []
    args = [_nak(), "req", "--auth", "--sec", key, "-k", "9",
            "-t", f"h={group}", "-t", f"t={tag}", "--limit", str(limit),
            o.get("orange_relay", "wss://relay.orangesync.tech")]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except Exception:
        return []
    out = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
            body = json.loads(ev.get("content") or "{}")
            body["_ts"] = float(ev.get("created_at", 0) or 0)
            out.append(body)
        except Exception:
            continue
    return out


# ── private bus (SSH peer-push ledger; never the public relay) ─────────────────

PRIVATE_DIR = HERMES / "state" / "fleet-private"

# ── bounded + incremental ledger reads (t_a65c116c) ───────────────────────────
#
# 2026-10-10 (PR #505) bounded every read to a 4 MB TAIL WINDOW. Measured
# 2026-10-11 on CobradorWave, a window is still far too much: the scheduler's
# `/proc/<pid>/io` showed `read_bytes` 577.4 GB over 24.2 h (6.63 MB/s) with a
# single peer ledger open, because every 120 s tick re-read that window for every
# (ledger x tag) pair — ~96 MB/tick, ~33 MB of it real block reads once memory
# pressure evicts the page cache (io `full avg10` 31 %, swap 8.0/19 GB). Almost
# all of those bytes are the SAME bytes: a peer ledger is append-only, so only
# the appended tail can carry news. Keep a per-file cursor and consume the delta.
LEDGER_TAIL_BYTES = int(os.environ.get("FLEET_LEDGER_TAIL_BYTES", str(4 << 20)))

# A peer ships its whole ledger with `cat > <dest>` every 30 s (fleet_heartbeat,
# unit `OnUnitActiveSec=30`) and the 10 s SSH write timeout cuts that short, so
# the mirror truncates and refills — observed flapping between 131 MB and
# 259 MB in one morning. A cursor must therefore tell "the writer is mid-rewrite,
# and the bytes we already consumed are still a prefix of the file" (wait, cheap)
# from "the ledger was rotated/truncated for real" (re-anchor now, or records go
# unseen for that window):
#   * shrink to below 1/LEDGER_RESET_RATIO of the cursor -> re-anchor immediately
#   * any other shrink -> grace: the file regrows past the cursor on the next
#     heartbeat and the delta resumes; re-anchor after LEDGER_SHRINK_GRACE_S.
LEDGER_RESET_RATIO = int(os.environ.get("FLEET_LEDGER_RESET_RATIO", "3"))
LEDGER_SHRINK_GRACE_S = float(os.environ.get("FLEET_LEDGER_SHRINK_GRACE_S", "300"))

# Rotation bound (card PART 2). The ledgers are append-only and were unbounded —
# 208-259 MB per peer on 2026-10-11 and growing forever, re-shipped whole every
# 30 s. Bound the PRODUCER: a peer's mirror is a byte copy of this file, so
# capping the source caps every copy on every node. Between MAX and KEEP the
# scheduler re-anchors with a bounded window (never a whole-file read).
SEGMENT_KEEP = 40                     # newest archive/evicted segments to keep
SEGMENT_MAX_BYTES = 512 * 1024 * 1024  # and never exceed this total
SEGMENT_HARD_MAX = 120                 # absolute count ceiling, regardless of size
LEDGER_MAX_BYTES = int(os.environ.get("FLEET_LEDGER_MAX_BYTES", str(32 << 20)))
LEDGER_KEEP_BYTES = max(
    int(os.environ.get("FLEET_LEDGER_KEEP_BYTES", str(8 << 20))),
    2 * LEDGER_TAIL_BYTES,   # must still cover the reader's cold-start window
)
# Cursors are tiny but the set of ledger paths is not ours to bound; cap it.
LEDGER_MAX_CURSORS = int(os.environ.get("FLEET_LEDGER_MAX_CURSORS", "64"))

_LEDGER_CURSORS: dict[str, dict] = {}
# Ledger I/O actually performed by this process — the acceptance metric for the
# read-storm fix (`bytes` is bytes read from the ledgers, not from the page
# cache's point of view).
_LEDGER_IO = {"calls": 0, "bytes": 0, "lines": 0}


def ledger_io_stats() -> dict:
    """Bytes/lines read from the private ledgers by this process."""
    return dict(_LEDGER_IO)


def reset_ledger_cursors() -> None:
    """Forget every cursor + counter (tests, or a deliberately fresh reader)."""
    _LEDGER_CURSORS.clear()
    for k in _LEDGER_IO:
        _LEDGER_IO[k] = 0


def _read_span(p: Path, start: int, drop_partial: bool = False) -> tuple[list[str], int]:
    """Complete lines in `p[start:EOF]`, plus the offset to resume from.

    A trailing partial line is never consumed (the cursor stays at its first
    byte, so the next call re-reads just that record) and, when the window
    starts mid-line, the leading fragment is dropped. A half-written record is
    therefore never parsed as one.
    """
    try:
        with p.open("rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:
        return [], start
    _LEDGER_IO["calls"] += 1
    _LEDGER_IO["bytes"] += len(data)
    if drop_partial:
        nl = data.find(b"\n")
        if nl < 0:
            return [], start + len(data)   # nothing but a fragment: consume it
        start += nl + 1
        data = data[nl + 1:]
    cut = data.rfind(b"\n")
    if cut < 0:
        return [], start
    consumed = cut + 1
    lines = data[:consumed].decode("utf-8", "replace").splitlines()
    _LEDGER_IO["lines"] += len(lines)
    return lines, start + consumed


def _tail_lines(p: Path, max_bytes: int = LEDGER_TAIL_BYTES) -> list[str]:
    """Complete trailing lines of `p`, reading at most `max_bytes` from the end.

    Bounded window for callers that do not keep a cursor (fleet_claim's reply
    path). `fetch_private` uses the incremental reader below instead.
    """
    try:
        size = p.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    start = max(0, size - max_bytes)
    lines, _ = _read_span(p, start, drop_partial=start > 0)
    return lines


def _ledger_cursor(p: Path) -> dict | None:
    """Per-file cursor: inode, per-tag offsets, shrink-grace timestamp."""
    try:
        st = p.stat()
    except OSError:
        return None
    key = str(p)
    ino = int(getattr(st, "st_ino", 0))
    cur = _LEDGER_CURSORS.get(key)
    if cur is None or cur.get("ino") != ino:   # new file (or replaced: rotation)
        if len(_LEDGER_CURSORS) > LEDGER_MAX_CURSORS:
            _LEDGER_CURSORS.clear()
        cur = {"ino": ino, "offsets": {}, "dry_since": None, "size": 0}
        _LEDGER_CURSORS[key] = cur
    cur["size"] = int(st.st_size)
    return cur


def _anchor(p: Path, cur: dict, tag: str, size: int,
            invalidate_others: bool = False) -> list[str]:
    """Read one bounded tail window and anchor `tag` at the end of it.

    Cold start (first sight of a file, nothing to compare against) anchors
    ONLY this tag: `_ingest_into` fetches one tag at a time, so wiping the
    siblings here would make each of them re-anchor on its own call and every
    later tick repeat that forever (measured: 77 MB/30 s tick instead of 0).

    A real truncation/rotation (`invalidate_others`) is different: every tag's
    offset then points into bytes that no longer exist, so drop them all and
    let the siblings re-anchor from the same new tail.
    """
    start = max(0, size - LEDGER_TAIL_BYTES)
    if invalidate_others:
        cur["offsets"] = {}
    cur["offsets"][tag] = start
    cur["dry_since"] = None
    lines, cur["offsets"][tag] = _read_span(p, start, drop_partial=start > 0)
    return lines


def _read_new_lines(p: Path, tag: str, now: float | None = None) -> list[str]:
    """Lines appended to `p` since the last call **for `tag`**.

    Each tag carries its own offset: `_ingest_into` calls this once per tag over
    the same files, so a shared cursor would let the first tag consume the delta
    and starve the others. Cold start (first sight of the file) backfills one
    bounded tail window, exactly as the previous reader did.
    """
    cur = _ledger_cursor(p)
    if cur is None:
        return []
    size = cur["size"]
    start = cur["offsets"].get(tag)
    if start is None:                                   # cold start
        return _anchor(p, cur, tag, size)
    if size > start:                                    # the delta
        cur["dry_since"] = None
        lines, cur["offsets"][tag] = _read_span(p, start)
        return lines
    if size == start:                                   # nothing appended
        cur["dry_since"] = None
        return []
    # size < start: the file shrank below the cursor
    if size * LEDGER_RESET_RATIO < start:               # rotation / truncation
        return _anchor(p, cur, tag, size, invalidate_others=True)
    now = time.time() if now is None else now           # torn `cat >` rewrite
    if cur["dry_since"] is None:
        cur["dry_since"] = now
    elif now - cur["dry_since"] > LEDGER_SHRINK_GRACE_S:
        return _anchor(p, cur, tag, size, invalidate_others=True)
    return []


def segment_retention(path: Path, keep: int | None = None,
                      max_total_bytes: int | None = None,
                      hard_max: int | None = None) -> dict:
    """Bound archive/evicted segment accumulation for one ledger.

    Enforces BOTH a count ceiling and a byte ceiling, and does not stop early merely
    because it is under one of them — an earlier version returned as soon as
    ``len(segs) <= keep`` (even when those segments exceeded the byte limit) and stopped
    once under the byte limit (even when the hard count cap was not met), so neither bound
    was actually enforced (review round 7).

    These segments are NOT protocol recovery copies: they exist so a local operator can
    inspect history, and a peer can never fetch them. Retention deletes strictly by local
    age, oldest first.
    """
    keep = SEGMENT_KEEP if keep is None else keep
    max_total_bytes = SEGMENT_MAX_BYTES if max_total_bytes is None else max_total_bytes
    hard_max = SEGMENT_HARD_MAX if hard_max is None else hard_max
    segs = [q for q in (
        list(path.parent.glob(path.name + ".archive.*.gz")) +
        list(path.parent.glob(path.name + ".evicted.*.gz")))
        if not q.name.endswith(".tmp")]
    segs.sort(key=lambda q: (q.stat().st_mtime if q.exists() else 0, q.name))
    report = {"segments": len(segs), "removed": 0, "freed_bytes": 0}
    total = sum(q.stat().st_size for q in segs if q.exists())
    for q in segs:
        over_count = (len(segs) - report["removed"]) > hard_max
        over_bytes = total > max_total_bytes
        # `keep` protects a MINIMUM count, but it must not override the byte ceiling:
        # exceeding the byte bound is exactly the disk-exhaustion condition retention
        # exists to prevent. Only the final segment is absolutely protected.
        remaining = len(segs) - report["removed"]
        if remaining <= 1:
            break
        if not (over_count or over_bytes):
            break
        if remaining <= max(keep, 1) and not over_bytes:
            break
        try:
            n = q.stat().st_size
            q.unlink()
        except OSError:
            continue
        total -= n
        report["removed"] += 1
        report["freed_bytes"] += n
    report["segments"] -= report["removed"]
    return report


def rotate_ledger(p: Path, max_bytes: int | None = None,
                  keep_bytes: int | None = None) -> bool:
    """Deprecated no-op: cap-based eviction is NOT permitted.

    This function used to bound a ledger by dropping its oldest bytes. Every version was
    wrong for the same reason: a peer's cursor is a TRANSFER RANGE, not a durable receipt
    of everything below it, and the archive segments are not part of the replication
    protocol — so evicted bytes are unrecoverable for a peer however faithfully they were
    gzipped. Eviction therefore has no valid proof and is not performed.

    Kept as a signature-compatible no-op so existing callers keep working; it only reports
    pressure. Compaction happens in fleet_heartbeat via whole-file acknowledgement, which
    is the one mechanism with a valid proof. See the module docstring of
    fleet_heartbeat._maybe_truncate_after_ack for the condition.
    """
    max_bytes = LEDGER_MAX_BYTES if max_bytes is None else max_bytes
    try:
        size = p.stat().st_size
    except OSError:
        return False
    if max_bytes > 0 and size > max_bytes:
        print(f"[fleet-queue] ledger {p.name} exceeds {max_bytes} B ({size} B); "
              f"eviction not permitted — compaction is whole-file-ack only",
              file=sys.stderr)
    return False


def rotate_all_ledgers() -> dict:
    """Bound EVERY coordination ledger on disk to ``LEDGER_MAX_BYTES``.

    Why a sweep and not just the per-writer call: rotation only ran on the paths
    that remembered to call it (``publish_private``), so any other appender
    (``fleet_claim._private_append``) grew its ledger unbounded and the 30 s
    heartbeat then shipped that whole file to every peer. Measured 2026-10-12:
    node-e 259 MB, node-f 585 MB on the producers, 166/136 MB mirrors on the
    readers, ~156 MB/s of block reads on one node. The heartbeat runs on every
    node, so sweeping there bounds the producers no matter which script wrote
    the bytes — and a mirror is a byte copy of its source, so bounding the
    source bounds every copy.

    Returns ``{"scanned", "rotated", "freed_bytes"}``.
    """
    report = {"scanned": 0, "rotated": 0, "freed_bytes": 0}
    seen: set[str] = set()
    for p in _private_paths():
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p)
        if key in seen:
            continue
        seen.add(key)
        try:
            before = p.stat().st_size
        except OSError:
            continue
        report["scanned"] += 1
        if before <= LEDGER_MAX_BYTES:
            continue
        try:
            if rotate_ledger(p):
                report["rotated"] += 1
                report["freed_bytes"] += max(0, before - p.stat().st_size)
        except OSError:
            continue
    return report


def _private_paths() -> list[Path]:
    paths = list(PRIVATE_DIR.glob("events-*.jsonl")) if PRIVATE_DIR.exists() else []
    paths += list((BOT / "peers").glob("events-*.jsonl"))
    return paths


@contextlib.contextmanager
def ledger_write_lock(path):
    """Serialise ALL writers (and rotation) of one private ledger on one lock file.

    Why this exists: destructive rotation cannot be made lossless while writers append
    with a bare ``open("a")``. A rotator could snapshot, then a writer could append into
    the gap, and the append would be lost — and ``_private_append`` swallows ``OSError``,
    so the loss was silent. Rotation is therefore only safe once every writer takes the
    same lock, which is what this provides.

    The lock is a sibling file, not the ledger itself: rotation renames the ledger, so
    locking the ledger's own inode would move the lock out from under the next writer.
    """
    lock_path = path.with_name(path.name + ".lock")
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


class LedgerAtCapacity(OSError):
    """A ledger is at its cap and compaction is blocked, so the append is refused.

    This is deliberate BACKPRESSURE, not a bug: it trades a refused coordination write for
    guaranteed disk exhaustion. Callers must surface it rather than swallow it.
    """


def append_private_locked(path: Path, line: str, max_bytes: int | None = None) -> None:
    """Append one record under the writer lock, enforcing admission control.

    The check and the append are ONE critical section, so the size cannot change between
    them. Refusal raises ``LedgerAtCapacity``; it is never silently converted into a
    successful publish.
    """
    max_bytes = LEDGER_MAX_BYTES if max_bytes is None else max_bytes
    encoded = line.encode("utf-8")
    with ledger_write_lock(path):
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            size = 0
        except OSError:
            raise
        # PROJECTED size, not just current size: a single large record admitted while
        # `size < max_bytes` could take the file arbitrarily past the cap in one write,
        # which defeats the disk-pressure bound (review round 8). An oversized single
        # record is REJECTED — the only policy consistent with a hard maximum.
        if max_bytes > 0 and size + len(encoded) > max_bytes:
            raise LedgerAtCapacity(
                f"{path.name} would exceed capacity ({size} + {len(encoded)} B > "
                f"{max_bytes} B) and compaction is blocked; refusing to admit the record")
        with path.open("ab") as fh:
            fh.write(encoded)


def publish_private(content: dict, tag: str) -> bool:
    """Append a coordination event to this node's private ledger. The heartbeat
    ships the ledger to the peer over SSH. Never touches the public relay."""
    try:
        PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"tag": tag, "ts": time.time(), "content": content},
                          separators=(",", ":"))
        path = PRIVATE_DIR / f"events-{_self()}.jsonl"
        append_private_locked(path, line + "\n")   # atomic check+append, backpressure
        return True
    except LedgerAtCapacity:
        raise                                        # caller must see the refusal
    except OSError:
        return False


def fetch_private(tag: str, limit: int = 500) -> list[dict]:
    """Newest `limit` records of `tag` **not yet consumed by this process**.

    Cold start backfills one bounded tail window (see `_read_new_lines`); after
    that only the bytes appended since the previous call are read, so the
    per-tick cost is O(new events) instead of O(ledger set). Same semantics for
    anything that still matters: the last `limit` matching records, oldest first.
    """
    limit = max(1, int(limit))
    out: "deque[dict]" = deque(maxlen=limit)
    for p in _private_paths():
        try:
            lines = _read_new_lines(p, tag)
        except Exception:  # noqa: BLE001 — never let one ledger break the tick
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("tag") != tag:
                continue
            body = rec.get("content") or {}
            body["_ts"] = rec.get("ts", 0)
            out.append(body)
    return list(out)



def publish_any(content: dict, tag: str, private: bool) -> bool:
    return publish_private(content, tag) if private else publish(content, tag)


# ── CLI ───────────────────────────────────────────────────────────────────────

def cmd_advertise(args) -> int:
    task = classify(args.board, args.repo, args.title or "", args.body or "",
                    explicit_tags=args.tags or "", explicit_class=args.cls or "")
    node = _self()
    payload = {
        "type": "fleet-task", "id": args.task, "board": args.board,
        "repo": args.repo, "title": args.title or args.task,
        "body": (args.body or "")[:8000],
        "resource_class": task["resource_class"], "requires": task["requires"],
        "exclusions": task["exclusions"], "tags": task["tags"],
        "actor": node, "created_ts": time.time(),
    }
    ok = publish(payload, "fleet-task")
    print(f"advertise {args.task} class={task['resource_class']} "
          f"requires={task['requires']} exclusions={task['exclusions']} pushed={ok}")
    return 0 if ok else 1


def _trim_claim_entries(entries: list) -> None:
    """Cap a task's claim history in place, newest-first, keeping `started`.

    `started` entries are the no-preempt lease marker (`resolve_claims`,
    `_started`) — evicting one could let a second node re-route a card that is
    already running. Trimming happens in place so the value stays a plain list
    (JSON-serializable) and any existing reference observes the bound.
    """
    cap = _MAX_CLAIM_ENTRIES_PER_TASK
    if len(entries) <= cap:
        return
    pinned = [e for e in entries if isinstance(e, dict) and e.get("started")]
    rest = [e for e in entries if not (isinstance(e, dict) and e.get("started"))]
    keep = max(0, cap - len(pinned))
    entries[:] = pinned + (rest[-keep:] if keep else [])


def _ingest_into(state: dict) -> None:
    tasks = state.setdefault("tasks", {})
    claims = state.setdefault("claims", {})
    def _all(tag: str) -> list[dict]:
        return fetch(tag) + fetch_private(tag)
    for t in _all("fleet-task"):
        tid = t.get("id")
        if not tid:
            continue
        cur = tasks.get(tid)
        if cur is None or float(t.get("_ts", 0)) >= float(cur.get("_ts", 0)):
            t.pop("_ts", None)
            tasks[tid] = t
    for c in _all("fleet-claim"):
        tid = c.get("id") or c.get("task")
        if not tid:
            continue
        node = c.get("actor")
        ts = c.get("claim_ts", c.get("_ts"))
        # dedupe: one entry per (node, ts) — kills the claim storm
        entries = claims.setdefault(tid, [])
        if not any(e.get("node") == node and e.get("ts") == ts for e in entries):
            entries.append({"node": node, "ts": ts})
            _trim_claim_entries(entries)
    for d in _all("fleet-done"):
        tid = d.get("id")
        if tid and tid in tasks:
            tasks[tid]["done"] = True
    # fleet-running: liveness heartbeat from whichever node actually started a
    # task. Lets a holding node tell "slow to start" from "never started" and
    # time out a dead peer's hold (D-128 follow-up: AV-FIX-1 offload freeze).
    for r in _all("fleet-running"):
        tid = r.get("id") or r.get("task")
        if not tid:
            continue
        ts = float(r.get("ts") or r.get("_ts") or 0)
        runs = state.setdefault("running", {})
        prev = runs.get(tid)
        if prev is None or ts >= float(prev.get("ts", 0)):
            runs[tid] = {"node": r.get("actor"), "ts": ts}


def cmd_ingest(args) -> int:
    state = _read_json(STATE, {"tasks": {}, "claims": {}})
    _ingest_into(state)
    _write_json(STATE, state)
    print(f"ingested: tasks={len(state.get('tasks', {}))} "
          f"claims={len(state.get('claims', {}))}")
    return 0


def cmd_sweep(args) -> int:
    state = _read_json(STATE, {"tasks": {}, "claims": {}})
    _ingest_into(state)
    health = _read_json(BOT / "fleet_health.json", {})
    now = time.time()
    # Staleness guard (§14.21): never route/defer to a peer whose health is old.
    peers = load_peers(now)
    me = _self()
    my_fit = _fit()
    winners = resolve_claims(state.get("claims", {}))
    claimed = []
    for tid, task in state.get("tasks", {}).items():
        if task.get("done"):
            continue
        if tid in winners:
            continue
        decision, reason = route(task, health, peers, my_fit, now)
        task["decision"] = decision
        task["decision_reason"] = reason
        if decision == "claim":
            try:
                import fleet_ownership as fo  # type: ignore
                ok, why = fo.can_start(tid, me, lease_winner=winners.get(tid))
                if not ok:
                    task["decision_reason"] = f"owned: {why}"
                    continue
            except Exception:
                pass
            payload = {"type": "fleet-claim", "id": tid, "actor": me,
                       "claim_ts": now}
            if publish(payload, "fleet-claim"):
                state.setdefault("claims", {}).setdefault(tid, []).append(
                    {"node": me, "ts": now})
                claimed.append(tid)
    _write_json(STATE, state)
    print(f"sweep: tasks={len(state.get('tasks', {}))} "
          f"won_by_peer={len([t for t, n in winners.items() if n != me])} "
          f"claimed_now={claimed}")
    return 0


def cmd_status(args) -> int:
    state = _read_json(STATE, {"tasks": {}, "claims": {}})
    winners = resolve_claims(state.get("claims", {}))
    me = _self()
    print(f"fleet queue ({me}): tasks={len(state.get('tasks', {}))}")
    for tid, t in list(state.get("tasks", {}).items())[:30]:
        w = winners.get(tid, "-")
        print(f"  {tid:16} {t.get('resource_class','?'):6} "
              f"board={t.get('board','?')} winner={w} dec={t.get('decision','-')}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Fleet work queue")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("advertise")
    p.add_argument("--board", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--repo", default="")
    p.add_argument("--title", default="")
    p.add_argument("--body", default="")
    p.add_argument("--tags", default="")
    p.add_argument("--class", dest="cls", default="")
    p.set_defaults(func=cmd_advertise)

    p = sub.add_parser("ingest"); p.set_defaults(func=cmd_ingest)
    p = sub.add_parser("sweep"); p.set_defaults(func=cmd_sweep)
    p = sub.add_parser("status"); p.set_defaults(func=cmd_status)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
