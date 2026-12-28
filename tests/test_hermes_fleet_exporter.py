"""Fleet health exporter contracts + fixture experiment.

Exercises the real script against a temp bot dir (local health, a peer health
file, interventions ledger, bleed state, coordinator status, stale digest) and
asserts valid Prometheus exposition, metric values, freshness, and fail-soft
behaviour for missing sources.
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/hermes_fleet_exporter.py"

spec = importlib.util.spec_from_file_location("hermes_fleet_exporter", SCRIPT)
exp = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(exp)

METRIC_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})?\s+\S+$")


def _parse(text: str) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    out: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        assert METRIC_RE.match(line), line
        head, val = line.rsplit(" ", 1)
        if "{" in head:
            name, rest = head.split("{", 1)
            pairs = re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"])*)"', rest)
            labels = tuple(sorted((k, v.replace('\\"', '"').replace("\\\\", "\\")) for k, v in pairs))
        else:
            name, labels = head, ()
        out[(name, labels)] = float(val)
    return out


def _write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj) if not isinstance(obj, str) else obj)


def _fixture_bot(tmp_path: Path, *, now: float | None = None) -> Path:
    now = now or time.time()
    bot = tmp_path / "bot"
    bot.mkdir()
    _write(bot / "fleet.json", {"node": "node-a"})
    _write(
        bot / "fleet_health.json",
        {
            "node": "node-a",
            "role": "manager",
            "ts": int(now - 10),
            "hermes_workers": 0,
            "fleet_cap": 2,
            "units_1h": 3,
            "spend_1h": 1.02,
            "cost_per_unit": 0.34,
            "waste_ratio": 1.36,
            "swap_used_mb": 3400,
            "swap_thrash": {"thrashing": True, "in_mb_s": 2.5, "out_mb_s": 1.0},
            "load1_per_cpu": 0.4,
            "mem_available_mb": 3600,
            "disk_free_gb": 40.0,
            "headroom_score": 0.3,
            "storage_ok": True,
            "components": {
                "gateway": {"status": "ok"},
                "workers": {"status": "degraded"},
            },
        },
    )
    _write(
        bot / "peers" / "node-f.health.json",
        {
            "node": "node-f",
            "role": "worker",
            "ts": int(now - 20),
            "hermes_workers": 2,
            "fleet_cap": 4,
            "units_1h": 3,
            "spend_1h": 3.5,
            "cost_per_unit": 1.16,
            "waste_ratio": 1.77,
            "swap_used_mb": 3400,
            "load1_per_cpu": 0.5,
            "mem_available_mb": 3600,
            "disk_free_gb": 20.0,
            "battery_note": "not-a-metric",
        },
    )
    _write(
        bot / "peers" / "node-e.health.json",
        {
            "node": "node-e",
            "ts": int(now - 5000),  # stale
            "hermes_workers": 0,
            "fleet_cap": 2,
            "waste_ratio": 0.0,
        },
    )
    _write(bot / "peers" / "node-g.ownership.json", {"node": "node-g", "owner": "x"})
    _write(bot / "bleed_guard_state.json", {"frozen": True, "quarantined": True, "storm_cycles": [1, 2, 3, 4]})
    _write(
        bot / "coordinator_status.json",
        {
            "nodes": [{"node": "node-f"}, {"node": "node-e"}, {"name": "node-b"}],
            "leases": [
                {"id": "l1", "node": "node-f", "status": "active", "task_ids": ["a", "b"]},
                {"id": "l2", "node": "node-e", "status": "active", "task_ids": ["c"]},
                {"id": "l3", "node": "node-b", "status": "released", "task_ids": ["d"]},
            ],
        },
    )
    ledger = "\n".join(
        [
            json.dumps({"ts": int(now - 60), "node": "node-a", "action": "worktree-reap"}),
            json.dumps({"ts": int(now - 60), "node": "node-g", "action": "resync-session"}),
            json.dumps({"ts": int(now - 60), "node": "node-f", "action": "deadman-notify"}),
            json.dumps({"ts": int(now - 99999), "node": "node-a", "action": "worktree-reap"}),
        ]
    )
    (bot / "fleet_interventions.jsonl").write_text(ledger + "\n")
    _write(
        bot / "placement.json",
        {
            "version": 1,
            "anchor": {"active": "node-f", "keep_always_on": ["node-f", "node-a"]},
            "node_capabilities": {
                "node-a": ["cap:fleet-node"],
                "node-f": ["cap:fleet-node"],
                "node-e": ["cap:fleet-node"],
            },
            "singletons": {
                "shared-router": {"active": "node-f"},
                "egress-dns": {"active": "node-a"},
            },
        },
    )
    _write(bot / "router.json", {"active": "node-f"})
    _write(
        bot / "power.json",
        {
            "nodes": {
                "node-f": {"power_class": "anchor", "keep_always_on": True},
                "node-a": {"power_class": "keeper", "keep_always_on": True},
                "node-e": {"power_class": "worker", "keep_always_on": False},
            }
        },
    )
    _write(bot / "fleet_queue_state.json", {"tasks": {"a": {}, "b": {}}})
    # Make the queue state look old (stale) and the digest old too.
    old = (now - 5 * 3600)
    import os

    os.utime(bot / "fleet_queue_state.json", (old, old))
    digest = tmp_path / "logs" / "fleet-digest.md"
    digest.parent.mkdir()
    digest.write_text("# digest\n")
    os.utime(digest, (old, old))
    return bot


def test_exporter_emits_fleet_health_metrics(tmp_path):
    now = time.time()
    bot = _fixture_bot(tmp_path, now=now)
    snap = exp.collect_snapshot(bot, now=now)
    metrics = _parse(exp.render_text(snap))

    assert metrics[("hermes_fleet_exporter_up", ())] == 1
    assert metrics[("hermes_fleet_fresh_count", ())] == 2  # node-a + node-f fresh
    assert metrics[("hermes_fleet_pinned", ())] == 1
    assert metrics[("hermes_fleet_root", (("node", "node-f"),))] == 1
    assert metrics[("hermes_fleet_anchor", (("node", "node-f"),))] == 1
    assert metrics[("hermes_singleton_active", (("node", "node-f"), ("singleton", "shared-router")))] == 1
    assert metrics[("hermes_power_class_info", (("class", "anchor"), ("node", "node-f")))] == 1

    assert metrics[("hermes_metrics_fresh", (("node", "node-a"),))] == 1
    assert metrics[("hermes_metrics_fresh", (("node", "node-f"),))] == 1
    assert metrics[("hermes_metrics_fresh", (("node", "node-e"),))] == 0
    assert metrics[("hermes_workers", (("node", "node-a"),))] == 0
    assert metrics[("hermes_workers", (("node", "node-f"),))] == 2
    assert metrics[("hermes_fleet_cap", (("node", "node-f"),))] == 4
    assert metrics[("hermes_worker_utilization", (("node", "node-f"),))] == 0.5
    assert metrics[("hermes_units_1h", (("node", "node-a"),))] == 3
    assert metrics[("hermes_spend_1h", (("node", "node-a"),))] == 1.02
    assert metrics[("hermes_waste_ratio_high", (("node", "node-f"),))] == 1
    assert metrics[("hermes_waste_ratio_high", (("node", "node-a"),))] == 0
    assert metrics[("hermes_swap_thrash", (("node", "node-a"),))] == 1
    assert metrics[("hermes_swap_used_mb", (("node", "node-f"),))] == 3400
    assert metrics[("hermes_gateway_active", (("node", "node-a"),))] == 1
    assert metrics[("hermes_scheduler_active", (("node", "node-a"),))] == 0

    assert metrics[("hermes_frozen", (("node", "node-a"),))] == 1
    assert metrics[("hermes_quarantined", (("node", "node-a"),))] == 1
    assert metrics[("hermes_storm_cycles", (("node", "node-a"),))] == 4
    assert metrics[("hermes_reaper_interventions_1h", (("node", "node-a"),))] == 1
    assert metrics[("hermes_resync_interventions_1h", (("node", "node-g"),))] == 1
    assert metrics[("hermes_deadman_interventions_1h", (("node", "node-f"),))] == 1
    assert metrics[("hermes_fleet_digest_age_s", (("node", "node-a"),))] >= 4 * 3600
    assert metrics[("hermes_queue_state_stale", (("node", "node-a"),))] == 1
    assert metrics[("hermes_queue_size", (("node", "node-a"),))] == 2

    assert metrics[("hermes_fleet_coordinator_ok", ())] == 1
    assert metrics[("hermes_leases_active", ())] == 2
    assert metrics[("hermes_leases_by_node", (("node", "node-f"),))] == 1
    assert metrics[("hermes_running_tasks", (("node", "node-f"),))] == 2
    assert metrics[("hermes_running_tasks", (("node", "node-e"),))] == 1
    # An idle coordinator node is emitted as explicit 0, not "No data".
    assert metrics[("hermes_leases_by_node", (("node", "node-b"),))] == 0
    assert metrics[("hermes_running_tasks", (("node", "node-b"),))] == 0
    # Ownership json is not a heartbeat and must not create a fake node-g series.
    assert not any(
        name == "hermes_workers" and dict(labels).get("node") == "node-g"
        for name, labels in metrics
    )


def test_missing_sources_do_not_fabricate_values(tmp_path):
    bot = tmp_path / "emptybot"
    bot.mkdir()
    snap = exp.collect_snapshot(bot, now=time.time())
    metrics = _parse(exp.render_text(snap))
    assert metrics[("hermes_fleet_exporter_up", ())] == 1
    assert metrics[("hermes_fleet_fresh_count", ())] == 0
    assert not any(name == "hermes_workers" for name, _ in metrics)
    assert not any(name == "hermes_waste_ratio" for name, _ in metrics)
    assert metrics[("hermes_fleet_collector_ok", (("source", "health"),))] == 0
    assert metrics[("hermes_fleet_collector_ok", (("source", "interventions"),))] == 0
    # Missing coordinator/queue/digest => no lease/queue/digest series at all.
    assert not any(name.startswith("hermes_leases") for name, _ in metrics)
    assert not any(name.startswith("hermes_queue") for name, _ in metrics)
    assert not any(name == "hermes_fleet_digest_age_s" for name, _ in metrics)


def test_cli_once_and_json_match_and_parse(tmp_path):
    now = time.time()
    bot = _fixture_bot(tmp_path, now=now)
    once = subprocess.run(
        [sys.executable, str(SCRIPT), "--once", "--bot-dir", str(bot)],
        text=True, capture_output=True, timeout=60,
    )
    assert once.returncode == 0, once.stderr
    parsed = _parse(once.stdout)
    assert parsed[("hermes_fleet_exporter_up", ())] == 1
    # Every value is numeric (parse already converts float).
    assert parsed[("hermes_workers", (("node", "node-f"),))] == 2

    js = subprocess.run(
        [sys.executable, str(SCRIPT), "--once", "--json", "--bot-dir", str(bot)],
        text=True, capture_output=True, timeout=60,
    )
    assert js.returncode == 0, js.stderr
    snap = json.loads(js.stdout)
    assert snap["local_node"] == "node-a"
    assert snap["nodes"]["node-f"]["fresh"] is True
    assert snap["nodes"]["node-e"]["fresh"] is False
