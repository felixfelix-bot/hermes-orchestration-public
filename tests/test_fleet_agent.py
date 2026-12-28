#!/usr/bin/env python3
"""Contract tests for ``scripts/fleet/fleet_agent.py`` (P2).

The agent turns the collector's ``fleet_health.json`` into two ADDRESSABLE
REPLACEABLE (NIP-33) events on the node's OWN relay:

  * ``kind 30078, d=fleet/status/<node>``    — the dashboard's telemetry card
  * ``kind 30078, d=fleet/heartbeat/<node>`` — liveness, so a STALE node shows
    as stale (age_s) instead of silently disappearing

These tests pin the event contract (fixture health in -> exact event JSON out)
and the publish argv. No relay, no network, no mesh.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import fleet_agent as fa  # noqa: E402

HEALTH = {
    "node": "node-e",
    "role": "worker",
    "ts": 1_000_000,
    "iso": "2026-10-13T00:00:00+00:00",
    "load1": 0.19,
    "load1_per_cpu": 0.05,
    "nproc": 4,
    "mem_total_mb": 16000,
    "mem_available_mb": 5172,
    "swap_used_mb": 2048,
    "swap_thrash": {"thrashing": False, "level": "ok", "in_mb_s": 0.0,
                    "out_mb_s": 0.0, "window_s": 120.0, "rate_valid": True},
    "disk_free_gb": 42.5,
    "hermes_workers": 1,
    "fleet_cap": 3,
    "headroom_score": 0.81,
    "headroom_pred_60s": 0.79,
    "spend_1h": 1.23,
    "tokens_1h": 456789,
    "calls_1h": 42,
    "cost_per_unit": 0.041,
    "waste_ratio": 1.1,
    "storage_ok": True,
    "bandwidth": {"metered": True, "scope": "metered",
                  "metered_interfaces": ["enp0s31f6"],
                  "rx_mb_s": 1.2, "tx_mb_s": 0.4, "window_s": 120.0,
                  "gb_used": 100.0, "budget_gb": 350.0, "pct_of_budget": 28.57,
                  "budget_state": "ok", "cycle_resets_at": "2026-11-01T00:00:00",
                  "draining_service": {"name": "operator@example.com", "gb": 40.0}},
}


_FAKE_EVENT = json.dumps({
    "id": "a" * 64, "pubkey": "b" * 64, "created_at": 1, "kind": 30078,
    "tags": [], "content": "{}", "sig": "c" * 128})


class FakeRun:
    """Emits a REAL signed-event blob so the ok-verdict can be exercised.

    A bare "success" word is no longer sufficient (nak never prints one), so the
    fake must produce the shape nak actually produces.
    """
    def __init__(self, rc=0, out=_FAKE_EVENT + "\n"):
        self.calls = []
        self._rc = rc
        self._out = out

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))

        class R:
            returncode = self._rc
            stdout = self._out
            stderr = ""

        return R()


# --------------------------------------------------------------------------- #
# event identity
# --------------------------------------------------------------------------- #
def test_d_tags_are_addressable_and_per_node():
    assert fa.status_d("node-e") == "fleet/status/node-e"
    assert fa.heartbeat_d("node-e") == "fleet/heartbeat/node-e"
    assert fa.status_d("node-e") != fa.status_d("node-f")


# --------------------------------------------------------------------------- #
# status event contract
# --------------------------------------------------------------------------- #
def test_status_content_carries_the_telemetry_contract():
    c = fa.status_content(HEALTH, "node-e", now=1_000_030)
    assert c["node"] == "node-e"
    # resource
    assert c["load1_per_cpu"] == 0.05
    assert c["mem_available_mb"] == 5172
    assert c["disk_free_gb"] == 42.5
    # swap: the RATE verdict rides along (P2 spec amendment)
    assert c["swap"]["thrashing"] is False
    assert c["swap"]["used_mb"] == 2048
    # workers active/cap
    assert c["workers"] == 1 and c["fleet_cap"] == 3
    # spend block
    assert c["spend_1h"] == 1.23
    assert c["tokens_1h"] == 456789
    assert c["calls_1h"] == 42
    assert c["cost_per_unit"] == 0.041
    # specs
    assert c["specs"]["cpu"] == 4
    assert c["specs"]["mem_total_mb"] == 16000
    # metered drain
    assert c["bandwidth"]["metered"] is True
    assert c["bandwidth"]["gb_used"] == 100.0


def test_status_content_flags_a_stale_collector():
    c = fa.status_content(HEALTH, "node-e", now=1_000_600)
    assert c["status_age_s"] == 600
    assert c["stale"] is True
    fresh = fa.status_content(HEALTH, "node-e", now=1_000_010)
    assert fresh["stale"] is False


def test_status_content_tolerates_an_empty_health():
    c = fa.status_content({}, "node-f", now=5)
    assert c["node"] == "node-f"
    assert c["swap"]["thrashing"] is False
    assert c["bandwidth"]["metered"] is False


# --------------------------------------------------------------------------- #
# heartbeat event contract
# --------------------------------------------------------------------------- #
def test_heartbeat_is_small_and_carries_staleness():
    hb = fa.heartbeat_content(HEALTH, "node-e", now=1_000_600, pid=123, uptime_s=900)
    assert set(hb) == {"node", "ts", "status_age_s", "stale", "pid", "uptime_s"}
    assert hb["node"] == "node-e"
    assert hb["status_age_s"] == 600
    assert hb["stale"] is True


def test_heartbeat_with_no_collector_is_stale_not_absent():
    hb = fa.heartbeat_content({}, "node-f", now=10, pid=1, uptime_s=2)
    assert hb["stale"] is True
    assert hb["status_age_s"] is None


# --------------------------------------------------------------------------- #
# relay addressing
# --------------------------------------------------------------------------- #
def test_relay_url_prefers_the_mesh_npub_name():
    assert fa.relay_url(npub="npub1abc", port=80) == "ws://npub1abc.fips:80"
    assert fa.relay_url(npub="npub1abc", port=8080) == "ws://npub1abc.fips:8080"


def test_relay_url_brackets_a_raw_ipv6_mesh_address():
    assert fa.relay_url(addr="fd00:db8::1", port=80) == \
        "ws://[fd00:db8::1]:80"


# --------------------------------------------------------------------------- #
# publish argv
# --------------------------------------------------------------------------- #
def test_publish_builds_an_addressable_kind_30078_nak_command():
    run = FakeRun()
    res = fa.publish("fleet/status/node-e", {"node": "node-e"}, nak="/usr/bin/nak",
                     nsec="nsec1secret", relay="ws://npub1abc.fips:80", runner=run)
    assert res["ok"] is True
    cmd, kw = run.calls[0]
    assert cmd[0] == "/usr/bin/nak" and cmd[1] == "event"
    assert "-k" in cmd and cmd[cmd.index("-k") + 1] == "30078"
    assert "-d" in cmd and cmd[cmd.index("-d") + 1] == "fleet/status/node-e"
    c = json.loads(cmd[cmd.index("-c") + 1])
    assert c == {"node": "node-e"}
    # SECURITY: the key must NEVER appear in argv (/proc/<pid>/cmdline) — it is
    # passed to nak through the child ENV instead.
    assert "--sec" not in cmd
    assert not any("nsec1secret" in a for a in cmd)
    assert kw["env"]["NOSTR_SECRET_KEY"] == "nsec1secret"
    assert cmd[-1] == "ws://npub1abc.fips:80"
    # an empty PIPE silently no-ops (rc=0, no output, nothing stored); only a
    # real /dev/null stdin publishes — see test_fleet_agent_executed_fixes.py
    assert kw.get("stdin") is subprocess.DEVNULL


def test_publish_reports_failure_without_raising():
    run = FakeRun(rc=1, out="connection refused\n")
    res = fa.publish("fleet/status/x", {}, nak="nak", nsec="n", relay="ws://x",
                     runner=run)
    assert res["ok"] is False
    assert res["rc"] == 1


# --------------------------------------------------------------------------- #
# orchestration (one tick)
# --------------------------------------------------------------------------- #
def test_run_tick_publishes_status_and_heartbeat(tmp_path):
    run = FakeRun()
    out = fa.run_tick(HEALTH, node="node-e", nak="nak", nsec="n",
                      relay="ws://npub1abc.fips:80", now=1_000_030,
                      pid=7, uptime_s=11, runner=run)
    assert out["status"]["ok"] and out["heartbeat"]["ok"]
    published = [c[0][c[0].index("-d") + 1] for c in run.calls]
    assert "fleet/status/node-e" in published
    assert "fleet/heartbeat/node-e" in published


def test_run_tick_still_publishes_a_heartbeat_without_a_collector():
    run = FakeRun()
    out = fa.run_tick({}, node="node-f", nak="nak", nsec="n",
                      relay="ws://npub1abc.fips:80", now=1, pid=1, uptime_s=1,
                      runner=run)
    assert out["heartbeat"]["ok"] is True
    assert out["status"] is None            # nothing to publish
    d_tags = [c[0][c[0].index("-d") + 1] for c in run.calls]
    assert d_tags == ["fleet/heartbeat/node-f"]


def test_load_health_reads_and_reports_age(tmp_path):
    p = tmp_path / "fleet_health.json"
    p.write_text(json.dumps(HEALTH))
    h, age = fa.load_health(p, now=1_000_600)
    assert h["node"] == "node-e"
    assert age == 600
    missing, age2 = fa.load_health(tmp_path / "nope.json", now=5)
    assert missing == {} and age2 is None


def test_repeated_ticks_publish_the_SAME_replaceable_coordinate():
    """MEDIUM (PR #811 review round 2): the events are ADDRESSABLE (kind 30078
    with a `d` tag), so a second run must reuse the identical coordinate rather
    than create a new/duplicate address. Proven here by running two ticks and
    comparing the (kind, d) pairs — plus asserting the kind really is the
    replaceable 30078, since a plain kind would accumulate duplicates instead of
    superseding."""
    run1, run2 = FakeRun(), FakeRun()
    fa.run_tick(HEALTH, node="node-e", nak="nak", nsec="n", relay="ws://x",
                now=1000, pid=1, uptime_s=5, runner=run1)
    fa.run_tick(HEALTH, node="node-e", nak="nak", nsec="n", relay="ws://x",
                now=1060, pid=1, uptime_s=65, runner=run2)

    def coords(run):
        out = []
        for cmd, _kw in run.calls:
            kind = cmd[cmd.index("-k") + 1]
            d = cmd[cmd.index("-d") + 1]
            out.append((kind, d))
        return sorted(out)

    c1, c2 = coords(run1), coords(run2)
    assert c1 == c2, f"coordinate changed between runs: {c1} vs {c2}"
    assert {k for k, _ in c1} == {"30078"}, "not a replaceable kind — would duplicate"
    assert {d for _, d in c1} == {"fleet/status/node-e", "fleet/heartbeat/node-e"}
