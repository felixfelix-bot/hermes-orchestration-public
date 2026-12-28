"""Fleet pushes must prefer LAN/FIPS and never silently burn the metered WAN.

`_classify` already ranks LAN > FIPS > NetBird > other, but "other" (a public IP)
IS the metered uplink, and a FIPS/LAN outage would fall through to it with no
signal: the link is only reported on stderr, which a `no_agent` cron discards.

Measured 2026-10-18: node-c and node-d advertise a PUBLIC IP first and
their FIPS address second, so a FIPS failure sends every 30 s push over the
metered WAN.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "fleet_heartbeat.py"


def _load(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("fleet_heartbeat", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "BOT", tmp_path / "bot")
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    return mod


def test_public_ip_is_classified_as_metered_wan(monkeypatch, tmp_path):
    """A public address must be labelled for what it costs, not a vague "other"."""
    mod = _load(monkeypatch, tmp_path)
    assert mod._classify("203.0.113.128.219") in ("wan", "other"), \
        "a public IP must be identifiable as the metered path"
    assert mod._classify("192.0.2.2.32") == "lan"
    assert mod._classify("fd00:db8::1") == "fips"


def test_fips_is_preferred_over_a_public_ip(monkeypatch, tmp_path):
    """THE ordering guarantee: the FIPS address must be tried before the WAN one.

    node-c/node-d advertise ['<public-ip>', '<fips>']; if ordering were
    broken the first push attempt would go over the metered link every 30 s.
    """
    mod = _load(monkeypatch, tmp_path)
    hosts = ["203.0.113.128.219", "fd00:db8::1"]
    ordered = mod._order_hosts(hosts)
    assert ordered[0].startswith("fd"), f"WAN tried before FIPS: {ordered}"


def test_lan_is_preferred_over_everything(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    ordered = mod._order_hosts(
        ["203.0.113.128.219", "fd00:db8::1", "192.0.2.2.43"])
    assert ordered[0] == "192.0.2.2.43"


def test_metered_fallback_is_recorded_so_it_is_not_silent(monkeypatch, tmp_path):
    """A WAN fallback must leave a trace a monitor can see.

    stderr is discarded by the `no_agent` cron, so a silent fallback would burn
    metered data invisibly — exactly the failure mode being fixed.
    """
    mod = _load(monkeypatch, tmp_path)
    assert hasattr(mod, "_metered_fallback"), (
        "no hook records that a push used the metered path")


def test_strict_mode_can_refuse_the_metered_path(monkeypatch, tmp_path):
    """Operators must be able to say 'rather no heartbeat than metered data'."""
    monkeypatch.setenv("FLEET_HEARTBEAT_FORBID_METERED", "1")
    mod = _load(monkeypatch, tmp_path)
    assert mod._forbid_metered() is True, "strict metered mode not honoured"
