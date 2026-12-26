#!/usr/bin/env python3
"""placement_policy.py — max-headroom batch-work placement (config-as-code).

The fleet has two placement systems:

* the **local** gateway dispatcher (`hermes-agent/gateway/kanban_watchers.py`),
  which spawns workers on the machine running the gateway; and
* the **cross-node** fleet queue (`fleet_queue.py` + `fleet_scheduler.py`),
  which routes on `headroom_score`.

They were disjoint, so the gateway host could clobber itself with batch work
while an idle peer sat unused (2026-10-12: six PCB autorouting workers on the
2-core `node-a`, which then fell off the FIPS mesh, while 8-core `node-f` idled).

This module is the shared policy both systems consult:

* `load_policy()`            — read `state/fleet/placement_policy.json`
* `is_gateway_host()`        — is a node a gateway host (batch-excluded)?
* `batch_eligible()`         — may this node receive a given batch scope?
* `KalmanHeadroom`           — scalar 2-state (level, velocity) Kalman filter
* `predicted_headroom()`     — project a headroom history `horizon_s` ahead
* `node_expected_headroom()` — predicted headroom for a node health dict
* `select_node()`            — argmax predicted headroom, gateway hosts excluded

Pure stdlib (no numpy): the fleet nodes and the orchestrator host do not have
numpy, so `scripts/engine/multi_resource_kalman.py` cannot be reused here.

CLI (ops/debug):
  placement_policy.py show
  placement_policy.py select --health ~/.hermes/bot/fleet_health.json
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"

DEFAULT_HORIZON_S = 60
DEFAULT_MARGINS = {"heavy": 0.15, "medium": 0.08, "light": 0.08}
DEFAULT_KALMAN = {"process_noise": 0.002, "measurement_noise": 0.01,
                  "min_samples": 3}
HEADROOM_FLOOR = 0.05
PEER_STALE_AFTER_S = 300
FALLBACK_S = 1800

_DEFAULT = {
    "version": 1,
    "strategy": "kalman_max_headroom",
    "gateway_hosts": [],
    "infra_hosts": [],
    "gateway_host_batch_eligible": False,
    "scopes": ["kanban_worker", "ansible_deploy", "build"],
    "horizon_s": DEFAULT_HORIZON_S,
    "margins": dict(DEFAULT_MARGINS),
    "headroom_floor": HEADROOM_FLOOR,
    "peer_stale_after_s": PEER_STALE_AFTER_S,
    "fallback_s": FALLBACK_S,
    "require_materializable_repo": True,
    "kalman": dict(DEFAULT_KALMAN),
}


def policy_path() -> Path:
    """Resolve the policy file at call time.

    Precedence: ``HERMES_PLACEMENT_POLICY`` env > ``$HERMES_HOME/bot`` >
    ``~/.hermes/bot``. The fallback matters because the gateway repoints
    ``HERMES_HOME`` at a profile dir at runtime, where the rendered policy is
    absent — the fleet ops dir is always ``~/.hermes/bot``.
    """
    env = os.environ.get("HERMES_PLACEMENT_POLICY")
    if env:
        return Path(env)
    cand = BOT / "placement_policy.json"
    if cand.exists():
        return cand
    home_cand = Path.home() / ".hermes" / "bot" / "placement_policy.json"
    return home_cand if home_cand.exists() else cand


def load_policy(path: str | os.PathLike | None = None) -> dict:
    """Load the policy, merged over safe defaults.

    A missing or unreadable file yields the defaults (no gateway hosts, batch
    placement permissive) so older nodes keep working unchanged.
    """
    p = Path(path) if path is not None else policy_path()
    raw: dict = {}
    try:
        data = json.loads(Path(p).read_text())
        if isinstance(data, dict):
            raw = data
    except Exception:
        raw = {}
    pol = dict(_DEFAULT)
    for k, v in raw.items():
        if k.startswith("_"):
            continue
        pol[k] = v
    # Deep-merge the two nested maps so a partial file cannot drop a key.
    margins = dict(DEFAULT_MARGINS)
    margins.update(raw.get("margins") or {})
    pol["margins"] = margins
    kalman = dict(DEFAULT_KALMAN)
    kalman.update(raw.get("kalman") or {})
    pol["kalman"] = kalman
    pol["gateway_hosts"] = list(pol.get("gateway_hosts") or [])
    pol["infra_hosts"] = list(pol.get("infra_hosts") or [])
    pol["scopes"] = list(pol.get("scopes") or [])
    return pol


def _host_names(policy: dict, key: str) -> set[str]:
    return {str(n) for n in (policy.get(key) or [])}


def is_infra_host(node: str | None, policy: dict) -> bool:
    """Is `node` shared infrastructure (FIPS proxy leader, etc.)?

    Such a node holds the fleet's single LLM proxy / credential; batch work on it
    can starve inference for every other node, so it is batch-excluded.
    """
    if not node:
        return False
    return str(node) in _host_names(policy, "infra_hosts")


def is_gateway_host(node: str | None, policy: dict) -> bool:
    """Is `node` excluded from batch placement (gateway OR shared infra)?

    Kept as the single exclusion predicate all call sites already use; it now
    covers `infra_hosts` (proxy leader) as well as `gateway_hosts` (the Signal
    gateway host).
    """
    if not node:
        return False
    name = str(node)
    return name in (_host_names(policy, "gateway_hosts")
                    | _host_names(policy, "infra_hosts"))


def batch_eligible(node: str | None, policy: dict,
                   scope: str = "kanban_worker") -> bool:
    """May `node` receive batch work of `scope`?

    False when the scope is not governed by this policy, when the node is a
    gateway host (unless explicitly opted back in via
    `gateway_host_batch_eligible`), or when `node` is empty.
    """
    if not node:
        return False
    if scope not in set(policy.get("scopes") or []):
        return False
    if is_gateway_host(node, policy) and \
            not bool(policy.get("gateway_host_batch_eligible", False)):
        return False
    return True


# ── policy accessors (single source of truth; code constants are the floor) ──

def margins(policy: dict) -> dict:
    m = dict(DEFAULT_MARGINS)
    m.update(policy.get("margins") or {})
    return m


def headroom_floor(policy: dict) -> float:
    try:
        return float(policy.get("headroom_floor", HEADROOM_FLOOR))
    except (TypeError, ValueError):
        return HEADROOM_FLOOR


def fallback_s(policy: dict) -> float:
    try:
        return float(policy.get("fallback_s", FALLBACK_S))
    except (TypeError, ValueError):
        return float(FALLBACK_S)


def is_fresh(health: dict, policy: dict, now: float | None = None) -> bool:
    """False when a health sample is older than the policy's staleness window.

    A sample with no usable ``ts`` is treated as fresh (back-compat): routing on
    a missing timestamp is safer than silently holding all work.
    """
    ts = health.get("ts")
    if ts is None:
        return True
    try:
        stale = float(policy.get("peer_stale_after_s", PEER_STALE_AFTER_S))
        now = time.time() if now is None else now
        return (now - float(ts)) <= stale
    except (TypeError, ValueError):
        return True


class KalmanHeadroom:
    """Scalar 2-state Kalman filter for a node's headroom trajectory.

    State ``x = [level, velocity]``; transition ``F = [[1, dt], [0, 1]]``;
    observation of the level ``H = [1, 0]``. Pure Python (2x2 algebra inlined)
    so it runs on nodes without numpy.
    """

    def __init__(self, process_noise: float = 0.002,
                 measurement_noise: float = 0.01):
        self.q = max(0.0, float(process_noise))
        self.r = max(1e-9, float(measurement_noise))
        self.x: list[float] | None = None       # [level, velocity]
        self.p: list[list[float]] | None = None  # 2x2 covariance
        self.n = 0
        self.last_ts: float | None = None

    def _predict(self, dt: float) -> None:
        dt = dt if dt > 0 else 1.0
        x0, x1 = self.x  # type: ignore[misc]
        p = self.p  # type: ignore[assignment]
        # x = F x
        self.x = [x0 + x1 * dt, x1]
        # P = F P F^T + Q
        p00 = p[0][0] + dt * (p[0][1] + p[1][0]) + dt * dt * p[1][1]
        p01 = p[0][1] + dt * p[1][1]
        p10 = p[1][0] + dt * p[1][1]
        p11 = p[1][1]
        # process noise: a little on the level, a little more on the velocity
        p00 += self.q * dt
        p11 += self.q * dt
        self.p = [[p00, p01], [p10, p11]]

    def update(self, z: float, ts: float | None = None) -> None:
        z = float(z)
        ts = float(ts if ts is not None else time.time())
        if self.x is None:
            self.x = [z, 0.0]
            self.p = [[self.r, 0.0], [0.0, self.r]]
            self.last_ts = ts
            self.n = 1
            return
        dt = ts - (self.last_ts or ts)
        self._predict(dt)
        # innovation
        y = z - self.x[0]
        s = self.p[0][0] + self.r
        k0 = self.p[0][0] / s
        k1 = self.p[1][0] / s
        self.x[0] += k0 * y
        self.x[1] += k1 * y
        # P = (I - K H) P
        p = self.p
        p00 = (1.0 - k0) * p[0][0]
        p01 = (1.0 - k0) * p[0][1]
        p10 = p[1][0] - k1 * p[0][0]
        p11 = p[1][1] - k1 * p[0][1]
        avg = (p01 + p10) / 2.0
        self.p = [[p00, avg], [avg, p11]]
        self.last_ts = ts
        self.n += 1

    def predict_level(self, horizon_s: float = DEFAULT_HORIZON_S
                      ) -> tuple[float, float] | None:
        """Return (level, variance) projected `horizon_s` ahead, clamped 0..1.
        None when the filter has not been initialized."""
        if self.x is None:
            return None
        dt = max(0.0, float(horizon_s))
        p = self.p  # type: ignore[assignment]
        level = self.x[0] + self.x[1] * dt
        var = p[0][0] + dt * (p[0][1] + p[1][0]) + dt * dt * p[1][1]
        return max(0.0, min(1.0, level)), max(0.0, var)

    @property
    def velocity(self) -> float:
        return 0.0 if self.x is None else self.x[1]


def _coerce_sample(sample) -> tuple[float | None, float | None]:
    """Return (ts, headroom) from various history encodings."""
    if isinstance(sample, dict):
        val = sample.get("headroom", sample.get("headroom_score"))
        return (sample.get("ts"), val)
    if isinstance(sample, (list, tuple)) and len(sample) == 2:
        a, b = sample
        # accept [ts, value] or [value, ts] — ts is the larger/epoch-looking one
        if isinstance(a, (int, float)) and a > 1e6:
            return float(a), b
        if isinstance(b, (int, float)) and b > 1e6:
            return float(b), a
        return float(a), b
    if isinstance(sample, (int, float)):
        return None, float(sample)
    return None, None


def predicted_headroom(history, policy: dict | None = None,
                       horizon_s: float | None = None) -> float | None:
    """Fold a headroom history and predict ahead. None when under-sampled.

    `history` is a list of `{ts, headroom}` dicts, `[ts, headroom]` pairs, or
    bare floats. Fewer than `policy.kalman.min_samples` usable samples -> None.
    """
    pol = policy or load_policy()
    kal = pol.get("kalman") or {}
    filt = KalmanHeadroom(kal.get("process_noise", DEFAULT_KALMAN["process_noise"]),
                          kal.get("measurement_noise", DEFAULT_KALMAN["measurement_noise"]))
    n = 0
    for sample in history or []:
        ts, val = _coerce_sample(sample)
        if val is None:
            continue
        try:
            filt.update(float(val), ts)
        except (TypeError, ValueError):
            continue
        n += 1
    if n < int(kal.get("min_samples", DEFAULT_KALMAN["min_samples"])):
        return None
    out = filt.predict_level(horizon_s if horizon_s is not None
                             else pol.get("horizon_s", DEFAULT_HORIZON_S))
    return None if out is None else round(out[0], 4)


def node_expected_headroom(health: dict, policy: dict | None = None,
                           horizon_s: float | None = None) -> float:
    """Expected headroom for a node, Kalman-predicted when a trajectory exists.

    Precedence: a folded `headroom_hist` prediction > a precomputed
    `headroom_pred_60s` > the current `headroom_score`.
    """
    pol = policy or load_policy()
    hist = health.get("headroom_hist") or health.get("headroom_history")
    if hist:
        pred = predicted_headroom(hist, pol, horizon_s)
        if pred is not None:
            return pred
    if health.get("headroom_pred_60s") is not None:
        try:
            return float(health["headroom_pred_60s"])
        except (TypeError, ValueError):
            pass
    try:
        return float(health.get("headroom_score") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def select_node(candidates, policy: dict | None = None,
                horizon_s: float | None = None, floor: float | None = None,
                scope: str = "kanban_worker", now: float | None = None) -> str | None:
    """Pick the fitting node with the highest *predicted* headroom.

    `candidates` is an iterable of node health dicts (each with a `node` key),
    already filtered for fit/affinity by the caller. Gateway hosts are excluded
    unless `gateway_host_batch_eligible`, and samples older than the policy's
    `peer_stale_after_s` are ignored (staleness guard). Returns None when no
    eligible, fresh candidate clears `headroom_floor` (caller should hold, not
    spawn locally on a gateway host).
    """
    pol = policy or load_policy()
    if floor is None:
        floor = headroom_floor(pol)
    now = time.time() if now is None else now
    best: float | None = None
    best_name: str | None = None
    for h in candidates or []:
        name = h.get("node")
        if not batch_eligible(name, pol, scope):
            continue
        if not is_fresh(h, pol, now):
            continue
        exp = node_expected_headroom(h, pol, horizon_s)
        if best is None or exp > best:
            best, best_name = exp, name
    if best_name is None or best is None or best < floor:
        return None
    return best_name


def rank_candidates(candidates, policy: dict | None = None,
                    horizon_s: float | None = None,
                    scope: str = "kanban_worker", now: float | None = None
                    ) -> list[tuple[str, float]]:
    """Eligible, fresh candidates as (node, expected_headroom) best-first."""
    pol = policy or load_policy()
    now = time.time() if now is None else now
    out = []
    for h in candidates or []:
        name = h.get("node")
        if not batch_eligible(name, pol, scope) or not is_fresh(h, pol, now):
            continue
        out.append((name, node_expected_headroom(h, pol, horizon_s)))
    out.sort(key=lambda kv: kv[1], reverse=True)
    return out


def _read_json(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return default


def _load_candidates(health_path, peers_dir) -> list[dict]:
    """Local health + peer health, deduped by node preferring ``*.health.json``.

    Raw ``peers/<node>.json`` heartbeats carry no ``headroom_score``; ownership
    and event files are skipped.
    """
    best: dict[str, dict] = {}
    me = _read_json(health_path, {})
    if isinstance(me, dict) and me.get("node"):
        best[me["node"]] = me
    pd = Path(peers_dir)
    if pd.is_dir():
        for f in sorted(pd.glob("*.json")):
            if f.name.endswith((".ownership.json",)) or f.name.startswith("events-"):
                continue
            h = _read_json(f, None)
            if not isinstance(h, dict) or not h.get("node"):
                continue
            cur = best.get(h["node"])
            # prefer the richer *.health.json over a raw heartbeat
            h_rich = f.name.endswith(".health.json")
            if cur is None or h_rich:
                best[h["node"]] = h
    return list(best.values())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Max-headroom placement policy")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="print the loaded policy")

    psel = sub.add_parser("select", help="select the best node for a scope")
    psel.add_argument("--health", default=str(BOT / "fleet_health.json"))
    psel.add_argument("--peers", default=str(BOT / "peers"))
    psel.add_argument("--scope", default="kanban_worker")

    args = ap.parse_args(argv)

    if args.cmd == "show":
        print(json.dumps(load_policy(), indent=1))
        return 0

    cands = _load_candidates(args.health, args.peers)
    for name, exp in rank_candidates(cands, scope=args.scope):
        print(f"{name:16} expected_headroom={exp:.3f}")
    print(f"selected={select_node(cands, scope=args.scope)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
