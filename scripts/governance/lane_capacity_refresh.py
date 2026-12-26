#!/usr/bin/env python3
"""lane_capacity_refresh — write a LIVE capacity overlay from the router /quota.

The static `lane_capacity.json` seed drifts (observed 2026-10-07: ollama_cloud
seed `remaining=0` while the router's /quota reports 138M; `_2` seed 0 vs live
500M), which mis-prices the depletion term. This reads the router's own /quota
snapshot and writes `~/.hermes/bot/lane_capacity_live.json`; the router
(`flat_router._lane_capacity`) overlays it, freshest-first, onto the seed.

Only pool lanes it can measure are refreshed: seed `capacity_unit == "tokens"`
(ollama). Energy/quota/flat lanes keep their own mechanisms (neuralwatt balance
bridge, z.ai live windows, opencode_go no-pool) and are left untouched.

Zero-LLM. Exit 0 on success (even when nothing changed); exit 1 only when the
overlay could not be written.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

BOT = Path(os.path.expanduser("~/.hermes/bot"))
OUT = Path(os.environ.get("LANE_CAPACITY_LIVE", str(BOT / "lane_capacity_live.json")))
QUOTA_URL = os.environ.get("ROUTER_QUOTA_URL", "http://127.0.0.1:9099/quota")
QUOTA_TIMEOUT_S = float(os.environ.get("ROUTER_QUOTA_TIMEOUT_S", "25"))
QUOTA_RETRIES = int(os.environ.get("ROUTER_QUOTA_RETRIES", "2"))
PROBE_PATH = Path(os.environ.get("PROVIDER_PROBE_STATE", str(BOT / "provider_probe.json")))
# capacity_unit values whose live pool is the vendor token window
REFRESH_UNITS = {"tokens"}


def probe_dead(probe: dict | None, name: str) -> bool:
    """True when the live probe latched the lane dead (a definitive 402/403, or
    FAIL_TH consecutive real-generation failures).

    `/quota` ollama capacity is per-SUBSCRIPTION, so it can advertise headroom a
    per-key lane does not have (observed 2026-10-08: ollama_cloud_2 /quota said
    500M available while the key returned HTTP 402). The probe is the truth; if
    it says the lane is gen_dead, do not advertise capacity for it.
    """
    entry = (probe or {}).get(name)
    return bool(isinstance(entry, dict) and entry.get("gen_dead"))


def synth_live(static_lanes: dict, quota: dict, probe: dict | None = None,
               now: float | None = None) -> dict:
    """{lane: live_capacity} for token-pool lanes the /quota snapshot covers.

    A lane the probe marks gen_dead is clamped to remaining=0 so the overlay
    never advertises capacity the key cannot actually spend.
    """
    now = time.time() if now is None else now
    out: dict = {}
    for name, cap in (static_lanes or {}).items():
        if not isinstance(cap, dict) or cap.get("capacity_unit") not in REFRESH_UNITS:
            continue
        q = quota.get(name)
        if not isinstance(q, dict):
            continue
        total = q.get("total")
        remaining = q.get("remaining")
        try:
            total = float(total)
            remaining = float(remaining)
        except (TypeError, ValueError):
            continue
        if not (total > 0) or remaining < 0:
            continue
        remaining = min(total, remaining)
        dead = probe_dead(probe, name)
        if dead:
            remaining = 0.0
        entry = {
            "kind": "subscription",
            "window": cap.get("window"),
            "capacity_unit": cap.get("capacity_unit"),
            "included": total,
            "used": total - remaining,
            "remaining": remaining,
            "burn_rate": None,
            "source": "router_quota",
            "measured_at": now,
        }
        if dead:
            entry["_probe_dead"] = True
        out[name] = entry
    return out


def main() -> int:
    static_path = BOT / "lane_capacity.json"
    if not static_path.is_file():
        static_path = Path(__file__).resolve().parents[2] / "state" / "fleet" / "lane_capacity.json"
    try:
        static = json.loads(static_path.read_text())
    except Exception as exc:  # noqa: BLE001
        print(f"lane_capacity_refresh: cannot read {static_path}: {exc}", file=sys.stderr)
        return 1
    quota = None
    last_exc = None
    for attempt in range(max(1, QUOTA_RETRIES)):
        try:
            quota = json.loads(urllib.request.urlopen(
                QUOTA_URL, timeout=QUOTA_TIMEOUT_S).read())
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt + 1 < QUOTA_RETRIES:
                time.sleep(1.0)
    if quota is None:
        print(f"lane_capacity_refresh: cannot read {QUOTA_URL} after "
              f"{QUOTA_RETRIES} tries: {last_exc}", file=sys.stderr)
        return 1
    probe: dict = {}
    try:
        probe = json.loads(PROBE_PATH.read_text())
    except Exception:
        probe = {}  # probe state absent -> trust /quota as before
    lanes = synth_live(static.get("lanes") or {}, quota, probe)
    payload = {"_source": "router_quota", "collected_at": time.time(), "lanes": lanes}
    try:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(payload, indent=2))
    except Exception as exc:  # noqa: BLE001
        print(f"lane_capacity_refresh: cannot write {OUT}: {exc}", file=sys.stderr)
        return 1
    print("lane_capacity_refresh: refreshed " + (", ".join(
        f"{k}={int(v['remaining'])}/{int(v['included'])}"
        + ("(probe-dead)" if v.get("_probe_dead") else "")
        for k, v in sorted(lanes.items()))
        or "no measurable token-pool lanes"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
