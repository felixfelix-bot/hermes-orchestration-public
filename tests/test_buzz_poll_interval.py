"""The 2026-10-19 fan/WAN burn: buzz_responder must not poll a public relay every 6 s.

Measured on node-c/node-e: `nak req --auth --sec <hex>` (spawned by buzz_responder's
poll loop) at 100% CPU with the fan ramped, and a fresh wss TLS session to
relay.orangesync.tech (203.0.113.128.51 — a metered public VPS) roughly every 6 s around the
clock. ~10,000 sessions/day/node fleet-wide, plus CPU spikes that are the "fans at full
blast" the operator reported on idle machines.
"""
from __future__ import annotations

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
RESPONDER = ROOT / "scripts" / "fleet" / "buzz_responder.py"
ROLE_DEFAULTS = ROOT / "roles" / "20-operator-responder" / "defaults" / "main.yml"
TEMPLATE = ROOT / "roles" / "20-operator-responder" / "templates" / "buzz_responder.json.j2"


def test_the_code_default_poll_interval_is_one_minute():
    src = RESPONDER.read_text()
    # the old default was 6 — it must not come back
    assert not re.search(r'[\'"]poll_s[\'"]\s*:\s*6\b', src), "6-second poll default returned"
    assert 'c.get("poll_s", 60)' in src, "fallback poll interval is not 60 s"


def test_the_role_default_poll_interval_is_one_minute():
    d = ROLE_DEFAULTS.read_text()
    m = re.search(r"buzz_poll_s:.*?default\((\d+)\)", d)
    assert m and int(m.group(1)) == 60, f"role default poll is {m.group(1) if m else 'missing'}, not 60"


def test_the_template_passes_the_interval_through():
    t = TEMPLATE.read_text()
    assert "poll_s" in t and "buzz_poll_s" in t


def test_the_rationale_is_recorded():
    """A future reader must know WHY 60 s, or someone will 'fix' it back to 6."""
    d = ROLE_DEFAULTS.read_text()
    assert "2026-10-19" in d and "fans ramp" in d.lower() or "metered" in d.lower()