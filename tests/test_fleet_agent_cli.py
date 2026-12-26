#!/usr/bin/env python3
"""CLI / resolution tests for ``fleet_agent.py``.

The event contract is pinned in ``test_fleet_agent.py``. This file covers the
wiring that runs in the systemd unit: node/relay/key resolution, the collector
read, and the exit code (the heartbeat is the liveness signal — its failure is
the ONLY hard failure).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import fleet_agent as fa  # noqa: E402


# --------------------------------------------------------------------------- #
# resolution
# --------------------------------------------------------------------------- #
def test_relay_url_falls_back_to_loopback():
    assert fa.relay_url() == "ws://127.0.0.1:80"


def test_nak_bin_returns_a_candidate():
    assert isinstance(fa._nak_bin(), str) and fa._nak_bin()


def test_read_json_returns_the_default(tmp_path):
    assert fa._read_json(tmp_path / "nope.json", {"d": 1}) == {"d": 1}
    p = tmp_path / "ok.json"
    p.write_text(json.dumps({"a": 2}))
    assert fa._read_json(p, {}) == {"a": 2}


def test_load_health_non_dict_file_is_stale(tmp_path):
    p = tmp_path / "fleet_health.json"
    p.write_text("[1, 2, 3]")            # valid JSON, not an object
    h, age = fa.load_health(p, now=100)
    assert h == {} and age is None


def test_resolve_node_prefers_the_fleet_config(tmp_path, monkeypatch):
    cfg = tmp_path / "fleet.json"
    cfg.write_text(json.dumps({"node": "node-e"}))
    monkeypatch.setattr(fa, "FLEET_CFG", cfg)
    assert fa.resolve_node() == "node-e"
    monkeypatch.setattr(fa, "FLEET_CFG", tmp_path / "missing.json")
    assert fa.resolve_node()                          # falls back to hostname


def test_resolve_relay_prefers_an_explicit_env_url(monkeypatch):
    monkeypatch.setenv("FLEET_RELAY_URL", "ws://env.example:9999")
    assert fa.resolve_relay("n", 80) == "ws://env.example:9999"


def test_resolve_relay_uses_the_node_mesh_npub(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_RELAY_URL", raising=False)
    monkeypatch.delenv("HERMES_RELAY_URL", raising=False)
    pub = tmp_path / "fips.pub"
    pub.write_text("npub1mesh\n")
    monkeypatch.setattr(fa, "FIPS_PUB", pub)
    # the raw fips0 address takes precedence; the name is the fallback for a node
    # with no mesh interface (and the reading a PEER uses) — see
    # tests/test_fleet_agent_executed_fixes.py for why the name cannot be the
    # self-target.
    assert fa.resolve_relay("n", 80, addr_getter=lambda: "") == "ws://npub1mesh.fips:80"


def test_resolve_relay_falls_back_when_fips_pub_is_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_RELAY_URL", raising=False)
    monkeypatch.delenv("HERMES_RELAY_URL", raising=False)
    monkeypatch.setattr(fa, "FIPS_PUB", tmp_path / "nope.pub")
    assert fa.resolve_relay("n", 8080, addr_getter=lambda: "") == "ws://127.0.0.1:8080"


def test_resolve_nsec_reads_the_ops_config(tmp_path, monkeypatch):
    key = tmp_path / "n.nsec"
    key.write_text("nsec1abc\n")
    ops = tmp_path / "ops.json"
    ops.write_text(json.dumps({"node_nsec": str(key)}))
    monkeypatch.setattr(fa, "OPS_CFG", ops)
    assert fa.resolve_nsec("n") == "nsec1abc"


def test_resolve_nsec_falls_back_to_the_key_convention(tmp_path, monkeypatch):
    monkeypatch.setattr(fa, "HERMES", tmp_path)
    monkeypatch.setattr(fa, "OPS_CFG", tmp_path / "no-ops.json")
    keys = tmp_path / "keys" / "hermes-ops"
    keys.mkdir(parents=True)
    (keys / "node-e.nsec").write_text("nsec1conv\n")
    assert fa.resolve_nsec("node-e") == "nsec1conv"
    assert fa.resolve_nsec("absent") == ""            # missing key -> ""


def test_uptime_s_is_positive():
    assert fa.uptime_s() > 0


# --------------------------------------------------------------------------- #
# publish failure modes
# --------------------------------------------------------------------------- #
class _Boom:
    def __call__(self, cmd, **kw):
        raise OSError("no such binary")


def test_publish_never_raises_on_a_broken_runner():
    res = fa.publish("d", {}, nak="nak", nsec="n", relay="ws://x", runner=_Boom())
    assert res["ok"] is False and res["rc"] == -1


class _SilentOk:
    def __call__(self, cmd, **kw):
        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()


def test_publish_requires_a_success_token_not_just_rc0():
    res = fa.publish("d", {}, nak="nak", nsec="n", relay="ws://x", runner=_SilentOk())
    assert res["ok"] is False


# --------------------------------------------------------------------------- #
# main(): the systemd entry point
# --------------------------------------------------------------------------- #
def test_main_dry_run_builds_events_and_publishes_nothing(monkeypatch, capsys):
    monkeypatch.setattr(fa, "load_health", lambda now=None: ({"ts": 5}, 1))
    assert fa.main(["--dry-run", "--node", "node-e", "--relay", "ws://r"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["node"] == "node-e" and payload["status"]["node"] == "node-e"


def test_main_without_a_key_fails_with_2(monkeypatch, capsys):
    monkeypatch.setattr(fa, "load_health", lambda now=None: ({}, None))
    monkeypatch.setattr(fa, "resolve_nsec", lambda node: "")
    assert fa.main([]) == 2
    assert "no node nsec" in capsys.readouterr().err


def test_main_exits_0_when_the_heartbeat_publishes(monkeypatch, capsys):
    monkeypatch.setattr(fa, "load_health", lambda now=None: ({}, None))
    monkeypatch.setattr(fa, "resolve_nsec", lambda node: "nsec1x")
    monkeypatch.setattr(fa, "run_tick",
                        lambda *a, **k: {"status": None,
                                         "heartbeat": {"ok": True}})
    assert fa.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["heartbeat"]["ok"] is True


def test_main_exits_2_when_even_the_heartbeat_fails(monkeypatch, capsys):
    monkeypatch.setattr(fa, "load_health", lambda now=None: ({}, None))
    monkeypatch.setattr(fa, "resolve_nsec", lambda node: "nsec1x")
    monkeypatch.setattr(fa, "run_tick",
                        lambda *a, **k: {"status": None,
                                         "heartbeat": {"ok": False}})
    assert fa.main([]) == 2
