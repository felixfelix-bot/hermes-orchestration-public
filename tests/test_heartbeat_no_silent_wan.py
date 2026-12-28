"""A peer that HAS a LAN/FIPS address must not silently use the metered WAN.

The lane order is already LAN > FIPS > NetBird > other, but "other" is a PUBLIC
address — the metered uplink. When a LAN/FIPS attempt FAILS the loop simply moves
on to the next candidate, so a FIPS outage (or a peer whose FIPS address is
merely slow) sends every push over the metered link.

Measured on this fleet 2026-10-18: `node-c` and `node-d` advertise a
PUBLIC IP first and FIPS second. On the first tick after wiring the delta ship,
`node-c` fell through to `other` (public) because its FIPS attempt failed —
i.e. the exact silent-WAN path this pins.

Policy: reaching a peer over the metered uplink is permitted ONLY when the peer
offers NO unmetered address at all. If it does offer one and that attempt fails,
the peer is left unreached this tick (and the reason is recorded) instead of
quietly spending metered data. `FLEET_HEARTBEAT_ALLOW_METERED_FALLBACK=1` restores
the old permissive behaviour for an operator who would rather have the heartbeat.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "fleet_heartbeat.py"

PUBLIC = "203.0.113.128.219"
FIPS = "fd00:db8::1"
LAN = "192.0.2.2.43"


def _load(monkeypatch, tmp_path, env=None):
    for k in ("FLEET_HEARTBEAT_ALLOW_METERED_FALLBACK",
              "FLEET_HEARTBEAT_FORBID_METERED"):
        monkeypatch.delenv(k, raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("fleet_heartbeat", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "BOT", tmp_path / "bot")
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    return mod


def test_a_peer_with_fips_must_not_also_offer_the_metered_path(monkeypatch, tmp_path):
    """The candidate list itself must drop the WAN host when an unmetered one exists.

    Filtering at the source is the strongest form: the loop cannot fall through to
    a candidate it was never given.
    """
    mod = _load(monkeypatch, tmp_path)
    hosts = mod._peer_hosts({"name": "node-c", "hosts": [PUBLIC, FIPS]}, {})
    assert hosts == [FIPS], f"public IP offered alongside FIPS: {hosts}"


def test_a_peer_with_lan_must_not_offer_the_metered_path_either(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    hosts = mod._peer_hosts({"name": "node-a",
                             "hosts": [PUBLIC, FIPS, LAN]}, {})
    assert PUBLIC not in hosts
    assert hosts[0] == LAN


def test_a_peer_with_only_a_public_address_is_still_reachable(monkeypatch, tmp_path):
    """Metered-only peers must still work — otherwise a VPS node goes dark."""
    mod = _load(monkeypatch, tmp_path)
    hosts = mod._peer_hosts({"name": "vps", "hosts": [PUBLIC]}, {})
    assert hosts == [PUBLIC], "a peer with no unmetered address must not be dropped"


def test_the_operator_can_restore_permissive_fallback(monkeypatch, tmp_path):
    """An operator who prefers the heartbeat over the data can opt back in."""
    mod = _load(monkeypatch, tmp_path,
                env={"FLEET_HEARTBEAT_ALLOW_METERED_FALLBACK": "1"})
    hosts = mod._peer_hosts({"name": "node-c", "hosts": [PUBLIC, FIPS]}, {})
    assert PUBLIC in hosts, "the opt-out was ignored"


def test_an_unreached_peer_is_recorded_as_a_suppressed_wan_fallback(monkeypatch, tmp_path):
    """A suppressed fallback must be VISIBLE, not a silent failure.

    stderr is discarded by the `no_agent` cron, so the reason is also appended to
    the jsonl the digest/monitor reads.
    """
    mod = _load(monkeypatch, tmp_path)
    assert hasattr(mod, "_wan_suppressed"), "no hook records a suppressed fallback"
    mod._wan_suppressed("node-c", PUBLIC)
    log = (tmp_path / "bot" / mod.METERED_FALLBACK_LOG)
    assert log.exists()
    assert '"suppressed": true' in log.read_text().replace('"suppressed":true',
                                                           '"suppressed": true')
